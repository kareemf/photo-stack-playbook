# Runbook: rebuilding after `/volume2` is lost

`/volume2` is a two-NVMe mirror (RAID1, since 2026-12-31). **One SSD failing is not a rebuild**: the volume keeps running, the heartbeat's RAID check alerts, and you swap the drive and repair the pool in UGOS (see the README's backup section). This runbook is for losing the whole volume: both SSDs, a corrupt pool, or an accidental delete. The design goal is that this costs **a few hours of rebuilding, not data**. Expect 1–2 hours, plus thumbnail regeneration running in the background.

Run everything on the NAS over SSH unless a step says otherwise. For the exact commands and output from when this stack was set up, see `OPS-LOG-2026-12.md`.

## What survives and what's lost

**Survives** (on the RAID array, `/volume1`):
- Photo originals (`/volume1/photos/originals`) and Immich uploads (`/volume1/photos/uploads/from-immich`)
- Immich's nightly database dumps (`/volume1/photos/uploads/from-immich/backups/immich-db-backup-*.sql.gz`)
- Manual dumps (`/volume1/photos/backups/immich/`)
- `.env` and `notion.env` copies (`/volume1/photos/backups/config/env-*.env`, `notion-*.env`)
- Notion exports (`/volume1/photos/backups/notion/`)
- Docker's images and named volumes (`/volume1/@docker`), including Caddy's data
- Tailscale's state (`/volume1/tailscale`), so the NAS keeps its tailnet name and IP

**Lost** (on `/volume2`):
- The repo working copy (`/volume2/scratch/photo-stack-playbook`), including `.env` and `notion.env`
- The Postgres data folder (`/volume2/@photostack/postgres`, kept outside any UGOS shared folder; see "Why `@photostack`" below)
- Immich's cache (`/volume2/scratch/immich/cache`): regenerates on its own
- Immich's thumbnails and previews (`/volume2/scratch/immich/thumbs`, ~12 GB): regenerated from the originals in step 7 (hours of CPU; the timeline shows blank tiles until then)
- Uptime Kuma's data (`/volume2/scratch/uptime-kuma`): monitors must be recreated, unless a recent archive exists in `/volume1/photos/backups/config/uptime-kuma-*.tgz` (step 8)
- The live Caddyfile (`/volume2/scratch/caddy/Caddyfile`): a copy is in git as `compose/Caddyfile`
- Scrutiny's data (`/volume2/scratch/scrutiny`): only SMART history and dashboard settings. It rebuilds itself on first start (the folders from step 4 are enough); re-set any changed dashboard settings

## Keep this runbook working

These must be true **before** the drive fails:
- **After every `.env` change**, save a copy to the RAID array:
  ```sh
  cd /volume2/scratch/photo-stack-playbook
  d=/volume1/photos/backups/config; mkdir -p "$d" && chmod 700 "$d"
  cp .env "$d/env-$(date +%Y%m%d-%H%M%S).env" && chmod 600 "$d"/env-*.env
  ```
- **After every `notion.env` change** (a cookie refresh), the same for the Notion cookies:
  ```sh
  cd /volume2/scratch/photo-stack-playbook
  d=/volume1/photos/backups/config
  cp notion.env "$d/notion-$(date +%Y%m%d-%H%M%S).env" && chmod 600 "$d"/notion-*.env
  ```
- **After every Caddyfile change**, commit the live file to the repo as `compose/Caddyfile`.
- **After every Uptime Kuma change** (a monitor or notification added or edited), archive its data to the RAID array. Kuma is down for a few seconds:
  ```sh
  d=/volume1/photos/backups/config; ts=$(date +%Y%m%dT%H%M%S)
  docker stop uptime_kuma; tar -C /volume2/scratch -czf "$d/uptime-kuma-$ts.tgz" --exclude='uptime-kuma/kuma.db.bak-*' uptime-kuma; docker start uptime_kuma
  chmod 600 "$d/uptime-kuma-$ts.tgz"
  ```
- **Watch the Healthchecks.io `immich-backup` check.** It alerts if no fresh nightly dump exists, which is the dump step 6 depends on.

## Steps

