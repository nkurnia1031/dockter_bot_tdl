# Research: Redesign Halaman `/activity` Menjadi Unified IDM-Style Download & Activity Manager

> **Tujuan dokumen**: Riset berbasis *primary sources* (route backend, control plane, worker runtime, komponen Svelte, stylesheet, ADR, dan `GLOSSARY.md`) sebagai landasan desain untuk merombak `/activity` pada `dockter_bot_tdl` menjadi **Download & Activity Manager bergaya IDM dalam 1 viewport** dengan modal/inspector, tab kategori & filter, serta aksi penuh (*retry, report, detail, log, pause/resume, cancel/terminate, archive/purge*) untuk semua jenis job/task tanpa meninggalkan `/activity`.
>
> **Konvensi istilah**: Mengikuti `GLOSSARY.md` (mis. *Monitor Aktivitas*, *Detail kegagalan job*, *Kompaksi hasil job*, *Unduhan Aria2*, *Unduhan PikPak*, *Batch unduhan PikPak*, *Job Getlink*, *Gateway Normal* vs *Gateway Lite*).

---

## 1. Inventaris Lengkap Sistem Job, Task, dan Operation di Backend

Backend TME3Bot saat ini mengoperasikan **empat subsistem eksekusi asinkron yang terpisah** (plus satu jurnal audit HTTP yang bukan daftar job):

```mermaid
flowchart LR
    UI["/activity Web UI"]
    subgraph GW["Gateway (FastAPI + SQLite)"]
        J["1. Gateway Jobs\n(20 kinds, storage.db)"]
        GL["3. Getlink Runner\n(getlink_jobs SQLite, terenkripsi)"]
        OP["4. Operations & Admin\n(operations, profile_distribution,\nprofile_scan, worker_restart)"]
        AJ["Audit Journal\n(/api/v1/activity, 90d HTTP log)"]
    end
    subgraph WK["Workers (1..N nodes)"]
        EX["Job Executor\n(durable commands)"]
        A2L["2a. Aria2 Links\n(direct, bunkr, vidoy/tribunvideo, slicedrive)\naria2-link-tasks.sqlite3"]
        A2P["2b. Aria2 PikPak/TeraBox/Yandex\naria2_pikpak_tasks + batches SQLite"]
    end
    J <-->|durable cmd + events| EX
    J <-->|pikpak_download sync| A2P
    GL -.->|terabox_download / yandex_download enrichment| J
    OP -->|job.submit wrapper| J
    UI --- J
    UI --- A2L
    UI --- GL
```

---

### 1.1 Gateway Jobs (`jobs` table — Control Plane)

#### Siklus Hidup & Model Data
- **Model `Job` & `JobEvent`**: `tme3bot/domain/models.py:98-137`.
  - Field inti `Job`: `id`, `kind`, `profile`, `actor_user_id`, `worker`, `status`, `payload`, `progress`, `result`, `error`, `archived_at`, `created_at`, `updated_at`, `settings_version`, `progress_sequence`.
- **Status `JobStatus`** (`tme3bot/domain/models.py:29-45`):
  - **Aktif (non-terminal)**: `queued`, `dispatched`, `running`, `paused`.
  - **Terminal**: `succeeded`, `failed`, `cancelled`.
  - Transisi sah dikunci di `ALLOWED_JOB_TRANSITIONS` (`tme3bot/domain/models.py:47-80`); status terminal tidak punya transisi keluar kecuali retry yang me-reuse `job_id` (khusus `export` dan `tts`) atau membuat job baru.
- **Serialisasi API (`job_dict`)**: `tme3bot/api/backend.py:231-312`.
  - Mengembalikan: `id`, `kind`, `profile`, `actor_user_id`, `worker`, `settings_version`, `status`, `payload` (redacted), `progress`, `result` (optional compact saat `view=summary`), `error`, `archived_at`, `queue_position`, `retryable`, `storage_needs_reconciliation`, `retry_of`, `retry_phase`, `export_start_id`, `export_end_id`, `started_at`, `finished_at`, `created_at`, `updated_at`.
  - **Temuan penting (`job_dict.retryable` tidak lengkap)**: `tme3bot/api/backend.py:300` menghitung:
    ```python
    "retryable": (job.kind == "export" and job.status.terminal) or storage_retryable or chat_send_retryable
    ```
    Flag ini **belum mencakup** `tts`, `storage_transfer`, `pikpak_download` (TeraBox/Yandex failed prepare), maupun `safelink_resolve`.
- **Kompaksi & Retensi Riwayat**:
  - `tme3bot/infrastructure/job_compaction.py:10-15` & `tme3bot/infrastructure/job_store.py:2387-2430`:
    - `TERMINAL_SUCCEEDED_HISTORY_LIMIT = 1000` (catatan: sudah dinaikkan dari 20 yang terdokumentasi di `docs/adr/0008-asymmetric-job-compaction-and-split-retention.md:3` dan `GLOSSARY.md:42`).
    - `TERMINAL_ERROR_HISTORY_LIMIT = 20`, `TERMINAL_CANCELLED_HISTORY_LIMIT = 10`.
    - `FAILED_JOB_LOG_MAX_LINES = 300`, `FAILED_JOB_LOG_MAX_CHARS = 131_072` (128 KiB).
    - Job `succeeded` **tidak menyimpan log** (`tme3bot/api/routes/jobs.py:703-712` langsung mengembalikan `lines: []`, `source: "empty"`), hanya ringkasan hitungan dan output fungsional wajib (`flatten` preview, `backup_verify` report, `safelink_resolve` URL, `storage_download` `public_url`).
    - Retensi melindungi job `storage_upload` yang masih perlu rekonsiliasi, `storage_reconcile` yang direferensikan, serta `tts` dengan pengiriman part belum selesai (`job_store.py:2422-2430`, `docs/adr/0008-asymmetric-job-compaction-and-split-retention.md:14`).

#### Daftar Lengkap 20 `kind` Gateway Jobs

