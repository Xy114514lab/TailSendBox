#!/usr/bin/env python3
"""TailSendBox command line interface."""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import time
import zipfile
from pathlib import Path

try:
    from core.config import BASE_DIR, DATA_DIR, ensure_dirs, load_config
    from core.db import QueueDB
    from core.http_server import HTTPContext, WebService, delete_task_file
    from core.localsend import probe_device, send_text
    from core.taildrop import receive_via_taildrop
    from core.tailscale import get_status, resolve_target_devices
    from core.worker import TailSendDaemon
except ImportError:
    from config import BASE_DIR, DATA_DIR, ensure_dirs, load_config
    from db import QueueDB
    from http_server import HTTPContext, WebService, delete_task_file
    from localsend import probe_device, send_text
    from taildrop import receive_via_taildrop
    from tailscale import get_status, resolve_target_devices
    from worker import TailSendDaemon


PID_PATH = DATA_DIR / "daemon.pid"
IGNORE_SUFFIXES = {".tmp", ".part", ".crdownload"}
MODES = ("auto", "localsend", "taildrop", "web")


def _fmt_size(number: float) -> str:
    size = float(number or 0)
    if size < 1024:
        return f"{int(size)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        size /= 1024
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
    return f"{size:.1f} TB"


def _unique_path(directory: Path, name: str) -> Path:
    target = directory / name
    if not target.exists():
        return target
    stem, suffix = Path(name).stem, Path(name).suffix
    for index in range(1, 10000):
        target = directory / f"{stem}_{index}{suffix}"
        if not target.exists():
            return target
    return directory / f"{stem}_{int(time.time())}{suffix}"


def _zip_paths(raw_paths: list[Path], outbox: Path) -> Path:
    """Pack files or directories into a single zip archive inside outbox."""
    first = raw_paths[0]
    archive_name = f"{first.stem or 'bundle'}.zip" if len(raw_paths) == 1 else f"tailsend_{int(time.time())}.zip"
    zip_path = _unique_path(outbox, archive_name)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in raw_paths:
            if path.is_dir():
                for item in sorted(path.rglob("*")):
                    if item.is_file() and item.suffix.lower() not in IGNORE_SUFFIXES:
                        arcname = str(Path(path.name) / item.relative_to(path))
                        zf.write(item, arcname=arcname)
            elif path.is_file() and path.suffix.lower() not in IGNORE_SUFFIXES:
                zf.write(path, arcname=path.name)
    return zip_path


def _pid_alive(pid: int) -> bool:
    try:
        if os.name == "nt":
            import ctypes
            kernel = ctypes.windll.kernel32
            handle = kernel.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return False
                return code.value == 259  # STILL_ACTIVE
            finally:
                kernel.CloseHandle(handle)
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _read_pid() -> int | None:
    try:
        pid = int(PID_PATH.read_text(encoding="utf-8").strip())
        return pid if pid > 0 else None
    except (OSError, ValueError):
        return None


def _write_pid(pid: int) -> None:
    PID_PATH.parent.mkdir(parents=True, exist_ok=True)
    PID_PATH.write_text(str(pid), encoding="utf-8")


def _remove_pid() -> None:
    try:
        PID_PATH.unlink(missing_ok=True)
    except OSError:
        pass


def _load():
    cfg = load_config()
    ensure_dirs(cfg)
    return cfg


# ---------- subcommands ----------

