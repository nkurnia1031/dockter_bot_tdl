# Historical Production Handoff Notes

## Status handoff

Diperbarui 2026-12-05 (UTC). Verifikasi awal setiap sesi tetap memakai `git status`,
`git log`, dan source aktual. Web memakai SvelteKit 5 + Svelte 5 dengan
adapter-static. Semua 17 route diprerender, `trailingSlash` disetel `always`,
dan fallback `200.html` tetap tersedia untuk static host. Tidak ada Node runtime atau
container Web di production; bundle berada di `/www/wwwroot/ui.utama.naufix.space`.

**Release production aktif (`af537f3265fd`, `main`)**:
- Gateway (`tme3bot-gateway`, termasuk `worker-local`), Web UI statis (`/www/wwwroot/ui.utama.naufix.space`), dan seluruh 5 worker remote (`worker1`–`worker5`) sudah berada di build `af537f3265fd` dan terverifikasi sehat.
- **Autentikasi `/internal/v1/` sekarang mTLS-only (tanpa allowlist IP)**:
  - `/www/server/panel/vhost/nginx/ui.utama.naufix.space.conf` memasang `ssl_client_certificate /www/server/panel/vhost/cert/ui.utama.naufix.space/worker-ca.crt;` dan `ssl_verify_client optional;` (IPv4 & IPv6), serta `if ($ssl_client_verify != SUCCESS) { return 403; }` di `location ^~ /internal/v1/`. Semua aturan `allow <IP>` sudah dihapus sehingga perubahan IP dinamis VPS/EC2 tidak menyebabkan 403 lagi.
  - Private CA (ECDSA P-256) tersimpan di `/etc/tme3bot/mtls-ca/ca.{key,crt}` di Gateway; setiap worker memiliki sertifikat klien unik di `<db_dir>/mtls/client.{crt,key}` (`0644`/`0600`) dengan env `GATEWAY_CLIENT_CERT=/database/mtls/client.crt` dan `GATEWAY_CLIENT_KEY=/database/mtls/client.key` di `.env.worker` (`.env.worker.local` untuk `worker-local`). Jika menambah worker baru, cukup terbitkan sertifikat klien baru dari CA tersebut tanpa menyentuh Nginx.
- **Catatan operasional per node**:
  - `worker1` (`bot.worker1.naufix.space`): Nginx mem-proxy ke `127.0.0.1:8081`; pastikan `WORKER_PORT=8081` tetap ada di `/www/wwwroot/downloads/bot/.env` dan `.env.worker`.
  - `worker5` (`bot.worker5.naufix.space`): sudah dimigrasi ke root volume UEFI/GPT `20 GiB` (`vol-0c80e54cff5c24804`) + volume data terpisah `30 GiB` ext4 (`vol-03ac5ff7417862af4`, label `DOWNLOADS`) di-mount permanen ke `/www/wwwroot/downloads` (`nofail`). Host key SSH terbaru di `/root/.ssh/known_hosts_remote5_confirmed` adalah `SHA256:qT6Ba0CaNDMzLXJPURffXFPjwJvma+Ox4zw9n9VzyXQ`.
  - Akses SSH dari Gateway ke `worker1`, `worker2`, `worker4`, `worker5` memakai key `/root/.ssh/id_ed25519_aapanel_terminal`; `worker3` memakai default `/root/.ssh/id_ed25519`.
- **Fitur terbaru yang sudah live & tiket ditutup**:
  - Migrasi `/data` worker ke `/workspace/tme3bot` dan hasil download ke `/workspace/{berlabel,biasa}` (`8eb0cb2`).
  - Optimasi Job Monitor (`ETag`/`304`, multi-`kind`, `view=summary`, store bersama) & Global Export Toast di `Shell.svelte` (`#172`–`#176`, `6555219`/`b139ce3`).
  - Rekonsiliasi aktif-job otoritatif: Gateway otomatis membatalkan (`cancelled`) job stale yang terkonfirmasi absen di worker (`74ec6e7`).
  - **Mode CPU (`Hemat` / `Agresif`)** per **Job konversi media** (`#177`–`#180`, `ff59f6b`/`5586919`): default `Hemat`, `Agresif` memakai penuh CPU di semua tahap video dengan batas maks 1 job Agresif per worker, peringatan UI, dan badge `Hemat`/`Agresif`.
  - Dukungan mTLS client cert di HTTP client worker (`9c7dee0`/`af537f3`).

