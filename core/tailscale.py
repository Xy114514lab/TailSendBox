"""Tailscale status inspection and device resolution."""
from __future__ import annotations

import json
import subprocess
import threading
import time

try:
    from core.config import find_tailscale_exe
except ImportError:
    from config import find_tailscale_exe

_STATUS_CACHE_LOCK = threading.Lock()
_STATUS_CACHE: dict[str, tuple[float, dict]] = {}
_STATUS_TTL_SEC = 2.5


def _first_ipv4(ips) -> str:
    for ip in ips or []:
        text = str(ip)
        if ":" not in text:
            return text
    return ""


def get_status(exe: str | None = None, use_cache: bool = True) -> dict:
    exe = exe or find_tailscale_exe()
    if not exe:
        return {"ok": False, "self": {}, "peers": [], "error": "tailscale executable not found"}
    cache_key = str(exe)
    now = time.monotonic()
    if use_cache:
        with _STATUS_CACHE_LOCK:
            cached = _STATUS_CACHE.get(cache_key)
            if cached and (now - cached[0]) < _STATUS_TTL_SEC:
                return cached[1]
    with _STATUS_CACHE_LOCK:
        if use_cache:
            cached = _STATUS_CACHE.get(cache_key)
            if cached and (time.monotonic() - cached[0]) < _STATUS_TTL_SEC:
                return cached[1]
        result_dict = _fetch_status(exe)
        _STATUS_CACHE[cache_key] = (time.monotonic(), result_dict)
        return result_dict


def _fetch_status(exe: str) -> dict:
    try:
        result = subprocess.run(
            [exe, "status", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "self": {}, "peers": [], "error": str(exc)}
    if result.returncode != 0:
        error = (result.stderr or result.stdout or "").strip()
        return {
            "ok": False,
            "self": {},
            "peers": [],
            "error": error or f"tailscale status exited with {result.returncode}",
        }
    try:
        data = json.loads(result.stdout)
    except (ValueError, TypeError) as exc:
        return {"ok": False, "self": {}, "peers": [], "error": f"invalid status JSON: {exc}"}
    self_node = data.get("Self") or {}
    self_rec = {
        "hostname": self_node.get("HostName", ""),
        "os": self_node.get("OS", ""),
        "ip4": _first_ipv4(self_node.get("TailscaleIPs")),
        "online": bool(self_node.get("Online", False)),
    }
    peers = []
    for node in (data.get("Peer") or {}).values():
        dns_name = node.get("DNSName", "")
        peers.append(
            {
                "hostname": node.get("HostName", ""),
                "dns_name": dns_name,
                "os": node.get("OS", ""),
                "ip4": _first_ipv4(node.get("TailscaleIPs")),
                "online": bool(node.get("Online", False)),
                "active": bool(node.get("Active", False)),
            }
        )
    return {"ok": True, "self": self_rec, "peers": peers, "error": ""}


def get_self_ip4() -> str:
    status = get_status()
    if not status.get("ok"):
        return ""
    return status["self"].get("ip4", "")


def resolve_target_devices(cfg: dict, status: dict) -> list[dict]:
    peers = status.get("peers") or []
    by_name: dict[str, dict] = {}
    for peer in peers:
        for key in (peer.get("hostname"), peer.get("dns_name"), (peer.get("dns_name") or "").rstrip(".")):
            if key:
                by_name.setdefault(str(key).lower(), peer)

    devices: list[dict] = []
    seen: set[str] = set()
    for entry in cfg.get("devices") or []:
        if isinstance(entry, str):
            extra = {"hostname": entry}
        elif isinstance(entry, dict):
            extra = dict(entry)
        else:
            continue
        name = (
            extra.get("name")
            or extra.get("device")
            or extra.get("target_device")
            or extra.get("hostname")
            or ""
        )
        host = extra.get("hostname") or name
        peer = by_name.get(str(host).lower()) or by_name.get(str(name).lower()) or {}
        record = {
            "name": str(name),
            "hostname": peer.get("hostname", str(host)),
            "dns_name": peer.get("dns_name", ""),
            "os": peer.get("os", extra.get("os", "")),
            "ip4": peer.get("ip4") or extra.get("ip4") or extra.get("fallback_ip", ""),
            "online": peer.get("online", False),
            "active": peer.get("active", False),
            "enabled": bool(extra.get("enabled", True)),
        }
        for key, value in extra.items():
            if key not in record:
                record[key] = value
        if record["enabled"]:
            devices.append(record)
            seen.add(record["hostname"].lower())

    if not devices:
        for peer in peers:
            hostname = peer.get("hostname", "")
            if hostname.lower() in seen:
                continue
            devices.append(
                {
                    "name": hostname,
                    "hostname": hostname,
                    "dns_name": peer.get("dns_name", ""),
                    "os": peer.get("os", ""),
                    "ip4": peer.get("ip4", ""),
                    "online": peer.get("online", False),
                    "active": peer.get("active", False),
                    "enabled": True,
                }
            )
            seen.add(hostname.lower())
    return devices
