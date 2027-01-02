# Spec: Automated Notion backup to the NAS

Status: **Approved (2027-01-01). v4 after Fable review rounds 1–2; v5 after the live spike (same day): Notion's export flow changed, see Export flow and the decision log**

## Purpose and user problem

Notion holds notes and docs that exist only in Notion's cloud. Notion's own safety nets (trash kept 30 days, page history of 7–90 days depending on plan) don't cover losses noticed late, silent corruption, or losing access to the account. The goal is a recurring, unattended copy of the whole workspace on the NAS, with an alert when it stops working.

## Success criteria

- A full workspace export (Markdown & CSV, including files and media) lands on the NAS every day without manual steps, including a catch-up run if the NAS was off at the scheduled time
- Retention is 30 daily exports plus monthly snapshots (default 12), both configurable, and pruning never runs unless the new export succeeded and passed validation
- A failure (expired cookie, Notion API change, NAS full, bad config, job not running) triggers a Healthchecks.io alert within about 1 day, with a fixed-text reason in the ping body
- A restore test passes: copy an export out of the container, unzip it (twice if it's zip-inside-zip), then open several pages and one database CSV
- The Notion cookies exist only in a dedicated secrets file, mounted into the backup container alone. They never appear in git, `.env`, `docker inspect`, logs, ping bodies or test fixtures, and are only ever sent to Notion hosts
- No third-party code handles the Notion cookie: our own script, Python standard library only, on the official Python image pinned by digest

## Scope and constraints

- One Notion workspace
- Runs on the NAS as a Compose service `notion-backup` (container `notion_backup`) in a new `compose/notion.yml`, with a `notion` stack in the Makefile, following existing patterns (`name: photostack`, `photo_net`, `.env` via `--env-file`)
- Export method: Notion's internal workspace export (the same zip as Settings → Export), authenticated with the browser session cookies `token_v2` (API host) and `file_token` (file host)
- Format: Markdown & CSV, files and subpages included
- Schedule: daily at 03:30 local time (after Immich's 02:00 DB dump), with catch-up (see Scheduling)
- Destination: `/volume1/photos/backups/notion/` (the script creates the subfolders)
  - `daily/notion-YYYY-MM-DD.zip`: keep the newest `NOTION_KEEP_DAILY` (default 30)
  - `monthly/notion-YYYY-MM.zip`: created when this month's snapshot doesn't exist yet and today's export is good (passed validation and the shrink guard); keep the newest `NOTION_KEEP_MONTHLY` (default 12)
  - `state.json` (attempt tracking) and `.lock` (run lock)
- Alerts: a new Healthchecks.io check `notion-backup` (period 1 day, grace 3 h). The job pings `/start`, then success (with size and page count) or `/fail` with a reason. An empty `HC_PING_URL_NOTION` means dry run (logs only), as in `heartbeat.sh`
- Every NAS command is logged in the ops log (why, result, lesson)

## Technical considerations

### Decided: our own script, not a third-party tool

- The cookie gives full access to the Notion account. Only our own code (in git, reviewed) handles it
- Standard library only (`urllib`, `json`, `zipfile`, `zoneinfo`, `fcntl`): no pip packages, so no PyPI supply chain
- The fragile part, Notion's undocumented export endpoint, is the same for every tool. When ours breaks, the alert fires and we read the fix from open-source tools without running their code. (Research 2027-01-01: `jckleiner/notion-backup` was archived in Dec 2025 and `darobin/notion-backup` says it is unmaintained)
- Base image: official `python:3.13-alpine` **pinned by digest** (the multi-arch index digest, resolved on the Mac and committed), with `com.centurylinklabs.watchtower.enable: "false"` (the same treatment as the databases). This also stops Watchtower recreating the container mid-export. A notify-only Diun entry announces new `3.13.x-alpine` tags so the pin doesn't go stale silently; the README documents the bump
- The script is mounted read-only from the repo, not baked into an image

### Secrets

- `notion.env` in the repo root on the NAS (gitignored, mode 600) holds `NOTION_TOKEN_V2` and `NOTION_FILE_TOKEN`. It's bind-mounted read-only at `/run/secrets/notion.env` into `notion-backup` only (long-form bind with `create_host_path: false`, so a missing file makes `up` fail instead of Docker creating a directory), and the script parses it
- Why not `.env`: `compose/immich.yml` uses `env_file: .env`, so everything in `.env` is injected into `immich_server` and `immich_machine_learning`, and a cookie refresh would recreate both Immich containers. A file mount also keeps the values out of `docker inspect` (readable by `watchtower` and `uptime_kuma` through the Docker socket)
- Non-secret settings stay in `.env`: `NOTION_SPACE_ID`, `NOTION_BACKUP_LOCATION`, `NOTION_KEEP_DAILY`, `NOTION_KEEP_MONTHLY`, `HC_PING_URL_NOTION` (like the existing `HC_PING_URL_*`)
- Cookie routing: `token_v2` is sent only to the API origin and `file_token` only to the file origin (exact scheme, host and port match). Redirects are followed manually, at most 5 (auto-redirects disabled, because `urllib` copies the `Cookie` header to a redirect's new host)
- URLs must be https. Plain http is allowed only for hard-coded loopback hosts (`127.0.0.1`, `localhost`, `::1`), which the tests use; there's no general override. A non-https `exportURL` is refused. An https `exportURL` off the allowlist is fetched without cookies (it may be a presigned URL)
- Ping bodies and logs are built from fixed reason strings plus numbers, never raw exception text, response bodies or URLs. As a second layer, the logger redacts the cookie values
- Test fixtures are hand-written with placeholder IDs and URLs (the repo is public). The live spike records nothing into the repo
- Verification uses `docker compose ... config --quiet`, never plain `config` (it prints interpolated values)

### Export flow (as Notion's web app does it, checked 2027-01-01)

The old `enqueueTask`/`exportSpace` + `getTasks` flow that the open-source tools use no longer works: the task reports `success` within seconds with no status, no `exportURL` and no notification. The flow below comes from a masked capture of the web app exporting one page (`enqueueExportBlock`), adapted to the workspace endpoint, and was confirmed live on 2027-01-01: a 533 MB workspace export (102 pages, private pages included) was ready about 15 minutes after the request.

API origin `https://app.notion.com` (where the web app and its cookies now live; `www.notion.so` also accepted `token_v2` for `getSpaces`), cookie `token_v2`:
1. `POST /api/v3/getSpaces` with `{}`: maps each user signed in with this `token_v2` to their spaces. The user whose spaces hold `NOTION_SPACE_ID` is the active user; none means "space not found" (stops for the day)
2. `POST /api/v3/enqueueExportSpace` with `{"spaceId", "exportOptions": {"exportType": "markdown", "timeZone": <TZ>, "locale": "en", "collectionViewExportType": "currentView", "includeContents": "everything"}, "shouldExportComments": false}`. Response: `{"outputKey"}` (checked, not used: unlike a page export, a workspace export never shows up as a `task_output` record)
3. Poll `POST /api/v3/getNotificationLogV2` with `{"spaceId", "size": 20, "type": "unread_and_read", "variant": "no_grouping"}` and backoff (5 s rising to 30 s). The export is ready when an activity (`recordMap.activity[*].value.value`) has `type: "export-completed"`, `space_id` and `parent_table: "space"` (not a page export), and a `start_time` (its completion time, epoch ms) no earlier than our request minus 30 s; the newest such one wins, and its `edits[0].link` is the download URL. Unreadable activities (`role: "none"`) are skipped. An `export-…fail…`/`…error…` activity fails the run. Nothing by `NOTION_EXPORT_TIMEOUT_MIN` (default 60) is "export not ready after N min". The log says how long it took, never the link
4. Download the link (file host `https://file.notion.com`, also `file.notion.so` allowed; cookie `file_token`; seen live: a direct 200 `application/zip` with `Content-Length`), streamed in 1 MiB chunks to `daily/notion-YYYY-MM-DD.zip.partial`, checking bytes received against `Content-Length` when present (when absent, zip validation is the check)
- Steps 2 and 3 carry the web app's headers `x-notion-space-id`, `x-notion-active-user-header` (the user from step 1) and `notion-audit-log-platform: web`. Notion headers never go to the file host
- **Rate limit:** Notion allows each user 3 workspace exports an hour and 5 in any 24 hours (the daily limit showed up when the container first started). Both answer `429` with `clientData.type: export_space_rate_limited`, `retryAfterSeconds`, `windowLimit` and `windowSeconds`. That fails the attempt at once with "Notion's export limit reached (3 per 60 min): it resets in N min" (or 5 per 1440 min), with no per-request retries. The run records when the limit resets (capped at 24 hours), and the scheduler waits for that as well as the usual 60 minutes, even into the next day. Manual runs count against the same limits
- Explicit `User-Agent`. Every request has a 60 s socket timeout. Per-request retries (3, with backoff) for network errors, 5xx and other 429s (honoring `Retry-After` or `clientData.retryAfterSeconds`, capped); never retry 401/403
- **`enqueueExportSpace` is never re-sent** once Notion may have processed it: a 5xx or a dropped reply fails the attempt (the scheduler's 60-minute spacing retries), because each accepted send starts another export and uses one of the 3 hourly slots. Only a 429 (certainly not processed) is retried
- A JSON 401 means a bad `token_v2` only on `getSpaces`; on the export calls (the same cookie just passed `getSpaces`) it's "Notion refused the export (HTTP 401)", with normal retries
- `getSpaces` keys must be plain UUIDs to be used as the user ID (it goes into a header); `NOTION_SPACE_ID` is normalized (lowercase, dashed) and must be 32 hex digits

### Validation and rotation

- The `.partial` file lives in `daily/` (same filesystem, so the rename is atomic and the export doesn't sit in RAM)
- Valid means: `zipfile` integrity test passes; if the zip holds nested `*.zip` parts (Notion does this for larger exports), each part passes too; at least one `.md` across all levels; size above a minimum (`NOTION_MIN_SIZE_KB`, default 1)
- **Shrink guard:** if the new export is less than half the size of the newest previous daily, keep it but skip the monthly snapshot and pruning, and ping `/fail` ("export shrank by more than 50%: check Notion for mass deletion"). The next day compares against this smaller copy, so the alert fires once and pruning resumes; the monthly snapshots still hold the larger copies
- Monthly snapshot: `os.link` the daily into `monthly/` (atomic, no extra space), falling back to copy-to-`.partial` then rename
- Pruning matches only `^notion-\d{4}-\d{2}-\d{2}\.zip$` in `daily/` and `^notion-\d{4}-\d{2}\.zip$` in `monthly/`, sorted by the date in the name. Keep counts below 1 or non-numeric are rejected at startup
- Stale `*.partial` files are deleted at the start of each run. `ENOSPC` maps to "NAS disk full"

### Failure reasons (fixed strings, each with a test)

- Stops retries for the rest of the local day (a human must refresh a cookie; the next day tries again, and a same-day retry is a manual `once`):
  - API 401 with Notion's JSON error: "auth failed: refresh NOTION_TOKEN_V2 in notion.env"
  - Download 401/403 or an HTML body from Notion's file host: "file download denied: refresh NOTION_FILE_TOKEN in notion.env" (from any other host, such as a presigned redirect target, it's "export download refused (HTTP N) by a host other than Notion's file host", with normal retries)
  - `getSpaces` doesn't list `NOTION_SPACE_ID`: "NOTION_SPACE_ID not found for this login: check it in .env"
- Keep the normal 3 attempts a day:
  - Other API 401/403 (for example, a Cloudflare block): "blocked by Notion (HTTP 403)"
  - Notion's export rate limit (no per-request retries); other 429s, 5xx or network errors after retries; unexpected HTTP status
  - Notion refused the export; export not ready in time; an export failure activity; `export-completed` with no link; non-https `exportURL`; too many redirects; export timeout; run exceeded its hard limit
  - Truncated download; invalid zip; no pages found; too small; disk full; could not write; export shrank
  - Unexpected exception: "unexpected error (see container logs)", with the traceback only in the container log, with secrets redacted
- Before a run can start: "secrets file missing or unreadable"; "config error (see container logs)". These are pinged too (the ping URL comes from the environment, not the secrets file)

### Scheduling

- `loop` mode, time zone from `TZ` via `zoneinfo` (startup fails loudly if it doesn't resolve). It logs the zone and the next attempt, with UTC offset, at startup and after each run
- Every 60 s the loop checks the wall clock. It starts a run when all hold:
  - local time is at or after 03:30
  - `daily/notion-<today>.zip` doesn't exist
  - fewer than 3 attempts today, the last one at least 60 minutes ago, and today's last failure wasn't a cookie failure or a missing space
  - Notion's export limit has reset, if the last run was refused by it (the time that run recorded, which can be the next day; a time more than 24 hours ahead is ignored)
- This covers catch-up after the NAS was off, DST changes (no long sleeps, no double runs) and restarts (no re-run once today's file exists)
- State: `once` records the attempt at the start of a run (after taking the lock) and the result at the end, written atomically (temp file, then rename). A missing or corrupt `state.json` counts as empty. Startup never clears state, so a crash-restart loop can't bypass the attempt cap
- Each run is a subprocess (`python /scripts/notion_backup.py once`), so script updates apply on the next run without a restart. The loop kills a run that exceeds a hard limit (`NOTION_RUN_HARD_LIMIT_MIN`, default 120)
- `once` takes an `fcntl.flock` lock on `.lock`. If it's busy, `once` exits with a distinct code, without pinging or counting an attempt. A manual run (`docker exec notion_backup python /scripts/notion_backup.py once`) skips the schedule checks but still records its result
- Signals: the loop is PID 1, so it installs a SIGTERM handler that forwards the signal to a running child, waits briefly and exits. In `once`, SIGTERM deletes the `.partial` and exits. The unanswered `/start` makes Healthchecks alert if no catch-up succeeds
- Config errors in `loop` mode: ping `/fail`, log, sleep an hour, then exit (Docker restarts it), so a bad config doesn't crash-loop
- `now()`, `monotonic()` and `sleep()` are injected, so scheduling and timeout tests don't really sleep

### Container

- `entrypoint: ["python", "/scripts/notion_backup.py"]`, `command: ["loop"]`, `PYTHONUNBUFFERED=1` in the environment (covers the child and `docker exec`)
- `read_only: true`, `cap_drop: [ALL]`, `cap_add: [DAC_OVERRIDE]`, `security_opt: [no-new-privileges:true]`, tmpfs `/tmp`, `restart: unless-stopped`, `TZ` set
- `user: "0:0"` with only `DAC_OVERRIDE` added back: without it, root can't read the NAS user's mode-600 `notion.env` or write a folder the NAS user created. A UGOS lesson in the ops log is that File Manager can reset share permissions and lock out non-root containers, so running as the NAS user isn't robust. Step 6 verifies this on the NAS with the real user, capabilities and mounts
- `umask 077`: exports and folders are 0600/0700 and owned by root (the export is the whole workspace, and this share has inherited 777 before). Restores copy an export out with `docker cp`
- Mounts: the script folder (read-only), `notion.env` (read-only) and the destination folder (read-write)

### Other

- **Cookie lifetime:** `token_v2` lasts about a year unless you log out of that browser session. Tip: get it from a dedicated browser profile you never log out of. README documents the refresh: edit `notion.env`, then `docker restart notion_backup` (a single-file bind mount keeps the old file if an editor replaces it)
- **Notion's internal API can change without notice.** The failure alert covers this; the fallback is the manual export
- **Notion email and inbox:** each export sends a "your export is ready" email (confirmed on the first export) and adds an "export completed" notification to the Notion inbox. README suggests a mail filter; the script leaves the inbox alone, so it only ever reads from Notion
- **Healthchecks alerts** show the check name; the reason is in the check's event log (README says so)
- **Python versions:** the Mac has 3.15, the container 3.13. Tests run locally and inside the pinned image on the NAS

## Out of scope

- Off-site copies (consistent with the maintenance spec; the NAS copy is the second copy, Notion itself the first)
- Restoring back into Notion, or any import tooling
- The official Notion API integration
- HTML or PDF exports
- More than one workspace

## Files to change

- `scripts/notion_backup.py` (new): config and secrets loading, Notion client (routing, retries, redirects), validation, rotation, state, lock, pinging; `once` and `loop` modes; `__main__` guard
- `scripts/tests/test_notion_backup.py` (new): `unittest` with fake Notion API, file host, "other" host and Healthchecks servers in threads, temp directories, injected clock. Cases: success (flat and nested zip); call order `getSpaces` → `enqueueExportSpace` → `getNotificationLogV2`; request payloads match the fixtures; web-app headers on export calls and never on the file host; active user picked from `getSpaces`; cookie routing; enqueue 401 (JSON) and 401/403 (not JSON); download 401/403/HTML; 429 with `Retry-After`; 5xx retries then success; network failure; `getSpaces` 401, space missing, non-user entries skipped, malformed reply; export rate limit (no retry, wait in the reason); export failure; no `exportURL`; non-https `exportURL`; only a new workspace export of this space counts (older, page, other-space and unreadable activities skipped), newest wins, odd records skipped, single nesting understood; timeout; truncated body; invalid zip; no pages; too small; disk full; shrink guard (and recovery next day); redirect to another host carries no cookie; off-allowlist `exportURL` gets no cookie; too many redirects; daily pruning; monthly created on the first good day (including when the 1st failed) and not twice; monthly copy fallback; monthly pruning; nothing pruned after a failure; stray files never pruned; invalid keep counts; stale `.partial` cleanup; partial removed on interrupt; lock contention (no ping, no attempt); corrupt state; config errors (secrets file missing, bad TZ, http origin); scheduler decisions (before 03:30, catch-up, attempts and spacing, cookie-failure stop for the day only, today already done); simulated days across spring-forward, fall-back and the year boundary; sentinel secrets never appear in stdout, stderr, ping bodies or the unexpected-error path
- `scripts/tests/fixtures/notion/` (new): hand-written request and response shapes with placeholder values
- `compose/notion.yml` (new): the service described above
- `compose/diun/images.yml`: notify-only entry for new `python:3.13.x-alpine` tags
- `Makefile`: `notion` in `.PHONY`, `STACK_TARGETS` and the `@true` rule; `COMPOSE_FILES_notion`; added to `COMPOSE_FILES_all`
- `.env.example`: the non-secret settings, with comments
- `notion.env.example` (new): placeholders for the two cookies and how to get them
- `.gitignore`: `notion.env`
- `README.md`: a Notion backup section (what it does, getting and refreshing cookies, manual run, restore with `docker cp` including nested zips, the Notion email, where the failure reason shows, bumping the pinned image), service tables, diagram, directory tree (`backups/notion/{daily,monthly}`), and the config-backup routine now including `notion.env`
- `RUNBOOK-rebuild-volume2.md`: back up `notion.env` (mode 600) alongside `.env`, and restore it before the first `up`
- This spec (TODOs and decision log), and the ops log for NAS steps

## Risks

- **Undocumented API changes:** caught by the failure alert; the manual export is the fallback
- **Secret leaks:** the secrets file, cookie routing, fixed-string reasons, redaction, placeholder fixtures and sentinel tests described above, plus a pre-commit grep for the real space ID, user ID, `signature=` and the cookie values
- **NAS permissions:** `DAC_OVERRIDE` is expected to be enough; step 6 checks it
- **Disk full or partial writes:** `.partial`, validation and "never prune on failure" mean a bad download never replaces a good one
- **Timing collisions:** Watchtower no longer touches this container; 03:30 avoids Immich's 02:00 dump
- **Merge overlap with `phase-9-public-access`:** both branches edit the Makefile stack lists and `.env.example`. Whichever merges second resolves small conflicts

## Verification

- `python3 -m unittest discover -s scripts/tests -p 'test_*.py'` passes locally, and `sh scripts/tests/test_heartbeat.sh` still passes
- The same tests pass inside the pinned `python:3.13-alpine` image on the NAS
- `docker compose ... config --quiet` validates the new stack
- On the NAS: one manual run, then check the zip (permissions 0600), the Healthchecks ping and the restore test
- Deliberate failure: a wrong `token_v2` produces a `/fail` alert with the auth reason on your phone, then the real cookie is restored
- The next scheduled 03:30 run pings successfully

## Plan

Work happens on the `notion-backup` branch (worktree off `main`).

- [x] 1. Research: how open-source tools build the `exportSpace` payload and handle the download (source only, nothing run)
- [x] 2. Tests first: `scripts/tests/test_notion_backup.py` and fixtures; confirm they fail (88 tests; failed on the missing module)
- [x] 3. `scripts/notion_backup.py` until the tests pass (88/88 in 3.5 s; four deliberate breaks of safety properties each caught)
- [x] 4. `compose/notion.yml` (pinned `python:3.13.18-alpine@sha256:2dafa4c9…`, resolved on the Mac), Diun entry, Makefile, `.env.example`, `notion.env.example`, `.gitignore`, README, runbook
- [x] 5. Live spike (needs your cookies in a `notion.env` on the Mac): one `once` run into a scratch folder outside the repo. Any recording of raw responses uses a throwaway snippet in that scratch folder. Adjust code and the hand-written fixtures to the real shapes; grep gate before committing
  - [x] Cookies and space ID found (one space); `token_v2` accepted by `app.notion.com` and `www.notion.so`
  - [x] Old flow confirmed dead; new flow taken from a masked Safari capture of a page export; code, fixtures and tests switched to it (102 tests pass)
  - [x] Live workspace export: accepted; no `task_output` record, but an `export-completed` activity in `getNotificationLogV2` after about 15 min; downloaded with the script's own code from `file.notion.com` (533 MB, valid zip, 102 pages, private pages included); code, fixtures and tests switched to the notification flow
- [x] 6. NAS: create the Healthchecks.io check, `mkdir` the destination, copy `notion.env` (mode 600) and delete the Mac copy, run the tests in the pinned image, check root with only `DAC_OVERRIDE` can read the secrets and write the destination, `make notion up`, manual run, permissions check, restore test via `docker cp`
  - [x] Healthchecks.io check `notion-backup` created; `NOTION_SPACE_ID` and `HC_PING_URL_NOTION` added to the NAS `.env` (backed up first)
  - [x] Destination created (`reem`, mode 700); `notion.env` copied, mode 600 (inherited ACLs had made it 777), plus a copy in `backups/config/`
  - [x] Tests in the pinned image on the NAS: Python 3.13.18, 102 OK
  - [x] With the real Compose settings: root with only `DAC_OVERRIDE` reads the secrets and writes the destination; root filesystem read-only
  - [x] First real run on the NAS (`docker compose run … once` from the temporary worktree): ready after 15.7 min, `daily/notion-2027-01-01.zip` 532.8 MB with 102 pages, Healthchecks success; zips root-owned 0600, folders 0700; the monthly snapshot is a hard link; the log has no link, cookie or space ID
  - [x] Merged to `main` and pushed; `make notion up` (its catch-up attempt hit Notion's daily limit, see the decision log); restore test via `docker cp` (102 pages, 4 CSVs, 112 attachments); Mac copy of `notion.env` deleted after its hash matched the NAS copy; NAS worktree and its branch removed
- [x] 7. Deliberate failure test (wrong cookie leads to a `/fail` alert), then restore: done from a separate wrong secrets file (nothing to restore); `auth` reason, `/start` then `/fail` received; the phone alert arrived
- [ ] 8. Confirm the next scheduled run (2027-01-03 03:30; today's attempts are blocked by the daily limit); ops log entries
- [x] 9. Scheduler fix (approved 2027-01-02): after an export-limit refusal, wait for Notion's reset time instead of retrying hourly; log the real next attempt at startup and after each run (140 tests; four deliberate breaks each caught)

## Decision log

- 2027-01-01: Automated and recurring; cookie-based full export; Markdown & CSV; job pings Healthchecks directly
- 2027-01-01: Retention of 30 daily plus monthly snapshots (storage is not a concern when pruning is in place); both counts configurable, monthly default 12
- 2027-01-01: Our own stdlib-only script, not a third-party tool, because of the supply chain risk to a cookie with full account access
- 2027-01-01: One workspace
- 2027-01-01: User asked for a Fable (high effort) review, then to proceed
- 2027-01-01 (review round 1): cookies in a separate `notion.env`, not `.env` (Immich loads `.env`); image pinned by digest and excluded from Watchtower; cookie routing with manual redirects; catch-up scheduler with an attempt cap; nested-zip validation; shrink guard; run as root with capabilities dropped
- 2027-01-01 (implementation): the container stays off `photo_net` (it only talks to Notion and Healthchecks.io); `NOTION_SPACE_ID` is optional in Compose so a missing value can't break `make all up` (the script reports it as a config error and pings `/fail`); the destination mount also uses `create_host_path: false`
- 2027-01-01 (review round 2): `cap_add: [DAC_OVERRIDE]`; restores via `docker cp`; hand-written fixtures (public repo); cookie failures stop retries for the day only, and startup never clears state; SIGTERM forwarding and a hard run limit; `create_host_path: false` for the secrets mount; digest resolved on the Mac plus a Diun reminder; http only for loopback
- 2027-01-01 (live spike): Notion's old export flow is dead; switched to the web app's flow (`getSpaces` → `enqueueExportSpace` → poll `task_output` via `syncRecordValuesMain` → download from `file.notion.com`), with the web app's routing headers; API origin `app.notion.com`, file origins `file.notion.com` and `file.notion.so`; Notion's 3-exports-an-hour limit fails an attempt at once (no retries); a space missing from the login stops attempts for the day
- 2027-01-01 (code review, Fable high): enqueue never re-sent after it may have been processed (duplicate exports would use up the hourly limit); `file_auth` only for replies from Notion's file host; a JSON 401 after `getSpaces` is `export_denied`, not a cookie failure; "never started" vs "still in progress" timeouts and sanitized status logging; failed lifecycles; tolerant `task_output` nesting and `bad_response` for malformed replies; space ID normalized and UUID-checked, user ID UUID-checked; rate-limit reason from `windowLimit`/`windowSeconds`; Compose passes `NOTION_RUN_AT`, `NOTION_EXPORT_TIMEOUT_MIN`, `NOTION_RUN_HARD_LIMIT_MIN`, `NOTION_MIN_SIZE_KB`. Not changed: no extra spacing after a rate-limited attempt (the window is sliding: the oldest export in it started before the attempt, so a slot frees within 60 minutes of the attempt); resuming a timed-out export waits until real export durations are known
- 2027-01-01 (live workspace export): workspace exports report through an `export-completed` activity in `getNotificationLogV2` (`edits[0].link`), not the `task_output` record a page export uses, so the poll moved there and the `task_output`/lifecycle handling from the code review was dropped (the other review fixes stay); default export timeout raised from 30 to 60 minutes (the first export took about 15)
- 2027-01-02: The "export ready" email arrives with each export (confirmed); the Notion inbox notification is left alone, so the script stays read-only
- 2027-01-02 (deploy): the container's first attempt hit a second Notion limit, 5 workspace exports in any 24 hours. The day before's five test exports filled it, including the three through the old flow that exported nothing. Today's attempts fail with that reason; the first scheduled backup is 2027-01-03 03:30. Restores extract with `python3 -m zipfile` (the NAS has no `unzip`) into a `mktemp -d` folder in `/tmp`
- 2027-01-02 (scheduler fix, user approved): hourly retries can't beat the daily limit, so a refused run now records Notion's reset time (capped at 24 hours) and the loop waits for it, keeping the 60-minute spacing and the 3-attempt cap. The loop's log line said "next run" with the next 03:30 even when a retry or a catch-up was due sooner; it now says "next attempt", found by stepping `should_run` forward
