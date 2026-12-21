#!/bin/sh
# Render free tier filesystem is ephemeral. Restore from S3 storage first, then run:
#   - agent2api.db -> Litestream (1s WAL streaming to S3 storage)
#   - *.key files  -> rclone to the same B2 bucket/prefix, on change
#
# v2 fail-closed rules (the v1 script continued past restore errors):
#   - A restore error other than "no backup yet" aborts startup. Starting
#     with an empty DB against an existing replica forks the data.
#   - If the DB was restored but account.key was not, abort. Otherwise the
#     app would mint a fresh account.key and the key-sync loop would
#     overwrite the real one in S3 storage, making encrypted accounts undecryptable.
#   - If Litestream dies while the app keeps running, exit the container
#     so Render restarts it, instead of silently running unpersisted.
set -u

: "${S3_BUCKET:?set S3_BUCKET}"
: "${S3_ENDPOINT:?set S3_ENDPOINT, e.g. https://s3.us-east-005.backblazeb2.com}"
: "${S3_REGION:?set S3_REGION, e.g. us-east-005}"
: "${S3_KEY_ID:?set S3_KEY_ID in Render env}"
: "${S3_SECRET_KEY:?set S3_SECRET_KEY in Render env, never in chat}"
S3_PREFIX="${S3_PREFIX:-agent2api-render}"
export S3_PREFIX

DATA_DIR="${AGENT2API_PROXY_HOME:-/data}"
AGENT_BIN="${AGENT_BIN:-/usr/local/bin/agent2api-server}"
LITESTREAM_BIN="${LITESTREAM_BIN:-litestream}"
RCLONE_BIN="${RCLONE_BIN:-rclone}"
LITESTREAM_CONFIG="${LITESTREAM_CONFIG:-/etc/litestream.yml}"

export AGENT2API_PROXY_PORT="${PORT:-3065}"
export AGENT2API_HOST="0.0.0.0"
export AGENT2API_PROXY_HOME="$DATA_DIR"
mkdir -p "$DATA_DIR"

# rclone S3 remote defined entirely by flags; no config file with secrets.
rclone_s3() {
  "$RCLONE_BIN" --config /dev/null \
    --s3-provider Other \
    --s3-endpoint "$S3_ENDPOINT" \
    --s3-region "$S3_REGION" \
    --s3-access-key-id "$S3_KEY_ID" \
    --s3-secret-access-key "$S3_SECRET_KEY" \
    --s3-force-path-style \
    --s3-no-check-bucket \
    "$@"
}
REMOTE=":s3:${S3_BUCKET}/${S3_PREFIX}"
KEY_FILES="account.key cloud-sync.key coding-sessions.key panel-captcha.key desktop-client.key desktop-connections.key task-plugins.key update-token.key"

is_not_found() {
  case "$1" in
    *"not found"*|*"Not Found"*|*NoSuchKey*|*"404"*|*"doesn't exist"*|*"does not exist"*) return 0 ;;
    *) return 1 ;;
  esac
}

echo "[entry] restoring key files from S3 storage (missing = first run)"
RESTORED_ACCOUNT_KEY=0
for key in $KEY_FILES; do
  err="$(rclone_s3 copyto "$REMOTE/$key" "$DATA_DIR/$key" 2>&1 >/dev/null)" && rc=0 || rc=$?
  if [ "$rc" -eq 0 ]; then
    echo "[entry] $key restored"
    [ "$key" = "account.key" ] && RESTORED_ACCOUNT_KEY=1
    # Seed the sync marker so the loop does not re-upload what we just got.
    sha256sum "$DATA_DIR/$key" 2>/dev/null | cut -d' ' -f1 > "/tmp/.synced-$key" || true
  elif is_not_found "$err"; then
    echo "[entry] $key not in S3 storage yet"
  else
    case "$err" in
      *"Transaction cap exceeded"*)
        echo "[entry] S3 daily transaction cap exceeded; waiting 1h before retry (cap resets daily)" >&2
        sleep 3600
        exec "$0" "$@"
        ;;
    esac
    echo "[entry] FATAL: restoring $key failed (not a not-found): $err" >&2
    echo "[entry] refusing to start; fix S3 settings and redeploy" >&2
    exit 1
  fi
done

echo "[entry] restoring database via Litestream (no replica = first run)"
if ! "$LITESTREAM_BIN" restore -if-db-not-exists -if-replica-exists \
      -config "$LITESTREAM_CONFIG" "$DATA_DIR/agent2api.db"; then
  echo "[entry] FATAL: Litestream restore failed; refusing to start on an empty DB" >&2
  exit 1
fi

if [ -f "$DATA_DIR/agent2api.db" ] && [ "$RESTORED_ACCOUNT_KEY" -ne 1 ]; then
  echo "[entry] FATAL: database restored but account.key missing in S3 storage." >&2
  echo "[entry] Starting now would mint a new key and overwrite the real one." >&2
  exit 1
fi

# Plugin files and other /data state (not DB/keys, handled above) are
# backed up to S3 storage so installed plugins survive container restarts.
# Excludes: logs, easy_proxies configs (regenerated), DB/WAL, key files,
# caches, and anything over 64MB. Copy (not sync) so an empty local dir
# can never delete the backup; uninstalls do not propagate.
DATA_EXCLUDES="--exclude logs/** --exclude easy-proxies/** --exclude *.db --exclude *.db-* --exclude *.key --exclude *.log --exclude *cache*/** --max-size 64M"
echo "[entry] restoring plugin/data files from S3 storage (missing = first run)"
# shellcheck disable=SC2086
if rclone_s3 copy "$REMOTE/data-backup" "$DATA_DIR" $DATA_EXCLUDES >/dev/null 2>&1; then
  echo "[entry] plugin/data files restored from S3 storage"
