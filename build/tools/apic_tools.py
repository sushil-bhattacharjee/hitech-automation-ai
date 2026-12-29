"""
Read-only Cisco APIC (ACI) tools for AI Chat (1.86.5).

  - apic_list  : tenants, VRFs, bridge domains, EPGs, contracts, faults ... as short rows
  - apic_query : one class or one DN, for everything apic_list does not know

Only GET requests are sent. The login (aaaLogin) uses the device's saved username and password; the token stays
in this process and is never part of an answer. Changes on the APIC are made with Terraform, Ansible or the
RESTCONF page, not from here.
"""
import asyncio
import json
import logging
import re
import time
from typing import Optional
from urllib.parse import quote

from tools import audit, inventory
from tools.netconf_tools import ToolDefinition

log = logging.getLogger(__name__)

# what -> (class, the attributes to show)
LISTS = {
    "tenants":        ("fvTenant", ["name", "descr", "dn"]),
    "vrfs":           ("fvCtx", ["name", "pcEnfPref", "dn"]),
    "bridge_domains": ("fvBD", ["name", "unicastRoute", "arpFlood", "mac", "dn"]),
    "subnets":        ("fvSubnet", ["ip", "scope", "dn"]),
    "app_profiles":   ("fvAp", ["name", "dn"]),
    "epgs":           ("fvAEPg", ["name", "pcEnfPref", "dn"]),
    "epg_bridge_domains": ("fvRsBd", ["dn", "tDn"]),        # which bridge domain each EPG uses
    "contracts":      ("vzBrCP", ["name", "scope", "dn"]),
    "filters":        ("vzFilter", ["name", "dn"]),
    "filter_entries": ("vzEntry", ["name", "etherT", "prot", "dFromPort", "dToPort", "dn"]),
    "endpoints":      ("fvCEp", ["mac", "ip", "encap", "dn"]),
    "faults":         ("faultInst", ["severity", "code", "lc", "descr", "dn"]),
    "nodes":          ("fabricNode", ["id", "name", "role", "model", "fabricSt", "version"]),
    "health":         ("fabricHealthTotal", ["cur", "prev", "dn"]),
    "users":          ("aaaUser", ["name", "accountStatus", "dn"]),
}
_BY_CLASS = {cls: what for what, (cls, _) in LISTS.items()}
MAX_ROWS = 50
MAX_CHARS = 12000
_SECRET = re.compile(r"(pwd|passw|secret|token|privkey|^key$|cookie|sharedkey)", re.I)
_CLASS = re.compile(r"[a-z][A-Za-z0-9]{1,63}")

APIC_TOOLS: list[ToolDefinition] = [
    ToolDefinition(
        name="apic_list",
        description=(
            "List objects of a Cisco APIC (ACI controller), read-only: tenants, VRFs, bridge domains, EPGs, contracts, "
            "faults, fabric nodes and so on. Use this first for any ACI / APIC question. Only for devices of type "
            "cisco-apic in list_devices (NETCONF, RESTCONF and CLI tools do not work there)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "device_name": {"type": "string", "description": "The APIC's name from list_devices, e.g. apic1."},
                "what": {"type": "string", "enum": list(LISTS), "description": (
                    "Which objects to list. For subnets always use subnets (an EPG's name is not a subnet). "
                    "epg_bridge_domains: only for the question which bridge domain an EPG uses.")},
                "tenant": {"type": "string", "description": "Optional: only objects of this tenant, e.g. common."},
            },
            "required": ["device_name", "what"],
        },
    ),
    ToolDefinition(
        name="apic_query",
        description=(
            "Read any object of a Cisco APIC by class or by DN (GET, read-only). class_name alone: the whole fabric; dn alone: "
            "that object; both: the objects of that class below that DN. "
            "Use it when apic_list has no matching list."
        ),
        parameters={
            "type": "object",
            "properties": {
                "device_name": {"type": "string", "description": "The APIC's name from list_devices, e.g. apic1."},
                "class_name": {"type": "string", "description": "ACI class, e.g. fvTenant, l3extOut, fvRsCons."},
                "dn": {"type": "string", "description": "Distinguished name, e.g. uni/tn-common/BD-default."},
                "children": {"type": "boolean", "description": "Also return the objects below (whole subtree)."},
                "filter": {
                    "type": "string",
                    "description": "Optional query-target-filter, e.g. eq(fvTenant.name,\"common\").",
                },
            },
            "required": ["device_name"],
        },
    ),
]


