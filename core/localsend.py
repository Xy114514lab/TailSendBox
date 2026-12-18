"""LocalSend Protocol v2.1 client over direct Tailscale connectivity."""
from __future__ import annotations

import hashlib
import http.client
import json
import mimetypes
import platform
import ssl
import uuid
from pathlib import Path
from urllib.parse import urlencode

INFO_PATH = "/api/localsend/v2/info"
PREPARE_PATH = "/api/localsend/v2/prepare-upload"
UPLOAD_PATH = "/api/localsend/v2/upload"
CANCEL_PATH = "/api/localsend/v2/cancel"
CHUNK_SIZE = 64 * 1024
SENDER_PORT = 53318
SENDER_PROTOCOL = "http"
SENDER_VERSION = "2.1"


def _connect(scheme: str, ip: str, port: int, timeout: float):
    if scheme == "https":
        return http.client.HTTPSConnection(
            ip, port, timeout=timeout, context=ssl._create_unverified_context()
        )
    return http.client.HTTPConnection(ip, port, timeout=timeout)


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def probe_device(ip: str, port: int = 53317, timeout: float = 2.0) -> dict:
    error = ""
    for scheme in ("https", "http"):
        conn = None
        try:
            conn = _connect(scheme, ip, port, timeout)
            conn.request("GET", INFO_PATH)
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status == 200:
                try:
                    info = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    info = {}
                return {"reachable": True, "scheme": scheme, "info": info, "error": ""}
            error = f"{scheme}: HTTP {resp.status}"
        except Exception as exc:
            error = f"{scheme}: {exc}"
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    return {"reachable": False, "scheme": "", "info": {}, "error": error}


def send_file(
    ip: str,
    file_path: str | Path,
    file_name: str | None = None,
    port: int = 53317,
    sender_alias: str = "TailSendBox",
    sender_port: int = SENDER_PORT,
    timeout: float = 60,
) -> dict:
    path = Path(file_path)
    try:
        size = path.stat().st_size
        sha256 = _sha256_of(path)
    except OSError as exc:
        return {"ok": False, "status_code": 0, "error": str(exc)}

    name = file_name or path.name
    probe = probe_device(ip, port=port, timeout=min(float(timeout), 5.0))
    if not probe["reachable"]:
        return {"ok": False, "status_code": 0, "error": probe["error"] or "device unreachable"}
    scheme = probe["scheme"]

    file_id = uuid.uuid4().hex
    file_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
    payload = {
        "info": {
            "alias": sender_alias,
            "version": SENDER_VERSION,
            "deviceModel": platform.system() or "Desktop",
            "deviceType": "desktop",
            "fingerprint": uuid.uuid4().hex,
            "port": int(sender_port),
            "protocol": SENDER_PROTOCOL,
        },
        "files": {
            file_id: {
                "id": file_id,
                "fileName": name,
                "size": size,
                "fileType": file_type,
                "sha256": sha256,
            }
        },
    }
    body = json.dumps(payload).encode("utf-8")

    try:
        conn = _connect(scheme, ip, port, timeout)
        try:
            conn.request(
                "POST",
                PREPARE_PATH,
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body)),
                },
            )
            resp = conn.getresponse()
            status = resp.status
            raw = resp.read()
        finally:
            conn.close()
    except Exception as exc:
        return {"ok": False, "status_code": 0, "error": str(exc)}

    if status == 204:
        return {"ok": True, "status_code": 204, "error": ""}
    if status != 200:
        detail = raw.decode("utf-8", "replace")[:200]
        return {
            "ok": False,
            "status_code": status,
            "error": f"prepare-upload failed: HTTP {status} {detail}",
        }
    try:
        info = json.loads(raw.decode("utf-8", "replace"))
        session_id = info["sessionId"]
        token = info["files"][file_id]
    except (ValueError, KeyError, TypeError) as exc:
        return {
            "ok": False,
            "status_code": status,
            "error": f"invalid prepare-upload response: {exc}",
        }

    query = urlencode({"sessionId": session_id, "fileId": file_id, "token": token})
    upload_path = f"{UPLOAD_PATH}?{query}"
    try:
        conn = _connect(scheme, ip, port, timeout)
        try:
            conn.putrequest("POST", upload_path)
            conn.putheader("Content-Length", str(size))
            conn.putheader("Content-Type", "application/octet-stream")
            conn.endheaders()
            with path.open("rb") as fh:
                while True:
                    chunk = fh.read(CHUNK_SIZE)
                    if not chunk:
                        break
                    conn.send(chunk)
            resp = conn.getresponse()
            status = resp.status
            detail = resp.read().decode("utf-8", "replace")[:200]
        finally:
            conn.close()
    except Exception as exc:
        cancel_session(scheme, ip, port, session_id)
        return {"ok": False, "status_code": 0, "error": str(exc)}

    ok = status in (200, 201, 202, 204)
    if not ok:
        cancel_session(scheme, ip, port, session_id)
    return {
        "ok": ok,
        "status_code": status,
        "error": "" if ok else (detail or f"upload failed: HTTP {status}"),
    }


