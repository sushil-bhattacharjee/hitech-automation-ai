"""Device inventory loader.

v1.5.0 — supports two file formats:

  1. Flat list (v1.4.0 style, simplest)
     devices:
       - name: cat8Kv71
         host: 192.168.89.71
         port_netconf: 830
         port_ssh: 22
         username: expert
         password: $env:CAT8KV71_PASSWORD
         device_type: cisco-iosxe
         read_only: false
         default: true

  2. pyATS testbed style (industry-standard, reusable across Ansible/Genie)
     devices:
       cat8Kv71:
         os: iosxe
         type: router
         platform: cat8kv
         credentials:
           default:
             username: "%ENV{CAT8KV71_USERNAME}"
             password: "%ENV{CAT8KV71_PASSWORD}"
         connections:
           cli:     {protocol: ssh,     ip: "%ENV{CAT8KV71}", port: 22}
           netconf: {protocol: netconf, ip: "%ENV{CAT8KV71}", port: 830}
         custom:                  # hitech-automation-ai-specific extras
           read_only: false
           default: true

The loader auto-detects which format the file uses by checking whether
`devices:` is a list (flat) or a mapping (pyATS).

Both `%ENV{VAR}` (pyATS standard) and `$env:VAR` (v1.4.0 syntax) are
expanded against `os.environ` at load time. Empty resolution leaves the
field blank — the agent will report the device as unusable when invoked.

The inventory file lives outside the application directory at
~/.hitech_automation_ai/devices.yaml so it is preserved across zip upgrades.
The path can be overridden with the INVENTORY_FILE environment variable.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("agent.inventory")

# Default location — overridable via env var for power users
from tools.state_dir import STATE_DIR
INVENTORY_DIR = STATE_DIR
DEFAULT_INVENTORY_FILE = INVENTORY_DIR / "devices.yaml"


def _resolve_inventory_path() -> Path:
    """Honour the INVENTORY_FILE env var if set, else use the default."""
    override = os.environ.get("INVENTORY_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return DEFAULT_INVENTORY_FILE


# Re-evaluated on every load() so tests / env changes can redirect it
INVENTORY_FILE = _resolve_inventory_path()


SAMPLE_INVENTORY = """# NETCONF Sender device inventory
# Located at ~/.hitech_automation_ai/devices.yaml (override with INVENTORY_FILE env var)
#
# This file supports two formats. Pick the one you prefer; the loader detects
# automatically based on whether `devices:` is a list or a mapping.
#
# ---------- Format A: flat list (simplest, recommended for new users) ----------
#
# devices:
#   - name: cat8Kv71
#     host: 192.168.89.71
#     port_netconf: 830      # NETCONF over SSH (ncclient)
#     port_ssh: 22           # CLI over SSH (netmiko)
#     username: expert
#     password: $env:CAT8KV71_PASSWORD   # or plaintext (lab only)
#     device_type: cisco-iosxe           # cisco-iosxe | cisco-nxos | cisco-iosxr | juniper-junos
#     read_only: false                   # writes ALLOWED when false (default true)
#     default: true                      # used as the fallback device
#
# ---------- Format B: pyATS testbed (industry-standard, reusable) -------------
#
# devices:
#   cat8Kv71:
#     os: iosxe
#     type: router
#     platform: cat8kv
#     credentials:
#       default:
#         username: "%ENV{CAT8KV71_USERNAME}"
#         password: "%ENV{CAT8KV71_PASSWORD}"
#     connections:
#       cli:
#         protocol: ssh
#         ip: "%ENV{CAT8KV71}"
#         port: 22
#       netconf:
#         protocol: netconf
#         ip: "%ENV{CAT8KV71}"
#         port: 830
#     custom:                  # hitech-automation-ai extras
#       read_only: false
#       default: true
#
# Env vars: both %ENV{VAR} (pyATS) and $env:VAR (v1.4.0) are expanded.
# Set them in the systemd drop-in at:
#   ~/.config/systemd/user/hitech_automation_ai.service.d/secrets.conf
#
# To allow writes on a device, set read_only: false. The approval modal
# still requires human confirmation before any commit.

