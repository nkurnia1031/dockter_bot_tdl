---
status: accepted
---

# Sesi TeraBox dan cookie unduh per task

Import Share TeraBox memakai satu sesi akun yang disimpan terenkripsi di Gateway dan ditandai perlu diganti saat TeraBox tidak lagi menerimanya. Untuk unduhan langsung ke Worker, cookie diteruskan hanya melalui relay cookie Aria2 yang privat per task, sehingga transfer bisa di-resume tanpa memasang kredensial akun pada konfigurasi Worker. Salinan task dibersihkan ketika task selesai atau hasilnya dihapus; ini berbeda dari Token pribadi PikPak pada ADR 0007, yang tetap hanya digunakan Gateway untuk operasi akun PikPak.

URL unduh TeraBox yang kedaluwarsa di-resolve ulang dari tautan berbagi dan dicoba kembali dengan mempertahankan data parsial. Proxy Gateway untuk seluruh byte ditolak agar transfer tetap berjalan dari Worker yang dipilih.