def cancel_session(
    scheme: str, ip: str, port: int, session_id: str, timeout: float = 5.0
) -> bool:
    """Best-effort LocalSend v2 session cancel so receivers clean up partial temp files."""
    if not session_id:
        return False
    conn = None
    try:
        conn = _connect(scheme, ip, port, timeout)
        query = urlencode({"sessionId": session_id})
        conn.request("POST", f"{CANCEL_PATH}?{query}")
        resp = conn.getresponse()
        resp.read()
        return resp.status in (200, 204)
    except Exception:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def send_text(
    ip: str,
    text: str,
    port: int = 53317,
    sender_alias: str = "TailSendBox",
    sender_port: int = SENDER_PORT,
    timeout: float = 15,
) -> dict:
    """Send a plain text snippet to a LocalSend v2.1 device."""
    encoded = str(text or "").encode("utf-8")
    if not encoded:
        return {"ok": False, "status_code": 0, "error": "empty text"}
    probe = probe_device(ip, port=port, timeout=min(float(timeout), 5.0))
    if not probe["reachable"]:
        return {"ok": False, "status_code": 0, "error": probe["error"] or "device unreachable"}
    scheme = probe["scheme"]

    file_id = uuid.uuid4().hex
    payload = {
        "info": {
            "alias": sender_alias,
            "version": SENDER_VERSION,
            "deviceModel": platform.system() or "Desktop",
            "deviceType": "desktop",
            "fingerprint": uuid.uuid4().hex,
            "port": int(sender_port),
            "protocol": SENDER_PROTOCOL,
        },
        "files": {
            file_id: {
                "id": file_id,
                "fileName": f"{file_id}.txt",
                "size": len(encoded),
                "fileType": "text/plain",
                "preview": text[:1000],
            }
        },
    }
    body = json.dumps(payload).encode("utf-8")
    try:
        conn = _connect(scheme, ip, port, timeout)
        try:
            conn.request(
                "POST",
                PREPARE_PATH,
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body)),
                },
            )
            resp = conn.getresponse()
            status = resp.status
            raw = resp.read()
        finally:
            conn.close()
    except Exception as exc:
        return {"ok": False, "status_code": 0, "error": str(exc)}

    if status == 204:
        return {"ok": True, "status_code": 204, "error": ""}
    if status != 200:
        detail = raw.decode("utf-8", "replace")[:200]
        return {"ok": False, "status_code": status, "error": f"prepare-upload failed: HTTP {status} {detail}"}
    try:
        info = json.loads(raw.decode("utf-8", "replace"))
        session_id = info["sessionId"]
        token = info["files"][file_id]
    except (ValueError, KeyError, TypeError) as exc:
        return {"ok": False, "status_code": status, "error": f"invalid prepare-upload response: {exc}"}

    query = urlencode({"sessionId": session_id, "fileId": file_id, "token": token})
    try:
        conn = _connect(scheme, ip, port, timeout)
        try:
            conn.request(
                "POST",
                f"{UPLOAD_PATH}?{query}",
                body=encoded,
                headers={
                    "Content-Type": "text/plain; charset=utf-8",
                    "Content-Length": str(len(encoded)),
                },
            )
            resp = conn.getresponse()
            status = resp.status
            detail = resp.read().decode("utf-8", "replace")[:200]
        finally:
            conn.close()
    except Exception as exc:
        return {"ok": False, "status_code": 0, "error": str(exc)}

    ok = status in (200, 201, 202, 204)
    return {"ok": ok, "status_code": status, "error": "" if ok else (detail or f"HTTP {status}")}
