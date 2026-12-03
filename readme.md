# FFM — Fast File Manager

A web file manager that is essentially a wrapper over FTP. The idea is that a user logs into the web file manager, enters their FTP credentials, and gains access to their files according to their permissions. This way, all permission-related complexity is handled and configured once on the FTP server side. I know Filestash exists — it's good and convenient and does everything needed. Except… it can't copy and move folders and files. It can't do the work a file manager should do by default.

## Features

- View, create, delete folders/files
- Drag-and-drop upload
- Download via browser
- Move / Copy with overwrite confirmation
- File properties
- Dark/Light theme (auto/light/dark)
- Multilingual (i18n), auto-language detection
- Cookies — authorization, sorting, theme persist across F5 and browser restarts
- Configurable session lifetime
- Mobile device support
- Installable as a PWA (app shell cached for offline launch)
- Standalone or Docker deployment
- Reverse-proxy support

## Tech Stack

Python 3.12+, FastAPI, uvicorn, websockets, ftplib (stdlib), Vanilla HTML/CSS/JS, Tailwind CSS, Font Awesome

## Quick Start

```bash
# Windows
python -m venv .venv
.venv\Scripts\activate

# Linux / macOS
# python -m venv .venv
# source .venv/bin/activate

pip install -r requirements.txt
uvicorn server.main:app --host 0.0.0.0 --port 8000 --ws-ping-interval 0 --ws-max-size 20971520
```

Open http://localhost:8000, enter your FTP server credentials.

## Docker

```bash
docker run -d --restart unless-stopped --name ffm -p 8000:8000 -v ./config:/app/config ghcr.io/serenitatis/ffm:stable
```

The `config/config.yaml` configuration is mounted as a volume — edits on the host are applied after refreshing the page in the browser.

### Manual Build

```bash
docker build -t ffm .
docker run -d --restart unless-stopped --name ffm -p 8000:8000 -v ./config:/app/config ffm
```

## PWA

FFM is installable: the browser offers "Install app"/"Add to Home Screen", and the interface opens
as a standalone window. A service worker (`/sw.js`) caches the app shell, so the UI opens even
without a network; FTP operations still require a reachable FTP server.

Requirements and limits:

- The service worker only registers over **HTTPS** (or `http://localhost`). On plain HTTP the app
  works as before, just without offline caching and install prompt.
- The app must be served from the site root (`/`), because the worker scope is `/`.
- Only the shell is cached: WebSocket traffic, `/api/*` and downloads are never cached.
  Updates are picked up automatically on the next visit (network-first for HTML/JS/CSS).

Files: `static/manifest.webmanifest` (base manifest; when `title` is set it overrides both `name`
and `short_name`, so desktop and Android show the same name), `static/sw.js`, icons in
`static/assets/icons/`.

Note: install metadata is cached by the browser/launcher. An already installed shortcut keeps its
old name — remove and install the app again after changing `title`.

## Configuration

`config/config.yaml` — default FTP host/port/mode and application title setting.
If the file is missing or the host, port, passive fields are empty — user input is expected.
When `host` is set, it is enforced server-side: the host and port supplied by the client are ignored.

### Session lifetime

Auth credentials and UI state (sorting, theme, language, sidebar width) are stored in browser cookies.
Cookie lifetime is controlled by `sessionLifetime` (in minutes). If not set, the default is 180 minutes (3 hours).
Cookies persist across page reloads and browser restarts; each successful login refreshes the lifetime.

### Auth cookie encryption key

FTP credentials are never stored in the browser in plaintext. On login the server encrypts them
(AES-256-GCM) into a single opaque cookie (`ffm_auth`), which is sent back on reconnect and
decrypted server-side. The encryption key is resolved in this order:

1. `cookieKey` in `config/config.yaml` — hex string, 64 characters (32 bytes of AES-256)
2. Environment variable `FFM_COOKIE_KEY`

If neither is set, no token is issued — authentication works, but the session is not persisted and
the login form appears on every page reload.

Set a fixed key to keep sessions valid across deployments:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

Then put the output into `config/config.yaml`:

```yaml
cookieKey: 2f7b9c...  # 64 hex chars, replace with the generated value
```

### Login logging

Login attempts are appended to `config/auth.log`. One line per attempt:

```
DD.MM.YYYY HH:MM:SS - Client: 1.2.3.4 - Login: user - Status: failed
```

Controlled by `auth_logging` in `config/config.yaml`:

- `all` — log every login attempt (successful and failed)
- `fails` — log only failed attempts (default)
- `none` — logging disabled

Only explicit credential logins (the login form) are logged — automatic token re-auth on page reload is not.

If the app runs behind a reverse proxy, set `reverse_proxy: true` so the real client IP is taken
from the `X-Forwarded-For` header (leftmost IP) instead of the proxy's address:

```yaml
reverse_proxy: true
```

### Example File

```yaml
backend: ftp # Backend used for file operations. Currently FTP only, so the parameter is optional.
host: "192.168.1.1" # Host to connect to
port: 2121          # Custom FTP connection port
passive: true       # Enable passive FTP mode
title: "File Manager" # Custom application title
sessionLifetime: 180 # Cookie lifetime in minutes (default 180 = 3 hours)
cookieKey: "" # Optional: hex 64 chars AES key for the auth cookie; else env FFM_COOKIE_KEY; if neither set — no persistent session
auth_logging: fails # Optional: log login attempts into config/auth.log. all = every attempt, fails = failed only (default), none = off
reverse_proxy: false # Optional: take real client IP from X-Forwarded-For header (leftmost) for the auth log
allowed_origins: "" # Optional: comma-separated WebSocket Origin allowlist, e.g. "https://ffm.example.com"; empty = no check
```
## License

This project is licensed under the MIT License.