| # | `kind` | Sumber Submit (Endpoint & File) | Sub-tipe / Payload Penting | Bentuk `progress` / `result` Utama | Pause/Resume | Retry Endpoint | Aksi Khusus Lain |
|---|---|---|---|---|---|---|---|
| 1 | `export` (regular) | `POST /api/v1/exports` (`sources.py:62,127`) | `quick_mode: false`, `chat_ref`, `url`, `start_id`, `label` | `export_start_id`, `export_end_id`, `expected_media_bytes`, `result.output` | ❌ (`control_plane.py:7003`) | ✅ `POST /api/v1/jobs/{id}/retry` (`jobs.py:829`, reuse `job_id`) | — |
| 2 | `export` (`quick_mode=true`) | `POST /api/v1/exports` (`sources.py:62`), `POST /api/v1/quick-mode/recover` (`jobs.py:507,610`) | `quick_mode: true`, `quick_rclone_path`, `quick_retry.stage_job_id` | Multi-fase: `exporting → downloading → thumbnailing → compressing → uploading → cleanup`, `staging_path` | ✅ `POST /api/v1/jobs/{id}/pause` & `resume` (`jobs.py:773-779`, `control_plane.py:7003`) | ✅ `POST /api/v1/jobs/{id}/retry` (`jobs.py:829`) + fase-spesifik via `POST /api/v1/quick-mode/recover` (`jobs.py:507`) | Staging scan/delete (`jobs.py:301,386`) |
| 3 | `download` | `POST /api/v1/downloads` (`downloads.py:33,88`), `POST /api/v1/downloads/batch` (`downloads.py:104,128`) | `artifact_keys[]`, `retry_failed`, `priority`, `expected_media_bytes` | `progress.active_items[]` (per file, status `downloading/stalled/retrying/skipped/done`), `batch`, `transfer` (`speed_bps`, `eta_seconds`) | ❌ | ❌ (retry via submit artifact baru di `/downloads`) | ✅ Single-JSON ZIP link: `GET/POST /api/v1/jobs/{id}/download-link` & `DELETE .../download-link/{link_id}` (`jobs.py:989-1036`) |
| 4 | `pikpak_download` | `POST /api/v1/pikpak/accounts/{id}/downloads` (`pikpak.py:484`), `.../shares/import` (`pikpak.py:395`), `.../shares/terabox/downloads` (`pikpak.py:417`), `.../shares/yandex/downloads` (`pikpak.py:438`) | `provider` (`pikpak` / `terabox` / `yandex`), `batch_id`, `directory`, `account_label`, `share_id`, `selections[]` | `progress.pikpak` (`total_files`, `total_folders`, `done_tasks`, `completed_bytes`, `total_bytes`, `download_speed`, `percent`, `preparing`, `cleanup_*`), `transfer` | ✅ `POST /api/v1/jobs/{id}/pause` & `resume` (bridged ke `control_pikpak_job` → worker `aria2_pikpak_batch_control`, `jobs.py:749-779`, `pikpak_jobs.py:1772-1832`) | ✅ **Provider-spesifik**: `POST /api/v1/pikpak/jobs/{id}/retry` (`pikpak.py:458`, khusus `FAILED` TeraBox/Yandex dengan `selections` tersimpan, `pikpak_jobs.py:1228-1308`) | ✅ Per-file tree & control: `GET /api/v1/pikpak/workers/{w}/tasks?batch_id=...` & `POST .../tasks/{task_key}/{pause\|resume\|cancel}` (`pikpak.py:528,586`) |
| 5 | `storage_upload` | `POST /api/v1/storage/uploads` (`storage.py:688,733`) | `provider` (`telegram`/`rclone`), `transfer_mode` (`copy`/`move`), `destination_folder_path` / `rclone_destination` | `progress.active_items[]` (per profil), `result.items[]` (indeks posisional: `succeeded`, `failed`, `needs_reconciliation`, `cleanup_status`, `retryable`) | ❌ | ✅ `POST /api/v1/jobs/{id}/retry` (batch aman) & `?item_index=N` (per file terverifikasi hilang, `jobs.py:829-837`, `control_plane.py:6207-6221`) | ✅ `POST /api/v1/jobs/{id}/reconcile` & `?item_index=N` (`jobs.py:839-847`) |
| 6 | `storage_download` | `POST /api/v1/storage/downloads` (`storage.py:739,771`) | `provider`, `selection_count`, `publish_public_links` | `result.items[]` dengan `download_status`, `link_status`, `public_url`, `error` | ❌ | ❌ | Public download links di `result.items[].public_url` (`job-detail.ts:742-757`) |
| 7 | `storage_reconcile` | `POST /api/v1/jobs/{id}/reconcile` (`jobs.py:839`, `control_plane.py:6788,6989`) | `source_job_id`, `item_index?`, `provider` | `result.items[]` (`match_count`, `status`, `retryable`) | ❌ | ❌ (dipicu ulang dari job `storage_upload` sumber) | Memperbarui item pada job `storage_upload` sumber |
| 8 | `storage_sync` | `POST /api/v1/storage/sync` (`storage.py:847,856`) | `channel_id` | Ringkasan sinkronisasi katalog Telegram | ❌ | ❌ | — |
| 9 | `storage_rclone_manage` | `POST /api/v1/storage/rclone/jobs` (`storage.py:465,525`) | `action` (`copy`/`move`/`trash`/`restore`/`purge`), `sources[]`, `destination_path`, `rclone_destination` | `result.succeeded`, `result.failed`, `result.skipped`, `result.items[]` | ❌ | ❌ | — |
| 10 | `storage_transfer` | `POST /api/v1/storage/transfer/jobs` (`storage.py:1049,1074`) | `mode` (`copy`/`move`/`sync`), `source`, `destinations[]`, `worker` | `progress.active_items[]` (per leg tujuan), `progress.recent_errors[]`, `result.destinations[]`, `result.legs[]`, `result.source_cleanup[]`, `result.sync_pruned[]`, `result.retryable` | ❌ | ✅ **Provider-spesifik**: `POST /api/v1/storage/transfer/jobs/{id}/retry` (`storage.py:1084-1119`, hanya ulang leg/cleanup belum selesai) | — |
| 11 | `tts` | `POST /api/v1/tts/jobs` (`tts.py:49,64`) | `title`, `character_count`, `sender_profile` | Fase `synthesizing → merging → telegram_delivery`, `parts_completed` | ✅ `POST /api/v1/jobs/{id}/pause` & `resume` (`control_plane.py:7003`) | ✅ **Provider-spesifik**: `POST /api/v1/tts/jobs/{id}/retry` (`tts.py:75`, `control_plane.py:6327-6356`, reuse `job_id`, auto-reconcile delivery parts) | — |
| 12 | `chat_send` | `POST /api/v1/chat-send/jobs` (`chat_send.py:12`, via `operations`) | `chat_ref`, `folders[]`, `profiles[]`, `transfer_mode`, `move_confirmed` | `progress.item` (`profile`, `path`), `counters.ambiguous`, `result.items[]` (`failed`/`ambiguous`, `retryable`) | ❌ | ✅ **Provider-spesifik**: `POST /api/v1/chat-send/jobs/{id}/retry` (`chat_send.py:50-101`, **WAJIB header `Idempotency-Key`**) | — |
| 13 | `utility` | `POST /api/v1/utility/jobs` (`utility.py:68,71`) | `utility`: `pindah`, `compress`, `extract`, `export`, `flatten` (`preview`/`apply`), `video_convert`, `image_compress`, `media_pipeline`; `folders[]`, `video_options.cpu_mode` (`safe`/`aggressive`) | `progress.counters.media` (video/image/skipped), `result.summary`, `result.details` (preview flatten, archive results, media details) | ❌ | ❌ | — |
| 14 | `safelink_resolve` | `POST /api/v1/safelink/jobs` (`safelink.py:32`, via `operations`, feature flag `safelink_resolver_enabled`) | `{"submitted": true}` (URL disembunyikan di `redacted_payload`, `control_plane.py:7073`) | `result.destination_url`, `result.host`, `result.status` | ❌ | ✅ **Provider-spesifik**: `POST /api/v1/safelink/jobs/{id}/retry` (`safelink.py:86-106`, **WAJIB `Idempotency-Key`**) | ✅ Cancel lewat `POST /api/v1/safelink/jobs/{id}/cancel` (`safelink.py:65-84`, via `operations`, **WAJIB `Idempotency-Key`**) atau `/jobs/{id}/cancel` |
| 15 | `leave` | `POST /api/v1/sources/leave` (`sources.py:156,162`) | `chat_refs[]` | `result.succeeded_count`, `result.failed_count`, `result.failed` | ❌ | ❌ | — |
| 16 | `artifact_inventory` | `POST /api/v1/downloads/artifacts/reconcile` (`downloads.py:184,209`) | `inventory_id` | Reconcile file JSON export di worker | ❌ | ❌ | — |
| 17 | `artifact_delete` | `POST /api/v1/downloads/artifacts/{id}/delete-file` & `.../actions/delete` (`downloads.py:218-255`) | `artifact_keys[]` | `deleted_count`, `missing_count`, `failed_count` | ❌ | ❌ | — |
| 18 | `download_clear_failed` | `POST /api/v1/downloads/clear-failed` (`downloads.py:301-330`) | `{}` | Pembersihan marker gagal download | ❌ | ❌ | — |
| 19 | `backup_node` | `POST /api/v1/backups` (`backups.py:294`, nonaktif di Lite, `control_plane.py:1166`) | Node backup snapshot | `staging → uploading_parts` | ❌ | ❌ | Disembunyikan di UI Lite (`JobTable.svelte:155`) |
| 20 | `backup_verify` | `POST /api/v1/backups/verify` (`backups.py:102-137`, via `operations`) | `run_id`, `node_name`, `part_discovery` | `result.report` (`integrity`, `decryption`, `part_count`) | ❌ | ❌ (via `POST /api/v1/operations/{op_id}/retry` jika diperlukan) | Unduh JSON verifikasi di UI (`JobTable.svelte:728-738`) |
| 21* | `tdl_access_verify` | `POST /api/v1/tdl-access/verification` (`tdl_access.py:20-51`, via `operations`) | `purpose` (`tts`/`storage`) | `result.profiles[]` (`ready`, `reason_code`) | ❌ | ❌ | — |

*(Total **20 `kind` unik** di database — `export` dipecah menjadi 2 baris di atas karena `quick_mode=true` memiliki perilaku pause/resume & staging yang berbeda.)*

#### Endpoint Umum Gateway Jobs (`tme3bot/api/routes/jobs.py`)
- **List + Filter + Pagination + ETag**: `GET /api/v1/jobs` (`jobs.py:45-164`).
  - Query params: `kind` (bisa comma-separated), `ids` (max 50), `status` (bisa comma-separated), `worker`, `profile`, `quick_mode` (`bool`), `scope` (`current|global`), `view` (`full|summary`), `archived` (`bool|None`, default `false`), `limit` (`1..200`, default `50`), `offset` (`>=0`).
  - Weak ETag berbasis watermark DB (`jobs.py:112-124`) → mengembalikan `304 Not Modified` bila tidak berubah.
  - Efek samping otomatis: bila ada `pikpak_download` aktif di hasil list, langsung memanggil `sync_active_pikpak_jobs(...)` (`jobs.py:131-156`) untuk menyegarkan progres dari worker.
- **Metrics & Worker Status**: `GET /api/v1/jobs/metrics` (`jobs.py:174-294`) dengan weak ETag (bucket 3 detik saat aktif).
- **Manual Active Progress Refresh (khusus Lite)**: `POST /api/v1/jobs/refresh-active` (`jobs.py:166-172`, `control_plane.py:691-800`).
- **Detail / Events / Log**:
  - `GET /api/v1/jobs/{job_id}` (`jobs.py:296-299`).
  - `GET /api/v1/jobs/{job_id}/events?after_sequence=0` (`jobs.py:684-698`).
  - `GET /api/v1/jobs/{job_id}/log-snapshot` (`jobs.py:700-747`): baca live dari worker → fallback ke event `log.snapshot` di riwayat → kosong untuk `succeeded`.
- **Lifecycle Controls**:
  - `POST /api/v1/jobs/{job_id}/cancel` (`jobs.py:769-771`), `pause` (`jobs.py:773-775`), `resume` (`jobs.py:777-779`) — otomatis mengarahkan `pikpak_download` ke `control_pikpak_job`.
  - `POST /api/v1/jobs/terminate-active` (`jobs.py:781-827`) dengan filter `scope`, `profile`, `kind`, `quick_mode`.
  - `POST /api/v1/jobs/{job_id}/retry?item_index=...` (`jobs.py:829-837`) — **hanya mendukung `export` dan `storage_upload`** (`control_plane.py:6207-6233`).
  - `POST /api/v1/jobs/{job_id}/reconcile?item_index=...` (`jobs.py:839-847`) — khusus `storage_upload`.
- **Archive / Restore / Purge (SUDAH ADA di backend, BELUM pernah dipanggil di frontend!)**:
  - `POST /api/v1/jobs/{job_id}/archive` (`jobs.py:849-852`).
  - `POST /api/v1/jobs/{job_id}/restore` (`jobs.py:854-857`).
  - `DELETE /api/v1/jobs/{job_id}` (`jobs.py:859-862`).

---

