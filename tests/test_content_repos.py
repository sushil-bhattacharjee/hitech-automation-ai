"""The hiTech007 content repos, against a small fake GitLab (no network)."""
import base64, hashlib, io, json, sys, tarfile
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "build"))
from tools import ansible_mgr, content_repos as C, project_repo as P, restconf_store as S, restconf_tree as T, terraform_mgr


class GitLab:
    def __init__(self):
        self.repos, self.n, self.archives, self.limit = {}, 0, 0, False

    def commit(self, path, files, gone=()):
        self.n += 1
        r = self.repos.setdefault(path, {"files": {}, "sha": ""})
        r["files"].update({k: v if isinstance(v, bytes) else v.encode() for k, v in files.items()})
        for g in gone:
            r["files"].pop(g)
        r["sha"] = hashlib.sha1(str(self.n).encode()).hexdigest()
        return r["sha"]

    def __call__(self, req):
        u, J = req.url, lambda d, c=200: httpx.Response(c, json=d)
        tok = req.headers.get("authorization", "")
        if u.path == "/api/graphql":
            return J({"data": {"group": {"projects": {"nodes": [
                {"path": p.split("/")[1], "repository": {"tree": {"lastCommit": {"sha": r["sha"]}} if r["sha"] else None}}
                for p, r in self.repos.items() if p.startswith("software-ai/")]}}}})
        if u.path == "/api/v4/user":
            return J({"username": "student"})
        raw = u.raw_path.decode().split("?")[0].split("/projects/")[1]
        path, _, rest = raw.partition("/")
        path = unquote(path)
        r = self.repos.get(path)
        if r is None:
            return J({"message": "404"}, 404)
        if rest == "":
            return J({"empty_repo": not r["sha"], "import_status": "finished"})
        if rest.startswith("repository/branches/"):
            return J({"commit": {"id": r["sha"], "title": "from the other place", "author_name": "me", "created_at": "2026-12-31T01:00:00Z"}}) if r["sha"] else J({}, 404)
        if rest.startswith("repository/archive"):
            self.archives += 1
            if u.params["sha"] == "main" and r.get("cached"):         # like gitlab.com: by branch name you get an old copy
                r = r["cached"]
            if self.limit:
                return J({"message": "too many"}, 429)
            b = io.BytesIO()
            with tarfile.open(fileobj=b, mode="w:gz", format=tarfile.PAX_FORMAT, pax_headers={"comment": r["sha"]}) as t:
                for k, v in r["files"].items():
                    i = tarfile.TarInfo("x-main/" + k); i.size = len(v); t.addfile(i, io.BytesIO(v))
            return httpx.Response(200, content=b.getvalue())
        if rest == "fork":
            if tok != "Bearer good": return J({}, 401)
            new = "student/" + path.split("/")[1]
            if new in self.repos: return J({}, 409)
            self.repos[new] = {"files": dict(r["files"]), "sha": r["sha"]}
            return J({"path_with_namespace": new}, 201)
        if rest == "repository/commits" and req.method == "POST":
            if tok != "Bearer good": return J({}, 401)
            d, f = json.loads(req.content), r["files"]
            for a in d["actions"]:
                assert (a["action"] == "create") == (a["file_path"] not in f), a["file_path"]
                if a["action"] == "delete": f.pop(a["file_path"])
                else: f[a["file_path"]] = base64.b64decode(a["content"])
            return J({"id": self.commit(path, {})}, 201)
        return J({"message": rest}, 500)


@pytest.fixture
def gl(monkeypatch, tmp_path):
    g = GitLab()
    monkeypatch.setattr(P, "_client", lambda token: httpx.Client(
        headers={"Authorization": f"Bearer {token}"} if token else {}, transport=httpx.MockTransport(g)))
    g.user = lambda name: _user(monkeypatch, tmp_path / name)
    g.user("student")
    return g


