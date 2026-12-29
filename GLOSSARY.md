# Profil dan Sesi TDL

Istilah ini menjelaskan profil Telegram lokal dan vault yang dipakai aplikasi serta worker.

## Gateway dan Worker

**Paket lokal Gateway**:
Kumpulan service yang ditempatkan bersama gateway: `worker-local`, Aria2, dan helper TTS. Paket ini dapat dimatikan tanpa menghapus atau memindahkan data worker.
_Avoid_: worker bernama `local`, semua worker lokal.

**Worker remote secara operasional**:
Worker yang diakses Gateway melalui endpoint dan route tersendiri, meskipun prosesnya berjalan pada host fisik yang sama dengan Gateway. Identitas target mengikuti endpoint operasional, bukan co-location mesin.
_Avoid_: worker remote sebagai worker yang harus berada di VPS berbeda, worker lokal sebagai worker tanpa endpoint.

## Pemantauan

**Pembaruan manual**:
Memuat ulang data halaman saat pengguna membukanya, meminta refresh, atau menyelesaikan tindakan yang mengubah data. Di Activity Lite, refresh manual juga meminta snapshot progres ringkas dari worker asal untuk semua job aktif; worker yang tidak merespons hanya membuat snapshot ditandai stale dan tidak mengubah status job. Data umum tidak diperbarui berulang kali tanpa tindakan pengguna.
_Avoid_: polling halaman.

**Polling progres operasi**:
Pembaruan sementara untuk operasi aktif yang sedang ditunggu pengguna pada halaman fitur. Polling berhenti ketika operasi selesai atau pengguna meninggalkan halaman; operasi tetap berjalan di backend.
_Avoid_: monitor global job.

**Monitor Aktivitas**:
Tampilan global job yang terus memperbarui status saat halaman terlihat, dengan pembaruan lebih sering ketika ada job aktif dan lebih jarang ketika idle.
_Avoid_: riwayat pasif.

**Manajer Aktivitas Terpadu**:
Antarmuka kendali penuh pada halaman Aktivitas yang menyatukan seluruh job Gateway, Task Aria2 Links, dan Job Getlink dalam satu viewport kerja bergaya download manager (tab kategori, tabel padat, Quick Inspector, dan modal laporan/log/konfirmasi) sehingga semua aksi pantau, hentikan, coba ulang, dan arsipkan dilakukan langsung tanpa berpindah ke halaman sumber.
_Avoid_: daftar riwayat baca-saja, monitor terpisah per fitur.

**Tambah Job Cepat**:
Peluncur modal terpadu yang dapat dipanggil dari halaman mana pun untuk membuat seluruh jenis job aplikasi—termasuk unduhan URL, Export, Download TDL, Quick Mode, Storage, Utility, Kirim ke Chat, TTS, Dekripsi & Getlink, dan Backup—tanpa perlu berpindah halaman lebih dahulu, dengan tab bawaan pada unduhan URL cepat.
_Avoid_: wizard khusus URL saja, formulir duplikat terpisah dari halaman fitur.

**Task Aria2 Links**:
Tugas unduhan file langsung atau tautan embed (Direct URL, Bunkr, Vidoy/Tribunvideo, SliceDrive) yang dieksekusi oleh `aria2c` pada satu worker dan dikelola di luar tabel job Gateway, dengan kontrol jeda, lanjutkan, hentikan, hapus, ganti rute jaringan, serta coba ulang terbatas pada sumber publik bebas rahasia.
_Avoid_: job Gateway, batch unduhan PikPak.

**Progres transfer rclone**:
Kemajuan file yang sedang ditransfer, termasuk jumlah byte, kecepatan, dan estimasi waktu, bersama hitungan file selesai dari seluruh batch. Progres byte batch ditampilkan bila ukuran semua file diketahui.
_Avoid_: hanya status selesai per file, output mentah rclone.

