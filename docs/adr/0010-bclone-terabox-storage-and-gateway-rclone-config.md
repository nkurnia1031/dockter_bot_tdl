---
status: accepted
---

# Backend Rclone bclone untuk TeraBox dan Manajer Konfigurasi Rclone Gateway

Gateway dan worker menggunakan `BenjiThatFoxGuy/bclone` (`.deb` `linux/amd64` dan `linux/arm64` terverifikasi SHA256, mempertahankan symlink `/usr/bin/rclone`) agar backend `terabox` berjalan langsung melalui `rclone` tanpa daemon tambahan (`OpenList`) atau kompilasi Go manual di builder. Remote `[terabox]` pada `rclone.conf` Gateway disinkronkan otomatis saat **Sesi TeraBox** disimpan atau dihapus lalu didorong langsung ke worker aktif (`0600`), sementara **Import Share TeraBox** via Aria2 tetap memakai relay cookie privat per task sesuai ADR 0009.

## Considered Options

- **OpenList + WebDAV Rclone**: ditolak karena menambah container/daemon dan beban RAM/buffering di worker 1 GB RAM serta berlisensi AGPL-3.0.
- **Kredensial `ndus` Rclone terpisah penuh**: ditolak agar operator cukup mengelola satu **Sesi TeraBox** untuk `[terabox]` sambil tetap membolehkan remote manual tambahan (`terabox-*`) di **Manajer Konfigurasi Rclone**.

## Consequences

- `Dockerfile.base` mem-pin versi dan SHA256 paket `.deb` `bclone`, sehingga remote Google Drive, PikPak, dan backend standar Rclone tetap memakai kontrak binary `/usr/bin/rclone` yang sama.
- Gateway membaca/menulis `rclone.conf` dengan menyamarkan key sensitif (`***TERSUSUN***`) pada API publik sehingga rahasia tidak pernah dikirim ke browser, sementara perubahan di **Manajer Konfigurasi Rclone** langsung memicu rekonsiliasi `rclone.conf` ke worker aktif.
- Operasi hapus permanen untuk backend `terabox` (`--terabox-delete-permanently`) memanggil `/api/recycle/clear` di TeraBox sehingga mengosongkan seluruh Recycle Bin akun, dan memerlukan peringatan eksplisit sebelum dikonfirmasi operator.
