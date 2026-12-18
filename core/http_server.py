"""TailSendBox HTTP service: Tailscale-only Web UI, JSON API and RFC 7233 downloads."""
from __future__ import annotations

import email.utils
import hmac
import ipaddress
import json
import os
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    from core.config import BASE_DIR, DATA_DIR
    from core.localsend import send_text
    from core.taildrop import receive_via_taildrop
    from core.tailscale import get_status, resolve_target_devices
except ImportError:
    from config import BASE_DIR, DATA_DIR
    from localsend import send_text
    from taildrop import receive_via_taildrop
    from tailscale import get_status, resolve_target_devices


STREAM_CHUNK = 256 * 1024
DEFAULT_MAX_UPLOAD_MB = 2048
MAX_JSON_BODY = 2 * 1024 * 1024  # 2 MiB guard for JSON APIs
IGNORE_SUFFIXES = {".tmp", ".part", ".crdownload"}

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


def content_disposition(filename: str) -> str:
    """RFC 5987 header: ASCII fallback plus UTF-8 filename*."""
    clean = "".join(ch for ch in str(filename) if ch not in "\r\n\t")
    ascii_name = clean.encode("ascii", "ignore").decode("ascii") or "download"
    quoted = ascii_name.replace("\\", "\\\\").replace('"', '\\"')
    utf8_name = urllib.parse.quote(clean, safe="")
    return f'attachment; filename="{quoted}"; filename*=UTF-8\'\'{utf8_name}'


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


def delete_task_file(task: dict, cfg: dict) -> bool:
    """Remove the backing file only when it lives inside outbox/upload dirs."""
    cfg = cfg or {}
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


class TailSendHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, ctx: HTTPContext):
        self.ctx = ctx
        super().__init__(address, TailSendRequestHandler)


