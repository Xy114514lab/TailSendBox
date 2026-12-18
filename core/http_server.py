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
except ImportError:
    from config import BASE_DIR, DATA_DIR
    from localsend import send_text
    from peer import get_or_create_node_id
    from qr import render_svg as render_qr_svg
    from search import RemoteFileIndex, resolve_search_file, task_path_allowed, _is_reparse_or_symlink
    from taildrop import receive_via_taildrop
    from tailscale import get_status, identify_client_device, resolve_target_devices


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
    server_version = "TailSendBox/2.2"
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


PAGE_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#4f46e5">
<title>TailSendBox</title>
<style>
  :root{
    --bg:#f4f6fb; --bg-grad:linear-gradient(160deg,#eef2ff 0%,#f4f6fb 38%,#f8fafc 100%);
    --card:#ffffff; --subcard:#f8fafc; --ink:#182033; --muted:#6b7488; --line:#e6e9f2;
    --accent:#4f46e5; --accent2:#0ea5e9; --ok:#16a34a; --warn:#f59e0b;
    --bad:#dc2626; --shadow:0 6px 24px rgba(38,50,90,.08); --radius:16px;
  }
  [data-theme="dark"]{
    --bg:#0f172a; --bg-grad:linear-gradient(160deg,#0f172a 0%,#111827 50%,#0b1120 100%);
    --card:#1e293b; --subcard:#0f172a; --ink:#f1f5f9; --muted:#94a3b8; --line:#334155;
    --shadow:0 8px 28px rgba(0,0,0,.35);
  }
  *{box-sizing:border-box}
  html,body{margin:0;padding:0}
  body{
    background:var(--bg-grad); color:var(--ink); min-height:100vh;
    font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",
         "Hiragino Sans GB","Microsoft YaHei",sans-serif;
    padding:16px 14px calc(32px + env(safe-area-inset-bottom));
    -webkit-font-smoothing:antialiased;
  }
  .wrap{max-width:980px;margin:0 auto}
  header{
    background:linear-gradient(135deg,#4f46e5,#6366f1 55%,#0ea5e9);
    color:#fff;border-radius:22px;padding:20px 18px;box-shadow:var(--shadow);
    position:relative;overflow:hidden;
  }
  header:after{content:"";position:absolute;width:180px;height:180px;right:-60px;top:-80px;
    border-radius:50%;background:rgba(255,255,255,.13);pointer-events:none}
  .head-top{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}
  .head-tools{display:flex;gap:6px;align-items:center}
  h1{margin:0;font-size:21px;letter-spacing:.3px}
  .icon-btn{background:rgba(255,255,255,.18);border:1px solid rgba(255,255,255,.3);
    color:#fff;border-radius:10px;padding:6px 10px;font-size:12.5px;cursor:pointer;font-weight:600}
  .icon-btn:hover{background:rgba(255,255,255,.28)}
  .sub{opacity:.92;font-size:12.5px;margin-top:5px;word-break:break-all}
  .urlbar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:10px}
  .urlchip{display:inline-block;background:rgba(255,255,255,.18);
    border:1px solid rgba(255,255,255,.28);padding:5px 11px;border-radius:999px;
    font-size:12px;word-break:break-all;cursor:pointer}
  .refresh{margin-top:11px;display:flex;align-items:center;gap:8px;font-size:12px;opacity:.92}
  .dot{width:8px;height:8px;border-radius:50%;background:#7CFC9B;flex:none;
    box-shadow:0 0 0 4px rgba(124,252,155,.22)}
  .dot.off{background:#fca5a5;box-shadow:0 0 0 4px rgba(252,165,165,.2)}
  section{margin-top:16px}
  .card{background:var(--card);border-radius:var(--radius);box-shadow:var(--shadow);
    padding:16px;border:1px solid var(--line)}
  .title{font-size:13px;font-weight:700;color:var(--muted);letter-spacing:.5px;
    text-transform:uppercase;margin:0 0 12px;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}
  .title small{font-weight:500;text-transform:none;letter-spacing:0}
  .devices{display:flex;flex-wrap:wrap;gap:9px}
  .dev{display:flex;align-items:center;gap:8px;background:var(--subcard);border:1px solid var(--line);
    border-radius:12px;padding:9px 12px;font-size:13px;min-width:0}
  .dev b{font-weight:650;max-width:160px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .dev span{color:var(--muted);font-size:11.5px}
  .stats{display:grid;grid-template-columns:repeat(5,1fr);gap:9px}
  .stat{background:var(--subcard);border:1px solid var(--line);border-radius:13px;
    padding:11px 6px;text-align:center}
  .stat b{display:block;font-size:21px;line-height:1.1}
  .stat span{font-size:11px;color:var(--muted)}
  .stat.s0 b{color:var(--accent)} .stat.s1 b{color:var(--warn)}
  .stat.s2 b{color:var(--accent2)} .stat.s3 b{color:var(--ok)} .stat.s4 b{color:var(--bad)}
  .grid2{display:grid;grid-template-columns:1fr 1fr;gap:16px}
  .dropzone{border:2px dashed var(--line);background:var(--subcard);border-radius:14px;
    padding:18px 14px;text-align:center;cursor:pointer;transition:.15s}
  .dropzone.drag{border-color:var(--accent);background:rgba(79,70,229,.08)}
  .dropzone p{margin:4px 0 0;font-size:12.5px;color:var(--muted)}
  .progress{height:8px;background:var(--line);border-radius:999px;overflow:hidden;margin-top:10px;display:none}
  .progress-bar{height:100%;width:0%;background:linear-gradient(90deg,var(--accent),var(--accent2));transition:width .1s}
  textarea,input[type=text],input[type=password]{width:100%;background:var(--subcard);color:var(--ink);
    border:1px solid var(--line);border-radius:11px;padding:9px 11px;font:inherit;font-size:13.5px}
  textarea{resize:vertical;min-height:74px}
  .row{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:9px}
  .btn{appearance:none;border:1px solid var(--line);background:var(--card);color:var(--ink);
    border-radius:11px;padding:8px 12px;font-size:13px;font-weight:600;cursor:pointer;
    text-decoration:none;display:inline-flex;align-items:center;justify-content:center;
    gap:5px;min-height:38px;transition:.15s;white-space:nowrap}
  .btn:active{transform:scale(.97)}
  .btn:disabled{opacity:.55;cursor:not-allowed}
  .btn.primary{background:var(--accent);border-color:var(--accent);color:#fff}
  .btn.blue{background:var(--accent2);border-color:var(--accent2);color:#fff}
  .btn.ghost{background:var(--subcard)}
  .btn.danger{color:var(--bad);border-color:rgba(220,38,38,.35);background:rgba(220,38,38,.07)}
  .btn.sm{padding:6px 9px;min-height:32px;font-size:12px}
  .tabs{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px;align-items:center}
  .tab{padding:5px 11px;border-radius:999px;font-size:12px;font-weight:600;cursor:pointer;
    border:1px solid var(--line);background:var(--subcard);color:var(--muted)}
  .tab.active{background:var(--accent);border-color:var(--accent);color:#fff}
  .search{margin-left:auto;max-width:210px;padding:6px 10px !important;font-size:12.5px !important}
  .files,.notes,.inbox-list{display:flex;flex-direction:column;gap:10px}
  .file,.note,.inbox-item{background:var(--subcard);border:1px solid var(--line);border-radius:14px;padding:12px}
  .fname{font-weight:650;font-size:14px;word-break:break-all}
  .badges{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}
  .badge{font-size:11px;padding:2px 8px;border-radius:999px;background:rgba(79,70,229,.12);
    color:var(--accent);border:1px solid rgba(79,70,229,.22);font-weight:650}
  .badge.st-pending{background:rgba(245,158,11,.13);color:#b45309;border-color:rgba(245,158,11,.3)}
  .badge.st-sending{background:rgba(14,165,233,.13);color:#0369a1;border-color:rgba(14,165,233,.3)}
  .badge.st-delivered,.badge.st-done{background:rgba(22,163,74,.13);color:#15803d;border-color:rgba(22,163,74,.3)}
  .badge.st-failed{background:rgba(220,38,38,.13);color:#dc2626;border-color:rgba(220,38,38,.3)}
  .meta{font-size:12px;color:var(--muted);margin-top:7px;word-break:break-all}
  .note-body{white-space:pre-wrap;word-break:break-word;font-size:13.5px;margin:0}
  .acts{display:flex;flex-wrap:wrap;gap:7px;margin-top:10px}
  .inbox-item{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
  .empty{text-align:center;color:var(--muted);padding:22px 10px;font-size:13px}
  .auth-box{display:none;margin-top:16px}
  .modal-bg{position:fixed;inset:0;background:rgba(15,23,42,.68);display:none;
    align-items:center;justify-content:center;padding:16px;z-index:120}
  .modal-bg.open{display:flex}
  .modal{background:var(--card);color:var(--ink);border:1px solid var(--line);border-radius:18px;
    max-width:min(92vw,760px);max-height:90vh;width:100%;padding:16px;display:flex;flex-direction:column;gap:10px}
  .modal-head{display:flex;justify-content:space-between;align-items:center;gap:8px}
  .modal-head b{font-size:14.5px;word-break:break-all}
  .modal-body{overflow:auto;text-align:center}
  .modal-body img{max-width:100%;max-height:68vh;border-radius:10px}
  .modal-body iframe{width:100%;height:68vh;border:1px solid var(--line);border-radius:10px;background:#fff}
  .modal-body video,.modal-body audio{max-width:100%;max-height:68vh}
  .qr-img{width:240px;height:240px;border-radius:12px;border:1px solid var(--line);background:#fff;padding:6px}
  .toast{position:fixed;left:50%;bottom:22px;transform:translateX(-50%) translateY(30px);
    background:#182033;color:#fff;padding:10px 16px;border-radius:999px;font-size:13px;
    opacity:0;pointer-events:none;transition:.25s;z-index:140;max-width:90vw;text-align:center}
  .toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
  @media(max-width:720px){.grid2{grid-template-columns:1fr}}
  @media(max-width:560px){
    .stats{grid-template-columns:repeat(3,1fr)}
    .stat b{font-size:18px}
    .btn.sm{flex:1 1 44%}
    .search{max-width:none;width:100%;margin-left:0}
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="head-top">
      <h1>TailSendBox</h1>
      <div class="head-tools">
        <button class="icon-btn" id="langBtn" aria-label="Language">🌐 Auto</button>
        <button class="icon-btn" id="themeBtn" aria-label="Theme">🌓</button>
      </div>
    </div>
    <div class="sub" id="selfInfo">—</div>
    <div class="urlbar">
      <div class="urlchip" id="serverUrl">—</div>
      <button class="icon-btn" id="serverQrBtn">📱 QR</button>
    </div>
    <div class="refresh"><span class="dot" id="pulse"></span><span id="refreshLbl">—</span> · <span id="updated">—</span></div>
  </header>

  <section class="auth-box" id="authBox">
    <div class="card">
      <h2 class="title" data-i18n="authTitle">需要访问口令</h2>
      <div class="row">
        <input type="password" id="tokenInput" data-i18n-ph="authPh" placeholder="输入 auth_token">
        <button class="btn primary" id="tokenSave" data-i18n="unlock">解锁</button>
      </div>
    </div>
  </section>

  <section id="incomingSec" style="display:none">
    <div class="card" style="border-color:var(--accent)">
      <h2 class="title"><span data-i18n="incomingTitle">发给我的文件</span> <small id="incomingCount"></small></h2>
      <div class="inbox-list" id="incomingList"></div>
    </div>
  </section>

  <section>
    <div class="card">
      <h2 class="title"><span data-i18n="devicesTitle">Tailscale 设备</span> <small id="devCount"></small></h2>
      <div class="devices" id="devices"><div class="empty">—</div></div>
    </div>
  </section>

  <section>
    <div class="card">
      <h2 class="title" data-i18n="statsTitle">队列概况</h2>
      <div class="stats" id="stats"></div>
    </div>
  </section>

  <section>
    <div class="card">
      <h2 class="title">
        <span><span data-i18n="remoteSearchTitle">远程设备文件检索</span> <small id="rsMeta"></small></span>
        <button class="btn ghost sm" id="rsReindexBtn" data-i18n="reindex">刷新索引</button>
      </h2>
      <div class="row" style="margin-top:0;margin-bottom:8px">
        <input type="text" id="rsQuery" style="flex:2;min-width:160px" data-i18n-ph="rsQueryPh" placeholder="搜索文件（支持 size>10mb / days:7 / path:目录）…">
        <select id="rsRoot" class="btn ghost sm" style="min-height:38px"></select>
        <input type="text" id="rsExt" style="max-width:96px" data-i18n-ph="rsExtPh" placeholder="后缀如 pdf">
        <select id="rsSort" class="btn ghost sm" style="min-height:38px">
          <option value="mtime" data-i18n="sortMtime">最新</option>
          <option value="size" data-i18n="sortSize">最大</option>
          <option value="name" data-i18n="sortName">名称</option>
        </select>
        <button class="btn primary" id="rsBtn" data-i18n="searchBtn">检索</button>
      </div>
      <div class="tabs" id="rsChips" style="margin-bottom:10px">
        <button class="tab" data-rs-chip="days:7" data-i18n="chip7d">最近 7 天</button>
        <button class="tab" data-rs-chip="ext:png,jpg,jpeg,webp,gif" data-i18n="chipImg">图片</button>
        <button class="tab" data-rs-chip="ext:mp4,mkv,webm,mov" data-i18n="chipVid">视频</button>
        <button class="tab" data-rs-chip="ext:pdf" data-i18n="chipPdf">PDF</button>
        <button class="tab" data-rs-chip="size>10mb" data-i18n="chipBig">大文件 >10MB</button>
        <button class="tab" data-rs-chip="" data-i18n="chipReset">重置</button>
      </div>
      <div class="inbox-list" id="rsList"><div class="empty" data-i18n="rsEmptyHint">输入关键词或直接点检索浏览授权目录</div></div>
    </div>
  </section>

  <section class="grid2">
    <div class="card">
      <h2 class="title"><span data-i18n="uploadTitle">发送文件到任意设备</span> <small data-i18n="uploadSub">支持 1 对多勾选 / 全选 · 流式落盘</small></h2>
      <div class="devices" id="targetPicker" style="margin-bottom:10px"></div>
      <div class="row" style="margin-top:0;margin-bottom:10px">
        <button class="btn ghost sm" type="button" id="pickAllBtn" data-i18n="pickAll">全选其余设备</button>
        <button class="btn ghost sm" type="button" id="pickClearBtn" data-i18n="pickClear">清空选择</button>
      </div>
      <div class="dropzone" id="dropzone">
        <strong data-i18n="dropTitle">点击选择、拖放文件，或按 Ctrl+V 粘贴截图</strong>
        <p id="upHint"></p>
        <input type="file" id="upFile" multiple style="display:none">
      </div>
      <div class="progress" id="upProgWrap"><div class="progress-bar" id="upProgBar"></div></div>
      <div class="row">
        <button class="btn primary" id="upBtn" data-i18n="uploadBtn">开始上传</button>
        <button class="btn ghost" id="tdRecvBtn" data-i18n="taildropRecv">拉取 Taildrop 收件箱</button>
      </div>
    </div>

    <div class="card">
      <h2 class="title"><span data-i18n="clipTitle">剪贴板 / 文本快传</span> <small data-i18n="clipSub">跨设备共享链接与片段</small></h2>
      <textarea id="noteInput" data-i18n-ph="notePh" placeholder="粘贴链接、命令或文本…"></textarea>
      <div class="row">
        <button class="btn primary" id="noteSaveBtn" data-i18n="saveNote">保存文本</button>
        <button class="btn blue" id="notePushBtn" data-i18n="savePushNote">保存并推 LocalSend</button>
      </div>
    </div>
  </section>

  <section>
    <div class="card">
      <h2 class="title">
        <span><span data-i18n="queueTitle">发送队列</span> <small id="fileCount"></small></span>
        <button class="btn ghost sm" id="clearDoneBtn" data-i18n="clearDone">清理已完成</button>
      </h2>
      <div class="tabs" id="tabs">
        <button class="tab active" data-filter="all" data-i18n="tabAll">全部</button>
        <button class="tab" data-filter="pending" data-i18n="tabPending">待发送</button>
        <button class="tab" data-filter="delivered" data-i18n="tabDelivered">已送达</button>
        <button class="tab" data-filter="failed" data-i18n="tabFailed">失败</button>
        <input type="text" class="search" id="searchInput" data-i18n-ph="searchPh" placeholder="搜索文件名或设备…">
      </div>
      <div class="files" id="files"><div class="empty">—</div></div>
    </div>
  </section>

  <section class="grid2">
    <div class="card">
      <h2 class="title"><span data-i18n="notesTitle">共享剪贴板记录</span> <small id="noteCount"></small></h2>
      <div class="notes" id="notes"><div class="empty">—</div></div>
    </div>

    <div class="card">
      <h2 class="title">
        <span><span data-i18n="inboxTitle">电脑收件箱 (upload)</span> <small id="inboxCount"></small></span>
        <a class="btn ghost sm" id="inboxZipBtn" href="/api/inbox/zip" data-i18n="inboxZip">打包下载 ZIP</a>
      </h2>
      <div class="inbox-list" id="inbox"><div class="empty">—</div></div>
    </div>
  </section>
</div>

<div class="modal-bg" id="modalBg" role="dialog" aria-modal="true">
  <div class="modal">
    <div class="modal-head">
      <b id="modalTitle">Preview</b>
      <button class="btn ghost sm" id="modalClose" data-i18n="close">关闭</button>
    </div>
    <div class="modal-body" id="modalBody"></div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
(function(){
  'use strict';
  var $=function(id){return document.getElementById(id);};
  var state={files:[],incoming:[],notes:[],inbox:[],status:{},filter:'all',query:'',uploading:false,pickedTargets:null};
  var selectedFiles=[];

  var I18N={
    zh:{
      pageTitle:'TailSendBox · Tailscale 文件与剪贴板中转站',
      themeBtn:'🌓 主题',
      refresh:'每 5 秒自动刷新',
      authTitle:'需要访问口令', authPh:'输入 config.json 中的 auth_token', unlock:'解锁',
      devicesTitle:'Tailscale 设备', statsTitle:'队列概况',
      remoteSearchTitle:'远程设备文件检索', reindex:'刷新索引', rsQueryPh:'搜索电脑文件（支持 size>10mb / days:7 / path:目录）…',
      rsExtPh:'后缀如 pdf', sortMtime:'最新', sortSize:'最大', sortName:'名称', searchBtn:'检索',
      chip7d:'最近 7 天', chipImg:'图片', chipVid:'视频', chipPdf:'PDF', chipBig:'大文件 >10MB', chipReset:'重置',
      rsEmptyHint:'输入关键词或直接点检索浏览授权目录', rsNoMatch:'未检索到匹配文件', rsAllRoots:'全部目录',
      rsMetaFmt:function(m,tot){return '命中 '+m+' / 索引 '+tot+' 个文件';},
      rsPush:'加入推送', rsReindexed:function(n){return '索引已更新（共 '+n+' 个文件）';},
      rsQueued:'已加入推送队列',
      uploadTitle:'发送文件到任意设备', uploadSub:'1对多勾选 / 全选 · 拖拽或 Ctrl+V 粘贴',
      incomingTitle:'发给我的文件', incomingFrom:'来自', confirmRecv:'确认收到',
      pickAll:'全选其余设备', pickClear:'清空选择', pickHostPc:'本机电脑 (收件箱)',
      pickNeedTarget:'请至少勾选一个目标设备',
      callerLabel:function(n){return '当前访问设备：'+n;},
      dropTitle:'点击选择、拖放文件，或按 Ctrl+V 粘贴截图',
      dropHint:'支持多文件流式上传，不占内存',
      selectedHint:function(n){return '待上传队列：已选 '+n+' 个文件（点下方开始上传）';},
      uploadBtn:'开始上传', taildropRecv:'拉取 Taildrop 收件箱',
      clipTitle:'剪贴板 / 文本快传', clipSub:'跨设备共享链接与片段',
      notePh:'粘贴链接、命令或文本…', saveNote:'保存文本', savePushNote:'保存并推 LocalSend',
      queueTitle:'发送队列', clearDone:'清理已完成',
      tabAll:'全部', tabPending:'待发送', tabDelivered:'已送达', tabFailed:'失败',
      searchPh:'搜索文件名或设备…',
      notesTitle:'共享剪贴板记录', inboxTitle:'电脑收件箱 (upload)', inboxZip:'打包下载 ZIP',
      close:'关闭',
      online:'在线', offline:'离线', noIp:'无 IP', unknownOs:'未知系统',
      selfPrefix:'本机', tsUnavailable:'Tailscale 不可用',
      serverUrlPrefix:'服务地址：', clickCopy:'（点击复制）',
      onlineRatio:function(a,b){return a+'/'+b+' 在线';},
      noDevices:'未配置 / 未发现设备',
      stats:['总数','等待','发送中','已送达','失败'],
      status:{pending:'等待中',sending:'发送中',delivered:'已送达',done:'已完成',failed:'失败'},
      noFiles:'没有匹配的文件任务', noNotes:'暂无文本记录', noInbox:'暂无已接收文件',
      itemsCount:function(a,b){return a+'/'+b+' 项';},
      notesCount:function(n){return n+' 条';},
      inboxCount:function(n){return n+' 个';},
      target:'目标', created:'创建', attempts:'尝试', downloads:'下载', times:'次', err:'错误',
      download:'下载', preview:'预览', copyLink:'复制链接', pushLs:'推 LocalSend', pushTd:'推 Taildrop',
      retry:'重试', markDone:'标记完成', del:'删除', copy:'复制', qr:'二维码',
      qrTitle:'扫码打开',
      toastCopied:'已复制', toastNeedAuth:'需要输入访问口令',
      toastSelectFirst:'请先选择或粘贴文件', toastEnterNote:'请先输入文本',
      toastPasted:function(n){return '已粘贴 '+n+' 个文件到待上传区';},
      toastWorking:'处理中…', toastDone:'操作完成', toastFail:'失败：',
      toastSavedNote:'文本已保存', toastSavedPush:'已保存并尝试推送',
      toastUploadDone:function(ok,fail){return '已上传到电脑：成功 '+ok+'，失败 '+fail;},
      toastTdPull:'正在拉取 Taildrop 收件箱…',
      toastTdGot:function(n){return '收到 '+n+' 个 Taildrop 文件';},
      toastTdEmpty:'Taildrop 收件箱为空',
      toastCleared:function(n){return '已清理 '+n+' 条记录';},
      confirmDelTask:'确定删除该任务？', confirmDelInbox:'确定删除该收件箱文件？',
      confirmClearDone:'确定清理所有已送达/已完成任务记录？',
      uploadingStage:function(i,t,name,pct,spd){return '['+i+'/'+t+'] 正在上传到电脑 '+name+' · '+pct+'% ('+spd+')';},
      langLabel:{auto:'🌐 自动',zh:'🌐 中文',en:'🌐 EN'}
    },
    en:{
      pageTitle:'TailSendBox · Tailscale File & Clipboard Hub',
      themeBtn:'🌓 Theme',
      refresh:'Auto-refresh every 5s',
      authTitle:'Authentication Required', authPh:'Enter auth_token from config.json', unlock:'Unlock',
      devicesTitle:'Tailscale Devices', statsTitle:'Queue Overview',
      remoteSearchTitle:'Remote Device File Search', reindex:'Reindex', rsQueryPh:'Search PC files (size>10mb / days:7 / path:dir)…',
      rsExtPh:'Ext e.g. pdf', sortMtime:'Newest', sortSize:'Largest', sortName:'Name', searchBtn:'Search',
      chip7d:'Last 7d', chipImg:'Images', chipVid:'Videos', chipPdf:'PDF', chipBig:'Large >10MB', chipReset:'Reset',
      rsEmptyHint:'Enter keywords or click Search to browse allowed folders', rsNoMatch:'No matching files found', rsAllRoots:'All folders',
      rsMetaFmt:function(m,tot){return m+' matched / '+tot+' indexed';},
      rsPush:'Queue & Push', rsReindexed:function(n){return 'Index refreshed ('+n+' files)';},
      rsQueued:'Added to transfer queue',
      uploadTitle:'Send to Any Device(s)', uploadSub:'1-to-many / broadcast · Drop or Ctrl+V',
      incomingTitle:'Incoming for Me', incomingFrom:'From', confirmRecv:'Confirm Received',
      pickAll:'Select All Others', pickClear:'Clear', pickHostPc:'Host PC (Inbox)',
      pickNeedTarget:'Select at least one target device',
      callerLabel:function(n){return 'This device: '+n;},
      dropTitle:'Click, drop files here, or press Ctrl+V to paste screenshots',
      dropHint:'Multi-file streaming upload with low memory usage',
      selectedHint:function(n){return 'Staged: '+n+' file(s) ready to upload';},
      uploadBtn:'Upload Now', taildropRecv:'Pull Taildrop Inbox',
      clipTitle:'Clipboard / Text Drop', clipSub:'Share links & snippets across devices',
      notePh:'Paste a link, command or note…', saveNote:'Save Text', savePushNote:'Save & Push LocalSend',
      queueTitle:'Transfer Queue', clearDone:'Clear Done',
      tabAll:'All', tabPending:'Pending', tabDelivered:'Delivered', tabFailed:'Failed',
      searchPh:'Search filename or device…',
      notesTitle:'Shared Clipboard', inboxTitle:'PC Inbox (upload)', inboxZip:'Download All ZIP',
      close:'Close',
      online:'Online', offline:'Offline', noIp:'No IP', unknownOs:'Unknown OS',
      selfPrefix:'Host', tsUnavailable:'Tailscale unavailable',
      serverUrlPrefix:'URL: ', clickCopy:' (click to copy)',
      onlineRatio:function(a,b){return a+'/'+b+' online';},
      noDevices:'No devices configured or discovered',
      stats:['Total','Pending','Sending','Delivered','Failed'],
      status:{pending:'Pending',sending:'Sending',delivered:'Delivered',done:'Done',failed:'Failed'},
      noFiles:'No matching tasks', noNotes:'No clipboard notes yet', noInbox:'Inbox is empty',
      itemsCount:function(a,b){return a+'/'+b;},
      notesCount:function(n){return n+' item(s)';},
      inboxCount:function(n){return n+' file(s)';},
      target:'Target', created:'Created', attempts:'Attempts', downloads:'Downloads', times:'', err:'Error',
      download:'Download', preview:'Preview', copyLink:'Copy Link', pushLs:'LocalSend', pushTd:'Taildrop',
      retry:'Retry', markDone:'Mark Done', del:'Delete', copy:'Copy', qr:'QR',
      qrTitle:'Scan QR Code',
      toastCopied:'Copied', toastNeedAuth:'Auth token required',
      toastSelectFirst:'Select or paste files first', toastEnterNote:'Enter text first',
      toastPasted:function(n){return 'Staged '+n+' pasted file(s)';},
      toastWorking:'Working…', toastDone:'Done', toastFail:'Failed: ',
      toastSavedNote:'Note saved', toastSavedPush:'Saved & push requested',
      toastUploadDone:function(ok,fail){return 'Uploaded to PC: '+ok+' ok, '+fail+' failed';},
      toastTdPull:'Pulling Taildrop inbox…',
      toastTdGot:function(n){return 'Received '+n+' Taildrop file(s)';},
      toastTdEmpty:'Taildrop inbox is empty',
      toastCleared:function(n){return 'Cleared '+n+' record(s)';},
      confirmDelTask:'Delete this task?', confirmDelInbox:'Delete this inbox file?',
      confirmClearDone:'Clear all delivered/done records?',
      uploadingStage:function(i,t,name,pct,spd){return '['+i+'/'+t+'] Uploading to PC: '+name+' · '+pct+'% ('+spd+')';},
      langLabel:{auto:'🌐 Auto',zh:'🌐 中文',en:'🌐 EN'}
    }
  };

  var PREVIEW_EXTS={png:'img',jpg:'img',jpeg:'img',gif:'img',webp:'img',bmp:'img',
    pdf:'frame',txt:'frame',md:'frame',json:'frame',log:'frame',csv:'frame',
    mp4:'video',webm:'video',mov:'video',mp3:'audio',wav:'audio',ogg:'audio',m4a:'audio'};
  function previewKind(name){
    var m=String(name||'').toLowerCase().match(/\.([a-z0-9]+)$/);
    return m?(PREVIEW_EXTS[m[1]]||''):'';
  }

  function resolveLang(pref){
    if(pref==='zh'||pref==='en')return pref;
    var list=(navigator.languages&&navigator.languages.length)?navigator.languages:[navigator.language||'en'];
    for(var i=0;i<list.length;i++){
      if(String(list[i]||'').toLowerCase().indexOf('zh')===0)return 'zh';
    }
    return 'en';
  }
  var langPref=localStorage.getItem('tsb_lang')||'auto';
  if(['auto','zh','en'].indexOf(langPref)<0)langPref='auto';
  var curLang=resolveLang(langPref);
  function T(){return I18N[curLang];}

  function applyLang(){
    curLang=resolveLang(langPref);
    var dict=T();
    document.documentElement.lang=curLang==='zh'?'zh-CN':'en';
    document.title=dict.pageTitle;
    $('langBtn').textContent=dict.langLabel[langPref];
    $('themeBtn').textContent=dict.themeBtn;
    $('refreshLbl').textContent=dict.refresh;
    Array.prototype.forEach.call(document.querySelectorAll('[data-i18n]'),function(el){
      var k=el.getAttribute('data-i18n');if(dict[k])el.textContent=dict[k];
    });
    Array.prototype.forEach.call(document.querySelectorAll('[data-i18n-ph]'),function(el){
      var k=el.getAttribute('data-i18n-ph');if(dict[k])el.placeholder=dict[k];
    });
    if(!state.uploading){
      $('upHint').textContent=selectedFiles.length?dict.selectedHint(selectedFiles.length):dict.dropHint;
    }
    renderStatus();renderIncoming();renderTargetPicker();renderFiles();renderNotes();renderInbox();renderSearch();
  }
  $('langBtn').addEventListener('click',function(){
    var order=['auto','zh','en'];
    langPref=order[(order.indexOf(langPref)+1)%order.length];
    try{localStorage.setItem('tsb_lang',langPref);}catch(e){}
    applyLang();
  });

  // Theme
  var savedTheme=localStorage.getItem('tsb_theme')||(matchMedia('(prefers-color-scheme:dark)').matches?'dark':'light');
  document.documentElement.setAttribute('data-theme',savedTheme);
  $('themeBtn').addEventListener('click',function(){
    var next=document.documentElement.getAttribute('data-theme')==='dark'?'light':'dark';
    document.documentElement.setAttribute('data-theme',next);
    try{localStorage.setItem('tsb_theme',next);}catch(e){}
  });

  try{localStorage.removeItem('tsb_token');}catch(e){}
  document.cookie='tsb_token=; Max-Age=0; Path=/';

  function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
  function fmtSize(n){n=Number(n)||0;if(n<1024)return n+' B';
    var u=['KB','MB','GB','TB'],i=-1;do{n/=1024;i++;}while(n>=1024&&i<u.length-1);
    return n.toFixed(n>=10?1:2)+' '+u[i];}
  function fmtTime(t){if(!t)return '—';var d=new Date(t*1000);
    return isNaN(d.getTime())?'—':d.toLocaleString(curLang==='zh'?'zh-CN':'en-US',{hour12:false});}
  function toast(msg){var el=$('toast');el.textContent=msg;el.classList.add('show');
    clearTimeout(toast._t);toast._t=setTimeout(function(){el.classList.remove('show');},2400);}
  function copyText(text){
    if(navigator.clipboard&&navigator.clipboard.writeText)return navigator.clipboard.writeText(text);
    var ta=document.createElement('textarea');ta.value=text;ta.style.position='fixed';
    ta.style.opacity='0';document.body.appendChild(ta);ta.select();
    try{document.execCommand('copy');}finally{document.body.removeChild(ta);}
    return Promise.resolve();
  }

  // Modal helpers (QR & Preview)
  function openModal(title,html){
    $('modalTitle').textContent=title;
    $('modalBody').innerHTML=html;
    $('modalBg').classList.add('open');
  }
  function closeModal(){$('modalBg').classList.remove('open');$('modalBody').innerHTML='';}
  $('modalClose').addEventListener('click',closeModal);
  $('modalBg').addEventListener('click',function(e){if(e.target===this)closeModal();});
  document.addEventListener('keydown',function(e){if(e.key==='Escape')closeModal();});

  function showQr(url){
    var src='/api/qr?text='+encodeURIComponent(url);
    openModal(T().qrTitle,'<img class="qr-img" src="'+esc(src)+'" alt="QR"><div class="meta" style="margin-top:10px">'+esc(url)+'</div>');
  }
  function showPreview(name,url){
    var kind=previewKind(name),src=url+(url.indexOf('?')>=0?'&':'?')+'inline=1';
    if(kind==='img')openModal(name,'<img src="'+esc(src)+'" alt="'+esc(name)+'">');
    else if(kind==='video')openModal(name,'<video controls autoplay src="'+esc(src)+'"></video>');
    else if(kind==='audio')openModal(name,'<audio controls autoplay src="'+esc(src)+'"></audio>');
    else openModal(name,'<iframe src="'+esc(src)+'" sandbox=""></iframe>');
  }

  function api(url,opts){
    opts=opts||{};
    return fetch(url,opts).then(function(r){
      if(r.status===401){$('authBox').style.display='block';throw new Error(T().toastNeedAuth);}
      $('authBox').style.display='none';
      return r.json().catch(function(){return {};}).then(function(j){
        if(!r.ok)throw new Error(j.error||('HTTP '+r.status));return j;
      });
    });
  }

  $('tokenSave').addEventListener('click',function(){
    var v=$('tokenInput').value.trim();
    $('tokenInput').value='';
    api('/api/login',{method:'POST',headers:{Authorization:'Bearer '+v}})
      .then(function(){poll();}).catch(function(e){toast(e.message);});
  });

  $('serverUrl').addEventListener('click',function(){
    var url=(state.status&&state.status.server_url)||location.origin;
    copyText(url).then(function(){toast(T().toastCopied+': '+url);});
  });
  $('serverQrBtn').addEventListener('click',function(){
    var url=(state.status&&state.status.server_url)||location.origin;
    showQr(url);
  });

  function renderStatus(){
    var d=T(),s=state.status||{},self=s.self||{},devs=s.devices||[],st=s.stats||{};
    $('selfInfo').textContent=self.ip4
      ? (d.selfPrefix+' '+self.hostname+' · '+self.ip4+' · '+(self.online?d.online:d.offline))
      : (d.tsUnavailable+(s.tailscale_error?' : '+s.tailscale_error:''));
    $('pulse').className='dot'+(self.online?'':' off');
    $('serverUrl').textContent=d.serverUrlPrefix+(s.server_url||location.origin)+d.clickCopy;
    $('updated').textContent=new Date().toLocaleTimeString(curLang==='zh'?'zh-CN':'en-US',{hour12:false});
    $('devCount').textContent=d.onlineRatio(devs.filter(function(x){return x.online;}).length,devs.length);
    $('devices').innerHTML=devs.length?devs.map(function(x){
      return '<div class="dev"><span class="dot'+(x.online?'':' off')+'"></span>'
        +'<div><b>'+esc(x.name||x.hostname)+'</b><br><span>'
        +esc(x.ip4||d.noIp)+' · '+esc(x.os||d.unknownOs)+'</span></div></div>';
    }).join(''):'<div class="empty">'+esc(d.noDevices)+'</div>';
    var order=['total','pending','sending','delivered','failed'];
    var keys=['total','pending','sending','delivered','failed'];
    $('stats').innerHTML=keys.map(function(k,i){
      return '<div class="stat s'+i+'"><b>'+(st[k]||0)+'</b><span>'+esc(d.stats[i])+'</span></div>';
    }).join('');
    renderTargetPicker();
  }

  function availableTargets(){
    var s=state.status||{},caller=s.caller||{},devs=s.devices||[],self=s.self||{};
    var callerIp=String(caller.ip4||''),callerName=String(caller.name||'').toLowerCase(),callerHost=String(caller.hostname||'').toLowerCase();
    var out=[];
    if(!caller.is_self){
      out.push({id:'__self__',label:(self.hostname?self.hostname+' · ':'')+T().pickHostPc,online:true});
    }
    devs.forEach(function(dev){
      var name=String(dev.name||dev.hostname||'');
      if(!name)return;
      if((callerIp&&dev.ip4===callerIp)||(callerName&&name.toLowerCase()===callerName)||(callerHost&&String(dev.hostname||'').toLowerCase()===callerHost))return;
      out.push({id:name,label:name+(dev.online?'':' ('+T().offline+')'),online:!!dev.online});
    });
    return out;
  }

  function renderTargetPicker(){
    var opts=availableTargets();
    if(state.pickedTargets===null){
      state.pickedTargets={};
      opts.forEach(function(o){if(o.online)state.pickedTargets[o.id]=true;});
    }
    $('targetPicker').innerHTML=opts.length?opts.map(function(o){
      var checked=state.pickedTargets[o.id]?' checked':'';
      return '<label class="dev" style="cursor:pointer"><input type="checkbox" data-pick-id="'+esc(o.id)+'"'+checked+'>'
        +'<span class="dot'+(o.online?'':' off')+'"></span><b>'+esc(o.label)+'</b></label>';
    }).join(''):'<div class="empty">'+esc(T().noDevices)+'</div>';
  }

  $('targetPicker').addEventListener('change',function(e){
    var cb=e.target.closest('input[data-pick-id]');if(!cb)return;
    if(!state.pickedTargets)state.pickedTargets={};
    state.pickedTargets[cb.getAttribute('data-pick-id')]=!!cb.checked;
  });
  $('pickAllBtn').addEventListener('click',function(){
    state.pickedTargets={};
    availableTargets().forEach(function(o){state.pickedTargets[o.id]=true;});
    renderTargetPicker();
  });
  $('pickClearBtn').addEventListener('click',function(){
    state.pickedTargets={};
    renderTargetPicker();
  });

  function renderIncoming(){
    var d=T(),list=state.incoming||[];
    $('incomingSec').style.display=list.length?'block':'none';
    $('incomingCount').textContent=d.inboxCount(list.length);
    if(!list.length){$('incomingList').innerHTML='';return;}
    $('incomingList').innerHTML=list.map(function(t){
      var dl=location.origin+'/dl/'+encodeURIComponent(t.id);
      var prev=previewKind(t.file_name)
        ?'<button class="btn ghost sm" data-inc-prev="'+esc(t.file_name)+'" data-url="'+esc(dl)+'">'+esc(d.preview)+'</button>':'';
      var sender=t.sender_device||t.source||'';
      return '<div class="inbox-item"><div><div class="fname">'+esc(t.file_name)+'</div>'
        +'<div class="meta">'+esc(d.incomingFrom)+': '+esc(sender)+' · '+fmtSize(t.size)+' · '+fmtTime(t.created_at)+'</div></div>'
        +'<div class="acts" style="margin-top:0">'
        +prev
        +'<a class="btn primary sm" href="'+esc(dl)+'">'+esc(d.download)+'</a>'
        +'<button class="btn blue sm" data-inc-done="'+esc(t.id)+'">'+esc(d.confirmRecv)+'</button>'
        +'</div></div>';
    }).join('');
  }
  $('incomingList').addEventListener('click',function(e){
    var p=e.target.closest('button[data-inc-prev]');
    if(p){showPreview(p.getAttribute('data-inc-prev'),p.getAttribute('data-url'));return;}
    var b=e.target.closest('button[data-inc-done]');
    if(b){
      b.disabled=true;
      api('/api/mark/'+encodeURIComponent(b.getAttribute('data-inc-done')),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'delivered'})})
        .then(function(){toast(T().toastDone);return poll();})
        .catch(function(err){toast(T().toastFail+err.message);})
        .then(function(){b.disabled=false;});
    }
  });

  function renderFiles(){
    var d=T();
    var fs=(state.files||[]).filter(function(t){
      var st=t.status||'pending';
      if(state.filter==='pending'&&st!=='pending'&&st!=='sending')return false;
      if(state.filter==='delivered'&&st!=='delivered'&&st!=='done')return false;
      if(state.filter==='failed'&&st!=='failed')return false;
      if(state.query){
        var q=state.query.toLowerCase();
        var hay=((t.file_name||'')+' '+(t.target_device||'')+' '+(t.source||'')).toLowerCase();
        if(hay.indexOf(q)<0)return false;
      }
      return true;
    });
    $('fileCount').textContent=d.itemsCount(fs.length,(state.files||[]).length);
    if(!fs.length){$('files').innerHTML='<div class="empty">'+esc(d.noFiles)+'</div>';return;}
    $('files').innerHTML=fs.map(function(t){
      var st=t.status||'pending';
      var dl=location.origin+'/dl/'+encodeURIComponent(t.id);
      var ch=t.channel_used?'<span class="badge">'+esc(t.channel_used)+'</span>':'';
      var err=t.last_error?'<div class="meta" style="color:var(--bad)">'+esc(d.err)+': '+esc(t.last_error)+'</div>':'';
      var prevBtn=previewKind(t.file_name)
        ? '<button class="btn ghost sm" data-act="preview" data-name="'+esc(t.file_name)+'" data-url="'+esc(dl)+'">'+esc(d.preview)+'</button>'
        : '';
      return '<div class="file">'
        +'<div class="fname">'+esc(t.file_name)+'</div>'
        +'<div class="badges"><span class="badge">'+esc(t.source||'manual')+'</span>'
        +'<span class="badge st-'+esc(st)+'">'+esc(d.status[st]||st)+'</span>'+ch+'</div>'
        +'<div class="meta">'+fmtSize(t.size)+' · '+esc(d.target)+': '+esc(t.target_device)
        +' · '+esc(d.created)+' '+fmtTime(t.created_at)+' · '+esc(d.attempts)+' '+(t.attempts||0)
        +(d.times?' '+d.times:'')+' · '+esc(d.downloads)+' '+(t.download_count||0)+(d.times?' '+d.times:'')+'</div>'+err
        +'<div class="acts">'
        +'<a class="btn primary sm" href="'+esc(dl)+'">'+esc(d.download)+'</a>'
        +prevBtn
        +'<button class="btn ghost sm" data-act="copy" data-url="'+esc(dl)+'">'+esc(d.copyLink)+'</button>'
        +'<button class="btn ghost sm" data-act="qr" data-url="'+esc(dl)+'">'+esc(d.qr)+'</button>'
        +'<button class="btn blue sm" data-act="localsend" data-id="'+esc(t.id)+'">'+esc(d.pushLs)+'</button>'
        +'<button class="btn blue sm" data-act="taildrop" data-id="'+esc(t.id)+'">'+esc(d.pushTd)+'</button>'
        +'<button class="btn ghost sm" data-act="retry" data-id="'+esc(t.id)+'">'+esc(d.retry)+'</button>'
        +'<button class="btn ghost sm" data-act="delivered" data-id="'+esc(t.id)+'">'+esc(d.markDone)+'</button>'
        +'<button class="btn danger sm" data-act="delete" data-id="'+esc(t.id)+'">'+esc(d.del)+'</button>'
        +'</div></div>';
    }).join('');
  }

  function renderNotes(){
    var d=T(),ns=state.notes||[];
    $('noteCount').textContent=d.notesCount(ns.length);
    if(!ns.length){$('notes').innerHTML='<div class="empty">'+esc(d.noNotes)+'</div>';return;}
    $('notes').innerHTML=ns.map(function(n){
      return '<div class="note"><p class="note-body">'+esc(n.content)+'</p>'
        +'<div class="meta">'+esc(n.source||'web')+' · '+fmtTime(n.created_at)+'</div>'
        +'<div class="acts">'
        +'<button class="btn primary sm" data-note-copy="'+esc(n.id)+'">'+esc(d.copy)+'</button>'
        +'<button class="btn danger sm" data-note-del="'+esc(n.id)+'">'+esc(d.del)+'</button>'
        +'</div></div>';
    }).join('');
  }

  function renderInbox(){
    var d=T(),items=state.inbox||[];
    $('inboxCount').textContent=d.inboxCount(items.length);
    if(!items.length){$('inbox').innerHTML='<div class="empty">'+esc(d.noInbox)+'</div>';return;}
    $('inbox').innerHTML=items.map(function(f){
      var url='/inbox/'+encodeURIComponent(f.name);
      var prev=f.previewable?'<button class="btn ghost sm" data-inbox-prev="'+esc(f.name)+'" data-url="'+esc(url)+'">'+esc(d.preview)+'</button>':'';
      return '<div class="inbox-item"><div><div class="fname">'+esc(f.name)+'</div>'
        +'<div class="meta">'+fmtSize(f.size)+' · '+fmtTime(f.mtime)+'</div></div>'
        +'<div class="acts" style="margin-top:0">'
        +prev
        +'<a class="btn ghost sm" href="'+esc(url)+'">'+esc(d.download)+'</a>'
        +'<button class="btn danger sm" data-inbox-del="'+esc(f.name)+'">'+esc(d.del)+'</button>'
        +'</div></div>';
    }).join('');
  }

  // Tabs & Search
  $('tabs').addEventListener('click',function(e){
    var b=e.target.closest('button[data-filter]');if(!b)return;
    state.filter=b.getAttribute('data-filter');
    Array.prototype.forEach.call($('tabs').querySelectorAll('.tab'),function(el){
      el.classList.toggle('active',el===b);
    });
    renderFiles();
  });
  $('searchInput').addEventListener('input',function(){state.query=this.value.trim();renderFiles();});

  // Queue actions
  $('files').addEventListener('click',function(e){
    var b=e.target.closest('button[data-act]');if(!b)return;
    var id=b.getAttribute('data-id'),act=b.getAttribute('data-act');
    if(act==='copy'){copyText(b.getAttribute('data-url')).then(function(){toast(T().toastCopied);});return;}
    if(act==='qr'){showQr(b.getAttribute('data-url'));return;}
    if(act==='preview'){showPreview(b.getAttribute('data-name'),b.getAttribute('data-url'));return;}
    if(act==='delete'&&!confirm(T().confirmDelTask))return;
    var url,opts;
    if(act==='localsend'||act==='taildrop'){
      url='/api/push/'+encodeURIComponent(id);
      opts={method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({channel:act})};
    }else{
      url='/api/mark/'+encodeURIComponent(id);
      opts={method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:act})};
    }
    b.disabled=true;toast(T().toastWorking);
    api(url,opts).then(function(){toast(T().toastDone);return poll();})
      .catch(function(err){toast(T().toastFail+err.message);})
      .then(function(){b.disabled=false;});
  });

  $('clearDoneBtn').addEventListener('click',function(){
    if(!confirm(T().confirmClearDone))return;
    api('/api/clear-done',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({delete_files:false})})
      .then(function(r){toast(T().toastCleared(r.cleared));return poll();})
      .catch(function(err){toast(T().toastFail+err.message);});
  });

  // Inbox actions
  $('inbox').addEventListener('click',function(e){
    var p=e.target.closest('button[data-inbox-prev]');
    if(p){showPreview(p.getAttribute('data-inbox-prev'),p.getAttribute('data-url'));return;}
    var d=e.target.closest('button[data-inbox-del]');
    if(d){
      if(!confirm(T().confirmDelInbox))return;
      api('/api/inbox/delete/'+encodeURIComponent(d.getAttribute('data-inbox-del')),{method:'POST'})
        .then(function(){toast(T().toastDone);return poll();})
        .catch(function(err){toast(T().toastFail+err.message);});
    }
  });

  // Notes
  function submitNote(push){
    var content=$('noteInput').value.trim();
    if(!content){toast(T().toastEnterNote);return;}
    var payload={content:content,source:'web'};
    if(push)payload.push_device='all';
    api('/api/notes',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)})
      .then(function(){
        $('noteInput').value='';
        toast(push?T().toastSavedPush:T().toastSavedNote);
        return poll();
      }).catch(function(err){toast(T().toastFail+err.message);});
  }
  $('noteSaveBtn').addEventListener('click',function(){submitNote(false);});
  $('notePushBtn').addEventListener('click',function(){submitNote(true);});
  $('notes').addEventListener('click',function(e){
    var c=e.target.closest('button[data-note-copy]');
    if(c){
      var id=c.getAttribute('data-note-copy');
      var item=(state.notes||[]).find(function(x){return x.id===id;});
      if(item)copyText(item.content).then(function(){toast(T().toastCopied);});
      return;
    }
    var d=e.target.closest('button[data-note-del]');
    if(d){
      api('/api/notes/delete/'+encodeURIComponent(d.getAttribute('data-note-del')),{method:'POST'})
        .then(function(){toast(T().toastDone);return poll();})
        .catch(function(err){toast(T().toastFail+err.message);});
    }
  });

  // Streaming upload + Drag & Drop + Safe Ctrl+V paste-to-queue
  var dz=$('dropzone'),upFile=$('upFile');
  function setStaged(list){
    selectedFiles=selectedFiles.concat(list);
    if(!state.uploading){
      $('upHint').textContent=selectedFiles.length?T().selectedHint(selectedFiles.length):T().dropHint;
    }
  }
  dz.addEventListener('click',function(){upFile.click();});
  dz.addEventListener('dragover',function(e){e.preventDefault();dz.classList.add('drag');});
  dz.addEventListener('dragleave',function(){dz.classList.remove('drag');});
  dz.addEventListener('drop',function(e){
    e.preventDefault();dz.classList.remove('drag');
    selectedFiles=[];setStaged(Array.prototype.slice.call(e.dataTransfer.files||[]));
  });
  upFile.addEventListener('change',function(){
    selectedFiles=[];setStaged(Array.prototype.slice.call(upFile.files||[]));
  });
  document.addEventListener('paste',function(e){
    if($('modalBg').classList.contains('open'))return;
    var el=document.activeElement;
    if(el&&(el.tagName==='INPUT'||el.tagName==='TEXTAREA'||el.isContentEditable))return;
    var cd=e.clipboardData;
    if(!cd||!cd.files||!cd.files.length)return;
    var files=Array.prototype.slice.call(cd.files);
    setStaged(files);
    toast(T().toastPasted(files.length));
  });

  function selectedTargetList(){
    var map=state.pickedTargets||{};
    return Object.keys(map).filter(function(k){return map[k];});
  }

  function uploadOne(file,idx,total,targets){
    return new Promise(function(resolve){
      var xhr=new XMLHttpRequest();
      var start=Date.now();
      var q='?name='+encodeURIComponent(file.name||'pasted.bin');
      if(targets&&targets.length)q+='&targets='+encodeURIComponent(targets.join(','));
      xhr.open('POST','/api/upload'+q,true);
      xhr.setRequestHeader('Content-Type','application/octet-stream');
      xhr.upload.onprogress=function(ev){
        if(ev.lengthComputable){
          var pct=Math.round((ev.loaded/ev.total)*100);
          var elapsed=Math.max(0.1,(Date.now()-start)/1000);
          var speed=fmtSize(ev.loaded/elapsed)+'/s';
          $('upProgBar').style.width=pct+'%';
          $('upHint').textContent=T().uploadingStage(idx+1,total,file.name,pct,speed);
        }
      };
      xhr.onload=function(){resolve(xhr.status>=200&&xhr.status<300);};
      xhr.onerror=function(){resolve(false);};
      xhr.send(file);
    });
  }

  $('upBtn').addEventListener('click',function(){
    if(!selectedFiles.length){toast(T().toastSelectFirst);return;}
    var targets=selectedTargetList();
    if(availableTargets().length&&!targets.length){toast(T().pickNeedTarget);return;}
    var btn=this;btn.disabled=true;state.uploading=true;
    $('upProgWrap').style.display='block';
    var files=selectedFiles.slice(),ok=0,fail=0;
    files.reduce(function(p,f,i){
      return p.then(function(){
        return uploadOne(f,i,files.length,targets).then(function(r){if(r)ok++;else fail++;});
      });
    },Promise.resolve()).then(function(){
      toast(T().toastUploadDone(ok,fail));
      $('upProgWrap').style.display='none';$('upProgBar').style.width='0%';
      selectedFiles=[];upFile.value='';state.uploading=false;btn.disabled=false;
      $('upHint').textContent=T().dropHint;
      poll();
    });
  });

  $('tdRecvBtn').addEventListener('click',function(){
    var btn=this;btn.disabled=true;toast(T().toastTdPull);
    api('/api/taildrop/receive',{method:'POST'}).then(function(r){
      var n=(r.files||[]).length;
      toast(n?T().toastTdGot(n):T().toastTdEmpty);
      return poll();
    }).catch(function(err){toast(T().toastFail+err.message);})
      .then(function(){btn.disabled=false;});
  });

  // Remote file search
  var rsState={roots:[],items:[],total_matched:0,indexed_count:0,loaded:false};
  function renderSearch(){
    var d=T();
    var sel=$('rsRoot'),curVal=sel.value;
    var opts='<option value="">'+esc(d.rsAllRoots)+'</option>'+rsState.roots.map(function(r){
      return '<option value="'+esc(r.id)+'">'+esc(r.name)+'</option>';
    }).join('');
    sel.innerHTML=opts;sel.value=curVal;
    if(!rsState.loaded){
      $('rsMeta').textContent='';
      $('rsList').innerHTML='<div class="empty">'+esc(d.rsEmptyHint)+'</div>';
      return;
    }
    $('rsMeta').textContent=d.rsMetaFmt(rsState.total_matched,rsState.indexed_count);
    if(!rsState.items.length){
      $('rsList').innerHTML='<div class="empty">'+esc(d.rsNoMatch)+'</div>';
      return;
    }
    $('rsList').innerHTML=rsState.items.map(function(f){
      var url='/api/search/dl?root='+encodeURIComponent(f.root_id)+'&path='+encodeURIComponent(f.rel_path);
      var prev=f.previewable?'<button class="btn ghost sm" data-rs-prev="'+esc(f.name)+'" data-url="'+esc(url)+'">'+esc(d.preview)+'</button>':'';
      return '<div class="inbox-item"><div><div class="fname">'+esc(f.name)+' <span class="badge">'+esc(f.root_name)+'</span></div>'
        +'<div class="meta">'+esc(f.rel_path)+' · '+fmtSize(f.size)+' · '+fmtTime(f.mtime)+'</div></div>'
        +'<div class="acts" style="margin-top:0">'
        +prev
        +'<a class="btn primary sm" href="'+esc(url)+'">'+esc(d.download)+'</a>'
        +'<button class="btn blue sm" data-rs-push="'+esc(f.root_id)+'" data-path="'+esc(f.rel_path)+'">'+esc(d.rsPush)+'</button>'
        +'</div></div>';
    }).join('');
  }
  var rsSeq=0,rsTimer=null,rsComposing=false;
  function runSearch(){
    var seq=++rsSeq;
    var q=$('rsQuery').value.trim(),root=$('rsRoot').value,ext=$('rsExt').value.trim(),sort=$('rsSort').value;
    var url='/api/search?q='+encodeURIComponent(q)+'&root='+encodeURIComponent(root)+'&ext='+encodeURIComponent(ext)+'&sort='+encodeURIComponent(sort)+'&limit=50';
    api(url).then(function(r){
      if(seq!==rsSeq)return;
      rsState.roots=r.roots||[];rsState.items=r.items||[];
      rsState.total_matched=r.total_matched||0;rsState.indexed_count=r.indexed_count||0;
      rsState.loaded=true;renderSearch();
    }).catch(function(err){if(seq===rsSeq)toast(T().toastFail+err.message);});
  }
  function scheduleSearch(){clearTimeout(rsTimer);rsTimer=setTimeout(runSearch,300);}
  $('rsBtn').addEventListener('click',runSearch);
  $('rsRoot').addEventListener('change',runSearch);
  $('rsSort').addEventListener('change',runSearch);
  $('rsQuery').addEventListener('compositionstart',function(){rsComposing=true;});
  $('rsQuery').addEventListener('compositionend',function(){rsComposing=false;scheduleSearch();});
  $('rsQuery').addEventListener('input',function(){if(!rsComposing)scheduleSearch();});
  $('rsQuery').addEventListener('keydown',function(e){if(e.key==='Enter')runSearch();});
  $('rsChips').addEventListener('click',function(e){
    var b=e.target.closest('button[data-rs-chip]');if(!b)return;
    var val=b.getAttribute('data-rs-chip');
    $('rsQuery').value=val;$('rsExt').value='';runSearch();
  });
  $('rsReindexBtn').addEventListener('click',function(){
    var btn=this;btn.disabled=true;
    api('/api/search/reindex',{method:'POST'}).then(function(r){
      toast(T().rsReindexed(r.indexed_count||0));
      runSearch();
    }).catch(function(err){toast(T().toastFail+err.message);})
      .then(function(){btn.disabled=false;});
  });
  $('rsList').addEventListener('click',function(e){
    var p=e.target.closest('button[data-rs-prev]');
    if(p){showPreview(p.getAttribute('data-rs-prev'),p.getAttribute('data-url'));return;}
    var b=e.target.closest('button[data-rs-push]');
    if(b){
      b.disabled=true;
      api('/api/search/enqueue',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({root_id:b.getAttribute('data-rs-push'),rel_path:b.getAttribute('data-path'),push:true})})
        .then(function(){toast(T().rsQueued);return poll();})
        .catch(function(err){toast(T().toastFail+err.message);})
        .then(function(){b.disabled=false;});
    }
  });

  function poll(){
    return Promise.all([api('/api/status'),api('/api/incoming'),api('/api/files'),api('/api/notes'),api('/api/inbox')])
      .then(function(r){
        state.status=r[0];state.incoming=r[1]||[];state.files=r[2]||[];state.notes=r[3]||[];state.inbox=r[4]||[];
        renderStatus();renderIncoming();renderFiles();renderNotes();renderInbox();
      }).catch(function(err){console.warn(err);});
  }
  applyLang();
  poll();
  runSearch();
  setInterval(poll,5000);
})();
</script>
</body>
</html>
"""
