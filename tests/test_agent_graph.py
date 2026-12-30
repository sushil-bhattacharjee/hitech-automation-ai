"""Tests of the LangGraph agent (build/agent_graph.py) and the check after a change (build/tools/verify.py).
No model, no lab: the model answers from a script and the device is a dict or an XML tree in memory.
    python -m pytest tests"""
import asyncio
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

STATE = tempfile.mkdtemp()
os.environ["HITECH_STATE_DIR"] = STATE
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "build"))
(Path(STATE) / "devices.yaml").write_text("""devices:
  - {name: r1, host: 192.0.2.1, username: u, password: inventory-pw, device_type: cisco-iosxe, read_only: false}
  - {name: n9, host: 192.0.2.3, username: u, password: inventory-pw, device_type: cisco-nxos, read_only: false}
""")
import pytest
from lxml import etree

import agent
import agent_graph as ag
from llm_providers import ChatMessage, ChatResponse, ProviderError, ToolCall
from tools import DeviceContext, cli_tools, inventory, mcp_bridge, netconf_tools as nc, restconf_tools as rc, verify

N = "http://cisco.com/ns/yang/Cisco-IOS-XE-native"
DATA = '<data xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">%s</data>'


def loop_xml(num, desc, op=""):
    a = f' xmlns:nc="urn:ietf:params:xml:ns:netconf:base:1.0" nc:operation="{op}"' if op else ""
    return (f'<config xmlns="urn:ietf:params:xml:ns:netconf:base:1.0"><native xmlns="{N}"><interface><Loopback{a}><name>{num}</name>'
            + ("" if op else f"<description>{desc}</description>") + "</Loopback></interface></native></config>")


class Model:
    """Answers from a script: text, or a list of (tool, arguments)."""
    def __init__(self, *script):
        self.script, self.seen, self.offered = list(script), [], []

    async def chat(self, messages, model, tools=None, max_tokens=0, **_):
        self.seen.append(messages)
        self.offered.append({t.name for t in tools})
        a = self.script.pop(0)
        if isinstance(a, Exception):
            raise a
        calls = [] if isinstance(a, str) else [ToolCall(f"c{len(self.seen)}_{i}", n, dict(x)) for i, (n, x) in enumerate(a)]
        # like the real API: every tool call needs its answer before the next request
        open_ids = [c.id for m in messages for c in (m.tool_calls or [])]
        assert sorted(open_ids) == sorted(m.tool_call_id for m in messages if m.role == "tool")
        return ChatResponse(content=a if isinstance(a, str) else "", model=model, provider="t", input_tokens=10, output_tokens=5,
                            cost_usd=0.01, tool_calls=calls)


@pytest.fixture(autouse=True)
def device(monkeypatch):
    """One router in memory; .sent = how often something was sent to it, .ignore = it says ok and does nothing."""
    class D:
        xml = etree.fromstring(DATA % f'<native xmlns="{N}"><interface/></native>')
        sent, ignore, js, run = 0, False, {}, "hostname r1\ninterface GigabitEthernet6\n ip address 10.0.0.1 255.255.255.0\n"
    D.xml = etree.fromstring(DATA % f'<native xmlns="{N}"><interface/></native>')
    D.js = {}

    def apply(d, config):
        D.sent += 1
        if not D.ignore:
            nc._merge_xml(D.xml, etree.fromstring(config.encode()))
        return "committed to running datastore"

    async def http(method, url, headers, body=None, verify=False, timeout=30):
        path = url.split("/restconf/data/")[1]
        if method == "GET":
            return (200, json.dumps(D.js[path])) if path in D.js else (404, "")
        D.sent += 1
        if not D.ignore:
            D.js.pop(path, None) if method == "DELETE" else D.js.__setitem__(path, json.loads(body))
        return 204, ""

    def send(d, commands, save):
        D.sent += 1
        before = D.run
        D.run = before.replace("10.0.0.1", "10.0.0.2")
        return before, "", D.run, ""

    async def no_cml():
        return False
    monkeypatch.setattr(nc, "_sync_get_config", lambda *a: etree.tostring(D.xml, encoding="unicode"))
    monkeypatch.setattr(nc, "_sync_apply", apply)
    monkeypatch.setattr(rc, "_http_request", http)
    monkeypatch.setattr(cli_tools, "_read", lambda d: D.run)
    monkeypatch.setattr(cli_tools, "_send", send)
    monkeypatch.setattr(mcp_bridge, "ensure_ready", no_cml)
    inventory.reload_devices()
    for f in ag._folder().glob("*") if ag._folder().is_dir() else []:
        f.unlink()
    ag._WAITING.clear()
    return D


