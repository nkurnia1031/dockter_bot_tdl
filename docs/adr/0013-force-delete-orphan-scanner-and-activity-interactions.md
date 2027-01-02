---
status: accepted
---

# Force-Delete Terlepas dari Worker, Pemindai Job Orphan Fail-Safe, dan Konsolidasi Detail Aktivitas

ADR ini memperluas dan mengamandemen sebagian [ADR 0012](0012-unified-activity-manager-hybrid-aggregation.md) untuk tiga keputusan arsitektural yang saling terkait:

1. **Force-Delete "No Matter What" dengan Pembatalan Best-Effort Lintas 4 Sumber**:
   Menghapus item di `/activity/` tidak lagi mensyaratkan status terminal, arsip sebelumnya, atau konektivitas worker. Saat operator memilih **Hapus Permanen** pada item aktif maupun terminal:
   - **Gateway Jobs** (`DELETE /api/v1/jobs/{job_id}`): Gateway mencoba mengirim sinyal pembatalan *best-effort* ke worker (termasuk pembatalan batch `pikpak_download` bila ada), membersihkan kunci penjadwalan/resource lokal, lalu langsung menghapus record job dari SQLite Gateway meskipun worker sedang offline, timeout, atau menolak pembatalan.
   - **Getlink** (`DELETE /api/v1/decrypt/getlink/jobs/{job_id}`), **Aria2 Links** (`action=remove`), dan **Web Recorder** (`DELETE /api/v1/web-recorder/jobs/{job_id}`): menghentikan proses/unduhan aktif secara *best-effort* lalu menghapus riwayat secara permanen.
   - *Trade-off*: Karena record Gateway dapat terhapus sebelum worker menerima sinyal cancel (misalnya saat worker sempat terputus), penghapusan menjadi *eventually consistent* pada sisi worker dan mengandalkan **Worker Orphan Job Scanner** sebagai jaring pengaman.

2. **Worker Orphan Job Scanner yang Fail-Safe**:
   - Gateway menyediakan endpoint internal otoritatif mTLS `GET /internal/v1/workers/{worker}/active-jobs` yang mengembalikan `active_job_ids` serta `active_pikpak_batch_ids` yang masih aktif untuk worker tersebut.
   - Setiap worker menjalankan sweep otomatis di latar belakang secara berkala (default **60 detik**, dapat diatur via env) dan juga mendukung pemicu manual lewat `POST /internal/v1/jobs/orphan-scan` (diproksi Gateway via `/api/v1/workers/orphan-scan` dan `/api/v1/workers/{worker}/orphan-scan`).
   - Scanner memeriksa seluruh Gateway Jobs aktif lokal pada `WorkerJobExecutor` serta batch aktif `aria2_pikpak` (PikPak/TeraBox), sambil **mengecualikan** task *Aria2 Links* (Bunkr/direct URL) yang memang tidak dicatat di tabel `jobs` Gateway.
   - **Jaminan Fail-Safe**: pembatalan hanya dieksekusi bila Gateway membalas HTTP 200 dengan respons otoritatif (`authoritative: true`) dan usia lokal job/batch sudah melewati *grace window* (default **30 detik**) agar tidak terjadi *race* dengan dispatch yang baru diterima. Bila Gateway tidak terjangkau atau membalas error, sweep dilewati tanpa menyentuh job sehat.

3. **Konsolidasi `/activity/` ke Modal Detail Tunggal + Drag Select + Context Menu**:
   - Panel *Quick Inspector Drawer* (`ActivityInspectorDrawer.svelte`) dihapus untuk memberi ruang penuh bagi tabel `/activity/` dan menghilangkan duplikasi UI; seluruh kontrol & informasi (aksi kontrol, pemilih rute Aria2, pohon task PikPak, ringkasan, tautan publik, dan tombol log) dikonsolidasikan ke `ActivityDetailModal.svelte`.
   - Klik kiri tunggal pada baris menjadi toggle seleksi, drag pointer melintasi baris melakukan seleksi rentang, double-click/tombol Detail membuka modal detail, dan klik kanan membuka context menu adaptif (aksi item tunggal atau aksi bulk bila mengklik baris yang sudah tercentang saat ≥2 item dipilih).
