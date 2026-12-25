"""1.84.0: what the editors need from the server to help while you type (static/hitech-smart.js).

python()     Jedi: suggestions, the parameters of a call, help on a name, where it is defined, and two checks ruff does
             not make: a module that is not installed, and a name that a module does not have. The code is only read:
             nothing in it runs, and nothing is imported from the user's files.
ansible()    the names in a project: variables (host_vars, group_vars, vars, defaults, register, set_fact), hosts, groups, files
terraform()  the names in a folder of a project: variables, locals, resources, data sources, modules, outputs
"""
from __future__ import annotations

import ast
import importlib.util
import re
import shutil
import sys
import tempfile
import threading
from pathlib import Path

import yaml

from tools import ansible_mgr as _ans
from tools import terraform_mgr as _tf

_LOCK = threading.Lock()                                       # Jedi keeps caches: one question at a time
MAX_TEXT, MAX_FILES = 300_000, 60
_SECRET = re.compile(r"pass|secret|token|key|credential", re.I)


# ----------------------------------------------------------------- Python

def _jedi():
    import jedi
    jedi.settings.auto_import_modules = []                     # never import anything to look inside it
    jedi.settings.call_signatures_validity = 0.5
    return jedi


def _short(doc: str, n: int = 900) -> str:
    doc = (doc or "").strip()
    return doc if len(doc) <= n else doc[:n].rsplit("\n", 1)[0] + "\n…"


def _param(p: str) -> str:
    """"headers: _t.HeadersType=None" -> "headers=None": the long type names of a library only confuse here"""
    m = re.match(r"(\*{0,2}\w+)\s*:\s*(.+?)(=[^=]*)?$", p, re.S)
    return p if not m or re.fullmatch(r"[\w\[\], |]{1,24}", m.group(2)) else m.group(1) + (m.group(3) or "")


def _doc(n) -> str:
    doc = n.docstring()
    sig = n.get_signatures() if "(" in doc.split("\n")[0] else []
    return f"{n.name}({', '.join(_param(p.to_string()) for p in sig[0].params)})\n\n" + (n.docstring(raw=True) or "") if sig else doc


