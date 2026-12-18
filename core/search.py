"""Safe, scoped, zero-dependency remote file search for TailSendBox."""
from __future__ import annotations

import datetime
import os
import re
import shlex
import stat
import threading
import time
from pathlib import Path

try:
    from core.config import BASE_DIR
except ImportError:
    from config import BASE_DIR

SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "$recycle.bin",
    "system volume information",
}
IGNORE_SUFFIXES = {".tmp", ".part", ".crdownload"}
MAX_INDEX_FILES = 100_000
DEFAULT_CACHE_TTL_SEC = 60.0
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400

_SIZE_RE = re.compile(r"^size([<>]=?)(\d+(?:\.\d+)?)(b|k|kb|kib|m|mb|mib|g|gb|gib)?$", re.I)
_SIZE_UNITS = {
    "": 1, "b": 1,
    "k": 1024, "kb": 1024, "kib": 1024,
    "m": 1024 ** 2, "mb": 1024 ** 2, "mib": 1024 ** 2,
    "g": 1024 ** 3, "gb": 1024 ** 3, "gib": 1024 ** 3,
}


def _is_reparse_or_symlink(path: Path) -> bool:
    """True if path is a symlink or Windows junction/reparse point."""
    try:
        st = os.lstat(path)
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    return False


def resolve_search_roots(cfg: dict) -> list[dict]:
    """Return normalized list of {id, name, path} dicts from cfg['search_roots']."""
    raw = cfg.get("search_roots")
    entries: list[tuple[str, Path]] = []
    if isinstance(raw, list) and raw:
        for idx, item in enumerate(raw):
            if isinstance(item, str) and item.strip():
                p = Path(item.strip())
                entries.append((p.name or f"root-{idx}", p))
            elif isinstance(item, dict) and item.get("path"):
                p = Path(str(item["path"]).strip())
                name = str(item.get("name") or p.name or f"root-{idx}").strip()
                entries.append((name, p))
    else:
        for label, key, fallback in (
            ("Outbox", "outbox_dir", BASE_DIR / "outbox"),
            ("Inbox", "upload_dir", BASE_DIR / "upload"),
        ):
            p = Path(cfg.get(key) or fallback)
            entries.append((label, p))

    roots: list[dict] = []
    seen_paths: set[str] = set()
    for name, path in entries:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        key = str(resolved).lower()
        if key in seen_paths or not resolved.is_dir():
            continue
        seen_paths.add(key)
        roots.append({"id": str(len(roots)), "name": name, "path": resolved})
    return roots


