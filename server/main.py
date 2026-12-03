import uuid
import json
import asyncio
import os
import base64
import secrets
import zipfile
import tempfile
import time
import threading
from collections import OrderedDict
from io import BytesIO
from datetime import datetime
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse, Response
from fastapi.staticfiles import StaticFiles
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from typing import Optional
from server.backends import BackendFactory, BackendError, FileBackend
from server.backends.base import ProgressCB

app = FastAPI()

app.mount("/assets", StaticFiles(directory=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "assets")), name="assets")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sessions: dict[str, dict] = {}
download_tokens: OrderedDict = OrderedDict()
DOWNLOAD_TOKEN_TTL = 600
CHECKSUM_ALGO = "md5"


def load_config():
    path = os.path.join(ROOT, "config", "config.yaml")
    if not os.path.isfile(path):
        return {}
    cfg = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if ":" not in line:
                continue
            key, _, val = line.partition(":")
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if val == "true":
                val = True
            elif val == "false":
                val = False
            elif val.isdigit() or (val.startswith("-") and val[1:].isdigit()):
                val = int(val)
            cfg[key] = val
    return cfg


_USE_HEADERS = load_config().get("use_headers", False)

_AUTH_LOGGING = load_config().get("auth_logging", "fails")
_REVERSE_PROXY = load_config().get("reverse_proxy", False)
_LOG_LOCK = threading.Lock()
AUTH_LOG_PATH = os.path.join(ROOT, "config", "auth.log")


def _client_ip(ws) -> str:
    if _REVERSE_PROXY:
        xff = ws.headers.get("x-forwarded-for")
        if xff:
            first = xff.split(",")[0].strip()
            if first:
                return first
    client = ws.client
    return client.host if client else "unknown"


def _clean_log_field(value) -> str:
    """Keep the auth log one line per attempt (fail2ban-safe).

    Newlines and colons are stripped so a crafted login cannot forge a second
    log entry or inject a fake ``Client: <ip> - ...`` fragment.
    """
    safe = str(value or "").replace("\r", " ").replace("\n", " ").replace(":", " ")
    return safe[:64]


