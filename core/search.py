"""Safe, scoped, zero-dependency remote file search for TailSendBox."""
from __future__ import annotations

import datetime
import hashlib
import os
import re
import shlex
import stat
import threading
import time
from pathlib import Path

try:
    from core.config import BASE_DIR, CONFIG_PATH, DATA_DIR
except ImportError:
    from config import BASE_DIR, CONFIG_PATH, DATA_DIR

# Always-blocked directory names (lowercase) — cannot be bypassed by config
HARD_DENY_DIRS = {
    ".ssh",
    ".gnupg",
    ".aws",
    ".azure",
    ".kube",
    ".docker",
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

# Always-blocked path fragment sequences (lowercase posix substrings)
HARD_DENY_PATH_PARTS = (
    "/appdata/local/microsoft/credentials",
    "/appdata/roaming/microsoft/protect",
    "/appdata/local/google/chrome",
    "/appdata/local/microsoft/edge",
    "/appdata/roaming/mozilla",
)

# Always-blocked filenames & extensions (lowercase)
HARD_DENY_FILES = {
    ".env",
    "authorized_keys",
    "known_hosts",
    "credentials",
    "login data",
    "cookies",
    "local state",
    "web data",
    "key4.db",
    "logins.json",
    "daemon.pid",
}
HARD_DENY_PREFIXES = (".env.", "id_rsa", "id_ed25519", "id_dsa", "id_ecdsa")
HARD_DENY_SUFFIXES = {
    ".pem", ".key", ".p12", ".pfx", ".kdbx", ".ovpn",
    ".tmp", ".part", ".crdownload",
}

MAX_INDEX_FILES = 50_000
MAX_SCAN_DEPTH = 20
MAX_SCAN_SEC = 5.0
MAX_QUERY_LEN = 200
DEFAULT_CACHE_TTL_SEC = 60.0
REINDEX_COOLDOWN_SEC = 3.0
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


def _is_internal_app_path(resolved: Path) -> bool:
    """Never expose TailSendBox's own config.json or data/ directory."""
    try:
        cfg_res = CONFIG_PATH.resolve()
        data_res = DATA_DIR.resolve()
    except OSError:
        return False
    if resolved == cfg_res or resolved == data_res or data_res in resolved.parents:
        return True
    return False


def _is_denied_dir(name: str, full_posix_lc: str, include_hidden: bool) -> bool:
    low = name.casefold()
    if low in HARD_DENY_DIRS:
        return True
    if not include_hidden and name.startswith("."):
        return True
    for frag in HARD_DENY_PATH_PARTS:
        if frag in full_posix_lc:
            return True
    return False


def _is_denied_file(name: str, include_hidden: bool) -> bool:
    low = name.casefold()
    if low in HARD_DENY_FILES:
        return True
    if any(low.startswith(p) for p in HARD_DENY_PREFIXES):
        return True
    suffix = Path(low).suffix
    if suffix in HARD_DENY_SUFFIXES:
        return True
    if not include_hidden and name.startswith("."):
        return True
    return False


def _stable_root_id(resolved: Path) -> str:
    return hashlib.sha1(resolved.as_posix().casefold().encode("utf-8")).hexdigest()[:8]


def resolve_search_roots(cfg: dict) -> list[dict]:
    """Return normalized list of {id, name, path} dicts from cfg['search_roots']."""
    raw = cfg.get("search_roots")
    entries: list[tuple[str, Path]] = []
    if isinstance(raw, list) and raw:
        for idx, item in enumerate(raw):
            if isinstance(item, str) and item.strip():
                p = Path(item.strip())
                entries.append((p.name or f"root-{idx}", p))
            elif isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip():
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
        # Reject UNC network shares to avoid hangs / SSRF
        if str(path).startswith(("\\\\", "//")):
            continue
        try:
            resolved = path.resolve()
        except OSError:
            continue
        key = resolved.as_posix().casefold()
        if any(part.casefold() in HARD_DENY_DIRS for part in resolved.parts):
            continue
        if any(fragment in key for fragment in HARD_DENY_PATH_PARTS):
            continue
        if key in seen_paths or not resolved.is_dir():
            continue
        seen_paths.add(key)
        roots.append({"id": _stable_root_id(resolved), "name": name, "path": resolved})
    return roots


def resolve_search_file(cfg: dict, root_id: str, rel_path: str) -> Path | None:
    """Safely resolve (root_id, rel_path) strictly within a configured search root."""
    roots = resolve_search_roots(cfg)
    root = next((r for r in roots if r["id"] == str(root_id)), None)
    if root is None:
        return None
    root_dir: Path = root["path"]
    include_hidden = bool(cfg.get("search_include_hidden", False))

    cleaned = str(rel_path or "").replace("\\", "/").lstrip("/")
    if not cleaned or any(ord(ch) < 32 for ch in cleaned):
        return None
    parts = cleaned.split("/")
    if any(not p or p in (".", "..") or p.endswith((" ", ".")) or ":" in p for p in parts):
        return None

    # Enforce deny-list on every directory segment and the final filename
    cur = root_dir
    for seg in parts[:-1]:
        cur = cur / seg
        if _is_reparse_or_symlink(cur):
            return None
        if _is_denied_dir(seg, cur.as_posix().casefold(), include_hidden):
            return None

    filename = parts[-1]
    if _is_denied_file(filename, include_hidden):
        return None
    cur = cur / filename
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
    if resolved != cur or _is_internal_app_path(resolved):
        return None
    return resolved


def task_path_allowed(cfg: dict, task: dict) -> bool:
    """Recheck search grants on every use, including tasks from earlier runs."""
    path = Path(task["file_path"])
    if any(_is_reparse_or_symlink(p) for p in (path, *path.parents)):
        return False
    if task.get("source") != "search":
        return True
    for root in resolve_search_roots(cfg):
        if path.is_relative_to(root["path"]):
            rel = path.relative_to(root["path"]).as_posix()
            if resolve_search_file(cfg, root["id"], rel) == path:
                return True
    return False


def parse_query(query: str) -> dict:
    """Parse copyparty-style query: quoted phrases, size>10mb, after:YYYY-MM-DD, days:N, path:sub, ext:pdf."""
    text = str(query or "").strip()[:MAX_QUERY_LEN]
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

    for tok in tokens[:20]:
        low = tok.casefold()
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
    """Lock-free scanning file index with TTL, per-root quotas, deadlines, and deny-list."""

    def __init__(self, ttl_sec: float = DEFAULT_CACHE_TTL_SEC):
        self.ttl_sec = ttl_sec
        self._lock = threading.RLock()
        self._building = False
        self._built_mono: float = 0.0
        self._built_at: float = 0.0
        self._entries: list[dict] = []
        self._roots_key: tuple[str, ...] = ()
        self._truncated: bool = False

    def _scan(self, roots: list[dict], include_hidden: bool) -> tuple[list[dict], bool]:
        entries: list[dict] = []
        truncated = False
        if not roots:
            return entries, False
        deadline = time.monotonic() + MAX_SCAN_SEC
        per_root_cap = max(5_000, MAX_INDEX_FILES // len(roots))

        for root in roots:
            root_id = root["id"]
            root_name = root["name"]
            root_path: Path = root["path"]
            root_count = 0
            stack: list[tuple[Path, int]] = [(root_path, 0)]
            while stack:
                if time.monotonic() > deadline:
                    truncated = True
                    return entries, truncated
                current, depth = stack.pop()
                if depth > MAX_SCAN_DEPTH:
                    continue
                try:
                    with os.scandir(current) as it:
                        for entry in it:
                            try:
                                p = Path(entry.path)
                                if entry.is_symlink() or _is_reparse_or_symlink(p):
                                    continue
                                if entry.is_dir(follow_symlinks=False):
                                    if _is_denied_dir(entry.name, p.as_posix().casefold(), include_hidden):
                                        continue
                                    if _is_internal_app_path(p.resolve()):
                                        continue
                                    stack.append((p, depth + 1))
                                elif entry.is_file(follow_symlinks=False):
                                    if _is_denied_file(entry.name, include_hidden):
                                        continue
                                    if _is_internal_app_path(p.resolve()):
                                        continue
                                    st = entry.stat(follow_symlinks=False)
                                    rel = p.relative_to(root_path).as_posix()
                                    suffix = Path(entry.name).suffix.casefold()
                                    entries.append(
                                        {
                                            "root_id": root_id,
                                            "root_name": root_name,
                                            "rel_path": rel,
                                            "name": entry.name,
                                            "name_lc": entry.name.casefold(),
                                            "rel_lc": rel.casefold(),
                                            "ext": suffix.lstrip("."),
                                            "size": st.st_size,
                                            "mtime": st.st_mtime,
                                        }
                                    )
                                    root_count += 1
                                    if root_count >= per_root_cap or len(entries) >= MAX_INDEX_FILES:
                                        truncated = True
                                        break
                            except OSError:
                                continue
                except OSError:
                    continue
                if root_count >= per_root_cap or len(entries) >= MAX_INDEX_FILES:
                    break
        return entries, truncated

    def ensure_index(self, cfg: dict, force: bool = False) -> dict:
        roots = resolve_search_roots(cfg)
        roots_key = tuple(f"{r['id']}:{r['path']}" for r in roots)
        include_hidden = bool(cfg.get("search_include_hidden", False))
        now_mono = time.monotonic()

        with self._lock:
            has_snapshot = self._built_mono > 0 and self._roots_key == roots_key
            if force and has_snapshot and (now_mono - self._built_mono) < REINDEX_COOLDOWN_SEC:
                return self._meta_locked(roots)
            stale = (
                force
                or not has_snapshot
                or (now_mono - self._built_mono) > self.ttl_sec
            )
            if not stale:
                return self._meta_locked(roots)
            if self._building and has_snapshot:
                # Stale-while-revalidate: serve existing snapshot without blocking
                return self._meta_locked(roots)
            self._building = True

        try:
            entries, truncated = self._scan(roots, include_hidden)
        finally:
            with self._lock:
                self._building = False
        with self._lock:
            self._entries = entries
            self._roots_key = roots_key
            self._built_mono = time.monotonic()
            self._built_at = time.time()
            self._truncated = truncated
            return self._meta_locked(roots)

    def _meta_locked(self, roots: list[dict]) -> dict:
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
            part = part.strip().casefold().lstrip(".")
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
