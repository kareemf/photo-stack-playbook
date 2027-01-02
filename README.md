# 📸 Immich Photo-Stack Setup Playbook

A guide to deploying and operating a self-hosted photo management stack.

## Goal
Run [Immich](https://immich.app) (a Google Photos analog for mobile photo uploads, browsing and sharing) on a **Docker-capable NAS** (or a Mac with NAS storage), using:

* NAS storage (RAID) for originals and uploads; local SSD/NVMe for databases and caches
* Tailscale for private remote access, Cloudflare Tunnel for public sharing
* Automatic patch/minor updates (Watchtower), notify-only major-version alerts (Diun)
* Monitoring with push alerts (Pushover): Uptime Kuma inside, Healthchecks.io outside, Scrutiny for drive health (SMART)
* Version-controlled configuration, deployed with `git push nas`

!!! Note "PhotoPrism was retired (Dec 2026)"
  The stack originally paired Immich with [PhotoPrism](https://photoprism.app) for metadata curation. In practice two libraries were too much friction, and Immich alone is sufficient. PhotoPrism's final DB dump and sidecar YAML metadata were archived to `/volume1/photos/backups/photoprism-final-2026-12-30/`. See git history (before `maintenance/2026-12`) for its setup docs.

### 🔄 Daily Usage / Workflow

1. **Auto uploads from phones** → Immich → `/photos/uploads/from-immich/`
2. **Camera footage from the Mac** → `~/NAS/scratch` (SSD landing zone on `/volume2`) → moved by hand into `/photos/originals` once uploaded or no longer being worked on (see [Persistent Mount of NAS on Mac](#persistent-mount-of-nas-on-mac))
3. **Browse & share** → Immich also reads `/photos/originals` (external library, read-only)
4. **Backups** → Immich dumps its DB daily (02:00) to `<UPLOAD_LOCATION>/backups`; the heartbeat alerts if one is missing
5. **Updates** → Watchtower applies patch/minor updates nightly; Diun pushes when a new Immich major is out (upgrade by hand, see [Upgrading Immich across major versions](#upgrading-immich-across-major-versions))
6. **Remote access** → Tailscale (private) or Cloudflare Tunnel + Caddy (public)

### Documentation Principles
* Automate where possible, document what remains
* Make things configurable with reasonable defaults

## 🧬 Architecture Overview

```mermaid
graph TD
  A[Mobile Devices 📱] -->|Auto Upload: local URL on Wi-Fi| B(Immich)
  A -->|Away: Cloudflare Access + Tunnel, or Tailscale| G(Caddy)
  G --> B
  V[Share-link viewers] -->|share host, no login| S(immich-public-proxy)
  S --> B
  B -->|Read-only external library| C[/NAS: /photos/originals/]
  B -->|Uploads| U[/NAS: /photos/uploads/from-immich/]
  B -->|Daily DB dump| E[/uploads/from-immich/backups/]
  W(Watchtower + Diun) -->|updates / notices| P[Pushover 📲]
  K(Uptime Kuma) -->|down alerts| P
  SC(Scrutiny) -->|SMART warnings| P
  H(heartbeat) -->|pings| HC[Healthchecks.io]
  HC -->|NAS silent / backup stale| P
  N(notion-backup) -->|daily export| NB[/photos/backups/notion/]
  N -->|pings| HC

  subgraph "UGREEN DXP4800 Plus (Docker host)"
    B
    G
    S
    W
    K
    SC
    H
    C
    U
    E
    N
    NB
  end
```

### 🧩 Summary Table

| Task                    | Tool                     | Notes                                           |
| ----------------------- | ------------------------ | ----------------------------------------------- |
| Auto uploads & sharing  | Immich                   | Mobile → NAS                                    |
| Private access          | Tailscale                | Encrypted mesh VPN; disable node key expiry     |
| Remote access (people)  | Cloudflare Tunnel + Access + Caddy | Email code (browser) or service token (app); no port forwarding |
| Public share links      | immich-public-proxy      | `share.` host: share pages only, no login page or API |
| DB backups              | Immich built-in          | Daily 02:00 → `<UPLOAD_LOCATION>/backups`       |
| Patch/minor updates     | Watchtower (fork)        | Nightly 3AM; DBs opted out                      |
| Major-version notices   | Diun                     | Notify-only                                     |
| Service monitoring      | Uptime Kuma              | Containers + public URLs → Pushover; dashboard via LAN/Tailscale |
| Dead-man's switch       | Healthchecks.io          | NAS alive + backup freshness → Pushover/email   |
| Notion backup           | notion-backup (own script)| Daily 03:30 → `backups/notion`; 30 daily + 12 monthly |

## 📂 Repository Structure

```
photo-stack/
├── compose/
│   ├── immich.yml
│   ├── caddy.yml
│   ├── cloudflare.yml
│   ├── tailscale.yml
│   ├── watchtower.yml      # Watchtower + Diun
│   ├── monitoring.yml      # heartbeat + Uptime Kuma + socket-proxy + Scrutiny
│   ├── share.yml           # immich-public-proxy (public share host)
│   ├── notion.yml          # Notion backup
│   ├── Caddyfile           # Caddy site config; deployed as a copy to CADDYFILE_TARGET
│   └── diun/images.yml
├── scripts/
│   ├── heartbeat.sh        # Healthchecks.io pings (tests in scripts/tests/)
│   ├── notion_backup.py    # daily Notion export (tests in scripts/tests/)
│   ├── setup_nas_mount.sh  # Mac host only
│   └── ...
├── .env.example
├── notion.env.example      # Notion cookies template (notion.env is gitignored)
├── OPS-LOG-2026-12.md      # command-by-command record of the Dec 2026 recovery
├── SPEC-2026-12-maintenance.md
├── RUNBOOK-rebuild-volume2.md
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
    ├── notion/                     # NOTION_BACKUP_LOCATION (root-owned, 0700)
    │   ├── daily/                  # notion-YYYY-MM-DD.zip, newest 30
    │   └── monthly/                # notion-YYYY-MM.zip, newest 12
    └── photoprism-final-2026-12-30/

/volume2/                           # NVMe RAID1 (2× 1 TB mirror, since 2026-12-31)
├── @photostack/postgres/           # DB_DATA_LOCATION: NOT in a shared folder (see below)
└── scratch/                        # UGOS shared folder, NFS-mounted on the Mac as the SSD landing zone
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

The Notion backup's cookies go in a separate file, which only its container mounts (see [Notion (automatic)](#notion-automatic)):

```sh
cp notion.env.example notion.env && chmod 600 notion.env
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

Mount two NAS folders on a Mac. The NAS shares them over **NFS only; SMB is turned off**, so Finder's `smb://` won't connect.

- **photos** (`/volume1/photos` → `~/NAS/photos`, HDD RAID6): the permanent home for photos and videos.
- **scratch** (`/volume2/scratch` → `~/NAS/scratch`, NVMe mirror): the SSD landing zone. Upload and work on new footage here, then move it into `photos/originals/` once it's uploaded or no longer being worked on. This takes the place of a read-write SSD cache in front of the HDDs (see [storage](#-nas-directory-structure)). Moving files is a manual habit: nothing moves them automatically, so check `~/NAS/scratch` now and then.

Use the helper script. Set `NAS_HOST` (the NAS's `.local` hostname) and `NAS_NFS_EXPORT` (`/volume1/photos`) in `.env`. `NAS_MOUNT_POINT`, `NAS_SCRATCH_EXPORT` and `NAS_SCRATCH_MOUNT_POINT` are optional; the defaults are above. Each share mounts on its own: one that is already mounted is skipped, and if one fails the other still mounts, and the script exits non-zero naming the failed share:

```bash
./scripts/setup_nas_mount.sh --dry-run   # preview actions
./scripts/setup_nas_mount.sh             # asks for sudo, then: mount -t nfs -o vers=3,inet,resvport,rw,hard,tcp …
```

Equivalent one-off command:

```bash
mkdir -p ~/NAS/photos ~/NAS/scratch
sudo mount -t nfs -o vers=3,inet,resvport,rw,hard,tcp <nas-host>.local:/volume1/photos ~/NAS/photos
sudo mount -t nfs -o vers=3,inet,resvport,rw,hard,tcp <nas-host>.local:/volume2/scratch ~/NAS/scratch
```

- **Mount points:** the defaults are `~/NAS/photos` and `~/NAS/scratch`. They're under your home folder, so creating it needs no sudo and it survives reboots. `/Volumes/...` would need `sudo mkdir` and can be cleaned out by macOS.
- **Why `inet`:** each share's NFS rule (UGOS → File Services → NFS) allows this Mac **by hostname**. A `.local` name makes macOS try IPv6 first, and the NAS can't match the IPv6 address to the hostname, so its log shows `refused mount request … unmatched host`. `inet` forces IPv4, so the hostname keeps working without hard-coding IPs.
- **Why `resvport`:** the NAS's NFS share only accepts connections from privileged (reserved) client ports.
- **Finder's `nfs://` doesn't work** with this NAS, even with these options set in `/etc/nfs.conf`. Use the script or the commands above, then drag `~/NAS/photos` and `~/NAS/scratch` into Finder's sidebar.
- **To diagnose a failed mount,** read the NAS's view: `ssh <nas> 'grep rpc.mountd /var/log/syslog | tail'`. "authenticated" means the NAS accepted the request; "refused … unmatched host" or "not exported" says why it didn't.
- **Scratch holds live data.** `scratch/` also holds Immich's cache and thumbnails, Uptime Kuma's data, the live Caddyfile and the deploy repo (see [storage](#-nas-directory-structure)). Keep landing-zone files in their own folder and leave the others alone in Finder.
- **Run the tests** with `bash scripts/tests/test_setup_nas_mount.sh` (it stubs `sudo` and `mount`, so nothing is really mounted).
- **Before running `--autofs`,** remove any old map with a stale IP or credentials in `/etc/auto_master.d/` and `/etc/auto_*`. Old SMB-era maps stored the NAS password in plain text.

Re-run the script after reboots to remount manually. Unmount with `sudo umount ~/NAS/photos ~/NAS/scratch`.

Optional: Let the script configure **autofs** (requires sudo) so both shares mount on first access and remounts automatically:

```bash
./scripts/setup_nas_mount.sh --autofs
```

This drops a direct map with both entries in `/etc/auto_master.d/photo-stack.autofs` and `/etc/auto_photo_stack`.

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


Every run (also `--dry-run` and `--autofs`) ends with a summary read back from the mount table, and exits 1 unless both shares are mounted. To check without mounting anything, run `./scripts/setup_nas_mount.sh --dry-run`:

```
Summary:
  photos   /Users/<you>/NAS/photos: mounted from <nas-host>.local:/volume1/photos
  scratch  /Users/<you>/NAS/scratch: mounted from <nas-host>.local:/volume2/scratch
```

A share shows `NOT MOUNTED` (and the script exits 1) if its mount failed, or if `mount` reported success but the share isn't in the mount table. Only NFS entries count: autofs's placeholder for a not-yet-mounted share doesn't. Under the LaunchAgent the summary lands in `~/Library/Logs/photo-mount.log`.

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

All alerts go to **Pushover**, one Pushover application per sender so each shows its own name and icon: `nas-watchtower` and `nas-diun` (`PUSHOVER_TOKEN_WATCHTOWER`, `PUSHOVER_TOKEN_DIUN` in `.env`, plus `PUSHOVER_USER_KEY`), `nas-uptime-kuma` (token set in Kuma's UI), `nas-scrutiny` (`PUSHOVER_TOKEN_SCRUTINY`), and Healthchecks.io (its own integration).

**Updates** (`make watchtower up`, `compose/watchtower.yml`)
- **Watchtower** ([nicholas-fedor fork](https://github.com/nicholas-fedor/watchtower); the original containrrr image is archived) runs nightly at 3AM. It applies whatever each container's **pinned tag** points to: `immich-*:v4` → latest v4.x.y, never v5; `caddy:2` → 2.x. It pushes only when something was updated or failed.
- **Databases are never auto-updated**: `immich_postgres` and `immich_redis` carry `com.centurylinklabs.watchtower.enable=false`. So do `scrutiny` (raw disk access) and `notion-backup` (Notion cookies): they're pinned by digest, and Diun announces their new releases so the pin can be bumped by hand.
- **Diun** pushes when a new release appears that Watchtower won't apply. It changes nothing; the list is `compose/diun/images.yml`:
  - a new **major** of anything pinned to one (Immich `vN.0.0`, Uptime Kuma, Watchtower, Diun, Caddy, immich-public-proxy, Valkey). Read the release notes, then bump the tag by hand. See [Upgrading Immich across major versions](#upgrading-immich-across-major-versions).
  - new releases of the digest-pinned images: Scrutiny, notion-backup's Python, and Immich's Postgres (VectorChord for PG 19, or a newer PG). Move Immich's database images only when Immich's release notes say to.

**Monitoring** (`make monitoring up`, `compose/monitoring.yml`)
- **Uptime Kuma** (http://<nas>:3001) checks the containers' health and loads the public URLs through Cloudflare, and pushes on failure. ⚠️ Claim the admin account immediately after the first start, because anyone on the LAN can.
  - **Away from home:** open the dashboard over Tailscale, at `http://<tailscale-node>:3001` (MagicDNS name, e.g. `http://nas:3001`). It's deliberately **not** published on a public hostname: Pushover alerts already reach you anywhere, Healthchecks.io is the outside view when the NAS itself is down, and a Kuma web app on the internet is more attack surface than it's worth. (Kuma no longer has the Docker socket, but it can still read container details, including environment variables, through `socket-proxy`.)

  <details><summary>Uptime Kuma setup</summary>

  1. First start: database type **SQLite**, then create the admin account (store it in a password manager)
  2. Settings → Notifications → Setup Notification: **Pushover** (user key + app token from `.env`), priority High. Check **Default enabled** and **Apply on all existing monitors**, then Test and Save
  3. Settings → Docker Hosts: name `nas`, **TCP / HTTP**, `tcp://socket-proxy:2375`. Kuma has no Docker socket: `socket-proxy` (in `compose/monitoring.yml`) passes only read requests for containers and `/info`, and refuses everything else (403). A `:ro` socket mount wouldn't have been enough, because it still allows the whole Docker API, which is root on the NAS.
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
     | scrutiny / watchtower / diun / socket_proxy | Docker Container | container name | 300s |
     | Access guard (anonymous → 302) | HTTP(s) | `https://photos.<your-domain>/api/server/ping`, **no headers**, Max. Redirects **0**, Accepted Status Codes **302** (goes red if Cloudflare Access stops guarding the host) | 300s |
     | Kuma alive → Healthchecks | HTTP(s) | the Healthchecks.io `kuma` check's ping URL (period 5m, grace 10m): if Kuma dies, the pings stop and Healthchecks.io alerts | 300s |

  Kuma reaches `immich_server` by name because it shares the `photo_net` Docker network. A Docker Container monitor goes down when the container stops, restarts in a loop, or reports unhealthy. The heartbeat isn't monitored here: if it stops, Healthchecks.io alerts. Kuma itself is watched the same way, through the "Kuma alive" monitor. After any Kuma change, archive its data (see the runbook's "Keep this runbook working").
  </details>
- **Scrutiny** (http://<nas>:8090, LAN/Tailscale only) reads SMART data from all 7 drives daily at 01:30 and pushes through `nas-scrutiny`. This is the early warning: SMART can flag a failing drive days or weeks before the RAID drops it (the heartbeat's `raid` check catches the drop). UGOS has no configurable push notifications, so this replaces them for disks.
  - **Alerts on:** a drive going **failed** (Settings → Notify level; warnings show on the dashboard only), no SMART upload for 26.4h (`SCRUTINY_NOTIFY_UPLOAD_PERIOD=24h`; one push per drive), and `smartctl` errors. While a drive stays failed it re-alerts on every daily run.
  - **Test an alert:** `docker exec scrutiny curl -s -X POST http://localhost:8080/api/health/notify`
  - **Collect now** (e.g. after swapping a drive): `docker exec scrutiny scrutiny-collector-metrics run`
  - **Access it needs:** `SYS_RAWIO`, `SYS_ADMIN` (NVMe SMART reads fail without it) and the drives as read-only device nodes (`/dev/sdX:/dev/sdX:r`; NVMe as the controller `/dev/nvmeN`, not `nvmeNn1`). That's close to root on the NAS, hence: pinned by digest, no Watchtower, no public route, no Docker socket. The dashboard has no login; anyone on the LAN or tailnet can view it and change its settings (not the disks).
  - ⚠️ **A dead or pulled drive stops Scrutiny from starting** (Docker refuses a missing device node). Remove it from `devices:` in `compose/monitoring.yml`, then `make monitoring up`. The heartbeat's `raid` check and Kuma still alert meanwhile.
  - InfluxDB (its history store) gets random credentials from `.env` (`SCRUTINY_INFLUXDB_PASSWORD`, `SCRUTINY_INFLUXDB_TOKEN`) on first start; its port 8086 isn't published.
- **heartbeat** (`scripts/heartbeat.sh`) pings [Healthchecks.io](https://healthchecks.io) every 10 minutes: `HC_PING_URL_NAS` (alive), `HC_PING_URL_BACKUP` (newest Immich DB dump < 26h old and > 1MB), `HC_PING_URL_RAID` (every md array complete: a dead drive in the RAID6 or the `/volume2` mirror pings `/fail`, naming the array and any rebuild progress) and `HC_PING_URL_DISK` (`/volume1` and `/volume2` each below 85% used; `/volume2` holds Postgres, so a large footage dump to the landing zone could otherwise stop the database). If pings stop, Healthchecks.io alerts you. That covers what nothing on the NAS can report: the NAS itself, or the internet, being down. Run the tests with `sh scripts/tests/test_heartbeat.sh`.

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

- **Copy:** Finder via the NFS mount (`~/NAS/photos`; see [Persistent Mount of NAS on Mac](#persistent-mount-of-nas-on-mac); SMB is off on the NAS) is fine for occasional files. For multi-GB files use resumable rsync:
  ```sh
  rsync -av --progress --partial "/path/to/Event/" "<nas-user>@<nas-host>:/volume1/photos/originals/Insta360/Event/"
  ```
- **Then:** Administration → External Libraries → **Scan**, so the files appear immediately rather than at the next scheduled scan.
- **Avoid duplicates:** if a clip is already in Apple Photos (and so backed up by the phone app), archive only its raw file here, not another MP4 export. Messages and WhatsApp copies are recompressed; don't archive those.

!!! Note
  If you add additional volumes, expose them to both `immich-server` and `database`

#### Enable network-based connection switching.

When on Wi-Fi, use a local device address instead of going through Cloudflare Tunnel. That eliminates Cloudflare's 100MB file transfer limit as a factor. In general, should just be faster since transfers stay on local network without a trip through the internet. 

Use your `IMMICH_PUBLIC_DOMAIN` (e.g. https://photos.example.com) as the "External Network" URL and a local address for the Local Network URL (e.g. http://nas.local:2283).

Because `photos.` is behind Cloudflare Access, the app also needs its service token: Settings → Advanced → **Custom proxy headers**, `CF-Access-Client-Id` and `CF-Access-Client-Secret` (see [Adding a family member](#adding-a-family-member)). Without them the app can't reach the server away from home. The headers are harmless on the LAN URL.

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

### Notion (automatic)
The `notion-backup` container (`compose/notion.yml`, script `scripts/notion_backup.py`) exports the whole Notion workspace every day at 03:30: Markdown & CSV with files, the same zip as Notion's Settings → Export. It keeps the newest 30 daily exports in `/volume1/photos/backups/notion/daily/` and the first good export of each month in `monthly/` (newest 12). Both counts are set in `.env`. Old copies are only pruned after a new export downloads and validates. The spec is `SPEC-2027-01-notion-backup.md`.

It uses Notion's internal export endpoints, signed in with your browser's session cookies, and calls them the way Notion's web app does (last checked 2027-01-01). There's no official API for a full export, and Notion can change these endpoints without notice. When that happens, the Healthchecks.io check fails and the manual export (Settings → Export all workspace content) is the fallback. Notion allows each user 3 workspace exports an hour and 5 in any 24 hours. Manual runs count too, so a day of testing can block the next day's backup.

**Setup**
1. Healthchecks.io: create a check `notion-backup` (period 1 day, grace 3 hours). Put its ping URL in `.env` as `HC_PING_URL_NOTION`.
2. `.env`: set `NOTION_SPACE_ID` (`.env.example` says where to find it).
3. `notion.env`: fill in `NOTION_TOKEN_V2` and `NOTION_FILE_TOKEN` (`notion.env.example` says how), then `chmod 600 notion.env`. Only this container mounts it. Keep it out of `.env`, because `compose/immich.yml` loads all of `.env` into the Immich containers.
4. `mkdir -p /volume1/photos/backups/notion`: the container won't create it, so a wrong path fails loudly instead of filling the wrong disk.
5. `make notion up`, then a first run: `docker exec notion_backup python /scripts/notion_backup.py once`

**Alerts.** Each run pings the check's `/start`, then success (size and page count) or `/fail` with a reason. The phone alert shows only the check name; the reason is in the check's event log on healthchecks.io. If the NAS was off at 03:30, the job catches up when it's back, with up to 3 attempts a day at least an hour apart. The container log's `next attempt` line (after startup and after each run) says when the next one is. Common reasons:
- `auth failed: refresh NOTION_TOKEN_V2 in notion.env` or `file download denied: refresh NOTION_FILE_TOKEN in notion.env`: a cookie expired or you logged out. No more automatic attempts that day.
- `NOTION_SPACE_ID not found for this login`: the ID in `.env` is wrong, or the cookie belongs to another Notion account. No more automatic attempts that day.
- `Notion's export limit reached (3 per 60 min)`: there were other exports in the past hour, such as manual runs. The next attempt, an hour later, normally works.
- `Notion's export limit reached (5 per 1440 min)`: there were 5 exports in the past 24 hours, such as test runs. The job waits until the limit resets (the reason says when) and tries again then, so the day's backup usually still happens later that day.
- `Notion refused the export` or `export download refused … by a host other than Notion's file host`: the cookie works, but Notion or the download link said no. The job retries; if it persists, check the account can export the workspace.
- `export shrank by more than 50%`: the export is kept, but nothing is pruned that day. Check Notion for a mass deletion; if the shrink was intended, the next day's run clears the alert.
- `blocked by Notion`, `rate limited by Notion`, `network error`, `Notion server error`: usually transient. The job retries.
- `export not ready after N min`: no `export-completed` notification arrived in time. The first export (533 MB) took about 15 minutes; if a growing workspace keeps hitting the limit, raise `NOTION_EXPORT_TIMEOUT_MIN` in `.env` (default 60). If it happens with a small workspace, Notion probably changed its export API.
- `export finished without a download link`, `unexpected response from Notion` or `unexpected HTTP N from Notion`: Notion probably changed its export API. See "Notion's export API changed" below.

**Refreshing the cookies** (about once a year, or after logging out): copy fresh `token_v2` and `file_token` values into `notion.env`, then `docker restart notion_backup`. A restart is needed because a single-file bind mount keeps showing the old file when an editor replaces it. To retry the same day, run the manual command from step 5.

**Restoring.** The exports are root-owned and mode 600, so copy one out through the container. The NAS has no `unzip`, so extract with Python's built-in zip module (`7z x` also works):
```sh
d=$(mktemp -d /tmp/notion-restore.XXXXXX)   # private folder; /tmp is a RAM disk, cleared on reboot
docker cp notion_backup:/backups/daily/notion-2027-01-10.zip "$d/"
cd "$d" && python3 -m zipfile -e notion-2027-01-10.zip out   # the NAS has no unzip
```
Delete the folder when you're done (`rm -rf "$d"`): it holds the whole workspace. Larger workspaces come as a zip of `Export-…-Part-N.zip` files: extract each part too. Pages are Markdown files and databases are CSVs, with attachments next to them. Restoring into Notion itself is manual and out of scope.

**Notion emails and inbox.** Each export sends a "your export is ready" email and adds an "export completed" notification to your Notion inbox. Filter the email in your mail client if you like. The backup leaves the inbox alone: it only reads from Notion and never marks anything as read.

**Tests.** `python3 -m unittest discover -s scripts/tests -p 'test_*.py'` (fake Notion and Healthchecks servers on 127.0.0.1, no real sleeping). To run them in the pinned image on the NAS:
```sh
img=$(docker compose --env-file .env -f compose/notion.yml config --images)
docker run --rm -e PYTHONDONTWRITEBYTECODE=1 -v "$PWD/scripts:/scripts:ro" "$img" \
  python -m unittest discover -s /scripts/tests -p 'test_*.py'
```

**Bumping the pinned image.** `compose/notion.yml` pins `python:3.13.x-alpine` by digest and Watchtower skips it, since the container holds the cookies. Diun sends a notice when a new 3.13 patch release is out. To bump, resolve the new tag's multi-arch digest on the Mac (no Docker needed):
```sh
tag=3.13.19-alpine   # the new tag from Diun's notice
tok=$(curl -fsS "https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/python:pull" \
  | python3 -c 'import sys,json; print(json.load(sys.stdin)["token"])')
curl -fsSI -H "Authorization: Bearer $tok" -H "Accept: application/vnd.oci.image.index.v1+json" \
  "https://registry-1.docker.io/v2/library/python/manifests/$tag" | grep -i docker-content-digest
```
Put `python:<tag>@<digest>` in `compose/notion.yml`, push it to the NAS, run the tests in the new image (above), then `make notion up`.

**Notion's export API changed.** The most reliable source is the web app itself: in the browser, open DevTools → Network, export one page (page menu → Export), then save the network log as a HAR file. Analyze it with a script that prints only endpoint paths, header names and the shape of the JSON, with values masked. The HAR holds your cookies and a signed download link, so keep it out of the repo and delete it afterward. Compare with `find_user_id`, `export_request`, `export_activities` and `wait_for_export` in `scripts/notion_backup.py`. A page export reports through a `task_output` record (`syncRecordValuesMain`); a workspace export reports through an `export-completed` activity in `getNotificationLogV2`. Maintained open-source exporters can help too: read their source, but don't run it with your cookies. Update the fixtures in `scripts/tests/fixtures/notion/` (shapes only, placeholder values: the repo is public) and the tests first.

### What the database backups don't cover
- **Photo and video originals:** on the RAID array only. RAID survives up to two failed drives, but not deletion, theft, fire or the NAS itself failing. Off-site backup is out of scope for now. That matters more once Free Up Space removes items from iCloud.
- **`.env` and `notion.env` (secrets):** not in git, and they live on `/volume2`. Save copies to `/volume1/photos/backups/config/` after every change; the commands are in the runbook below.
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

### Public access: Cloudflare Tunnel + Access + share host

Nothing on the home network is port-forwarded. Public traffic reaches the NAS only through an outbound **Cloudflare Tunnel** (`cloudflared`, `compose/cloudflare.yml`), and each public hostname has its own job:

| Hostname | Goes to | Who gets in |
|---|---|---|
| `photos.<your-domain>` | Caddy (`:8080`) → Immich | Only people who pass **Cloudflare Access**: an allowed email with a one-time code (browsers), or a per-person **service token** (phone apps, Kuma) |
| `share.<your-domain>` | `immich-public-proxy` (`127.0.0.1:3000`) → Immich | Anyone with a share link. It serves share pages only; the login page and `/api/*` return 404 |
| `<your-domain>` (bare) | Caddy → 302 redirect to `PUBLIC_DOMAIN_REDIRECT` | Nothing is served |

At home, the app uses the LAN URL and never touches Cloudflare; away from home, Tailscale reaches the NAS directly too. Access only guards the public hostname.

```mermaid
graph LR
  V[Share-link viewer] --> S[share.&lt;domain&gt;]
  F[You / family: browser or app] --> P[photos.&lt;domain&gt;]
  P --> CA{Cloudflare Access}
  CA -->|email code or service token| T((Tunnel))
  S --> T
  T -->|:8080| C(Caddy) --> I(Immich)
  T -->|:3000| IPP(immich-public-proxy) --> I
  L[Phone on home Wi-Fi / Tailscale] -->|LAN URL :2283| I
```

#### Why this design
- **Family never installs a VPN.** Account holders sign in with an emailed code in the browser, and the phone app carries a service token set once in its settings.
- **Share-link viewers need nothing**, and never see Immich's login page or API: the share host only answers share URLs.
- **Strangers can't reach Immich's login page at all**, so password guessing and pre-auth Immich bugs are off the table. Immich's own login and 2FA still apply behind Access.
- **Everything is reversible:** deleting the Access application restores plain public access in a minute. LAN and Tailscale work regardless.

#### Known limits
- **Uploads over 100 MB fail through Cloudflare** (free-plan request limit; the Immich app doesn't chunk uploads yet). Large videos upload at home over the LAN URL, or over Tailscale. Revisit when Immich ships chunked uploads (on its roadmap).
- **After switching networks (home Wi-Fi ↔ cellular), the app can get stuck** on its previous server URL: sharing hangs on "Preparing", and nothing reaches the NAS. **Fix: force-quit and reopen the app.** Tested 2027-01-01 on cellular through Access after a restart: sharing NAS-only photos and a 177 MB NAS-only video, playing NAS-only video, and full-size photos all work (the app sends the custom headers on downloads and video playback too).

#### Set it up from scratch
All of this is also possible through the Cloudflare API; see `OPS-LOG-2026-12.md` for the exact calls.

1. **Tunnel.** Zero Trust → Networks → Tunnels → Create (cloudflared). Copy the token into `.env` as `CLOUDFLARE_TUNNEL_TOKEN`, then `make cloudflare up`. The tunnel is remotely managed: its routes live in Cloudflare, not in a local config file.
2. **Routes** (the tunnel's Public hostnames; `cloudflared` uses host networking, so targets are `localhost`):
   - `photos.<your-domain>` → `http://localhost:8080` (Caddy; `CADDY_HTTP_PORT`)
   - `share.<your-domain>` → `http://localhost:3000` (share proxy)
   - `<your-domain>` → `http://localhost:8080` (Caddy's redirect)
3. **Caddy** (`compose/Caddyfile`, copied to `CADDYFILE_TARGET`; `make caddy up`). Site blocks use the `http://` prefix because Cloudflare already terminated TLS (without it Caddy would redirect to HTTPS and loop), and set `X-Forwarded-Proto https` so Immich generates `https://` links.
4. **Share host.** Set `IMMICH_SHARE_PUBLIC_DOMAIN` in `.env`, `make share up`, then Immich → Administration → Settings → Server → **External domain** = `https://share.<your-domain>`, so new links use it.
5. **Rate limit** (Security → WAF → Rate limiting rules; the free plan has one rule): block when more than 5 requests in 10 s per IP, for 10 s, on `(host photos AND path /api/auth/login) OR (host share AND path /share/unlock)`. Leave **Bot Fight Mode off**: it can challenge the app, Kuma and the share proxy, and can't be bypassed on the free plan.
6. **Access** (Zero Trust):
   1. A team name (chosen when Zero Trust is first opened; it becomes `<team>.cloudflareaccess.com`) and the **One-time PIN** login method (on by default for new teams).
   2. Access → Service credentials → **Service tokens**: one per person's phone, plus one for Uptime Kuma. Cloudflare shows the secret once; store it (e.g. `~/.config/photo-stack/access-tokens/<name>.env`, mode 600).
   3. Access → **Policies** (reusable): "app service tokens" (action **Service Auth**, include each token) and "people" (action **Allow**, include each email, session 30 days).
   4. **Before the next step**, put the headers `CF-Access-Client-Id` / `CF-Access-Client-Secret` in each phone's Immich app (Settings → Advanced → Custom proxy headers) and in Kuma's "Immich (public)" monitor (Headers, as JSON).
   5. Access → Applications → **Self-hosted** for `photos.<your-domain>` only (not `share.`), with both policies. Leave browser-rendered SSH/VNC off. **Creating the application is the on-switch**; it has no disabled state.
7. **Verify:** anonymous `curl -sI https://photos.<your-domain>/api/server/ping` → 302 to `<team>.cloudflareaccess.com`; the same with the token headers → 200; `https://share.<your-domain>/share/healthcheck` → 200; `https://share.<your-domain>/api/server/ping` → 404.

**Rollback:** delete the Access application. Tokens and policies can stay; they do nothing on their own.

#### Share links
- Create them in the web app (album or selection → Share → **Create link**), or the app's link action. The app's plain **Share** button sends files, not links.
- Set an **expiry** and a **password** for anything that leaves the family.
- **"Show metadata"** (on by default) shows EXIF including **GPS location**, and **"Allow download"** hands out the original file, GPS included. Turn both off for links to people outside the family.
- Review or revoke links in Sharing → Shared links.

#### Adding a family member
1. **Immich:** Administration → Users → create their account (they set a password and, ideally, 2FA).
2. **Access, browser:** add their email to the "people" policy.
3. **Access, phone:** create a service token named for them (`immich-app-<name>`), add it to the "app service tokens" policy, and save its secret to your token folder.
4. **Their phone:** Immich app → server `https://photos.<your-domain>`, then Settings → Advanced → Custom proxy headers with their token's two headers. Send the secret through a private channel (e.g. a password manager share), not a group chat.
5. **Check:** they can browse off Wi-Fi, and a small photo uploads. Remind them videos over 100 MB upload only at your home or over Tailscale.

> Tell them: if the app hangs after leaving or joining Wi-Fi, force-quit and reopen it (see Known limits).

#### Removing a family member (or a lost phone)
1. **Revoke their service token** (Access → Service credentials). The app is locked out immediately; nothing else changes for anyone else.
2. **Remove their email** from the "people" policy, then revoke their active sessions (Zero Trust → Users, or the application's sessions).
3. **Immich:** disable or delete their account (Administration → Users); deleting removes their uploads after the trash period, so export first if needed.
4. A lost phone of your own: steps 1–2 for your token, create a new token, and put it on the new phone.

#### Alternatives considered
- **Tailscale for everyone:** best security, but asking non-technical family to install and stay signed in to a VPN is a non-starter; share-link viewers couldn't use it at all.
- **Public, hardened (no Access):** rate limits, 2FA and updates, but Immich's login page and API stay exposed to the internet.
- **VPS + Caddy with Let's Encrypt, or router port-forwarding:** a monthly cost or a much larger attack surface, for no gain over the tunnel.
- **Tailscale Funnel:** no custom domains, one service per node.
- **Publishing Uptime Kuma** (`uptime.<your-domain>`): declined; Pushover already reaches you anywhere, Healthchecks.io is the outside view when the NAS is down, and Kuma can read container details (including env vars) through the socket proxy. Use Tailscale for its dashboard.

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