class ApicError(Exception):
    pass


_tokens: dict = {}          # (host, port, user, password) -> (token, valid until)


def _error_text(r) -> str:
    try:
        return r.json()["imdata"][0]["error"]["attributes"]["text"][:300]
    except Exception:
        return f"HTTP {r.status_code}"


def _get(d: inventory.Device, path: str, params: dict) -> dict:
    """GET one APIC path with the saved login; a token that ended is replaced once."""
    import httpx
    from tools import vpn
    base = f"https://{d.host}" + ("" if d.port_restconf == 443 else f":{d.port_restconf}")
    key = (d.host, d.port_restconf, d.username, d.password)
    try:
        with httpx.Client(verify=d.restconf_verify_tls, timeout=30.0, **vpn.httpx_kwargs(base)) as c:
            for attempt in (1, 2):
                token, until = _tokens.get(key, ("", 0.0))
                if time.monotonic() >= until:
                    r = c.post(f"{base}/api/aaaLogin.json",
                               json={"aaaUser": {"attributes": {"name": d.username, "pwd": d.password}}})
                    try:
                        a = r.json()["imdata"][0]["aaaLogin"]["attributes"]
                        token = a["token"]
                    except Exception:
                        raise ApicError(f"the APIC refused the login of {d.name}: {_error_text(r)}") from None
                    life = int(a.get("refreshTimeoutSeconds") or 600)
                    _tokens[key] = (token, time.monotonic() + max(30, life - 60))
                r = c.get(base + path, params=params, headers={"Cookie": f"APIC-cookie={token}"})
                if r.status_code in (401, 403) and attempt == 1:
                    _tokens.pop(key, None)
                    continue
                if r.status_code != 200:
                    raise ApicError(_error_text(r))
                return r.json()
    except httpx.RequestError as e:
        raise ApicError(f"cannot reach the APIC {d.name} ({d.host}): {type(e).__name__}") from None
    raise ApicError("no answer")


def _device(name: str) -> inventory.Device:
    d = inventory.get_device((name or "").strip())
    if not d:
        apics = [x.name for x in inventory.load_devices() if x.device_type == inventory.APIC]
        raise ApicError(f"no device named {name!r}. APICs in the inventory: {', '.join(apics) or '(none)'}")
    if d.device_type != inventory.APIC:
        raise ApicError(f"{d.name} is a {d.device_type}, not an APIC: use the NETCONF, RESTCONF or CLI tools")
    if not (d.username and d.password):
        raise ApicError(f"{d.name} has no saved login: set it on the Devices page")
    return d


def _clean(attrs: dict) -> dict:
    """Without empty values, and never a secret."""
    return {k: ("(hidden)" if _SECRET.search(k) else v) for k, v in attrs.items() if v not in ("", None)}


def _tree(mo: dict) -> dict:
    cls, body = next(iter(mo.items()))
    out = {cls: _clean(body.get("attributes") or {})}
    if body.get("children"):
        out["children"] = [_tree(c) for c in body["children"]]
    return out


def _wrap(d, path: str, total: int, shown: int, text: str) -> str:
    more = f" (showing the first {shown})" if total > shown else ""
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS] + "\n... (cut: ask for less, for example one tenant or a filter)"
    return f"[RAW_APIC_OUTPUT device={d.name} GET {path}]\n{total} object(s){more}\n{text}\n[END_RAW_APIC_OUTPUT]"


def _none(what: str, where: str) -> str:
    return (f"(none) This is the APIC's complete answer: {where} has no {what}. Tell the user so. Do not repeat the query and "
            "do not use objects of another tenant instead: the tenant is the tn-... part of the dn.")


