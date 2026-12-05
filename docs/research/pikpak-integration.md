# PikPak API, Authentication, File Explorer & `aria2c` Integration Research

Primary-source investigation conducted on 2026-12-05 against the four user-specified GitHub repositories plus `NihilDigit/pikpak-kotlin` (the first-party Kotlin Multiplatform SDK that implements all PikPak protocol logic for `NihilDigit/piko`).

## Inspected Primary Sources

| Repository | Branch / Commit SHA | Role in Investigation |
| :--- | :--- | :--- |
| `https://github.com/NihilDigit/piko` | `main` @ `aacdd58171a5b574a921da1e5802c2518e049099` | Multiplatform PikPak client (`README.en.md`, `AGENTS.md`, `PikoClientManager.kt`, `PikoSessionStore.kt`, `FolderDownload.kt`, `DownloadTaskExecutor.kt`) |
| `https://github.com/NihilDigit/pikpak-kotlin` | `main` @ `ee34b57a593cfc80c138c9314db230bb9c755c04` | Piko's protocol SDK (`io.github.nihildigit:pikpak-kotlin:3.2.0` declared in `NihilDigit/piko@aacdd58:gradle/libs.versions.toml#L27,#L70` and `AGENTS.md#L54-L60`): auth, RFC 8628 device flow, captcha salt signing, rate limiting, file/folder/user/quota endpoints, signed CDN transport & empirical connection limits |
| `https://github.com/52funny/pikpakcli` | `master` @ `560f263661fc55e40e508fe8e0d4b151c855dcbd` | Go CLI for PikPak (`internal/api/pikpak.go`, `session.go`, `refresh_token.go`, `captcha_token.go`, `file.go`, `folder.go`, `download.go`, `quota.go`, `cli/download/download.go`) |
| `https://github.com/digbug82/PikPak_Enhancement_Master` | `main` @ `024b31b30e4c797258957862eb64fc2fa364bda9` | Userscript running directly inside `https://mypikpak.com/drive/*` (`PikPak_Enhancement_Master.user.js`, `PikPak_Magnet_Companion/companion.js`): official Web SPA `localStorage` credential/captcha layout, recursive folder link hydration, captcha recovery coordination, and `aria2.addUri` JSON-RPC integration |
| `https://github.com/tonyflux/pkp` | `main` @ `dcd0868007cf4cb96a7f2f7acd8b1730ab5e8475` | Go + Vue desktop/daemon client (`internal/drive/auth.go`, `auth_device.go`, `captcha.go`, `profile.go`, `client.go`, `files.go`, `account.go`, `integrations.go`, `internal/services/accounts.go`, `signin_qr.go`, `downloads.go`, `internal/download/fetch.go`, `queue.go`) |

---

## Executive Summary & Critical Gotchas

1. **A `# Netscape HTTP Cookie File` (`cookies.txt`) from `mypikpak.com` CANNOT authenticate PikPak's API**:
   - **None** of the four repositories (`piko`, `pikpakcli`, `PikPak_Enhancement_Master`, `pkp`) parse `# Netscape HTTP Cookie File` or send `Cookie:` headers to `user.mypikpak.com` or `api-drive.mypikpak.com`. `pkp` explicitly sets `client.Jar = nil` (`tonyflux/pkp@dcd0868:internal/drive/auth_device.go#L134-L150`).
   - Direct inspection of `digbug82/PikPak_Enhancement_Master` (which executes inside `https://mypikpak.com/drive/*`) proves that PikPak's official Web SPA stores **all** credentials in `window.localStorage` — **not** HTTP cookies (`PikPak_Enhancement_Master.user.js#L1235-L1250`, `#L9156-L9171`, `#L9340-L9387`):
     - `localStorage["credentials_<client_id>"]` (e.g. `credentials_YUMx5nI8ZU8Ap8pm`): `{ "token_type": "Bearer", "access_token": "<JWT>", "refresh_token": "<token>", "expires_in": 7200, "sub": "<user_id>" }`
     - `localStorage["deviceid"]`: 32-char hex device identifier sent as `x-device-id`
     - `localStorage["captcha_<client_id>"]` / `pk_captured_captcha`: `{ "captcha_token": "..." }` sent as `x-captcha-token`
   - Any cookies exported from `mypikpak.com` in Netscape `cookies.txt` format (analytics/Cloudflare/regional gate cookies) contain **zero** OAuth tokens and receive `HTTP 401` on `api-drive.mypikpak.com`.
   - **What works instead for browser-session / multi-account onboarding**:
     1. **RFC 8628 Browser / QR Device Login (Recommended primary flow — works with Google OAuth & passwordless accounts without DevTools)**: Server calls `POST https://user.mypikpak.com/v1/auth/device/code` (`client_id: "YNxT9w7GMdWvEOKa"`, `scope: "user pan offline"` or web `client_id: "YUMx5nI8ZU8Ap8pm"`, `scope: "user"`), renders a 1-click verification link (`https://mypikpak.com/drive/qr-login?...`) that the user opens in their already-logged-in browser, and polls `POST https://user.mypikpak.com/v1/auth/token` until `access_token` + `refresh_token` are issued (`NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/internal/AuthApi.kt#L215-L370`; `tonyflux/pkp@dcd0868:internal/drive/auth_device.go#L33-L132`).
     2. **`localStorage` JSON / Session Bundle / Token Import**: Accepting a pasted/uploaded JSON snippet exported from `mypikpak.com` `localStorage` (`credentials_*` + `deviceid`) or `{ "access_token", "refresh_token", "device_id", "client_id" }` (supported in `piko` via `loginWithToken` and `pkp` via `TokenManager.Seed` / PAT). If a user uploads a `# Netscape HTTP Cookie File`, the backend/UI should reject it with a clear explanation and offer 1-click Browser Device Login or `localStorage` JSON import.
     3. **Email/Phone + Password (`grant_type: "password"`)**: Supported by `piko`, `pikpakcli`, and `pkp`, subject to `captcha/init` risk-control checks (may return an interactive verification `url`) and unusable for Google-only accounts (`password == ""`).
2. **Client-Profile Binding on `refresh_token` and `captcha_sign`**:
   - Tokens minted by the **Web** client (`client_id = "YUMx5nI8ZU8Ap8pm"`, no `client_secret`, `package_name = "mypikpak.com"`, `client_version = "2.0.0"`, 15-salt MD5 cascade) **must** be refreshed and captcha-signed with the Web profile, whereas tokens minted by the **Android** client (`client_id = "YNxT9w7GMdWvEOKa"`, `client_secret = "dbw2OtmVEeuUvIptb1Coyg"`, `package_name = "com.pikcloud.pikpak"`, `client_version = "1.21.0"`, 9-salt MD5 cascade) **must** use the Android profile (`tonyflux/pkp@dcd0868:internal/drive/profile.go#L50-L100`; `internal/services/accounts.go#L725-L743`).
3. **`refresh_token` Rotation & Definitive Rejection (`4126`)**:
   - Every `POST https://user.mypikpak.com/v1/auth/token` (`grant_type: "refresh_token"`) **rotates and invalidates** the previous `refresh_token` (`tonyflux/pkp@dcd0868:internal/drive/auth.go#L427-L430,#L651-L674`). Refresh must execute under a **per-account mutex / file lock** with atomic write-rename persistence. Only invalidate an account session on definitive rejection (`error_code == 4126` / `refresh_token_invalid` / `invalid_grant` / `HTTP 401`), **never** on `429`, `5xx`, or transient network errors (`NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/internal/AuthApi.kt#L53-L60,#L640-L646`).