def _user(mp, d):
    """Everything this process keeps belongs to one user: switch the user."""
    d.mkdir(exist_ok=True)
    mp.setattr(C, "FILE", d / "content_repos.json"); mp.setattr(C, "OLD", d / "git_remote.json")
    mp.setattr(T, "BASE_DIR", d); mp.setattr(T, "TREE_PATH", d / "restconf_tree.json")
    mp.setattr(T, "_migrate_from_flat", T._empty_tree); mp.setattr(T, "_migrate_xpath_queries", lambda: T._empty_tree("xpath"))
    for m in (ansible_mgr, terraform_mgr):
        x = d / m.__name__.split(".")[-1]; mp.setattr(m, "PROJECTS", x / "projects")
        for a in ("COLL_DIR", "RUNS_DIR"):
            if hasattr(m, a): mp.setattr(m, a, x / a)
        (x / "projects").mkdir(parents=True, exist_ok=True)
    from tools import yang_store as Y
    mp.setattr(Y, "YANG_DIR", d / "yang"); mp.setattr(Y, "REPOS_DIR", d / "yang" / "repos"); mp.setattr(C, "STATE_DIR", d); Y._forget_usage(); C._FAILED.clear()
    envs = {}
    mp.setattr(S, "list_environments", lambda: list(envs))
    mp.setattr(S, "get_environment", lambda n: envs[n])
    mp.setattr(S, "import_environment", lambda e, n: envs.update({n: {"name": n, "vars": {v["key"]: v["value"] for v in e["values"]}}}))
    C._SEEN["at"] = 0.0
    C._HUB.update(at=0.0, heads={}, ok=False); C._OWN_AT.clear()
    return envs


def tick():
    C._HUB["at"] = 0.0; C._OWN_AT.clear()
    return C.check()["changed"]


def col(top, *items):
    return json.dumps({"info": {"name": top}, "item": [
        {"name": n, "request": {"method": "GET", "url": {"raw": u}, "auth": {"type": "noauth"}}} for n, u in items]})


def req(p, scope="restconf"):
    return C._flat(T.load_tree(scope))[p.replace("/", "\t")]["request"]


def names(scope="restconf"):
    return sorted(k.replace("\t", "/") for k in C._flat(T.load_tree(scope)))


def edit(p, **kw):
    t = T.load_tree(); C._flat(t)[p.replace("/", "\t")]["request"].update(kw); T.save_tree(t)


def delete(p):
    s = C._TreeSide("restconf"); s.drop(p.replace("/", "\t")); s.finish()


HUB = "software-ai/restconf"
CURL = "curl -k -u me:" + "%s https://h"


def test_nothing_there_is_quiet(gl):
    gl.repos[HUB] = {"files": {}, "sha": ""}
    assert tick() == {} and gl.archives == 0 and not C.status("restconf")["last"]["error"]


def test_arrives_by_itself_and_follows(gl):
    gl.commit(HUB, {"collections/ios.json": col("iosxe", ("a", "https://{{host}}/a"), ("b", "https://{{host}}/b"))})
    r = tick()
    assert r["restconf"]["added"] == 2 and names() == ["iosxe/a", "iosxe/b"]
    assert tick() == {} and gl.archives == 1                 # nothing moved: nothing downloaded
    edit("iosxe/b", uri="mine")
    gl.commit(HUB, {"collections/ios.json": col("iosxe", ("a", "https://new/a"), ("b", "https://new/b"), ("c", "https://new/c"))})
    r = tick()["restconf"]
    assert (r["added"], r["updated"], r["conflicts"]) == (1, 1, 1)
    assert req("iosxe/a")["uri"] == "https://new/a" and req("iosxe/b")["uri"] == "mine"
    assert C.status("restconf")["conflicts"] == ["iosxe › b"]
    C.pull("restconf", ["iosxe\tb"])
    assert req("iosxe/b")["uri"] == "https://new/b" and not C.status("restconf")["conflicts"]