### 1.2 Aria2 Links / Unduh Cepat & Aria2 PikPak/TeraBox/Yandex Batches

#### A. Aria2 Links / Unduh Cepat (`tme3bot/worker/aria2_bunkr.py`, `tme3bot/api/routes/workers.py`)
- **Sumber yang didukung**:
  - `bunkr` (`bunkr.*` / `bunkrr.*` file & album, dengan auto-refresh signed URL 401/403 via `tick()`, `aria2_bunkr.py:37,152-177,1192-1363`).
  - `vidoy` / `tribunvideo.com` / `twgd.online` (`tme3bot/worker/vidoy_embed.py:1,16`) → di-preview sebagai `resolved_direct`, disimpan di SQLite dengan `kind="direct"` (`aria2_bunkr.py:665-681,766-843`).
  - `slicedrive.my.id` (`tme3bot/worker/slicedrive_embed.py:1,18`) → sama, di-preview sebagai `resolved_direct` dan disimpan dengan `kind="direct"` (`aria2_bunkr.py:642-646,766-843`).
  - `direct` (HTTP/HTTPS/FTP/SFTP langsung, `aria2_bunkr.py:1011-1022`).
- **Penyimpanan**: SQLite privat per worker `aria2-link-tasks.sqlite3` (`BunkrTaskStore`, `aria2_bunkr.py:406-570`), limit baca 200 task terbaru (`aria2_bunkr.py:546`).
- **Endpoint Gateway (per worker — tidak ada aggregator Gateway)**:
  - `POST /api/v1/workers/{name}/aria2/links/preview` (`workers.py:3215-3225`)
  - `POST /api/v1/workers/{name}/aria2/links/enqueue` (`workers.py:3227-3232`)
  - `GET /api/v1/workers/{name}/aria2/links/tasks` (`workers.py:3234-3237`) → mengembalikan `gid`, `kind`, `file_name`, `status`, `completed_bytes`, `total_bytes`, `speed_bytes_per_second`, `error_code`, `path`, `reason_code`, `refresh_attempts`, `retry_after_seconds`, `route` (`non`/`tor`), `route_change_allowed`, `updated_at` (`aria2_bunkr.py:1116-1139`).
  - `POST /api/v1/workers/{name}/aria2/links/tasks/{gid}/{action}` (`workers.py:3239-3249`) → `action` **hanya** `{"pause", "resume", "route"}` (`workers.py:3244`, `aria2_runtime.py:587-595`).
  - Raw JSON-RPC proxy juga tersedia di `POST /api/v1/aria2-rpc-{name}` (`workers.py:3121-3139`) dan `POST /api/v1/aria2-cookie-rpc-{name}` (`workers.py:3141-3184`), namun bukan bagian dari managed Links API.
- **Status Aria2 Links**: `resolving`, `queued`, `waiting`, `active`, `paused`, `held` (mis. Tor tidak siap atau metadata mismatch), `refreshing` (Bunkr URL expired sedang diperbarui), `complete`, `error`, `removed`, `failed` (`aria2_bunkr.py:480,912,918,1076,1110-1115`).
- **Gap Backend Nyata pada Aria2 Links**:
  1. **Tidak ada `cancel` / `remove` endpoint** pada `/workers/{name}/aria2/links/tasks/{gid}/{action}` — hanya `pause`, `resume`, `route` (`workers.py:3244`, `aria2_runtime.py:587-595`). Operator saat ini terpaksa membuka AriaNg (`/aria2/`) untuk menghapus task.
  2. **Tidak ada `retry` endpoint** — Bunkr auto-refresh hanya terjadi di background `tick()` untuk HTTP 401/403 / errorCode 24 (`aria2_bunkr.py:1067-1074,1274-1279`). Untuk task `direct` (termasuk vidoy/slicedrive), `source_url` bahkan disimpan kosong `""` di `BunkrTaskStore` (`aria2_bunkr.py:834`), sehingga worker tidak menyimpan URL sumber untuk manual retry!
  3. **Tidak ada endpoint detail/log per task** — hanya field ringkas di list.
  4. **Bug `error_message` tidak dikembalikan**: `aria2_bunkr.py:1059` mengambil `errorMessage` dari `aria2.tellStatus`, tetapi dict respons `aria2_bunkr.py:1116-1139` **tidak menyertakan key `error_message`** (padahal `ActiveJobMiniTray.svelte:209` dan `Aria2ActivitySection.svelte:114` membaca `item.error_message`!).
  5. **Fan-out N+1 di browser**: UI harus memanggil `GET /api/v1/workers` lalu `N` kali `GET /api/v1/workers/{name}/aria2/links/tasks` secara paralel tanpa ETag (`Aria2ActivitySection.svelte:92-122`, `ActiveJobMiniTray.svelte:186-231`).

#### B. Aria2 PikPak / TeraBox / Yandex Batches (`tme3bot/worker/aria2_pikpak.py`, `tme3bot/api/routes/pikpak.py`)
- Semua unduhan PikPak Drive, PikPak Share Import, TeraBox Share, dan Yandex Disk Share (termasuk **Fallback HLS Yandex Disk** ke `.mp4` `libx265`, `GLOSSARY.md:279-281`, `aria2_pikpak.py:1772-1774`) dijalankan di worker SQLite `aria2_pikpak_tasks` & `aria2_pikpak_batches` (`aria2_pikpak.py:150-195`) **DAN** diproyeksikan menjadi Gateway Job `kind="pikpak_download"` (`tme3bot/application/pikpak_jobs.py`).
- **Status per file**: `pending`, `queued`, `active`, `paused`, `refreshing`, `captcha_blocked`, `complete`, `skipped`, `error`, `cancelled`, plus `cleanup_status` (`pending`, `done`, `error`, `captcha_blocked`) (`aria2_pikpak.py:41-42,1860-1865`).
- **Endpoint kontrol batch & per-task**:
  - `GET /api/v1/pikpak/workers/{name}/batches` (`pikpak.py:511-526`)
  - `GET /api/v1/pikpak/workers/{name}/tasks?batch_id=...` (`pikpak.py:528-542`) — mengembalikan seluruh daftar file dalam batch (`task_key`, `gid`, `file_name`, `relative_dir`, `destination`, `status`, `reason_code`, `reason_message`, `captcha_url`, `cleanup_status`, `completed_length`, `total_length`, `download_speed`).
  - `POST /api/v1/pikpak/workers/{name}/batches/{action}` (`pikpak.py:544-584`) dan `POST /api/v1/pikpak/workers/{name}/tasks/{task_key}/{action}` (`pikpak.py:586-607`), di mana `PIKPAK_TASK_ACTIONS = {"pause", "resume", "cancel"}` (`tme3bot/pikpak.py:34`).
  - Catatan penting: aksi `resume` pada `aria2_pikpak` juga berfungsi sebagai **retry** untuk file berstatus `error`, `captcha_blocked`, atau `cleanup_status in {"error", "captcha_blocked"}` (`aria2_pikpak.py:1722-1768,1812,1822-1825`)!
  - Sedangkan `POST /api/v1/pikpak/jobs/{job_id}/retry` (`pikpak.py:458-474`) khusus mengulang job `pikpak_download` yang gagal pada tahap *prepare* untuk provider `terabox` dan `yandex` (`pikpak_jobs.py:1228-1262`).

---

### 1.3 Getlink & Safelink / Resolver

#### A. Job Getlink (`tme3bot/api/routes/decrypt_history.py`, `tme3bot/application/getlink_runner.py`, `tme3bot/infrastructure/getlink_job_store.py`)
- **Arsitektur**: Berjalan langsung di proses Gateway (`ThreadPoolExecutor`, default `GETLINK_MAX_CONCURRENCY=4`, max 10, `getlink_runner.py:19,162-172`), menyimpan payload terenkripsi AES-GCM per `actor_user_id` di tabel SQLite terpisah `getlink_jobs` (`getlink_job_store.py:24-94`). Retensi 1000 job terminal per pengguna (`getlink_job_store.py:14`).
- **Auto-retry internal**: Hingga 2× percobaan ulang otomatis jika output berhenti di host perantara `droplink.co`, `vuotlink.im`, atau `ez4short.com` (`getlink_runner.py:40-59,325-336`).
- **Status**: Aktif (`queued`, `running`), Terminal (`succeeded`, `failed`, `cancelled`) (`getlink_job_store.py:15-16`).
- **Log & Hasil**:
  - Saat berjalan: `last_log_line` (1 baris terakhir, di-throttle 0.25 detik, `getlink_runner.py:24,235-240`).
  - Saat sukses: `final_url` disimpan, tanpa `error_log` (`getlink_runner.py:338-339`, `GLOSSARY.md:322`).
  - Saat gagal/dibatalkan: `error_message` + `error_log` (ekor log dibatasi 100 baris / 32 KiB, `getlink_runner.py:22-23,91-105`).
- **Integrasi ke TeraBox & Yandex Download**:
  - `GET /api/v1/decrypt/getlink/jobs?scope=history` otomatis memperkaya item `succeeded` lewat `_enrich_getlink_terabox_downloads` (`decrypt_history.py:25-77,276`), menyisipkan objek `terabox_download` dan `yandex_download` (`downloaded`, `status`, `label`, `job_id`, `file_names`, `total_files`) yang diambil dari Gateway `pikpak_download` jobs!
  - Di UI (`/decrypt/`), operator bisa langsung memicu `quickDownload.open({ url, provider: 'terabox' | 'yandex', autoInspect: true })` atau retry job unduhan gagal lewat `POST /api/v1/pikpak/jobs/{downloadJobId}/retry` (`web/src/routes/decrypt/+page.svelte:197-223,610`).
