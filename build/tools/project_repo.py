"""1.83.0: an Ansible or Terraform project <-> a GitHub or GitLab repo.

Clone  the repo becomes a new project.
Pull   file by file: files you did not change take the repo's version (or go away when the repo removed them);
       files you changed are kept. A file changed on both sides is a conflict: yours stays, and the page shows it.
Push   one commit with your changed files, written through the site's API with your own token. If the repo moved on
       since your last pull, pull first.

"Changed" is decided with git's own blob hash, kept per project at each clone / pull / push.
Never pushed: dot-files (except .gitignore, .terraform.lock.hcl), keys, Terraform state, *.retry, files over 2 MB and
whatever the project's .gitignore names. Files that look like they hold a password need an extra yes.

Links and tokens live only in this user's state dir (project_repos.json, mode 600). A token is sent to its own site
only, and is never returned to the page and never logged.
"""
from __future__ import annotations

import base64
import fnmatch
import hashlib
import io
import json
import os
import re
import tarfile
import threading
from pathlib import Path
from urllib.parse import quote

import httpx

from tools.state_dir import STATE_DIR
from tools import ansible_mgr as _ans
from tools import terraform_mgr as _tf

FILE = STATE_DIR / "project_repos.json"
HOSTS = {"api.github.com", "codeload.github.com", "gitlab.com"}
MAX_DOWNLOAD, MAX_TOTAL, MAX_FILES, MAX_FILE = 20 * 1024 * 1024, 60 * 1024 * 1024, 2000, 2 * 1024 * 1024
DOT_OK = {".gitignore", ".gitkeep", ".keep", ".terraform.lock.hcl"}
_LOCK = threading.RLock()


class RepoError(ValueError):
    pass


# ----------------------------------------------------------------- the two kinds of project

def _mgr(kind: str):
    if kind == "ansible":
        return _ans, _ans._existing_project
    if kind == "terraform":
        return _tf, _tf.existing_project
    raise RepoError("unknown project kind")


def _not_busy(kind: str, project: str) -> None:
    if kind == "terraform" and _tf.busy(project):
        raise RepoError("terraform is running in this project; wait until it ends")


# ----------------------------------------------------------------- links and tokens

def _load() -> dict:
    try:
        d = json.loads(FILE.read_text(encoding="utf-8"))
    except Exception:
        d = {}
    d.setdefault("links", {})
    d.setdefault("tokens", {})
    return d


def _save(d: dict) -> None:
    FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(d, f)
    os.replace(tmp, FILE)


def forget(kind: str, project: str) -> None:
    """The project was deleted, or the user unlinked it. The token goes when no other project uses that repo."""
    with _LOCK:
        d = _load()
        old = d["links"].pop(f"{kind}/{project}", None)
        if old:
            rid = _rid(old)
            if not any(_rid(x) == rid for x in d["links"].values()):
                d["tokens"].pop(rid, None)
            _save(d)


def _rid(link: dict) -> str:
    return f"{link['host']}/{link['path']}".lower()


def parse_url(url: str) -> tuple[str, str, str]:
    """-> (host, 'owner/repo', branch or ''). Accepts the browser address of a branch too."""
    s = (url or "").strip()
    m = re.fullmatch(r"(?:https://)?(?:www\.)?(github\.com|gitlab\.com)/([\w./-]+?)/?", s)
    if not m:
        raise RepoError("use the https address of a GitHub or GitLab repo, e.g. https://gitlab.com/you/my-project")
    host, path, branch = m.group(1), m.group(2), ""
    if host == "github.com":
        b = re.fullmatch(r"([^/]+/[^/]+)/tree/(.+)", path)
    else:
        b = re.fullmatch(r"(.+?)/-/tree/(.+)", path)
    if b:
        path, branch = b.group(1), b.group(2)
    path = re.sub(r"\.git$", "", path)
    segs = path.split("/")
    if len(segs) < 2 or (host == "github.com" and len(segs) != 2) or any(x in ("", ".", "..", "-") for x in segs):
        raise RepoError("that address is not a repo: use https://<site>/<owner>/<repo>")
    return host, path, branch


def _branch_ok(b: str) -> str:
    b = (b or "").strip()
    if b and (not re.fullmatch(r"[\w./-]{1,100}", b) or ".." in b):
        raise RepoError("invalid branch name")
    return b


# ----------------------------------------------------------------- HTTP

def _only_known_hosts(req: httpx.Request) -> None:          # also runs for every redirect
    if req.url.scheme != "https" or req.url.host not in HOSTS:
        raise RepoError(f"refused: the site redirected to {req.url.host}")