async def _run(fn, *args):
    return await asyncio.get_running_loop().run_in_executor(None, fn, *args)


async def tool_apic_list(args: dict) -> str:
    try:
        d = _device(args.get("device_name", ""))
        what = (args.get("what") or "").strip()
        what = _BY_CLASS.get(what, what.lower())            # fvSubnet is fine too
        if what not in LISTS:
            raise ApicError(f"'what' must be one of: {', '.join(LISTS)}")
        cls, cols = LISTS[what]
        tenant = (args.get("tenant") or "").strip()
        if tenant and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", tenant):
            raise ApicError("not a valid tenant name")
        params = {"page-size": str(MAX_ROWS), "page": "0"}
        if cls == "faultInst":                              # the worst first, without the ones already cleared
            params.update({"order-by": "faultInst.severity|desc", "query-target-filter": 'ne(faultInst.severity,"cleared")'})
        if tenant and cls in ("fabricNode", "fabricHealthTotal", "aaaUser"):
            tenant = ""                                     # these belong to the fabric, not to a tenant
        if tenant:
            path = f"/api/mo/uni/tn-{tenant}.json"
            params.update({"query-target": "subtree", "target-subtree-class": cls})
        else:
            path = f"/api/class/{cls}.json"
        audit.log_event("tool_call", tool="apic_list", device=d.name, what=what, tenant=tenant)
        data = await _run(_get, d, path, params)
    except ApicError as e:
        return f"[error] {e}"
    rows = [next(iter(m.values())).get("attributes", {}) for m in data.get("imdata", [])]
    if not rows:
        return _wrap(d, path, 0, 0, _none(what.replace("_", " "), f"tenant {tenant}" if tenant else d.name))
    lines = [" | ".join(f"{c}={r[c]}" for c in cols if r.get(c)) for r in rows]
    if cls in ("fvAEPg", "fvRsBd"):
        lines.append("Note: an EPG's name is only a label, also when it looks like an address. This list has no subnets: "
                     "for those call apic_list with what=subnets.")
    return _wrap(d, path, int(data.get("totalCount") or len(rows)), len(rows), "\n".join(lines))


async def tool_apic_query(args: dict) -> str:
    try:
        d = _device(args.get("device_name", ""))
        cls, dn = (args.get("class_name") or "").strip(), (args.get("dn") or "").strip().strip("/")
        if not (cls or dn):
            raise ApicError("give class_name, dn or both")
        if cls and not _CLASS.fullmatch(cls):
            raise ApicError("not a valid ACI class name")
        if dn and (".." in dn or any(ord(c) < 33 for c in dn) or dn.split("/")[0] not in ("uni", "topology", "comp", "sys")):
            raise ApicError("a DN starts with uni/, topology/, comp/ or sys/, e.g. uni/tn-common")
        path = f"/api/mo/{quote(dn, safe='/[]:-_.')}.json" if dn else f"/api/class/{cls}.json"
        params = {"page-size": str(MAX_ROWS), "page": "0"}
        if cls and dn:
            params.update({"query-target": "subtree", "target-subtree-class": cls})
        if args.get("children") in (True, "true", "True", 1):
            params["rsp-subtree"] = "full"
        if (args.get("filter") or "").strip():
            params["query-target-filter"] = args["filter"].strip()[:500]
        audit.log_event("tool_call", tool="apic_query", device=d.name, path=path[:200])
        data = await _run(_get, d, path, params)
    except ApicError as e:
        return f"[error] {e}"
    rows = data.get("imdata", [])
    if not rows:
        return _wrap(d, path, 0, 0, _none(cls or "object", dn or d.name) if not args.get("filter") else "(none matches this filter)")
    text = "\n".join(json.dumps(_tree(m), ensure_ascii=False) for m in rows) or "(none)"
    return _wrap(d, path, int(data.get("totalCount") or len(rows)), len(rows), text)


APIC_HANDLERS = {"apic_list": tool_apic_list, "apic_query": tool_apic_query}
