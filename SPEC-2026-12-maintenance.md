# Spec: Photo-Stack Recovery, Upgrade, Hardening & Monitoring (Dec 2026)

Status: **APPROVED 2026-12-30** — in progress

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

- [ ] Phone app backs up new photos to Immich; a test photo appears within minutes
- [x] Immich on v4.0.1 (pinned to `v4` major), DB on supported Postgres/VectorChord, no data loss (asset counts match pre-upgrade): PG 19.0 + vchord 1.5.0, counts identical
- [x] All containers on current images; no restart loops; NAS on latest UGOS (2026-12-30: 0 restarts across 11 containers; Watchtower monitor-only run found no newer images; UGOS updated per user)
- [ ] Immich UI/API not reachable by the public without passing Cloudflare Access; existing public share links still work for non-account holders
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
- [x] Rollback path documented (ops log): stop, delete `19` folder, move `14.bak` contents back, PG14 image (digest in compose comment); or restore the cold tarball / pg_dumpall
- [ ] Delete `14.bak` (now `/volume2/@photostack/postgres/14.bak`; and the cold tarball, and image `ghcr.io/immich-app/postgres:14-rollback-keep`) after a week of stable running and a successful nightly backup on PG19 (~2027-01-06)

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
- [ ] UGOS native notifications: disk/SMART, RAID, system updates. UGOS has no readable version file (it only logs `OS_VERSION=` to syslog during updates), so a DIY update-available alert isn't worth building; rely on the UGOS update policy plus Kuma/Healthchecks for reboots
- [x] Kuma's Pushover device field was `nas` (limits delivery to a device with that name); cleared by user 2026-12-30. Suggested: priority High + Default enabled
- [x] Test alerts fired 2026-12-30: Diun test, Watchtower startup message, Healthchecks down→up for both checks (user confirmed), Uptime Kuma down events during the PG19 upgrade

### Phase 6 — NAS hardening
- [x] UGOS updated 2026-12-30 (Docker came back on its own; Kuma alerted via Pushover). - [ ] Set UGOS update policy; enable automatic security updates if available
- [x] `/volume1` NVMe cache mode is `writethrough` (smq policy): every write reaches the RAID before it's acknowledged, so losing the NVMe costs no data
- [ ] Accept or mitigate `/volume2` single-NVMe risk (DB dumps exist; consider 2nd NVMe mirror later)
- [x] Audit (read-only): root login off; 2 authorized keys; `reem` in docker group (root-equivalent); LAN listeners inventoried
- [x] SSH auth methods probed: server offers `publickey,password` → password auth is ON
- [x] SSH key-only: user added `/etc/ssh/sshd_config.d/00-key-only.conf` (`PasswordAuthentication no`); re-probe shows only `(publickey)`. README has the post-UGOS-update check
- [x] Both authorized keys are yours (laptop + Mac mini, ED25519)
- [x] Router: no port forwards, UPnP off (user confirmed 2026-12-30). Public access is only via the outbound Cloudflare Tunnel
- [x] UGREENlink: never enabled (user); no relay processes, and all outbound TCP is Tailscale (DERP/control). Tailscale covers remote admin
- [ ] UGOS admin 2FA
- [x] Clean up stale images: removed alpine, hello-world, Immich v2/v3 server+ML, PG19 `-upgrade`, `caddy:latest` tag (~6 GB). PG14 image kept as `postgres:14-rollback-keep` until `14.bak` is deleted
- [x] Removed the Mac-era `backup_photo_dbs.sh` and `setup_backup_launch_agent.sh`; README backup section rewritten around Immich's built-in backup (2026-12-30)
- [x] Uptime Kuma: Tailscale monitor now targets `tailscale` (user)

### Phase 7 — PhotoPrism retirement
- [x] Final archive → `/volume1/photos/backups/photoprism-final-2026-12-30/` (PP's own last DB dump 2026-08-27 + albums/config/users, and 9,554 sidecar YAMLs). Generated JPEG sidecars (42 GB) and cache (7 GB) not archived (regenerable)
- [x] Removed containers + images (3.6 GB reclaimed); dropped `compose/photoprism.yml`, Makefile targets, PP vars in `.env.example`
- [ ] Caddy + Cloudflare routes for the prism host and `PHOTOPRISM_*` Caddy vars: do with Phase 9 (avoids restarting the proxy mid-sync)
- [x] Deleted `/volume2/scratch/photoprism` (50 GB) and docker volume `photostack_database` (user approved 2026-12-30; archive kept in `/volume1/photos/backups/photoprism-final-2026-12-30/`)
- [x] Keep PhotoPrism README content in git history only; note retirement in README

### Phase 8 — Docs
- [x] README: Immich-only intro/architecture/structure, deploy-via-`git push nas`, updates/monitoring/alerts, mobile-sync troubleshooting, major-upgrade runbook, Tailscale key-expiry note, quick-recovery refresh
- [ ] README public-access (Cloudflare/Caddy) walkthrough still uses `prism.example.com` examples: clean up in Phase 9
- [ ] README: Cloudflare Access + share-proxy setup (Phase 9)

### Phase 9 — Public exposure (last: most legwork)
- [ ] Kuma "Immich (public)" monitor will fail once Access is on: add Access service-token headers to it (or bypass `/api/server/ping`)
- [ ] Put `photos.<your-domain>` behind Cloudflare Access (free; email one-time PIN; allow-list your emails)
- [ ] Serve public share links from a separate public host (e.g. `share.<your-domain>`) via `immich-public-proxy`, which only exposes shared content and never the login/API; set Immich's "External domain" for share links
- [ ] Phone app access: Tailscale when off-LAN, or Immich mobile custom headers with a Cloudflare Access service token
- [ ] Defense in depth: Cloudflare WAF rate limit on `/api/auth/login` (router: no port forwards, UPnP off — confirmed 2026-12-30)
- [x] Review existing share links: none exist (0 in baseline)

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

## Out of scope

- Off-site backup of originals
- Migrating off UGOS / hardware changes

## Open questions

- Alert channel: ntfy vs Pushover (decision matrix presented)

## Decisions

- 2026-12-30: PhotoPrism retired (unused; multi-library friction). Immich is the sole photo interface
- 2026-12-30: Cloudflare Access work moved to the final phase
- 2026-12-30: Postgres 19 migration as a separate phase after v4 settles (PG14 is EOL Nov 2026)
- 2026-12-30: Alerts: free or one-time cost only, no monthly fees; emergency-level alerts nice-to-have, not required. Push service: **Pushover** ($5 one-time); email copies not requested
- 2026-12-30: Off-site backup explicitly out of scope
- 2026-12-30: Single user today; friends & family accounts planned. NAS may become sole source of truth for some media (esp. video) → data-safety steps (backups before every upgrade, DB never auto-updated) are non-negotiable
