"""
Connect VPN (1.78.0) — reach a Cisco DevNet reservable sandbox (Cisco AnyConnect / Secure Client VPN)
from this app, one VPN per user.

    openconnect --protocol=anyconnect ... --script-tun --script "<ocproxy wrapper>"

`openconnect` (the open-source AnyConnect client) runs in user space with --script-tun: no tun0, no
route change, no root and no NET_ADMIN (Cloud Run has none). The VPN's packets go to `ocproxy`, a
small TCP/IP stack that offers a SOCKS5 proxy on 127.0.0.1:<random port>. Only this process (the
user's own worker; one worker per user on the public site) knows the port, and only the requests
that go to an address the VPN routes are sent through it:

  * the VPN server pushes its routes (split include, e.g. 10.10.20.0/24) — those go through it;
  * with no pushed routes, every private address goes through it.

So a private address is reached INSIDE the sandbox network, never in ours. On the public site the
VPN server itself must be a public address (checked, and openconnect is pinned to it with --resolve).
The password goes to openconnect on stdin only: never stored, logged or returned.
"""
from __future__ import annotations

import ipaddress
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit

try:
    import public_guard as _pg
except Exception:                                    # tools used outside the app
    _pg = None

_LOCK = threading.Lock()
_S: dict = {"proc": None, "port": None, "server": "", "user": "", "since": 0.0, "dir": None,
            "log": [], "error": ""}
_LOG_MAX = 40


def available() -> dict:
    oc, op = shutil.which("openconnect"), shutil.which("ocproxy")
    return {"ok": bool(oc and op), "openconnect": bool(oc), "ocproxy": bool(op)}


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def _read_routes() -> list[ipaddress.IPv4Network]:
    d = _S.get("dir")
    if not d:
        return []
    try:
        data = json.load(open(os.path.join(d, "routes.json")))
    except Exception:
        return []
    out = []
    for r in data.get("split_inc", []):
        try:
            out.append(ipaddress.ip_network(r, strict=False))
        except ValueError:
            pass
    return out


def _info() -> dict:
    d = _S.get("dir")
    try:
        return json.load(open(os.path.join(d, "routes.json"))) if d else {}
    except Exception:
        return {}


def _reader(proc: subprocess.Popen) -> None:
    for raw in iter(proc.stdout.readline, b""):
        line = raw.decode("utf-8", "replace").rstrip()
        if not line:
            continue
        with _LOCK:
            _S["log"].append(line[:300])
            del _S["log"][:-_LOG_MAX]


def connected() -> bool:
    p = _S.get("proc")
    return bool(p and p.poll() is None and _S.get("port") and _proxy_up(_S["port"]))


