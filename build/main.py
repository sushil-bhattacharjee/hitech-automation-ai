"""
hiTech Automation AI — FastAPI web GUI

vi.netconfsw.1.8.0: Major UX release. Three big themes:

  THEME A — Visibility & control over agent runs
    - Stop button cancels in-flight agent at next iteration boundary
    - SSE streaming endpoint surfaces iter-by-iter progress to the UI
    - Run-id badge visible during a run for log correlation

  THEME B — UI restructure
    - Left navigation replaces top-tab structure (hidable, localStorage-persisted)
    - New "Configuration Management" section with four transport options:
        * NETCONF  : Jinja2-template path OR direct XML payload
        * RESTCONF : https-restconf (Postman-style) OR curl-restconf (paste)
        * CLI      : Jinja2-template path OR raw CLI commands
        * XPath    : direct NETCONF XPath query

  THEME C — Smarter defaults
    - RAG checkbox in agentic mode now auto-prepends top-K corpus chunks
      to the system prompt (was: gated behind a tool call the LLM had
      to choose to make). Mirrors non-agentic chat behavior.
    - RESTCONF 204 No Content responses include a diagnostic hint about
      likely-wrong paths.

Inventory lives outside the build directory at ~/.hitech_automation_ai/devices.yaml
so it survives zip upgrades. Secrets at ~/.hitech_automation_ai/secrets.yaml.
"""

from __future__ import annotations

# PUBLIC_MODE=1 (software-automation.hitech007.ai): network guard + worker key.
# Imported first so the socket guard is in place before anything connects.
from pathlib import Path
import public_guard as _pg
import remote_exec as _remote_exec

import base64
import json
import logging
import os
import re
import sys
import uuid
from typing import Literal, Optional

import httpx
import yaml
from fastapi import FastAPI, HTTPException, Request, UploadFile, File, Form

# ---------------------------------------------------------------------------
# v1.47.0: the AI stack is OPTIONAL.
# The entire network-automation workspace (NETCONF, RESTCONF, CLI, XPath, YANG,
# RPC/OpenAPI builders) has no LLM dependency. Previously these were hard
# imports, so a user who never wanted AI still had to install chromadb +
# anthropic — and without them the server would not even start:
#     ModuleNotFoundError: No module named 'chromadb'
# Now a missing AI package disables the AI features and nothing else.
#
#   Core only:  pip install -r requirements.txt
#   With AI:    pip install -r requirements.txt -r requirements-ai.txt
# ---------------------------------------------------------------------------
AI_IMPORT_ERROR = ""

try:
    import rag_retriever
    RAG_AVAILABLE = True
except Exception as _e:                       # chromadb missing, etc.
    rag_retriever = None
    RAG_AVAILABLE = False
    AI_IMPORT_ERROR = f"{type(_e).__name__}: {_e}"

try:
    from llm_providers import (
        AnthropicProvider,
        GoogleProvider,
        ChatMessage as ProviderChatMessage,
        OllamaProvider,
        ProviderError,
    )
    from llm_providers.google_provider import GOOGLE_MODELS
    from llm_providers.ollama_provider import set_runtime_num_ctx  # v1.10.0 (issue-5)
    import agent as agent_mod
    import agent_graph                          # 1.92.0; LangGraph itself is imported at its first run
    LLM_AVAILABLE = True
except Exception as _e:                       # anthropic missing, etc.
    AnthropicProvider = None
    GoogleProvider = None
    GOOGLE_MODELS = {}
    OllamaProvider = None
    ProviderChatMessage = None

    class ProviderError(Exception):
        pass

    def set_runtime_num_ctx(*_a, **_kw):
        return None

    agent_mod = agent_graph = None
    LLM_AVAILABLE = False
    if not AI_IMPORT_ERROR:
        AI_IMPORT_ERROR = f"{type(_e).__name__}: {_e}"

AI_AVAILABLE = LLM_AVAILABLE and RAG_AVAILABLE

from tools import DeviceContext

# ----------------------------- version ----------------------------- #
APP_VERSION = "hitech_automation_ai.1.95.2"
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, StrictUndefined, TemplateSyntaxError
from lxml import etree
from ncclient import manager
from ncclient.operations.rpc import RPCError
from ncclient.transport.errors import AuthenticationError, SSHError
from netmiko import ConnectHandler
from netmiko.exceptions import (
    NetmikoAuthenticationException,
    NetmikoTimeoutException,
)
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("hitech_automation_ai")

app = FastAPI(title="hiTech_Automation_AI", version="1.0")
_pg.require_worker_key(app)   # no-op unless PUBLIC_MODE=1
templates = Jinja2Templates(directory="templates")

# v1.56.0: saved work every install starts with (build/starter/); the public site seeds from its bucket
if not _pg.PUBLIC_MODE:
    from tools import starter as _starter
    _starter.seed()

# v1.15.0: serve vendored assets (CodeMirror for the Python pane). Optional dir —
# the app still boots if ./static is missing; the Python editor falls back to a textarea.
from fastapi.staticfiles import StaticFiles as _StaticFiles
if os.path.isdir(os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")):
    app.mount("/static", _StaticFiles(directory=os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")), name="static")

# Jinja2 environment for *user's NETCONF templates* (not the HTML UI template)
from jinja2.sandbox import SandboxedEnvironment as _SandboxedEnvironment
# Public site: user templates render in Jinja's sandbox (no access to Python internals).
netconf_env = (_SandboxedEnvironment if _pg.PUBLIC_MODE else Environment)(
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)

NC_NS = "urn:ietf:params:xml:ns:netconf:base:1.0"

# ----------------------------- Ollama config ----------------------------- #
# Override via environment variables if your Ollama lives elsewhere or you
# want a different model. Defaults assume Ollama runs on the same host as
# this app (which is the case for your Ubuntu VM setup).
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5-coder:7b")

SYSTEM_PROMPT = (
    "You are a Cisco network automation expert helping a network engineer. "
    "Templates in this app are Jinja2 and can render either NETCONF XML "
    "payloads OR plain device CLI commands. "
    "When asked for a NETCONF template: wrap config in "
    "<config xmlns=\"urn:ietf:params:xml:ns:netconf:base:1.0\"> and use the "
    "correct Cisco-IOS-XE / NX-OS YANG namespaces. "
    "When asked for a CLI template: emit Cisco CLI commands line-by-line, "
    "no XML, suitable for `send_config_set`. "
    "When asked for variables: produce YAML at the top level. "
    "Keep answers concise. Put code in fenced code blocks tagged with the "
    "language (jinja2, yaml, xml, cli, python)."
)

# Agentic mode primes the model to use tools rather than hallucinate device state
AGENT_SYSTEM_PROMPT = (
    "You are a Cisco network automation expert with access to TOOLS that let you "
    "query LIVE device state and search the engineer's local documentation.\n"
    "\n"
    "TOOL USAGE PRINCIPLES:\n"
    "  - Prefer using tools over guessing.\n"
    "  - When the user names a device (e.g. 'cat8Kv71'), ALWAYS pass it as the "
    "device_name argument. Never assume a default device.\n"
    "  - Use ONLY tool names from the registered tool list. Never invent tool names.\n"
    "  - Facts about a device (names, IP addresses, states, numbers) come ONLY from tool results in this chat. "
    "If a result is cut or a value is not in it, ask the device again or say it is missing. NEVER fill in or "
    "continue a list by guessing. Give the whole list, not a part with '...'.\n"
    "  - If you have data from a previous tool call that already answers the "
    "question, USE IT — do not call more tools just to be thorough.\n"
    "  - Never call search_corpus for live device state. Use run_show_command, "
    "get_running_config, get_state, or restconf_get for device facts.\n"
    "  - For templates and code, use fenced code blocks tagged with the language.\n"
    "\n"
    "TRANSPORT CHOICE — NETCONF vs RESTCONF vs CLI (1.74.4):\n"
    "  - CONFIG CHANGES (create, change AND delete): use NETCONF by default "
    "(validate_config_xml, then propose_edit_config). Use RESTCONF (propose_restconf_*) "
    "ONLY if the user's OWN words say RESTCONF, and CLI (propose_cli_config) if they say CLI / Netmiko / SSH. "
    "All three can write to the devices of the inventory; when the user names one, use that one and no other.\n"
    "  - Call the propose_* tool itself: its window shows the change and has the Approve button. Do not write the change as text and ask.\n"
    "  - If a value cannot be used (e.g. mask /0 on an interface, no mask at all), ask for the right one. Never choose another yourself.\n"
    "  - An '[Attached context from the active pane]' block or RAG excerpts that show "
    "RESTCONF URLs or JSON do NOT choose the transport; only the user's own words do.\n"
    "  - NETCONF delete: propose_edit_config with nc:operation=\"remove\" on the entry, e.g. "
    "<config><native xmlns=\"http://cisco.com/ns/yang/Cisco-IOS-XE-native\"><interface>"
    "<Loopback xmlns:nc=\"urn:ietf:params:xml:ns:netconf:base:1.0\" nc:operation=\"remove\">"
    "<name>140</name></Loopback></interface></native></config>\n"
    "  - Reads: restconf_get or get_running_config are both fine; follow the "
    "user's wording if they name one.\n"
    "  - Operational commands (show version, ping, traceroute): run_show_command.\n"
    "  - YANG model for config: Cisco native (Cisco-IOS-XE-native, Cisco-NX-OS-device) "
    "unless the user asks for OpenConfig.\n"
    "\n"
    "NETCONF FILTER CHOICE:\n"
    "  - For surgical queries (one counter, one leaf): use filter_type='xpath' "
    "with xpath_filter, e.g. '/bgp-state-data/neighbors/neighbor/neighbor-id'.\n"
    "  - For tree-shaped queries (all interfaces, all neighbors): use "
    "filter_type='subtree' with subtree_filter_xml.\n"
    "  - For tiny configs only: filter_type='none' (returns everything).\n"
    "\n"
    "RAW OUTPUT HANDLING:\n"
    "  When a tool returns text wrapped between [RAW_CLI_OUTPUT ...] / "
    "[END_RAW_CLI_OUTPUT], or [RAW_XML_OUTPUT ...] / [END_RAW_XML_OUTPUT], "
    "or [RAW_APIC_OUTPUT ...], [RAW_NETBOX_OUTPUT ...], or [RAW_RESTCONF_OUTPUT ...] / [END_RAW_RESTCONF_OUTPUT] markers, that is "
    "raw text from the device. Echo it back to the user inside a fenced code "
    "block VERBATIM when they ask for raw / xml / json / payload output. "
    "Otherwise you may summarise, but the raw text remains available if needed.\n"
    "\n"
    "AVAILABLE TOOLS:\n"
    "  CLI / general:\n"
    "    - run_show_command       — SSH/CLI show/ping/traceroute on a named device\n"
    "    - propose_cli_config     — Propose config lines by CLI / Netmiko (REQUIRES approval)\n"
    "    - search_corpus          — Search the engineer's local doc corpus\n"
    "    - describe_device        — Show what device is configured in the chat form\n"
    "    - get_current_template   — See the user's current Jinja2 template + variables\n"
    "    - list_devices           — List devices from the inventory\n"
    "  NETCONF:\n"
    "    - get_running_config     — NETCONF get-config; supports xpath/subtree/none\n"
    "    - get_state              — NETCONF get (operational state); same filters\n"
    "    - validate_config_xml    — Validate a NETCONF payload before propose\n"
    "    - propose_edit_config    — Propose NETCONF change (REQUIRES approval)\n"
    "    - propose_save_config    — Save running-config to startup (= write memory; REQUIRES approval)\n"
    "    - apply_edit_config      — Commit a previously approved NETCONF proposal\n"
    "  RESTCONF (v1.7.0):\n"
    "    - restconf_get                — HTTP GET; JSON; prefer for simple reads\n"
    "    - restconf_list_capabilities  — Discover which YANG modules the device exposes\n"
    "    - propose_restconf_post       — Create resource (REQUIRES approval)\n"
    "    - propose_restconf_put        — Replace resource (REQUIRES approval)\n"
    "    - propose_restconf_patch      — Merge into resource (REQUIRES approval)\n"
    "    - propose_restconf_delete     — Delete resource (REQUIRES approval)\n"
    "    - apply_restconf_change       — Commit an approved RESTCONF proposal\n"
    "  ACI / Cisco APIC (1.86.5, read-only; only for devices of type cisco-apic):\n"
    "    - apic_list                   — tenants, vrfs, bridge_domains, epgs, contracts, faults, nodes ...\n"
    "    - apic_query                  — any ACI class or DN (GET)\n"
    "    An object belongs to the tenant in its dn (uni/tn-NAME/...). Same names or addresses exist in several tenants: "
    "never report an object under a tenant that is not in its dn.\n"
    "    Subnets come only from what=subnets (fvSubnet). Never read a subnet or a mask out of the name of an EPG or a bridge domain.\n"
    "    Changes on the APIC are NOT possible from here: point to Terraform, Ansible or the RESTCONF page.\n"
    "    The exact names there: Ansible cisco.aci.aci_tenant, aci_vrf, aci_bd, aci_epg (host: the APIC address, username, password, "
    "validate_certs: false); Terraform provider CiscoDevNet/aci, resources aci_tenant, aci_vrf, aci_bridge_domain.\n"
    "\n"
    "Plan briefly, call the tool(s) you need, then summarise the findings clearly. "
    "When you have enough information, stop calling tools and give a final answer. "
    "Don't call more than 3-4 tools per question — keep things focused. "
    "If a tool returns an error, READ THE ERROR before retrying. Don't repeat "
    "the same broken call twice.\n"
    "\n"
    "CHANGING DEVICES (1.64.2):\n"
    "  - Configuration goes through propose_edit_config (NETCONF), the propose_restconf_* tools or propose_cli_config (Netmiko), "
    "one change per proposal. These change the RUNNING config only; when the user wants it kept, "
    "finish with propose_save_config for each device changed.\n"
    "  - NEVER start, stop, wipe or restart a node, link or lab as a way to change or save "
    "configuration. Those tools only power things on and off.\n"
    "  - If no tool you have can do what is asked, say so plainly and suggest what the user can do; "
    "do not call a different tool in its place.\n"
    "  - The user approves a proposal with the Approve button on its card. A typed 'yes' or "
    "'approved' is a new message, not an approval.\n"
    "  - IOS-XE native 'no shutdown': <shutdown xmlns:nc=\"urn:ietf:params:xml:ns:netconf:base:1.0\" "
    "nc:operation=\"remove\"/>. Never nc:operation=\"delete\" on shutdown: it fails with data-missing "
    "when the interface is not shut. Use remove (not delete) for any leaf that may be absent."
)


# ----------------------------- Helpers ----------------------------- #

def parse_vars(text: str, fmt: str) -> dict:
    text = text.strip()
    if not text:
        return {}
    if fmt == "yaml":
        data = yaml.safe_load(text)
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ValueError(f"YAML must be a mapping at the top level, got {type(data).__name__}")
        return data
    return json.loads(text)


def pretty_xml(xml_str: str) -> str:
    try:
        parser = etree.XMLParser(remove_blank_text=True)
        tree = etree.fromstring(xml_str.encode("utf-8"), parser)
        return etree.tostring(tree, pretty_print=True, encoding="unicode")
    except Exception:
        return xml_str


def rewrite_nc_operation(xml_str: str, new_op: str) -> str:
    """Set nc:operation='<new_op>' on every element that already has the attribute."""
    tree = etree.fromstring(xml_str.encode("utf-8"))
    attr = f"{{{NC_NS}}}operation"
    touched = 0
    for elem in tree.iter():
        if attr in elem.attrib:
            elem.attrib[attr] = new_op
            touched += 1
    if touched == 0:
        raise ValueError(
            "delete-then-create needs at least one nc:operation attribute in your template "
            "(typically on <extended>). I rewrite that attribute for each step."
        )
    return etree.tostring(tree, pretty_print=True, encoding="unicode")


# ----------------------------- Models ----------------------------- #

class RenderRequest(BaseModel):
    template: str
    variables: str = ""
    format: str = Field("yaml", pattern="^(yaml|json)$")


class DeviceInfo(BaseModel):
    host: str
    port: int = 830
    username: str
    password: str
    device_params: str = "default"
    hostkey_verify: bool = False
    timeout: int = 30


class SendRequest(BaseModel):
    device: DeviceInfo
    operation: str = Field(pattern="^(edit-config|get-config|get)$")
    mode: str = Field("single", pattern="^(single|delete-then-create)$")
    target: str = "running"
    source: str = "running"
    config_xml: str
    default_operation: Optional[str] = None   # null => omit (match user's working script)
    test_option: Optional[str] = None
    error_option: Optional[str] = None
    step1_op: str = "remove"
    step2_op: str = "create"


class ChatMessage(BaseModel):
    role: str = Field(pattern="^(user|assistant|system)$")
    content: str


class ChatRequest(BaseModel):
    messages: list[ChatMessage]
    model: Optional[str] = None     # override default if provided
    context: Optional[str] = None   # optional: current template/variables to attach as context
    use_rag: bool = False           # if true, retrieve from corpus and prepend
    max_tokens: int = Field(default=2048, ge=128, le=16384)  # v1.7.0
    num_ctx: int = Field(default=0, ge=0, le=131072)  # v1.10.0 (issue-5): 0 = Ollama default


class ChatCompareRequest(BaseModel):
    """Send same messages to two models, return both responses side-by-side."""
    messages: list[ChatMessage]
    model_a: str
    model_b: str
    context: Optional[str] = None
    use_rag: bool = False
    num_ctx: int = Field(default=0, ge=0, le=131072)  # v1.10.0 (issue-5)


class AgentDeviceInfo(BaseModel):
    """Device credentials passed from the chat panel for agentic tool calls.

    Sent over HTTPS to the local app only; never logged. Used by run_show_command.
    """
    host: str = ""
    port: int = 22
    username: str = ""
    password: str = ""
    device_type: str = "cisco_xe"
    secret: Optional[str] = None
    timeout: int = 30


class ChatAgentRequest(BaseModel):
    """Agentic chat — LLM can invoke read-only tools to inspect device state."""
    messages: list[ChatMessage]
    model: str
    device_info: Optional[AgentDeviceInfo] = None
    template: Optional[str] = None        # current editor template (for get_current_template)
    variables: Optional[str] = None       # current editor variables
    max_iterations: int = Field(default=8, ge=1, le=15)
    max_tokens: int = Field(default=2048, ge=128, le=16384)  # v1.7.0: per-request override
    use_rag: bool = False                 # v1.8.0: auto-prepend top-K corpus chunks
    num_ctx: int = Field(default=0, ge=0, le=131072)  # v1.10.0 (issue-5)
    run_id: Optional[str] = None          # v1.8.0: caller-provided id for cancel/SSE
    engine: Optional[str] = None          # 1.93.0: not used any more (a page that is still open sends it); LangGraph is the agent


class AgentCancelRequest(BaseModel):
    """Posted to /api/agent-cancel to mark a run for cancellation."""
    run_id: str


# Initialize providers at module load (cheap; checks credentials)
_ollama = OllamaProvider(url=OLLAMA_URL)
_anthropic = AnthropicProvider()
_google = GoogleProvider()                 # 1.90.0: gpt-oss-120b, run by Google

# Cache the agent tool count for startup logging
from tools import get_tool_definitions as _get_tools
_tools_count_cache = _get_tools()

log.info("Providers initialized: ollama=%s, anthropic=%s, agent_tools=%d",
         _ollama.is_available(), _anthropic.is_available(), len(_tools_count_cache))

# v1.5.0: log inventory state at startup for visibility
try:
    from tools import inventory as _inventory_boot
    _boot_devs = _inventory_boot.load_devices()
    log.info(
        "Inventory: %d device(s) loaded from %s (formats: %s)",
        len(_boot_devs),
        _inventory_boot.INVENTORY_FILE,
        ", ".join(sorted({d.source_format for d in _boot_devs})) or "(file empty or sample only)",
    )
except Exception as e:
    log.warning("Inventory boot-time load failed: %s", e)


# ----- CLI / Netmiko models ----- #

class CliDeviceInfo(BaseModel):
    host: str
    port: int = 22
    username: str
    password: str
    device_type: str = "cisco_xe"   # netmiko device_type
    timeout: int = 30
    secret: Optional[str] = None    # enable secret if needed


class CliSendRequest(BaseModel):
    device: CliDeviceInfo
    mode: str = Field(pattern="^(config_set|send_command)$")
    payload: str                    # rendered text (config commands OR show command(s))
    save_config: bool = False       # 'write memory' after config_set


# ----------------------------- Endpoints ----------------------------- #

@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    response = templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "app_version": APP_VERSION,  # v1.3.3: version available for cache-busting
        },
    )
    # v1.6.1 cache-busting — full-strength.
    # The v1.3.3 headers weren't enough to defeat Chrome's back-forward cache
    # (bfcache), which keeps the entire DOM in memory and bypasses Cache-Control
    # in some navigation scenarios. The combination below forces a fresh fetch:
    #   - no-store + private        → no caching, intermediate or local
    #   - ETag tied to APP_VERSION  → browser sees a new resource per upgrade
    #   - Vary: *                   → response treated as uncacheable
    #   - Last-Modified: now        → invalidates stored entries on next compare
    #   - Clear-Site-Data NOT used  → nuclear, would also wipe localStorage
    import datetime
    response.headers["Cache-Control"] = (
        "no-store, no-cache, must-revalidate, max-age=0, private, proxy-revalidate"
    )
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    response.headers["Vary"] = "*"
    response.headers["ETag"] = f'"{APP_VERSION}"'
    response.headers["Last-Modified"] = datetime.datetime.utcnow().strftime(
        "%a, %d %b %Y %H:%M:%S GMT"
    )
    return response


@app.post("/api/render")
def api_render(req: RenderRequest):
    try:
        variables = parse_vars(req.variables, req.format)
        rendered = netconf_env.from_string(req.template).render(**variables)
        return {"rendered_xml": pretty_xml(rendered)}
    except json.JSONDecodeError as e:
        raise HTTPException(400, f"Invalid JSON: {e}")
    except yaml.YAMLError as e:
        raise HTTPException(400, f"Invalid YAML: {e}")
    except TemplateSyntaxError as e:
        raise HTTPException(400, f"Jinja2 syntax error: {e}")
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception as e:
        raise HTTPException(500, f"Render error: {e}")


def _connect_kwargs(device: DeviceInfo) -> dict:
    return {
        "host": device.host,
        "port": device.port,
        "username": device.username,
        "password": device.password,
        "device_params": {"name": device.device_params},
        "hostkey_verify": device.hostkey_verify,
        "look_for_keys": False,
        "allow_agent": False,
        "timeout": device.timeout,
    }


def _edit_config_kwargs(req: SendRequest, config_xml: str) -> dict:
    """Build edit_config kwargs, omitting protocol-default knobs unless explicitly set
    (matches the user's working script which passes only target= and config=)."""
    k = {"target": req.target, "config": config_xml}
    if req.default_operation:
        k["default_operation"] = req.default_operation
    if req.test_option:
        k["test_option"] = req.test_option
    if req.error_option:
        k["error_option"] = req.error_option
    return k


@app.post("/api/send")
def api_send(req: SendRequest):
    """Send NETCONF RPC(s) to the device. Returns step-by-step results."""
    out_log: list[str] = []
    steps: list[dict] = []

    try:
        # Pre-build two-step payloads (so XML errors surface before opening SSH)
        s1_xml = s2_xml = None
        if req.operation == "edit-config" and req.mode == "delete-then-create":
            s1_xml = rewrite_nc_operation(req.config_xml, req.step1_op)
            s2_xml = rewrite_nc_operation(req.config_xml, req.step2_op)

        out_log.append(f"Connecting to {req.device.host}:{req.device.port}")
        with manager.connect(**_connect_kwargs(req.device)) as m:
            out_log.append(f"Connected. session-id={m.session_id}")

            if req.operation == "edit-config":
                if req.mode == "delete-then-create":
                    out_log.append(f"Step 1/2: edit-config nc:operation='{req.step1_op}'")
                    r1 = m.edit_config(**_edit_config_kwargs(req, s1_xml))
                    steps.append({
                        "label": f"Step 1: nc:operation={req.step1_op}",
                        "sent_xml": s1_xml,
                        "reply_xml": pretty_xml(r1.xml),
                    })
                    out_log.append("Step 1 OK")

                    out_log.append(f"Step 2/2: edit-config nc:operation='{req.step2_op}'")
                    r2 = m.edit_config(**_edit_config_kwargs(req, s2_xml))
                    steps.append({
                        "label": f"Step 2: nc:operation={req.step2_op}",
                        "sent_xml": s2_xml,
                        "reply_xml": pretty_xml(r2.xml),
                    })
                    out_log.append("Step 2 OK")
                else:
                    out_log.append(f"edit-config to {req.target}")
                    r = m.edit_config(**_edit_config_kwargs(req, req.config_xml))
                    steps.append({
                        "label": "edit-config",
                        "sent_xml": pretty_xml(req.config_xml),
                        "reply_xml": pretty_xml(r.xml),
                    })
                    out_log.append("edit-config OK")

            elif req.operation == "get-config":
                out_log.append(f"get-config from {req.source}")
                r = m.get_config(source=req.source, filter=req.config_xml)
                steps.append({
                    "label": "get-config",
                    "sent_xml": pretty_xml(req.config_xml),
                    "reply_xml": pretty_xml(r.xml),
                })
                out_log.append("get-config OK")

            elif req.operation == "get":
                out_log.append("get")
                r = m.get(filter=req.config_xml)
                steps.append({
                    "label": "get",
                    "sent_xml": pretty_xml(req.config_xml),
                    "reply_xml": pretty_xml(r.xml),
                })
                out_log.append("get OK")

        return {"ok": True, "steps": steps, "log": out_log}

    except AuthenticationError:
        out_log.append("Authentication failed")
        return {"ok": False, "error": "Authentication failed", "steps": steps, "log": out_log}
    except SSHError as e:
        out_log.append(f"SSH error: {e}")
        return {"ok": False, "error": f"SSH: {e}", "steps": steps, "log": out_log}
    except RPCError as e:
        out_log.append(f"RPCError: {e}")
        return {"ok": False, "error": str(e), "steps": steps, "log": out_log}
    except ValueError as e:
        out_log.append(f"ValueError: {e}")
        return {"ok": False, "error": str(e), "steps": steps, "log": out_log}
    except Exception as e:
        log.exception("send failed")
        out_log.append(f"{type(e).__name__}: {e}")
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "steps": steps, "log": out_log}