**Detail kegagalan job**:
Ringkasan terstruktur pada tampilan detail job yang menyorot pesan error, daftar item atau file yang gagal atau bermasalah, serta cuplikan log error; daftar item yang sukses atau dilewati rutin tidak ditampilkan per item.
_Avoid_: dump Raw JSON di Ringkasan, daftar seluruh file sukses.

**Kompaksi hasil job**:
Penyusutan otomatis data hasil, event, dan log setelah job berakhir: job yang sukses hanya menyimpan ringkasan hitungan dan keluaran fungsional wajib tanpa log, sedangkan job yang gagal atau dibatalkan tetap menyimpan detail item bermasalah serta ekor log terbatas untuk debugging.
_Avoid_: penghapusan riwayat job sukses, penyimpanan log penuh pada job sukses.

**Retensi riwayat job terpisah**:
Kebijakan penyimpanan riwayat terminal yang memisahkan kuota job sukses (20 terbaru) dari job gagal atau dibatalkan (30 terbaru) agar rentetan job sukses tidak menggusur bukti debug job error, sambil tetap melindungi job yang menunggu rekonsiliasi atau pengiriman TTS.
_Avoid_: satu kuota gabungan semua status terminal.

## Profil

**Profil lokal**:
Sesi TDL yang berada pada worker dan digunakan job pada worker tersebut. Setiap worker memiliki salinan lokalnya sendiri.
_Avoid_: bundle distribusi, sumber distribusi.

**Bundle vault**:
Salinan arsip profil aktif yang dienkripsi dan disimpan backend. Vault menjadi tempat penyimpanan bersama untuk distribusi ke worker; job memakai salinan sesi lokal di worker. Menghapus bundle Vault tidak menghapus salinan lokal.
_Avoid_: sesi aktif worker, sumber sesi job.

**Adopsi profil**:
Operasi yang menyimpan profil aktif dari worker terpilih ke bundle terenkripsi Vault. Distribusi bundle ke worker dicatat sebagai proses tersendiri.
_Avoid_: pull saat startup, pemeriksaan kesiapan untuk setiap job.

**Distribusi profil**:
Pemasangan bundle aktif Vault ke salinan profil lokal pada worker yang dituju. Kemajuan dicatat per worker; status distribusi tidak menjadi gate job dan worker menjalankan perintah dengan sesi lokal yang tersedia.
_Avoid_: pull saat startup, syarat readiness Vault.

**Hapus bundle vault**:
Menghapus arsip distribusi dari backend tanpa mengubah profil lokal yang sudah terpasang pada worker.
_Avoid_: hapus profil lokal, sinkronisasi penghapusan ke worker.

**Hapus profil lokal**:
Menghapus profil dan data di dalam folder profil pada worker yang dipilih. Ini terpisah dari penghapusan bundle vault dan tidak memasang ulang profil sampai operator memulai distribusi.
_Avoid_: hapus bundle vault.

**Pasangan sesi**:
Dua storage utama profil, masing-masing untuk lane Download dan Export; keduanya menunjukkan identitas Telegram yang sama. Pasangan ini tidak mencakup lane Upload.
_Avoid_: satu sesi profil, dua pengguna Linux.

**Lane TDL**:
Storage sesi TDL yang dipakai oleh kelas pekerjaan tertentu. Lane Download, Export, dan Upload dipisahkan agar operasi paralel tidak membuka database Bolt yang sama.
_Avoid_: pengguna TDL.

**Lane Upload**:
Storage sesi khusus untuk mengirim file Storage. Lane ini terpisah dari lane Export dan Download, tetapi memakai identitas Telegram profil yang sama.
_Avoid_: sesi Storage bersama, storage Export.

**Tujuan Storage**:
Penyimpanan yang dipilih untuk melihat atau mengunggah file, berupa katalog channel Telegram atau lokasi di remote rclone yang dikonfigurasi.
_Avoid_: worker sebagai tujuan.

**Folder tujuan Quick Mode**:
Folder remote rclone tempat arsip hasil satu job Quick Mode disimpan, dipilih atau dibuat untuk job tersebut di bawah tujuan rclone terkonfigurasi.
_Avoid_: tujuan global Quick Mode, tujuan Storage.

