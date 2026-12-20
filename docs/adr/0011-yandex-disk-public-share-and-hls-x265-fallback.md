---
status: accepted
---

# Import Share Yandex Disk tanpa login dan Fallback HLS x265 720p

Import Share Yandex Disk menggunakan REST API publik resmi Yandex (`cloud-api.yandex.net/v1/disk/public/resources` dan `/download`) tanpa login untuk menelusuri isi folder/file serta mengunduh file asli melalui `aria2c` pada Worker pilihan. Pendekatan ini menghindari ketergantungan pada sesi akun permanen selama tautan publik masih dapat diunduh langsung.

Ketika unduhan langsung gagal pada file video (misalnya karena batas trafik unduhan publik Yandex), sistem beralih otomatis ke **Fallback HLS Yandex Disk** melalui ekstraksi halaman publik (`store-prefetch` / `/public/api/get-video-streams`) dengan urutan lapis: akses langsung tanpa login → retry via proxy Tor Worker → **Cookie Yandex Opsional** bila operator menyimpannya. Jika SmartCaptcha tetap muncul, operator dapat menyelesaikannya sendiri lewat iframe proxy same-origin di Gateway (yang menangkap `Set-Cookie` di sisi server) atau menempelkan cookie browser secara manual; sistem tidak pernah memecahkan captcha secara otomatis.

Stream HLS yang berhasil diekstrak dipilih pada varian 720p (atau terdekat), lalu diunduh dan di-encode oleh Worker memakai `ffmpeg` (`libx265`, CRF 23, `scale=-2:min(720,ih)`, audio AAC, `pools=1:frame-threads=1`) ke file `.part.mp4` sebelum rename atomik ke `.mp4`. Eksekusi HLS dibatasi serial maksimal 1 proses per Worker agar VPS 1 GB RAM tidak kehabisan memori, sementara unduhan langsung `aria2c` tetap berjalan normal tanpa re-encode.
