# Spec: Photo-Stack Recovery, Upgrade, Hardening & Monitoring (Dec 2026)

Status: **APPROVED 2026-12-30**. Phases 0–10 done (2027-01-02); Phase 11 (retro review gaps) in progress

Command history: [OPS-LOG-2026-12.md](OPS-LOG-2026-12.md)

## Purpose & user problem

- Immich mobile sync stopped around July 2026, unnoticed for ~5 months
- Watchtower runs, but with no notifications, so failures (and non-updates) are invisible
- Immich is publicly reachable (by design, via Cloudflare Tunnel) while running an outdated version
- Goal: restore syncing, bring everything up to date, close security gaps, and get low-friction alerting so this never goes silent again

## Findings (diagnosis, 2026-12-30)

- Host: UGREEN DXP4800 Plus (UGOS, Debian 12 base), Docker 26.1 (API 1.45). Working copy at `/volume2/scratch/photo-stack-playbook`
- **Immich**: server v2.7.5 (`IMMICH_VERSION=v2`); latest is v4.0.1. Phone app is already on v4.0.1 (session table) — client/server major-version mismatch is the likely sync breaker
- **Watchtower**: running daily, `notify=no`, `Updated=0`. It *was* working — the `v2` tag simply hasn't changed in ~8 months (v2 line ended; v3 released July 2026). Image is `containrrr/watchtower` (archived Dec 2025)
- **Tailscale container**: `tailscale_tailscale-1`, `tailscale/tailscale:latest`, **restart-looping, logged out**. Created via UGOS Docker UI (not this repo). State *is* persisted (`/volume1/tailscale` → `/TS_STATE_DIR`). Root cause: **node key expired** (Tailscale default ~180-day key expiry) and the baked-in `TS_AUTHKEY` is stale, so it can't re-auth → exits → `restart=always` loop. (Initial hypothesis that Watchtower wiped its state was wrong: Watchtower did recreate it 2026-11-13, but state survived.) Explains why Tailscale access is down
- **PhotoPrism**: exited 2026-08-28; its MariaDB exited 2026-12-24
- **Postgres**: already on VectorChord 0.4.3 (`vchord`), no `vectors` extension in use → v3's pgvecto.rs removal is not a blocker
- **Public surface**: `photos.<your-domain>` serves the Immich login page to anyone; `/api/server/version` discloses the version unauthenticated; password login is the only auth
- **Repo drift**: NAS working copy is 1 commit behind `main`, has an uncommitted change (removed `~/.docker/config.json` mount from `watchtower.yml`), and macOS `._*` AppleDouble files
- UGOS system update was in progress during diagnosis (Docker stopped)
- **Storage**: `/volume1` (photos) = 4×8 TB RAID6, fronted by a **single-NVMe lvmcache**. If that cache is read-write (writeback), an NVMe failure can corrupt the array. `/volume2` (Immich DB, cache, repo) = **single NVMe, no redundancy**; mitigated by daily DB dumps to `/volume1`

## Success criteria

- [x] Phone app backs up new photos to Immich; a test photo appears within minutes (sync restored 2026-12-30; test capture `IMG_2428.MOV` on 2026-12-31 appeared within minutes)
- [x] Immich on v4.0.1 (pinned to `v4` major), DB on supported Postgres/VectorChord, no data loss (asset counts match pre-upgrade): PG 19.0 + vchord 1.5.0, counts identical
- [x] All containers on current images; no restart loops; NAS on latest UGOS (2026-12-30: 0 restarts across 11 containers; Watchtower monitor-only run found no newer images; UGOS updated per user)
- [x] Immich UI/API not reachable by the public without passing Cloudflare Access; existing public share links still work for non-account holders (2027-01-01: anonymous → Access sign-in; share links served by `share.` with no sign-in)
- [x] Tailscale private access works again and survives container updates/reboots (repo-managed container, key expiry disabled, survived the UGOS update reboot)
- [x] Alerts (push to phone) for: service down, NAS unreachable, update applied/failed, new major version available, backup missing. Each alert type verified by a deliberate test (Kuma, Healthchecks nas + backup, Diun test, Watchtower startup; each sender has its own Pushover app)
- [x] Repo on NAS matches `main`; README documents the new runbooks (merged 2026-12-30; NAS working copy on `main`)

## Scope & constraints

- Docker host is the NAS; changes made from this laptop over SSH (`reem@dxp4800plus-f4f0.local`)
- Read-only commands run freely; any state change (stop/start, upgrade, config edits on NAS) is announced first
- Every Immich major step preceded by a verified DB backup
- Update policy: auto-apply minor/patch within pinned majors; notify-only for majors; databases never auto-updated
- Prefer free / no-account-required services; minimal new moving parts

## Plan & TODOs

### Phase 0 — Safety net
- [x] Record baseline: 23,428 assets (20,217 image / 3,211 video, 0 trashed), 7 albums, 1 library, 0 shared links, 1 user, DB 354 MB. Uploads by month end at 2026-07 (182) — confirms sync break
- [x] Manual `pg_dumpall` → `/volume1/photos/backups/immich/manual-pre-v3-20261230T112455-v2.7.5-pg14.sql.gz` (84 MB, gzip OK, 61 tables, 23,428 asset rows)
- [x] Immich built-in daily DB backups exist at `/volume1/photos/uploads/from-immich/backups` (02:00 daily). Gap Dec 25–29 = Docker/NAS down those days
- [x] `backup_photo_dbs.sh` is NOT running (last output Nov 2025; no crontab on NAS). Immich built-in backups supersede it; backup freshness to be monitored in Phase 5

### Phase 1 — Repo reconciliation
- [x] Commit the `watchtower.yml` change; add `._*` to `.gitignore` (branch `maintenance/2026-12`)
- [x] NAS working copy on `maintenance/2026-12` (pushed laptop → NAS over SSH; NAS has no GitHub key by design); `core.fileMode=false` on NAS
- [x] Postgres data moved out of `scratch/` to `/volume2/@photostack/postgres` (2026-12-30) after UGOS File Manager reset its permissions and took Immich down. Repo, cache, Kuma and Caddyfile stay in `scratch` because their containers run as root

### Phase 2 — Immich v2.7.5 → v3.x → v4.0.1
- [x] Read official v3 and v4 migration guides (immich.app/blog/v3-migration, /v4-migration)
- [x] v3.4.3: compose aligned (valkey 9, ML model revision v2), no removed env vars in use, `compose/.env` → symlink to `../.env`; 24 migrations OK, counts match
- [x] v4.0.1: `/cache` → `/volume2/scratch/immich/cache` (NVMe), valkey digest bump, DB stays PG14 (Phase 2b); 13 migrations OK, indexes rebuilt, counts match, Helmet headers live
- [x] Browser check through public domain: login + websockets OK (no cross-origin errors)
- [x] Version + counts verified
- [x] Phone sync restored 2026-12-30 13:27 after app-side local DB reset + album reselection (see ops log). Backlog: 12,581 selected items draining
- [x] Backlog complete (Remainder 0; 27,593 assets = baseline + 4,165). [ ] User: review 501 duplicate groups (Utilities → Review duplicates), after any Free Up Space run
- [x] Turn the app's troubleshooting log level back down when done (user)
- [x] Smart search returns results (user, on PG19)