devices: []
"""


@dataclass
class Device:
    """One inventory entry, normalised regardless of source format."""
    name: str
    host: str
    port_netconf: int = 830
    port_ssh: int = 22
    port_restconf: int = 443          # v1.7.0: RESTCONF (HTTPS)
    restconf_root: str = "/restconf/data"  # v1.7.0
    restconf_verify_tls: bool = False  # v1.7.0: lab default; document
    username: str = ""
    password: str = ""
    device_type: str = "cisco-iosxe"
    read_only: bool = True
    default: bool = False

    # Diagnostics — for the "Manage Devices" UI panel
    raw_password_ref: str = ""        # original spec string, e.g. "%ENV{VAR}"
    raw_username_ref: str = ""
    raw_host_ref: str = ""
    source_format: str = "flat"       # "flat" | "pyats"

    # Backward compat: netconf_tools.py originally read `.port`
    @property
    def port(self) -> int:
        return self.port_netconf


# Module-level cache; reloaded on mtime change or explicit reload
_inventory_cache: Optional[list[Device]] = None
_inventory_mtime: float = 0.0


# ----------------------------------------------------------------- #
# Environment interpolation                                          #
# ----------------------------------------------------------------- #

_ENV_PATTERN = re.compile(r"%ENV\{([A-Za-z_][A-Za-z0-9_]*)\}")

# v1.7.0: secrets file at ~/.hitech_automation_ai/secrets.yaml (chmod 600 recommended).
# Values from this file take precedence over $env:VAR. Loaded lazily on first
# reference, cached for the life of the process. Reload by re-saving devices.yaml
# (forces full inventory reload, which clears this cache too).
SECRETS_FILE = INVENTORY_DIR / "secrets.yaml"
_secrets_cache: Optional[dict] = None


def _load_secrets() -> dict:
    """Load ~/.hitech_automation_ai/secrets.yaml if present. Returns {} otherwise."""
    global _secrets_cache
    if _secrets_cache is not None:
        return _secrets_cache
    if not SECRETS_FILE.exists():
        _secrets_cache = {}
        return _secrets_cache
    try:
        import yaml
        with open(SECRETS_FILE, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        if not isinstance(data, dict):
            log.warning("secrets.yaml: must be a mapping; ignoring")
            _secrets_cache = {}
        else:
            _secrets_cache = data
            log.info("secrets.yaml: loaded %d secret(s)", len(data))
    except Exception as e:
        log.warning("secrets.yaml: failed to parse: %s", e)
        _secrets_cache = {}
    return _secrets_cache


def _expand_env(value: Any) -> str:
    """Expand env-var references inside a string. Three syntaxes supported.

    Precedence (highest first):
    - `$secret:VAR` — looks in ~/.hitech_automation_ai/secrets.yaml; whole-string only
    - `$env:VAR`    — looks in os.environ; whole-string only
    - `%ENV{VAR}`   — pyATS standard; can appear anywhere; checks secrets first, then env

    Returns the empty string if the variable is missing (with a log warning).
    Non-string values are converted to string.
    """
    if value is None:
        return ""
    s = str(value)

    # $secret:VAR — secrets file only
    if s.startswith("$secret:"):
        var = s[8:].strip()
        secrets = _load_secrets()
        resolved = secrets.get(var, "")
        if not resolved:
            log.warning("inventory: $secret:%s not found in %s", var, SECRETS_FILE)
        return str(resolved)

    # Public site: server environment variables are never readable through the
    # inventory (they hold the server's own settings). Only secrets.yaml counts.
    _public = os.environ.get("PUBLIC_MODE", "") == "1"
    _getenv = (lambda var, default="": default) if _public else os.environ.get

    # $env:VAR — env vars only
    if s.startswith("$env:"):
        var = s[5:].strip()
        resolved = _getenv(var, "")
        if not resolved:
            log.warning("inventory: $env:%s is unset", var)
        return resolved

    # %ENV{VAR} — pyATS standard; checks secrets first, then env (any mid-string)
    if "%ENV{" in s:
        secrets = _load_secrets()
        def _sub(m):
            var = m.group(1)
            # Precedence: secrets file > os.environ
            resolved = secrets.get(var) or _getenv(var, "")
            if not resolved:
                log.warning("inventory: %%ENV{%s} is unset", var)
            return str(resolved)
        return _ENV_PATTERN.sub(_sub, s)

    return s


# ----------------------------------------------------------------- #
# Format detection + parsing                                         #
# ----------------------------------------------------------------- #

# Map pyATS `os:` field to ncclient device_params name (and our device_type)
_OS_TO_DEVICE_TYPE = {
    "iosxe":      "cisco-iosxe",
    "ios-xe":     "cisco-iosxe",
    "ios":        "cisco-iosxe",       # treat generic IOS as iosxe-ish
    "nxos":       "cisco-nxos",
    "nx-os":      "cisco-nxos",
    "iosxr":      "cisco-iosxr",
    "xr":         "cisco-iosxr",
    "junos":      "juniper-junos",
    "aci":        "cisco-apic",        # 1.86.5: the ACI controller (REST API, no NETCONF)
    "apic":       "cisco-apic",
}
APIC = "cisco-apic"


def wrong_kind(d: "Device") -> str:
    """'' or why this device cannot take NETCONF, RESTCONF (YANG) or CLI requests."""
    if d.device_type != APIC:
        return ""
    return (f"{d.name} is an APIC: it has a REST API, not NETCONF, YANG or this CLI. Use the RESTCONF page with the "
            "APIC Environment, Terraform, Ansible, or AI Chat (apic_list, apic_query)")


def _parse_flat_entry(item: dict, index: int) -> Optional[Device]:
    """Parse one entry from the flat list format."""
    name = str(item.get("name", "")).strip()
    host_raw = str(item.get("host", "")).strip()
    if not name or not host_raw:
        log.warning("inventory: device #%d missing name or host, skipping", index)
        return None

    raw_pw = item.get("password", "")
    # `port` (old single-port) maps to port_netconf for backward compat
    port_netconf = int(item.get("port_netconf") or item.get("port") or 830)
    port_ssh = int(item.get("port_ssh") or 22)
    # v1.7.0: RESTCONF
    port_restconf = int(item.get("port_restconf") or 443)
    restconf_root = str(item.get("restconf_root") or "/restconf/data")
    restconf_verify_tls = bool(item.get("restconf_verify_tls", False))

    return Device(
        name=name,
        host=_expand_env(host_raw),
        port_netconf=port_netconf,
        port_ssh=port_ssh,
        port_restconf=port_restconf,
        restconf_root=restconf_root,
        restconf_verify_tls=restconf_verify_tls,
        username=_expand_env(item.get("username", "")),
        password=_expand_env(raw_pw),
        device_type=str(item.get("device_type", "cisco-iosxe")).strip(),
        read_only=bool(item.get("read_only", True)),
        default=bool(item.get("default", False)),
        raw_password_ref=str(raw_pw or ""),
        raw_username_ref=str(item.get("username") or ""),
        raw_host_ref=host_raw,
        source_format="flat",
    )


def _apic_conn(conns: dict) -> str:
    """The connection that holds the APIC's address."""
    return next((k for k in ("https", "rest", "restconf", "apic") if isinstance(conns.get(k), dict) and conns[k].get("ip")), "https")