def python(files: list, name: str, line: int, col: int, what: str, item: str = "") -> dict:
    """files: [{name, content}] of the Python page; line from 1, col from 0."""
    try:
        jedi = _jedi()
    except ImportError:
        return {"ok": False, "error": "jedi is not installed (pip install -r requirements.txt)"}
    files = [(Path(f["name"]).name, f["content"][:MAX_TEXT]) for f in files[:MAX_FILES]]
    code = next((c for n, c in files if n == name), "")
    lines = code.split("\n")
    line = max(1, min(line, len(lines)))
    col = max(0, min(col, len(lines[line - 1])))
    tmp = Path(tempfile.mkdtemp(prefix="smart_"))
    try:
        for n, c in files:
            if n.endswith(".py") and re.fullmatch(r"[\w.-]+", n):
                (tmp / n).write_text(c, encoding="utf-8")
        with _LOCK:
            s = jedi.Script(code, path=tmp / name, project=jedi.Project(tmp, sys_path=[p for p in sys.path if p] + [str(tmp)], smart_sys_path=False),
                            environment=jedi.api.environment.InterpreterEnvironment())
            if what == "complete":
                out = []
                word = re.search(r"\w*$", lines[line - 1][:col]).group(0).lower()
                found = s.complete(line, col)                    # names that start with the word, then names that have its letters in order
                if word:
                    first = {c.name for c in found}
                    found = list(found) + [c for c in s.complete(line, col, fuzzy=True) if c.name not in first and c.name[:1].lower() == word[0]]
                for c in found:
                    if c.name.startswith("__") and not lines[line - 1][:col].endswith("_"):
                        continue
                    if c.name.startswith("_") and "_" not in lines[line - 1][max(0, col - 1):col]:
                        continue
                    out.append({"n": c.name_with_symbols, "t": c.type, "d": "" if c.type == "keyword" else c.description[:90]})
                    if len(out) >= 200:
                        break
                return {"ok": True, "items": out}
            if what == "doc":                                  # help on one suggestion
                for c in s.complete(line, col):
                    if c.name_with_symbols == item or c.name == item:
                        return {"ok": True, "doc": _short(_doc(c))}
                return {"ok": True, "doc": ""}
            if what == "signature":
                out = [{"label": g.name + "(", "params": [_param(p.to_string()) for p in g.params], "index": g.index, "doc": _short(g.docstring(raw=True), 260)}
                       for g in s.get_signatures(line, col)[:3]]
                return {"ok": True, "signatures": out}
            if what == "hover":
                names = s.help(line, col) or s.infer(line, col)
                if not names:
                    return {"ok": True, "doc": ""}
                n = names[0]
                kind = ""
                if n.type in ("statement", "param", "instance"):
                    got = s.infer(line, col)
                    kind = ", ".join(sorted({g.name for g in got}))[:80]
                return {"ok": True, "doc": _short(_doc(n)), "d": (n.description or n.name)[:160], "kind": kind or n.type}
            if what == "goto":
                for n in s.goto(line, col, follow_imports=True, follow_builtin_imports=False):
                    p = Path(n.module_path) if n.module_path else None
                    if p and p.parent == tmp and n.line:
                        return {"ok": True, "file": p.name, "line": n.line, "col": n.column}
                return {"ok": True, "file": ""}
        return {"ok": False, "error": "unknown question"}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def python_checks(files: list) -> list:
    """Imports that are not there, and module.name that the module does not have."""
    names = {Path(f["name"]).stem for f in files if f["name"].endswith(".py")}
    issues = []

    def there(mod: str) -> bool:
        top = mod.split(".")[0]
        if top in names or top in sys.stdlib_module_names:
            return True
        try:
            return importlib.util.find_spec(top) is not None
        except (ImportError, ValueError):
            return False
    for f in files:
        if not f["name"].endswith(".py"):
            continue
        try:
            tree = ast.parse(f["content"])
        except (SyntaxError, ValueError):
            continue
        own, lib, guarded = {}, {}, set()
        stored = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)} | {n.arg for n in ast.walk(tree) if isinstance(n, ast.arg)}
        for n in ast.walk(tree):
            if isinstance(n, ast.Try):                          # try: import x / except ImportError: on purpose
                guarded.update(id(k) for b in n.body for k in ast.walk(b))
        for n in ast.walk(tree):
            mods = [(a.name, a.asname or a.name.split(".")[0]) for a in n.names] if isinstance(n, ast.Import) else \
                [(n.module, None)] if isinstance(n, ast.ImportFrom) and n.module and not n.level else []
            for mod, alias in mods:
                if not there(mod) and id(n) not in guarded:
                    issues.append({"file": f["name"], "line": n.lineno, "col": n.col_offset + 1, "code": "import",
                                   "message": f"No module named '{mod}' here", "end": n.end_col_offset + 1})
                    line = f["content"].split("\n")[n.lineno - 1]
                    at = line.find(mod, n.col_offset) if line.isascii() else -1
                    if at >= 0 and "." not in mod:              # mark the name itself, so that it can be corrected
                        issues[-1].update(col=at + 1, end=at + 1 + len(mod), have=sorted(CHECKED | names | {"ncclient", "paramiko", "xml"}))
                elif alias and mod.split(".")[0] in names:
                    own[alias] = mod.split(".")[0]
                elif alias and mod in CHECKED:
                    lib[alias] = mod
            if isinstance(n, ast.ImportFrom) and n.module in names:
                have = _top_names(files, n.module)
                for a in n.names:
                    if have is not None and a.name != "*" and a.name not in have:
                        issues.append({"file": f["name"], "line": a.lineno, "col": a.col_offset + 1, "end": a.end_col_offset + 1, "code": "name",
                                       "message": f"{n.module}.py has no '{a.name}'", "have": sorted(have)})
        for n in ast.walk(tree):
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id in own:
                have = _top_names(files, own[n.value.id])
                if have is not None and n.attr not in have and not n.attr.startswith("__"):
                    issues.append({"file": f["name"], "line": n.end_lineno, "col": n.end_col_offset - len(n.attr) + 1, "end": n.end_col_offset + 1,
                                   "code": "name", "message": f"{own[n.value.id]}.py has no '{n.attr}'", "have": sorted(have)})
            elif isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Load) and isinstance(n.value, ast.Name) and n.value.id in lib and n.value.id not in stored:
                mod = lib[n.value.id]
                have = _module_names(mod)
                try:
                    if have and n.attr not in have and not importlib.util.find_spec(f"{mod}.{n.attr}"):
                        raise ImportError
                except ImportError:
                    issues.append({"file": f["name"], "line": n.end_lineno, "col": n.end_col_offset - len(n.attr) + 1, "end": n.end_col_offset + 1,
                                   "code": "name", "message": f"{mod} has no '{n.attr}'", "have": sorted(x for x in have if not x.startswith("_"))})
    return issues


# modules whose names are checked (json.dmps): only these are ever loaded, never one of the user's
CHECKED = {"json", "os", "re", "sys", "time", "datetime", "csv", "base64", "random", "math", "subprocess", "ipaddress", "logging", "pathlib",
           "string", "collections", "itertools", "functools", "getpass", "socket", "copy", "argparse", "uuid", "hashlib", "pprint",
           "requests", "yaml", "netmiko", "xmltodict", "jinja2"}


