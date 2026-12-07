#!/usr/bin/env bash
set -euo pipefail

# Idempotent installer for tme3bot host-side worker updater (systemd.path + service).
# Auto-detects the running tme3bot-worker container's compose metadata and /data mount.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CID="$(docker ps --format '{{.ID}} {{.Names}} {{.Image}}' | awk '/tme3bot-worker/ && ($2 ~ /worker-local/ || $2 ~ /worker-1$/) {print $1; exit}')"
if [ -z "$CID" ]; then
  CID="$(docker ps --format '{{.ID}} {{.Image}}' | awk '/tme3bot-worker/{print $1; exit}')"
fi
if [ -z "$CID" ]; then
  echo "No running tme3bot-worker container found." >&2
  exit 1
fi

COMPOSE_DIR="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' "$CID")"
COMPOSE_PROJECT="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' "$CID")"
COMPOSE_FILES="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.config_files"}}' "$CID")"
COMPOSE_FILE="$(echo "$COMPOSE_FILES" | cut -d',' -f1)"
COMPOSE_ENV_FILE="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.environment_file"}}' "$CID")"
PROFILE_ROOT="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' "$CID")"
COMPOSE_PROFILE=""
if [ "$COMPOSE_PROJECT" = "tme3bot-gateway" ]; then
  COMPOSE_PROFILE="full"
fi

if [ -z "$PROFILE_ROOT" ] || [ -z "$COMPOSE_DIR" ] || [ -z "$COMPOSE_FILE" ]; then
  echo "Failed to inspect worker container metadata." >&2
  exit 1
fi

install -m 0755 "${SCRIPT_DIR}/tme3bot-worker-updater.sh" /usr/local/bin/tme3bot-worker-updater.sh

cat > /etc/tme3bot-worker-updater.env <<EOF
PROFILE_ROOT=${PROFILE_ROOT}
COMPOSE_DIR=${COMPOSE_DIR}
COMPOSE_PROJECT=${COMPOSE_PROJECT}
COMPOSE_FILE=${COMPOSE_FILE}
COMPOSE_ENV_FILE=${COMPOSE_ENV_FILE}
COMPOSE_PROFILE=${COMPOSE_PROFILE}
WORKER_IMAGE_NAME=ghcr.io/nkurnia1031/tme3bot-worker
EOF
chmod 0600 /etc/tme3bot-worker-updater.env

cat > /etc/systemd/system/tme3bot-worker-updater.service <<'EOF'
[Unit]
Description=TME3Bot Worker Host Image Updater
After=docker.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/tme3bot-worker-updater.sh
EOF

cat > /etc/systemd/system/tme3bot-worker-updater.path <<EOF
[Unit]
Description=Watch TME3Bot Worker Upgrade Request File

[Path]
PathExists=${PROFILE_ROOT}/.worker-upgrade-request.json
PathChanged=${PROFILE_ROOT}/.worker-upgrade-request.json
Unit=tme3bot-worker-updater.service

[Install]
WantedBy=multi-user.target
EOF

touch "${PROFILE_ROOT}/.worker-updater-installed"
chmod 0644 "${PROFILE_ROOT}/.worker-updater-installed"

systemctl daemon-reload
systemctl enable --now tme3bot-worker-updater.path
echo "Installed tme3bot-worker-updater.path watching ${PROFILE_ROOT}/.worker-upgrade-request.json"
