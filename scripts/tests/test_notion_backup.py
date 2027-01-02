"""Tests for scripts/notion_backup.py (stdlib unittest, no network beyond 127.0.0.1).

Run from the repo root:
    python3 -m unittest discover -s scripts/tests -p 'test_*.py'

Fake servers stand in for Notion's API host, its file host, an unrelated "other" host and
Healthchecks.io. A fake clock replaces sleeping, so polling, retries and the scheduler run instantly.
"""

import contextlib
import errno
import fcntl
import io
import json
import os
import socket
import socketserver
import sys
import tempfile
import threading
import unittest
import zipfile
from datetime import datetime, time as dtime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import notion_backup as nb  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "notion"
TZ = "America/New_York"
NY = ZoneInfo(TZ)
SPACE_ID = "00000000-0000-4000-8000-000000000001"
OUTPUT_KEY = "00000000-0000-4000-8000-0000000000aa"
USER_ID = "00000000-0000-4000-8000-0000000000bb"
SPACES = "/api/v3/getSpaces"
ENQUEUE = "/api/v3/enqueueExportSpace"
NOTIFS = "/api/v3/getNotificationLogV2"
# Sentinels: if either ever shows up in a log line or a ping body, a secret leaked.
TOKEN = "SENTINEL-token-v2-7f3a9c"
FILE_TOKEN = "SENTINEL-file-token-2b8e1d"
SIGNED_QUERY = "X-Amz-Signature=SENTINEL-signature-4c2e"  # a signed export link must never be logged either


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


# --- fake HTTP servers --------------------------------------------------------------------------

class Resp:
    def __init__(self, status=200, body=b"", headers=None, declared_length=None):
        self.headers = dict(headers or {})
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
            self.headers.setdefault("Content-Type", "application/json")
        self.status = status
        self.body = body
        self.declared_length = declared_length  # lie about Content-Length to simulate truncation


class _QuickServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # HTTPServer.server_bind does a reverse DNS lookup (socket.getfqdn), which can stall for ~30 s.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class FakeServer:
    """Serves queued responses per (method, path). The last queued response repeats."""

    def __init__(self):
        self.routes = {}
        self.requests = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                server.requests.append({
                    "method": self.command, "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body,
                })
                queue = server.routes.get((self.command, self.path))
                if not queue:
                    resp = Resp(404, b"not found", {"Content-Type": "text/plain"})
                else:
                    resp = queue.pop(0) if len(queue) > 1 else queue[0]
                self.send_response(resp.status)
                for key, value in resp.headers.items():
                    self.send_header(key, value)
                length = resp.declared_length if resp.declared_length is not None else len(resp.body)
                self.send_header("Content-Length", str(length))
                self.end_headers()
                self.wfile.write(resp.body)

            do_GET = _handle
            do_POST = _handle

        self.httpd = _QuickServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.thread.start()

    def route(self, method, path, *responses):
        self.routes[(method, path)] = list(responses)

    def paths(self):
        return [r["path"] for r in self.requests]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class FakeClock:
    """UTC wall clock plus a monotonic counter; sleep() advances both without waiting."""

    def __init__(self, utc):
        self.utc = utc
        self.mono = 1000.0
        self.sleeps = []

    def now(self, tz):
        return self.utc.astimezone(ZoneInfo(tz))

    def monotonic(self):
        return self.mono

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.mono += seconds
        self.utc += timedelta(seconds=seconds)


def closed_port_origin():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"


# --- zip builders -------------------------------------------------------------------------------

def make_zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def page_zip(pages=3, pad=0):
    files = {f"Workspace/Page {i} 0123abcd.md": f"# Page {i}\n".encode() for i in range(pages)}
    files["Workspace/Tasks 4567.csv"] = b"Name,Status\nA,Done\n"
    if pad:
        files["Workspace/attachment.bin"] = os.urandom(pad)
    return make_zip(files)


def nested_zip(parts=2, pages_per_part=2):
    return make_zip({f"Export-0123-Part-{i + 1}.zip": page_zip(pages_per_part) for i in range(parts)})


START_MS = 1799569800000  # BackupTestCase.START (2027-01-10 08:30 UTC) in epoch ms


def activity(kind="export-completed", link=None, start_ms=START_MS + 15 * 60_000, space=SPACE_ID,
             parent_table="space", role="reader", nested=2):
    """One activity record as getNotificationLogV2 returns it (seen nesting: record.value.value)."""
    value = {"id": f"act-{kind}-{start_ms}", "type": kind, "parent_table": parent_table, "parent_id": space,
             "space_id": space, "start_time": str(start_ms), "end_time": str(start_ms),
             "edits": [{"link": link, "type": kind, "space_id": space, "timestamp": start_ms}] if link else []}
    wrapped = value if nested == 1 else {"value": value, "role": role}
    return {"spaceId": space, "value": wrapped}


def notification_log(*activities):
    return {"notificationIds": [], "recordMap": {"__version__": 3, "notification": {},
                                                 "activity": {f"a{i}": a for i, a in enumerate(activities)}}}


# --- base test case -----------------------------------------------------------------------------

class BackupTestCase(unittest.TestCase):
    # 2027-01-10 08:30 UTC = 03:30 in New York (EST)
    START = datetime(2027, 1, 10, 8, 30, tzinfo=timezone.utc)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.dest = self.tmp / "notion"
        self.api, self.files, self.other, self.hc = FakeServer(), FakeServer(), FakeServer(), FakeServer()
        for path in ("/ping/abc", "/ping/abc/start", "/ping/abc/fail"):
            self.hc.route("POST", path, Resp(200, b"OK", {"Content-Type": "text/plain"}))
        self.api.route("POST", SPACES, Resp(200, fixture("get_spaces.json")))
        self.cfg = self.make_cfg()
        self.clock = FakeClock(self.START)
        self.out = io.StringIO()
        self.log = nb.Logger(secrets=[TOKEN, FILE_TOKEN], stream=self.out)

    def tearDown(self):
        for server in (self.api, self.files, self.other, self.hc):
            server.close()
        self._tmp.cleanup()

    def make_cfg(self, **overrides):
        values = dict(
            space_id=SPACE_ID, token_v2=TOKEN, file_token=FILE_TOKEN, dest=self.dest, tz=TZ,
            hc_url=self.hc.origin + "/ping/abc",
            api_origin=self.api.origin, file_origins=(self.files.origin,),
            min_size_bytes=100,  # the test zips are smaller than the 1 KB default
        )
        values.update(overrides)
        return nb.Config(**values)

    def set_cfg(self, **overrides):
        self.cfg = self.make_cfg(**overrides)

    def export_ok(self, data, path="/f/t/export.zip", url=None):
        self.api.route("POST", ENQUEUE, Resp(200, fixture("enqueue_export_space_response.json")))
        self.api.route("POST", NOTIFS,
                       Resp(200, fixture("notification_log_before.json")),
                       Resp(200, self.export_completed(url or self.files.origin + path)))
        self.files.route("GET", path, Resp(200, data, {"Content-Type": "application/zip"}))

    def export_completed(self, url, start_ms=None):
        """The fixture's export-completed activity, finishing 15 minutes after this test's clock."""
        if start_ms is None:
            start_ms = int(self.clock.utc.timestamp() * 1000) + 15 * 60_000
        text = (FIXTURES / "notification_log_export_completed.json").read_text()
        return json.loads(text.replace("__EXPORT_URL__", url).replace("__START_MS__", str(start_ms)))

    def api_calls(self, path):
        return [r for r in self.api.requests if r["path"] == path]

    def run_backup(self):
        return nb.run_backup(self.cfg, self.clock, self.log)

    def run_once(self):
        return nb.once(self.cfg, self.clock, self.log)

    def assert_fails(self, kind):
        with self.assertRaises(nb.Fail) as ctx:
            self.run_backup()
        self.assertEqual(ctx.exception.kind, kind, ctx.exception.reason)
        return ctx.exception

    def daily(self, day="2027-01-10"):
        return self.dest / "daily" / f"notion-{day}.zip"

    def monthly(self, month="2027-01"):
        return self.dest / "monthly" / f"notion-{month}.zip"

    def seed(self, folder, names, data=None):
        path = self.dest / folder
        path.mkdir(parents=True, exist_ok=True)
        for name in names:
            (path / name).write_bytes(data if data is not None else page_zip(3))

    def listing(self, folder):
        return sorted(p.name for p in (self.dest / folder).iterdir())

    def hc_bodies(self):
        return {r["path"]: r["body"].decode() for r in self.hc.requests}