def cmd_send(args) -> int:
    cfg = _load()
    existing_inputs: list[Path] = []
    candidates: list[Path] = []
    for raw in args.paths:
        path = Path(raw)
        if path.is_dir():
            existing_inputs.append(path)
            if not args.zip:
                candidates.extend(
                    item for item in sorted(path.rglob("*"))
                    if item.is_file() and item.suffix.lower() not in IGNORE_SUFFIXES
                )
        elif path.is_file():
            if path.suffix.lower() not in IGNORE_SUFFIXES:
                existing_inputs.append(path)
                if not args.zip:
                    candidates.append(path)
        else:
            print(f"[send] 跳过不存在路径：{path}")

    outbox = Path(cfg.get("outbox_dir") or (BASE_DIR / "outbox"))
    outbox.mkdir(parents=True, exist_ok=True)

    if args.zip:
        if not existing_inputs:
            print("[send] 没有可打包的文件")
            return 1
        zip_path = _zip_paths(existing_inputs, outbox)
        print(f"[send] 已打包：{zip_path.name} ({_fmt_size(zip_path.stat().st_size)})")
        candidates = [zip_path]

    if not candidates:
        print("[send] 没有可发送的文件")
        return 1

    target_arg = args.to or str(cfg.get("default_target") or "all")
    excludes = {
        x.strip().casefold()
        for x in str(getattr(args, "exclude", "") or "").split(",")
        if x.strip()
    }
    targets: list[str] = []
    if target_arg.lower() in ("all", "*"):
        status = get_status(cfg.get("tailscale_exe"))
        if status.get("ok"):
            targets = [
                str(item.get("name") or item.get("hostname"))
                for item in resolve_target_devices(cfg, status)
                if (item.get("name") or item.get("hostname"))
                and str(item.get("name") or item.get("hostname")).casefold() not in excludes
                and str(item.get("hostname") or "").casefold() not in excludes
            ]
        if not targets:
            targets = ["all"]
    else:
        targets = [
            t.strip() for t in target_arg.split(",")
            if t.strip() and t.strip().casefold() not in excludes
        ]
        if not targets:
            print("[send] 目标设备均被排除，没有可发送目标")
            return 1

    mode = args.mode or str(cfg.get("default_mode") or cfg.get("mode") or "auto").lower()
    source = (args.source or "manual").strip() or "manual"

    db = QueueDB()
    created = []
    try:
        for original in candidates:
            file_path = original
            if args.copy and not args.zip:
                copied = _unique_path(outbox, original.name)
                shutil.copy2(original, copied)
                file_path = copied
            for target in dict.fromkeys(targets):
                try:
                    task = db.add_task(file_path, target, mode=mode, source=source)
                    created.append(task)
                    print(f"[send] 入队 {task['id']}  {original.name} -> {target}")
                except OSError as exc:
                    print(f"[send] 失败 {original.name} -> {target}: {exc}")
    finally:
        db.close()

    if not created:
        print("[send] 没有任务被创建")
        return 1
    print(f"[send] 完成，共 {len(created)} 个任务（模式 {mode}）")

    if args.now:
        daemon = TailSendDaemon(cfg, QueueDB())
        try:
            for task in created:
                result = daemon.trigger_push(task["id"], channel="auto")
                detail = result.get("error") or result.get("skipped") or "ok"
                print(f"[send] 立即推送 {task['id']}: {detail}")
        finally:
            daemon.db.close()
    return 0


def cmd_text(args) -> int:
    cfg = _load()
    content = " ".join(args.content).strip()
    if not content:
        print("[text] 内容不能为空")
        return 1
    db = QueueDB()
    try:
        note = db.add_note(content, source=args.source or "cli")
        print(f"[text] 已保存剪贴板文本 {note['id']}")
    finally:
        db.close()

    if args.push:
        status = get_status(cfg.get("tailscale_exe"))
        if not status.get("ok"):
            print(f"[text] Tailscale 不可用：{status.get('error', '')}")
            return 1
        devices = resolve_target_devices(cfg, status)
        target = (args.to or "all").lower()
        port = int(cfg.get("localsend_port") or 53317)
        alias = str(cfg.get("sender_alias") or "TailSendBox")
        sender_port = int(cfg.get("port") or 53318)
        pushed = 0
        for dev in devices:
            if not dev.get("ip4"):
                continue
            if target not in ("all", "*") and target not in (
                str(dev.get("name") or "").lower(),
                str(dev.get("hostname") or "").lower(),
                str(dev.get("ip4") or "").lower(),
            ):
                continue
            res = send_text(dev["ip4"], content, port=port, sender_alias=alias, sender_port=sender_port)
            label = dev.get("name") or dev.get("hostname")
            print(f"[text] LocalSend -> {label}: {'ok' if res.get('ok') else res.get('error')}")
            if res.get("ok"):
                pushed += 1
        if pushed == 0:
            print("[text] 未成功推送到任何设备（已保存在 Web 共享剪贴板中）")
    return 0


def cmd_receive(args) -> int:
    cfg = _load()
    dest = Path(args.dir or cfg.get("upload_dir") or (BASE_DIR / "upload"))
    result = receive_via_taildrop(
        dest, conflict=args.conflict, exe=cfg.get("tailscale_exe") or None
    )
    if not result.get("ok"):
        print(f"[receive] 拉取失败：{result.get('error', '')}", file=sys.stderr)
        return 1
    files = result.get("files") or []
    if not files:
        print(f"[receive] Taildrop 收件箱为空（目录：{dest}）")
    else:
        print(f"[receive] 已接收 {len(files)} 个文件到 {dest}：")
        for name in files:
            print(f"  - {name}")
    return 0