class TailSendRequestHandler(BaseHTTPRequestHandler):
    server_version = "TailSendBox/2.0"
    protocol_version = "HTTP/1.1"

    # ---------- plumbing ----------

    @property
    def app(self) -> HTTPContext:
        return self.server.ctx

    def _max_upload_bytes(self) -> int:
        mb = int(self.app.cfg.get("max_upload_mb") or DEFAULT_MAX_UPLOAD_MB)
        return max(1, mb) * 1024 * 1024

    def version_string(self) -> str:
        return self.server_version

    def log_message(self, fmt: str, *args) -> None:
        client = self.client_address[0] if self.client_address else "?"
        msg = fmt % args
        msg = re.sub(r"(?i)(token=)[^&\s]+", r"\1***", msg)
        print(f"[http {client}] {msg}", flush=True)

    def _guard(self, require_auth: bool = True) -> bool:
        client = self.client_address[0] if self.client_address else ""
        if not client_allowed(client):
            print(f"[http] blocked client {client}", flush=True)
            self._send_json(403, {"error": "forbidden: client ip not allowed"})
            return False
        if not require_auth:
            return True
        expected = str(self.app.cfg.get("auth_token") or "").strip()
        if not expected:
            return True
        provided = self._extract_token()
        if provided and hmac.compare_digest(provided, expected):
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
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        if qs.get("token"):
            return qs["token"][0].strip()
        cookie = self.headers.get("Cookie") or ""
        for item in cookie.split(";"):
            k, _, v = item.strip().partition("=")
            if k == "tsb_token":
                return urllib.parse.unquote(v).strip()
        return ""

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
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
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
        elif path == "/api/notes":
            self._send_json(200, self.app.db.list_notes(limit=50))
        elif path == "/api/inbox":
            self._api_inbox()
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
        else:
            self._send_json(404, {"error": "not found"}, include_body=False)

    def do_POST(self) -> None:
        if not self._guard():
            return
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if path.startswith("/api/push/"):
            self._api_push(path[len("/api/push/"):])
        elif path.startswith("/api/mark/"):
            self._api_mark(path[len("/api/mark/"):])
        elif path == "/api/upload":
            self._api_upload()
        elif path == "/api/notes":
            self._api_add_note()
        elif path.startswith("/api/notes/delete/"):
            self._api_delete_note(path[len("/api/notes/delete/"):])
        elif path == "/api/taildrop/receive":
            self._api_taildrop_receive()
        elif path == "/api/clear-done":
            self._api_clear_done()
        else:
            self._send_json(404, {"error": "not found"})

    def do_DELETE(self) -> None:
        if not self._guard():
            return
        path = urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)
        if path.startswith("/api/notes/"):
            self._api_delete_note(path[len("/api/notes/"):])
        else:
            self._send_json(404, {"error": "not found"})

    # ---------- status & inbox ----------

    def _api_status(self) -> None:
        ctx = self.app
        ts = get_status(ctx.cfg.get("tailscale_exe"))
        devices = resolve_target_devices(ctx.cfg, ts) if ts.get("ok") else []
        host = self.headers.get("Host") or f"127.0.0.1:{ctx.port}"
        server_url = f"http://{ctx.ts_ip}:{ctx.port}" if ctx.ts_ip else f"http://{host}"
        self._send_json(
            200,
            {
                "self": ts.get("self", {}),
                "devices": devices,
                "stats": ctx.db.stats(),
                "server_url": server_url,
                "tailscale_ok": bool(ts.get("ok")),
                "tailscale_error": ts.get("error", ""),
                "auth_required": bool(str(ctx.cfg.get("auth_token") or "").strip()),
            },
        )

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
                if not entry.is_file() or entry.suffix.lower() in IGNORE_SUFFIXES:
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
                    }
                )
        self._send_json(200, items[:100])

    # ---------- RFC 7233 range download ----------

    def _download_task(self, task_id: str, include_body: bool) -> None:
        task = self.app.db.get_task(task_id)
        if task is None:
            self._send_json(404, {"error": "task not found"}, include_body)
            return
        path = Path(task.get("file_path") or "")
        filename = task.get("file_name") or path.name or "download"
        served = self._serve_file_range(path, filename, include_body)
        if served and include_body:
            self.app.db.inc_download_count(task_id)

    def _download_inbox(self, raw_name: str, include_body: bool) -> None:
        name = safe_filename(raw_name)
        upload_dir = self._upload_dir()
        target = (upload_dir / name).resolve()
        if target.parent != upload_dir or not target.is_file():
            self._send_json(404, {"error": "file not found"}, include_body)
            return
        self._serve_file_range(target, target.name, include_body)

    def _serve_file_range(self, path: Path, filename: str, include_body: bool) -> bool:
        try:
            st = path.stat()
            file_size = st.st_size
            mtime = st.st_mtime
        except OSError:
            self._send_json(410, {"error": "file no longer available"}, include_body)
            return False

        etag = f'"{file_size:x}-{int(mtime):x}"'
        last_modified = email.utils.formatdate(mtime, usegmt=True)
        base_headers = {
            **SECURITY_HEADERS,
            "Accept-Ranges": "bytes",
            "ETag": etag,
            "Last-Modified": last_modified,
            "Content-Disposition": content_disposition(filename),
            "Cache-Control": "private, max-age=0",
        }

        if self.headers.get("If-None-Match", "").strip() == etag:
            self._send_bytes(
                304, b"", "application/octet-stream", base_headers, include_body=False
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
            print(f"[http] stream error for {filename}: {exc}", flush=True)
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
            delete_task_file(task, self.app.cfg)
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
                if delete_task_file(task, self.app.cfg):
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

        content_type = self.headers.get("Content-Type") or ""
        upload_dir = self._upload_dir()
        upload_dir.mkdir(parents=True, exist_ok=True)

        if content_type.lower().startswith("multipart/form-data"):
            # Guard multipart in-memory parsing to 64 MiB; larger files should use raw streaming upload.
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
            target = unique_path(upload_dir, name)
            try:
                target.write_bytes(payload)
            except OSError as exc:
                self._send_json(500, {"error": str(exc)})
                return
            written = len(payload)
        else:
            qs_name = urllib.parse.parse_qs(
                urllib.parse.urlsplit(self.path).query
            ).get("name", [""])[0]
            raw_name = qs_name or self.headers.get("X-File-Name", "")
            name = safe_filename(raw_name or "upload.bin")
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
                    self._send_json(400, {"error": "incomplete upload stream"})
                    return
                tmp_path.replace(target)
            except OSError as exc:
                tmp_path.unlink(missing_ok=True)
                self._send_json(500, {"error": str(exc)})
                return

        print(f"[http] uploaded {name} -> {target} ({written} bytes)", flush=True)
        self._send_json(
            200,
            {
                "ok": True,
                "name": target.name,
                "size": written,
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
<title>TailSendBox · Tailscale 文件与剪贴板中转站</title>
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
  .head-top{display:flex;justify-content:space-between;align-items:center;gap:10px}
  h1{margin:0;font-size:21px;letter-spacing:.3px}
  .icon-btn{background:rgba(255,255,255,.18);border:1px solid rgba(255,255,255,.3);
    color:#fff;border-radius:10px;padding:6px 10px;font-size:12.5px;cursor:pointer;font-weight:600}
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
  .hint{font-size:12px;color:var(--muted)}
  .auth-box{display:none;margin-top:16px}
  .toast{position:fixed;left:50%;bottom:22px;transform:translateX(-50%) translateY(30px);
    background:#182033;color:#fff;padding:10px 16px;border-radius:999px;font-size:13px;
    opacity:0;pointer-events:none;transition:.25s;z-index:99;max-width:90vw;text-align:center}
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
      <button class="icon-btn" id="themeBtn" title="切换深色/浅色">🌓 主题</button>
    </div>
    <div class="sub" id="selfInfo">正在读取 Tailscale 状态…</div>
    <div class="urlbar">
      <div class="urlchip" id="serverUrl" title="点击复制服务地址">服务地址：—</div>
    </div>
    <div class="refresh"><span class="dot" id="pulse"></span><span>每 5 秒自动刷新 · <span id="updated">—</span></span></div>
  </header>

  <section class="auth-box" id="authBox">
    <div class="card">
      <h2 class="title">需要访问口令</h2>
      <div class="row">
        <input type="password" id="tokenInput" placeholder="输入 config.json 中配置的 auth_token">
        <button class="btn primary" id="tokenSave">解锁</button>
      </div>
    </div>
  </section>

  <section>
    <div class="card">
      <h2 class="title">Tailscale 设备 <small id="devCount"></small></h2>
      <div class="devices" id="devices"><div class="empty">加载中…</div></div>
    </div>
  </section>

  <section>
    <div class="card">
      <h2 class="title">队列概况</h2>
      <div class="stats" id="stats"></div>
    </div>
  </section>

  <section class="grid2">
    <div class="card">
      <h2 class="title">手机 → 电脑 流式上传 <small>支持大文件拖拽与进度条</small></h2>
      <div class="dropzone" id="dropzone">
        <strong>点击选择文件，或直接拖放到这里</strong>
        <p id="upHint">支持多文件流式上传，不占内存</p>
        <input type="file" id="upFile" multiple style="display:none">
      </div>
      <div class="progress" id="upProgWrap"><div class="progress-bar" id="upProgBar"></div></div>
      <div class="row">
        <button class="btn primary" id="upBtn">开始上传</button>
        <button class="btn ghost" id="tdRecvBtn">拉取 Taildrop 收件箱</button>
      </div>
    </div>

    <div class="card">
      <h2 class="title">剪贴板 / 文本快传 <small>PC 与手机互传链接与片段</small></h2>
      <textarea id="noteInput" placeholder="粘贴链接、命令或文本…"></textarea>
      <div class="row">
        <button class="btn primary" id="noteSaveBtn">保存文本</button>
        <button class="btn blue" id="notePushBtn">保存并推 LocalSend</button>
      </div>
    </div>
  </section>

  <section>
    <div class="card">
      <h2 class="title">
        <span>发送队列 <small id="fileCount"></small></span>
        <button class="btn ghost sm" id="clearDoneBtn">清理已完成</button>
      </h2>
      <div class="tabs" id="tabs">
        <button class="tab active" data-filter="all">全部</button>
        <button class="tab" data-filter="pending">待发送</button>
        <button class="tab" data-filter="delivered">已送达</button>
        <button class="tab" data-filter="failed">失败</button>
        <input type="text" class="search" id="searchInput" placeholder="搜索文件名或设备…">
      </div>
      <div class="files" id="files"><div class="empty">加载中…</div></div>
    </div>
  </section>

  <section class="grid2">
    <div class="card">
      <h2 class="title">共享剪贴板记录 <small id="noteCount"></small></h2>
      <div class="notes" id="notes"><div class="empty">暂无文本记录</div></div>
    </div>

    <div class="card">
      <h2 class="title">电脑收件箱 (upload) <small id="inboxCount"></small></h2>
      <div class="inbox-list" id="inbox"><div class="empty">暂无已接收文件</div></div>
    </div>
  </section>
</div>
<div class="toast" id="toast"></div>

<script>
(function(){
  'use strict';
  var $=function(id){return document.getElementById(id);};
  var state={files:[],notes:[],inbox:[],status:{},filter:'all',query:''};
  var STATUS_LABELS={pending:'等待中',sending:'发送中',delivered:'已送达',done:'已完成',failed:'失败'};

  // Theme
  var savedTheme=localStorage.getItem('tsb_theme')||(matchMedia('(prefers-color-scheme:dark)').matches?'dark':'light');
  document.documentElement.setAttribute('data-theme',savedTheme);
  $('themeBtn').addEventListener('click',function(){
    var next=document.documentElement.getAttribute('data-theme')==='dark'?'light':'dark';
    document.documentElement.setAttribute('data-theme',next);
    localStorage.setItem('tsb_theme',next);
  });

  function getToken(){return localStorage.getItem('tsb_token')||'';}
  function syncTokenCookie(){
    var t=getToken();
    if(t)document.cookie='tsb_token='+encodeURIComponent(t)+'; path=/; SameSite=Lax';
  }
  syncTokenCookie();
  function authHeaders(extra){
    var h=Object.assign({},extra||{});
    var t=getToken();if(t)h['Authorization']='Bearer '+t;
    return h;
  }

  function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
  function fmtSize(n){n=Number(n)||0;if(n<1024)return n+' B';
    var u=['KB','MB','GB','TB'],i=-1;do{n/=1024;i++;}while(n>=1024&&i<u.length-1);
    return n.toFixed(n>=10?1:2)+' '+u[i];}
  function fmtTime(t){if(!t)return '—';var d=new Date(t*1000);
    return isNaN(d.getTime())?'—':d.toLocaleString('zh-CN',{hour12:false});}
  function toast(msg){var el=$('toast');el.textContent=msg;el.classList.add('show');
    clearTimeout(toast._t);toast._t=setTimeout(function(){el.classList.remove('show');},2400);}
  function copyText(text){
    if(navigator.clipboard&&navigator.clipboard.writeText)return navigator.clipboard.writeText(text);
    var ta=document.createElement('textarea');ta.value=text;ta.style.position='fixed';
    ta.style.opacity='0';document.body.appendChild(ta);ta.select();
    try{document.execCommand('copy');}finally{document.body.removeChild(ta);}
    return Promise.resolve();
  }

  function api(url,opts){
    opts=opts||{};
    opts.headers=authHeaders(opts.headers);
    return fetch(url,opts).then(function(r){
      if(r.status===401){$('authBox').style.display='block';throw new Error('需要输入访问口令');}
      $('authBox').style.display='none';
      return r.json().catch(function(){return {};}).then(function(j){
        if(!r.ok)throw new Error(j.error||('HTTP '+r.status));return j;
      });
    });
  }

  $('tokenSave').addEventListener('click',function(){
    var v=$('tokenInput').value.trim();
    localStorage.setItem('tsb_token',v);
    document.cookie='tsb_token='+encodeURIComponent(v)+'; path=/; SameSite=Lax';
    poll();
  });

  $('serverUrl').addEventListener('click',function(){
    var url=(state.status&&state.status.server_url)||location.origin;
    copyText(url).then(function(){toast('服务地址已复制：'+url);});
  });

  function renderStatus(){
    var s=state.status||{},self=s.self||{},devs=s.devices||[],st=s.stats||{};
    $('selfInfo').textContent=self.ip4
      ? ('本机 '+self.hostname+' · '+self.ip4+' · '+(self.online?'在线':'离线'))
      : ('Tailscale 不可用'+(s.tailscale_error?'：'+s.tailscale_error:''));
    $('pulse').className='dot'+(self.online?'':' off');
    $('serverUrl').textContent='服务地址：'+(s.server_url||location.origin)+' (点击复制)';
    $('updated').textContent=new Date().toLocaleTimeString('zh-CN',{hour12:false});
    $('devCount').textContent=devs.filter(function(d){return d.online;}).length+'/'+devs.length+' 在线';
    $('devices').innerHTML=devs.length?devs.map(function(d){
      return '<div class="dev"><span class="dot'+(d.online?'':' off')+'"></span>'
        +'<div><b>'+esc(d.name||d.hostname)+'</b><br><span>'
        +esc(d.ip4||'无 IP')+' · '+esc(d.os||'未知系统')+'</span></div></div>';
    }).join(''):'<div class="empty">未配置 / 未发现设备</div>';
    var order=[['total','总数'],['pending','等待'],['sending','发送'],['delivered','已送达'],['failed','失败']];
    $('stats').innerHTML=order.map(function(p,i){
      return '<div class="stat s'+i+'"><b>'+(st[p[0]]||0)+'</b><span>'+p[1]+'</span></div>';
    }).join('');
  }

  function renderFiles(){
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
    $('fileCount').textContent=fs.length+'/'+(state.files||[]).length+' 项';
    if(!fs.length){$('files').innerHTML='<div class="empty">没有匹配的文件任务</div>';return;}
    $('files').innerHTML=fs.map(function(t){
      var st=t.status||'pending';
      var dl=location.origin+'/dl/'+encodeURIComponent(t.id);
      var ch=t.channel_used?'<span class="badge">'+esc(t.channel_used)+'</span>':'';
      var err=t.last_error?'<div class="meta" style="color:var(--bad)">错误：'+esc(t.last_error)+'</div>':'';
      return '<div class="file">'
        +'<div class="fname">'+esc(t.file_name)+'</div>'
        +'<div class="badges"><span class="badge">'+esc(t.source||'manual')+'</span>'
        +'<span class="badge st-'+esc(st)+'">'+esc(STATUS_LABELS[st]||st)+'</span>'+ch+'</div>'
        +'<div class="meta">'+fmtSize(t.size)+' · 目标：'+esc(t.target_device)
        +' · 创建 '+fmtTime(t.created_at)+' · 尝试 '+(t.attempts||0)
        +' 次 · 下载 '+(t.download_count||0)+' 次</div>'+err
        +'<div class="acts">'
        +'<a class="btn primary sm" href="'+esc(dl)+'">下载</a>'
        +'<button class="btn ghost sm" data-act="copy" data-url="'+esc(dl)+'">复制链接</button>'
        +'<button class="btn blue sm" data-act="localsend" data-id="'+esc(t.id)+'">推 LocalSend</button>'
        +'<button class="btn blue sm" data-act="taildrop" data-id="'+esc(t.id)+'">推 Taildrop</button>'
        +'<button class="btn ghost sm" data-act="retry" data-id="'+esc(t.id)+'">重试</button>'
        +'<button class="btn ghost sm" data-act="delivered" data-id="'+esc(t.id)+'">标记完成</button>'
        +'<button class="btn danger sm" data-act="delete" data-id="'+esc(t.id)+'">删除</button>'
        +'</div></div>';
    }).join('');
  }

  function renderNotes(){
    var ns=state.notes||[];
    $('noteCount').textContent=ns.length+' 条';
    if(!ns.length){$('notes').innerHTML='<div class="empty">暂无文本记录</div>';return;}
    $('notes').innerHTML=ns.map(function(n){
      return '<div class="note"><p class="note-body">'+esc(n.content)+'</p>'
        +'<div class="meta">'+esc(n.source||'web')+' · '+fmtTime(n.created_at)+'</div>'
        +'<div class="acts">'
        +'<button class="btn primary sm" data-note-copy="'+esc(n.id)+'">复制</button>'
        +'<button class="btn danger sm" data-note-del="'+esc(n.id)+'">删除</button>'
        +'</div></div>';
    }).join('');
  }

  function renderInbox(){
    var items=state.inbox||[];
    $('inboxCount').textContent=items.length+' 个';
    if(!items.length){$('inbox').innerHTML='<div class="empty">暂无已接收文件</div>';return;}
    $('inbox').innerHTML=items.map(function(f){
      var url='/inbox/'+encodeURIComponent(f.name);
      return '<div class="inbox-item"><div><div class="fname">'+esc(f.name)+'</div>'
        +'<div class="meta">'+fmtSize(f.size)+' · '+fmtTime(f.mtime)+'</div></div>'
        +'<a class="btn ghost sm" href="'+esc(url)+'">下载</a></div>';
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
    if(act==='copy'){copyText(b.getAttribute('data-url')).then(function(){toast('下载链接已复制');});return;}
    if(act==='delete'&&!confirm('确定删除该任务？'))return;
    var url,opts;
    if(act==='localsend'||act==='taildrop'){
      url='/api/push/'+encodeURIComponent(id);
      opts={method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({channel:act})};
    }else{
      url='/api/mark/'+encodeURIComponent(id);
      opts={method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:act})};
    }
    b.disabled=true;toast('处理中…');
    api(url,opts).then(function(){toast('操作完成');return poll();})
      .catch(function(err){toast('失败：'+err.message);})
      .then(function(){b.disabled=false;});
  });

  $('clearDoneBtn').addEventListener('click',function(){
    if(!confirm('确定清理所有已送达/已完成任务记录？'))return;
    api('/api/clear-done',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({delete_files:false})})
      .then(function(r){toast('已清理 '+r.cleared+' 条记录');return poll();})
      .catch(function(err){toast('失败：'+err.message);});
  });

  // Notes
  function submitNote(push){
    var content=$('noteInput').value.trim();
    if(!content){toast('请先输入文本');return;}
    var payload={content:content,source:'web'};
    if(push)payload.push_device='all';
    api('/api/notes',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)})
      .then(function(r){
        $('noteInput').value='';
        toast(push?'已保存并尝试推送':'文本已保存');
        return poll();
      }).catch(function(err){toast('失败：'+err.message);});
  }
  $('noteSaveBtn').addEventListener('click',function(){submitNote(false);});
  $('notePushBtn').addEventListener('click',function(){submitNote(true);});
  $('notes').addEventListener('click',function(e){
    var c=e.target.closest('button[data-note-copy]');
    if(c){
      var id=c.getAttribute('data-note-copy');
      var item=(state.notes||[]).find(function(x){return x.id===id;});
      if(item)copyText(item.content).then(function(){toast('已复制到剪贴板');});
      return;
    }
    var d=e.target.closest('button[data-note-del]');
    if(d){
      api('/api/notes/delete/'+encodeURIComponent(d.getAttribute('data-note-del')),{method:'POST'})
        .then(function(){toast('已删除');return poll();})
        .catch(function(err){toast('失败：'+err.message);});
    }
  });

  // Streaming upload with progress bar & drag-and-drop
  var selectedFiles=[];
  var dz=$('dropzone'),upFile=$('upFile');
  dz.addEventListener('click',function(){upFile.click();});
  dz.addEventListener('dragover',function(e){e.preventDefault();dz.classList.add('drag');});
  dz.addEventListener('dragleave',function(){dz.classList.remove('drag');});
  dz.addEventListener('drop',function(e){
    e.preventDefault();dz.classList.remove('drag');
    selectedFiles=Array.prototype.slice.call(e.dataTransfer.files||[]);
    $('upHint').textContent=selectedFiles.length?('已选择 '+selectedFiles.length+' 个文件'):'支持多文件流式上传';
  });
  upFile.addEventListener('change',function(){
    selectedFiles=Array.prototype.slice.call(upFile.files||[]);
    $('upHint').textContent=selectedFiles.length?('已选择 '+selectedFiles.length+' 个文件'):'支持多文件流式上传';
  });

  function uploadOne(file,idx,total){
    return new Promise(function(resolve){
      var xhr=new XMLHttpRequest();
      var start=Date.now();
      xhr.open('POST','/api/upload?name='+encodeURIComponent(file.name),true);
      xhr.setRequestHeader('Content-Type','application/octet-stream');
      var tok=getToken();if(tok)xhr.setRequestHeader('Authorization','Bearer '+tok);
      xhr.upload.onprogress=function(ev){
        if(ev.lengthComputable){
          var pct=Math.round((ev.loaded/ev.total)*100);
          var elapsed=Math.max(0.1,(Date.now()-start)/1000);
          var speed=fmtSize(ev.loaded/elapsed)+'/s';
          $('upProgBar').style.width=pct+'%';
          $('upHint').textContent='['+(idx+1)+'/'+total+'] '+file.name+' · '+pct+'% ('+speed+')';
        }
      };
      xhr.onload=function(){resolve(xhr.status>=200&&xhr.status<300);};
      xhr.onerror=function(){resolve(false);};
      xhr.send(file);
    });
  }

  $('upBtn').addEventListener('click',function(){
    if(!selectedFiles.length){toast('请先选择文件');return;}
    var btn=this;btn.disabled=true;
    $('upProgWrap').style.display='block';
    var files=selectedFiles.slice(),ok=0,fail=0;
    files.reduce(function(p,f,i){
      return p.then(function(){
        return uploadOne(f,i,files.length).then(function(r){if(r)ok++;else fail++;});
      });
    },Promise.resolve()).then(function(){
      toast('上传完成：成功 '+ok+'，失败 '+fail);
      $('upProgWrap').style.display='none';$('upProgBar').style.width='0%';
      $('upHint').textContent='支持多文件流式上传，不占内存';
      selectedFiles=[];upFile.value='';btn.disabled=false;poll();
    });
  });

  $('tdRecvBtn').addEventListener('click',function(){
    var btn=this;btn.disabled=true;toast('正在拉取 Taildrop 收件箱…');
    api('/api/taildrop/receive',{method:'POST'}).then(function(r){
      var n=(r.files||[]).length;
      toast(n?('收到 '+n+' 个 Taildrop 文件'):'Taildrop 收件箱为空');
      return poll();
    }).catch(function(err){toast('拉取失败：'+err.message);})
      .then(function(){btn.disabled=false;});
  });

  function poll(){
    return Promise.all([api('/api/status'),api('/api/files'),api('/api/notes'),api('/api/inbox')])
      .then(function(r){
        state.status=r[0];state.files=r[1]||[];state.notes=r[2]||[];state.inbox=r[3]||[];
        renderStatus();renderFiles();renderNotes();renderInbox();
      }).catch(function(err){console.warn(err);});
  }
  poll();
  setInterval(poll,5000);
})();
</script>
</body>
</html>
"""