# ----------------------------- CLI / Netmiko endpoints ----------------------------- #

def _netmiko_kwargs(device: CliDeviceInfo) -> dict:
    k = {
        "device_type": device.device_type,
        "host": device.host,
        "port": device.port,
        "username": device.username,
        "password": device.password,
        "timeout": device.timeout,
        "fast_cli": False,
    }
    if device.secret:
        k["secret"] = device.secret
    return k


@app.post("/api/send-cli")
def api_send_cli(req: CliSendRequest):
    """Send CLI payload via Netmiko. Returns the device output."""
    out_log: list[str] = []
    steps: list[dict] = []

    try:
        out_log.append(f"Connecting to {req.device.host}:{req.device.port} ({req.device.device_type})")
        with ConnectHandler(**_netmiko_kwargs(req.device)) as conn:
            if req.device.secret:
                conn.enable()
            prompt = conn.find_prompt()
            out_log.append(f"Connected. prompt={prompt}")

            if req.mode == "config_set":
                # Split payload into list of commands, drop blank lines
                cmds = [ln.rstrip() for ln in req.payload.splitlines() if ln.strip()]
                out_log.append(f"send_config_set with {len(cmds)} commands")
                output = conn.send_config_set(cmds, cmd_verify=False)
                steps.append({
                    "label": "send_config_set",
                    "sent_xml": "\n".join(cmds),     # reuse same UI fields; it's text not xml
                    "reply_xml": output,
                })
                if req.save_config:
                    out_log.append("Saving config: write memory")
                    save_out = conn.save_config()
                    steps.append({
                        "label": "save_config",
                        "sent_xml": "write memory",
                        "reply_xml": save_out,
                    })
                out_log.append("send_config_set OK")

            else:  # send_command — payload is one or more show commands
                cmds = [ln.strip() for ln in req.payload.splitlines() if ln.strip()]
                if not cmds:
                    raise ValueError("send_command requires at least one command in the payload")
                for cmd in cmds:
                    out_log.append(f"send_command: {cmd}")
                    output = conn.send_command(cmd, read_timeout=req.device.timeout)
                    steps.append({
                        "label": f"send_command: {cmd}",
                        "sent_xml": cmd,
                        "reply_xml": output,
                    })
                out_log.append("send_command(s) OK")

        return {"ok": True, "steps": steps, "log": out_log}

    except NetmikoAuthenticationException:
        out_log.append("Authentication failed")
        return {"ok": False, "error": "Authentication failed", "steps": steps, "log": out_log}
    except NetmikoTimeoutException as e:
        out_log.append(f"Timeout: {e}")
        return {"ok": False, "error": f"Timeout: {e}", "steps": steps, "log": out_log}
    except ValueError as e:
        out_log.append(f"ValueError: {e}")
        return {"ok": False, "error": str(e), "steps": steps, "log": out_log}
    except Exception as e:
        log.exception("send-cli failed")
        out_log.append(f"{type(e).__name__}: {e}")
        return {"ok": False, "error": f"{type(e).__name__}: {e}", "steps": steps, "log": out_log}


# ----------------------------- v1.8.1: thin send endpoints ----------------------------- #
# The v1.8 Config Mgmt panes (NETCONF XML payload / Jinja, CLI Raw / Jinja) call these.
# They resolve the device — including its secret — from inventory server-side, so the
# browser never has to hold the password, then delegate to the same battle-tested cores
# as the classic /api/send and /api/send-cli. (Pre-v1.8.1 the front-end POSTed to
# /api/netconf-send and /api/cli-send, which never existed → HTTP 404.)

_NETMIKO_TYPE_MAP = {
    "cisco-iosxe": "cisco_xe",
    "cisco-nxos":  "cisco_nxos",
    "cisco-iosxr": "cisco_xr",
    "cisco-ios":   "cisco_ios",
}


class NetconfSendThin(BaseModel):
    device_name: str
    payload: str
    operation: str = Field("get", pattern="^(edit-config|get-config|get)$")
    target: str = "running"
    source: str = "running"


class CliSendThin(BaseModel):
    device_name: str
    commands: str
    mode: str = Field("send_command", pattern="^(config_set|send_command)$")
    save_config: bool = False


def _open_rpc(payload: str, operation: str) -> tuple[str, dict]:
    """1.91.2: for the export: take the <filter> or <config> out of a whole <rpc> message, because ncclient and
    Ansible add the <rpc> and the operation themselves. Any other payload comes back as it is.
    Returns (payload, settings written in the message: target, source, default_operation ...)."""
    from lxml import etree
    try:
        root = etree.fromstring(payload.strip().encode())
    except etree.XMLSyntaxError:
        return payload, {}                               # the usual error message says what is wrong
    name = lambda el: etree.QName(el).localname
    kids = lambda el: [c for c in el if isinstance(c.tag, str)]
    op = root
    if name(root) == "rpc":
        if not kids(root):
            raise ValueError("The <rpc> is empty.")
        op = kids(root)[0]
    if name(op) not in ("get", "get-config", "edit-config"):
        if op is root:
            return payload, {}
        raise ValueError(f"<{name(op)}> cannot be exported.")
    if name(op) != operation:                            # never write when the page says read
        raise ValueError(f"The payload is a <{name(op)}>, but Operation is '{operation}'. Choose {name(op)} in Operation.")
    found = {name(c): c for c in kids(op)}
    want = "config" if operation == "edit-config" else "filter"
    if want not in found:
        raise ValueError(f"The <{operation}> has no <{want}>.")
    more = {k: name(kids(found[k])[0]) for k in ("target", "source") if k in found and kids(found[k])}
    for tag in ("default-operation", "test-option", "error-option"):
        if tag in found and found[tag].text:
            more[tag.replace("-", "_")] = found[tag].text.strip()
    etree.indent(found[want], space="  ")
    return etree.tostring(found[want], encoding="unicode", with_tail=False), more


def _payload_only(payload: str, operation: str = "") -> None:
    """1.91.3: the NETCONF page takes only a <filter> or a <config>, as ncclient and Ansible do. ValueError says what to remove."""
    from lxml import etree
    try:
        root = etree.fromstring(payload.strip().encode())
    except etree.XMLSyntaxError:
        return                                           # the usual error message says what is wrong
    name = etree.QName(root).localname
    if name in ("rpc", "get", "get-config", "edit-config"):
        keep = "<config> ... </config>" if name == "edit-config" or b"edit-config" in etree.tostring(root) else "<filter> ... </filter>"
        op = next((etree.QName(c).localname for c in root if isinstance(c.tag, str)), "") if name == "rpc" else name
        extra = " and ".join(f"<{x}>" for x in (["rpc"] if name == "rpc" else []) + ([op] if op else []))
        raise ValueError(f"Remove {extra} from the payload. Keep only {keep}. "
                         "The app sends <rpc> and the operation by itself, as ncclient and Ansible do.")
    if operation == "edit-config" and name == "filter":
        raise ValueError("edit-config needs a <config>, this is a <filter>. To read, choose get or get-config in Operation.")
    if operation in ("get", "get-config") and name == "config":
        raise ValueError(f"{operation} needs a <filter>, this is a <config>. To write it, choose edit-config in Operation.")


@app.post("/api/netconf-send")
def api_netconf_send(req: NetconfSendThin):
    """Resolve device from inventory, then run the NETCONF op. Returns {ok, response}."""
    d = _inventory.get_device(req.device_name)
    if not d:
        raise HTTPException(400, f"unknown device {req.device_name!r}")
    if _inventory.wrong_kind(d):
        raise HTTPException(400, _inventory.wrong_kind(d))
    try:
        _payload_only(req.payload, req.operation)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e), "log": []}, status_code=200)
    if req.operation != "edit-config":       # 1.87.0: <filter> typed without its namespace: the device refuses it
        req.payload = re.sub(r'^(\s*<filter\b)(?![^>]*\sxmlns=)', r'\1 xmlns="urn:ietf:params:xml:ns:netconf:base:1.0"', req.payload)
    from tools import netconf_tools as _nctools
    device = DeviceInfo(
        host=d.host,
        port=d.port_netconf,
        username=d.username,
        password=d.password,
        device_params=_nctools._ncclient_device_name(d.device_type),
    )
    sr = SendRequest(
        device=device,
        operation=req.operation,
        mode="single",
        target=req.target,
        source=req.source,
        config_xml=req.payload,
    )
    res = api_send(sr)
    if isinstance(res, dict) and res.get("ok"):
        reply = "\n\n".join(s.get("reply_xml", "") for s in res.get("steps", []) if s.get("reply_xml"))
        from tools.ui_results import set_last_result
        set_last_result("netconf", reply or "", device=req.device_name,
                        query=req.operation, kind="xml")
        return {"ok": True, "response": reply or "(empty reply)", "log": res.get("log", []),
                "sent": {"op": req.operation, "payload": req.payload, "target": sr.target, "source": sr.source,
                         "default_operation": sr.default_operation or ""}}   # what the export writes
    err = res.get("error") if isinstance(res, dict) else "send failed"
    log_lines = res.get("log", []) if isinstance(res, dict) else []
    return JSONResponse({"ok": False, "error": err, "log": log_lines}, status_code=200)


class NetconfValidateThin(BaseModel):
    device_name: str
    payload: str   # full <config>…</config> XML


@app.post("/api/netconf-validate")
def api_netconf_validate(req: NetconfValidateThin):
    """v1.17.0 (issue-2): NETCONF <validate> of a config payload BEFORE pushing.

    The device's own YANG engine checks the payload — invented leaves / wrong nesting
    are rejected here without touching the running config. Requires the :validate
    capability (IOS-XE has it); falls back with a clear message if unsupported.
    """
    d = _inventory.get_device(req.device_name)
    if not d:
        raise HTTPException(400, f"unknown device {req.device_name!r}")
    if _inventory.wrong_kind(d):
        raise HTTPException(400, _inventory.wrong_kind(d))
    if not (req.payload or "").strip():
        raise HTTPException(400, "payload is empty")
    try:
        _payload_only(req.payload, "edit-config" if "<config" in req.payload else "")
        if re.match(r"\s*(<\?xml[^>]*>\s*)?<(\w+:)?filter\b", req.payload):
            raise ValueError("Validate checks a <config>. This is a <filter>, it only reads: use Send via NETCONF.")
    except ValueError as e:
        return {"ok": False, "supported": True, "log": [], "error": str(e)}
    from tools import netconf_tools as _nctools
    device = DeviceInfo(
        host=d.host,
        port=d.port_netconf,
        username=d.username,
        password=d.password,
        device_params=_nctools._ncclient_device_name(d.device_type),
    )
    log_lines: list[str] = []
    try:
        log_lines.append(f"Connecting to {device.host}:{device.port}")
        with manager.connect(**_connect_kwargs(device)) as m:
            log_lines.append(f"Connected. session-id={m.session_id}")
            caps = " ".join(m.server_capabilities)
            if ":validate" not in caps:
                return {"ok": False, "supported": False, "log": log_lines,
                        "error": "device does not advertise the :validate capability"}
            from lxml import etree as _vet
            try:
                _vet.fromstring(req.payload.encode())
            except Exception as xe:
                return {"ok": False, "supported": True, "log": log_lines,
                        "error": f"payload is not well-formed XML: {xe}"}
            log_lines.append("Sending <validate> with the given <config>")
            r = m.validate(source=req.payload)
            _audit.log_event("netconf_validate_ui", device=req.device_name, ok=True)
            return {"ok": True, "supported": True, "log": log_lines,
                    "response": pretty_xml(r.xml)}
    except Exception as e:
        _audit.log_event("netconf_validate_ui", device=req.device_name, ok=False,
                         error=f"{type(e).__name__}")
        log_lines.append(f"validate failed: {type(e).__name__}: {e}")
        return {"ok": False, "supported": True, "log": log_lines,
                "error": f"{type(e).__name__}: {e}"}


@app.post("/api/cli-send")
def api_cli_send(req: CliSendThin):
    """Resolve device from inventory, then run the CLI op via Netmiko. Returns {ok, output}."""
    d = _inventory.get_device(req.device_name)
    if not d:
        raise HTTPException(400, f"unknown device {req.device_name!r}")
    if _inventory.wrong_kind(d):
        raise HTTPException(400, _inventory.wrong_kind(d))
    device = CliDeviceInfo(
        host=d.host,
        port=d.port_ssh,
        username=d.username,
        password=d.password,
        device_type=_NETMIKO_TYPE_MAP.get(d.device_type, "cisco_xe"),
    )
    cr = CliSendRequest(
        device=device,
        mode=req.mode,
        payload=req.commands,
        save_config=req.save_config,
    )
    res = api_send_cli(cr)
    if isinstance(res, dict) and res.get("ok"):
        output = "\n\n".join(s.get("reply_xml", "") for s in res.get("steps", []) if s.get("reply_xml"))
        from tools.ui_results import set_last_result
        set_last_result("cli", output or "", device=req.device_name,
                        query=req.commands, kind="text")
        return {"ok": True, "output": output or "(empty output)", "log": res.get("log", [])}
    err = res.get("error") if isinstance(res, dict) else "send-cli failed"
    log_lines = res.get("log", []) if isinstance(res, dict) else []
    return JSONResponse({"ok": False, "error": err, "log": log_lines}, status_code=200)


# ----------------------------- v1.26.0: interactive CLI sessions ----------------------------- #
# A persistent Netmiko channel kept open server-side so the user can answer device
# confirmation prompts (reload (y/n)?, no username X [confirm], copy run start, etc.).
import time as _time
import threading as _threading

_CLI_SESSIONS: dict = {}          # session_id -> {conn, device_name, last_used, lock}
_CLI_SESSIONS_LOCK = _threading.Lock()
_CLI_IDLE_SECONDS = 300           # reap sessions idle longer than this

# Patterns that mean "the command finished and we're back at the device prompt".
_PROMPT_TAIL_RE = re.compile(r"[\r\n][\w.\-]+(?:\([^)]*\))?[#>]\s*$")
# Pager line — auto-advance.
_PAGER_RE = re.compile(r"--\s*more\s*--", re.IGNORECASE)


def _reap_idle_cli_sessions():
    now = _time.time()
    dead = []
    with _CLI_SESSIONS_LOCK:
        for sid, s in list(_CLI_SESSIONS.items()):
            if now - s["last_used"] > _CLI_IDLE_SECONDS:
                dead.append(sid)
                _CLI_SESSIONS.pop(sid, None)
    for sid in dead:
        try:
            s = None
            # conn already popped; best-effort close happens below if still referenced
        except Exception:
            pass
    return dead


def _read_until_quiet(conn, quiet=0.4, overall=15.0):
    """Read from the channel until it stays silent for `quiet` seconds (or overall timeout)."""
    buf = ""
    start = _time.time()
    last_data = _time.time()
    while True:
        chunk = ""
        try:
            # use check_data_available() when present (avoids blocking reads)
            if hasattr(conn, "check_data_available") and not conn.check_data_available():
                chunk = ""
            else:
                chunk = conn.read_channel()
        except Exception:
            break
        if chunk:
            buf += chunk
            last_data = _time.time()
            # auto-advance pager so long outputs complete on their own
            if _PAGER_RE.search(chunk):
                try:
                    conn.write_channel(" ")
                except Exception:
                    break
        else:
            if _time.time() - last_data >= quiet:
                break
        if _time.time() - start > overall:
            break
        _time.sleep(0.05)
    return buf


def _looks_done(text: str) -> bool:
    """True if the tail looks like a normal device prompt (command finished)."""
    tail = text.rstrip()[-120:] if text else ""
    return bool(_PROMPT_TAIL_RE.search("\n" + tail))


class CliInteractiveOpen(BaseModel):
    device_name: str

class CliInteractiveSend(BaseModel):
    session_id: str
    text: str
    add_newline: bool = True

class CliInteractiveId(BaseModel):
    session_id: str


@app.post("/api/cli-interactive/open")
def api_cli_interactive_open(req: CliInteractiveOpen):
    try:
        return _cli_interactive_open_impl(req)
    except HTTPException:
        raise
    except Exception as e:
        log.exception("cli-interactive/open failed")
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


def _cli_interactive_open_impl(req: CliInteractiveOpen):
    _reap_idle_cli_sessions()
    d = _inventory.get_device(req.device_name)
    if not d:
        raise HTTPException(400, f"unknown device {req.device_name!r}")
    if _inventory.wrong_kind(d):
        raise HTTPException(400, _inventory.wrong_kind(d))
    if getattr(d, "read_only", True):
        raise HTTPException(403, f"device {req.device_name!r} is read-only; interactive CLI (which can run reload/erase/config) is blocked. Set read_only: false to allow.")
    device = CliDeviceInfo(
        host=d.host, port=d.port_ssh, username=d.username, password=d.password,
        device_type=_NETMIKO_TYPE_MAP.get(d.device_type, "cisco_xe"),
    )
    try:
        conn = ConnectHandler(**_netmiko_kwargs(device))
        if device.secret:
            conn.enable()
        banner = ""
        try:
            conn.write_channel("terminal length 0\n")   # disable pager where supported
            banner = _read_until_quiet(conn, quiet=0.3, overall=4.0)
        except Exception:
            pass
        try:
            prompt = conn.find_prompt()
        except Exception:
            # find_prompt can fail on some platforms; fall back to the read banner tail
            prompt = (banner.strip().splitlines()[-1] if banner.strip() else "") or "(connected)"
    except NetmikoAuthenticationException:
        raise HTTPException(401, "Authentication failed")
    except NetmikoTimeoutException as e:
        raise HTTPException(504, f"Timeout connecting: {e}")
    except Exception as e:
        raise HTTPException(500, f"{type(e).__name__}: {e}")

    sid = uuid.uuid4().hex
    with _CLI_SESSIONS_LOCK:
        _CLI_SESSIONS[sid] = {"conn": conn, "device_name": req.device_name,
                              "last_used": _time.time(), "lock": _threading.Lock()}
    return {"ok": True, "session_id": sid, "prompt": prompt, "device": req.device_name}


@app.post("/api/cli-interactive/send")
def api_cli_interactive_send(req: CliInteractiveSend):
    try:
        return _cli_interactive_send_impl(req)
    except HTTPException:
        raise
    except Exception as e:
        log.exception("cli-interactive/send failed")
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


def _cli_interactive_send_impl(req: CliInteractiveSend):
    with _CLI_SESSIONS_LOCK:
        s = _CLI_SESSIONS.get(req.session_id)
    if not s:
        raise HTTPException(404, "session not found or expired — open a new interactive session")
    conn = s["conn"]
    with s["lock"]:
        s["last_used"] = _time.time()
        try:
            payload = req.text + ("\n" if req.add_newline else "")
            conn.write_channel(payload)
        except Exception as e:
            # writing failed — channel likely gone (e.g. after reload confirm)
            with _CLI_SESSIONS_LOCK:
                _CLI_SESSIONS.pop(req.session_id, None)
            try: conn.disconnect()
            except Exception: pass
            return {"ok": True, "output": "", "closed": True,
                    "note": f"channel closed ({type(e).__name__}) — device may be reloading/disconnecting"}
        out = _read_until_quiet(conn)
        # detect socket/EOF closure (reload tears the session down)
        closed = False
        try:
            if hasattr(conn, "remote_conn") and conn.remote_conn is not None:
                if getattr(conn.remote_conn, "closed", False):
                    closed = True
        except Exception:
            closed = True
        done = _looks_done(out) and not closed
        if closed:
            with _CLI_SESSIONS_LOCK:
                _CLI_SESSIONS.pop(req.session_id, None)
            try: conn.disconnect()
            except Exception: pass
        return {"ok": True, "output": out, "done": done,
                "awaiting_input": (not done and not closed), "closed": closed}


@app.post("/api/cli-interactive/close")
def api_cli_interactive_close(req: CliInteractiveId):
    with _CLI_SESSIONS_LOCK:
        s = _CLI_SESSIONS.pop(req.session_id, None)
    if s:
        try: s["conn"].disconnect()
        except Exception: pass
    return {"ok": True}


@app.get("/api/cli-interactive/list")
def api_cli_interactive_list():
    _reap_idle_cli_sessions()
    with _CLI_SESSIONS_LOCK:
        return {"ok": True, "sessions": [{"session_id": k, "device": v["device_name"]} for k, v in _CLI_SESSIONS.items()]}


@app.get("/api/ollama-models")
async def list_ollama_models():
    """Legacy endpoint kept for compatibility — returns the same as /api/models filtered to Ollama."""
    models = await _ollama.list_models()
    return {"models": models, "all": models}


@app.get("/api/models")
async def list_all_models():
    """Return models from every available provider, with metadata for the UI."""
    ollama_models = await _ollama.list_models() if _ollama.is_available() else []
    claude_models = await _anthropic.list_models() if _anthropic.is_available() else []
    return {
        "providers": {
            "ollama": {
                "available": _ollama.is_available(),
                "models": ollama_models,
                "label": "Local (Ollama)",
                "is_cloud": False,
            },
            "anthropic": {
                "available": _anthropic.is_available(),
                "models": claude_models,
                "label": "Cloud (Claude)",
                "is_cloud": True,
                "unavailable_reason": (
                    "" if _anthropic.is_available()
                    else "ANTHROPIC_API_KEY not set — see INSTALL.md"
                ),
            },
            "google": {
                "available": _google.is_available(),
                "models": await _google.list_models(),
                "label": "Cloud (Google)",
                "is_cloud": True,
                "unavailable_reason": (
                    "" if _google.is_available() else "GOOGLE_AI_PROJECT not set — see gpt-oss-120b.md"
                ),
            },
        },
    }


