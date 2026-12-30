# hiTech Automation AI — Operation Guide

Every module, with at least one worked example against the lab device
`cat8Kv71` (192.168.89.71, IOS-XE, NETCONF 830 / RESTCONF 443).

Navigate with the left sidebar. **Config Mgmt** modules execute directly — no
LLM in the loop. **Assistant** modules (AI Chat) require the optional AI install
(see INSTALL.md §0).

---

## 1. NETCONF

Direct NETCONF operations against an inventory device.

**Example — read the running config of one interface**

1. **Device:** `cat8Kv71`
2. **Operation:** `get-config`
3. Paste the subtree filter:

```xml
<native xmlns="http://cisco.com/ns/yang/Cisco-IOS-XE-native">
  <interface>
    <GigabitEthernet>
      <name>2</name>
    </GigabitEthernet>
  </interface>
</native>
```

4. **Send** → the reply pane shows the interface's running config.

Jinja2 templating is available on this pane: put `{{ intf }}` in the payload and
supply variables as YAML or JSON, then **Render** before sending.

---

## 2. RESTCONF

Postman-style RESTCONF client with collections, environments and jq filtering.

**Example — fetch OSPF process 1**

1. **Method:** `GET`
2. **URL:** `https://{{host}}/restconf/data/Cisco-IOS-XE-native:native/router/Cisco-IOS-XE-ospf:router-ospf/ospf=1`
3. **Auth:** `inventory` → `cat8Kv71` (credentials resolved from your inventory)
4. **Headers:** `Accept: application/yang-data+json`
5. **Send** → status, headers and the JSON body.
6. Filter the body with jq: `.["Cisco-IOS-XE-ospf:ospf"].network[].ip`

Save the request into a collection folder to re-run it later. Use an
**Environment** to define `{{host}}` once and switch devices without editing URLs.

---

## 3. CLI

Interactive Netmiko sessions — the device's own CLI, in the browser.

**Example — check interface status**

1. **Device:** `cat8Kv71`
2. Type: `show ip interface brief`
3. **Send** → parsed output in the pane.
4. Follow up with `show running-config interface Gi2` in the same session
   (the connection stays open, so `enable`/config context is preserved).

---

## 4. XPath

Direct NETCONF XPath query — returns just the matching leaves. A surgical
alternative to subtree filters.

**Example — all Gigabit interfaces that are UP and passing traffic**

1. **Device:** `cat8Kv71`
2. **Source:** `operational state (<get>)`
3. **Expression:**

```
/interfaces/interface[starts-with(name,"Gigabit")][admin-status="if-state-up" and oper-status="if-oper-state-ready"][statistics/in-octets>0 or statistics/out-octets>0]
```

4. **Run XPath query** → matching XML.
5. **Extract fields → table** to turn it into columns:
   - Row element: `interface`
   - Columns:
     ```
     name       = name
     in-octets  = statistics/in-octets
     out-octets = statistics/out-octets
     ```

> This box takes a **raw XPath string, not XML**. If you paste an expression
> copied out of an `<rpc>` (`in-octets&gt;0`), it is auto-decoded to `>` for you.

Save frequently-used queries into project folders (XPath Collections).

---

## 5. Python

Run Python against the device from the browser — with the inventory already
wired in.

**Example — ncclient one-liner**

```python
from ncclient import manager
with manager.connect(host=DEVICE.host, port=830, username=DEVICE.username,
                     password=DEVICE.password, hostkey_verify=False,
                     device_params={"name": "csr"}) as m:
    print(m.get_config(source="running").data_xml[:500])
```

Pick the device from the dropdown; `DEVICE` is injected. `ruff` lints the pane
as you type.

---

## 6. YANG workspace

Four sub-tabs: **Repo → Explore-YANG → RESTCONF-YANG / NETCONF-YANG**.

**Boxes:** click a title bar to fold or open a box; drag the blue bars to change width and height (double-click: automatic). **◧ Details** hides the
boxes beside the tree, **⤢** shows RPC or Device reply alone.

**Save your work:** **💾 Save** puts what the open tab holds into a folder of **YANG collections** (left): the RPC with its settings, the ticked
endpoints, or the module with the search. Click it there to open it again. YANG files and sets are kept by themselves.