# --- happy path ---------------------------------------------------------------------------------

class TestSuccess(BackupTestCase):
    def test_flat_export_is_saved_validated_and_snapshotted(self):
        self.export_ok(page_zip(3))
        result = self.run_backup()
        self.assertEqual(result.path, self.daily())
        self.assertEqual(result.pages, 3)
        self.assertTrue(self.daily().is_file())
        self.assertEqual(self.listing("daily"), ["notion-2027-01-10.zip"])  # no .partial left
        self.assertTrue(self.monthly().is_file())
        self.assertEqual(self.monthly().stat().st_ino, self.daily().stat().st_ino)  # hard link

    def test_nested_zip_export_counts_pages_in_every_part(self):
        self.export_ok(nested_zip(parts=2, pages_per_part=2))
        self.assertEqual(self.run_backup().pages, 4)

    def test_calls_notion_in_the_browsers_order(self):
        self.export_ok(page_zip())
        self.run_backup()
        self.assertEqual([p for p in self.api.paths() if p != NOTIFS], [SPACES, ENQUEUE])
        self.assertEqual(len(self.api_calls(NOTIFS)), 2)

    def test_enqueue_payload_matches_fixture(self):
        self.export_ok(page_zip())
        self.run_backup()
        enqueue = self.api_calls(ENQUEUE)
        self.assertEqual(len(enqueue), 1)
        self.assertEqual(json.loads(enqueue[0]["body"]), fixture("enqueue_export_space_request.json"))
        self.assertEqual(enqueue[0]["headers"]["content-type"], "application/json")

    def test_poll_reads_the_notification_log(self):
        self.export_ok(page_zip())
        self.run_backup()
        self.assertEqual(json.loads(self.api_calls(NOTIFS)[0]["body"]),
                         {"spaceId": SPACE_ID, "size": 20, "type": "unread_and_read", "variant": "no_grouping"})

    def test_export_calls_carry_the_browsers_space_and_user_headers(self):
        self.export_ok(page_zip())
        self.run_backup()
        for req in self.api_calls(ENQUEUE) + self.api_calls(NOTIFS):
            self.assertEqual(req["headers"].get("x-notion-space-id"), SPACE_ID)
            self.assertEqual(req["headers"].get("x-notion-active-user-header"), USER_ID)
            self.assertEqual(req["headers"].get("notion-audit-log-platform"), "web")

    def test_notion_headers_never_go_to_the_file_host(self):
        self.export_ok(page_zip())
        self.run_backup()
        for req in self.files.requests:
            self.assertFalse([k for k in req["headers"] if k.startswith(("x-notion", "notion-"))])

    def test_picks_the_user_whose_login_holds_the_space(self):
        self.api.route("POST", SPACES, Resp(200, {
            "00000000-0000-4000-8000-0000000000cc": {"space": {"00000000-0000-4000-8000-0000000000dd": {}}},
            USER_ID: {"space": {SPACE_ID: {}}},
        }))
        self.export_ok(page_zip())
        self.run_backup()
        self.assertEqual(self.api_calls(ENQUEUE)[0]["headers"].get("x-notion-active-user-header"), USER_ID)

    def test_each_cookie_goes_only_to_its_own_host(self):
        self.export_ok(page_zip())
        self.run_backup()
        for req in self.api.requests:
            self.assertEqual(req["headers"].get("cookie"), f"token_v2={TOKEN}")
        for req in self.files.requests:
            self.assertEqual(req["headers"].get("cookie"), f"file_token={FILE_TOKEN}")

    def test_sends_an_explicit_user_agent(self):
        self.export_ok(page_zip())
        self.run_backup()
        agent = self.api.requests[0]["headers"]["user-agent"]
        self.assertNotIn("Python-urllib", agent)

    def test_files_are_0600_and_folders_0700(self):
        self.export_ok(page_zip())
        self.run_backup()
        self.assertEqual(self.daily().stat().st_mode & 0o777, 0o600)
        for folder in (self.dest, self.dest / "daily", self.dest / "monthly"):
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700, folder)

    def test_polling_waits_without_real_sleep(self):
        self.export_ok(page_zip())
        self.run_backup()
        self.assertTrue(self.clock.sleeps)  # polled through the injected clock

    def test_only_a_new_workspace_export_of_this_space_counts(self):
        self.export_ok(page_zip())
        url = self.files.origin + "/f/t/export.zip"
        elsewhere = self.other.origin + "/wrong.zip"
        self.api.route("POST", NOTIFS, Resp(200, notification_log(
            activity(link=elsewhere, start_ms=START_MS - 3600_000),                        # an older export
            activity(link=elsewhere, parent_table="block"),                                 # a page export
            activity(link=elsewhere, space="00000000-0000-4000-8000-0000000000dd"),        # another space
            activity(kind="commented"),
            {"spaceId": SPACE_ID, "value": {"role": "none"}},                               # unreadable
        )), Resp(200, self.export_completed(url)))
        self.assertEqual(self.run_backup().pages, 3)
        self.assertEqual(self.other.requests, [])

    def test_newest_matching_export_wins(self):
        self.export_ok(page_zip())
        url = self.files.origin + "/f/t/export.zip"
        self.api.route("POST", NOTIFS, Resp(200, notification_log(
            activity(link=self.other.origin + "/earlier.zip", start_ms=START_MS + 60_000),
            activity(link=url, start_ms=START_MS + 120_000))))
        self.assertEqual(self.run_backup().pages, 3)
        self.assertEqual(self.other.requests, [])

    def test_once_pings_start_then_success_with_size_and_pages(self):
        self.export_ok(page_zip(3))
        self.assertEqual(self.run_once(), 0)
        self.assertEqual(self.hc.paths(), ["/ping/abc/start", "/ping/abc"])
        body = self.hc_bodies()["/ping/abc"]
        self.assertIn("3 pages", body)
        self.assertIn("MB", body)

    def test_empty_ping_url_is_a_dry_run(self):
        self.set_cfg(hc_url="")
        self.export_ok(page_zip())
        self.assertEqual(self.run_once(), 0)
        self.assertEqual(self.hc.requests, [])
        self.assertIn("dry run", self.out.getvalue())

    def test_manual_rerun_replaces_todays_export(self):
        self.seed("daily", ["notion-2027-01-10.zip"], page_zip(1))
        self.export_ok(page_zip(3))
        self.run_backup()
        with zipfile.ZipFile(self.daily()) as zf:
            self.assertEqual(sum(n.endswith(".md") for n in zf.namelist()), 3)


# --- cookies, redirects and URL checks ----------------------------------------------------------