def go(x):
    return asyncio.run(x)


def ask(model, text="add loopback 77 on r1", **kw):
    ctx = DeviceContext(host="192.0.2.9", username="u", password="typed-pw", secret="typed-secret")
    return go(ag.run_agent(model, "m", [ChatMessage("user", text)], "sys", ctx, **kw))


def decide(r, yes, reason="", model=None):
    return go(ag.continue_agent(r.run_id, yes, reason, lambda m, n: model))


def restart():
    """A new process: nothing left in memory."""
    ag._GRAPH = None
    ag._WAITING.clear()
    for s in (nc._PENDING, rc._RESTCONF_PENDING, cli_tools._PENDING):
        s.clear()


EDIT = [("propose_edit_config", {"device_name": "r1", "config_xml": loop_xml(77, "lab"), "summary": "Loopback77"})]


def names(r):
    return [t.tool_name for t in r.trace if t.kind == "tool_result"]


def test_answer_without_tools():
    a = ask(Model("hello"))
    assert (a.final_answer, a.stopped_reason, a.iterations, a.total_cost_usd) == ("hello", "completed", 1, 0.01)
    assert [t.kind for t in a.trace] == ["llm_text", "final"]


def test_speed_of_every_model_call():
    class Slow(Model):
        async def chat(self, *a, **k):
            r = await super().chat(*a, **k)
            r.extra = {"gen_ms": 100.0} if len(self.seen) == 1 else {}      # the first like Ollama, the second like a cloud model
            r.eval_duration_ms = 500.0
            return r
    r = ask(Slow([("list_devices", {})], "r1 is there"))
    assert [(c["iteration"], c["tokens_per_sec"], c["exact"]) for c in r.model_calls] == [(1, 50.0, True), (2, 10.0, False)]
    assert agent.result_to_dict(r)["model_calls"][0]["tokens_out"] == 5
    assert [c["cost_usd"] for c in r.model_calls] == [0.01, 0.01] and r.total_cost_usd == 0.02


def test_progress_is_there_only_while_the_agent_works():
    seen = []

    class Looking(Model):
        async def chat(self, *a, **k):
            seen.append(agent.progress("run_progress1"))
            return await super().chat(*a, **k)
    ask(Looking([("list_devices", {})], "ok"), external_run_id="run_progress1")
    assert [(p["running"], p["step"], p["doing"]) for p in seen] == [(True, 1, "model"), (True, 2, "model")]
    assert seen[0]["tokens"] == 0 and seen[1]["tokens"] == 15 and seen[1]["cost_usd"] == 0.01 and agent.progress("run_progress1") == {"running": False}
    r = ask(Model(EDIT, "done"))
    assert agent.progress(r.run_id) == {"running": False}                   # it waits for Approve: nothing runs


def test_a_change_that_waited_in_an_older_version_still_works(device):
    r = ask(Model(EDIT, "done"))
    f = ag._folder() / f"{r.run_id}.json"
    d = json.loads(f.read_text())
    del d["state"]["model_calls"]
    f.write_text(json.dumps(d))
    restart()
    r = decide(r, True, model=Model("done"))
    assert r.stopped_reason == "completed" and device.sent == 1 and len(r.model_calls) == 1