**Sinkronisasi katalog Storage Telegram**:
Membandingkan file dan metadata pada channel Telegram Storage dengan katalog aplikasi agar daftar file dan lokasi folder katalog mengikuti isi channel. Operasi ini memperbarui katalog aplikasi dan tidak mengubah pesan atau media Telegram.
_Avoid_: pemulihan database identik, rekonsiliasi upload ambigu.

**Item Storage hasil pemulihan**:
Item katalog yang dibuat ulang dari pesan Telegram ketika data katalog asal tidak tersedia. Operator sync dan profil yang dipakai dicatat sebagai sumber pemulihan; keduanya tidak menyatakan siapa pengunggah asli.
_Avoid_: metadata pengunggah asli, item upload baru.

**Mode transfer Storage**:
Pilihan salin atau pindah file dari worker ke Tujuan Storage. Salin mempertahankan file sumber; pindah menghapus file sumber hanya setelah upload dipastikan berhasil, sedangkan file gagal atau ambigu tetap disimpan.
_Avoid_: pindah folder katalog.

**Rotasi profil upload Telegram Storage**:
Penugasan file upload bergiliran kepada profil lokal dalam satu batch, dengan satu file aktif pada satu waktu. Batch baru memulai urutan dari sender pertamanya.
_Avoid_: upload paralel lintas profil, rotasi lintas batch.

**Konflik upload Storage rclone**:
Jika nama/path file sudah ada pada folder tujuan rclone yang sama, item dilewati tanpa overwrite dan file sumber tetap disimpan pada mode Pindah. Item lain dalam batch tetap diproses.
_Avoid_: benturan dianggap gagal, menimpa tujuan, menghapus sumber yang dilewati.

**Pembatasan laju upload rclone**:
Penolakan sementara dari penyedia cloud karena laju atau pola permintaan upload melampaui batas layanan. Kegagalan ini tidak menandakan kredensial remote rusak; file sumber tetap dipertahankan dan item yang terbukti belum ada di tujuan aman dicoba lagi setelah jeda.
_Avoid_: kegagalan akses rclone, kredensial rclone kedaluwarsa.

**Pemindahan katalog Storage**:
Memindahkan item di antara folder katalog Telegram tanpa menghapus file sumber yang berada di worker.
_Avoid_: mode transfer pindah.

**Bukti akses channel**:
Hasil pemeriksaan bahwa lane profil-worker dapat menjalankan `tdl chat export` pada channel tujuan. Untuk lane Upload Storage dan TTS, scan memakai akses baca ke channel sebagai bukti tujuan tersedia; channel kosong tetap membuktikan akses bila perintah berhasil. Ini tidak menguji izin mengirim file.
_Avoid_: bukti izin upload, kesiapan worker, verifikasi setiap job.

**Hasil upload ambigu**:
Upload sudah mulai dikirim tetapi worker tidak dapat memastikan apakah Telegram menerimanya. File tidak boleh dikirim ulang sebelum rekonsiliasi.
_Avoid_: upload gagal, aman untuk retry.

**Rekonsiliasi upload**:
Pemeriksaan chat tujuan dengan ekspor TDL berisi caption untuk menentukan hasil upload ambigu. Caption yang cocok berarti terkirim; ekspor sukses tanpa kecocokan berarti aman untuk retry.
_Avoid_: retry otomatis tanpa pemeriksaan.

**Identitas proses TDL**:
Akun sistem operasi yang menjalankan proses TDL; identitas ini terpisah dari akun Telegram yang tersimpan di storage sesi.
_Avoid_: identitas profil, pengguna Telegram.

**Identitas profil**:
ID numerik Telegram yang memetakan profil ke actor aplikasi. Identitas ini menetapkan kepemilikan profil di aplikasi, tetapi tidak menyatakan akun yang sedang dipakai sesi TDL.
_Avoid_: akun sesi aktif, identitas folder, identitas worker.

