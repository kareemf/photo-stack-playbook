#!/usr/bin/env python3
"""notion_backup.py: daily Notion workspace export to the NAS (Python 3.13+, standard library only).

Spec: SPEC-2027-01-notion-backup.md. In short:
  - Asks Notion for a full workspace export (Markdown & CSV, the same zip as Settings -> Export) the
    way the web app does: getSpaces (finds the user that holds the space), enqueueExportSpace, then
    polls getNotificationLogV2 until an export-completed activity for the space appears, whose
    edits[0].link is the download URL. Then it downloads it to <dest>/daily/notion-YYYY-MM-DD.zip, validates it (zip integrity,
    nested Part-N.zip files, at least one page), snapshots the first good export of each month to
    <dest>/monthly/notion-YYYY-MM.zip, then prunes old copies. Nothing is pruned after a failure.
  - Pings Healthchecks.io: /start, then success (size, pages) or /fail with a fixed-text reason.

Modes:
  notion_backup.py once   one backup now (manual runs: docker exec notion_backup python /scripts/notion_backup.py once)
  notion_backup.py loop   container entrypoint: checks the clock every minute and runs `once` as a
                          subprocess at NOTION_RUN_AT (default 03:30 local), with catch-up and an attempt cap

Secrets: NOTION_TOKEN_V2 and NOTION_FILE_TOKEN are read from NOTION_SECRETS_FILE (default
/run/secrets/notion.env), never from the environment. token_v2 is only ever sent to the API origin
and file_token only to the file origin; redirects are followed by hand so a cookie never follows a
redirect to another host. Logs and ping bodies carry fixed reason strings and numbers only, and the
logger redacts the cookie values as a second layer.

Notion's export endpoints are undocumented and can change without notice; the /fail ping is the alarm.
The flow was last checked live on 2027-01-01 (a 533 MB workspace export took about 15 minutes). Notion
allows 3 workspace exports per user per hour; a rate-limited attempt fails at once instead of retrying.
"""

import contextlib
import errno
import fcntl
import http.client
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

USER_AGENT = "photo-stack-notion-backup/1.0"
DEFAULT_API_ORIGIN = "https://app.notion.com"
DEFAULT_FILE_ORIGINS = ("https://file.notion.com", "https://file.notion.so")
DEFAULT_SECRETS_FILE = "/run/secrets/notion.env"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
REDIRECT_CODES = {301, 302, 303, 307, 308}
CHUNK = 1024 * 1024

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
EXPORT_SKEW_MS = 30_000  # clock allowance when matching the export's activity to our request

DAILY_RE = re.compile(r"notion-\d{4}-\d{2}-\d{2}\.zip")
MONTHLY_RE = re.compile(r"notion-\d{4}-\d{2}\.zip")

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 64
EXIT_LOCKED = 75   # another run holds the lock (EX_TEMPFAIL)
EXIT_CONFIG = 78   # bad config or missing secrets (EX_CONFIG)
EXIT_KILLED = 124  # run exceeded its hard time limit

# Fixed reason strings: the only text that reaches Healthchecks.io (placeholders take numbers only).
REASONS = {
    "auth": "auth failed: refresh NOTION_TOKEN_V2 in notion.env",
    "file_auth": "file download denied: refresh NOTION_FILE_TOKEN in notion.env",
    "blocked": "blocked by Notion (HTTP {code})",
    "rate_limited": "rate limited by Notion (HTTP 429) after retries",
    "export_rate_limited": "Notion's export limit reached ({limit} per {window} min): it resets in {minutes} min",
    "export_denied": "Notion refused the export (HTTP {code}): check this account can export the workspace",
    "space_not_found": "NOTION_SPACE_ID not found for this login: check it in .env",
    "server_error": "Notion server error (HTTP 5xx) after retries",
    "network": "network error reaching Notion after retries",
    "http_status": "unexpected HTTP {code} from Notion",
    "bad_response": "unexpected response from Notion (API change?)",
    "task_failed": "Notion reported that the export failed",
    "no_export_url": "export finished without a download link (API change?)",
    "insecure_url": "refused a non-https download URL",
    "redirects": "too many redirects downloading the export",
    "download_denied": "export download refused (HTTP {code}) by a host other than Notion's file host",
    "timeout": "export not ready after {minutes} min (no export-completed notification)",
    "killed": "backup run exceeded its hard time limit",
    "truncated": "download truncated after retries",
    "corrupt": "export zip is corrupt",
    "no_pages": "export contains no pages",
    "too_small": "export too small ({size} bytes)",
    "disk_full": "NAS disk full",
    "write_failed": "could not write the export to the NAS",
    "shrank": "export shrank by more than 50%: check Notion for mass deletion",
    "unexpected": "unexpected error (see container logs)",
    "secrets": "secrets file missing or unreadable",
    "config": "config error (see container logs)",
}