def test_read_tool_then_answer():
    r = ask(Model([("list_devices", {})], "r1 is there"))
    assert r.final_answer == "r1 is there" and names(r) == ["list_devices"] and r.total_input_tokens == 20


def test_approve_applies_and_checks(device):
    m = Model(EDIT, "done")
    r = ask(m)
    assert r.stopped_reason == "awaiting_approval" and device.sent == 0 and r.pending_proposal["device_name"] == "r1"
    r = decide(r, True)
    assert r.stopped_reason == "completed" and r.final_answer == "done" and device.sent == 1
    assert names(r)[-1] == "check on the device" and "✔" in m.seen[-1][-1].content
    assert not list(ag._folder().glob("*"))


def test_approve_after_a_restart(device):
    r = ask(Model(EDIT))
    restart()
    w = ag.waiting()
    assert [x["run_id"] for x in w] == [r.run_id] and w[0]["question"] == "add loopback 77 on r1"
    m = Model("done after restart")
    r = decide(r, True, model=m)
    assert r.final_answer == "done after restart" and device.sent == 1 and "✔" in m.seen[0][-1].content
    assert r.total_input_tokens == 20 and names(r).count("propose_edit_config") == 1


@pytest.mark.parametrize("again", [False, True])
def test_a_change_is_applied_once(device, again):
    r = ask(Model(EDIT, "done"))
    if again:
        restart()
    decide(r, True, model=Model("done"))
    restart()
    r2 = decide(r, True, model=Model("no"))
    assert device.sent == 1 and r2.stopped_reason == "error" and "does not wait" in r2.final_answer


def test_two_clicks_at_once(device):
    r = ask(Model(EDIT, "done"))

    async def both():
        return await asyncio.gather(*(ag.continue_agent(r.run_id, True, "", None) for _ in range(2)))
    # the graph lives in this event loop's process, so the same loop can finish it
    a, b = go(both())
    assert device.sent == 1 and {a.stopped_reason, b.stopped_reason} == {"completed", "error"}


def test_no_login_in_the_file():
    r = ask(Model(EDIT))
    f = ag._folder() / f"{r.run_id}.json"
    text = f.read_text()
    assert not any(x in text for x in ("typed-pw", "typed-secret", "inventory-pw")) and stat.S_IMODE(f.stat().st_mode) == 0o600


def test_old_approval_is_dropped(device):
    r = ask(Model(EDIT))
    f = ag._folder() / f"{r.run_id}.json"
    d = json.loads(f.read_text()); d["saved"] -= ag.KEEP_SECONDS + 1; f.write_text(json.dumps(d))
    restart()
    assert ag.waiting() == [] and not f.exists()
    assert decide(r, True).stopped_reason == "error" and device.sent == 0


def test_model_missing_after_restart_keeps_the_change(device):
    r = ask(Model(EDIT))
    restart()

    def no(*a):
        raise RuntimeError("no key")
    with pytest.raises(RuntimeError):
        go(ag.continue_agent(r.run_id, True, "", no))
    assert device.sent == 0 and len(ag.waiting()) == 1


def test_reject(device):
    m = Model(EDIT)
    r = decide(ask(m), False)
    assert r.stopped_reason == "rejected" and device.sent == 0 and len(m.seen) == 1


def test_reject_with_a_reason_goes_back_to_the_model(device):
    m = Model(EDIT, [("propose_edit_config", {**EDIT[0][1], "config_xml": loop_xml(78, "lab")})], "done")
    r = decide(ask(m), False, "use 78")
    assert r.stopped_reason == "awaiting_approval" and "use 78" in m.seen[1][-1].content
    r = decide(r, True)
    assert r.final_answer == "done" and device.sent == 1 and b"78" in etree.tostring(device.xml)