def _module_names(mod: str):
    if mod not in CHECKED:
        return None
    try:
        return set(dir(importlib.import_module(mod)))
    except Exception:
        return None


def py_names(src: str) -> set:
    """every name a file makes: variables, functions, classes, parameters, imports"""
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError):
        return set()
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(n.name)
        elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            out.add(n.id)
        elif isinstance(n, ast.arg):
            out.add(n.arg)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            out.update((a.asname or a.name).split(".")[0] for a in n.names)
    return out


def _top_names(files: list, mod: str):
    src = next((f["content"] for f in files if f["name"] == mod + ".py"), None)
    try:
        tree = ast.parse(src or "")
    except (SyntaxError, ValueError):
        return None
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(n.name)
        elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            out.add(n.id)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            if any(a.name == "*" for a in n.names):
                return None
            out.update((a.asname or a.name).split(".")[0] for a in n.names)
    return out


# ----------------------------------------------------------------- Ansible

class _Any(yaml.SafeLoader):
    """Reads the names only: !vault and other tags are not errors."""


_Any.add_multi_constructor("!", lambda ld, suffix, node: None)


def _load(p: Path):
    try:
        if p.stat().st_size > MAX_TEXT:
            return None
        text = p.read_text(encoding="utf-8", errors="replace")
        if text.startswith("$ANSIBLE_VAULT"):
            return None
        return yaml.load(text, Loader=_Any)                     # noqa: S506  a SafeLoader
    except Exception:
        return None


def _var(out: dict, name, value, src: str) -> None:
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_]\w*", name):
        return
    v = out.setdefault(name, {"src": [], "keys": []})
    if src not in v["src"] and len(v["src"]) < 6:
        v["src"].append(src)
    one = value[0] if isinstance(value, list) and value else value
    if isinstance(one, dict):
        v["keys"] = sorted(set(v["keys"]) | {str(k) for k in one})[:60]
        v["list"] = isinstance(value, list)
    elif not _SECRET.search(name) and value is not None and "v" not in v:
        v["v"] = str(value)[:60]


def _inventory(data, out: dict, src: str) -> None:
    def group(name, g):
        if name:
            out["groups"].add(str(name))
        if not isinstance(g, dict):
            return
        for h, hv in (g.get("hosts") or {}).items() if isinstance(g.get("hosts"), dict) else []:
            out["hosts"].add(str(h))
            for k, v in (hv or {}).items() if isinstance(hv, dict) else []:
                _var(out["vars"], k, v, src)
        for k, v in (g.get("vars") or {}).items() if isinstance(g.get("vars"), dict) else []:
            _var(out["vars"], k, v, src)
        for c, cv in (g.get("children") or {}).items() if isinstance(g.get("children"), dict) else []:
            group(c, cv)
    if isinstance(data, dict):
        for name, g in data.items():
            group(name, g)


def _ini(p: Path, out: dict, src: str) -> None:
    sec, kind = "", ""
    for ln in p.read_text(encoding="utf-8", errors="replace").splitlines()[:3000]:
        ln = ln.split("#")[0].split(";")[0].strip()
        m = re.fullmatch(r"\[([^\]:]+)(?::(\w+))?\]", ln)
        if m:
            sec, kind = m.group(1), m.group(2) or ""
            out["groups"].add(sec)
        elif ln and kind == "vars":
            k, _, v = ln.partition("=")
            _var(out["vars"], k.strip(), v.strip(), src)
        elif ln and kind == "children":
            out["groups"].add(ln)
        elif ln:
            parts = ln.split()
            out["hosts"].add(parts[0])
            for kv in parts[1:]:
                k, _, v = kv.partition("=")
                _var(out["vars"], k, v, src)


def _play_names(node, out: dict, src: str, depth: int = 0) -> None:
    """register:, set_fact:, vars: ... anywhere in a playbook or a task file."""
    if depth > 12:
        return
    if isinstance(node, list):
        for x in node:
            _play_names(x, out, src, depth + 1)
    elif isinstance(node, dict):
        mod = next((k for k in node if isinstance(k, str) and ("." in k or k in ("uri", "debug", "command", "shell", "stat", "setup"))), "")
        for k, v in node.items():
            if k == "register" and isinstance(v, str):
                _var(out["vars"], v, None, src)
                if v in out["vars"]:
                    out["vars"][v]["mod"] = mod
            elif k in ("vars", "set_fact", "ansible.builtin.set_fact", "module_args") and isinstance(v, dict):
                for a, b in v.items():
                    _var(out["vars"], a, b, src)
            elif k in ("loop_var", "index_var") and isinstance(v, str):
                _var(out["vars"], v, None, src)
            elif k == "vars_prompt" and isinstance(v, list):
                for a in v:
                    _var(out["vars"], (a or {}).get("name"), None, src)
            elif k in ("include_vars", "ansible.builtin.include_vars") and not isinstance(v, str):
                out["open"] = True
            if isinstance(v, (dict, list)):
                _play_names(v, out, src, depth + 1)


