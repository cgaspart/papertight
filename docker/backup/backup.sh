#!/usr/bin/env bash
# Streams Postgres (pg_dump -Fc) and /data (tar.gz) through age public-key encryption straight to S3-compatible
# storage via rclone, then removes copies older than BACKUP_KEEP_DAYS. No plaintext touches local disk, and only the
# public age key lives in this container.
#
# Usage:
#   backup.sh schedule   validate config, install the crontab, and run crond in the foreground (default)
#   backup.sh once       run one backup cycle now (also invoked by cron)
#   backup.sh check      validate config and exit
set -euo pipefail
umask 077

log() {
  printf '%s [backup] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

die() {
  printf '%s [backup] ERROR: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2
  exit 1
}

require_env() {
  local name="$1"
  if [ -z "${!name:-}" ]; then
    die "missing required environment variable: ${name}"
  fi
}

configure() {
  require_env PGHOST
  require_env PGUSER
  require_env PGDATABASE
  require_env PGPASSWORD
  require_env BACKUP_RECIPIENT
  require_env BACKUP_S3_ENDPOINT
  require_env BACKUP_S3_BUCKET
  require_env BACKUP_S3_ACCESS_KEY_ID
  require_env BACKUP_S3_SECRET_ACCESS_KEY

  export PGPORT="${PGPORT:-5432}"
  BACKUP_S3_PROVIDER="${BACKUP_S3_PROVIDER:-Hetzner}"
  BACKUP_S3_REGION="${BACKUP_S3_REGION:-hel1}"
  BACKUP_DATA_DIR="${BACKUP_DATA_DIR:-/data}"
  BACKUP_KEEP_DAYS="${BACKUP_KEEP_DAYS:-7}"
  BACKUP_SCHEDULE="${BACKUP_SCHEDULE:-0 3 * * *}"

  # Trim slashes and refuse an empty or traversing prefix so pruning can never reach other projects in the bucket.
  BACKUP_PREFIX="${BACKUP_PREFIX:-papertight}"
  while [[ "$BACKUP_PREFIX" == /* ]]; do BACKUP_PREFIX="${BACKUP_PREFIX#/}"; done
  while [[ "$BACKUP_PREFIX" == */ ]]; do BACKUP_PREFIX="${BACKUP_PREFIX%/}"; done
  if [ -z "$BACKUP_PREFIX" ] || [[ "/$BACKUP_PREFIX/" == *"/../"* ]] || [[ "/$BACKUP_PREFIX/" == *"/./"* ]]; then
    die "BACKUP_PREFIX must be a non-empty relative path (got: ${BACKUP_PREFIX})"
  fi

  if ! [[ "$BACKUP_KEEP_DAYS" =~ ^[1-9][0-9]*$ ]]; then
    die "BACKUP_KEEP_DAYS must be a positive integer (got: ${BACKUP_KEEP_DAYS})"
  fi

  case "$BACKUP_SCHEDULE" in
    *$'\n'*|*$'\r'*) die "BACKUP_SCHEDULE must be a single line" ;;
  esac
  local fields=()
  set -f
  # shellcheck disable=SC2206
  fields=($BACKUP_SCHEDULE)
  set +f
  if [ "${#fields[@]}" -ne 5 ]; then
    die "BACKUP_SCHEDULE must have 5 cron fields (got: ${BACKUP_SCHEDULE})"
  fi
  local field
  for field in "${fields[@]}"; do
    if ! [[ "$field" =~ ^[0-9*/,-]+$ ]]; then
      die "BACKUP_SCHEDULE contains an invalid cron field: ${field}"
    fi
  done

  if ! [[ "$BACKUP_S3_BUCKET" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]]; then
    die "BACKUP_S3_BUCKET is not a valid bucket name (got: ${BACKUP_S3_BUCKET})"
  fi
  if [[ "$BACKUP_S3_ENDPOINT" != https://* ]] && [ "${BACKUP_S3_ALLOW_HTTP:-off}" != "on" ]; then
    die "BACKUP_S3_ENDPOINT must use https:// (set BACKUP_S3_ALLOW_HTTP=on only for local testing)"
  fi

  if [ ! -d "$BACKUP_DATA_DIR" ]; then
    die "data directory not found: ${BACKUP_DATA_DIR}"
  fi

  if ! printf '' | age -r "$BACKUP_RECIPIENT" >/dev/null 2>&1; then
    die "BACKUP_RECIPIENT is not a valid age public key"
  fi

  export RCLONE_CONFIG=/dev/null
  export RCLONE_CONFIG_STORE_TYPE=s3
  export RCLONE_CONFIG_STORE_PROVIDER="$BACKUP_S3_PROVIDER"
  export RCLONE_CONFIG_STORE_ENDPOINT="$BACKUP_S3_ENDPOINT"
  export RCLONE_CONFIG_STORE_REGION="$BACKUP_S3_REGION"
  export RCLONE_CONFIG_STORE_ACCESS_KEY_ID="$BACKUP_S3_ACCESS_KEY_ID"
  export RCLONE_CONFIG_STORE_SECRET_ACCESS_KEY="$BACKUP_S3_SECRET_ACCESS_KEY"
  export RCLONE_CONFIG_STORE_NO_CHECK_BUCKET=true

  REMOTE="store:${BACKUP_S3_BUCKET}/${BACKUP_PREFIX}"
}

dump_db() {
  pg_dump --format=custom --no-password
}

dump_files() {
  local rc=0
  tar -C "$BACKUP_DATA_DIR" -czf - . || rc=$?
  # GNU tar exits 1 when a file changes or vanishes mid-read (for example SQLite WAL or an upload staging file).
  if [ "$rc" -gt 1 ]; then
    return "$rc"
  fi
}

upload_encrypted() {
  local name="$1"
  local producer="$2"
  local final="${REMOTE}/${name}"
  local staging="${REMOTE}/.${name}.incomplete"

  if ! "$producer" | age -r "$BACKUP_RECIPIENT" | rclone rcat "$staging"; then
    rclone deletefile "$staging" 2>/dev/null || true
    die "failed to stream ${name}"
  fi
  if ! rclone moveto "$staging" "$final"; then
    rclone deletefile "$staging" 2>/dev/null || true
    die "failed to finalize ${name}"
  fi
  local bytes
  bytes="$(rclone ls "$final" 2>/dev/null | awk '{print $1}' || true)"
  log "uploaded ${name} (${bytes:-?} bytes)"
}

run_once() {
  configure
  exec 9>/tmp/backup.lock
  if ! flock -n 9; then
    die "another backup run is already in progress"
  fi

  local stamp
  stamp="$(date -u +%Y-%m-%dT%H%M%SZ)"
  log "starting encrypted backup (${stamp})"

  upload_encrypted "db-${stamp}.dump.age" dump_db
  upload_encrypted "files-${stamp}.tar.gz.age" dump_files

  # Prune only after both uploads succeeded, and only files matching this service's naming pattern.
  rclone delete \
    --min-age "${BACKUP_KEEP_DAYS}d" \
    --include '/db-*.dump.age' \
    --include '/files-*.tar.gz.age' \
    --include '/.*.incomplete' \
    "$REMOTE"
  log "completed encrypted backup (${stamp}); pruned copies older than ${BACKUP_KEEP_DAYS}d"
}

run_schedule() {
  configure
  local cron_line="${BACKUP_SCHEDULE} /usr/local/bin/backup.sh once >/proc/$$/fd/1 2>/proc/$$/fd/2"
  printf '%s\n' "$cron_line" | crontab -
  log "scheduled encrypted backups (${BACKUP_SCHEDULE} UTC, keep ${BACKUP_KEEP_DAYS}d, target ${REMOTE})"
  exec crond -f -l 8 -L /dev/stderr
}

case "${1:-schedule}" in
  schedule) run_schedule ;;
  once) run_once ;;
  check) configure; log "configuration ok (target ${REMOTE}, keep ${BACKUP_KEEP_DAYS}d)" ;;
  *) die "unknown command: ${1} (expected schedule, once, or check)" ;;
esac
