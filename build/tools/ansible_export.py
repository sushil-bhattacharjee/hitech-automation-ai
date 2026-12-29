"""1.87.0: a SIMPLE Ansible playbook from what the user did in the UI (RESTCONF, NETCONF, XPath, CLI).

One generator for all places. The playbook is self-contained: the connection settings and the values are in
`vars`, what belongs in inventory.yml is a comment at the top. No password is ever written: the inventory reads
DEVICE_USERNAME / DEVICE_PASSWORD from the environment.

Which module for RESTCONF (tested with ansible.netcommon 8.2.1 on IOS XE 17.6):
  GET                              restconf_get
  POST, DELETE                     restconf_config
  PUT, PATCH, RPC, XML body        ansible.builtin.uri. restconf_config first reads the running config and sends only the
                                   differences: half a body for PUT (400, or settings lost), and it crashes on lists in PATCH.
"""
from __future__ import annotations

import json
import re
import textwrap
from urllib.parse import urlsplit

MAX_VARS = 15       # more values than this stay in the payload

OS = {
    "cisco-iosxe": ("cisco.ios.ios", "cisco.ios.ios"),
    "cisco-ios": ("cisco.ios.ios", "cisco.ios.ios"),
    "cisco-nxos": ("cisco.nxos.nxos", "cisco.nxos.nxos"),
    "cisco-iosxr": ("cisco.iosxr.iosxr", "cisco.iosxr.iosxr"),
    "juniper-junos": ("junipernetworks.junos.junos", "junipernetworks.junos.junos"),
}


# ---------------------------------------------------------------- YAML text
def _is_int(s: str) -> bool:
    return bool(re.fullmatch(r"0|-?[1-9]\d{0,17}", s))


def _jinja(s: str) -> bool:
    return any(x in s for x in ("{{", "{%", "{#"))


