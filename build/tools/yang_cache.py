"""1.91.4: keep the tree of a parsed YANG module on disk.

Parsing a big set takes 20 seconds or more, and the parsed set lives only in memory. The finished answer of
/api/yang/set-tree is saved here (gzip), so after a restart of the app the same module opens in a second or two.
A saved tree is used only while the repository, the set and the parser are the same as when it was made.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
from pathlib import Path

from tools.state_dir import STATE_DIR

KEEP = 12                                      # trees; the one not used for the longest time goes first
# public site: the worker's own disk, not the user's saved files (and not their quota)
CACHE_DIR = (Path.home() / ".cache" / "hitech-yang") if os.environ.get("PUBLIC_MODE") == "1" else STATE_DIR / "yang-cache"
_PARSER = hashlib.sha256(Path(__file__).with_name("yang_parser.py").read_bytes()).hexdigest()


def path_for(repo_dir, modules: list[str], file: str, depth: int) -> Path:
    try:
        meta = str((Path(repo_dir) / "_meta.json").stat().st_mtime_ns)     # rewritten with every change of the repository
    except OSError:
        meta = "nometa"
    key = json.dumps([str(repo_dir), meta, sorted(modules), file, depth, _PARSER])
    return CACHE_DIR / (hashlib.sha256(key.encode()).hexdigest()[:32] + ".json.gz")


def load(p: Path) -> bytes | None:
    """The saved answer, still gzipped. None when there is none, or when it is damaged."""
    try:
        data = p.read_bytes()
        gzip.decompress(data)                  # a file cut off by a power failure must not be used
        os.utime(p)
        return data
    except (OSError, EOFError, ValueError):
        return None


def save(p: Path, answer: dict) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_bytes(gzip.compress(json.dumps(answer, separators=(",", ":")).encode(), 5))
        tmp.replace(p)
        files = sorted(CACHE_DIR.glob("*.json.gz"), key=lambda f: f.stat().st_mtime, reverse=True)
        for old in files[KEEP:]:
            old.unlink(missing_ok=True)
    except OSError:
        pass                                   # no room: it is parsed again next time