def test_keep_mine_until_it_moves_again(gl):
    gl.commit(HUB, {"i.json": col("x", ("a", "1"))}); tick(); edit("x/a", uri="mine")
    gl.commit(HUB, {"i.json": col("x", ("a", "2"))}); tick()
    assert C.keep("restconf")["conflicts"] == []
    gl.commit(HUB, {"i.json": col("x", ("a", "2"), ("b", "2"))}); tick()
    assert C.status("restconf")["conflicts"] == [] and req("x/a")["uri"] == "mine"
    gl.commit(HUB, {"i.json": col("x", ("a", "3"), ("b", "2"))}); tick()
    assert C.status("restconf")["conflicts"] == ["x › a"]


def test_deleted_by_user_stays_deleted_and_can_come_back(gl):
    gl.commit(HUB, {"i.json": col("x", ("a", "1"), ("b", "1"))}); tick(); delete("x/a")
    gl.commit(HUB, {"i.json": col("x", ("a", "2"), ("b", "2"))}); tick()
    assert names() == ["x/b"] and C.status("restconf")["deleted_here"] == 1
    C.pull("restconf", restore=True)
    assert names() == ["x/a", "x/b"] and req("x/a")["uri"] == "2"


def test_gone_upstream(gl):
    gl.commit(HUB, {"i.json": col("x", ("a", "1"), ("b", "1")), "y.json": col("y", ("z", "1"))}); tick(); edit("x/b", uri="mine")
    gl.commit(HUB, {"i.json": col("x")}, gone=["y.json"]); tick()
    assert names() == ["x/b"] and C._TreeSide("restconf").tops() == ["x"]


def test_same_starter_request_is_adopted_not_doubled(gl):
    t = T.load_tree()
    t["root"]["children"] = [{"type": "folder", "name": "x", "children": [{"type": "request", "name": "a", "request": {
        "name": "a", "method": "GET", "uri": "u", "auth_type": "basic", "auth_username": "me", "auth_password": "pw1"}}]}]
    T.save_tree(t)
    native = {"name": "a", "method": "GET", "uri": "u", "auth_type": "basic", "auth_username": "me", "auth_password": "{{password}}"}
    gl.commit(HUB, {"x.json": json.dumps({"name": "x", "items": [{"name": "a", "request": native}]})})
    r = tick()["restconf"]
    assert r["conflicts"] == 0 and names() == ["x/a"] and req("x/a")["auth_password"] == "pw1"


def test_three_repos_share_the_restconf_page(gl):
    gl.commit(HUB, {"i.json": col("iosxe", ("a", "1"))})
    gl.commit("software-ai/cml-api", {"c.json": col("CML", ("labs", "1"))})
    tick()
    assert names() == ["CML/labs", "iosxe/a"]


