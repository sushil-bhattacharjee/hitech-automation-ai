"""1.72.0: API Explorer for the CML API and the NetBox API (every endpoint, in Swagger-UI).

The address and the login come from one of the user's Environments, never from the page:
  CML     cml / host / CML_HOST / CML_URL      username / CML_USERNAME      password / CML_PASSWORD
  NetBox  netbox / NETBOX_URL / NETBOX_HOST    token / NETBOX_TOKEN
The OpenAPI spec is read live from that host (so it always matches its version), and every
"Try it out" goes through /api/apix/call: the server adds the login (CML: a Bearer token from
/api/v0/authenticate, kept 20 min; NetBox: its API token) and sends the request on.

CML: changes (anything but GET) to licensing, system, users and groups are refused — one wrong
call there (deregister the licence, shut the controller, lock out admin) breaks the lab's CML.
"""
from __future__ import annotations

import re
import time
from urllib.parse import urlsplit

import httpx

from tools import restconf_store as _rc_store

KINDS = ("cml", "netbox")
CML_SPEC_PATHS = ("/api/v0/openapi.json", "/api/openapi.json", "/api/v0/swagger.json")
NETBOX_SPEC_PATH = "/api/schema/?format=json"
# CML: the parts of the API where a change would break the lab's CML for everyone using it
CML_BLOCKED = re.compile(r"^/api/v0/(licensing|system|users|groups)(/|$|\?)", re.I)
_TOKENS: dict[tuple[str, str], tuple[float, str]] = {}      # (base, user) -> (when, token)
TOKEN_TTL = 20 * 60


class ExplorerError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status


def _unq(v) -> str:
    s = str(v or "").strip()
    return s[1:-1] if len(s) > 1 and s[0] == s[-1] and s[0] in "'\"" else s


def _first(vals: dict, *keys: str) -> str:
    low = {str(k).lower(): v for k, v in (vals or {}).items()}
    for k in keys:
        v = _unq(low.get(k.lower()))
        if v:
            return v
    return ""


def settings(kind: str, env_name: str) -> dict:
    """Address and login for kind from the Environment env_name."""
    if kind not in KINDS:
        raise ExplorerError(400, "kind must be cml or netbox")
    if not env_name:
        raise ExplorerError(400, "pick an Environment first")
    try:
        vals = (_rc_store.get_environment(env_name) or {}).get("vars") or {}
    except Exception:
        raise ExplorerError(404, f"no Environment {env_name!r}")
    if kind == "cml":
        base = _first(vals, "cml", "CML_URL", "CML_HOST", "host")
        user = _first(vals, "username", "CML_USERNAME")
        pwd = _first(vals, "password", "CML_PASSWORD")
        if not (base and user and pwd):
            raise ExplorerError(400, f"Environment {env_name!r} needs cml (the CML address), username and password")
        out = {"base": base, "user": user, "password": pwd}
    else:
        base = _first(vals, "netbox", "NETBOX_URL", "NETBOX_HOST")
        tok = _first(vals, "token", "NETBOX_TOKEN")
        if not (base and tok):
            raise ExplorerError(400, f"Environment {env_name!r} needs netbox (the NetBox address, e.g. "
                                     "http://10.0.0.5:9400) and token")
        out = {"base": base, "token": tok}
    if not base.startswith(("http://", "https://")):
        base = ("https://" if kind == "cml" else "http://") + base
    out["base"] = base.rstrip("/")
    return out


def _netbox_auth(token: str) -> str:
    # NetBox 4.5+ v2 tokens are "nbt_<key>.<secret>" (Bearer); older v1 tokens use "Token <hex>"
    return f"Bearer {token}" if token.startswith("nbt_") else f"Token {token}"


async def _cml_token(s: dict, fresh: bool = False) -> str:
    key = (s["base"], s["user"])
    hit = _TOKENS.get(key)
    if hit and not fresh and time.monotonic() - hit[0] < TOKEN_TTL:
        return hit[1]
    async with httpx.AsyncClient(verify=False, timeout=15.0) as c:
        r = await c.post(s["base"] + "/api/v0/authenticate", json={"username": s["user"], "password": s["password"]})
    try:
        d = r.json()
    except Exception:
        d = None
    if r.status_code != 200 or not isinstance(d, str):
        raise ExplorerError(502, f"CML login refused (HTTP {r.status_code}): check username / password in the Environment")
    _TOKENS[key] = (time.monotonic(), d)
    return d


async def auth_headers(kind: str, s: dict, fresh: bool = False) -> dict:
    if kind == "cml":
        return {"Authorization": "Bearer " + await _cml_token(s, fresh)}
    return {"Authorization": _netbox_auth(s["token"])}


async def spec(kind: str, s: dict) -> dict:
    """The live OpenAPI spec of that host, with its server set to the host itself."""
    paths = CML_SPEC_PATHS if kind == "cml" else (NETBOX_SPEC_PATH,)
    last = ""
    async with httpx.AsyncClient(verify=False, timeout=30.0) as c:
        for p in paths:
            try:
                h = {"Accept": "application/json"}
                if kind == "netbox":
                    h.update(await auth_headers(kind, s))
                r = await c.get(s["base"] + p, headers=h)
            except httpx.RequestError as e:
                raise ExplorerError(502, f"{s['base']} does not answer ({type(e).__name__}): is the lab running?")
            if r.status_code == 200:
                try:
                    d = r.json()
                except Exception:
                    last = f"{p}: not JSON"
                    continue
                if isinstance(d, dict) and d.get("paths"):
                    srv = (d.get("servers") or [{}])[0].get("url", "") if isinstance(d.get("servers"), list) else ""
                    if kind == "cml" and not srv and not any(k.startswith("/api/") for k in d["paths"]):
                        srv = "/api/v0"
                    if srv.startswith("http"):
                        srv = urlsplit(srv).path
                    d["servers"] = [{"url": s["base"] + (srv if srv.startswith("/") else "")}]
                    if "swagger" in d:                      # Swagger 2.0 spec (older CML)
                        d["host"] = urlsplit(s["base"]).netloc
                        d["schemes"] = [urlsplit(s["base"]).scheme]
                        d.setdefault("basePath", srv or "/")
                    return d
            last = f"{p}: HTTP {r.status_code}"
    raise ExplorerError(502, f"no OpenAPI spec found on {s['base']} ({last})")


def check_call(kind: str, s: dict, method: str, url: str) -> str:
    """The path to send, if url is on this host and allowed."""
    if not url.startswith(s["base"] + "/"):
        raise ExplorerError(400, f"the request must go to {s['base']}")
    path = url[len(s["base"]):]
    if kind == "cml" and method.upper() != "GET" and CML_BLOCKED.match(path):
        raise ExplorerError(403, "refused here: changes to CML licensing, system, users and groups would break "
                                 "the lab's CML (reading them with GET is fine)")
    return path


async def call(kind: str, s: dict, method: str, url: str, headers: dict, body: bytes | None):
    """Send the request with the login added; returns the httpx response."""
    check_call(kind, s, method, url)
    keep = {k: v for k, v in (headers or {}).items()
            if k.lower() in ("accept", "content-type", "x-requested-with")}
    async with httpx.AsyncClient(verify=False, timeout=60.0) as c:
        h = {**keep, **await auth_headers(kind, s)}
        r = await c.request(method.upper(), url, headers=h, content=body)
        if kind == "cml" and r.status_code == 401:            # token expired on the CML side
            h = {**keep, **await auth_headers(kind, s, fresh=True)}
            r = await c.request(method.upper(), url, headers=h, content=body)
    return r