def test_device_that_ignores_the_change_three_tries(device):
    device.ignore = True
    m = Model(EDIT, EDIT, EDIT, EDIT, "it does not take it")
    r = ask(m)
    for _ in range(3):
        assert r.stopped_reason == "awaiting_approval"
        r = decide(r, True)
    assert r.final_answer == "it does not take it" and device.sent == 3        # the 4th proposal was refused by the code
    assert "propose_edit_config" not in m.offered[-1] and "do not propose again" in m.seen[3][-1].content


def test_other_calls_of_the_same_step_get_an_answer():
    m = Model(EDIT + [("list_devices", {})], "done")               # Model checks that every call has its answer
    assert decide(ask(m), True).final_answer == "done" and m.seen[1][-1].content == ag.NOT_RUN


@pytest.mark.parametrize("text,want", [("add loopback 5", ["netconf"]), ("add it with RESTCONF", ["restconf"]), ("use Netmiko", ["cli"]),
                                       ("[Attached context from the active pane]\n```\nRESTCONF PATCH\n```\n\nadd it", ["netconf"]),
                                       ("compare NETCONF and restconf", ["netconf", "restconf"])])
def test_transport(text, want):
    assert ag.transports_for([ChatMessage("user", text)]) == want


def test_wrong_transport_is_refused(device):
    m = Model([("propose_cli_config", {"device_name": "r1", "commands": "hostname x", "summary": "x"})], [("apply_edit_config", {"proposal_id": "x"})], "ok")
    r = ask(m, "add loopback with RESTCONF")
    assert r.stopped_reason == "completed" and device.sent == 0 and "not allowed here" in m.seen[1][-1].content and "not for you" in m.seen[2][-1].content
    assert "propose_restconf_patch" in m.offered[0] and not m.offered[0] & {"propose_cli_config", "propose_edit_config", "apply_edit_config"}


def test_restconf_after_restart(device):
    p = "Cisco-IOS-XE-native:native/interface/Loopback=77"
    body = {"Cisco-IOS-XE-native:Loopback": [{"name": 77, "description": "lab"}]}
    r = ask(Model([("propose_restconf_put", {"device_name": "r1", "yang_path": p, "json_payload": json.dumps(body), "summary": "x"})]), "with restconf")
    restart()
    m = Model("done")
    r = decide(r, True, model=m)
    assert r.final_answer == "done" and device.js[p] == body and "✔" in m.seen[0][-1].content


def test_cli(device):
    r = ask(Model([("propose_cli_config", {"device_name": "r1", "commands": "interface GigabitEthernet6\n ip address 10.0.0.2 255.255.255.0", "summary": "x"})], "done"),
            "with CLI")
    r = decide(r, True)
    assert r.final_answer == "done" and "✔" in r.trace[-2 if r.trace[-1].kind == "final" and r.trace[-2].kind != "llm_text" else -3].tool_result


def test_step_limit_cancel_and_provider_error():
    r = ask(Model(*[[("list_devices", {})]] * 9), max_iterations=2)
    assert r.stopped_reason == "max_iterations"
    ag_id = "run_abcdef123"
    agent.request_cancel(ag_id)
    assert ask(Model("x"), external_run_id=ag_id).stopped_reason == "cancelled" and not agent.is_cancelled(ag_id)
    r = ask(Model(ProviderError("no credit")))
    assert r.stopped_reason == "error" and "no credit" in r.final_answer


def test_strange_run_id():
    r = ask(Model(EDIT), external_run_id="../../evil")
    assert ag._good_id(r.run_id) and ag._load("../devices") is None


def test_json_check():
    have = {"native:Loopback": [{"name": 77, "description": "lab", "ip": {"address": {"primary": {"address": "1.1.1.1"}}}}]}
    ok = lambda w: verify.json_missing(w, have)[0]
    assert not ok({"Loopback": {"name": "77", "description": "lab"}}) and not ok({"Loopback": [{"name": 77, "ip": {}}]})
    assert "wanted x, the device has lab" in ok({"Loopback": {"description": "x"}})[0]
    assert "[name=78]: not there" in ok({"Loopback": [{"name": 78}]})[0]
    assert verify.json_missing({"username": {"password": "x"}}, {"username": {"password": "9 $9"}}) == ([], ["/username/password"])


