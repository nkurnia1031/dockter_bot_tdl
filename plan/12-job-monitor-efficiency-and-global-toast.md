# Spec 12 — Optimasi Efisiensi Job Monitor & Global Export Toast Viewport

Status: Approved  
Target: Gateway Backend (`tme3bot/api`, `tme3bot/infrastructure`), Static Web (`web/src`)

## 1. Masalah yang Diselesaikan

1. **Polling Job Monitor boros & lambat di halaman multi-tabel**:
   - Setiap `<JobTable>` menjalankan loop polling mandiri. Halaman seperti `StoragePage` me-mount 3–4 `<JobTable>` sekaligus, memicu 4–7 request paralel (`/jobs` + `/jobs/metrics` berulang) pada setiap load, mutasi, atau poll 2,5 dtk.
   - `storage_upload` harus memanggil `/api/v1/jobs` dua kali karena `kind` hanya menerima nilai skalar.
   - `/api/v1/jobs` mengembalikan `result.items` penuh (ratusan entri file untuk Storage/Utility/Chat Send) pada setiap poll list, padahal detail item baru dibutuhkan saat user membuka modal Report (`/api/v1/jobs/{id}`).
   - `/api/v1/jobs/metrics` men-scan dan `json.loads` seluruh job 24 jam terakhir dari SQLite pada setiap request tanpa cache maupun `ETag`.
   - `ExportPage` menjalankan polling tambahan setiap `1.000 ms` ke `/api/v1/jobs/{id}` untuk setiap notifikasi export aktif.
2. **Toast Export tidak terlihat di jendela browser yang dibuka user**:
   - `.route-transition` di `web/src/styles.css` memakai `animation: route-enter .22s ... both` dengan frame akhir `transform: translateY(0)`. Sisa `transform` permanen ini menjadikan `.route-transition` sebagai *containing block* bagi seluruh elemen `position: fixed`, sehingga `.export-notice-viewport` (dan `<Toast>` di `JobTable`) menempel di dasar paling bawah halaman panjang, di luar viewport yang dilihat user.
   - Selain itu, notifikasi export berada di dalam `ExportPage.svelte` sehingga hilang ketika user berpindah route sebelum export selesai.

## 2. Keputusan Desain (Hasil Interview)

- **Layout UI dipertahankan**: struktur & tampilan `JobTable` dan halaman `/activity/` tidak diubah.
- **Transport ringan & dekat realtime**:
  - Tidak memakai koneksi SSE/WebSocket persisten agar Uvicorn tetap ringan dan 100% aman di balik Nginx/Cloudflare.
  - Backend memakai SQLite watermark (`COUNT(*)`, `MAX(updated_at)`, `MAX(id)`) + weak `ETag` / `If-None-Match` (`304 Not Modified`), multi-`kind` (`kind=a,b`), batch `ids` (`ids=id1,id2`), `view=summary` (ringkas tanpa array besar `result.items`/`output_tail`, sambil menyertakan boolean `storage_needs_reconciliation`), serta cache TTL singkat (3 dtk) untuk `monitor_metrics()`.
  - Frontend memakai 1 Shared Job Monitor Store (`job-monitor.svelte.ts`) untuk request coalescing/deduplikasi, caching `ETag`, polling `quiet` (tidak memicu flicker `RequestIndicator`), dan interval adaptif (`2 dtk` saat aktif, backoff `10 -> 20 -> 30 dtk` saat idle di `/activity/`, berhenti total saat idle di halaman fitur atau saat tab hidden, refresh instan saat mutasi).
- **Global Export Toast**:
  - Perbaiki bug `.route-transition` di `web/src/styles.css` agar tidak ada sisa `transform` setelah animasi selesai.
  - Pindahkan viewport export toast ke level global di `Shell.svelte` (di luar `.route-transition`), menempel di **pojok kanan-atas di bawah topbar**.
  - Lifecycle:
    - `queued` / `dispatched` / `running`: kartu status ringkas (maks 4 kartu, persist di `sessionStorage`).
    - `succeeded`: ringkasan hasil + tombol aksi cepat (`Buka Download` / `Buka Quick Mode`) + **auto-dismiss setelah 8 detik** (timer terjeda saat hover/focus, manual close `X`).
    - `failed`: bertahan sampai ditutup manual dengan tombol `X`.
  - Tracking export aktif memakai 1 batch request efisien (`ids=...&view=summary` + `ETag`/`304`, interval 2 dtk saat aktif, stop saat tidak ada export aktif atau tab hidden).

## 3. Kontrak API (Backward-Compatible)

- `GET /api/v1/jobs`:
  - `kind`: menerima nilai tunggal atau comma-separated (`kind=storage_upload,storage_reconcile`).
  - `ids` (opsional): comma-separated job IDs (maks 50) untuk batch lookup status job tertentu (mis. notice export).
  - `view`: `full` (default, kompatibel penuh) atau `summary` (memangkas array besar `result.value.items` / `result.items` / `output_tail`, menyertakan `storage_needs_reconciliation: bool`).
  - Mendukung header `ETag` dan `If-None-Match` -> `304 Not Modified`.
- `GET /api/v1/jobs/metrics`:
  - Mendukung header `ETag` dan `If-None-Match` -> `304 Not Modified`, dengan cache in-memory 3 detik ber-key `(profile, worker, watermark)`.

## 4. Pecahan Tiket Vertikal

1. **Ticket 1 — Backend Jobs Efficiency**: multi-`kind`, batch `ids`, `view=summary` + `storage_needs_reconciliation`, watermark `ETag`/`304`, metrics TTL cache, dan unit tests backend.
2. **Ticket 2 — Frontend Shared JobMonitor Store**: `apiConditional` + `quiet` di `api.ts`, `job-monitor.svelte.ts` coalescing + adaptive backoff, migrasi `JobTable.svelte`, dan unit tests frontend.
3. **Ticket 3 — Global Export Toast & CSS Fix**: perbaikan `.route-transition` di `styles.css`, `export-notices.svelte.ts`, `ExportNoticeViewport.svelte` di `Shell.svelte` (kanan-atas di bawah topbar, auto-dismiss 8 dtk saat sukses, persisten saat gagal), integrasi `ExportPage.svelte`, dan unit tests.
4. **Ticket 4 — Verification, CI & Rollout**: seluruh test backend/web + static build + CI hijau + deploy Gateway, worker, dan static web.