- **Endpoint Getlink**:
  - `POST /api/v1/decrypt/getlink/jobs` (`decrypt_history.py:250`, batch hingga 50 URL, `getlink_runner.py:20`)
  - `GET /api/v1/decrypt/getlink/jobs?scope=active|history&limit=10&offset=0` (`decrypt_history.py:260-283`) — mengembalikan `{ items, total, active_count, next_offset }`.
  - `POST /api/v1/decrypt/getlink/jobs/{job_id}/cancel` (`decrypt_history.py:285-294`)
  - `POST /api/v1/decrypt/getlink/jobs/{job_id}/retry` (`decrypt_history.py:296-308`, status 202, reset in-place untuk `failed`/`cancelled`)
  - **Gap**: Belum ada `DELETE` / archive per item Getlink, belum ada filter status di `scope=history`, dan belum ada ETag pada `GET /api/v1/decrypt/getlink/jobs`.

#### B. Safelink Resolver (`tme3bot/api/routes/safelink.py`, `tme3bot/resolver_addon.py`)
- Diaktifkan via flag `safelink_resolver_enabled` (`safelink.py:10-16`); memakai HTTP addon terpisah (`tme3bot/resolver_addon.py:29-50`, single-flight `_RESOLVE_LOCK`).
- Sudah tercatat sebagai Gateway Job `kind="safelink_resolve"` melalui wrapper `operations` (`safelink.py:44-63`).
- Aksi khusus: `POST /api/v1/safelink/jobs/{job_id}/cancel` (`safelink.py:65-84`) dan `POST /api/v1/safelink/jobs/{job_id}/retry` (`safelink.py:86-106`) — **keduanya wajib header `Idempotency-Key`**.
- **Bookmarklet Resolver** (`docs/resolver-bookmarklet.md`, `GLOSSARY.md:317-319`): berjalan 100% di sisi browser pengguna, tidak membuat job backend (out of scope untuk `/activity`).

---

### 1.4 Operations & Sistem Background Lainnya (Cakupan / Out-of-Scope)

| Sistem | Endpoint Utama | Status | Overlap dengan Gateway Jobs / Rekomendasi Cakupan |
|---|---|---|---|
| **Operations v1** (`tme3bot/api/routes/operations.py`, `domain/operations.py`) | `GET/POST /api/v1/operations`, `.../cancel`, `.../retry`, `.../visibility` (`operations.py:44-125`) | 10 status (`queued`, `running`, `waiting_user`, `waiting_worker`, `paused`, `needs_reconciliation`, `cancelling`, `succeeded`, `failed`, `cancelled`) | Hanya menangani 2 handler (`backend.py:1420-1426`): (1) `job.submit` — **duplikat** dari Gateway Job (`chat_send`, `safelink_resolve`, `backup_verify`, `tdl_access_verify`), JANGAN ditampilkan ganda; (2) `profile.local_delete` — admin op, cocok dibiarkan di `/profiles/` atau tab "Sistem" opsional. |
| **Profile Distribution** (`tme3bot/api/routes/profile_distribution.py:42-183`) | `GET /api/v1/profiles/{profile}/distributions`, `GET /api/v1/profile-distributions/{op_id}`, `.../events`, `.../workers/{w}/retry` | `ready`, `failed`, `running`, dll. | Operasi admin Vault→Worker. **Rekomendasi**: Out of scope dari tab utama (tetap di `/profiles/vault`), opsional hanya tampil sebagai sub-view "Sistem". |
| **Profile & Runtime Scan** (`tme3bot/api/routes/workers.py:2584-2745`) | `GET/POST /api/v1/profiles/local/scan*`, `.../{op_id}/logs` | `running`, `succeeded`, `failed` | Operasi readiness scan per worker/profil. **Rekomendasi**: Tetap di `/workers/` & `/profiles/`. |
| **Worker Restart** (`tme3bot/api/routes/workers.py:2529-2547`) | `POST /api/v1/workers/{name}/restart`, `GET .../restart/{op_id}` | `running`, `succeeded`, `failed` | Operasi infra worker. **Rekomendasi**: Tetap di `/workers/`. |
| **Activity Journal (HTTP Audit)** (`tme3bot/api/routes/activity.py:10-55`) | `GET /api/v1/activity` (retensi 90 hari) | HTTP request audit log | **Bukan** task/download queue; ini log permintaan API untuk audit/diagnostik. **Rekomendasi**: Tetap terpisah (out of scope dari Activity Manager). |

---

## 2. Matriks Aksi-Kapabilitas & Gap API Backend

### 2.1 Matriks Kapabilitas per Keluarga Job/Task

Legenda: **✅** Endpoint backend tersedia & siap | **⚠️** Endpoint ada tapi parsial / belum terhubung di `/activity` / ada bug | **❌** Gap backend (belum ada endpoint)

| Keluarga Job / Task | List & Pagination | Filter (Status/Worker/Kind) | Live Progress / Speed / ETA | Report / Detail | Logs | Retry | Pause / Resume | Cancel / Terminate | Archive / Purge | Lite Mode |
|---|---|---|---|---|---|---|---|---|---|---|
| **Export (Regular)** (`export`, `quick_mode=false`) | ✅ `/jobs` (`limit`/`offset`, ETag) | ✅ `kind`, `status`, `worker`, `profile` | ✅ `progress` (`exporting`, message range) | ✅ `/jobs/{id}` + `events` | ✅ `/jobs/{id}/log-snapshot` (non-succeeded) | ⚠️ `/jobs/{id}/retry` (disabled di `/activity` karena `retryable=false`!) | ❌ | ✅ `/jobs/{id}/cancel` | ⚠️ `/jobs/{id}/archive`, `restore`, `DELETE` (belum ada UI) | ✅ Status + manual worker refresh (`POST /jobs/refresh-active`), tanpa log |
| **Quick Mode** (`export`, `quick_mode=true`) | ✅ `/jobs?quick_mode=true` | ✅ `quick_mode`, `status`, `worker`, `profile` | ✅ Multi-fase + speed/ETA + staging | ✅ `/jobs/{id}` + staging path | ✅ `/jobs/{id}/log-snapshot` | ⚠️ `/jobs/{id}/retry` & `/quick-mode/recover` (disabled di `/activity`) | ⚠️ `/jobs/{id}/pause` & `resume` (disembunyikan di `/activity` karena `JobTable.svelte:865` cek prop `quickMode`!) | ✅ `/jobs/{id}/cancel` | ⚠️ Backend ada, UI belum | ✅ Status + pause/resume + manual refresh |
| **Telegram Download** (`download`) | ✅ `/jobs?kind=download` | ✅ | ✅ Per-file `active_items[]` (stalled/retrying/speed/ETA) | ✅ `/jobs/{id}` + single-JSON ZIP `/download-link` | ✅ `/jobs/{id}/log-snapshot` | ❌ (harus submit ulang artifact) | ❌ | ✅ `/jobs/{id}/cancel` | ⚠️ Backend ada, UI belum | ✅ Status + report + ZIP link |
| **PikPak / TeraBox / Yandex** (`pikpak_download` + `aria2_pikpak`) | ✅ `/jobs?kind=pikpak_download` (auto-sync worker!) | ✅ `kind=pikpak_download`, `worker`, `status` | ✅ Bytes, speed, percent, file/folder counts, cleanup status | ⚠️ Batch summary di `/jobs/{id}`; **per-file tree** ada di `/pikpak/workers/{w}/tasks?batch_id=...` (saat ini link keluar ke `/pikpak/`) | ⚠️ Job events ada; per-file `reason_code`/`reason_message` di `/tasks` | ⚠️ TeraBox/Yandex failed prepare: `/pikpak/jobs/{id}/retry` (belum ada di `JobTable`!); per-file error: `POST .../tasks/{key}/resume` | ✅ `/jobs/{id}/pause` & `resume` + per-file `.../tasks/{key}/{pause\|resume}` | ✅ `/jobs/{id}/cancel` + per-file `.../tasks/{key}/cancel` | ⚠️ Backend ada (`jobs`), worker SQLite tetap simpan riwayat batch | ✅ Status + report + pause/resume/cancel |
| **Aria2 Links / Unduh Cepat** (`direct`, `bunkr`, `vidoy`, `slicedrive`) | ⚠️ Per-worker `GET /workers/{w}/aria2/links/tasks` (limit 200, **no pagination, no ETag, fan-out N+1**) | ❌ Client-side only | ✅ Bytes, speed, percent (ETA dihitung client dari remaining/speed) | ⚠️ Data ringkas saja; **bug `error_message` tidak diekspos** (`aria2_bunkr.py:1116-1139`) | ❌ Tidak ada log per task | ❌ Tidak ada manual retry (`direct` tidak simpan `source_url`, `aria2_bunkr.py:834`; Bunkr auto-refresh 401/403 saja) | ⚠️ `/workers/{w}/aria2/links/tasks/{gid}/{pause\|resume\|route}` ada, **tapi `Aria2ActivitySection` 100% read-only!** | ❌ **Tidak ada `cancel`/`remove`** di Links API (`workers.py:3244`) | ❌ Tidak ada delete/clear history di `BunkrTaskStore` | ❌ Disembunyikan total di Lite (`Aria2ActivitySection.svelte:192`) |
| **Storage Upload** (`storage_upload`) | ✅ `/jobs?kind=storage_upload` | ✅ | ✅ Per-profil `active_items[]`, rclone byte/speed/ETA | ✅ Per-file gagal/ambigu + **reconcile & retry per item** | ✅ `/jobs/{id}/log-snapshot` | ⚠️ Batch `/jobs/{id}/retry` & per-item `?item_index=N` + `/reconcile` (batch retry disabled di `/activity`) | ❌ | ✅ `/jobs/{id}/cancel` | ⚠️ Backend ada, UI belum | ✅ Status + report + reconcile/retry |
| **Storage Download / Sync / Rclone Manage** (`storage_download`, `storage_sync`, `storage_rclone_manage`) | ✅ `/jobs` | ✅ | ✅ Counters & item progress | ✅ Termasuk `public_url` (`storage_download`) | ✅ `/jobs/{id}/log-snapshot` | ❌ | ❌ | ✅ `/jobs/{id}/cancel` | ⚠️ Backend ada, UI belum | ✅ Status + report |
| **Storage Transfer** (`storage_transfer`) | ✅ `/jobs?kind=storage_transfer` | ✅ | ✅ Per-leg `active_items[]` + `recent_errors[]` | ✅ Per tujuan, per leg, cleanup, sync_pruned | ✅ `/jobs/{id}/log-snapshot` | ⚠️ `/storage/transfer/jobs/{id}/retry` (disabled di `/activity`, & `job_dict.retryable` tidak set) | ❌ | ✅ `/jobs/{id}/cancel` | ⚠️ Backend ada, UI belum | ✅ Status + report |
| **TTS** (`tts`) | ✅ `/jobs?kind=tts` | ✅ | ✅ Fase `synthesizing/merging/telegram_delivery` | ✅ Judul, parts | ✅ `/jobs/{id}/log-snapshot` | ⚠️ `/tts/jobs/{id}/retry` (disabled di `/activity`) | ✅ `/jobs/{id}/pause` & `resume` | ✅ `/jobs/{id}/cancel` | ⚠️ Backend ada, UI belum | ✅ Status + pause/resume + report |
| **Chat Send** (`chat_send`) | ✅ `/jobs?kind=chat_send` | ✅ | ✅ File aktif, profil rotasi, `ambiguous` counter | ✅ Per-file gagal/ambigu | ✅ `/jobs/{id}/log-snapshot` | ⚠️ **BUG LIVE**: `/chat-send/jobs/{id}/retry` **wajib `Idempotency-Key`** (`chat_send.py:56`), tetapi `JobTable.svelte:629` memanggil `post()` tanpa header tersebut! | ❌ | ✅ `/jobs/{id}/cancel` | ⚠️ Backend ada, UI belum | ✅ Status + report |
| **Utility** (`utility`: extract, compress, flatten, media, pindah, export) | ✅ `/jobs?kind=utility` | ✅ | ✅ `MediaProgressSummary`, CPU mode (`Hemat`/`Agresif`), arsip pass | ✅ Preview flatten, failed archives/media | ✅ `/jobs/{id}/log-snapshot` | ❌ | ❌ | ✅ `/jobs/{id}/cancel` | ⚠️ Backend ada, UI belum | ✅ Status + report |
| **Getlink Background** (`getlink_jobs`) | ✅ `GET /decrypt/getlink/jobs?scope=active\|history` (`limit`/`offset`, **no ETag**) | ⚠️ Hanya `scope=active\|history`, tanpa filter status `failed`/`succeeded` | ⚠️ 1 baris `last_log_line` (tanpa persen/speed) | ✅ `target_url`, `final_url`, `terabox_download` / `yandex_download` link status | ✅ `error_log` (100 baris / 32 KiB untuk failed/cancelled) | ✅ `POST /decrypt/getlink/jobs/{id}/retry` | ❌ | ✅ `POST /decrypt/getlink/jobs/{id}/cancel` | ❌ Tidak ada delete/archive | ✅ Berjalan di Gateway (tidak butuh worker) |
| **Safelink Resolver** (`safelink_resolve`) | ✅ `/jobs?kind=safelink_resolve` | ✅ | ✅ Status & milestones | ✅ `destination_url` + tombol Salin | ✅ `/jobs/{id}/log-snapshot` | ⚠️ `/safelink/jobs/{id}/retry` (**wajib `Idempotency-Key`**, belum ada di `JobTable`) | ❌ | ⚠️ `/safelink/jobs/{id}/cancel` (**wajib `Idempotency-Key`**) atau `/jobs/{id}/cancel` | ⚠️ Backend ada, UI belum | ✅ (bila worker & flag aktif) |
| **Maintenance / System Jobs** (`leave`, `artifact_*`, `download_clear_failed`, `backup_node`, `backup_verify`, `tdl_access_verify`) | ✅ `/jobs` | ✅ | ✅ Counters / phase | ✅ `backup_verify` unduh JSON | ✅ `/jobs/{id}/log-snapshot` | ❌ | ❌ | ✅ `/jobs/{id}/cancel` | ⚠️ Backend ada, UI belum | ✅ (`backup_node` disembunyikan) |