else
  echo "[entry] no plugin/data backup in S3 storage yet (or restore failed, continuing)"
fi

sync_data_once() {
  # shellcheck disable=SC2086
  if rclone_s3 copy "$DATA_DIR" "$REMOTE/data-backup" $DATA_EXCLUDES --transfers 4 >/dev/null 2>&1; then
    echo "[entry] plugin/data files synced to S3 storage"
  else
    echo "[entry] WARNING: plugin/data sync to S3 storage failed, will retry" >&2
  fi
}

sync_keys_once() {
  for key in $KEY_FILES; do
    if [ -f "$DATA_DIR/$key" ]; then
      cur="$(sha256sum "$DATA_DIR/$key" 2>/dev/null | cut -d' ' -f1)"
      marker="/tmp/.synced-$key"
      last="$(cat "$marker" 2>/dev/null || true)"
      if [ -n "$cur" ] && [ "$cur" != "$last" ]; then
        if rclone_s3 copyto "$DATA_DIR/$key" "$REMOTE/$key" >/dev/null 2>&1; then
          printf '%s' "$cur" > "$marker"
          echo "[entry] $key synced to S3 storage"
        else
          echo "[entry] WARNING: $key sync to S3 storage failed, will retry" >&2
        fi
      fi
    fi
  done
}

(
  n=0
  while true; do
    sync_keys_once
    n=$((n+1))
    # Plugin/data backup every ~30 minutes (180 x 10s): B2 free daily
    # transaction cap (2500 Class B/C) was exceeded by 2-min listing.
    if [ $((n % 180)) -eq 0 ]; then sync_data_once; fi
    sleep 10
  done
) &
KEYSYNC_PID=$!

# easy_proxies sidecar (optional): main pool 127.0.0.1:2323, US pool
# 127.0.0.1:2324. Configs are generated from env; without a subscription
# URL the setup script skips and Agent2API runs exactly as before.
# Each instance restarts itself if it dies; it never takes the app down.
if python3 /usr/local/bin/easy-proxies-setup.py; then
  for pool in main us; do
    cfg="$DATA_DIR/easy-proxies/$pool/config.yaml"
    if [ -f "$cfg" ]; then
      (
        cd "$DATA_DIR/easy-proxies/$pool" || exit 1
        while true; do
          echo "[entry] starting easy_proxies $pool pool"
          GOMEMLIMIT=128MiB GOGC=50 /usr/local/bin/easy_proxies --config "$cfg" || true
          echo "[entry] easy_proxies $pool exited, restarting in 5s" >&2
          sleep 5
        done
      ) &
    fi
  done
else
  echo "[entry] WARNING: easy_proxies setup failed, continuing without proxy pools" >&2
fi

"$AGENT_BIN" &
AGENT_PID=$!

(
  i=0
  while [ ! -f "$DATA_DIR/agent2api.db" ] && [ $i -lt 300 ]; do sleep 1; i=$((i+1)); done
  if [ -f "$DATA_DIR/agent2api.db" ]; then
    echo "[entry] starting Litestream replication to S3 storage"
    exec "$LITESTREAM_BIN" replicate -config "$LITESTREAM_CONFIG"
  else
    echo "[entry] ERROR: agent2api.db never appeared, replication NOT running" >&2
    exit 1
  fi
) &
LITESTREAM_PID=$!

SHUTTING_DOWN=0
shutdown() {
  [ "$SHUTTING_DOWN" -eq 1 ] && return
  SHUTTING_DOWN=1
  echo "[entry] shutting down: stopping app first, then final sync"
  kill "$AGENT_PID" 2>/dev/null || true
  i=0
  while kill -0 "$AGENT_PID" 2>/dev/null && [ $i -lt 20 ]; do sleep 1; i=$((i+1)); done
  kill -9 "$AGENT_PID" 2>/dev/null || true
  # No new writes now; give Litestream a few sync intervals to flush the WAL.
  sleep 3
  sync_keys_once
  sync_data_once
  kill "$LITESTREAM_PID" "$KEYSYNC_PID" 2>/dev/null || true
  exit 0
}
trap shutdown TERM INT

# Watchdog: app exit ends the container; Litestream exit also ends it
# (running without persistence is worse than a visible restart).
while true; do
  if ! kill -0 "$AGENT_PID" 2>/dev/null; then
    wait "$AGENT_PID" 2>/dev/null; rc=$?
    echo "[entry] agent2api exited (rc=$rc), final key sync"
    sleep 3
    sync_keys_once
    kill "$LITESTREAM_PID" "$KEYSYNC_PID" 2>/dev/null || true
    exit "$rc"
  fi
  if ! kill -0 "$LITESTREAM_PID" 2>/dev/null; then
    echo "[entry] FATAL: Litestream exited; restarting container instead of running unpersisted" >&2
    kill "$AGENT_PID" "$KEYSYNC_PID" 2>/dev/null || true
    exit 1
  fi
  sleep 2
done