**Kesiapan profil worker**:
Status operasional profil pada satu worker yang dicatat terpisah dari worker lain. Status lane ditentukan oleh kemampuan nyata mengakses tujuan fitur, bukan kecocokan akun sesi dengan metadata profil.
_Avoid_: kesiapan seluruh worker, kecocokan identitas sebagai bukti akses.

**Kesiapan runtime**:
Status operasional service atau lane pada worker, dan bila relevan pada profil, untuk membantu operator memilih tujuan kerja. Perubahan sidik sesi tidak memblokir operasi; keberhasilan atau kegagalan perintah nyata memperbarui status terkait.
_Avoid_: status online worker, kecocokan fingerprint sebagai syarat job.

**Scan kesiapan profil**:
Operasi eksplisit yang memeriksa service worker dan menguji lane profil melalui canary. Hasil dipisahkan per worker, profil, service, dan lane; kegagalan cleanup canary dilaporkan terpisah dari hasil akses.
_Avoid_: scan read-only, satu status global semua worker.

**Scan worker**:
Scan kesiapan profil yang mencakup seluruh profil dan service/lane pada satu worker terpilih, tanpa mengubah hasil worker lain.
_Avoid_: scan semua worker, scan satu sel.

**Scan Storage worker**:
Pemeriksaan akses Storage pada worker terpilih yang menguji profil-profil lokal satu per satu dan melaporkan hasil tiap profil.
_Avoid_: status Storage global, scan profil tanpa target worker.

**Scan terpilih**:
Scan kesiapan profil yang hanya memeriksa satu service worker atau satu lane/service pada profil-worker yang dipilih operator, beserta dependency langsungnya. Sel readiness lain dan waktu pemeriksaannya tetap tersimpan.
_Avoid_: scan parsial otomatis, scan semua worker.

**Scan penuh**:
Scan kesiapan profil eksplisit yang memeriksa semua worker aktif, profil lokal, service, dan lane.
_Avoid_: scan otomatis, refresh readiness berkala.

**Kesiapan lane**:
Status operasional lane Export, Download, atau Upload pada satu profil-worker. Keberhasilan atau kegagalan perintah nyata memperbarui status lane itu; perubahan fingerprint saja tidak memblokir job.
_Avoid_: satu kesiapan gabungan profil, kecocokan fingerprint sebagai syarat job.

**Revision vault**:
Versi tertentu dari bundle kanonis di backend yang hanya dipasang ke worker melalui operasi distribusi eksplisit.
_Avoid_: status sync.

**State export bersama**:
Daftar channel dan last message ID yang disimpan backend per profil dan channel. Semua worker memakai state yang sama saat export.
_Avoid_: salinan state per worker.

**Rollback sesi**:
Pemulihan sesi lokal sebelumnya jika bundle baru gagal dipasang atau diuji. Sesi lama hanya boleh dipakai bila masih lolos pemeriksaan TDL dan identitasnya cocok.
_Avoid_: fallback ke sumber profil lain.

## Download

**Unduhan Aria2**:
Unduhan dari URI yang dikelola pada worker terpilih dan disimpan dalam folder Workspace worker tersebut.
_Avoid_: Unduhan Storage, unduhan artifact ekspor.

**Ambang pemulihan kecepatan Aria2**:
Nilai per worker untuk mengenali unduhan yang kecepatannya rendah secara persisten. Ambang ini terpisah dari batas kecepatan bawaan aria2; nilai nol menonaktifkan intervensi kecepatan.
_Avoid_: batas pembatalan bawaan aria2.

**Pemantauan kecepatan Aria2**:
Pengamatan unduhan aktif untuk membandingkan kecepatan rata-rata dengan Ambang pemulihan kecepatan Aria2. Pemantauan berlaku pada semua protokol dan tidak menganggap antrean atau pause sebagai unduhan lambat.
_Avoid_: retry error, polling task selesai.

