#!/bin/sh
# heartbeat.sh: outbound "dead man's switch" pings to Healthchecks.io (POSIX sh / busybox).
#
# Three checks, each with its own Healthchecks.io ping URL:
#   nas    - pinged every run. If pings stop (NAS down, internet down, Docker stuck),
#            Healthchecks.io alerts you. Nothing on the NAS can report its own death.
#   backup - success if the newest Immich DB backup (immich-db-backup-*.sql.gz) is newer than
#            BACKUP_MAX_AGE_HOURS and larger than BACKUP_MIN_SIZE_KB; otherwise pings /fail
#            with the reason.
#   raid   - success if every md array in MDSTAT_FILE has all members ([UU], [UUUU]) and none is
#            marked faulty (F); otherwise pings /fail naming the array (and any rebuild progress).
#            /proc/mdstat isn't namespaced, so a container sees the host's arrays.
#
# Usage: heartbeat.sh once   # one pass (used by tests / manual runs)
#        heartbeat.sh loop   # forever, every HEARTBEAT_INTERVAL_SECONDS (container entrypoint)
#
# Env:
#   HC_PING_URL_NAS, HC_PING_URL_BACKUP, HC_PING_URL_RAID   empty = dry run (print, don't ping)
#   BACKUP_DIR                            default /backups
#   BACKUP_MAX_AGE_HOURS                  default 26 (Immich backs up daily at 02:00)
#   BACKUP_MIN_SIZE_KB                    default 1024 (a real dump is tens of MB)
#   MDSTAT_FILE                           default /proc/mdstat
#   HEARTBEAT_INTERVAL_SECONDS            default 300
set -u

BACKUP_DIR="${BACKUP_DIR:-/backups}"
BACKUP_MAX_AGE_HOURS="${BACKUP_MAX_AGE_HOURS:-26}"
BACKUP_MIN_SIZE_KB="${BACKUP_MIN_SIZE_KB:-1024}"
HEARTBEAT_INTERVAL_SECONDS="${HEARTBEAT_INTERVAL_SECONDS:-300}"
HC_PING_URL_NAS="${HC_PING_URL_NAS:-}"
HC_PING_URL_BACKUP="${HC_PING_URL_BACKUP:-}"
HC_PING_URL_RAID="${HC_PING_URL_RAID:-}"
MDSTAT_FILE="${MDSTAT_FILE:-/proc/mdstat}"

log() { echo "$(date '+%Y-%m-%dT%H:%M:%S') $*"; }

# ping <check-name> <url> <success|fail> <message>
ping_hc() {
  name="$1"; url="$2"; status="$3"; msg="$4"
  if [ -z "$url" ]; then
    log "$name: $status (dry run) $msg"
    return 0
  fi
  target="$url"; [ "$status" = "fail" ] && target="$url/fail"
  if curl -fsS -m 10 --retry 3 -o /dev/null --data-raw "$msg" "$target"; then
    log "$name: $status $msg"
  else
    log "$name: $status (PING FAILED) $msg"
  fi
}

# Prints a one-line verdict and returns 0 (fresh) / 1 (problem).
check_backup() {
  if [ ! -d "$BACKUP_DIR" ]; then
    echo "backup dir $BACKUP_DIR not found"; return 1
  fi
  max_min=$((BACKUP_MAX_AGE_HOURS * 60))
  newest_ok="$(find "$BACKUP_DIR" -maxdepth 1 -type f -name 'immich-db-backup-*.sql.gz' \
                 -mmin -"$max_min" -size +"${BACKUP_MIN_SIZE_KB}"k 2>/dev/null | sort | tail -1)"
  if [ -n "$newest_ok" ]; then
    echo "latest: $(basename "$newest_ok")"; return 0
  fi
  newest_any="$(find "$BACKUP_DIR" -maxdepth 1 -type f -name 'immich-db-backup-*.sql.gz' 2>/dev/null | sort | tail -1)"
  if [ -z "$newest_any" ]; then
    echo "no immich-db-backup-*.sql.gz files in $BACKUP_DIR"; return 1
  fi
  echo "no backup newer than ${BACKUP_MAX_AGE_HOURS}h and larger than ${BACKUP_MIN_SIZE_KB}KB (newest file: $(basename "$newest_any"))"
  return 1
}

# Prints a one-line verdict and returns 0 (all arrays complete) / 1 (degraded, faulty, unreadable).
check_raid() {
  if [ ! -r "$MDSTAT_FILE" ]; then
    echo "cannot read $MDSTAT_FILE"; return 1
  fi
  awk '
    function add(s) { bad = (bad == "" ? s : bad "; " s) }
    /^md[0-9]+[ \t]*:/ {
      name = $1; n++
      if ($0 ~ /\(F\)/) add(name " faulty member")
      next
    }
    name != "" && /blocks/ {
      st = ""
      for (i = 1; i <= NF; i++) if ($i ~ /^\[[U_]+\]$/) st = $i
      if (st ~ /_/) { add(name " " st); degraded = name }
      else if (st != "") ok = (ok == "" ? name " " st : ok ", " name " " st)
      next
    }
    name != "" && name == degraded && /(recovery|resync|reshape)[ \t]*=/ {
      for (i = 1; i <= NF; i++) if ($i ~ /^(recovery|resync|reshape)$/) bad = bad " (" $i " " $(i + 2) ")"
    }
    END {
      if (n == 0) { print "no md arrays in mdstat"; exit 1 }
      if (bad != "") { print "degraded: " bad; exit 1 }
      print n " arrays OK: " ok
    }' "$MDSTAT_FILE"
}

run_once() {
  ping_hc nas "$HC_PING_URL_NAS" success "alive"
  if verdict="$(check_backup)"; then
    ping_hc backup "$HC_PING_URL_BACKUP" success "$verdict"
  else
    ping_hc backup "$HC_PING_URL_BACKUP" fail "$verdict"
  fi
  if verdict="$(check_raid)"; then
    ping_hc raid "$HC_PING_URL_RAID" success "$verdict"
  else
    ping_hc raid "$HC_PING_URL_RAID" fail "$verdict"
  fi
}

case "${1:-once}" in
  once) run_once ;;
  loop) while true; do run_once; sleep "$HEARTBEAT_INTERVAL_SECONDS"; done ;;
  *) echo "usage: $0 once|loop" >&2; exit 2 ;;
esac