def _parse_pyats_entry(name: str, item: dict) -> Optional[Device]:
    """Parse one entry from the pyATS testbed format."""
    if not isinstance(item, dict):
        log.warning("inventory: pyATS device %r is not a mapping, skipping", name)
        return None

    # credentials.default.{username,password}
    creds = (item.get("credentials") or {}).get("default") or {}
    username_raw = creds.get("username", "")
    password_raw = creds.get("password", "")

    # connections: cli (for ssh/netmiko), netconf (for ncclient), restconf (for httpx)
    conns = item.get("connections") or {}
    cli_conn = conns.get("cli") or {}
    nc_conn = conns.get("netconf") or {}
    rc_conn = conns.get("restconf") or {}
    device_type = _OS_TO_DEVICE_TYPE.get(str(item.get("os", "")).strip().lower(), "cisco-iosxe")
    if device_type == APIC:                                 # connections.https (or rest, as in rest.connector)
        rc_conn = conns.get(_apic_conn(conns)) or {}
        cli_conn = nc_conn = {}

    # Host: prefer cli.ip, fall back to netconf.ip / restconf.ip
    host_raw = cli_conn.get("ip") or nc_conn.get("ip") or rc_conn.get("ip") or ""
    if not host_raw:
        log.warning("inventory: pyATS device %r has no connections.cli.ip / .netconf.ip / .restconf.ip (an APIC: .https.ip), skipping", name)
        return None

    # Ports
    try:
        port_ssh = int(cli_conn.get("port", 22))
    except (TypeError, ValueError):
        port_ssh = 22
    try:
        port_netconf = int(nc_conn.get("port", 830))
    except (TypeError, ValueError):
        port_netconf = 830
    try:
        port_restconf = int(rc_conn.get("port", 443))
    except (TypeError, ValueError):
        port_restconf = 443

    # custom.* extras
    custom = item.get("custom") or {}
    read_only = bool(custom.get("read_only", True))
    is_default = bool(custom.get("default", False))
    # v1.7.0: RESTCONF custom fields
    restconf_root = str(custom.get("restconf_root") or rc_conn.get("root") or "/restconf/data")
    restconf_verify_tls = bool(custom.get("restconf_verify_tls", False))

    return Device(
        name=name,
        host=_expand_env(host_raw),
        port_netconf=port_netconf,
        port_ssh=port_ssh,
        port_restconf=port_restconf,
        restconf_root=restconf_root,
        restconf_verify_tls=restconf_verify_tls,
        username=_expand_env(username_raw),
        password=_expand_env(password_raw),
        device_type=device_type,
        read_only=read_only,
        default=is_default,
        raw_password_ref=str(password_raw or ""),
        raw_username_ref=str(username_raw or ""),
        raw_host_ref=str(host_raw),
        source_format="pyats",
    )