def test_author_pushes_student_gets_it(gl):
    gl.repos[HUB] = {"files": {}, "sha": ""}
    envs = gl.user("author")
    envs["lab"] = {"name": "lab", "vars": {"host": "10.1.1.1", "password": "S3cret!x"}}
    t = T.load_tree()
    t["root"]["children"] = [{"type": "folder", "name": "iosxe", "children": [
        {"type": "folder", "name": "sub", "children": [{"type": "request", "name": "get", "request": {
            "kind": "https", "name": "get", "method": "GET", "uri": "https://h/x", "headers": {"Authorization": "Basic Zm9vOmJhcg=="},
            "auth_type": "basic", "auth_username": "me", "auth_password": "S3cret!x", "payload": '{"password": "S3cret!x"}'}}]},
        {"type": "request", "name": "curl", "request": {"kind": "curl", "curl": CURL % "S3cret!x"}},
        {"type": "request", "name": "py", "request": {"kind": "python", "code": "print(1)"}}]},
        {"type": "folder", "name": "private", "children": [{"type": "request", "name": "p", "request": {"uri": "p"}}]}]
    T.save_tree(t)
    C.set_repo("restconf", "own", "https://gitlab.com/" + HUB, "", "good")
    cols = {"iosxe": {"info": {"name": "iosxe"}, "item": [
        {"name": "sub", "item": [{"name": "get", "request": {"method": "GET", "url": {"raw": "https://h/x"}}}]},
        {"name": "curl", "request": {"method": "GET", "url": {"raw": "https://h"}}}]}}
    r = C.push("restconf", ["iosxe"], collections=cols, envs=True)
    assert r["ok"] and r["changed"], r
    files = gl.repos[HUB]["files"]
    assert set(files) == {"collections/iosxe.postman_collection.json", "python/iosxe.json", "environments/lab.postman_environment.json", "README.md"}
    assert not any(b"S3cret" in f or b"Zm9v" in f for f in files.values())
    s = C.status("restconf")
    assert [(x["name"], x["new"], x["changed"], x["in_repo"]) for x in s["tops"]] == [("iosxe", 0, 0, True), ("private", 1, 0, False)]
    assert req("iosxe/sub/get")["auth_password"] == "S3cret!x"      # the author keeps his own
    assert tick() == {}
    assert C.push("restconf", ["iosxe"], collections=cols, envs=True) == {"ok": True, "changed": False}

    envs = gl.user("student"); tick()
    assert names() == ["iosxe/curl", "iosxe/py", "iosxe/sub/get"]
    assert req("iosxe/curl")["curl"] == CURL % "{{password}}" and req("iosxe/py")["code"] == "print(1)"
    assert envs["lab"]["vars"] == {"host": "10.1.1.1", "password": ""}
    gl.user("author"); edit("iosxe/py", code="print(2)")
    assert C.status("restconf")["tops"][0]["changed"] == 1
    assert C.push("restconf", ["iosxe"], collections=cols)["files"] == 1
    gl.user("student"); assert tick()["restconf"]["updated"] == 1 and req("iosxe/py")["code"] == "print(2)"


def test_password_in_python_stops_the_push(gl):
    gl.repos["me/r"] = {"files": {}, "sha": ""}
    t = T.load_tree("python"); t["root"]["children"] = [{"type": "folder", "name": "x", "children": [
        {"type": "request", "name": "a", "request": {"kind": "python", "code": 'requests.get(u, auth=("me", "S3cret"))'}}]}]
    T.save_tree(t, "python")
    C.set_repo("python", "own", "https://gitlab.com/me/r", "", "good")
    r = C.push("python", ["x"])
    assert not r["ok"] and r["secrets"] and not gl.repos["me/r"]["files"] and "S3cret" not in json.dumps(r)
    assert C.push("python", ["x"], allow_secrets=True)["ok"]


def test_fork_gets_ours_and_keeps_mine(gl):
    gl.commit(HUB, {"i.json": col("x", ("a", "1"))}); tick()
    with pytest.raises(P.RepoError): C.fork("restconf", "bad")
    s = C.fork("restconf", "good")
    assert s["ok"] and s["mode"] == "both" and s["own"]["url"].endswith("student/restconf") and names() == ["x/a"]
    assert "good" not in json.dumps(s)
    edit("x/a", uri="mine")
    body = json.loads(col("x", ("a", "mine")))
    assert C.push("restconf", ["x"], collections={"x": body})["changed"]
    assert b"mine" in gl.repos["student/restconf"]["files"]["collections/x.postman_collection.json"]
    assert b"mine" not in gl.repos[HUB]["files"]["i.json"]
    gl.commit(HUB, {"n.json": col("new", ("n", "1"))}); tick()
    assert names() == ["new/n", "x/a"] and req("x/a")["uri"] == "mine"


def test_only_mine_takes_ours_out_and_back(gl):
    gl.commit(HUB, {"i.json": col("x", ("a", "1"), ("b", "1"))}); tick(); edit("x/b", uri="mine")
    gl.commit("me/r", {"m.json": col("m", ("q", "1"))})
    s = C.set_repo("restconf", "own", "https://gitlab.com/me/r")
    assert s["ok"] and names() == ["m/q", "x/b"]
    gl.commit(HUB, {"i.json": col("x", ("a", "2"), ("b", "1"))}); tick()
    assert names() == ["m/q", "x/b"]
    C.set_repo("restconf", "both")
    assert names() == ["m/q", "x/a", "x/b"] and req("x/b")["uri"] == "mine"


