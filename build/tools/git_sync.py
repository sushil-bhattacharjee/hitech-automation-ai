"""1.68.0: RESTCONF collections <-> a GitHub repo, in the standard Postman v2.1 format (Postman and Bruno import it).

Repo layout (the same for the hiTech007 standard repo and every user's own repo):
    collections/<top folder>.postman_collection.json     one file per top-level folder of the RESTCONF tree
    environments/<name>.postman_environment.json         passwords / tokens blanked
    README.md

Pull  (standard repo: no token; own repo: the user's token) merges into the user's tree by folder path + request
      name: new requests are added, requests the user has not changed since the last pull are updated (or removed
      when gone upstream), changed ones are kept. Environments are added only when no environment of that name
      exists, so a user's own addresses and passwords are never overwritten.
Push  (own repo only, the user's token) writes one commit with the files above; collection files are built in the
      browser by the same code as ⤓ Export (secrets become {{password}} / {{token}}).

The token lives only in this user's state dir (git_remote.json, mode 600), is never returned to the page and is
never logged. Only github.com is supported.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import tarfile
import uuid
from pathlib import Path

import httpx

from tools.state_dir import STATE_DIR
from tools import restconf_tree as _tree
from tools import restconf_store as _store

STANDARD_REPO = "sushil-bhattacharjee/software-automation-collections"
STANDARD_BRANCH = "main"
SETTINGS = STATE_DIR / "git_remote.json"
MAX_TARBALL = 20 * 1024 * 1024
API = "https://api.github.com"
_SECRET = re.compile(r"pass(word|wd)?$|secret|token|api[-_]?key|cookie|private", re.I)
UA = {"User-Agent": "software-automation-ai", "Accept": "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28"}


class GitSyncError(Exception):
    pass


# ----------------------------------------------------------------- settings

def parse_repo(url: str) -> str:
    """'https://github.com/o/r(.git)', 'github.com/o/r' or 'o/r' -> 'o/r'."""
    s = (url or "").strip()
    m = re.fullmatch(r"(?:https?://)?(?:www\.)?github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?", s) \
        or re.fullmatch(r"([\w.-]+)/([\w.-]+?)(?:\.git)?", s)
    if not m:
        raise GitSyncError("use a GitHub repo: https://github.com/<owner>/<repo>")
    return f"{m.group(1)}/{m.group(2)}"


def load_settings() -> dict:
    try:
        return json.loads(SETTINGS.read_text(encoding="utf-8"))
    except Exception:
        return {}


def public_settings() -> dict:
    s = load_settings()
    return {"repo": s.get("repo", ""), "branch": s.get("branch", "main"), "has_token": bool(s.get("token")),
            "standard": {"repo": STANDARD_REPO, "branch": STANDARD_BRANCH}}


def save_settings(url: str, branch: str, token: str | None) -> dict:
    old = load_settings()
    repo = parse_repo(url)
    branch = (branch or "main").strip()
    if not re.fullmatch(r"[\w./-]{1,100}", branch):
        raise GitSyncError("invalid branch name")
    new = {"repo": repo, "branch": branch,
           "token": (token or "").strip() or (old.get("token") if old.get("repo") == repo else "")}
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(new, f)
    os.replace(tmp, SETTINGS)
    return public_settings()


def delete_settings() -> None:
    try:
        SETTINGS.unlink()
    except FileNotFoundError:
        pass


# ----------------------------------------------------------------- GitHub I/O

def _client(token: str | None = None) -> httpx.AsyncClient:
    h = dict(UA)
    if token:
        h["Authorization"] = f"Bearer {token}"
    return httpx.AsyncClient(headers=h, timeout=30.0, follow_redirects=True)


def _err(r: httpx.Response, what: str) -> GitSyncError:
    try:
        msg = r.json().get("message", "")
    except Exception:
        msg = ""
    hint = {401: " — the token is wrong or expired", 403: " — the token cannot do this (needs Contents: read and write)",
            404: " — repo or branch not found, or the token has no access to it"}.get(r.status_code, "")
    return GitSyncError(f"{what}: HTTP {r.status_code} {msg}{hint}".strip())


async def fetch_files(repo: str, branch: str, token: str | None) -> dict:
    """Download the branch as a tarball -> {path: text} for collections/ and environments/ JSON files."""
    url = f"{API}/repos/{repo}/tarball/{branch}" if token else \
        f"https://codeload.github.com/{repo}/tar.gz/refs/heads/{branch}"
    async with _client(token) as c:
        r = await c.get(url)
    if r.status_code == 404:
        raise GitSyncError(f"{repo} ({branch}) not found" + ("" if token else " — is the repo public?")
                           + " An empty repo has nothing to pull yet.")
    if r.status_code != 200:
        raise _err(r, "download")
    if len(r.content) > MAX_TARBALL:
        raise GitSyncError("repo is larger than 20 MB")
    out = {}
    with tarfile.open(fileobj=io.BytesIO(r.content), mode="r:gz") as tf:
        for m in tf.getmembers():
            if not m.isfile() or m.size > 5 * 1024 * 1024:
                continue
            path = m.name.split("/", 1)[-1]          # drop the "<owner>-<repo>-<sha>/" top folder
            if re.fullmatch(r"collections/[^/]+\.json|environments/[^/]+\.json", path):
                out[path] = tf.extractfile(m).read().decode("utf-8", "replace")
    return out


# ----------------------------------------------------------------- pull / merge

def _h(req: dict) -> str:
    return hashlib.sha1(json.dumps(req, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _new_id() -> str:
    return "n" + uuid.uuid4().hex[:12]


def merge_collection(tree: dict, collection: dict, src: str, fallback_name: str, stats: dict) -> None:
    info = collection.get("info") or {}
    top_name = (info.get("name") or fallback_name or "Imported").strip()
    root = tree["root"]
    top = next((c for c in root.get("children", []) if c.get("type") == "folder" and c.get("name") == top_name), None)
    if top is None:
        top = {"id": _new_id(), "type": "folder", "name": top_name, "children": []}
        root.setdefault("children", []).append(top)
    _merge_items(top, collection.get("item") or [], src, stats)


def _merge_items(folder: dict, items: list, src: str, stats: dict) -> None:
    children = folder.setdefault("children", [])
    seen = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        name = (it.get("name") or "").strip() or ("Folder" if isinstance(it.get("item"), list) else "Request")
        if isinstance(it.get("item"), list):
            sub = next((c for c in children if c.get("type") == "folder" and c.get("name") == name
                        and id(c) not in seen), None)
            if sub is None:
                sub = {"id": _new_id(), "type": "folder", "name": name, "children": []}
                children.append(sub)
            seen.add(id(sub))
            _merge_items(sub, it["item"], src, stats)
            continue
        req = _store._item_to_request(it)
        req["name"] = name
        req.setdefault("kind", "https")
        h = _h(req)
        cur = next((c for c in children if c.get("type") == "request" and c.get("name") == name
                    and id(c) not in seen), None)
        if cur is None:
            cur = {"id": _new_id(), "type": "request", "name": name, "request": req, "git": {"src": src, "h": h}}
            children.append(cur)
            stats["added"] += 1
        else:
            g = cur.get("git") or {}
            mine = _h(cur.get("request") or {})
            if g.get("h") and g.get("h") == mine:                 # untouched since the last pull
                if h != mine:
                    cur["request"] = req
                    stats["updated"] += 1
                else:
                    stats["same"] += 1
                cur["git"] = {"src": src, "h": h}
            elif mine == h:                                       # identical already: adopt it
                cur["git"] = {"src": src, "h": h}
                stats["same"] += 1
            else:                                                 # the user changed it: keep theirs
                stats["kept"] += 1
        seen.add(id(cur))
    # gone upstream: remove the untouched ones that came from this repo
    keep = []
    for c in children:
        g = c.get("git") or {}
        if (c.get("type") == "request" and id(c) not in seen and g.get("src") == src
                and g.get("h") == _h(c.get("request") or {})):
            stats["removed"] += 1
            continue
        keep.append(c)
    folder["children"] = keep


async def pull(source: str) -> dict:
    if source == "standard":
        repo, branch, token = STANDARD_REPO, STANDARD_BRANCH, None
    else:
        s = load_settings()
        if not s.get("repo"):
            raise GitSyncError("set your repo first")
        repo, branch, token = s["repo"], s.get("branch") or "main", s.get("token") or None
    files = await fetch_files(repo, branch, token)
    cols = {p: t for p, t in files.items() if p.startswith("collections/")}
    if not cols:
        raise GitSyncError(f"{repo} has no collections/*.json yet")
    tree = _tree.load_tree("restconf")
    stats = {"added": 0, "updated": 0, "removed": 0, "kept": 0, "same": 0, "envs_added": 0, "envs_kept": 0}
    for path, text in sorted(cols.items()):
        try:
            col = json.loads(text)
        except ValueError:
            continue
        stem = Path(path).name.split(".")[0]
        merge_collection(tree, col, repo, stem, stats)
    _tree.save_tree(tree, "restconf")
    have = {n.lower() for n in _store.list_environments()}
    for path, text in sorted(files.items()):
        if not path.startswith("environments/"):
            continue
        try:
            env = json.loads(text)
        except ValueError:
            continue
        name = env.get("name") or Path(path).name.split(".")[0]
        if name.lower() in have:
            stats["envs_kept"] += 1
            continue
        _store.import_environment(env, name)
        have.add(name.lower())
        stats["envs_added"] += 1
    return {"repo": repo, "branch": branch, **stats, "tree": tree}


# ----------------------------------------------------------------- push

def _safe_name(name: str) -> str:
    return re.sub(r"[^\w.-]+", "_", name or "").strip("_") or "collection"


def environment_files() -> dict:
    out = {}
    for name in _store.list_environments():
        g = _store.get_environment(name)
        values = []
        for k, v in (g.get("vars") or {}).items():
            v = "" if v is None else str(v)
            if _SECRET.search(k) and "{{" not in v:
                v = ""
            values.append({"key": k, "value": v, "enabled": True, "type": "default"})
        out[f"environments/{_safe_name(name)}.postman_environment.json"] = json.dumps(
            {"name": g.get("name") or name, "values": values, "_postman_variable_scope": "environment"}, indent=2) + "\n"
    return out


README = """# RESTCONF collections