def _log_auth(ip: str, login: str, status: str) -> None:
    if _AUTH_LOGGING == "none":
        return
    if _AUTH_LOGGING == "fails" and status != "failed":
        return
    ts = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    line = f"{ts} - Client: {_clean_log_field(ip)} - Login: {_clean_log_field(login)} - Status: {status}\n"
    with _LOG_LOCK:
        try:
            with open(AUTH_LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            # config/ may be a read-only or non-writable mount (e.g. non-root
            # container user). Authentication must not fail because of logging.
            pass


def norm_path(path: str) -> str:
    if not path:
        return "/"
    path = path.replace("\\", "/")
    parts = [p for p in path.split("/") if p and p != "."]
    stack: list[str] = []
    for p in parts:
        if p == "..":
            if stack:
                stack.pop()
        else:
            stack.append(p)
    return "/" + "/".join(stack) if stack else "/"


_COOKIE_KEY: Optional[bytes] = None


def get_cookie_key() -> Optional[bytes]:
    global _COOKIE_KEY
    if _COOKIE_KEY is not None:
        return _COOKIE_KEY
    cfg = load_config()
    raw = cfg.get("cookieKey") or os.environ.get("FFM_COOKIE_KEY") or ""
    if raw:
        _COOKIE_KEY = bytes.fromhex(raw) if len(raw) == 64 else raw.encode("utf-8")
    return _COOKIE_KEY


def _session_lifetime_minutes() -> int:
    try:
        return int(load_config().get("sessionLifetime") or 180)
    except (TypeError, ValueError):
        return 180


def encrypt_auth(params: dict) -> Optional[str]:
    key = get_cookie_key()
    if key is None:
        return None
    payload = dict(params)
    payload["iat"] = int(time.time())
    nonce = secrets.token_bytes(12)
    ct = AESGCM(key).encrypt(nonce, json.dumps(payload).encode("utf-8"), None)
    return "v1:" + base64.urlsafe_b64encode(nonce + ct).decode("ascii")


def decrypt_auth(token: str) -> Optional[dict]:
    if not token.startswith("v1:"):
        return None
    try:
        blob = base64.urlsafe_b64decode(token[3:].encode("ascii"))
        nonce, ct = blob[:12], blob[12:]
        data = AESGCM(get_cookie_key()).decrypt(nonce, ct, None)
        params = json.loads(data.decode("utf-8"))
        if not isinstance(params, dict):
            return None
        issued = int(params.get("iat") or 0)
        if time.time() - issued > _session_lifetime_minutes() * 60:
            return None
        return params
    except Exception:
        return None


def _auth_port(value) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise BackendError("Invalid port")
    if not 0 < port < 65536:
        raise BackendError("Invalid port")
    return port


def _apply_pinned_host(cfg: dict, params: dict) -> dict:
    """When config defines host, the client cannot choose another target."""
    host = cfg.get("host")
    if not host:
        return params
    params = dict(params)
    params["host"] = str(host)
    try:
        params["port"] = int(cfg.get("port") or 21)
    except (TypeError, ValueError):
        params["port"] = 21
    return params


def _origin_allowed(ws: WebSocket) -> bool:
    configured = load_config().get("allowed_origins") or ""
    allowed = {o.strip().rstrip("/") for o in str(configured).split(",") if o.strip()}
    if not allowed:
        return True
    origin = ws.headers.get("origin")
    # Browsers always send Origin; non-browser clients (curl, scripts) are not
    # affected by cross-site WebSocket hijacking, so a missing header is allowed.
    if not origin:
        return True
    return origin.rstrip("/") in allowed



async def handle_msg(ws: WebSocket, data: dict, sess: dict):
    action = data.get("action", "")
    params = data.get("params", {})

    if action == "ping":
        await ws.send_json({"type": "pong"})
        be = sess.get("backend")
        if be:
            lock = sess["lock"]
            async def _noop():
                async with lock:
                    try:
                        await be.noop()
                    except Exception:
                        pass
            asyncio.ensure_future(_noop())
        return

    if action == "cancel":
        sess["cancelled"] = True
        sess["gen"] += 1
        sess["upload_buf"] = None
        sess["upload_path"] = None

        be = sess.get("backend")
        if be:
            await be.cancel()
            sess["backend"] = None

        for key in ("write_task", "bg_task"):
            t = sess.get(key)
            if t and not t.done():
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass
                sess[key] = None

        sess["lock"] = asyncio.Lock()
        await ws.send_json({"type": "ok"})
        return

    be: Optional[FileBackend] = sess.get("backend")
    lock = sess["lock"]

    async with lock:
        if action == "auth":
            token = params.get("token") if isinstance(params, dict) else None
            explicit = not token
            login = params.get("user", "") if explicit else ""
            ip = _client_ip(ws)
            cfg = load_config()
            backend_type = cfg.get("backend", "ftp")
            try:
                if token:
                    auth_params = decrypt_auth(token)
                    if not auth_params:
                        _log_auth(ip, "", "failed")
                        await ws.send_json({"type": "auth_error", "msg": "Session expired. Please log in again."})
                        return
                    backend_type = auth_params.get("backend", backend_type)
                    params = auth_params
                elif not isinstance(params, dict):
                    params = {}
                params = _apply_pinned_host(cfg, params)
                params["port"] = _auth_port(params.get("port", 21))

                # Never leave a previous FTP control connection open.
                old = sess.get("backend")
                if old is not None:
                    sess["backend"] = None
                    try:
                        await old.disconnect()
                    except Exception:
                        pass

                be = await BackendFactory.create(backend_type, params)
                sess["backend"] = be
                auth_params = {k: params[k] for k in ("host", "port", "user", "pass", "passive") if k in params}
                auth_params["backend"] = backend_type
                sess["auth_params"] = auth_params
                cwd = await be.getcwd()
                items = await be.list_dir(cwd)
                token = encrypt_auth(auth_params)
                msg = {"type": "auth_ok", "cwd": cwd, "items": [i.to_dict() for i in items]}
                if token:
                    msg["token"] = token
                await ws.send_json(msg)
                if explicit:
                    _log_auth(ip, login, "success")
            except (BackendError, Exception) as e:
                # Details go to the server console only; the client gets a
                # generic message so internal hosts/ports are not disclosed.
                print(f"auth failed from {_clean_log_field(ip)}: {e}", flush=True)
                if explicit:
                    # Transient backend failures during token re-auth are not
                    # logged, so a dead FTP server cannot trip fail2ban.
                    _log_auth(ip, login, "failed")
                await ws.send_json({"type": "auth_error", "msg": "Authentication failed"})
            return

        if be is None:
            auth = sess.get("auth_params")
            if auth:
                try:
                    be = await BackendFactory.create(auth.get("backend", "ftp"), auth)
                    sess["backend"] = be
                except Exception:
                    pass
            if sess.get("backend") is None:
                await ws.send_json({"type": "error", "code": "not_authenticated", "msg": "Not authenticated"})
                return

        async def _op_progress(current: int, total: int, name: str) -> None:
            if sess.get("cancelled"):
                return
            try:
                await ws.send_json({
                    "type": "op_progress", "current": current, "total": total, "name": name
                })
            except Exception:
                pass

        try:
            if action == "list":
                path = norm_path(params.get("path", ""))
                items = await be.list_dir(path)
                await ws.send_json({"type": "list_ok", "path": path, "items": [i.to_dict() for i in items]})

            elif action == "list_items":
                path = norm_path(params.get("path", ""))
                items = await be.list_dir(path)
                await ws.send_json({"type": "list_items_ok", "path": path, "items": [i.to_dict() for i in items]})

            elif action == "mkdir":
                p = norm_path(params["path"])
                await be.mkdir(p)
                await ws.send_json({"type": "ok"})

            elif action == "rmdir":
                p = norm_path(params["path"])
                gen = sess["gen"]

                async def _do_rmdir():
                    try:
                        await be.rmdir(p, progress_cb=_op_progress)
                        if sess.get("gen") == gen and not sess.get("cancelled"):
                            await ws.send_json({"type": "ok"})
                    except Exception:
                        if sess.get("gen") == gen and not sess.get("cancelled"):
                            await ws.send_json({"type": "error", "msg": "rmdir failed"})
                    finally:
                        sess.pop("bg_task", None)

                sess["bg_task"] = asyncio.create_task(_do_rmdir())

            elif action == "delete":
                p = norm_path(params["path"])
                await be.delete(p)
                await ws.send_json({"type": "ok"})

            elif action == "move":
                src = norm_path(params["source"])
                dst_dir = norm_path(params["dest"])
                name = src.rsplit("/", 1)[-1]
                dst = dst_dir.rstrip("/") + "/" + name
                if not params.get("confirm_overwrite"):
                    if await be.exists(dst):
                        await ws.send_json({"type": "file_exists", "name": name, "context": "move", "source": src, "dest": dst_dir})
                        return
                gen = sess["gen"]

                async def _do_move():
                    try:
                        await be.rename(src, dst)
                        if sess.get("gen") == gen and not sess.get("cancelled"):
                            await ws.send_json({"type": "ok"})
                    except Exception:
                        if sess.get("gen") == gen and not sess.get("cancelled"):
                            await ws.send_json({"type": "error", "msg": "Move failed"})
                    finally:
                        sess.pop("bg_task", None)

                sess["bg_task"] = asyncio.create_task(_do_move())

            elif action == "rename":
                src = norm_path(params["source"])
                dst = norm_path(params["dest"])
                await be.rename(src, dst)
                await ws.send_json({"type": "ok"})

            elif action == "copy":
                src = norm_path(params["source"])
                dst_dir = norm_path(params["dest"])
                name = src.rsplit("/", 1)[-1]
                dst = dst_dir.rstrip("/") + "/" + name
                if not params.get("confirm_overwrite"):
                    if await be.exists(dst):
                        await ws.send_json({"type": "file_exists", "name": name, "context": "copy", "source": src, "dest": dst_dir})
                        return
                gen = sess["gen"]

                async def _do_copy():
                    try:
                        await be.copy(src, dst, progress_cb=_op_progress)
                        if sess.get("gen") == gen and not sess.get("cancelled"):
                            await ws.send_json({"type": "ok"})
                    except Exception:
                        if sess.get("gen") == gen and not sess.get("cancelled"):
                            await ws.send_json({"type": "error", "msg": "Copy failed"})
                    finally:
                        sess.pop("bg_task", None)

                sess["bg_task"] = asyncio.create_task(_do_copy())

            elif action == "checksum":
                p = norm_path(params["path"])
                parent = p.rsplit("/", 1)[0] if "/" in p else "/"
                name = p.rsplit("/", 1)[-1]
                items = await be.list_dir(parent)
                item = next((i for i in items if i.name == name), None)
                if not item or item.type != "file":
                    await ws.send_json({"type": "error", "msg": "Checksum available for files only"})
                    return
                gen = sess["gen"]

                async def _do_checksum():
                    try:
                        h = await be.checksum(p, CHECKSUM_ALGO)
                        if sess.get("gen") == gen and not sess.get("cancelled"):
                            await ws.send_json({"type": "checksum_ok", "path": p, "algo": CHECKSUM_ALGO, "hash": h})
                    except Exception:
                        if sess.get("gen") == gen and not sess.get("cancelled"):
                            await ws.send_json({"type": "error", "code": "checksum_failed", "msg": "Checksum failed", "path": p})
                    finally:
                        sess.pop("bg_task", None)

                sess["bg_task"] = asyncio.create_task(_do_checksum())

            elif action == "upload_start":
                sess["cancelled"] = False
                p = norm_path(params["path"])
                if not params.get("confirm_overwrite"):
                    name = p.rsplit("/", 1)[-1]
                    if await be.exists(p):
                        await ws.send_json({"type": "file_exists", "name": name, "context": "upload"})
                        return
                sess["upload_buf"] = BytesIO()
                sess["upload_path"] = p
                await ws.send_json({"type": "upload_started"})

            elif action == "upload_chunk":
                buf = sess.get("upload_buf")
                if buf is None:
                    await ws.send_json({"type": "error", "code": "no_active_upload", "msg": "No active upload"})
                    return
                raw = base64.b64decode(params["data"])
                buf.write(raw)
                await ws.send_json({"type": "chunk_ok"})

            elif action == "upload_end":
                if sess.get("cancelled"):
                    return
                buf = sess.get("upload_buf")
                path = sess.get("upload_path")
                sess["upload_buf"] = None
                sess["upload_path"] = None
                if buf is None or path is None:
                    await ws.send_json({"type": "error", "code": "no_active_upload", "msg": "No active upload"})
                    return

                gen = sess["gen"]

                async def _do_write():
                    try:
                        await asyncio.wait_for(be.write_bytes(path, buf), timeout=300)
                        if sess.get("gen") == gen and not sess.get("cancelled"):
                            await ws.send_json({"type": "ok"})
                    except asyncio.CancelledError:
                        pass
                    except Exception:
                        if sess.get("gen") == gen and not sess.get("cancelled"):
                            await ws.send_json({"type": "error", "msg": "Upload failed"})
                    finally:
                        buf.close()
                        sess["write_task"] = None

                sess["write_task"] = asyncio.create_task(_do_write())

            elif action == "download_request":
                p = norm_path(params["path"])
                token = uuid.uuid4().hex
                _sweep_tokens()
                download_tokens[token] = {"path": p, "sid": sess["sid"], "ts": time.time()}
                await ws.send_json({"type": "download_ready", "token": token})

            elif action == "download_zip_request":
                paths = [norm_path(p) for p in params.get("paths", [])]
                if not paths:
                    await ws.send_json({"type": "error", "msg": "No paths provided"})
                    return
                token = uuid.uuid4().hex
                _sweep_tokens()
                download_tokens[token] = {"paths": paths, "sid": sess["sid"], "zip": True, "ts": time.time()}
                await ws.send_json({"type": "download_ready", "token": token, "zip": True})

            elif action == "properties":
                p = norm_path(params["path"])
                parent = p.rsplit("/", 1)[0] if "/" in p else "/"
                items = await be.list_dir(parent)
                name = p.rsplit("/", 1)[-1]
                item = next((i for i in items if i.name == name), None)
                if item:
                    d = item.to_dict()
                    d["path"] = p
                    await ws.send_json({"type": "props_ok", "props": d})
                else:
                    await ws.send_json({"type": "error", "code": "item_not_found", "msg": "Item not found"})

            else:
                await ws.send_json({"type": "error", "msg": f"Unknown action: {action}"})

        except BackendError as e:
            if not getattr(be, "is_connected", lambda: True)():
                sess["backend"] = None
            if not sess.get("cancelled"):
                await ws.send_json({"type": "error", "msg": str(e)})
        except Exception as e:
            if not getattr(be, "is_connected", lambda: True)():
                sess["backend"] = None
            if not sess.get("cancelled"):
                await ws.send_json({"type": "error", "msg": str(e)})


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    if not _origin_allowed(ws):
        await ws.close(code=1008)
        return
    await ws.accept()
    sid = str(uuid.uuid4())
    sess: dict = {"backend": None, "lock": asyncio.Lock(), "upload_buf": None, "upload_path": None, "sid": sid, "cancelled": False, "gen": 0, "write_task": None, "bg_task": None}
    sessions[sid] = sess
    try:
        while True:
            raw = await ws.receive_text()
            data = json.loads(raw)
            await handle_msg(ws, data, sess)
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        sessions.pop(sid, None)
        for stale in [k for k, v in download_tokens.items() if v.get("sid") == sid]:
            download_tokens.pop(stale, None)
        for key in ("write_task", "bg_task"):
            t = sess.get(key)
            if t and not t.done():
                t.cancel()
                sess[key] = None
        ubuf = sess.get("upload_buf")
        if ubuf:
            try:
                ubuf.close()
            except Exception:
                pass
        be = sess.get("backend")
        if be:
            try:
                await be.disconnect()
            except Exception:
                pass


def no_cache(resp: Response):
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    if _USE_HEADERS:
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@app.get("/")
async def index():
    return no_cache(FileResponse(os.path.join(ROOT, "static", "index.html")))


@app.get("/style.css")
async def style():
    return no_cache(FileResponse(os.path.join(ROOT, "static", "style.css")))


@app.get("/app.js")
async def script():
    return no_cache(FileResponse(os.path.join(ROOT, "static", "app.js")))


@app.get("/lang.js")
async def lang_script():
    return no_cache(FileResponse(os.path.join(ROOT, "static", "lang.js")))


@app.get("/favicon.ico")
async def favicon():
    return no_cache(FileResponse(os.path.join(ROOT, "static", "favicon.ico")))


@app.get("/logo.png")
async def logo():
    return no_cache(FileResponse(os.path.join(ROOT, "static", "logo.png")))


@app.get("/manifest.webmanifest")
async def manifest():
    path = os.path.join(ROOT, "static", "manifest.webmanifest")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {"name": "FFM", "short_name": "FFM", "start_url": "/", "scope": "/", "display": "standalone"}
    title = load_config().get("title")
    if title:
        data["name"] = str(title)
        # Android launchers show short_name, desktop install dialogs show name.
        data["short_name"] = str(title)
    return no_cache(JSONResponse(data, media_type="application/manifest+json"))


@app.get("/sw.js")
async def service_worker():
    resp = no_cache(FileResponse(os.path.join(ROOT, "static", "sw.js"), media_type="text/javascript"))
    # Let the worker control the whole origin even if the script is served from a subpath later.
    resp.headers["Service-Worker-Allowed"] = "/"
    return resp


@app.get("/i18n/{name}")
async def i18n_file(name: str):
    if ".." in name or "/" in name or "\\" in name or ":" in name:
        return JSONResponse({"error": "not found"}, status_code=404)
    path = os.path.join(ROOT, "static", "i18n", name)
    real = os.path.realpath(path)
    allowed = os.path.realpath(os.path.join(ROOT, "static", "i18n"))
    if not real.startswith(allowed) or not os.path.isfile(real):
        return JSONResponse({"error": "not found"}, status_code=404)
    return no_cache(FileResponse(real))


@app.get("/api/config")
async def api_config():
    cfg = load_config()
    return {
        "host": cfg.get("host") or "",
        "port": cfg.get("port") or 0,
        "passive": cfg.get("passive") if "passive" in cfg else None,
        "title": cfg.get("title") or "",
        "sessionLifetime": cfg.get("sessionLifetime") or 180,
        "version": os.environ.get("FFM_VERSION") or "",
    }


@app.get("/api/i18n")
async def api_i18n():
    i18n_dir = os.path.join(ROOT, "static", "i18n")
    if not os.path.isdir(i18n_dir):
        return []
    codes = []
    for f in os.listdir(i18n_dir):
        if f.endswith(".json"):
            codes.append(f[:-5])
    return sorted(codes)


def _sweep_tokens():
    now = time.time()
    while download_tokens:
        info = next(iter(download_tokens.values()))
        if now - info["ts"] <= DOWNLOAD_TOKEN_TTL:
            break
        download_tokens.popitem(last=False)


def _iter_file(f, chunk_size: int = 65536):
    while True:
        data = f.read(chunk_size)
        if not data:
            break
        yield data


@app.get("/api/download")
async def api_download(token: str):
    info = download_tokens.pop(token, None)
    if info is None:
        return {"error": "Invalid or expired token"}
    if time.time() - info["ts"] > DOWNLOAD_TOKEN_TTL:
        return {"error": "Invalid or expired token"}
    sess = sessions.get(info["sid"])
    if sess is None:
        return {"error": "Session expired"}
    auth = sess.get("auth_params")
    if auth is None:
        return {"error": "No auth data"}

    backend_type = auth.get("backend", "ftp")
    try:
        be = await BackendFactory.create(backend_type, auth)
    except BackendError as e:
        return {"error": f"Connect failed: {e}"}

    try:
        if info.get("zip"):
            paths = info["paths"]
            now = datetime.now().strftime("%d%m%Y%H%M%S")
            zip_name = f"download-{now}.zip"

            collected = await be.collect_paths(paths)
            tmp = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024)
            try:
                with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as zf:
                    for fp, arc_name in collected:
                        dst = zf.open(arc_name, "w")
                        async for chunk in be.stream_bytes(fp):
                            dst.write(chunk)
                        dst.close()
            except BackendError:
                tmp.close()
                raise
            tmp.seek(0, 2)
            size = tmp.tell()
            tmp.seek(0)

            async def _zip_stream():
                try:
                    for chunk in _iter_file(tmp):
                        yield chunk
                finally:
                    tmp.close()
                    await be.disconnect()

            return StreamingResponse(_zip_stream(), media_type="application/zip", headers={
                "Content-Disposition": f'attachment; filename="{zip_name}"',
                "Content-Length": str(size),
            })

        else:
            path = info["path"]
            name = path.rsplit("/", 1)[-1] or "download"
            headers = {"Content-Disposition": f'attachment; filename="{name}"'}
            try:
                size = await be.size(path)
                if size is not None:
                    headers["Content-Length"] = str(size)
            except BackendError:
                pass

            async def _file_stream():
                try:
                    async for chunk in be.stream_bytes(path):
                        yield chunk
                finally:
                    await be.disconnect()

            return StreamingResponse(_file_stream(), media_type="application/octet-stream", headers=headers)

    except BackendError as e:
        try:
            await be.disconnect()
        except Exception:
            pass
        return {"error": str(e)}