### 2.2 Trade-off Arsitektur: Gateway Aggregator vs Frontend Multi-Source Store

| Dimensi | Opsi 1: Gateway Unified `/api/v1/activity/items` Aggregator | Opsi 2: Frontend Multi-Source Store + Targeted Backend Additions (**Direkomendasikan**) |
|---|---|---|
| **Cara kerja** | Endpoint baru di Gateway menggabungkan `jobs` + `getlink_jobs` + fan-out worker `aria2/links/tasks` menjadi 1 daftar tersortir & terpaginasi. | Store Svelte terpadu (`activity-manager.svelte.ts`) memanggil endpoint eksisting secara paralel (`/jobs` dengan ETag + `/jobs/metrics` + `/decrypt/getlink/jobs` + Aria2 Links) dan menormalkan ke `UnifiedActivityItem`. |
| **Latensi & Resiliensi** | ❌ Satu worker offline/lambat (timeout 20 dtk di `http_client.py:1228`) berisiko memperlambat respons seluruh halaman `/activity` kecuali di-cache/timeout agresif di Gateway. | ✅ **Progressive rendering**: Gateway jobs (SQLite lokal, ETag 304 <10 ms) & Getlink langsung muncul; worker Aria2 yang offline hanya menampilkan banner parsial tanpa memblokir grid utama. |
| **ETag & Polling Efisien** | ❌ Sulit membuat weak ETag stabil jika menggabungkan state live Aria2 dari N remote workers. | ✅ Mempertahankan 100% weak ETag `304 Not Modified` pada `GET /api/v1/jobs` dan `GET /api/v1/jobs/metrics` (`job-monitor.svelte.ts:116-220`). |
| **Pagination & Cross-Source Sort** | ✅ Benar-benar global pagination lintas semua sumber. | ⚠️ Saat tab "Semua", perlu strategi jelas (mis. aktif gabungan di atas + riwayat Gateway terpaginasi, atau tab spesifik per sumber untuk paginasi penuh). |
| **Biaya Perubahan Backend** | Tinggi (schema adapter baru, fan-out threadpool di Gateway, duplikasi serialisasi, tes ekstensif). | **Rendah & bedah minimal (surgical)**: cukup tambahkan gap nyata yang tidak bisa diselesaikan di frontend: |

**Daftar Penambahan Backend Minimal yang Direkomendasikan (Surgical Additions)**:
1. **Aria2 Links `cancel` & `remove`** (`tme3bot/worker/aria2_bunkr.py`, `aria2_runtime.py:587-595`, `workers.py:3244`): tambah `action="cancel"` (`forceRemove` + `removeDownloadResult` + update status SQLite `'removed'`) dan/atau `action="remove"` (hapus baris terminal dari `aria2_link_tasks`).
2. **Aria2 Links `error_message` & opsional `retry`**:
   - Ekspos `error_message` (sudah di-redact via `redact_aria2_response` / `redact_sensitive_urls_in_text`) di `aria2_bunkr.py:1116-1139`.
   - Untuk manual retry: simpan `source_url` (termasuk direct/vidoy/slicedrive yang aman/non-secret) atau tambah `action="retry"` untuk Bunkr (`error`/`held`) dan direct URL.
3. **Lengkapi `job_dict["retryable"]`** (`tme3bot/api/backend.py:300`) agar akurat juga untuk `tts`, `storage_transfer`, `pikpak_download` (TeraBox/Yandex failed prepare dengan `selections`), dan `safelink_resolve` — atau tambahkan field `retry_endpoint` / `retry_requires_idempotency_key` opsional agar UI tidak hardcode aturan bercabang.
4. *(Opsional — untuk kurangi N+1 browser)* **Endpoint tipis `GET /api/v1/aria2/links/tasks`**: fan-out paralel di Gateway (ThreadPool dengan timeout pendek 3–5 detik) ke semua worker aktif dan kembalikan `{ items, unavailable_workers }`, sehingga browser cukup 1 request alih-alih `1 + N` request.

---

## 3. Audit Frontend UI/UX & Viewport Saat Ini

### 3.1 Anatomi Layout & Batasan Viewport (`Shell.svelte` & `styles.css`)

Struktur DOM saat ini (`web/src/lib/components/Shell.svelte:254-345`) dan CSS (`web/src/styles.css:98-202, 279-322`):

