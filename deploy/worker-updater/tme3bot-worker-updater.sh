#!/usr/bin/env bash
set -euo pipefail

# Host-side worker upgrade runner triggered by systemd.path when the worker
# container writes <PROFILE_ROOT>/.worker-upgrade-request.json.
# Strictly validates target_tag as a 12-char lowercase hex commit SHA.

CONFIG_FILE="${TME3BOT_UPDATER_CONFIG:-/etc/tme3bot-worker-updater.env}"
if [ ! -f "$CONFIG_FILE" ]; then
  echo "Missing $CONFIG_FILE" >&2
  exit 1
fi
# shellcheck source=/dev/null
source "$CONFIG_FILE"

REQ_FILE="${PROFILE_ROOT}/.worker-upgrade-request.json"
STATUS_FILE="${PROFILE_ROOT}/.worker-upgrade-status.json"
IMAGE_NAME="${WORKER_IMAGE_NAME:-ghcr.io/nkurnia1031/tme3bot-worker}"

write_status() {
  local status="$1"
  local tag="$2"
  local msg="$3"
  local now
  now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  local tmp="${STATUS_FILE}.tmp.$$"
  python3 -c '
import json, sys
with open(sys.argv[1], "w", encoding="utf-8") as f:
    json.dump({
        "status": sys.argv[2],
        "target_tag": sys.argv[3],
        "updated_at": sys.argv[4],
        "message": sys.argv[5][:300],
    }, f, sort_keys=True)
    f.write("\n")
' "$tmp" "$status" "$tag" "$now" "$msg"
  chmod 0644 "$tmp"
  mv -f "$tmp" "$STATUS_FILE"
}

if [ ! -f "$REQ_FILE" ]; then
  exit 0
fi

TARGET_TAG="$(python3 -c '
import json, re, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
tag = str(data.get("target_tag") or "").strip().lower()
if not re.fullmatch(r"[0-9a-f]{12}", tag):
    sys.exit(2)
print(tag)
' "$REQ_FILE" 2>/dev/null || true)"

if [ -z "$TARGET_TAG" ]; then
  write_status "failed" "" "Invalid target_tag in upgrade request"
  rm -f "$REQ_FILE"
  exit 1
fi

write_status "running" "$TARGET_TAG" "Pulling ${IMAGE_NAME}:${TARGET_TAG} and recreating worker stack"

cd "$COMPOSE_DIR"
for f in "${COMPOSE_ENV_FILE:-}" ".env"; do
  if [ -n "$f" ] && [ -f "$f" ]; then
    if grep -q '^IMAGE_TAG=' "$f"; then
      sed -i "s/^IMAGE_TAG=.*/IMAGE_TAG=${TARGET_TAG}/" "$f"
    else
      echo "IMAGE_TAG=${TARGET_TAG}" >> "$f"
    fi
    if grep -q '^WORKER_IMAGE_NAME=' "$f"; then
      sed -i "s|^WORKER_IMAGE_NAME=.*|WORKER_IMAGE_NAME=${IMAGE_NAME}|" "$f"
    else
      echo "WORKER_IMAGE_NAME=${IMAGE_NAME}" >> "$f"
    fi
  fi
done

ENV_ARGS=()
if [ -n "${COMPOSE_ENV_FILE:-}" ] && [ -f "${COMPOSE_ENV_FILE}" ]; then
  ENV_ARGS=(--env-file "${COMPOSE_ENV_FILE}")
fi
PROFILE_ARGS=()
if [ -n "${COMPOSE_PROFILE:-}" ]; then
  PROFILE_ARGS=(--profile "${COMPOSE_PROFILE}")
fi

cleanup_old_images() {
  local running_ids
  running_ids="$(docker ps -q | xargs -r docker inspect --format '{{.Image}}' 2>/dev/null | sort -u || true)"
  if [ -z "$running_ids" ]; then
    return 0
  fi
  local ref img_id pattern
  while read -r ref img_id; do
    [ -n "${ref:-}" ] || continue
    case "$ref" in
      *:\<none\>) continue ;;
    esac
    if ! grep -Fxq "$img_id" <<< "$running_ids"; then
      docker rmi "$ref" >/dev/null 2>&1 || true
    fi
  done < <(
    for pattern in "${IMAGE_NAME}" 'ghcr.io/nkurnia1031/tme3bot-*'; do
      docker images --no-trunc --format '{{.Repository}}:{{.Tag}} {{.ID}}' "$pattern" 2>/dev/null || true
    done | sort -u
  )
  docker image prune -f >/dev/null 2>&1 || true
}

if WORKER_IMAGE_NAME="${IMAGE_NAME}" IMAGE_TAG="${TARGET_TAG}" docker compose "${ENV_ARGS[@]}" "${PROFILE_ARGS[@]}" -p "${COMPOSE_PROJECT}" -f "${COMPOSE_FILE}" pull \
  && WORKER_IMAGE_NAME="${IMAGE_NAME}" IMAGE_TAG="${TARGET_TAG}" docker compose "${ENV_ARGS[@]}" "${PROFILE_ARGS[@]}" -p "${COMPOSE_PROJECT}" -f "${COMPOSE_FILE}" up -d; then
  rm -f "$REQ_FILE"
  write_status "succeeded" "$TARGET_TAG" "Worker upgraded to ${TARGET_TAG}"
  cleanup_old_images || true
else
  rm -f "$REQ_FILE"
  write_status "failed" "$TARGET_TAG" "docker compose pull/up failed for ${TARGET_TAG}"
  exit 1
fi