### 6a. Repo — get the models onto disk

**Example — pull every schema from the device**

1. **NETCONF** tab → device `cat8Kv71` → **Check device connectivity**
2. **Get schema list** → ~577 schemas appear.
3. **Select all** → **Download selected schemas** → a repository is created
   (name it when prompted, e.g. `cat8Kv71-netconf`).
4. **Check dependencies** → green means every import resolves.
5. **+ New set** → `cat8Kv71-netconf-module` → **Add entire repository** →
   **Validate YANG modules**.

Other import sources on the same tab: **Upload** (.yang files), **SCP** (copy
`*.yang` from any SSH host), **Git** (sparse-clone a vendor directory, e.g.
`https://github.com/YangModels/yang.git`, branch `main`, dir
`vendor/cisco/xe/1771`).

> If a module was added twice at different revisions, hit **Delete older
> duplicate revisions** — two revisions of the same module break pyang's
> resolution.

### 6b. Explore-YANG — browse the schema

**Example — find the BGP container under native**

1. **YANG set:** `cat8Kv71-netconf-module`, **Module:** search `native` →
   `Cisco-IOS-XE-native`
2. **Load module → tree** (Depth: unlimited)
3. In the find box type `//bgp` → results list → click `/native/router/bgp`.
   - Path-aware search: `bgp` (substring), `//bgp` (named bgp at any depth),
     `/native/router/bgp` (absolute), `router/bgp` (suffix), `/native/*/bgp`
     (wildcard segment).
4. Click the node → **Node detail** shows type, key, config/read-only, must/when,
   module, namespace, XPath, plus the **RFC 7950 reference** for that statement.
5. **📄 View text** opens the raw `.yang` source with line numbers.
6. **ⓘ Icon legend** explains every icon and badge.

### 6c. RESTCONF-YANG — generate and run REST APIs

**Example — OpenAPI for router-ospf, then run a GET**

1. In Explore-YANG select `/native/router/router-ospf`.
2. **⚡ Generate API(s)** → an **OpenAPI 3.0.3** spec for the node *and its whole
   subtree* (~50 resources), grouped View / Add / Replace / Modify / Remove.
   Browse it in Swagger-UI; **⬇ JSON / ⬇ YAML** to download.
3. Or use **API operations** in the detail panel: ➕ the `GET` row → it lands in
   the **RESTCONF-YANG** tab.
4. There: pick device `cat8Kv71`, **Format** `JSON`, mode **HTTPS**, replace any
   `{key}` placeholders, **▶ Run** → status line + pretty-printed body.
   Switch mode to **curl** to see and run the equivalent shell command.

### 6d. NETCONF-YANG — build and run RPCs from the tree

**Example — get counters of every UP Gigabit interface**

1. **Module loader:** set `cat8Kv71-netconf-module`, module
   `Cisco-IOS-XE-interfaces-oper` → **Load module → tree**.
2. In the tree, under `interfaces/interface`:
   - `name` (the key) → leave empty for *all entries*, or enter
     `starts-with(name,"Gigabit")`
   - `admin-status` → `if-state-up` (dropdown)
   - `oper-status` → `if-oper-state-ready` (dropdown)
   - tick `statistics/in-octets` and `statistics/out-octets`
3. **Operation:** `get`, **Filter type:** `xpath`, **XPath style:** `no prefix`,
   **compare with:** `or`
4. **Build RPC** →

```xml
<rpc xmlns="urn:ietf:params:xml:ns:netconf:base:1.0" message-id="101">
  <get>
    <filter type="xpath" select='/interfaces/interface[admin-status="if-state-up" and oper-status="if-oper-state-ready"]'/>
  </get>
</rpc>
```

5. **▶ Run RPC** → the reply renders as a **collapsible XML tree**: fold each
   element, set the depth, search with prev/next, copy any single subtree.
   Repeated siblings (`<interface>`) are colour-coded so entries are easy to tell
   apart.
6. **📋 Copy XPath** copies just the expression, XML-unescaped — paste it straight
   into the XPath module or your Python.
7. **Filter / extract from the device reply** runs real XPath 1.0 against the
   reply, client-side, or extracts a table.

Switch **Filter type** to `subtree` for a classic skeleton filter; choose
`edit-config` to build a `<config>` payload from the values you typed (read-only
nodes are refused, as they should be).