# Failures that need a human (a cookie refresh, a wrong space ID): no more attempts for the rest of the day.
DAY_STOPPING_KINDS = {"auth", "file_auth", "space_not_found"}

# After Notion's export limit refuses a run, the scheduler waits until the limit resets, but never
# longer than this (the daily limit can take most of a day to reset; anything longer is not trusted).
EXPORT_LIMIT_WAIT_CAP = timedelta(hours=24)


class Fail(Exception):
    """A backup failure with a machine-readable kind and a fixed, secret-free reason."""

    def __init__(self, kind, reason, retry_after_s=None):
        super().__init__(reason)
        self.kind = kind
        self.reason = reason
        self.retry_after_s = retry_after_s  # set when Notion says how long until it accepts another try


def fail(kind, retry_after_s=None, **numbers):
    return Fail(kind, REASONS[kind].format(**numbers), retry_after_s)


class ConfigError(Exception):
    def __init__(self, message, kind="config"):
        super().__init__(message)
        self.kind = kind
        self.reason = REASONS[kind]


class _Retryable(Exception):
    def __init__(self, kind, retry_after=None):
        super().__init__(kind)
        self.kind = kind
        self.retry_after = retry_after


@dataclass(frozen=True)
class Config:
    space_id: str
    token_v2: str
    file_token: str
    dest: Path
    tz: str
    hc_url: str = ""
    api_origin: str = DEFAULT_API_ORIGIN
    file_origins: tuple = DEFAULT_FILE_ORIGINS
    keep_daily: int = 30
    keep_monthly: int = 12
    run_at: dtime = dtime(3, 30)
    export_timeout_min: int = 60
    run_hard_limit_min: int = 120
    min_size_bytes: int = 1024
    shrink_ratio: float = 0.5
    request_retries: int = 3
    max_redirects: int = 5
    http_timeout_s: int = 60
    poll_interval_s: float = 5
    poll_max_interval_s: float = 30
    max_attempts: int = 3
    attempt_spacing_min: int = 60
    check_interval_s: int = 60
    user_agent: str = USER_AGENT


@dataclass(frozen=True)
class Result:
    path: Path
    size: int
    pages: int
    kept_daily: int
    kept_monthly: int


class Clock:
    def now(self, tz):
        return datetime.now(ZoneInfo(tz))

    def monotonic(self):
        return time.monotonic()

    def sleep(self, seconds):
        time.sleep(seconds)


class Logger:
    """Timestamped lines to a stream (stdout by default), with the cookie values redacted."""

    def __init__(self, secrets=(), stream=None):
        self.secrets = [s for s in secrets if s]
        self.stream = stream

    def redact(self, text):
        for secret in self.secrets:
            text = text.replace(secret, "[redacted]")
        return text

    def __call__(self, message):
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        print(self.redact(f"{stamp} {message}"), file=self.stream or sys.stdout, flush=True)


# --- config -------------------------------------------------------------------------------------

def parse_env_file(text):
    values = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def normalize_uuid(value):
    """Notion IDs in canonical form (lowercase, dashed), or None if value isn't one."""
    digits = value.replace("-", "").lower()
    if not re.fullmatch(r"[0-9a-f]{32}", digits):
        return None
    return f"{digits[:8]}-{digits[8:12]}-{digits[12:16]}-{digits[16:20]}-{digits[20:]}"


def _normalize_origin(value, name):
    parts = urllib.parse.urlsplit(value.strip())
    host = parts.hostname
    secure = parts.scheme == "https" and host
    loopback = parts.scheme == "http" and host in LOOPBACK_HOSTS
    if not (secure or loopback):
        raise ConfigError(f"{name} must be an https origin (plain http only for loopback)")
    if parts.username or parts.password or parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ConfigError(f"{name} must be a bare origin like https://host")
    return f"{parts.scheme}://{parts.netloc}".lower()


