"""Background coordinator: folder watcher + Tailscale auto pusher."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

try:
    from core.config import BASE_DIR, ensure_dirs
    from core.search import task_path_allowed
    from core.db import QueueDB
    from core.localsend import probe_device, send_file
    from core.peer import get_or_create_node_id, probe_peer_node, send_file_to_peer
    from core.taildrop import send_via_taildrop
    from core.tailscale import get_status, resolve_target_devices
except ImportError:
    from config import BASE_DIR, ensure_dirs
    from search import task_path_allowed
    from db import QueueDB
    from localsend import probe_device, send_file
    from peer import get_or_create_node_id, probe_peer_node, send_file_to_peer
    from taildrop import send_via_taildrop
    from tailscale import get_status, resolve_target_devices


IGNORE_SUFFIXES = {".tmp", ".part", ".crdownload"}
STABLE_WAIT_SEC = 1.0


class TailSendDaemon:
    """Watches outbox folders and pushes queued files to online Tailscale devices."""

    def __init__(self, cfg: dict, db: QueueDB):
        self.cfg = cfg
        self.db = db
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._online: dict[str, bool] = {}
        self._watcher_thread: threading.Thread | None = None
        self._pusher_thread: threading.Thread | None = None
        self._fanout_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="tailsend-fanout")

    # ---------- lifecycle ----------

    def start(self) -> None:
        if self.is_running():
            return
        self._stop.clear()
        ensure_dirs(self.cfg)
        recovered = self.db.reset_stale_sending()
        if recovered:
            print(f"[daemon] recovered {recovered} stale sending task(s)", flush=True)
        self._watcher_thread = threading.Thread(
            target=self._watch_loop, name="tailsend-watcher", daemon=True
        )
        self._pusher_thread = threading.Thread(
            target=self._push_loop, name="tailsend-pusher", daemon=True
        )
        self._watcher_thread.start()
        self._pusher_thread.start()
        print("[daemon] watcher + auto-pusher started", flush=True)

    def stop(self) -> None:
        self._stop.set()
        for thread in (self._watcher_thread, self._pusher_thread):
            if thread is not None and thread.is_alive():
                thread.join(timeout=5)
        print("[daemon] stopped", flush=True)

    def is_running(self) -> bool:
        return any(
            thread is not None and thread.is_alive()
            for thread in (self._watcher_thread, self._pusher_thread)
        )

    # ---------- helpers ----------

    def _watch_dirs(self) -> list[Path]:
        folders = [Path(self.cfg.get("outbox_dir") or (BASE_DIR / "outbox"))]
        extra = self.cfg.get("extra_watch_dirs") or []
        if isinstance(extra, str):
            extra = [extra]
        for item in extra:
            if item:
                folders.append(Path(item))
        return folders

    def _already_queued(self, file_path: str, signature: tuple) -> bool:
        size, mtime = signature
        return self.db.has_task_signature(file_path, size, mtime)

    def _default_mode(self) -> str:
        return str(self.cfg.get("default_mode") or self.cfg.get("mode") or "auto").lower()

    def _enqueue_file(self, path: Path, signature: tuple) -> None:
        status = get_status(self.cfg.get("tailscale_exe"))
        devices = resolve_target_devices(self.cfg, status) if status.get("ok") else []
        targets: list[str] = []
        for device in devices:
            name = device.get("name") or device.get("hostname")
            if name:
                targets.append(str(name))
        if not targets:
            for entry in self.cfg.get("devices") or []:
                if isinstance(entry, str):
                    name = entry
                elif isinstance(entry, dict):
                    name = (
                        entry.get("name") or entry.get("hostname")
                        or entry.get("device") or entry.get("target_device") or ""
                    )
                else:
                    name = ""
                if name:
                    targets.append(str(name))
        if not targets:
            targets = ["all"]
        mode = self._default_mode()
        for target in dict.fromkeys(targets):
            try:
                task = self.db.add_task(path, target, mode=mode, source="watcher")
                print(
                    f"[watcher] queued ({task['id']})",
                    flush=True,
                )
            except OSError as exc:
                print(f"[watcher] failed to enqueue ({type(exc).__name__})", flush=True)

    def _backoff(self, task: dict) -> float:
        base = float(self.cfg.get("retry_backoff_sec") or 30)
        attempts = int(task.get("attempts") or 0) + 1
        return min(base * max(1, attempts), 3600.0)

    # ---------- watcher ----------

    def _watch_loop(self) -> None:
        interval = max(0.5, float(self.cfg.get("watch_interval_sec") or 3))
        stable: dict[str, tuple] = {}
        enqueued: set[str] = set()
        while not self._stop.is_set():
            try:
                current: set[str] = set()
                for folder in self._watch_dirs():
                    try:
                        entries = sorted(folder.iterdir())
                    except OSError:
                        continue
                    for path in entries:
                        try:
                            if path.is_symlink() or not path.is_file():
                                continue
                            if path.suffix.lower() in IGNORE_SUFFIXES:
                                continue
                            stat = path.stat()
                        except OSError:
                            continue
                        key = str(path)
                        current.add(key)
                        signature = (stat.st_size, stat.st_mtime)
                        previous = stable.get(key)
                        if previous is None or previous[:2] != signature:
                            stable[key] = (signature[0], signature[1], time.time())
                            continue
                        if time.time() - previous[2] < STABLE_WAIT_SEC:
                            continue
                        if key in enqueued or self._already_queued(key, signature):
                            enqueued.add(key)
                            continue
                        self._enqueue_file(path, signature)
                        enqueued.add(key)
                for gone in list(stable):
                    if gone not in current:
                        stable.pop(gone, None)
                        enqueued.discard(gone)
            except Exception as exc:
                print(f"[watcher] error: {type(exc).__name__}", flush=True)
            self._stop.wait(interval)

    # ---------- auto pusher ----------

    def _update_transitions(self, devices: list[dict]) -> None:
        snapshot: dict[str, bool] = {}
        with self._lock:
            for device in devices:
                key = str(device.get("hostname") or device.get("name") or "").lower()
                if not key:
                    continue
                online = bool(device.get("online"))
                if self._online.get(key) is False and online:
                    reset = 0
                    for alias in (
                        device.get("name"), device.get("hostname"),
                        device.get("dns_name"),
                        str(device.get("dns_name") or "").rstrip("."),
                    ):
                        if alias:
                            reset += self.db.reset_retry_for_device(str(alias))
                    print(f"[pusher] device back online, reset {reset} task(s)", flush=True)
                snapshot[key] = online
            self._online = snapshot

    def _devices_for_task(self, task: dict, status: dict, force: bool = False,
                          channel: str | None = None) -> list[dict]:
        if not status.get("ok"):
            return []
        devices = resolve_target_devices(self.cfg, status)
        target = str(task.get("target_device") or "").strip()
        if target.lower() in ("", "all", "*"):
            return [d for d in devices if d.get("online") and d.get("ip4")]

        aliases: dict[str, dict] = {}
        for device in devices:
            for key in (
                device.get("name"), device.get("hostname"), device.get("dns_name"),
                str(device.get("dns_name") or "").rstrip("."), device.get("ip4"),
            ):
                if key:
                    aliases.setdefault(str(key).lower(), device)
        device = aliases.get(target.lower())
        if device is None:
            if force and channel == "taildrop":
                return [{
                    "name": target, "hostname": target, "dns_name": "",
                    "ip4": "", "online": False, "os": "",
                }]
            return []
        if device.get("online") or force:
            return [device]
        return []

    def _push_once(self, task: dict, device: dict, channel: str | None,
                   force: bool) -> dict:
        task_id = task["id"]
        explicit = channel if channel and channel != "auto" else ""
        mode = (explicit or task.get("mode") or "auto").lower()
        if mode == "web":
            if not force:
                return {"ok": True, "skipped": True,
                        "reason": "web 模式：等待手机通过 HTTP Range 下载"}
            mode = "auto"

        if not task_path_allowed(self.cfg, task):
            self.db.mark_failed(task_id, "file unavailable", self._backoff(task))
            return {"ok": False, "error": "file unavailable"}
        self.db.mark_sending(task_id)
        file_path = task["file_path"]
        file_name = task.get("file_name") or Path(file_path).name
        ip = str(device.get("ip4") or "")
        host = (
            device.get("hostname") or device.get("name")
            or str(task.get("target_device") or "")
        )
        port = int(self.cfg.get("localsend_port") or 53317)
        sender_alias = str(self.cfg.get("sender_alias") or "TailSendBox")
        sender_port = int(self.cfg.get("port") or 53318)
        ts_exe = self.cfg.get("tailscale_exe") or None
        prefer_localsend = bool(self.cfg.get("prefer_localsend", True))
        fallback_taildrop = bool(self.cfg.get("fallback_taildrop", True))

        result: dict | None = None
        used = ""

        if mode == "auto" and not prefer_localsend:
            mode = "taildrop"

        # PC-to-PC direct TailSendBox peer delivery when target runs TailSendBox
        if mode == "auto" and ip:
            peer_port = int(device.get("peer_port") or self.cfg.get("port") or 53318)
            self_node = get_or_create_node_id()
            p_probe = probe_peer_node(ip, port=peer_port, timeout=1.0)
            if p_probe.get("reachable") and p_probe["info"].get("node_id") != self_node:
                p_token = str(device.get("peer_token") or self.cfg.get("peer_token") or self.cfg.get("auth_token") or "")
                result = send_file_to_peer(
                    ip,
                    file_path,
                    file_name,
                    port=peer_port,
                    origin_node=self_node,
                    msg_id=f"task-{task_id}",
                    peer_token=p_token,
                )
                used = "peer"

        if result is None and mode in ("auto", "localsend"):
            if ip:
                try:
                    probe = probe_device(ip, port=port, timeout=2.0)
                except Exception as exc:
                    probe = {"reachable": False, "error": str(exc)}
                if probe.get("reachable"):
                    try:
                        result = send_file(
                            ip,
                            file_path,
                            file_name,
                            port=port,
                            sender_alias=sender_alias,
                            sender_port=sender_port,
                            timeout=120,
                        )
                        used = "localsend"
                    except Exception as exc:
                        result = {"ok": False, "error": str(exc)}
            if result is None and mode == "auto" and fallback_taildrop:
                try:
                    result = send_via_taildrop(file_path, host, timeout=600, exe=ts_exe)
                    used = "taildrop"
                except Exception as exc:
                    result = {"ok": False, "error": str(exc)}
            if result is None:
                result = {"ok": False, "error": "LocalSend 不可达" + (
                    "" if not fallback_taildrop or mode != "auto" else "，且未启用 Taildrop 回退"
                )}
                used = "localsend"
        elif mode == "taildrop":
            try:
                result = send_via_taildrop(file_path, host, timeout=600, exe=ts_exe)
                used = "taildrop"
            except Exception as exc:
                result = {"ok": False, "error": str(exc)}
        else:
            result = {"ok": False, "error": f"unknown mode: {mode}"}

        if result.get("ok"):
            self.db.mark_delivered(task_id, used)
        else:
            self.db.mark_failed(task_id, str(result.get("error") or "push failed"),
                                self._backoff(task))
        return {
            "ok": bool(result.get("ok")),
            "channel": used,
            "error": str(result.get("error") or ""),
            "device": host,
        }

    def _push_task(self, task: dict, status: dict | None = None,
                   channel: str | None = None, force: bool = False) -> dict:
        status = status if status is not None else get_status(self.cfg.get("tailscale_exe"))
        devices = self._devices_for_task(task, status, force=force, channel=channel)
        if not devices:
            return {"ok": False, "skipped": True,
                    "error": "目标设备离线或不可达，任务已保留等待重试"}
        results = [self._push_once(task, device, channel, force) for device in devices]
        return {
            "ok": any(item.get("ok") for item in results),
            "task_id": task.get("id"),
            "channel": channel or task.get("mode") or "auto",
            "results": results,
        }

    def trigger_push(self, task_id: str, channel: str = "auto") -> dict:
        """Push one task immediately (called by the Web UI, API or CLI --now)."""
        channel = (channel or "auto").lower()
        if channel not in ("auto", "localsend", "taildrop"):
            return {"ok": False, "error": f"unknown channel: {channel}"}
        task = self.db.get_task(task_id)
        if task is None:
            return {"ok": False, "error": "task not found"}
        return self._push_task(task, channel=channel, force=True)

    def trigger_fanout_async(self, task_ids: list[str], channel: str = "auto") -> None:
        """Dispatch multiple independent target tasks concurrently on the bounded fanout pool."""
        for tid in task_ids:
            try:
                self._fanout_pool.submit(self.trigger_push, tid, channel)
            except RuntimeError:
                pass

    def _push_loop(self) -> None:
        interval = max(1.0, float(self.cfg.get("poll_interval_sec") or 5))
        max_attempts = int(self.cfg.get("max_attempts") or 5)
        while not self._stop.is_set():
            try:
                status = get_status(self.cfg.get("tailscale_exe"))
                if status.get("ok"):
                    self._update_transitions(resolve_target_devices(self.cfg, status))
                if self.cfg.get("auto_push", True):
                    for task in self.db.get_pending_tasks(max_attempts=max_attempts):
                        if self._stop.is_set():
                            break
                        self._push_task(task, status=status)
            except Exception as exc:
                print(f"[pusher] error: {type(exc).__name__}", flush=True)
            self._stop.wait(interval)