class TestCookieRouting(BackupTestCase):
    def test_redirect_to_another_host_carries_no_cookie(self):
        self.export_ok(page_zip())
        self.files.route("GET", "/f/t/export.zip", Resp(302, b"", {"Location": self.other.origin + "/signed.zip"}))
        self.other.route("GET", "/signed.zip", Resp(200, page_zip(), {"Content-Type": "application/zip"}))
        self.assertEqual(self.run_backup().pages, 3)
        self.assertEqual(self.other.paths(), ["/signed.zip"])
        self.assertNotIn("cookie", self.other.requests[0]["headers"])
        self.assertFalse([k for k in self.other.requests[0]["headers"] if k.startswith(("x-notion", "notion-"))])

    def test_export_url_off_the_allowlist_is_fetched_without_cookies(self):
        self.export_ok(page_zip(), url=self.other.origin + "/presigned.zip")
        self.other.route("GET", "/presigned.zip", Resp(200, page_zip(), {"Content-Type": "application/zip"}))
        self.run_backup()
        self.assertNotIn("cookie", self.other.requests[0]["headers"])
        self.assertFalse([k for k in self.other.requests[0]["headers"] if k.startswith(("x-notion", "notion-"))])

    def test_non_https_export_url_is_refused(self):
        self.export_ok(page_zip(), url="http://file.notion.so/f/t/export.zip")
        self.assert_fails("insecure_url")
        self.assertEqual(self.files.requests, [])

    def test_too_many_redirects(self):
        self.export_ok(page_zip())
        self.files.route("GET", "/f/t/export.zip", Resp(302, b"", {"Location": "/f/t/export.zip"}))
        self.assert_fails("redirects")
        self.assertLessEqual(len(self.files.requests), 6)

    def test_cookie_header_for_matches_exact_origin(self):
        cfg = nb.Config(space_id="s", token_v2="t", file_token="f", dest=self.dest, tz=TZ)
        self.assertEqual(nb.cookie_header_for(cfg, "https://app.notion.com/api/v3/getSpaces"), "token_v2=t")
        self.assertEqual(nb.cookie_header_for(cfg, "https://file.notion.com/f/t/x.zip"), "file_token=f")
        self.assertEqual(nb.cookie_header_for(cfg, "https://file.notion.so/f/t/x.zip"), "file_token=f")
        self.assertIsNone(nb.cookie_header_for(cfg, "https://www.notion.so/api/v3/getSpaces"))
        self.assertIsNone(nb.cookie_header_for(cfg, "http://app.notion.com/api/v3/getSpaces"))
        self.assertIsNone(nb.cookie_header_for(cfg, "https://app.notion.com:8443/x"))
        self.assertIsNone(nb.cookie_header_for(cfg, "https://evil.example/x"))
        self.assertIsNone(nb.cookie_header_for(cfg, "https://user@app.notion.com/x"))


# --- failures -----------------------------------------------------------------------------------

