"""PC-to-PC TailSendBox peer node identity, discovery, and anti-loop direct transfer."""
from __future__ import annotations

import http.client
import json
import urllib.parse
import uuid
from pathlib import Path

try:
    from core.config import DATA_DIR
except ImportError:
    from config import DATA_DIR

NODE_PATH = DATA_DIR / "node.json"
CHUNK_SIZE = 256 * 1024


def get_or_create_node_id(node_path: Path | None = None) -> str:
    """Return a persistent UUIDv4 identifying this TailSendBox node."""
    target = node_path or NODE_PATH
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        nid = str(data.get("node_id") or "").strip()
        if nid:
            return nid
    except (OSError, ValueError):
        pass
    nid = uuid.uuid4().hex
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"node_id": nid}, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass
    return nid


def probe_peer_node(ip: str, port: int = 53318, timeout: float = 1.0) -> dict:
    """Probe whether a Tailnet IP is running another TailSendBox instance."""
    conn = None
    try:
        conn = http.client.HTTPConnection(ip, int(port), timeout=timeout)
        conn.request("GET", "/api/node")
        resp = conn.getresponse()
        raw = resp.read(4096)
        if resp.status == 200:
            info = json.loads(raw.decode("utf-8", "replace"))
            if isinstance(info, dict) and info.get("node_id"):
                return {"reachable": True, "info": info, "error": ""}
        return {"reachable": False, "info": {}, "error": f"HTTP {resp.status}"}
    except Exception as exc:
        return {"reachable": False, "info": {}, "error": str(exc)}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def send_file_to_peer(
    ip: str,
    file_path: str | Path,
    file_name: str | None = None,
    port: int = 53318,
    origin_node: str = "",
    msg_id: str = "",
    peer_token: str = "",
    timeout: float = 120.0,
) -> dict:
    """Stream a file directly to another TailSendBox node's /api/peer/recv endpoint."""
    path = Path(file_path)
    try:
        size = path.stat().st_size
    except OSError as exc:
        return {"ok": False, "status_code": 0, "error": str(exc)}

    name = file_name or path.name
    query = urllib.parse.urlencode({"name": name})
    req_path = f"/api/peer/recv?{query}"
    headers = {
        "Content-Type": "application/octet-stream",
        "Content-Length": str(size),
        "X-TSB-Origin": origin_node or get_or_create_node_id(),
        "X-TSB-Hop": "0",
        "X-TSB-Msg-Id": msg_id or uuid.uuid4().hex,
    }
    if peer_token:
        headers["Authorization"] = f"Bearer {peer_token}"

    conn = None
    try:
        conn = http.client.HTTPConnection(ip, int(port), timeout=timeout)
        conn.putrequest("POST", req_path)
        for k, v in headers.items():
            conn.putheader(k, v)
        conn.endheaders()
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(CHUNK_SIZE)
                if not chunk:
                    break
                conn.send(chunk)
        resp = conn.getresponse()
        raw = resp.read(2048)
        ok = resp.status in (200, 201, 204)
        detail = raw.decode("utf-8", "replace")[:200]
        return {
            "ok": ok,
            "status_code": resp.status,
            "error": "" if ok else (detail or f"HTTP {resp.status}"),
        }
    except Exception as exc:
        return {"ok": False, "status_code": 0, "error": str(exc)}
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