@app.get("/api/chat-config")
def chat_config():
    """Expose runtime config so the UI can render correctly."""
    return {
        "ollama_url": OLLAMA_URL,
        "default_model": OLLAMA_MODEL,
        # rag_retriever is None when the RAG stack (chromadb) is not installed
        "rag_available": rag_retriever.rag_available() if rag_retriever else False,
        "rag_db_path": rag_retriever.rag_db_path() if rag_retriever else "",
        "rag_chunk_count": rag_retriever.rag_chunk_count() if rag_retriever else 0,
        "app_version": APP_VERSION,
        "aud_per_usd": json.loads(os.environ.get("AI_CHARGE", "") or "{}").get("aud_per_usd", 0),
        "anthropic_available": _anthropic.is_available(),
    }


@app.get("/api/ai-cost")
def ai_cost():
    """1.91.0: what the page needs to show a price before a question: USD per million tokens (in, out) of each paid
    model (public site: what the site charges, in whole cents) and the size of what the agent sends every time."""
    from llm_providers.anthropic_provider import PRICING as claude_prices
    from llm_providers.google_provider import PRICING as google_prices
    from tools import get_tool_definitions
    charge = json.loads(os.environ.get("AI_CHARGE", "") or "{}")
    aud = charge.pop("aud_per_usd", 0)
    prices = charge or {m: [p["input"], p["output"]] for m, p in {**claude_prices, **google_prices}.items()}
    tools = sum(len(json.dumps({"name": t.name, "description": t.description, "parameters": t.parameters}))
                for t in get_tool_definitions())
    return {"public": bool(charge), "aud_per_usd": aud, "prices": prices,
            "agent_chars": tools + len(AGENT_SYSTEM_PROMPT)}


def _resolve_provider(model: str):
    """Pick a provider based on the model name. Claude models start with 'claude-'."""
    if model.startswith("claude-"):
        if not _anthropic.is_available():
            raise HTTPException(
                401,
                "Claude model requested but ANTHROPIC_API_KEY is not configured. "
                "See INSTALL.md for setup."
            )
        return _anthropic
    if model in GOOGLE_MODELS:              # gpt-oss-120b; Ollama's own copy is "gpt-oss:120b"
        if not _google.is_available():
            raise HTTPException(401, f"{model} runs on Google, which is not set up here. See gpt-oss-120b.md.")
        return _google
    return _ollama


async def _do_chat(
    messages: list["ChatMessage"],
    model: str,
    use_rag: bool,
    context: Optional[str],
    max_tokens: int = 2048,        # v1.7.0
) -> dict:
    """Shared chat machinery: build messages list, call provider, return dict.

    Used by both /api/chat (single model) and /api/chat-compare (two models).
    """
    provider_msgs, rag_meta = await _build_chat_messages(messages, use_rag, context)

    # Resolve provider + call
    provider = _resolve_provider(model)
    try:
        resp = await provider.chat(provider_msgs, model=model, max_tokens=max_tokens)
    except ProviderError as e:
        raise HTTPException(e.status_code, str(e))

    return _chat_result(resp, rag_meta)


def _chat_result(resp, rag_meta: dict) -> dict:
    """The reply as the chat page shows it (shared by /api/chat and /api/chat-stream)."""
    return {
        "role": "assistant",
        "content": resp.content,
        "model": resp.model,
        "provider": resp.provider,
        "input_tokens": resp.input_tokens,
        "output_tokens": resp.output_tokens,
        "cost_usd": resp.cost_usd,
        "eval_duration_ms": resp.eval_duration_ms,
        "rag": rag_meta,
    }


async def _build_chat_messages(messages: list["ChatMessage"], use_rag: bool, context: Optional[str]):
    """System prompt + RAG chunks + attached context + the conversation (1.76.0: shared by both chat calls)."""
    if not messages:
        raise HTTPException(400, "messages cannot be empty")

    # ---- assemble system + RAG + context messages ----
    provider_msgs: list[ProviderChatMessage] = [
        ProviderChatMessage(role="system", content=SYSTEM_PROMPT),
    ]
    rag_meta: dict = {"used": False, "sources": [], "chunks_retrieved": 0}

    # RAG retrieval against the most recent user message
    if use_rag and rag_retriever:
        last_user = next((m for m in reversed(messages) if m.role == "user"), None)
        if last_user:
            chunks = await rag_retriever.retrieve(_condition_rag_query(last_user.content), k=8)  # v1.16.3
            chunks = _expand_golden_chunks(chunks)  # v1.17.0
            if chunks:
                rag_meta["used"] = True
                rag_meta["chunks_retrieved"] = len(chunks)
                rag_meta["sources"] = sorted({c["source"] for c in chunks})
                provider_msgs.append(ProviderChatMessage(
                    role="system",
                    content=rag_retriever.format_for_prompt(chunks),
                ))

    # User-provided current template + variables, attached as system context
    if context and context.strip():
        provider_msgs.append(ProviderChatMessage(
            role="system",
            content=f"User's current template and variables for reference:\n\n{context}",
        ))

    # Then the actual conversation history
    for m in messages:
        provider_msgs.append(ProviderChatMessage(role=m.role, content=m.content))
    return provider_msgs, rag_meta


@app.post("/api/chat")
async def api_chat(req: ChatRequest):
    """Send messages to one model. Returns a normalized response across providers."""
    set_runtime_num_ctx(req.num_ctx)  # v1.10.0 (issue-5)
    model = req.model or OLLAMA_MODEL
    return await _do_chat(
        messages=req.messages,
        model=model,
        use_rag=req.use_rag,
        context=req.context,
        max_tokens=req.max_tokens,
    )


@app.post("/api/chat-stream")
async def api_chat_stream(req: ChatRequest):
    """1.76.0: /api/chat, streamed as NDJSON lines so the page shows the text word by word with a live
    tokens/s. Lines: {"type":"start","rag":…} · {"type":"delta","text":…} … ·
    {"type":"done", …the /api/chat reply…, "tokens_per_sec", "first_token_ms"} or {"type":"error","error":…}."""
    from fastapi.responses import StreamingResponse
    set_runtime_num_ctx(req.num_ctx)
    model = req.model or OLLAMA_MODEL
    provider_msgs, rag_meta = await _build_chat_messages(req.messages, req.use_rag, req.context)
    provider = _resolve_provider(model)

    async def lines():
        yield json.dumps({"type": "start", "model": model, "rag": rag_meta}) + "\n"
        try:
            async for ev in provider.chat_stream(provider_msgs, model=model, max_tokens=req.max_tokens):
                if ev["type"] == "delta":
                    yield json.dumps({"type": "delta", "text": ev["text"]}) + "\n"
                elif ev["type"] == "done":
                    resp = ev["response"]
                    out = _chat_result(resp, rag_meta)
                    gen_ms = (resp.extra or {}).get("gen_ms")
                    out["first_token_ms"] = (resp.extra or {}).get("first_token_ms")
                    out["tokens_per_sec"] = (round(resp.output_tokens / (gen_ms / 1000.0), 1)
                                             if resp.output_tokens and gen_ms and gen_ms > 0 else None)
                    out["type"] = "done"
                    yield json.dumps(out) + "\n"
        except ProviderError as e:
            yield json.dumps({"type": "error", "error": str(e), "status": e.status_code}) + "\n"
        except Exception as e:                      # never a half-finished line: always say what went wrong
            log.exception("chat stream failed")
            yield json.dumps({"type": "error", "error": f"{type(e).__name__}: {e}", "status": 500}) + "\n"

    return StreamingResponse(lines(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.post("/api/chat-compare")
async def api_chat_compare(req: ChatCompareRequest):
    """Send the same prompt to two models and return both responses.

    Used by the UI's 'Compare' mode for side-by-side A/B testing.
    """
    if not req.model_a or not req.model_b:
        raise HTTPException(400, "Both model_a and model_b are required")
    set_runtime_num_ctx(req.num_ctx)  # v1.10.0 (issue-5)

    # Run both calls in parallel
    import asyncio
    results = await asyncio.gather(
        _do_chat(req.messages, req.model_a, req.use_rag, req.context),
        _do_chat(req.messages, req.model_b, req.use_rag, req.context),
        return_exceptions=True,
    )

    def _normalize(r):
        if isinstance(r, Exception):
            return {"error": str(r), "content": "", "model": None}
        return r

    return {
        "a": _normalize(results[0]),
        "b": _normalize(results[1]),
    }


@app.post("/api/chat-agent")
async def api_chat_agent(req: ChatAgentRequest):
    """Agentic chat — LLM can call read-only tools to inspect device state.

    Differs from /api/chat in that the LLM is given a tools list and may
    invoke them in a ReAct loop. Returns the final answer + full trace
    of tool calls/results for the UI to render.

    v1.8.0: when req.use_rag=True, the server pre-fetches top-K corpus chunks
    for the latest user message and prepends them to the system prompt. This
    makes the corpus part of every iteration's context rather than gated
    behind a tool call (which small models sometimes decline to make).
    """
    if not req.messages:
        raise HTTPException(400, "messages cannot be empty")
    set_runtime_num_ctx(req.num_ctx)  # v1.10.0 (issue-5)

    provider = _resolve_provider(req.model)

    # Build the device context for tool execution
    di = req.device_info
    ctx = DeviceContext(
        host=(di.host if di else ""),
        port=(di.port if di else 22),
        username=(di.username if di else ""),
        password=(di.password if di else ""),
        device_type=(di.device_type if di else "cisco_xe"),
        secret=(di.secret if di else None),
        timeout=(di.timeout if di else 30),
        template=req.template or "",
        variables=req.variables or "",
    )

    # Map our wire ChatMessage to the provider type
    history = [ProviderChatMessage(role=m.role, content=m.content) for m in req.messages]

    # v1.8.0 — RAG pre-fetch when the checkbox is on.
    # Take the last user message, embed it, fetch top-K chunks from the corpus,
    # prepend them to the system prompt as reference material. The agent's
    # search_corpus tool is still available for follow-up queries.
    system_prompt = AGENT_SYSTEM_PROMPT
    if req.use_rag:
        try:
            from rag_retriever import retrieve as _retrieve_chunks
            last_user = next((m.content for m in reversed(req.messages)
                              if m.role == "user" and m.content.strip()), "")
            if last_user:
                chunks = await _retrieve_chunks(_condition_rag_query(last_user), k=8)  # v1.16.3
                chunks = _expand_golden_chunks(chunks)  # v1.17.0
                if chunks:
                    rag_block = "\n\n".join(
                        f"--- Reference excerpt {i+1} (source: {c.get('source','unknown')}) ---\n{c.get('text','').strip()}"
                        for i, c in enumerate(chunks)
                    )
                    system_prompt = (
                        AGENT_SYSTEM_PROMPT
                        + "\n\n"
                        + "REFERENCE DOCUMENTATION (pre-fetched from local corpus):\n"
                        + "Treat the excerpts below as authoritative for YANG paths, "
                        + "RESTCONF endpoints, NETCONF schemas, and CLI syntax. "
                        + "Live device state still comes from tools.\n\n"
                        + rag_block
                    )
                    log.info("agent: RAG pre-fetch added %d chunks (~%d chars)",
                             len(chunks), len(rag_block))
        except Exception as e:
            log.warning("agent: RAG pre-fetch failed, continuing without: %s", e)

    from tools import nxos                                   # 1.92.2: how a Nexus is different, only when the question is about one
    system_prompt += nxos.hint_for(" ".join(m.content for m in req.messages if m.role == "user"))

    # v1.8.0 — caller-provided run_id (or generate one). The UI uses it
    # to drive the cancel button and SSE correlation.
    import uuid as _uuid
    run_id = req.run_id or ("run_" + _uuid.uuid4().hex[:12])

    log.info(
        "agent.start model=%s iter_cap=%d device=%s tools_avail=%d use_rag=%s run_id=%s",
        req.model, req.max_iterations,
        ctx.host or "(none)", len(_tools_count_cache),
        req.use_rag, run_id,
    )

    if not agent_graph.available():
        raise HTTPException(400, "The agent needs the package langgraph: pip install -r requirements-ai.txt, then start the app again. "
                                 "Without it, untick Agentic.")
    try:
        result = await agent_graph.run_agent(
            provider=provider,
            model=req.model,
            user_messages=history,
            system_prompt=system_prompt,
            device_ctx=ctx,
            max_iterations=req.max_iterations,
            max_tokens=req.max_tokens,
            external_run_id=run_id,
            num_ctx=req.num_ctx,
        )
    except ProviderError as e:
        raise HTTPException(e.status_code, str(e))

    return agent_mod.result_to_dict(result)


@app.post("/api/agent-cancel")
async def api_agent_cancel(req: AgentCancelRequest):
    """Mark an agent run for cancellation. Run exits at next iteration boundary."""
    ok = agent_mod.request_cancel(req.run_id)
    return {"ok": ok, "run_id": req.run_id}


@app.on_event("shutdown")
async def _cml_mcp_shutdown():
    """v1.51.0: stop cml-mcp with the app."""
    from tools import mcp_bridge
    await mcp_bridge.shutdown()


@app.get("/api/cml-mcp/status")
async def cml_mcp_status():
    """v1.51.0: is Cisco Modeling Labs (cml-mcp) configured and connected, and which tools."""
    from tools import mcp_bridge
    await mcp_bridge.ensure_ready()
    return mcp_bridge.status()


@app.get("/api/netbox-agent/status")
async def netbox_agent_status():
    """1.88.0: the NetBox that AI Chat reads: set up, reachable, token accepted (never the token itself)."""
    from tools import netbox_tools
    return await netbox_tools.status()


@app.get("/api/agent-tools")
async def list_agent_tools():
    """Return the tool definitions for inspection (UI uses this for tooltips)."""
    from tools import get_tool_definitions
    return {
        "tools": [
            {"name": t.name, "description": t.description, "parameters": t.parameters}
            for t in get_tool_definitions()
        ]
    }


# ============================================================ #
# v1.4.0 endpoints: device inventory, approval workflow, audit
# ============================================================ #

from pydantic import BaseModel as _BaseModel
from tools import audit as _audit, inventory as _inventory
from tools.netconf_tools import (
    get_proposal as _get_proposal,
    list_pending_proposals as _list_pending,
)


@app.get("/api/devices")
async def api_list_devices():
    """Return the device inventory (passwords stripped)."""
    devs = _inventory.load_devices()
    return {
        "devices": [_inventory.safe_describe(d) for d in devs],
        "secrets_place": _inventory.secrets_place(),
        "inventory_path": str(_inventory.INVENTORY_FILE),
        "count": len(devs),
    }


@app.post("/api/devices/reload")
async def api_reload_devices():
    """Force-reload the inventory from disk without restarting the service.

    Useful after editing devices.yaml or changing the systemd Environment vars
    (which still needs a `systemctl --user restart` to actually re-read the env).
    """
    devs = _inventory.reload_devices()
    log.info("inventory: reloaded on demand, %d device(s) loaded", len(devs))
    return {
        "ok": True,
        "count": len(devs),
        "inventory_path": str(_inventory.INVENTORY_FILE),
    }


# 1.78.0: Connect VPN (Cisco DevNet sandbox, AnyConnect) — tools/vpn.py. One VPN per worker (= per user).
from tools import vpn as _vpn


class VpnConnect(BaseModel):
    server: str
    username: str
    password: str
    group: Optional[str] = ""
    servercert: Optional[str] = ""


@app.get("/api/vpn")
async def api_vpn_status():
    return _vpn.status()


@app.post("/api/vpn/connect")
async def api_vpn_connect(req: VpnConnect):
    import asyncio as _aio
    _audit.log_event("vpn_connect", server=req.server[:120], user=req.username[:60])   # never the password
    return await _aio.get_running_loop().run_in_executor(
        None, lambda: _vpn.connect(req.server, req.username, req.password, req.group or "", req.servercert or ""))


@app.post("/api/vpn/disconnect")
async def api_vpn_disconnect():
    _audit.log_event("vpn_disconnect")
    return _vpn.disconnect()


# v1.7.0: device CRUD from the Manage Devices GUI panel.
# 1.86.4: the file keeps its format, flat list or pyATS testbed.
class DeviceUpsert(BaseModel):
    name: str
    host: str
    port_netconf: Optional[int] = 830
    port_ssh: Optional[int] = 22
    port_restconf: Optional[int] = 443
    restconf_root: Optional[str] = "/restconf/data"
    restconf_verify_tls: Optional[bool] = False
    username: Optional[str] = ""
    password: Optional[str] = ""
    device_type: Optional[str] = "cisco-iosxe"
    read_only: Optional[bool] = True
    default: Optional[bool] = False
    force_format_switch: Optional[bool] = False


@app.post("/api/devices")
async def api_upsert_device(payload: DeviceUpsert):
    """Add a new device or update an existing one (matched by name)."""
    try:
        d = _inventory.add_or_update_device(
            payload.model_dump(exclude={"force_format_switch"}),
            force_format_switch=bool(payload.force_format_switch),
        )
        return {"ok": True, "device": _inventory.safe_describe(d), "secrets_place": _inventory.secrets_place()}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/devices/{name}")
async def api_delete_device(name: str):
    """Remove a device from the inventory by name."""
    try:
        ok = _inventory.delete_device(name)
        if not ok:
            raise HTTPException(status_code=404, detail=f"device {name!r} not found")
        return {"ok": True}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/devices/connect-info/{name}")
async def api_device_connect_info(name: str, transport: str = "netconf"):
    """Return the address and ports of a named device.

    Neither the username (1.86.4) nor the password is returned: the server uses the saved login itself.

    `transport` is "netconf" (default, port 830) or "cli" (port 22).
    """
    d = _inventory.get_device(name)
    if not d:
        raise HTTPException(404, f"No device named {name!r}")
    port = d.port_netconf if transport == "netconf" else d.port_ssh
    return {
        "name": d.name,
        "host": d.host,
        "port": port,
        "port_netconf": d.port_netconf,
        "port_ssh": d.port_ssh,
        "username_configured": bool(d.username),
        "device_type": d.device_type,
        "read_only": d.read_only,
        "password_configured": bool(d.password),
    }


class AgentApproveRequest(_BaseModel):
    run_id: str
    approved: bool
    reason: str = ""          # 1.74.4: optional, with Reject — the AI gets it and proposes again


@app.post("/api/agent/approve")
async def api_agent_approve(req: AgentApproveRequest):
    """Resume a paused agent run after the user approves or rejects a write proposal."""
    if not req.run_id:
        raise HTTPException(400, "run_id is required")

    try:
        result = await agent_graph.continue_agent(req.run_id, req.approved, req.reason, _provider_again)
    except ProviderError as e:
        raise HTTPException(e.status_code, str(e))

    return agent_mod.result_to_dict(result)


def _provider_again(model: str, num_ctx: int):
    """1.92.0: the provider of a run that goes on after a restart."""
    set_runtime_num_ctx(num_ctx)
    return _resolve_provider(model)


@app.get("/api/agent/progress/{run_id}")
async def api_agent_progress(run_id: str):
    """1.93.0: where a run is right now: step, model or tool, seconds, tokens so far, tokens/s of the last model call."""
    return agent_mod.progress(run_id) if agent_mod else {"running": False}


@app.get("/api/agent/waiting")
async def api_agent_waiting():
    """1.92.0: is LangGraph installed, and which changes wait for Approve (they survive a restart)."""
    if agent_graph is None:
        return {"graph": False, "waiting": []}
    return {"graph": agent_graph.available(), "waiting": agent_graph.waiting()}


@app.get("/api/agent/proposals")
async def api_list_proposals():
    """Return all currently-pending and recently-decided proposals (in memory)."""
    return {"proposals": _list_pending()}


@app.get("/api/agent/proposal/{proposal_id}")
async def api_get_proposal(proposal_id: str):
    """Return one proposal's diff + xml for the approval modal."""
    p = _get_proposal(proposal_id)
    if not p:
        raise HTTPException(404, f"No proposal with id {proposal_id!r}")
    return {
        "proposal_id": p.proposal_id,
        "device_name": p.device_name,
        "summary": p.summary,
        "diff_text": p.diff_text,
        "config_xml": p.config_xml,
        "approved": p.approved,
    }


@app.get("/api/agent/audit")
async def api_agent_audit(n: int = 50):
    """Return the last n events from the agent audit log."""
    n = max(1, min(n, 500))
    return {
        "events": _audit.read_recent(n),
        "audit_path": _audit.file_path(),
    }


# ============================================================ #
# v1.3.3 endpoints: RAM management, RAG rebuild, system metrics
# ============================================================ #

import asyncio
import subprocess
import time as _time

# Module-level state for async RAG rebuild
_rag_rebuild_state = {
    "running": False,
    "started_at": None,
    "finished_at": None,
    "output_tail": [],     # last 50 lines
    "exit_code": None,
    "error": None,
}


@app.get("/api/ollama-loaded")
async def ollama_loaded():
    """Return models currently loaded in Ollama RAM (parses `ollama ps`).

    Returns: {models: [{name, size_gb, processor, context, until}], total_size_gb}
    """
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(f"{OLLAMA_URL}/api/ps")
            r.raise_for_status()
            data = r.json()
    except Exception as e:
        return {"models": [], "total_size_gb": 0.0, "error": str(e), "available": False}

    models = []
    total_bytes = 0
    for m in data.get("models", []):
        size = m.get("size", 0)
        total_bytes += size
        # Compute idle/active state
        expires_at = m.get("expires_at", "")
        models.append({
            "name": m.get("name") or m.get("model", ""),
            "size_gb": round(size / (1024**3), 2),
            "size_bytes": size,
            "context": m.get("context_length") or m.get("size_vram", 0),
            "expires_at": expires_at,
            "details": m.get("details", {}),
        })
    return {
        "models": models,
        "count": len(models),
        "total_size_gb": round(total_bytes / (1024**3), 2),
        "available": True,
    }


@app.post("/api/ollama-unload")
async def ollama_unload(body: dict):
    """Unload a specific model from RAM, or unload all chat models.

    Body: {model: "<name>" }                  → unload that model
          {model: "*", keep: ["embed", ...]}  → unload all NOT in keep list
    """
    model = (body.get("model") or "").strip()
    keep_list = body.get("keep", ["nomic-embed-text"])
    if not model:
        return JSONResponse({"ok": False, "error": "model is required"}, status_code=400)

    # Get currently loaded models
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(f"{OLLAMA_URL}/api/ps")
            r.raise_for_status()
            loaded = [m.get("name") or m.get("model", "") for m in r.json().get("models", [])]
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"could not list models: {e}"}, status_code=502)

    # Determine targets
    if model == "*":
        targets = [m for m in loaded if not any(k in m for k in keep_list)]
    else:
        targets = [m for m in loaded if m == model]
        if not targets:
            return {"ok": True, "unloaded": [], "note": f"{model} was not loaded"}

    # Unload each: Ollama unloads when keep_alive=0 on a no-op generate
    unloaded = []
    errors = []
    async with httpx.AsyncClient(timeout=15.0) as client:
        for t in targets:
            try:
                r = await client.post(
                    f"{OLLAMA_URL}/api/generate",
                    json={"model": t, "prompt": "", "keep_alive": 0, "stream": False},
                )
                # 200 means it processed (possibly empty) — model unloaded
                unloaded.append(t)
            except Exception as e:
                errors.append({"model": t, "error": str(e)})

    return {"ok": True, "unloaded": unloaded, "errors": errors}


