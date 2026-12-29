# Codebase Map & Cross-File Contracts

Reference for high-level architecture and multi-file chains that must stay synchronized.

## Entrypoints & Storage Layout

- `tme3bot/app.py` — composition entrypoint for `APP_ROLE=backend` (FastAPI + persistence), `APP_ROLE=telegram` (Telegram UI via `BackendApiClient`, no `/data` mount), and `APP_ROLE=worker` (`.tdl` sessions, export/download/utility, no `BOT_TOKEN`).
- `tme3bot/api/backend.py` — FastAPI public/internal control plane and `job_dict()` serializer.
- `tme3bot/application/control_plane.py` — command/query orchestration and job lifecycle.
- `tme3bot/worker/executor.py` — executes export/download/leave, utility, storage, and backup jobs; emits idempotent JSON events (`job_id + sequence`), never imports Telegram UI.
- `tme3bot/frontend/telegram/app.py` — Telegram presenter; reads/writes domain state exclusively via `BackendApiClient`.
- `tme3bot/profiles.py`, `tme3bot/service.py`, `tme3bot/tdl.py`, `tme3bot/state.py`, `tme3bot/utility.py` — profile authorization (`identity.json`), export/download orchestration, ANSI/PTY subprocess wrapper, `state.json` store, and `/workspace` utility adapter.
- `tme3bot/database_paths.py` (`DatabasePaths`) — canonical path builder under `/database`. Persistent databases use host `DATABASE_ROOT` on the OS filesystem (separate from data/Workspace when disks differ); `run.py` validates filesystem, symlinks, nested mounts, root permissions, and Redis ownership before Compose starts. Gateway uses `/database/gateway/storage.db` + Redis `/database/redis`; worker-local uses `/database/worker-local`; remote workers use `/database`; worker SQLite, per-lane TDL/Bolt stores (`/database/tdl/<profile>/<export|download|upload>/.tdl`), and Quick Mode TDL staging clones must all stay under `/database`. `/data` holds profile metadata and `/data/tts` audio artifacts; `/workspace` holds user files and staging; future persistent TTS DB/cache belongs under `/database/tts`.
- Compose stacks: `docker-compose.gateway.yml` (backend, backend-queue, Redis, Telegram, optional local worker) and `docker-compose.worker.yml` (standalone worker + transfer/helper services).

## Cross-File Contracts

### 1. Aria2 Links Control Chain (keep allowlist synchronized in all 5 files)
Adding or changing an Aria2 Links task action requires updating:
1. `tme3bot/api/routes/workers.py` — `POST /api/v1/workers/{name}/aria2/links/tasks/{gid}/{action}` allowlist & `GET /api/v1/aria2/links/tasks` fan-out aggregator (`context.worker_registry.list()` returns a `dict[str, dict]`, iterate via `.items()`).
2. `tme3bot/infrastructure/http_client.py` — `aria2_link_task_control` action allowlist.
3. `tme3bot/api/worker.py` — worker HTTP route action allowlist.
4. `tme3bot/worker/aria2_runtime.py` — `bunkr_link_task_control` dispatcher.
5. `tme3bot/worker/aria2_bunkr.py` — `Aria2BunkrLinks` methods (`pause`, `resume`, `set_route`, `cancel`, `remove`, `retry`) & `BunkrTaskStore`.

### 2. Gateway Job & Getlink Retry Contracts
- `tme3bot/api/backend.py` (`job_dict.retryable`) must stay aligned with all Gateway job retry routes:
  - Generic/export/storage upload: `POST /api/v1/jobs/{id}/retry` (`tme3bot/api/routes/jobs.py`)
  - Storage transfer: `POST /api/v1/storage/transfer/jobs/{id}/retry` (`tme3bot/api/routes/storage.py`)
  - Chat send (requires `Idempotency-Key`): `POST /api/v1/chat-send/jobs/{id}/retry` (`tme3bot/api/routes/chat_send.py`)
  - Safelink resolve (requires `Idempotency-Key`): `POST /api/v1/safelink/jobs/{id}/retry` (`tme3bot/api/routes/safelink.py`)
  - TTS: `POST /api/v1/tts/jobs/{id}/retry` (`tme3bot/api/routes/tts.py`)
  - PikPak / TeraBox / Yandex share download: `POST /api/v1/pikpak/jobs/{id}/retry` (`tme3bot/api/routes/pikpak.py`)
- Separate Getlink retry route (does **not** flow through `job_dict()`): `POST /api/v1/decrypt/getlink/jobs/{id}/retry` (`tme3bot/api/routes/decrypt_history.py`).
- Frontend shared action dispatcher: `web/src/lib/job-actions.ts` (consumed by `web/src/lib/activity-manager.svelte.ts`, `web/src/lib/components/ActivityManager.svelte`, `web/src/lib/components/ActivityInspectorDrawer.svelte`, `web/src/lib/components/ActivityDetailModal.svelte`, `web/src/lib/components/JobTable.svelte`, and `web/src/routes/decrypt/+page.svelte`).

### 3. Quick Download & Getlink Resolver Registry
Keep supported resolver/download hosts aligned across:
- Frontend provider detection & Getlink Download button: `web/src/lib/quick-download.svelte.ts` and `web/src/lib/job-actions.ts` (`getlinkQuickDownloadTarget`, consumed by `web/src/lib/activity-manager.svelte.ts` and `web/src/routes/decrypt/+page.svelte`).
- Worker embed/share resolvers: `tme3bot/worker/aria2_bunkr.py`, `tme3bot/worker/vidoy_embed.py` (`tribunvideo.com`/`twgd.online`), `tme3bot/worker/slicedrive_embed.py` (`slicedrive.my.id`), `tme3bot/worker/ucdrive_embed.py` (`uc-share.com`/`drive.ucweb.com`/`drive.uc.cn`/`fast.uc.cn`), plus TeraBox/Yandex/PikPak services.

### 4. Activity & Log Snapshot Shapes
- `GET /api/v1/jobs/{id}/log-snapshot` returns `{ log: { lines: string[] } }` (handle `snap.log?.lines`, `snap.log?.text`, `snap.lines`, and string `snap.log`).
- Activity Manager hybrid store: `web/src/lib/activity-manager.svelte.ts` merges `SharedJobMonitorStore` (weak ETag `304`), `/api/v1/aria2/links/tasks`, and `/api/v1/decrypt/getlink/jobs` (see ADR 0012).
- `web/src/lib/components/JobTable.svelte` remains shared across non-Activity feature pages; `web/src/routes/activity/+page.svelte` renders `web/src/lib/components/ActivityManager.svelte`.