class TestFailures(BackupTestCase):
    def test_get_spaces_401_with_notion_json_is_a_token_v2_failure_without_retry(self):
        self.api.route("POST", SPACES, Resp(401, fixture("unauthorized_error.json")))
        fail = self.assert_fails("auth")
        self.assertIn("NOTION_TOKEN_V2", fail.reason)
        self.assertEqual(len(self.api_calls(SPACES)), 1)

    def test_enqueue_401_after_get_spaces_worked_is_not_a_cookie_failure(self):
        # the same cookie just passed getSpaces: a 401 here is a permission problem, not an expired login
        self.api.route("POST", ENQUEUE, Resp(401, fixture("unauthorized_error.json")))
        fail = self.assert_fails("export_denied")
        self.assertNotIn("refresh", fail.reason)
        self.assertEqual(len(self.api_calls(ENQUEUE)), 1)

    def test_get_spaces_401_stops_before_any_export(self):
        self.api.route("POST", SPACES, Resp(401, fixture("unauthorized_error.json")))
        self.assert_fails("auth")
        self.assertEqual(self.api_calls(ENQUEUE), [])

    def test_space_missing_from_the_login(self):
        self.api.route("POST", SPACES, Resp(200, {USER_ID: {"space": {"00000000-0000-4000-8000-0000000000dd": {}}}}))
        fail = self.assert_fails("space_not_found")
        self.assertIn("NOTION_SPACE_ID", fail.reason)
        self.assertEqual(self.api_calls(ENQUEUE), [])

    def test_get_spaces_entries_that_are_not_users_are_skipped(self):
        self.api.route("POST", SPACES, Resp(200, {"__version__": 3, USER_ID: {"space": {SPACE_ID: {}}}}))
        self.export_ok(page_zip())
        self.assertEqual(self.run_backup().pages, 3)

    def test_get_spaces_keys_that_are_not_uuids_are_not_used_as_the_user(self):
        self.api.route("POST", SPACES, Resp(200, {"x\r\nInjected: 1": {"space": {SPACE_ID: {}}}}))
        self.assert_fails("bad_response")
        self.assertEqual(self.api_calls(ENQUEUE), [])

    def test_malformed_get_spaces_is_a_bad_response(self):
        for body in ([], {USER_ID: "x"}, {USER_ID: {"space": []}}):
            with self.subTest(body=body):
                self.api.route("POST", SPACES, Resp(200, body))
                self.assert_fails("bad_response")

    def test_export_rate_limit_fails_at_once_with_the_wait(self):
        self.api.route("POST", ENQUEUE, Resp(429, fixture("export_rate_limited_error.json")))
        fail = self.assert_fails("export_rate_limited")
        self.assertIn("3 per 60 min", fail.reason)
        self.assertIn("resets in 30 min", fail.reason)
        self.assertEqual(len(self.api_calls(ENQUEUE)), 1)  # no retries: the window is an hour long
        self.assertEqual(self.clock.sleeps, [])

    def test_export_rate_limit_without_a_wait_assumes_an_hour(self):
        body = fixture("export_rate_limited_error.json")
        del body["clientData"]["retryAfterSeconds"]
        self.api.route("POST", ENQUEUE, Resp(429, body))
        self.assertIn("resets in 60 min", self.assert_fails("export_rate_limited").reason)

    def test_export_rate_limit_with_an_infinite_wait_assumes_an_hour(self):
        body = b'{"isNotionError": true, "clientData": {"type": "export_space_rate_limited", "retryAfterSeconds": Infinity}}'
        self.api.route("POST", ENQUEUE, Resp(429, body, {"Content-Type": "application/json"}))
        self.assertIn("resets in 60 min", self.assert_fails("export_rate_limited").reason)

    def test_export_rate_limit_through_once(self):
        self.api.route("POST", ENQUEUE, Resp(429, fixture("export_rate_limited_error.json")))
        self.assertEqual(self.run_once(), 1)
        expected = nb.fail("export_rate_limited", limit=3, window=60, minutes=30).reason
        self.assertEqual(self.hc_bodies()["/ping/abc/fail"], expected)
        self.assertEqual(nb.load_state(self.dest)["last_kind"], "export_rate_limited")

    def not_before(self):
        value = nb.load_state(self.dest).get("not_before_utc")
        return value and datetime.fromisoformat(value)

    def test_export_rate_limit_records_when_the_limit_resets(self):
        self.api.route("POST", ENQUEUE, Resp(429, fixture("export_rate_limited_error.json")))  # 1798 s
        self.run_once()
        self.assertEqual(self.not_before(), self.START + timedelta(minutes=30))

    def test_export_rate_limit_wait_is_capped_at_a_day(self):
        body = fixture("export_rate_limited_error.json")
        body["clientData"]["retryAfterSeconds"] = 3 * 86400
        self.api.route("POST", ENQUEUE, Resp(429, body))
        self.run_once()
        self.assertEqual(self.not_before(), self.START + timedelta(hours=24))

    def test_other_failures_record_no_reset_time(self):
        self.api.route("POST", ENQUEUE, Resp(400, b"{}"))
        self.run_once()
        self.assertIsNone(nb.load_state(self.dest).get("not_before_utc"))

    def test_a_new_attempt_clears_an_old_reset_time(self):
        self.dest.mkdir(parents=True)
        earlier = (self.START - timedelta(hours=1)).isoformat()
        nb.save_state(self.dest, {"date": "2027-01-10", "attempts": 1, "last_attempt_utc": earlier,
                                  "last_kind": "export_rate_limited", "not_before_utc": earlier})
        self.export_ok(page_zip())
        self.assertEqual(self.run_once(), 0)
        self.assertNotIn("not_before_utc", nb.load_state(self.dest))

    def test_enqueue_401_without_json_is_reported_as_blocked(self):
        self.api.route("POST", ENQUEUE, Resp(401, b"<html>nope</html>", {"Content-Type": "text/html"}))
        self.assert_fails("blocked")

    def test_cloudflare_style_403_is_not_reported_as_a_cookie_problem(self):
        self.api.route("POST", ENQUEUE, Resp(403, b"<html>blocked</html>", {"Content-Type": "text/html"}))
        fail = self.assert_fails("blocked")
        self.assertIn("403", fail.reason)
        self.assertNotIn("refresh", fail.reason)
        self.assertEqual(len(self.api_calls(ENQUEUE)), 1)

    def test_download_403_is_a_file_token_failure(self):
        self.export_ok(page_zip())
        self.files.route("GET", "/f/t/export.zip", Resp(403, b"denied", {"Content-Type": "text/plain"}))
        fail = self.assert_fails("file_auth")
        self.assertIn("NOTION_FILE_TOKEN", fail.reason)

    def test_download_401_is_a_file_token_failure(self):
        self.export_ok(page_zip())
        self.files.route("GET", "/f/t/export.zip", Resp(401, b"denied", {"Content-Type": "text/plain"}))
        self.assert_fails("file_auth")

    def test_403_from_a_redirect_target_is_not_a_file_token_failure(self):
        self.export_ok(page_zip())
        self.files.route("GET", "/f/t/export.zip", Resp(302, b"", {"Location": self.other.origin + "/signed.zip"}))
        self.other.route("GET", "/signed.zip", Resp(403, b"expired", {"Content-Type": "text/plain"}))
        fail = self.assert_fails("download_denied")
        self.assertIn("403", fail.reason)
        self.assertNotIn("FILE_TOKEN", fail.reason)

    def test_html_from_a_host_off_the_allowlist_is_not_a_file_token_failure(self):
        self.export_ok(page_zip(), url=self.other.origin + "/presigned.zip")
        self.other.route("GET", "/presigned.zip", Resp(200, b"<html>error</html>", {"Content-Type": "text/html"}))
        self.assert_fails("download_denied")

    def test_download_returning_html_is_a_file_token_failure(self):
        self.export_ok(page_zip())
        self.files.route("GET", "/f/t/export.zip", Resp(200, b"<html>log in</html>", {"Content-Type": "text/html; charset=utf-8"}))
        self.assert_fails("file_auth")
        self.assertFalse(self.daily().exists())

    def test_429_honours_retry_after_then_succeeds(self):
        self.export_ok(page_zip())
        self.api.route("POST", ENQUEUE,
                       Resp(429, b"slow down", {"Retry-After": "7", "Content-Type": "text/plain"}),
                       Resp(200, fixture("enqueue_export_space_response.json")))
        self.run_backup()
        self.assertIn(7, self.clock.sleeps)

    def test_429_that_never_clears_fails_after_retries(self):
        self.api.route("POST", ENQUEUE, Resp(429, b"slow down", {"Content-Type": "text/plain"}))
        self.assert_fails("rate_limited")
        self.assertEqual(len(self.api_calls(ENQUEUE)), 1 + self.cfg.request_retries)

    def test_5xx_on_a_read_only_call_is_retried_then_succeeds(self):
        self.export_ok(page_zip())
        self.api.route("POST", SPACES,
                       Resp(502, b"bad gateway", {"Content-Type": "text/plain"}),
                       Resp(500, b"oops", {"Content-Type": "text/plain"}),
                       Resp(200, fixture("get_spaces.json")))
        self.assertEqual(self.run_backup().pages, 3)
        self.assertEqual(len(self.api_calls(SPACES)), 3)

    def test_enqueue_5xx_is_not_resent(self):
        # Notion may have started the export before the 5xx: re-sending would start another one
        self.export_ok(page_zip())
        self.api.route("POST", ENQUEUE, Resp(502, b"bad gateway", {"Content-Type": "text/plain"}),
                       Resp(200, fixture("enqueue_export_space_response.json")))
        self.assert_fails("server_error")
        self.assertEqual(len(self.api_calls(ENQUEUE)), 1)

    def test_enqueue_dropped_reply_is_not_resent(self):
        self.export_ok(page_zip())
        self.api.route("POST", ENQUEUE, Resp(200, b'{"outputKey', {"Content-Type": "application/json"}, declared_length=500),
                       Resp(200, fixture("enqueue_export_space_response.json")))
        self.assert_fails("network")
        self.assertEqual(len(self.api_calls(ENQUEUE)), 1)

    def test_other_json_429_waits_for_notions_retry_after(self):
        self.export_ok(page_zip())
        other = {"isNotionError": True, "name": "UserRateLimitResponse",
                 "clientData": {"type": "some_other_limit", "retryAfterSeconds": 7}}
        self.api.route("POST", ENQUEUE, Resp(429, other), Resp(200, fixture("enqueue_export_space_response.json")))
        self.assertEqual(self.run_backup().pages, 3)
        self.assertIn(7, self.clock.sleeps)
        self.assertEqual(len(self.api_calls(ENQUEUE)), 2)

    def test_unexpected_status_is_reported_with_its_code(self):
        self.api.route("POST", ENQUEUE, Resp(400, {"isNotionError": True, "name": "ValidationError"}))
        self.assertIn("400", self.assert_fails("http_status").reason)

    def test_5xx_that_never_clears_is_a_server_error(self):
        self.api.route("POST", ENQUEUE, Resp(503, b"down", {"Content-Type": "text/plain"}))
        self.assert_fails("server_error")

    def test_network_error_after_retries(self):
        self.set_cfg(api_origin=closed_port_origin())
        self.assert_fails("network")

    def test_task_failure(self):
        self.api.route("POST", ENQUEUE, Resp(200, fixture("enqueue_export_space_response.json")))
        for kind in ("export-failed", "export-error"):
            with self.subTest(kind=kind):
                self.api.route("POST", NOTIFS, Resp(200, notification_log(activity(kind=kind))))
                self.assert_fails("task_failed")

    def test_write_failure(self):
        self.export_ok(page_zip())
        with mock.patch.object(nb, "open_partial", side_effect=PermissionError(errno.EACCES, "Permission denied")):
            self.assert_fails("write_failed")

    def test_success_without_export_url(self):
        self.api.route("POST", ENQUEUE, Resp(200, fixture("enqueue_export_space_response.json")))
        self.api.route("POST", NOTIFS, Resp(200, notification_log(activity(link=None))))
        self.assert_fails("no_export_url")

    def test_enqueue_without_output_key_is_a_bad_response(self):
        self.api.route("POST", ENQUEUE, Resp(200, {"something": "else"}))
        self.assert_fails("bad_response")

    def test_export_timeout_uses_the_fake_clock(self):
        self.set_cfg(export_timeout_min=1)
        self.api.route("POST", ENQUEUE, Resp(200, fixture("enqueue_export_space_response.json")))
        self.api.route("POST", NOTIFS, Resp(200, fixture("notification_log_before.json")))
        fail = self.assert_fails("timeout")
        self.assertIn("not ready after 1 min", fail.reason)
        self.assertGreaterEqual(sum(self.clock.sleeps), 60)

    def test_default_export_timeout_is_an_hour(self):
        self.assertEqual(nb.Config(space_id=SPACE_ID, token_v2="t", file_token="f", dest=self.dest, tz=TZ).export_timeout_min, 60)

    def test_single_nesting_shape_is_understood(self):
        self.export_ok(page_zip())
        url = self.files.origin + "/f/t/export.zip"
        self.api.route("POST", NOTIFS, Resp(200, notification_log(activity(link=url, nested=1))))
        self.assertEqual(self.run_backup().pages, 3)

    def test_malformed_poll_replies_are_bad_responses(self):
        self.api.route("POST", ENQUEUE, Resp(200, fixture("enqueue_export_space_response.json")))
        for reply in ({"ok": True}, [], {"recordMap": []}, {"recordMap": {"activity": [1]}},
                      {"recordMap": {"activity": "x"}}):
            with self.subTest(reply=reply):
                self.api.route("POST", NOTIFS, Resp(200, reply))
                self.assert_fails("bad_response")

    def test_odd_activity_records_are_skipped(self):
        self.export_ok(page_zip())
        url = self.files.origin + "/f/t/export.zip"
        odd = notification_log(activity(link=url))
        odd["recordMap"]["activity"].update({"x": "x", "y": None, "z": {"value": {"value": {"type": 7}}},
                                             "t": activity(link=url, start_ms="soon")})
        self.api.route("POST", NOTIFS, Resp(200, odd))
        self.assertEqual(self.run_backup().pages, 3)

    def test_wait_is_logged_without_the_link(self):
        self.export_ok(page_zip())
        self.run_backup()
        log = self.out.getvalue()
        self.assertIn("export ready after", log)
        self.assertNotIn("/f/t/export.zip", log)

    def test_truncated_download_is_retried_then_fails_and_leaves_nothing(self):
        data = page_zip(pad=50_000)
        self.export_ok(data)
        self.files.route("GET", "/f/t/export.zip",
                         Resp(200, data[:10_000], {"Content-Type": "application/zip"}, declared_length=len(data)))
        self.assert_fails("truncated")
        self.assertEqual(len(self.files.requests), 1 + self.cfg.request_retries)
        self.assertEqual(self.listing("daily"), [])

    def test_missing_content_length_relies_on_zip_validation(self):
        self.export_ok(page_zip())
        with mock.patch.object(nb, "_content_length", return_value=None):
            self.assertEqual(self.run_backup().pages, 3)

    def test_corrupt_zip(self):
        self.export_ok(b"PK\x03\x04" + os.urandom(4096))
        self.assert_fails("corrupt")
        self.assertEqual(self.listing("daily"), [])

    def test_corrupt_nested_part(self):
        self.export_ok(make_zip({"Export-Part-1.zip": page_zip(), "Export-Part-2.zip": b"PK\x03\x04garbage"}))
        self.assert_fails("corrupt")

    def test_zip_without_pages(self):
        self.export_ok(make_zip({"Workspace/only.csv": b"a,b\n" * 500}))
        self.assert_fails("no_pages")

    def test_export_below_minimum_size(self):
        self.set_cfg(min_size_bytes=1_000_000)
        self.export_ok(page_zip())
        self.assert_fails("too_small")

    def test_disk_full_while_downloading(self):
        self.export_ok(page_zip())

        class FullDisk(io.BytesIO):
            def write(self, _data):
                raise OSError(errno.ENOSPC, "No space left on device")

        with mock.patch.object(nb, "open_partial", side_effect=lambda path: (Path(path).touch(), FullDisk())[1]):
            fail = self.assert_fails("disk_full")
        self.assertIn("disk full", fail.reason)
        self.assertEqual(self.listing("daily"), [])

    def test_interrupt_mid_download_removes_the_partial(self):
        self.export_ok(page_zip())

        class Interrupted(io.BytesIO):
            def write(self, _data):
                raise SystemExit(143)

        with mock.patch.object(nb, "open_partial", side_effect=lambda path: (Path(path).touch(), Interrupted())[1]):
            with self.assertRaises(SystemExit):
                self.run_backup()
        self.assertEqual(self.listing("daily"), [])

    def test_failure_ping_carries_the_fixed_reason(self):
        self.api.route("POST", SPACES, Resp(401, fixture("unauthorized_error.json")))
        self.assertEqual(self.run_once(), 1)
        self.assertEqual(self.hc.paths(), ["/ping/abc/start", "/ping/abc/fail"])
        self.assertEqual(self.hc_bodies()["/ping/abc/fail"], nb.REASONS["auth"])


