"""1.94.0: the hiTech007 content repos (gitlab.com/software-ai/<kind>), which every Software-AI gets by itself.

One repo per kind of work:
    restconf, cml-api, netbox-api     saved requests of the RESTCONF page     (collections/*.postman_collection.json)
    netconf, netmiko, xpath, python   saved requests of those pages           (<top folder>.json); netmiko = the CLI page
    yang                              all of the YANG page                    (content_yang.py)
    ansible, terraform                one top folder per project
A repo that does not exist yet, or is empty, is simply not there: no error.

Each user chooses per kind:
    default   the hiTech007 repo only (nothing to set up)
    both      the hiTech007 repo + a repo of their own (a fork of ours, or any GitLab / GitHub repo)
    own       their own repo only

Automatic: check() is called when the page opens and every few minutes. One small question to GitLab gives the newest
commit of all our repos; only a repo that moved is downloaded, and merged item by item (a request, or a file):
    new in the repo                      added
    changed in the repo, not by the user updated
    changed on both sides                the user's version stays; the page shows "new version available"
    deleted by the user                  not brought back (unless asked)
    gone in the repo, not changed        removed
What was seen last is kept per repo as {path: [hash in the repo, hash here]}.

Push goes to the user's own repo only, with the user's own token: one commit with the ticked folders. Passwords and
tokens in saved requests become {{password}} / {{token}}. Settings and tokens: content_repos.json, mode 600, never
returned to the page, never logged.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import httpx

from tools.state_dir import STATE_DIR
from tools import project_repo as _pr
from tools import restconf_store as _store
from tools import restconf_tree as _tree
from tools.project_repo import RepoError, blob, secrets_in

GROUP = "software-ai"
FILE = STATE_DIR / "content_repos.json"
OLD = STATE_DIR / "git_remote.json"                          # 1.68.0: the user's GitHub repo for RESTCONF collections
TREES = {"restconf": "restconf", "cml-api": "restconf", "netbox-api": "restconf",
         "netconf": "netconf", "cli": "cli", "xpath": "xpath", "python": "python"}
PROJECTS = ("ansible", "terraform")
KINDS = (*TREES, *PROJECTS, "yang")
REPO = {"cli": "netmiko"}                                    # where the repo has another name than the page
MODES = ("default", "both", "own")
EVERY, EVERY_NO_TOKEN = 240, 1800                            # seconds between two automatic checks of one repo
SEP = "\t"                                                   # between folder names in the path of a saved request
_LOCK = threading.RLock()
_HUB: dict = {"at": 0.0, "heads": {}, "ok": False}
_OWN_AT: dict = {}
_FAILED: dict = {}                                           # {(kind, repo): (commit, time, why)}: not tried again at once


# ----------------------------------------------------------------- settings

def _load() -> dict:
    try:
        d = json.loads(FILE.read_text(encoding="utf-8"))
    except Exception:
        d = {}
    for k in ("mode", "own", "tokens", "known", "commit", "conflicts", "skipped", "last"):
        d.setdefault(k, {})
    if d.get("rules") != 2:                                  # 1.95.0: conflicts of 1.94.0 are looked at once more (starter set)
        for kind, by in d["conflicts"].items():
            for rid in [r for r, c in by.items() if c]:
                d["commit"].get(kind, {}).pop(rid, None)
        d["rules"] = 2
    if OLD.exists():                                         # once: the repo of the old ⎇ Git window
        try:
            o = json.loads(OLD.read_text(encoding="utf-8"))
        except Exception:
            o = {}
        if o.get("repo") and "restconf" not in d["own"]:
            link = {"host": "github.com", "path": o["repo"], "branch": o.get("branch") or "main"}
            d["own"]["restconf"], d["mode"]["restconf"] = link, "both"
            if o.get("token"):
                d["tokens"][_pr._rid(link)] = o["token"]
        _save(d)
        OLD.unlink()
    return d


def _save(d: dict) -> None:
    FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.replace(tmp, FILE)


def _kind(kind: str) -> str:
    if kind not in KINDS:
        raise RepoError("unknown kind of repo")
    return kind


def hub(kind: str) -> dict:
    return {"host": "gitlab.com", "path": f"{GROUP}/{REPO.get(kind, kind)}", "branch": "main"}


def _sources(d: dict, kind: str) -> list:
    """The repos this user reads for a kind: ours first, then their own."""
    mode, own = d["mode"].get(kind, "default"), d["own"].get(kind)
    out = [] if mode == "own" and own else [hub(kind)]
    if own and mode in ("both", "own"):
        out = [x for x in out if _pr._rid(x) != _pr._rid(own)] + [own]
    return out


# ----------------------------------------------------------------- the newest commit, and the files

def _hub_heads(force: bool = False) -> dict:
    """{kind: commit} of our repos that hold something, in one call."""
    with _LOCK:
        if time.time() - _HUB["at"] < (15 if force else EVERY):
            if not _HUB["ok"]:
                raise RepoError("gitlab.com did not answer; it is tried again in a few minutes")
            return _HUB["heads"]
        _HUB.update(at=time.time(), ok=False)
        q = ('{ group(fullPath: "%s") { projects(first: 50) { nodes { path repository { rootRef tree '
             '{ lastCommit { sha } } } } } } }' % GROUP)
        with _pr._client("") as c:
            r = c.post("https://gitlab.com/api/graphql", json={"query": q})
        if r.status_code != 200:
            raise RepoError(f"gitlab.com answered HTTP {r.status_code}")
        nodes = (((r.json().get("data") or {}).get("group") or {}).get("projects") or {}).get("nodes") or []
        heads = {}
        for n in nodes:
            sha = ((((n.get("repository") or {}).get("tree")) or {}).get("lastCommit") or {}).get("sha")
            for k in KINDS:
                if sha and n.get("path") == REPO.get(k, k):
                    heads[k] = sha
        _HUB.update(heads=heads, ok=True)
        return heads


def _own_head(link: dict, token: str, info: dict | None = None) -> str:
    """The newest commit of the user's own repo; '' = the repo is empty. info gets who, when and the message."""
    b = quote(link["branch"], safe="")
    gl = link["host"] == "gitlab.com"
    base = _pr._gl(link) if gl else _pr._gh(link)
    with _pr._client(token) as c:
        r = c.get(f"{base}/repository/branches/{b}" if gl else f"{base}/branches/{b}")
        if r.status_code == 200:
            c1 = r.json()["commit"]
            if info is not None:
                x = c1 if gl else c1.get("commit") or {}
                a = {} if gl else x.get("author") or {}
                info.update(title=str(x.get("title") or x.get("message") or "").split("\n")[0][:120],
                            who=str(x.get("author_name") or a.get("name") or "")[:60],
                            when=str(x.get("created_at") or a.get("date") or ""))
            return c1["id" if gl else "sha"]
        if r.status_code == 404:
            p = c.get(base)
            if p.status_code != 200:
                raise _pr._err(p, "your repo", bool(token))
            if p.json().get("empty_repo") or p.json().get("size") == 0:
                return ""
            raise RepoError(f"branch {link['branch']} is not in your repo")
        raise _pr._err(r, "your repo", bool(token))