def test_xml_check():
    have = etree.fromstring(DATA % f'<native xmlns="{N}"><interface><Loopback><name>77</name><shutdown/></Loopback></interface></native>')
    miss = lambda x: verify.xml_missing(etree.fromstring(x), have)[0]
    assert "still there" in miss(loop_xml(77, "", "remove"))[0] and not miss(loop_xml(78, "", "remove"))
    assert "description: not there" in miss(loop_xml(77, "lab"))[0]
    noshut = loop_xml(77, "x").replace("<description>x</description>", '<shutdown xmlns:nc="urn:ietf:params:xml:ns:netconf:base:1.0" nc:operation="remove"/>')
    assert "still there" in miss(noshut)[0]


def test_deletes_where_the_device_shows_nothing():
    none = etree.fromstring('<data xmlns="urn:ietf:params:xml:ns:netconf:base:1.0"/>')
    assert verify.xml_missing(etree.fromstring(loop_xml(77, "", "remove")), none) == ([], [])       # seen on a real cat8Kv
    assert verify.xml_missing(etree.fromstring(loop_xml(77, "lab")), none)[0]


@pytest.mark.parametrize("path,bad", [("Cisco-IOS-XE-native:native/interface", 1), ("Cisco-IOS-XE-native:native/interface/Loopback", 1),
                                      ("Cisco-IOS-XE-native:native", 1), ("ietf-interfaces:interfaces", 1), ("/", 1),
                                      ("Cisco-IOS-XE-native:native/interface/Loopback=77", 0), ("Cisco-IOS-XE-native:native/hostname", 0),
                                      ("Cisco-IOS-XE-native:native/interface/Loopback=77/ip", 0), ("Cisco-IOS-XE-native:native/ntp", 0)])
def test_whole_sections_restconf(device, path, bad):
    for m in ("DELETE", "PUT"):
        r = go(rc._propose_write({"device_name": "r1", "yang_path": path, "json_payload": "{}", "summary": "x"}, m))
        assert ("refused" in r.get("_error", "")) == bool(bad), (m, path, r)
    assert "_error" not in go(rc._propose_write({"device_name": "r1", "yang_path": path.strip("/") or "x", "json_payload": "{}", "summary": "x"}, "PATCH"))


def test_whole_sections_netconf(device):
    ask_ = lambda x: go(nc.tool_propose_edit_config({"device_name": "r1", "config_xml": x, "summary": "x"}))
    op = ' xmlns:nc="urn:ietf:params:xml:ns:netconf:base:1.0" nc:operation="remove"'
    wrap = lambda x: f'<config xmlns="urn:ietf:params:xml:ns:netconf:base:1.0"><native xmlns="{N}">{x}</native></config>'
    assert "refused" in ask_(wrap(f"<interface{op}/>"))["error"] and "refused" in ask_(wrap(f"<interface><Loopback{op}/></interface>"))["error"]
    assert "proposal_id" in ask_(loop_xml(77, "", "remove"))
    assert "proposal_id" in ask_(wrap(f"<interface><Loopback><name>77</name><ip{op}/><shutdown{op}/></Loopback></interface>"))


def test_broken_tool_call_is_asked_once_more():
    bad = ProviderError("Ollama returned 500: error parsing tool call: unexpected end")
    assert ask(Model(ProviderError("prediction aborted, token repeat limit reached"), "ok")).final_answer == "ok"
    assert ask(Model(bad, "ok")).final_answer == "ok" and ask(Model(bad, bad)).stopped_reason == "error"


