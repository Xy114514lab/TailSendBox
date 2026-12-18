"""Taildrop send & receive backend using `tailscale file cp/get`."""
from __future__ import annotations

import subprocess
from pathlib import Path

try:
    from core.config import find_tailscale_exe
except ImportError:
    from config import find_tailscale_exe


def send_via_taildrop(
    file_path: str,
    target_hostname: str,
    timeout: float = 600,
    exe: str | None = None,
) -> dict:
    ts_exe = exe or find_tailscale_exe()
    if not ts_exe:
        return {"ok": False, "stdout": "", "error": "tailscale executable not found"}
    target = str(target_hostname)
    if not target.endswith(":"):
        target += ":"
    try:
        result = subprocess.run(
            [ts_exe, "file", "cp", str(file_path), target],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "stdout": "", "error": str(exc)}
    stdout = result.stdout or ""
    error = ""
    if result.returncode != 0:
        error = (result.stderr or stdout or "").strip() or f"exit code {result.returncode}"
    return {"ok": result.returncode == 0, "stdout": stdout, "error": error}


def receive_via_taildrop(
    dest_dir: str | Path,
    conflict: str = "rename",
    timeout: float = 120,
    exe: str | None = None,
) -> dict:
    """Pull waiting Taildrop inbox files into dest_dir via `tailscale file get`."""
    ts_exe = exe or find_tailscale_exe()
    if not ts_exe:
        return {"ok": False, "files": [], "stdout": "", "error": "tailscale executable not found"}
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    before = {p.name for p in dest.iterdir() if p.is_file()}
    cmd = [ts_exe, "file", "get", f"--conflict={conflict}", str(dest)]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "files": [], "stdout": "", "error": str(exc)}
    stdout = (result.stdout or "").strip()
    stderr = (result.stderr or "").strip()
    if result.returncode != 0:
        return {
            "ok": False,
            "files": [],
            "stdout": stdout,
            "error": stderr or stdout or f"exit code {result.returncode}",
        }
    after = {p.name for p in dest.iterdir() if p.is_file()}
    received = sorted(after - before)
    return {"ok": True, "files": received, "stdout": stdout, "error": ""}