def test_wrong_address_changes_nothing(gl):
    gl.commit(HUB, {"i.json": col("x", ("a", "1"))}); tick()
    with pytest.raises(P.RepoError): C.set_repo("restconf", "own", "https://gitlab.com/no/where")
    assert C.status("restconf")["mode"] == "default" and names() == ["x/a"]


def test_repo_moved_since_comes_in_before_a_push(gl):
    gl.commit("me/r", {"m.json": col("m", ("q", "1"))})
    C.set_repo("restconf", "both", "https://gitlab.com/me/r", "", "good")
    gl.commit("me/r", {"m.json": col("m", ("q", "1"), ("w", "1"))})
    r = C.push("restconf", ["m"], collections={"m": json.loads(col("m", ("q", "1")))})
    assert not r["ok"] and r["behind"] and r["title"] == "from the other place" and names() == ["m/q"]     # asks, touches nothing
    r = C.push("restconf", ["m"], collections={"m": json.loads(col("m", ("q", "1")))}, pull_first=True)
    assert not r["ok"] and r["again"] and names() == ["m/q", "m/w"]


def test_ansible_projects(gl):
    H = "software-ai/ansible"
    gl.commit(H, {"README.md": "x", "vlan/site.yml": "v1", "vlan/roles/r/tasks/main.yml": "t", "vlan/.git/config": "no", "../x/y": "no"})
    assert tick()["ansible"]["added"] == 2
    base = ansible_mgr.PROJECTS / "vlan"
    assert sorted(p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()) == ["roles/r/tasks/main.yml", "site.yml"]
    (base / "site.yml").write_text("mine"); (base / "own.yml").write_text("own")
    gl.commit(H, {"vlan/site.yml": "v2", "vlan/roles/r/tasks/main.yml": "t2", "bgp/site.yml": "b"})
    r = tick()["ansible"]
    assert (r["added"], r["updated"], r["conflicts"]) == (1, 1, 1) and (base / "site.yml").read_text() == "mine"
    ansible_mgr.delete_project("bgp"); gl.commit(H, {"vlan/new.yml": "n"}); tick()
    assert ansible_mgr.list_projects() == ["vlan"]
    C.pull("ansible", restore=True); assert ansible_mgr.list_projects() == ["bgp", "vlan"]


def test_ansible_same_name_is_left_alone(gl):
    p = ansible_mgr.PROJECTS / "vlan"; p.mkdir(); (p / "site.yml").write_text("my own project")
    gl.commit("software-ai/ansible", {"vlan/site.yml": "v1", "vlan/b.yml": "b"}); tick()
    assert [x.name for x in p.iterdir()] == ["site.yml"] and C.status("ansible")["skipped"] == ["vlan"]
    C.pull("ansible", ["vlan"]); assert (p / "site.yml").read_text() == "v1"


def test_ansible_gitignored_file_is_not_overwritten(gl):
    gl.commit("software-ai/ansible", {"v/.gitignore": "hosts.yml\n", "v/site.yml": "s", "v/hosts.yml": "h1"}); tick()
    f = ansible_mgr.PROJECTS / "v" / "hosts.yml"; f.write_text("my hosts")
    gl.commit("software-ai/ansible", {"v/hosts.yml": "h2"}); tick()
    assert f.read_text() == "my hosts"


def test_ansible_push_and_delete(gl):
    gl.repos["me/a"] = {"files": {}, "sha": ""}
    ansible_mgr.create_project("p1"); ansible_mgr.create_project("p2")
    C.set_repo("ansible", "both", "https://gitlab.com/me/a", "", "good")
    assert C.push("ansible", ["p1", "p2"])["files"] == 5
    (ansible_mgr.PROJECTS / "p1" / "inventory.yml").unlink(); ansible_mgr.delete_project("p2")
    r = C.push("ansible", ["p1"], remove=["p2"])
    assert r["deleted"] == 3 and set(gl.repos["me/a"]["files"]) == {"README.md", "p1/site.yml"}