---

## 7. AI Chat *(optional — Path B install)*

Agentic assistant with tool access to the same transports, plus RAG over the
`rag-corpus/`.

**Example**

> "Show me which interfaces on cat8Kv71 are down, then explain what `must` means
> in the BGP model."

The agent picks the transport, runs the query, and cites the RAG corpus for the
YANG question. Destructive operations require explicit approval.

If AI Chat is greyed out, you installed Path A — see INSTALL.md §0.

---

## 8. Docs

The in-app documentation viewer (this file and the install guide).

---

## 9. Certificates *(v1.49.0)*

Build a private CA and issue server / client certificates, step by step, with
the equivalent `.sh` / `.py` for learning. Left nav → **Security → 🔐 Certificates**.

| Step | What happens | openssl |
|---|---|---|
| 1 CA | Create new, use existing, or import (.crt + .key) | `openssl req -x509 ... -config CA.conf` |
| 2 Config | Profile (server / client / mTLS), key type, DN, SANs | writes `server.conf` |
| 3 Key + CSR | Private key + signing request | `openssl req -newkey ... -config server.conf` |
| 4 Sign | The CA signs the CSR | `openssl x509 -req ... -extensions v3_ext` |
| 5 Verify | Chain to CA, key ↔ cert match, SAN / EKU / dates | `openssl verify -CAfile` |
| 6 Files | fullchain.pem, password-protected .p12, view / download / delete | `openssl pkcs12 -export` |

- **Key types:** RSA 2048/3072/4096, ECDSA P-256/P-384/P-521, Ed25519.
  P-521 is rejected by Chrome for TLS; Ed25519 certs are not accepted by browsers (fine for mTLS / lab).
- **`</> Export code`** opens the code panel: `CA.conf`, `server.conf`, `.sh`, `.py`.
  The `.sh` is built from the same argv the app runs — what you export is exactly what executed.
- **Two conf sections, on purpose:** `[req_ext]` goes into the CSR; `[v3_ext]` is added when the
  CA signs. `authorityKeyIdentifier` can't be in the CSR — no issuer exists yet.
- **SANs are what browsers check,** not CN. IPs go in `IP.x` entries only. URL paths (`/lab`) are never part of a certificate.
- **Safety:** CA private keys never leave the server (download returns 403); all keys are `chmod 600`;
  existing files are never overwritten unless you tick *overwrite*. Import checks the cert is a CA and the key matches.
- **Files:** `~/.hitech_automation_ai/pki/` (survives upgrades, like the rest of the state).
- Requires the `openssl` binary on the host (present on Ubuntu; added to the Docker image in v1.49.0).

## 10. Ansible *(v1.50.0)*

Projects, roles, playbooks, inventories, vars, templates — create, edit and run
them from the browser, or type `ansible*` commands in the CLI tab.
Left nav → **Config Mgmt → 🅰 Ansible**.

**First use:** the status line shows *Ansible not installed* → click **⚙ Install / repair**.
It creates the separate `.vansible` venv (next to the app's `.venv`, on system
`/usr/bin/python3.13`), installs `ansible-core 2.22.1`, and installs the collections
`cisco.ios`, `cisco.nxos`, `cisco.aci`, `ansible.netcommon`, `ansible.utils` together.
Output streams live; takes a few minutes. Re-click any time to repair / update.

| Area | What you get |
|---|---|
| Project tree | ＋ Project / File / Folder / Role, ⬆ Upload (keys, templates…), 🗑 delete. Roles (🧩) are detected automatically. Click a folder to target it. |
| Editor | Any text file; Tab = 2 spaces; **Ctrl+S** saves; unsaved changes are flagged. |
| ▶ Run (form) | playbook + inventory (a project file, or **⚙ from hiTech devices**), tag chips (click = `--tags`, click again = `--skip-tags`), `--limit`, `--check`, `--diff`, `-v…-vvvv`, extra vars (YAML), env vars for `lookup('env', …)`; Syntax check / List tasks / List hosts; live command preview + copy. |
| ⌘ CLI | `ansible`, `ansible-playbook`, `ansible-galaxy`, `ansible-inventory`, `ansible-doc`, `ansible-vault`, `ansible-config` — run in the project folder. ↑/↓ history. No pipes / `;` / `&&` (not a shell). |
| Output | live stream, colour-coded, **■ Stop**, PLAY RECAP table. |