def load_config(environ):
    def get(name, default=""):
        return (environ.get(name) or default).strip()

    def positive_int(name, default):
        raw = get(name, str(default))
        if not raw.isdigit() or int(raw) < 1:
            raise ConfigError(f"{name} must be a whole number of at least 1")
        return int(raw)

    raw_space_id = get("NOTION_SPACE_ID")
    if not raw_space_id:
        raise ConfigError("NOTION_SPACE_ID is not set")
    space_id = normalize_uuid(raw_space_id)
    if space_id is None:
        raise ConfigError("NOTION_SPACE_ID must be a Notion ID: 32 hex digits, with or without dashes")
    tz = get("TZ")
    if not tz:
        raise ConfigError("TZ is not set")
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError("TZ is not a known time zone") from None

    match = re.fullmatch(r"(\d{1,2}):(\d{2})", get("NOTION_RUN_AT", "03:30"))
    if not match or int(match[1]) > 23 or int(match[2]) > 59:
        raise ConfigError("NOTION_RUN_AT must be HH:MM (24-hour)")

    file_origins = tuple(
        _normalize_origin(o, "NOTION_FILE_ORIGINS")
        for o in get("NOTION_FILE_ORIGINS", ",".join(DEFAULT_FILE_ORIGINS)).split(",") if o.strip()
    )
    if not file_origins:
        raise ConfigError("NOTION_FILE_ORIGINS is empty")

    settings = dict(
        space_id=space_id,
        dest=Path(get("NOTION_BACKUP_DIR", "/backups")),
        tz=tz,
        hc_url=get("HC_PING_URL_NOTION").rstrip("/"),
        api_origin=_normalize_origin(get("NOTION_API_ORIGIN", DEFAULT_API_ORIGIN), "NOTION_API_ORIGIN"),
        file_origins=file_origins,
        keep_daily=positive_int("NOTION_KEEP_DAILY", 30),
        keep_monthly=positive_int("NOTION_KEEP_MONTHLY", 12),
        run_at=dtime(int(match[1]), int(match[2])),
        export_timeout_min=positive_int("NOTION_EXPORT_TIMEOUT_MIN", 60),
        run_hard_limit_min=positive_int("NOTION_RUN_HARD_LIMIT_MIN", 120),
        min_size_bytes=positive_int("NOTION_MIN_SIZE_KB", 1) * 1024,
    )

    secrets_file = Path(get("NOTION_SECRETS_FILE", DEFAULT_SECRETS_FILE))
    try:
        secrets = parse_env_file(secrets_file.read_text())
    except (OSError, UnicodeDecodeError):
        raise ConfigError(f"cannot read secrets file {secrets_file}", kind="secrets") from None
    for key in ("NOTION_TOKEN_V2", "NOTION_FILE_TOKEN"):
        if not secrets.get(key):
            raise ConfigError(f"{key} is missing from {secrets_file}", kind="secrets")

    return Config(token_v2=secrets["NOTION_TOKEN_V2"], file_token=secrets["NOTION_FILE_TOKEN"], **settings)


# --- HTTP ---------------------------------------------------------------------------------------

def _origin_of(url):
    parts = urllib.parse.urlsplit(url)
    if parts.username or parts.password:
        return None
    return f"{parts.scheme}://{parts.netloc}".lower()


def cookie_header_for(cfg, url):
    """token_v2 only for the API origin, file_token only for the file origins, nothing elsewhere."""
    origin = _origin_of(url)
    if origin is None:
        return None
    if origin == cfg.api_origin:
        return f"token_v2={cfg.token_v2}"
    if origin in cfg.file_origins:
        return f"file_token={cfg.file_token}"
    return None


def _check_url(url):
    parts = urllib.parse.urlsplit(url)
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS:
        return
    raise fail("insecure_url")


def _content_length(resp):
    try:
        return int(resp.headers.get("Content-Length"))
    except (TypeError, ValueError):
        return None


def _is_notion_json_error(body):
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return False
    return isinstance(data, dict) and ("name" in data or "errorId" in data)


def _client_data(body):
    """The clientData dict of a Notion JSON error body, or None."""
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    client = data.get("clientData") if isinstance(data, dict) else None
    return client if isinstance(client, dict) else None