def test_busy_archive_uses_git(gl, monkeypatch):
    sha = gl.commit(HUB, {"i.json": col("x", ("a", "1"))}); gl.limit = True
    monkeypatch.setattr(C, "_git_clone", lambda link: (sha, gl.repos[HUB]["files"])); tick()
    assert names() == ["x/a"]


def test_old_git_window_settings_move_over(gl):
    C.OLD.write_text(json.dumps({"repo": "me/old", "branch": "main", "token": "t0k"}))
    s = C.status("restconf")
    assert s["own"]["url"] == "https://github.com/me/old" and s["own"]["has_token"] and s["mode"] == "both" and not C.OLD.exists()
    assert oct(C.FILE.stat().st_mode)[-3:] == "600" and "t0k" not in json.dumps(s)


@pytest.mark.parametrize("form", ["me:'%s'", 'me:"%s"', "'me:%s'", '"me:%s"', "me:%s", " =me:'%s'"])
def test_every_way_to_write_a_curl_password(gl, form):
    for opt in ("-u ", "--user "):
        out = C.clean({"kind": "curl", "command": "curl -sk " + opt + form.strip(" =") % "Zz9!never" + " \\\n 'https://h/x'"})["command"]
        assert "never" not in out and "{{password}}" in out and "'https://h/x'" in out, out
    keep = "curl -u '{{username}}:{{password}}' https://h"
    assert C.clean({"kind": "curl", "command": keep})["command"] == keep


def test_a_password_saved_anywhere_never_leaves(gl, monkeypatch):
    envs = gl.user("author"); envs["e"] = {"name": "e", "vars": {"password": "Zz9!never", "token": "cisco"}}
    r = C.clean({"kind": "curl", "command": "curl --odd=Zz9!never https://h/Cisco-cisco", "x": ["see Zz9!never"]})
    assert "never" not in json.dumps(r) and "Cisco-cisco" in r["command"]
    assert C._more_secrets({"a.yml": b"ok\nthing Zz9!never\n"}) == [{"file": "a.yml", "line": 2}]


def test_gitlab_cache_never_brings_old_content(gl):
    old = {"files": {"i.json": col("x", ("a", "old")).encode()}, "sha": "f" * 40}
    gl.commit(HUB, {"i.json": col("x", ("a", "new"))}); gl.repos[HUB]["cached"] = old
    tick(); assert req("x/a")["uri"] == "new" and tick() == {}
    C.set_repo("restconf", "own", "https://gitlab.com/" + HUB, "", "good")
    assert C.push("restconf", ["x"], collections={"x": json.loads(col("x", ("a", "new")))})["ok"] and req("x/a")["uri"] == "new"


def test_same_person_two_places(gl):
    """Home and laptop, one repo: both edits survive, a clash is never overwritten unseen."""
    gl.commit("me/r", {"m.json": col("m", ("a", "0"), ("b", "0"), ("c", "0"))})
    body = lambda: {"m": json.loads(col("m", *[(n.split("/")[1], req(n)["uri"]) for n in names()]))}
    up = lambda **k: C.push("restconf", ["m"], collections=body(), **k)
    for who in ("home", "laptop"):
        gl.user(who); C.set_repo("restconf", "own", "https://gitlab.com/me/r", "", "good")
    gl.user("home"); edit("m/a", uri="home"); edit("m/c", uri="home"); assert up()["changed"]
    gl.user("laptop"); edit("m/b", uri="laptop"); edit("m/c", uri="laptop")
    assert up()["behind"] and req("m/a")["uri"] == "0"
    r = up(pull_first=True)
    assert r["conflicts"] and (req("m/a")["uri"], req("m/b")["uri"], req("m/c")["uri"]) == ("home", "laptop", "laptop")
    assert up()["conflicts"] and up(pull_first=True)["conflicts"]          # pressing again does not push over it
    C.keep("restconf"); assert up()["changed"]
    gl.user("home"); assert tick()["restconf"]["conflicts"] == 0
    assert (req("m/a")["uri"], req("m/b")["uri"], req("m/c")["uri"]) == ("home", "laptop", "laptop")