# --- rotation -----------------------------------------------------------------------------------

class TestRotation(BackupTestCase):
    def test_daily_pruning_keeps_the_newest(self):
        self.set_cfg(keep_daily=3)
        self.seed("daily", [f"notion-2027-01-0{d}.zip" for d in range(5, 10)])
        self.export_ok(page_zip())
        self.run_backup()
        self.assertEqual(self.listing("daily"),
                         ["notion-2027-01-08.zip", "notion-2027-01-09.zip", "notion-2027-01-10.zip"])

    def test_stray_files_are_never_pruned(self):
        self.set_cfg(keep_daily=1)
        strays = ["notes.txt", "notion-latest.zip", "notion-2027-1-1.zip", "notion-2026-12-31.zip.bak"]
        self.seed("daily", strays)
        self.export_ok(page_zip())
        self.run_backup()
        self.assertEqual(self.listing("daily"), sorted(strays + ["notion-2027-01-10.zip"]))

    def test_nothing_is_pruned_after_a_failure(self):
        self.set_cfg(keep_daily=1)
        self.seed("daily", ["notion-2027-01-08.zip", "notion-2027-01-09.zip"])
        self.api.route("POST", SPACES, Resp(401, fixture("unauthorized_error.json")))
        self.assert_fails("auth")
        self.assertEqual(self.listing("daily"), ["notion-2027-01-08.zip", "notion-2027-01-09.zip"])

    def test_existing_monthly_snapshot_is_not_replaced(self):
        self.seed("monthly", ["notion-2027-01.zip"])
        before = self.monthly().stat().st_ino
        self.export_ok(page_zip())
        self.run_backup()
        self.assertEqual(self.monthly().stat().st_ino, before)

    def test_monthly_is_created_on_the_first_good_day_even_if_the_1st_failed(self):
        self.clock = FakeClock(datetime(2027, 2, 2, 8, 30, tzinfo=timezone.utc))
        self.export_ok(page_zip())
        self.run_backup()
        self.assertTrue(self.monthly("2027-02").is_file())

    def test_monthly_pruning_keeps_the_newest(self):
        self.set_cfg(keep_monthly=2)
        self.seed("monthly", ["notion-2026-10.zip", "notion-2026-11.zip", "notion-2026-12.zip"])
        self.export_ok(page_zip())
        self.run_backup()
        self.assertEqual(self.listing("monthly"), ["notion-2026-12.zip", "notion-2027-01.zip"])

    def test_monthly_falls_back_to_a_copy_when_hard_links_fail(self):
        self.export_ok(page_zip())
        with mock.patch.object(nb.os, "link", side_effect=OSError(errno.EXDEV, "cross-device")):
            self.run_backup()
        self.assertNotEqual(self.monthly().stat().st_ino, self.daily().stat().st_ino)
        self.assertEqual(self.monthly().read_bytes(), self.daily().read_bytes())
        self.assertEqual(self.monthly().stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.listing("monthly"), ["notion-2027-01.zip"])

    def test_stale_partials_are_removed_at_the_start_of_a_run(self):
        self.seed("daily", ["notion-2027-01-09.zip.partial"])
        self.seed("monthly", ["notion-2026-12.zip.partial"])
        self.api.route("POST", SPACES, Resp(401, fixture("unauthorized_error.json")))
        self.assert_fails("auth")
        self.assertEqual(self.listing("daily"), [])
        self.assertEqual(self.listing("monthly"), [])

    def test_shrink_guard_keeps_the_export_but_skips_monthly_and_pruning(self):
        self.set_cfg(keep_daily=1)
        self.seed("daily", ["notion-2027-01-08.zip", "notion-2027-01-09.zip"], page_zip(pad=200_000))
        self.export_ok(page_zip())
        fail = self.assert_fails("shrank")
        self.assertIn("50%", fail.reason)
        self.assertTrue(self.daily().is_file())
        self.assertEqual(len(self.listing("daily")), 3)
        self.assertFalse(self.monthly().exists())

    def test_shrink_guard_clears_the_next_day(self):
        self.set_cfg(keep_daily=1)
        self.seed("daily", ["notion-2027-01-09.zip"], page_zip(pad=200_000))
        self.export_ok(page_zip())
        self.assert_fails("shrank")
        self.clock.utc += timedelta(days=1)
        self.export_ok(page_zip())
        self.run_backup()
        self.assertEqual(self.listing("daily"), ["notion-2027-01-11.zip"])
        self.assertTrue(self.monthly().is_file())

    def test_year_boundary_names(self):
        self.clock = FakeClock(datetime(2028, 1, 1, 4, 59, tzinfo=timezone.utc))  # still Dec 31 in NY
        self.export_ok(page_zip())
        self.run_backup()
        self.assertTrue(self.daily("2027-12-31").is_file())
        self.assertTrue(self.monthly("2027-12").is_file())
        self.clock = FakeClock(datetime(2028, 1, 1, 8, 30, tzinfo=timezone.utc))
        self.export_ok(page_zip())
        self.run_backup()
        self.assertTrue(self.daily("2028-01-01").is_file())
        self.assertTrue(self.monthly("2028-01").is_file())