| Elemen | CSS Saat Ini (`web/src/styles.css`) | Implikasi terhadap 1-Viewport (`100dvh`) |
|---|---|---|
| `.application` | `min-height: 100vh` (`styles.css:98`) | Tumbuh vertikal mengikuti konten → **outer document scroll**. |
| `.app-sidebar` | `position: fixed; inset: 0 auto 0 0; width: 252px` (`1100px`: `220px`; collapsed: `78px`/`74px`; `<=760px`: `display: none`) (`styles.css:99-112, 279-286`) | Sudah fixed & internal scroll (`.side-nav { overflow-y: auto }`). |
| `.main-column` | `min-height: 100vh; margin-left: 252px` (`styles.css:110`) | Tidak punya `height: 100dvh` maupun `overflow: hidden`. |
| `.topbar` | `position: sticky; top: 0; min-height: 65px` (`<=760px`: `58px`) (`styles.css:162, 289`) | Mengonsumsi **65px** dari tinggi viewport desktop. |
| `.page-content` | `max-width: 1600px; padding: 1.15rem clamp(1rem, 3vw, 2.2rem) 2rem` (`styles.css:188`) | Padding atas+bawah ~50px + `max-width: 1600px`. |
| `.route-transition` | `min-height: 1px` (`styles.css:189`) | Pembungkus langsung halaman anak; tidak `flex: 1; min-height: 0`. |
| **Floating Widgets (Fixed Bottom-Right)** | `Shell.svelte:326-345`:<br>• QuickDownload `+` FAB: `fixed bottom-4 right-[4.25rem] z-[85] h-11 w-11`<br>• `ActiveJobMiniTray`: `fixed bottom-[4.25rem] right-4 z-[85] h-11 w-11` (`ActiveJobMiniTray.svelte:605`)<br>• `WorkspaceDiskWidget`: `fixed bottom-4 right-4 z-[85]` | **RISIKO TABRAKAN**: Jika `/activity` memakai 1-viewport footer/pagination bar di kanan bawah, tiga tombol fixed ini akan menutupi kontrol pojok kanan bawah! **Solusi**: beri `padding-right` aman (`pr-36` di footer bar desktop) atau sembunyikan `ActiveJobMiniTray` saat berada di rute `/activity/` (sekaligus menghentikan polling ganda!). |

#### Resep CSS Presisi untuk True 1-Viewport Desktop + Graceful Mobile Fallback
Agar **hanya `/activity/`** terkunci ke 1 viewport tanpa merusak halaman lain yang butuh document scroll:
- Di `Shell.svelte` atau lewat selector modern `:has(.activity-viewport-shell)` di `styles.css`:
  ```css
  @media (min-width: 1024px) {
    .main-column:has(.activity-viewport-shell) {
      display: flex;
      flex-direction: column;
      height: 100dvh;
      overflow: hidden;
    }
    .main-column:has(.activity-viewport-shell) .page-content {
      display: flex;
      flex: 1 1 auto;
      min-height: 0;
      max-width: none; /* IDM table butuh lebar penuh layar */
      padding: .75rem 1.25rem .75rem;
      overflow: hidden;
    }
    .main-column:has(.activity-viewport-shell) .route-transition {
      display: flex;
      flex: 1 1 auto;
      min-height: 0;
      width: 100%;
    }
  }
  ```
- Di dalam `.activity-viewport-shell` (`flex: 1; min-height: 0; display: flex; flex-direction: column;`):
  - Toolbar & Tab Bar: `flex: 0 0 auto` (~92–108px total).
  - Data Grid Wrapper: `flex: 1 1 auto; min-height: 0; overflow-y: auto;` dengan `<thead class="sticky top-0 z-10">`.
  - Bottom Status/Pagination Bar: `flex: 0 0 auto` (~40px).
- Pada `< 1024px` (tablet kecil / mobile `<= 760px`): aturan lock tidak aktif → halaman kembali ke natural vertical scroll + `.mobile-card-table` (`styles.css:311-321`) agar tetap nyaman disentuh di layar sempit.

---

### 3.2 Audit Masalah UX & Bug pada `/activity` Saat Ini

Berdasarkan inspeksi langsung terhadap `web/src/routes/activity/+page.svelte` (9 baris!), `JobTable.svelte` (1330 baris), `JobProgressCard.svelte` (779 baris), dan `Aria2ActivitySection.svelte` (273 baris):

1. **Halaman `/activity` terlalu dangkal dan terpecah** (`web/src/routes/activity/+page.svelte:7-9`):
   - Hanya menumpuk header besar + `<JobTable title="Daftar aktivitas" pollingMode="activity" />` + `<Aria2ActivitySection />`.
   - Tidak ada tab kategori, tidak ada pencarian, tidak ada filter status/worker/profil, tidak ada *Getlink jobs*.
2. **Aksi Retry MATI TOTAL di `/activity`**:
   - `JobTable.svelte:27` memiliki default `retryable = false`, dan `/activity/+page.svelte:8` **tidak mengirim `retryable={true}`**. Akibatnya, tombol Retry untuk `export`, `tts`, `storage_upload`, `chat_send`, dan `storage_transfer` tidak pernah muncul di `/activity` (`JobTable.svelte:948-959`).
3. **Pause/Resume Quick Mode MATI di `/activity`**:
   - `JobTable.svelte:865` mengecek `(quickMode && job.payload?.quick_mode)`. Karena prop `quickMode` di `/activity` adalah `false`, tombol Pause/Resume untuk Quick Mode tidak tampil.
4. **Bug Live pada Retry `chat_send`**:
   - `JobTable.svelte:628-630` memanggil `post('/chat-send/jobs/${id}/retry')` tanpa header `Idempotency-Key`, padahal `tme3bot/api/routes/chat_send.py:56` mewajibkan header `Idempotency-Key` → **selalu gagal 422**.
5. **Retry `pikpak_download` & `safelink_resolve` belum ada di `JobTable.svelte`**:
   - `JobTable.svelte:611-645` tidak punya cabang untuk `/pikpak/jobs/{id}/retry` maupun `/safelink/jobs/{id}/retry`.
6. **Archive / Restore / Purge tidak terpapar di UI**:
   - Endpoint `POST /jobs/{id}/archive`, `restore`, dan `DELETE /jobs/{id}` (`jobs.py:849-862`) tidak dipanggil di mana pun di `web/src/`.
7. **PikPak/TeraBox/Yandex memaksa keluar dari `/activity`**:
   - `JobProgressCard.svelte:486-490` & `JobTable.svelte:927-929` hanya menaruh tautan `Detail di PikPak` (`/pikpak/?worker=...&batch=...`), padahal `web/src/lib/pikpak-task-tree.ts` sudah menyediakan pembangun pohon folder/file reusable yang bisa dirender langsung di modal/inspector `/activity`.
8. **Aria2 Links (`Aria2ActivitySection.svelte`) 100% read-only**:
   - Tidak ada tombol Pause, Resume, atau ganti Route (`Direct`/`Tor`) meski endpointnya sudah ada (`workers.py:3239-3249`), dan tidak ada Detail modal.
9. **Polling Ganda & Ketinggian Vertikal Boros**:
   - Saat pengguna berada di `/activity/`, `ActiveJobMiniTray.svelte` (selalu mounted di `Shell.svelte:338`) **tetap melakukan polling paralel** ke `/jobs` dan `/workers/{w}/aria2/links/tasks` setiap 2 detik (`ActiveJobMiniTray.svelte:50,186-243`) bersamaan dengan `JobTable` (2 detik) dan `Aria2ActivitySection` (3 detik)!
   - Kartu `JobProgressCard` yang bertumpuk + metrik 4 kotak + daftar riwayat multi-baris membuat halaman cepat melewati 2–4× tinggi viewport.
   - `JobTable.svelte:481` memotong hasil gabungan dengan `.slice(0, 40)` dan history per halaman hanya `HISTORY_PAGE_SIZE = 10` (`JobTable.svelte:146`), dengan tombol *Terminate semua aktif* yang selalu muncul walau 0 job aktif (`JobTable.svelte:834`).

---

### 3.3 Mekanisme Polling/ETag & Utilitas Reusable yang Sudah Ada

- **`web/src/lib/job-monitor.svelte.ts`** (`SharedJobMonitorStore`):
  - Deduplikasi request in-flight (`inFlightJobs`, `inFlightMetrics`), cache weak ETag (`If-None-Match` → `304 Not Modified`), `METRICS_TTL_MS = 2000`, dan `computePollDelayMs` (`2s` saat aktif, backoff `10s → 20s → 30s` saat idle di `activity` mode, `10s` di Lite saat aktif, berhenti otomatis saat `document.visibilityState === 'hidden'`).
  - **Wajib dipertahankan** sebagai fondasi polling untuk Gateway Jobs di desain baru.
- **`web/src/lib/job-progress.ts`**:
  - `normalizeJobProgress(job)`, `formatDuration`, `phaseLabel`, `isMediaUtilityJob`, `utilityCpuMode*`. Sudah menormalkan format progress modern (`overall/item/transfer/active_items/recent_errors/media`) maupun legacy `tdl_*`.
- **`web/src/lib/job-detail.ts`** (853 baris):
  - `extractJobSummaryFacts(job, { isLite })`, `extractFailedItems(job)`, `extractPublicLinks(job)`, `extractErrorLogExcerpt(job, events, liveLogLines)`, `cleanWorkerLogLines`, `storageStatusLabel`. Mengikuti aturan `GLOSSARY.md:33-35` (*Detail kegagalan job* — tidak menampilkan dump JSON mentah atau daftar file sukses rutin di ringkasan).
- **`web/src/lib/pikpak-task-tree.ts`** (281 baris):
  - `PikpakTaskLike`, `deriveTargetDir`, `summarizeTasks`, pembangun pohon folder collapsible untuk batch PikPak/TeraBox/Yandex. Bisa langsung dipakai di dalam Inspector/Detail Modal `/activity`.
- **`web/src/lib/quick-download.svelte.ts`**:
  - `quickDownload.open({ url, provider, autoInspect, onQueued })` — sudah dipakai `Shell.svelte` dan `/decrypt/`, siap dipicu langsung dari toolbar `/activity` ("+ Unduh Baru") dan dari baris hasil Getlink (`Unduh TeraBox/Yandex`).
- **`web/src/lib/presentation.ts`** & **`web/src/lib/tdl-lanes.ts`**:
  - `formatBytes`, `formatDate`, `jobMessage`, `textValue`, `operatorTdlLogText`.