def test_cli_page_uses_the_netmiko_repo(gl):
    gl.commit("software-ai/netmiko", {"x.json": json.dumps({"name": "show", "items": [{"name": "a", "request": {"kind": "cli", "command": "show ver"}}]})})
    assert tick()["cli"]["added"] == 1 and names("cli") == ["show/a"] and C.status("cli")["hub"]["url"].endswith("/netmiko")


def test_yang_all_four_tabs_in_one_repo(gl):
    from tools import yang_store as Y
    H = "software-ai/yang"
    gl.repos[H] = {"files": {}, "sha": ""}
    gl.user("author")
    big = "module m { revision 2024-01-01; }\n" + "x" * 1_000_000
    Y.create_repo("xe"); Y.add_modules_bulk("xe", [(f"m{i}.yang", big + str(i)) for i in range(8)] + [("pw.yang", 'leaf password { default token="abc"; }')])
    Y.save_set("s1", "xe", ["m1.yang", "m2.yang"])
    Y.add_apis([{"kind": "restconf", "method": "GET", "uri": "/r/a", "payload": None, "note": "n"},
                {"kind": "netconf", "operation": "edit-config", "payload": "<password>Zz9!never</password>", "note": "e"}])
    C.set_repo("yang", "own", "https://gitlab.com/" + H, "", "good")
    n = gl.n; tops = C.status("yang")["tops"]
    assert sorted(t["name"] for t in tops) == ["NETCONF-YANG", "RESTCONF-YANG", "Repo xe", "YANG sets"]
    r = C.push("yang", [t["name"] for t in tops])
    assert r["ok"] and r["files"] == 13 and gl.n - n == 2                    # 8 MB: two commits
    assert not any(b"Zz9" in b for b in gl.repos[H]["files"].values())
    assert not any(t["new"] or t["changed"] for t in C.status("yang")["tops"]) and not C.push("yang", ["Repo xe", "YANG sets"])["changed"]

    gl.user("student"); assert tick()["yang"]["added"] == 12
    assert len(Y.list_repos()[0]["modules"]) == 9 and Y.get_set("s1")["modules"] == ["m1.yang", "m2.yang"]
    assert [(a["id"], a["kind"]) for a in Y.list_apis()] == [(1, "restconf"), (2, "netconf")] or len(Y.list_apis()) == 2
    Y.update_api(1, {"payload": "mine"}); Y.save_set("own", "xe", ["m3.yang"])

    gl.user("author"); Y.delete_module("xe", "m7.yang"); Y.add_module("xe", "m1.yang", "module m1 { }"); Y.add_apis([{"kind": "restconf", "method": "PUT", "uri": "/r/b"}])
    s = {t["name"]: t for t in C.status("yang")["tops"]}
    assert (s["Repo xe"]["changed"], s["Repo xe"]["deleted"], s["RESTCONF-YANG"]["new"]) == (1, 1, 1)
    assert C.push("yang", ["Repo xe", "RESTCONF-YANG"])["deleted"] == 1
    gl.user("student"); r = tick()["yang"]
    assert (r["added"], r["updated"], r["removed"], r["conflicts"]) == (1, 1, 1, 0), r
    assert Y.read_module("xe", "m1.yang") == "module m1 { }" and len(Y.list_repos()[0]["modules"]) == 8
    assert "mine" in json.dumps(Y.list_apis()) and Y.get_set("own")
    gl.commit("me/y", {"sets/z.json": json.dumps({"name": "z", "repo": "q", "modules": []})})
    C.set_repo("yang", "own", "https://gitlab.com/me/y")
    assert Y.list_repos() == [] and {x["name"] for x in Y.list_sets()} == {"own", "z"} and "mine" in json.dumps(Y.list_apis())


def test_yang_full_storage_is_told_and_not_tried_every_time(gl, monkeypatch):
    from tools import yang_store as Y
    monkeypatch.setattr(Y, "QUOTA", 10); Y._forget_usage()
    gl.commit("software-ai/yang", {"models/xe/a.yang": "module a { }" * 9}); tick()
    assert "full" in C.status("yang")["last"]["error"]
    n = gl.archives; tick(); assert gl.archives == n and "full" in C.status("yang")["last"]["error"]


