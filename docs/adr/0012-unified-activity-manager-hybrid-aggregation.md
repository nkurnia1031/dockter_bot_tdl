---
status: accepted
---

# Manajer Aktivitas Terpadu dengan Agregasi Hibrida dan Kontrol Aria2 Terarah

Halaman `/activity/` diubah menjadi **Manajer Aktivitas Terpadu** bergaya *download manager* (IDM) dalam satu viewport penuh di desktop (`100dvh`, scroll internal pada tabel, dengan Slide-Over Quick Inspector dan Modal Detail/Report/Log/Konfirmasi) sehingga operator dapat memantau, memeriksa laporan, melihat log, membatalkan, mengarsipkan, serta mencoba ulang seluruh job lintas subsistem tanpa perlu berpindah ke halaman fitur asalnya.

Untuk menyatukan tiga sumber status yang memiliki siklus hidup dan penyimpanan berbeda—**Gateway Jobs** (`jobs` SQLite dengan ETag `304`), **Task Aria2 Links** (SQLite + RPC `aria2c` per worker), dan **Job Getlink** (SQLite terenkripsi per pengguna di Gateway)—arsitektur memilih pendekatan **Agregasi Hibrida** daripada memaksa seluruh subsistem ke satu tabel database baru:

1. **Store agregasi di frontend** (`ActivityManager.svelte` + `job-actions.ts` bersama) mempertahankan polling efisien berbasis weak ETag `304` (`SharedJobMonitorStore`) untuk Gateway Jobs, sekaligus memadukan Task Aria2 Links dan Job Getlink ke dalam satu model baris terpadu dengan 7 tab kategori (*Semua, Aktif, Unduhan, Transfer & Storage, Pemrosesan, Resolver & Getlink, Sistem*), filter, seleksi bulk, dan pagination per halaman.
2. **Penambahan backend terarah (surgical)**:
   - Endpoint agregasi tipis `GET /api/v1/aria2/links/tasks` di Gateway agar browser tidak melakukan fan-out N+1 ke seluruh worker.
   - Aksi kontrol lengkap pada Task Aria2 Links (`cancel`, `remove`, dan manual `retry`) serta ekspos `error_message` dari `aria2c`. Untuk menjaga larangan penyimpanan rahasia, manual retry hanya menyimpan `source_url` publik kanonis (Bunkr, Vidoy/Tribunvideo, SliceDrive, serta direct URL tanpa query string); direct URL ber-query string tidak menyimpan query ke SQLite dan tidak memakai auto-retry.
   - Pelengkapan flag `retryable` di respons job Gateway dan perbaikan header `Idempotency-Key` pada retry `chat_send`.
3. **Isolasi antarmuka**: `JobTable.svelte` tetap dipertahankan untuk 11 halaman fitur lain sambil berbagi helper aksi (`job-actions.ts`), sedangkan `ActiveJobMiniTray` disembunyikan otomatis saat berada di `/activity/` untuk mencegah polling ganda. Mode **Gateway Lite** tetap mematuhi ADR 0005 (tanpa log mentah, pembaruan manual worker, polling 10 detik saat aktif).