def _load_from_disk(path: Path) -> list[Device]:
    """Read and parse the YAML inventory. Returns [] on missing/malformed."""
    try:
        import yaml
    except ImportError:
        log.warning("inventory: PyYAML not installed — install with: pip install pyyaml")
        return []

    if not path.exists():
        return []

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except Exception as e:
        log.warning("inventory: failed to parse %s: %s", path, e)
        return []

    raw_devices = data.get("devices")
    if raw_devices is None:
        log.warning("inventory: no 'devices' key in %s", path)
        return []

    devices: list[Device] = []

    # Format detection: list = flat, dict/mapping = pyATS
    if isinstance(raw_devices, list):
        for i, item in enumerate(raw_devices):
            if not isinstance(item, dict):
                log.warning("inventory: device #%d is not a mapping, skipping", i)
                continue
            d = _parse_flat_entry(item, i)
            if d:
                devices.append(d)
        log.info("inventory: parsed %d device(s) from flat-format file %s", len(devices), path)

    elif isinstance(raw_devices, dict):
        for name, item in raw_devices.items():
            d = _parse_pyats_entry(str(name), item)
            if d:
                devices.append(d)
        log.info("inventory: parsed %d device(s) from pyATS testbed %s", len(devices), path)

    else:
        log.warning("inventory: 'devices' must be a list (flat) or mapping (pyATS), got %s",
                    type(raw_devices).__name__)
        return []

    return devices


def _ensure_sample_exists(path: Path) -> None:
    """Create the inventory file with a commented sample if missing."""
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SAMPLE_INVENTORY, encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass
    log.info("inventory: created sample at %s", path)


# ----------------------------------------------------------------- #
# Public API                                                         #
# ----------------------------------------------------------------- #

def load_devices(force: bool = False) -> list[Device]:
    """Return device list, reloading from disk if the file changed (mtime)."""
    global _inventory_cache, _inventory_mtime, INVENTORY_FILE

    INVENTORY_FILE = _resolve_inventory_path()
    _ensure_sample_exists(INVENTORY_FILE)

    try:
        mtime = INVENTORY_FILE.stat().st_mtime
    except OSError:
        mtime = 0.0

    if force or _inventory_cache is None or mtime != _inventory_mtime:
        _inventory_cache = _load_from_disk(INVENTORY_FILE)
        _inventory_mtime = mtime

    return list(_inventory_cache)


def reload_devices() -> list[Device]:
    """Force a reload from disk, ignoring the cache. Used by /api/devices/reload."""
    global _secrets_cache
    _secrets_cache = None    # v1.7.0: also re-read secrets.yaml on next access
    return load_devices(force=True)


def get_device(name: str) -> Optional[Device]:
    for d in load_devices():
        if d.name == name:
            return d
    return None


def get_default_device() -> Optional[Device]:
    devs = load_devices()
    for d in devs:
        if d.default:
            return d
    return next((d for d in devs if d.device_type != APIC), None)


def list_device_names() -> list[str]:
    return [d.name for d in load_devices()]


