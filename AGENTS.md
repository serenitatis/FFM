# FFM — Fast File Manager

FTP-over-WebSocket file manager. Python 3.12+ FastAPI backend, vanilla JS client + Tailwind CSS (local).

## Commands
```sh
pip install -r requirements.txt
uvicorn server.main:app --host 0.0.0.0 --port 8000 --ws-ping-interval 0 --ws-max-size 20971520
# or: server.bat / server.sh
```
Validate: `python -c "import py_compile; py_compile.compile('server/main.py', doraise=True); py_compile.compile('server/backends/base.py', doraise=True); py_compile.compile('server/backends/ftp_backend.py', doraise=True)" && node -e "new Function(require('fs').readFileSync('static/lang.js','utf8')); new Function(require('fs').readFileSync('static/app.js','utf8')); new Function(require('fs').readFileSync('static/sw.js','utf8'))"`
No test/lint/typecheck — validate only.

## Critical: `--ws-ping-interval 0`
Without this flag uvicorn pings idle WebSockets, causing `WebSocketDisconnect` during long operations (copy, rmdir, upload).

## Critical: cancel mechanism
Copy/move/rmdir run in `asyncio.create_task` (bg_task) so the message loop stays responsive. Lock released immediately; client queue advances on `ok`.

Cancel increments `sess["gen"]`. bg_tasks capture `gen` at creation and check `sess.get("gen") == gen` before any WS message. Stale tasks fall silent. `FTPBackend.cancel()` shuts down + closes sockets + `ftp.close()`. `sess["backend"]` set to `None`; next request auto-reconnects from saved `auth_params`.

**Never run two FTP operations concurrently on the same backend** — ftplib is not thread-safe. `FTPBackend` serializes every command through an internal `asyncio.Lock` (held across `stream_bytes` transfers; released on generator close). Without it, concurrent handler/bg_task/NOOP commands share the control channel → `450 PASV: data transfer in progress` and stuck transfers. A two-lock chain (`sess["lock"]` outside, backend lock inside) is safe — no path takes them in reverse order.

## Critical: FTP keepalive via NOOP
FTP servers drop idle connections (~600s). Client sends `ping` via WebSocket every 30s. Server responds `pong` immediately, then fires a background task (`asyncio.ensure_future`) that acquires the lock and calls `FTPBackend.noop()` → `voidcmd("NOOP")` via `to_thread`. Errors silently ignored. This keeps the control channel alive as long as the browser tab is open.

## WebSocket protocol
- C→S: `{"action":"...", "params":{...}}`, S→C: `{"type":"...", ...}`
- `ping` → `pong` (no lock needed; also triggers FTP NOOP as a background task).
- Upload flow: `upload_start` → `upload_chunk` (10 MB base64) → `upload_end` (300s timeout, background `write_task`).
- All user paths pass through `norm_path()` (strips `..`, `.`, `\\`).
- `rename(source, dest)` uses full paths. `move(source, dest)` appends source filename to dest dir.
- `file_exists` carries `context: "upload"|"move"|"copy"` + `source` + `dest`.
- `download_request` / `download_zip_request` → `{"type":"download_ready","token":"..."}`. Single-use token, TTL 10 min (OrderedDict sweep on insert + purge on WS close), consumed via `/api/download?token=`.
- `list_items` → `list_items_ok {path, items}` (dirs + files, used by sidebar tree, not `list`).
- `properties` → `props_ok {props}`; `props.path` = full path (server adds it; client shows under "Path:" label, click copies, Ctrl+click copies basename).
- `checksum` → `checksum_ok {path, algo, hash}` (bg_task). Runs in a fresh bg_task; MD5 computed **locally** by streaming — never trust server-native MD5/XMD5 commands (ProFTPD etc. return differing hashes).
- Error codes: `not_authenticated`, `no_active_upload`, `item_not_found`, `checksum_failed` (carries `path`).

## Backend architecture
- `FileBackend` (ABC) in `server/backends/base.py`. Abstract: `connect`, `disconnect`, `getcwd`, `list_dir`, `mkdir`, `delete`, `delete_dir`, `rename`, `read_bytes`, `write_bytes`, `exists`. Default impl: `rmdir`, `copy` (recursive, 2MB-throttled progress), `cancel`, `collect_paths`, `noop` (pass), `is_connected` (True), `stream_bytes` (chunks `read_bytes`), `checksum` (streaming `hashlib`).
- `BackendFactory` in `server/backends/__init__.py`: plugin registry via `register("name", Class)`. Currently only `"ftp"` → `FTPBackend`.
- `FTPBackend` wraps `ftplib.FTP` via `asyncio.to_thread`. Every command runs under the internal `self._lock`. **Send `TYPE I` before EVERY transfer** (`stream_bytes`/`read_bytes`/`write_bytes`), not just at connect — some servers (ProFTPD `DefaultTransferMode ascii`) revert to ASCII after other data transfers, silently corrupting binary files (wrong MD5). Dir rename fallback: copy+delete. `noop()` sends `voidcmd("NOOP")`. teardown closes `ftp.sock` + `ftp.file` (ftplib has no `sockobj`).
- `stream_bytes(path)` overrides base with constant-memory transfer: `transfercmd("RETR …")` → chunked `conn.recv` → verify `voidresp()` (non-2xx raises `BackendError`, catches silent truncation). `error_temp` (450/425) or `OSError` → `_abort()` closes the connection; `is_connected()` returns False → main sets `sess["backend"] = None` → next request auto-reconnects from `auth_params`.
- One FTP connection per session. `/api/download` creates a fresh backend from saved `auth_params`.