def cmd_serve(args) -> int:
    cfg = _load()
    port = int(args.port or cfg.get("port") or 53318)
    cfg["port"] = port
    status = get_status(cfg.get("tailscale_exe"))
    ts_ip = ""
    if status.get("ok"):
        ts_ip = str(status.get("self", {}).get("ip4") or "")

    db = QueueDB()
    daemon = TailSendDaemon(cfg, db)
    daemon.start()
    web = WebService(HTTPContext(cfg, db, daemon, ts_ip, port))
    try:
        bound = web.start()
        if not bound:
            print(f"[serve] 无法监听端口 {port}，服务未启动", file=sys.stderr)
            return 1
        _write_pid(os.getpid())
        print(f"[serve] TailSendBox 服务已启动（PID {os.getpid()}）")
        if ts_ip:
            print(f"[serve] Tailscale 地址：http://{ts_ip}:{port}")
        for url in bound:
            print(f"[serve] 监听：{url}")
        if not status.get("ok"):
            print(f"[serve] 警告：Tailscale 状态不可用 — {status.get('error', '')}")
        print("[serve] 按 Ctrl+C 停止")
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n[serve] 收到 Ctrl+C，正在停止…")
    finally:
        web.stop()
        daemon.stop()
        db.close()
        _remove_pid()
    return 0


def cmd_status(args) -> int:
    cfg = _load()
    status = get_status(cfg.get("tailscale_exe"))
    if not status.get("ok"):
        print(f"[status] Tailscale 不可用：{status.get('error', '')}")
    else:
        self_info = status.get("self", {})
        print(
            f"[status] 本机：{self_info.get('hostname', '?')} "
            f"{self_info.get('ip4') or '无 IP'} "
            f"({'在线' if self_info.get('online') else '离线'})"
        )
        print("[status] 设备：")
        peers = status.get("peers") or []
        if not peers:
            print("  （无 peer）")
        for peer in peers:
            line = (
                f"  {peer.get('hostname', '?'):<20} "
                f"{peer.get('ip4') or '-':<16} "
                f"{peer.get('os') or '-':<10} "
                f"{'在线' if peer.get('online') else '离线'}"
            )
            if peer.get("online") and peer.get("ip4"):
                probe = probe_device(
                    peer["ip4"], port=int(cfg.get("localsend_port") or 53317), timeout=2.0
                )
                line += f"  LocalSend:{cfg.get('localsend_port', 53317)} " + (
                    "可达" if probe.get("reachable") else "不可达"
                )
            print(line)

    print("[status] 目标设备：")
    for device in resolve_target_devices(cfg, status):
        print(
            f"  {device.get('name') or device.get('hostname', '?'):<20} "
            f"{'在线' if device.get('online') else '离线'}"
        )

    pid = _read_pid()
    if pid is not None and _pid_alive(pid):
        print(f"[status] 守护进程：运行中（PID {pid}）")
    else:
        print("[status] 守护进程：未运行")

    db = QueueDB()
    try:
        stats = db.stats()
        print(
            "[status] 队列：总数 {total} / 等待 {pending} / 发送中 {sending} / "
            "已送达 {delivered} / 失败 {failed}".format(**stats)
        )
        pending = db.get_pending_tasks()
        if pending:
            print("[status] 待处理：")
            for task in pending[:10]:
                print(f"  {task['id']}  {task['file_name']} -> {task['target_device']}")
    finally:
        db.close()
    return 0


def cmd_list(args) -> int:
    db = QueueDB()
    try:
        tasks = db.list_tasks(include_done=bool(args.all))
        if not tasks:
            print("[list] 队列为空（加 --all 查看已完成）")
            return 0
        for task in tasks:
            print(
                f"{task['id']}  {task['status']:<10} {task['source']:<11} "
                f"{_fmt_size(task['size']):>9}  "
                f"{task['file_name'][:42]:<42} -> {task['target_device']}"
            )
        print(f"[list] 共 {len(tasks)} 项")
    finally:
        db.close()
    return 0


