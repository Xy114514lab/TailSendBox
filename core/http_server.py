"""TailSendBox HTTP service: Tailscale-only Web UI, JSON API and RFC 7233 downloads."""
from __future__ import annotations

import email.utils
import hmac
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import urllib.parse
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    from core.config import BASE_DIR, DATA_DIR
    from core.localsend import send_text
    from core.peer import get_or_create_node_id
    from core.qr import render_svg as render_qr_svg
    from core.search import RemoteFileIndex, resolve_search_file, task_path_allowed, _is_reparse_or_symlink
    from core.taildrop import receive_via_taildrop
    from core.tailscale import get_status, identify_client_device, resolve_target_devices
    from core.ui import PAGE_HTML
except ImportError:
    from config import BASE_DIR, DATA_DIR
    from localsend import send_text
    from peer import get_or_create_node_id
    from qr import render_svg as render_qr_svg
    from search import RemoteFileIndex, resolve_search_file, task_path_allowed, _is_reparse_or_symlink
    from taildrop import receive_via_taildrop
    from tailscale import get_status, identify_client_device, resolve_target_devices
    from ui import PAGE_HTML


STREAM_CHUNK = 256 * 1024
DEFAULT_MAX_UPLOAD_MB = 2048
MAX_JSON_BODY = 2 * 1024 * 1024  # 2 MiB guard for JSON APIs
MAX_INBOX_ZIP_BYTES = 512 * 1024 * 1024  # 512 MiB guard for on-the-fly inbox zip
IGNORE_SUFFIXES = {".tmp", ".part", ".crdownload"}

# Strictly whitelisted inline-preview extensions (never allow HTML/SVG/JS inline to prevent XSS)
SAFE_INLINE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".pdf": "application/pdf",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
    ".json": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
    ".csv": "text/plain; charset=utf-8",
}

ALLOWED_NETWORKS = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
)

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "SAMEORIGIN",
    "Referrer-Policy": "no-referrer",
}


def client_allowed(ip_text: str) -> bool:
    """True only for Tailscale CGNAT, IPv4 loopback or IPv6 loopback clients."""
    try:
        addr = ipaddress.ip_address(str(ip_text))
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr in network for network in ALLOWED_NETWORKS)


def safe_filename(name: str) -> str:
    """Strip directories, control characters and Windows-invalid characters."""
    text = urllib.parse.unquote(str(name or ""))
    text = text.replace("\\", "/").rsplit("/", 1)[-1]
    text = "".join(
        ch for ch in text if ch not in '\\/:*?"<>|' and ord(ch) >= 32
    ).strip(" .")
    if not text or text in (".", ".."):
        text = "upload.bin"
    if len(text) > 180:
        suffix = Path(text).suffix
        text = text[: max(1, 180 - len(suffix))] + suffix
    return text


def content_disposition(filename: str, inline: bool = False) -> str:
    """RFC 5987 header: ASCII fallback plus UTF-8 filename*."""
    clean = "".join(ch for ch in str(filename) if ch not in "\r\n\t")
    ascii_name = clean.encode("ascii", "ignore").decode("ascii") or "download"
    quoted = ascii_name.replace("\\", "\\\\").replace('"', '\\"')
    utf8_name = urllib.parse.quote(clean, safe="")
    kind = "inline" if inline else "attachment"
    return f'{kind}; filename="{quoted}"; filename*=UTF-8\'\'{utf8_name}'


def unique_path(directory: Path, name: str) -> Path:
    candidate = directory / name
    if not candidate.exists():
        return candidate
    stem, suffix = Path(name).stem, Path(name).suffix
    for index in range(1, 10000):
        candidate = directory / f"{stem}_{index}{suffix}"
        if not candidate.exists():
            return candidate
    return directory / f"{stem}_{int(time.time())}{suffix}"


def delete_task_file(task: dict, cfg: dict, db=None) -> bool:
    """Remove the backing file only when it lives inside outbox/upload dirs and has no other active task refs."""
    cfg = cfg or {}
    if db is not None and task.get("file_path"):
        try:
            if db.count_file_refs(task["file_path"], exclude_task_id=str(task.get("id") or "")) > 0:
                return False
        except Exception:
            return False
    roots = []
    for key in ("outbox_dir", "upload_dir"):
        raw = cfg.get(key)
        if raw:
            roots.append(Path(raw).resolve())
    try:
        target = Path(task.get("file_path") or "").resolve()
    except OSError:
        return False
    for root in roots:
        try:
            if root == target.parent or root in target.parents:
                if target.is_file():
                    target.unlink()
                    return True
        except OSError:
            continue
    return False


class HTTPContext:
    """Data shared between the daemon, the CLI and every HTTP handler."""

    def __init__(self, cfg: dict, db, daemon=None, ts_ip: str = "", port: int = 53318):
        self.cfg = cfg
        self.db = db
        self.daemon = daemon
        self.ts_ip = ts_ip
        self.port = port
        self.search_index = RemoteFileIndex()
        self.session_key = secrets.token_bytes(32)
        self.node_id = get_or_create_node_id()
        self._peer_msg_lock = threading.Lock()
        self._peer_seen_msgs: dict[str, float] = {}


class TailSendHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, ctx: HTTPContext):
        self.ctx = ctx
        super().__init__(address, TailSendRequestHandler)


class TailSendRequestHandler(BaseHTTPRequestHandler):
    server_version = "TailSendBox/3.1"
    protocol_version = "HTTP/1.1"

    # ---------- plumbing ----------

    @property
    def app(self) -> HTTPContext:
        return self.server.ctx

    def version_string(self) -> str:
        return self.server_version

    def _max_upload_bytes(self) -> int:
        mb = int(self.app.cfg.get("max_upload_mb") or DEFAULT_MAX_UPLOAD_MB)
        return max(1, mb) * 1024 * 1024

    def log_message(self, fmt: str, *args) -> None:
        # Request lines can include tokens, filenames, search terms and QR text.
        print("[http] request", flush=True)

    def _guard(self, require_auth: bool = True) -> bool:
        client = self.client_address[0] if self.client_address else ""
        if not client_allowed(client):
            print(f"[http] blocked client", flush=True)
            self._send_json(403, {"error": "forbidden: client ip not allowed"})
            return False
        if not require_auth:
            return True
        expected = str(self.app.cfg.get("auth_token") or "").strip()
        if not expected:
            return True
        provided = self._extract_token()
        if provided and hmac.compare_digest(provided.encode(), expected.encode()):
            return True
        if not provided and self._valid_session(expected):
            return True
        self._send_json(401, {"error": "unauthorized: valid auth_token required"})
        return False

    def _extract_token(self) -> str:
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        header_tok = self.headers.get("X-Auth-Token") or ""
        if header_tok.strip():
            return header_tok.strip()
        return ""

    def _session_value(self, expected: str, expiry: str) -> str:
        payload = json.dumps([expected, expiry, self.client_address[0], self.headers.get("Host")])
        return expiry + "." + hmac.digest(self.app.session_key, payload.encode(), "sha256").hex()

    def _valid_session(self, expected: str) -> bool:
        for item in self.headers.get("Cookie", "").split(";"):
            key, _, value = item.strip().partition("=")
            if key != "tsb_session" or not re.fullmatch(r"[0-9]{10}[.][a-f0-9]{64}", value):
                continue
            expiry = value[:10]
            return int(expiry) > time.time() and hmac.compare_digest(
                value, self._session_value(expected, expiry)
            )
        return False

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        extra: dict | None = None,
        include_body: bool = True,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)) if include_body else "0")
        for key, value in SECURITY_HEADERS.items():
            self.send_header(key, value)
        for key, value in (extra or {}).items():
            self.send_header(str(key), str(value))
        self.end_headers()
        if include_body and body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _send_json(
        self,
        status: int,
        payload,
        include_body: bool = True,
        extra: dict | None = None,
    ) -> None:
        def public(value, nested=False):
            if isinstance(value, list):
                return [public(item, True) for item in value]
            if isinstance(value, dict):
                return {
                    key: ("operation failed" if item and (
                        key in ("last_error", "tailscale_error") or
                        (key == "error" and (nested or "ok" in value))
                    ) else public(item, True))
                    for key, item in value.items()
                    if key not in ("file_path", "stdout", "stderr")
                }
            return value

        body = json.dumps(public(payload), ensure_ascii=False).encode("utf-8")
        headers = {"Cache-Control": "no-store"}
        if extra:
            headers.update(extra)
        self._send_bytes(
            status,
            body,
            "application/json; charset=utf-8",
            headers,
            include_body,
        )

    def _content_length(self, max_bytes: int) -> int | None:
        raw = self.headers.get("Content-Length")
        if not raw:
            return 0
        try:
            length = int(raw)
        except ValueError:
            return None
        if length < 0 or length > max_bytes:
            return None
        return length

    def _read_body(self, max_bytes: int = MAX_JSON_BODY) -> bytes | None:
        length = self._content_length(max_bytes)
        if length is None:
            return None
        if length == 0:
            return b""
        return self.rfile.read(length)

    def _read_json(self) -> dict | None:
        body = self._read_body(MAX_JSON_BODY)
        if body is None:
            return None
        if not body:
            return {}
        try:
            data = json.loads(body.decode("utf-8", "replace"))
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _query_params(self) -> dict[str, list[str]]:
        return urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)

    # ---------- routing ----------

    def do_GET(self) -> None:
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if path in ("/", "/index.html"):
            if not self._guard(require_auth=False):
                return
            self._send_bytes(
                200,
                PAGE_HTML.encode("utf-8"),
                "text/html; charset=utf-8",
                {"Cache-Control": "no-store"},
            )
            return
        if path.startswith("/assets/"):
            if not self._guard(require_auth=False):
                return
            self._serve_asset(path[len("/assets/"):])
            return
        if path == "/api/node":
            if not self._guard(require_auth=False):
                return
            self._send_json(
                200,
                {
                    "node_id": self.app.node_id,
                    "name": str(self.app.cfg.get("sender_alias") or "TailSendBox"),
                    "version": "2.2",
                    "proto": 1,
                },
            )
            return
        if not self._guard():
            return
        if path == "/api/status":
            self._api_status()
        elif path == "/api/files":
            public_tasks = [
                {k: v for k, v in task.items() if k != "file_path"}
                for task in self.app.db.list_tasks(include_done=True)
            ]
            self._send_json(200, public_tasks)
        elif path == "/api/incoming":
            self._api_incoming()
        elif path == "/api/notes":
            self._send_json(200, self.app.db.list_notes(limit=50))
        elif path == "/api/inbox":
            self._api_inbox()
        elif path == "/api/inbox/zip":
            self._api_inbox_zip()
        elif path == "/api/qr":
            self._api_qr()
        elif path == "/api/search":
            self._api_search()
        elif path == "/api/search/dl":
            self._download_search_file(include_body=True)
        elif path.startswith("/dl/"):
            self._download_task(path[len("/dl/"):], include_body=True)
        elif path.startswith("/inbox/"):
            self._download_inbox(path[len("/inbox/"):], include_body=True)
        else:
            self._send_json(404, {"error": "not found"})

    def do_HEAD(self) -> None:
        if not self._guard():
            return
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if path.startswith("/dl/"):
            self._download_task(path[len("/dl/"):], include_body=False)
        elif path.startswith("/inbox/"):
            self._download_inbox(path[len("/inbox/"):], include_body=False)
        elif path == "/api/search/dl":
            self._download_search_file(include_body=False)
        else:
            self._send_json(404, {"error": "not found"}, include_body=False)

    def do_POST(self) -> None:
        if not self._guard():
            return
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if path == "/api/login":
            expected = str(self.app.cfg.get("auth_token") or "").strip()
            if not expected or not self._extract_token():
                self._send_json(401, {"error": "authorization header required"})
                return
            session = self._session_value(expected, str(int(time.time()) + 8 * 3600))
            self._send_json(200, {"ok": True}, extra={
                "Set-Cookie": f"tsb_session={session}; Path=/; HttpOnly; SameSite=Strict"
            })
        elif path.startswith("/api/push/"):
            self._api_push(path[len("/api/push/"):])
        elif path.startswith("/api/mark/"):
            self._api_mark(path[len("/api/mark/"):])
        elif path == "/api/upload":
            self._api_upload()
        elif path == "/api/peer/recv":
            self._api_peer_recv()
        elif path == "/api/notes":
            self._api_add_note()
        elif path.startswith("/api/notes/delete/"):
            self._api_delete_note(path[len("/api/notes/delete/"):])
        elif path.startswith("/api/inbox/delete/"):
            self._api_delete_inbox(path[len("/api/inbox/delete/"):])
        elif path == "/api/taildrop/receive":
            self._api_taildrop_receive()
        elif path == "/api/clear-done":
            self._api_clear_done()
        elif path == "/api/search/reindex":
            self._api_search_reindex()
        elif path == "/api/search/enqueue":
            self._api_search_enqueue()
        else:
            self._send_json(404, {"error": "not found"})

    def do_DELETE(self) -> None:
        if not self._guard():
            return
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if path.startswith("/api/notes/"):
            self._api_delete_note(path[len("/api/notes/"):])
        elif path.startswith("/api/inbox/"):
            self._api_delete_inbox(path[len("/api/inbox/"):])
        else:
            self._send_json(404, {"error": "not found"})

    # ---------- status, qr & inbox ----------

    def _serve_asset(self, raw_name: str) -> None:
        name = safe_filename(raw_name)
        ext = Path(name).suffix.lower()
        mime_map = {".png": "image/png", ".webp": "image/webp", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
        ctype = mime_map.get(ext)
        if not ctype:
            self._send_json(404, {"error": "asset not found"})
            return
        assets_dir = (BASE_DIR / "assets").resolve()
        target = (assets_dir / name).resolve()
        if target.parent != assets_dir or not target.is_file():
            self._send_json(404, {"error": "asset not found"})
            return
        try:
            data = target.read_bytes()
        except OSError:
            self._send_json(404, {"error": "asset not found"})
            return
        self._send_bytes(200, data, ctype, {"Cache-Control": "public, max-age=86400"})

    def _caller_device(self, ts: dict | None = None) -> dict | None:
        ts_data = ts if ts is not None else get_status(self.app.cfg.get("tailscale_exe"))
        client = self.client_address[0] if self.client_address else ""
        return identify_client_device(client, ts_data, self.app.cfg)

    def _api_status(self) -> None:
        ctx = self.app
        ts = get_status(ctx.cfg.get("tailscale_exe"))
        devices = resolve_target_devices(ctx.cfg, ts) if ts.get("ok") else []
        caller = self._caller_device(ts)
        host = self.headers.get("Host") or f"127.0.0.1:{ctx.port}"
        server_url = f"http://{ctx.ts_ip}:{ctx.port}" if ctx.ts_ip else f"http://{host}"
        self._send_json(
            200,
            {
                "self": ts.get("self", {}),
                "caller": caller or {},
                "devices": devices,
                "stats": ctx.db.stats(),
                "server_url": server_url,
                "tailscale_ok": bool(ts.get("ok")),
                "tailscale_error": ts.get("error", ""),
                "auth_required": bool(str(ctx.cfg.get("auth_token") or "").strip()),
            },
        )

    def _api_incoming(self) -> None:
        """List relay/queue tasks specifically addressed to the calling device."""
        caller = self._caller_device()
        if not caller:
            self._send_json(200, [])
            return
        aliases = [
            caller.get("name"),
            caller.get("hostname"),
            caller.get("ip4"),
            "__self__" if caller.get("is_self") else "",
        ]
        tasks = self.app.db.list_tasks_for_target([a for a in aliases if a], include_done=False)
        self._send_json(200, tasks)

    def _api_qr(self) -> None:
        text = (self._query_params().get("text") or [""])[0].strip()
        if not text:
            self._send_json(400, {"error": "missing text parameter"})
            return
        try:
            svg = render_qr_svg(text)
        except ValueError as exc:
            self._send_json(400, {"error": "operation failed"})
            return
        self._send_bytes(
            200,
            svg.encode("utf-8"),
            "image/svg+xml; charset=utf-8",
            {"Cache-Control": "private, max-age=300"},
        )

    def _api_search(self) -> None:
        qs = self._query_params()
        q = (qs.get("q") or [""])[0]
        root_id = (qs.get("root") or [""])[0]
        ext = (qs.get("ext") or [""])[0]
        sort = (qs.get("sort") or ["mtime"])[0]
        try:
            limit = int((qs.get("limit") or ["50"])[0])
        except ValueError:
            limit = 50
        res = self.app.search_index.search(
            self.app.cfg, query=q, root_id=root_id, ext=ext, sort=sort, limit=limit
        )
        for item in res["items"]:
            item["previewable"] = f".{item['ext']}" in SAFE_INLINE_TYPES if item["ext"] else False
        self._send_json(200, res)

    def _api_search_reindex(self) -> None:
        meta = self.app.search_index.ensure_index(self.app.cfg, force=True)
        self._send_json(200, {"ok": True, **meta})

    def _download_search_file(self, include_body: bool) -> None:
        qs = self._query_params()
        root_id = (qs.get("root") or [""])[0]
        rel_path = (qs.get("path") or [""])[0]
        target = resolve_search_file(self.app.cfg, root_id, rel_path)
        if target is None:
            self._send_json(404, {"error": "file not found"}, include_body)
            return
        self._serve_file_range(target, target.name, include_body, inline=self._want_inline())

    def _api_search_enqueue(self) -> None:
        data = self._read_json()
        if data is None:
            self._send_json(400, {"error": "invalid JSON body"})
            return
        root_id = str(data.get("root_id") or "")
        rel_path = str(data.get("rel_path") or "")
        target = resolve_search_file(self.app.cfg, root_id, rel_path)
        if target is None:
            self._send_json(404, {"error": "file not found"})
            return
        mode = str(self.app.cfg.get("default_mode") or self.app.cfg.get("mode") or "auto").lower()
        task = self.app.db.add_task(target, "all", mode=mode, source="search")
        push_res = None
        if data.get("push") and self.app.daemon is not None:
            push_res = self.app.daemon.trigger_push(task["id"], channel="auto")
        self._send_json(200, {"ok": True, "task_id": task["id"], "push": push_res})

    def _upload_dir(self) -> Path:
        return Path(self.app.cfg.get("upload_dir") or (BASE_DIR / "upload")).resolve()

    def _api_inbox(self) -> None:
        upload_dir = self._upload_dir()
        items = []
        if upload_dir.is_dir():
            for entry in sorted(
                upload_dir.iterdir(),
                key=lambda p: p.stat().st_mtime if p.is_file() else 0,
                reverse=True,
            ):
                if _is_reparse_or_symlink(entry) or not entry.is_file() or entry.suffix.lower() in IGNORE_SUFFIXES:
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                items.append(
                    {
                        "name": entry.name,
                        "size": st.st_size,
                        "mtime": st.st_mtime,
                        "previewable": entry.suffix.lower() in SAFE_INLINE_TYPES,
                    }
                )
        self._send_json(200, items[:100])

    def _api_delete_inbox(self, raw_name: str) -> None:
        name = safe_filename(raw_name)
        upload_dir = self._upload_dir()
        target = (upload_dir / name).resolve()
        if target.parent != upload_dir or not target.is_file():
            self._send_json(404, {"error": "file not found"})
            return
        try:
            target.unlink()
        except OSError as exc:
            self._send_json(500, {"error": "operation failed"})
            return
        self._send_json(200, {"ok": True, "deleted": name})

    def _api_inbox_zip(self) -> None:
        upload_dir = self._upload_dir()
        files = []
        total_size = 0
        if upload_dir.is_dir():
            for entry in sorted(upload_dir.iterdir()):
                if _is_reparse_or_symlink(entry) or not entry.is_file() or entry.suffix.lower() in IGNORE_SUFFIXES:
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                total_size += st.st_size
                if total_size > MAX_INBOX_ZIP_BYTES:
                    self._send_json(413, {"error": "inbox too large for zip bundle (max 512 MB)"})
                    return
                files.append(entry)
        if not files:
            self._send_json(404, {"error": "inbox is empty"})
            return

        fd, tmp_name = tempfile.mkstemp(prefix="tsb_inbox_", suffix=".zip")
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED) as zf:
                for f in files:
                    zf.write(f, arcname=f.name)
            self._serve_file_range(tmp_path, "tailsendbox-inbox.zip", include_body=True, inline=False)
        finally:
            tmp_path.unlink(missing_ok=True)

    # ---------- RFC 7233 range download & safe inline preview ----------

    def _want_inline(self) -> bool:
        val = (self._query_params().get("inline") or [""])[0].strip().lower()
        return val in ("1", "true", "yes")

    def _download_task(self, task_id: str, include_body: bool) -> None:
        task = self.app.db.get_task(task_id)
        if task is None:
            self._send_json(404, {"error": "task not found"}, include_body)
            return
        if not task_path_allowed(self.app.cfg, task):
            self._send_json(404, {"error": "file not found"}, include_body)
            return
        path = Path(task.get("file_path") or "")
        filename = task.get("file_name") or path.name or "download"
        served = self._serve_file_range(path, filename, include_body, inline=self._want_inline())
        if served and include_body:
            self.app.db.inc_download_count(task_id)

    def _download_inbox(self, raw_name: str, include_body: bool) -> None:
        name = safe_filename(raw_name)
        upload_dir = self._upload_dir()
        target = (upload_dir / name).resolve()
        if target.parent != upload_dir or not target.is_file():
            self._send_json(404, {"error": "file not found"}, include_body)
            return
        self._serve_file_range(target, target.name, include_body, inline=self._want_inline())

    def _serve_file_range(
        self, path: Path, filename: str, include_body: bool, inline: bool = False
    ) -> bool:
        try:
            st = path.stat()
            file_size = st.st_size
            mtime = st.st_mtime
        except OSError:
            self._send_json(410, {"error": "file no longer available"}, include_body)
            return False

        ext = Path(filename).suffix.lower()
        safe_inline_mime = SAFE_INLINE_TYPES.get(ext) if inline else None
        use_inline = bool(safe_inline_mime)
        content_type = safe_inline_mime or (mimetypes.guess_type(filename)[0] or "application/octet-stream")

        etag = f'"{file_size:x}-{int(mtime):x}"'
        last_modified = email.utils.formatdate(mtime, usegmt=True)
        base_headers = {
            **SECURITY_HEADERS,
            "Content-Type": content_type,
            "Accept-Ranges": "bytes",
            "ETag": etag,
            "Last-Modified": last_modified,
            "Content-Disposition": content_disposition(filename, inline=use_inline),
            "Cache-Control": "private, max-age=0",
        }
        if use_inline:
            base_headers["Content-Security-Policy"] = (
                "default-src 'none'; img-src 'self'; media-src 'self'; sandbox"
            )

        if self.headers.get("If-None-Match", "").strip() == etag:
            self._send_bytes(
                304, b"", content_type, base_headers, include_body=False
            )
            return False

        range_header = (self.headers.get("Range") or "").strip()
        want_range = bool(range_header)
        if want_range:
            if_range = self.headers.get("If-Range", "").strip()
            if if_range:
                if if_range.startswith('"'):
                    if if_range != etag:
                        want_range = False
                elif if_range != last_modified:
                    want_range = False

        start, end = 0, file_size - 1
        if want_range:
            parsed = self._parse_range(range_header, file_size)
            if parsed is None:
                want_range = False
            elif parsed == "unsatisfiable":
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                for key, value in base_headers.items():
                    self.send_header(key, str(value))
                self.end_headers()
                return False
            else:
                start, end = parsed

        length = max(0, end - start + 1)
        headers = dict(base_headers)
        status = 200
        if want_range:
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
        headers["Content-Length"] = str(length)

        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, str(value))
        self.end_headers()

        if not include_body or length == 0:
            return True

        try:
            with path.open("rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(STREAM_CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except OSError as exc:
            print(f"[http] stream error", flush=True)
        return True

    @staticmethod
    def _parse_range(header: str, size: int):
        """Return (start, end), 'unsatisfiable' or None for an ignored range."""
        if "," in header:
            return None
        if not header.startswith("bytes="):
            return None
        spec = header[len("bytes="):].strip()
        match = re.fullmatch(r"(\d*)-(\d*)", spec)
        if match is None or (not match.group(1) and not match.group(2)):
            return None
        first, last = match.group(1), match.group(2)
        try:
            if not first:
                suffix = int(last)
                if suffix <= 0:
                    return "unsatisfiable"
                start = max(0, size - suffix)
                end = size - 1
            else:
                start = int(first)
                end = int(last) if last else size - 1
                if end >= size:
                    end = size - 1
        except ValueError:
            return None
        if start >= size or start > end:
            return "unsatisfiable"
        return start, end

    # ---------- push / mark / upload / notes / taildrop ----------

    def _api_push(self, task_id: str) -> None:
        task = self.app.db.get_task(task_id)
        if task is None:
            self._send_json(404, {"error": "task not found"})
            return
        data = self._read_json()
        if data is None:
            self._send_json(400, {"error": "invalid JSON body"})
            return
        channel = str(data.get("channel") or "auto").lower()
        if channel not in ("auto", "localsend", "taildrop"):
            self._send_json(400, {"error": "channel must be auto|localsend|taildrop"})
            return
        daemon = self.app.daemon
        if daemon is None:
            self._send_json(503, {"error": "daemon not running"})
            return
        result = daemon.trigger_push(task_id, channel=channel)
        self._send_json(200 if result.get("ok") else 502, result)

    def _api_mark(self, task_id: str) -> None:
        task = self.app.db.get_task(task_id)
        if task is None:
            self._send_json(404, {"error": "task not found"})
            return
        data = self._read_json()
        if data is None:
            self._send_json(400, {"error": "invalid JSON body"})
            return
        action = str(data.get("action") or "").lower()
        db = self.app.db
        if action == "delivered":
            db.mark_delivered(task_id, "web")
        elif action == "retry":
            db.reset_for_manual_retry(task_id)
        elif action == "delete":
            delete_task_file(task, self.app.cfg, db=db)
            db.delete_task(task_id)
        else:
            self._send_json(400, {"error": "action must be delivered|retry|delete"})
            return
        self._send_json(200, {"ok": True, "action": action, "task": db.get_task(task_id)})

    def _api_clear_done(self) -> None:
        data = self._read_json() or {}
        delete_files = bool(data.get("delete_files", False))
        removed = self.app.db.clear_completed()
        files_deleted = 0
        if delete_files:
            for task in removed:
                if delete_task_file(task, self.app.cfg, db=self.app.db):
                    files_deleted += 1
        self._send_json(
            200,
            {"ok": True, "cleared": len(removed), "files_deleted": files_deleted},
        )

    def _api_add_note(self) -> None:
        data = self._read_json()
        if data is None:
            self._send_json(400, {"error": "invalid JSON body"})
            return
        content = str(data.get("content") or "").strip()
        if not content:
            self._send_json(400, {"error": "content cannot be empty"})
            return
        if len(content) > 100_000:
            self._send_json(413, {"error": "text note too large (max 100KB)"})
            return
        source = str(data.get("source") or "web")[:32]
        note = self.app.db.add_note(content, source=source)

        push_result = None
        push_device = str(data.get("push_device") or "").strip()
        if push_device:
            ts = get_status(self.app.cfg.get("tailscale_exe"))
            if ts.get("ok"):
                devices = resolve_target_devices(self.app.cfg, ts)
                port = int(self.app.cfg.get("localsend_port") or 53317)
                alias = str(self.app.cfg.get("sender_alias") or "TailSendBox")
                matched = [
                    d for d in devices
                    if push_device.lower() in ("all", "*")
                    or push_device.lower() in (
                        str(d.get("name") or "").lower(),
                        str(d.get("hostname") or "").lower(),
                        str(d.get("ip4") or "").lower(),
                    )
                ]
                push_result = []
                for dev in matched:
                    if dev.get("ip4"):
                        res = send_text(
                            dev["ip4"],
                            content,
                            port=port,
                            sender_alias=alias,
                            sender_port=self.app.port,
                        )
                        push_result.append({"device": dev.get("name") or dev.get("hostname"), **res})
        self._send_json(200, {"ok": True, "note": note, "push": push_result})

    def _api_delete_note(self, note_id: str) -> None:
        ok = self.app.db.delete_note(note_id)
        if not ok:
            self._send_json(404, {"error": "note not found"})
            return
        self._send_json(200, {"ok": True})

    def _api_taildrop_receive(self) -> None:
        upload_dir = self._upload_dir()
        result = receive_via_taildrop(
            upload_dir,
            conflict="rename",
            exe=self.app.cfg.get("tailscale_exe") or None,
        )
        self._send_json(200 if result.get("ok") else 502, result)

    def _outbox_dir(self) -> Path:
        return Path(self.app.cfg.get("outbox_dir") or (BASE_DIR / "outbox")).resolve()

    def _resolve_relay_targets(self, raw_targets: str) -> tuple[bool, list[str], str]:
        """Parse targets query param into (save_to_pc_inbox, peer_target_names, sender_name)."""
        ts = get_status(self.app.cfg.get("tailscale_exe"))
        caller = self._caller_device(ts) or {}
        sender_name = str(caller.get("name") or caller.get("hostname") or "web")
        caller_ids = {
            str(x).strip().casefold()
            for x in (caller.get("name"), caller.get("hostname"), caller.get("ip4"))
            if x
        }
        tokens = [t.strip() for t in str(raw_targets or "").split(",") if t.strip()]
        if not tokens:
            return True, [], sender_name

        authorized = resolve_target_devices(self.app.cfg, ts) if ts.get("ok") else []
        auth_map: dict[str, str] = {}
        for dev in authorized:
            canonical = str(dev.get("name") or dev.get("hostname") or "").strip()
            if not canonical:
                continue
            for alias in (dev.get("name"), dev.get("hostname"), dev.get("ip4")):
                if alias:
                    auth_map[str(alias).strip().casefold()] = canonical

        save_pc = False
        peers: list[str] = []
        for tok in tokens:
            low = tok.casefold()
            if low in ("__self__", "pc", "host"):
                if not caller.get("is_self"):
                    save_pc = True
                continue
            if low in ("all", "*"):
                if not caller.get("is_self"):
                    save_pc = True
                for dev in authorized:
                    canonical = str(dev.get("name") or dev.get("hostname") or "").strip()
                    if not canonical:
                        continue
                    dev_ids = {
                        str(x).strip().casefold()
                        for x in (dev.get("name"), dev.get("hostname"), dev.get("ip4"))
                        if x
                    }
                    if dev_ids & caller_ids:
                        continue
                    peers.append(canonical)
                continue
            matched = auth_map.get(low)
            if matched and matched.casefold() not in caller_ids:
                peers.append(matched)
            elif not auth_map and low not in caller_ids:
                peers.append(tok)

        dedup_peers = list(dict.fromkeys(peers))
        if not save_pc and not dedup_peers:
            save_pc = True
        return save_pc, dedup_peers, sender_name

    def _api_peer_recv(self) -> None:
        """Direct PC-to-PC receive endpoint with anti-loop and msg_id deduplication."""
        origin = (self.headers.get("X-TSB-Origin") or "").strip()
        if origin and origin == self.app.node_id:
            self._send_json(409, {"error": "loop rejected: origin matches self node"})
            return
        try:
            hop = int((self.headers.get("X-TSB-Hop") or "0").strip())
        except ValueError:
            self._send_json(400, {"error": "invalid hop header"})
            return
        if hop >= 1:
            self._send_json(409, {"error": "loop rejected: hop limit exceeded"})
            return
        msg_id = (self.headers.get("X-TSB-Msg-Id") or "").strip()
        now = time.time()
        if msg_id:
            with self.app._peer_msg_lock:
                for k in [k for k, ts in self.app._peer_seen_msgs.items() if now - ts > 1800]:
                    self.app._peer_seen_msgs.pop(k, None)
                if msg_id in self.app._peer_seen_msgs:
                    self._send_json(200, {"ok": True, "dedup": True, "msg_id": msg_id})
                    return

        max_bytes = self._max_upload_bytes()
        length = self._content_length(max_bytes)
        if length is None:
            self.close_connection = True
            self._send_json(413, {"error": "upload too large"}, extra={"Connection": "close"})
            return
        if length == 0:
            self._send_json(400, {"error": "empty upload"})
            return

        qs_name = (self._query_params().get("name") or [""])[0]
        name = safe_filename(qs_name or self.headers.get("X-File-Name", "") or "peer_upload.bin")
        upload_dir = self._upload_dir()
        upload_dir.mkdir(parents=True, exist_ok=True)
        target = unique_path(upload_dir, name)
        tmp_path = upload_dir / f".{target.name}.{os.getpid()}.{int(time.time() * 1000)}.part"
        written = 0
        try:
            with tmp_path.open("wb") as fh:
                remaining = length
                while remaining > 0:
                    chunk = self.rfile.read(min(STREAM_CHUNK, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    written += len(chunk)
                    remaining -= len(chunk)
            if written != length:
                tmp_path.unlink(missing_ok=True)
                self.close_connection = True
                self._send_json(400, {"error": "incomplete upload stream"}, extra={"Connection": "close"})
                return
            tmp_path.replace(target)
        except OSError:
            tmp_path.unlink(missing_ok=True)
            self._send_json(500, {"error": "operation failed"})
            return

        if msg_id:
            with self.app._peer_msg_lock:
                self.app._peer_seen_msgs[msg_id] = time.time()
        print(f"[http] peer received ({written} bytes)", flush=True)
        self._send_json(200, {"ok": True, "name": target.name, "size": written, "msg_id": msg_id})

    def _api_upload(self) -> None:
        max_bytes = self._max_upload_bytes()
        length = self._content_length(max_bytes)
        if length is None:
            self.close_connection = True
            self._send_json(
                413,
                {"error": f"upload too large (max {max_bytes // (1024 * 1024)} MB)"},
                extra={"Connection": "close"},
            )
            return
        if length == 0:
            self._send_json(400, {"error": "empty upload"})
            return

        qs = self._query_params()
        raw_targets = (qs.get("targets") or [""])[0]
        save_pc, peer_targets, sender_name = self._resolve_relay_targets(raw_targets)

        content_type = self.headers.get("Content-Type") or ""
        upload_dir = self._upload_dir()
        outbox_dir = self._outbox_dir()
        primary_dir = outbox_dir if peer_targets else upload_dir
        primary_dir.mkdir(parents=True, exist_ok=True)

        if content_type.lower().startswith("multipart/form-data"):
            if length > 64 * 1024 * 1024:
                self.close_connection = True
                self._send_json(
                    413,
                    {"error": "multipart upload limit is 64 MB; use raw streaming POST /api/upload?name=... for larger files"},
                    extra={"Connection": "close"},
                )
                return
            body = self.rfile.read(length)
            filename, payload = self._parse_multipart(body, content_type)
            if payload is None or not payload:
                self._send_json(400, {"error": "invalid or empty multipart body"})
                return
            name = safe_filename(filename or "upload.bin")
            target = unique_path(primary_dir, name)
            try:
                target.write_bytes(payload)
            except OSError:
                self._send_json(500, {"error": "operation failed"})
                return
            written = len(payload)
        else:
            qs_name = (qs.get("name") or [""])[0]
            raw_name = qs_name or self.headers.get("X-File-Name", "")
            name = safe_filename(raw_name or "upload.bin")
            target = unique_path(primary_dir, name)
            tmp_path = primary_dir / f".{target.name}.{os.getpid()}.{int(time.time() * 1000)}.part"
            written = 0
            try:
                with tmp_path.open("wb") as fh:
                    remaining = length
                    while remaining > 0:
                        chunk = self.rfile.read(min(STREAM_CHUNK, remaining))
                        if not chunk:
                            break
                        fh.write(chunk)
                        written += len(chunk)
                        remaining -= len(chunk)
                if written != length:
                    tmp_path.unlink(missing_ok=True)
                    self.close_connection = True
                    self._send_json(400, {"error": "incomplete upload stream"}, extra={"Connection": "close"})
                    return
                tmp_path.replace(target)
            except OSError:
                tmp_path.unlink(missing_ok=True)
                self._send_json(500, {"error": "operation failed"})
                return

        if peer_targets and save_pc:
            upload_dir.mkdir(parents=True, exist_ok=True)
            inbox_copy = unique_path(upload_dir, target.name)
            try:
                shutil.copy2(target, inbox_copy)
            except OSError:
                pass

        batch_id = ""
        created_tasks: list[dict] = []
        if peer_targets:
            batch_id = uuid.uuid4().hex[:8]
            mode = str(self.app.cfg.get("default_mode") or self.app.cfg.get("mode") or "auto").lower()
            source_tag = f"relay:{sender_name}"[:32]
            for dest in peer_targets:
                task = self.app.db.add_task(
                    target,
                    dest,
                    mode=mode,
                    source=source_tag,
                    batch_id=batch_id,
                    sender_device=sender_name,
                )
                created_tasks.append({"id": task["id"], "target": dest})
            if self.app.daemon is not None and created_tasks:
                self.app.daemon.trigger_fanout_async([t["id"] for t in created_tasks], channel="auto")

        print(f"[http] uploaded ({written} bytes, relay={len(created_tasks)})", flush=True)
        self._send_json(
            200,
            {
                "ok": True,
                "name": target.name,
                "size": written,
                "saved_to_pc": save_pc,
                "batch_id": batch_id,
                "relay_tasks": created_tasks,
            },
        )

    @staticmethod
    def _parse_multipart(body: bytes, content_type: str):
        match = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type, re.I)
        if match is None:
            return "", None
        boundary = (match.group(1) or match.group(2)).strip()
        delimiter = b"--" + boundary.encode("utf-8")
        for part in body.split(delimiter):
            part = part.lstrip(b"\r\n")
            if not part or part.startswith(b"--"):
                continue
            split_at = part.find(b"\r\n\r\n")
            if split_at < 0:
                continue
            raw_headers = part[:split_at].decode("utf-8", "replace")
            data = part[split_at + 4:]
            if data.endswith(b"\r\n"):
                data = data[:-2]
            name_match = re.search(r'filename="([^"]*)"', raw_headers, re.I)
            if name_match is None:
                star = re.search(r"filename\*=UTF-8''([^;\s]+)", raw_headers, re.I)
                name = urllib.parse.unquote(star.group(1)) if star else ""
            else:
                name = name_match.group(1)
            if name:
                return name, data
        return "", None


class WebService:
    """Runs up to two listeners: the Tailscale IPv4 and 127.0.0.1."""

    def __init__(self, ctx: HTTPContext):
        self.ctx = ctx
        self.servers: list[TailSendHTTPServer] = []
        self.threads: list[threading.Thread] = []

    def start(self) -> list[str]:
        hosts: list[str] = []
        if self.ctx.ts_ip and self.ctx.ts_ip not in hosts:
            hosts.append(self.ctx.ts_ip)
        if "127.0.0.1" not in hosts:
            hosts.append("127.0.0.1")
        bound = []
        for host in hosts:
            try:
                server = TailSendHTTPServer((host, self.ctx.port), self.ctx)
            except OSError as exc:
                print(f"[http] cannot bind {host}:{self.ctx.port}: {exc}", flush=True)
                continue
            thread = threading.Thread(
                target=server.serve_forever,
                name=f"httpserver-{host}",
                daemon=True,
            )
            thread.start()
            self.servers.append(server)
            self.threads.append(thread)
            bound.append(f"http://{host}:{self.ctx.port}")
        return bound

    def stop(self) -> None:
        for server in self.servers:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass
        for thread in self.threads:
            thread.join(timeout=3)
        self.servers.clear()
        self.threads.clear()
