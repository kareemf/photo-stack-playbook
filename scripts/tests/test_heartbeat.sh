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

run() { # dir -> output of one dry-run pass
  BACKUP_DIR="$1" BACKUP_MAX_AGE_HOURS=26 HC_PING_URL_NAS="" HC_PING_URL_BACKUP="" \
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

echo; echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]
