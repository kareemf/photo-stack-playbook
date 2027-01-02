#!/bin/sh
# Tests for scripts/heartbeat.sh (POSIX sh; runs on macOS and busybox).
# Usage: sh scripts/tests/test_heartbeat.sh
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../heartbeat.sh"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

pass=0; fail=0
assert_contains() { # name, haystack, needle
  case "$2" in
    *"$3"*) pass=$((pass+1)); echo "ok   - $1" ;;
    *) fail=$((fail+1)); echo "FAIL - $1"; echo "       expected to contain: $3"; echo "       got: $2" ;;
  esac
}

# make_backup <dir> <name> <size_kb> <touch -t stamp or empty for now>
make_backup() {
  mkdir -p "$1"
  dd if=/dev/zero of="$1/$2" bs=1024 count="$3" 2>/dev/null
  [ -n "$4" ] && touch -t "$4" "$1/$2"
  return 0
}

# Healthy /proc/mdstat from this NAS (RAID6 + the Volume 2 mirror), the default for every run
HEALTHY_MDSTAT="$TMP/mdstat-healthy"
cat > "$HEALTHY_MDSTAT" <<'MD'
Personalities : [raid0] [raid1] [raid4] [raid5] [raid6] [raid10]
md3 : active raid1 nvme1n1p2[1] nvme0n1p2[0]
      960629760 blocks super 1.2 [2/2] [UU]
      bitmap: 1/8 pages [4KB], 65536KB chunk

md1 : active raid6 sda2[0] sdd2[3] sdc2[2] sdb2[1]
      15595788288 blocks super 1.2 level 6, 64k chunk, algorithm 2 [4/4] [UUUU]
      bitmap: 1/59 pages [4KB], 65536KB chunk

unused devices: <none>
MD

# Fake df: prints `df -P` output using the use% listed for each path in $FAKE_DF ("<path> <pct>" lines).
# A path not listed makes it fail like df does for a missing path.
mkdir -p "$TMP/bin"
cat > "$TMP/bin/df" <<'SH'
#!/bin/sh
p=""; for a in "$@"; do p="$a"; done
pct="$(awk -v p="$p" '$1 == p { print $2 }' "$FAKE_DF")"
[ -n "$pct" ] || { echo "df: $p: No such file or directory" >&2; exit 1; }
echo "Filesystem     1024-blocks      Used Available Capacity Mounted on"
echo "/dev/fake         1000000    500000    500000      $pct% $p"
SH
chmod +x "$TMP/bin/df"
HEALTHY_DF="$TMP/df-healthy"
printf '/backups 8\n/vol2 2\n' > "$HEALTHY_DF"

run() { # dir [mdstat file] [fake df file] -> output of one dry-run pass
  BACKUP_DIR="$1" BACKUP_MAX_AGE_HOURS=26 MDSTAT_FILE="${2:-$HEALTHY_MDSTAT}" \
    FAKE_DF="${3:-$HEALTHY_DF}" PATH="$TMP/bin:$PATH" \
    DISK_PATHS="volume1:/backups volume2:/vol2" DISK_MAX_PERCENT=85 \
    HC_PING_URL_NAS="" HC_PING_URL_BACKUP="" HC_PING_URL_RAID="" HC_PING_URL_DISK="" \
    sh "$SCRIPT" once 2>&1
}

# 1. Fresh, normal-size backup -> backup OK
d="$TMP/fresh"; make_backup "$d" "immich-db-backup-20261230T020000-v4.0.1-pg14.sql.gz" 2048 ""
out="$(run "$d")"
assert_contains "fresh backup reports success" "$out" "backup: success"
assert_contains "nas heartbeat always pings" "$out" "nas: success"

# 2. Only a stale backup (2020) -> backup FAIL with reason
d="$TMP/stale"; make_backup "$d" "immich-db-backup-20200101T020000-v4.0.1-pg14.sql.gz" 2048 "202001010200"
out="$(run "$d")"
assert_contains "stale backup reports fail" "$out" "backup: fail"
assert_contains "stale backup says why" "$out" "no backup newer than 26h"

# 3. Fresh but suspiciously tiny backup -> FAIL
d="$TMP/tiny"; make_backup "$d" "immich-db-backup-20261230T020000-v4.0.1-pg14.sql.gz" 1 ""
out="$(run "$d")"
assert_contains "tiny backup reports fail" "$out" "backup: fail"

# 4. Empty dir -> FAIL
d="$TMP/empty"; mkdir -p "$d"
out="$(run "$d")"
assert_contains "no backups reports fail" "$out" "backup: fail"

# 5. Missing dir -> FAIL (not a crash)
out="$(run "$TMP/does-not-exist")"
assert_contains "missing dir reports fail" "$out" "backup: fail"

# 6. Unrelated fresh files don't count as backups
d="$TMP/unrelated"; make_backup "$d" "notes.txt" 2048 ""
out="$(run "$d")"
assert_contains "unrelated files ignored" "$out" "backup: fail"

# 7. Stale + fresh mixed -> success (newest wins)
d="$TMP/mixed"
make_backup "$d" "immich-db-backup-20200101T020000-v2.7.5-pg14.sql.gz" 2048 "202001010200"
make_backup "$d" "immich-db-backup-20261230T020000-v4.0.1-pg14.sql.gz" 2048 ""
out="$(run "$d")"
assert_contains "mixed dir uses newest backup" "$out" "backup: success"

# 8. Dry-run never contacts the network
assert_contains "dry run is labelled" "$out" "(dry run)"

# --- RAID checks (MDSTAT_FILE stands in for /proc/mdstat) ---
fresh="$TMP/fresh"