## Download streaming (OOM-safe)
- Single file: `StreamingResponse` over `be.stream_bytes()`, `Content-Length` from `be.size()` (SIZE). Constant RAM — never buffer whole file (old `read_bytes` → `BytesIO` OOM'd on big files).
- Zip: collect paths, write into `tempfile.SpooledTemporaryFile(max_size=16MB)` (spills to disk), then stream the temp file back; `Content-Length` = built zip size.
- `disconnect()` runs inside the generator's `finally` (NOT before `return StreamingResponse(...)`) — the FTP control channel must stay alive while chunks stream.

## Config (`config/config.yaml`)
Hand-parsed via `partition(":")` — no PyYAML. Bool/int auto-detected. Empty/missing file → login fields editable.
Keys: `backend` (default `"ftp"`), `host` (when set — pinned server-side: client `host`/`port` ignored), `port`, `passive`, `title`, `use_headers` (false by default; enables `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy` on static responses), `sessionLifetime` (minutes, optional; default 180 = 3 hours; drives cookie lifetime AND server-side token expiry), `cookieKey` (hex 64 chars, optional; AES key for auth token, else env `FFM_COOKIE_KEY`; if neither set — no persistent session, login form on every reload), `auth_logging` (`all`/`fails`/`none`; default `fails`), `reverse_proxy` (bool; default false), `allowed_origins` (comma-separated WebSocket Origin allowlist; empty/unset = no check; missing Origin header allowed for non-browser clients).
Auth log: `_log_auth()` appends to `config/auth.log` (auto-created; gitignored via `*.log`). Line format `DD.MM.YYYY HH:MM:SS - Client: IP - Login: user - Status: failed|success` — IP/login sanitized (`\r\n` and `:`→space, 64 chars) so one attempt = one line and a crafted login cannot forge a `Client: <ip>` fragment (fail2ban-safe). Level `fails` logs failed only; `all` logs every attempt; `none` off. **Explicit credential failures and invalid/expired tokens logged**; successful token re-auth backend failures are not logged (a dead FTP server must not trip fail2ban); successes only for explicit credential logins (`explicit = token is None`). `reverse_proxy: true` → real client IP = leftmost `X-Forwarded-For` entry via `ws.headers`; else `ws.client.host`.

## Security notes
- `/ws` has no app-level authentication: FTP credentials are the only gate (`auth` message). All other actions require a connected backend (`not_authenticated` otherwise).
- When config `host` is set, `_apply_pinned_host()` forces it and the configured port; client-supplied `host`/`port` are ignored (SSRF protection).
- `allowed_origins` (config) gates the WS handshake by `Origin`; browsers always send it, so cross-site WebSocket hijacking is blocked. Missing `Origin` (curl/scripts) is allowed.
- Auth token payload includes `iat`; `decrypt_auth()` rejects tokens older than `sessionLifetime` (server-side expiry, not just cookie expiry).
- `auth_error` sent to the client is always generic (`Authentication failed`); connection details go to stdout only.
- Re-`auth` disconnects the previous backend; `FTPBackend.connect()` closes a half-open control connection on failure.
- WS frame size is enforced by uvicorn `--ws-max-size` (default 16 MiB; scripts/Dockerfile set 20 MiB for 10 MB base64 chunks). Starlette `WebSocket` has no `max_size` attribute — setting it is a no-op.
- Path traversal in `/i18n/{name}` prevents `..`, `/`, `\`, `:` in filename + `realpath` boundary check.
- XSS prevention: `esc()` in `static/app.js` (`&`, `<`, `>`, `"`, `'` → HTML entities) wraps all FTP-originated data in `innerHTML`.
- Security headers (`nosniff`, `DENY`, `no-referrer`) only active when `use_headers: true` in config. Default off because `FileResponse` + `nosniff` on Windows may serve `.js` as `text/plain` (mimetypes misdetection).
- FTP credentials stored in session memory (server-side) + browser cookie as AES-256-GCM token (key server-only). Plaintext creds never persist in the browser.

## Session management
- `sessions: dict[str, dict]` (in-memory UUID keys). Fields: `backend`, `lock`, `gen`, `cancelled`, `upload_buf`, `upload_path`, `auth_params`, `sid`, `write_task`, `bg_task`.
- `auth_params` saved after auth for auto-reconnect and `/api/download`.
- `download_tokens: OrderedDict[token → {path|paths, sid, ts}]`; TTL 600s, swept on insert, purged for a sid on WS close.

## Client (`static/app.js`)
- `lang.js` loaded first — provides `__()`, `_loadI18n()`, `errorCodeMap`.
- **Ping**: `setInterval(() => send('ping'), 30000)` in `ws.onopen`, cleared on `ws.onclose`.
- **Select mode**: checkboxes via `Ctrl+A` / `Ctrl+click`. Copy/cut/delete/download auto-exit.
- **Clipboard**: `{ paths: [...], cut: bool }`. Paste serial via `pasteNext()`.
- **Op progress** in `#op-bar`: spinner + verb + filename + bar + %. Hides 500ms after `ok`.
- **State in cookies** (`Path=/; SameSite=Lax; Secure` on https): auth, sort, theme, lang, sidebarWidth. Lifetime = `sessionLifetime` (minutes) from `/api/config`, default 180 (3 hours). Helpers `getCookie/setCookie/removeCookie` in `lang.js`; old `sessionStorage` values migrate on first read.
- **Auth cookie is an encrypted token, not credentials**: `auth_ok` returns `token` (AES-256-GCM over `auth_params` + `iat`, format `v1:<base64url(nonce‖ct)>`); client stores it in single `ffm_auth` cookie via `saveAuthToken()`. `ws.onopen` sends `{token}`; server `decrypt_auth()` rebuilds backend and rejects tokens older than `sessionLifetime`. FTP creds never live in browser plaintext. Server key from config `cookieKey` (hex 64 chars) → else env `FFM_COOKIE_KEY` → else no token issued (no persistent session, login form on every reload). Legacy `authHost/authPort/authUser/authPass/authPassive` cookies auto-migrate once, then get removed. `logout` clears `lastAuth` + `ffm_auth`.
- **Token read on `ws.onopen` / form submit** from `lastAuth`; never read form inputs there — after F5 they're empty and would overwrite valid cookie with `""` (causes "login form appears on reload" bug).
- **Sidebar tree** (`#folder-sidebar`): lazy-load via `list_items`, `folderTree = Map<path, {loaded,loading,expanded,items}>`. Root = `basePath` (cwd from `auth_ok`), NOT `/`. Click folder = navigate + expand; chevron = toggle. Files render as leaf rows. Context menu on sidebar items uses `ctxBasePath` (parent dir); select/select_all hidden. Width persisted via `sidebarWidth` cookie, drag handle `#sidebar-resizer` (desktop only). Home (breadcrumb) icon → `navigate('/')` + `collapseFolderTree()`. Top-level placeholder `#empty-root` ("Choose folder") shows when `currentPath === basePath`; `navigateUp` boundary is `basePath`.
- **Splash screen**: `#splash` (logo + spinner) shown on load until `ws.onopen`; prevents login-form flash. `auth-overlay` starts `hidden`.
- **Cache-busting**: `app.js?v=11`, `lang.js?v=11` hardcoded in `index.html`.
- **PWA**: SW registered on `load` from `/sw.js`; `#offline-banner` toggled by `updateOfflineState()` on `online`/`offline` (offline: splash/main/auth-overlay hidden, reconnects on `online`). `ws.onclose` shows `connection_lost` only when `navigator.onLine`; reconnect timer = 2s online only. `connect()` is idempotent (skips while CONNECTING/OPEN).
- **Checksum in properties modal**: MD5 row always shown for files (`renderChecksumRow`); uncomputed → `fa-sync-alt` button, pending → spinner, done → hash + copy icon. Results cached in `checksumCache = Map<path, {algo,hash}|{pending}>` (survives modal close, session-lived). Clicks delegated on `#props-body` (`closest('#props-checksum-btn' / '#props-checksum' / '#props-checksum-icon')`) — the row is replaced via `outerHTML` on `checksum_ok`, so per-element listeners would be lost.
- `esc()` function for HTML-escaping user-controlled data in `innerHTML`.

## Tailwind / i18n / Docker
- Local `tailwind.min.js` in `static/assets/tailwindui/`. No build step. Inline config.
- **No arbitrary values** (`w-[55%]` etc.) on `<col>` — local CDN won't generate them. Use CSS `th:nth-child()` instead.
- Dark mode: `html.dataset.theme` → MutationObserver syncs `dark` class.
- i18n: add JSON to `static/i18n/` + restart. `__(key, arg0...)` replaces `{0}`, `{1}`. HTML attrs: `data-i18n`, `data-i18n-placeholder`, `data-i18n-title`. Missing key → English.
- Docker: `docker compose up -d`. Config volume-mounted; edits picked up on page reload.
- All static routes: `Cache-Control: no-cache`.
- **PWA**: `/manifest.webmanifest` (static base; config `title` overrides **both** `name` and `short_name` — Android launchers read `short_name`, desktop install dialogs `name`; `application/manifest+json`), `/sw.js` (`text/javascript`, `Service-Worker-Allowed: /`). Icons `static/assets/icons/` served by the `/assets` mount. SW (`static/sw.js`): precaches shell, network-first for everything except `/assets/icons/*` and `/assets/fontawesome/webfonts/*` (cache-first); `/ws` and `/api/*` never intercepted. Shell only — no FTP data cached. Needs HTTPS/localhost. Installed shortcuts keep cached name → reinstall after changing `title`.