**Siklus pemulihan kecepatan Aria2**:
Upaya memulihkan unduhan yang tetap aktif tetapi lambat secara persisten, tanpa menandainya sebagai job error. Ini terpisah dari retry setelah aria2 menghentikan percobaan otomatis.
_Avoid_: retry error, pembatalan karena kecepatan rendah.

**Fallback retry error Aria2**:
Percobaan ulang eksternal setelah aria2 tidak lagi mencoba otomatis dan satu unduhan berada pada status stopped karena error. Fallback tidak menggantikan atau mengurangi retry bawaan aria2.
_Avoid_: retry native aria2, pemulihan pause/cancel manual.

**Sumber unduhan Bunkr**:
URL file atau album Bunkr yang disimpan sebagai rujukan task agar URL unduh sementara dapat diperbarui ketika kedaluwarsa.
_Avoid_: URL direct sementara sebagai sumber permanen.

**Penyegaran URL Bunkr**:
Proses memperoleh URL unduh baru untuk file Bunkr yang task-nya gagal karena URL lama kedaluwarsa. Penyegaran mempertahankan task dan data parsial yang masih cocok; kegagalan sementara dicoba lagi sampai berhasil atau task dibatalkan operator.
_Avoid_: membuat unduhan duplikat, menghapus parsial tanpa pemeriksaan.

**Mode Tor Aria2**:
Pilihan per task untuk mengirim koneksi unduh melalui Tor atau jaringan langsung. Mode default adalah jaringan langsung; perubahan pada task aktif dilakukan setelah task dijeda.
_Avoid_: pengaturan proxy global, fallback Tor diam-diam.

**Relay cookie task Aria2**:
Relay worker untuk menerapkan cookie Netscape hanya pada task Aria2 yang URL-nya dikirim bersama form Links. Cookie disimpan privat per task untuk resume, tidak dikembalikan ke UI/API, dan dibersihkan ketika task selesai atau operator menghapus hasilnya.
_Avoid_: header Cookie global, cookie lintas task.

## PikPak

**Akun PikPak**:
Sesi login satu akun PikPak yang disimpan persisten di Gateway dan dibagikan ke semua operator Web yang sah. Diidentifikasi oleh ID pengguna PikPak (bukan email yang disamarkan), dengan label yang dapat diubah operator; operator dapat berpindah akun aktif kapan saja.
_Avoid_: profil TDL, akun Telegram, cookie PikPak.

**Sesi PikPak**:
Kredensial milik satu Akun PikPak, saat ini diperoleh hanya dengan menempel Token pribadi PikPak (login OAuth perangkat ditunda), dan dipakai sampai PikPak menolaknya. Hanya Gateway yang memegangnya; Worker tidak pernah menerimanya.
_Avoid_: file cookie, login cookie.

**Token pribadi PikPak**:
Token berumur panjang yang dibuat pengguna sendiri di pengaturan web PikPak lalu ditempel ke Gateway sebagai Sesi PikPak. Tidak dapat diperbarui otomatis; akun menjadi tidak valid saat token kedaluwarsa atau dicabut.
_Avoid_: password PikPak, token OAuth.

**Explorer PikPak**:
Halaman penelusuran dan pengelolaan folder serta file pada Akun PikPak aktif, termasuk aksi unduh, buat folder, ganti nama, pindah, dan hapus ke Trash sesuai izin token akun.
_Avoid_: Storage, katalog Storage, hapus permanen lewat Token pribadi PikPak.

**Import Share PikPak**:
Penelusuran isi tautan berbagi PikPak (dengan dukungan kode ekstraksi, pencarian, filter ukuran, pengurutan, paginasi atas, dan lompat halaman) yang mengimpor item pilihan ke **Folder Staging Import PikPak** lalu langsung mengirim **Unduhan PikPak** ke Worker dan folder `/workspace` pilihan operator.
_Avoid_: simpan ke Drive PikPak tanpa unduh, Link unduhan publik.

