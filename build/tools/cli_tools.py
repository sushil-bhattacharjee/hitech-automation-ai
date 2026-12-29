"""Configuration by CLI (Netmiko over SSH) for AI Chat, with the same approval as NETCONF and RESTCONF (1.89.0).

  propose_cli_config : the config lines for one device. Reads the running config, works out what will change and waits for Approve.
                       Nothing is sent before that.
After Approve apply() sends the lines, reads the running config again and tells the AI what really changed.
Passwords and keys of the running config are hidden in every answer.
"""
from __future__ import annotations

import asyncio
import difflib
import logging
import re
import uuid
from dataclasses import dataclass
from typing import Optional

from llm_providers import ToolDefinition
from tools import audit, inventory
from tools.netbox_tools import if_key

log = logging.getLogger("agent.cli")

CLI_TOOLS = [ToolDefinition(
    name="propose_cli_config",
    description=(
        "Propose a configuration change by CLI (Netmiko over SSH, configuration mode) on one device. REQUIRES the user's approval; "
        "nothing is sent before. Use it when the user asks for CLI, Netmiko or SSH. Put the parent line first, e.g. "
        "commands='interface GigabitEthernet6\\n ip address 10.1.1.1 255.255.255.0\\n no shutdown'. IOS XE wants a mask "
        "(255.255.255.0), NX-OS takes /24. No 'configure terminal', no 'end', no show commands."),
    parameters={"type": "object", "properties": {
        "device_name": {"type": "string", "description": "Name of the device from the inventory, e.g. cat8Kv71"},
        "commands": {"type": "string", "description": "The configuration lines, one per line"},
        "summary": {"type": "string", "description": "One sentence: what this changes"},
        "save": {"type": "boolean", "description": "Also save to startup-config. Only when the user asks to save."}},
        "required": ["device_name", "commands", "summary"]})]

_KIND = {"cisco-iosxe": "cisco_xe", "cisco-nxos": "cisco_nxos", "cisco-iosxr": "cisco_xr"}
_SAVE = re.compile(r"^(do\s+)?(wr(ite)?(\s+mem(ory)?)?|copy\s+run\S*\s+start\S*)$", re.I)
_SKIP = re.compile(r"^(conf(ig(ure)?)?(\s+t(erm(inal)?)?)?|end|!.*)$", re.I)
# exec commands that wipe, restart or leave the device; not configuration
_NEVER = re.compile(r"^(do\s+)?(reload|erase|format|delete|wr(ite)?\s+erase|copy|install|request|tclsh|conf\S*\s+replace|"
                    r"crypto\s+key\s+zeroize|factory-reset|start\s+shell|run\s+bash|guestshell)\b", re.I)
_ERROR = r"(?im)^\s*(%.*(invalid|incomplete|ambiguous|unrecognized|bad mask|overlaps|cannot|not allowed|failed|error).*|error:.*|bad mask.*)$"
_SECRET = re.compile(r"(?i)\b(password|secret|community|key-string|pre-shared-key|auth-key|key(?=\s+\d+\s+\S)|md5)(\s+\d+)?\s+\S+.*$")
_HEAD = re.compile(r"^(interface|router|vrf (definition|context)|ip vrf|vlan|(ip|ipv6|mac) access-list|route-map|class-map|policy-map|"
                   r"line|key chain|telemetry|crypto (map|ikev2|ipsec|pki)|aaa group|track|monitor|segment-routing|control-plane)\b", re.I)
_GLOBAL = re.compile(r"^(no )?(hostname|ip route|ipv6 route|ipv6 unicast-routing|ip prefix-list|ip domain|ip name-server|ip http|username|"
                     r"ntp|logging|snmp-server|feature|spanning-tree mode|banner|enable|service|clock|netconf-yang|restconf|cdp run|lldp run)\b", re.I)
_ONE = ("description", "ip address", "mtu", "bandwidth", "vrf forwarding", "vrf member", "encapsulation", "ip ospf cost", "ip ospf network",
        "router-id", "bgp router-id", "switchport mode", "switchport access vlan", "name", "delay", "speed", "duplex", "hostname")


@dataclass
class PendingCli:
    proposal_id: str
    device_name: str
    commands: list
    save: bool
    summary: str
    approved: Optional[bool] = None
    applied: bool = False


_PENDING: dict[str, PendingCli] = {}


def get_proposal(pid: str) -> Optional[PendingCli]:
    return _PENDING.get(pid)


def hide(line: str) -> str:
    return _SECRET.sub(lambda m: f"{m[1]} <hidden>", line)