- **Runs start in the project folder**, so relative paths (`admin.key`, `config.yml`, `templates/…`) behave exactly like at the terminal.
- **Real runs ask for confirmation** (anything without `--check`, except debug-only tags). Every run and CLI command is audited; env values and passwords are never logged.
- **⚙ from hiTech devices** builds a temporary inventory from `devices.yaml`
  (`iosxe` → `network_cli` + `cisco.ios.ios`, `nxos` → `network_cli` + `cisco.nxos.nxos`, `apic` → `local`),
  written `chmod 600` and deleted after the run.
- **Collections:** the app's own set (`~/.hitech_automation_ai/ansible/collections`) is searched first, then your `~/.ansible/collections`.
- **Module note:** `nxos_static_route` was removed from cisco.nxos in v4.0.0 (2022) — use `cisco.nxos.nxos_static_routes`.
- **Scope:** the CLI allowlist makes intent explicit, but Ansible itself can run commands on localhost (`shell`/`command` modules). This is a lab tool running as your user, not a sandbox.
- Files: `~/.hitech_automation_ai/ansible/projects/<project>/` (survive upgrades).

## 11. Terraform *(v1.53.0)*

ACI with Terraform, at the CCIE Automation v1.1 exam versions: **Terraform 1.13.3** and the
**CiscoDevNet/aci 2.17.0** provider. Left nav → **Config Mgmt → 🟪 Terraform**.

**First use (installed app):** the status line shows *Terraform not installed* → click
**⚙ Install / repair**. It downloads Terraform 1.13.3 (releases.hashicorp.com) and the aci 2.17.0
provider (GitHub), checks both against their published SHA256SUMS and puts them in
`<software_ai>/.vterraform/` — `bin/terraform`, a provider mirror and a `terraformrc` that makes
Terraform take providers **only** from that mirror. A `terraform` already on your PATH is used if
`.vterraform` is missing (the status shows its version in amber if it is not 1.13.3).

| Area | What you get |
|---|---|
| Project tree | ＋ Project (optionally with the ACI example: `main.tf`, `variables.tf`, `outputs.tf`, `terraform.tfvars`), ＋ File / Folder, ⬆ Upload, 🗑 delete (with nothing selected: the whole project). `terraform.tfstate` and `.terraform.lock.hcl` appear after runs. |
| Editor | Tab = 2 spaces, **Ctrl+S** saves, unsaved changes flagged. |
| ▶ Actions | init · fmt · validate · **plan** · **apply** · **destroy** · output · show · state list · providers · version; optional `-target` (comma-separated) and `-var-file`; env vars (`TF_VAR_<name>`, `TF_LOG`). apply / destroy ask first and run with `-auto-approve`. |
| ⌘ CLI | `terraform <subcommand>` only (init, validate, plan, apply, destroy, fmt, output, show, state, providers, graph, import, refresh, taint, workspace, test, version). No pipes / `;` / `&&`; no `-chdir`, `-plugin-dir`, `-state*`, `-backup`; `-out` / `-var-file` must stay inside the project. ↑/↓ history. |
| Output | live, colour-coded (`+` create, `~` update, `-` destroy, errors red), **■ Stop**. |

- Commands that need providers run `terraform init` first, so you never have to remember it.
- One run per project at a time (two runs on one state file would corrupt it).
- **■ Stop** sends Ctrl-C and gives Terraform 30 s to finish and save its state before killing it.
- The example uses `var.apic_url` (default `https://192.168.89.95`), `var.apic_username`, `var.apic_password` (in `terraform.tfvars`).
- Files: `~/.hitech_automation_ai/terraform/projects/<project>/` (survive upgrades).

**Public site (software-automation.hitech007.ai):** runs on the runner like Ansible.
`var.apic_url` is set to **your** running APIC for every run (`TF_VAR_apic_url`), so use
`url = var.apic_url` in the provider — a fixed `https://192.168.89.95` does not reach your lab
there. apply / destroy cannot be stopped there (the state would be lost); workspaces are not kept
between runs; state files over 5 MB are refused.