**Folder Staging Import PikPak**:
Subfolder sementara unik (`_tme3bot_import/imp-<id>`) pada **Akun PikPak** untuk mengisolasi item hasil **Import Share PikPak** sampai seluruh file selesai diunduh dan dipindahkan ke Trash; induk `_tme3bot_import` dipertahankan untuk import paralel.
_Avoid_: folder tujuan unduhan `/workspace`, folder permanen Drive PikPak.

**Pemilih Folder PikPak**:
Dialog penelusuran folder pada **Akun PikPak** aktif yang dipakai untuk memilih folder tujuan pemindahan item di **Explorer PikPak**, dilengkapi pembuatan folder baru.
_Avoid_: WorkspaceExplorer (`/workspace` worker).

**Unduhan PikPak**:
Salinan file atau folder dari **Akun PikPak** ke folder `/workspace` pilihan operator pada Worker lewat `aria2c` (wajib izin token `files:manage`, meneruskan path tujuan beserta subfolder opsional dan struktur relatif ke opsi `dir`). Setiap file yang selesai diunduh atau dilewati (`skipped`) langsung dipindahkan ke Trash PikPak, lalu **Folder Staging Import PikPak** atau folder sumber **Explorer PikPak** yang kosong ikut dipindahkan ke Trash setelah seluruh file batch beres.
_Avoid_: Unduhan Aria2 (link statis), Unduhan Storage, fallback diam-diam ke `/workspace/aria2`.

**Batch Unduhan PikPak**:
Pengelompokan tampilan **Unduhan PikPak** pada satu folder tujuan `/workspace` di Worker yang berisi pohon folder bertingkat (collapsible) sesuai struktur relatif sumber. Setiap simpul folder menampilkan hitungan file langsung dan subfolder langsung di level tersebut serta ringkasan progres agregat.
_Avoid_: Job konversi media, antrean global Aria2.

## TeraBox

**Sesi TeraBox**:
Kredensial satu akun TeraBox yang dipakai untuk memeriksa tautan berbagi, menghasilkan akses unduh, dan menyinkronkan **Remote TeraBox terkelola**. Satu sesi aktif dapat diganti ketika tidak lagi berlaku.
_Avoid_: sesi PikPak, cookie per tautan.

**Remote TeraBox terkelola**:
Section `[terabox]` pada konfigurasi Rclone Gateway yang dibuat, diperbarui, dan dihapus otomatis mengikuti **Sesi TeraBox** aktif, lalu disebarkan ke worker dengan izin file terbatas. Remote TeraBox tambahan dengan nama lain tetap dapat dikelola manual lewat **Manajer Konfigurasi Rclone**.
_Avoid_: input cookie terpisah untuk `[terabox]`, penyuntingan SSH manual di tiap worker.

**Import Share TeraBox**:
Penelusuran isi tautan berbagi TeraBox, pemilihan file atau folder, lalu pengunduhan item terpilih ke folder Workspace pada Worker.
_Avoid_: remote TeraBox via Rclone, link unduhan publik.

## Yandex Disk

**Import Share Yandex Disk**:
Penelusuran isi tautan berbagi publik Yandex Disk (`disk.yandex.*`, `disk.360.yandex.*`, `yadi.sk`) tanpa login melalui REST API publik Yandex, pemilihan file atau folder, lalu pengunduhan item terpilih ke folder Workspace pada Worker via `aria2c`.
_Avoid_: login OAuth Yandex pribadi, remote Yandex via Rclone, link unduhan publik.

**Fallback HLS Yandex Disk**:
Jalur cadangan otomatis khusus file video ketika unduhan langsung Yandex Disk gagal (misalnya karena batas trafik publik): Worker mengambil stream HLS (`.m3u8`) dengan urutan tanpa login → Tor proxy → **Cookie Yandex Opsional**, memilih varian 720p (atau terdekat), lalu mengonversinya serial (maksimal 1 proses per Worker) ke `.mp4` `libx265` CRF 23 max 720p mode hemat RAM/CPU.
_Avoid_: remux tanpa batas concurrency, re-encode pada unduhan langsung yang berhasil, fallback untuk file non-video.