def _proxy_up(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        connect = _pg._real_connect if _pg else socket.socket.connect
        connect(s, ("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def status() -> dict:
    with _LOCK:
        up = connected()
        p = _S.get("proc")
        info = _info() if up else {}
        st = {
            "ok": True, "available": available()["ok"], "connected": up,
            "starting": bool(p and p.poll() is None and not up),
            "server": _S["server"], "user": _S["user"],
            "since": int(_S["since"]) if up else 0,
            "address": info.get("address", ""),
            "routes": [str(n) for n in _read_routes()] if up else [],
            "routes_note": ("" if not up or _read_routes() else
                            "The VPN pushed no routes: every private address goes through it."),
            "error": _S["error"], "log": list(_S["log"][-15:]),
        }
    return st


def disconnect() -> dict:
    with _LOCK:
        p, d = _S.get("proc"), _S.get("dir")
        _S.update(proc=None, port=None, since=0.0, dir=None)
        _unallow()
    if p and p.poll() is None:
        try:
            os.killpg(p.pid, signal.SIGTERM)          # openconnect + ocproxy (own process group)
            p.wait(timeout=5)
        except Exception:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except Exception:
                pass
    if d:
        shutil.rmtree(d, ignore_errors=True)
    return status()


def _allow(port: int) -> None:
    if _pg is not None and hasattr(_pg, "LOCAL_ALLOW"):
        _pg.LOCAL_ALLOW.clear()
        _pg.LOCAL_ALLOW.add(("127.0.0.1", int(port)))


def _unallow() -> None:
    if _pg is not None and hasattr(_pg, "LOCAL_ALLOW"):
        _pg.LOCAL_ALLOW.clear()


def connect(server: str, user: str, password: str, group: str = "", servercert: str = "",
            timeout: float = 25.0) -> dict:
    """Start the VPN. Returns status(); on failure ok=False with the reason (never the password)."""
    if not available()["ok"]:
        return {"ok": False, "error": "openconnect / ocproxy are not installed here (see INSTALL.md)."}
    server = (server or "").strip()
    user = (user or "").strip()
    if not server or not user or not password:
        return {"ok": False, "error": "Server, username and password are needed."}
    if any(c in server + user + group + servercert for c in "\r\n\0") or server.startswith("-"):
        return {"ok": False, "error": "Invalid characters."}
    url = server if "://" in server else "https://" + server
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        return {"ok": False, "error": "The server is an https address, e.g. devnetsandbox-usw1-reservation.cisco.com:20123"}
    host, port = parts.hostname, parts.port or 443
    disconnect()
    args = ["openconnect", "--protocol=anyconnect", "--non-inter", "--passwd-on-stdin",
            "--no-proxy", f"--user={user}", "--reconnect-timeout=30"]
    if group:
        args.append(f"--authgroup={group}")
    if servercert:
        args.append(f"--servercert={servercert}")
    if _pg is not None and _pg.PUBLIC_MODE:
        try:
            _pg.check_host(host, port)                 # the VPN server must be on the public internet
            ip = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)[0][4][0]
        except Exception as e:
            return {"ok": False, "error": str(e)}
        args.append(f"--resolve={host}:{ip}")          # pinned: a DNS answer cannot change after the check
    pport = _free_port()
    d = tempfile.mkdtemp(prefix="vpn-")
    os.chmod(d, 0o700)
    script = f"{sys.executable} -I {os.path.abspath(__file__)} --script {pport} {d} {os.getpid()}"
    args += ["--script-tun", f"--script={script}", url]
    env = {k: v for k, v in os.environ.items()
           if k in ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE")}
    try:
        p = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, env=env, start_new_session=True)
    except OSError as e:
        shutil.rmtree(d, ignore_errors=True)
        return {"ok": False, "error": f"openconnect did not start: {e}"}
    try:
        p.stdin.write(password.encode() + b"\n")
        p.stdin.close()
    except OSError:
        pass
    with _LOCK:
        _S.update(proc=p, port=pport, server=server, user=user, since=time.time(), dir=d,
                  log=[], error="")
    threading.Thread(target=_reader, args=(p,), daemon=True).start()
    t_end = time.time() + timeout
    while time.time() < t_end:
        if p.poll() is not None:
            break
        if _proxy_up(pport):
            with _LOCK:
                _S["since"] = time.time()
                _allow(pport)
            return status()
        time.sleep(0.3)
    reason = _why(p)
    disconnect()
    with _LOCK:
        _S["error"] = reason
    st = status()
    st["ok"] = False
    return st


def _why(p) -> str:
    log = " | ".join(_S["log"][-6:])
    low = log.lower()
    if "certificate" in low and ("not trusted" in low or "verify" in low or "servercert" in low):
        return ("The server's certificate is not trusted. Copy the pin-sha256:… value from the log into "
                "'Server certificate' if you trust this server.")
    if "auth" in low and ("fail" in low or "denied" in low or "invalid" in low):
        return "Login failed: check the username and password."
    if p.poll() is None:
        return "No answer from the VPN server in time."
    return "The VPN did not connect. " + (log[-400:] if log else "")


# --------------------------------------------------------------- routing
def proxy_for(host: str, port: int | None = None) -> int | None:
    """SOCKS port to use for host, or None to connect directly."""
    if not host or not connected():
        return None
    try:
        ips = [ipaddress.ip_address(host.strip("[]"))]
    except ValueError:
        try:
            ips = [ipaddress.ip_address(i[4][0]) for i in
                   socket.getaddrinfo(host, port or 0, socket.AF_INET, proto=socket.IPPROTO_TCP)]
        except OSError:
            return None
    if not ips:
        return None
    routes = _read_routes()
    for ip in ips:
        if ip.version != 4 or ip.is_loopback or ip.is_link_local or ip.is_multicast:
            return None
        if _pg is not None and port and (str(ip), int(port)) in _pg.allowed_pairs():
            return None                                 # the user's own lab device: direct, as before
        if routes:
            if not any(ip in n for n in routes):
                return None
        elif ip.is_global:
            return None
    return _S["port"]


def proxy_for_url(url: str) -> str | None:
    """'socks5://127.0.0.1:<port>' when this URL goes through the VPN, else None."""
    parts = urlsplit(url or "")
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    p = proxy_for(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    return f"socks5://127.0.0.1:{p}" if p else None


def httpx_kwargs(url: str) -> dict:
    p = proxy_for_url(url)
    return {"proxy": p} if p else {}


# --------------------------------------------------------------- openconnect's script
def _openconnect_pid() -> int:
    """Nearest ancestor called openconnect (the parent is sh -c)."""
    pid = os.getppid()
    for _ in range(4):
        try:
            with open(f"/proc/{pid}/stat") as f:
                st = f.read()
        except OSError:
            break
        comm = st[st.index("(") + 1:st.rindex(")")]
        if comm == "openconnect":
            return pid
        pid = int(st[st.rindex(")") + 2:].split()[1])
    return os.getppid()


def _script_main(port: str, d: str, worker: str) -> None:
    """Run by openconnect (--script-tun): note the pushed routes, run ocproxy, and end the VPN when
    the worker (the app process that started it) is gone — also after a kill -9 of the worker."""
    env = os.environ
    reason = env.get("reason", "")
    if reason in ("connect", "reconnect", ""):
        nets = []
        for i in range(int(env.get("CISCO_SPLIT_INC", "0") or 0)):
            a, m = env.get(f"CISCO_SPLIT_INC_{i}_ADDR"), env.get(f"CISCO_SPLIT_INC_{i}_MASKLEN")
            if a and m:
                nets.append(f"{a}/{m}")
        try:
            with open(os.path.join(d, "routes.json"), "w") as f:
                json.dump({"split_inc": nets, "address": env.get("INTERNAL_IP4_ADDRESS", "")}, f)
        except OSError:
            pass
    oc = _openconnect_pid()     # the script runs under sh, in its own process group
    child = subprocess.Popen(["ocproxy", "-D", port, "-k", "30"], pass_fds=(int(env.get("VPNFD", "0")),)
                             if env.get("VPNFD", "").isdigit() else ())
    def alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
    while child.poll() is None:
        if not alive(int(worker)) or not alive(oc):
            child.terminate()
            try:
                os.kill(oc, signal.SIGTERM)
            except OSError:
                pass
            break
        time.sleep(3)
    try:
        child.wait(timeout=5)
    except Exception:
        child.kill()


if __name__ == "__main__" and len(sys.argv) == 5 and sys.argv[1] == "--script":
    _script_main(sys.argv[2], sys.argv[3], sys.argv[4])