def test_delete_of_something_that_is_not_there(device, monkeypatch):
    http = rc._http_request

    async def refuses(method, *a, **k):
        return (404, "uri keypath not found") if method == "DELETE" else await http(method, *a, **k)
    monkeypatch.setattr(rc, "_http_request", refuses)
    m = Model([("propose_restconf_delete", {"device_name": "r1", "yang_path": "x:native/interface/Loopback=77", "summary": "x"})], "it was not there")
    assert decide(ask(m, "with restconf"), True).final_answer == "it was not there" and "already so on the device" in m.seen[1][-1].content


@pytest.mark.parametrize("bad", ['{"a:L":[{"name":"177","ip":{"address":[{"primary":{"m":"1"}}]}}}', '{"a:L":[{"name":"177","ip":{"address":[{"primary":{"m":"1"}}]}}]',
                                 '{"a:L":[{"name":"177","ip":{"address":[{"primary":{"m":"1"}}]}}]}}', '{"a\\:L":[{"name":"177","ip":{"address":[{"primary":{"m":"1"}}]}}]}'])
def test_forgotten_brackets(bad):
    assert json.loads(rc.mend_json(bad)) == {"a:L": [{"name": "177", "ip": {"address": [{"primary": {"m": "1"}}]}}]}


def test_brackets_inside_text_and_hopeless_json():
    assert json.loads(rc.mend_json('{"d":"a ] } \\" x"')) == {"d": 'a ] } " x'} and rc.mend_json('{"a" 1}') == "" == rc.mend_json('{"a": "x')


def test_empty_answer():
    assert ask(Model("", "now an answer")).final_answer == "now an answer" and "no answer" in ask(Model("", "")).final_answer


# ------------------------------------------------------------------ a Nexus (1.92.2), behaves as seen on a real nx9K73
from tools import nxos

BODY = {"intf-items": {"lb-items": {"LbRtdIf-list": [{"id": "lo177", "descr": "lab"}]}},
        "ipv4-items": {"inst-items": {"dom-items": {"Dom-list": [{"name": "default", "if-items": {"If-list": [
            {"id": "lo177", "addr-items": {"Addr-list": [{"addr": "10.1.1.1/32"}]}}]}}]}}}}
LO, IP = "Cisco-NX-OS-device:System/intf-items/lb-items/LbRtdIf-list=lo177", "Cisco-NX-OS-device:System/ipv4-items/inst-items/dom-items/Dom-list=default/if-items/If-list=lo177"


@pytest.fixture
def nexus(monkeypatch):
    box = {"sent": 0, "data": {}, "ignore": False}

    async def http(method, url, headers, body=None, verify=False, timeout=30):
        path = url.split("/restconf/data/")[1]
        assert headers["Accept"] == "application/yang.data+json" == headers.get("Content-Type", "application/yang.data+json")
        if method == "GET":
            assert path != nxos.ROOT, "never read the whole system"
            return 200, json.dumps({path.rsplit("/", 1)[-1].split("=")[0]: [box["data"][path]]} if path in box["data"] else {})
        box["sent"] += 1
        if method == "DELETE":
            box["data"].pop(path, None)
        else:
            new = json.loads(body)
            if "System" in new or "Cisco-NX-OS-device:System" in new:
                return 400, "unknown-element /data/System/System"
            if not box["ignore"]:
                for p, v in nxos.parts(path, new):
                    box["data"][p] = {**v, "adminSt": "up"}
        return 204, ""
    monkeypatch.setattr(rc, "_http_request", http)
    return box


def test_nexus_parts():
    assert [p for p, _ in nxos.parts(nxos.ROOT, BODY)] == [LO, IP]