def _positive(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def _export_rate_limit(client):
    """{limit, window, minutes} if clientData is Notion's workspace-export rate limit, else None."""
    if not client or client.get("type") != "export_space_rate_limited":
        return None
    seconds, limit, window = client.get("retryAfterSeconds"), client.get("windowLimit"), client.get("windowSeconds")
    return {
        "minutes": max(1, math.ceil(seconds / 60)) if _positive(seconds) else 60,
        "limit": int(limit) if _positive(limit) else 3,
        "window": max(1, round(window / 60)) if _positive(window) else 60,
    }


def _read_error_body(err):
    try:
        return err.read()
    except (OSError, http.client.HTTPException):
        return b""
    finally:
        err.close()


def _backoff(attempt, retry_after=None):
    if retry_after is not None:
        with contextlib.suppress(TypeError, ValueError):
            return min(max(int(retry_after), 0), 120)
    return 2 ** (attempt + 1)


def _write_error(err):
    return fail("disk_full") if err.errno == errno.ENOSPC else fail("write_failed")


def open_partial(path):
    """Opens the download target: created mode 0600, truncated if it exists."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    return os.fdopen(fd, "wb")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib copies every header (Cookie included) to a redirect's new host; follow redirects by hand.
    def redirect_request(self, *args, **kwargs):
        return None


class Http:
    def __init__(self, cfg, clock):
        self.cfg = cfg
        self.clock = clock
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)

    def _open(self, method, url, data=None, headers=None):
        _check_url(url)
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("User-Agent", self.cfg.user_agent)
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        cookie = cookie_header_for(self.cfg, url)
        if cookie:
            req.add_header("Cookie", cookie)
        return self.opener.open(req, timeout=self.cfg.http_timeout_s)

    def api_post(self, path, payload, headers=None, resend=True, login_check=False):
        """POST JSON to the API origin. resend=False: never repeat a request Notion may already have
        processed (only a 429 proves it wasn't). login_check: a JSON 401 means the cookie is bad;
        otherwise the same cookie already passed getSpaces, so a 401 is a permission problem."""
        url = self.cfg.api_origin + path
        data = json.dumps(payload).encode()
        kind = "network"
        for attempt in range(self.cfg.request_retries + 1):
            retry_after = None
            try:
                with self._open("POST", url, data, {"Content-Type": "application/json", **(headers or {})}) as resp:
                    body = resp.read()
            except urllib.error.HTTPError as err:
                body = _read_error_body(err)
                code = err.code
                if code == 401 and _is_notion_json_error(body):
                    raise (fail("auth") if login_check else fail("export_denied", code=code)) from None
                if code in (401, 403):
                    raise fail("blocked", code=code) from None
                if code == 429:
                    client = _client_data(body)
                    limit = _export_rate_limit(client)
                    if limit is not None:
                        # No retry now: once() records the reset time and the scheduler waits for it.
                        raise fail("export_rate_limited", retry_after_s=limit["minutes"] * 60, **limit) from None
                    kind = "rate_limited"
                    retry_after = err.headers.get("Retry-After") if err.headers else None
                    if retry_after is None and client and _positive(client.get("retryAfterSeconds")):
                        retry_after = math.ceil(client["retryAfterSeconds"])
                elif 500 <= code <= 599:
                    if not resend:
                        raise fail("server_error") from None
                    kind = "server_error"
                else:
                    raise fail("http_status", code=code) from None
            except (urllib.error.URLError, OSError, http.client.HTTPException):
                if not resend:
                    raise fail("network") from None
                kind = "network"
            else:
                try:
                    return json.loads(body)
                except (ValueError, UnicodeDecodeError):
                    raise fail("bad_response") from None
            if attempt < self.cfg.request_retries:
                self.clock.sleep(_backoff(attempt, retry_after))
        raise fail(kind)

    def download(self, url, partial):
        kind = "network"
        for attempt in range(self.cfg.request_retries + 1):
            retry_after = None
            try:
                return self._download_once(url, partial)
            except _Retryable as err:
                kind, retry_after = err.kind, err.retry_after
            except (urllib.error.URLError, OSError, http.client.HTTPException):
                kind = "network"
            if attempt < self.cfg.request_retries:
                self.clock.sleep(_backoff(attempt, retry_after))
        raise fail(kind)

    def _download_once(self, url, partial):
        current = url
        for _ in range(self.cfg.max_redirects + 1):
            try:
                resp = self._open("GET", current)
            except urllib.error.HTTPError as err:
                code, headers = err.code, err.headers
                err.close()
                if code in REDIRECT_CODES:
                    location = headers.get("Location") if headers else None
                    if not location:
                        raise fail("http_status", code=code) from None
                    current = urllib.parse.urljoin(current, location)
                    continue
                if code in (401, 403):
                    raise (fail("file_auth") if self._is_file_host(current) else fail("download_denied", code=code)) from None
                if code == 429:
                    raise _Retryable("rate_limited", headers.get("Retry-After") if headers else None) from None
                if 500 <= code <= 599:
                    raise _Retryable("server_error") from None
                raise fail("http_status", code=code) from None
            with resp:
                return self._save(resp, partial, self._is_file_host(current))
        raise fail("redirects")

    def _is_file_host(self, url):
        return _origin_of(url) in self.cfg.file_origins

    def _save(self, resp, partial, from_file_host):
        if (resp.headers.get("Content-Type") or "").lower().startswith("text/html"):
            # Notion's file host serves a login page when file_token is stale; elsewhere it's an error page
            raise fail("file_auth") if from_file_host else fail("download_denied", code=resp.status)
        expected = _content_length(resp)
        try:
            out = open_partial(partial)
        except OSError as err:
            raise _write_error(err) from None
        written = 0
        try:
            while True:
                chunk = resp.read(CHUNK)  # network errors propagate and are retried
                if not chunk:
                    break
                try:
                    out.write(chunk)
                except OSError as err:
                    raise _write_error(err) from None
                written += len(chunk)
            try:
                out.flush()
            except OSError as err:
                raise _write_error(err) from None
        finally:
            with contextlib.suppress(OSError):
                out.close()
        # HTTPResponse.read(n) returns short on a dropped connection instead of raising.
        if expected is not None and written != expected:
            raise _Retryable("truncated")
        return written


# --- Notion export flow -------------------------------------------------------------------------

def find_user_id(http, cfg):
    """getSpaces maps each user signed in with this token_v2 to their spaces; returns the one holding ours."""
    data = http.api_post("/api/v3/getSpaces", {}, login_check=True)
    if not isinstance(data, dict):
        raise fail("bad_response")
    understood = False
    for user_id, entry in data.items():
        spaces = entry.get("space") if isinstance(entry, dict) else None
        if not isinstance(spaces, dict) or not UUID_RE.fullmatch(user_id):
            continue  # not a user entry (the user ID goes into a header, so it must be a plain UUID)
        understood = True
        if cfg.space_id in spaces:
            return user_id
    raise fail("space_not_found" if understood else "bad_response")


def notion_headers(cfg, user_id):
    """The web app's routing headers for export calls (API origin only; never sent to the file host)."""
    return {"x-notion-space-id": cfg.space_id, "x-notion-active-user-header": user_id,
            "notion-audit-log-platform": "web"}


def export_request(cfg):
    return {
        "spaceId": cfg.space_id,
        "exportOptions": {
            "exportType": "markdown",
            "timeZone": cfg.tz,
            "locale": "en",
            "collectionViewExportType": "currentView",
            "includeContents": "everything",
        },
        "shouldExportComments": False,
    }


def enqueue_export(http, cfg, headers):
    data = http.api_post("/api/v3/enqueueExportSpace", export_request(cfg), headers, resend=False)
    key = data.get("outputKey") if isinstance(data, dict) else None
    if not isinstance(key, str) or not key:
        raise fail("bad_response")
    return key


def notification_log_request(cfg):
    return {"spaceId": cfg.space_id, "size": 20, "type": "unread_and_read", "variant": "no_grouping"}


def _activity_value(record):
    """The activity dict (the first with a string "type") down a record's nested "value"s, or None."""
    node = record
    for _ in range(6):
        if not isinstance(node, dict):
            return None
        if isinstance(node.get("type"), str):
            return node
        node = node.get("value")
    return None


def export_activities(data, cfg, since_ms):
    """This space's workspace-export activities that started after our request, newest first."""
    record_map = data.get("recordMap") if isinstance(data, dict) else None
    if not isinstance(record_map, dict):
        raise fail("bad_response")
    activities = record_map.get("activity", {})
    if not isinstance(activities, dict):
        raise fail("bad_response")
    found = []
    for record in activities.values():
        act = _activity_value(record)  # unreadable ones come back as {"role": "none"}: skipped
        if act is None or not act["type"].startswith("export-"):
            continue
        if act.get("space_id") != cfg.space_id or act.get("parent_table", "space") != "space":
            continue  # another workspace, or a single-page export
        try:
            start = int(act.get("start_time"))
        except (TypeError, ValueError):
            continue
        if start >= since_ms - EXPORT_SKEW_MS:
            found.append((start, act))
    return [act for _, act in sorted(found, key=lambda item: item[0], reverse=True)]


def _export_link(act):
    for edit in act.get("edits") or []:
        if isinstance(edit, dict) and isinstance(edit.get("link"), str) and edit["link"]:
            return edit["link"]
    return None


def wait_for_export(http, cfg, clock, since_ms, headers, log):
    start = clock.monotonic()
    deadline = start + cfg.export_timeout_min * 60
    delay = cfg.poll_interval_s
    while True:
        clock.sleep(delay)
        data = http.api_post("/api/v3/getNotificationLogV2", notification_log_request(cfg), headers)
        for act in export_activities(data, cfg, since_ms):
            if act["type"] == "export-completed":
                link = _export_link(act)
                if link is None:
                    raise fail("no_export_url")
                log(f"export ready after {(clock.monotonic() - start) / 60:.1f} min")  # never the link itself
                return link
            if "fail" in act["type"] or "error" in act["type"]:
                raise fail("task_failed")
        if clock.monotonic() >= deadline:
            raise fail("timeout", minutes=cfg.export_timeout_min)
        delay = min(delay * 1.5, cfg.poll_max_interval_s)


# --- validation and rotation --------------------------------------------------------------------

def _count_pages(names):
    return sum(1 for name in names if name.lower().endswith(".md"))


def validate_export(path, min_size):
    """Returns (size, pages). Checks the zip and any nested *.zip parts; raises Fail otherwise."""
    size = path.stat().st_size
    if size < min_size:
        raise fail("too_small", size=size)
    pages = 0
    try:
        with zipfile.ZipFile(path) as outer:
            if outer.testzip() is not None:
                raise fail("corrupt")
            names = outer.namelist()
            pages += _count_pages(names)
            for name in names:
                if not name.lower().endswith(".zip"):
                    continue
                with outer.open(name) as raw, zipfile.ZipFile(raw) as inner:
                    if inner.testzip() is not None:
                        raise fail("corrupt")
                    pages += _count_pages(inner.namelist())
    except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, OSError, ValueError, NotImplementedError):
        raise fail("corrupt") from None
    if pages == 0:
        raise fail("no_pages")
    return size, pages


def daily_name(day):
    return f"notion-{day.isoformat()}.zip"


def monthly_name(day):
    return f"notion-{day:%Y-%m}.zip"


def ensure_dirs(dest):
    daily, monthly = dest / "daily", dest / "monthly"
    for folder in (dest, daily, monthly):
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return daily, monthly


def remove_stale_partials(folders, log):
    for folder in folders:
        for stale in folder.glob("*.partial"):
            with contextlib.suppress(FileNotFoundError):
                stale.unlink()
                log(f"removed stale {stale.name}")


def newest_daily_before(daily_dir, day):
    cutoff = daily_name(day)
    names = [p.name for p in daily_dir.iterdir() if DAILY_RE.fullmatch(p.name) and p.name < cutoff]
    return daily_dir / max(names) if names else None


def ensure_monthly(final, monthly_dir, day):
    target = monthly_dir / monthly_name(day)
    if target.exists():
        return
    try:
        os.link(final, target)  # same inode: atomic and no extra space
        return
    except OSError:
        pass
    tmp = monthly_dir / (target.name + ".partial")
    try:
        with open(final, "rb") as src, open_partial(tmp) as dst:
            shutil.copyfileobj(src, dst, CHUNK)
        os.replace(tmp, target)
    except OSError as err:
        raise _write_error(err) from None
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


def prune(folder, pattern, keep, log):
    """Deletes all but the newest `keep` files whose names match `pattern`; returns how many remain."""
    names = sorted(p.name for p in folder.iterdir() if pattern.fullmatch(p.name) and p.is_file())
    for name in names[:-keep]:
        (folder / name).unlink()
        log(f"pruned {folder.name}/{name}")
    return min(len(names), keep)


def run_backup(cfg, clock, log):
    daily_dir, monthly_dir = ensure_dirs(cfg.dest)
    remove_stale_partials((daily_dir, monthly_dir), log)
    today = clock.now(cfg.tz).date()
    final = daily_dir / daily_name(today)
    partial = daily_dir / (final.name + ".partial")
    http = Http(cfg, clock)
    try:
        headers = notion_headers(cfg, find_user_id(http, cfg))
        since_ms = int(clock.now("UTC").timestamp() * 1000)
        enqueue_export(http, cfg, headers)  # its outputKey isn't used: workspace exports report by notification
        log("export queued; waiting for Notion's export-completed notification")
        url = wait_for_export(http, cfg, clock, since_ms, headers, log)
        log("export ready; downloading")
        http.download(url, partial)
        size, pages = validate_export(partial, cfg.min_size_bytes)
        previous = newest_daily_before(daily_dir, today)
        previous_size = previous.stat().st_size if previous else None
        os.replace(partial, final)
    finally:
        with contextlib.suppress(FileNotFoundError):
            partial.unlink()
    log(f"saved daily/{final.name}: {size} bytes, {pages} pages")
    if previous_size and size < previous_size * cfg.shrink_ratio:
        raise fail("shrank")  # keep the export, but no monthly snapshot and no pruning today
    ensure_monthly(final, monthly_dir, today)
    kept_daily = prune(daily_dir, DAILY_RE, cfg.keep_daily, log)
    kept_monthly = prune(monthly_dir, MONTHLY_RE, cfg.keep_monthly, log)
    return Result(final, size, pages, kept_daily, kept_monthly)


# --- state, lock, pings -------------------------------------------------------------------------

def load_state(dest):
    try:
        state = json.loads((dest / "state.json").read_text())
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def save_state(dest, state):
    tmp = dest / "state.json.tmp"
    with contextlib.suppress(FileNotFoundError):
        tmp.unlink()
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        json.dump(state, out)
    os.replace(tmp, dest / "state.json")


def try_lock(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def ping(hc_url, clock, log, kind, body=""):
    body = log.redact(body)
    shown = f"healthchecks {kind}" + (f": {body}" if body else "")
    if not hc_url:
        log(f"{shown} (dry run)")
        return
    url = hc_url + {"start": "/start", "success": "", "fail": "/fail"}[kind]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for attempt in range(3):
        req = urllib.request.Request(url, data=body.encode()[:10000], method="POST",
                                     headers={"User-Agent": USER_AGENT})
        try:
            with opener.open(req, timeout=10):
                pass
            log(shown)
            return
        except (urllib.error.URLError, OSError, http.client.HTTPException):
            if attempt < 2:
                clock.sleep(2 * (attempt + 1))
    log(f"{shown} (PING FAILED)")


def once(cfg, clock, log):
    """One backup now. Records the attempt and result in state.json; returns an exit code."""
    try:
        ensure_dirs(cfg.dest)
    except OSError as err:
        log(f"cannot create {cfg.dest}: {err.strerror}")
        ping(cfg.hc_url, clock, log, "fail", REASONS["write_failed"])
        return EXIT_FAILED
    lock = try_lock(cfg.dest / ".lock")
    if lock is None:
        log("another backup run holds the lock; exiting")
        return EXIT_LOCKED
    try:
        now = clock.now(cfg.tz)
        today = now.date().isoformat()
        state = load_state(cfg.dest)
        attempts = state.get("attempts")
        if state.get("date") != today or not isinstance(attempts, int):
            state, attempts = {"date": today}, 0
        state.pop("not_before_utc", None)
        state.update(attempts=attempts + 1, last_attempt_utc=now.astimezone(timezone.utc).isoformat(),
                     last_kind="running")
        save_state(cfg.dest, state)
        ping(cfg.hc_url, clock, log, "start")
        try:
            result = run_backup(cfg, clock, log)
        except Fail as err:
            state["last_kind"] = err.kind
            if err.retry_after_s:
                wait = min(timedelta(seconds=err.retry_after_s), EXPORT_LIMIT_WAIT_CAP)
                state["not_before_utc"] = (clock.now("UTC") + wait).isoformat()
            save_state(cfg.dest, state)
            log(f"backup failed: {err.reason}")
            ping(cfg.hc_url, clock, log, "fail", err.reason)
            return EXIT_FAILED
        except Exception:
            log("unexpected error:\n" + traceback.format_exc())
            state["last_kind"] = "unexpected"
            save_state(cfg.dest, state)
            ping(cfg.hc_url, clock, log, "fail", REASONS["unexpected"])
            return EXIT_FAILED
        state["last_kind"] = "ok"
        save_state(cfg.dest, state)
        message = (f"ok: {result.size / 1e6:.1f} MB, {result.pages} pages; "
                   f"keeping {result.kept_daily} daily, {result.kept_monthly} monthly")
        log(message)
        ping(cfg.hc_url, clock, log, "success", message)
        return EXIT_OK
    finally:
        os.close(lock)


# --- scheduler ----------------------------------------------------------------------------------

def _parse_utc(value):
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else None


def should_run(cfg, now, state, today_done):
    """Whether the loop should start a run now (`now` is aware, in cfg.tz)."""
    if today_done or now.time() < cfg.run_at:
        return False
    if not isinstance(state, dict):
        return True
    not_before = _parse_utc(state.get("not_before_utc"))
    if not_before and now < not_before <= now + EXPORT_LIMIT_WAIT_CAP:
        return False  # Notion's export limit hasn't reset yet (this can carry into the next day)
    if state.get("date") != now.date().isoformat():
        return True
    attempts = state.get("attempts")
    if isinstance(attempts, int) and attempts >= cfg.max_attempts:
        return False
    if state.get("last_kind") in DAY_STOPPING_KINDS:
        return False
    last = _parse_utc(state.get("last_attempt_utc"))
    if last and now - last < timedelta(minutes=cfg.attempt_spacing_min):
        return False
    return True


def next_attempt(cfg, now):
    """When the loop will next start a run, found by stepping should_run forward a minute at a time
    (in UTC, so DST changes don't matter) for up to two days; None if nothing is due by then."""
    state = load_state(cfg.dest)
    zone = ZoneInfo(cfg.tz)
    start = now.astimezone(timezone.utc)
    done = {}
    for minute in range(2 * 24 * 60 + 1):
        t = (start + timedelta(minutes=minute)).astimezone(zone)
        if t.date() not in done:
            done[t.date()] = (cfg.dest / "daily" / daily_name(t.date())).exists()
        if should_run(cfg, t, state, today_done=done[t.date()]):
            return t
    return None


def _when(t):
    return t.isoformat(timespec="minutes") if t else "not within two days"


def loop(cfg, clock, spawn, log, max_iterations=None):
    now = clock.now(cfg.tz)
    log(f"notion-backup loop: TZ={cfg.tz}, daily at {cfg.run_at:%H:%M}, next attempt {_when(next_attempt(cfg, now))}")
    iteration = 0
    while max_iterations is None or iteration < max_iterations:
        now = clock.now(cfg.tz)
        today_done = (cfg.dest / "daily" / daily_name(now.date())).exists()
        if should_run(cfg, now, load_state(cfg.dest), today_done=today_done):
            log("starting backup run")
            code = spawn()
            log(f"backup run exited with {code}; next attempt {_when(next_attempt(cfg, clock.now(cfg.tz)))}")
        clock.sleep(cfg.check_interval_s)
        iteration += 1
    return EXIT_OK


_child = None


def run_child(cmd, limit_s, log):
    """Runs one backup as a subprocess, killing it after limit_s seconds."""
    global _child
    proc = subprocess.Popen(cmd)
    _child = proc
    try:
        return proc.wait(timeout=limit_s)
    except subprocess.TimeoutExpired:
        log("backup run exceeded its hard time limit; stopping it")
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        return EXIT_KILLED
    finally:
        _child = None


def make_spawn(cfg, clock, log, cmd):
    """The loop's run starter: one `once` subprocess under the hard time limit; a killed run pings /fail."""
    def spawn():
        code = run_child(cmd, cfg.run_hard_limit_min * 60, log)
        if code == EXIT_KILLED:
            ping(cfg.hc_url, clock, log, "fail", REASONS["killed"])
        return code
    return spawn


def _forward_sigterm(signum, _frame):
    # PID 1 in the container: docker stop signals only us, so pass it on to a running backup.
    child = _child
    if child is not None and child.poll() is None:
        child.send_signal(signal.SIGTERM)
        try:
            child.wait(timeout=8)
        except subprocess.TimeoutExpired:
            child.kill()
    raise SystemExit(128 + signum)


def _exit_on_sigterm(signum, _frame):
    raise SystemExit(128 + signum)  # unwinds through run_backup's cleanup of the .partial


# --- entry point --------------------------------------------------------------------------------

def main(argv=None, environ=None, clock=None):
    argv = sys.argv if argv is None else argv
    environ = os.environ if environ is None else environ
    clock = clock or Clock()
    mode = argv[1] if len(argv) > 1 else ""
    if mode not in ("once", "loop"):
        print("usage: notion_backup.py once|loop", file=sys.stderr)
        return EXIT_USAGE

    try:
        cfg = load_config(environ)
    except ConfigError as err:
        log = Logger(stream=sys.stderr)
        log(f"config error: {err}")
        ping(environ.get("HC_PING_URL_NOTION", "").strip().rstrip("/"), clock, log, "fail", err.reason)
        if mode == "loop":
            clock.sleep(3600)  # don't crash-loop; Docker restarts us after an hour
        return EXIT_CONFIG

    log = Logger(secrets=[cfg.token_v2, cfg.file_token])
    if mode == "once":
        signal.signal(signal.SIGTERM, _exit_on_sigterm)
        return once(cfg, clock, log)

    signal.signal(signal.SIGTERM, _forward_sigterm)
    spawn = make_spawn(cfg, clock, log, [sys.executable, os.path.abspath(__file__), "once"])
    return loop(cfg, clock, spawn, log)


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