def clean(commands) -> tuple[list, bool, str]:
    """(config lines, save too?, why not)"""
    raw = commands if isinstance(commands, list) else str(commands or "").replace("\\n", "\n").splitlines()
    out, save = [], False
    for l in raw:
        l = str(l).rstrip()
        t = l.strip()
        if not t or _SKIP.match(t):
            continue
        if _SAVE.match(t):
            save = True
            continue
        if _NEVER.match(t):
            return [], False, f"not sent: {t!r} restarts, wipes or leaves the device. That is not a configuration line"
        if re.match(r"^(do|show|ping|traceroute)\b", t, re.I):
            return [], False, f"{t!r} is not a configuration line. Use run_show_command for it, separately"
        if re.match(r"^banner\b", t, re.I):
            return [], False, "a banner needs its own dialogue: use the CLI page for it"
        out.append(l)
    if not out:
        return [], save, "commands has no configuration line. To save only, use propose_save_config"
    if len(out) > 300:
        return [], save, "more than 300 lines: split the change"
    return out, save, ""


# ------------------------------------------------------------------ what will change
def _head(t: str) -> str:
    m = re.match(r"^interface\s+(.+)$", " ".join(t.split()), re.I)
    return "interface " + if_key(m[1]) if m else " ".join(t.split()).lower()


def blocks(cfg: str) -> dict:
    """{key of the top line: [top line, lines below it]}"""
    out, cur = {}, None
    for l in cfg.splitlines():
        if not l.strip() or l.startswith(("!", "Building", "Current config", "version ")) or l.strip() == "!":
            continue
        if l[0].isspace() and cur:
            cur[1].append(l.strip())
        else:
            cur = out.setdefault(_head(l), [l.strip(), []])
    return out


def _put(lines: list, cmd: str) -> list:
    """The lines of a block after one more command."""
    t = " ".join(cmd.split())
    if t.lower().startswith("no "):
        what = t[3:].lower()
        left = [l for l in lines if not (l.lower() == what or l.lower().startswith(what + " "))]
        return left + ([t] if what == "ip address" and left != lines else [])
    one = next((k for k in _ONE if t.lower().startswith(k + " ")), None)
    if one and not (one == "ip address" and t.lower().endswith("secondary")):
        same = lambda l: (l.lower().startswith(one + " ") and not l.lower().endswith("secondary")) or l.lower() == "no " + one
        if t in lines:
            return lines
        at = next((i for i, l in enumerate(lines) if same(l)), None)
        left = [l for l in lines if not same(l)]
        return left + [t] if at is None else left[:at] + [t] + left[at:]
    return lines if t in lines else lines + [t]


def preview(running: str, commands: list) -> str:
    """A diff of only the parts of the running config that these lines touch."""
    have = blocks(running)
    parts, order, cur = {}, [], None
    for l in commands:
        t = l.strip()
        top = not l[0].isspace() and (_HEAD.match(t) or _GLOBAL.match(t) or cur is None or re.match(r"^no\s+(%s)" % _HEAD.pattern[1:], t, re.I))
        if top:
            cur = _head(t) if _HEAD.match(t) else None
            if cur:
                if cur not in parts:
                    parts[cur] = [t if cur not in have else have[cur][0], cur in have, list(have.get(cur, ["", []])[1]), list(have.get(cur, ["", []])[1])]
                    order.append(cur)
                continue
            gone = _head(t[3:]) if t.lower().startswith("no ") else ""
            if gone in have:
                order.append(("-", have[gone]))
            elif gone and any(k.startswith(gone + " ") for k in have):
                order += [("-", have[k]) for k in have if k.startswith(gone + " ")]
            elif gone:
                order.append(("=", [t + "   (not in the running config)", []]))
            else:
                key = next((k for k in _ONE if t.lower().startswith(k + " ")), None)
                old = [v for k, v in have.items() if key and k.startswith(key + " ")]
                if _head(t) in have:
                    order.append(("=", [t + "   (already there)", []]))
                else:
                    order += [("-", v) for v in old] + [("+", [t, []])]
        elif t.lower() != "exit":
            parts[cur][3] = _put(parts[cur][3], t)
    out = []
    for o in order:
        if isinstance(o, tuple):
            sign, (head, body) = o
            out += [{"=": " "}.get(sign, sign) + " " + hide(head)] + [f"{sign}  {hide(b)}" for b in body if sign == "-"]
            continue
        head, known, old, new = parts[o]
        d = [l for l in difflib.ndiff(old, new) if l[0] in "+- "]
        out.append(("  " if known else "+ ") + head)
        out += [f"{l[0]}  {hide(l[2:])}" for l in d] if any(l[0] != " " for l in d) else \
            ["     (these lines are already there: nothing changes)"] if known else []
    return "\n".join(out)