### Phase 2b — Postgres 14 → 19 (done 2026-12-30, same day as v4 at user's request)
- [x] Fresh dump (`manual-pre-pg19-20261230T212703-v4-pg14.sql.gz`, 97M) + cold data-dir tarball (`pg14-datadir-cold-20261230T212810.tgz`, 231M); used the official in-place `ghcr.io/immich-app/postgres:19-vectorchord1.5.0-upgrade` image (keeps `14.bak` inside `DB_DATA_LOCATION` for rollback), then switch to `19-vectorchord1.5.0`
- [x] PG 19.0, vchord 1.5.0, vector 0.8.1; clip/face indexes rebuilt by Immich; no schema drift; counts identical (27,593 assets, 7 albums, 14,696 faces, 15,980 smart_search). Final image digest-pinned. Smart search confirmed by user
- [x] Rollback path documented (ops log): stop, delete `19` folder, move `14.bak` contents back, PG14 image (digest in compose comment); or restore the cold tarball / pg_dumpall (**obsolete since 2027-01-01**: `14.bak` and the PG14 image are deleted)
- [x] PG14 leftovers deleted 2027-01-01 (user approved early; PG19 stable since 2026-12-30, PG19 dumps from 12-30, 12-31 and the 12-31 nightly kept): `/volume2/@photostack/postgres/14.bak` (501 MB), `pg14-datadir-cold-20261230T212810.tgz` (242 MB), image `postgres:14-rollback-keep`. The pre-upgrade `pg_dumpall` (`manual-pre-pg19-…-pg14.sql.gz`) stays. The in-place rollback above no longer works; going back to PG14 now means restoring that dump into a PG14 container.
- [x] Deleted `thumbs.pre-move-20261231` (`/volume1/photos/uploads/from-immich/`, 11.4 GB; Phase 6a) 2027-01-01, user approved. Live thumbs are on `/volume2/scratch/immich/thumbs`; the empty `/volume1/.../thumbs` folder is the mount point and stays.

### Phase 3 — Tailscale
- [x] Origin: UGOS Docker UI container; no native tailscale on host; state persisted; cause = expired node key + stale auth key
- [x] `compose/tailscale.yml` written: reuses `/volume1/tailscale` state (keeps node identity `nas.tail349f91.ts.net`), `TS_AUTH_ONCE`, health check; validated on NAS
- [x] Key expiry disabled in admin console (2026-12-30) → existing container reconnected on its own (`nas.tail349f91.ts.net`, 100.87.209.112). No auth key needed: state dir holds the identity
- [x] (done 2026-12-30; same node IP, healthy) Cut over to repo-managed compose (optional, no auth key needed): `docker rm -f tailscale_tailscale-1 && make tailscale up`. Do it with the pending recreate, then **update the Kuma monitor** target to `tailscale`
- [x] Re-authenticated via **Disable key expiry**; `tailscale status` shows Running
- [x] (laptop re-logged in; `tailscale ping nas` OK) Verify access from a tailnet device (laptop key expired 2026-04-09: re-login on the Mac)
- [x] Alerting covers Tailscale: Kuma docker monitor on `tailscale` + the container's own healthcheck

### Phase 4 — Updates (Watchtower replacement + major-version notices)
- [x] `nickfedor/watchtower:1` deployed, Pushover notifications (only on update/failure), 3AM local
- [x] Opt-out labels on `immich_postgres`, `immich_redis` in compose
- [x] (done 2026-12-30) Recreate Immich stack (quiet moment, after phone backlog) so the labels take effect
- [x] `caddy:2` pinned in compose (applies on next Caddy recreate, Phase 9); Immich digest pins kept; cloudflared/tailscale stay on latest
- [x] Diun (`crazymax/diun:4`) watching Immich for `vN.0.0` tags → Pushover; test notification sent