**Cookie Yandex Opsional**:
Kredensial cookie sesi browser Yandex yang disimpan terenkripsi dan opsional di Gateway (dapat diunggah manual atau disimpan setelah operator menyelesaikan SmartCaptcha lewat panel proxy captcha). Default sistem tetap berjalan tanpa login; cookie hanya dipakai sebagai lapis terakhir saat ekstraksi stream HLS terkena SmartCaptcha.
_Avoid_: sesi wajib untuk semua tautan Yandex, penyelesaian captcha otomatis.

## Storage

**Unduhan Storage**:
Salinan file atau folder dari Telegram atau rclone ke folder `/workspace` pada worker yang dipilih, tanpa mengubah file sumber. Folder diunduh rekursif dengan struktur relatif tetap.
_Avoid_: delivery Telegram, download artifact export.

**Link unduhan publik**:
URL per file pada domain worker yang dapat dipakai siapa pun yang memilikinya tanpa login dan tetap berlaku sampai dicabut manual. Link disimpan di halaman Storage; mencabutnya juga menghapus file di path worker terkait.
_Avoid_: deep link Telegram, link sementara.

**Ringkasan folder Storage**:
Jumlah file dan subfolder serta ukuran seluruh file di folder dan semua turunannya. Ukuran ditandai tidak lengkap bila ada ukuran file yang tidak diketahui.
_Avoid_: hitungan isi langsung, total ukuran parsial tanpa penanda.

**Pengelolaan remote rclone**:
Pengaturan file dan folder pada root `rclone_destination` atau remote rclone pilihan di worker: membuat folder, rename, copy, move, Trash, restore, dan hapus permanen pada seluruh backend yang menyediakan API-nya (untuk backend `terabox`, hapus permanen mengosongkan seluruh Recycle Bin akun setelah konfirmasi eksplisit). Operasi batch atau folder rekursif melaporkan hasil per item; benturan tidak menimpa data.
_Avoid_: akses ke remote atau path di luar root yang dikonfigurasi.

**Manajer Konfigurasi Rclone**:
Antarmuka terpusat pada Gateway untuk melihat, menambah, mengubah, menguji koneksi, dan menghapus remote `rclone.conf` (baik lewat form maupun editor INI) dengan nilai rahasia disamarkan, lalu menyinkronkannya otomatis ke worker aktif.
_Avoid_: menyalin file `rclone.conf` manual lewat SSH, mengembalikan nilai rahasia ke UI.

## Telegram

**Pengiriman langsung ke chat**:
Pengiriman file dari folder Workspace worker ke satu chat Telegram pilihan melalui profil TDL terpilih. Tiap file dikirim sebagai dokumen tersendiri; hasilnya tercatat di job, tanpa membuat item katalog Storage.
_Avoid_: upload Storage, artifact Export, entri katalog cloud.

## Resolver

**Bookmarklet Resolver**:
JavaScript bookmark yang disalin operator dan dijalankan pada halaman Safelink yang sedang dibuka. Setiap klik memajukan paling banyak satu tahap; operator mengulanginya setelah halaman berpindah sampai URL akhir ditampilkan dan dapat disalin.
_Avoid_: resolver otomatis seluruh tahap di worker.

**Job Getlink**:
Tugas resolusi tautan latar belakang di Gateway yang meneruskan satu URL target ke layanan Getlink, menampilkan satu baris log terbaru per job saat berjalan, dan menyimpan hasilnya secara terenkripsi per pengguna. Job sukses hanya menyimpan URL tujuan akhir; job gagal atau dibatalkan menyimpan cuplikan log error untuk debug dan dapat dicoba ulang.
_Avoid_: streaming penuh di browser yang memblokir input lain, penyimpanan log panjang untuk job sukses.

## Utility

**Kumpulan kandidat password arsip**:
Password unik yang ditemukan selama pemrosesan arsip dalam satu folder pilihan. Kandidat dicoba ulang hanya pada arsip yang belum berhasil di folder yang sama.
_Avoid_: password bersama lintas folder, password yang ditampilkan di laporan.