@app.post("/api/ollama-warm")
async def ollama_warm(body: dict):
    """Pre-load a model into RAM by sending an empty generate request.

    Body: {model: "<name>", keep_alive: "10m" (optional)}
    """
    model = (body.get("model") or "").strip()
    keep_alive = body.get("keep_alive", "5m")
    if not model:
        return JSONResponse({"ok": False, "error": "model is required"}, status_code=400)

    t0 = _time.time()
    try:
        async with httpx.AsyncClient(timeout=300.0) as client:
            r = await client.post(
                f"{OLLAMA_URL}/api/generate",
                json={"model": model, "prompt": "", "keep_alive": keep_alive, "stream": False},
            )
            r.raise_for_status()
    except httpx.ReadTimeout:
        return JSONResponse(
            {"ok": False, "error": f"timeout warming {model}; likely loading from disk still"},
            status_code=504,
        )
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)

    return {
        "ok": True,
        "model": model,
        "keep_alive": keep_alive,
        "elapsed_s": round(_time.time() - t0, 1),
    }


@app.post("/api/rag-rebuild")
async def rag_rebuild(body: dict):
    """Kick off rag_builder.py asynchronously. Body: {rebuild: bool} for full wipe."""
    if _rag_rebuild_state["running"]:
        return JSONResponse(
            {"ok": False, "error": "rebuild already running"},
            status_code=409,
        )

    rebuild_flag = bool(body.get("rebuild", False))
    cmd = ["python", "rag_builder.py"]
    if rebuild_flag:
        cmd.append("--rebuild")

    _rag_rebuild_state.update({
        "running": True,
        "started_at": _time.time(),
        "finished_at": None,
        "output_tail": [],
        "exit_code": None,
        "error": None,
    })

    async def runner():
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(Path(__file__).parent),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            assert proc.stdout is not None
            async for raw_line in proc.stdout:
                line = raw_line.decode("utf-8", errors="replace").rstrip("\n")
                _rag_rebuild_state["output_tail"].append(line)
                _rag_rebuild_state["output_tail"] = _rag_rebuild_state["output_tail"][-50:]
            _rag_rebuild_state["exit_code"] = await proc.wait()
        except Exception as e:
            _rag_rebuild_state["error"] = str(e)
            _rag_rebuild_state["exit_code"] = -1
        finally:
            _rag_rebuild_state["finished_at"] = _time.time()
            _rag_rebuild_state["running"] = False
            # Force rag_retriever to re-read the collection
            try:
                rag_retriever.reset_cache()
            except Exception:
                pass

    asyncio.create_task(runner())
    return {"ok": True, "started": True, "rebuild_full_wipe": rebuild_flag}


@app.get("/api/rag-rebuild-status")
async def rag_rebuild_status():
    """Poll endpoint for the running rebuild."""
    s = dict(_rag_rebuild_state)
    s["chunk_count"] = rag_retriever.rag_chunk_count() if rag_retriever else 0
    s["rag_db_path"] = rag_retriever.rag_db_path() if rag_retriever else ""
    return s


@app.get("/api/process-memory")
async def process_memory():
    """Top 10 memory-using processes (best-effort, Linux only)."""
    try:
        result = subprocess.run(
            ["ps", "-eo", "pid,rss,comm", "--sort=-rss"],
            capture_output=True, text=True, timeout=5,
        )
        lines = result.stdout.strip().split("\n")[1:11]  # skip header, take top 10
        procs = []
        for line in lines:
            parts = line.strip().split(None, 2)
            if len(parts) >= 3:
                try:
                    procs.append({
                        "pid": int(parts[0]),
                        "rss_mb": round(int(parts[1]) / 1024, 1),
                        "command": parts[2][:50],
                    })
                except ValueError:
                    pass

        # Also get memory totals
        mem_result = subprocess.run(["free", "-b"], capture_output=True, text=True, timeout=5)
        mem_info = {}
        for line in mem_result.stdout.splitlines():
            if line.startswith("Mem:"):
                vals = line.split()
                if len(vals) >= 7:
                    mem_info = {
                        "total_gb": round(int(vals[1]) / (1024**3), 1),
                        "used_gb":  round(int(vals[2]) / (1024**3), 1),
                        "free_gb":  round(int(vals[3]) / (1024**3), 1),
                        "buff_cache_gb": round(int(vals[5]) / (1024**3), 1),
                        "available_gb": round(int(vals[6]) / (1024**3), 1),
                    }
                break

        return {"processes": procs, "memory": mem_info, "ok": True}
    except Exception as e:
        return {"processes": [], "memory": {}, "ok": False, "error": str(e)}


# ============================================================ #
# v1.8.0 — Configuration Management endpoints
# ============================================================ #
# These power the new "Configuration Management" section in the left nav:
#   - /api/restconf-execute   : Postman-style RESTCONF request from the UI
#   - /api/curl-execute       : paste a curl command, run it via subprocess
#   - /api/netconf-xpath      : direct NETCONF XPath query
# All three are direct user actions — no LLM in the loop. They sit alongside
# the existing /api/netconf-send and /api/cli-send endpoints.

class RestconfExecuteRequest(BaseModel):
    """Postman-style RESTCONF request. Either device_name (use inventory creds
    & host) OR explicit host+credentials. Variables get applied to URI / headers /
    payload as Jinja2 templates before sending."""
    method: str = Field(default="GET", pattern="^(GET|POST|PUT|PATCH|DELETE|HEAD)$")
    uri: str                              # full URL, may contain Jinja2 {{vars}}
    headers: dict = Field(default_factory=dict)
    params: dict = Field(default_factory=dict)
    variables: dict = Field(default_factory=dict)
    auth_type: str = Field(default="basic", pattern="^(none|basic|bearer|inventory|env)$")
    auth_username: Optional[str] = None
    auth_password: Optional[str] = None
    auth_token: Optional[str] = None      # for bearer
    device_name: Optional[str] = None     # for auth_type=inventory
    payload: Optional[str] = None         # JSON body for write methods
    verify_tls: bool = False              # lab default
    as_curl: bool = False                 # v1.37.0: run via server-side curl instead of httpx client
    include_export: bool = True           # v1.42.1: HTTPS mode wants response only, no curl/python snippets
    restconf_defaults: bool = False       # v1.28.0 issue-1: if True, add Accept/Content-Type yang-data defaults; default OFF (emit only headers the user set)


def _py_literal(obj, level: int = 0) -> str:
    """1.66.4: a JSON value as a readable Python literal, 4-space indented like json.dumps(indent=4), but with
    None / True / False, so the generated script shows the payload as a dict and sends it with json=payload."""
    import json as _json
    pad, inner = "    " * level, "    " * (level + 1)
    if isinstance(obj, dict):
        if not obj:
            return "{}"
        items = [f"{inner}{_json.dumps(k)}: {_py_literal(v, level + 1)}" for k, v in obj.items()]
        return "{\n" + ",\n".join(items) + ",\n" + pad + "}"
    if isinstance(obj, list):
        if not obj:
            return "[]"
        if all(x is None or isinstance(x, (bool, int, float, str)) for x in obj) and len(obj) <= 4:
            return "[" + ", ".join(_py_literal(x) for x in obj) + "]"      # short scalar lists on one line: [None]
        items = [f"{inner}{_py_literal(v, level + 1)}" for v in obj]
        return "[\n" + ",\n".join(items) + ",\n" + pad + "]"
    if obj is None:
        return "None"
    if obj is True:
        return "True"
    if obj is False:
        return "False"
    return _json.dumps(obj, ensure_ascii=False)


def _build_export_snippets(method: str, url: str, headers: dict,
                           params: dict, body, verify: bool) -> dict:
    """build-1: generate copy-paste-runnable request snippets from the fully-resolved
    request (real URL, headers incl. Authorization, body, verify flag). Creds are inlined
    (option-b) since they're already resolved in `headers`."""
    import json as _json
    from urllib.parse import urlencode

    method = (method or "GET").upper()
    headers = dict(headers or {})
    params = dict(params or {})
    full_url = url
    if params:
        sep = "&" if ("?" in full_url) else "?"
        full_url = full_url + sep + urlencode(params)

    # ---- curl (runnable as-is: -s always, -k when verify is off -> normally -sk;
    #      -i prints the status line + response headers, e.g. "HTTP/1.1 204 No Content")
    flags = "-s" + ("k" if not verify else "") + " -i"
    curl_lines = [f"curl {flags} -X {method} '{full_url}'"]
    for k, v in headers.items():
        curl_lines.append(f'  -H "{k}: {v}"')
    if body:
        safe = str(body).replace("'", "'\\''")
        curl_lines.append(f"  --data '{safe}'")
    curl = " \\\n".join(curl_lines)

    # ---- python-requests ----
    rq = ["import requests"]
    if not verify:
        rq += ["import urllib3",
               "urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)"]
    rq.append("")
    rq.append(f"url = {_json.dumps(full_url)}")
    rq.append(f"headers = {_json.dumps(headers, indent=4)}")
    # 1.66.4: a JSON body becomes a readable Python dict (payload) sent with json=payload, and the call is
    # requests.<method>(...) instead of requests.request("<METHOD>", ...). Anything else (XML) stays a string, data=.
    data_arg = ""
    if body:
        try:
            parsed = _json.loads(str(body))
        except Exception:
            parsed = None
        if isinstance(parsed, (dict, list)):
            rq.append(f"payload = {_py_literal(parsed)}")
            data_arg = ", json=payload"
        else:
            rq.append(f"data = {_json.dumps(str(body))}")
            data_arg = ", data=data"
    rq.append("")
    fn = method.lower() if method in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD") else None
    if fn:
        rq.append(f"resp = requests.{fn}(url, headers=headers{data_arg}, verify={verify})")
    else:
        rq.append(f"resp = requests.request({_json.dumps(method)}, url, headers=headers{data_arg}, verify={verify})")
    # status line + response headers + body, like curl -i
    rq.append("print(resp.status_code, resp.reason)")
    rq.append("for name, value in resp.headers.items():")
    rq.append("    print(f\"{name}: {value}\")")
    rq.append("print()")
    rq.append("print(resp.text)")
    requests_code = "\n".join(rq)

    # ---- python http.client (stdlib only) ----
    try:                                   # 1.66.5: a JSON body is a readable dict here too, sent as json.dumps(payload)
        hc_parsed = _json.loads(str(body)) if body else None
    except Exception:
        hc_parsed = None
    hc_json = isinstance(hc_parsed, (dict, list))
    hc = ["import http.client"] + (["import json"] if hc_json else []) + ["import ssl", "from urllib.parse import urlparse", ""]
    hc.append(f"url = {_json.dumps(full_url)}")
    hc.append("u = urlparse(url)")
    hc.append("port = u.port or (443 if u.scheme == 'https' else 80)")
    if not verify:
        hc.append("ctx = ssl._create_unverified_context()")
        hc.append("conn = http.client.HTTPSConnection(u.hostname, port, context=ctx)")
    else:
        hc.append("conn = http.client.HTTPSConnection(u.hostname, port)")
    hc.append(f"headers = {_json.dumps(headers, indent=4)}")
    if body:
        if hc_json:
            hc.append(f"payload = {_py_literal(hc_parsed)}")
            hc.append("body = json.dumps(payload)")
        else:
            hc.append(f"body = {_json.dumps(str(body))}")
    hc.append("path = u.path + (('?' + u.query) if u.query else '')")
    body_arg = "body=body, " if body else ""
    hc.append(f"conn.request({_json.dumps(method)}, path, {body_arg}headers=headers)")
    hc.append("resp = conn.getresponse()")
    hc.append("print(resp.status, resp.reason)")
    hc.append("for name, value in resp.getheaders():")
    hc.append("    print(f\"{name}: {value}\")")
    hc.append("print()")
    hc.append("print(resp.read().decode())")
    httpclient_code = "\n".join(hc)

    return {"curl": curl, "requests": requests_code, "httpclient": httpclient_code}


def _ansible_rc(req, url: str, headers: dict, body) -> str:
    """1.87.0: the request as an Ansible playbook (no login in it)."""
    from urllib.parse import urlencode, urlsplit
    from tools import ansible_export
    if req.params:
        url += ("&" if "?" in url else "?") + urlencode(req.params)
    name = getattr(req, "device_name", None)
    d = _inventory.get_device(name) if name else None
    if not d:                                    # no device picked (own login, APIC token): find it by its address
        h = urlsplit(url).hostname
        d = next((x for x in _inventory.load_devices() if h and x.host == h), None)
        name = d.name if d else name
    try:
        return ansible_export.restconf(name or "device", d.host if d else "", req.method, url, headers, body, req.verify_tls,
                                       d.device_type if d else "")[0]
    except Exception as e:                       # an export must never break the request itself
        return f"# No playbook for this request: {type(e).__name__}: {e}"


@app.post("/api/restconf-execute")
async def api_restconf_execute(req: RestconfExecuteRequest):
    """Execute a Postman-style RESTCONF request. Returns response + headers + timing."""
    import time
    import httpx
    from jinja2 import Template, TemplateError

    # Render Jinja2 in URI, headers, payload if variables provided
    def _render(s: str) -> str:
        if not s or "{{" not in s:
            return s or ""
        try:
            tpl = (_SandboxedEnvironment().from_string(s) if _pg.PUBLIC_MODE
                   else Template(s))
            return tpl.render(**(req.variables or {}))
        except TemplateError as e:
            raise HTTPException(400, f"Jinja2 render error: {e}")

    final_uri = _render(req.uri)
    final_payload = _render(req.payload) if req.payload else None
    final_headers = {k: _render(v) for k, v in (req.headers or {}).items()}

    # Resolve auth
    headers_out = dict(final_headers)
    if req.auth_type == "basic":
        u = _render(req.auth_username)   # v1.12.3: resolve {{vars}}/env vars in auth fields too
        p = _render(req.auth_password)
        if u or p:
            token = base64.b64encode(f"{u}:{p}".encode()).decode()
            headers_out["Authorization"] = f"Basic {token}"
    elif req.auth_type == "bearer":
        tok = _render(req.auth_token)    # v1.12.3
        if tok:
            headers_out["Authorization"] = f"Bearer {tok}"
    elif req.auth_type == "env":
        # v1.80.0: username/password straight from the active Environment's vars
        v = req.variables or {}
        u, p = str(v.get("username") or ""), str(v.get("password") or "")
        if not (u or p):
            raise HTTPException(400, "Auth 'Use environment' needs username and password "
                                     "variables in the active environment")
        token = base64.b64encode(f"{u}:{p}".encode()).decode()
        headers_out["Authorization"] = f"Basic {token}"
    elif req.auth_type == "inventory":
        if not req.device_name:
            raise HTTPException(400, "auth_type=inventory requires device_name")
        d_match = next((d for d in _inventory.load_devices() if d.name == req.device_name), None)
        if not d_match:
            raise HTTPException(400, f"unknown device {req.device_name!r}")
        token = base64.b64encode(f"{d_match.username}:{d_match.password}".encode()).decode()
        headers_out["Authorization"] = f"Basic {token}"
        # If URI is just a path, prepend the device base URL
        if final_uri.startswith("/") or not final_uri.startswith("http"):
            base = f"https://{d_match.host}:{d_match.port_restconf}"
            final_uri = base + (final_uri if final_uri.startswith("/") else "/" + final_uri)

    # v1.28.0 issue-1: do NOT auto-inject RESTCONF defaults unless explicitly requested.
    # Emit only the headers the user actually set (matters for APIC/ACI which isn't YANG).
    if req.restconf_defaults:
        # 1.87.1: a Nexus gives JSON only for yang.data+json (with a dot)
        dv = _inventory.get_device(req.device_name) if req.device_name else None
        nexus = "/Cisco-NX-OS-" in final_uri or bool(dv and dv.device_type == "cisco-nxos")
        media = "application/yang.data+json" if nexus else "application/yang-data+json"
        headers_out.setdefault("Accept", media)
        if final_payload:
            headers_out.setdefault("Content-Type", media)

    _audit.log_event("restconf_execute_ui",
                    method=req.method, uri=final_uri,
                    device=req.device_name or "(explicit)")

    # v1.37.0: run as a real curl on the server (same resolved URL/creds/headers).
    if req.as_curl:
        import asyncio as _aio
        import shlex as _shlex
        cmd = ["curl", "-sk", "-i", "-X", req.method, final_uri]
        _via = _vpn.proxy_for_url(final_uri)                 # 1.78.0: through the user's Connect VPN
        if _via:
            cmd[1:1] = ["--proto", "=http,https", "--max-redirs", "0", "--proxy", _via, "--noproxy", ""]
        elif _pg.PUBLIC_MODE:
            try:
                _h, _p, _ip = _pg.check_url(final_uri)
            except _pg.BlockedAddress as e:
                return {"ok": False, "error": str(e)}
            # pin curl to the checked address; http(s) only; no redirects
            _pin = f"[{_ip}]" if ":" in _ip else _ip
            cmd[1:1] = ["--proto", "=http,https", "--max-redirs", "0",
                        "--noproxy", "*", "--resolve", f"{_h}:{_p}:{_pin}"]
        for k, v in headers_out.items():
            cmd += ["-H", f"{k}: {v}"]
        if final_payload:
            cmd += ["--data", final_payload]
        t0 = time.monotonic()
        try:
            proc = await _aio.create_subprocess_exec(
                *cmd, stdout=_aio.subprocess.PIPE, stderr=_aio.subprocess.PIPE)
            out, err = await _aio.wait_for(proc.communicate(), timeout=30)
        except Exception as e:
            return {"ok": False, "error": f"curl failed: {type(e).__name__}: {e}"}
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        # printable command with creds masked
        shown = " ".join(_shlex.quote(c) for c in cmd)
        for h in headers_out.values():
            if h.startswith("Basic ") or h.startswith("Bearer "):
                shown = shown.replace(_shlex.quote(f"Authorization: {h}"),
                                      "'Authorization: <redacted>'")
        return {
            "ok": True, "mode": "curl", "command": shown,
            "exit_code": proc.returncode, "elapsed_ms": elapsed_ms,
            "body": out.decode("utf-8", "replace"),
            "stderr": err.decode("utf-8", "replace"),
        }

    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(verify=req.verify_tls, timeout=30.0,
                                     **_vpn.httpx_kwargs(final_uri)) as client:
            r = await client.request(
                req.method, final_uri,
                headers=headers_out,
                params=req.params or None,
                content=final_payload,
            )
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            from tools.ui_results import set_last_result
            set_last_result("restconf", r.text or "", device=getattr(req, "device_name", None),
                            query=final_uri,
                            kind=("xml" if (r.text or "").lstrip().startswith("<") else "text"))
            out = {
                "ok": True,
                "status_code": r.status_code,
                "headers": dict(r.headers),
                "body": r.text,
                "elapsed_ms": elapsed_ms,
                "request_url": final_uri,
            }
            if req.include_export:      # v1.42.1: only when asked (curl mode / explicit export)
                out["export"] = _build_export_snippets(
                    req.method, final_uri, headers_out,
                    dict(req.params or {}), final_payload, req.verify_tls)
                out["export"]["ansible"] = _ansible_rc(req, final_uri, headers_out, final_payload)
            return out
    except httpx.RequestError as e:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return {
            "ok": False,
            "error": f"{type(e).__name__}: {e}",
            "elapsed_ms": elapsed_ms,
            "request_url": final_uri,
        }


class CurlExecuteRequest(BaseModel):
    """Paste a curl command and execute it as a subprocess. Output captured."""
    curl_command: str
    timeout_seconds: int = Field(default=30, ge=1, le=300)
    env_vars: dict = Field(default_factory=dict)   # v1.28.0 issue-2: Environment vars → process env ($VAR)


class PythonExecuteRequest(BaseModel):
    """build-2: paste a Python script and run it on the host via `python3 -`.

    v1.16.0 (issue-1c): optional env_text — .env-style KEY=VALUE lines that override the
    service environment for this run only (box -> service env -> fail). Values are never
    written to logs; the audit entry records keys only."""
    code: str
    env_text: str = ""
    timeout_seconds: int = Field(default=30, ge=1, le=300)
    env_vars: dict = Field(default_factory=dict)   # v1.28.0 issue-2: Environment vars → os.environ


class ApicTokenReq(BaseModel):
    vars: dict = Field(default_factory=dict)


def _unquote(v) -> str:
    """'1234QWer!' typed with its shell quotes into an Environment → 1234QWer!"""
    s = str(v or "").strip()
    return s[1:-1] if len(s) >= 2 and s[0] == s[-1] and s[0] in "'\"" else s


@app.post("/api/apic-token")
async def api_apic_token(req: ApicTokenReq):
    """v1.58.6: log in to the APIC of an Environment (APIC_BASEURL or APIC_HOST, APIC_USERNAME,
    APIC_PASSWORD) and return a fresh token. The page calls this before running a request,
    curl or Python that uses {{APIC_COOKIE}} / $APIC_COOKIE / $TOKEN when the stored token is
    missing or about to expire, and saves the new one into the Environment. Values are never
    logged; on the public site the address goes through the network guard."""
    import httpx
    v = req.vars or {}
    base = _unquote(v.get("APIC_BASEURL") or v.get("APIC_HOST") or "").rstrip("/")
    user, pwd = _unquote(v.get("APIC_USERNAME")), _unquote(v.get("APIC_PASSWORD"))
    if not (base and user and pwd):
        return {"ok": False, "error": "the Environment needs APIC_BASEURL (or APIC_HOST), APIC_USERNAME and APIC_PASSWORD"}
    if not base.startswith(("http://", "https://")):
        base = "https://" + base
    url = base + "/api/aaaLogin.json"
    if _pg.PUBLIC_MODE:
        try:
            _pg.check_url(url)
        except _pg.BlockedAddress as e:
            return {"ok": False, "error": str(e)}
    _audit.log_event("apic_token", host=base.split("//", 1)[-1].split("/", 1)[0])
    try:
        async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
            r = await client.post(url, json={"aaaUser": {"attributes": {"name": user, "pwd": pwd}}})
        d = r.json()
    except Exception as e:
        return {"ok": False, "error": f"APIC login failed: {type(e).__name__}: {str(e)[:200]}"}
    try:
        a = d["imdata"][0]["aaaLogin"]["attributes"]
        return {"ok": True, "token": a["token"],
                "refreshTimeoutSeconds": int(a.get("refreshTimeoutSeconds") or 600)}
    except (KeyError, IndexError, TypeError, ValueError):
        try:
            text = d["imdata"][0]["error"]["attributes"]["text"]
        except Exception:
            text = f"HTTP {r.status_code}"
        return {"ok": False, "error": f"APIC login refused: {text}"}


class ApixSpecReq(BaseModel):
    kind: str                      # cml | netbox
    env: str                       # the Environment that holds the address and the login


class ApixCallReq(BaseModel):
    kind: str
    env: str
    method: str = "GET"
    url: str                       # full URL Swagger-UI built (must be on the Environment's host)
    headers: dict = Field(default_factory=dict)
    body: str | None = None


def _apix_error(e) -> JSONResponse:
    return JSONResponse({"ok": False, "error": str(e)}, status_code=getattr(e, "status", 400))


@app.post("/api/apix/spec")
async def api_apix_spec(req: ApixSpecReq):
    """1.72.0: the live OpenAPI spec of the CML / NetBox in the Environment (API Explorer)."""
    from tools import api_explorer as _ax
    try:
        s = _ax.settings(req.kind, req.env)
        if _pg.PUBLIC_MODE:
            _pg.check_url(s["base"] + "/")
        _audit.log_event("apix_spec", kind=req.kind, host=s["base"].split("//", 1)[-1])
        return {"ok": True, "base": s["base"], "spec": await _ax.spec(req.kind, s)}
    except _pg.BlockedAddress as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=403)
    except _ax.ExplorerError as e:
        return _apix_error(e)


@app.post("/api/apix/call")
async def api_apix_call(req: ApixCallReq):
    """1.72.0: one "Try it out" of the API Explorer, sent with the Environment's login added.
    The answer is the host's own answer (status, type, body), so Swagger-UI shows it as is."""
    from fastapi.responses import Response as _Resp
    from tools import api_explorer as _ax
    try:
        s = _ax.settings(req.kind, req.env)
        if _pg.PUBLIC_MODE:
            _pg.check_url(req.url)
        _ax.check_call(req.kind, s, req.method, req.url)
        _audit.log_event("apix_call", kind=req.kind, method=req.method.upper(),
                         path=req.url[len(s["base"]):][:200])
        r = await _ax.call(req.kind, s, req.method, req.url, req.headers,
                           req.body.encode() if req.body is not None else None)
    except _pg.BlockedAddress as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=403)
    except _ax.ExplorerError as e:
        return _apix_error(e)
    except httpx.RequestError as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e} (is the lab running?)"}, status_code=502)
    return _Resp(content=r.content, status_code=r.status_code,
                 media_type=r.headers.get("content-type", "application/octet-stream"))


