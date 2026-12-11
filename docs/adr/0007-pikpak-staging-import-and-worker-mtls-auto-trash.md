---
status: accepted
---

# Staging Import PikPak (`_tme3bot_import/imp-<id>`) dan Auto-Trash Worker lewat mTLS

Alur **Import Share PikPak** harus langsung mengunduh item ke Worker dan seluruh **Unduhan PikPak** harus memindahkan item yang selesai diunduh ke Trash PikPak. Karena API `/drive/v1/share/restore` PikPak tidak langsung mengembalikan daftar ID file hasil salinan dan **Token pribadi PikPak** (PAT) hanya memiliki izin pindah ke Trash (tanpa izin hapus permanen), Gateway membuat subfolder staging terisolasi `_tme3bot_import/imp-<id>`, mensyaratkan scope `files:manage` sejak awal, lalu menugaskan loop `tick()` di Worker untuk memanggil endpoint internal Gateway (`/internal/v1/pikpak/accounts/{id}/files/trash`) lewat mTLS per file selesai/`skipped` dan membersihkan folder setelah seluruh batch tuntas.

## Considered Options

- **Mengimpor ke root Drive atau memakai browser polling**: Menaruh file hasil import di root berisiko mencampur atau menghapus file milik operator saat menelusuri hasil restore; sementara auto-trash dari browser gagal ketika tab ditutup atau unduhan panjang berjalan di belakang layar.
- **Memberikan token PikPak ke Worker**: Ditolak karena melanggar batasan keamanan bahwa hanya Gateway yang memegang **Sesi PikPak**.
- **Menunggu satu batch 100% selesai baru memindahkan ke Trash**: Ditolak karena kuota Drive PikPak tidak segera dibebaskan dan kegagalan pada satu file akan menahan penghapusan file lain yang sudah sukses.

## Consequences

- **Subfolder staging & perlindungan folder Explorer**: Folder staging `_tme3bot_import/imp-<id>` langsung dipindah ke Trash setelah seluruh file batch selesai/`skipped`, sedangkan folder sumber dari **Explorer PikPak** diperiksa dari bawah ke atas (`only_if_empty=True`) agar file baru yang masuk di tengah unduhan tidak ikut terhapus.
- **State cleanup persisten di Worker**: SQLite `aria2-pikpak-tasks.sqlite3` menyimpan status pembersihan per file dan per batch agar tahan restart dan mampu melakukan retry backoff jika Gateway/PikPak sementara gagal atau meminta captcha.
- **Syarat token `files:manage`**: Token yang hanya memiliki `files:read` atau `files:write` ditolak di UI maupun API (`HTTP 403 PIKPAK_SCOPE_INSUFFICIENT`) sebelum proses import atau unduhan dimulai.
