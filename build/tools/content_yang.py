"""1.94.0: the YANG page as one content repo (used by content_repos.py). All four tabs in it:

    Repo                          models/<repository>/<module>.yang   and   sets/<set>.json
    YANG collections (left)       saved/<top folder>.json   (what 💾 Save keeps: an RPC, endpoints, a module)
    RESTCONF-YANG, NETCONF-YANG   restconf-yang.json, netconf-yang.json   (their saved requests)

Paths used for the merge: 'Repo <repository>/<file>.yang', 'YANG sets/<set>', 'RESTCONF-YANG/<method> <uri>', 'NETCONF-YANG/…',
'Saved <top folder>/<path in it>'."""
from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

from tools import content_repos as _c
from tools import yang_store as _yang
from tools.project_repo import RepoError, blob

MODELS, SAVED, SETS, APIS = "Repo ", "Saved ", "YANG sets", {"restconf": "RESTCONF-YANG", "netconf": "NETCONF-YANG"}


def _yp(p: str) -> str:                                     # path in the saved tree <-> path here
    return SAVED + p.replace(_c.SEP, "/", 1)


def _tp(p: str) -> str:
    return p[len(SAVED):].replace("/", _c.SEP, 1)


def _bare(a: dict) -> dict:
    return {k: v for k, v in a.items() if k not in ("id", "created")}


def _keys(items: list) -> dict:
    out: dict = {}
    for a in items:
        if a.get("kind") in APIS:
            p, n = f"{APIS[a['kind']]}/{a.get('method') or a.get('operation') or ''} {a.get('uri') or a.get('note') or ''}", 1
            while (p if n == 1 else f"{p}#{n}") in out:
                n += 1
            out[p if n == 1 else f"{p}#{n}"] = a
    return out


def _hashes() -> dict:
    """{repository: {file: hash}}. Kept while the module list of a repository is unchanged: on the public site reading
    hundreds of files takes long."""
    f = _c.STATE_DIR / "yang-hashes.json"
    try:
        old = json.loads(f.read_text(encoding="utf-8"))
    except Exception:
        old = {}
    new = {}
    for r in _yang.list_repos():
        d = _yang.repo_dir(r["name"])
        meta = d / "_meta.json"
        sig = str(meta.stat().st_mtime_ns) if meta.exists() else ""
        if sig and (old.get(r["name"]) or [""])[0] == sig:
            new[r["name"]] = old[r["name"]]
            continue

        def one(name, d=d):
            try:
                return name, blob((d / name).read_bytes())
            except OSError:
                return name, ""
        with ThreadPoolExecutor(24) as ex:
            new[r["name"]] = [sig, {n: h for n, h in ex.map(one, [m["file"] for m in r["modules"]]) if h}]
    if new != old:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(new), encoding="utf-8")
        os.replace(tmp, f)
    return {k: v[1] for k, v in new.items()}


