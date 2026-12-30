"""Check a change by code (1.92.0): read the device again and compare it with what the user approved. No AI is involved.

check(proposal) -> (state, text)
  "ok"        everything of the change is on the device
  "different" something is missing, has another value, or is still there after a delete
  "unknown"   it cannot be decided (device not readable, CLI short forms, passwords): no reason to change anything again
"""
from __future__ import annotations

import asyncio
import json
import re

from tools import nxos

_SECRET = re.compile(r"(?i)password|secret|community|key-string|pre-shared|md5|auth-key|encryption")
_KEYS = ("name", "id", "number", "vrf-name", "prefix", "seq", "sequence", "ip", "neighbor-id", "area-id", "index", "vrf", "addr", "fabEncap")


def _short(v) -> str:
    s = v if isinstance(v, str) else json.dumps(v)
    return s if len(s) <= 80 else s[:77] + "..."


# ------------------------------------------------------------------ RESTCONF (JSON)
def _bare(k: str) -> str:
    return k.split(":", 1)[-1]


def json_missing(want, have, path: str = "") -> tuple[list, list]:
    """(what is not on the device, what cannot be compared). Names with and without the module prefix are the same."""
    bad, skip = [], []
    if isinstance(want, dict):
        if isinstance(have, list) and len(have) == 1:
            have = have[0]
        if not isinstance(have, dict):
            return ([f"{path or '/'}: not there"] if want else []), []
        for k, v in want.items():
            p = f"{path}/{_bare(k)}"
            if _SECRET.search(_bare(k)):
                skip.append(p)
                continue
            at = next((c for c in have if _bare(c) == _bare(k)), None)
            if at is None:
                if v not in ({}, []):                     # an empty container need not be shown by the device
                    bad.append(f"{p}: not there")
                continue
            b, s = json_missing(v, have[at], p)
            bad, skip = bad + b, skip + s
        return bad, skip
    if isinstance(want, list):
        if want == [None]:                                # an empty leaf: it is there, that is all it says
            return [], []
        items = have if isinstance(have, list) else [have]
        for w in want:
            key = next((k for k in w if _bare(k) in _KEYS), None) if isinstance(w, dict) else None
            if key:
                name = f"{path}[{_bare(key)}={w[key]}]"
                hit = next((h for h in items if isinstance(h, dict) and
                            any(_bare(k) == _bare(key) and str(v) == str(w[key]) for k, v in h.items())), None)
                if hit is None:
                    bad.append(f"{name}: not there")
                else:
                    b, s = json_missing(w, hit, name)
                    bad, skip = bad + b, skip + s
            elif not any(not json_missing(w, h)[0] for h in items):
                bad.append(f"{path}: {_short(w)} not there")
        return bad, skip
    if isinstance(have, list) and len(have) == 1:
        have = have[0]
    if str(want).strip().lower() == str(have).strip().lower():
        return [], []
    return [f"{path}: wanted {_short(want)}, the device has {_short(have)}"], []


async def _restconf(p) -> tuple[str, list, list]:
    from tools import restconf_tools as rc
    d, err = rc._resolve_device(p.device_name)
    if err:
        return "unknown", [err], []
    head = {"Authorization": rc._basic_auth(d.username, d.password), "Accept": nxos.media(d)}
    get = lambda path: rc._http_request("GET", rc._restconf_url(d, path), head, verify=d.restconf_verify_tls)
    if nxos.is_nexus(d) and p.method != "DELETE":
        bad, skip = [], []
        for path, want in nxos.parts(p.yang_path, json.loads(p.json_payload)):
            status, body = await get(path)
            if status not in (200, 204, 404):
                return "unknown", [f"HTTP {status} when reading {path} again"], []
            b, s = json_missing(want, nxos.inside(path, json.loads(body or "{}")) if status == 200 else {}, path.split("System", 1)[-1])
            bad, skip = bad + b, skip + s
        return ("different" if bad else "ok"), bad, skip
    status, body = await get(p.yang_path)
    if p.method == "DELETE":
        if status in (204, 404) or (status == 200 and body.strip() in ("", "{}")):        # a Nexus answers 200 with {}
            return "ok", [], []
        return ("different", [f"{p.yang_path}: still there"], []) if status == 200 else ("unknown", [f"HTTP {status}"], [])
    if status in (204, 404):
        return "different", [f"{p.yang_path}: not there"], []
    if status != 200:
        return "unknown", [f"HTTP {status} when reading it again"], []
    want, have = json.loads(p.json_payload), json.loads(body)
    if p.method == "POST" and isinstance(have, dict) and len(have) == 1:
        have = next(iter(have.values()))                  # the payload is a child of the resource
    bad, skip = json_missing(want, have)
    return ("different" if bad else "ok"), bad, skip