4. **Short-Lived Signed CDN URLs & Lazy Just-In-Time Resolution**:
   - `GET /drive/v1/files` (folder listing) does **not** return usable download links; links must be minted via `GET /drive/v1/files/{id}?usage=FETCH` (or `files:batchGet`).
   - Signed CDN URLs (`dl-*.mypikpak.com/download/?...&expire=<epoch>&sign=...`) expire after a short window (official client renews 10 minutes before `expire`; past `expire`, CDN returns empty-body `HTTP 403`). **Never** resolve hundreds of URLs upfront and dump them all into an `aria2c` queue that takes hours to drain — walk the folder tree first to collect `(file_id, relative_path, size)` metadata, then mint fresh signed URLs **just-in-time** right before dispatching bounded concurrent downloads to `aria2c`, re-minting on `HTTP 403` (`NihilDigit/piko@aacdd58:shared/src/commonMain/kotlin/dev/piko/shared/download/DownloadTaskExecutor.kt#L293-L333`; `tonyflux/pkp@dcd0868:internal/download/fetch.go#L96,#L215-L246,#L498-L499`).
5. **Empirical PikPak CDN Connection Ceilings (`HTTP 503` XOS 207 / 208) & CDN Header Rules**:
   - PikPak CDN enforces **at most 8 concurrent connections per signed URL** (9th connection -> `HTTP 503`, XOS error `207`) and **at most 20 concurrent connections per account across all files** (`16` safe budget; >20 -> `HTTP 503`, XOS error `208` or dropped TLS handshakes) (`NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/PikPakClient.kt#L684-L731`; `tonyflux/pkp@dcd0868:internal/download/queue.go#L42-L50`).
   - Therefore `aria2c` **must** cap `split <= 8` and `max-connection-per-server <= 8`, with `active_files_per_account * split <= 16` (e.g. `2` concurrent files * `split=8`, or `4` concurrent files * `split=4`).
   - **Never** forward `Authorization`, `X-Captcha-Token`, or `Accept: application/json` headers to `dl-*.mypikpak.com` CDN URLs (auth headers are rejected and `Accept: application/json` triggers `HTTP 406`: `NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/internal/HttpEngine.kt#L206-L209,#L375-L377`).
   - **0-byte files** (`size == 0`) should be created directly on disk rather than pushed to `aria2.addUri` (`digbug82/PikPak_Enhancement_Master@024b31b:PikPak_Enhancement_Master.user.js#L504,#L11898-L11904,#L64769-L64779`).

---

## 1. Cookie vs Token Authentication, Session Persistence & `x-captcha-token`

### 1.1 Browser Cookies vs `localStorage` on `mypikpak.com`

| Question | Verified Finding | Primary Source Citations |
| :--- | :--- | :--- |
| Do `piko`, `pikpakcli`, `PikPak_Enhancement_Master`, or `pkp` support `# Netscape HTTP Cookie File`? | **No.** Zero files across all five repositories parse Netscape `cookies.txt` or send `Cookie` headers to PikPak endpoints. `pkp` explicitly disables `http.CookieJar` (`Jar: nil`). | `tonyflux/pkp@dcd0868:internal/drive/auth_device.go#L134-L150`; `NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/Session.kt#L17-L56`; `52funny/pikpakcli@560f263:internal/api/session.go#L18-L25` |
| How does `https://mypikpak.com` store web sessions in the browser? | Strictly in **`window.localStorage`** on origin `https://mypikpak.com`, **not** cookies:<ul><li>`credentials_<client_id>` (matched via `key.startsWith('credentials')`): JSON `{ "token_type": "Bearer", "access_token": "<JWT>", "refresh_token": "<token>", "expires_in": 7200, "sub": "<user_id>" }`</li><li>`deviceid`: string device identifier</li><li>`captcha_<client_id>` (or userscript cache `pk_captured_captcha`): JSON `{ "captcha_token": "...", ... }`</li></ul> | `digbug82/PikPak_Enhancement_Master@024b31b:PikPak_Enhancement_Master.user.js#L1235-L1250`, `#L9156-L9171`, `#L9340-L9387` |
| Which headers are required on `api-drive.mypikpak.com` and `user.mypikpak.com`? | <ul><li>`Authorization: Bearer <access_token>` (required on all authenticated endpoints)</li><li>`X-Device-Id` / `x-device-id`: 32-char lowercase hex device ID (consistent across auth, captcha, and drive calls)</li><li>`X-Client-Id`: `<client_id>` (`YNxT9w7GMdWvEOKa` or `YUMx5nI8ZU8Ap8pm`)</li><li>`X-Client-Version`: `1.21.0` (Android) or `2.0.0` (Web)</li><li>`X-Captcha-Token` / `x-captcha-token`: required whenever `POST /v1/shield/captcha/init` has issued a token or an endpoint challenges with `HTTP 400`, `error_code: 9`, `error: "captcha_invalid"`</li></ul> | `NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/internal/HttpEngine.kt#L358-L378`; `tonyflux/pkp@dcd0868:internal/drive/profile.go#L27-L40`; `internal/drive/client.go#L211-L225`; `52funny/pikpakcli@560f263:internal/api/pikpak.go#L179-L202`; `digbug82/PikPak_Enhancement_Master@024b31b:PikPak_Enhancement_Master.user.js#L9380` |

Because `api-drive.mypikpak.com` and `user.mypikpak.com` are cross-origin API hosts that authenticate exclusively via `Authorization: Bearer <access_token>` + `X-Device-Id` + `X-Captcha-Token`, a browser `# Netscape HTTP Cookie File` exported from `mypikpak.com` contains **none** of those credentials.

### 1.2 Supported First-Party Login & Session Onboarding Flows

> [!IMPORTANT]
> **Why First-Party (`YNxT9w7GMdWvEOKa` / `YUMx5nI8ZU8Ap8pm`) Must Be Used Instead of Third-Party Connected Apps (`/api/v1`)**:
> PikPak's public "Connected Apps" OAuth API (`/api/v1`) restricts accounts to **25% of their monthly transfer quota**, whereas first-party Android/Web clients (`api-drive.mypikpak.com` + `user.mypikpak.com`) receive **100% transfer quota** (`NihilDigit/piko@aacdd58:AGENTS.md#L142`; `NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/TransferQuotaEndpoint.kt#L58-L67`).

#### Flow A: RFC 8628 Browser / QR Device Login (Best UX for Web/Multi-Account & Google OAuth Users)

Both `NihilDigit/piko` (`pikpak-kotlin`) and `tonyflux/pkp` implement RFC 8628 Device Authorization so a user who is **already logged into `mypikpak.com` in their browser** (including via Google Sign-In with no PikPak password) can authorize the server in one click without extracting DevTools tokens:

