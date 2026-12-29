# Trusted Device Guide for Authorized Production Browser Tasks

Use this path only when the current task explicitly authorizes production access. Device credentials solve authentication only; they do not authorize deploying, mutating data, or taking unrequested production actions.

## Enrollment (Human-Approved Separately)

Never enroll keys, open production, or start Telegram login automatically. The operator generates the key and approves the enrollment file under **Pengaturan → Perangkat tepercaya** after verifying the fingerprint (`WEB_PUBLIC_ORIGIN` must match the exact HTTPS site origin).

```powershell
python -m tools.trusted_device init --origin https://ui.utama.naufix.space --name "Laptop agent"
```

```bash
python3 -m tools.trusted_device init --origin https://ui.utama.naufix.space --name "Laptop agent"
```

- Windows protects the private key with current-user DPAPI.
- Linux encrypts the private key with Scrypt + AES-GCM (passphrase >= 12 chars, prompted on `status`/`prepare-browser`, never stored in env vars or shell history) under `$XDG_CONFIG_HOME/tme3bot/trusted-devices` or `~/.config/tme3bot/trusted-devices` (`0700`/`0600`).

## Preparing & Using a Browser Session

Check metadata and prepare a temporary Playwright storage state (default 30-day server session):

```bash
python3 -m tools.trusted_device status --origin https://ui.utama.naufix.space
python3 -m tools.trusted_device prepare-browser --origin https://ui.utama.naufix.space
```

- Never open or print storage state contents, copy cookies to chat/logs, or embed them in URLs.
- Use `tools.trusted_device_browser.open_trusted_context()` or `python3 -m tools.trusted_device_browser` (restricts requests to the target origin and atomically saves rotated cookies on close). Run browser sessions serially to avoid refresh-token races.
- Explicit one-time `tools.trusted_device_browser --state-file` imports are deleted after import. After session expiry, run `prepare-browser` again without re-enrolling.
- Revoke compromised devices from Pengaturan (`forget-local` removes only the local credential).
