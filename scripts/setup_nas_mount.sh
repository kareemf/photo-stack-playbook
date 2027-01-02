#!/bin/bash
# Mount the NAS's NFS shares on this Mac:
#   photos  (NAS_NFS_EXPORT, /volume1 HDD RAID6)   -> NAS_MOUNT_POINT: permanent home for photos and videos
#   scratch (NAS_SCRATCH_EXPORT, /volume2 NVMe mirror) -> NAS_SCRATCH_MOUNT_POINT: SSD landing zone
# Each share is mounted independently: one failing doesn't stop the other. Every run ends with a
# summary read back from the mount table, and exits 1 unless every share is mounted (dry runs excepted).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
ENV_FILE="${PHOTO_STACK_ENV_FILE:-$PROJECT_ROOT/.env}"  # override for tests

DRY_RUN=0
USE_AUTOFS=0

usage() {
  cat <<'USAGE'
Usage: setup_nas_mount.sh [--dry-run] [--autofs]
  --dry-run     Show actions without making changes
  --autofs      Configure macOS autofs for the mounts (requires sudo)
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --autofs)
      USE_AUTOFS=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage
      exit 1
      ;;
  esac
done

if [ ! -f "$ENV_FILE" ]; then
  echo "Missing $ENV_FILE with NAS settings." >&2
  exit 1
fi

set -a
source "$ENV_FILE"
set +a

for var in NAS_HOST NAS_NFS_EXPORT; do
  if [ -z "${!var:-}" ]; then
    echo "Missing $var in $ENV_FILE." >&2
    exit 1
  fi
done

# inet: IPv4 only. With a .local hostname, macOS otherwise tries IPv6 first, and the NAS's NFS rule
#       (which matches this Mac by hostname) refuses the IPv6 address as "unmatched host".
# resvport: the NAS's NFS export requires a reserved (privileged) client port.
NFS_OPTIONS="${NFS_MOUNT_OPTIONS:-vers=3,inet,resvport,rw,hard,tcp}"

# Default mount points live under $HOME: no sudo needed to create them, and they survive reboots
# (macOS may clean out empty folders in /Volumes).
SHARE_NAMES=(photos scratch)
SHARE_EXPORTS=("$NAS_NFS_EXPORT" "${NAS_SCRATCH_EXPORT:-/volume2/scratch}")
SHARE_MOUNT_POINTS=("${NAS_MOUNT_POINT:-$HOME/NAS/photos}" "${NAS_SCRATCH_MOUNT_POINT:-$HOME/NAS/scratch}")

# NFS only: once autofs is set up, the mount table also lists a placeholder
# ("map auto_photo_stack on <mp> (autofs, ...)") for a share that isn't mounted yet.
is_mounted() { # mount_point
  mount | grep -F " on $1 (nfs" >/dev/null
}

mounted_from() { # mount_point -> the mounted source, e.g. host:/volume1/photos
  mount | grep -F " on $1 (nfs" | head -n 1 | sed 's/ on .*//'
}

# Prints one line per share and exits 1 if any isn't mounted (0 on a dry run).
summarize_and_exit() {
  local i name mp missing=()
  echo "Summary:"
  for i in "${!SHARE_NAMES[@]}"; do
    name="${SHARE_NAMES[$i]}"; mp="${SHARE_MOUNT_POINTS[$i]}"
    if is_mounted "$mp"; then
      printf '  %-8s %s: mounted from %s\n' "$name" "$mp" "$(mounted_from "$mp")"
    elif [ "$DRY_RUN" -eq 1 ]; then
      printf '  %-8s %s: not mounted (dry run)\n' "$name" "$mp"
    else
      printf '  %-8s %s: NOT MOUNTED\n' "$name" "$mp"
      missing+=("$name")
    fi
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    echo "Failed to mount: ${missing[*]}" >&2
    exit 1
  fi
  exit 0
}