- **`web/src/lib/components/JobTable.svelte` tetap dipakai 11 halaman lain** (`ExportPage`, `DownloadsPage`, `StoragePage`, `QuickModePage`, `TtsPage`, `ChatSendPage`, `UtilityPage`, `BackupsPage`, dll.).
  - **Implikasi penting**: Jangan merusak kontrak props `JobTable.svelte` yang dipakai halaman fitur lain — bangun komponen khusus Activity Manager (mis. `ActivityManager.svelte` + modular modals) sambil mengekstrak helper aksi (`job-actions.ts`) yang juga memperbaiki bug retry `chat_send` di `JobTable.svelte` bila disepakati.

---

## 4. Proposal Desain UI/UX Unified IDM-Style Activity Manager (1 Viewport)

### 4.1 Perbandingan 3 Opsi Layout 1-Viewport

```
OPSI A: Classic IDM 3-Zone Workspace (Top Toolbar + Tabs + Dense Grid + Collapsible Bottom Inspector)
+----------------------------------------------------------------------------------+
| [+ Unduh] [Pause] [Resume] [Stop] [Retry] | Search... [Worker v] [Status v] [↻]  |  <- Compact Toolbar (44px)
+----------------------------------------------------------------------------------+
| Semua (14) | Aktif (3) | Unduhan (6) | Transfer & Storage (3) | Proses (2) | ... |  <- Category Tabs + Mini Metrics Strip (38px)
+----------------------------------------------------------------------------------+
| [ ] | Nama / Sumber | Kategori | Status | Progres Bar | Kecepatan | ETA | Worker |  <- Sticky Header
| ... |               |          |        |             |           |     |        |
| (Dense Scrollable Data Grid — 55%..100% sisa tinggi viewport)                    |  <- Internal Y-scroll
| ... |               |          |        |             |           |     |        |
+----------------------------------------------------------------------------------+
| [▼ Inspector Terpilih: #a1b2c3 — Ringkasan | File/Tree | Error | Aksi Cepat]     |  <- Toggleable Bottom Pane (0px / 220px)
+----------------------------------------------------------------------------------+
| 3 aktif · Total 18.4 MB/s · Worker: local(busy) vps2(idle) | < Hal 1/5 >  [pad]  |  <- Status & Pagination Bar (36px)
+----------------------------------------------------------------------------------+

OPSI B: Full-Width IDM Dense Grid + Slide-Over Inspector Drawer + Dedicated Modals
+----------------------------------------------------------------------------------+
| Compact Toolbar + Inline Filters + Quick Actions                                 |
+----------------------------------------------------------------------------------+
| Category Tabs (Horizontal Pills)                                                 |
+----------------------------------------------------------------------------------+
|                                                    |                             |
|   Full-Height Dense Data Grid                      |  Slide-Over Detail Drawer   |
|   (100% tinggi sisa, sticky header,                |  (440–520px, overlay atau   |
|    row inline action icons on hover/select)        |   push saat 1 baris dipilih)|
|                                                    |                             |
+----------------------------------------------------------------------------------+
| Status & Pagination Bar                                                          |
+----------------------------------------------------------------------------------+

OPSI C: IDM Left Category Tree Sidebar + Dense Grid + Modal-Only Detail/Log
+---------------------+------------------------------------------------------------+
| KATEGORI (190px)    | Compact Toolbar + Search + Worker Filter                   |
| > Semua (42)        +------------------------------------------------------------+
|   ● Aktif (3)       |                                                            |
|   ● Gagal (2)       |   Full-Height Dense Data Grid                              |
|   ● Selesai (37)    |   (klik baris / tombol -> buka Detail Modal / Log Modal)   |
| ── SUMBER ──        |                                                            |
|   Unduhan (12)      |                                                            |
|   Aria2 Links (5)   |                                                            |
|   Getlink (8)       |                                                            |
|   Storage (9)       |                                                            |
|   Pemrosesan (8)    |                                                            |
+---------------------+------------------------------------------------------------+
```

#### Evaluasi Trade-off Opsi A vs B vs C

| Kriteria | Opsi A (Top Tabs + Grid + Collapsible Bottom Pane) | Opsi B (Top Tabs + Full-Height Grid + Right Slide-Over Drawer + Modals) | Opsi C (Left Category Tree + Grid + Modals) |
|---|---|---|---|
| **Ruang Horizontal Tabel** | ✅ Penuh (terbaik untuk 8–9 kolom IDM) | ✅ Penuh saat drawer tertutup; sedikit menyempit/tertimpa saat drawer terbuka | ❌ **Double sidebar!** `Shell.svelte` sudah punya `.app-sidebar` 252px → menambah tree 190px memakan 442px lebar layar (sempit di laptop 1280–1366px) |
| **Ruang Vertikal Tabel** | ⚠️ Berkurang saat bottom pane terbuka | ✅ **Maksimal 100%** tinggi sisa viewport untuk daftar job | ✅ Maksimal |
| **Kenyamanan Inspeksi File Tree (PikPak) & Storage Per-Item** | ⚠️ Sempit secara vertikal di bottom pane | ✅ **Sangat lega secara vertikal** di Slide-Over Drawer 520px (atau Detail Modal XL untuk kasus kompleks seperti Storage Transfer legs / PikPak tree besar) | ✅ Lega di Modal |
| **Kemiripan Rasa IDM** | ✅✅ Klasik IDM | ✅✅ Modern IDM (qBittorrent/IDM + linear/vercel inspector) | ✅ Klasik IDM (hanya cocok jika sidebar utama disembunyikan) |
| **Responsivitas Tablet/Mobile** | ⚠️ Bottom pane canggung di layar pendek | ✅ Drawer otomatis jadi full-screen sheet/modal di mobile | ❌ Tree sidebar harus disembunyikan jadi dropdown lagi |

**Rekomendasi Utama: Opsi B (Full-Width IDM Dense Grid + Slide-Over Quick Inspector Drawer + Dedicated Modals)** — dengan elemen terbaik dari Opsi A berupa **IDM Action Toolbar di atas** (aksi berlaku untuk baris terseleksi atau bulk) dan **Status Bar di bawah**.
Alasan:
1. Menghindari *double-sidebar* dengan `Shell.svelte` (`252px`).
2. Memberikan ruang vertikal maksimal untuk tabel grid dalam 1 viewport (`~12–16` baris terlihat sekaligus di layar 900–1080p tanpa scroll luar).
3. Klik satu baris membuka **Quick Inspector** (atau klik tombol Report/Log langsung membuka modal penuh) tanpa memutus pandangan terhadap live progress baris lainnya.

---

### 4.2 Taksonomi Tab Kategori & Filter

**Tab Kategori Utama (Horizontal Tab Strip dengan badge hitung aktif/error)**:
1. **Semua** — gabungan semua sumber (baris aktif dipin di atas atau disortir status aktif dulu, lalu riwayat terbaru).
2. **Aktif** *(badge kuning/cyan jika >0)* — hanya item non-terminal lintas semua sistem (`queued`, `dispatched`, `running`, `paused`, `waiting`, `held`, `refreshing`).
3. **Unduhan** — `download` (TDL), `pikpak_download` (PikPak/TeraBox/Yandex), dan **Aria2 Links** (`direct`, `bunkr`, `vidoy`, `slicedrive`).
4. **Transfer & Storage** — `storage_upload`, `storage_download`, `storage_transfer`, `storage_reconcile`, `storage_sync`, `storage_rclone_manage`, `chat_send`.
5. **Pemrosesan** — `export` (regular & `quick_mode`), `utility` (extract/compress/flatten/media), `tts`.
6. **Resolver & Getlink** — **Getlink background jobs** (`getlink_jobs`) + `safelink_resolve`.
7. **Sistem** *(opsional/terakhir)* — `backup_node`, `backup_verify`, `tdl_access_verify`, `leave`, `artifact_inventory`, `artifact_delete`, `download_clear_failed`.

**Filter Bar Ringkas (Inline di Toolbar)**:
- Pencarian teks cepat (nama file/judul, `#job_id`/`gid`, URL, folder, pesan error).
- Dropdown **Status**: Semua / Aktif / Gagal & Perlu Verifikasi / Selesai / Dibatalkan / Diarsipkan (`archived=true` untuk Gateway jobs).
- Dropdown **Worker**: Semua worker + indikator status kesehatan (`busy`/`idle`/`stale`/`unresponsive` dari `/jobs/metrics`).
- Dropdown **Profil** (bila `profileCatalog.length > 1`).
- Toggle **Tampilkan Diarsipkan** (memanfaatkan `archived=true` yang sudah ada di `jobs.py:57`).

---

### 4.3 Kolom Tabel IDM Dense Grid

Setiap baris tinggi padat `44–48px` (single-line utama + sub-label monospace tipis bila relevan):