Saved from Software-Automation-AI (https://software-automation.hitech007.ai).

- `collections/*.postman_collection.json` — Postman Collection v2.1, one file per folder.
- `environments/*.postman_environment.json` — Postman environments; passwords and tokens are blank.

**Postman:** Import → pick the files. **Bruno:** Import collection → Postman collection (one file at a time),
then add an environment with `host`, `username`, `password`. **Software-Automation-AI:** ⎇ Git → Pull.
"""


async def push(collections: dict, message: str) -> dict:
    s = load_settings()
    repo, branch, token = s.get("repo"), s.get("branch") or "main", s.get("token")
    if not (repo and token):
        raise GitSyncError("set your repo and token first")
    files = {}
    for fname, col in (collections or {}).items():
        fn = Path(str(fname)).name
        if not fn.endswith(".postman_collection.json"):
            fn = _safe_name(fn) + ".postman_collection.json"
        files["collections/" + fn] = json.dumps(col, indent=2) + "\n"
    if not files:
        raise GitSyncError("nothing to push: the RESTCONF tree is empty")
    files.update(environment_files())
    msg = (message or "").strip()[:200] or "Update collections from Software-Automation-AI"
    async with _client(token) as c:
        r = await c.get(f"{API}/repos/{repo}")
        if r.status_code != 200:
            raise _err(r, "repo")
        perms = r.json().get("permissions") or {}
        if perms and not perms.get("push"):
            raise GitSyncError(f"the token cannot write to {repo} (needs Contents: read and write)")
        r = await c.get(f"{API}/repos/{repo}/git/ref/heads/{branch}")
        if r.status_code in (404, 409):                       # empty repo or new branch: first commit via contents API
            if r.status_code == 404 and (await c.get(f"{API}/repos/{repo}/commits?per_page=1")).status_code == 200:
                raise GitSyncError(f"branch {branch} does not exist in {repo}; create it on GitHub first")
            r0 = await c.put(f"{API}/repos/{repo}/contents/README.md", json={
                "message": "Start RESTCONF collections", "branch": branch,
                "content": base64.b64encode(README.encode()).decode()})
            if r0.status_code not in (200, 201):
                raise _err(r0, "first commit")
            r = await c.get(f"{API}/repos/{repo}/git/ref/heads/{branch}")
        if r.status_code != 200:
            raise _err(r, "branch")
        head = r.json()["object"]["sha"]
        r = await c.get(f"{API}/repos/{repo}/git/commits/{head}")
        if r.status_code != 200:
            raise _err(r, "commit")
        base_tree = r.json()["tree"]["sha"]
        r = await c.get(f"{API}/repos/{repo}/git/trees/{base_tree}?recursive=1")
        existing = {e["path"]: e.get("sha") for e in (r.json().get("tree") or [])} if r.status_code == 200 else {}
        entries = [{"path": p, "mode": "100644", "type": "blob", "content": t} for p, t in sorted(files.items())]
        if "README.md" not in existing:
            entries.append({"path": "README.md", "mode": "100644", "type": "blob", "content": README})
        deleted = [p for p in existing if re.fullmatch(r"(collections|environments)/[^/]+\.json", p) and p not in files]
        entries += [{"path": p, "mode": "100644", "type": "blob", "sha": None} for p in deleted]
        r = await c.post(f"{API}/repos/{repo}/git/trees", json={"base_tree": base_tree, "tree": entries})
        if r.status_code != 201:
            raise _err(r, "tree")
        new_tree = r.json()["sha"]
        if new_tree == base_tree:
            return {"repo": repo, "branch": branch, "changed": False, "files": len(files)}
        r = await c.post(f"{API}/repos/{repo}/git/commits",
                         json={"message": msg, "tree": new_tree, "parents": [head]})
        if r.status_code != 201:
            raise _err(r, "commit")
        sha = r.json()["sha"]
        r = await c.patch(f"{API}/repos/{repo}/git/refs/heads/{branch}", json={"sha": sha})
        if r.status_code != 200:
            raise _err(r, "update branch")
    return {"repo": repo, "branch": branch, "changed": True, "commit": sha[:7], "files": len(files),
            "deleted": len(deleted), "url": f"https://github.com/{repo}/commit/{sha}"}