class YangSide:
    def __init__(self):
        self.envs: dict = {}
        self.sets = {v["name"]: {k: x for k, x in v.items() if k != "name"} for v in _yang.list_sets()}
        self.apis = _yang.list_apis()
        self.rec = _keys(self.apis)
        self.have = {f"{MODELS}{r}/{f}": h for r, m in _hashes().items() for f, h in m.items()}
        self.have.update({f"{SETS}/{n}": _c._h(v) for n, v in self.sets.items()})
        self.have.update({p: _c._h(_bare(a)) for p, a in self.rec.items()})
        self.tree = _c._TreeSide("yang")
        self.have.update({_yp(p): h for p, h in self.tree.have.items()})
        self.write, self.gone, self.other = {}, [], False

    def upstream(self, files: dict) -> dict:
        self.up, u = {}, {_yp(p): h for p, h in self.tree.upstream({k: v for k, v in files.items() if k.startswith("saved/")}).items()}
        for rel, b in files.items():
            seg = rel.split("/")
            if len(seg) == 3 and seg[0] == "models" and rel.endswith(".yang") and all(x == _yang._safe(x) for x in seg[1:]):
                p = f"{MODELS}{seg[1]}/{seg[2]}"
                self.up[p] = b.decode("utf-8", "replace").encode()
                u[p] = blob(self.up[p])
                continue
            try:
                d = json.loads(b.decode("utf-8")) if rel.endswith(".json") else None
            except ValueError:
                continue
            if len(seg) == 2 and seg[0] == "sets" and isinstance(d, dict) and isinstance(d.get("modules"), list) and d.get("repo"):
                n = _yang._safe(str(d.get("name") or seg[1][:-5]))
                self.up[f"{SETS}/{n}"] = {"repo": _yang._safe(str(d["repo"])), "modules": sorted({str(m) for m in d["modules"]})}
            elif rel in ("restconf-yang.json", "netconf-yang.json") and isinstance(d, dict):
                self.up.update(_keys([_bare(x) for x in d.get("items") or [] if isinstance(x, dict)
                                      and x.get("kind") == rel.split("-")[0]]))
        u.update({p: _c._h(x) for p, x in self.up.items() if p not in u})
        return u

    def same(self, p: str) -> bool:
        if p.startswith(SAVED):
            return self.tree.same(_tp(p))
        x = self.up[p]
        if p in self.rec:
            return _c._norm(_bare(self.rec[p])) == _c._norm(x)
        return self.have.get(p) == (blob(x) if isinstance(x, bytes) else _c._h(x))

    def put(self, p: str) -> str:
        if p.startswith(SAVED):
            self.have[p] = self.tree.put(_tp(p))
            return self.have[p]
        top, _, name = p.partition("/")
        x = self.up[p]
        if isinstance(x, bytes):
            self.write[p], self.have[p] = x, blob(x)
            return self.have[p]
        self.other = True
        if top == SETS:
            self.sets[name] = x
        elif p in self.rec:
            a = self.rec[p]
            for k in _bare(a):
                del a[k]
            a.update(x)
        else:
            a = {"id": max([i.get("id", 0) for i in self.apis], default=0) + 1, "created": int(time.time()), **x}
            self.apis.append(a)
            self.rec[p] = a
        self.have[p] = _c._h(x)
        return self.have[p]

    def drop(self, p: str) -> None:
        top, _, name = p.partition("/")
        self.have.pop(p, None)
        if p.startswith(SAVED):
            self.tree.drop(_tp(p))
        elif p in self.rec:
            a = self.rec.pop(p)
            self.apis = [i for i in self.apis if i is not a]
            self.other = True
        elif top == SETS:
            self.sets.pop(name, None)
            self.other = True
        else:
            self.gone.append(p)

    def finish(self) -> None:
        repos: dict = {}
        for p, b in self.write.items():
            repo, _, f = p[len(MODELS):].partition("/")
            repos.setdefault(repo, ({}, []))[0][f] = b
        for p in self.gone:
            repo, _, f = p[len(MODELS):].partition("/")
            repos.setdefault(repo, ({}, []))[1].append(f)
        for name in repos:
            if _yang.job_status(name):
                raise RepoError(f"an import into {name} is running; wait until it ends")
        for name, (new, gone) in repos.items():
            d = _yang.repo_dir(name)
            if gone:
                with ThreadPoolExecutor(16) as ex:
                    list(ex.map(lambda f: (d / f).unlink(missing_ok=True), gone))
                _yang._forget_usage()
            if new:
                _yang.create_repo(name)
            meta = _yang._read_meta(name)                    # files that are written again leave the list first
            meta["modules"] = [m for m in meta.get("modules") or [] if m["file"] not in new and m["file"] not in gone]
            if not new and not meta["modules"]:
                _yang.delete_repo(name)
                continue
            _yang._write_meta(name, meta)
            if new:
                r = _yang.add_modules_bulk(name, [(f, b.decode("utf-8")) for f, b in sorted(new.items())])
                if r["failed"]:
                    raise RepoError("YANG models not copied: " + str(r["failed"][0].get("error")))
        self.tree.finish()
        if self.other:
            _yang._write_sets(self.sets)
            _yang._write_apis(self.apis)

    def tops(self) -> list:
        return [SAVED + t for t in self.tree.tops()] + [MODELS + r["name"] for r in _yang.list_repos()] + ([SETS] if self.sets else []) + \
            [t for k, t in APIS.items() if any(a.get("kind") == k for a in self.apis)]

    def files(self, tops: list) -> dict:
        """What a push of the ticked parts writes."""
        out = {"saved/" + f: b for f, b in _c._build_tree_files("yang", [t[len(SAVED):] for t in tops if t.startswith(SAVED)], {}, False, {}).items()}
        for t in tops:
            if t.startswith(MODELS):
                r = t[len(MODELS):]
                d, names = _yang.repo_dir(r), [p.split("/", 1)[1] for p in self.have if p.split("/", 1)[0] == t]
                with ThreadPoolExecutor(24) as ex:
                    out.update(zip([f"models/{r}/{n}" for n in names], ex.map(lambda n, d=d: (d / n).read_bytes(), names)))
            elif t == SETS:
                out.update({f"sets/{_c._safe(n)}.json": _c._dump({"name": n, **v}) for n, v in self.sets.items()})
            for k, x in APIS.items():
                if x == t:
                    out[f"{k}-yang.json"] = _c._dump({"items": [_c.clean(_bare(a)) for a in self.apis if a.get("kind") == k]})
        return out

    @staticmethod
    def parts(files: dict) -> dict:
        """{file of the repo: the part it belongs to}"""
        out = {f: SAVED + t for f, t in _c.parse_files({k: v for k, v in files.items() if k.startswith("saved/")})[2].items()}
        for rel in files:
            seg = rel.split("/")
            if seg[0] == "models" and len(seg) == 3:
                out[rel] = MODELS + seg[1]
            elif seg[0] == "sets" and len(seg) == 2:
                out[rel] = SETS
            elif rel.endswith("-yang.json") and rel[:-len("-yang.json")] in APIS:
                out[rel] = APIS[rel[:-len("-yang.json")]]
        return out