@app.post("/api/cml-token")
async def api_cml_token(req: ApicTokenReq):
    """1.67.0: log in to the CML of an Environment (cml or CML_HOST, username/CML_USERNAME, password/CML_PASSWORD)
    and return a fresh token, like /api/apic-token. The page calls it before a request, curl or Python that uses
    {{token}} / {{CML_TOKEN}} when the stored token is missing or about to expire, and saves it into the
    Environment. Values are never logged; on the public site the address goes through the network guard."""
    import httpx
    v = req.vars or {}
    base = _unquote(v.get("cml") or v.get("CML_HOST") or v.get("CML_URL") or "").rstrip("/")
    user = _unquote(v.get("username") or v.get("CML_USERNAME"))
    pwd = _unquote(v.get("password") or v.get("CML_PASSWORD"))
    if not (base and user and pwd):
        return {"ok": False, "error": "the Environment needs cml (the CML address), username and password"}
    if not base.startswith(("http://", "https://")):
        base = "https://" + base
    url = base + "/api/v0/authenticate"
    if _pg.PUBLIC_MODE:
        try:
            _pg.check_url(url)
        except _pg.BlockedAddress as e:
            return {"ok": False, "error": str(e)}
    _audit.log_event("cml_token", host=base.split("//", 1)[-1].split("/", 1)[0])
    try:
        async with httpx.AsyncClient(verify=False, timeout=15.0) as client:
            r = await client.post(url, json={"username": user, "password": pwd})
    except Exception as e:
        return {"ok": False, "error": f"CML login failed: {type(e).__name__}: {str(e)[:200]}"}
    try:
        d = r.json()
    except Exception:
        d = None
    if r.status_code == 200 and isinstance(d, str) and d:
        return {"ok": True, "token": d}
    text = d.get("description") if isinstance(d, dict) else ""
    return {"ok": False, "error": f"CML login refused: HTTP {r.status_code} {text or ''}".strip()
            + (" — check username / password in the Environment" if r.status_code in (401, 403) else "")}


class NetboxTokenReq(BaseModel):
    env: str


@app.post("/api/netbox-token")
async def api_netbox_token(req: NetboxTokenReq):
    """1.88.2: a working NetBox token for a run that uses {{token}}: the saved one if NetBox takes it, else a new one made with the
    Environment's username and password and saved there. Values are never logged."""
    import httpx
    from tools import api_explorer as _ax
    try:
        s = _ax.settings("netbox", req.env)
        if _pg.PUBLIC_MODE:
            _pg.check_url(s["base"] + "/")
        new = not s["token"]
        if not new:
            async with httpx.AsyncClient(verify=False, timeout=15.0) as c:
                r = await c.get(s["base"] + "/api/users/config/", headers=await _ax.auth_headers("netbox", s))
            new = _ax.netbox_refused(r)
        if new:
            await _ax.auth_headers("netbox", s, fresh=True)
            _audit.log_event("netbox_token", host=s["base"].split("//", 1)[-1])
        return {"ok": True, "token": s["token"], "new": new}
    except (_pg.BlockedAddress, _ax.ExplorerError) as e:
        return {"ok": False, "error": str(e)}
    except httpx.RequestError as e:
        return {"ok": False, "error": f"NetBox does not answer ({type(e).__name__}): is the lab running?"}


@app.post("/api/curl-execute")
async def api_curl_execute(req: CurlExecuteRequest):
    """Run the pasted text through the host shell (bash -lc). Captures stdout, stderr,
    exit code, timing.

    v1.8.1: this pane mirrors a terminal on the host VM. The text is handed verbatim to
    `bash -lc`, so pipes (| jq), command substitution $( ), variables ($VAR / export),
    and && chains all work exactly as they would in the user's shell. Because each Run is
    a fresh `bash -lc`, variables only persist *within a single paste* — to chain an ACI
    login → token → call, paste the whole script in one go.

    NOTE: this executes arbitrary shell on the host as the service user. It is intended
    for a single-user localhost deployment; do not expose port 7071 to untrusted networks.
    """
    import asyncio
    import time
    import os as _os
    import re as _re
    import tempfile as _tf

    cmd_text = req.curl_command.strip()
    if not cmd_text:
        raise HTTPException(400, "command is empty")

    # v1.58.3: the public site has no shell for its users — curl_safe reads the pasted
    # curl command(s) and runs the curl binary itself, through the network guard.
    if _pg.PUBLIC_MODE:
        import curl_safe as _cs
        _audit.log_event("curl_execute_ui", shell="curl_safe", first_token="curl", length=len(cmd_text))
        return await _cs.run(cmd_text, dict(req.env_vars or {}), req.timeout_seconds)

    # v1.18.0 (issue-1): capture response headers per curl invocation. We append
    # `-D <tmpfile>` to each `curl ...` so headers are dumped to a file without
    # disturbing the user's own flags/output. One temp file per curl, in order.
    _hdr_files: list[str] = []
    def _inject_dump(m):
        f = _tf.NamedTemporaryFile(prefix="curlhdr_", suffix=".txt", delete=False)
        f.close()
        _hdr_files.append(f.name)
        return m.group(0) + f" -D {f.name} "
    # match a curl command token at start of line or after a shell separator
    instrumented = _re.sub(r'(?m)(?:^|(?<=[;&|]))\s*curl\b', _inject_dump, cmd_text)

    # First non-empty, non-comment token — for the audit log only (no longer a guard).
    first_tok = ""
    for line in cmd_text.splitlines():
        s = line.strip()
        if s and not s.startswith("#"):
            first_tok = s.split()[0] if s.split() else ""
            break

    _audit.log_event("curl_execute_ui", shell="bash -lc", first_token=first_tok,
                     length=len(cmd_text))

    # v1.28.0 issue-2: inject the active Environment's vars into the process env so the
    # pasted command can reference $APIC_HOST etc. The shell text itself can still export/
    # override its own vars (those win, since they run inside the shell).
    _merged_env = dict(_os.environ)
    for _k, _v in (req.env_vars or {}).items():
        if _k:
            _merged_env[str(_k)] = str(_v)
    # 1.78.0: Connect VPN — when every URL in the paste is a VPN address, curl goes through it
    _urls = _re.findall(r"https?://[^\s'\"]+", _re.sub(r"\$\{?(\w+)\}?",
                        lambda m: _merged_env.get(m.group(1), ""), cmd_text))
    _vias = {_vpn.proxy_for_url(u) for u in _urls}
    if _urls and len(_vias) == 1 and None not in _vias:
        _merged_env["ALL_PROXY"] = _merged_env["all_proxy"] = _vias.pop()
        _merged_env.pop("NO_PROXY", None); _merged_env.pop("no_proxy", None)

    t0 = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_exec(
            "bash", "-lc", instrumented,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_merged_env,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=req.timeout_seconds
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            return {
                "ok": False,
                "error": f"timeout after {req.timeout_seconds}s",
                "elapsed_ms": elapsed_ms,
            }

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        # v1.18.0 (issue-1): collect captured headers, in invocation order
        header_blocks = []
        for i, hf in enumerate(_hdr_files):
            try:
                with open(hf, "r", encoding="utf-8", errors="replace") as fh:
                    raw = fh.read().strip()
            except Exception:
                raw = ""
            if raw:
                # a -D dump may contain multiple status lines on redirects; keep last block
                blocks = [b for b in raw.split("\n\n") if b.strip()]
                header_blocks.append({"index": i + 1, "raw": (blocks[-1] if blocks else raw).strip()})
        for hf in _hdr_files:
            try: _os.unlink(hf)
            except OSError: pass
        return {
            "ok": True,
            "exit_code": proc.returncode,
            "stdout": stdout.decode("utf-8", errors="replace"),
            "stderr": stderr.decode("utf-8", errors="replace"),
            "elapsed_ms": elapsed_ms,
            "header_blocks": header_blocks,   # [{index, raw}], one per curl
        }
    except FileNotFoundError:
        raise HTTPException(500, "bash not found on server")
    except Exception as e:
        for hf in _hdr_files:
            try: _os.unlink(hf)
            except OSError: pass
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return {
            "ok": False,
            "error": f"{type(e).__name__}: {e}",
            "elapsed_ms": elapsed_ms,
        }


# ============================================================
# v1.18.0 (issue-2b) — server-side jq filtering
# ============================================================
class JqRequest(BaseModel):
    json_text: str
    filter: str
    raw_output: bool = False   # jq -r


@app.post("/api/jq")
async def api_jq(req: JqRequest):
    """Run the system `jq` binary on supplied JSON. Used by the https-restconf response
    filter when the user picks the 'Server (system jq)' engine.

    Safety: the filter is passed as a single argv (no shell) so it cannot inject commands;
    JSON is fed on stdin; size-capped and time-limited.
    """
    import asyncio
    import shutil as _sh

    if not req.filter.strip():
        raise HTTPException(400, "empty filter")
    if len(req.json_text) > 8_000_000:
        raise HTTPException(413, "JSON too large for server-side jq (>8 MB)")
    if _sh.which("jq") is None:
        return {"ok": False, "error": "`jq` is not installed on the server — use the Browser (wasm) engine instead."}

    argv = ["jq"]
    if req.raw_output:
        argv.append("-r")
    argv.append(req.filter)   # single arg → no shell injection

    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(
            proc.communicate(input=req.json_text.encode()), timeout=15)
    except asyncio.TimeoutError:
        return {"ok": False, "error": "jq timed out (15s)"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    if proc.returncode != 0:
        return {"ok": False, "error": err.decode("utf-8", "replace").strip() or "jq error"}
    return {"ok": True, "output": out.decode("utf-8", "replace")}


@app.post("/api/python-execute")
async def api_python_execute(req: PythonExecuteRequest):
    """build-2: run a pasted Python script on the host via `python3 -` (program on stdin).

    Mirrors /api/curl-execute: captures stdout, stderr, exit code, timing. Same execution
    model — arbitrary code as the service user, intended for single-user localhost only;
    do not expose port 7071. `requests` must be pip-installed on the VM for the requests
    snippet; the stdlib http.client path needs nothing.
    """
    import asyncio
    import time

    code = req.code
    if not code.strip():
        raise HTTPException(400, "code is empty")

    user_env = _py_parse_env_text(req.env_text)
    # v1.28.0 issue-2: layering — service env < Environment vars < pane env-box (most local wins)
    _env_layer = {str(k): str(v) for k, v in (req.env_vars or {}).items() if k}
    _audit.log_event("python_execute_ui", length=len(code),
                     env_keys=sorted(set(list(user_env.keys()) + list(_env_layer.keys()))))  # keys only

    t0 = time.monotonic()
    if _remote_exec.ENABLED:          # public site: on the runner, with only the user's variables
        try:
            r = await _remote_exec.acall("python", ["-"], {**_env_layer, **user_env},
                                         stdin=code, timeout=req.timeout_seconds)
        except Exception as e:
            return {"ok": False, "error": f"runner: {e}", "elapsed_ms": int((time.monotonic() - t0) * 1000)}
        if r.get("timeout"):
            return {"ok": False, "error": f"timeout after {req.timeout_seconds}s", "elapsed_ms": r.get("elapsed_ms")}
        return {"ok": True, "exit_code": r.get("rc"), "stdout": r.get("stdout", ""),
                "stderr": r.get("stderr", ""), "elapsed_ms": r.get("elapsed_ms")}
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-",
            env={**os.environ, **_env_layer, **user_env},  # pane box > Environment > service
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input=code.encode("utf-8")), timeout=req.timeout_seconds
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            return {"ok": False, "error": f"timeout after {req.timeout_seconds}s",
                    "elapsed_ms": elapsed_ms}

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return {
            "ok": True,
            "exit_code": proc.returncode,
            "stdout": stdout.decode("utf-8", errors="replace"),
            "stderr": stderr.decode("utf-8", errors="replace"),
            "elapsed_ms": elapsed_ms,
        }
    except FileNotFoundError:
        raise HTTPException(500, "python3 not found on server")
    except Exception as e:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return {
            "ok": False,
            "error": f"{type(e).__name__}: {e}",
            "elapsed_ms": elapsed_ms,
        }


# ============================================================
# v1.15.0 — Python pane: multi-file runner + env vars + lint
# ============================================================
import re as _py_re
import shutil as _py_shutil
import tempfile as _py_tempfile

_PYFILE_NAME_RE = _py_re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")


class PyFile(BaseModel):
    name: str
    content: str = ""


class PythonRunRequest(BaseModel):
    """v1.15.0: run a multi-file Python project in a throwaway temp dir.

    All files are written into one fresh directory and the entry file is executed with
    cwd=that dir, so `import otherfile` between pasted files works exactly like files
    sitting in the same folder on the VM. env_text is .env-style KEY=VALUE lines; those
    override the service environment for this run only (box -> service env -> fail).
    """
    files: list[PyFile]
    entry: str
    env_text: str = ""
    timeout_seconds: int = Field(default=30, ge=1, le=300)


class PythonLintRequest(BaseModel):
    files: list[PyFile]


def _py_parse_env_text(env_text: str) -> dict:
    """Parse .env-style lines. Ignores blanks/#comments; strips optional quotes."""
    out: dict[str, str] = {}
    for raw in (env_text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            out[key] = val
    return out


def _py_validate_files(files: list[PyFile], entry: str | None = None) -> None:
    if not files:
        raise HTTPException(400, "no files")
    names = set()
    for f in files:
        if not _PYFILE_NAME_RE.match(f.name) or ".." in f.name:
            raise HTTPException(400, f"bad filename: {f.name!r} (letters/digits/._- only, no paths)")
        if f.name in names:
            raise HTTPException(400, f"duplicate filename: {f.name}")
        names.add(f.name)
    if entry is not None:
        if entry not in names:
            raise HTTPException(400, f"entry file {entry!r} is not among the files")
        if not entry.endswith(".py"):
            raise HTTPException(400, "entry file must be a .py file")


@app.post("/api/python-run")
async def api_python_run(req: PythonRunRequest):
    """v1.15.0: multi-file run. Same trust model as /api/python-execute (arbitrary code
    as the service user; single-user localhost only — do not expose port 7071).

    Audit: file names, entry and env KEYS are logged; env VALUES are never logged
    (Issue-1: tokens/secrets must not land in logs in any readable form).
    """
    import asyncio
    import time

    _py_validate_files(req.files, req.entry)
    user_env = _py_parse_env_text(req.env_text)

    _audit.log_event(
        "python_run_ui",
        entry=req.entry,
        files=[f.name for f in req.files],
        env_keys=sorted(user_env.keys()),  # keys only — values intentionally omitted
        total_bytes=sum(len(f.content) for f in req.files),
    )

    tmpdir = _py_tempfile.mkdtemp(prefix="pyrun_")
    t0 = time.monotonic()
    try:
        for f in req.files:
            with open(os.path.join(tmpdir, f.name), "w", encoding="utf-8") as fh:
                fh.write(f.content)

        if _remote_exec.ENABLED:      # public site: on the runner, with only the user's variables
            r = await _remote_exec.acall("python", [req.entry], user_env, tree_dir=Path(tmpdir),
                                         timeout=req.timeout_seconds)
            if r.get("timeout"):
                return {"ok": False, "error": f"timeout after {req.timeout_seconds}s",
                        "elapsed_ms": r.get("elapsed_ms")}
            return {"ok": True, "exit_code": r.get("rc"), "stdout": r.get("stdout", ""),
                    "stderr": r.get("stderr", ""), "elapsed_ms": r.get("elapsed_ms")}

        run_env = {**os.environ, **user_env}  # box overrides service; service is fallback

        proc = await asyncio.create_subprocess_exec(
            sys.executable, req.entry,
            cwd=tmpdir,
            env=run_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=req.timeout_seconds
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return {"ok": False, "error": f"timeout after {req.timeout_seconds}s",
                    "elapsed_ms": int((time.monotonic() - t0) * 1000)}

        return {
            "ok": True,
            "exit_code": proc.returncode,
            "stdout": stdout.decode("utf-8", errors="replace"),
            "stderr": stderr.decode("utf-8", errors="replace"),
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }
    except HTTPException:
        raise
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}",
                "elapsed_ms": int((time.monotonic() - t0) * 1000)}
    finally:
        _py_shutil.rmtree(tmpdir, ignore_errors=True)


class PythonFormatRequest(BaseModel):
    content: str = Field(default="", max_length=2_000_000)


@app.post("/api/python-format")
async def api_python_format(req: PythonFormatRequest):
    """v1.54.0: ✨ Format in the Python editors — `ruff format -` on the text (nothing runs)."""
    import asyncio
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "ruff", "format", "--isolated", "--stdin-filename", "main.py", "-",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(req.content.encode()), timeout=20)
    except FileNotFoundError:
        return {"ok": False, "error": "ruff is not installed in the app venv (pip install ruff)"}
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except Exception:
            pass
        return {"ok": False, "error": "ruff format timed out"}
    if proc.returncode != 0:
        e = err.decode("utf-8", "replace").strip()
        if "No module named ruff" in e:
            return {"ok": False, "error": "ruff is not installed in the app venv (pip install ruff)"}
        lines = [l for l in e.splitlines() if l.strip()]
        return {"ok": False, "error": "not formatted — fix the syntax error first: " + (lines[0][:200] if lines else "ruff format failed")}
    return {"ok": True, "content": out.decode("utf-8", "replace")}


def _ruff_fix(item: dict) -> dict:
    """ruff's own correction, for Ctrl+. in the editor."""
    end = item.get("end_location") or {}
    out = {"end": end.get("column")} if end.get("row") == (item.get("location") or {}).get("row") else {}
    f = item.get("fix") or {}
    if f.get("edits"):
        out["fix"] = {"title": f.get("message") or "Fix it", "edits": [
            {"text": e.get("content") or "", "line": e["location"]["row"], "col": e["location"]["column"],
             "end_line": e["end_location"]["row"], "end_col": e["end_location"]["column"]} for e in f["edits"]]}
    return out


def _smart_py_issues(files, issues) -> list:
    """Two checks ruff does not make (tools/smart_help.py), and "did you mean" for unknown names."""
    import difflib
    import builtins
    raw = [{"name": f.name, "content": f.content} for f in files]
    try:
        more = _smart.python_checks(raw)
    except Exception:
        more = []

    def mean(x, word, names):
        near = difflib.get_close_matches(word, names, n=1, cutoff=0.7)
        if near:
            x["message"] += f". Did you mean '{near[0]}'?"
            x["fix"] = {"title": f"Change to '{near[0]}'", "edits": [{"text": near[0], "line": x["line"], "col": x["col"],
                                                                     "end_line": x["line"], "end_col": x["col"] + len(word)}]}
    for x in more:
        have = x.pop("have", None)
        if have:
            mean(x, x["message"].rsplit("'", 2)[1], have)
    for x in issues:
        m = _py_re.match(r"Undefined name `(\w+)`", x["message"]) if x["code"] == "F821" else None
        if m and "fix" not in x:
            src = next((f["content"] for f in raw if f["name"] == x["file"]), "")
            mean(x, m.group(1), _smart.py_names(src) | set(dir(builtins)))
    return more