@pytest.mark.parametrize("payload", [BODY, {"Cisco-NX-OS-device:System": BODY}])
def test_nexus_patch_and_check(nexus, payload):
    r = ask(Model([("propose_restconf_patch", {"device_name": "n9", "yang_path": nxos.ROOT, "json_payload": json.dumps(payload), "summary": "x"})], "done"), "with restconf on n9")
    assert "+" in r.pending_proposal["diff_text"] and "10.1.1.1/32" in r.pending_proposal["diff_text"]
    r = decide(r, True)
    assert r.final_answer == "done" and nexus["sent"] == 1 and any("✔" in (t.tool_result or "") for t in r.trace)


def test_nexus_ignores_the_change_and_delete(nexus):
    nexus["ignore"] = True
    p = rc.PendingRestconfProposal("x", "n9", "PATCH", nxos.ROOT, json.dumps(BODY), "x")
    assert go(verify.check(p))[0] == "different"
    d = rc.PendingRestconfProposal("x", "n9", "DELETE", LO, "", "x")
    assert go(verify.check(d))[0] == "ok"                      # 200 with {} = it is gone
    nexus["data"][LO] = {"id": "lo177"}
    assert go(verify.check(d))[0] == "different"


def test_nexus_wrong_model_is_told_how(nexus):
    r = go(rc._propose_write({"device_name": "n9", "yang_path": "Cisco-IOS-XE-native:native/interface", "json_payload": "{}", "summary": "x"}, "PATCH"))
    assert "does not exist on a Nexus" in r["_error"] and "LbRtdIf-list" in r["_error"]
    r = go(nc.tool_propose_edit_config({"device_name": "n9", "config_xml": loop_xml(177, "x"), "summary": "x"}))
    assert "LbRtdIf-list" in r["error"] and nexus["sent"] == 0
    for path in (nxos.ROOT, nxos.ROOT + "/intf-items/lb-items", nxos.ROOT + "/intf-items/lb-items/LbRtdIf-list"):
        assert "refused" in go(rc._propose_write({"device_name": "n9", "yang_path": path, "json_payload": "{}", "summary": "x"}, "DELETE"))["_error"]
    wrap = '<config><System xmlns="http://cisco.com/ns/yang/cisco-nx-os-device" xmlns:nc="urn:ietf:params:xml:ns:netconf:base:1.0">%s</System></config>'
    assert "refused" in nc._too_much_xml(wrap % '<intf-items><lb-items nc:operation="remove"/></intf-items>')
    assert not nc._too_much_xml(wrap % '<intf-items><lb-items><LbRtdIf-list nc:operation="remove"><id>lo5</id></LbRtdIf-list></lb-items></intf-items>')


def test_hint_only_for_a_nexus():
    assert nxos.hint_for("add a loopback on N9") and nxos.hint_for("how on NX-OS") and not nxos.hint_for("add a loopback on r1")


@pytest.mark.parametrize("text,saves", [("with CLI", False), ("with CLI and save it", True), ("CLI, then write memory", True)])
def test_save_only_when_asked(text, saves):
    call = ("propose_cli_config", {"device_name": "r1", "commands": "interface GigabitEthernet6\n mtu 1400", "summary": "x", "save": True})
    r = ask(Model([call]), text)
    assert ("startup-config" in r.pending_proposal["payload_text"]) == saves


def test_config_in_the_wrong_namespace():
    ns = "http://cisco.com/ns/yang/cisco-nx-os-device"
    bad = f'<config xmlns="{ns}"><System><intf-items/></System></config>'
    good = etree.fromstring(nc._right_config(bad))
    assert good.tag == "{urn:ietf:params:xml:ns:netconf:base:1.0}config" and good[0].tag == f"{{{ns}}}System" and good[0][0].tag == f"{{{ns}}}intf-items"
    assert not nxos.wrong_xml(nc._right_config(bad)) and nc._right_config("<config><a/></config>") == "<config><a/></config>" and nc._right_config("<x") == "<x"
    assert not nxos.wrong_xml(nc._right_config(f'<config><System xmlns="{ns.replace("cisco-nx-os", "Cisco-NX-OS")}"><intf-items/></System></config>'))