## Where state lives

```
~/.hitech_automation_ai/
├── devices.yaml     ← inventory (never touched by a zip upgrade)
├── secrets.yaml     ← optional password store
├── audit.log        ← every executed operation
├── yang/
│   ├── repos/       ← downloaded .yang files
│   ├── sets.json    ← module sets
│   └── apis.json    ← collected API operations
├── collections/     ← RESTCONF collections
└── xpath/           ← saved XPath queries
```

---

## Cisco Modeling Labs in the AI agent (v1.51.0)

The agent can work with a **Cisco Modeling Labs** server through
[cml-mcp](https://pypi.org/project/cml-mcp): list labs and nodes, read consoles, run `show`
commands on nodes, start/stop nodes and links, capture packets.

1. Install **uv** (it runs cml-mcp with its own Python 3.12): `curl -LsSf https://astral.sh/uv/install.sh | sh`
2. Create `~/.hitech_automation_ai/cml_mcp.yaml`:
   ```yaml
   enabled: true
   cml_url: https://192.168.89.100      # your CML
   username: admin
   verify_ssl: false                    # CML ships a self-signed certificate
   # password: prefer the environment: CML_PASSWORD=...
   # For `show` commands on nodes (pyATS) also set PYATS_USERNAME / PYATS_PASSWORD.
   ```
   Or an already running cml-mcp in HTTP mode: `transport: http` and `http_url: http://127.0.0.1:9000/mcp`.
3. Check: `curl -s localhost:7071/api/cml-mcp/status` → `"connected": true` and the tool list.
   The first start downloads cml-mcp (about a minute).

In the AI chat (agent mode) ask e.g. *"Which nodes in my CML lab are stopped?"* or
*"Run show ip route on cat8Kv71 in CML"*. Anything that changes the lab opens the approval
window first, also delete and wipe. CML users, groups, permissions and licensing are never available to the agent.

## What a question costs (1.91.0)

Choose a model: the green line under it shows the **approximate price** of one question, for example `A$0.02 to A$0.05`. The same
is in the model list, so you can compare. With **Agentic** on, the price is higher, because the AI is called several times and reads
the device answers. When the answer is there, the line under it shows the **final price**. If the AI waits for your approval, you see the
price so far; the final price comes after Approve or Reject. A long chat costs more per question: click **Clear** for a new topic.

## gpt-oss-120b in AI Chat (1.90.0)

Pick **gpt-oss-120b** in the model box. It is an open model that Google runs, the lowest price in the list,
and it uses the same tools and the same approval window as Claude. The questions are processed in the US,
so use it for lab devices only, never for customer configs. For hard tasks pick a Claude model.
Ollama's own copy, if you have one, is called `gpt-oss:120b` (with `:`) and runs on your own machine.

On your own machine, with your own Google account: [gpt-oss-120b.md](gpt-oss-120b.md), step by step.

## The agent in AI Chat (LangGraph)

Tick **🤖 Agentic**. The agent is a LangGraph graph (since 1.93.0 the only one; the older loop is gone).

```
question -> model -> tools -> model ... -> answer
                       |
                a change is proposed
                       v
                 your Approve  ->  apply  ->  check on the device  ->  model -> answer
```

- **A change that waits for Approve is saved.** Reload the page or restart the app: AI Chat shows "A change still waits for your decision"
  with **Open it**. It waits 12 hours, and it can be approved once. Saved in `~/.hitech_automation_ai/agent_paused/`, without the login
  that you typed on the page.
- **The change is checked.** After Approve the app itself reads the device again and compares it with the change. ✅ all of it is there,
  ❌ something is missing (the lines say what), ℹ️ it cannot decide (CLI short forms, defaults, passwords). After ❌ the AI may propose a
  correction, three times at most, and each one waits for your Approve.
- **The transport is kept.** Name RESTCONF, CLI or NETCONF in your question; without a name it is NETCONF. The AI gets only those tools for changes.
- **Whole sections are safe**: the AI cannot delete or replace all interfaces, all of `router`, `vrf` and so on, only one entry of them.
- **Nexus too** (1.92.2): NETCONF, RESTCONF and CLI, tried on nx9K73 with NX-OS 10.4. A CLI change is saved to startup only when you ask for it.
- Needs the package `langgraph` (`pip install -r requirements-ai.txt`). Without it the chat works, but 🤖 Agentic gives an error that says so.

### What it uses: tokens, cost, speed (1.93.0)

**LangGraph uses no tokens.** It is a Python library on your machine that decides which step comes next. The tokens are used by the AI model,
which is called **once for each step**. Every call sends the whole conversation again, with the results of the tools, so a question with 4 steps
uses much more than a normal chat question.

- **While it works:** `Step 2 · 🛠 get_config · 3 s · 🔢 5400 tokens so far · 💰 A$0.02 · ⚡ 41 tokens/s`
- **In the answer, for each step:** tokens in and out, cost, tokens/s, seconds
- **At the end:** all tokens, the cost of the whole question, the average tokens/s and the number of model calls
- Reading the device, Approve, applying and the check afterwards cost nothing: no AI is used for them
- `≈` in front of tokens/s: for Claude and Google it is tokens / time of the whole call. Ollama gives the exact speed
- A model on your own computer (Ollama) is free; its tokens are still counted

## Configure from AI Chat: NETCONF, RESTCONF or CLI (1.89.0)

Say the way in your question; without it NETCONF is used. Every change waits for **Approve**, and only for devices with `read_only: false`.

- *"Configure 172.16.254.71/24 on Gi6 of cat8Kv71 using netmiko"* → `propose_cli_config` (config lines over SSH)
- *"... using restconf"* → `propose_restconf_patch` · *"... using netconf"* → `propose_edit_config`

The change is in the running config only; add *"and save it"* for the startup config. The approval window can be resized at its edges.

## NetBox in AI Chat (source of truth, 1.88.0)

NetBox says how the network **should** be, the device how it **is**. AI Chat (🤖 Agentic) reads both and lists the differences.

1. In 🌐 RESTCONF, Environment `netbox-env`: `netbox` = `http://<netbox>:9400`, `username` and `password`. The API token is made,
   saved and renewed for you (1.88.2). On the public site with a running lab this is filled in already.
   Or your own: NetBox → your name → **API Tokens**, saved as `token` (or `NETBOX_URL` and `NETBOX_TOKEN` in the service's environment).
2. Check: `curl -s localhost:7071/api/netbox-agent/status` → `"connected": true`; the **● NetBox** pill is green.

Ask: *"Does cat8Kv71 match NetBox?"*, *"What should the config of nx9K73 be? Which lines are missing?"*. Nothing in NetBox is
changed from here, and a repair on a device waits for your Approve.

## Git: the hiTech007 content and your own repo

Saved requests and projects come by themselves from the public GitLab group https://gitlab.com/software-ai (one repo per page: `restconf`,
`cml-api`, `netbox-api`, `netconf`, `netmiko` for the CLI page, `xpath`, `python`, `yang`, `ansible`, `terraform`). No account is needed. The page checks when it opens and every
5 minutes.

Click **⎇ Git** on the page and choose:

| Choice | What you get |
|---|---|
| hiTech007 repo | our content, always the newest |
| hiTech007 repo + my own repo | ours, and you push your work to your own repo or to your fork of ours |
| Only my own repo | your repo only; our content that you did not change is taken away |

What you changed is never overwritten: the window shows that a new version is available, and you take it or keep yours. What you deleted stays
deleted; **Bring back** gets it again.

**Your own repo:** type its address and a token (GitLab: scope `api`; GitHub: Contents read and write), or type a GitLab token and click **Fork the
hiTech007 repo for me**. Then tick folders and click **⤒ Push**. Passwords and tokens in saved requests are not pushed.

**Several places, one repo** (home, laptop, website): click **⤓ Pull** to get what you pushed from another place. If you forget, **⤒ Push** sees it
and asks: pull then push, only pull, or cancel. If the same thing was changed in both places, nothing is pushed until you choose **Take the new
versions** or **Keep mine**.

**Files in a repo:** saved requests: one JSON file per top folder (RESTCONF: a Postman v2.1 collection, so Postman and Bruno read it too).
Ansible and Terraform: one top folder per project. YANG: `models/<repository>/*.yang`, `sets/`, `saved/` (your YANG collections), and the lists of
RESTCONF-YANG and NETCONF-YANG.