def cmd_retry(args) -> int:
    db = QueueDB()
    try:
        if args.id.lower() == "all":
            tasks = [t for t in db.list_tasks() if t["status"] == "failed"]
        else:
            task = db.get_task(args.id)
            tasks = [task] if task is not None else []
        if not tasks:
            print("[retry] 没有需要重试的任务")
            return 1
        for task in tasks:
            db.reset_for_manual_retry(task["id"])
            print(f"[retry] 已重新排队 {task['id']}  {task['file_name']}")
    finally:
        db.close()
    return 0


def cmd_delete(args) -> int:
    cfg = _load()
    db = QueueDB()
    try:
        task = db.get_task(args.id)
        if task is None:
            print(f"[delete] 找不到任务 {args.id}")
            return 1
        removed = delete_task_file(task, cfg, db=db)
        db.delete_task(args.id)
        print(
            f"[delete] 已删除 {args.id}（{'同时删除了文件' if removed else '仅删除任务记录，文件保留'}）"
        )
    finally:
        db.close()
    return 0


def cmd_clear(args) -> int:
    cfg = _load()
    db = QueueDB()
    try:
        removed = db.clear_completed()
        files_deleted = 0
        if args.delete_files:
            for task in removed:
                if delete_task_file(task, cfg, db=db):
                    files_deleted += 1
        print(f"[clear] 已清理 {len(removed)} 条已完成记录（删除文件 {files_deleted} 个）")
    finally:
        db.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tailsend", description="TailSendBox — 通过 Tailscale 中转文件与剪贴板到手机"
    )
    sub = parser.add_subparsers(dest="command", metavar="命令")

    send = sub.add_parser("send", help="把文件或目录加入发送队列")
    send.add_argument("paths", nargs="+", help="文件或目录路径")
    send.add_argument("--to", default=None, help="目标设备名（支持逗号分隔多设备，如 phoneA,phoneB）或 all")
    send.add_argument("--exclude", default="", help="当 --to all 时排除的设备名（逗号分隔）")
    send.add_argument("--mode", choices=MODES, default=None,
                      help="推送模式：auto/localsend/taildrop/web（默认取配置）")
    send.add_argument("--source", default="manual",
                      help="来源标签（如 manual/cli/watcher/automation，默认 manual）")
    send.add_argument("--copy", action="store_true", help="先复制到 outbox 目录再入队")
    send.add_argument("--zip", action="store_true", help="将目录或多个文件打包成单个 zip 后再入队")
    send.add_argument("--now", action="store_true", help="在线时立即推送")
    send.set_defaults(func=cmd_send)

    text_p = sub.add_parser("text", help="发送文本/链接到共享剪贴板（可选推 LocalSend）")
    text_p.add_argument("content", nargs="+", help="文本内容")
    text_p.add_argument("--to", default="all", help="推送目标设备名或 all")
    text_p.add_argument("--source", default="cli", help="来源标签")
    text_p.add_argument("--push", action="store_true", help="同时尝试通过 LocalSend 推送")
    text_p.set_defaults(func=cmd_text)

    recv = sub.add_parser("receive", help="拉取 Taildrop 收件箱文件到本地 upload 目录")
    recv.add_argument("--dir", default=None, help="保存目录（默认取 upload_dir）")
    recv.add_argument("--conflict", choices=("rename", "overwrite", "skip"), default="rename",
                      help="同名冲突策略（默认 rename）")
    recv.set_defaults(func=cmd_receive)

    serve = sub.add_parser("serve", help="启动 HTTP 服务与后台守护线程")
    serve.add_argument("--port", type=int, default=None, help="监听端口（默认取配置或 53318）")
    serve.set_defaults(func=cmd_serve)

    status = sub.add_parser("status", help="查看 Tailscale、LocalSend、守护进程与队列状态")
    status.add_argument("--port", type=int, default=53318, help="保留参数")
    status.set_defaults(func=cmd_status)

    listing = sub.add_parser("list", help="列出队列任务")
    listing.add_argument("--all", action="store_true", help="包含已完成任务")
    listing.set_defaults(func=cmd_list)

    retry = sub.add_parser("retry", help="重试任务：retry <id|all>")
    retry.add_argument("id", help="任务 ID 或 all")
    retry.set_defaults(func=cmd_retry)

    delete = sub.add_parser("delete", help="删除任务：delete <id>")
    delete.add_argument("id", help="任务 ID")
    delete.set_defaults(func=cmd_delete)

    clear = sub.add_parser("clear", help="清理已完成任务记录")
    clear.add_argument("--delete-files", action="store_true", help="同时删除 outbox/upload 内的副本文件")
    clear.set_defaults(func=cmd_clear)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