def test_a_folder_in_two_of_our_repos_is_no_conflict(gl):
    gl.commit(HUB, {"c.json": col("CML", ("labs", "old"))}); gl.commit("software-ai/cml-api", {"c.json": col("CML", ("labs", "new"))})
    assert tick()["cml-api"]["conflicts"] == 0 and req("CML/labs")["uri"] == "new" and tick() == {}
    gl.commit("software-ai/cml-api", {"c.json": col("CML", ("labs", "newer"))}); tick()
    assert req("CML/labs")["uri"] == "newer"
    edit("CML/labs", uri="mine"); gl.commit("software-ai/cml-api", {"c.json": col("CML", ("labs", "4"))})
    assert tick()["cml-api"]["conflicts"] == 1 and req("CML/labs")["uri"] == "mine"


def test_yang_collections_go_into_the_yang_repo(gl):
    H = "software-ai/yang"; gl.repos[H] = {"files": {}, "sha": ""}
    gl.user("author"); t = T.load_tree("yang")
    t["root"]["children"] = [{"type": "folder", "name": "OSPF", "children": [{"type": "folder", "name": "get", "children": [
        {"type": "request", "name": "ints", "request": {"kind": "yang", "yang": {"tab": "nc", "rpc": "<rpc><password>Zz9!never</password></rpc>"}}}]}]}]
    T.save_tree(t, "yang"); C.set_repo("yang", "own", "https://gitlab.com/" + H, "", "good")
    assert C.push("yang", ["Saved OSPF"])["ok"] and "saved/OSPF.json" in gl.repos[H]["files"] and b"Zz9" not in gl.repos[H]["files"]["saved/OSPF.json"]
    s = C.status("yang")["tops"]; assert [(x["name"], x["count"], x["new"], x["changed"]) for x in s] == [("Saved OSPF", 1, 0, 0)]
    t = T.load_tree("yang"); t["root"]["children"].append({"type": "request", "name": "loose", "request": {}}); T.save_tree(t, "yang")
    assert C.status("yang")["loose"] == 1
    gl.user("student"); assert tick()["yang"]["added"] == 1 and names("yang") == ["OSPF/get/ints"]
    gl.user("author"); t = T.load_tree("yang"); t["root"]["children"] = []; T.save_tree(t, "yang")
    assert C.push("yang", [], remove=["Saved OSPF"])["deleted"] == 1
    gl.user("student"); assert tick()["yang"]["removed"] == 1 and names("yang") == []


def test_starter_set_is_not_a_change_of_the_user(gl):
    st = C._starter("restconf"); path = next(p for p in st if p.startswith("iosxe")); top, *_, leaf = path.split(C.SEP)
    tree = json.loads((Path(C.__file__).resolve().parents[1] / "starter" / "restconf_tree.json").read_text()); T.save_tree(tree)
    other = [p for p in st if p != path and p.startswith("iosxe")][0]
    t = T.load_tree(); C._flat(t)[other]["request"]["mine"] = "1"; T.save_tree(t)
    mk = lambda ps: json.dumps({"name": "iosxe", "items": [{"name": p.split(C.SEP)[-1], "request": {"kind": "https", "uri": "new"}} for p in ps]})
    d = json.loads(C.FILE.read_text()) if C.FILE.exists() else {}
    gl.commit(HUB, {"i.json": mk([path, other])})
    r = tick()["restconf"]; assert (r["updated"], r["conflicts"]) == (1, 1), r
    assert C._flat(T.load_tree())[path]["request"]["uri"] == "new" and C._flat(T.load_tree())[other]["request"]["mine"] == "1"
    d = json.loads(C.FILE.read_text()); d.pop("rules"); C.FILE.write_text(json.dumps(d)); n = gl.archives      # state left by 1.94.0
    assert C.check()["ok"]; C._HUB["at"] = 0; C.check(); assert gl.archives == n + 1