Gateway Full production diakses lewat SSH domain `aapanel.naufix.space` pada
port 22. SSH config lokal yang terverifikasi mengarah ke domain ini dengan
host-key checking ketat; fingerprint ED25519 yang tercatat pada 2026-11-30
adalah `SHA256:JaqGPLNPqD4J3Bow13VyuERErOUnuj78yLumDpj0iSI`. Sebelum operasi
Gateway, pastikan `ssh -G aapanel.naufix.space` menampilkan `hostname
aapanel.naufix.space` dan `stricthostkeychecking true`, lalu pastikan hostname
remote adalah `instance-20260718-2151`. Jalankan SSH langsung ke domain itu
dengan konfigurasi lokal yang sudah ada. Catatan migrasi Gateway Lite lama di
`.scratch/gateway-remote2-migration/` sudah usang dan bukan sumber instruksi
operasional. Domain HTTP aaPanel tetap `aapanel.naufix.space:7800`; Web UI dan
Gateway API memakai `ui.utama.naufix.space`.

Ticket #167 menetapkan identitas worker `bot.worker1.naufix.space`,
`bot.worker2.naufix.space`, `bot.worker3.naufix.space`, dan
`bot.utama.naufix.space`. Worker3 API tetap melewati tunnel
`worker3-api.naufix.space`; registry identity dan `BACKUP_NODE_NAME` worker3
tetap `bot.worker3.naufix.space`, sedangkan URL API memakai domain tunnel.
Worker-local memakai HTTPS di `bot.utama.naufix.space`. Perbaikan allowlist
Nginx callback worker-local sudah diterapkan. Allowlist callback internal
Gateway berada di `/www/server/panel/vhost/nginx/ui.utama.naufix.space.conf`;
requests worker tetap memakai HTTPS ke domain Gateway, sementara Nginx
membatasi sumber jaringan. Pada 2026-12-01 worker4/5 awalnya menerima HTTP 403
karena sumbernya belum masuk allowlist. Setelah aturan diperbarui,
`nginx -t` dan reload berhasil, dan kedua worker mendapat HTTP 200 dari state
API Gateway. Saat VPS berpindah, periksa kembali allowlist sumber tersebut;
jangan mengganti URL koneksi domain dengan alamat IP.
Pada tanggal yang sama, worker3 juga menerima HTTP 403: koneksinya tetap menuju
`ui.utama.naufix.space`, tetapi Nginx melihat alamat egress aktual yang berbeda
dari A record `bot.worker3.naufix.space`. Allowlist Gateway ditambah untuk
egress aktual tersebut; `nginx -t`, reload, dan pembacaan state API worker3
berhasil, dengan 14 source terbaca. Saat diagnosis, gunakan alamat sumber dari
log Nginx/worker, bukan asumsi bahwa alamat itu sama dengan DNS A.

Ticket #167–#171 dan parent #166 sudah ditutup. Worker1, Worker2, Worker3,
worker-local, worker4, dan worker5 terdaftar dengan identitas FQDN kanonis.
Worker3 API tetap memakai URL tunnel `worker3-api.naufix.space`. Worker4/5
memakai `https://bot.worker4.naufix.space` dan
`https://bot.worker5.naufix.space`; keduanya kini `enabled=true` setelah
verifikasi. Tidak ada job aktif pada worker4/5 saat admission diaktifkan.
Endpoint `/healthz` melalui HTTPS memberi HTTP 200.

Distribusi Vault profil `default` revision aktif ke worker4 dan worker5
berhasil dengan target eksplisit hanya dua FQDN tersebut. Percobaan unduh
arsip Telegram pada worker baru gagal karena belum ada sesi lokal; fallback
HTTPS terenkripsi berhasil memvalidasi dan memasang bundle. Inventaris kedua
worker menunjukkan identity, sesi Download (`root`), sesi Export (`user1`),
dan lane Upload siap. `tdl-diagnostics` lulus untuk kedua sesi dan identity
cocok dengan metadata profil. `state.json` tetap kanonis di Gateway; worker
membacanya melalui `https://ui.utama.naufix.space`.

Workspace worker3 sudah disalin ke worker4/5 melalui SSH domain. Dry-run
checksum akhir tidak menemukan perubahan; inventaris sumber berisi 3.315
entry dan 62.890.088 byte. Folder `kasm-vps-recovery`, `downloads`, dan root
profil `/www/wwwroot/downloads/HasilConvert/bot/akultan` dikecualikan; staging
sementara sudah dihapus. Sumber worker3 dipertahankan.