def resolve_search_file(cfg: dict, root_id: str, rel_path: str) -> Path | None:
    """Safely resolve (root_id, rel_path) strictly within a configured search root."""
    roots = resolve_search_roots(cfg)
    root = next((r for r in roots if r["id"] == str(root_id)), None)
    if root is None:
        return None
    root_dir: Path = root["path"]
    cleaned = str(rel_path or "").replace("\\", "/").lstrip("/")
    parts = [p for p in cleaned.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return None

    # Walk every segment from root_dir to reject symlinks & Windows junctions mid-path.
    cur = root_dir
    for part in parts:
        cur = cur / part
        if _is_reparse_or_symlink(cur):
            return None
    try:
        st = os.lstat(cur)
        if not stat.S_ISREG(st.st_mode):
            return None
        resolved = cur.resolve()
        resolved.relative_to(root_dir)
    except (OSError, ValueError):
        return None
    return resolved


def parse_query(query: str) -> dict:
    """Parse copyparty-style query: quoted phrases, size>10mb, after:YYYY-MM-DD, days:N, path:sub, ext:pdf."""
    text = str(query or "").strip()
    if not text:
        return {"terms": [], "path_terms": [], "exts": set(), "min_size": None, "max_size": None, "after_ts": None}
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()

    terms: list[str] = []
    path_terms: list[str] = []
    exts: set[str] = set()
    min_size: int | None = None
    max_size: int | None = None
    after_ts: float | None = None

    for tok in tokens:
        low = tok.lower()
        m_size = _SIZE_RE.match(low)
        if m_size:
            op, num_s, unit = m_size.group(1), m_size.group(2), (m_size.group(3) or "")
            val = int(float(num_s) * _SIZE_UNITS[unit])
            if op.startswith(">"):
                min_size = max(min_size, val) if min_size is not None else val
            else:
                max_size = min(max_size, val) if max_size is not None else val
            continue
        if low.startswith("path:") and len(low) > 5:
            path_terms.append(low[5:])
            continue
        if low.startswith("ext:") and len(low) > 4:
            for item in low[4:].split(","):
                item = item.strip().lstrip(".")
                if item:
                    exts.add(item)
            continue
        if low.startswith("days:") and len(low) > 5:
            try:
                days = max(0.0, float(low[5:]))
                ts = time.time() - days * 86400.0
                after_ts = max(after_ts, ts) if after_ts is not None else ts
                continue
            except ValueError:
                pass
        if low.startswith("after:") and len(low) > 6:
            try:
                dt = datetime.datetime.strptime(low[6:], "%Y-%m-%d")
                ts = dt.timestamp()
                after_ts = max(after_ts, ts) if after_ts is not None else ts
                continue
            except ValueError:
                pass
        terms.append(low)

    return {
        "terms": terms,
        "path_terms": path_terms,
        "exts": exts,
        "min_size": min_size,
        "max_size": max_size,
        "after_ts": after_ts,
    }


class RemoteFileIndex:
    """In-memory scoped file index with TTL caching and symlink/junction/skip-dir guards."""

    def __init__(self, ttl_sec: float = DEFAULT_CACHE_TTL_SEC):
        self.ttl_sec = ttl_sec
        self._lock = threading.RLock()
        self._built_at: float = 0.0
        self._entries: list[dict] = []
        self._roots_key: tuple[str, ...] = ()
        self._truncated: bool = False

    def _scan(self, roots: list[dict]) -> tuple[list[dict], bool]:
        entries: list[dict] = []
        truncated = False
        for root in roots:
            root_id = root["id"]
            root_name = root["name"]
            root_path: Path = root["path"]
            stack: list[Path] = [root_path]
            while stack:
                current = stack.pop()
                try:
                    with os.scandir(current) as it:
                        for entry in it:
                            try:
                                p = Path(entry.path)
                                if entry.is_symlink() or _is_reparse_or_symlink(p):
                                    continue
                                if entry.is_dir(follow_symlinks=False):
                                    if entry.name.lower() in SKIP_DIRS:
                                        continue
                                    stack.append(p)
                                elif entry.is_file(follow_symlinks=False):
                                    suffix = Path(entry.name).suffix.lower()
                                    if suffix in IGNORE_SUFFIXES:
                                        continue
                                    st = entry.stat(follow_symlinks=False)
                                    rel = p.relative_to(root_path).as_posix()
                                    entries.append(
                                        {
                                            "root_id": root_id,
                                            "root_name": root_name,
                                            "rel_path": rel,
                                            "name": entry.name,
                                            "name_lc": entry.name.lower(),
                                            "rel_lc": rel.lower(),
                                            "ext": suffix.lstrip("."),
                                            "size": st.st_size,
                                            "mtime": st.st_mtime,
                                        }
                                    )
                                    if len(entries) >= MAX_INDEX_FILES:
                                        truncated = True
                                        return entries, truncated
                            except OSError:
                                continue
                except OSError:
                    continue
        return entries, truncated

    def ensure_index(self, cfg: dict, force: bool = False) -> dict:
        roots = resolve_search_roots(cfg)
        roots_key = tuple(f"{r['id']}:{r['path']}" for r in roots)
        now = time.time()
        with self._lock:
            stale = (
                force
                or roots_key != self._roots_key
                or (now - self._built_at) > self.ttl_sec
            )
            if stale:
                entries, truncated = self._scan(roots)
                self._entries = entries
                self._roots_key = roots_key
                self._built_at = time.time()
                self._truncated = truncated
            return {
                "roots": [{"id": r["id"], "name": r["name"]} for r in roots],
                "indexed_count": len(self._entries),
                "truncated": self._truncated,
                "built_at": self._built_at,
            }

    def search(
        self,
        cfg: dict,
        query: str = "",
        root_id: str = "",
        ext: str = "",
        sort: str = "mtime",
        limit: int = 50,
    ) -> dict:
        meta = self.ensure_index(cfg, force=False)
        parsed = parse_query(query)
        exts = set(parsed["exts"])
        for part in str(ext or "").split(","):
            part = part.strip().lower().lstrip(".")
            if part:
                exts.add(part)
        root_filter = str(root_id or "").strip()
        cap = max(1, min(int(limit or 50), 200))

        with self._lock:
            snapshot = list(self._entries)

        matched: list[dict] = []
        for item in snapshot:
            if root_filter and item["root_id"] != root_filter:
                continue
            if exts and item["ext"] not in exts:
                continue
            if parsed["min_size"] is not None and item["size"] < parsed["min_size"]:
                continue
            if parsed["max_size"] is not None and item["size"] > parsed["max_size"]:
                continue
            if parsed["after_ts"] is not None and item["mtime"] < parsed["after_ts"]:
                continue
            if parsed["path_terms"] and not all(pt in item["rel_lc"] for pt in parsed["path_terms"]):
                continue
            if parsed["terms"] and not all(t in item["rel_lc"] for t in parsed["terms"]):
                continue
            matched.append(item)

        if sort == "size":
            matched.sort(key=lambda x: x["size"], reverse=True)
        elif sort == "name":
            matched.sort(key=lambda x: x["name_lc"])
        else:
            matched.sort(key=lambda x: x["mtime"], reverse=True)

        total_matched = len(matched)
        items = [
            {
                "root_id": x["root_id"],
                "root_name": x["root_name"],
                "rel_path": x["rel_path"],
                "name": x["name"],
                "ext": x["ext"],
                "size": x["size"],
                "mtime": x["mtime"],
            }
            for x in matched[:cap]
        ]
        return {
            **meta,
            "query": query,
            "total_matched": total_matched,
            "items": items,
        }