**Preview Flatten**:
Simulasi lengkap perubahan susunan folder pilihan sampai tidak ada tindakan lanjutan. Preview menjadi dasar konfirmasi; perubahan pada salah satu folder membatalkan seluruh batch apply.
_Avoid_: daftar tindakan parsial, apply atas preview yang sudah stale.

**Ruang disk Workspace**:
Ukuran total, ruang terpakai, dan sisa ruang kosong pada filesystem tempat folder `/workspace` milik satu Worker berada; dibaca langsung dari Worker saat diminta operator.
_Avoid_: Ringkasan folder Storage, ukuran direktori rekursif.

**Pra-estimasi penghematan video**:
Perkiraan apakah konversi video berpotensi memenuhi target penghematan ukuran sebelum konversi penuh; hasilnya bukan jaminan ukuran akhir.
_Avoid_: jaminan kompresi, pengukuran ukuran hasil.

**Flatten folder**:
Perapian isi direktori dengan menghapus folder kosong dan menaikkan isi folder yang hanya memiliki satu item sampai rencana stabil. Jika nama folder tujuan sudah ada, isinya digabung. File bernama sama dan berukuran sama diganti oleh file masuk; jika ukurannya berbeda, file masuk mendapat suffix unik.
_Avoid_: keluar dari root pilihan, menimpa file berbeda ukuran.

**Job konversi media**:
Job Utility untuk memproses video dan gambar dari folder Workspace terpilih. Activity merangkum jumlah video dan gambar yang berjalan, berhasil, atau gagal serta alasan file dilewati. Sumber dipertahankan jika estimasi penghematan video tidak melewati ambang atau hasil `_recode` sudah tersedia; selain itu sumber dihapus setelah hasil terverifikasi. Pembatalan mempertahankan sumber untuk file aktif dan belum diproses.
_Avoid_: proses konversi shell yang tidak tercatat sebagai job aplikasi.

**Mode CPU**:
Pilihan per **Job konversi media** yang menentukan seberapa besar CPU worker boleh dipakai untuk tahap video; ditetapkan saat job dibuat dan tidak berubah selama job hidup. Nilainya **Mode Hemat** atau **Mode Agresif**.
_Avoid_: safe mode, performance mode, preset (sudah dipakai untuk kecepatan encoder).

**Mode Hemat**:
**Mode CPU** bawaan yang membatasi konversi video agar worker tetap leluasa menjalankan job lain.
_Avoid_: safe mode, mode lambat.

**Mode Agresif**:
**Mode CPU** yang memakai CPU worker sebanyak yang dibutuhkan konversi video. Satu worker hanya menjalankan satu **Job konversi media** Agresif pada satu waktu; job Agresif lain menunggu giliran.
_Avoid_: aggressive mode, mode maksimal, turbo.

**Batch unduhan PikPak**:
Sekumpulan tugas unduhan PikPak pada satu worker yang berasal dari satu kali pengiriman unduhan (`batch_id`), atau pengelompokan fallback per direktori tujuan untuk tugas lama. Di UI, daftar tugas ditampilkan dalam dua fase: **Ringkasan** (progres, hitungan file dan folder, total ukuran, tanda worker, serta kontrol batch) dan **Detail** (pohon folder dan item file untuk satu batch terpilih).
_Avoid_: antrean global lintas worker sebagai satu batch.

## Gateway

**Gateway Normal**:
Mode operasional TME3Bot dengan pengalaman pengelolaan dan pemantauan penuh.
_Avoid_: Gateway Lite.

**Gateway Lite**:
Mode operasional TME3Bot untuk host berkapasitas rendah yang berfokus menerima pekerjaan, mengarahkannya ke worker, dan menyajikan status serta hasil akhirnya. Paket `worker-local`, Aria2, dan tiga helper TTS aktif sebagai satu unit secara default dan dapat dimatikan bersama saat deploy; worker remote tetap dikelola terpisah.
_Avoid_: Gateway Normal.
