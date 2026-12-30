"""What is different on a Nexus (NX-OS), for AI Chat (1.92.2). Everything here was tried on a real nx9K73, 10.4(2).

RESTCONF: the media type is application/yang.data+json (with a dot). The body of a PATCH, PUT or POST holds the content of the
target without the target's own name; a GET answers with the name around it, and with {} when there is nothing.
"""
from __future__ import annotations

import json
import re
from urllib.parse import quote

ROOT = "Cisco-NX-OS-device:System"
KEYS = ("id", "name", "addr", "fabEncap")

HINT = """

NX-OS (Nexus) IS DIFFERENT FROM IOS XE. There is no 'native' on it. Everything is below System; interface ids are short and in lower
case (lo177, eth1/1); an IP address is NOT below the interface but in ipv4-items.
- NETCONF, the namespace in lower case:
<config><System xmlns="http://cisco.com/ns/yang/cisco-nx-os-device"><intf-items><lb-items><LbRtdIf-list><id>lo5</id><descr>TEXT</descr></LbRtdIf-list></lb-items></intf-items><ipv4-items><inst-items><dom-items><Dom-list><name>default</name><if-items><If-list><id>lo5</id><addr-items><Addr-list><addr>10.0.0.5/32</addr></Addr-list></addr-items></If-list></if-items></Dom-list></dom-items></inst-items></ipv4-items></System></config>
- NETCONF delete of a loopback: only <LbRtdIf-list xmlns:nc="urn:ietf:params:xml:ns:netconf:base:1.0" nc:operation="remove"><id>lo5</id></LbRtdIf-list> in the same place.
- RESTCONF: propose_restconf_patch with yang_path 'Cisco-NX-OS-device:System' and the same tree as JSON, without the word System:
{"intf-items":{"lb-items":{"LbRtdIf-list":[{"id":"lo5","descr":"TEXT"}]}},"ipv4-items":{"inst-items":{"dom-items":{"Dom-list":[{"name":"default","if-items":{"If-list":[{"id":"lo5","addr-items":{"Addr-list":[{"addr":"10.0.0.5/32"}]}}]}}]}}}}
- RESTCONF delete of a loopback: propose_restconf_delete with yang_path 'Cisco-NX-OS-device:System/intf-items/lb-items/LbRtdIf-list=lo5'.
- Ethernet ports: intf-items/phys-items/PhysIf-list with id eth1/1. For other features use search_corpus, or tell the user that CLI is the easier way.
"""


def is_nexus(d) -> bool:
    return d.device_type == "cisco-nxos"


def media(d) -> str:
    return "application/yang.data+json" if is_nexus(d) else "application/yang-data+json"


def hint_for(text: str) -> str:
    """The guide, when the text names a Nexus of the inventory or says NX-OS."""
    from tools import inventory
    low = text.lower()
    if re.search(r"\b(nx-?os|nexus)\b", low) or any(is_nexus(d) and d.name.lower() in low for d in inventory.load_devices()):
        return HINT
    return ""


def wrong_path(yang_path: str) -> str:
    first = yang_path.strip("/").split("/")[0]
    if first.split("=")[0] == ROOT or first.lower().startswith(("openconfig-", "ietf-")):
        return ""
    return f"[error] {yang_path!r} does not exist on a Nexus." + HINT


def wrong_xml(config_xml: str) -> str:
    from lxml import etree
    try:
        root = etree.fromstring(config_xml.encode())
    except etree.XMLSyntaxError:
        return ""
    tops = [root] if root.tag.rsplit("}", 1)[-1] != "config" else [c for c in root if isinstance(c.tag, str)]
    if all(t.tag == "{http://cisco.com/ns/yang/cisco-nx-os-device}System" or "openconfig" in t.tag for t in tops):
        return ""
    return "[error] this is not the NX-OS model: a Nexus refuses it." + HINT


def _bare(k: str) -> str:
    return k.split(":", 1)[-1]


def _last(path: str) -> str:
    return _bare(path.strip("/").rsplit("/", 1)[-1].split("=")[0])


def inside(path: str, value):
    """The content of the target, without the target's own name around it."""
    if isinstance(value, dict) and len(value) == 1 and _bare(next(iter(value))) == _last(path):
        value = next(iter(value.values()))
        if isinstance(value, list) and len(value) == 1 and "=" in path.rsplit("/", 1)[-1]:
            value = value[0]
    if isinstance(value, dict):
        return {_bare(k): v for k, v in value.items()}
    return value


def body(path: str, json_payload: str) -> str:
    return json.dumps(inside(path, json.loads(json_payload)))


def parts(path: str, value) -> list[tuple[str, object]]:
    """The entries that a body touches, each with its own path: System as a whole is too big to read."""
    if not isinstance(value, dict):
        return [(path, value)]
    out, plain = [], {}
    for k, v in value.items():
        here = f"{path.rstrip('/')}/{_bare(k)}"
        if isinstance(v, dict) and v:
            out += parts(here, v)
        elif isinstance(v, list) and v and all(isinstance(x, dict) and any(_bare(y) in KEYS for y in x) for x in v):
            for x in v:
                key = next(y for y in x if _bare(y) in KEYS)
                one = f"{here}={quote(str(x[key]), safe='')}"
                rest = [y for y in x if y != key]
                # the default VRF is only the way to something deeper
                out += parts(one, {rest[0]: x[rest[0]]}) if x[key] == "default" and len(rest) == 1 and isinstance(x[rest[0]], dict) else [(one, x)]
        else:
            plain[k] = v
    return out + ([(path, plain)] if plain or not out else [])