def safe_describe(d: Device) -> dict:
    """Public-safe dict (no password) for sending over the API and UI."""
    return {
        "name": d.name,
        "host": d.host,
        "port_netconf": d.port_netconf,
        "port_ssh": d.port_ssh,
        "port_restconf": d.port_restconf,            # v1.7.0
        "restconf_root": d.restconf_root,            # v1.7.0
        "restconf_verify_tls": d.restconf_verify_tls,  # v1.7.0
        "username_configured": bool(d.username),     # 1.86.4: the username itself never leaves the server
        "device_type": d.device_type,
        "read_only": d.read_only,
        "default": d.default,
        "source_format": d.source_format,
        "password_configured": bool(d.password),
        "password_ref": (
            d.raw_password_ref
            if any(tok in d.raw_password_ref for tok in ("$env:", "$secret:", "%ENV{"))
            else "(inline)" if d.raw_password_ref else "(empty)"
        ),
    }


# ----------------------------------------------------------------- #
# v1.7.0: Inventory CRUD — used by the Manage Devices GUI panel.    #
# Atomic file writes (via temp + rename) with .bak backups.         #
# The file keeps its format (1.86.4). A flat file is written again as #
# a whole; in a pyATS testbed only the lines of the one device       #
# change: comments, %ENV{...} and the other devices stay as they are. #
# ----------------------------------------------------------------- #

def _file_is_pyats_format(path: Path) -> bool:
    """Detect if the existing file uses pyATS mapping format."""
    try:
        import yaml
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return isinstance(data.get("devices"), dict)
    except Exception:
        return False


def _atomic_write_devices_yaml(devices: list[Device]) -> None:
    """Write the inventory to disk atomically. Always uses flat format."""
    import yaml
    path = INVENTORY_FILE
    bak_path = path.with_suffix(path.suffix + ".bak")

    # Backup current file
    if path.exists():
        try:
            import shutil
            shutil.copy2(path, bak_path)
        except Exception as e:
            log.warning("inventory: failed to back up to %s: %s", bak_path, e)

    # Build serialisable dict
    payload = {
        "devices": [
            {
                "name": d.name,
                "host": d.raw_host_ref or d.host,
                "port_netconf": d.port_netconf,
                "port_ssh": d.port_ssh,
                "port_restconf": d.port_restconf,
                "restconf_root": d.restconf_root,
                "restconf_verify_tls": d.restconf_verify_tls,
                "username": d.raw_username_ref or d.username,
                "password": d.raw_password_ref or d.password,
                "device_type": d.device_type,
                "read_only": d.read_only,
                "default": d.default,
            }
            for d in devices
        ]
    }
    # Strip default-valued optional fields to keep the file tidy
    for entry in payload["devices"]:
        if entry["restconf_root"] == "/restconf/data":
            del entry["restconf_root"]
        if entry["restconf_verify_tls"] is False:
            del entry["restconf_verify_tls"]

    text = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True, default_flow_style=False)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(path)
    log.info("inventory: wrote %d device(s) to %s (backup at %s)", len(devices), path, bak_path)


_DEVICE_TYPE_TO_OS = {"cisco-iosxe": "iosxe", "cisco-nxos": "nxos", "cisco-iosxr": "iosxr", "juniper-junos": "junos",
                       "cisco-apic": "aci"}


def _pyats_item(d: Device, old: Optional[dict]) -> dict:
    """The testbed entry of one device. `old` is its entry in the file (or None): what the form did not
    change stays, so "%ENV{CAT8KV71}" is not replaced by the address it stands for."""
    import copy
    item = copy.deepcopy(old) if isinstance(old, dict) else {}
    before = _parse_pyats_entry(d.name, item) if item else None

    def sub(parent: dict, key: str) -> dict:
        if not isinstance(parent.get(key), dict):
            parent[key] = {}
        return parent[key]

    if before is None or before.device_type != d.device_type:
        item["os"] = _DEVICE_TYPE_TO_OS.get(d.device_type, "iosxe")
    if before is None:
        if item["os"] == "aci":
            item.update({"type": "controller", "platform": "apic"})
        item.setdefault("type", "switch" if item["os"] == "nxos" or d.name.lower().startswith("cat9") else "router")
    login = sub(sub(item, "credentials"), "default")
    login["username"] = d.raw_username_ref
    login["password"] = d.raw_password_ref
    conns = sub(item, "connections")
    kinds = (("cli", "ssh", d.port_ssh, before and before.port_ssh),
             ("netconf", "netconf", d.port_netconf, before and before.port_netconf),
             ("restconf", "https", d.port_restconf, before and before.port_restconf))
    if d.device_type == APIC:                               # one connection: HTTPS
        kinds = ((_apic_conn(conns), "https", d.port_restconf, before and before.port_restconf),)
    if before is not None and (before.device_type == APIC) != (d.device_type == APIC):
        conns.clear()                                       # another kind of device: its connections are other ones
    for key, proto, port, was in kinds:
        if key == "restconf" and key not in conns and port == 443:
            continue                                        # 443 is the default: no entry needed
        if key not in conns:
            conns[key] = {"protocol": proto, "ip": d.raw_host_ref, "port": port}
            continue
        c = sub(conns, key)
        if before is None or before.raw_host_ref != d.raw_host_ref:
            c["ip"] = d.raw_host_ref
        if was != port:
            c["port"] = port
    custom = sub(item, "custom")
    custom["read_only"] = d.read_only
    if d.default:
        custom["default"] = True
    else:
        custom.pop("default", None)
    if before is None or before.restconf_root != d.restconf_root:
        if d.restconf_root != "/restconf/data":
            custom["restconf_root"] = d.restconf_root
        else:
            custom.pop("restconf_root", None)
    if d.restconf_verify_tls:
        custom["restconf_verify_tls"] = True
    else:
        custom.pop("restconf_verify_tls", None)
    return item