# --- once: lock and state -----------------------------------------------------------------------

class TestOnce(BackupTestCase):
    def test_lock_contention_exits_without_ping_or_attempt(self):
        self.dest.mkdir(parents=True)
        fd = os.open(self.dest / ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.run_once(), nb.EXIT_LOCKED)
        finally:
            os.close(fd)
        self.assertEqual(self.hc.requests, [])
        self.assertEqual(self.api.requests, [])
        self.assertEqual(nb.load_state(self.dest), {})

    def test_success_records_the_attempt_and_result(self):
        self.export_ok(page_zip())
        self.run_once()
        state = nb.load_state(self.dest)
        self.assertEqual(state["date"], "2027-01-10")
        self.assertEqual(state["attempts"], 1)
        self.assertEqual(state["last_kind"], "ok")
        self.assertTrue((self.dest / "state.json").stat().st_mode & 0o777 == 0o600)

    def test_failures_accumulate_attempts_within_a_day(self):
        self.api.route("POST", ENQUEUE, Resp(503, b"down", {"Content-Type": "text/plain"}))
        self.run_once()
        self.run_once()
        state = nb.load_state(self.dest)
        self.assertEqual(state["attempts"], 2)
        self.assertEqual(state["last_kind"], "server_error")

    def test_a_new_day_resets_the_attempt_count(self):
        self.dest.mkdir(parents=True)
        nb.save_state(self.dest, {"date": "2027-01-09", "attempts": 3, "last_kind": "auth"})
        self.export_ok(page_zip())
        self.run_once()
        self.assertEqual(nb.load_state(self.dest)["attempts"], 1)

    def test_corrupt_state_counts_as_empty(self):
        self.dest.mkdir(parents=True)
        (self.dest / "state.json").write_text("{not json")
        self.assertEqual(nb.load_state(self.dest), {})
        self.export_ok(page_zip())
        self.assertEqual(self.run_once(), 0)
        self.assertEqual(nb.load_state(self.dest)["attempts"], 1)


# --- secrets never leak -------------------------------------------------------------------------

class TestSecretsNeverLeak(BackupTestCase):
    def run_quietly(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = self.run_once()
        return code, stdout.getvalue() + stderr.getvalue() + self.out.getvalue()

    def assert_no_secrets(self, text):
        bodies = " ".join(r["body"].decode() for r in self.hc.requests)
        for secret in (TOKEN, FILE_TOKEN, SIGNED_QUERY, USER_ID, "/f/t/export.zip"):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, bodies)

    def signed_export(self, data=None, status=200, headers=None, **resp):
        path = "/f/t/export.zip?" + SIGNED_QUERY
        self.export_ok(page_zip() if data is None else data, path=path)
        self.files.route("GET", path, Resp(status, page_zip() if data is None else data,
                                           headers or {"Content-Type": "application/zip"}, **resp))
        return path

    def test_signed_link_success_path(self):
        self.signed_export()
        code, text = self.run_quietly()
        self.assertEqual(code, 0)
        self.assert_no_secrets(text)

    def test_signed_link_download_denied_path(self):
        self.signed_export(status=403, data=b"denied", headers={"Content-Type": "text/plain"})
        code, text = self.run_quietly()
        self.assertEqual(code, 1)
        self.assert_no_secrets(text)

    def test_signed_link_truncated_path(self):
        data = page_zip(pad=20_000)
        self.signed_export(data=data[:5_000], declared_length=len(data))
        code, text = self.run_quietly()
        self.assertEqual(code, 1)
        self.assert_no_secrets(text)

    def test_signed_link_redirect_path(self):
        path = self.signed_export()
        self.files.route("GET", path, Resp(302, b"", {"Location": self.other.origin + "/s.zip?" + SIGNED_QUERY}))
        self.other.route("GET", "/s.zip?" + SIGNED_QUERY, Resp(200, page_zip(), {"Content-Type": "application/zip"}))
        code, text = self.run_quietly()
        self.assertEqual(code, 0)
        self.assert_no_secrets(text)

    def test_success_path(self):
        self.export_ok(page_zip())
        code, text = self.run_quietly()
        self.assertEqual(code, 0)
        self.assert_no_secrets(text)

    def test_auth_failure_path(self):
        self.api.route("POST", SPACES, Resp(401, fixture("unauthorized_error.json")))
        code, text = self.run_quietly()
        self.assertEqual(code, 1)
        self.assert_no_secrets(text)

    def test_unexpected_exception_path(self):
        self.export_ok(page_zip())
        boom = RuntimeError(f"boom {TOKEN} {FILE_TOKEN}")
        with mock.patch.object(nb, "validate_export", side_effect=boom):
            code, text = self.run_quietly()
        self.assertEqual(code, 1)
        self.assertEqual(self.hc_bodies()["/ping/abc/fail"], nb.REASONS["unexpected"])
        self.assertIn("RuntimeError", text)  # the traceback is logged...
        self.assert_no_secrets(text)          # ...with the secrets redacted


# --- config -------------------------------------------------------------------------------------

