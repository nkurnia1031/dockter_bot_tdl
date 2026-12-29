# Domain & Operational Feature Rules

Reference for feature-specific invariants (target routing, profile layout, queues, Download Manager, Utility, and Telegram UI).

## Target & Worker Admission Model

Navbar Web displays actor/session context only; operational targets are selected per feature:
- **Export**: `TargetPicker` (profile + worker + `POST /api/v1/context/verify`).
- **Utility & Storage**: worker only + workspace/storage checker.
- **Download**: global catalog across profiles and workers; profile/worker/label/ID-username are optional filters. Each artifact stores its origin `(profile, worker)`; batch downloads split into separate jobs per origin (parallel across origins, serial on the same origin lane).
- Jobs permanently record their origin worker. Changing routes or filters applies only to new jobs (`worker_routes.json`); `state.json` on Gateway is the cross-VPS source of truth for sources, `last_id`, labels, and warmup. Keep `last_id` unified per source (never split by label).

Key endpoints:
- `POST /api/v1/context/verify` — verify target before submit.
- `GET /api/v1/workers` — returns `enabled` and selected route.
- `PATCH /api/v1/workers/{name}` (`{"enabled": false|true}`) — Gateway admission control only (returns `WORKER_DISABLED` HTTP 409 for new jobs/routes; does not stop containers or cancel running jobs; legacy records without `enabled` default to enabled).
- `PUT /api/v1/me/worker-route` — update profile route for new jobs.

## Profile Layout & TDL Lanes

All TDL worker processes run as root. Historical HOME `/data/user1` (Export/leave) and `/data/root` (Download) are not Linux user accounts; lane Bolt stores are isolated under `/database/tdl/<profile>/<export|download|upload>/.tdl`. Always run user TDL operations via the TDL binary/sessions (never Bot API), parse wrapped/ANSI `tdl` output defensively, and keep `/retry_failed` separate from `/clear_fail` (never auto-delete failed JSON files).

Default profile lives in `/data`; additional profiles live in `/data/profiles/<name>`:
```text
<profile>/root/.tdl/       Download lane session
<profile>/user1/.tdl/      Export/leave lane session
<profile>/identity.json    telegram_user_id/tdl_user_id
<profile>/state.json       source and last_id
<profile>/exports/         pending/processing/done/failed
```
`python3 run.py identity <profile>` reads the Export lane (`user1/.tdl`) without re-login and generates `identity.json`.

## Queue & Concurrency Rules

- **Download**: grouped by artifact origin `(profile, worker)`; distinct origins run in parallel, same origin serializes via `SerialPerKeyQueue`.
- **Export**: serial per `(profile, worker)` export lane.
- **Utility**: distinct folders run in parallel; same folder serializes. Media conversion jobs (`video_convert`, `media_pipeline`) with `cpu_mode="aggressive"` hold an exclusive per-worker lease (`worker:<worker>:utility:video_aggressive`, max 1 active/paused aggressive job per worker); `safe` mode jobs on distinct folders run in parallel.
- **Storage Upload**: serializes per destination lane (TDL or rclone). `Copy` acquires a shared lock on the selected Workspace tree (Telegram + rclone copies can overlap); `Move` acquires an exclusive lock on that tree.
- **Storage Move cleanup**: deletes each source file immediately after destination confirmation (TDL `message_id` or full rclone verification) only when the file remains under `/workspace` with unchanged identity metadata (`device/inode/size/mtime_ns`). Failed, ambiguous, or modified files are retained and reported in `cleanup_status`; parent folders are removed only when empty.
- Never open the same `.tdl` Bolt database from two concurrent processes.
- Async Telegram panels must check view tokens via `PanelManager.is_view_active(chat_id, token)` so stale panels cannot revive. Keep panel metadata out of worker job payloads; frontends poll public job APIs for worker events.

## Download Manager Rules

- Opening `web/src/lib/components/DownloadsPage.svelte` performs catalog `GET` only—no automatic reconcile or inventory polling on page open. `Reconcile` is strictly a manual operator action.
- Physical artifact checks happen at download job preflight in the worker (`pending`/`failed` JSON).
- Missing artifacts emit `artifact.missing`; Gateway calls `ExportArtifactCatalog.mark_missing()` (`status='deleted'`, `available=0`), retains history metadata without spawning a delete job, and hides Start/Retry actions. Keep missing records in history rather than hard-deleting them.
- Backend rejects `available=false`, non-pending status, unregistered origins, and disabled workers before dispatching any part of a batch.

## Utility Rules

- Host `/www/wwwroot/downloads` mounts to `/workspace`. Global folder list lives in `/data/utility_folders.json` (defaults: `/workspace/biasa`, `/workspace/pilihan`, `/workspace/downloads`).
- Utility paths must be sent as absolute paths inside `/workspace`. Switching worker cancels stale tree fetches and reloads the selected worker's filesystem.
- Utility adapters invoke scripts by absolute path with `cwd` set to the target folder, stream stdout/stderr to Docker logs, and treat non-zero exit codes as failure. Export runs HTML-to-JSON then media organizer; Compress preserves its hardcoded password and `-sdel`; Extract uses folder name as default password or bot-provided password.

## Telegram UI Rules

- Export focuses on one primary panel (source, label, Start ID/overwrite, profile-worker, job detail). Changing source resets detail view without cancelling backend jobs.
- Each export owns one transient keyboardless status message updated in place, rendered as a structured terminal report, and deleted ~3 seconds later; completion must not call `send_message` for extra notifications.
- `PanelManager` handles user-deleted panel/status messages without raising. `/start`, `/menu`, `/panel`, unknown commands, and literal `menu`/`panel` text recreate the panel when missing.