def _client(token: str) -> httpx.Client:
    h = {"User-Agent": "software-automation-ai"}
    if token:
        h["Authorization"] = f"Bearer {token}"              # httpx drops this header when a redirect leaves the site
    return httpx.Client(headers=h, timeout=30.0, follow_redirects=True, event_hooks={"request": [_only_known_hosts]})


def _err(r: httpx.Response, what: str, has_token: bool) -> RepoError:
    hint = {401: "the token is wrong or expired",
            403: "the token may not do this (GitHub: Contents read and write; GitLab: scope api), or too many requests",
            404: "repo or branch not found" + (", or the token has no access to it" if has_token else
                                               ". Is it private? Then add a token")}.get(r.status_code, "")
    if not hint:
        try:
            m = r.json().get("message", "")
            hint = m if isinstance(m, str) else json.dumps(m)
        except Exception:
            hint = ""
    return RepoError(f"{what}: {hint[:300]} (HTTP {r.status_code})")


def _gl(link: dict) -> str:
    return "https://gitlab.com/api/v4/projects/" + quote(link["path"], safe="")


def _gh(link: dict) -> str:
    return "https://api.github.com/repos/" + link["path"]


def _download(link: dict, token: str) -> tuple[str, dict, list]:
    """The branch as an archive -> (commit, {path: bytes}, [paths left out])."""
    b, big = link["branch"], 5 if link.get("big") else 1   # big: a repo of YANG models
    if link["host"] == "gitlab.com":
        url = f"{_gl(link)}/repository/archive.tar.gz?sha={quote(b, safe='')}"
    elif token:
        url = f"{_gh(link)}/tarball/{quote(b)}"
    else:
        url = f"https://codeload.github.com/{link['path']}/tar.gz/refs/heads/{quote(b)}"
    buf = io.BytesIO()
    with _client(token) as c, c.stream("GET", url) as r:
        if r.status_code != 200:
            r.read()
            raise _err(r, "download", bool(token))
        for chunk in r.iter_bytes():
            buf.write(chunk)
            if buf.tell() > MAX_DOWNLOAD * big:
                raise RepoError(f"the repo is larger than {20 * big} MB")
    buf.seek(0)
    files, left, total = {}, [], 0
    try:
        with tarfile.open(fileobj=buf, mode="r:gz") as tf:
            for m in tf:
                if not m.isfile():                            # links and devices are never written
                    continue
                rel = m.name.split("/", 1)[-1]                # drop the "<repo>-<commit>/" top folder
                if m.size > MAX_FILE:
                    left.append(rel)
                    continue
                total += m.size
                if total > MAX_TOTAL * big or len(files) >= MAX_FILES * big:
                    raise RepoError(f"the repo is too big ({2000 * big} files, {60 * big} MB)")
                files[rel] = tf.extractfile(m).read()
            commit = (tf.pax_headers or {}).get("comment", "")   # git archive writes the commit here
    except tarfile.TarError:
        raise RepoError("the site did not send a readable archive")
    if not re.fullmatch(r"[0-9a-f]{40,64}", commit or ""):
        raise RepoError("the archive does not name its commit")
    return commit, files, left


# ----------------------------------------------------------------- files