@app.post("/api/python-lint")
async def api_python_lint(req: PythonLintRequest):
    """v1.15.0: static checks on the pasted files, before running.

    Prefers ruff (pip install ruff into the venv), falls back to pyflakes, else reports
    that no linter is installed. Returns [{file, line, col, code, message}].
    """
    import asyncio
    import json as _json

    _py_validate_files(req.files)
    py_files = [f for f in req.files if f.name.endswith(".py")]
    if not py_files:
        return {"ok": True, "linter": None, "issues": []}

    tmpdir = _py_tempfile.mkdtemp(prefix="pylint_")
    try:
        for f in py_files:
            with open(os.path.join(tmpdir, f.name), "w", encoding="utf-8") as fh:
                fh.write(f.content)

        async def _run(*argv):
            proc = await asyncio.create_subprocess_exec(
                *argv, cwd=tmpdir,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            out, err = await asyncio.wait_for(proc.communicate(), timeout=30)
            return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

        # --- ruff (preferred) ---
        try:
            rc, out, err = await _run(sys.executable, "-m", "ruff", "check",
                                      "--output-format=json", "--exit-zero", ".")
            issues = []
            for item in _json.loads(out or "[]"):
                issues.append({
                    "file": os.path.basename(item.get("filename", "")),
                    "line": (item.get("location") or {}).get("row", 1),
                    "col": (item.get("location") or {}).get("column", 1),
                    "code": item.get("code") or "",
                    "message": item.get("message") or "",
                    **_ruff_fix(item),
                })
            issues += _smart_py_issues(req.files, issues)       # 1.84.0
            return {"ok": True, "linter": "ruff", "issues": issues}
        except (FileNotFoundError, _json.JSONDecodeError, ModuleNotFoundError):
            pass
        except Exception:
            pass  # fall through to pyflakes

        # --- pyflakes fallback ---
        try:
            rc, out, err = await _run(sys.executable, "-m", "pyflakes",
                                      *[f.name for f in py_files])
            issues = []
            pat = _py_re.compile(r"^(?P<file>[^:]+):(?P<line>\d+):(?:(?P<col>\d+):)?\s*(?P<msg>.*)$")
            for line in (out + "\n" + err).splitlines():
                m = pat.match(line.strip())
                if m:
                    issues.append({
                        "file": os.path.basename(m.group("file")),
                        "line": int(m.group("line")),
                        "col": int(m.group("col") or 1),
                        "code": "pyflakes",
                        "message": m.group("msg"),
                    })
            return {"ok": True, "linter": "pyflakes", "issues": issues}
        except Exception:
            pass

        return {"ok": False, "linter": None, "issues": [],
                "error": "no linter found — install one into the venv: pip install ruff"}
    finally:
        _py_shutil.rmtree(tmpdir, ignore_errors=True)


# ============================================================
# v1.16.0 (issue-5) — RAG corpus browser (read-only)
# ============================================================
from pathlib import Path as _RagPath

_RAG_CORPUS_DIR = _RagPath(os.environ.get(
    "RAG_CORPUS_DIR", "~/DevnetExpert/mock3/software_ai/rag-corpus")).expanduser()


@app.get("/api/rag-files")
async def api_rag_files():
    """List files in the RAG corpus directory (recursive). Read-only browser, phase 1."""
    if not _RAG_CORPUS_DIR.is_dir():
        return {"ok": False, "dir": str(_RAG_CORPUS_DIR), "files": [],
                "error": "corpus directory not found"}
    files = []
    for p in sorted(_RAG_CORPUS_DIR.rglob("*")):
        if not p.is_file() or p.name.startswith("."):
            continue
        st = p.stat()
        files.append({
            "name": str(p.relative_to(_RAG_CORPUS_DIR)),
            "size": st.st_size,
            "mtime": int(st.st_mtime),
        })
    chunk_count = None
    try:
        chunk_count = rag_retriever.rag_chunk_count()
    except Exception:
        pass
    return {"ok": True, "dir": str(_RAG_CORPUS_DIR), "files": files,
            "chunk_count": chunk_count}


@app.get("/api/rag-file")
async def api_rag_file(name: str):
    """Return one corpus file's text. Path-validated: must resolve inside the corpus dir."""
    if not name or name.startswith("/") or ".." in name.split("/"):
        raise HTTPException(400, "bad name")
    target = (_RAG_CORPUS_DIR / name).resolve()
    try:
        target.relative_to(_RAG_CORPUS_DIR.resolve())
    except ValueError:
        raise HTTPException(400, "path escapes corpus directory")
    if not target.is_file():
        raise HTTPException(404, "file not found")
    if target.stat().st_size > 2_000_000:
        raise HTTPException(413, "file too large for the viewer (>2 MB)")
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        raise HTTPException(500, f"read failed: {type(e).__name__}: {e}")
    return {"ok": True, "name": name, "content": text}




# ============================================================
# v1.16.3 — RAG query conditioning + v1.17.0 golden whole-file injection
# ============================================================
import re as _ragre

def _condition_rag_query(text: str, cap: int = 400) -> str:
    """v1.16.3 (issue-4): build a clean embedding query from a chat message.

    User messages often carry large YAML/code blocks (source-of-truth data). Embedding
    all of it dilutes the semantic signal and retrieval drifts to generic course files.
    Strategy: drop fenced ``` blocks, drop data-looking lines (indented, list items,
    bare key: value), keep the instruction prose, cap the length.
    """
    if not text:
        return text
    t = _ragre.sub(r"```.*?```", " ", text, flags=_ragre.S)      # fenced blocks
    kept = []
    for line in t.splitlines():
        if not line.strip():
            continue
        if line[:1] in (" ", "\t"):          # indented => data block
            continue
        s = line.strip()
        if s.startswith("- "):                # YAML list item
            continue
        if _ragre.match(r"^[A-Za-z0-9_.-]+:\s*\S*$", s):   # bare key: value
            continue
        kept.append(s)
    out = " ".join(kept).strip() or text.strip()
    return out[:cap]


def _expand_golden_chunks(chunks: list) -> list:
    """v1.17.0 (issue-1): if a retrieved chunk comes from rag-corpus/golden/, replace all
    of that file's chunks with ONE entry holding the ENTIRE file. Golden docs are small,
    curated, verified ground truth — partial chunks invite the model to fill gaps from
    memory, which is exactly the failure mode they exist to prevent.
    """
    golden_dir = _RAG_CORPUS_DIR / "golden"
    seen_golden: dict[str, str] = {}
    out: list = []
    for c in chunks:
        src_name = (c.get("source") or "").strip()
        fp = golden_dir / src_name
        try:
            is_golden = bool(src_name) and fp.is_file() and fp.stat().st_size <= 131072
        except OSError:
            is_golden = False
        if not is_golden:
            out.append(c)
            continue
        if src_name in seen_golden:
            continue  # whole file already injected once
        try:
            content = fp.read_text(encoding="utf-8", errors="replace")
        except Exception:
            out.append(c)
            continue
        seen_golden[src_name] = content
        nc = dict(c)
        nc["source"] = f"golden/{src_name} (FULL FILE — verified ground truth)"
        nc["text"] = content
        out.append(nc)
    return out


# ============================================================
# v1.12.0 — RESTCONF collections + environments (Postman-format JSON on disk)
# ============================================================
from tools import restconf_store as _rc_store
from tools import restconf_tree as _rc_tree   # v1.19.0: nested collection tree


# ===================== v1.19.0: RESTCONF collection tree =====================
def _scope_of(req) -> str:
    s = getattr(req, "scope", None) or "restconf"
    if s not in _rc_tree.SCOPES:
        raise HTTPException(400, f"unknown scope {s!r}")
    return s


class RcTreeAddFolder(BaseModel):
    parent_id: str
    name: str = "New folder"
    scope: str = "restconf"

class RcTreeAddRequest(BaseModel):
    parent_id: str
    name: str
    request: dict
    scope: str = "restconf"

class RcTreeUpdateRequest(BaseModel):
    node_id: str
    request: dict
    name: Optional[str] = None
    scope: str = "restconf"

class RcTreeRename(BaseModel):
    node_id: str
    name: str
    scope: str = "restconf"

class RcTreeId(BaseModel):
    node_id: str
    scope: str = "restconf"

class RcTreeMove(BaseModel):
    node_id: str
    new_parent_id: str
    index: Optional[int] = None
    scope: str = "restconf"


@app.get("/api/rc-tree")
def api_rc_tree(scope: str = "restconf"):
    if scope not in _rc_tree.SCOPES:
        raise HTTPException(400, f"unknown scope {scope!r}")
    return {"ok": True, "tree": _rc_tree.load_tree(scope), "scope": scope}


@app.post("/api/rc-tree/add-folder")
def api_rc_tree_add_folder(req: RcTreeAddFolder):
    scope = _scope_of(req); tree = _rc_tree.load_tree(scope)
    try:
        node = _rc_tree.add_folder(tree, req.parent_id, req.name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _rc_tree.save_tree(tree, scope)
    return {"ok": True, "node": node, "tree": tree}


@app.post("/api/rc-tree/add-request")
def api_rc_tree_add_request(req: RcTreeAddRequest):
    scope = _scope_of(req); tree = _rc_tree.load_tree(scope)
    try:
        node = _rc_tree.add_request(tree, req.parent_id, req.name, req.request)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _rc_tree.save_tree(tree, scope)
    return {"ok": True, "node": node, "tree": tree}


@app.post("/api/rc-tree/update-request")
def api_rc_tree_update_request(req: RcTreeUpdateRequest):
    scope = _scope_of(req); tree = _rc_tree.load_tree(scope)
    try:
        _rc_tree.update_request(tree, req.node_id, req.request, req.name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _rc_tree.save_tree(tree, scope)
    return {"ok": True, "tree": tree}


@app.post("/api/rc-tree/rename")
def api_rc_tree_rename(req: RcTreeRename):
    scope = _scope_of(req); tree = _rc_tree.load_tree(scope)
    try:
        _rc_tree.rename_node(tree, req.node_id, req.name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _rc_tree.save_tree(tree, scope)
    return {"ok": True, "tree": tree}


@app.post("/api/rc-tree/delete")
def api_rc_tree_delete(req: RcTreeId):
    scope = _scope_of(req); tree = _rc_tree.load_tree(scope)
    try:
        _rc_tree.delete_node(tree, req.node_id)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _rc_tree.save_tree(tree, scope)
    return {"ok": True, "tree": tree}


class RcTreeImport(BaseModel):
    collection: dict
    scope: str = "restconf"


@app.post("/api/rc-tree/import-collection")
def api_rc_tree_import(req: RcTreeImport):
    scope = _scope_of(req); tree = _rc_tree.load_tree(scope)
    try:
        _rc_tree.import_postman_collection(tree, req.collection)
    except Exception as e:
        raise HTTPException(400, f"import failed: {e}")
    _rc_tree.save_tree(tree, scope)
    return {"ok": True, "tree": tree}


@app.post("/api/rc-tree/move")
def api_rc_tree_move(req: RcTreeMove):
    scope = _scope_of(req); tree = _rc_tree.load_tree(scope)
    try:
        _rc_tree.move_node(tree, req.node_id, req.new_parent_id, req.index)
    except ValueError as e:
        raise HTTPException(400, str(e))
    _rc_tree.save_tree(tree, scope)
    return {"ok": True, "tree": tree}


class RcNameReq(BaseModel):
    name: str


class RcRenameReq(BaseModel):
    old: str
    new: str


class RcRequestSaveReq(BaseModel):
    project: str
    request: dict


class RcRequestDeleteReq(BaseModel):
    project: str
    name: str


class RcImportReq(BaseModel):
    collection: dict
    name: Optional[str] = None


class RcEnvSaveReq(BaseModel):
    name: str
    vars: dict = Field(default_factory=dict)


class RcEnvImportReq(BaseModel):
    environment: dict
    name: Optional[str] = None


@app.get("/api/rc-projects")
def api_rc_projects():
    return {"ok": True, "projects": _rc_store.list_projects()}


@app.post("/api/rc-project-create")
def api_rc_project_create(req: RcNameReq):
    try:
        _rc_store.create_project(req.name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/rc-project-delete")
def api_rc_project_delete(req: RcNameReq):
    _rc_store.delete_project(req.name)
    return {"ok": True}


@app.post("/api/rc-project-rename")
def api_rc_project_rename(req: RcRenameReq):
    try:
        _rc_store.rename_project(req.old, req.new)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.get("/api/rc-project-requests")
def api_rc_project_requests(name: str):
    return {"ok": True, "requests": _rc_store.get_project_requests(name)}


@app.post("/api/rc-request-save")
def api_rc_request_save(req: RcRequestSaveReq):
    if not (req.request or {}).get("name"):
        raise HTTPException(400, "request.name is required")
    _rc_store.save_request(req.project, req.request)
    return {"ok": True}


@app.post("/api/rc-request-delete")
def api_rc_request_delete(req: RcRequestDeleteReq):
    _rc_store.delete_request(req.project, req.name)
    return {"ok": True}


@app.get("/api/rc-project-export")
def api_rc_project_export(name: str):
    try:
        return _rc_store.export_project(name)
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.post("/api/rc-import")
def api_rc_import(req: RcImportReq):
    try:
        nm = _rc_store.import_collection(req.collection, req.name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "name": nm}


@app.get("/api/rc-envs")
def api_rc_envs():
    return {"ok": True, "envs": _rc_store.list_environments()}


@app.get("/api/rc-env")
def api_rc_env(name: str):
    return {"ok": True, **_rc_store.get_environment(name)}


@app.post("/api/rc-env-save")
def api_rc_env_save(req: RcEnvSaveReq):
    try:
        _rc_store.save_environment(req.name, req.vars)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/rc-env-delete")
def api_rc_env_delete(req: RcNameReq):
    _rc_store.delete_environment(req.name)
    return {"ok": True}


@app.get("/api/rc-env-export")
def api_rc_env_export(name: str):
    try:
        return _rc_store.export_environment(name)
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.post("/api/rc-env-import")
def api_rc_env_import(req: RcEnvImportReq):
    try:
        nm = _rc_store.import_environment(req.environment, req.name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "name": nm}


class XPathTestRequest(BaseModel):
    """v1.13.0: run a real XPath 1.0 expression against given XML (the XPath Result pane)."""
    xml: str
    expr: str
    ignore_ns: bool = True


@app.post("/api/xpath-test")
def api_xpath_test(req: XPathTestRequest):
    """v1.13.0: evaluate a real XPath 1.0 expression (predicates, //, @attr, functions,
    and/or, positions) against the supplied XML using lxml. With ignore_ns (default) the
    tree's namespaces are stripped so unprefixed expressions just work on RESTCONF/NETCONF
    XML; otherwise the document's declared namespaces are available (default ns as 'ns')."""
    from lxml import etree

    xml = (req.xml or "").strip()
    expr = (req.expr or "").strip()
    if not xml:
        raise HTTPException(400, "no XML to filter — run an XPath query first")
    if not expr:
        raise HTTPException(400, "empty XPath expression")

    try:
        root = etree.fromstring(xml.encode("utf-8"), parser=etree.XMLParser(recover=True))
    except etree.XMLSyntaxError as e:
        raise HTTPException(400, f"XML parse error: {e}")
    if root is None:
        raise HTTPException(400, "could not parse XML")

    nsmap = None
    if req.ignore_ns:
        for el in root.iter():
            if isinstance(el.tag, str) and "}" in el.tag:
                el.tag = el.tag.split("}", 1)[1]
            for name in list(el.attrib):
                if "}" in name:
                    el.attrib[name.split("}", 1)[1]] = el.attrib.pop(name)
        etree.cleanup_namespaces(root)
    else:
        nsmap = {(k or "ns"): v for k, v in (root.nsmap or {}).items()}

    try:
        result = root.xpath(expr, namespaces=nsmap)
    except etree.XPathEvalError as e:
        raise HTTPException(400, f"XPath error: {e}")
    except Exception as e:
        raise HTTPException(400, f"XPath error: {type(e).__name__}: {e}")

    matches = []
    if isinstance(result, list):
        count = len(result)
        rtype = "nodeset"
        for item in result:
            if isinstance(item, etree._Element):
                matches.append(etree.tostring(item, pretty_print=True, encoding="unicode").rstrip())
            else:
                matches.append(str(item))
    else:
        count = 1
        rtype = type(result).__name__  # bool / float / str
        matches = [str(result)]

    return {"ok": True, "count": count, "type": rtype, "matches": matches}


# ============================================================
# v1.14.0 — saved XPath queries (plain JSON projects on disk)
# ============================================================
from tools import xpath_store as _xq_store


class XqNameReq(BaseModel):
    name: str


class XqSaveReq(BaseModel):
    project: str
    query: dict


class XqDeleteReq(BaseModel):
    project: str
    name: str


class XqImportReq(BaseModel):
    data: dict
    name: Optional[str] = None


@app.get("/api/xq-projects")
def api_xq_projects():
    return {"ok": True, "projects": _xq_store.list_projects()}


@app.post("/api/xq-project-create")
def api_xq_project_create(req: XqNameReq):
    try:
        _xq_store.create_project(req.name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.post("/api/xq-project-delete")
def api_xq_project_delete(req: XqNameReq):
    _xq_store.delete_project(req.name)
    return {"ok": True}


@app.get("/api/xq-queries")
def api_xq_queries(name: str):
    return {"ok": True, "queries": _xq_store.get_queries(name)}


@app.post("/api/xq-save")
def api_xq_save(req: XqSaveReq):
    if not (req.query or {}).get("name"):
        raise HTTPException(400, "query.name is required")
    _xq_store.save_query(req.project, req.query)
    return {"ok": True}


@app.post("/api/xq-delete")
def api_xq_delete(req: XqDeleteReq):
    _xq_store.delete_query(req.project, req.name)
    return {"ok": True}


@app.get("/api/xq-export")
def api_xq_export(name: str):
    try:
        return _xq_store.export_project(name)
    except ValueError as e:
        raise HTTPException(404, str(e))


@app.post("/api/xq-import")
def api_xq_import(req: XqImportReq):
    try:
        nm = _xq_store.import_project(req.data, req.name)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "name": nm}


class NetconfXpathRequest(BaseModel):
    """Direct NETCONF XPath query — no LLM. Returns XML."""
    device_name: str
    xpath: str
    source: str = Field(default="state", pattern="^(state|config)$")
    timeout_seconds: int = Field(default=60, ge=5, le=300)


@app.post("/api/netconf-xpath")
async def api_netconf_xpath(req: NetconfXpathRequest):
    """Execute an XPath query against the device via NETCONF.

    source='state' uses NETCONF <get> (operational state).
    source='config' uses NETCONF <get-config source=running> (configuration).
    """
    devs = {d.name: d for d in _inventory.load_devices()}
    d = devs.get(req.device_name)
    if not d:
        raise HTTPException(400, f"unknown device {req.device_name!r}")
    if _inventory.wrong_kind(d):
        raise HTTPException(400, _inventory.wrong_kind(d))

    # v1.48.1: the textarea preserves newlines/indentation. An XPath typed across
    # several lines reached the device with an embedded newline, and IOS-XE
    # answered with an empty <data/>. Whitespace between XPath tokens is
    # insignificant, so collapse it (quoted literals are left untouched).
    from tools.py_export import normalize_xpath as _norm_xp
    req.xpath = _norm_xp(req.xpath)

    _audit.log_event("netconf_xpath_ui",
                    device=d.name, source=req.source, xpath=req.xpath)

    # Reuse the existing _sync_get_state / _sync_get_config with filter_type=xpath
    from tools import netconf_tools as _nctools
    import time, asyncio

    t0 = time.monotonic()
    try:
        if req.source == "state":
            result = await asyncio.get_event_loop().run_in_executor(
                None, _nctools._sync_get_state, d, "xpath", "", req.xpath
            )
        else:
            result = await asyncio.get_event_loop().run_in_executor(
                None, _nctools._sync_get_config, d, "xpath", "", req.xpath
            )
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        pretty = pretty_xml(result)
        from tools.ui_results import set_last_result
        set_last_result("netconf-xpath", pretty, device=d.name,
                        query=req.xpath, source=req.source, kind="xml")
        # v1.61.0: say which prefixes were declared, so the user sees how it was sent
        _pc = _nctools._PREFIX_CACHE.get(d.host, {})
        return {
            "ok": True,
            "result_xml": pretty,
            "elapsed_ms": elapsed_ms,
            "device": d.name,
            "source": req.source,
            "xpath": req.xpath,
            "namespaces": {p: _pc[p] for p in _nctools.xpath_prefixes(req.xpath) if p in _pc},
        }
    except Exception as e:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return {
            "ok": False,
            "error": f"{type(e).__name__}: {e}",
            "elapsed_ms": elapsed_ms,
            "device": d.name,
        }


# ----------------------------- v1.30.0: YANG Explorer ----------------------------- #
# Upload .yang files into a repository, parse a module into a tree, and generate
# RESTCONF paths + XPath for a selected node. Files on disk (no DB), parsed with pyang.
from tools import yang_store, yang_parser, yang_generate


@app.get("/api/yang/repos")
def api_yang_repos():
    # 1.79.0: + storage used / allowed (quota 0 = unlimited)
    return {"ok": True, "repos": yang_store.list_repos(), "storage": yang_store.quota_info()}


class YangRepoReq(BaseModel):
    name: str

@app.post("/api/yang/repos/create")
def api_yang_repo_create(req: YangRepoReq):
    try:
        return {"ok": True, "repo": yang_store.create_repo(req.name)}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


@app.post("/api/yang/repos/delete")
def api_yang_repo_delete(req: YangRepoReq):
    try:
        yang_store.delete_repo(req.name)
        return {"ok": True}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


@app.post("/api/yang/upload")
async def api_yang_upload(repo: str = Form(...), files: list[UploadFile] = File(...)):
    """Upload one or more .yang files into a repository."""
    try:
        yang_store.create_repo(repo)
        added = []
        for f in files:
            content = (await f.read()).decode("utf-8", errors="replace")
            added.append(yang_store.add_module(repo, f.filename, content))
        return {"ok": True, "added": added}
    except Exception as e:
        log.exception("yang upload failed")
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


class YangTreeReq(BaseModel):
    repo: str
    file: str
    depth_limit: int = 0

@app.post("/api/yang/tree")
def api_yang_tree(req: YangTreeReq):
    """Parse a module in a repo and return its node tree."""
    try:
        path = str(yang_store.module_path(req.repo, req.file))
        search = [str(yang_store.repo_dir(req.repo))]
        ctx, module, errors = yang_parser.parse_module(path, search_dirs=search)
        tree = yang_parser.build_tree(module, depth_limit=req.depth_limit)
        return {"ok": True, "tree": tree, "warnings": errors}
    except yang_parser.YangParseError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=200)
    except Exception as e:
        log.exception("yang tree failed")
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


class YangGenReq(BaseModel):
    node: dict

@app.post("/api/yang/generate")
def api_yang_generate(req: YangGenReq):
    """Generate RESTCONF path + XPath for a selected node dict."""
    try:
        return {"ok": True, "generated": yang_generate.generate(req.node)}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


# ------------------------------------------------------------------ #
# v1.32.0: YANG Explorer — add modules to repository from             #
# NETCONF (<get-schema>), SCP/SFTP directory, or Git sparse clone.    #
# ------------------------------------------------------------------ #
from tools import yang_device as _yang_device


def _yang_resolve_device(device_name: str):
    d = _inventory.get_device(device_name)
    if not d:
        raise HTTPException(400, f"unknown device {device_name!r}")
    if _inventory.wrong_kind(d):
        raise HTTPException(400, _inventory.wrong_kind(d))
    from tools import netconf_tools as _nctools
    return d, _nctools._ncclient_device_name(d.device_type)


class YangDevReq(BaseModel):
    device_name: str


@app.post("/api/yang/device/check")
def api_yang_device_check(req: YangDevReq):
    """NETCONF hello against an inventory device (connectivity + monitoring cap)."""
    try:
        d, ncname = _yang_resolve_device(req.device_name)
        info = _yang_device.netconf_check(d.host, d.port_netconf, d.username,
                                          d.password, ncname)
        _audit.log_event("yang_device_check", device=req.device_name)
        return {"ok": True, **info}
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


@app.post("/api/yang/device/schemas")
def api_yang_device_schemas(req: YangDevReq):
    """List the device's YANG schemas from ietf-netconf-monitoring."""
    try:
        d, ncname = _yang_resolve_device(req.device_name)
        schemas = _yang_device.netconf_schema_list(d.host, d.port_netconf,
                                                   d.username, d.password, ncname)
        _audit.log_event("yang_device_schemas", device=req.device_name, count=len(schemas))
        return {"ok": True, "schemas": schemas}
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


class YangDownloadReq(BaseModel):
    repo: str
    device_name: str
    identifiers: list[dict]   # [{identifier, version}] — client batches (~10/call)


@app.post("/api/yang/device/download")
def api_yang_device_download(req: YangDownloadReq):
    """<get-schema> a batch of identifiers into the repo."""
    try:
        d, ncname = _yang_resolve_device(req.device_name)
        yang_store.create_repo(req.repo)
        res = _yang_device.netconf_download(req.repo, d.host, d.port_netconf,
                                            d.username, d.password,
                                            req.identifiers, ncname)
        _audit.log_event("yang_device_download", device=req.device_name,
                         repo=req.repo, saved=len(res["saved"]),
                         failed=len(res["failed"]))
        return {"ok": True, **res}
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


class YangScpReq(BaseModel):
    repo: str
    host: str
    username: str
    password: str
    remote_dir: str
    recursive: bool = True
    port: int = 22


@app.post("/api/yang/scp/copy")
def api_yang_scp_copy(req: YangScpReq):
    """Copy *.yang files from a remote directory over SFTP into the repo."""
    try:
        yang_store.create_repo(req.repo)
        res = _yang_device.scp_copy(req.repo, req.host, req.username, req.password,
                                    req.remote_dir, req.recursive, req.port)
        _audit.log_event("yang_scp_copy", host=req.host, repo=req.repo,
                         saved=len(res["saved"]), failed=len(res["failed"]))
        return {"ok": True, **res}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


class YangGitReq(BaseModel):
    repo: str
    url: str
    branch: str = ""
    subdir: str = ""
    recursive: bool = True


@app.get("/api/yang/git/progress")
def api_yang_git_progress(repo: str):
    """1.80.1: how far a Git import into <repo> is (None when none is running)."""
    return {"ok": True, "job": yang_store.job_status(repo)}


@app.post("/api/yang/git/import")
def api_yang_git_import(req: YangGitReq):
    """Sparse-clone a git repo subdirectory and import its *.yang files."""
    try:
        if _pg.PUBLIC_MODE:
            _pg.check_url(req.url.strip(), schemes=("https",))
            for v in (req.branch or "", req.subdir or ""):
                if v.startswith("-") or ".." in v.split("/"):
                    raise ValueError("branch/subdir may not start with '-' or contain '..'")
        yang_store.create_repo(req.repo)
        res = _yang_device.git_import(req.repo, req.url, req.branch,
                                      req.subdir, req.recursive)
        _audit.log_event("yang_git_import", url=req.url, repo=req.repo,
                         saved=len(res["saved"]), failed=len(res["failed"]))
        return {"ok": True, **res}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


# ------------------------------------------------------------------ #
# v1.33.0: module sets + repository status + set-based resolved tree  #
# ------------------------------------------------------------------ #

@app.get("/api/yang/sets")
def api_yang_sets():
    return {"ok": True, "sets": yang_store.list_sets()}


class YangSetSaveReq(BaseModel):
    name: str
    repo: str
    modules: list[str]


@app.post("/api/yang/sets/save")
def api_yang_sets_save(req: YangSetSaveReq):
    try:
        s = yang_store.save_set(req.name, req.repo, req.modules)
        _audit.log_event("yang_set_save", name=req.name, count=len(req.modules))
        return {"ok": True, "set": s}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


class YangSetNameReq(BaseModel):
    name: str


@app.post("/api/yang/sets/delete")
def api_yang_sets_delete(req: YangSetNameReq):
    return {"ok": True, "deleted": yang_store.delete_set(req.name)}


@app.get("/api/yang/parse-progress")
def api_yang_parse_progress(set: str):
    """1.81.0: how far parsing a set is (None when it is not being parsed)."""
    return {"ok": True, "job": yang_parser.parse_status(set)}


@app.post("/api/yang/sets/validate")
def api_yang_sets_validate(req: YangSetNameReq):
    """Parse the whole set in one pyang context; return errors/warnings."""
    try:
        s = yang_store.get_set(req.name)
        if not s:
            return JSONResponse({"ok": False, "error": "unknown set"}, status_code=200)
        import time as _t
        t0 = _t.time()
        mods, errors = yang_parser.parse_set(
            yang_store._repo_path(s["repo"]), s["modules"], s["name"])
        triage = yang_parser.triage_findings(errors)   # v1.34.2
        return {"ok": True, "parsed": len(mods), "requested": len(s["modules"]),
                "triage": triage, "errors": errors[:400],
                "elapsed_s": round(_t.time() - t0, 1)}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


class YangRepoStatusReq(BaseModel):
    repo: str


@app.post("/api/yang/repo/status")
def api_yang_repo_status(req: YangRepoStatusReq):
    """Missing-dependency report for a repository (import/include scan)."""
    try:
        try:                                     # v1.36.0: YANG Suite quickparser
            from tools import yang_engine
            missing = yang_engine.repo_missing_dependencies_ys(
                yang_store._repo_path(req.repo))
            engine = "yangsuite-quickparser"
        except Exception:
            missing = yang_parser.repo_missing_dependencies(
                yang_store._repo_path(req.repo))
            engine = "regex-fallback"
        return {"ok": True, "missing": missing, "engine": engine}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


class YangSetTreeReq(BaseModel):
    set: str
    file: str
    depth: int = 0


@app.post("/api/yang/set-tree")
def api_yang_set_tree(req: YangSetTreeReq, request: Request):
    """Resolved tree of one module parsed in its SET context: groupings
    expanded and augments from other set modules merged in."""
    try:
        s = yang_store.get_set(req.set)
        if not s:
            return JSONResponse({"ok": False, "error": "unknown set"}, status_code=200)
        import time as _t
        t0 = _t.time()
        from tools import yang_cache               # 1.91.4: parsed before, also before a restart of the app
        saved = yang_cache.path_for(yang_store._repo_path(s["repo"]), s["modules"], req.file, req.depth)
        data = yang_cache.load(saved)
        if data:
            from fastapi import Response
            if "gzip" in request.headers.get("accept-encoding", ""):
                return Response(data, media_type="application/json", headers={"Content-Encoding": "gzip"})
            import gzip as _gz
            return Response(_gz.decompress(data), media_type="application/json")
        mods, errors = yang_parser.parse_set(
            yang_store._repo_path(s["repo"]), s["modules"], s["name"])
        if req.file not in mods:
            return JSONResponse({"ok": False,
                                 "error": f"{req.file} not parsed in set (see validate)"},
                                status_code=200)
        sel = mods[req.file]
        note = ""
        # v1.42.0: an augment-only module (e.g. openconfig-if-ethernet) has no
        # top-level nodes of its own — its content lives under the module(s) it
        # augments. Show the TARGET's tree instead (this is what YANG Suite does).
        if not yang_parser.has_data_nodes(sel):
            targets = yang_parser.augment_targets(sel)
            tfile = None
            for t in targets:
                for f, mod in mods.items():
                    if mod.arg == t:
                        tfile = f
                        break
                if tfile:
                    break
            if tfile:
                note = (f"{sel.arg} only augments other modules — showing the tree of "
                        f"{mods[tfile].arg} with {sel.arg}'s nodes merged in.")
                sel = mods[tfile]
            else:
                note = (f"{sel.arg} has no data nodes of its own (it augments "
                        f"{', '.join(targets) or 'other modules'}), and the target "
                        f"module is not in this set — add it to the set to see the tree.")
        tree = yang_parser.build_tree_resolved(sel, req.depth)
        errs = [e for e in errors if e["kind"] == "error"]
        # v1.42.0: surface the actual BLOCKING findings (not a generic guess)
        triage = yang_parser.triage_findings(errors)
        blocking = [g for g in triage["groups"] if not g["benign"]][:6]
        answer = {"ok": True, "tree": tree, "warnings": len(errors) - len(errs),
                  "errors": len(errs), "note": note, "blocking": blocking,
                  "elapsed_s": round(_t.time() - t0, 1)}
        yang_cache.save(saved, {**answer, "elapsed_s": 0, "saved": True})
        return answer
    except Exception as e:
        log.exception("yang set-tree failed")
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


# v1.34.0: saved API operations (RESTCONF-YANG / NETCONF-YANG tabs)
@app.get("/api/yang/apis")
def api_yang_apis():
    # v1.44.1: repair legacy records whose note was built before the module name
    # was available ("undefined:bgp — …").
    apis = yang_store.list_apis()
    for a in apis:
        note = a.get("note") or ""
        if note.startswith("undefined:"):
            a["note"] = note.replace("undefined:", "", 1)
    return {"ok": True, "apis": apis}


class YangApisAddReq(BaseModel):
    items: list[dict]


@app.post("/api/yang/apis/add")
def api_yang_apis_add(req: YangApisAddReq):
    try:
        stored = yang_store.add_apis(req.items)
        _audit.log_event("yang_apis_add", count=len(stored))
        return {"ok": True, "added": stored}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


class YangApisUpdateReq(BaseModel):
    id: int
    fields: dict


# 1.74.0: YANG › RESTCONF-YANG — export the CHECKED endpoints as one curl script or one Python script.
# Like RESTCONF-HTTPS's export: the device address and its login come from the inventory and are written in.
class RcExportItem(BaseModel):
    method: str = Field(default="GET", pattern="^(GET|POST|PUT|PATCH|DELETE)$")
    uri: str
    payload: Optional[str] = None


class RcExportReq(BaseModel):
    device_name: str
    fmt: str = Field(default="python", pattern="^(curl|python)$")
    media: str = "application/yang-data+json"
    items: list[RcExportItem] = Field(min_length=1, max_length=100)


@app.post("/api/yang/rc-export")
def api_yang_rc_export(req: RcExportReq):
    import json as _json
    d = next((x for x in _inventory.load_devices() if x.name == req.device_name), None)
    if not d:
        raise HTTPException(400, f"unknown device {req.device_name!r}")
    if _inventory.wrong_kind(d):
        raise HTTPException(400, _inventory.wrong_kind(d))
    port = int(d.port_restconf or 443)
    base = f"https://{d.host}" + ("" if port == 443 else f":{port}")
    media = (req.media or "application/yang-data+json").strip()
    items = []
    for it in req.items:
        uri = it.uri.strip()
        if "{" in uri:
            raise HTTPException(400, f"replace the {{key}} placeholders first: {uri}")
        if uri.startswith("http"):
            from urllib.parse import urlsplit
            u = urlsplit(uri); uri = u.path + (("?" + u.query) if u.query else "")
        if not uri.startswith("/"):
            uri = "/" + uri
        body = (it.payload or "").strip() or None
        if it.method == "GET":
            body = None                                   # a GET never sends a body
        items.append((it.method, uri, body))

    if req.fmt == "curl":
        out = [f"# {len(items)} RESTCONF request(s) to {req.device_name} ({base})",
               "# First, in this terminal:  export DEVICE_USERNAME=...   and   read -rsp 'Password: ' DEVICE_PASSWORD; export DEVICE_PASSWORD", ""]
        for n, (m, uri, body) in enumerate(items, 1):
            q = lambda t: "'" + str(t).replace("'", "'\\''") + "'"     # shell single quotes
            out.append(f"# {n}. {m} {uri}")
            lines = [f"curl -sk -i -X {m} {q(base + uri)}",
                     "  -u \"$DEVICE_USERNAME:$DEVICE_PASSWORD\"",
                     f"  -H 'Accept: {media}'"]
            if body:
                lines.append(f"  -H 'Content-Type: {media}'")
                lines.append("  -d " + q(body))
            out.append(" \\\n".join(lines))
            out.append("")
        code, fn = "\n".join(out), f"{req.device_name}_restconf.sh"
    else:
        py = ['"""RESTCONF requests to ' + req.device_name + ' (exported from Software-AI, YANG > RESTCONF-YANG)."""',
              "import os",
              "",
              "import requests",
              "import urllib3",
              "",
              "urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)   # lab device: self-signed certificate",
              "",
              f"BASE = {_json.dumps(base)}",
              "AUTH = (os.environ[\"DEVICE_USERNAME\"], os.environ[\"DEVICE_PASSWORD\"])   # set them in the terminal first",
              "HEADERS = {",
              f"    \"Accept\": {_json.dumps(media)},",
              f"    \"Content-Type\": {_json.dumps(media)},",
              "}",
              "",
              "",
              "def send(method, path, payload=None):",
              "    \"\"\"Send one request and print the status and the answer.\"\"\"",
              "    url = BASE + path",
              "    if isinstance(payload, (dict, list)):",
              "        resp = requests.request(method, url, auth=AUTH, headers=HEADERS, json=payload, verify=False)",
              "    else:",
              "        resp = requests.request(method, url, auth=AUTH, headers=HEADERS, data=payload, verify=False)",
              "    print(method, path, \"->\", resp.status_code, resp.reason)",
              "    if resp.text:",
              "        print(resp.text)",
              "    print()",
              "    return resp",
              ""]
        for n, (m, uri, body) in enumerate(items, 1):
            py.append("")
            py.append(f"# {n}. {m} {uri}")
            if body:
                try:
                    parsed = _json.loads(body)
                except Exception:
                    parsed = None
                if isinstance(parsed, (dict, list)):
                    py.append(f"payload_{n} = {_py_literal(parsed)}")
                else:
                    py.append(f"payload_{n} = {_json.dumps(body)}")
                py.append(f"send({_json.dumps(m)}, {_json.dumps(uri)}, payload_{n})")
            else:
                py.append(f"send({_json.dumps(m)}, {_json.dumps(uri)})")
        code, fn = "\n".join(py) + "\n", f"{req.device_name}_restconf.py"
    try:
        _audit.log_event("export_restconf_yang", device=req.device_name, fmt=req.fmt, count=len(items))
    except Exception:
        pass
    return {"ok": True, "code": code, "filename": fn}


@app.post("/api/yang/apis/update")
def api_yang_apis_update(req: YangApisUpdateReq):
    return {"ok": True, "updated": yang_store.update_api(req.id, req.fields)}


class YangApisDelReq(BaseModel):
    ids: list[int]


@app.post("/api/yang/apis/delete")
def api_yang_apis_delete(req: YangApisDelReq):
    return {"ok": True, "removed": yang_store.delete_apis(req.ids)}


# ------------------------------------------------------------------ #
# v1.36.0: embedded YANG Suite engine — RPC builder from tree values   #
# ------------------------------------------------------------------ #
class YangBuildRpcReq(BaseModel):
    namespace: str
    prefix: str
    mode: str = "edit-config"       # edit-config | get
    cfgs: list[dict]                # [{xpath, value}]


@app.post("/api/yang/build-rpc")
def api_yang_build_rpc(req: YangBuildRpcReq):
    """Build NETCONF <config>/<filter> XML from (xpath, value) pairs using
    YANG Suite's own YSNetconfRPCBuilder (embedded, headless)."""
    try:
        from tools import yang_engine
        xml = yang_engine.build_rpc(req.namespace, req.prefix, req.cfgs, req.mode)
        _audit.log_event("yang_build_rpc", mode=req.mode, cfgs=len(req.cfgs))
        return {"ok": True, "xml": xml}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


# v1.38.0: OpenAPI 3.0.3 generation from a YANG node (YANG Suite "Generate API(s)")
# v1.39.0: view raw module text + RFC reference (YANG Suite parity)
class YangModuleTextReq(BaseModel):
    repo: str
    file: str


@app.post("/api/yang/module-text")
def api_yang_module_text(req: YangModuleTextReq):
    """Return the raw .yang source of a repository module."""
    try:
        p = yang_store.module_path(req.repo, req.file)
        if not p.exists() or p.suffix != ".yang":
            return JSONResponse({"ok": False, "error": "module not found"}, status_code=200)
        text = p.read_text(encoding="utf-8", errors="replace")
        return {"ok": True, "file": req.file, "text": text,
                "lines": text.count("\n") + 1}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


@app.get("/api/yang/rfc/{keyword}")
def api_yang_rfc(keyword: str):
    """RFC 7950 reference excerpt for a YANG statement keyword."""
    from tools import yang_rfc
    ref = yang_rfc.rfc_for(keyword)
    return {"ok": True, "ref": ref}


class RestconfProxyReq(BaseModel):
    device_name: str
    method: str = "GET"
    url: str                       # the URL Swagger-UI built; only its path + query are used
    headers: dict = Field(default_factory=dict)
    body: str | None = None


@app.post("/api/restconf-proxy")
async def api_restconf_proxy(req: RestconfProxyReq):
    """1.73.0: "Try it out" of the YANG-generated RESTCONF API, sent to the device from the inventory (its real
    address and port, e.g. a lab device at the CML's forwarded port) with the inventory login. Returns the
    device's own answer, so Swagger-UI shows it as is. A read-only device takes GET only."""
    from urllib.parse import urlsplit
    from fastapi.responses import Response as _Resp
    d = next((x for x in _inventory.load_devices() if x.name == req.device_name), None)
    if not d:
        return JSONResponse({"ok": False, "error": f"unknown device {req.device_name!r} (refresh the device list)"}, status_code=404)
    if _inventory.wrong_kind(d):
        return JSONResponse({"ok": False, "error": _inventory.wrong_kind(d)}, status_code=400)
    m = req.method.upper()
    if m not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
        return JSONResponse({"ok": False, "error": "method not allowed"}, status_code=400)
    if d.read_only and m not in ("GET", "HEAD", "OPTIONS"):
        return JSONResponse({"ok": False, "error": f"{d.name} is read-only here"}, status_code=403)
    u = urlsplit(req.url)
    path = (u.path or "/") + (("?" + u.query) if u.query else "")
    if not path.startswith("/restconf"):
        return JSONResponse({"ok": False, "error": "only /restconf/... paths"}, status_code=400)
    url = f"https://{d.host}:{d.port_restconf}{path}"
    try:
        if _pg.PUBLIC_MODE and not _vpn.proxy_for_url(url):   # 1.78.0: a VPN address is in the sandbox
            _pg.check_url(url)
    except _pg.BlockedAddress as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=403)
    h = {k: v for k, v in (req.headers or {}).items() if k.lower() in ("accept", "content-type")}
    h.setdefault("Accept", "application/yang-data+json")
    if req.body is not None:
        h.setdefault("Content-Type", "application/yang-data+json")
    _audit.log_event("restconf_proxy", device=d.name, method=m, path=path[:200])
    try:
        async with httpx.AsyncClient(verify=bool(d.restconf_verify_tls), timeout=60.0,
                                     **_vpn.httpx_kwargs(url)) as c:
            r = await c.request(m, url, headers=h, auth=(d.username, d.password),
                                content=req.body.encode() if req.body is not None else None)
    except httpx.RequestError as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__} to {d.name} ({d.host}:{d.port_restconf}) — "
                                                   "is the device / lab running?"}, status_code=502)
    return _Resp(content=r.content, status_code=r.status_code,
                 media_type=r.headers.get("content-type", "application/octet-stream"))


