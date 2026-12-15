"""v1.30.0: YANG file storage (repositories) for the YANG Explorer.

v1 scope: upload-only. A "repository" is a folder of .yang files. Later versions
add Git and NETCONF <get-schema> import, plus named module "sets".

Layout (under ~/.hitech_automation_ai/, survives zip upgrades):
  yang/repos/<repo>/<module>.yang        -> uploaded YANG source files
  yang/repos/<repo>/_meta.json           -> {"name", "created", "modules": [...]}

Mirrors the existing *_store.py conventions (STATE_DIR, atomic writes, safe names).
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from tools.state_dir import STATE_DIR

YANG_DIR = STATE_DIR / "yang"
REPOS_DIR = YANG_DIR / "repos"

# 1.79.0: storage limits for the YANG workspace. On the public site (PUBLIC_MODE=1) every user's repos are kept in
# the Cloud Storage bucket, so they are capped: 200 MB in all, 20 MB per file, 50 repositories. Installs on your own
# machine have no limits (0 = unlimited). Each can be changed with YANG_QUOTA_MB / YANG_MAX_FILE_MB / YANG_MAX_REPOS.
_MB = 1024 * 1024
_PUBLIC = os.environ.get("PUBLIC_MODE", "") == "1"
QUOTA = int(float(os.environ.get("YANG_QUOTA_MB", "200" if _PUBLIC else "0")) * _MB)
MAX_FILE = int(float(os.environ.get("YANG_MAX_FILE_MB", "20" if _PUBLIC else "0")) * _MB)
MAX_REPOS = int(os.environ.get("YANG_MAX_REPOS", "50" if _PUBLIC else "0"))
_used: int | None = None          # bytes under YANG_DIR, counted once per worker, then kept up to date


class QuotaError(ValueError):
    """The YANG storage limit would be passed."""


def _mb(n: int) -> str:
    return f"{n / _MB:.1f} MB"


def usage() -> int:
    global _used
    if _used is None:
        total = 0
        for root, _dirs, files in os.walk(YANG_DIR):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
        _used = total
    return _used


def _forget_usage() -> None:
    global _used
    _used = None


def quota_info() -> dict:
    n = len([p for p in REPOS_DIR.iterdir() if p.is_dir()]) if REPOS_DIR.exists() else 0
    return {"used": usage(), "quota": QUOTA, "max_file": MAX_FILE, "repos": n, "max_repos": MAX_REPOS}


def _safe(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._@ -]", "_", (name or "").strip())  # v1.32.0: allow @ for name@revision.yang
    s = s.lstrip(".")   # no ".", ".." or hidden names: they would climb out of the folder
    return (s or "untitled")[:120]


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def list_repos() -> list[dict]:
    if not REPOS_DIR.exists():
        return []
    out = []
    for d in sorted(REPOS_DIR.iterdir()):
        if d.is_dir():
            meta = _read_meta(d.name)
            out.append({"name": d.name, "modules": meta.get("modules", [])})
    return out


def _repo_path(repo: str) -> Path:
    return REPOS_DIR / _safe(repo)


def _read_meta(repo: str) -> dict:
    p = _repo_path(repo) / "_meta.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"name": repo, "modules": []}


def _write_meta(repo: str, meta: dict) -> None:
    _atomic_write(_repo_path(repo) / "_meta.json", json.dumps(meta, indent=2))


def create_repo(repo: str) -> dict:
    name = _safe(repo)
    p = _repo_path(name)
    if MAX_REPOS and not p.exists() and quota_info()["repos"] >= MAX_REPOS:
        raise QuotaError(f"You have {MAX_REPOS} repositories, the most allowed here. Delete one to make a new one.")
    p.mkdir(parents=True, exist_ok=True)
    meta = _read_meta(name)
    meta.setdefault("name", name)
    meta.setdefault("created", time.strftime("%Y-%m-%d %H:%M:%S"))
    meta.setdefault("modules", [])
    _write_meta(name, meta)
    return {"name": name, "modules": meta["modules"]}


# 1.80.1: imports running now, per repo: {"phase", "done", "total", "cancel"}. A delete
# stops the import first, otherwise the import writes the repo back while it is deleted.
JOBS: dict[str, dict] = {}


def job_start(repo: str) -> dict:
    j = {"phase": "starting", "done": 0, "total": 0, "cancel": False}
    JOBS[_safe(repo)] = j
    return j


def job_end(repo: str, j: dict) -> None:
    if JOBS.get(_safe(repo)) is j:
        JOBS.pop(_safe(repo), None)


def job_status(repo: str) -> dict | None:
    j = JOBS.get(_safe(repo))
    return {k: j[k] for k in ("phase", "done", "total")} if j else None


def delete_repo(repo: str) -> None:
    import shutil
    j = JOBS.get(_safe(repo))
    if j:                                    # stop a running import, wait until it has stopped
        j["cancel"] = True
        for _ in range(300):
            if JOBS.get(_safe(repo)) is not j:
                break
            time.sleep(0.1)
    p = _repo_path(repo)
    errors = []
    for _ in range(3):                       # a network file system can need a second go
        if not p.exists():
            break
        shutil.rmtree(p, onerror=lambda f, path, e: errors.append(f"{Path(path).name}: {e[1]}"))
    _forget_usage()
    if p.exists():
        raise OSError(f"could not delete every file of {p.name}"
                      + (f" ({errors[-1]})" if errors else "") + ". Try again in a minute.")


def add_module(repo: str, filename: str, content: str) -> dict:
    """Save an uploaded .yang file into the repo. Returns the module name."""
    name = _safe(repo)
    _repo_path(name).mkdir(parents=True, exist_ok=True)
    fn = _safe(filename)
    if not fn.endswith(".yang"):
        fn += ".yang"
    size = len((content or "").encode("utf-8"))
    if MAX_FILE and size > MAX_FILE:
        raise QuotaError(f"{fn} is {_mb(size)}; one file may be at most {_mb(MAX_FILE)} here.")
    target = _repo_path(name) / fn
    old = target.stat().st_size if target.exists() else 0
    if QUOTA and usage() - old + size > QUOTA:
        raise QuotaError(f"Storage full: {_mb(usage())} of {_mb(QUOTA)} used. Delete a repository or modules "
                         f"you no longer need, then try again.")
    _atomic_write(target, content)
    if _used is not None:
        globals()["_used"] = _used - old + size
    # module name = filename without .yang (before any @revision)
    modname = fn[:-5].split("@")[0]
    # v1.32.0: first revision statement in the source (for "module @ revision" display)
    rev_m = re.search(r'revision\s+"?([0-9]{4}-[0-9]{2}-[0-9]{2})"?', content or "")
    revision = fn[:-5].split("@")[1] if "@" in fn[:-5] else (rev_m.group(1) if rev_m else "")
    meta = _read_meta(name)
    mods = {m["file"]: m for m in meta.get("modules", [])}
    mods[fn] = {"file": fn, "module": modname, "revision": revision}
    meta["modules"] = sorted(mods.values(), key=lambda m: m["file"])
    _write_meta(name, meta)
    return {"file": fn, "module": modname}


def add_modules_bulk(repo: str, files, job: dict | None = None) -> dict:
    """1.80.1: add many (filename, content) at once; 1.81.0: written 16 at a time.
    First pass (quick, in memory): skip files already there, refuse files that are too big, stop
    where the store would be full. Second pass: write the files in parallel (the public site's
    network storage is slow per file, not per byte); the module list is saved at the end.
    Stops on a cancel (Delete repo)."""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    name = _safe(repo)
    _repo_path(name).mkdir(parents=True, exist_ok=True)
    meta = _read_meta(name)
    mods = {m["file"]: m for m in meta.get("modules", [])}
    saved, skipped, failed, todo = [], [], [], []
    queued: set = set()
    used = usage()
    for filename, content in files:
        fn = _safe(filename)
        if not fn.endswith(".yang"):
            fn += ".yang"
        if fn in mods or fn in queued:
            skipped.append(fn)
            continue
        size = len((content or "").encode("utf-8"))
        if MAX_FILE and size > MAX_FILE:
            failed.append({"identifier": fn, "error": f"{_mb(size)}; one file may be at most {_mb(MAX_FILE)} here"})
            continue
        if QUOTA and used + size > QUOTA:
            failed.append({"identifier": fn, "error": f"storage full ({_mb(used)} of {_mb(QUOTA)}); "
                                                      "import stopped. Delete what you no longer need."})
            break
        used += size
        todo.append((fn, content, size))
        queued.add(fn)
    if job:
        job["total"], job["done"] = len(todo), 0

    def write(item):
        fn, content, _size = item
        if job and job.get("cancel"):
            return fn, "cancelled"
        try:
            (_repo_path(name) / fn).write_text(content, encoding="utf-8")
            return fn, None
        except Exception as e:
            return fn, f"{type(e).__name__}: {e}"

    by_fn = {t[0]: t for t in todo}
    written = 0
    with ThreadPoolExecutor(max_workers=16) as ex:
        for fut in as_completed([ex.submit(write, t) for t in todo]):
            fn, err = fut.result()
            if job:
                job["done"] += 1
            if err == "cancelled":
                continue
            if err:
                failed.append({"identifier": fn, "error": err})
                continue
            content = by_fn[fn][1]
            written += by_fn[fn][2]
            rev_m = re.search(r'revision\s+"?([0-9]{4}-[0-9]{2}-[0-9]{2})"?', content or "")
            revision = fn[:-5].split("@")[1] if "@" in fn[:-5] else (rev_m.group(1) if rev_m else "")
            mods[fn] = {"file": fn, "module": fn[:-5].split("@")[0], "revision": revision}
            saved.append(fn)
    if job and job.get("cancel"):
        failed.append({"identifier": "(stopped)", "error": "import stopped: the repository was deleted"})
        return {"saved": saved, "skipped": skipped, "failed": failed}
    meta["modules"] = sorted(mods.values(), key=lambda m: m["file"])
    _write_meta(name, meta)
    if _used is not None:
        globals()["_used"] = _used + written
    saved.sort()
    return {"saved": saved, "skipped": skipped, "failed": failed}


def repo_dir(repo: str) -> Path:
    return _repo_path(repo)


def module_path(repo: str, filename: str) -> Path:
    return _repo_path(repo) / _safe(filename)


def read_module(repo: str, filename: str) -> str:
    return module_path(repo, filename).read_text(encoding="utf-8")


def delete_module(repo: str, filename: str) -> bool:
    """v1.32.0: remove a .yang file from the repo (file + meta entry)."""
    p = module_path(repo, filename)
    removed = False
    if p.exists() and p.suffix == ".yang":
        p.unlink()
        removed = True
    meta = _read_meta(_safe(repo))
    mods = [m for m in meta.get("modules", []) if m["file"] != _safe(filename)]
    if len(mods) != len(meta.get("modules", [])):
        removed = True
    meta["modules"] = mods
    _write_meta(_safe(repo), meta)
    _forget_usage()
    return removed


# ------------------------------------------------------------------ #
# v1.33.0: YANG module sets — a named subset of a repository that is  #
# parsed as ONE pyang context (imports + augments resolve across the  #
# whole set, like Cisco YANG Suite's "YANG module sets").             #
# ------------------------------------------------------------------ #

def _sets_path() -> Path:
    return REPOS_DIR.parent / "sets.json"


def _read_sets() -> dict:
    p = _sets_path()
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text())
    except Exception:
        return {}


def _write_sets(data: dict):
    REPOS_DIR.parent.mkdir(parents=True, exist_ok=True)
    tmp = _sets_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(_sets_path())


def list_sets() -> list[dict]:
    return [{"name": k, **v} for k, v in sorted(_read_sets().items())]


def save_set(name: str, repo: str, modules: list[str]):
    """Create/replace a set. modules = repo .yang filenames."""
    name = _safe(name)
    if not name:
        raise ValueError("set name required")
    data = _read_sets()
    data[name] = {"repo": _safe(repo), "modules": sorted(set(modules))}
    _write_sets(data)
    return {"name": name, **data[name]}


def delete_set(name: str) -> bool:
    data = _read_sets()
    if _safe(name) in data:
        del data[_safe(name)]
        _write_sets(data)
        return True
    return False


def get_set(name: str) -> dict | None:
    v = _read_sets().get(_safe(name))
    return {"name": _safe(name), **v} if v else None


# ------------------------------------------------------------------ #
# v1.34.0: saved API operations generated from Explore-YANG           #
# kind=restconf: {method, uri, payload, note}                         #
# kind=netconf:  {operation, payload(XML), note}                      #
# ------------------------------------------------------------------ #

def _apis_path() -> Path:
    return REPOS_DIR.parent / "apis.json"


def _read_apis() -> list:
    p = _apis_path()
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text())
    except Exception:
        return []


def _write_apis(items: list):
    REPOS_DIR.parent.mkdir(parents=True, exist_ok=True)
    tmp = _apis_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(items, indent=1))
    tmp.replace(_apis_path())


def list_apis() -> list:
    return _read_apis()


def add_apis(items: list[dict]) -> list:
    """Append items; each gets an id + created ts. Returns stored items."""
    data = _read_apis()
    nid = (max([i.get("id", 0) for i in data]) + 1) if data else 1
    out = []
    for it in items:
        rec = {"id": nid, "created": int(time.time()), **it}
        data.append(rec)
        out.append(rec)
        nid += 1
    _write_apis(data)
    return out


def update_api(api_id: int, fields: dict) -> bool:
    data = _read_apis()
    for it in data:
        if it.get("id") == api_id:
            it.update({k: v for k, v in fields.items()
                       if k in ("method", "uri", "payload", "note", "operation", "target")})
            _write_apis(data)
            return True
    return False


def delete_apis(ids: list[int]) -> int:
    data = _read_apis()
    keep = [i for i in data if i.get("id") not in set(ids)]
    _write_apis(keep)
    return len(data) - len(keep)