Worker4 mempertahankan Nginx aktif. Worker5 mempertahankan proses LiteSpeed
yang mendengarkan port 80 serta Caddy pada port 443; API worker melalui HTTPS
sehat. Unit systemd LiteSpeed melaporkan `inactive` meskipun proses dan
listener tetap ada; root vhost HTTP mengembalikan 404. Jangan restart atau
mengganti pengelola LiteSpeed hanya untuk mengubah status unit tanpa
memastikan cara aaPanel mengelolanya. aaPanel tetap merespons pada port 7800.

CI untuk source `adffe81` (`fix: tune Google Drive rclone uploads and classify HTTP 429 rate limits`) lulus
dan image Gateway/Worker tag `adffe81cf388` sudah dideploy ke Gateway
(`tme3bot-gateway`, termasuk `worker-local`) serta seluruh lima worker remote
kanonis (`worker1`–`worker5`). Perbaikan tersebut menambahkan tuning laju dan
chunk aman 1 GB RAM khusus backend `drive` (`--transfers 1`, `--checkers 2`,
`--drive-chunk-size 64M`, `--tpslimit 2`, `--tpslimit-burst 2`,
`--drive-pacer-min-sleep 100ms`, `--no-update-dir-modtime`, `--retries 2`,
`--retries-sleep 30s`, `--low-level-retries 5`, dengan override env var
`RCLONE_DRIVE_*` tervalidasi) serta klasifikasi `RCLONE_RATE_LIMITED` untuk
`HTTP 429` agar tidak dianggap kerusakan kredensial (`RCLONE_ACCESS_FAILED`).
Web release dari fitur target selektif tetap berada di
`/www/wwwroot/ui.utama.naufix.space`.

Konfigurasi Rclone untuk Quick Mode/storage pada worker4 dan worker5 sudah
disinkronkan dari container worker3 dengan permission root-only `0600`.
Layanan background host yang tidak dipakai (`site_total`,
`postfix-mta-sts-resolver`, `sendmail` beserta cron-nya, `tor@default` host
worker2, `ModemManager`, `fwupd`, `udisks2`) sudah dinonaktifkan sambil
mempertahankan aaPanel (`btpanel`), reverse proxy (`nginx`/`caddy`), dan
container Docker. Verifikasi scan profil akhir menunjukkan seluruh 102/102 sel
`ready` (0 merah), dan seluruh 8 endpoint HTTPS Gateway serta worker memberi
HTTP 200 dengan TLS valid.

Kasm Workspaces 1.19.0 (`arm64`) pada Gateway juga sudah diekspos lewat
`https://apps2.naufix.space` (DNS-only Cloudflare, sertifikat Let's Encrypt,
vhost Nginx WebSocket ke `127.0.0.1:5801`, dan Kasm `default` zone
`proxy_port=0`). Workspace terpasang (`Brave`, `Telegram`, `Tor-Browser`)
seluruhnya native `arm64`, dan binary `tor-browser` pada profil persisten
`/www/wwwroot/profil/tor/admin@kasm.local/tor-browser/tor-browser/` sudah
diganti ke binary `aarch64` dengan data profil tetap dipertahankan.

Trusted Device Gateway sudah disetujui dan sesi browser lokal tersedia; jangan
meminta enrollment atau persetujuan ulang. Playwright Python belum tersedia
di host ini, jadi runner `trusted_device_browser` belum bisa membuka Chromium.
Script same-origin sementara dipakai untuk API selama handoff ini dan tidak
disimpan ke repo. Untuk sesi berikutnya, pasang Playwright Python lalu gunakan
helper `tools.trusted_device_browser.open_trusted_context()`; jangan menyalin
cookie atau storage state ke log/chat.

Worker `worker3-api` memakai host domain `bot.worker3.naufix.space` dan Compose
project `tme3bot-worker-utama`. Dari Gateway gunakan SSH alias lokal `worker3`
(dengan port non-standar yang sudah dikonfigurasi di SSH config lokal) dan
host-key checking ketat. Registry dan route Gateway memakai nama FQDN kanonis
dari ticket #167, tanpa alias lama.

GitHub Actions memakai `pnpm check`, `pnpm test`, dan `pnpm build` untuk Svelte,
lalu mem-publish bundle static `web-latest`. Verifikasi rollback terakhir:
`pnpm check` tanpa error/warning, 139 tes dari 29 file lulus, build static
berhasil, seluruh 17 route memiliki entry langsung dan `200.html` tersedia;
11 tes `tests.test_container` juga lulus. Deploy bundle memakai
`python3 run.py deploy web` dari root gateway.

Jika task menyentuh Docker image, gunakan builder lokal yang memiliki base
image `tme3bot-base:py310-tdl0203`; jangan build di VPS 1 GB.

