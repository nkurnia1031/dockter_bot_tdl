# Deployment & Operations Runbook

Reference for building images, deploying Gateway/workers/static Web, and host maintenance. Check [handoff-notes.md](handoff-notes.md) for historical node inventory and mTLS setup.

## Build & Publish Rules

Build and publish only from a machine with Docker and the base image (or GitHub Actions)—never run `docker compose build` on a 1 GB Oracle VPS.

```bash
python3 run.py check
python3 run.py publish gateway
# If base image is missing on a large builder:
python3 run.py build-base
# Local container lifecycle helpers:
python3 run.py up | update | logs | shell | cleanup
```

After pushing to `main`, GitHub Actions validates code, publishes Gateway/Worker images (`Build and publish Docker images`), and publishes the static Web rolling release (`Publish static web`), then queues approval-gated `Deploy Web` and `Deploy Docker` workflows.

Before any manual deploy, verify Compose labels (`project.working_dir`, `project`, service), confirm `IMAGE_TAG` in Gateway `.env` matches the target commit (without printing env values), and reuse the existing root, env files, host keys, and Compose project—never create a second clone or a second Compose project. When migrating a database host, wait for terminal jobs, stop writers, take a consistent snapshot, and retain a rollback copy.

## Gateway Full & Static Web (`aapanel.naufix.space`)

Root `/www/wwwroot/dockter_bot_tdl`, Compose project `tme3bot-gateway`, host `instance-20260718-2151` (includes `worker-local`, canonical name `bot.utama.naufix.space`; keep `BACKUP_NODE_NAME=bot.utama.naufix.space` in worker root-only env). Check Compose labels and active job count before deploying. Use local SSH config without forcing another identity file:

```bash
ssh aapanel.naufix.space 'test "$(hostname -s)" = instance-20260718-2151 && cd /www/wwwroot/dockter_bot_tdl && git pull --ff-only origin main'
ssh aapanel.naufix.space 'test "$(hostname -s)" = instance-20260718-2151 && cd /www/wwwroot/dockter_bot_tdl && COMPOSE_PROJECT_NAME=tme3bot-gateway GATEWAY_MODE=full GATEWAY_LITE_LOCAL_STACK=on python3 run.py deploy gateway --pull'
ssh aapanel.naufix.space 'test "$(hostname -s)" = instance-20260718-2151 && cd /www/wwwroot/dockter_bot_tdl && python3 run.py deploy web'
```

- Static Web deploy downloads `web-latest`, verifies checksum, and extracts to `/www/wwwroot/ui.utama.naufix.space` without running `pnpm`, Docker web, or reloading Nginx. For private repos, `WEB_RELEASE_TOKEN` (`Contents: Read` PAT) lives only in Gateway `.env` (never `.env.backend` or Git).
- Rollback UI: `python3 run.py deploy web --rollback`.

## Remote Workers

Inspect routes and registry and deploy only the target project when idle (no active jobs). Deploying a worker image alone does **not** install the host restart supervisor: after deploying worker images and confirming Gateway is ready, install the restart supervisor on supported active worker hosts and verify systemd status and heartbeat.

- **`remote-1` (`bot.worker1.naufix.space`)**, root `/www/wwwroot/downloads/bot`, project `bot`:
  ```bash
  ssh -i ~/.ssh/id_ed25519_dockter_gateway -o UserKnownHostsFile=~/.ssh/known_hosts_remote1_confirmed -o StrictHostKeyChecking=yes root@bot.worker1.naufix.space 'cd /www/wwwroot/downloads/bot && git pull --ff-only origin main && python3 run.py deploy worker --pull'
  ```
- **`worker3-api` (`bot.worker3.naufix.space` via tunnel `worker3-api.naufix.space`)**, root `/www/wwwroot/dockter_bot_tdl`, project `tme3bot-worker-utama`, SSH alias `worker3` (non-standard port in SSH config):
  ```bash
  ssh worker3 'cd /www/wwwroot/dockter_bot_tdl && git pull --ff-only origin main && python3 run.py deploy worker --pull'
  ```