def ansible(project: str) -> dict:
    base = _ans._existing_project(project)
    out = {"vars": {}, "hosts": set(), "groups": {"all", "ungrouped"}, "files": [], "roles": [], "open": False}
    n = 0
    for p in sorted(base.rglob("*")):
        rel = p.relative_to(base).as_posix()
        if p.is_symlink() or not p.is_file() or any(s.startswith(".") for s in rel.split("/")):
            continue
        n += 1
        if n > 1500:
            break
        out["files"].append(rel)
        segs, low = rel.split("/"), rel.lower()
        yml = low.endswith((".yml", ".yaml"))
        kind = next((s for s in ("host_vars", "group_vars") if s in segs[:-1]), "")
        if kind and (yml or "." not in segs[-1]):
            if kind == "host_vars":
                i = segs.index("host_vars")
                out.setdefault("hv", []).append([rel, segs[i + 1] if len(segs) > i + 2 else re.sub(r"\.ya?ml$", "", segs[-1])])
            data = _load(p)
        elif yml:
            data = _load(p)
            if isinstance(data, list):
                _play_names(data, out, rel)
                continue
            if not isinstance(data, dict):
                continue
            if re.search(r"(^|/)(inventor[^/]*|hosts[^/]*)(/|\.ya?ml$)", low) or \
                    any(isinstance(v, dict) and {"hosts", "children"} & set(v) for v in data.values()):
                _inventory(data, out, rel)
                continue
        elif re.search(r"(^|/)(hosts|inventory)[^/]*$", low) and not re.search(r"\.(j2|py|json|md)$", low):
            try:
                _ini(p, out, rel)
            except OSError:
                pass
            continue
        else:
            continue
        for k, v in (data or {}).items() if isinstance(data, dict) else []:
            _var(out["vars"], k, v, rel)
    out["roles"] = sorted({f.split("/")[1] for f in out["files"] if f.startswith("roles/") and f.count("/") > 1})
    out["hosts"], out["groups"] = sorted(out["hosts"])[:500], sorted(out["groups"])[:300]
    return {"ok": True, **out}


# ----------------------------------------------------------------- Terraform

_BLOCK = re.compile(r'^\s*(variable|resource|data|module|output|provider)\s+"([^"]+)"(?:\s+"([^"]+)")?\s*\{', re.M)


def terraform(project: str, folder: str = "") -> dict:
    base = _tf.existing_project(project)
    d = _tf.safe_path(project, folder) if folder else base
    out = {"var": {}, "local": {}, "res": {}, "data": {}, "module": {}, "output": {}, "used": []}
    used = set()
    for p in sorted(d.glob("*.tf"))[:200]:
        if p.is_symlink() or p.stat().st_size > MAX_TEXT:
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        text = re.sub(r"/\*.*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group(0)), text, flags=re.S)
        text = re.sub(r"^\s*(#|//).*$", "", text, flags=re.M)
        line = lambda i: text.count("\n", 0, i) + 1
        for m in _BLOCK.finditer(text):
            kind, a, b = m.groups()
            at = {"file": p.name, "line": line(m.start(1))}
            if kind == "variable":
                body = text[m.end():m.end() + 1500].split("\n}")[0]
                desc = re.search(r'^\s*description\s*=\s*"([^"]*)"', body, re.M)
                typ = re.search(r"^\s*type\s*=\s*(\S.*)$", body, re.M)
                out["var"][a] = {**at, "s": desc.group(1)[:160] if desc else "", "t": typ.group(1)[:60] if typ else ""}
            elif kind in ("module", "output"):
                out[kind][a] = at
            elif b and kind in ("resource", "data"):
                out["res" if kind == "resource" else "data"][f"{a}.{b}"] = at
        for m in re.finditer(r"^\s*locals\s*\{", text, re.M):
            depth, i, start = 1, m.end(), m.end()
            while i < len(text) and depth:
                depth += {"{": 1, "[": 1, "(": 1, "}": -1, "]": -1, ")": -1}.get(text[i], 0)
                i += 1
            level, pos = 0, start
            for ln in text[start:i - 1].split("\n"):
                k = re.match(r"\s*([A-Za-z_][\w-]*)\s*=", ln)
                if k and level == 0:
                    out["local"][k.group(1)] = {"file": p.name, "line": line(pos + k.start(1))}
                level += sum(ln.count(c) for c in "{[(") - sum(ln.count(c) for c in "}])")
                pos += len(ln) + 1
        used.update(re.findall(r"\bvar\.([A-Za-z_][\w-]*)", text))
    out["used"] = sorted(used)
    return {"ok": True, **out}