prepare_mount_point() { # name mount_point
  local name="$1" mp="$2"
  if [ "$DRY_RUN" -eq 1 ]; then
    if [ ! -d "$mp" ]; then
      printf '[dry-run] mkdir -p %q\n' "$mp"
      return 0
    fi
  elif ! mkdir -p "$mp" 2>/dev/null; then
    echo "[$name] Failed to create mount point $mp. Adjust permissions or set its mount point in .env." >&2
    return 1
  fi
  if [ ! -w "$mp" ]; then
    echo "[$name] Mount point $mp is not writable by $(whoami)." >&2
    return 1
  fi
}

mount_share() { # name export mount_point
  local name="$1" target="${NAS_HOST}:$2" mp="$3"
  if is_mounted "$mp"; then
    echo "[$name] $mp already mounted."
    return 0
  fi
  prepare_mount_point "$name" "$mp" || return 1

  echo "[$name] Mounting $target at $mp (NFSv3)..."
  if [ "$DRY_RUN" -eq 1 ]; then
    printf '[dry-run] sudo mount -t nfs -o %s %s %q\n' "$NFS_OPTIONS" "$target" "$mp"
    return 0
  fi
  if ! sudo mount -t nfs -o "$NFS_OPTIONS" "$target" "$mp"; then
    echo "[$name] mount -t nfs failed for $target. Check the export path and the NAS's NFS rule." >&2
    return 1
  fi
  echo "[$name] Mounted. Unmount with: sudo umount \"$mp\""
}

configure_autofs() {
  local auto_master_d="/etc/auto_master.d"
  local map_file="/etc/auto_photo_stack"
  local master_snippet="${auto_master_d}/photo-stack.autofs"
  local entries=() i name mp

  echo "Configuring autofs (requires sudo)..."
  # Prepare every mount point before touching /etc, so a bad one leaves the old map in place.
  for i in "${!SHARE_NAMES[@]}"; do
    name="${SHARE_NAMES[$i]}"; mp="${SHARE_MOUNT_POINTS[$i]}"
    if ! is_mounted "$mp"; then
      prepare_mount_point "$name" "$mp" || return 1
    fi
    entries+=("${mp} -fstype=nfs,${NFS_OPTIONS} ${NAS_HOST}:${SHARE_EXPORTS[$i]}")
  done

  if [ "$DRY_RUN" -eq 1 ]; then
    for i in "${!SHARE_NAMES[@]}"; do
      mp="${SHARE_MOUNT_POINTS[$i]}"
      is_mounted "$mp" && printf '[dry-run] sudo umount %q\n' "$mp"
    done
    echo "[dry-run] sudo install -d ${auto_master_d}"
    echo "[dry-run] sudo tee ${map_file} with:"
    printf '  %s\n' "${entries[@]}"
    echo "[dry-run] echo \"/- ${map_file}\" | sudo tee ${master_snippet}"
    echo "[dry-run] sudo automount -cv"
    return 0
  fi

  for i in "${!SHARE_NAMES[@]}"; do
    name="${SHARE_NAMES[$i]}"; mp="${SHARE_MOUNT_POINTS[$i]}"
    if is_mounted "$mp"; then
      echo "[$name] Unmounting current mount at $mp..."
      sudo umount "$mp" || {
        echo "[$name] Failed to unmount $mp. Ensure it is not in use." >&2
        return 1
      }
    fi
  done

  [ -d "$auto_master_d" ] || sudo install -d "$auto_master_d"
  printf '%s\n' "${entries[@]}" | sudo tee "$map_file" >/dev/null
  echo "/- $map_file" | sudo tee "$master_snippet" >/dev/null
  sudo automount -cv >/dev/null

  echo "autofs configured. Accessing the mount points to trigger the mounts..."
  for mp in "${SHARE_MOUNT_POINTS[@]}"; do
    ls "$mp/" >/dev/null 2>&1 || true
  done
}

if [ "$USE_AUTOFS" -eq 1 ]; then
  configure_autofs || exit 1
  summarize_and_exit
fi

for i in "${!SHARE_NAMES[@]}"; do
  # Failures are reported by the summary, which reads the mount table rather than trusting exit codes.
  mount_share "${SHARE_NAMES[$i]}" "${SHARE_EXPORTS[$i]}" "${SHARE_MOUNT_POINTS[$i]}" || true
done
summarize_and_exit