def blob(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _never(rel: str) -> bool:
    segs = rel.split("/")
    name = segs[-1]
    if any(s.startswith(".") for s in segs[:-1]) or (name.startswith(".") and name not in DOT_OK):
        return True
    return bool(re.search(r"(\.retry|\.pem|\.key|\.p12|\.pfx|\.pyc)$|\.tfstate|^crash(\..*)?\.log$|^id_(rsa|ed25519|ecdsa)$|vault[-_.]?pass", name, re.I)) \
        or "__pycache__" in segs


def _ignored(base: Path):
    """The project's root .gitignore, the usual patterns (no '!' lines)."""
    pats = []
    try:
        for ln in (base / ".gitignore").read_text(encoding="utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if ln and ln[0] not in "#!":
                pats.append(ln)
    except OSError:
        pass

    def hit(rel: str) -> bool:
        segs = rel.split("/")
        for p in pats:
            q = p.strip("/")
            if q.startswith("**/"):
                q = q[3:]
            parents = ["/".join(segs[:i]) for i in range(1, len(segs) + (0 if p.endswith("/") else 1))]
            if "/" in p.rstrip("/"):
                if any(fnmatch.fnmatchcase(x, q) for x in parents):
                    return True
            elif any(fnmatch.fnmatchcase(x.rsplit("/", 1)[-1], q) for x in parents):
                return True
        return False
    return hit


def _local(base: Path) -> tuple[dict, list]:
    """-> ({path: bytes}, [paths never pushed])."""
    out, left, ign = {}, [], _ignored(base)
    for p in sorted(base.rglob("*")):
        rel = p.relative_to(base).as_posix()
        if p.is_symlink() or not p.is_file():
            continue
        if _never(rel) or ign(rel) or p.stat().st_size > MAX_FILE:
            if not rel.startswith((".terraform/", ".git/")):
                left.append(rel)
            continue
        out[rel] = p.read_bytes()
    return out, left


_NAME = r"[\w.-]*(?:pass(?:word|wd)?|secret|token|api_?key)"
_ASSIGN = re.compile(r"""(?:^|[\s,{"'])""" + _NAME + r"""["']?\s*[:=]\s*("[^"]*"|'[^']*'|[^\s,}]+)""", re.I)
_TFVAR = re.compile(r'^\s*variable\s+"' + _NAME + r'"', re.I)
_TFDEF = re.compile(r'^\s*default\s*=\s*("[^"]+")')
_KNOWN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bglpat-[\w-]{15,}|\bgh[pousr]_\w{20,}|\bgithub_pat_\w{20,}|\bAKIA[0-9A-Z]{16}\b")
_SAFE = re.compile(r"""\{\{|\$\{|^$|^\$[A-Za-z_]\w*$|^(var|local|data|module)\.|^(lookup|file|sensitive|os\.)|^[!{\[|>&*]|^(true|false|null|none|yes|no|string)$|your[-_ ]|^<.*>$|^changeme$""", re.I)


def secrets_in(files: dict) -> list:
    """[{file, line}] of lines that seem to hold a password. The value itself is never returned."""
    hits = []
    for rel, data in files.items():
        if b"\0" in data[:4096] or data.startswith(b"$ANSIBLE_VAULT"):
            continue
        var = False                                           # inside: variable "apic_password" { ... default = "..." }
        for n, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
            if line.lstrip().startswith(("#", "//")):
                continue
            var = bool(_TFVAR.match(line)) or (var and not line.startswith("}"))
            vals = [m.group(1) for m in _ASSIGN.finditer(line)]
            if var and _TFDEF.match(line):
                vals.append(_TFDEF.match(line).group(1))
            if _KNOWN.search(line) or any(not _SAFE.search(v.strip("\"'").strip()) for v in vals):
                hits.append({"file": rel, "line": n})
                if len(hits) >= 50:
                    return hits
    return hits


# ----------------------------------------------------------------- what the page asks for

def _changes(link: dict, mine: dict, base: Path) -> dict:
    was = link.get("files") or {}
    new = [p for p in mine if p not in was]
    changed = [p for p in mine if p in was and blob(mine[p]) != was[p]]
    gone = [p for p in was if p not in mine and not (base / p).exists()]
    return {"new": new, "changed": changed, "deleted": gone}


def status(kind: str, project: str) -> dict:
    _, existing = _mgr(kind)
    d = _load()
    link = d["links"].get(f"{kind}/{project}") if project else None
    if not link:
        return {"ok": True, "linked": False, "project": project or ""}
    base = existing(project)
    mine, left = _local(base)
    ch = _changes(link, mine, base)
    return {"ok": True, "linked": True, "project": project, "url": f"https://{link['host']}/{link['path']}",
            "site": "GitLab" if link["host"] == "gitlab.com" else "GitHub", "branch": link["branch"],
            "commit": (link.get("commit") or "")[:8], "has_token": bool(d["tokens"].get(_rid(link))), **ch,
            "conflicts": [p for p in link.get("conflicts", []) if p in ch["new"] or p in ch["changed"] or p in ch["deleted"]],
            "left_out": left, "secrets": secrets_in({p: mine[p] for p in ch["new"] + ch["changed"]})}


def _get(d: dict, kind: str, project: str) -> dict:
    link = d["links"].get(f"{kind}/{project}")
    if not link:
        raise RepoError("this project has no repo yet")
    return link


def _fetch(link: dict, token: str, asked: bool) -> tuple[str, dict, list]:
    """Without a branch from the user: main, then master."""
    try:
        return _download(link, token)
    except RepoError as e:
        if asked or "HTTP 404" not in str(e):
            raise
        link["branch"] = "master"
        try:
            return _download(link, token)
        except RepoError:
            link["branch"] = "main"
            raise e


def clone(kind: str, url: str, branch: str = "", project: str = "", token: str = "") -> dict:
    mgr, _ = _mgr(kind)
    host, path, b2 = parse_url(url)
    branch = _branch_ok(branch or b2)
    link = {"host": host, "path": path, "branch": branch or "main"}
    name = (project or "").strip() or re.sub(r"[^A-Za-z0-9._-]+", "-", path.split("/")[-1])
    mgr._ensure()
    with _LOCK:
        if mgr.project_dir(name).exists():
            raise RepoError(f"a project named {name} already exists: type another name")
        d = _load()
        token = (token or "").strip() or d["tokens"].get(_rid(link), "")
        commit, files, left = _fetch(link, token, bool(branch))
        mgr.project_dir(name).mkdir(parents=True)
        link.update(commit=commit, files={}, conflicts=[])
        for rel, data in sorted(files.items()):
            if _write(mgr, name, rel, data):
                link["files"][rel] = blob(data)
            else:
                left.append(rel)
        d["links"][f"{kind}/{name}"] = link
        if token:
            d["tokens"][_rid(link)] = token
        _save(d)
    return {"ok": True, "project": name, "files": len(link["files"]), "left_out": left, "branch": link["branch"]}


def _write(mgr, project: str, rel: str, data: bytes) -> bool:
    if _never(rel):
        return False
    try:
        mgr.write_bytes(project, rel, data)
        return True
    except (ValueError, OSError):                             # a name the project folder does not allow
        return False


def connect(kind: str, project: str, url: str, branch: str = "", token: str = "") -> dict:
    """Link an existing project to a repo (nothing is copied yet), or change the token / branch of its link."""
    _, existing = _mgr(kind)
    existing(project)
    host, path, b2 = parse_url(url)
    new = {"host": host, "path": path, "branch": _branch_ok(branch or b2) or "main"}
    with _LOCK:
        d = _load()
        old = d["links"].get(f"{kind}/{project}")
        if old and _rid(old) == _rid(new) and old["branch"] == new["branch"]:
            new = old
        else:
            forget(kind, project)
            d = _load()
            new.update(commit="", files={}, conflicts=[])
        if (token or "").strip():
            d["tokens"][_rid(new)] = token.strip()
        d["links"][f"{kind}/{project}"] = new
        _save(d)
    return status(kind, project)


def pull(kind: str, project: str, take: list | None = None) -> dict:
    """take: conflicting files for which the user wants the repo's version."""
    mgr, existing = _mgr(kind)
    base = existing(project)
    _not_busy(kind, project)
    take = set(take or [])
    with _LOCK:
        d = _load()
        link = _get(d, kind, project)
        commit, files, left = _download(link, d["tokens"].get(_rid(link), ""))
        was, now = link.get("files") or {}, {}
        old_conf = set(link.get("conflicts") or [])
        out = {"added": [], "updated": [], "removed": [], "kept": [], "conflicts": [], "left_out": left}
        for rel, data in sorted(files.items()):
            if _never(rel):
                left.append(rel)
                continue
            theirs, p = blob(data), base / rel
            mine = blob(p.read_bytes()) if p.is_file() and not p.is_symlink() else None
            if mine == theirs:
                now[rel] = theirs
                continue
            moved = theirs != was.get(rel)                    # the repo has something you have not seen
            touched = mine != was.get(rel)                    # you changed, added or deleted it
            if touched and rel not in take and not (mine is None and rel not in was):
                now[rel] = theirs
                out["conflicts" if moved or rel in old_conf else "kept"].append(rel)
                continue
            if _write(mgr, project, rel, data):
                now[rel] = theirs
                out["added" if mine is None else "updated"].append(rel)
            else:
                left.append(rel)
        for rel in was:
            if rel in files:
                continue
            p = base / rel
            if not p.is_file() or p.is_symlink():
                continue
            if blob(p.read_bytes()) == was[rel] or rel in take:
                p.unlink()
                out["removed"].append(rel)
            else:                                             # gone in the repo, changed here: yours stays as a new file
                out["conflicts"].append(rel)
        link.update(commit=commit, files=now, conflicts=list(out["conflicts"]))
        _save(d)
    return {"ok": True, "commit": commit[:8], **out}


def push(kind: str, project: str, message: str = "", allow_secrets: bool = False) -> dict:
    _, existing = _mgr(kind)
    base = existing(project)
    _not_busy(kind, project)
    msg = (message or "").strip()[:300] or f"Update {project} from Software-Automation-AI"
    with _LOCK:
        d = _load()
        link = _get(d, kind, project)
        token = d["tokens"].get(_rid(link), "")
        if not token:
            raise RepoError("add a token first: a push needs one")
        mine, _left = _local(base)
        ch = _changes(link, mine, base)
        up, gone = ch["new"] + ch["changed"], ch["deleted"]
        if not up and not gone:
            return {"ok": True, "changed": False}
        hits = secrets_in({p: mine[p] for p in up})
        if hits and not allow_secrets:
            return {"ok": False, "secrets": hits, "error": "some files seem to hold a password; nothing was pushed"}
        with _client(token) as c:
            fn = _push_gitlab if link["host"] == "gitlab.com" else _push_github
            commit = fn(c, link, mine, ch, msg)
        link.update(commit=commit, conflicts=[])
        for p in gone:
            link["files"].pop(p, None)
        for p in up:
            link["files"][p] = blob(mine[p])
        _save(d)
    web = f"https://{link['host']}/{link['path']}/" + ("-/commit/" if link["host"] == "gitlab.com" else "commit/") + commit
    return {"ok": True, "changed": True, "commit": commit[:8], "files": len(up), "deleted": len(gone), "url": web}


MOVED = "the repo has newer commits than your last pull: click ⤓ Pull first, then push"


def _push_gitlab(c: httpx.Client, link: dict, mine: dict, ch: dict, msg: str) -> str:
    r = c.get(f"{_gl(link)}/repository/branches/{quote(link['branch'], safe='')}")
    if r.status_code == 200:
        if r.json()["commit"]["id"] != link.get("commit"):
            raise RepoError(MOVED)
    elif r.status_code == 404:
        p = c.get(_gl(link))
        if p.status_code != 200:
            raise _err(p, "repo", True)
        if not p.json().get("empty_repo"):
            raise RepoError(f"branch {link['branch']} is not in this repo")
    else:
        raise _err(r, "branch", True)
    acts = [{"action": a, "file_path": p, "encoding": "base64", "content": base64.b64encode(mine[p]).decode()}
            for a, ps in (("create", ch["new"]), ("update", ch["changed"])) for p in ps]
    acts += [{"action": "delete", "file_path": p} for p in ch["deleted"]]
    r = c.post(f"{_gl(link)}/repository/commits", json={"branch": link["branch"], "commit_message": msg, "actions": acts})
    if r.status_code != 201:
        raise _err(r, "push", True)
    return r.json()["id"]


def _push_github(c: httpx.Client, link: dict, mine: dict, ch: dict, msg: str) -> str:
    api, b = _gh(link), quote(link["branch"])

    def ok(r, what, *codes):
        if r.status_code not in codes:
            raise _err(r, what, True)
        return r.json()
    r = c.get(f"{api}/git/ref/heads/{b}")
    if r.status_code in (404, 409):
        ok(c.get(api), "repo", 200)
        if c.get(f"{api}/commits?per_page=1").status_code == 200:
            raise RepoError(f"branch {link['branch']} is not in this repo")
        ok(c.put(f"{api}/contents/.gitignore", json={         # an empty repo needs one file before it takes a commit
            "message": "Start", "branch": link["branch"],
            "content": base64.b64encode(mine.get(".gitignore", b".terraform/\n*.tfstate*\n*.retry\n")).decode()}), "first commit", 201)
        r = c.get(f"{api}/git/ref/heads/{b}")
        head = ok(r, "branch", 200)["object"]["sha"]
    else:
        head = ok(r, "branch", 200)["object"]["sha"]
        if head != link.get("commit"):
            raise RepoError(MOVED)
    tree = ok(c.get(f"{api}/git/commits/{head}"), "commit", 200)["tree"]["sha"]
    entries = []
    for p in ch["new"] + ch["changed"]:
        e = {"path": p, "mode": "100644", "type": "blob"}
        try:
            e["content"] = mine[p].decode("utf-8")
        except UnicodeDecodeError:
            e["sha"] = ok(c.post(f"{api}/git/blobs", json={"content": base64.b64encode(mine[p]).decode(), "encoding": "base64"}), "file", 201)["sha"]
        entries.append(e)
    entries += [{"path": p, "mode": "100644", "type": "blob", "sha": None} for p in ch["deleted"]]
    t = ok(c.post(f"{api}/git/trees", json={"base_tree": tree, "tree": entries}), "files", 201)["sha"]
    new = ok(c.post(f"{api}/git/commits", json={"message": msg, "tree": t, "parents": [head]}), "commit", 201)["sha"]
    r = c.patch(f"{api}/git/refs/heads/{b}", json={"sha": new})       # refused by GitHub if someone pushed meanwhile
    if r.status_code == 422:
        raise RepoError(MOVED)
    ok(r, "branch", 200)
    return new