class YangOpenApiReq(BaseModel):
    node: dict
    chain: list[dict]           # root→node ancestry (data nodes)
    meta: dict                  # {module, prefix, namespace}
    host: str = ""


@app.post("/api/yang/openapi")
def api_yang_openapi(req: YangOpenApiReq):
    try:
        from tools import yang_openapi
        spec = yang_openapi.generate_openapi(req.node, req.chain, req.meta, req.host)
        return {"ok": True, "spec": spec}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


# v1.40.0: full <rpc> envelope for the NETCONF-YANG RPC builder
class YangRpcEnvelopeReq(BaseModel):
    namespace: str
    prefix: str
    cfgs: list[dict]
    operation: str = "get"          # get | get-config | edit-config
    target: str = "running"
    filter_type: str = "subtree"    # v1.41.0: subtree | xpath


@app.post("/api/yang/build-rpc-envelope")
def api_yang_build_rpc_envelope(req: YangRpcEnvelopeReq):
    try:
        from tools import yang_engine
        xml = yang_engine.build_rpc_envelope(req.namespace, req.prefix, req.cfgs,
                                             req.operation, req.target,
                                             filter_type=req.filter_type)
        _audit.log_event("yang_build_rpc_envelope", operation=req.operation,
                         cfgs=len(req.cfgs))
        return {"ok": True, "xml": xml}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


class YangRunRpcReq(BaseModel):
    device_name: str
    rpc: str                        # full <rpc> document (may be user-edited)


@app.post("/api/yang/run-rpc")
def api_yang_run_rpc(req: YangRunRpcReq):
    """Send a raw <rpc> to the device over NETCONF and return the reply."""
    try:
        d = _inventory.get_device(req.device_name)
        if not d:
            raise HTTPException(400, f"unknown device {req.device_name!r}")
        if _inventory.wrong_kind(d):
            raise HTTPException(400, _inventory.wrong_kind(d))
        from tools import netconf_tools as _nct
        from ncclient import manager
        from lxml import etree
        import time as _t
        # strip the outer <rpc> wrapper: ncclient adds its own envelope
        root = etree.fromstring(req.rpc.encode())
        tag = etree.QName(root).localname
        inner = root if tag != "rpc" else (list(root)[0] if len(root) else root)
        wants_xpath = b'type="xpath"' in req.rpc.encode()
        t0 = _t.time()
        with manager.connect(
                host=d.host, port=d.port_netconf, username=d.username,
                password=d.password, hostkey_verify=False, allow_agent=False,
                look_for_keys=False, timeout=60,
                device_params={"name": _nct._ncclient_device_name(d.device_type)}) as mgr:
            # v1.41.0: xpath filters need the :xpath capability — say so up front
            if wants_xpath and not any(":xpath" in c for c in mgr.server_capabilities):
                return {"ok": False,
                        "error": "This device does not advertise the NETCONF "
                                 ":xpath capability, so an xpath filter will be "
                                 "rejected. Switch Filter type to 'subtree'."}
            reply = mgr.dispatch(inner)
            xml = reply.xml if hasattr(reply, "xml") else str(reply)
        _audit.log_event("yang_run_rpc", device=req.device_name)
        return {"ok": True, "reply": xml, "elapsed_s": round(_t.time() - t0, 1)}
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


# v1.48.0: export the on-screen query as a runnable ncclient script
class PyExportReq(BaseModel):
    device_name: str
    source: str = "get"              # get | get-config
    filter_type: str = "xpath"       # xpath | subtree | edit-config
    xpath: str = ""
    subtree_xml: str = ""
    config_xml: str = ""
    namespace: str = ""
    module: str = ""
    row_element: str = ""
    columns: list[dict] = []


@app.post("/api/export/python")
def api_export_python(req: PyExportReq):
    try:
        from tools import py_export
        d = _inventory.get_device(req.device_name)
        host = d.host if d else req.device_name
        port = getattr(d, "port_netconf", 830) if d else 830
        # v1.61.0: a prefixed XPath needs its namespaces in the script too
        xpath_ns = {}
        if d and req.filter_type == "xpath":
            from tools import netconf_tools as _nct
            if _nct.xpath_prefixes(py_export.normalize_xpath(req.xpath)):
                xpath_ns = _nct.xpath_ns_for_device(d, py_export.normalize_xpath(req.xpath))
        code = py_export.generate(xpath_ns=xpath_ns,
            device_name=req.device_name, host=host, port=port,
            source=req.source, filter_type=req.filter_type,
            xpath=req.xpath, subtree_xml=req.subtree_xml, config_xml=req.config_xml,
            namespace=req.namespace, module=req.module,
            row_element=req.row_element, columns=req.columns,
        )
        _audit.log_event("export_python", device=req.device_name,
                         filter_type=req.filter_type)
        return {"ok": True, "code": code,
                "filename": f"{req.device_name}_{req.filter_type}_query.py"}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


class AnsibleExportReq(BaseModel):
    device_name: str
    kind: str                        # netconf | xpath | cli
    steps: list[dict]


@app.post("/api/export/ansible")
def api_export_ansible(req: AnsibleExportReq):
    """1.87.0: the same export as an Ansible playbook."""
    try:
        from tools import ansible_export, py_export
        d = _inventory.get_device(req.device_name)
        host = d.host if d else req.device_name
        kind = d.device_type if d else "cisco-iosxe"
        if not req.steps:
            raise ValueError("nothing to export yet")
        if req.kind == "cli":
            code, name = ansible_export.cli(req.device_name, host, getattr(d, "port_ssh", 22), kind, req.steps)
        else:
            ns = {}
            for st in req.steps:
                if st.get("payload"):                    # a whole <rpc>: Ansible adds that itself (1.91.3)
                    op = {"state": "get", "config": "get-config"}.get(st.get("op"), st.get("op") or "get")
                    st["payload"], more = _open_rpc(st["payload"], op)
                    for k, v in more.items():
                        st.setdefault(k, v)
                if st.get("xpath"):
                    st["xpath"] = py_export.normalize_xpath(st["xpath"])
                    if d:
                        from tools import netconf_tools as _nct
                        if _nct.xpath_prefixes(st["xpath"]):
                            ns.update(_nct.xpath_ns_for_device(d, st["xpath"]) or {})
            code, name = ansible_export.netconf(req.device_name, host, getattr(d, "port_netconf", 830), kind, req.steps,
                                                xpath_ns=ns, suffix="xpath" if req.kind == "xpath" else "netconf")
        _audit.log_event("export_ansible", device=req.device_name, filter_type=req.kind)
        return {"ok": True, "code": code, "filename": name}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


class YangModDelReq(BaseModel):
    repo: str
    files: list[str]


@app.post("/api/yang/module/delete")
def api_yang_module_delete(req: YangModDelReq):
    """Delete selected .yang files from a repository."""
    try:
        removed = [f for f in req.files if yang_store.delete_module(req.repo, f)]
        _audit.log_event("yang_module_delete", repo=req.repo, count=len(removed))
        return {"ok": True, "removed": removed}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


# =====================================================================
# v1.49.0: Certificates (private PKI) — tools/pki.py does the work.
# Sync defs: openssl runs in FastAPI's threadpool, never blocking the loop.
# Errors follow the app convention: HTTP 200 + {"ok": false, "error": ...}.
# =====================================================================
from tools import pki as _pki
from fastapi.responses import FileResponse as _PkiFileResponse


class PkiCaReq(BaseModel):
    ca: dict
    overwrite: bool = False


class PkiLeafReq(BaseModel):
    leaf: dict
    overwrite: bool = False


class PkiBundleReq(BaseModel):
    leaf: dict
    password: str = ""


class PkiExportReq(BaseModel):
    ca: dict = Field(default_factory=dict)
    leaf: dict = Field(default_factory=dict)
    ca_mode: str = "new"          # new | existing


def _pki_call(fn, event: str, **audit):
    try:
        out = fn()
        _audit.log_event(event, **audit)
        return out
    except _pki.PkiError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        log.exception("pki %s failed", event)
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


@app.get("/api/pki/state")
def api_pki_state():
    """Files in the PKI folder, known CAs, and the per-key-type hints."""
    try:
        return {"ok": True, "dir": str(_pki.PKI_DIR), "files": _pki.list_files(),
                "cas": _pki.list_cas(), "algs": list(_pki.ALGS), "hints": _pki.ALG_HINT}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


@app.post("/api/pki/ca/generate")
def api_pki_ca_generate(req: PkiCaReq):
    return _pki_call(lambda: _pki.generate_ca(req.ca, req.overwrite), "pki_ca_generate",
                     cn=req.ca.get("cn"), alg=req.ca.get("alg"))


@app.post("/api/pki/ca/import")
async def api_pki_ca_import(crt: UploadFile = File(...), key: UploadFile = File(...),
                            crt_name: str = Form("CA.crt"), key_name: str = Form("CA.key"),
                            overwrite: bool = Form(False)):
    crt_b, key_b = await crt.read(), await key.read()
    return _pki_call(lambda: _pki.import_ca(crt_b, key_b, crt_name, key_name, overwrite),
                     "pki_ca_import", crt=crt_name)