def yq(v) -> str:
    """One value as YAML."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return json.dumps(v)
    s = str(v)
    if _jinja(s):
        return "!unsafe " + json.dumps(s, ensure_ascii=False)
    if (re.fullmatch(r"[A-Za-z0-9/][\w ./@=,()\[\]\"'+*<>|:-]*", s) and not s.endswith((" ", ":"))
            and ": " not in s and " #" not in s and not re.fullmatch(r"[\d.eE+:_-]*|0[xo][\da-fA-F]*", s)
            and s.lower() not in ("true", "false", "yes", "no", "on", "off", "null", "y", "n")):
        return s
    if re.fullmatch(r"\d+(\.\d+){2,3}", s):          # an IP address is text, not a number
        return s
    return json.dumps(s, ensure_ascii=False)


def _var_name(parent: str, leaf: str, used: dict, value=None) -> str:
    clean = lambda x: re.sub(r"[^a-z0-9]+", "_", x.split(":")[-1].lower()).strip("_")
    n = "_".join(x for x in (clean(parent) or "item", clean(leaf)) if x)
    if not n[0].isalpha():
        n = "v_" + n
    k, i = n, 2
    while k in used and used[k] != value:                 # the same name with the same value: one variable
        k = f"{n}_{i}"; i += 1
    return k


def _raw(text: str) -> str:
    """Text that has {{ }} of its own must reach the device as it is."""
    return "{% raw %}\n" + text + "\n{% endraw %}" if _jinja(text) else text


# ---------------------------------------------------------------- payload -> text with {{ variables }}
def json_body(body: str, used: dict) -> str:
    data = json.loads(body)
    text = json.dumps(data, indent=2, ensure_ascii=False)
    if _jinja(text):
        return _raw(text)
    leaves = []

    def count(x):
        if isinstance(x, dict):
            for v in x.values():
                count(v)
        elif isinstance(x, list):
            for v in x:
                count(v)
        else:
            leaves.append(x)
    count(data)
    if len(leaves) > MAX_VARS:
        return text

    def walk(x, parent, key):
        if isinstance(x, dict):
            up = parent if key == "attributes" and parent else key or parent      # ACI: fvtenant_name, not attributes_name
            return {k: walk(v, up, k) for k, v in x.items()}
        if isinstance(x, list):
            return [walk(v, parent, key) for v in x]
        if x is None or isinstance(x, bool):
            return x
        if isinstance(x, str) and (not x or json.dumps(x, ensure_ascii=False)[1:-1] != x):
            return x                                      # empty, or needs escaping: stays in the payload
        n = _var_name(parent, key, used, x)
        used[n] = x
        return f"\x01{n}\x01" if isinstance(x, str) else f"\x02{n}\x02"
    out = json.dumps(walk(data, "", ""), indent=2, ensure_ascii=False)
    out = re.sub(r"\"\\u0002(\w+)\\u0002\"", r"{{ \1 }}", out)
    return re.sub(r"\\u0001(\w+)\\u0001", r"{{ \1 }}", out)


def xml_body(xml: str, used: dict) -> str:
    lines = [l.rstrip() for l in xml.strip().splitlines() if l.strip()]
    if len(lines) > 1:                                    # strip() took the indent of the first line only
        cut = len(lines[-1]) - len(lines[-1].lstrip())    # the closing tag shows how far everything is indented
        lines = [lines[0]] + [l[cut:] if not l[:cut].strip() else l for l in lines[1:]]
    text = "\n".join(lines)
    if _jinja(text):
        return _raw(text)
    tok = re.compile(r"<!--.*?-->|<[^>]+>|[^<]+", re.S)
    parts, stack, leaves = tok.findall(text), [], []
    for i, p in enumerate(parts):
        if p.startswith("<!--") or p.startswith("<?"):
            continue
        if p.startswith("</"):
            if stack:
                stack.pop()
        elif p.startswith("<"):
            if not p.endswith("/>"):
                stack.append(re.match(r"<\s*([^\s/>]+)", p)[1])
        elif p.strip() and "&" not in p and stack and i + 1 < len(parts) and parts[i + 1].startswith("</"):
            leaves.append((i, stack[-2] if len(stack) > 1 else "", stack[-1], p.strip()))
    if len(leaves) <= MAX_VARS:
        for i, parent, leaf, val in leaves:
            val = int(val) if _is_int(val) else val
            n = _var_name(parent, leaf, used, val)
            used[n] = val
            parts[i] = "{{ " + n + " }}"
    return "".join(parts)


def _roots(xml: str) -> list[str]:
    """The top elements of an XML fragment (netconf_get takes one per task)."""
    out, depth, start = [], 0, None
    for m in re.finditer(r"<!--.*?-->|<\?.*?\?>|<[^>]+>", xml, re.S):
        t = m[0]
        if t.startswith(("<!--", "<?")):
            continue
        if depth == 0:
            start = m.start()
        if t.startswith("</"):
            depth -= 1
        elif not t.endswith("/>"):
            depth += 1
        if depth == 0:
            out.append(xml[start:m.end()])
    return out


# ---------------------------------------------------------------- the playbook
class Book:
    def __init__(self, title, name, host, filename, collections, connection):
        self.title, self.name, self.host, self.filename = title, name, host, filename
        self.collections, self.connection = collections, connection
        self.used: dict = {}
        self.tasks: list[str] = []
        self.notes: list[str] = []
        self.cfg: list[str] = []

    def var(self, name, value):
        k, i = name, 2
        while k in self.used:
            k = f"{name}_{i}"; i += 1
        self.used[k] = value
        return k

    def task(self, text):
        self.tasks.append(textwrap.indent(textwrap.dedent(text).strip("\n"), "    "))

    def text(self):
        L = [f"# {self.title}", "#", '# Run:  export DEVICE_USERNAME="your-user"', '#       export DEVICE_PASSWORD="your-password"',
             f"#       ansible-playbook -i inventory.yml {self.filename}", "#"]
        if self.collections:
            L += [f"# Needs: ansible-galaxy collection install {' '.join(self.collections)}", "#"]
        L += ["# Add this to inventory.yml:", "# all:", "#   hosts:", f"#     {self.name}:", f"#       ansible_host: {self.host}",
              "#       ansible_user: \"{{ lookup('env', 'DEVICE_USERNAME') }}\"",
              "#       ansible_password: \"{{ lookup('env', 'DEVICE_PASSWORD') }}\""]
        if self.cfg:
            L += ["#", "# Add this to ansible.cfg:"] + ["# " + c if c else "#" for c in self.cfg]
        if self.notes:
            L += ["#"] + ["# " + n for n in self.notes]
        L += ["", f"- name: {yq(self.title)}", f"  hosts: {yq(self.name)}", "  gather_facts: false", "", "  vars:", "    # How to reach the device"]
        L += [f"    {k}: {yq(v)}" for k, v in self.connection]
        if self.used:
            L.append("    # The values: change them here")
        for k, v in self.used.items():
            if isinstance(v, list):
                L.append(f"    {k}:")
                L += [f"      - {yq(x)}" for x in v]
            else:
                L.append(f"    {k}: {yq(v)}")
        L += ["", "  tasks:", "\n\n".join(self.tasks)]
        return "\n".join(L) + "\n"


def _block(text, n):
    return textwrap.indent(text, " " * n)


def _task(book, head, body_key=None, body=None, tail="", blank=False):
    """A task whose payload is a | block. The empty line keeps a JSON text a text when it has {{ }}."""
    t = textwrap.dedent(head).strip("\n")
    if body_key:
        t += f"\n    {body_key}: |\n" + ("\n" if blank else "") + _block(body, 6)
    if tail:
        t += "\n" + textwrap.indent(textwrap.dedent(tail).strip("\n"), "  ")
    book.tasks.append(textwrap.indent(t, "    "))


def _safe_name(name):
    return re.sub(r"[^\w.-]+", "_", name or "device")


def _rc_print(book):
    """restconf_config gives the code only when the device refused; success is any 2xx."""
    _task(book, """
        - name: Print the answer
          ansible.builtin.debug:
            msg:
              status: "{{ result.code | default('2xx: accepted' if result.changed else 'nothing to change') }}"
              changed: "{{ result.changed }}"
              message: "{{ result.msg | default('') }}"
        """)


def aci(name, host, method, url, body=None, verify=False):
    """A request to the APIC: cisco.aci.aci_rest logs in by itself, so no token and no cookie."""
    u = urlsplit(url)
    fn = f"{_safe_name(name)}_aci_{method.lower()}.yml"
    if "/aaaLogin." in u.path or "/aaaRefresh." in u.path:            # its body holds the password: never export it
        return "# No playbook needed for the login: cisco.aci.aci_rest logs in to the APIC by itself.\n" \
               "# Export the request that comes after it.\n", fn
    if method == "PUT":
        method = "POST"                                               # the same to an APIC, and aci_rest has no PUT
    con = [("ansible_connection", "local")]
    b = Book(f"ACI {method} on {name}", name, host, fn, ["cisco.aci"], con)
    b.used["path"] = u.path + ("?" + u.query if u.query else "")
    b.notes.append("DEVICE_USERNAME and DEVICE_PASSWORD: the login of the APIC.")
    if body and body.lstrip().startswith("<"):
        b.notes.append("Needs also: pip install lxml xmljson   (only for XML, not for JSON)")
    port = u.port or (443 if u.scheme != "http" else 80)
    what = {"GET": "Read the data", "DELETE": "Delete it"}.get(method, "Send the configuration")
    head = f"""
        - name: {what}
          cisco.aci.aci_rest:
            host: "{{{{ ansible_host }}}}"
            username: "{{{{ ansible_user }}}}"
            password: "{{{{ ansible_password }}}}"
            validate_certs: {'true' if verify else 'false'}
            path: "{{{{ path }}}}"
            method: {method.lower()}
        """
    head = textwrap.dedent(head).rstrip("\n")
    if u.scheme == "http":
        head += "\n    use_ssl: false"
    if port != (443 if u.scheme != "http" else 80):
        head += f"\n    port: {port}"
    tail = "register: result\nignore_errors: true"
    if body and method == "POST":
        if body.lstrip().startswith("<"):
            _task(b, head, "content", xml_body(body, b.used), tail)
        else:
            _task(b, head + "\n    # Keep the empty line below, or the variables fail", "content", json_body(body, b.used), tail, blank=True)
    else:
        _task(b, head, tail=tail)
    _task(b, """
        - name: Print the answer
          ansible.builtin.debug:
            msg:
              status: "{{ 'refused' if result is failed else result.status }}"
              changed: "{{ result.changed }}"
              count: "{{ result.totalCount | default(0) }}"
              body: "{{ result.imdata | default([]) }}"
              message: "{{ result.msg | default('') }}"
        """)
    return b.text(), fn


def _get_filter(cfg):
    """The top of a config as a filter: a Nexus refuses to read its config without one, and netconf_config reads it first."""
    import xml.etree.ElementTree as ET
    try:
        el = ET.fromstring(re.sub(r"\{\{.*?\}\}", "x", cfg))
    except ET.ParseError:
        return None
    if el.tag.split("}")[-1] == "config":
        kids = list(el)
        if len(kids) != 1:
            return None
        el = kids[0]
    if not el.tag.startswith("{"):
        return None
    ns, names = el.tag[1:].split("}")[0], [el.tag.split("}")[1]]
    while len(el) == 1 and len(el[0]):
        el = el[0]
        names.append(el.tag.split("}")[-1])
    x = ""
    for i, n in reversed(list(enumerate(names))):
        a = f' xmlns="{ns}"' if not i else ""
        x = f"<{n}{a}>\n" + textwrap.indent(x, "  ") + f"</{n}>\n" if x else f"<{n}{a}/>\n"
    return x.rstrip("\n")


def restconf(name, host, method, url, headers=None, body=None, verify=False, device_type=""):
    method = (method or "GET").upper()
    h = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    u = urlsplit(url)
    path = u.path + ("?" + u.query if u.query else "")
    host = host or u.hostname or name
    if u.path.startswith("/api/") and (device_type == "cisco-apic" or re.match(r"/api/(node/)?(mo|class)/|/api/aaa", u.path)):
        return aci(name, host, method, url, body, verify)
    port = u.port or (443 if u.scheme != "http" else 80)
    under = u.path.startswith("/restconf/")
    short = path[len("/restconf"):] if under else path
    is_json = False
    if body:
        try:
            is_json = isinstance(json.loads(body), (dict, list))
        except ValueError:
            pass
    rpc = short.startswith("/operations")
    # Nexus gives JSON only for "yang.data+json" (with a dot). The restconf modules always ask for "yang-data+json".
    nexus = device_type == "cisco-nxos" or "/Cisco-NX-OS-" in u.path or "yang.data" in h.get("accept", "") + h.get("content-type", "")
    media = "application/yang.data+" if nexus else "application/yang-data+"
    native = under and not nexus and u.scheme == "https" and method in ("GET", "POST", "DELETE") and not (rpc and method != "GET") \
        and (method != "POST" or is_json)
    fn = f"{_safe_name(name)}_restconf_{method.lower()}.yml"
    title = f"RESTCONF {method} on {name}"
    if native:
        con = [("ansible_connection", "httpapi"), ("ansible_network_os", "ansible.netcommon.restconf"),
               ("ansible_httpapi_use_ssl", True), ("ansible_httpapi_validate_certs", bool(verify))]
        if port != 443:
            con.append(("ansible_httpapi_port", port))
        b = Book(title, name, host, fn, ["ansible.netcommon"], con)
        b.used["url"] = short
        if method == "GET":
            out = "xml" if "xml" in h.get("accept", "") else "json"
            _task(b, f"""
                - name: Read the data
                  ansible.netcommon.restconf_get:
                    path: "{{{{ url }}}}"
                    output: {out}
                  register: result
                  ignore_errors: true
                """)
            _task(b, """
                - name: Print the answer
                  ansible.builtin.debug:
                    msg:
                      status: "{{ result.code | default(200) }}"
                      body: "{{ result.response | default(result.msg) }}"
                """)
        elif method == "DELETE":
            _task(b, """
                - name: Delete it
                  ansible.netcommon.restconf_config:
                    path: "{{ url }}"
                    method: delete
                  register: result
                  ignore_errors: true
                """)
            _rc_print(b)
        else:
            text = json_body(body, b.used)
            _task(b, """
                - name: Send the configuration
                  ansible.netcommon.restconf_config:
                    path: "{{ url }}"
                    method: post
                    # Keep the empty line below, or the variables fail
                """, "content", text, "register: result\nignore_errors: true", blank=True)
            _rc_print(b)
            b.notes.append("POST creates. If it exists already, the device answers 409.")
        return b.text(), fn
    b = Book(title, name, host, fn, [], [("ansible_connection", "local")])
    b.used["url"] = path
    if nexus:
        b.notes.append("Why uri and not restconf_config: on a Nexus JSON needs the header application/yang.data+json (with a dot),\n"
                       "# and the restconf modules cannot send it.")
    elif method in ("PUT", "PATCH") and under:
        b.notes.append(f"Why uri and not restconf_config: restconf_config sends only the differences, not your whole {method} body.")
    base = u.scheme + "://{{ ansible_host }}" + (f":{port}" if port != (443 if u.scheme == "https" else 80) else "")
    accept = h.get("accept") or media + "json"
    ctype = h.get("content-type") or media + ("json" if is_json else "xml")
    head = f"""
        - name: Send the request
          ansible.builtin.uri:
            url: "{base}{{{{ url }}}}"
            method: {method}
            url_username: "{{{{ ansible_user }}}}"
            url_password: "{{{{ ansible_password }}}}"
            force_basic_auth: true
            validate_certs: {'true' if verify else 'false'}
            headers:
              Accept: {accept}
        """
    head = textwrap.dedent(head).rstrip("\n")
    if body:
        head += f"\n      Content-Type: {ctype}"
    head += "\n    status_code: [200, 201, 202, 204]\n    return_content: true"
    if body and is_json:
        head += "\n    body_format: json\n    # Keep the empty line below, or the variables fail"
        _task(b, head, "body", json_body(body, b.used), "register: result\nignore_errors: true", blank=True)
    elif body:
        _task(b, head, "body", xml_body(body, b.used) if body.lstrip().startswith("<") else _raw(body), "register: result\nignore_errors: true")
    else:
        _task(b, head, tail="register: result\nignore_errors: true")
    _task(b, """
        - name: Print the answer (201 = created, 204 = done, no text)
          ansible.builtin.debug:
            msg:
              status: "{{ result.status }}"
              body: "{{ result.json | default(result.content) }}"
        """)
    return b.text(), fn


def netconf(name, host, port, device_type, steps, xpath_ns=None, suffix="netconf"):
    """steps: {op: get | get-config | edit-config, payload: XML, target / source: datastore} or {op, xpath}"""
    con = [("ansible_connection", "netconf"), ("ansible_network_os", OS.get(device_type, OS["cisco-iosxe"])[0]),
           ("ansible_host_key_checking", False)]
    if int(port or 830) != 830:
        con.append(("ansible_port", int(port)))
    fn = f"{_safe_name(name)}_{suffix}.yml"
    b = Book(("NETCONF XPath query on " if suffix == "xpath" else "NETCONF on ") + name, name, host, fn,
             ["ansible.netcommon"] + ([OS[device_type][0].rsplit(".", 1)[0]] if device_type in OS else ["cisco.ios"]), con)
    b.notes.append("Needs also: pip install ncclient")
    total = len(steps); n = 0

    def label(text):
        return f"{n}. {text}" if total > 1 else text

    def show():
        _task(b, f"""
            - name: "{label('Print it')}"
              ansible.builtin.debug:
                msg: "{{{{ (result.output | default(result.msg)).splitlines() }}}}"
            """ if total > 1 else """
            - name: Print it
              ansible.builtin.debug:
                msg: "{{ (result.output | default(result.msg)).splitlines() }}"
            """)

    def rd(op, filt=None, xvar=None, store="running"):
        src = f"\n    source: {store}" if op == "get-config" else ""
        head = f"- name: {yq(label('Read the data')) if total == 1 else json.dumps(label('Read the data'))}\n  ansible.netcommon.netconf_get:{src}\n    display: pretty"
        if xvar:
            head += f'\n    filter: "{{{{ {xvar} }}}}"'
        if filt:
            _task(b, head, "filter", filt, "register: result\nignore_errors: true")
        else:
            _task(b, head, tail="register: result\nignore_errors: true")
        show()
    for st in steps:
        n += 1
        op = {"state": "get", "config": "get-config"}.get(st.get("op"), st.get("op") or "get")   # the XPath page says state / config
        xml, xp = (st.get("payload") or "").strip(), (st.get("xpath") or "").strip()
        xml = re.sub(r"^<\?xml.*?\?>\s*", "", xml)
        if op == "edit-config":
            m = re.search(r"<(?:\w+:)?config\b[^>]*>.*</(?:\w+:)?config>", xml, re.S)
            if m and not xml.startswith(("<config", "<nc:config")):
                xml = m[0]
            if not re.match(r"<(\w+:)?config\b", xml):
                xml = '<config xmlns="urn:ietf:params:xml:ns:netconf:base:1.0">\n' + textwrap.indent(xml, "  ") + "\n</config>"
            gf = _get_filter(xml) if device_type == "cisco-nxos" else None
            gf = "\n    # A Nexus needs a filter here: the module reads the config before and after\n    get_filter: |\n" + textwrap.indent(gf, "      ") if gf else ""
            _task(b, f"- name: {json.dumps(label('Send the configuration')) if total > 1 else 'Send the configuration'}\n"
                     f"  ansible.netcommon.netconf_config:\n    target: {st.get('target') or 'running'}"
                     + (f"\n    default_operation: {st['default_operation']}" if st.get("default_operation") else "") + gf, "content", xml_body(xml, b.used), "register: result\nignore_errors: true")
            _task(b, f"- name: {json.dumps(label('Print the answer')) if total > 1 else 'Print the answer'}\n"
                     "  ansible.builtin.debug:\n    msg:\n      status: \"{{ 'refused' if result is failed else 'ok, the device accepted it' }}\"\n"
                     "      changed: \"{{ result.changed }}\"\n      message: \"{{ result.msg | default('') }}\"")
            continue
        if not xp:
            sel = re.search(r"<(?:\w+:)?filter\b[^>]*\bselect\s*=\s*(?:'([^']*)'|\"([^\"]*)\")", xml)
            if sel:
                raw = sel[1] if sel[1] is not None else sel[2]
                for a, c in (("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&apos;", "'"), ("&amp;", "&")):
                    raw = raw.replace(a, c)
                xp = re.sub(r"\s*\n\s*", " ", raw)
                tag = re.match(r"[^>]*?<(?:\w+:)?filter\b.*?select\s*=\s*(?:'[^']*'|\"[^\"]*\")[^>]*>", xml, re.S)
                xpath_ns = {**{p: u for p, u in re.findall(r'xmlns:([\w.-]+)\s*=\s*["\']([^"\']+)', tag[0] if tag else xml)
                               if not u.startswith("urn:ietf:params:xml:ns:netconf:base")}, **(xpath_ns or {})}
        if xp:
            v = b.var("xpath", xp)
            if xpath_ns:                                   # prefixes need their namespaces: netconf_rpc sends the filter itself
                ns = " ".join(f'xmlns:{p}="{u}"' for p, u in xpath_ns.items())
                rpc = f'<filter {ns} type="xpath" select="{{{{ {v} | forceescape }}}}"/>'
                if op == "get-config":
                    rpc = f"<source><{st.get('source') or 'running'}/></source>\n" + rpc
                _task(b, f"- name: {json.dumps(label('Read the data')) if total > 1 else 'Read the data'}\n"
                         f"  ansible.netcommon.netconf_rpc:\n    rpc: {op}\n    xmlns: urn:ietf:params:xml:ns:netconf:base:1.0\n    display: pretty", "content", rpc, "register: result\nignore_errors: true")
                show()
            else:
                rd(op, xvar=v, store=st.get("source") or "running")
            continue
        m = re.match(r"<(\w+:)?filter\b[^>]*>(.*)</(?:\w+:)?filter>\s*$", xml, re.S)
        inner = m[2] if m else xml
        roots = _roots(inner) or [None]
        for r in roots:
            rd(op, filt=xml_body(r, b.used) if r else None, store=st.get("source") or "running")
    return b.text(), fn


OPENERS = re.compile(r"^\s*(interface|int|router|vlan|line|vrf|route-map|class-map|policy-map|ip access-list|ipv6 access-list|"
                     r"ip vrf|crypto|flow|telemetry|key chain|object-group|control-plane|aaa group|archive|track|ip sla)\b", re.I)
NESTED = re.compile(r"^\s*(address-family|class|member|vnf|neighbor .* inherit|af-interface|topology|seq)\b", re.I)


def _config_blocks(cmds):
    """[(parent or None, [lines])], or None when it is nested: then the lines are sent as typed."""
    out, parent, lines = [], None, []

    def flush():
        nonlocal lines
        if lines or parent:
            out.append((parent, lines))
        lines = []
    for c in (x.strip() for x in cmds):
        if not c or c.startswith("!"):
            continue
        if NESTED.match(c):
            return None
        if c.lower() in ("exit", "ex", "end"):
            flush(); parent = None
        elif OPENERS.match(c):
            flush(); parent = c
        else:
            lines.append(c)
    flush()
    return out


def cli(name, host, port, device_type, items):
    """items: {kind: show, cmd} | {kind: config, cmds} | {kind: exec, cmd, answers, prompts}"""
    nos, col = OS.get(device_type, OS["cisco-iosxe"])
    fam = nos.rsplit(".", 1)[1]
    con = [("ansible_connection", "network_cli"), ("ansible_network_os", nos), ("ansible_host_key_checking", False)]
    if int(port or 22) != 22:
        con.append(("ansible_port", int(port)))
    fn = f"{_safe_name(name)}_cli.yml"
    b = Book(f"CLI commands on {name}", name, host, fn, [nos.rsplit(".", 1)[0]], con)
    b.cfg = ["[paramiko_connection]", "look_for_keys = False"]
    mod = nos.rsplit(".", 1)[0] + "." + fam
    groups = []
    for it in items:
        if it["kind"] == "show" and groups and groups[-1][0] == "show":
            groups[-1][1].append(it["cmd"])
        elif it["kind"] == "show":
            groups.append(("show", [it["cmd"]]))
        else:
            groups.append((it["kind"], it))
    has_cfg = False
    printed = """
        - name: Print what was sent
          ansible.builtin.debug:
            msg:
              changed: "{{ result.changed }}"
              commands: "{{ result.commands | default([]) }}"
              message: "{{ result.msg | default('') }}"
        """
    for kind, g in groups:
        if kind == "show":
            v = b.var("show_commands", g)
            _task(b, f"""
                - name: Run the show commands
                  {mod}_command:
                    commands: "{{{{ {v} }}}}"
                  register: result
                  ignore_errors: true
                """)
            _task(b, """
                - name: Print them
                  ansible.builtin.debug:
                    msg: "{{ result.stdout_lines | default(result.msg) }}"
                """)
        elif kind == "config":
            has_cfg = True
            blocks = _config_blocks(g["cmds"])
            if blocks is None or any(p and not l for p, l in blocks):
                v = b.var("config_lines", [c.strip() for c in g["cmds"] if c.strip()])
                extra = "" if fam == "junos" else "\n    match: none"
                _task(b, f"- name: Send the configuration, line by line as typed\n  {mod}_config:\n    lines: \"{{{{ {v} }}}}\"{extra}", tail="register: result\nignore_errors: true")
                _task(b, printed)
                continue
            for p, l in blocks:
                v = b.var("config_lines", l)
                pv = f"\n    parents: \"{{{{ {b.var('config_parent', p)} }}}}\"" if p else ""
                _task(b, f"- name: Send the configuration\n  {mod}_config:{pv}\n    lines: \"{{{{ {v} }}}}\"", tail="register: result\nignore_errors: true")
                _task(b, printed)
        else:
            ans, pr = g.get("answers") or [], g.get("prompts") or []
            v = b.var("command", g["cmd"])
            head = f"- name: Run the command\n  {mod}_command:\n    commands:\n      - command: \"{{{{ {v} }}}}\""
            if ans:
                pr = [re.escape(" ".join(x.split()[-3:])).replace("\\ ", " ").replace("\\-", "-") if x.strip() else ".+" for x in (pr + [""] * len(ans))[:len(ans)]]
                head += "\n        prompt:\n" + "\n".join(f"          - {json.dumps(x)}" for x in pr)
                head += "\n        answer:\n" + "\n".join("          - " + json.dumps(a if a else "\r") for a in ans)
                if len(ans) > 1:
                    head += "\n        check_all: true"
            _task(b, head, tail="register: result\nignore_errors: true")
            _task(b, """
                - name: Print the answer
                  ansible.builtin.debug:
                    msg: "{{ result.stdout_lines | default(result.msg) }}"
                """)
    if has_cfg:
        b.notes.append("Write config lines in full, as in show running-config. Ansible sends short forms again on every run.")
    return b.text(), fn