def _pyats_write(changes: dict) -> None:
    """Change devices of a pyATS testbed: {name: entry}, or {name: None} to remove it. Only their lines change."""
    import shutil
    import textwrap

    import yaml
    path = INVENTORY_FILE
    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text) or {}
    want = {str(k): v for k, v in data["devices"].items()}
    for name, item in changes.items():
        if item is None:
            want.pop(name, None)
        else:
            want[name] = item

    dump = lambda obj: yaml.safe_dump(obj, sort_keys=False, allow_unicode=True, default_flow_style=False, width=1000)
    node = next(v for k, v in yaml.compose(text).value if k.value == "devices")
    lines = text.splitlines()
    new = None
    if not node.flow_style and node.value and want:
        pad = " " * node.value[0][0].start_mark.column
        spans = {}
        for i, (key, val) in enumerate(node.value):
            end = node.value[i + 1][0].start_mark.line if i + 1 < len(node.value) else val.end_mark.line
            if val.end_mark.column and i + 1 == len(node.value):
                end += 1                                    # the file has no newline at its end
            end = min(end, len(lines))
            while end > key.start_mark.line + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")):
                end -= 1                                    # empty lines and comments belong to what comes next
            spans[str(key.value)] = (key.start_mark.line, end)
        last = max(end for _, end in spans.values())
        edits = []
        for name, item in changes.items():
            block = textwrap.indent(dump({name: item}), pad).splitlines() if item is not None else []
            if name in spans:
                edits.append((*spans[name], block))
            elif block:
                edits.append((last, last, block))
        for start, end, block in sorted(edits, key=lambda e: (e[0], e[1]), reverse=True):
            lines[start:end] = block
        new = "\n".join(lines) + "\n"
        try:                                                # never write something that says anything else
            check = yaml.safe_load(new)
            same = {str(k): v for k, v in check["devices"].items()} == want \
                and {k: v for k, v in check.items() if k != "devices"} == {k: v for k, v in data.items() if k != "devices"}
        except Exception:
            same = False
        if not same:
            new = None
    if new is None:                                         # an unusual layout: write the testbed again as a whole
        log.warning("inventory: %s written again as a whole, its comments are only in the .bak", path)
        new = dump({**data, "devices": want})

    bak = path.with_suffix(path.suffix + ".bak")
    try:
        shutil.copy2(path, bak)
        bak.chmod(0o600)
    except OSError as e:
        log.warning("inventory: failed to back up to %s: %s", bak, e)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(new, encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(path)
    log.info("inventory: %s changed in the pyATS testbed %s (backup at %s)", ", ".join(changes), path, bak)


def _pyats_raw() -> dict:
    import yaml
    with open(INVENTORY_FILE, "r", encoding="utf-8") as f:
        return {str(k): v for k, v in (yaml.safe_load(f) or {})["devices"].items()}


# ----------------------------------------------------------------- #
# 1.86.4: where the logins are kept. devices.yaml only has the names  #
# (%ENV{CAT9KV74_PASSWORD}); the values are in secrets.conf, the       #
# systemd drop-in of the service, or in secrets.yaml where there is    #
# no drop-in (Docker, the public site: one state folder per user).     #
# ----------------------------------------------------------------- #

SECRETS_CONF = Path(os.environ.get("SECRETS_CONF")
                    or "~/.config/systemd/user/hitech_automation_ai.service.d/secrets.conf").expanduser()
_CONF_LINE = re.compile(r'^\s*Environment="?([A-Za-z_][A-Za-z0-9_]*)=')
_REF = re.compile(r"^(?:\$env:|\$secret:)\S+$|%ENV\{[A-Za-z_][A-Za-z0-9_]*\}")
_REF_NAMES = re.compile(r"^\$(?:env|secret):(\S+)$|%ENV\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _uses_conf() -> bool:
    return os.environ.get("PUBLIC_MODE", "") != "1" and SECRETS_CONF.is_file()


def secrets_place() -> str:
    """The name of the file that keeps the logins, for the messages in the GUI."""
    return "secrets.conf" if _uses_conf() else "secrets.yaml"


def _stored_names() -> set:
    if _uses_conf():
        lines = SECRETS_CONF.read_text(encoding="utf-8").splitlines()
        return {m.group(1) for m in map(_CONF_LINE.match, lines) if m}
    return set(_load_secrets())


def _write_private(path: Path, text: str) -> None:
    """A file only its owner can read, written in one step."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _conf_quote(value: str) -> str:
    """For Environment="NAME=value": systemd reads \\ and " in quotes, and % as a specifier."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")


def _store_secrets(changes: dict) -> None:
    """Set variables ({name: value}) or remove them ({name: None}). They work at once, without a restart."""
    global _secrets_cache
    if not changes:
        return
    for name, value in changes.items():
        if value is not None and any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("host, username and password cannot have line breaks or control characters")
    if not _uses_conf():
        import yaml
        _secrets_cache = None
        data = dict(_load_secrets())
        for name, value in changes.items():
            data.pop(name, None)
            if value is not None:
                data[name] = value
        _write_private(SECRETS_FILE, yaml.safe_dump(data, sort_keys=False, allow_unicode=True))
        _secrets_cache = None
        return
    old = SECRETS_CONF.read_text(encoding="utf-8")
    left, lines = dict(changes), []
    for line in old.splitlines():
        m = _CONF_LINE.match(line)
        if m and m.group(1) in changes:
            value = left.pop(m.group(1), None)
            if value is not None:
                lines.append(f'Environment="{m.group(1)}={_conf_quote(value)}"')
            continue
        lines.append(line)
    new = [f'Environment="{n}={_conf_quote(v)}"' for n, v in left.items() if v is not None]
    if new:
        heads = [i for i, x in enumerate(lines) if x.strip().startswith("[")]
        if "[Service]" not in [x.strip() for x in lines]:
            lines += ["[Service]"]
            at = len(lines)
        else:                                               # the end of [Service]
            start = next(i for i, x in enumerate(lines) if x.strip() == "[Service]")
            at = next((i for i in heads if i > start), len(lines))
            while at > start + 1 and not lines[at - 1].strip():
                at -= 1
        lines[at:at] = new
    _write_private(SECRETS_CONF.with_name(SECRETS_CONF.name + ".bak"), old)
    _write_private(SECRETS_CONF, "\n".join(lines) + "\n")
    for name, value in changes.items():                     # this process, now
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    try:                                                    # systemd reads the file again: right after the next restart too
        import subprocess
        subprocess.run(["systemctl", "--user", "daemon-reload"], timeout=15, capture_output=True, check=False)
    except Exception as e:
        log.warning("inventory: systemctl --user daemon-reload: %s", e)


def _names_in(d: Device) -> set:
    return {a or b for ref in (d.raw_host_ref, d.raw_username_ref, d.raw_password_ref) for a, b in _REF_NAMES.findall(ref)}


def _var_base(name: str) -> str:
    base = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_").upper() or "DEVICE"
    return "DEV_" + base if base[0].isdigit() else base


def _keep_login_apart(d: Device, old: Optional[Device], others: list[Device], host_too: bool) -> dict:
    """Put names in place of the login of `d`; return {name: value} for the secrets file.
    Empty in the form = keep. A reference typed by the user ($env:NAME, $secret:NAME, %ENV{NAME}) stays."""
    taken = set().union(*[_names_in(o) for o in others]) if others else set()
    mine = _names_in(old) if old else set()
    stored, base, changes = _stored_names(), _var_base(d.name), {}

    def free(var: str) -> bool:
        return var not in taken and (var in mine or (var not in stored and var not in os.environ))

    for attr, suffix in (("username", "_USERNAME"), ("password", "_PASSWORD")):
        ref = getattr(d, f"raw_{attr}_ref")
        if not ref and old:
            ref = getattr(old, f"raw_{attr}_ref")
        if ref and not _REF.search(ref):
            var, n = base + suffix, 2
            m = re.fullmatch(r"%ENV\{(\w+)\}", getattr(old, f"raw_{attr}_ref")) if old else None
            if m and m.group(1).endswith(suffix) and m.group(1) in stored and m.group(1) not in taken:
                var = m.group(1)                            # its own variable (APIC_PASSWORD of apic1) gets the new value
            while not free(var):
                var, n = f"{base}_{n}{suffix}", n + 1
            changes[var] = ref
            ref = "%ENV{" + var + "}"
        setattr(d, f"raw_{attr}_ref", ref)
    if old and d.host == old.host:
        d.raw_host_ref = old.raw_host_ref
    elif host_too and _uses_conf() and not _REF.search(d.raw_host_ref) and free(base):
        changes[base] = d.raw_host_ref                      # as in the rest of a testbed: ip: "%ENV{CAT9KV74}"
        d.raw_host_ref = "%ENV{" + base + "}"
    return changes


def _forget_login(old: Optional[Device]) -> None:
    """Remove the variables of a device that no device uses any more (only its own: CAT9KV74, CAT9KV74_...)."""
    if not old:
        return
    base = _var_base(old.name)
    text = INVENTORY_FILE.read_text(encoding="utf-8")       # the whole file: also entries this app does not use (apic1)
    used = set(re.findall(r"(?:%ENV\{|\$env:|\$secret:)([A-Za-z_][A-Za-z0-9_]*)", text))
    gone = {n for n in _names_in(old) & _stored_names() if n not in used and (n == base or n.startswith(base + "_"))}
    _store_secrets({n: None for n in gone})


def add_or_update_device(new_device_dict: dict, force_format_switch: bool = False) -> Device:
    """Insert a new device or replace an existing one (matched by name).

    Returns the resulting Device. Raises ValueError on validation errors.

    A pyATS testbed stays a pyATS testbed (1.86.4). force_format_switch=True writes it as a flat list instead.
    An empty password for a device that is already there keeps its password.
    """
    name = (new_device_dict.get("name") or "").strip()
    host = (new_device_dict.get("host") or "").strip()
    if not name or not host:
        raise ValueError("name and host are required")
    if any(ord(c) < 32 or ord(c) == 127 for k in ("name", "host", "username", "password") for c in str(new_device_dict.get(k) or "")):
        raise ValueError("name, host, username and password cannot have line breaks or control characters")

    # Parse into a Device using the flat parser so all validation runs the same way
    proto = _parse_flat_entry(new_device_dict, 0)
    if proto is None:
        raise ValueError("Could not parse the supplied device fields")

    current = load_devices(force=True)
    old = next((d for d in current if d.name == name), None)
    others = [d for d in current if d.name != name]
    pyats = INVENTORY_FILE.exists() and _file_is_pyats_format(INVENTORY_FILE) and not force_format_switch
    secrets = _keep_login_apart(proto, old, others, host_too=pyats)
    _store_secrets(secrets)
    if pyats:
        raw = _pyats_raw()
        changes = {name: _pyats_item(proto, raw.get(name))}
        if proto.default:                                   # only one device is the default
            for other, item in raw.items():
                if other != name and isinstance(item, dict) and (item.get("custom") or {}).get("default"):
                    changes[other] = {**item, "custom": {k: v for k, v in item["custom"].items() if k != "default"}}
        _pyats_write(changes)
    else:
        if proto.default:
            for d in others:
                d.default = False
        _atomic_write_devices_yaml(others + [proto])
    reload_devices()
    _forget_login(old)
    return get_device(name) or proto


def delete_device(name: str) -> bool:
    """Remove a device by name. Returns True if found and removed."""
    current = load_devices(force=True)
    old = next((d for d in current if d.name == name), None)
    if INVENTORY_FILE.exists() and _file_is_pyats_format(INVENTORY_FILE):
        if name not in _pyats_raw():
            return False
        _pyats_write({name: None})
        reload_devices()
        _forget_login(old)
        return True
    new_list = [d for d in current if d.name != name]
    if len(new_list) == len(current):
        return False
    _atomic_write_devices_yaml(new_list)
    reload_devices()
    _forget_login(old)
    return True