def changed(before: str, after: str) -> str:
    """The lines that are really different in the running config."""
    a, b, out = blocks(before), blocks(after), []
    for k in list(a) + [k for k in b if k not in a]:
        if k not in b:
            out += ["- " + a[k][0]] + ["-  " + l for l in a[k][1]]
        elif k not in a:
            out += ["+ " + b[k][0]] + ["+  " + l for l in b[k][1]]
        elif a[k][1] != b[k][1]:
            out += ["  " + b[k][0]] + [f"{l[0]}  {l[2:]}" for l in difflib.ndiff(a[k][1], b[k][1]) if l[0] in "+-"]
    return "\n".join(hide(l) for l in out)


# ------------------------------------------------------------------ the device
def _device(name: str) -> tuple[Optional[inventory.Device], str]:
    d = inventory.get_device((name or "").strip())
    if not d:
        return None, f"unknown device {name!r}. In the inventory: {', '.join(inventory.list_device_names()) or '(none)'}"
    if inventory.wrong_kind(d):
        return None, inventory.wrong_kind(d)
    if d.device_type not in _KIND:
        return None, f"CLI configuration is not made for a {d.device_type}"
    if d.read_only:
        return None, f"device {d.name!r} is marked read_only=true in the inventory; refusing the change"
    if not (d.host and d.username and d.password):
        return None, f"{d.name}: address, username or password is missing in the inventory"
    return d, ""


def _open(d: inventory.Device):
    from netmiko import ConnectHandler
    return ConnectHandler(device_type=_KIND[d.device_type], host=d.host, port=d.port_ssh, username=d.username, password=d.password,
                          conn_timeout=20, read_timeout_override=90, fast_cli=False)


def _read(d) -> str:
    with _open(d) as c:
        return c.send_command("show running-config")


def _send(d, commands: list, save: bool) -> tuple[str, str, str, str]:
    """(config before, output, config after, error)"""
    from netmiko.exceptions import ConfigInvalidException
    with _open(d) as c:
        before, err, out = c.send_command("show running-config"), "", ""
        try:
            out = c.send_config_set(commands, error_pattern=_ERROR)
        except ConfigInvalidException as e:
            err = str(e)
            if c.check_config_mode():
                c.exit_config_mode()
        after = c.send_command("show running-config")
        if save and not err:
            out += "\n" + c.save_config()
        return before, out, after, err


def _why(e: Exception) -> str:
    name = type(e).__name__
    return {"NetmikoAuthenticationException": "the device refused the login", "NetmikoTimeoutException": "no SSH answer from the device: is it on?"
            }.get(name, f"{name}: {str(e)[:300]}")


async def propose(args: dict) -> dict:
    d, err = _device(args.get("device_name", ""))
    if err:
        return {"_error": err}
    commands, save, err = clean(args.get("commands"))
    if err:
        return {"_error": err}
    save = save or args.get("save") is True
    summary = str(args.get("summary") or "").strip() or f"CLI configuration of {d.name}"
    try:
        diff = preview(await asyncio.to_thread(_read, d), commands)
    except Exception as e:                                   # the device may still take the change; the user decides
        log.warning("no running config of %s: %s", d.name, type(e).__name__)
        return {"_error": f"could not read the running config of {d.name} ({_why(e)}). Nothing was proposed"}
    pid = "cliprop_" + uuid.uuid4().hex[:12]
    _PENDING[pid] = PendingCli(pid, d.name, commands, save, summary)
    audit.log_event("propose_cli", proposal_id=pid, device=d.name, summary=summary, lines=len(commands), save=save)
    text = "\n".join(commands) + ("\n\n(then: save to startup-config)" if save else "")
    return {"_approval_pending": True, "proposal_id": pid, "device_name": d.name, "summary": summary, "payload_kind": "cli",
            "commands": text, "payload_text": text, "diff_text": diff}


async def decide(pid: str, approved: bool) -> str:
    """After the user's Approve: send it. (Reject is handled by the caller.)"""
    p = _PENDING.get(pid)
    if not p:
        return f"[error] unknown proposal_id {pid!r}"
    p.approved = approved
    if not approved:
        return ""
    if p.applied:
        return f"[error] proposal {pid!r} was already applied"
    d, err = _device(p.device_name)
    if err:
        return f"[error] {err}"
    p.applied = True
    audit.log_event("apply_cli", proposal_id=pid, device=d.name, lines=len(p.commands), save=p.save)
    try:
        before, out, after, err = await asyncio.to_thread(_send, d, p.commands, p.save)
    except Exception as e:
        return f"[error] {d.name}: {_why(e)}. Check with a show command what was taken"
    real = changed(before, after) or "(no line of the running config changed)"
    if err:
        return (f"[error] {d.name} refused a line and the rest was not sent. The device said:\n{hide(err)[-900:]}\n"
                f"Lines before it may be active. Changed in the running config:\n{real}")
    return (f"sent by CLI (Netmiko) to {d.name}, no errors. Changed in the running config:\n{real}\n"
            + ("Saved to startup-config." if p.save else "Not saved to startup-config (running config only)."))


CLI_HANDLERS = {"propose_cli_config": propose}