### Phase 5 — Monitoring & alerting
- [x] Pushover set up; test pushes delivered (banner confirmed)
- [x] Uptime Kuma live (claimed 2026-12-30): Pushover notifications; 9 monitors (Immich API internal + public, immich_server/postgres/redis/ML, cloudflared, caddy, tailscale), all green
- [x] Healthchecks.io (free): `nas` (10m/30m, pinged every 10m) + `immich-backup` (1d/3h); heartbeat container live since 2026-12-30 15:05 EST, both pings succeeding
- [x] Pushover integration subscribed + attached to both checks (user)
- [x] (closed 2027-01-02: can't be set up or tested; SMART moves to Phase 10) UGOS native notifications: disk/SMART, RAID (now also needed for the Volume 2 mirror, Phase 6a step 5), system updates. 2026-12-31: Logs → Notification → policy is enabled (Serious + Warning, all modules), and the records show "Storage Pool 2 has degraded" during the mirror sync. But delivery needs a "receiving source" in the Notification Center, which seems to be the UGREEN NAS mobile app (not installed). Next: install the app and see whether push requires UGREENlink or a UGREEN cloud account (UGREENlink stays off, Phase 6). If it does, cover SMART another way. RAID dropouts are already covered by the heartbeat `raid` check. UGOS has no readable version file (it only logs `OS_VERSION=` to syslog during updates), so a DIY update-available alert isn't worth building; rely on the UGOS update policy plus Kuma/Healthchecks for reboots **2027-01-02:** user installed the UGREEN NAS app. Its only push setting is "Announce notifications" (important device/account security notifications), already on; neither the app nor UGOS web has a receiver choice or a test button. Left on as a best-effort backup. RAID is covered by the heartbeat; SMART (early drive-failure warnings) by Phase 10; UGOS updates stay a manual check (see above).
- [x] Kuma's Pushover device field was `nas` (limits delivery to a device with that name); cleared by user 2026-12-30. Suggested: priority High + Default enabled
- [x] Test alerts fired 2026-12-30: Diun test, Watchtower startup message, Healthchecks down→up for both checks (user confirmed), Uptime Kuma down events during the PG19 upgrade

### Phase 6 — NAS hardening
- [x] UGOS updated 2026-12-30 (Docker came back on its own; Kuma alerted via Pushover). Update policy (user, 2026-12-31): already set to download important updates automatically
- [x] `/volume1` NVMe cache mode is `writethrough` (smq policy): every write reaches the RAID before it's acknowledged, so losing the NVMe costs no data
- [x] Mitigate `/volume2` single-NVMe risk: remove the `/volume1` SSD cache and use that NVMe to mirror Volume 2 (Phase 6a). Done 2026-12-31: `md3` RAID1 `[UU]`
- [x] Audit (read-only): root login off; 2 authorized keys; `reem` in docker group (root-equivalent); LAN listeners inventoried
- [x] SSH auth methods probed: server offers `publickey,password` → password auth is ON
- [x] SSH key-only: user added `/etc/ssh/sshd_config.d/00-key-only.conf` (`PasswordAuthentication no`); re-probe shows only `(publickey)`. README has the post-UGOS-update check
- [x] Both authorized keys are yours (laptop + Mac mini, ED25519)
- [x] Router: no port forwards, UPnP off (user confirmed 2026-12-30). Public access is only via the outbound Cloudflare Tunnel
- [x] UGREENlink: never enabled (user); no relay processes, and all outbound TCP is Tailscale (DERP/control). Tailscale covers remote admin
- [x] UGOS admin 2FA (enabled by user 2026-12-31)
- [x] Clean up stale images: removed alpine, hello-world, Immich v2/v3 server+ML, PG19 `-upgrade`, `caddy:latest` tag (~6 GB). PG14 image kept as `postgres:14-rollback-keep` until `14.bak` is deleted
- [x] Removed the Mac-era `backup_photo_dbs.sh` and `setup_backup_launch_agent.sh`; README backup section rewritten around Immich's built-in backup (2026-12-30)
- [x] Uptime Kuma: Tailscale monitor now targets `tailscale` (user)

### Phase 6a — SSD cache → Volume 2 mirror, thumbnails to NVMe (done 2026-12-31)

Why (details and commands in the ops log, 2026-12-31):
- After the update, UGOS flags Pool 1 "Cache upgradable": its new cache code only applies if the cache is deleted and recreated. That's a natural moment to decide whether to keep the cache at all
- The cache has been writethrough ("read-only") since it was created (LVM metadata history), so it has never sped up writes. The better upload speed remembered from a year ago most likely came from the RAM upgrade, which went in at the same time
- Lifetime read hit rate is ~50%. What it mostly speeds up: Immich `thumbs` (12 GB, 68,788 files, on the HDDs)
- Volume 1 sustained writes: 177 MB/s direct, 224 MB/s buffered. That's 3–4× the 40–70 MB/s Wi-Fi uploads reached, so a write cache wouldn't help (the KB/s stalls are likely Wi-Fi/SMB)
- A read-write cache on a single SSD is ruled out: its unflushed blocks include the filesystem's own metadata (journal, file tables), so losing that SSD can corrupt the whole 14 TB volume
- Hardware: SSD 1 = `nvme1n1` (931.5G, unbranded "PCIe SSD") behind `md2` (the cache). SSD 2 = `nvme0n1` (931.5G, Samsung 990 EVO Plus) behind `md3` (Pool 2, already a 1-member raid1). The two are the same size
- Outcome: Volume 2 (Postgres, landing zone, repo, Kuma, thumbnails) survives one SSD failure. Thumbnails are always read from SSD, not only when the cache happens to hold them. Upload speed is unchanged. Originals, transcoded video (89 GB) and Docker data stay on the HDDs; video streams far below the HDDs' sequential speed
- The landing-zone habit stays as it is (upload to `/volume2`, then move into `originals` on `/volume1`). No new drive is needed for it

Steps (each state change announced first; you do the UGOS UI steps, I do the SSH steps):
- [x] **0. Preconditions (read-only).** (2026-12-31: arrays clean, 11 containers healthy, no upload running, SSD 1 rapid SMART test Normal) In UGOS, SSD 1's health/SMART reads Normal. Both pools are Normal. `/proc/mdstat` shows no resync. Pick a quiet time (no phone backlog uploading)
- [x] **1. Safety net.** (2026-12-31 11:04: `manual-pre-mirror-20261231T110421-v4-pg19.sql.gz`, 97M, 27,597 asset rows; `.env` and Kuma archived to `/volume1/photos/backups/config/`) Manual `pg_dumpall` → `/volume1/photos/backups/immich/manual-pre-mirror-<ts>-v4-pg19.sql.gz` (check it with `gzip -t`). Copy `.env` → `/volume1/photos/backups/config/`. Stop Kuma briefly and archive `/volume2/scratch/uptime-kuma` → `/volume1/photos/backups/config/uptime-kuma-<ts>.tgz`. The repo is already in git
- [x] **2. Remove the SSD cache (UGOS UI).** (2026-12-31: done online; `pool1-volume1` sits directly on `md1`, `md2` gone, no container restarts) Storage Pool 1 (or Volume 1) → ⋯ → SSD cache → Remove. It's writethrough with 0 dirty blocks, so no flush is needed and Volume 1 stays online. Verify over SSH: no `_lvmcache` dm devices, `sudo lvs` shows `volume1` as a plain LV, `md2` gone, SSD 1 unallocated in UGOS, Immich healthy
- [x] **3. Convert Pool 2 from Basic to RAID1 with SSD 1 (UGOS UI).** (2026-12-31: UGOS converted in place, 11:08 → 11:43, ~35 min; `md3 [2/2] [UU]`) Pool 2 → ⋯ → look for "Change RAID type" / "Add drive". Continue only if the dialog says it erases **SSD 1** alone. If it warns that Pool 2's data will be erased, cancel. Online; the resync copies ~916 GB, capped at 600 MB/s (`speed_limit_max`), so 30–60 min. Verify: `md3 ... [2/2] [UU]`, and UGOS shows "RAID 1, Normal"
  - **Decision point** if UGOS has no in-place conversion: either (a) recreate the read-only cache and still do step 4 (thumbnails can be regenerated, so a single SSD is acceptable for them), or (b) rebuild Pool 2 as RAID1 using backup/restore (`RUNBOOK-rebuild-volume2.md`, ~1–2 h of downtime). No manual `mdadm` behind UGOS's back
- [x] **4. Move thumbnails to Volume 2** (2026-12-31 12:06: switched over with 35 s of downtime; `/data/thumbs` is on the NVMe mirror, folder check passed. User: timeline scrolls fine. Test upload `IMG_2428.MOV` at 12:13: preview + thumbnail on `pool2`, encoded video on `pool1`. Old copy deleted with the Phase 2b cleanup) ([Immich custom locations](https://docs.immich.app/guides/custom-locations): `THUMB_LOCATION` → `/data/thumbs`; thumbs and previews live in the same folder and can't be split)
  - Repo: `compose/immich.yml` gets `- ${THUMB_LOCATION:?set THUMB_LOCATION in .env}:/data/thumbs` under `immich-server`. Also update `.env.example`, the README storage layout and `RUNBOOK-rebuild-volume2.md`. Commit, `git push nas`
  - NAS: `rsync -aH` the 12 GB to `/volume2/scratch/immich/thumbs` while Immich runs (`immich_server` runs as root, so a UGOS share is fine per the Phase 1 rule). Stop `immich-server`, run a final `rsync -aH --delete`, add `THUMB_LOCATION` to `.env`, save a `.env` copy to `/volume1`, then `make immich up`. Downtime ~1–2 min
  - Verify: `.immich` marker present in `/data/thumbs` (Immich's startup folder check), `/data/thumbs` is on the NVMe device, server healthy, old photos open in the timeline, a test upload writes its new thumbnail under `/volume2`, Kuma green
  - Rename the old HDD copy to `thumbs.pre-move-20261231` and delete it with the `14.bak` cleanup (~2027-01-07)
- [x] **5. Alert on a degraded mirror (or RAID6).** (UGOS delivery deferred by user; see Phase 5. Code done on branch `maintenance/phase-6a`: 26/26 tests pass on macOS and in the busybox image; a live dry run during the sync reported `degraded: md3 [U_] (recovery 6.1%)`. `raid` check created and deployed 2026-12-31 11:28; its first live ping was `/fail` during the mirror sync, testing the alert for real. User confirmed the Pushover down and up alerts arrived. UGOS notifications deferred) A mirror that degrades silently is the failure this project exists to prevent
  - UGOS native notifications for storage pool degraded / drive failure (overlaps the Phase 5 open item)
  - `scripts/heartbeat.sh`: add a `raid` check that reads `/proc/mdstat` (the heartbeat container already sees the host's arrays) and pings `/fail` when any array shows a missing member (`_` in `[UU]`). It gets a new Healthchecks.io check (`HC_PING_URL_RAID`). Written test-first in `scripts/tests/test_heartbeat.sh` with fixture mdstat files (healthy, degraded, resyncing). Verified with a live dry run and a fixture-driven `/fail` → Pushover alert
- [x] **6. Docs.** (2026-12-31, branch `maintenance/phase-6a`) README storage section (`/volume2` mirrored, thumbnails on NVMe, no SSD cache). Runbook: rewrite its premise (it now applies to losing *both* NVMes or a corrupt pool), add `thumbs` to "Lost" with a re-run of Immich's "Generate thumbnails → Missing" job. Record every command in the ops log

Risks:
- The UGOS conversion dialog wipes the wrong drive/pool → step 1 puts everything on `/volume1` or in git, and the runbook covers a full rebuild
- UGOS can't convert in place → decision point in step 3
- Immich refuses to start if `/data/thumbs/.immich` is missing → `rsync -a` keeps the dotfile, and step 4 checks for it
- Cold reads of originals, Docker images and ML models (all on HDD) lose the cache → accepted. The 32 GB of RAM still caches hot files

### Phase 7 — PhotoPrism retirement
- [x] Final archive → `/volume1/photos/backups/photoprism-final-2026-12-30/` (PP's own last DB dump 2026-08-27 + albums/config/users, and 9,554 sidecar YAMLs). Generated JPEG sidecars (42 GB) and cache (7 GB) not archived (regenerable)
- [x] Removed containers + images (3.6 GB reclaimed); dropped `compose/photoprism.yml`, Makefile targets, PP vars in `.env.example`
- [x] Caddy + Cloudflare routes for the prism host and `PHOTOPRISM_*` vars removed (2027-01-01, Phase 9 step 5; the prism DNS record went with the stale `photos-mac` tunnel)
- [x] Deleted `/volume2/scratch/photoprism` (50 GB) and docker volume `photostack_database` (user approved 2026-12-30; archive kept in `/volume1/photos/backups/photoprism-final-2026-12-30/`)
- [x] Keep PhotoPrism README content in git history only; note retirement in README

### Phase 8 — Docs
- [x] README: Immich-only intro/architecture/structure, deploy-via-`git push nas`, updates/monitoring/alerts, mobile-sync troubleshooting, major-upgrade runbook, Tailscale key-expiry note, quick-recovery refresh
- [x] README public-access walkthrough rewritten around the current design (2027-01-01)
- [x] README: Cloudflare Access + share-proxy setup, share-link privacy, family onboarding/offboarding (2027-01-01)

### Phase 9 — Public access: Cloudflare Access + public share host (rewritten 2026-12-31, awaiting approval)

**Goal:** nobody reaches Immich's login page or API from the internet without passing Cloudflare Access first, while share links keep working for anyone. Both the login page and the API are public today.

**Why this design** (options weighed 2026-12-31):
- *Tailscale-only* is a non-starter for non-technical family.
- *Public with stronger logins* (Immich OAuth/OIDC, e.g. Google) has the least friction, but it leaves Immich's code that runs before login exposed to the internet. The NAS is becoming the only copy of some family media, and off-site backup is out of scope, so that exposure matters.
- *Client certificates* are too fiddly to install on family phones.
- **Chosen:** Cloudflare Access on the main hostname, a separate read-only public host for share links, and edge filters. **Fallback:** public with stronger logins, if step 1 fails.

**Who is affected:**
- **Share-only viewers** (expected to be most people) need nothing. A link opens in any browser through the share host, with no account, app or Cloudflare.
- **Account holders** give you their email address and hand over their phone once for about 2 minutes. You create their Immich account and a per-person Cloudflare service token. On the phone: the Immich app, the server URL, two custom headers (`CF-Access-Client-Id`, `CF-Access-Client-Secret`) and their login. In browsers they get a Cloudflare email code (session about 30 days), then the Immich login. To offboard or handle a lost phone: revoke their token and their Immich sessions.

Steps (each state change announced first; production untouched until step 4):
- [x] **1. Header test (go/no-go).** **Closed 2027-01-01: go.** The open-app cases and upload headers passed. The user chose not to spend time on the locked-phone and restart cases, because Access is reversible in a minute and the Access logs will show any request sent without the header during normal use Does the iOS app send custom headers on *every* request, including background uploads?
  - Temporary hostname `photos-test.<your-domain>` → the same Immich through the tunnel. It's gated by a Caddy rule that rejects requests without a secret header (or by Access with a service token). It logs every rejection.
  - Your phone points its external URL at the test hostname, with the header(s) added and automatic local-URL switching **off**, so every request goes through the gate.
  - Test cases: app open; app in the background or phone locked; after a phone restart; on cellular. Run it for about a day, because iOS schedules background uploads itself.
  - Extra case: **a video over 100 MB.** Cloudflare's free plan limits a single request to 100 MB, so this shows whether large videos can upload off the home network at all (relevant to family accounts however Phase 9 ends).
  - Progress (2026-12-31): the Caddy gate is deployed on the NAS (branch `phase-9-public-access`). Locally: no header or a wrong header → 403, the right header → 200, production host unchanged, and the secret is stripped from the logs. Tunnel route added and phone pointed at `photos-test` (user)
  - Results (2026-12-31 23:2x):
    - **Headers while the app is open: pass.** All of `immich-ios/4.0.1`'s 118+ requests carried the header, including websockets. The only 403s came from my own header-less `curl` checks.
    - **Small video over cellular: pass.** `IMG_7362.MOV` (14.7 MB) took 11 s, got a 201, and reached Immich through the gate. The app sends `Content-Length` and no chunked encoding, so Cloudflare knows every upload's size up front.
    - **Video over 100 MB: fail.** `IMG_2262.MOV` (469 MB) gave `NSURLErrorDomain -1001` (request timed out) on the phone and never reached Caddy or Immich. That fits Cloudflare's free-plan 100 MB request limit, and Immich's chunked uploads are still on its roadmap, not released. Note: the app only attempted it once cellular uploads were enabled; before that it was silently waiting for Wi-Fi.
    - Still to run: the phone locked or the app in the background, and after a restart.
  - **Decision needed before step 4 (large files, not caused by Access):** anything routed through Cloudflare's free plan can't carry uploads over 100 MB. For you, large videos upload at home over the LAN URL. For family accounts, which are never on the LAN, they'd never upload. Options: (a) accept it for now; (b) a non-Cloudflare path just for app uploads (e.g. Tailscale Funnel with the same header gate; research first); (c) wait for Immich's chunked uploads. Paid Cloudflare plans are ruled out (monthly fee).
    **Decided 2027-01-01: (a), accept it.** The limit already applies today, with or without Access. Revisit when Immich ships chunked uploads, which are on its roadmap
  - **Pass:** uploads arrive in all four cases, and no request was rejected for a missing header. **Fail:** stop here and revisit the fallback. Steps 2 and 3 still apply.
  - Afterwards: remove the test hostname and the Caddy rule, and restore the phone's settings.
- [x] **2. Edge filters.** Done 2027-01-01 via the API: one rate-limit rule (block when more than 5 requests in 10 s per IP, for 10 s) on `photos` `/api/auth/login` and `share` `/share/unlock`. Tested: attempts 6–8 got 429, the block cleared after the cooldown, and other requests were unaffected. Bot Fight Mode left off (it can block the app; Access makes it unnecessary).
  - A Cloudflare WAF rate-limiting rule on `/api/auth/login` (the free plan includes one rule).
  - Bot filtering: **test with the app before relying on it.** On the free plan, Bot Fight Mode's challenges can't be bypassed with WAF rules, and it can block non-browser clients such as the Immich app, Kuma and `immich-public-proxy`. If it does, use WAF managed rules and the AI-crawler block instead.
  - Method: decided 2027-01-01, the Cloudflare API with a 7-day token (user's choice).
- [x] **3. Public share host.** **Verified end to end 2027-01-01:** a link made in the web app (password + 1-day expiry) opened on the phone over cellular at `share.<your-domain>` with no Access prompt. Progress (2027-01-01): `compose/share.yml` deployed (`immich_public_proxy`, `alangrainger/immich-public-proxy:4`, read-only, no capabilities, published on `127.0.0.1:3000` only). Verified locally: healthcheck 200; `/api/server/ping`, `/auth/login` and `/` all 404; not reachable from the LAN IP. Tunnel route `share.<your-domain>` → `http://localhost:3000` and its DNS record added via the API 2027-01-01; from the internet, `/share/healthcheck` is 200 and `/`, `/auth/login`, `/api/server/ping`, `/api/auth/login` are 404. External domain set and the Kuma monitor "Immich - Share (public)" added (user; both confirmed 2027-01-01). Remaining (user): an end-to-end test link (no share links exist yet)
  - `share.<your-domain>` → an `immich-public-proxy` container (new compose file, pinned image, updated by Watchtower) → Immich on the internal Docker network. Add a Cloudflare Tunnel route.
  - Immich Admin → Server settings → **External domain** = `https://share.<your-domain>`, so generated links use it.
  - Verify: a test link (with expiry and password) opens in a logged-out browser on cellular. The login page and `/api/*` are **not** reachable through the share host. Add a Kuma monitor for the share host.
  - Known limit: it's view and download only. Anyone contributing photos needs an account.
- [x] **4. Cloudflare Access on `photos.<your-domain>`.** **Live 2027-01-01** (app "Immich (photos)", created via the API). Verified from the internet: anonymous → 302 to the team login (including `/api/auth/login`); both service tokens → 200; wrong secret → 401; share host and LAN unaffected; Kuma green with its own token. User-verified 2027-01-01: the browser hits the Access prompt on the photos host; the LAN URL doesn't; the app reached Immich through Access on cellular. Closed 2027-01-01 (user): photos upload over cellular (within the 100 MB cap); background timing is iOS-inconsistent in general, watch for issues over time. Access-log review folded into the media follow-up below.
  - Zero Trust → Access application for the hostname.
  - Policy A: allow your email (and family emails as they join) with a one-time email code, session about 30 days.
  - Policy B: Service Auth with **one service token per person**, non-expiring or multi-year, revoked when needed.
  - **Before enabling:** add your token's headers to your phone's app, and to Kuma's "Immich (public)" monitor. Local-URL switching keeps working at home, because Access only covers the public hostname.
  - Verify:
    - An anonymous request gets Cloudflare's login page, not Immich.
    - Phone uploads work off the home network, in the background too.
    - Browser login works with the email code, and live updates (websockets) still work.
    - Share links are unaffected.
    - Kuma is green.
- [x] **5. Cleanup and docs.**
  - [x] Delete the stale `photos-mac` tunnel and its `immich.` and `prismm.` DNS records (user approved; done 2027-01-01 via the API).
  - [x] Apex landing page (it listed the app URLs) replaced by a 302 to the user's site (`PUBLIC_DOMAIN_REDIRECT`, user's choice over a 404). Done 2027-01-01.
  - [x] PhotoPrism routes and `PHOTOPRISM_*` variables removed (repo, live Caddyfile, NAS `.env`); stale `Caddyfile.example` deleted. Done 2027-01-01.
  - [x] README: public-access section rewritten (Tunnel + Access + share host, known limits, setup from scratch, share-link privacy, family onboarding and offboarding, alternatives). Done 2027-01-01.
  - [x] Runbook: public-host check and the Kuma token note added. Done 2027-01-01.
  - [x] ~~Open issue~~ **Accepted 2027-01-01 (user):** sharing an original from the iOS app fails through Access (works on home Wi-Fi). Workaround: home Wi-Fi or Tailscale. Diagnosis moved to Follow-ups.
  - [x] Confirm a background upload off-LAN (user 2027-01-01: works over cellular within the cap; closed, watch over time).
  - [x] Cloudflare API token: user lets it lapse (expires 2027-01-09). A new token is needed for any later API work.
  - Optional hardening (backlog, not scheduled): a Docker socket proxy in front of Uptime Kuma (list/inspect containers only). Matters only if Kuma is ever exposed beyond the LAN and tailnet. **Done 2027-01-01** (see Follow-ups).
- [x] Review existing share links: none exist (0 in baseline)

Risks:
- The iOS app drops the headers on background uploads → step 1 catches it before anything is locked down.
- Bot filtering blocks the app, Kuma or the share proxy → test it in step 2, and prefer the rate limit plus managed rules.
- You lock out your own phone when Access goes live → headers go on first, and the LAN URL and Tailscale still work.
- A leaked service token gets someone past Access → they still need an Immich login. Tokens are per person and revocable.
- Access or the tunnel misbehaves → the LAN URL and Tailscale still reach Immich, and removing the Access application restores today's behavior.

### Phase 10 — SMART alerts with Scrutiny (done 2027-01-02; plan reviewed by Fable)
Why: UGOS push can't be configured (Phase 5). The heartbeat's `raid` check only fires after a drive has dropped out; SMART can warn days or weeks earlier. The NAS has no `smartctl`, so the check runs in a container. The user chose Scrutiny; Pushover app `nas-scrutiny` created, token stored as `PUSHOVER_TOKEN_SCRUTINY` in the NAS `.env` (backed up).

Image: `ghcr.io/analogj/scrutiny:v0.11.0-omnibus@sha256:076dcf95…` (web UI + collector + InfluxDB in one container; v0.11.0 released 2026-12-16). Pinned by digest with the Watchtower opt-out label (a moving tag would hand near-root access to whatever upstream pushes, unattended); Diun announces new `vX.Y.Z-omnibus` releases for a manual bump.

Review (Fable, 2027-01-02), all adopted:
- NVMe must be the controller char devices `/dev/nvme0..2`, not `nvmeXn1` (upstream `docs/TROUBLESHOOTING_DEVICE_COLLECTOR.md`)
- `SYS_ADMIN` is needed for NVMe (confirmed live: without it, `NVME_IOCTL_ADMIN_CMD: Permission denied`)
- With the default `upload_period=0s`, the missed-upload alert isn't armed until ~3 evenly spaced uploads; set `SCRUTINY_NOTIFY_UPLOAD_PERIOD=24h` so it fires 26.4h after the last upload from day one. One push per drive if the collector dies
- `SCRUTINY_NOTIFY_URLS` is split on whitespace; Scrutiny overwrites the Pushover title anyway, so no `?title=`
- Pin exact + opt out of Watchtower (above)
- InfluxDB's built-in default credentials are reachable from any container on `photo_net`: override with random values
- A missing device node stops the container from starting: documented in the README
- Added after the review: devices passed read-only (`:r` cgroup rule); `smartctl` works with it

Drives (7): `sda`–`sdd` (4× Seagate 8 TB, RAID6 `/volume1`), `nvme0n1` and `nvme1n1` (1 TB, `/volume2` mirror), `nvme2n1` (128 GB UGOS system drive).

Files:
- `compose/monitoring.yml`: new `scrutiny` service.
  - `cap_add: SYS_RAWIO, SYS_ADMIN` (SYS_ADMIN for NVMe)
  - `devices`: `sda`–`sdd` and `nvme0`–`nvme2`, each `:r`; `/run/udev:/run/udev:ro`
  - volumes: `${SCRUTINY_DATA_LOCATION}/config` and `/influxdb` (NAS: `/volume2/scratch/scrutiny`, NVMe mirror). Losing it loses only history.
  - port `8090:8080` (8080 is Caddy's). LAN and Tailscale only: no tunnel route, InfluxDB's 8086 not published.
  - env: `TZ`, `COLLECTOR_CRON_SCHEDULE: "30 1 * * *"` (daily, before the 02:00 Immich backup), `SCRUTINY_NOTIFY_URLS: pushover://shoutrrr:${PUSHOVER_TOKEN_SCRUTINY}@${PUSHOVER_USER_KEY}/`, `SCRUTINY_NOTIFY_UPLOAD_PERIOD: "24h"`, `SCRUTINY_WEB_INFLUXDB_INIT_PASSWORD` / `SCRUTINY_WEB_INFLUXDB_TOKEN` from `.env`
  - Scrutiny's own alerts also cover a missed daily collection and smartctl errors (both on by default), so a silently broken collector still alerts.
- `.env.example`: `PUSHOVER_TOKEN_SCRUTINY`, `SCRUTINY_DATA_LOCATION`, `SCRUTINY_INFLUXDB_PASSWORD`, `SCRUTINY_INFLUXDB_TOKEN` placeholders.
- `compose/diun/images.yml`: watch Scrutiny releases.
- `README.md`: monitoring section (what Scrutiny covers, `http://<nas>:8090`, how to test an alert); Kuma monitor list.
- `RUNBOOK-rebuild-volume2.md`: Scrutiny history is in the "lost, rebuilds itself" list.
- `OPS-LOG-2026-12.md`: every command.

Steps:
- [x] 1. Compose + env changes on branch `phase-10-scrutiny`; `docker compose config` validates on the NAS. `.env`: token, data location, random InfluxDB password + token (backed up)
- [x] 2. Started 2027-01-02 09:13 (only this service); data in `/volume2/scratch/scrutiny`
- [x] 3. `smartctl --scan` lists all 7 (HDDs show as `-d scsi` but are read as SATA: full ATA attributes). The start-up collector run uploaded all 7; all **passed**. Temps: HDDs 43–48°C, NVMe 46–55°C; ~10,200 power-on hours each. InfluxDB: default token → 401, configured → 200; 8086 not reachable from the host; UI 200 on 8090
- [x] 4. Test alert: `POST /api/health/notify` → `success: true`; user confirmed it arrived from `nas-scrutiny` (2027-01-02)
- [x] 5. First results: all 7 passed, none warn. User agreed (2027-01-02): keep `notify_level` failed-only (warnings on the dashboard only); `status_threshold` 3, `repeat_notifications` on
- [x] 6. Kuma Docker Container monitor `scrutiny` (id 11; 300s, 2 retries, Pushover) added by direct DB insert, copied from the `tailscale` monitor; up on first check. Backup `kuma.db.bak-20270102`
- [x] 7. Docs, ops log, merged to `main` and deployed to the NAS (Diun restarted to load its new watch list)

Risks:
- Raw disk access: SYS_RAWIO + SYS_ADMIN plus the block devices is close to host root, not just "could write to the disks". Mitigations: official image pinned by digest, no Watchtower, devices read-only at the cgroup level, no public route, no Docker socket, LAN-only port.
- The web UI and API have no login. Anyone on the LAN or tailnet can see drive details, change Scrutiny's settings, send test pushes, delete/archive devices, or upload fake metrics that trigger alerts. They can't change where alerts go (notify URLs come only from env/config) or touch the disks. Acceptable on this network.
- Seagate raw SMART values look alarming (packed counters). Scrutiny decodes them, but expect to review the first report before trusting warnings (step 5).
- Drive letters can shift after a drive swap; Scrutiny tracks drives by serial/WWN, so history survives, but the `devices` list must still name every drive.

Rollback: `docker compose --env-file .env -f compose/monitoring.yml rm -sf scrutiny`, revert the compose change, delete `/volume2/scratch/scrutiny`. Nothing else depends on it.

### Phase 11 — Retro review gaps (Fable review 2027-01-02, verified on the NAS, user approved)
A second model (Fable) reviewed the finished spec, docs and compose files against the goals. I checked each claim on the NAS before planning. User decisions: close 1–6 now; add 7 to scope; do 8 now (low effort); accept the rest.

- [x] 1. **Unwatched watchers.** Kuma monitors added by DB insert (copies of `scrutiny` / the share monitor, with their Pushover link; backup `kuma.db.bak-20270102b`): Docker `watchtower`, `diun`, `socket_proxy` (300s, 2 retries). All up on first check
- [x] 2. **Nothing watched Kuma.** Healthchecks.io check `kuma` (5m period, 10m grace; created by user) + Kuma HTTP monitor "Kuma alive → Healthchecks" that GETs its ping URL every 5 min. If Kuma dies, pings stop and Healthchecks alerts (by Pushover and email). Up on first check (200)
- [x] 3. **Nothing alerted if Cloudflare Access stopped guarding Immich** (the public monitor sends the service token, so it stays green either way). Kuma HTTP monitor "Access guard (anonymous → 302)": `photos.<domain>/api/server/ping`, no headers, max redirects 0, accepted 302. Up on first check (302 to the Access login)
- [ ] 4. **Update blind spots.** `compose/diun/images.yml`: new-major watches for uptime-kuma, watchtower, diun, caddy, immich-public-proxy, valkey (`^\d+\.0\.0$`, no pre-releases); Immich Postgres VectorChord releases for PG 19 or a newer PG. Regexes tested against real tag names. Deploy: restart Diun (file mount keeps the old copy)
- [x] 5. **Stale Kuma archive.** New archive `/volume1/photos/backups/config/uptime-kuma-20270102T100727.tgz` (excludes the `kuma.db.bak-*` copies). Runbook "Keep this runbook working" now says to re-archive after every Kuma change, with the command
- [x] 6. **Restore of a nightly dump never exercised. Found a real bug.** Immich v4's nightly `immich-db-backup-*` is a single-database `pg_dump` (no roles, no `CREATE DATABASE`), unlike the manual `pg_dumpall` dumps. The runbook piped it into `--dbname=postgres`, which restores cleanly but into the wrong database: Immich would start with an empty library. Re-tested into `--dbname=immich` with that night's dump in a throwaway, network-less PG 19 container: 19 s, no errors, counts identical to live (27,610 assets, 7 albums, 14,700 faces, 16,001 smart-search rows, vchord 1.5.0). Runbook step 6 fixed; the "`DB_PASSWORD` must be the old value" exception now applies only to manual `pg_dumpall` restores
- [ ] 7. **Doc drift.** Spec status / socket-proxy backlog / SMART-gap lines; runbook secrets list (`nas-scrutiny`, Scrutiny InfluxDB values, all Healthchecks checks); `.env.example` leftovers from the removed backup script (`BACKUP_DIR`, `RETENTION_DAYS`, `IMMICH_DB_PASSWORD`); README Kuma monitor table, Diun description, heartbeat description. Done on branch `phase-11-retro`; merge pending
- [ ] 8. **Disk-space alert.** `scripts/heartbeat.sh` `disk` check: `df -P` on one mounted path per volume (`volume1:/backups`, `volume2:/vol2`), fail at ≥ `DISK_MAX_PERCENT` (85) or if a path can't be read. `/vol2` is an empty root-owned folder `/volume2/@photostack/df-probe` mounted read-only, so the root heartbeat container sees no app data. Test-first: 9 new tests failed, then 37/37 pass on macOS and in the busybox image on the NAS. Needs the user's Healthchecks `disk` check (period 10m, grace 30m) → `HC_PING_URL_DISK` in `.env`; then recreate `heartbeat`
- [ ] 9. **Secrets and root-run scripts on NFS-exported shares** (plan below; awaiting approval of the plan)

Accepted (user, 2027-01-02): Pushover as the only channel for Kuma/Scrutiny/Watchtower/Diun (Healthchecks also emails; user will buy Pushover when prompted); auto-updated `latest` images for socket-proxy, tailscale, cloudflared, curl; UGOS updates and the SSH key-only override stay manual checks.

#### Step 9 plan: move secrets and app data off the NFS exports
Verified 2027-01-02: `/etc/exports` shares `/volume2/scratch` (rw, to both Macs) and `/volume1/photos` (rw, MacBook) with `all_squash,anonuid=1000`: every NFS client acts as `reem`, who owns `.env`, so `chmod 600` doesn't help. NFSv3 trusts the client's hostname/IP. Anything that can pass as one of the Macs on the LAN (or malware on a Mac) can read every secret, or edit `scripts/heartbeat.sh` / the compose files, which then run as root.

Exposed today:
- `/volume2/scratch/photo-stack-playbook`: the deploy repo, `.env` (all tokens), `notion.env` (Notion cookies), `scripts/` (run as root in containers), compose files
- `/volume2/scratch/uptime-kuma` (`kuma.db` holds the Access service token and Pushover token), `scrutiny` (InfluxDB token in its config), `caddy` (Caddyfile, certs), `.cloudflared`
- `/volume1/photos/backups/config` (`.env`, `notion.env` copies and Kuma archives)
- Not secrets, stays: `/volume2/scratch/immich/{cache,thumbs}`, `Landing`, the photo folders. Immich's nightly DB dumps stay in the upload folder (Immich writes them there; they hold only hashed credentials) and `/volume1/photos/backups/notion` is the Notion project's call (flag to the user)

Target (outside every share, so no NFS and no UGOS File Manager permission resets, like Postgres since Phase 6a):
- `/volume2/@photostack/repo` (owned `reem`, `0700`): the git working copy, `.env`, `notion.env`. The laptop's `nas` remote URL changes to this path
- `/volume2/@photostack/{uptime-kuma,scrutiny,caddy,cloudflared}`: app data (owned by the container user, `0700`)
- `/volume1/@photostack/backups/config` (root-created, owned `reem`, `0700`): the `.env` / `notion.env` copies and Kuma archives
- `scratch` keeps only the Landing zone and Immich cache/thumbs

Steps (one maintenance window, ~45–60 min; Kuma, Scrutiny, Caddy and cloudflared down for a few minutes each, Immich for ~1 min while compose paths change):
1. Create the folders from a throwaway root container (reem can't write under `@photostack`)
2. `git clone` / `cp -a` the repo with `.env` and `notion.env` to the new path; update the laptop's `nas` remote; `.env` data paths (`UPTIME_KUMA_DATA_LOCATION`, `SCRUTINY_DATA_LOCATION`, `CADDYFILE_TARGET`, `CADDY_CERTS_DIR`) and cloudflared's hard-coded mount in `compose/cloudflare.yml` (`/volume2/scratch/.cloudflared`: an old `cert.pem`, mode 000 so NFS clients can't read it, probably unused with a tunnel token; check, then move or drop) to the new locations
3. Per app: stop, copy with permissions (`cp -a` in a root container), start from the new repo path, check it's healthy and its Kuma monitor is green
4. Move the config backups to `/volume1/@photostack/backups/config`; update the heartbeat/backup docs that reference the old path
5. After a day of green: delete the old copies from `scratch` and `/volume1/photos/backups/config` (ask first)
6. Docs: README, runbook (paths, the `@photostack` creation step now covers all folders), ops log; grep for every old path

Risks: a missed path reference leaves a container on the old (exported) data → step 6 grep plus each app's health check. The laptop remote change affects the other session's workflow too → tell the user. Rollback per app: point its path back at the untouched old copy (deleted only in step 5).

## Pending recreate (apply after next NAS update/reboot)

A reboot only *restarts* containers with their old config. Run once, from the repo on the NAS:

```sh
cd /volume2/scratch/photo-stack-playbook
docker compose -p watchtower down     # one-time: watchtower+diun move from project "watchtower" to "photostack"
make all pull && make all up          # recreates only containers whose config changed
```

⚠️ `make all up` now also starts the monitoring stack. Claim Uptime Kuma's admin account at http://dxp4800plus-f4f0.local:3001 right away.

Queued changes:
- [x] Watchtower: `WATCHTOWER_NOTIFICATION_TITLE_TAG=photo-stack`
- [x] Diun: `hostname: nas`
- [x] Immich: Watchtower opt-out labels on `immich_postgres` / `immich_redis` (brief Immich restart, so do it when the phone isn't mid-upload)
- [x] Caddy: `caddy:latest` → `caddy:2` (brief proxy blip)
- [x] All compose files share project name `photostack` (watchtower.yml was `watchtower`; with multiple `-f` files the last `name:` wins, so `make all` would have conflicted)
- [x] Monitoring stack first start (heartbeat + Uptime Kuma): done 2026-12-30
- ⚠️ `make all up` includes `tailscale`: do the Phase 3 cut-over (remove `tailscale_tailscale-1`) first

## Technical considerations & risks

- Major Immich upgrades run DB migrations; rollback = restore DB dump + previous image tag
- v4 origin check may break web UI/websockets behind proxies; mitigation: correct forwarded headers in Caddy
- Cloudflare Access breaks the mobile app's direct use of the public URL unless service-token headers or Tailscale are used
- Self-hosted monitoring can't report its own host being down → external heartbeat required
- Anything stateful must have volumes before auto-update is allowed (Tailscale did; its outage was key expiry, not Watchtower)
- Silent credential expiry (Tailscale node keys, Cloudflare tokens) is a failure class: disable expiry where appropriate and alert on login state

## Follow-ups (after this maintenance)

- [x] **Immich job locks lost** (found 2027-01-01; closed 2027-01-02): the 2027-01-01 02:00 DB backup never ran. After the server's 2026-12-31 15:04 start, Postgres showed only the FUTO Backups advisory lock; the backup lock (42) and four other job locks (67, 600, 800, 1337) weren't held, and v4.0.1 logs nothing when that happens. The heartbeat `backup` check failed from ~04:00 as designed. Fix: `docker restart immich_server` at 20:29 (all six locks held again). A manual dump right after the restart (2027-01-01 20:34, 103 MB, gzip OK, ends with "dump complete") confirmed the job runs. Confirmed: the 2027-01-02 02:00 backup ran (`Database Backup Success`, 103 MB) and the heartbeat is green. **Correction (2027-01-02 06:15):** only the FUTO lock was held again, yet the backup ran, so the missing locks were not the cause. Locks disappear when the DB pool recycles the connection that took them (postgres.js default: every 30–60 min; Immich doesn't override it), so `pg_locks` is not a useful check. The real cause of the 2027-01-01 miss is unknown; a restart fixed it. If it recurs: the heartbeat's backup alert fires around 04:00; restart `immich_server` and look for an upstream issue. Watch for: if it recurs, check Immich issues/upstream and consider a Kuma or heartbeat check on `pg_locks`.

- [x] **App media through Access** (started and resolved 2027-01-01): **not an Access problem.**
  - Symptom: on cellular, sharing an original from the iOS app fails (share sheet appears, Messages gets no attachment); works on home Wi-Fi. NAS-only video playback through Access is unverified.
  - What the v4.0.1 app source shows: API calls, the share download (`background_downloader` `DownloadTask`), bulk downloads and the video viewer all pass the custom headers. Immich auth rides on an `immich_access_token` cookie in the app-group cookie store (`URLSessionManager.swift`), not a header. So the headers are probably sent; the open question is whether the share download's session carries the Immich cookie, or whether the failure is on the phone side.
  - Caddy had no access log, so the earlier attempt left no trace.
  - [x] Build a temporary request log for the photos site: secrets dropped (`Cf-Access-*`, `X-Immich-*`, `X-Api-Key`, `?key=`/`?token=`; Cookie/Authorization redacted by Caddy's default). Validated, and tested with fake secrets in a throwaway container: none appear, the path/headers present/status do.
  - [x] Deployed to the live Caddyfile only (not committed), 19:58.
  - [x] First try on cellular: sharing a NAS-only screenshot hung on "Preparing", and the phone made **no requests at all** through the tunnel for 20 minutes (not even sync). The phone isn't on Tailscale and had no direct connection, so the app was stuck on its previous (home Wi-Fi) server URL after the network change.
  - [x] After the user restarted the app, on cellular, all through Cloudflare (`Cf-Ray` present) with the Immich cookie: sync and thumbnails 200; `/original` of a 177 MB NAS-only video 200 (full size; share sheet and Messages preview worked); NAS-only video playback via AppleCoreMedia 206 range requests; full-size screenshot and sharing it worked.
  - [x] Fix: none needed in Access. README Known limits now says: after switching networks, force-quit and reopen the app. The family checklist says the same.
  - [x] Temporary log removed (live Caddyfile restored from `.bak-20270101-prediag`, equal to the repo copy; test folder deleted).
- [x] **Docker socket proxy for Uptime Kuma** (user approved and done 2027-01-01). Kuma's socket mount is `:ro`, but that only protects the socket file, not the API: Kuma (a web app with a LAN login) could create a privileged container, i.e. root on the NAS.
  - [x] Add `socket-proxy` (`lscr.io/linuxserver/socket-proxy`) to `compose/monitoring.yml`: socket read-only, `CONTAINERS=1`, `INFO=1` (Kuma's "Test" button), `POST=0`; no published port, `photo_net` only, `read_only` with a tmpfs `/run`.
  - [x] Test through the proxy: `GET /containers/json`, `/containers/<name>/json`, `/info`, `/_ping` 200; `POST /containers/create`, `POST …/restart`, `DELETE /containers/…`, `GET /images/json`, `GET /volumes` 403.
  - [x] Point Kuma's Docker host "nas" (all 7 container monitors use it) at `tcp://socket-proxy:2375` (DB edit with Kuma stopped, backup first).
  - [x] Remove the socket mount from Kuma; recreate it; all 7 container monitors green at 20:51 through the proxy (Kuma's only mount is `/app/data`).
  - [x] README/ops log. Residual: Kuma can still read container details through the proxy, including env vars (tokens, DB password). Watchtower keeps the full socket by design (no web UI).
  - Rollback: restore the socket mount and `kuma.db.bak-20270101`.

## Out of scope

- Off-site backup of originals
- Migrating off UGOS / hardware changes (incl. a UPS after the 2026-12/2027-01 brownouts; user 2027-01-01: this task is software and networking only)

## Open questions

- (Phase 9 Cloudflare changes: resolved 2027-01-01, the API with a 7-day token)
- (Alert channel: resolved 2026-12-30, Pushover; see Decisions)

## Decisions

- 2027-01-01: **NFS stays on.** The Mac mount (`scripts/setup_nas_mount.sh`) uses NFSv3; SMB is already off. The listeners on 111/2049 are expected.

- 2027-01-01: **The Mac also mounts `/volume2/scratch` (read-write) as the SSD landing zone.** It goes at `NAS_SCRATCH_MOUNT_POINT` (default `~/NAS/scratch`); `NAS_MOUNT_POINT` (`/volume1/photos`) stays the permanent home for photos and videos. It replaces a read-write SSD cache in front of the HDDs (see the 2026-12-31 decision). Files move to the HDDs by hand once they're uploaded or no longer being worked on. Config uses named variables for now; switch to a list if a third share is added. The NAS already exported scratch to this Mac (`showmount -e`), so UGOS needed no change.

- 2027-01-01: **UGOS firewall stays off.** It adds little here: the router has no port forwards or UPnP, public traffic arrives only through the outbound Cloudflare Tunnel, SSH is key-only, and Docker-published ports likely bypass the UGOS rules anyway. Turning it on adds lockout risk for little gain. Revisit if the NAS ever gets a port forward or joins an untrusted network.

- 2027-01-01 (superseded the same day: the gap was the app stuck on its old URL after a network change, not Access; see Follow-ups): **Accept the app-through-Access media gap for now.** Sharing an original from the iOS app fails through Access (and NAS-only video playback may too); it works on the LAN URL and over Tailscale, which is the workaround. Fine for the owner; revisit before onboarding family, who have neither. Investigation is a follow-up.

- 2027-01-01: **No public `uptime.<your-domain>` for Kuma.** Its dashboard is reached away from home over Tailscale. Reasons: Pushover alerts already reach the phone anywhere; Healthchecks.io is the outside view when the NAS is down (a public Kuma page would be down too); and Kuma mounts the Docker socket, so exposing it would also need a socket proxy. README updated.

- 2026-12-30: PhotoPrism retired (unused; multi-library friction). Immich is the sole photo interface
- 2026-12-30: Cloudflare Access work moved to the final phase
- 2026-12-30: Postgres 19 migration as a separate phase after v4 settles (PG14 is EOL Nov 2026)
- 2026-12-30: Alerts: free or one-time cost only, no monthly fees; emergency-level alerts nice-to-have, not required. Push service: **Pushover** ($5 one-time); email copies not requested
- 2026-12-30: Off-site backup explicitly out of scope
- 2026-12-31: UGOS notification delivery (needs the UGREEN phone app as a "receiving source") deferred. The Healthchecks.io `raid` check covers array degradation, and SMART pre-failure warnings are an accepted gap for now **Superseded 2027-01-02:** UGOS push can't be configured; SMART is covered by Scrutiny (Phase 10).
- 2026-12-31: Don't recreate the SSD cache UGOS flagged as upgradable. Reuse that NVMe to mirror Volume 2 and move Immich thumbnails onto Volume 2 (Phase 6a). No read-write cache on a single SSD
- 2027-01-01: Uploads over 100 MB can't pass Cloudflare's free plan (confirmed in the header test). Accepted as an existing limitation: large videos upload at home over the LAN URL. Family accounts' large videos wait for Immich's chunked uploads (on its roadmap). No paid plan, no non-Cloudflare upload path for now
- 2026-12-31: Public access: Tailscale for family accounts is a non-starter. Leaning towards Cloudflare Access, with a public share host and edge filters (rate limit, bot filtering) regardless. A header test on the iOS app gates it, and public with stronger logins is the fallback (Phase 9, pending approval)
- 2026-12-30: Single user today; friends & family accounts planned. NAS may become sole source of truth for some media (esp. video) → data-safety steps (backups before every upgrade, DB never auto-updated) are non-negotiable