### 1. Replace the drive
In UGOS → Storage, create a storage pool (RAID1 across both NVMe slots) and volume, plus a shared folder named `scratch`.
If the new volume isn't `/volume2`, update every `/volume2/...` path in `.env` in step 3.

### 2. Restore the repo
The repo is public, so no GitHub key is needed:
```sh
git clone https://github.com/<you>/photo-stack-playbook.git /volume2/scratch/photo-stack-playbook
cd /volume2/scratch/photo-stack-playbook
git config receive.denyCurrentBranch updateInstead   # lets the laptop `git push nas <branch>`
git config core.fileMode false                      # ignore permission-bit noise on the NAS shares
ln -s ../.env compose/.env
```

### 3. Restore `.env`
```sh
cp "$(ls -t /volume1/photos/backups/config/env-*.env | head -1)" .env && chmod 600 .env
```
Restore `notion.env` **before the first `up`**. Otherwise `make all up` stops at the Notion container, because its secrets mount refuses a missing file:
```sh
cp "$(ls -t /volume1/photos/backups/config/notion-*.env | head -1)" notion.env && chmod 600 notion.env
```
If there's no copy, create it from `notion.env.example`; a stale copy only costs a cookie refresh (see the README's Notion section).

If the `.env` copy is missing or stale, rebuild it from `.env.example`. Each provider can re-issue its secret:
- Cloudflare tunnel token: Cloudflare Zero Trust → Networks → Tunnels
- Pushover user key and app tokens (`nas-watchtower`, `nas-diun`, `nas-scrutiny`; `nas-uptime-kuma` lives in Kuma's own data): pushover.net
- Healthchecks.io ping URLs (`nas`, `immich-backup`, `raid`, `disk`; `kuma` lives in Kuma's monitor): each check's page
- Scrutiny's `SCRUTINY_INFLUXDB_PASSWORD` and `SCRUTINY_INFLUXDB_TOKEN`: any new random values (`openssl rand -hex 24`); its history is gone with `/volume2` anyway

`DB_PASSWORD` can be a new value when restoring Immich's nightly dump (step 6): it's a single-database `pg_dump` and holds no roles or passwords. **Only if you restore a manual `pg_dumpall` dump instead** (`/volume1/photos/backups/immich/manual-*.sql.gz`), it brings back the old password: reuse the old value, or reset it afterwards to match `.env`:
```sh
docker exec immich_postgres psql -U postgres -c "ALTER USER postgres PASSWORD '<DB_PASSWORD from .env>';"
```

### 4. Recreate folders and the Caddyfile
```sh
mkdir -p /volume2/scratch/immich/cache /volume2/scratch/immich/thumbs /volume2/scratch/uptime-kuma \
         /volume2/scratch/scrutiny/config /volume2/scratch/scrutiny/influxdb \
         /volume2/scratch/caddy/certs /volume2/scratch/.cloudflared
cp compose/Caddyfile /volume2/scratch/caddy/Caddyfile
touch /volume2/scratch/immich/thumbs/.immich
```
The `.immich` marker matters: the restored database records that the thumbnails folder was already set up, so Immich's startup folder check refuses to start without the marker ([system integrity](https://docs.immich.app/administration/system-integrity)).
The Postgres folder lives at the volume's top level, outside the share. Creating it needs root, which `reem` doesn't have, so create it from a throwaway container:
```sh
img=$(docker compose --env-file .env -f compose/immich.yml config --images | grep postgres)
docker run --rm --network none -u 0 -v /volume2:/v --entrypoint sh "$img" -c '
  mkdir -p /v/@photostack/postgres && chmod 0711 /v/@photostack &&
  chown 999:999 /v/@photostack/postgres && chmod 0700 /v/@photostack/postgres'
```
`.env` must have `DB_DATA_LOCATION=/volume2/@photostack/postgres`.

### 5. Create the Immich containers, but start only Postgres
This creates an empty database:
```sh
docker compose --env-file .env -f compose/immich.yml create
docker start immich_postgres && sleep 15
```

### 6. Restore the newest database dump
This is the official procedure from [Immich's backup and restore guide](https://docs.immich.app/administration/backup-and-restore); check it for changes first.
Immich's nightly dumps (`immich-db-backup-*.sql.gz`) are single-database `pg_dump`s: restore them **into the `immich` database**, which step 5 created empty. (Piped into `postgres` instead, the tables land in the wrong database and Immich starts with an empty library.)
Tested 2027-01-02 with that night's dump against Postgres 19 in a throwaway container: 19 seconds, no errors, and every count matched the live database (assets, albums, faces, smart search, vchord version).
```sh
f=$(ls -t /volume1/photos/uploads/from-immich/backups/immich-db-backup-*.sql.gz | head -1); echo "$f"
gunzip --stdout "$f" \
  | sed "s/SELECT pg_catalog.set_config('search_path', '', false);/SELECT pg_catalog.set_config('search_path', 'public, pg_catalog', true);/g" \
  | docker exec -i immich_postgres psql --dbname=immich --username=postgres
```
A **manual** `pg_dumpall` dump (`manual-*.sql.gz`, taken before upgrades) is a whole-cluster dump: restore it with `--dbname=postgres` instead. Two errors are then expected and harmless: `current user cannot be dropped` and `role "postgres" already exists`. Tested 2026-12-30 (24 seconds, counts matched).

### 7. Start everything and verify
```sh
make all up
docker exec immich_postgres psql -U postgres -d immich -tAc 'select count(*) from asset where "deletedAt" is null;'
```
- **Asset count:** close to the last known count. Anything uploaded after the dump was taken is missing from the database, though the files are still on disk.
- **Immich's logs:** `docker logs immich_server` shows `No schema drift detected`.
- **Tailscale:** `tailscale ping nas` from the laptop answers with the same IP as before.
- **Thumbnails:** Administration → Jobs → Generate Thumbnails → **Missing**.
- **Healthchecks.io:** all three checks (`nas`, `immich-backup`, `raid`) get pings again within 10 minutes.
- **Phone:** a new photo reaches Immich.
- **Public hosts:** `https://share.<your-domain>/share/healthcheck` returns 200, and `https://photos.<your-domain>` asks for the Cloudflare sign-in. Tunnel routes, Access, service tokens and the rate limit all live in Cloudflare, so nothing there needs rebuilding.

### 8. Rebuild Uptime Kuma
If `/volume1/photos/backups/config/uptime-kuma-*.tgz` exists, restore the newest one instead (`docker stop uptime_kuma`, extract it into `/volume2/scratch/`, `docker start uptime_kuma`) and skip the rest of this step.

Otherwise Kuma starts empty. Open `http://<nas>:3001` and **claim the admin account immediately**; until you do, anyone on the LAN can.
Then:
- Add the Pushover notification: the **nas-uptime-kuma** app token, priority High, "Default enabled" on.
- Recreate the monitors listed in the README under "Updates, Monitoring & Alerts", each with 2 retries.
- The "Immich (public)" monitor needs the `uptime-kuma` Access service token's headers. The secret is on the laptop in `~/.config/photo-stack/access-tokens/uptime-kuma.env`. If it's lost, create a new token in Zero Trust and add it to the "app service tokens" policy.

### 9. Laptop
Nothing changes. `git push nas <branch>` keeps working because the NAS path is the same.

## Why `@photostack`
UGOS's File Manager service applies its own default permissions to folders inside a **shared folder** when it finds them without its metadata, for example when someone browses the share. On 2026-12-30 this stripped every permission bit from the Postgres files in `scratch`, and Immich returned 500 errors until they were restored (see the ops log).

Postgres runs as a non-root user (uid 999) and refuses to start unless its files are owner-only, so it's the one container whose data must stay out of shared folders. The other containers run as root, so their data in `scratch` isn't affected.

Folders whose names start with `@` at a volume's top level aren't shared folders. UGOS keeps its own there too (`@docker`, `@appstore`, `@home`, `@tmp`). `@photostack` follows that convention under a name UGOS will never use itself. Synology uses `@appdata` for the same purpose.

**Don't create a shared folder over `@photostack`, and don't put Postgres data back in `scratch`.**