# ------------------------------------------------------------------ NETCONF (XML)
def _only_deletes(n) -> bool:
    """This part of the change only removes things: the device then may show nothing at all of it."""
    from tools.netconf_tools import _kids, _xml_key
    if any(k.endswith("operation") and v in ("remove", "delete") for k, v in n.attrib.items()):
        return True
    key = _xml_key(n)
    rest = [c for c in _kids(n) if c is not key]
    return bool(rest) and all(_only_deletes(c) for c in rest)


def xml_missing(want, have, path: str = "") -> tuple[list, list]:
    from tools.netconf_tools import _kids, _ln, _xml_key
    bad, skip = [], []
    for n in _kids(want):
        op = next((v for k, v in n.attrib.items() if k.endswith("}operation") or k == "operation"), "merge")
        key = _xml_key(n) if _kids(n) else None
        same = [c for c in (_kids(have) if have is not None else []) if c.tag == n.tag]
        name = f"{path}/{_ln(n)}"
        if key is not None:
            name += f"[{_ln(key)}={key.text.strip()}]"
            same = [c for c in same if any(_ln(k) == _ln(key) and (k.text or "").strip() == key.text.strip() for k in _kids(c))]
        text = (n.text or "").strip()
        if op in ("remove", "delete"):
            if same and (_kids(n) or not text or any((c.text or "").strip() == text for c in same)):
                bad.append(f"{name}: still there")
        elif _SECRET.search(_ln(n)):
            skip.append(name)
        elif _kids(n):
            if not same:
                if not _only_deletes(n):
                    bad.append(f"{name}: not there")
                continue
            b, s = xml_missing(n, same[0], name)
            bad, skip = bad + b, skip + s
        elif not same:
            bad.append(f"{name}: not there" + (f" (wanted {_short(text)})" if text else ""))
        elif text and not any((c.text or "").strip().lower() == text.lower() for c in same):
            bad.append(f"{name}: wanted {_short(text)}, the device has {_short((same[0].text or '').strip())}")
    return bad, skip


async def _netconf(p) -> tuple[str, list, list]:
    from lxml import etree
    from tools import netconf_tools as nc
    if p.action == "save":
        return "unknown", ["the device confirmed the save; there is nothing to compare"], []
    d, err = nc._resolve_device(p.device_name)
    if err:
        return "unknown", [err], []
    have = await nc._run_blocking(nc._sync_get_config, d, "subtree", nc._payload_filter(p.config_xml), "")
    bad, skip = xml_missing(etree.fromstring(p.config_xml.encode()), etree.fromstring(have.encode()))
    return ("different" if bad else "ok"), bad, skip


# ------------------------------------------------------------------ CLI
async def _cli(p) -> tuple[str, list, list]:
    from tools import cli_tools as cli
    d, err = cli._device(p.device_name)
    if err:
        return "unknown", [err], []
    left = [l for l in cli.preview(await asyncio.to_thread(cli._read, d), p.commands).splitlines() if l[:1] in "+-"]
    # the running config hides defaults and writes short forms in full, so a difference here is a hint, not a fault
    return ("unknown", ["not seen in the running config (it does not show defaults or short forms): " + l for l in left[:8]], []) \
        if left else ("ok", [], [])


async def check(p) -> tuple[str, str]:
    """p: the proposal that was applied (NETCONF, RESTCONF or CLI)."""
    try:
        how = _cli if hasattr(p, "commands") else _restconf if hasattr(p, "yang_path") else _netconf
        state, notes, skip = await how(p)
    except Exception as e:
        state, notes, skip = "unknown", [f"could not read {p.device_name} again: {type(e).__name__}"], []
    head = {"ok": f"✔ Checked on {p.device_name}: everything of the change is on the device.",
            "different": f"✘ Checked on {p.device_name}: the device does not have all of the change.",
            "unknown": f"Checked on {p.device_name}: not decided."}[state]
    lines = [head] + ["- " + n for n in notes[:12]]
    if skip:
        lines.append("- not compared (secret): " + ", ".join(skip[:6]))
    return state, "\n".join(lines)