# 9. Healthy arrays -> raid OK, naming each array
out="$(run "$fresh")"
assert_contains "healthy arrays report success" "$out" "raid: success"
assert_contains "healthy lists the mirror" "$out" "md3 [UU]"
assert_contains "healthy lists the RAID6" "$out" "md1 [UUUU]"

# 10. Mirror rebuilding (one member missing) -> FAIL, names the array
m="$TMP/mdstat-mirror-degraded"
cat > "$m" <<'MD'
Personalities : [raid1] [raid6]
md3 : active raid1 nvme1n1p2[1] nvme0n1p2[0]
      960629760 blocks super 1.2 [2/1] [U_]
      [>....................]  recovery =  1.4% (14401664/960629760) finish=26.2min speed=600069K/sec
      bitmap: 1/8 pages [4KB], 65536KB chunk

md1 : active raid6 sda2[0] sdd2[3] sdc2[2] sdb2[1]
      15595788288 blocks super 1.2 level 6, 64k chunk, algorithm 2 [4/4] [UUUU]

unused devices: <none>
MD
out="$(run "$fresh" "$m")"
assert_contains "degraded mirror reports fail" "$out" "raid: fail"
assert_contains "degraded mirror names md3" "$out" "md3 [U_]"
assert_contains "degraded mirror shows recovery progress" "$out" "recovery"

# 11. RAID6 lost a disk -> FAIL
m="$TMP/mdstat-raid6-degraded"
cat > "$m" <<'MD'
Personalities : [raid1] [raid6]
md3 : active raid1 nvme1n1p2[1] nvme0n1p2[0]
      960629760 blocks super 1.2 [2/2] [UU]

md1 : active raid6 sda2[0] sdd2[3] sdc2[2]
      15595788288 blocks super 1.2 level 6, 64k chunk, algorithm 2 [4/3] [UU_U]

unused devices: <none>
MD
out="$(run "$fresh" "$m")"
assert_contains "degraded raid6 reports fail" "$out" "raid: fail"
assert_contains "degraded raid6 names md1" "$out" "md1 [UU_U]"

# 12. A member marked faulty (F) -> FAIL even before the status shows '_'
m="$TMP/mdstat-faulty"
cat > "$m" <<'MD'
Personalities : [raid1]
md3 : active raid1 nvme1n1p2[1](F) nvme0n1p2[0]
      960629760 blocks super 1.2 [2/2] [UU]

unused devices: <none>
MD
out="$(run "$fresh" "$m")"
assert_contains "faulty member reports fail" "$out" "raid: fail"
assert_contains "faulty member is named" "$out" "md3 faulty member"

# 13. No arrays at all (unexpected on this NAS) -> FAIL, not a silent pass
m="$TMP/mdstat-empty"
printf 'Personalities : \nunused devices: <none>\n' > "$m"
out="$(run "$fresh" "$m")"
assert_contains "no arrays reports fail" "$out" "raid: fail"
assert_contains "no arrays says why" "$out" "no md arrays"

# 14. mdstat unreadable -> FAIL
out="$(run "$fresh" "$TMP/no-such-mdstat")"
assert_contains "missing mdstat reports fail" "$out" "raid: fail"

# 15. A scrub (check) on a healthy array is not a failure
m="$TMP/mdstat-check"
cat > "$m" <<'MD'
Personalities : [raid6]
md1 : active raid6 sda2[0] sdd2[3] sdc2[2] sdb2[1]
      15595788288 blocks super 1.2 level 6, 64k chunk, algorithm 2 [4/4] [UUUU]
      [=>...................]  check =  5.0% (389894707/7797894144) finish=600.0min speed=200000K/sec

unused devices: <none>
MD
out="$(run "$fresh" "$m")"
assert_contains "scrub on healthy array is success" "$out" "raid: success"

# 16. A raid failure doesn't stop the other checks
out="$(run "$fresh" "$TMP/no-such-mdstat")"
assert_contains "nas still pings when raid fails" "$out" "nas: success"
assert_contains "backup still checked when raid fails" "$out" "backup: success"

# --- Disk space checks (fake df; DISK_MAX_PERCENT=85) ---

# 17. Both volumes well under the limit -> disk OK, naming each with its use
out="$(run "$fresh")"
assert_contains "healthy disks report success" "$out" "disk: success"
assert_contains "healthy disk lists volume1" "$out" "volume1 8%"
assert_contains "healthy disk lists volume2" "$out" "volume2 2%"

# 18. One volume at the limit -> FAIL, naming it and the limit
f="$TMP/df-full"; printf '/backups 8\n/vol2 85\n' > "$f"
out="$(run "$fresh" "$HEALTHY_MDSTAT" "$f")"
assert_contains "volume at limit reports fail" "$out" "disk: fail"
assert_contains "full volume is named" "$out" "volume2 85%"
assert_contains "limit is stated" "$out" "limit 85%"

# 19. Just under the limit -> still OK
f="$TMP/df-84"; printf '/backups 84\n/vol2 2\n' > "$f"
out="$(run "$fresh" "$HEALTHY_MDSTAT" "$f")"
assert_contains "84% is under the limit" "$out" "disk: success"

# 20. A path df can't read (mount missing) -> FAIL, not a silent pass
f="$TMP/df-missing"; printf '/backups 8\n' > "$f"
out="$(run "$fresh" "$HEALTHY_MDSTAT" "$f")"
assert_contains "unreadable path reports fail" "$out" "disk: fail"
assert_contains "unreadable path is named" "$out" "volume2: cannot read"

# 21. A disk failure doesn't stop the other checks
assert_contains "nas still pings when disk fails" "$out" "nas: success"
assert_contains "raid still checked when disk fails" "$out" "raid: success"

echo; echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]