1. **Request Device Code**:
   - `POST https://user.mypikpak.com/v1/auth/device/code`
   - Headers: `Content-Type: application/json`, `X-Client-Id: <client_id>`, `X-Device-Id: <device_id>`, `User-Agent: <profile_ua>`
   - Body (Android first-party profile in `pikpak-kotlin`):
     ```json
     {
       "client_id": "YNxT9w7GMdWvEOKa",
       "scope": "user pan offline"
     }
     ```
     *(Alternatively, `pkp` uses Web profile `{"client_id": "YUMx5nI8ZU8Ap8pm", "scope": "user"}` which also returns `verification_uri_complete` directly: `tonyflux/pkp@dcd0868:internal/drive/auth_device.go#L33-L62`.)*
   - Response (`DeviceLoginChallenge`):
     ```json
     {
       "user_code": "ABCD-EFGH",
       "device_code": "<opaque_device_code>",
       "verification_uri": "https://mypikpak.com/drive/qr-login",
       "verification_uri_complete": "https://mypikpak.com/drive/qr-login?...",
       "expires_in": 300,
       "interval": 5
     }
     ```
   - Verification URL construction when using Android `YNxT9w7GMdWvEOKa` (`NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/AuthClientProfile.kt#L128-L162`, `internal/AuthApi.kt#L215-L267`):
     - Standard web browser URL: `https://mypikpak.com/drive/qr-login?client_id=YNxT9w7GMdWvEOKa&scope=user%20pan%20offline&user_code=<USER_CODE>&platform=Piko`
     - Direct Google OAuth jump URL (note **double** RFC 3986 percent-encoding of `origin` because PikPak's `/auth` SPA decodes query params once on mount and once on redirect!): `https://mypikpak.com/auth?type=google&init=1&origin=<rfc3986Encode(rfc3986Encode(qrWebUrl))>` (`AuthClientProfile.kt#L144-L162`).
2. **Poll for Token**:
   - `POST https://user.mypikpak.com/v1/auth/token` every `interval` seconds (default `5s`):
     ```json
     {
       "client_id": "YNxT9w7GMdWvEOKa",
       "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
       "device_code": "<opaque_device_code>"
     }
     ```
   - Note: `client_secret` is **not** required on `device_code` polling (`AuthApi.kt#L313-L320`; `auth_device.go#L80-L89`).
   - Pending states (`authorization_pending` / `error_code == 4129`, `slow_down` -> add `+5s` to poll interval) continue polling; terminal rejections (`expired_token` / `4128`, `access_denied` / `4130`) abort (`AuthApi.kt#L295-L370`; `auth_device.go#L97-L131`).
   - Success returns `{ "token_type": "Bearer", "access_token": "<JWT>", "refresh_token": "<token>", "expires_in": 7200, "sub": "<user_id>" }`.

#### Flow B: `localStorage` JSON / Session Token Import

Both `piko` (`PikoClientManager.kt#L627-L673` `loginWithToken`) and `pkp` (`internal/drive/auth.go#L321-L349` `TokenManager.Seed`) support seeding an account directly from tokens. To support users importing browser state from `https://mypikpak.com`, an uploader/textarea can accept:
1. Raw `mypikpak.com` `localStorage` JSON value of `credentials_YUMx5nI8ZU8Ap8pm` (optionally paired with `deviceid`), or a full `JSON.stringify(localStorage)` dump from DevTools Console:
   - Extract key starting with `credentials_` -> extract `access_token`, `refresh_token`, `sub`, and infer `client_id` from the suffix after `credentials_` (defaulting to `YUMx5nI8ZU8Ap8pm` for web dumps).
   - Extract `localStorage.deviceid` -> `device_id` (32-char lowercase hex; generate random 16-byte hex if absent: `NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/internal/AuthApi.kt#L649-L652`).
2. Or a normalized JSON file `{ "access_token": "...", "refresh_token": "...", "device_id": "...", "client_id": "YNxT9w7GMdWvEOKa" | "YUMx5nI8ZU8Ap8pm" }`.

*(Note: `pkp` also supports PikPak Personal Access Tokens minted via `POST https://user.mypikpak.com/v1/user/pat`, lifetime 30–365 days, max 20 tokens per account — `tonyflux/pkp@dcd0868:internal/drive/integrations.go#L193-L238`, `frontend/src/components/TokenForm.vue#L17-L36` — though PATs carry no `refresh_token` and lack permanent-delete scope.)*

#### Flow C: Username / Email / Phone + Password (`signin`)

1. Initialize pre-login shield captcha (`NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/internal/AuthApi.kt#L574-L591`; `52funny/pikpakcli@560f263:internal/api/pikpak.go#L95-L129`; `tonyflux/pkp@dcd0868:internal/drive/captcha.go#L139-L176`):
   - `POST https://user.mypikpak.com/v1/shield/captcha/init`
   - Body:
     ```json
     {
       "client_id": "YNxT9w7GMdWvEOKa",
       "action": "POST:https://user.mypikpak.com/v1/auth/signin",
       "device_id": "<32_hex_device_id>",
       "captcha_token": "",
       "meta": {
         "email": "<user@example.com>"
       }
     }
     ```
     *(Meta key depends on login format: `"email"` if matching email regex, `"phone_number"` if numeric/phone, otherwise `"username"`: `52funny/pikpakcli@560f263:internal/api/pikpak.go#L103-L114`; `tonyflux/pkp@dcd0868:internal/drive/captcha.go#L217-L231`.)*
   - If response contains a non-empty `"url"`, PikPak requires interactive human slider/Turnstile verification at that URL before issuing `"captcha_token"` (`tonyflux/pkp@dcd0868:internal/drive/captcha.go#L169-L210`).
2. Exchange credentials (`AuthApi.kt#L156-L164`; `pikpak.go#L131-L161`; `auth.go#L602-L635`):
   - `POST https://user.mypikpak.com/v1/auth/signin?client_id=YNxT9w7GMdWvEOKa`
   - Headers: `X-Client-Id: YNxT9w7GMdWvEOKa`, `X-Device-Id: <device_id>`, `X-Captcha-Token: <captcha_token>`
   - Body:
     ```json
     {
       "client_id": "YNxT9w7GMdWvEOKa",
       "client_secret": "dbw2OtmVEeuUvIptb1Coyg",
       "grant_type": "password",
       "username": "<login>",
       "password": "<password>",
       "captcha_token": "<captcha_token>"
     }
     ```

---

### 1.3 Session Persistence & `refresh_token` Lifecycle

- **JWT Expiry Inspection & Proactive Skew**:
  - `access_token` is a standard 3-part JWT whose middle base64url segment contains `"exp"` (Unix seconds) and `"sub"` (`user_id`), typically valid for `expires_in = 7200` seconds (2 hours) (`digbug82/PikPak_Enhancement_Master@024b31b:PikPak_Enhancement_Master.user.js#L1270-L1283`; `tonyflux/pkp@dcd0868:internal/drive/auth.go#L549-L579`).
  - Clients refresh proactively before expiry: `SESSION_EXPIRY_SKEW_SEC = 300`s (5 min) in `pikpak-kotlin` (`AuthApi.kt#L44,#L614`) and `pikpakcli` (`internal/api/session.go#L16,#L41`), or `60s` in `pkp` (`internal/drive/auth.go#L22,#L70`).
- **Token Refresh Request**:
  - `POST https://user.mypikpak.com/v1/auth/token` (or `?client_id=<client_id>`)
  - Headers: `Content-Type: application/json`, `Accept: application/json`, `X-Client-Id: <client_id>`, `X-Device-Id: <device_id>`, `User-Agent: <profile_ua>` (`pikpakcli` uses `User-Agent: Mozilla/5.0 ...` or profile UA; `pikpak-kotlin` & `pkp` use the profile's headers).
  - Body (`NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/internal/AuthApi.kt#L184-L213`; `52funny/pikpakcli@560f263:internal/api/refresh_token.go#L12-L47`; `tonyflux/pkp@dcd0868:internal/drive/auth.go#L637-L649`):
    ```json
    {
      "client_id": "YNxT9w7GMdWvEOKa",
      "client_secret": "dbw2OtmVEeuUvIptb1Coyg",
      "grant_type": "refresh_token",
      "refresh_token": "<current_refresh_token>"
    }
    ```
    *(When refreshing a Web-minted session where `client_id == "YUMx5nI8ZU8Ap8pm"`, omit `client_secret` / leave empty: `tonyflux/pkp@dcd0868:internal/drive/profile.go#L77-L81`, `auth.go#L639-L645`.)*
- **Single-Flight Lock & Rotation Persistence**:
  - The token endpoint returns a **new** `access_token` **and a rotated `refresh_token`**, retiring the previous `refresh_token` (`tonyflux/pkp@dcd0868:internal/drive/auth.go#L427-L430,#L651-L674`; `NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/internal/AuthApi.kt#L605-L606`).
  - Concurrent workers sharing an account **must** serialize refresh behind an in-process mutex + cross-process file lock (`0600` temp file + `fsync` + atomic `rename`: `tonyflux/pkp@dcd0868:internal/drive/auth.go#L120-L190,#L249-L296`). Before calling `/v1/auth/token`, re-read disk/memory under lock in case another worker just rotated the token!
- **Reactive Refresh on Mid-Flight `401` / Expired OIDC Token**:
  - If `api-drive.mypikpak.com` returns `HTTP 401` (or `HTTP 403` with `error_code == 16` / `"token is expired"` — `PikPak_Enhancement_Master.user.js#L1285-L1293,#L9389-L9396`), compare the rejected `access_token` against the current stored `access_token`, refresh once under lock, and retry the request once (`NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/internal/HttpEngine.kt#L108-L116`; `tonyflux/pkp@dcd0868:internal/drive/client.go#L265-L273`).
- **When Is a Session Definitively Invalid vs Transiently Failing?**:
  - Mark the account `needs_reauth` / clear tokens **only** when `/v1/auth/token` rejects the refresh token with (`AuthApi.kt#L53-L60,#L179-L205,#L640-L646`; `PikPakError.kt#L137`; `pkp/internal/drive/auth.go#L39,#L463-L478,#L717-L725`):
    - `error_code == 4126` (`ERROR_REFRESH_TOKEN_INVALID`)
    - `error` in `{"refresh_token_invalid", "invalid_grant", "invalid_token", "token_expired", "expired_token", "unauthenticated"}`
    - `HTTP 401` from `/v1/auth/token`
  - **Preserve** the stored `refresh_token` across `HTTP 429`, `5xx`, DNS failures, or timeouts so temporary outages never destroy persistent multi-account logins.

---

### 1.4 `x-captcha-token` Signing Algorithm (`POST /v1/shield/captcha/init`)

#### When to Trigger Captcha Init
- **Do not** call `captcha/init` before every Drive API request; cache `captcha_token` per account in memory/session (`expires_in` is ~`300` seconds: `PikPak_Enhancement_Master.user.js#L1359`, `pkp/internal/drive/captcha.go#L28`).
- Refresh `captcha_token` lazily whenever an authenticated request returns **all** of (`NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/PikPakError.kt#L34-L43`; `tonyflux/pkp@dcd0868:internal/drive/errors.go#L76-L86`):
  - `HTTP 400` (or PikPak JSON error body)
  - `error_code == 9`
  - `error` starts with `"captcha"` (specifically `"captcha_invalid"` or `"captcha_required"`).

> [!WARNING]
> **Critical `error_code == 9` Gotcha**: PikPak reuses `error_code == 9` for **non-captcha** domain errors such as `error: "file_in_recycle_bin"` (when calling `GET /drive/v1/files/{id}` on a trashed file) and `error: "file_move_or_copy_to_cur"`! Checking `error_code == 9` without checking `error.startswith("captcha")` causes infinite captcha retry loops (`PikPakError.kt#L34-L43`; `pkp/internal/drive/errors.go#L76-L86`).

#### Exact MD5 Salt-Cascade Algorithm (`captcha_sign`)
Verified identically across `NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/internal/AuthApi.kt#L557-L567`, `52funny/pikpakcli@560f263:internal/api/captcha_token.go#L66-L75`, and `tonyflux/pkp@dcd0868:internal/drive/captcha.go#L180-L188`:

```python
import hashlib
import time

def compute_captcha_sign(
    client_id: str,
    client_version: str,
    package_name: str,
    device_id: str,
    salts: list[str],
    timestamp_ms: str | None = None,
) -> tuple[str, str]:
    ts = timestamp_ms or str(int(time.time() * 1000))
    digest = f"{client_id}{client_version}{package_name}{device_id}{ts}"
    for salt in salts:
        digest = hashlib.md5((digest + salt).encode("utf-8")).hexdigest()
    return f"1.{digest}", ts
```

#### Client Profiles & Exact Salt Tables (`pkp/internal/drive/profile.go#L50-L100`; `pikpak-kotlin/PikPakConstants.kt#L4-L30`; `pikpakcli/internal/api/constants.go#L1-L7`, `captcha_token.go#L13-L25`)

1. **Android Profile (`YNxT9w7GMdWvEOKa`)**:
   - `client_id`: `"YNxT9w7GMdWvEOKa"`
   - `client_secret`: `"dbw2OtmVEeuUvIptb1Coyg"`
   - `package_name`: `"com.pikcloud.pikpak"`
   - `client_version`: `"1.21.0"`
   - `client_version_code`: `"10083"` (`X-Client-Version-Code: 10083`)
   - `User-Agent`: `"ANDROID-com.pikcloud.pikpak/1.21.0"`
   - `salts` (9 ordered entries — note index 0 is empty string `""`):
     ```json
     [
       "",
       "E32cSkYXC2bciKJGxRsE8ZgwmH/YwkvpD6/O9guSOa2irCwciH4xPHaH",
       "QtqgfMgHP2TFl",
       "zOKgHT56L7nIzFzDpUGhpWFrgP53m3G6ML",
       "S",
       "THxpsktzfFXizUv7DK1y/N7NZ1WhayViluBEvAJJ8bA1Wr6",
       "y9PXH3xGUhG/zQI8CaapRw2LhldCaFM9CRlKpZXJvj+pifu",
       "+RaaG7T8FRTI4cP019N5y9ofLyHE9ySFUr",
       "6Pf1l8UTeuzYldGtb/d"
     ]
     ```

2. **Web Profile (`YUMx5nI8ZU8Ap8pm`)** (required when using tokens imported from `mypikpak.com` `localStorage` or Web QR login):
   - `client_id`: `"YUMx5nI8ZU8Ap8pm"`
   - `client_secret`: `""` (none)
   - `package_name`: `"mypikpak.com"`
   - `client_version`: `"2.0.0"`
   - `salts` (15 ordered entries — note index 7 is empty string `""`, extracted from `mypikpak.com/drive/3877.fc93f11b.js` in `tonyflux/pkp@dcd0868:internal/drive/profile.go#L75-L100`):
     ```json
     [
       "C9qPpZLN8ucRTaTiUMWYS9cQvWOE",
       "+r6CQVxjzJV6LCV",
       "F",
       "pFJRC",
       "9WXYIDGrwTCz2OiVlgZa90qpECPD6olt",
       "/750aCr4lm/Sly/c",
       "RB+DT/gZCrbV",
       "",
       "CyLsf7hdkIRxRm215hl",
       "7xHvLi2tOYP0Y92b",
       "ZGTXXxu8E/MIWaEDB+Sm/",
       "1UI3",
       "E7fP5Pfijd+7K+t6Tg/NhuLq0eEUVChpJSkrKxpO",
       "ihtqpG6FMt65+Xk+tWUH2",
       "NhXXU9rg4XXdzo7u5o"
     ]
     ```

#### Request & Response Wire Format
- **Endpoint**: `POST https://user.mypikpak.com/v1/shield/captcha/init?client_id=<client_id>`
- **Action String Convention**:
  - For `api-drive.mypikpak.com`: `<HTTP_METHOD>:<path>` — e.g. `"GET:/drive/v1/files"`, `"GET:/drive/v1/about"`, `"POST:/drive/v1/files"`. Note that for `GET /drive/v1/files/{id}`, `pikpak-kotlin` (`FolderEndpoints.kt#L130,#L294,#L317`) and `pikpakcli` (`internal/api/file.go#L227,#L258,#L298`) pass base action `"GET:/drive/v1/files"`, whereas `pkp` (`internal/drive/client.go#L171`) passes `r.method + ":" + r.path` (`"GET:/drive/v1/files/<id>"`). Both are accepted, though `"GET:/drive/v1/files"` allows a single minted token to cover multiple file-detail lookups.
  - For `user.mypikpak.com`: `<HTTP_METHOD>:https://user.mypikpak.com<path>` — e.g. `"GET:https://user.mypikpak.com/v1/user/me"` (`pikpak-kotlin/UserEndpoint.kt#L65-L67,#L83`).
- **Body** (`AuthApi.kt#L536-L555`; `pikpakcli/internal/api/captcha_token.go#L35-L53`; `pkp/internal/drive/captcha.go#L150-L165`):
  ```json
  {
    "action": "GET:/drive/v1/files",
    "captcha_token": "<previous_captcha_token_or_empty>",
    "client_id": "YNxT9w7GMdWvEOKa",
    "device_id": "<32_hex_device_id>",
    "meta": {
      "captcha_sign": "1.<md5_cascade_hex>",
      "client_version": "1.21.0",
      "package_name": "com.pikcloud.pikpak",
      "timestamp": "1733390000000",
      "user_id": "<jwt_sub_user_id>"
    },
    "redirect_uri": "ttps://api.mypikpak.com/v1/auth/callback"
  }
  ```
  *(Note: `"ttps://api.mypikpak.com/v1/auth/callback"` without the leading `h` is verbatim from PikPak's official client in `pikpak-kotlin/AuthApi.kt#L553` and `pikpakcli/captcha_token.go#L52`; `pkp` omits `redirect_uri`.)*
- **Response**:
  ```json
  {
    "captcha_token": "<opaque_token>",
    "expires_in": 300,
    "url": ""
  }
  ```
  - If `"url"` is non-empty and `"captcha_token"` is empty, PikPak's anti-bot wall is demanding interactive human verification (`pkp/internal/drive/captcha.go#L174,#L208-L210`; `pikpak-kotlin/src/jvmTest/kotlin/io/github/nihildigit/pikpak/ApiRateWallProbeTest.kt#L79`). Per system policy, surface this block cleanly to the user rather than attempting to bypass it.
- **Single-Flight Deduplication & Account Isolation**:
  - Snapshot `used_captcha_token` before sending a Drive request. When `captcha_invalid` occurs, acquire the per-account captcha mutex and **only** call `captcha/init` if `account.captcha_token == used_captcha_token`; otherwise reuse the freshly minted token already fetched by a sibling worker (`AuthApi.kt#L529-L534`; `pkp/internal/drive/captcha.go#L105-L122`).
  - Because `meta.user_id` binds `captcha_token` to `sub`, **never** share `captcha_token` across different PikPak accounts (`PikPakClient.kt#L652-L654`).

---

## 2. Account Identity, VIP Status & Quota Endpoints (Multi-Account Support)

To validate, label, deduplicate, and switch between multiple PikPak accounts, the inspected repositories combine four endpoints:

### 2.1 `GET https://user.mypikpak.com/v1/user/me` — Canonical Identity
- **Citations**: `NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/UserEndpoint.kt#L13,#L32-L86`; `tonyflux/pkp@dcd0868:internal/drive/integrations.go#L246-L259`.
- **Captcha action if challenged**: `"GET:https://user.mypikpak.com/v1/user/me"` (`UserEndpoint.kt#L65-L67`).
- **Response (`UserProfile`)**:
  ```json
  {
    "sub": "1234567890abcdef",
    "name": "User Nickname",
    "picture": "https://...",
    "email": "u***r@gmail.com",
    "phone_number": "",
    "password": "SET",
    "status": "ACTIVE",
    "created_at": "2023-05-01T10:00:00.000Z",
    "providers": [
      { "id": "google.com", "provider_user_id": "...", "name": "..." }
    ]
  }
  ```
- **Multi-Account Keying Gotcha**: PikPak **masks** `email` (`u***r@gmail.com`) and `phone_number` on `/v1/user/me` (`UserEndpoint.kt#L38-L45`). Both `piko` (`PikoClientManager.kt#L336-L380,#L479-L548`; `PikoSessionStore.kt#L71-L73`) and `pkp` (`internal/services/signin.go#L151`; `internal/services/accounts.go#L74,#L99-L101,#L295-L319,#L492-L503`) therefore:
  1. Key and deduplicate accounts by **`sub`** (immutable user ID, also present in JWT payload `sub`).
  2. Display `name` + masked `email` + linked `providers[0].id`, and allow a user-editable **`label`** per account so two accounts with similar masked emails (e.g. `n***1@gmail.com` and `n***2@gmail.com`) are trivially distinguishable.

### 2.2 `GET https://api-drive.mypikpak.com/drive/v1/about` — Cloud Storage Quota & Tier
- **Citations**: `NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/Endpoints.kt#L69-L77`, `Models.kt#L311-L368`; `52funny/pikpakcli@560f263:internal/api/quota.go#L70-L85`; `tonyflux/pkp@dcd0868:internal/drive/files.go#L580-L605`.
- **Response (`QuotaInfo` / `About`)**:
  ```json
  {
    "kind": "drive#about",
    "quota": {
      "kind": "drive#quota",
      "limit": "10995116277760",
      "usage": "549755813888",
      "usage_in_trash": "1073741824",
      "play_times_limit": "-1",
      "play_times_usage": "0"
    },
    "expires_at": "2027-01-15T00:00:00Z",
    "user_type": 1,
    "quotas": {
      "cloud_download": {
        "limit": "50000",
        "usage": "120",
        "is_unlimited": false
      }
    }
  }
  ```
  - Note: byte counts (`limit`, `usage`, `usage_in_trash`) are **decimal strings** on the wire (`Models.kt#L326-L333`; `pkp/internal/drive/files.go#L70-L87`).
  - `user_type == 1` indicates Premium/VIP; `user_type == 2` indicates Free (`Models.kt#L317-L320`).

### 2.3 `GET https://api-drive.mypikpak.com/vip/v1/quantity/list?type=transfer&limit=200` — Transfer Bandwidth Quota & VIP Expiry
- **Citations**: `NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/TransferQuotaEndpoint.kt#L43-L93`; `52funny/pikpakcli@560f263:internal/api/quota.go#L88-L103`; `tonyflux/pkp@dcd0868:internal/drive/account.go#L46-L66`.
- **Response (`TransferQuotaResponse`)**:
  - `base.vip_status`: `"ok"` / `"valid"` (active VIP) vs `"invalid"` (Free) (`TransferQuotaEndpoint.kt#L24-L28`; `pkp/internal/services/accounts.go#L774-L784`)
  - `base.expire_time`: VIP expiration timestamp (RFC 3339)
  - `base.download`: `{ "total_assets": <monthly_bytes>, "assets": <used_bytes> }` (downstream CDN download allowance, e.g. 4 TiB/month on VIP)
  - `base.download_daily`: `{ "total_assets": <daily_bytes>, "assets": <used_bytes> }` (**Free-tier daily download cap**, e.g. 20 GiB/day; `total_assets == 0` on VIP where no daily cap applies: `TransferQuotaEndpoint.kt#L34-L38`)
  - `base.offline`: monthly cloud-fetch byte quota
  - `base.upload`: monthly upload byte quota

### 2.4 `GET https://api-drive.mypikpak.com/vip/v1/vip/info` — Detailed VIP Tier & Regional Restrictions
- **Citations**: `tonyflux/pkp@dcd0868:internal/drive/account.go#L84-L105`.
- Returns `data.status` (`"ok"` / `"invalid"`), `data.type` (`"platinum"` / `"normal"`), `data.expire`, and `data.restricted.result` (`bool` indicating regional restriction).

---

## 3. File Explorer API

### 3.1 `GET https://api-drive.mypikpak.com/drive/v1/files` — Directory Listing

- **Citations**: `NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/Endpoints.kt#L113-L142`, `Models.kt#L7-L61`; `52funny/pikpakcli@560f263:internal/api/file.go#L98-L155`; `tonyflux/pkp@dcd0868:internal/drive/files.go#L339-L374`; `digbug82/PikPak_Enhancement_Master@024b31b:PikPak_Enhancement_Master.user.js#L9497-L9525`.
- **Query Parameters**:

| Parameter | Values / Wire Format | Behavior & Gotchas |
| :--- | :--- | :--- |
| `parent_id` | `""` (empty string) for **Root**; `<folder_id>` for subfolders; `"*"` for flat global walk | Root folder ID is **`""`** (empty string, **not** `"root"` — UI code that uses `"root"` in URLs must normalize `"root" -> ""` before calling PikPak: `Endpoints.kt#L90`; `pkp/internal/drive/files.go#L213`). Passing `parent_id="*"` flattens all depths (used for Trash or global queries, ignores `order`: `pkp/files.go#L319-L321`). |
| `limit` | Integer `1..500` (`100` in `pkp`, `500` in `pikpak-kotlin` & `pikpakcli`) | Controls page size (`Endpoints.kt#L91`; `pikpakcli/file.go#L102`; `pkp/files.go#L68`). |
| `page_token` | Opaque string (omit or `""` on first page) | Paginate while response `next_page_token != ""` (`Endpoints.kt#L92,#L139`; `pikpakcli/file.go#L104,#L148-L152`). |
| `thumbnail_size` | `"SIZE_SMALL"` \| `"SIZE_MEDIUM"` \| `"SIZE_LARGE"` | Default `"SIZE_MEDIUM"` (`pkp/files.go#L27-L31`, `pikpakcli/file.go#L101`) or `"SIZE_LARGE"` (`Endpoints.kt#L93`). |
| `with_audit` | `"true"` \| `"false"` | Whether audit status metadata is included (`Endpoints.kt#L94`; `pikpakcli/file.go#L103`). |
| `filters` | JSON-encoded object string | Standard live explorer filter: `{"trashed":{"eq":false}}` (`pikpak-kotlin` adds `"phase":{"eq":"PHASE_TYPE_COMPLETE"}` in `DEFAULT_FILTERS`, whereas `pkp` uses `{"trashed":{"eq":false}}` so in-progress offline files also appear in the explorer with their `phase` badge: `Endpoints.kt#L44-L45` vs `pkp/files.go#L304-L315`). Note boolean `false` (not `"false"`). |
| `order` | Optional sort string | `"DEFAULT_ORDER"`, `"TYPE_DESC"` (folders first), `"NAME_ASC"`, `"NAME_DESC"`, `"MODIFY_TIME_ASC"`, `"MODIFY_TIME_DESC"`, `"CREATED_TIME_ASC"`, `"CREATED_TIME_DESC"`, `"SIZE_ASC"`, `"SIZE_DESC"` (`pkp/internal/drive/files.go#L54-L65`). |

> [!WARNING]
> **Unsupported Server-Side Search Gotcha**: `GET /drive/v1/files` **only** accepts `trashed`, `kind`, `phase`, `modified_time`, and `system_tag` inside `filters`. Putting `name` inside `filters` returns **`HTTP 404`**, and query parameters `q` or `search_text` are **silently ignored** (`NihilDigit/piko@aacdd58:AGENTS.md#L165`; `NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/Endpoints.kt#L24-L33`). Name filtering must be performed client-side / in-worker over listed entries.

- **Response Schema (`FileListResponse`)**:
  ```json
  {
    "kind": "drive#fileList",
    "next_page_token": "",
    "version": "...",
    "files": [
      {
        "id": "VN8abc123...",
        "kind": "drive#folder",
        "name": "Season 01",
        "parent_id": "",
        "size": "0",
        "created_time": "2025-10-01T12:00:00.000Z",
        "modified_time": "2025-10-02T08:30:00.000Z",
        "trashed": false,
        "phase": "PHASE_TYPE_COMPLETE",
        "mime_type": "",
        "file_extension": "",
        "hash": "",
        "md5_checksum": "",
        "thumbnail_link": "",
        "icon_link": "https://..."
      },
      {
        "id": "VN8def456...",
        "kind": "drive#file",
        "name": "Episode_01.mkv",
        "parent_id": "VN8abc123...",
        "size": "1542981632",
        "created_time": "2025-10-01T12:05:00.000Z",
        "modified_time": "2025-10-01T12:05:00.000Z",
        "trashed": false,
        "phase": "PHASE_TYPE_COMPLETE",
        "mime_type": "video/x-matroska",
        "file_extension": "mkv",
        "hash": "8A1B2C3D4E5F60718293A4B5C6D7E8F901234567",
        "md5_checksum": "..."
      }
    ]
  }
  ```
- **Key Entry Semantics (`Models.kt#L19-L61`; `pkp/internal/drive/files.go#L11-L52,#L141-L185`)**:
  - `kind`: `"drive#folder"` vs `"drive#file"`.
  - `size`: Wire JSON string (or number) representing bytes; parse safely to `int64` (`"0"` or `""` -> `0`). Folders report `"0"` (`pkp/files.go#L70-L87`).
  - `phase`: `"PHASE_TYPE_COMPLETE"` (ready to download), `"PHASE_TYPE_RUNNING"`, `"PHASE_TYPE_PENDING"`, `"PHASE_TYPE_ERROR"`, `"PHASE_TYPE_PAUSED"`. **Skip** any file whose `phase != ""` and `phase != "PHASE_TYPE_COMPLETE"` when queueing downloads (`tonyflux/pkp@dcd0868:internal/services/downloads.go#L186`; `PikPak_Enhancement_Master.user.js#L64679`).
  - `trashed`: `bool` (`true` if in Recycle Bin).
  - `hash`: 40-char hex PikPak content hash (GCID).
  - **No signed download links in list responses**: `web_content_link` and `links` on `/drive/v1/files` list items are empty/unusable; you must call `GET /drive/v1/files/{id}` (Section 4) to mint signed CDN links.

---

## 4. Download URL Generation, Folder Recursion & Link Expiration

### 4.1 Resolving Signed Download URLs

1. **Single-File Detail Endpoint (Primary across all 4 repos)**:
   - `GET https://api-drive.mypikpak.com/drive/v1/files/{file_id}?usage=FETCH&thumbnail_size=SIZE_SMALL`
   - Citations:
     - `NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/FolderEndpoints.kt#L277-L335` (`getFile` vs `getFileForFetch`)
     - `52funny/pikpakcli@560f263:internal/api/file.go#L202-L234`, `download.go#L101`
     - `tonyflux/pkp@dcd0868:internal/drive/files.go#L33-L40,#L382-L402`, `internal/download/fetch.go#L216`
     - `digbug82/PikPak_Enhancement_Master@024b31b:PikPak_Enhancement_Master.user.js#L9514,#L64697`
   - **Effect of `usage=FETCH` vs omitting `usage`**:
     - Passing `usage=FETCH` instructs PikPak to mint download links (`links["application/octet-stream"]` and `web_content_link`) without computing playback transcode metadata (`FolderEndpoints.kt#L301-L320`; `pkp/files.go#L33-L40`).
     - Omitting `usage` (or passing `usage=PLAY`) **also** populates `medias[]` (video stream/original variants).
2. **Batch Detail Endpoint (`pkp`)**:
   - `GET https://api-drive.mypikpak.com/drive/v1/files:batchGet?ids=<id1>&ids=<id2>...&usage=FETCH` (capped at **100 IDs** per request: `tonyflux/pkp@dcd0868:internal/drive/files.go#L404-L426`).
   - Useful for small batches or metadata hydration, **but** note that even `pkp` resolves download links per-file via `GetFile(ctx, id, UsageFetch)` **just-in-time** when a download worker slot actually starts (`tonyflux/pkp@dcd0868:internal/download/fetch.go#L216`) so queued links never sit around expiring!

### 4.2 Selecting the Best Download URL (`links["application/octet-stream"]` vs `web_content_link` vs `medias`)

A `GET /drive/v1/files/{id}` response (`FileDetail`) contains three potential URL sources (`NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/Models.kt#L63-L295`; `tonyflux/pkp@dcd0868:internal/drive/files.go#L141-L194`):

```json
{
  "id": "VN8def456...",
  "name": "Episode_01.mkv",
  "size": "1542981632",
  "hash": "8A1B2C3D...",
  "in_archive": false,
  "web_content_link": "https://dl-z01a-0024.mypikpak.com/download/?fid=...&expire=1733404400&sign=...",
  "links": {
    "application/octet-stream": {
      "url": "https://dl-z01a-0024.mypikpak.com/download/?fid=...&expire=1733404400&sign=...",
      "token": "",
      "expire": "2026-12-05T15:53:20.000+08:00",
      "type": ""
    }
  },
  "medias": [
    {
      "media_id": "...",
      "media_name": "Original",
      "is_origin": true,
      "video": { "width": 1920, "height": 1080, "bit_rate": 8000000 },
      "link": {
        "url": "https://dl-z01a-0012.mypikpak.com/download/?fid=...&expire=1733404400&sign=...",
        "expire": "2026-12-05T15:53:20.000+08:00"
      }
    }
  ]
}
```

- **Priority order & subtleties verified across repos**:
  1. **`links["application/octet-stream"].url`** followed by **`web_content_link`**:
     - Standard raw-byte selection in `tonyflux/pkp` (`files.go#L189-L194`: `DownloadURL()` checks `links["application/octet-stream"].url` first, then `web_content_link`) and `52funny/pikpakcli` (`internal/api/download.go#L101`).
     - Guaranteed byte-exact raw file on **both Free and VIP** accounts (`Models.kt#L244-L249`: on Free accounts, `medias[is_origin].link.url` is empty, whereas `links["application/octet-stream"].url` is populated).
  2. **Optional VIP Video Speed Boost (`medias` where `is_origin == true`)**:
     - Both `pikpak-kotlin` (`Models.kt#L234-L295`) and `PikPak_Enhancement_Master` (`PikPak_Enhancement_Master.user.js#L63732-L63745,#L64781-L64786`) note that on Premium accounts, `medias` with `is_origin == true` sometimes points to a less-throttled streaming CDN pool than `links["application/octet-stream"]`.
     - **CRITICAL TRAP (`Models.kt#L252-L280`)**: On 4K / high-bitrate videos (>~22 Mbps), PikPak sometimes substitutes a **transcoded remux** (`category=transcoded` or `t=1` in URL query params, which has a **different byte length** than `file.size`!) under `is_origin == true`, or marks `medias` with `x_limited=1` / `101` (`ms=368640` B/s cap)! For general file downloading via `aria2c` where exact original file integrity (`size` / `hash`) matters, **`links["application/octet-stream"].url` -> fallback `web_content_link`** is the canonical, 100% byte-exact choice (or only use `medias[is_origin]` if `category != "transcoded"`, `t != "1"`, `!x_limited`, and `!url.endswith(".m3u8")`).

### 4.3 Link Expiration Mechanics

- **How Expiry Is Encoded (`NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/Models.kt#L117-L153`; `tonyflux/pkp@dcd0868:internal/download/fetch.go#L235-L246`)**:
  - `links["application/octet-stream"].expire` carries the expiration timestamp (observed in 3 formats in the wild: RFC 3339 string, Unix epoch seconds, or Unix epoch milliseconds).
  - The signed URL itself **also** embeds `?expire=<unix_epoch_seconds>` (or `x-oss-expires=<unix_epoch_seconds>` on Alibaba Cloud OSS `*.aliyuncs.com` links), which is cryptographically covered by `sign=...`.
- **Lifetime & Proactive Renewal Margin**:
  - Signed URLs are valid for roughly a few hours from minting; PikPak's official client and `pikpak-kotlin` stop handing out a cached signed URL **10 minutes (`600s`) before `expire`** (`DEFAULT_REFRESH_MARGIN = 10.minutes`: `PikPakFileHandle.kt#L603-L609`), and `pkp` enforces a `2-minute` `linkMargin` before launching a fetch (`internal/download/queue.go#L76`, `fetch.go#L235-L246`).
  - Once `expire` passes, the CDN responds with **`HTTP 403` and an empty body** (or `HTTP 401`) (`PikPakError.kt#L81-L103`; `pkp/internal/download/fetch.go#L498-L499`). Recovery is always to call `GET /drive/v1/files/{id}?usage=FETCH` again and resume from existing `.aria2` / partial file bytes (`continue=true`).

### 4.4 Recursive Folder Traversal & Rate-Limit / Captcha Constraints

- **Two-Stage Architecture (Tree Walk -> Just-In-Time Link Minting)**:
  - Both `NihilDigit/piko` (`FolderDownload.kt#L29-L121`, `DownloadTaskExecutor.kt#L293-L333`) and `tonyflux/pkp` (`internal/services/downloads.go#L170-L234`, `internal/download/fetch.go#L96,#L215-L218`) strictly separate **recursive folder enumeration** from **signed URL hydration**:
    1. **Stage 1 — Recursive BFS/DFS Folder Listing**:
       - Walk `GET /drive/v1/files?parent_id=<folder_id>&limit=500&filters={"trashed":{"eq":false}}` with bounded folder concurrency (`4` concurrent directory listings in `piko/FolderDownload.kt#L78,#L120`; sequential DFS with cycle tracking `visited[folderID]` in `pkp/downloads.go#L170-L227`).
       - Build the flat manifest of `{ file_id, relative_path, name, size, hash, phase }` (skipping `trashed == true` and `phase != "PHASE_TYPE_COMPLETE"`), and record empty directories (`drive#folder` with no children) so empty subfolders can still be `mkdir -p`'d locally if desired (`piko/FolderDownload.kt#L58-L62`; `pkp/downloads.go#L221-L225`).
    2. **Stage 2 — Bounded-Concurrency JIT URL Minting + `aria2.addUri`**:
       - Maintain at most `N` active downloads per account in `aria2c` (e.g., `N = 2` to `4`).
       - Only when a download slot opens in `aria2c`, call `GET /drive/v1/files/{file_id}?usage=FETCH` to mint a fresh URL and immediately submit it to `aria2.addUri`.
- **Why Upfront Bulk Link Resolution Fails on Large Folders**:
  1. **API Rate & Captcha Wall**: Firing hundreds of `GET /drive/v1/files/{id}` calls back-to-back trips PikPak's rate limiter (`HTTP 429`) and shield captcha (`HTTP 400`, `error_code: 9`, `error: "captcha_invalid"`).
     - `pikpak-kotlin` enforces an account-wide token-bucket `RateLimiter(capacity = 24, refillPerSecond = 20.0)` (`RateLimiter.kt#L162`) plus exponential backoff (`Retry-After` or `1s, 2s, 4s...` on `429`/`5xx`, `HttpEngine.kt#L468-L517`).
     - `PikPak_Enhancement_Master` caps browser link hydration to `downloadHydrateConcurrencyDownloader = 6` (`PikPak_Enhancement_Master.user.js#L2738,#L11993-L11998`) and pauses all hydration workers behind a single shared captcha refresh promise whenever `captcha_invalid` occurs (`#L1179,#L64690-L64730`).
  2. **Queue Link Expiration**: If 300 files totaling 400 GB have their URLs resolved at `t = 0` and pushed to `aria2c`, files #50–#300 will sit waiting in `aria2c` for hours and fail with `HTTP 403` when their `expire` timestamps pass! JIT URL minting eliminates queue expiration completely, and if a huge single file exceeds URL lifetime mid-download, catching `aria2` error / `HTTP 403`, minting a fresh URL via `GET /drive/v1/files/{id}?usage=FETCH`, and re-submitting with `continue=true` resumes seamlessly from `.aria2` state.

---

## 5. `aria2c` Integration

### 5.1 `aria2.addUri` JSON-RPC Payload & Subfolder Preservation

Inspected directly in `digbug82/PikPak_Enhancement_Master@024b31b:PikPak_Enhancement_Master.user.js#L2731,#L11714-L11717,#L11898-L11904,#L64769-L64779,#L64944-L64966` and cross-checked against CDN transport rules in `NihilDigit/pikpak-kotlin` and `tonyflux/pkp`:

```json
{
  "jsonrpc": "2.0",
  "id": "pikpak-<job_id>-<file_id>",
  "method": "aria2.addUri",
  "params": [
    "token:<ARIA2_RPC_SECRET>",
    [
      "https://dl-z01a-0024.mypikpak.com/download/?fid=...&expire=...&sign=..."
    ],
    {
      "dir": "/workspace/pikpak/<job_target_dir>",
      "out": "Show Name/Season 01/Episode_01.mkv",
      "user-agent": "ANDROID-com.pikcloud.pikpak/1.21.0",
      "continue": "true",
      "max-connection-per-server": "8",
      "split": "8",
      "min-split-size": "4M",
      "max-tries": "5",
      "retry-wait": "10",
      "timeout": "90",
      "connect-timeout": "45",
      "lowest-speed-limit": "1K",
      "allow-overwrite": "false",
      "auto-file-renaming": "false"
    }
  ]
}
```
*(Omit `"token:<ARIA2_RPC_SECRET>"` from `params` if `aria2c` runs on a local loopback/Unix socket without `--rpc-secret`.)*

### 5.2 Critical `aria2c` Options, Headers & CDN Constraints

1. **Preserving Recursive Subfolder Structure (`dir` + `out`)**:
   - `PikPak_Enhancement_Master` sets `dir` to the base destination root and sets `out` to `<sanitized_relative_subfolder_prefix>/<sanitized_filename>` (`PikPak_Enhancement_Master.user.js#L64947-L64955`), or sets `dir` to `<base_dir>/<sanitized_relative_subfolder_prefix>` and `out` to `<sanitized_filename>`.
   - **Mandatory Path Sanitization (`tme3bot` Security Rule)**: Every remote folder/file name segment from PikPak is untrusted user/cloud input! Sanitize each segment individually (strip `/`, `\`, NUL/control chars, reject/rewrite `.` and `..`, trim trailing dots/spaces), join onto the `/workspace/...` target directory, and verify `resolved_path.resolve().relative_to(workspace_root)` before passing `dir` / `out` to `aria2c` (`tonyflux/pkp@dcd0868:internal/services/downloads.go#L276-L310` also sanitizes every segment).
2. **HTTP Headers on Signed CDN URLs (CRITICAL)**:
   - **DO NOT** send `Authorization: Bearer ...` or `X-Captcha-Token` or `X-Device-Id` to `dl-*.mypikpak.com` or `*.aliyuncs.com` (`NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/internal/HttpEngine.kt#L206-L209`: *"Does NOT add PikPak-specific headers — those URLs reject auth headers"*).
   - **DO NOT** send `Accept: application/json` to CDN URLs — PikPak's CDN rejects it with **`HTTP 406 Not Acceptable`** (`HttpEngine.kt#L207-L209,#L375-L377`).
   - **`user-agent` / `referer`**:
     - For links minted with the Android profile (`YNxT9w7GMdWvEOKa`), pass `"user-agent": "ANDROID-com.pikcloud.pikpak/1.21.0"` (verified in `pikpakcli/internal/api/download.go#L105` and `pikpak-kotlin/MirrorProbeTest.kt#L375`).
     - For links minted with the Web profile (`YUMx5nI8ZU8Ap8pm`), pass a standard browser `user-agent` plus `"header": ["Referer: https://mypikpak.com/"]` (`PikPak_Enhancement_Master.user.js#L64953`).
3. **Connection & Split Ceilings (Empirical `HTTP 503` XOS 207 / 208 Caps)**:
   - Empirically measured and documented in `NihilDigit/pikpak-kotlin@ee34b57:src/commonMain/kotlin/io/github/nihildigit/pikpak/PikPakClient.kt#L684-L731` and `tonyflux/pkp@dcd0868:internal/download/queue.go#L42-L58`:
     - **Per-URL / Per-Signature Ceiling**: **8 concurrent Range connections**. A 9th concurrent connection on the same signed URL receives **`HTTP 503`** (`XOS error code 207`, concurrency restriction).
     - **Per-Account Global Ceiling**: **20 concurrent CDN connections across all active downloads** (`16` recommended safe ceiling; >20 triggers **`HTTP 503`** `XOS error code 208` or silent TLS handshake stalls).
   - **Recommended `aria2c` Budget per PikPak Account**:
     - `max-connection-per-server = 8` (never `16`!), `split = 8` (or `4` when running `4` files concurrently), `min-split-size = 4M` (`pkp/queue.go#L58`).
     - Enforce `active_aria2_tasks_for_account * split <= 16` (for example: **2 concurrent files x `split=8` = 16 connections**, or **4 concurrent files x `split=4` = 16 connections**).
4. **Do NOT Blindly Generate `dl-*` Mirror URI Arrays for `aria2.addUri`**:
   - `pikpak-kotlin` discovered two major pitfalls with CDN mirror host rewriting (`HostHealth.kt#L689-L692`; `PikPakFileHandle.kt#L877-L891`; `MirrorProbeTest.kt#L490-L496`; `SingleFileMultiSignLadderProbeTest.kt`):
     1. While `dl-z01a-XXXX.mypikpak.com` is a stateless edge cache pool, **`dl-a10b-XXXX.mypikpak.com` is a 1,500+ node sharded cold/archive storage cluster** — rewriting a `dl-a10b-*` URL onto another `dl-a10b-*` host returns **empty 0-byte `206` bodies**! Alibaba Cloud OSS URLs (`*.aliyuncs.com` with `x-oss-signature`) also bind the `Host` header in the signature and fail with `403` if rewritten.
     2. Even on `dl-z01a-*`, sibling hosts still count against the **same** 8-connection per-signature and 20-connection per-account limits.
   - Therefore, pass the **single canonical `[signed_url]`** to `aria2.addUri`.
5. **0-Byte Files & Cold Archive Reactivation**:
   - **0-Byte Files (`size == 0`)**: Skip `aria2.addUri` and materialize an empty `0`-byte file directly on disk (`PikPak_Enhancement_Master.user.js#L504,#L11898-L11904,#L64769-L64779`; `pikpak-kotlin/RangeDownloadEndpoint.kt#L130-L135`).
   - **Cold Archive Files (`in_archive == true` or premature 0-byte EOF wake)**: Rarely, old untouched files on `dl-a10b-*` require a cold-storage wake (`FileReactivationCoordinator.kt#L28-L165`), where an initial 1-byte range probe triggers reactivation and subsequent polls every 10–60s (up to 5 min) succeed once warmed.

---

## 6. Recommended Design Synthesis for `tme3bot`

1. **Account Onboarding & Persistence (Replacing the Misconception Around Netscape `cookies.txt`)**:
   - Store PikPak accounts in Gateway's persistent database (`DATABASE_ROOT`), keyed by `sub` (`user_id`), with fields: `sub`, `label`, `name`, `masked_email`, `client_id` (`YNxT9w7GMdWvEOKa` or `YUMx5nI8ZU8Ap8pm`), `device_id` (32-char hex), `access_token`, `refresh_token`, `token_expires_at`, `captcha_token`, `captcha_expires_at`, `status` (`active` | `needs_reauth`), and cached quota/VIP snapshot. Never log or expose `access_token`, `refresh_token`, or `captcha_token` in API responses or logs.
   - Provide **two seamless onboarding methods** in Web UI:
     1. **1-Click Browser / QR Login (RFC 8628 Device Flow)** — works directly with the user's existing logged-in `mypikpak.com` browser session (including Google Sign-In accounts) with zero DevTools copying!
     2. **Import Browser `localStorage` JSON / Session JSON** (with a one-liner DevTools Console snippet `JSON.stringify(localStorage)` or `credentials_*` JSON upload/paste) + Email/Password login. If a user uploads a `# Netscape HTTP Cookie File`, detect the `# Netscape HTTP Cookie File` header and return a clear validation message explaining that `mypikpak.com` stores tokens in `localStorage` rather than cookies, guiding them to the 1-Click Browser Login or `localStorage` JSON import.
2. **Centralized Token Refresh & Captcha Coordinator**:
   - Keep `refresh_token` rotation and `captcha/init` signing in a single serialized per-account coordinator (matching `ClientProfile` to `account.client_id` — Android 9-salt vs Web 15-salt).
   - Only transition `status = "needs_reauth"` on `error_code == 4126` / `invalid_grant` / `401` from `/v1/auth/token`.
3. **Worker Download Execution via `aria2c`**:
   - Stage 1: Recursively walk selected files/folders via `GET /drive/v1/files` (`limit=500`, `filters={"trashed":{"eq":false}}`, skipping `phase != "PHASE_TYPE_COMPLETE"`), sanitizing every path segment under `/workspace/...`.
   - Stage 2: Create `0`-byte files directly; feed non-empty files to a local worker `aria2c` RPC instance with **bounded active concurrency** (e.g. `2` active files * `split=8`, `max-connection-per-server=8`, `min-split-size=4M` -> `<= 16` total connections per PikPak account), minting each file's `GET /drive/v1/files/{id}?usage=FETCH` signed URL **just-in-time** right before `aria2.addUri` and automatically re-minting + resuming (`continue=true`) if a multi-hour file hits `HTTP 403` URL expiration.
