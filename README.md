# 📸 Immich Photo-Stack Setup Playbook

A guide to deploying and operating a self-hosted photo management stack.

## Goal
Run [Immich](https://immich.app) (a Google Photos analog for mobile photo uploads, browsing and sharing) on a **Docker-capable NAS** (or a Mac with NAS storage), using:

* NAS storage (RAID) for originals and uploads; local SSD/NVMe for databases and caches
* Tailscale for private remote access, Cloudflare Tunnel for public sharing
* Automatic patch/minor updates (Watchtower), notify-only major-version alerts (Diun)
* Monitoring with push alerts (Pushover): Uptime Kuma inside, Healthchecks.io outside
* Version-controlled configuration, deployed with `git push nas`

!!! Note "PhotoPrism was retired (Dec 2026)"
  The stack originally paired Immich with [PhotoPrism](https://photoprism.app) for metadata curation. In practice two libraries were too much friction, and Immich alone is sufficient. PhotoPrism's final DB dump and sidecar YAML metadata were archived to `/volume1/photos/backups/photoprism-final-2026-12-30/`. See git history (before `maintenance/2026-12`) for its setup docs.

### 🔄 Daily Usage / Workflow

1. **Auto uploads from phones** → Immich → `/photos/uploads/from-immich/`
2. **Browse & share** → Immich also reads `/photos/originals` (external library, read-only)
3. **Backups** → Immich dumps its DB daily (02:00) to `<UPLOAD_LOCATION>/backups`; the heartbeat alerts if one is missing
4. **Updates** → Watchtower applies patch/minor updates nightly; Diun pushes when a new Immich major is out (upgrade by hand, see [Upgrading Immich across major versions](#upgrading-immich-across-major-versions))
5. **Remote access** → Tailscale (private) or Cloudflare Tunnel + Caddy (public)

### Documentation Principles
* Automate where possible, document what remains
* Make things configurable with reasonable defaults

## 🧬 Architecture Overview

```mermaid
graph TD
  A[Mobile Devices 📱] -->|Auto Upload: local URL on Wi-Fi| B(Immich)
  A -->|Away: Cloudflare Tunnel or Tailscale| G(Caddy)
  G --> B
  B -->|Read-only external library| C[/NAS: /photos/originals/]
  B -->|Uploads| U[/NAS: /photos/uploads/from-immich/]
  B -->|Daily DB dump| E[/uploads/from-immich/backups/]
  W(Watchtower + Diun) -->|updates / notices| P[Pushover 📲]
  K(Uptime Kuma) -->|down alerts| P
  H(heartbeat) -->|pings| HC[Healthchecks.io]
  HC -->|NAS silent / backup stale| P

  subgraph "UGREEN DXP4800 Plus (Docker host)"
    B
    G
    W
    K
    H
    C
    U
    E
  end
```

### 🧩 Summary Table

| Task                    | Tool                     | Notes                                           |
| ----------------------- | ------------------------ | ----------------------------------------------- |
| Auto uploads & sharing  | Immich                   | Mobile → NAS                                    |
| Private access          | Tailscale                | Encrypted mesh VPN; disable node key expiry     |
| Public sharing          | Cloudflare Tunnel + Caddy| HTTPS + custom domain, no port forwarding       |
| DB backups              | Immich built-in          | Daily 02:00 → `<UPLOAD_LOCATION>/backups`       |
| Patch/minor updates     | Watchtower (fork)        | Nightly 3AM; DBs opted out                      |
| Major-version notices   | Diun                     | Notify-only                                     |
| Service monitoring      | Uptime Kuma              | Containers + public URL → Pushover              |
| Dead-man's switch       | Healthchecks.io          | NAS alive + backup freshness → Pushover/email   |

## 📂 Repository Structure

```
photo-stack/
├── compose/
│   ├── immich.yml
│   ├── caddy.yml
│   ├── cloudflare.yml
│   ├── tailscale.yml
│   ├── watchtower.yml      # Watchtower + Diun
│   ├── monitoring.yml      # heartbeat + Uptime Kuma
│   └── diun/images.yml
├── scripts/
│   ├── heartbeat.sh        # Healthchecks.io pings (tests in scripts/tests/)
│   ├── setup_nas_mount.sh  # Mac host only
│   └── ...
├── Caddyfile.example
├── .env.example
├── OPS-LOG-2026-12.md      # command-by-command record of the Dec 2026 recovery
├── SPEC-2026-12-maintenance.md
└── README.md
```

## 📂 NAS Directory Structure

```
/volume1/photos/                    # RAID array
├── originals/                      # Main library (RAW/JPG/Video, Insta360/), Immich external library (read-only)
├── uploads/from-immich/            # Immich UPLOAD_LOCATION (originals, encoded-video)
│   └── backups/                    # Immich daily DB dumps
└── backups/                        # Manual dumps, archives
    ├── immich/
    └── photoprism-final-2026-12-30/

/volume2/                           # NVMe RAID1 (2× 1 TB mirror, since 2026-12-31)
├── @photostack/postgres/           # DB_DATA_LOCATION: NOT in a shared folder (see below)
└── scratch/                        # UGOS shared folder
    ├── immich/cache/               # IMMICH_CACHE_LOCATION (v4+)
    ├── immich/thumbs/              # THUMB_LOCATION: timeline thumbnails + previews (regenerable)
    ├── uptime-kuma/                # UPTIME_KUMA_DATA_LOCATION
    ├── caddy/Caddyfile             # CADDYFILE_TARGET (copy in git: compose/Caddyfile)
    └── photo-stack-playbook/       # this repo (deploy target)
```

There is no SSD cache in front of `/volume1`. The NVMe that held it now mirrors `/volume2`, and the thumbnails moved there instead (see `SPEC-2026-12-maintenance.md`, Phase 6a). A cache could only ever have sped up reads (UGOS created it writethrough), and Volume 1 sustains 177–224 MB/s of writes, far more than Wi-Fi uploads reach.

> ⚠️ **Keep Postgres data out of UGOS shared folders.** UGOS's File Manager can re-apply its default permissions across a share while you browse it. Postgres runs as a non-root user and needs owner-only files, so this breaks it. It happened on 2026-12-30, causing a 16-minute outage with Immich returning 500 errors. Its data lives in `/volume2/@photostack/postgres` instead. The details are in [RUNBOOK-rebuild-volume2.md](RUNBOOK-rebuild-volume2.md#why-photostack).

## 🧮 Setup Instructions

### Clone Repo

```sh
git clone git@github.com:kareemf/photo-stack-playbook.git
cd photo-stack-playbook
```

### Create .env File

```sh
cp .env.example .env
ln -s .env compose/.env
```

### Create Local Database Directories

On the host machine storage device

Put your database files (a couple GBs) on a local drive, ideally SSD

```sh
mkdir -p ~/immich/
```

### Setup NAS Directories 

On your storage device

!!! note: replace `/volume1` with the appropriate value for your NAS

```sh
mkdir -p /volume1/photos/{originals,uploads/from-immich,backups/immich}
```

...or do it manually

!!! Note
  Potential Gotcha: Keep Immich read-only on /photos/originals to avoid metadata clashes

### Persistent Mount of NAS on Mac

Mount the NAS's photos folder on a Mac (e.g. to copy camera footage into `originals/`). The NAS shares it over **NFS only; SMB is turned off**, so Finder's `smb://` won't connect.

Use the helper script. Set `NAS_HOST` (the NAS's `.local` hostname), `NAS_NFS_EXPORT` (`/volume1/photos`) and optionally `NAS_MOUNT_POINT` in `.env`:

```bash
./scripts/setup_nas_mount.sh --dry-run   # preview actions
./scripts/setup_nas_mount.sh             # asks for sudo, then: mount -t nfs -o vers=3,inet,resvport,rw,hard,tcp …
```

Equivalent one-off command:

```bash
mkdir -p ~/NAS/photos
sudo mount -t nfs -o vers=3,inet,resvport,rw,hard,tcp <nas-host>.local:/volume1/photos ~/NAS/photos
```

- **Mount point:** the default is `~/NAS/photos`. It's under your home folder, so creating it needs no sudo and it survives reboots. `/Volumes/...` would need `sudo mkdir` and can be cleaned out by macOS.
- **Why `inet`:** the NAS's NFS rule (UGOS → File Services → NFS) allows this Mac **by hostname**. A `.local` name makes macOS try IPv6 first, and the NAS can't match the IPv6 address to the hostname, so its log shows `refused mount request … unmatched host`. `inet` forces IPv4, so the hostname keeps working without hard-coding IPs.
- **Why `resvport`:** the NAS's NFS share only accepts connections from privileged (reserved) client ports.
- **Finder's `nfs://` doesn't work** with this NAS, even with these options set in `/etc/nfs.conf`. Use the script or the command above, then drag `~/NAS/photos` into Finder's sidebar.
- **To diagnose a failed mount,** read the NAS's view: `ssh <nas> 'grep rpc.mountd /var/log/syslog | tail'`. "authenticated" means the NAS accepted the request; "refused … unmatched host" or "not exported" says why it didn't.
- **Before running `--autofs`,** remove any old map with a stale IP or credentials in `/etc/auto_master.d/` and `/etc/auto_*`. Old SMB-era maps stored the NAS password in plain text.

Re-run the script after reboots to remount manually. Unmount with `sudo umount "$NAS_MOUNT_POINT"`.

Optional: Let the script configure **autofs** (requires sudo) so the share mounts on first access and remounts automatically:

```bash
./scripts/setup_nas_mount.sh --autofs
```

This drops a direct map in `/etc/auto_master.d/photo-stack.autofs` and `/etc/auto_photo_stack`. 

!!! Note "Empty folders on host / lazy mounting"
  `autofs` may make the mount point visible but not actually load its content until it is accessed.
  After enabling, trigger the mount by explicitly accessing it (including the trailing slash):  
  ```sh
  source .env && ls -al "$NAS_MOUNT_POINT"
  ```
  
!!! Note "Empty folders in container"
  If your host machine has correctly mounted the NFS drive(s) (`source .env && ls "$NAS_MOUNT_POINT"/originals` returns expected content) but your containers' report them as empty (`docker compose --env-file .env -f compose/immich.yml exec immich-server ls -al /originals` is empty), then
  - Restart the container. NFS mounts after container boot aren't propagated: `docker compose --env-file .env -f compose/immich.yml restart immich-server`
  - Check NFS permissions. Make sure that "All users mapped as admin" is enabled so that Docker's users have access to the host user's mounts

Remove `/etc/auto_photo_stack` and the snippet from `/etc/auto_master.d` if you ever want to undo it.


Spot check with
```sh
mount | grep nfs
```

You should see something like

> <nas-host>.local:/volume1/photos on /Users/<you>/NAS/photos (nfs, …)


If you change `NAS_MOUNT_POINT`, remember to update any Docker bind mounts (see the files in `compose/`) so they point to the same path.

### 🐳 Docker Compose

#### Docker Desktop: Increase Resource Allocations
Immich's machine learning (smart search, faces) is resource intensive

Docker Desktop -> Settings -> Resources:
- Swap: at least 4GB
- Memory: max out or close
- CPU limit: max out or close

!!! Note: "Signs of insufficient resources"
  You'll know you don't have sufficient memory allocated if/when containers terminate with `Error 137`, which is an out-of-memory exception 

Apply and restart

#### FYI: Makefile Helpers
Keeps the `.env` file wired in and lets you control each stack (`immich`, `caddy`, `cloudflare`, `tailscale`, `watchtower`, `monitoring`) or `all`:


!!! Note: Installing `make`
  On Mac OS, running `make` should prompt you to install Xcode Command Line Tools if you haven't already. 

  For Debian based Linux distros such as what might be on a NAS , if `which make` is empty
  ```sh
  sudo apt update
  sudo apt --fix-broken install # if necessary
  sudo apt install make
  ```

Once `make` is installed, the following commands are some of those available:

```bash
make pull # Refresh images for all stacks
make immich pull
make caddy pull
make watchtower pull

make up # Start all stacks
make immich up
make caddy up
make watchtower up

make down # Stop all stacks
make immich down
make caddy down
make watchtower down

make logs follow
make immich logs
make caddy logs
make watchtower logs
make logs # Aggregated tail logs for all stacks (tail=100, follow)
```

Internally the Makefile shells out to `docker compose --env-file .env -f compose/<stack>.yml …`.
Override `ENV_FILE`, `STACK`, or `TAIL` on the command line if needed (e.g. `make STACK=immich TAIL=200 logs`).

#### Deploying Changes to the NAS

The repo on the NAS (`/volume2/scratch/photo-stack-playbook`) is a push target. Edit on your laptop, commit, then:

```sh
git remote add nas reem@<nas-host>:/volume2/scratch/photo-stack-playbook   # once
git push origin <branch> && git push nas <branch>
```

The NAS repo has `receive.denyCurrentBranch=updateInstead` (the push updates its files, and is refused if files were edited on the NAS directly) and `core.fileMode=false` (NAS ACLs make every file executable). The NAS needs no GitHub credentials.

Pushing updates files only. Apply with `make <stack> up`, which recreates only containers whose config changed. A reboot just *restarts* containers with their old config.

#### Updates, Monitoring & Alerts

All alerts go to **Pushover**, one Pushover application per sender so each shows its own name and icon: `nas-watchtower` and `nas-diun` (`PUSHOVER_TOKEN_WATCHTOWER`, `PUSHOVER_TOKEN_DIUN` in `.env`, plus `PUSHOVER_USER_KEY`), `nas-uptime-kuma` (token set in Kuma's UI), and Healthchecks.io (its own integration).

**Updates** (`make watchtower up`, `compose/watchtower.yml`)
- **Watchtower** ([nicholas-fedor fork](https://github.com/nicholas-fedor/watchtower); the original containrrr image is archived) runs nightly at 3AM. It applies whatever each container's **pinned tag** points to: `immich-*:v4` → latest v4.x.y, never v5; `caddy:2` → 2.x. It pushes only when something was updated or failed.
- **Databases are never auto-updated**: `immich_postgres` and `immich_redis` carry `com.centurylinklabs.watchtower.enable=false`.
- **Diun** watches the Immich repo and pushes when a new **major** (`vN.0.0`) appears. It changes nothing. See [Upgrading Immich across major versions](#upgrading-immich-across-major-versions).

**Monitoring** (`make monitoring up`, `compose/monitoring.yml`)
- **Uptime Kuma** (http://<nas>:3001) checks the containers' health and loads the public URLs through Cloudflare, and pushes on failure. ⚠️ Claim the admin account immediately after the first start, because anyone on the LAN can.
  - **Away from home:** open the dashboard over Tailscale, at `http://<tailscale-node>:3001` (MagicDNS name, e.g. `http://nas:3001`). It's deliberately **not** published on a public hostname: Pushover alerts already reach you anywhere, Healthchecks.io is the outside view when the NAS itself is down, and Kuma has the Docker socket mounted, so a compromised Kuma would control the NAS.

  <details><summary>Uptime Kuma setup</summary>

  1. First start: database type **SQLite**, then create the admin account (store it in a password manager)
  2. Settings → Notifications → Setup Notification: **Pushover** (user key + app token from `.env`), priority High. Check **Default enabled** and **Apply on all existing monitors**, then Test and Save
  3. Settings → Docker Hosts: name `nas`, Socket, `/var/run/docker.sock`
  4. Monitors (all with Retries: 2):

     | Name | Type | Target | Interval |
     |---|---|---|---|
     | Immich API (internal) | HTTP(s) | `http://immich_server:2283/api/server/ping` | 60s |
     | Immich (public) | HTTP(s) | `https://photos.<your-domain>/api/server/ping`, with Headers `{"CF-Access-Client-Id":"…","CF-Access-Client-Secret":"…"}` from the `uptime-kuma` Access service token | 300s |
     | Immich - Share (public) | HTTP(s) | `https://share.<your-domain>/share/healthcheck` (the share proxy pings Immich internally; `/api/*` is 404 there by design) | 300s |
     | immich_server / immich_postgres / immich_redis | Docker Container | container name, host `nas` | 60s |
     | immich_machine_learning | Docker Container | `immich_machine_learning` | 120s |
     | cloudflared / caddy | Docker Container | container name | 60s |
     | tailscale | Docker Container | `tailscale` (or the UGOS-created `tailscale_tailscale-1`) | 120s |

  Kuma reaches `immich_server` by name because it shares the `photo_net` Docker network. A Docker Container monitor goes down when the container stops, restarts in a loop, or reports unhealthy. Watchtower, Diun and the heartbeat aren't monitored here: if the heartbeat stops, Healthchecks.io alerts.
  </details>
- **heartbeat** (`scripts/heartbeat.sh`) pings [Healthchecks.io](https://healthchecks.io) every 10 minutes: `HC_PING_URL_NAS` (alive), `HC_PING_URL_BACKUP` (newest Immich DB dump < 26h old and > 1MB) and `HC_PING_URL_RAID` (every md array complete: a dead drive in the RAID6 or the `/volume2` mirror pings `/fail`, naming the array and any rebuild progress). If pings stop, Healthchecks.io alerts you. That covers what nothing on the NAS can report: the NAS itself, or the internet, being down. Run the tests with `sh scripts/tests/test_heartbeat.sh`.

💡 Handy commands once everything is up and running
```sh
make immich down && make immich up && make immich logs follow
```

#### Manual Commands
```bash
# Start Immich
make immich pull
make immich up
```

#### Check Container Logs and Health

```sh
docker ps
```

```sh
make logs
```

OR

```sh
docker compose --env-file .env -f compose/immich.yml logs -f --tail=100 immich-server
```

!!! Note
  You might see `Error: connect ECONNREFUSED 172.18.0.4:5432` from `immich_server` in the logs initally. This is normal while containers are still starting up
 
#### Addresses

Immich should be available at http://127.0.0.1:2283/

### Immich:

#### Import Read-Only Library
Official docs: https://docs.immich.app/features/libraries/

##### Add library
* Login. 
* Go to http://localhost:2283/admin/library-management
* Add `/originals` when asked for the path, which should line up with the volume mounted in immich.yml (`${NAS_MOUNT_POINT}/originals:/originals:ro`)
* Hit Validate
* Hit Save

##### Exclude raw camera files

> Raw files stay archived on the NAS for re-editing; Immich shows only the exports.

- Official docs: https://docs.immich.app/features/libraries/

* Menu -> Scan Settings -> Add exclusion pattern
* Add each of these:
  * `**/*.{arw,cr2,cr3,dng,nef,orf,pef,raf,rw2,srw}`: still-camera RAW (e.g. Fujifilm `.raf`)
  * `**/*.{insv,insp,lrv}`: Insta360 raw 360° video and photos, plus low-res proxies. Immich treats `.insv` as plain MP4 and would show unwatchable side-by-side fisheye footage (and transcode hour-long files for nothing).
* Hit Save

##### Adding camera footage (Fujifilm, Insta360, …)

Copy it straight into the external library on the NAS, not through the Immich app. Uploading would duplicate the file into `UPLOAD_LOCATION` and transcode it.

```
/volume1/photos/originals/
  Insta360/
    2026-12-24 Event/            # raw .insv/.insp/.lrv: archive, excluded from Immich
    2026-12-24 Event exports/    # reframed MP4s from Insta360 Studio/app: shown in Immich
  5-17-25 Some Shoot/            # Fujifilm .raf (excluded) + in-camera JPGs
  5-17-25 Some Shoot exps/       # edited exports
```

- **Copy:** Finder over SMB is fine for occasional files. For multi-GB files use resumable rsync:
  ```sh
  rsync -av --progress --partial "/path/to/Event/" "<nas-user>@<nas-host>:/volume1/photos/originals/Insta360/Event/"
  ```
- **Then:** Administration → External Libraries → **Scan**, so the files appear immediately rather than at the next scheduled scan.
- **Avoid duplicates:** if a clip is already in Apple Photos (and so backed up by the phone app), archive only its raw file here, not another MP4 export. Messages and WhatsApp copies are recompressed; don't archive those.

!!! Note
  If you add additional volumes, expose them to both `immich-server` and `database`

#### Enable network-based connection switching.

When on Wi-Fi, use a local device address instead of going through Cloudflare Tunnel. That eliminates Cloudflare's 100MB file transfer limit as a factor. In general, should just be faster since transfers stay on local network without a trip through the internet. 

Use your `IMMICH_PUBLIC_DOMAIN` (e.g. https://immich.example.com) as the "External Network" URL and a local address for the Local Network URL (e.g. http://nas.local:2283)

!!! Note "Cloud flare Tunnel has a 100mb file limit"
If you notice that movie backups are getting stuck and blocking other transfers, you're likely running into this file size issue. Switch to a local/direct connection that doesn't rely on tunneling.

#### Mobile app: photos not uploading

Symptoms: the Backup screen says everything is backed up, but timeline thumbnails show a crossed-out cloud ("on device only"), and the server gets no uploads. **Trust the icons.** The counts only cover what's in the app's local index.

1. Check the server version is supported by the app. A v4 app needs a v3+ server: `curl -s https://<domain>/api/server/version`
2. Turn on app logging: Settings → Advanced → Troubleshooting on, log level FINEST. Toggle backup, wait, then export the log. `DeviceSyncService | No media changes detected. Skipping sync` with only a handful of upload candidates means the **local index is stale**.
3. Fix: Settings → Sync Status → **Reset SQLite Database**. This is the app's local DB only; the server and Apple Photos are untouched. Then re-enter the server URL, log in, set up networking (local/external URLs), **re-select backup albums** (the reset clears them, and the screen may show a cached list), and turn backup on.
4. Keep the app in the foreground on Wi-Fi (local URL) while plugged in. iOS throttles background work.
5. **Uploads stall every few hundred items** ("Ready" drains to 0 and "Preparing" stops moving; a restart buys another batch): the phone is out of free space. With Optimize iPhone Storage, the app has to download each full-size original from iCloud before it can fingerprint it, and that needs free space. Free up several GB (e.g. offload or delete a large app) and it runs through. For large backlogs, see Free Up Space below.

**Free Up Space** (app Settings) deletes already-backed-up items from the phone. With iCloud Photos on, that **also deletes them from iCloud and every signed-in device**, leaving Immich as the only copy. They sit in Recently Deleted for 30 days (restorable, but still using space), and space comes back only when you empty it. To target videos only, set *Keep on device → Always keep: All photos*. Before emptying Recently Deleted, spot-check that a few of the videos play in full in the Immich web app.

Errors like `Asset not found on device … iCloud` / `PHPhotosErrorDomain 3201` / 0 B files are iCloud originals iOS can't provide (e.g. assets edited in other apps). Fix them in Apple Photos (Revert / Duplicate); they're not a server problem.

### Upgrading Immich across major versions

Watchtower never crosses a major (`IMMICH_VERSION=v4` stays on v4). When Diun pushes "vN.0.0 available":

1. Read the release notes and the migration guide (`https://immich.app/blog/vN-migration`). Diff the official `docker-compose.yml` (`https://github.com/immich-app/immich/releases/download/<tag>/docker-compose.yml`) against `compose/immich.yml`.
2. Make sure the phone app's version is supported by the target server (and vice versa).
3. Back up and verify:
   ```sh
   f=/volume1/photos/backups/immich/manual-pre-vN-$(date +%Y%m%dT%H%M%S).sql.gz
   docker exec -t immich_postgres pg_dumpall --clean --if-exists --username=postgres | gzip > "$f"
   gzip -t "$f" && zcat "$f" | grep -c '^CREATE TABLE'
   ```
4. Record baseline counts (assets, albums, users), e.g. `select count(*) from asset;` via `docker exec -i immich_postgres psql -U postgres -d immich`.
5. Update `compose/immich.yml` on a branch, then `git push nas`. Validate and preview with `IMMICH_VERSION=vN docker compose --env-file .env -f compose/immich.yml config --images`.
6. Pull first, while the old version keeps serving: `IMMICH_VERSION=vN docker compose --env-file .env -f compose/immich.yml pull`
7. Switch: set `IMMICH_VERSION=vN` in `.env`, then `make immich up`.
8. Verify: logs show migrations succeeded, "No schema drift detected", and listening on vN; counts match the baseline; web login and live updates work; the phone backs up.

Don't skip majors: go v2 → v3 → v4, one at a time. Postgres major upgrades are a separate step; Immich ships an in-place `…-upgrade` image (see the v4 migration guide), so do it on its own day with its own backup. The database moved from Postgres 14 to 19 this way in Dec 2026; the exact steps, log lines and rollback are in `OPS-LOG-2026-12.md`. The upgrade leaves the old cluster in `<DB_DATA_LOCATION>/14.bak`; delete it once the new version has run stably and a nightly backup has succeeded.

## 💾 Backups

### Database (automatic)
Immich's built-in backup job (Administration → Settings → Backup) dumps the database daily at 02:00 to `<UPLOAD_LOCATION>/backups` on the RAID array. The heartbeat container pings Healthchecks.io only while the newest dump is under 26 hours old, so a missed backup sends an alert.

Take a manual `pg_dumpall` before any major upgrade or Postgres change (see the upgrade runbook above). Keep those dumps in `/volume1/photos/backups/immich/`.

To restore, follow [Immich's backup and restore guide](https://docs.immich.app/administration/backup-and-restore).

### What the database backups don't cover
- **Photo and video originals:** on the RAID array only. RAID survives up to two failed drives, but not deletion, theft, fire or the NAS itself failing. Off-site backup is out of scope for now. That matters more once Free Up Space removes items from iCloud.
- **`.env` (secrets):** not in git, and it lives on `/volume2`. Save a copy to `/volume1/photos/backups/config/` after every change; the command is in the runbook below.
- **Everything else on `/volume2`** (an NVMe mirror: it survives one SSD failing, but not deletion or both failing): the repo working copy, the Postgres data folder, Immich's cache and thumbnails, Uptime Kuma's data and the live Caddyfile. All of it can be rebuilt in a few hours without losing data.

### If one `/volume2` NVMe fails
The heartbeat's RAID check alerts and the volume keeps running on the other SSD. Replace the drive and repair the pool in UGOS (Storage → Storage Pool 2), then confirm `cat /proc/mdstat` shows `md3 … [2/2] [UU]`.

### If `/volume2` is lost (both NVMes, or a corrupt pool)
Follow **[RUNBOOK-rebuild-volume2.md](RUNBOOK-rebuild-volume2.md)**. It covers what survives, what to keep up to date beforehand, and step-by-step rebuild and database restore (the restore was tested against Postgres 19).

> The old Mac-era scripts (`backup_photo_dbs.sh`, `setup_backup_launch_agent.sh`) were removed in Dec 2026. They are still in git history. If the old Docker host still has the `com.user.photo-backup-dbs` launch agent, remove it with `launchctl unload ~/Library/LaunchAgents/com.user.photo-backup-dbs.plist && rm ~/Library/LaunchAgents/com.user.photo-backup-dbs.plist`.

---

## 🔐 Secure Remote Access + Pretty Names

### Private Remote Access With Tailscale

Use **Tailscale** for private, end-to-end encrypted access to your stack without touching router port-forwarding.

📘 **Documentation:**

* [Getting Started with Tailscale](https://tailscale.com/kb/1032/install)
* [MagicDNS](https://tailscale.com/kb/1081/magicdns)

Typical access pattern:

* Immich → `http://nas.<tailnet>.ts.net:2283` (or via Caddy with Tailscale certs)

!!! Note "Disable key expiry for the NAS"
  Tailscale node keys expire (~180 days by default). A headless server silently drops off the tailnet when that happens (this caused a months-long outage in 2026). In the admin console: Machines → the NAS → **Disable key expiry**.

Use [Access Control Lists (ACLs)](https://tailscale.com/kb/1018/acls) to restrict access by user or device.
For secure collaboration, grant Tailnet access to trusted family devices only.

Note that you do not need to run the Caddy container if this is where you plan to stop.

### Public Remote Access (Sharing with Non-Tailnet Users) + Custom Domains

#### Choose your exposure model
- **Cloudflare Tunnel** (no port-forwarding, works with custom domains `immich.example.com` / `prism.example.com`)
  - No additional costs beyond domain registration
- **Public DNS + Caddy (Let’s Encrypt)**: requires DNS control over `example.com` *and* ports 80/443 reachable from the internet.
    - Additional cost of ~$5+ per month for a VPS 
    - Additional security considerations if port-forwarding on home router

In either case, the end state should be 
- `immich.example.come` and `prism.example.come` are globally accessible
- Your home stack stays private behind Tailscale and/or Cloudflare
- End‑to‑end encryption with TLS certificates

#### Cloudflare Tunnel (Easiest)

Like Tailscale Funnel, [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/) keeps services private but reachable without port-forwarding or setting up a VPS. Unlike Funnel, it supports custom domains 

**Benefits:**
- No router port-forwarding required
- No VPS costs (~$5/month savings vs DigitalOcean)
- Cloudflare handles DDoS protection and TLS termination
- Works on free tier

**Requirements:**
- Domain registered with Cloudflare. Partial CNAME setup [not supported on free tier](https://developers.cloudflare.com/dns/zone-setups/partial-setup/))
- `cloudflared` daemon running on a machine (same host as Docker or separate)

##### Configuration Options

The setup varies based on two key decisions:

| Decision            | Option A (Recommended) | Option B                    | Notes                       |
| ------------------- | ---------------------- | --------------------------- | --------------------------- |
| **TLS Termination** | Cloudflare handles TLS | Caddy handles TLS           | Option A is simpler         |
| **Tunnel Location** | Same machine as Docker | Different machine (VPS/NAS) | Same machine = less latency |

**Configuration Matrix:**

| Scenario                               | Cloudflare Tunnel Target         | Caddyfile Domain Syntax        | X-Forwarded-Proto Header | Notes                |
| -------------------------------------- | -------------------------------- | ------------------------------ | ------------------------ | -------------------- |
| **Cloudflare TLS + Same Machine**      | `http://localhost:80`            | `http://{$PUBLIC_DOMAIN}`      | `https`                  | Recommended setup    |
| **Cloudflare TLS + Different Machine** | `http://mac.tailnet.ts.net:80`   | `http://{$PUBLIC_DOMAIN}`      | `https`                  | Tunnel on VPS/laptop |
| **Caddy TLS** (advanced)               | `https://mac.tailnet.ts.net:443` | `{$PUBLIC_DOMAIN}` (no prefix) | `{http.request.scheme}`  | Caddy manages certs  |

##### Setup: Cloudflare TLS + Same Machine (Recommended)

This setup assumes `cloudflared` runs on the same machine as your Docker containers.

###### 1. Use the bundled Docker Compose service

Use  `compose/cloudflare.yml` if you don’t want to `brew install cloudflare`

Add `CLOUDFLARE_TUNNEL_TOKEN` to `.env`. The compose service already binds `${HOME}/.cloudflared` into `/home/nonroot/.cloudflared`, so `cloudflared` will find `cert.pem` there automatically after you run `tunnel login` once.

Then

```bash
make cloudflare pull
```

###### 2. Authenticate with Cloudflare

Create the credentials directory and set proper permissions:

**2a If Running On Mac**
Create the default `CLOUDFLARE_CERTS_DIR`
```bash
mkdir -p ~/.cloudflared
```

Login

```bash
docker compose --env-file .env -f compose/cloudflare.yml run --rm cloudflare tunnel login
```

**2b If Running On NAS**
On NAS (Synology or similar), you need to ensure the `nonroot` user (UID 65532) can write to the directory:

```bash
# On NAS - use the path from CLOUDFLARE_CERTS_DIR in your .env
sudo mkdir -p /volume2/.cloudflared
sudo chown 65532:65532 /volume2/.cloudflared
sudo chmod 777 /volume2/.cloudflared
```

Then run the login command:

```bash
# On NAS
docker compose --env-file .env -f compose/cloudflare.yml run --rm cloudflare tunnel login
```

---

This opens a browser for authentication and downloads credentials to the mounted directory.

In either case, verify that you have a `cert.pem` file in your `CLOUDFLARE_CERTS_DIR` location

Once logged in, you can manage the tunnel container with:

```bash
make cloudflare up     # start or restart the tunnel
make cloudflare logs follow  # tail tunnel output
make cloudflare down   # stop the tunnel
```

###### 3. Create a tunnel

```bash
docker compose --env-file .env -f compose/cloudflare.yml run --rm cloudflare tunnel create photos-tunnel
```

Note the tunnel ID shown in the output (e.g., `a1b2c3d4-e5f6-...`).

###### 4. Configure DNS routing

Setup through the web GUI or create `~/.cloudflared/config.yml`:

!!! Note: localhost:80 vs other potential values
  - If you are _not_ planning to run Caddy, you can tunnel directly to your application ports
    - Immich: http://localhost:2283
    - Photoprism: http://localhost:2342
  - If you've changed `CADDY_HTTP_PORT` to a value besides `80`, e.g. if there's already a web server running on that port, use your CADDY_HTTP_PORT value, e.g.
    - http://localhost:8080

```yaml
tunnel: photo-tunnel  # or use the tunnel ID
credentials-file: /Users/YOUR_USERNAME/.cloudflared/TUNNEL_ID.json

ingress:
  # Route all public domains to Caddy on localhost:80
  - hostname: example.com
    service: http://localhost:80
  - hostname: prism.example.com
    service: http://localhost:80
  - hostname: immich.example.com
    service: http://localhost:80
  # Catch-all rule (required)
  - service: http_status:404
```

###### 5. Create DNS records

```bash
docker compose --env-file .env -f compose/cloudflare.yml run --rm cloudflare tunnel route dns photo-tunnel example.com
docker compose --env-file .env -f compose/cloudflare.yml run --rm cloudflare tunnel route dns photo-tunnel prism.example.com
docker compose --env-file .env -f compose/cloudflare.yml run --rm cloudflare tunnel route dns photo-tunnel immich.example.com
```

This creates CNAME records in Cloudflare DNS pointing to your tunnel.

###### 6. Verify Caddyfile settings

Ensure `compose/Caddyfile` uses `http://` prefix for public domains (already configured if using this repo):

```caddy
# ✅ Correct - prevents auto-redirect to HTTPS
http://{$PUBLIC_DOMAIN} { ... }
http://{$PHOTOPRISM_PUBLIC_DOMAIN} { ... }
http://{$IMMICH_PUBLIC_DOMAIN} { ... }

# ❌ Wrong - would cause redirect loops
{$PUBLIC_DOMAIN} { ... }  # Caddy auto-redirects to HTTPS
```

And that `X-Forwarded-Proto` is set to `https` (not `{http.request.scheme}`):

```caddy
reverse_proxy {env.PHOTOPRISM_UPSTREAM} {
  header_up X-Forwarded-Proto https  # ✅ Apps generate correct HTTPS URLs
}
```

###### 7. Update .env

Ensure these are set in `.env`:

```bash
PUBLIC_DOMAIN=example.com
IMMICH_PUBLIC_DOMAIN=immich.example.com
PHOTOPRISM_PUBLIC_DOMAIN=prism.example.com
```

###### 8. Start the tunnel

Bring up the containerized daemon when you’re ready to serve traffic:

```bash
make cloudflare up
```

Use `make cloudflare logs` to monitor it and `make cloudflare down` to stop it.

###### 9. Restart Caddy

```bash
make caddy down && make caddy up
```

###### 10. Verify

- `https://example.com` → Caddy landing page
- `https://prism.example.com` → PhotoPrism
- `https://immich.example.com` → Immich

How to Test Caddy is Working

####### Test with the correct Host header (simulates what Cloudflare Tunnel sends):

######## Test landing page
```sh
curl -H "Host: example.com" http://localhost
```

######## Test PhotoPrism route
```sh
curl -H "Host: prism.example.com" http://localhost
```

######## Test Immich route
```sh
curl -H "Host: immich.example.com" http://localhost
```

####### Test with your actual Tailscale hostname (if certs are set up):
```sh
curl -I https://desktop.tail349f91.ts.net
```

####### Once Cloudflare Tunnel is configured, test the actual public URLs:

curl -I https://example.com
curl -I https://prism.example.com
curl -I https://immich.example.com

###### Why This Design is Correct

Cloudflare Tunnel sends requests to http://localhost:80 but preserves the original Host header (e.g., Host: prism.example.com).
Caddy uses that Host header to match the correct block and route appropriately.

So the 308 redirect you're seeing is actually expected behavior when accessing http://localhost directly

##### Alternative: Cloudflare TLS + Different Machine

If you want to run `cloudflared` on a different machine (e.g., a VPS or laptop):

**Changes from above:**
1. In `~/.cloudflared/config.yml`, replace `localhost` with your Tailscale hostname:
   ```yaml
   ingress:
     - hostname: example.com
       service: http://mac.tailnet.ts.net:80  # Use Tailscale address
   ```

2. Ensure Tailscale is running on both machines and they can communicate:
   ```bash
   ping mac.tailnet.ts.net
   curl -I http://mac.tailnet.ts.net:80
   ```

**Trade-offs:**
- ✅ Flexibility to move services
- ❌ Extra network hop through Tailscale (slightly higher latency)

##### Why These Settings?

**Q: Why `http://` prefix in Caddyfile?**
A: Without it, Caddy auto-redirects HTTP → HTTPS. But Cloudflare sends HTTP (it already terminated TLS), causing redirect loops.

**Q: Why `X-Forwarded-Proto: https`?**
A: PhotoPrism and Immich use this header to generate URLs. Without it, they'd generate `http://` links which fail.

**Q: Why localhost vs Tailscale address?**
A: If `cloudflared` runs on the same machine as Docker, `localhost` is faster (no Tailscale hop). Use Tailscale address only if tunnel runs elsewhere.

**Q: Why keep ports 2283/2342 exposed?**
A: Allows direct access within tailnet for troubleshooting and faster access when Caddy features aren't needed. Remove exposure for tighter security if preferred.

#### Public DNS + Caddy (Let’s Encrypt)
##### Prereqs (public DNS path)
- Tailscale MagicDNS has been set up (`TS_NODE` in `.env`, e.g. `mac.tailnet.ts.net`)
- DNS for a domain of your choose (e.g. example.com) is under your control
- Router or cloud firewall forwards ports `80` & `443` to the host running Caddy

This will go through setting up:
- A **DigitalOcean Droplet**. Any other VPS of your choosing should work so long as you have root access
- **Caddy** on the VPS to provide HTTPS your `A` records

No home router port forwarding is needed; only the VPS is publicly exposed.

!!! Note
  This guide won't be perfect but should get you most of the way.

##### 0. Create a DigitalOcean Droplet

1) **Create Droplet**: 
   1) Ubuntu 24.04 LTS (x86_64)
   2) Basic / Regular Intel/AMD, 
   3) Select the smallest plan (e.g., 1 vCPU / 512 MB RAM)

2) **Region**: pick the closest to you (e.g., NYC/SFO/AMS).

3) **Auth**: add your SSH key (recommended). Disable password login if you can.

4) **Networking**: leave defaults; you’ll add DNS next

5) **Post‑create**: note the Droplet public IP.

##### 1. DNS
- Create `A` (or `AAAA`) records pointing to your host’s public IP:
  - `example.com`
  - `immich.example.com`
  - `prism.example.com`

!!! Note
   Keep the records **unproxied** if you later plan to put Cloudflare in front; issue certs first, then enable proxy.

##### 2. Secure the VPS & Install Tailscale

```bash
# SSH into the Droplet
ssh root@DROPLET_PUBLIC_IP

# Update & basic hardening
apt update && apt -y upgrade
apt -y install ufw curl ca-certificates
ufw allow OpenSSH
ufw allow 80,443/tcp
ufw --force enable

# Install Tailscale and join your tailnet
curl -fsSL https://tailscale.com/install.sh | sh
tailscale up --ssh

# Verify reachability to your home node
ping -c1 mac.tailnet.ts.net || true
curl -I http://mac.tailnet.ts.net:2283   # Immich
curl -I http://mac.tailnet.ts.net:2342   # PhotoPrism
```

If curl fails, check Tailnet ACLs and that your home services are listening on those ports.

##### 3. Certificates
- For the Tailnet host (`${TS_NODE}` in .env), grab Tailscale Cert. Docs [Caddy certificates on Tailscale](https://tailscale.com/kb/1190/caddy-certificates#provide-non-root-users-with-access-to-fetch-certificate):

  ```sh
  chmod +x scripts/renew_tailscale_cert.sh
  ./scripts/renew_tailscale_cert.sh
  ```
- For the public domain, Caddy will request Let’s Encrypt certificates automatically once DNS resolves and ports 80/443 reach the host (no additional command needed).
- Optional: install launch agent for cert renewal
  ```sh
  chmod +x scripts/setup_renew_tailscale_cert_launch_agent.sh
  ./scripts/setup_renew_tailscale_cert_launch_agent.sh
  launchctl load ~/Library/LaunchAgents/com.user.tailscale-cert.plist
  ```

##### 4. Caddyfile + env
- Copy/clone this repo on the droplet (or manually install Caddy and copy the Caddyfle)
- Update `.env` to include
  ```dotenv
  PUBLIC_DOMAIN=example.com
  IMMICH_PUBLIC_DOMAIN=immich.example.com
  PHOTOPRISM_PUBLIC_DOMAIN=prism.example.com
  ```
- Update `PHOTOPRISM_UPSTREAM` and `IMMICH_UPSTREAM` in `.env` to point to the correct host, since they are no longer on the same machine as Caddy
- Create the runtime file that Caddy mounts (`CADDY_CERTS_DIR` and `CADDYFILE_TARGET` in .env):
  ```sh
  mkdir -p ~/caddy/certs
  cp Caddyfile.example ~/caddy/Caddyfile
  ``` 
- Optional: link to Caddyfile in the compose/ dir if you want it to be scooped up by the backup script. `compose/Caddyfile` is gitignored
  ```sh
  ln ~/caddy/Caddyfile compose/Caddyfile
  ```

##### 5. One-time Docker network (if running on the same machine)
```sh
docker network create photo_net
```

##### 6. Restart services
```bash
make immich down && make immich up && make immich logs follow
make caddy pull   # optional: fetch latest image
make caddy down && make caddy up && make caddy logs follow
```

##### 7. Verify
- `https://prism.example.com/` → PhotoPrism (dedicated subdomain)
- `https://immich.example.com/` → Immich (still requires its own host)

#### Alternatives Considered/Explored
##### Tailscale-only Stack with Custom Domains
- Base Tailscale alone is not sufficient because 
    - It doesn't support subdomains (i.e. immich.mac.tailnet.ts.net) on nodes
    - Immich doesn't support subpaths (i.e. mac.tailnet.ts.net/immich), although Photoprism does
- Tailscale Serve / Tunnel are not viable because 
    - They only allow you to expose one service per node. We'd want at least two to directly expose both Immich and Photoprism
    - Can't work around the one-service limitation by using Caddy as the single service that handles routing to the others because Tailscale Funnel doesn't support custom domains. Citations: 
        - [🚀 Challenge: Tailscale Funnel with a Custom Domain + Nginx Proxy Manager. Mission Impossible? · NginxProxyManager nginx-proxy-manager](https://github.com/NginxProxyManager/nginx-proxy-manager/discussions/4743)
        - [Funnel with own domain name?](https://www.reddit.com/r/Tailscale/comments/10t0rde/funnel_with_own_domain_name/)
        - [FR: Allow custom domains for Tailscale Funnel](https://github.com/tailscale/tailscale/issues/11563) - still open at the time of writing this

##### NearlyFreeSpeech.NET (NFSN) as the VPS for Caddy
- NearlyFreeSpeech.Net (NFSN), as a shared/“jailed” VPS host, doesn’t offer enough control over the system to properly run Tailscale. Essentially, you can only use VPSs that enable root access

##### Port-Fordwarding On Home Router Instead Of Running On A VPS 
- You could always enable port forwarding of 80 and 443 on your home network, but that’s not worth the risks.
- Pros: 
    - No additional cost 
    - No additional latency for internal service communication
- Cons
    - Increased attack surface area (as in, your whole home network) for vulnerabilities and DDOS

### NAS SSH hardening

SSH to the NAS is key-only. UGOS manages its own files in `/etc/ssh/sshd_config.d/` and rewrites them during system updates, so the override lives in a separate file that sshd reads first (for each setting, sshd uses the first value it finds):

```sh
# on the NAS, in an interactive session (sudo needs a TTY); keep it open until a second login works
echo 'PasswordAuthentication no' | sudo tee /etc/ssh/sshd_config.d/00-key-only.conf
sudo sshd -t && sudo systemctl reload ssh
```

**After every UGOS update**, check it's still in effect. From the laptop:

```sh
ssh -o BatchMode=yes -o PubkeyAuthentication=no -o PreferredAuthentications=none nobody-probe@<nas-host> true
# expect: Permission denied (publickey).    If it lists "password", the override is gone: re-add it.
```

Authorized keys (`ssh-keygen -lf ~/.ssh/authorized_keys` on the NAS) should be only the laptop and the Mac mini. Removing a lost device's line from `~/.ssh/authorized_keys` revokes its access.

## 🧰 Quick Recovery

| Task                     | Command                                                                                                    |
| ------------------------ | ---------------------------------------------------------------------------------------------------------- |
| Restart a stack          | `make immich down && make immich up`                                                                       |
| Stop all                 | `make down`                                                                                                |
| Apply config changes     | `git push nas <branch>`, then on NAS `make <stack> up`                                                     |
| Backup Immich DB         | `docker exec -t immich_postgres pg_dumpall --clean --if-exists -U postgres \| gzip > immich-$(date +%F).sql.gz` |
| Update images & restart  | `make pull && make up` (or per stack: `make immich pull && make immich up`)                                |
| Immich version           | `curl -s https://<domain>/api/server/version`                                                              |
| Test an alert            | `docker exec diun diun notif test`                                                                         |
| Heartbeat dry run        | `docker exec heartbeat sh /scripts/heartbeat.sh once`                                                      |
| SSH still key-only?      | `ssh -o PubkeyAuthentication=no -o PreferredAuthentications=none nobody-probe@<nas-host> true` → `(publickey)` only |

## 📚 References

### Official Documentation
- **Immich** – [https://immich.app/docs](https://immich.app/docs)
- **Immich upgrade guides** – [v3 migration](https://immich.app/blog/v3-migration), [v4 migration](https://immich.app/blog/v4-migration)
- **Watchtower (maintained fork)** – [https://github.com/nicholas-fedor/watchtower](https://github.com/nicholas-fedor/watchtower)
- **Diun** – [https://crazymax.dev/diun/](https://crazymax.dev/diun/)
- **Uptime Kuma** – [https://github.com/louislam/uptime-kuma](https://github.com/louislam/uptime-kuma)
- **Healthchecks.io** – [https://healthchecks.io/docs/](https://healthchecks.io/docs/)
- **Pushover API** – [https://pushover.net/api](https://pushover.net/api)
- **Docker Compose** – [https://docs.docker.com/compose/](https://docs.docker.com/compose/)
- **Docker Desktop for Mac** – [https://docs.docker.com/desktop/install/mac-install/](https://docs.docker.com/desktop/install/mac-install/)
- **Tailscale** – [https://tailscale.com/kb/](https://tailscale.com/kb/)
  - [Getting Started](https://tailscale.com/kb/1032/install)
  - [MagicDNS](https://tailscale.com/kb/1081/magicdns)
  - [Access Control Lists (ACLs)](https://tailscale.com/kb/1018/acls)
  - [Tailscale Funnel (Public Sharing)](https://tailscale.com/kb/1223/funnel)
- **Caddy Server (Reverse Proxy)** – [https://caddyserver.com/docs/](https://caddyserver.com/docs/)
- **launchd on macOS** – [https://www.launchd.info/](https://www.launchd.info/)

### Community & Support
- [r/selfhosted on Reddit](https://www.reddit.com/r/selfhosted/)