def _git_clone(link: dict) -> tuple[str, dict]:
    """A public repo with git: GitLab allows few archive downloads per minute from one address."""
    with tempfile.TemporaryDirectory(prefix="content-") as t:
        env = {"PATH": os.environ.get("PATH", ""), "HOME": t, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"}
        for k in ("HTTPS_PROXY", "https_proxy", "SSL_CERT_FILE", "GIT_SSL_CAINFO"):
            if os.environ.get(k):
                env[k] = os.environ[k]
        cmd = ["git", "-c", "core.symlinks=false", "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
               "clone", "-q", "--depth", "1", "--branch", link["branch"], "--",
               f"https://{link['host']}/{link['path']}.git", t + "/r"]
        try:
            subprocess.run(cmd, check=True, timeout=90, env=env, stdin=subprocess.DEVNULL, capture_output=True)
            sha = subprocess.run(["git", "-C", t + "/r", "rev-parse", "HEAD"], check=True, timeout=10, env=env,
                                 capture_output=True, text=True).stdout.strip()
        except (subprocess.SubprocessError, OSError):
            raise RepoError("gitlab.com is busy; it is tried again in a few minutes")
        files, total = {}, 0
        for p in sorted(Path(t, "r").rglob("*")):
            rel = p.relative_to(Path(t, "r")).as_posix()
            if rel.startswith(".git/") or p.is_symlink() or not p.is_file() or p.stat().st_size > _pr.MAX_FILE:
                continue
            total += p.stat().st_size
            big = 5 if link.get("big") else 1
            if total > _pr.MAX_TOTAL * big or len(files) >= _pr.MAX_FILES * big:
                raise RepoError("the repo is too big")
            files[rel] = p.read_bytes()
        return sha, files


def _fetch(link: dict, token: str, head: str = "", kind: str = "") -> tuple[str, dict]:
    """head: the commit to get. GitLab answers a download by branch name from a cache, minutes old after a push."""
    link = {**link, "big": kind == "yang"}
    exact = re.fullmatch(r"[0-9a-f]{40,64}", head or "") and (link["host"] == "gitlab.com" or token)
    try:
        commit, files, _left = _pr._download({**link, "branch": head} if exact else link, token)
        return commit, files
    except RepoError as e:
        if "HTTP 429" in str(e) and not token and shutil.which("git"):
            return _git_clone(link)
        raise


# ----------------------------------------------------------------- saved requests: hashes and secrets

def _h(x) -> str:
    return hashlib.sha1(json.dumps(x, sort_keys=True, default=str).encode()).hexdigest()[:16]


_SECRET = re.compile(r"pass(word|wd)?$|secret|token|api[-_]?key|cookie|private[-_]?key", re.I)
_NAME = r"[\w:.-]*(?:password|passwd|pwd|secret|token|api[-_]?key)"
_TEXT = (                                                    # secrets inside a body or a curl command
    (re.compile(r'("' + _NAME + r'"\s*:\s*")(?![^"]*\{\{)[^"]+(")', re.I), r"\1{{password}}\2"),
    (re.compile(r"(<(" + _NAME + r")(?:\s[^>]*)?>)(?![^<]*\{\{)[^<]+(</\2>)", re.I), r"\1{{password}}\3"),
    (re.compile(r"""((?:-u|--user)[ =]*(['"]?)[\w.@\\-]+:)(?!['"]?(?:\{\{|\$))(?:'[^']*'|"[^"]*"|[^\s'"]+)"""), r"\1{{password}}"),
    (re.compile(r"(https?://[^\s:/@'\"]+:)(?!\{\{|\$)[^\s/@'\"]+(@)"), r"\1{{password}}\2"),
    (re.compile(r"(authorization:\s*basic\s+)(?!\{\{|\$)[A-Za-z0-9+/=]+", re.I), r"\1{{basic}}"),
    (re.compile(r"(authorization:\s*(?:bearer|token)\s+)(?!\{\{|\$)[^\s'\"]+", re.I), r"\1{{token}}"),
    (re.compile(r"((?:x-auth-token|x-[\w-]*api-key|cookie):\s*)(?!\{\{|\$)[^\s'\"][^'\"\n]*", re.I), r"\1{{token}}"),
)
_CODE = re.compile(r"""auth\s*=\s*\(\s*["'][^"']*["']\s*,\s*["'](?!\{\{)[^"']+["']""")


_SEEN: dict = {"at": 0.0, "file": None, "values": ()}


def _own_secrets() -> tuple:
    """Every password and token this user has saved anywhere here (devices, environments, requests, repo tokens).
    Whatever the text around it looks like, none of these may leave. Plain words are left out: 'cisco' is in every path."""
    if time.time() - _SEEN["at"] < 5 and _SEEN["file"] == FILE:
        return _SEEN["values"]
    found: set = set()

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if isinstance(v, str) and _SECRET.search(str(k)):
                    found.add(v)
                walk(v)
        elif isinstance(o, list):
            for x in o:
                walk(x)
    for name in _store.list_environments():
        walk(_store.get_environment(name).get("vars") or {})
    for scope in {*TREES.values(), "yang"}:
        walk(_tree.load_tree(scope))
    try:
        import yaml
        walk(yaml.safe_load((STATE_DIR / "devices.yaml").read_text(encoding="utf-8")))
    except Exception:
        pass
    try:
        found.update(json.loads(FILE.read_text(encoding="utf-8")).get("tokens", {}).values())
    except Exception:
        pass
    vals = tuple(sorted((v for v in found if len(v) >= 6 and "{{" not in v and not v.isalpha() and not v.isdigit()),
                        key=len, reverse=True))
    _SEEN.update(at=time.time(), file=FILE, values=vals)
    return vals


def _mask(o):
    if isinstance(o, dict):
        return {k: _mask(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_mask(v) for v in o]
    if isinstance(o, str):
        for v in _own_secrets():
            o = o.replace(v, "{{password}}")
    return o


def clean(req: dict) -> dict:
    """A copy of a saved request without its passwords and tokens."""
    code = req.get("kind") == "python"

    def walk(o, key=""):
        if isinstance(o, dict):
            return {k: walk(v, str(k)) for k, v in o.items()}
        if isinstance(o, list):
            return [walk(v) for v in o]
        if not isinstance(o, str) or not o:
            return o
        if key.lower() == "authorization" and "{{" not in o:
            return re.sub(r"(?i)^(basic|bearer|token)\s+.*$",
                          lambda m: m.group(1) + (" {{basic}}" if m.group(1).lower() == "basic" else " {{token}}"), o, flags=re.S)
        if key and _SECRET.search(key) and "{{" not in o:
            return "{{token}}" if re.search("token|key|cookie", key, re.I) else "{{password}}"
        if not code:
            for rx, to in _TEXT:
                o = rx.sub(to, o)
        return o
    out = walk(copy.deepcopy(req))
    for k, v in (out.get("variables") or {}).items():        # a value the user fills in, not a reference to itself
        if _SECRET.search(k):
            out["variables"][k] = ""
    return out if code else _mask(out)                       # code is not changed; the push stops at it instead


def _norm(req: dict) -> dict:
    return {k: v for k, v in clean(req).items() if k not in ("name", "device_name", "kind") and v not in (None, "", {}, [], False, "none")}


def _more_secrets(files: dict) -> list:
    hits = secrets_in(files)
    for rel, data in files.items():
        for n, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
            if _CODE.search(line.replace('\\"', '"')) or any(v in line or json.dumps(v)[1:-1] in line for v in _own_secrets()):
                hits.append({"file": rel, "line": n})
    return hits[:50]


# ----------------------------------------------------------------- saved requests <-> files

def _add(out: dict, path: tuple, x) -> None:
    key, n = SEP.join(path), 1
    while (key if n == 1 else f"{key}#{n}") in out:
        n += 1
    out[key if n == 1 else f"{key}#{n}"] = x


def _flat(tree: dict) -> dict:
    """{path: node} of the requests inside top folders."""
    out: dict = {}

    def walk(node, path):
        for c in node.get("children") or []:
            name = (c.get("name") or "").strip() or "Folder"
            if c.get("type") == "folder":
                walk(c, path + (name,))
            elif path:
                _add(out, path + (name,), c)
    walk(tree["root"], ())
    return out


def _from_postman(it: dict) -> dict:
    h = it.get("_hitech")
    if isinstance(h, dict) and it.get("_hitech_of") == _h(it.get("request")):      # not edited elsewhere since
        return copy.deepcopy(h)
    req = dict(_store._item_to_request(it))
    req.setdefault("kind", "https")
    return req


def parse_files(files: dict) -> tuple[dict, dict, dict]:
    """-> ({path: request}, {environment name: Postman environment}, {file: top folder})"""
    out, envs, tops = {}, {}, {}
    for rel in sorted(files):
        if not rel.lower().endswith(".json") or _pr._never(rel):
            continue
        try:
            d = json.loads(files[rel].decode("utf-8-sig"))
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        stem = re.sub(r"\.(postman_(collection|environment)\.)?json$", "", rel.split("/")[-1], flags=re.I)
        if isinstance(d.get("values"), list) and "item" not in d:
            envs[str(d.get("name") or stem)] = d
            continue
        postman = isinstance(d.get("item"), list)
        items = d.get("item") if postman else d.get("items")
        if not isinstance(items, list):
            continue
        top = str((d.get("info") or {}).get("name") if postman else d.get("name") or "").strip() or stem
        tops[rel] = top

        def walk(lst, path):
            for it in lst:
                if not isinstance(it, dict):
                    continue
                sub = it.get("item") if postman else it.get("items")
                name = str(it.get("name") or "").strip() or ("Folder" if isinstance(sub, list) else "Request")
                if isinstance(sub, list):
                    walk(sub, path + (name,))
                elif postman or isinstance(it.get("request"), dict):
                    req = _from_postman(it) if postman else copy.deepcopy(it["request"])
                    req["name"] = name
                    _add(out, path + (name,), req)
        walk(items, (top,))
    return out, envs, tops


def _safe(name: str) -> str:
    return re.sub(r"[^\w.-]+", "_", name or "").strip("_.") or "collection"


def _environment_files() -> dict:
    out = {}
    for name in _store.list_environments():
        g = _store.get_environment(name)
        values = []
        for k, v in (g.get("vars") or {}).items():
            v = "" if v is None else str(v)
            values.append({"key": k, "value": "" if _SECRET.search(k) and "{{" not in v else v,
                           "enabled": True, "type": "default"})
        out[f"environments/{_safe(name)}.postman_environment.json"] = _dump(
            {"name": g.get("name") or name, "values": values, "_postman_variable_scope": "environment"})
    return out


def _dump(o) -> bytes:
    return (json.dumps(o, indent=2, ensure_ascii=False) + "\n").encode()


def _build_tree_files(kind: str, tops: list, collections: dict, envs: bool, have: dict) -> dict:
    """The files of the ticked top folders. have: {file: top folder} already in the repo (their names are kept)."""
    scope = TREES.get(kind, kind)
    root = _tree.load_tree(scope)["root"]
    cols = {str((c.get("info") or {}).get("name") or ""): c for c in (collections or {}).values() if isinstance(c, dict)}
    out = {}
    for top in tops:
        folders = [c for c in root.get("children") or [] if c.get("type") == "folder" and (c.get("name") or "").strip() == top]
        if not folders:
            continue
        mine = {k: clean(n.get("request") or {}) for k, n in _flat({"root": {"children": folders}}).items()}
        done: set = set()

        def name_for(rest: str, postman: bool) -> str:
            old = [f for f, t in have.items() if t == top and f.lower().endswith("postman_collection.json") == postman]
            return old[0] if old else rest
        if scope == "restconf" and top in cols:              # built in the browser by the same code as ⤓ Export
            col, seen = _mask(copy.deepcopy(cols[top])), {}

            def walk(lst, path):
                for it in lst:
                    if isinstance(it.get("item"), list):
                        walk(it["item"], path + (it.get("name") or "",))
                        continue
                    _add(seen, path + ((it.get("name") or "").strip(),), it)
                    key = next(reversed(seen))
                    if key in mine:
                        done.add(key)
                        it["_hitech"], it["_hitech_of"] = mine[key], _h(it.get("request"))
            walk(col.get("item") or [], (top,))
            if done:
                out[name_for(f"collections/{_safe(top)}.postman_collection.json", True)] = _dump(col)
        left = {k: v for k, v in mine.items() if k not in done}
        if left:                                             # what Postman cannot hold (Python), and the other pages
            doc = {"name": top, "scope": scope, "items": []}
            for key, req in left.items():
                lst = doc["items"]
                *dirs, leaf = key.split(SEP)[1:]
                for x in dirs:
                    f = next((i for i in lst if i["name"] == x and "items" in i), None)
                    if f is None:
                        f = {"name": x, "items": []}
                        lst.append(f)
                    lst = f["items"]
                lst.append({"name": req.get("name") if re.fullmatch(r".+#\d+", leaf) and req.get("name") else leaf, "request": req})
            out[name_for(f"python/{_safe(top)}.json" if scope == "restconf" else f"{_safe(top)}.json", False)] = _dump(doc)
    if envs and scope == "restconf":
        out.update(_environment_files())
    return out


# ----------------------------------------------------------------- what is here

class _TreeSide:
    """Saved requests of one page."""

    def __init__(self, kind: str):
        self.kind, self.scope = kind, TREES.get(kind, kind)
        self.tree = _tree.load_tree(self.scope)
        self.nodes = _flat(self.tree)
        self.have = {p: _h(n.get("request") or {}) for p, n in self.nodes.items()}
        self.dirty = False

    def upstream(self, files: dict) -> dict:
        self.up, self.envs, _ = parse_files(files)
        return {p: _h(r) for p, r in self.up.items()}

    def same(self, p: str) -> bool:
        return _norm(self.nodes[p].get("request") or {}) == _norm(self.up[p])

    def put(self, p: str) -> str:
        req, self.dirty = self.up[p], True
        if p in self.nodes:
            self.nodes[p]["request"] = req
        else:
            *dirs, leaf = p.split(SEP)
            node = self.tree["root"]
            for x in dirs:
                kids = node.setdefault("children", [])
                nxt = next((c for c in kids if c.get("type") == "folder" and (c.get("name") or "").strip() == x), None)
                if nxt is None:
                    nxt = {"id": "n" + uuid.uuid4().hex[:12], "type": "folder", "name": x, "children": []}
                    kids.append(nxt)
                node = nxt
            n = {"id": "n" + uuid.uuid4().hex[:12], "type": "request", "name": req.get("name") or leaf, "request": req}
            node.setdefault("children", []).append(n)
            self.nodes[p] = n
        self.have[p] = _h(req)
        return self.have[p]

    def drop(self, p: str) -> None:
        gone, self.dirty = self.nodes.pop(p), True
        self.have.pop(p, None)

        def walk(node):
            node["children"] = [c for c in node.get("children") or [] if c is not gone]
            for c in node["children"]:
                if c.get("type") == "folder":
                    walk(c)
        walk(self.tree["root"])
        dirs = p.split(SEP)[:-1]
        while dirs:                                          # folders this left empty
            node, parent = self.tree["root"], None
            for x in dirs:
                parent, node = node, next((c for c in node.get("children") or [] if c.get("type") == "folder"
                                           and (c.get("name") or "").strip() == x), None)
                if node is None:
                    return
            if node.get("children"):
                return
            parent["children"].remove(node)
            dirs.pop()

    def finish(self) -> None:
        if self.dirty:
            _tree.save_tree(self.tree, self.scope)

    def tops(self) -> list:
        return [(c.get("name") or "").strip() for c in self.tree["root"].get("children") or [] if c.get("type") == "folder"]


class _FileSide:
    """The projects of Ansible or Terraform. A path is <project>/<file>."""

    def __init__(self, kind: str):
        self.kind = kind
        self.mgr, self.existing = _pr._mgr(kind)
        self.data, self.envs = {}, {}
        for name in self.mgr.list_projects():
            files, _left = _pr._local(self.existing(name))
            self.data.update({f"{name}/{rel}": b for rel, b in files.items()})
        self.have = {p: blob(b) for p, b in self.data.items()}

    def upstream(self, files: dict) -> dict:
        self.up = {}
        for p, b in files.items():
            proj, _, rel = p.partition("/")
            if not rel or _pr._never(rel) or proj.startswith("."):
                continue
            try:
                f = self.mgr.safe_path(proj, rel) if self.mgr.project_dir(proj).is_dir() else None
            except ValueError:                               # a name the project folder does not allow
                continue
            self.up[p] = b
            if p not in self.have and f and f.is_file():     # here, but named in the project's .gitignore
                self.have[p] = blob(f.read_bytes())
        return {p: blob(b) for p, b in self.up.items()}

    def same(self, p: str) -> bool:
        return self.have.get(p) == blob(self.up[p])

    def put(self, p: str) -> str:
        proj, _, rel = p.partition("/")
        _pr._not_busy(self.kind, proj)
        d = self.mgr.project_dir(proj)
        if not d.exists():
            self.mgr._ensure()
            d.mkdir(parents=True)
        self.mgr.write_bytes(proj, rel, self.up[p])
        self.data[p], self.have[p] = self.up[p], blob(self.up[p])
        return self.have[p]

    def drop(self, p: str) -> None:
        proj, _, rel = p.partition("/")
        _pr._not_busy(self.kind, proj)
        base = self.existing(proj)
        f = base / rel
        f.unlink(missing_ok=True)
        while True:                                          # folders this left empty, and the project itself
            f = f.parent
            if any(f.iterdir()):
                break
            f.rmdir()
            if f == base:
                break
        self.data.pop(p, None)
        self.have.pop(p, None)

    def finish(self) -> None:
        pass

    def tops(self) -> list:
        return self.mgr.list_projects()


def _side(kind: str):
    if kind == "yang":
        from tools.content_yang import YangSide
        return YangSide()
    return _TreeSide(kind) if kind in TREES else _FileSide(kind)


def _top(kind: str, p: str) -> str:
    return p.split(SEP if kind in TREES else "/", 1)[0]


# ----------------------------------------------------------------- merge

def _merge(d: dict, kind: str, link: dict, commit: str, files: dict, take=(), restore=False) -> dict:
    """The repo's files into the user's work (rules: top of this file). take: paths whose repo version the user wants."""
    side, rid = _side(kind), _pr._rid(link)
    up = side.upstream(files)
    known = d["known"].setdefault(kind, {}).get(rid) or {}
    others = {r: k for r, k in d["known"][kind].items() if r != rid}
    if kind in TREES:                                        # RESTCONF, CML and NetBox share one page
        for k2, scope in TREES.items():
            if k2 != kind and scope == TREES[kind]:
                others.update(d["known"].get(k2) or {})
    is_own = rid == _pr._rid(d["own"].get(kind) or hub(kind)) and rid != _pr._rid(hub(kind))
    take, now, given = set(take or ()), {}, _starter(kind)
    out = {"added": [], "updated": [], "removed": [], "kept": [], "conflicts": [], "deleted": [], "skipped": []}
    if kind in PROJECTS:                                     # a project of the user that only has the same name
        for proj in sorted({_top(kind, p) for p in up}):
            theirs = [p for p in up if _top(kind, p) == proj]
            here = any(_top(kind, p) == proj for p in side.have)
            seen = any(_top(kind, p) == proj for k in (known, *others.values()) for p in k)
            if here and not seen and proj not in take and sum(side.same(p) for p in theirs if p in side.have) * 2 < len(theirs):
                out["skipped"].append(proj)
                for p in theirs:
                    up.pop(p)
    for p, u in up.items():
        k, mine = known.get(p), side.have.get(p)
        wanted = p in take or _top(kind, p) in take
        if mine is None:
            if k and not (restore or wanted):
                now[p] = k
                out["deleted"].append(p)
            else:
                now[p] = [u, side.put(p)]
                out["added"].append(p)
        elif k and k[0] == u and not wanted:
            now[p] = k
            if mine != k[1]:
                out["kept"].append(p)
        elif side.same(p) and not wanted:
            now[p] = [u, mine]
        elif wanted or (k and mine == k[1]) or mine in given.get(p, ()) or any((o.get(p) or [0, 0])[1] == mine for r, o in others.items()
                                                                if is_own or r.startswith(f"gitlab.com/{GROUP}/")):
            now[p] = [u, side.put(p)]
            out["updated"].append(p)
        else:
            if k:
                now[p] = k
            out["conflicts"].append(p)
    for p, k in known.items():
        if p not in up and _top(kind, p) not in out["skipped"] and side.have.get(p) == k[1] and not any(p in o for o in others.values()):
            side.drop(p)
            out["removed"].append(p)
    side.finish()
    if side.envs:                                            # environments: only added, never changed
        have = {n.lower() for n in _store.list_environments()}
        for name, env in side.envs.items():
            key = "\n" + name
            if name.lower() not in have and (restore or key not in known):
                _store.import_environment(env, name)
                out["added"].append("environment " + name)
            now[key] = ["", ""]
    d["known"][kind][rid] = now
    d["commit"].setdefault(kind, {})[rid] = commit
    d["conflicts"].setdefault(kind, {})[rid] = out["conflicts"]
    d["skipped"].setdefault(kind, {})[rid] = out["skipped"]
    return out


def _starter(kind: str) -> dict:
    """{path: hashes} of what the starter set gave this user: such a request or file is not a change of theirs."""
    out: dict = {}
    for base in (Path(__file__).resolve().parent.parent / "starter", STATE_DIR / ".template-base"):
        try:
            if kind in PROJECTS:
                d = base / kind / "projects"
                found = {f.relative_to(d).as_posix(): blob(f.read_bytes()) for f in d.rglob("*") if f.is_file()} if d.is_dir() else {}
            elif kind in TREES:
                t = json.loads((base / f"{TREES[kind]}_tree.json").read_text(encoding="utf-8"))
                found = {p: _h(n.get("request") or {}) for p, n in _flat(t).items()}
            else:
                found = {}
        except (OSError, ValueError, KeyError):
            continue
        for p, h in found.items():
            out.setdefault(p, set()).add(h)
    return out


NONE = ("added", "updated", "removed", "kept", "conflicts", "deleted", "skipped")


def _sum(a: dict, b: dict) -> dict:
    return {k: list(a.get(k) or []) + list(b.get(k) or []) for k in NONE}


def _pull(d: dict, kind: str, take=(), restore=False, force=True) -> dict:
    """All repos of one kind. force False: only what moved."""
    out: dict = {k: [] for k in NONE}
    errs = []
    for link in _sources(d, kind):
        rid, token = _pr._rid(link), d["tokens"].get(_pr._rid(link), "")
        seen = d["commit"].get(kind, {}).get(rid)
        try:
            if rid == _pr._rid(hub(kind)):
                head = _hub_heads(force).get(kind, "")
            else:
                wait = EVERY if token or link["host"] == "gitlab.com" else EVERY_NO_TOKEN
                if not force and time.time() - _OWN_AT.get((kind, rid), 0) < wait:
                    continue
                _OWN_AT[(kind, rid)] = time.time()
                head = _own_head(link, token) if token or link["host"] == "gitlab.com" else "?"
            if not head:
                continue
            if head == seen and not (take or restore):
                continue
            bad = _FAILED.get((kind, rid))
            if not force and bad and bad[0] == head and time.time() - bad[1] < 3600:
                errs.append(bad[2])
                continue
            commit, files = _fetch(link, token, head, kind)
            if commit == seen and not (take or restore):
                continue
            try:
                out = _sum(out, _merge(d, kind, link, commit, files, take, restore))
                _FAILED.pop((kind, rid), None)
            except (ValueError, OSError) as e:
                _FAILED[(kind, rid)] = (head, time.time(), str(e)[:200])
                raise RepoError(str(e)[:200])
        except (RepoError, httpx.HTTPError) as e:
            errs.append(str(e) if isinstance(e, RepoError) else f"{link['host']} did not answer")
    d["last"][kind] = {"at": int(time.time()), "error": "; ".join(errs)}
    if errs:
        out["error"] = "; ".join(errs)
    return out


# ----------------------------------------------------------------- what the page asks for

def check() -> dict:
    """Automatic: every kind, only what moved. -> {kind: what changed}"""
    res = {}
    with _LOCK:
        d = _load()
        for kind in KINDS:
            before = json.dumps([d["commit"].get(kind), d["conflicts"].get(kind)])
            try:
                r = _pull(d, kind, force=False)
            except Exception as e:                           # one bad repo must not stop the others
                d["last"][kind] = {"at": int(time.time()), "error": f"{type(e).__name__}: {str(e)[:150]}"}
                continue
            if json.dumps([d["commit"].get(kind), d["conflicts"].get(kind)]) != before:
                res[kind] = {k: len(r[k]) for k in NONE}
                res[kind]["tops"] = sorted({_top(kind, p) for k in ("added", "updated", "removed") for p in r[k]})
        _save(d)
    return {"ok": True, "changed": res}


def pull(kind: str, take: list | None = None, restore: bool = False) -> dict:
    with _LOCK:
        d = _load()
        r = _pull(d, _kind(kind), take or (), restore)
        _save(d)
    return {"ok": not r.get("error"), "error": r.get("error"), **{k: len(r[k]) for k in NONE},
            "names": [_show(p) for k in ("added", "updated", "removed") for p in r[k]][:12]}


def keep(kind: str) -> dict:
    """Conflicts: the user keeps their own versions; not shown again until the repo changes again."""
    with _LOCK:
        d = _load()
        for link in _sources(d, _kind(kind)):
            rid = _pr._rid(link)
            todo = d["conflicts"].get(kind, {}).get(rid) or []
            if not todo:
                continue
            _commit, files = _fetch(link, d["tokens"].get(rid, ""), d["commit"].get(kind, {}).get(rid) or "", kind)
            side = _side(kind)
            up = side.upstream(files)
            for p in todo:
                if p in up:
                    d["known"][kind].setdefault(rid, {})[p] = [up[p], up[p]]
            d["conflicts"][kind][rid] = []
        _save(d)
    return status(kind)


def _show(p: str) -> str:
    return p.replace(SEP, " › ").strip()


def status(kind: str) -> dict:
    with _LOCK:
        d = _load()
        side, own = _side(_kind(kind)), d["own"].get(kind)
        h = hub(kind)
        rid = _pr._rid(own) if own else _pr._rid(h)
        known = d["known"].get(kind, {}).get(rid) or {}
        tops = {t: {"name": t, "count": 0, "new": 0, "changed": 0, "deleted": 0, "in_repo": False} for t in side.tops()}
        for p, mine in side.have.items():
            t = tops.get(_top(kind, p))
            if t is None:
                continue
            t["count"] += 1
            if p not in known:
                t["new"] += 1
            else:
                t["in_repo"] = True
                t["changed"] += known[p][1] != mine
        for p in known:
            if p.startswith("\n") or p in side.have:
                continue
            t = tops.setdefault(_top(kind, p), {"name": _top(kind, p), "count": 0, "new": 0, "changed": 0, "deleted": 0, "in_repo": True})
            t["in_repo"] = True
            t["deleted"] += 1
        src = [_pr._rid(x) for x in _sources(d, kind)]
        conf = [p for r in src for p in d["conflicts"].get(kind, {}).get(r) or [] if p in side.have]
        gone = sum(1 for r in src for p in d["known"].get(kind, {}).get(r) or {} if not p.startswith("\n") and p not in side.have)
        return {"ok": True, "kind": kind, "tree": kind in TREES, "mode": d["mode"].get(kind, "default") if own else "default",
                "hub": {"url": f"https://gitlab.com/{h['path']}", "commit": (d["commit"].get(kind, {}).get(_pr._rid(h)) or "")[:8]},
                "own": None if not own else {
                    "url": f"https://{own['host']}/{own['path']}", "branch": own["branch"],
                    "site": "GitLab" if own["host"] == "gitlab.com" else "GitHub", "is_hub": rid == _pr._rid(h),
                    "commit": (d["commit"].get(kind, {}).get(rid) or "")[:8], "has_token": bool(d["tokens"].get(rid))},
                "tops": sorted(tops.values(), key=lambda t: t["name"].lower()),
                "loose": sum(1 for c in _tree.load_tree(TREES.get(kind, kind))["root"].get("children") or [] if c.get("type") == "request")
                if kind in TREES or kind == "yang" else 0,
                "conflicts": [_show(p) for p in conf], "conflict_paths": conf, "deleted_here": gone,
                "skipped": sorted({s for r in src for s in d["skipped"].get(kind, {}).get(r) or []}),
                "last": d["last"].get(kind) or {}}


def set_repo(kind: str, mode: str, url: str = "", branch: str = "", token: str = "") -> dict:
    """What the user reads (mode), and their own repo. Only for their own repo: a push needs the token."""
    if mode not in MODES:
        raise RepoError("unknown choice")
    with _LOCK:
        d = _load()
        _kind(kind)
        old, h = d["own"].get(kind), _pr._rid(hub(kind))
        was = d["mode"].get(kind, "default") if old else "default"
        if (url or "").strip():
            host, path, b2 = _pr.parse_url(url)
            link = {"host": host, "path": path, "branch": _pr._branch_ok(branch or b2) or "main"}
            if (token or "").strip():
                d["tokens"][_pr._rid(link)] = token.strip()
            _own_head(link, d["tokens"].get(_pr._rid(link), ""))          # a wrong address or token shows here
            if old and (_pr._rid(old) != _pr._rid(link) or old["branch"] != link["branch"]):
                _forget(d, kind, old)
            d["own"][kind] = link
        elif mode != "default" and not old:
            raise RepoError("type the address of your repo first")
        d["mode"][kind] = mode
        out: dict = {k: [] for k in NONE}
        if was == "own" and mode != "own":                   # ours again: everything comes back
            d["known"].get(kind, {}).pop(h, None)
            d["commit"].get(kind, {}).pop(h, None)
        out = _sum(out, _pull(d, kind))
        if d["last"][kind]["error"]:
            d["mode"][kind] = was                            # nothing is taken away when a repo could not be read
        elif mode == "own" and was != "own" and _pr._rid(d["own"][kind]) != h:
            out["removed"] += _take_out(d, kind, h)
        _save(d)
        err = d["last"][kind]["error"]
    return {**status(kind), "ok": not err, "error": err, "result": {k: len(out[k]) for k in NONE}}


def _take_out(d: dict, kind: str, rid: str) -> list:
    """What came from a repo the user no longer reads and did not change goes away."""
    side, known = _side(kind), d["known"].get(kind, {}).pop(rid, None) or {}
    rest = [k for k2, by in d["known"].items() if k2 == kind or TREES.get(k2) == TREES.get(kind, "-") for k in by.values()]
    out = []
    for p, k in known.items():
        if side.have.get(p) == k[1] and p in side.have and not any(p in o for o in rest):
            side.drop(p)
            out.append(p)
    side.finish()
    for x in ("commit", "conflicts", "skipped"):
        d[x].get(kind, {}).pop(rid, None)
    return out


def _forget(d: dict, kind: str, link: dict) -> None:
    rid = _pr._rid(link)
    d["own"].pop(kind, None)
    if not any(_pr._rid(x) == rid for x in d["own"].values()):
        d["tokens"].pop(rid, None)
    if rid != _pr._rid(hub(kind)):
        for x in ("known", "commit", "conflicts", "skipped"):
            d[x].get(kind, {}).pop(rid, None)


def unlink(kind: str) -> dict:
    """The user's own repo is no longer used here; the work stays."""
    with _LOCK:
        d = _load()
        if d["own"].get(_kind(kind)):
            _forget(d, kind, d["own"][kind])
        d["mode"][kind] = "default"
        _save(d)
    return status(kind)


def fork(kind: str, token: str) -> dict:
    """Our repo -> a fork in the user's GitLab account, connected as their own repo."""
    token = (token or "").strip()
    if not token:
        raise RepoError("a fork needs your GitLab token (scope api)")
    h = hub(_kind(kind))
    with _pr._client(token) as c:
        r = c.post(f"{_pr._gl(h)}/fork", json={"visibility": "private"})
        if r.status_code == 201:
            path = r.json()["path_with_namespace"]
        elif r.status_code == 409:                           # it is there already
            u = c.get("https://gitlab.com/api/v4/user")
            if u.status_code != 200:
                raise _pr._err(u, "your account", True)
            path = f"{u.json()['username']}/{kind}"
        else:
            raise _pr._err(r, "fork", True)
        link = {"host": "gitlab.com", "path": path, "branch": "main"}
        for _ in range(20):
            p = c.get(_pr._gl(link))
            if p.status_code != 200:
                raise _pr._err(p, "your fork", True)
            if p.json().get("import_status") in ("finished", "none", None):
                break
            if p.json().get("import_status") == "failed":
                raise RepoError("GitLab could not make the fork; try again")
            time.sleep(1.5)
    return set_repo(kind, "both", f"https://gitlab.com/{path}", "main", token)


def _parts(mine: dict, ch: dict, most: int = 6_000_000) -> list:
    """One commit, or several of about 6 MB when there is a lot (a repository of YANG models)."""
    out, size = [{"new": [], "changed": [], "deleted": ch["deleted"]}], 0
    for what in ("new", "changed"):
        for p in ch[what]:
            if size and size + len(mine[p]) > most:
                out.append({"new": [], "changed": [], "deleted": []})
                size = 0
            out[-1][what].append(p)
            size += len(mine[p])
    return out


README = """# {kind}

Saved from Software-Automation-AI (https://software-automation.hitech007.ai).
{what}
Passwords and tokens are never in these files.
"""
_WHAT = {"yang": "models/: YANG files, one folder per repository. sets/: module sets. The two JSON files: the saved requests of "
                 "RESTCONF-YANG and NETCONF-YANG.",
         "ansible": "One folder per Ansible project.", "terraform": "One folder per Terraform project."}


def push(kind: str, tops: list, remove: list | None = None, message: str = "", collections: dict | None = None,
         envs: bool = False, allow_secrets: bool = False, pull_first: bool = False) -> dict:
    """One commit with the ticked top folders to the user's own repo. Pushed from another place since? Then the answer is
    behind (the page asks), and pull_first brings that in before the push. Nothing in the repo is ever overwritten unseen."""
    with _LOCK:
        d = _load()
        link = d["own"].get(_kind(kind))
        if not link:
            raise RepoError("set your own repo first")
        rid = _pr._rid(link)
        token = d["tokens"].get(rid, "")
        if not token:
            raise RepoError("add your token first: a push needs one")
        info: dict = {}
        head, files = _own_head(link, token, info), {}
        if head:
            newer = head != d["commit"].get(kind, {}).get(rid)
            if newer and not pull_first:
                return {"ok": False, "behind": True, "commit": head[:8], **info, "error": "the repo has newer commits: pull first"}
            head, files = _fetch(link, token, head, kind)
            r = _merge(d, kind, link, head, files) if newer else None
            if r:
                _save(d)
            if [p for p in d["conflicts"].get(kind, {}).get(rid) or [] if _top(kind, p) in (tops or [])]:
                return {"ok": False, "conflicts": True, "error": "Not pushed yet: some things were changed here and in the repo. "
                                                                "Choose above: take the new versions or keep yours. Then push again."}
            if r:
                if r["added"] or r["updated"] or r["removed"]:
                    return {"ok": False, "again": True, "pulled": {k: len(r[k]) for k in NONE},
                            "error": "the repo had newer files; they are here now. Push again."}
        tops, remove = [t for t in tops or []], list(remove or [])
        side = _side(kind)
        if kind in TREES:
            _items, _envs, where = parse_files(files)
            mine = _build_tree_files(kind, tops, collections or {}, envs, where)
            old = [f for f, t in where.items() if (t in tops or t in remove) and f not in mine]
        elif kind == "yang":
            mine = side.files(tops)
            where = side.parts(files)
            old = [f for f in files if f not in mine and where.get(f) in tops + remove]
        else:
            for t in tops:
                _pr._not_busy(kind, t)
            mine = {p: b for p, b in side.data.items() if _top(kind, p) in tops}
            known = d["known"].get(kind, {}).get(rid) or {}
            old = [p for p in files if "/" in p and p not in mine and not _pr._never(p.partition("/")[2])
                   and (_top(kind, p) in remove or (_top(kind, p) in tops and p in known))]
        if not mine and not old:
            raise RepoError("nothing to push: tick at least one folder")
        if "README.md" not in files:
            mine["README.md"] = README.format(kind=link["path"].split("/")[-1], what=_WHAT.get(
                kind, "Import the files in Postman or Bruno, or read this repo from Software-Automation-AI."
                if TREES.get(kind) == "restconf" else "One file per folder of saved requests.")).encode()
        ch = {"new": [p for p in mine if p not in files], "deleted": old,
              "changed": [p for p in mine if p in files and files[p] != mine[p]]}
        if ch["new"] == ["README.md"] and not ch["changed"] and not old:
            ch["new"] = []
        up = ch["new"] + ch["changed"]
        commit = head
        if up or old:
            hits = _more_secrets({p: mine[p] for p in up if not p.endswith(".yang")})
            if hits and not allow_secrets:
                return {"ok": False, "secrets": hits, "error": "some files seem to hold a password; nothing was pushed"}
            msg = (message or "").strip()[:300] or f"Update {', '.join((tops + remove)[:4])} from Software-Automation-AI"
            with _pr._client(token) as c:
                fn = _pr._push_gitlab if link["host"] == "gitlab.com" else _pr._push_github
                for part in _parts(mine, ch):
                    commit = fn(c, {**link, "commit": commit}, mine, part, msg)
        after = {p: b for p, b in {**files, **mine}.items() if p not in old}
        ups, known = side.upstream(after), d["known"].setdefault(kind, {}).setdefault(rid, {})
        for p in [p for p in known if _top(kind, p) in tops + remove]:
            del known[p]
        for p, u in ups.items():
            if _top(kind, p) in tops and p in side.have:
                known[p] = [u, side.have[p]]
        for name in side.envs:
            known["\n" + name] = ["", ""]
        conf = d["conflicts"].setdefault(kind, {})
        conf[rid] = [p for p in conf.get(rid) or [] if _top(kind, p) not in tops + remove]
        d["commit"].setdefault(kind, {})[rid] = commit
        _save(d)
        if rid == _pr._rid(hub(kind)):
            _HUB["at"] = 0.0
    if not up and not old:
        return {"ok": True, "changed": False}
    web = f"https://{link['host']}/{link['path']}/" + ("-/commit/" if link["host"] == "gitlab.com" else "commit/") + commit
    return {"ok": True, "changed": True, "commit": commit[:8], "files": len(up), "deleted": len(old), "url": web}