| # | Kolom | Lebar (Desktop) | Isi |
|---|---|---|---|
| 1 | **Select / Sumber** | `36px` | Checkbox seleksi (untuk bulk Pause/Stop/Archive) + ikon/warna sumber (`Gateway`, `Aria2`, `PikPak/TB/YD`, `Getlink`). |
| 2 | **Nama / Target** | `minmax(240px, 2.2fr)` | Judul ramah operator (nama file Aria2, `tts.title`, `source → dest` transfer, folder tujuan PikPak, URL target/final Getlink, label Utility + badge `Mode CPU` / `Quick Mode`) + sub-baris `#id`/`gid` + profil/akun. |
| 3 | **Status** | `115px` | Badge status terstandar + indikator khusus (`Perlu verifikasi`, `Menunggu konfirmasi stop`, `Tor/Direct` badge untuk Aria2, `Auto-refresh` untuk Bunkr). |
| 4 | **Progres** | `155px` | Progress bar IDM tipis (`6px`) + persentase numerik (`64.2%`) atau indeterminate bar + hitungan ringkas (`3/10 file` atau `1.2 / 2.0 GB`). Untuk Getlink aktif: cuplikan `last_log_line`. |
| 5 | **Kecepatan** | `95px` | `formatBytes(speed_bps)/dtk` (monospace, rata kanan) atau `—`. |
| 6 | **ETA / Durasi** | `85px` | Sisa waktu (`formatDuration(eta)`) saat aktif, atau durasi selesai / waktu relatif (`updated_at`) saat terminal. |
| 7 | **Worker** | `95px` | Nama worker (`local`, `vps-2`, `gateway` untuk Getlink) + badge rute (`Tor` jika Aria2 Tor). |
| 8 | **Aksi Cepat** | `168px` | Tombol ikon padat dengan tooltip (kontekstual per jenis & status):<br>• `Pause`/`Resume` (Quick Mode, TTS, PikPak, Aria2 Links)<br>• `Stop`/`Cancel` (semua aktif)<br>• `Retry` / `Rekonsiliasi` (semua yang retryable/ambigu)<br>• `Report/Detail` (selalu ada)<br>• `Log` (non-Lite, non-succeeded, atau Getlink error)<br>• `⋯` menu (Salin URL/ID, Unduh ZIP/JSON, Ubah Rute Tor↔Direct, Archive/Purge). |

---

### 4.4 Inventaris Modal & Drawer (Semua Aksi Tanpa Meninggalkan `/activity`)

1. **Detail / Report Modal (atau Slide-Over Inspector dengan tombol "Perluas ke Modal")**:
   - **Gateway Job**: Tab `Ringkasan` (pesan akhir, fakta `extractJobSummaryFacts`, daftar item bermasalah `extractFailedItems` + tombol per-item **Verifikasi/Retry** untuk `storage_upload`, **Public Links** untuk `storage_download`, **ZIP Archive Link** untuk single-JSON `download`, **Transfer legs/cleanup** untuk `storage_transfer`, **Preview Flatten**, **Unduh JSON** untuk `backup_verify`, **Cuplikan Log Error** `extractErrorLogExcerpt`, `<details> Raw JSON`), Tab `Milestone` (`events` non-snapshot).
   - **PikPak / TeraBox / Yandex Batch Tab (`File & Folder`)**: Memuat `GET /api/v1/pikpak/workers/{worker}/tasks?batch_id=...` langsung di dalam modal menggunakan `pikpak-task-tree.ts` → tampil pohon folder collapsible + aksi **Pause / Resume(Retry) / Cancel per file**, link captcha bila `captcha_blocked`, dan status auto-trash cleanup — **menghilangkan keharusan pindah ke `/pikpak/`**.
   - **Aria2 Links Detail**: Path tujuan, ukuran selesai/total, kecepatan, rute (`Direct`/`Tor`) + tombol **Ganti Rute** (saat paused), `refresh_attempts`, `retry_after_seconds`, `error_code`/`reason_code`/`error_message`, tombol Pause/Resume/(Cancel jika backend ditambah).
   - **Getlink Detail**: `target_url`, `final_url` (dengan tombol **Salin**, **Buka**, dan **Unduh TeraBox / Yandex** via `quickDownload.open(...)` + status badge `terabox_download`/`yandex_download` beserta tombol Retry unduhan jika gagal), `last_log_line`, dan `error_log` lengkap untuk job gagal/dibatalkan.
2. **Live Log Modal** *(disembunyikan di Gateway Lite sesuai `ADR 0005`)*:
   - Header metrik mini (JSON, File aktif, Speed, ETA) + tombol Auto-Refresh toggle / Refresh manual / Copy / Filter teks log.
   - Mendukung `GET /jobs/{id}/log-snapshot` + `events` untuk Gateway jobs, serta `error_log` untuk Getlink jobs.
3. **Confirm Terminate / Bulk Stop / Purge Modal**:
   - Satu modal konfirmasi terpadu untuk: Stop 1 job, Terminate semua aktif (menghormati filter tab/kategori aktif!), Retry konfirmasi aman (`storage_upload`, `storage_transfer`, `chat_send`, atau `succeeded` re-run), serta Purge permanen (`DELETE /jobs/{id}`).
4. **Quick Download Modal (`QuickDownloadWizard`)**:
   - Dipicu langsung dari tombol primer `+ Unduh Baru` di toolbar kiri atas `/activity` via `quickDownload.open({ onQueued })` (tidak perlu hanya mengandalkan FAB pojok kanan bawah), sekaligus tombol "+ Getlink" atau auto-detect provider (`quick-download.svelte.ts:58-78`) yang sudah mendukung `direct`, `bunkr`, `pikpak`, `terabox`, `yandex`, dan `getlink`!

---

### 4.5 Pintasan Keyboard (Desktop Power-User IDM)

| Shortcut | Aksi |
|---|---|
| `↑` / `↓` (atau `j` / `k`) | Pindah seleksi baris tabel |
| `Enter` | Buka Detail / Report untuk baris terseleksi |
| `l` | Buka Live Log Modal (jika tersedia & bukan Lite) |
| `Space` | Pause / Resume baris terseleksi (jika mendukung) |
| `r` | Retry baris terseleksi (jika retryable, membuka konfirmasi bila perlu) |
| `Shift+R` | Refresh manual seluruh sumber (+ `POST /jobs/refresh-active` saat Lite) |
| `/` | Fokus ke kotak pencarian |
| `n` | Buka Quick Download Modal (`+ Unduh Baru`) |
| `1`–`6` | Pindah Tab Kategori |
| `Esc` | Tutup modal/drawer aktif atau kosongkan seleksi |

*(Semua shortcut diabaikan saat fokus berada di `input`, `textarea`, `select`, atau `contenteditable`.)*

---

## 5. Pertanyaan Desain Terbuka untuk `/grill-with-docs`

Keputusan produk dan arsitektur berikut perlu disepakati bersama pengguna sebelum menyusun spesifikasi teknis:

1. **Strategi Data & Backend Scope**:
   - Apakah kita mengambil jalur **Hybrid (Frontend Multi-Source Store + Surgical Backend Additions)** atau membangun endpoint agregator penuh `/api/v1/activity/items` di Gateway?
   - Jika Hybrid, apakah kita juga menambahkan endpoint tipis `GET /api/v1/aria2/links/tasks` di Gateway untuk menghilangkan fan-out N+1 dari browser?
2. **Penambahan Aksi Backend Aria2 Links**:
   - Apakah kita perlu menambahkan `cancel` (forceRemove + removeDownloadResult) dan `remove` (hapus dari riwayat) pada `POST /api/v1/workers/{name}/aria2/links/tasks/{gid}/{action}`?
   - Apakah `direct` / `vidoy` / `slicedrive` perlu menyimpan `source_url` (non-secret) agar mendukung **manual Retry** langsung dari `/activity`, atau cukup manual Retry untuk Bunkr saja?
   - Perlukah kita sekaligus memperbaiki bug `error_message` yang tidak diekspos di `aria2_bunkr.py:1116-1139` dan bug `Idempotency-Key` pada `chat_send` retry?
3. **Pilihan Layout 1-Viewport**:
   - Apakah pengguna lebih menyukai **Opsi B** (Full-Width Dense Grid + Slide-Over Quick Inspector Drawer + Dedicated Modals — direkomendasikan), **Opsi A** (Classic IDM Collapsible Bottom Inspector Pane), atau **Modal-Only** tanpa inspector samping/bawah?
4. **Taksonomi Tab & Cakupan Sistem**:
   - Apakah pembagian 6–7 tab (*Semua, Aktif, Unduhan, Transfer & Storage, Pemrosesan, Resolver & Getlink, Sistem*) sudah pas, atau ingin disederhanakan?
   - Apakah operasi admin (`profile.local_delete`, `profile_distribution`, `profile_scan`, `worker_restart`) dibiarkan di `/profiles/` & `/workers/` saja, atau ikut muncul di tab "Sistem"?
5. **Pagination, Retensi & Archive/Purge**:
   - Di tab **Semua**, apakah riwayat menggunakan pagination berbasis halaman (mis. 25/50 baris per halaman) atau *infinite/load-more* di dalam scroll container tabel?
   - Perlukah kita mengaktifkan aksi **Archive / Restore / Purge** (`POST /jobs/{id}/archive`, `restore`, `DELETE /jobs/{id}`) di `/activity` beserta filter "Diarsipkan"?
6. **Perilaku Gateway Lite & Floating Mini Tray**:
   - Saat pengguna berada di rute `/activity/`, apakah `ActiveJobMiniTray` di `Shell.svelte` disembunyikan otomatis agar tidak terjadi polling ganda dan tidak menabrak status bar pojok kanan bawah?
   - Di **Gateway Lite**, apakah Aria2 Links tetap disembunyikan (sesuai perilaku saat ini) atau ditampilkan apabila `GATEWAY_LITE_LOCAL_STACK=on` / worker remote tersedia, dan tetap mematuhi `ADR 0005` (tanpa log mentah, polling 10 detik hanya saat aktif, tombol *Refresh status worker* manual)?
7. **Nasib `JobTable.svelte` di Halaman Fitur Lain**:
   - Apakah `JobTable.svelte` tetap dipertahankan untuk 11 halaman fitur lain (sambil berbagi helper `job-actions.ts` agar bug retry `chat_send` ikut sembuh), sementara `/activity/` menggunakan komponen `ActivityManager.svelte` baru?
