#!/bin/bash
# Tests for scripts/setup_nas_mount.sh. Stubs `sudo` and `mount`, so nothing is really mounted
# and no sudo password is asked for.
# Usage: bash scripts/tests/test_setup_nas_mount.sh
set -u

HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPT="$HERE/../setup_nas_mount.sh"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

OPTS="vers=3,inet,resvport,rw,hard,tcp"

pass=0; fail=0
ok()  { pass=$((pass+1)); echo "ok   - $1"; }
bad() { fail=$((fail+1)); echo "FAIL - $1"; shift; for l in "$@"; do echo "       $l"; done; }
assert_contains() { # name, haystack, needle
  case "$2" in *"$3"*) ok "$1" ;; *) bad "$1" "expected to contain: $3" "got: $2" ;; esac
}
assert_not_contains() { # name, haystack, needle
  case "$2" in *"$3"*) bad "$1" "expected NOT to contain: $3" "got: $2" ;; *) ok "$1" ;; esac
}
assert_eq() { # name, actual, expected
  if [ "$2" = "$3" ]; then ok "$1"; else bad "$1" "expected: $3" "got: $2"; fi
}

# Fake commands, first on PATH
BIN="$TMP/bin"; mkdir -p "$BIN"
cat > "$BIN/sudo" <<'SH'
#!/bin/sh
echo "sudo $*" >> "$FAKE_LOG"
exec "$@"
SH
cat > "$BIN/mount" <<'SH'
#!/bin/sh
# No args: print the fake mount table. Otherwise record the call, then succeed and add the
# share to the table; except an argument equal to $FAKE_MOUNT_FAIL fails, and one equal to
# $FAKE_MOUNT_SILENT "succeeds" without the share showing up in the table.
if [ $# -eq 0 ]; then cat "$FAKE_MOUNT_TABLE" 2>/dev/null; exit 0; fi
echo "mount $*" >> "$FAKE_LOG"
for a in "$@"; do
  [ -n "${FAKE_MOUNT_FAIL:-}" ] && [ "$a" = "$FAKE_MOUNT_FAIL" ] && { echo "mount: fake failure" >&2; exit 1; }
  [ -n "${FAKE_MOUNT_SILENT:-}" ] && [ "$a" = "$FAKE_MOUNT_SILENT" ] && exit 0
done
# args: -t nfs -o OPTS TARGET MOUNT_POINT
shift 4; echo "$1 on $2 (nfs, nodev, nosuid, mounted by tester)" >> "$FAKE_MOUNT_TABLE"
exit 0
SH
chmod +x "$BIN/sudo" "$BIN/mount"

# new_case <name>: fresh HOME, env file, log and mount table under $TMP/<name>
new_case() {
  C="$TMP/$1"; mkdir -p "$C/home"
  ENVF="$C/env"; LOG="$C/log"; TABLE="$C/mounts"
  : > "$LOG"; : > "$TABLE"
  PHOTOS_MP="$C/home/NAS/photos"
  SCRATCH_MP="$C/home/NAS/scratch"
  printf 'NAS_HOST=nas.test\nNAS_NFS_EXPORT=/volume1/photos\nNAS_MOUNT_POINT=%s\n' "$PHOTOS_MP" > "$ENVF"
}

run() { # args -> sets OUT and RC
  OUT="$(HOME="$C/home" PATH="$BIN:$PATH" PHOTO_STACK_ENV_FILE="$ENVF" \
    FAKE_LOG="$LOG" FAKE_MOUNT_TABLE="$TABLE" FAKE_MOUNT_FAIL="${FAIL_ON:-}" FAKE_MOUNT_SILENT="${SILENT_ON:-}" \
    bash "$SCRIPT" "$@" 2>&1)"
  RC=$?
}

# 1. Dry run shows both mounts and changes nothing (mount points don't exist yet)
new_case dryrun; run --dry-run
assert_eq "dry run exits 0 with missing mount points" "$RC" "0"
assert_contains "dry run mounts photos" "$OUT" "[dry-run] sudo mount -t nfs -o $OPTS nas.test:/volume1/photos $PHOTOS_MP"
assert_contains "dry run mounts scratch (default export + mount point)" "$OUT" "[dry-run] sudo mount -t nfs -o $OPTS nas.test:/volume2/scratch $SCRATCH_MP"
assert_eq "dry run calls mount nothing" "$(cat "$LOG")" ""
[ -e "$SCRATCH_MP" ] && bad "dry run creates no folders" || ok "dry run creates no folders"
assert_contains "dry run summary: photos" "$OUT" "$PHOTOS_MP: not mounted (dry run)"
assert_contains "dry run summary: scratch" "$OUT" "$SCRATCH_MP: not mounted (dry run)"

# 2. Real run with nothing mounted: both get mounted, mount points created
new_case both; run
assert_eq "mounting both exits 0" "$RC" "0"
assert_contains "photos mounted" "$(cat "$LOG")" "mount -t nfs -o $OPTS nas.test:/volume1/photos $PHOTOS_MP"
assert_contains "scratch mounted" "$(cat "$LOG")" "mount -t nfs -o $OPTS nas.test:/volume2/scratch $SCRATCH_MP"
[ -d "$SCRATCH_MP" ] && ok "scratch mount point created" || bad "scratch mount point created"
assert_contains "summary: photos mounted" "$OUT" "$PHOTOS_MP: mounted from nas.test:/volume1/photos"
assert_contains "summary: scratch mounted" "$OUT" "$SCRATCH_MP: mounted from nas.test:/volume2/scratch"

# 3. Scratch settings from .env win over the defaults
new_case custom
printf 'NAS_SCRATCH_EXPORT=/volume2/landing\nNAS_SCRATCH_MOUNT_POINT=%s\n' "$C/home/ssd" >> "$ENVF"
run --dry-run
assert_contains "custom scratch export + mount point" "$OUT" "nas.test:/volume2/landing $C/home/ssd"
assert_not_contains "default scratch not used" "$OUT" "/volume2/scratch"

# 4. Photos already mounted: skip it, still mount scratch
new_case photos-up
echo "nas.test:/volume1/photos on $PHOTOS_MP (nfs)" > "$TABLE"
run
assert_eq "one already mounted exits 0" "$RC" "0"
assert_contains "says photos already mounted" "$OUT" "$PHOTOS_MP already mounted"
assert_not_contains "photos not mounted twice" "$(cat "$LOG")" "nas.test:/volume1/photos"
assert_contains "scratch still mounted" "$(cat "$LOG")" "nas.test:/volume2/scratch $SCRATCH_MP"

# 5. Both already mounted: nothing to do
new_case both-up
printf 'nas.test:/volume1/photos on %s (nfs)\nnas.test:/volume2/scratch on %s (nfs)\n' "$PHOTOS_MP" "$SCRATCH_MP" > "$TABLE"
run
assert_eq "both already mounted exits 0" "$RC" "0"
assert_eq "both already mounted calls mount nothing" "$(cat "$LOG")" ""

# 6. Scratch mount fails: photos still mounted, script exits non-zero and names scratch
new_case scratch-fails
FAIL_ON="nas.test:/volume2/scratch" run; FAIL_ON=""
assert_eq "failed scratch exits 1" "$RC" "1"
assert_contains "photos mounted despite scratch failure" "$(cat "$LOG")" "nas.test:/volume1/photos $PHOTOS_MP"
assert_contains "failure names scratch" "$OUT" "Failed to mount: scratch"
assert_contains "summary: scratch not mounted" "$OUT" "$SCRATCH_MP: NOT MOUNTED"
assert_contains "summary: photos still mounted" "$OUT" "$PHOTOS_MP: mounted from nas.test:/volume1/photos"

# 7. Photos mount fails: scratch is still attempted
new_case photos-fails
FAIL_ON="nas.test:/volume1/photos" run; FAIL_ON=""
assert_eq "failed photos exits 1" "$RC" "1"
assert_contains "scratch mounted despite photos failure" "$(cat "$LOG")" "nas.test:/volume2/scratch $SCRATCH_MP"

# 8. autofs dry run: one map holding both entries
new_case autofs; run --autofs --dry-run
assert_eq "autofs dry run exits 0" "$RC" "0"
assert_contains "autofs map has photos" "$OUT" "$PHOTOS_MP -fstype=nfs,$OPTS nas.test:/volume1/photos"
assert_contains "autofs map has scratch" "$OUT" "$SCRATCH_MP -fstype=nfs,$OPTS nas.test:/volume2/scratch"
assert_eq "autofs dry run calls sudo nothing" "$(cat "$LOG")" ""

# 9. mount says OK but the share never appears in the mount table: that's a failure
new_case silent
SILENT_ON="nas.test:/volume2/scratch" run; SILENT_ON=""
assert_eq "share missing after mount exits 1" "$RC" "1"
assert_contains "missing share named" "$OUT" "Failed to mount: scratch"
assert_contains "summary: missing share not mounted" "$OUT" "$SCRATCH_MP: NOT MOUNTED"

# 10. An autofs placeholder alone isn't a mount: the NFS share still gets mounted
new_case autofs-placeholder
echo "map auto_photo_stack on $PHOTOS_MP (autofs, automounted, nobrowse)" > "$TABLE"
run
assert_eq "autofs placeholder run exits 0" "$RC" "0"
assert_contains "photos mounted despite placeholder" "$(cat "$LOG")" "nas.test:/volume1/photos $PHOTOS_MP"
assert_not_contains "placeholder not reported as mounted" "$OUT" "$PHOTOS_MP already mounted"

# 11. Dry run with one share already up: summary shows real state for it
new_case dryrun-one-up
echo "nas.test:/volume1/photos on $PHOTOS_MP (nfs)" > "$TABLE"
run --dry-run
assert_contains "dry run summary: mounted share" "$OUT" "$PHOTOS_MP: mounted from nas.test:/volume1/photos"
assert_contains "dry run summary: pending share" "$OUT" "$SCRATCH_MP: not mounted (dry run)"

echo
echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]
