#!/usr/bin/env bash
# Deploy one reviewed commit of the FirstResponder config repository to this host.
#
#   sudo firstresponder-deploy <commit-sha>
#
# CI calls it through an SSH key whose forced command is this script; the
# commit then arrives in SSH_ORIGINAL_COMMAND. Install it outside the config
# folder (e.g. /usr/local/bin) so a config change can never change it.
#
# Steps: refuse commits that are not on main; refuse if the web UI changed
# settings since the last deploy (FORCE=1 to discard them); validate the
# commit with the FirstResponder image and environment running here; check it
# out and restart; wait until FirstResponder reports it is running; otherwise
# put the previous commit back, restart, and fail.
set -euo pipefail

APP_DIR=${APP_DIR:-/opt/firstresponder}            # docker-compose.yml and .env
CONFIG_DIR=${CONFIG_DIR:-$APP_DIR/config}          # git checkout of the config repo, mounted at /config
SERVICE=${SERVICE:-firstresponder}                 # compose service name
BRANCH=${BRANCH:-main}
HEALTH_URL=${HEALTH_URL:-}                         # e.g. http://127.0.0.1:8080/healthz if the web UI or API is on
WAIT_SECONDS=${WAIT_SECONDS:-90}

SHA=${1:-${SSH_ORIGINAL_COMMAND:-}}
if [[ ! "$SHA" =~ ^[0-9a-f]{7,40}$ ]]; then
  echo "usage: firstresponder-deploy <commit sha>" >&2
  exit 2
fi

cd "$APP_DIR"
git_c() { git -C "$CONFIG_DIR" "$@"; }

log() { printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*"; }

log "Fetching the config repository"
git_c fetch --quiet origin "$BRANCH"
if ! git_c merge-base --is-ancestor "$SHA" "origin/$BRANCH"; then
  echo "Refusing: $SHA is not on $BRANCH, so it has not been reviewed." >&2
  exit 3
fi
SHA=$(git_c rev-parse --verify "$SHA^{commit}")

# Settings saved in the web UI change files in this checkout. Never overwrite
# them silently: they must come back through a pull request first.
if [[ -n "$(git_c status --porcelain --untracked-files=no)" ]]; then
  echo "Settings were changed on the server (web UI) and are not in git:" >&2
  git_c status --short --untracked-files=no >&2
  if [[ "${FORCE:-0}" != 1 ]]; then
    echo "Raise them as a pull request (the text is in Settings > Settings history)," >&2
    echo "or run again with FORCE=1 to discard them (they are stashed in $CONFIG_DIR)." >&2
    exit 4
  fi
  git_c stash push --quiet -m "web UI changes found before deploying $SHA"
  log "Stashed the web UI changes (git -C $CONFIG_DIR stash list)"
fi

PREVIOUS=$(git_c rev-parse HEAD)
if [[ "$PREVIOUS" == "$SHA" ]]; then
  log "$SHA is already deployed"
  exit 0
fi

log "Validating $SHA with the FirstResponder version and environment running here"
STAGE=$(mktemp -d)
trap 'rm -rf "$STAGE"' EXIT
git_c archive "$SHA" | tar -x -C "$STAGE"
chmod -R a+rX "$STAGE"
docker compose run --rm --no-deps -T \
  -v "$STAGE:/candidate:ro" -e FIRSTRESPONDER_CONFIG=/candidate/firstresponder.yaml \
  "$SERVICE" python -m firstresponder workflows check --require-secrets

healthy() {
  local since=$1 deadline=$((SECONDS + WAIT_SECONDS))
  while (( SECONDS < deadline )); do
    if docker compose logs --since "$since" "$SERVICE" 2>&1 | grep -q "FirstResponder is running"; then
      if [[ -z "$HEALTH_URL" ]] || curl -fsS -o /dev/null --max-time 3 "$HEALTH_URL"; then
        # still running a few seconds later (not crash-looping)?
        sleep 5
        docker compose ps --status running --services | grep -qx "$SERVICE" && return 0
      fi
    fi
    sleep 3
  done
  return 1
}

apply() {
  git_c checkout --quiet --detach "$1"
  local since
  since=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  docker compose restart "$SERVICE" >/dev/null
  healthy "$since"
}

log "Deploying $SHA (was $PREVIOUS)"
if apply "$SHA"; then
  log "Deployed $SHA; FirstResponder is running"
  exit 0
fi

echo "FirstResponder did not report it was running with $SHA. Last log lines:" >&2
docker compose logs --tail 40 "$SERVICE" >&2 || true
log "Rolling back to $PREVIOUS"
if apply "$PREVIOUS"; then
  log "Rolled back to $PREVIOUS; FirstResponder is running"
else
  echo "Rollback to $PREVIOUS did not come back healthy either. Investigate now." >&2
fi
exit 1