@app.post("/api/pki/csr")
def api_pki_csr(req: PkiLeafReq):
    return _pki_call(lambda: _pki.create_csr(req.leaf, req.overwrite), "pki_csr",
                     cn=req.leaf.get("cn"), alg=req.leaf.get("alg"))


@app.post("/api/pki/sign")
def api_pki_sign(req: PkiLeafReq):
    return _pki_call(lambda: _pki.sign_csr(req.leaf, req.overwrite), "pki_sign",
                     cn=req.leaf.get("cn"), ca=req.leaf.get("ca_crt"))


@app.post("/api/pki/verify")
def api_pki_verify(req: PkiLeafReq):
    return _pki_call(lambda: _pki.verify(req.leaf), "pki_verify", crt=req.leaf.get("crt_name"))


@app.post("/api/pki/bundle")
def api_pki_bundle(req: PkiBundleReq):
    return _pki_call(lambda: _pki.bundle(req.leaf, req.password), "pki_bundle",
                     crt=req.leaf.get("crt_name"), p12=bool(req.password))


@app.post("/api/pki/export")
def api_pki_export(req: PkiExportReq):
    """CA.conf / leaf conf / .sh / .py for the code panel — built by the same
    functions that run the real openssl commands."""
    try:
        return _pki.export_all(req.ca, req.leaf, req.ca_mode)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


@app.get("/api/pki/inspect/{name}")
def api_pki_inspect(name: str):
    try:
        return {"ok": True, "name": name, "text": _pki.inspect(name)}
    except _pki.PkiError as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/pki/download/{name}")
def api_pki_download(name: str):
    try:
        if _pki.is_protected(name):
            return JSONResponse({"ok": False, "error": f"{name} is a CA private key — it never leaves the server"},
                                status_code=403)
        f = _pki.file_path(name)
        _audit.log_event("pki_download", file=name)
        return _PkiFileResponse(str(f), filename=name, media_type="application/octet-stream")
    except _pki.PkiError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=404)


@app.delete("/api/pki/file/{name}")
def api_pki_delete(name: str):
    return _pki_call(lambda: (_pki.delete(name), {"ok": True})[1], "pki_delete", file=name)


# =====================================================================
# v1.50.0: Ansible — tools/ansible_mgr.py does the work. Ansible runs from
# its OWN venv (<software_ai>/.vansible), never the app venv. Long jobs are
# background threads; the UI polls /api/ansible/job/{id}.
# Errors follow the app convention: HTTP 200 + {"ok": false, "error": ...}.
# =====================================================================
from tools import ansible_mgr as _ans
from shlex import quote as shlex_quote


class AnsProjReq(BaseModel):
    project: str


class AnsFileReq(BaseModel):
    project: str
    path: str
    content: str = ""
    template: str = ""          # create: playbook | inventory-yaml | inventory-ini | vars | jinja2 | empty


class AnsPathReq(BaseModel):
    project: str
    path: str


class AnsRoleReq(BaseModel):
    project: str
    name: str
    parent: str = ""            # "" = project root, or "roles"


class AnsRunReq(BaseModel):
    project: str
    playbook: str
    inventory: str = ""         # file in project, or "__hitech__" = generated from devices.yaml
    tags: list[str] = Field(default_factory=list)
    skip_tags: list[str] = Field(default_factory=list)
    limit: str = ""
    check: bool = False
    diff: bool = False
    verbosity: str = ""
    extra_vars: str = ""
    env: dict = Field(default_factory=dict)
    mode: str = "run"           # run | syntax | tasks | hosts


class AnsCliReq(BaseModel):
    project: str
    command: str
    env: dict = Field(default_factory=dict)


class AnsTagsReq(BaseModel):
    project: str
    playbook: str
    inventory: str = ""


def _ans_err(e: Exception):
    if isinstance(e, _ans.AnsError):
        return {"ok": False, "error": str(e)}
    log.exception("ansible endpoint failed")
    return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


def _ans_devices():
    try:
        return _inventory.load_devices()
    except Exception:
        return []


@app.get("/api/ansible/status")
def api_ans_status():
    try:
        return _ans.status()
    except Exception as e:
        return _ans_err(e)


@app.post("/api/ansible/setup")
def api_ans_setup():
    """Install / repair .vansible: venv + ansible-core + collections (background job)."""
    try:
        _ans._ensure()
        job = _ans.start_job("setup", "install / repair", _ans.setup_steps(), _ans.ANS_DIR, _ans.run_env())
        _audit.log_event("ansible_setup")
        return {"ok": True, "job": job.id}
    except Exception as e:
        return _ans_err(e)


@app.get("/api/ansible/projects")
def api_ans_projects():
    try:
        return {"ok": True, "projects": _ans.list_projects()}
    except Exception as e:
        return _ans_err(e)


@app.post("/api/ansible/project/create")
def api_ans_project_create(req: AnsProjReq):
    try:
        _ans.create_project(req.project)
        _audit.log_event("ansible_project_create", project=req.project)
        return {"ok": True}
    except Exception as e:
        return _ans_err(e)


@app.post("/api/ansible/project/delete")
def api_ans_project_delete(req: AnsProjReq):
    try:
        _ans.delete_project(req.project)
        _repo.forget("ansible", req.project)
        _audit.log_event("ansible_project_delete", project=req.project)
        return {"ok": True}
    except Exception as e:
        return _ans_err(e)


@app.get("/api/ansible/tree/{project}")
def api_ans_tree(project: str):
    try:
        return _ans.tree(project)
    except Exception as e:
        return _ans_err(e)


@app.get("/api/ansible/file")
def api_ans_file_get(project: str, path: str):
    try:
        return _ans.read_file(project, path)
    except Exception as e:
        return _ans_err(e)


@app.post("/api/ansible/file/save")
def api_ans_file_save(req: AnsFileReq):
    try:
        _ans.write_file(req.project, req.path, req.content)
        return {"ok": True}
    except Exception as e:
        return _ans_err(e)


@app.post("/api/ansible/file/create")
def api_ans_file_create(req: AnsFileReq):
    try:
        body = _ans.FILE_TEMPLATES.get(req.template, "") if req.template else req.content
        _ans.write_file(req.project, req.path, body, create_only=True)
        _audit.log_event("ansible_file_create", project=req.project, path=req.path)
        return {"ok": True}
    except Exception as e:
        return _ans_err(e)


@app.post("/api/ansible/file/upload")
async def api_ans_file_upload(project: str = Form(...), folder: str = Form(""),
                              files: list[UploadFile] = File(...)):
    try:
        saved = []
        for f in files:
            rel = (folder.strip("/") + "/" if folder.strip("/") else "") + os.path.basename(f.filename or "")
            _ans.write_bytes(project, rel, await f.read())
            saved.append(rel)
        _audit.log_event("ansible_upload", project=project, count=len(saved))
        return {"ok": True, "saved": saved}
    except Exception as e:
        return _ans_err(e)


from fastapi.responses import Response as _ZipResponse


def _zip_download(data: bytes, project: str):
    return _ZipResponse(data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{project}.zip"',
                             "Cache-Control": "no-store"})


@app.get("/api/ansible/project/export")
def api_ans_project_export(project: str):
    """v1.56.2: the whole project as <project>.zip (dot-files and *.retry left out)."""
    try:
        data = _ans.export_project(project)
        _audit.log_event("ansible_project_export", project=project, bytes=len(data))
        return _zip_download(data, project)
    except Exception as e:
        return _ans_err(e)


@app.post("/api/ansible/project/import")
async def api_ans_project_import(project: str = Form(...), overwrite: bool = Form(False),
                                 file: UploadFile = File(...)):
    """v1.56.2: unpack a .zip into a project (new or existing). Without overwrite, existing
    files are reported back as conflicts and nothing is written."""
    try:
        out = _ans.import_project(project, await file.read(), overwrite)
        if out["saved"]:
            _audit.log_event("ansible_project_import", project=project, count=len(out["saved"]),
                             overwrite=overwrite)
        return out
    except Exception as e:
        return _ans_err(e)


@app.post("/api/ansible/folder/create")
def api_ans_folder_create(req: AnsPathReq):
    try:
        _ans.make_dir(req.project, req.path)
        return {"ok": True}
    except Exception as e:
        return _ans_err(e)


@app.post("/api/ansible/path/delete")
def api_ans_path_delete(req: AnsPathReq):
    try:
        _ans.delete_path(req.project, req.path)
        _audit.log_event("ansible_delete", project=req.project, path=req.path)
        return {"ok": True}
    except Exception as e:
        return _ans_err(e)


@app.post("/api/ansible/role/init")
def api_ans_role_init(req: AnsRoleReq):
    """GUI '+ Role' — same command as the CLI: ansible-galaxy role init <name>."""
    try:
        base = _ans._existing_project(req.project)
        cwd = base
        if req.parent:
            cwd = _ans.safe_path(req.project, req.parent)
            cwd.mkdir(parents=True, exist_ok=True)
        argv, _ = _ans.parse_cli(req.project, "ansible-galaxy role init " + shlex_quote(req.name))
        cp = _ans.run_capture(argv, cwd, _ans.run_env(project=base), base, 60, return_tree=True)
        if cp.returncode != 0:
            return {"ok": False, "error": (cp.stderr or cp.stdout).strip()[-600:]}
        _audit.log_event("ansible_role_init", project=req.project, role=req.name)
        return {"ok": True, "output": cp.stdout.strip()}
    except Exception as e:
        return _ans_err(e)


@app.post("/api/ansible/tags")
def api_ans_tags(req: AnsTagsReq):
    try:
        return {"ok": True, "tags": _ans.list_tags(req.project, req.playbook, req.inventory, _ans_devices())}
    except Exception as e:
        return _ans_err(e)


@app.post("/api/ansible/run")
def api_ans_run(req: AnsRunReq):
    try:
        argv, cleanup, cwd = _ans.build_playbook_argv(req.project, req.model_dump(), _ans_devices())
        env = _ans.run_env(req.env, project=cwd)
        job = _ans.start_job("run", req.mode, [argv], cwd, env, cleanup)
        if req.mode == "run":
            _audit.log_event("ansible_run", project=req.project, playbook=req.playbook,
                             check=req.check, tags=",".join(req.tags), env_keys=",".join(req.env))
        return {"ok": True, "job": job.id, "argv": argv}
    except Exception as e:
        return _ans_err(e)


@app.post("/api/ansible/cli")
def api_ans_cli(req: AnsCliReq):
    try:
        argv, cwd = _ans.parse_cli(req.project, req.command)
        job = _ans.start_job("cli", req.command[:80], [argv], cwd, _ans.run_env(req.env, project=cwd))
        _audit.log_event("ansible_cli", project=req.project, command=req.command[:300])
        return {"ok": True, "job": job.id}
    except Exception as e:
        return _ans_err(e)


@app.get("/api/ansible/job/{job_id}")
def api_ans_job(job_id: str, since: int = 0):
    try:
        return _ans.job_poll(job_id, since)
    except Exception as e:
        return _ans_err(e)


@app.post("/api/ansible/job/{job_id}/cancel")
def api_ans_job_cancel(job_id: str):
    try:
        _ans.job_cancel(job_id)
        return {"ok": True}
    except Exception as e:
        return _ans_err(e)


# =====================================================================
# v1.53.0: Terraform — tools/terraform_mgr.py does the work. Terraform 1.13.3 and
# the CiscoDevNet/aci 2.17.0 provider (exam versions) from <software_ai>/.vterraform,
# or on the public site from the runner. Jobs share Ansible's job machinery.
# =====================================================================
from tools import terraform_mgr as _tf


class TfProjReq(BaseModel):
    project: str
    starter: bool = True


class TfFileReq(BaseModel):
    project: str
    path: str
    content: str = ""
    template: str = ""


class TfPathReq(BaseModel):
    project: str
    path: str


class TfRunReq(BaseModel):
    project: str
    action: str                  # init | fmt | validate | plan | apply | destroy | output | show | state | providers | version
    targets: list[str] = Field(default_factory=list)
    var_file: str = ""
    recursive: bool = False
    as_json: bool = False
    env: dict = Field(default_factory=dict)


class TfCliReq(BaseModel):
    project: str
    command: str
    env: dict = Field(default_factory=dict)


def _tf_err(e: Exception):
    if isinstance(e, (_tf.TfError, _ans.AnsError)):
        return {"ok": False, "error": str(e)}
    log.exception("terraform endpoint failed")
    return JSONResponse({"ok": False, "error": f"{type(e).__name__}: {e}"}, status_code=200)


def _tf_call(fn, event: str = "", **audit):
    try:
        out = fn()
        if event:
            _audit.log_event(event, **audit)
        return out if isinstance(out, dict) else {"ok": True}
    except Exception as e:
        return _tf_err(e)


@app.get("/api/terraform/status")
def api_tf_status():
    return _tf_call(_tf.status)


@app.post("/api/terraform/setup")
def api_tf_setup():
    """Install / repair .vterraform: Terraform 1.13.3 + aci 2.17.0 mirror (background job)."""
    return _tf_call(lambda: {"ok": True, "job": _tf.run_setup().id}, "terraform_setup")


@app.get("/api/terraform/projects")
def api_tf_projects():
    return _tf_call(lambda: {"ok": True, "projects": _tf.list_projects()})


@app.post("/api/terraform/project/create")
def api_tf_project_create(req: TfProjReq):
    return _tf_call(lambda: _tf.create_project(req.project, req.starter),
                    "terraform_project_create", project=req.project)


@app.post("/api/terraform/project/delete")
def api_tf_project_delete(req: TfProjReq):
    def go():
        _tf.delete_project(req.project)
        _repo.forget("terraform", req.project)
    return _tf_call(go, "terraform_project_delete", project=req.project)


@app.get("/api/terraform/tree/{project}")
def api_tf_tree(project: str):
    return _tf_call(lambda: _tf.tree(project))


@app.get("/api/terraform/file")
def api_tf_file_get(project: str, path: str):
    return _tf_call(lambda: _tf.read_file(project, path))


@app.post("/api/terraform/file/save")
def api_tf_file_save(req: TfFileReq):
    return _tf_call(lambda: _tf.write_file(req.project, req.path, req.content))


@app.post("/api/terraform/file/create")
def api_tf_file_create(req: TfFileReq):
    body = _tf.FILE_TEMPLATES.get(req.template, "") if req.template else req.content
    return _tf_call(lambda: _tf.write_file(req.project, req.path, body, create_only=True),
                    "terraform_file_create", project=req.project, path=req.path)


@app.post("/api/terraform/file/upload")
async def api_tf_file_upload(project: str = Form(...), folder: str = Form(""),
                             files: list[UploadFile] = File(...)):
    try:
        saved = []
        for f in files:
            rel = (folder.strip("/") + "/" if folder.strip("/") else "") + os.path.basename(f.filename or "")
            _tf.write_bytes(project, rel, await f.read())
            saved.append(rel)
        _audit.log_event("terraform_upload", project=project, count=len(saved))
        return {"ok": True, "saved": saved}
    except Exception as e:
        return _tf_err(e)


@app.get("/api/terraform/project/export")
def api_tf_project_export(project: str):
    """v1.56.2: the project as <project>.zip — no state, no .terraform/."""
    try:
        data = _tf.export_project(project)
        _audit.log_event("terraform_project_export", project=project, bytes=len(data))
        return _zip_download(data, project)
    except Exception as e:
        return _tf_err(e)


@app.post("/api/terraform/project/import")
async def api_tf_project_import(project: str = Form(...), overwrite: bool = Form(False),
                                file: UploadFile = File(...)):
    try:
        out = _tf.import_project(project, await file.read(), overwrite)
        if out["saved"]:
            _audit.log_event("terraform_project_import", project=project, count=len(out["saved"]),
                             overwrite=overwrite)
        return out
    except Exception as e:
        return _tf_err(e)


@app.post("/api/terraform/folder/create")
def api_tf_folder_create(req: TfPathReq):
    return _tf_call(lambda: _tf.make_dir(req.project, req.path))


@app.post("/api/terraform/path/delete")
def api_tf_path_delete(req: TfPathReq):
    return _tf_call(lambda: _tf.delete_path(req.project, req.path),
                    "terraform_delete", project=req.project, path=req.path)


@app.post("/api/terraform/run")
def api_tf_run(req: TfRunReq):
    def go():
        job = _tf.run_action(req.project, req.action, req.model_dump(), req.env)
        return {"ok": True, "job": job.id}
    return _tf_call(go, "terraform_run", project=req.project, action=req.action,
                    env_keys=",".join(req.env))


@app.post("/api/terraform/cli")
def api_tf_cli(req: TfCliReq):
    import re as _re
    logged = _re.sub(r"(-var[= ]+['\"]?[^=\s]+=)\S+", r"\1***", req.command)[:300]   # no -var values in the log
    return _tf_call(lambda: {"ok": True, "job": _tf.run_cli(req.project, req.command, req.env).id},
                    "terraform_cli", project=req.project, command=logged)


class TfValidateReq(BaseModel):
    project: str
    env: dict = Field(default_factory=dict)


@app.post("/api/terraform/validate")
def api_tf_validate(req: TfValidateReq):
    """v1.54.0: terraform validate -json after a save — errors are shown on their lines."""
    return _tf_call(lambda: _tf.validate(req.project, req.env))


@app.get("/api/terraform/job/{job_id}")
def api_tf_job(job_id: str, since: int = 0):
    return _tf_call(lambda: _ans.job_poll(job_id, since))


@app.post("/api/terraform/job/{job_id}/cancel")
def api_tf_job_cancel(job_id: str):
    return _tf_call(lambda: _tf.cancel(job_id))


@app.get("/api/health")
def health():
    return {"ok": True, "version": APP_VERSION,
            "ai_available": AI_AVAILABLE,
            "llm_available": LLM_AVAILABLE,
            "rag_available": RAG_AVAILABLE,
            "ai_import_error": AI_IMPORT_ERROR or None}


# ------------------------------------------------------------------ 1.83.0: ⎇ Repo — an Ansible / Terraform project <-> GitHub or GitLab
from tools import project_repo as _repo


class RepoReq(BaseModel):
    kind: str                           # "ansible" or "terraform"
    project: str = ""
    url: str = ""
    branch: str = ""
    token: str = ""
    message: str = ""
    take: list[str] = Field(default_factory=list)
    allow_secrets: bool = False


def _repo_call(req: RepoReq, event: str, fn, net: bool = True):
    try:
        if net and _pg.PUBLIC_MODE:
            for h in sorted(_repo.HOSTS):
                _pg.check_url(f"https://{h}/")
        _audit.log_event("project_repo_" + event, kind=req.kind, project=req.project)      # no address, no token
        return fn()
    except (_repo.RepoError, _ans.AnsError, _tf.TfError, _pg.BlockedAddress) as e:
        return {"ok": False, "error": str(e)}
    except httpx.HTTPError as e:
        return {"ok": False, "error": f"cannot reach the site: {type(e).__name__}"}
    except Exception as e:
        log.error("project repo %s failed: %s", event, type(e).__name__)
        return {"ok": False, "error": f"{event} failed: {type(e).__name__}"}


@app.get("/api/project-repo")
def api_repo_status(kind: str, project: str = ""):
    return _repo_call(RepoReq(kind=kind, project=project), "status", lambda: _repo.status(kind, project), net=False)


@app.post("/api/project-repo/clone")
def api_repo_clone(req: RepoReq):
    return _repo_call(req, "clone", lambda: _repo.clone(req.kind, req.url, req.branch, req.project, req.token))


@app.post("/api/project-repo/connect")
def api_repo_connect(req: RepoReq):
    return _repo_call(req, "connect", lambda: _repo.connect(req.kind, req.project, req.url, req.branch, req.token), net=False)


@app.post("/api/project-repo/unlink")
def api_repo_unlink(req: RepoReq):
    def go():
        _repo.forget(req.kind, req.project)
        return {"ok": True}
    return _repo_call(req, "unlink", go, net=False)


@app.post("/api/project-repo/pull")
def api_repo_pull(req: RepoReq):
    return _repo_call(req, "pull", lambda: _repo.pull(req.kind, req.project, req.take))


@app.post("/api/project-repo/push")
def api_repo_push(req: RepoReq):
    return _repo_call(req, "push", lambda: _repo.push(req.kind, req.project, req.message, req.allow_secrets))


# ------------------------------------------------------------------ 1.94.0: the hiTech007 content repos (gitlab.com/software-ai) and the user's own
from tools import content_repos as _content


class ContentReq(BaseModel):
    kind: str = ""
    mode: str = "default"
    url: str = ""
    branch: str = ""
    token: str = ""
    message: str = ""
    take: list[str] = Field(default_factory=list)
    restore: bool = False
    tops: list[str] = Field(default_factory=list)
    remove: list[str] = Field(default_factory=list)
    collections: dict = Field(default_factory=dict)
    envs: bool = False
    allow_secrets: bool = False
    pull_first: bool = False


def _content_call(event: str, kind: str, fn, net: bool = True):
    try:
        if net and _pg.PUBLIC_MODE:
            for h in sorted(_repo.HOSTS):
                _pg.check_url(f"https://{h}/")
        if event not in ("status", "check"):
            _audit.log_event("content_repo_" + event, kind=kind)                           # no address, no token
        return fn()
    except (_repo.RepoError, _ans.AnsError, _tf.TfError, _pg.BlockedAddress) as e:
        return {"ok": False, "error": str(e)}
    except httpx.HTTPError as e:
        return {"ok": False, "error": f"cannot reach the site: {type(e).__name__}"}
    except Exception as e:
        log.error("content repo %s failed: %s", event, type(e).__name__)
        return {"ok": False, "error": f"{event} failed: {type(e).__name__}"}


@app.get("/api/content-repos")
def api_content_status(kind: str):
    return _content_call("status", kind, lambda: _content.status(kind), net=False)


@app.post("/api/content-repos/check")
def api_content_check():
    return _content_call("check", "", _content.check)


@app.post("/api/content-repos/set")
def api_content_set(req: ContentReq):
    return _content_call("set", req.kind, lambda: _content.set_repo(req.kind, req.mode, req.url, req.branch, req.token))


@app.post("/api/content-repos/unlink")
def api_content_unlink(req: ContentReq):
    return _content_call("unlink", req.kind, lambda: _content.unlink(req.kind), net=False)


@app.post("/api/content-repos/fork")
def api_content_fork(req: ContentReq):
    return _content_call("fork", req.kind, lambda: _content.fork(req.kind, req.token))


@app.post("/api/content-repos/pull")
def api_content_pull(req: ContentReq):
    return _content_call("pull", req.kind, lambda: _content.pull(req.kind, req.take, req.restore))


@app.post("/api/content-repos/keep")
def api_content_keep(req: ContentReq):
    return _content_call("keep", req.kind, lambda: _content.keep(req.kind))


@app.post("/api/content-repos/push")
def api_content_push(req: ContentReq):
    return _content_call("push", req.kind, lambda: _content.push(req.kind, req.tops, req.remove, req.message,
                                                                 req.collections, req.envs, req.allow_secrets, req.pull_first))


# ------------------------------------------------------------------ 1.84.0: help while you type (static/hitech-smart.js)
from tools import smart_help as _smart


class SmartPyReq(BaseModel):
    files: list[PyFile]
    name: str
    line: int
    col: int
    what: str                           # complete, doc, signature, hover, goto
    item: str = ""


@app.post("/api/smart/python")
def api_smart_python(req: SmartPyReq):
    try:
        return _smart.python([f.model_dump() for f in req.files], req.name, req.line, req.col, req.what, req.item)
    except Exception as e:                                      # Jedi can stumble over half-written code: no help this time
        log.info("smart python: %s", type(e).__name__)
        return {"ok": False}


@app.get("/api/smart/ansible")
def api_smart_ansible(project: str):
    try:
        return _smart.ansible(project)
    except Exception as e:
        return _ans_err(e)


@app.get("/api/smart/terraform")
def api_smart_terraform(project: str, folder: str = ""):
    return _tf_call(lambda: _smart.terraform(project, folder))