class TestConfig(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.secrets = self.tmp / "notion.env"
        self.secrets.write_text(
            "# Notion cookies\n\n"
            f"NOTION_TOKEN_V2={TOKEN}\n"
            f'NOTION_FILE_TOKEN="{FILE_TOKEN}"\n'
        )
        self.env = {"NOTION_SPACE_ID": SPACE_ID, "TZ": TZ, "NOTION_SECRETS_FILE": str(self.secrets),
                    "NOTION_BACKUP_DIR": str(self.tmp / "out")}

    def tearDown(self):
        self._tmp.cleanup()

    def assert_config_error(self, env, kind="config"):
        with self.assertRaises(nb.ConfigError) as ctx:
            nb.load_config(env)
        self.assertEqual(ctx.exception.kind, kind)
        self.assertNotIn(TOKEN, str(ctx.exception))
        return ctx.exception

    def test_defaults_and_secrets_file(self):
        cfg = nb.load_config(self.env)
        self.assertEqual((cfg.token_v2, cfg.file_token), (TOKEN, FILE_TOKEN))
        self.assertEqual((cfg.keep_daily, cfg.keep_monthly), (30, 12))
        self.assertEqual(cfg.run_at, dtime(3, 30))
        self.assertEqual(cfg.api_origin, "https://app.notion.com")
        self.assertEqual(cfg.file_origins, ("https://file.notion.com", "https://file.notion.so"))
        self.assertEqual(cfg.dest, self.tmp / "out")
        self.assertEqual(cfg.hc_url, "")

    def test_overrides(self):
        env = dict(self.env, NOTION_KEEP_DAILY="7", NOTION_KEEP_MONTHLY="6", NOTION_RUN_AT="04:15",
                   HC_PING_URL_NOTION="https://hc-ping.com/abc/")
        cfg = nb.load_config(env)
        self.assertEqual((cfg.keep_daily, cfg.keep_monthly, cfg.run_at), (7, 6, dtime(4, 15)))
        self.assertEqual(cfg.hc_url, "https://hc-ping.com/abc")

    def test_invalid_keep_counts(self):
        for value in ("0", "-1", "abc", "2.5"):
            with self.subTest(value=value):
                self.assert_config_error(dict(self.env, NOTION_KEEP_MONTHLY=value))

    def test_missing_secrets_file(self):
        self.secrets.unlink()
        err = self.assert_config_error(self.env, kind="secrets")
        self.assertEqual(err.reason, nb.REASONS["secrets"])

    def test_missing_cookie_in_secrets_file(self):
        self.secrets.write_text(f"NOTION_TOKEN_V2={TOKEN}\n")
        self.assert_config_error(self.env, kind="secrets")

    def test_cookies_in_the_environment_are_ignored(self):
        self.secrets.unlink()
        self.assert_config_error(dict(self.env, NOTION_TOKEN_V2=TOKEN, NOTION_FILE_TOKEN=FILE_TOKEN), kind="secrets")

    def test_missing_or_unknown_time_zone(self):
        env = dict(self.env)
        del env["TZ"]
        self.assert_config_error(env)
        self.assert_config_error(dict(self.env, TZ="Mars/Olympus_Mons"))

    def test_missing_space_id(self):
        self.assert_config_error(dict(self.env, NOTION_SPACE_ID=""))

    def test_space_id_is_normalized(self):
        cfg = nb.load_config(dict(self.env, NOTION_SPACE_ID=" 00000000000040008000000000000001 ".upper()))
        self.assertEqual(cfg.space_id, SPACE_ID)

    def test_invalid_space_id(self):
        for value in ("not-a-uuid", SPACE_ID + "0", "00000000-0000-4000-8000-00000000000g", "a\r\nb"):
            with self.subTest(value=value):
                self.assert_config_error(dict(self.env, NOTION_SPACE_ID=value))

    def test_http_origins_only_for_loopback(self):
        self.assert_config_error(dict(self.env, NOTION_API_ORIGIN="http://www.notion.so"))
        self.assert_config_error(dict(self.env, NOTION_FILE_ORIGINS="https://file.notion.so,http://evil.example"))
        cfg = nb.load_config(dict(self.env, NOTION_API_ORIGIN="http://127.0.0.1:8080"))
        self.assertEqual(cfg.api_origin, "http://127.0.0.1:8080")

    def test_bad_run_at(self):
        self.assert_config_error(dict(self.env, NOTION_RUN_AT="25:00"))

    def test_once_pings_a_config_failure(self):
        hc = FakeServer()
        try:
            hc.route("POST", "/ping/abc/fail", Resp(200, b"OK", {"Content-Type": "text/plain"}))
            self.secrets.unlink()
            env = dict(self.env, HC_PING_URL_NOTION=hc.origin + "/ping/abc")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                code = nb.main(["notion_backup.py", "once"], environ=env, clock=FakeClock(BackupTestCase.START))
            self.assertEqual(code, nb.EXIT_CONFIG)
            self.assertEqual([(r["path"], r["body"].decode()) for r in hc.requests],
                             [("/ping/abc/fail", nb.REASONS["secrets"])])
        finally:
            hc.close()


# --- scheduler ----------------------------------------------------------------------------------

class TestShouldRun(unittest.TestCase):
    def setUp(self):
        self.cfg = nb.Config(space_id="s", token_v2="t", file_token="f", dest=Path("/nonexistent"), tz=TZ)

    def at(self, hh, mm, day=10):
        return datetime(2027, 1, day, hh, mm, tzinfo=NY)

    def state(self, attempts, last_hh, last_mm, kind="server_error", day="2027-01-10"):
        last = datetime(2027, 1, int(day[-2:]), last_hh, last_mm, tzinfo=NY).astimezone(timezone.utc)
        return {"date": day, "attempts": attempts, "last_attempt_utc": last.isoformat(), "last_kind": kind}

    def test_not_before_run_time(self):
        self.assertFalse(nb.should_run(self.cfg, self.at(3, 29), {}, today_done=False))

    def test_at_run_time(self):
        self.assertTrue(nb.should_run(self.cfg, self.at(3, 30), {}, today_done=False))

    def test_catch_up_later_in_the_day(self):
        self.assertTrue(nb.should_run(self.cfg, self.at(14, 0), {}, today_done=False))

    def test_not_when_today_is_done(self):
        self.assertFalse(nb.should_run(self.cfg, self.at(14, 0), {}, today_done=True))

    def test_attempts_are_spaced_an_hour_apart(self):
        state = self.state(1, 3, 30)
        self.assertFalse(nb.should_run(self.cfg, self.at(4, 29), state, today_done=False))
        self.assertTrue(nb.should_run(self.cfg, self.at(4, 30), state, today_done=False))

    def test_attempt_cap(self):
        self.assertFalse(nb.should_run(self.cfg, self.at(20, 0), self.state(3, 5, 30), today_done=False))

    def test_cookie_failures_stop_for_the_rest_of_the_day(self):
        for kind in ("auth", "file_auth"):
            with self.subTest(kind=kind):
                state = self.state(1, 3, 30, kind=kind)
                self.assertFalse(nb.should_run(self.cfg, self.at(20, 0), state, today_done=False))

    def test_a_space_missing_from_the_login_stops_for_the_rest_of_the_day(self):
        state = self.state(1, 3, 30, kind="space_not_found")
        self.assertFalse(nb.should_run(self.cfg, self.at(20, 0), state, today_done=False))

    def test_export_rate_limit_keeps_normal_retries(self):
        state = self.state(1, 3, 30, kind="export_rate_limited")
        self.assertTrue(nb.should_run(self.cfg, self.at(4, 30), state, today_done=False))

    def test_download_and_export_denials_keep_normal_retries(self):
        for kind in ("download_denied", "export_denied", "timeout"):
            with self.subTest(kind=kind):
                state = self.state(1, 3, 30, kind=kind)
                self.assertTrue(nb.should_run(self.cfg, self.at(4, 30), state, today_done=False))

    def test_cookie_failure_yesterday_does_not_block_today(self):
        state = self.state(3, 3, 30, kind="auth", day="2027-01-09")
        self.assertTrue(nb.should_run(self.cfg, self.at(3, 30), state, today_done=False))

    def test_blocked_keeps_normal_retries(self):
        state = self.state(1, 3, 30, kind="blocked")
        self.assertTrue(nb.should_run(self.cfg, self.at(4, 30), state, today_done=False))

    def test_garbage_state_is_treated_as_empty(self):
        state = {"date": "2027-01-10", "attempts": "many", "last_attempt_utc": "yesterday"}
        self.assertTrue(nb.should_run(self.cfg, self.at(3, 30), state, today_done=False))

    def limited(self, not_before, attempts=1, last=(6, 17)):
        state = self.state(attempts, *last, kind="export_rate_limited")
        state["not_before_utc"] = not_before.astimezone(timezone.utc).isoformat()
        return state

    def test_waits_for_notions_reset_time_not_just_an_hour(self):
        state = self.limited(self.at(20, 54))
        self.assertFalse(nb.should_run(self.cfg, self.at(7, 17), state, today_done=False))
        self.assertFalse(nb.should_run(self.cfg, self.at(20, 53), state, today_done=False))
        self.assertTrue(nb.should_run(self.cfg, self.at(20, 54), state, today_done=False))

    def test_a_reset_time_within_the_hour_keeps_the_hour_spacing(self):
        state = self.limited(self.at(6, 47))
        self.assertFalse(nb.should_run(self.cfg, self.at(7, 0), state, today_done=False))
        self.assertTrue(nb.should_run(self.cfg, self.at(7, 17), state, today_done=False))

    def test_a_reset_time_carries_into_the_next_day(self):
        state = self.limited(self.at(5, 0, day=11), last=(23, 0))
        self.assertFalse(nb.should_run(self.cfg, self.at(3, 30, day=11), state, today_done=False))
        self.assertTrue(nb.should_run(self.cfg, self.at(5, 0, day=11), state, today_done=False))

    def test_a_reset_time_more_than_a_day_ahead_is_ignored(self):
        state = self.limited(self.at(8, 0, day=11))
        self.assertTrue(nb.should_run(self.cfg, self.at(7, 17), state, today_done=False))

    def test_a_garbage_reset_time_is_ignored(self):
        for value in ("soon", "2027-01-10T20:54:00", 12, None):
            with self.subTest(value=value):
                state = self.state(1, 6, 17, kind="export_rate_limited")
                state["not_before_utc"] = value
                self.assertTrue(nb.should_run(self.cfg, self.at(7, 17), state, today_done=False))


class TestLoop(unittest.TestCase):
    """Simulates whole days minute by minute; a spawn writes today's file like a real run would."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dest = Path(self._tmp.name)
        self.cfg = nb.Config(space_id="s", token_v2="t", file_token="f", dest=self.dest, tz=TZ)
        self.out = io.StringIO()

    def tearDown(self):
        self._tmp.cleanup()

    def simulate(self, start_local, hours):
        clock = FakeClock(start_local.astimezone(timezone.utc))
        runs = []

        def spawn():
            now = clock.now(TZ)
            runs.append(now)
            (self.dest / "daily").mkdir(parents=True, exist_ok=True)
            (self.dest / "daily" / nb.daily_name(now.date())).write_bytes(b"x")
            return 0

        nb.loop(self.cfg, clock, spawn, nb.Logger(stream=self.out), max_iterations=hours * 60)
        return runs

    def assert_runs(self, runs, expected):
        self.assertEqual([(r.date().isoformat(), r.strftime("%H:%M")) for r in runs], expected)

    def test_ordinary_day(self):
        runs = self.simulate(datetime(2027, 1, 10, 0, 0, tzinfo=NY), 24)
        self.assert_runs(runs, [("2027-01-10", "03:30")])

    def test_spring_forward(self):
        runs = self.simulate(datetime(2027, 3, 14, 0, 0, tzinfo=NY), 23)
        self.assert_runs(runs, [("2027-03-14", "03:30")])

    def test_fall_back(self):
        runs = self.simulate(datetime(2027, 11, 7, 0, 0, tzinfo=NY), 25)
        self.assert_runs(runs, [("2027-11-07", "03:30")])

    def test_year_boundary(self):
        runs = self.simulate(datetime(2027, 12, 31, 0, 0, tzinfo=NY), 30)
        self.assert_runs(runs, [("2027-12-31", "03:30"), ("2028-01-01", "03:30")])

    def test_catch_up_after_starting_late(self):
        runs = self.simulate(datetime(2027, 1, 10, 15, 0, tzinfo=NY), 1)
        self.assert_runs(runs, [("2027-01-10", "15:00")])

    def test_logs_zone_and_next_attempt(self):
        self.simulate(datetime(2027, 1, 10, 0, 0, tzinfo=NY), 1)
        self.assertIn(TZ, self.out.getvalue())
        self.assertIn("daily at 03:30, next attempt 2027-01-10T03:30-05:00", self.out.getvalue())

    def simulate_outcomes(self, start_local, hours, outcomes):
        """Like simulate(), but each run ends as the next outcome: "ok", a failure kind, or
        ("export_rate_limited", minutes), writing state.json the way once() does."""
        clock = FakeClock(start_local.astimezone(timezone.utc))
        runs, outcomes = [], list(outcomes)

        def spawn():
            now = clock.now(TZ)
            runs.append(now)
            state = nb.load_state(self.dest)
            if state.get("date") != now.date().isoformat():
                state = {"date": now.date().isoformat(), "attempts": 0}
            state.update(attempts=state["attempts"] + 1, last_attempt_utc=now.astimezone(timezone.utc).isoformat())
            state.pop("not_before_utc", None)
            outcome = outcomes.pop(0)
            kind, minutes = outcome if isinstance(outcome, tuple) else (outcome, None)
            state["last_kind"] = kind
            if minutes:
                state["not_before_utc"] = (now + timedelta(minutes=minutes)).astimezone(timezone.utc).isoformat()
            nb.save_state(self.dest, state)
            if kind == "ok":
                (self.dest / "daily").mkdir(parents=True, exist_ok=True)
                (self.dest / "daily" / nb.daily_name(now.date())).write_bytes(b"x")
                return 0
            return 1

        nb.loop(self.cfg, clock, spawn, nb.Logger(stream=self.out), max_iterations=hours * 60)
        return runs

    def test_a_daily_export_limit_is_retried_when_it_resets(self):
        start = datetime(2027, 1, 10, 6, 17, tzinfo=NY)
        runs = self.simulate_outcomes(start, 16, [("export_rate_limited", 877), "ok"])
        self.assert_runs(runs, [("2027-01-10", "06:17"), ("2027-01-10", "20:54")])
        self.assertIn("backup run exited with 1; next attempt 2027-01-10T20:54-05:00", self.out.getvalue())
        self.assertIn("backup run exited with 0; next attempt 2027-01-11T03:30-05:00", self.out.getvalue())

    def test_logs_the_hourly_retry_after_an_ordinary_failure(self):
        start = datetime(2027, 1, 10, 3, 0, tzinfo=NY)
        runs = self.simulate_outcomes(start, 2, ["server_error", "ok"])
        self.assert_runs(runs, [("2027-01-10", "03:30"), ("2027-01-10", "04:30")])
        self.assertIn("backup run exited with 1; next attempt 2027-01-10T04:30-05:00", self.out.getvalue())

    def test_logs_tomorrow_after_a_cookie_failure(self):
        start = datetime(2027, 1, 10, 3, 0, tzinfo=NY)
        runs = self.simulate_outcomes(start, 2, ["auth"])
        self.assert_runs(runs, [("2027-01-10", "03:30")])
        self.assertIn("backup run exited with 1; next attempt 2027-01-11T03:30-05:00", self.out.getvalue())

    def test_logs_tomorrow_after_the_last_attempt(self):
        start = datetime(2027, 1, 10, 3, 0, tzinfo=NY)
        runs = self.simulate_outcomes(start, 4, ["server_error"] * 3)
        self.assertEqual(len(runs), 3)
        self.assertIn("backup run exited with 1; next attempt 2027-01-11T03:30-05:00", self.out.getvalue())


class TestRunChild(unittest.TestCase):
    def test_hard_limit_kills_a_hung_run(self):
        code = nb.run_child([sys.executable, "-c", "import time; time.sleep(30)"], limit_s=0.5,
                            log=nb.Logger(stream=io.StringIO()))
        self.assertEqual(code, nb.EXIT_KILLED)

    def test_returns_the_child_exit_code(self):
        code = nb.run_child([sys.executable, "-c", "raise SystemExit(1)"], limit_s=10,
                            log=nb.Logger(stream=io.StringIO()))
        self.assertEqual(code, 1)


class TestSpawn(unittest.TestCase):
    def setUp(self):
        self.hc = FakeServer()
        self.hc.route("POST", "/ping/abc/fail", Resp(200, b"OK", {"Content-Type": "text/plain"}))
        self.cfg = nb.Config(space_id=SPACE_ID, token_v2=TOKEN, file_token=FILE_TOKEN, dest=Path("/nonexistent"),
                             tz=TZ, hc_url=self.hc.origin + "/ping/abc", run_hard_limit_min=2)
        self.log = nb.Logger(stream=io.StringIO())

    def tearDown(self):
        self.hc.close()

    def spawn_with(self, child_code):
        with mock.patch.object(nb, "run_child", return_value=child_code) as run_child:
            code = nb.make_spawn(self.cfg, FakeClock(BackupTestCase.START), self.log, ["python", "run"])()
        run_child.assert_called_once_with(["python", "run"], 120, self.log)
        return code

    def test_a_run_killed_at_the_hard_limit_pings_fail(self):
        self.assertEqual(self.spawn_with(nb.EXIT_KILLED), nb.EXIT_KILLED)
        self.assertEqual([(r["path"], r["body"].decode()) for r in self.hc.requests],
                         [("/ping/abc/fail", nb.REASONS["killed"])])

    def test_a_run_that_exits_on_its_own_pings_nothing_extra(self):
        self.assertEqual(self.spawn_with(nb.EXIT_FAILED), nb.EXIT_FAILED)
        self.assertEqual(self.hc.requests, [])


if __name__ == "__main__":
    unittest.main()
