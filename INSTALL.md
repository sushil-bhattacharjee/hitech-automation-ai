# hiTech Automation AI — Installation Guide

FastAPI-based network automation platform (NETCONF / RESTCONF / CLI / XPath /
YANG Explorer, optional agentic AI + RAG). Serves on **port 7071**.

---

## 0. Choose ONE installation method

| | Method A — systemd | Method B — Docker Compose |
|---|---|---|
| Runs as | your user's Python venv + systemd user service | container (host networking) |
| Best for | the main lab VM, development | test laptops, quick evaluation, clean removal |
| Prereqs | python3-venv (or uv) | docker.io + docker-compose-v2 |
| Update | git pull → pip install → restart service | git pull → compose up -d --build |

**Pick one. Never run both on the same machine** — they fight over port 7071.
Switching later is fine: fully stop/disable one before starting the other.

Both methods share the same state directory on the host:
`~/.hitech_automation_ai/` (devices.yaml, RAG index, saved state). It survives
updates, reinstalls, and method switches.

---

## 1. Common first steps (both methods)

```bash
git clone https://github.com/sushil-bhattacharjee/hitech-automation-ai.git ~/hitech-automation-ai
cd ~/hitech-automation-ai
mkdir -p ~/.hitech_automation_ai
```

Make this folder **as yourself, never with `sudo`**. If it already exists, check it is yours (third column =
your user name, not `root`):

```bash
ls -ld ~/.hitech_automation_ai
```

If it says `root`, give it back (otherwise you cannot open or edit devices.yaml: `EACCES: permission denied`):

```bash
sudo chown -R $USER:$USER ~/.hitech_automation_ai
```

Open the inventory with an editor, for example `code ~/.hitech_automation_ai/devices.yaml` or
`nano ~/.hitech_automation_ai/devices.yaml`. Typing the path on its own tries to *run* the file and answers
`Permission denied`.

Create the device inventory now or later — the app starts fine without it:
`~/.hitech_automation_ai/devices.yaml`. **One format only** (flat *or* pyATS
testbed — the loader auto-detects; they cannot be mixed in one file). See
operation.md §7. Quick flat example with literal lab credentials:

```yaml
devices:
  - name: cat8Kv71
    host: 192.168.89.71
    port_netconf: 830
    port_ssh: 22
    username: expert
    password: 1234QWer!
    device_type: cisco-iosxe
    read_only: false
    default: true          # exactly ONE device may be default
```

Edits to this file never need an app restart: save it, then refresh the browser (or click ↻ Reload in the
Devices panel). Under Docker too: the container reads the file straight from `~/.hitech_automation_ai`.
Exceptions: `secrets.yaml` is re-read only by ↻ Reload; passwords given as environment variables
(`env_file:` / `EnvironmentFile=`) need `docker compose restart` or `systemctl --user restart hitech_automation_ai`.

### 1.1 Or add devices in the browser (no editing)

The app can write `devices.yaml` for you:

1. Open the app (`http://localhost:7071`) and click **🖧 Devices**, the first item in the left menu
   (since 1.77.0; the same list is also in **Chat with AI**, under the status line).
2. Click **+ Add** and fill in the form:

| Field | What to put |
|---|---|
| Name | a short name you will pick later, e.g. `cat8Kv71` (unique) |
| Host | the device's IP, e.g. `192.168.89.71` (or `$env:VAR`) |
| Username | the device login, e.g. `expert` |
| Password | plain text, or `$secret:NAME` (from secrets.yaml) or `$env:NAME` |
| Device type | `cisco-iosxe`, `cisco-nxos`, … |
| NETCONF / SSH / RESTCONF port | 830 / 22 / 443 unless your device uses others |
| read_only | **true** = the app only reads from it; set **false** to let it push configuration |
| default | **true** for the device chosen first (only one) |

3. **Save**. The device appears in the Devices list (✎ edits it, ✕ removes it) and in every **select device**
   list; refresh the page if a list was already open.

What the form saves goes into the same `~/.hitech_automation_ai/devices.yaml`, so both ways can be mixed.
If **+ Add** fails with a permission error, the folder belongs to root: see the `chown` line above.

### 1.2 The device list is empty? Check what the app sees

```bash
cat ~/.hitech_automation_ai/devices.yaml          # must have an active `devices:` list, not only # comments
curl -s localhost:7071/api/devices                 # what the app loaded (or the reason it could not)
```

Under Docker, also check the container reads **your** folder (not /root):

```bash
docker inspect hitech_automation_ai --format '{{range .Mounts}}{{.Source}}{{"\n"}}{{end}}'
# must print /home/<you>/.hitech_automation_ai
```

If it prints `/root/...`, start it again without sudo: `cd ~/hitech-automation-ai/docker && docker compose down && docker compose up -d`.
YAML spacing matters: two spaces before `- name:`, four before the other keys.

### 1.3 Connect VPN — a Cisco DevNet reservable sandbox (1.78.0)

Reserve a sandbox at developer.cisco.com (up to 8 hours). The reservation e-mail gives a **VPN server**
(`devnetsandbox-…-reservation.cisco.com:<port>`), a **username** and a **password**.

1. Left menu → **🔒 VPN**: fill in Server, Username, Password → **Connect**. The dot in the menu turns green.
2. **🖧 Devices** → **+ Add** each sandbox device with its address from the e-mail (e.g. `10.10.20.48`) and its login.
3. RESTCONF requests to those addresses now go through your VPN. **Disconnect** when you are done.

It uses `openconnect` and `ocproxy` (in the Docker image since 1.78.0). With Method A install them once:
`sudo apt install openconnect ocproxy`. No root rights, no extra `docker run` options: the VPN is not a network
interface, only the app's own requests use it. The password is used to connect and is never saved.
If the page says the server's certificate is not trusted, copy the `pin-sha256:…` from **VPN log** into
**Server certificate** (only for a server you trust).

---

## 2. Method A — systemd user service

### 2.1 Python + venv

Ubuntu ships python3 without venv support; install it first (version must
match your python3 — 24.04 = 3.12):

```bash
sudo apt update
sudo apt install python3.12-venv        # 22.04: python3.10-venv
cd ~/hitech-automation-ai
python3 -m venv .softai
source .softai/bin/activate
```

Alternative without apt/sudo — uv (also faster):

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
cd ~/hitech-automation-ai
uv venv .softai && source .softai/bin/activate
```

If a venv creation ever fails half-way, `rm -rf .softai` before retrying.

### 2.2 Install packages

```bash
pip install -r build/requirements.txt            # core (device tools, YANG)
pip install -r build/requirements-ai.txt         # OPTIONAL: AI/RAG (chromadb, anthropic)
```

(uv users: `uv pip install -r ...`.) The app starts and serves every route
without the AI extras; AI panels simply report the missing packages.

### 2.3 First run (foreground — verify before daemonizing)

```bash
cd ~/hitech-automation-ai/build
../.softai/bin/python -m uvicorn main:app --host 0.0.0.0 --port 7071
```

Browse to `http://<host>:7071`. Ctrl+C when satisfied.

### 2.4 Create the service

`~/.config/systemd/user/hitech_automation_ai.service`:

```ini
[Unit]
Description=hiTech Automation AI
After=network-online.target

[Service]
WorkingDirectory=%h/hitech-automation-ai/build
ExecStart=%h/hitech-automation-ai/.softai/bin/python -m uvicorn main:app --host 0.0.0.0 --port 7071
Restart=on-failure
RestartSec=3
# credentials as env vars? put them in a chmod-600 file and uncomment:
# EnvironmentFile=%h/.hitech_automation_ai/secrets.env

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now hitech_automation_ai
systemctl --user status hitech_automation_ai
loginctl enable-linger $USER        # keep it running after logout / at boot
```

Note on env-var credentials (`$env:VAR` in devices.yaml): exporting in
.bashrc does NOT reach the service — only `EnvironmentFile=` (above) does.
After editing it: `systemctl --user daemon-reload && systemctl --user restart
hitech_automation_ai`.

### 2.5 Update after git pull

```bash
cd ~/hitech-automation-ai
git pull
source .softai/bin/activate
pip install -r build/requirements.txt            # picks up dependency changes
pip install -r build/requirements-ai.txt         # only if you use the AI extras
systemctl --user restart hitech_automation_ai
systemctl --user status hitech_automation_ai     # confirm "active (running)"
```

State and devices.yaml are untouched by updates.

### 2.6 Uninstall (Method A)

```bash
systemctl --user disable --now hitech_automation_ai
rm ~/.config/systemd/user/hitech_automation_ai.service
systemctl --user daemon-reload
rm -rf ~/hitech-automation-ai                    # includes the .softai venv
rm -rf ~/.hitech_automation_ai                   # ONLY if you want state gone too
```

---

## 3. Method B — Docker Compose

### 3.1 Install Docker (once per machine)

```bash
sudo apt update                                  # REQUIRED first — stale index = 404s
sudo apt install docker.io docker-compose-v2
sudo usermod -aG docker $USER
```

`usermod` adds you to the `docker` group, but Linux reads your groups only when you log in, so the
terminal you are in still answers `permission denied ... docker.sock`. Two ways to make it active:

- **Now, in this terminal only:** `newgrp docker` (starts a shell that has the group).
- **For good:** log out and back in. On **WSL**, in Windows PowerShell: `wsl --shutdown`, then open Ubuntu again.

Verify (must print an empty table, no permission error):

```bash
docker ps
```

**Docker Desktop on Windows** instead of docker.io in Ubuntu: Docker Desktop → Settings → Resources →
**WSL integration** → turn on your Ubuntu → Apply & restart. Then `docker ps` in Ubuntu.

### 3.1a Company network that inspects HTTPS (Netskope, Zscaler …)

If the build stops at `pip install` with `CERTIFICATE_VERIFY_FAILED ... self-signed
certificate in certificate chain`, your network shows its own certificate for every HTTPS
site. Check, on the host:

```bash
openssl s_client -connect pypi.org:443 </dev/null 2>/dev/null | grep -m1 "i:"
ls /usr/local/share/ca-certificates/
```

An issuer like `goskope.com` / `Zscaler` / your company name confirms it. Copy the company
root certificate (the `.crt` IT installed on your PC) into `docker/extra-ca/`, then build as
in 3.2:

```bash
cp /usr/local/share/ca-certificates/<company-root>.crt ~/hitech-automation-ai/docker/extra-ca/
```

The image then trusts it for the build (apt, pip, Ansible Galaxy, Terraform, git) and for the
running app. Your `.crt` is never committed, so `git pull` keeps it.

### 3.2 Build and start

```bash
cd ~/hitech-automation-ai/docker
docker compose up -d --build                     # with AI Chat: WITH_AI=1 docker compose up -d --build
docker compose ps                                # STATUS should be "Up"
```

**Never `sudo docker compose up`.** Under sudo, `~` in the bind mount
resolves to **/root**, the container mounts /root/.hitech_automation_ai, and
your devices.yaml is silently invisible. If you already did: `docker compose
down && docker compose up -d` *without* sudo. Verify the mount:

```bash
docker inspect hitech_automation_ai --format '{{json .Mounts}}'
# Source must be /home/<you>/.hitech_automation_ai
```

The container uses host networking — it reaches the lab subnet exactly like
the host does, and the UI is at `http://<host>:7071`.

### 3.3 Update after git pull

```bash
cd ~/hitech-automation-ai
git pull
cd docker
docker compose up -d --build       # rebuilds image, recreates container
docker compose ps                  # confirm Up
docker image prune -f              # optional: drop superseded image layers
```

State and devices.yaml live on the host — untouched by rebuilds.

### 3.4 Logs / restart / stop

```bash
docker compose logs -f             # live logs
docker compose restart             # restart without rebuild
docker compose down                # stop and remove the container
```

### 3.5 Uninstall (Method B)

```bash
cd ~/hitech-automation-ai/docker
docker compose down --rmi all
rm -rf ~/hitech-automation-ai
rm -rf ~/.hitech_automation_ai                   # ONLY if you want state gone too
```

---

**gpt-oss-120b in AI Chat** with your own Google account: [gpt-oss-120b.md](gpt-oss-120b.md).

---

## 4. Troubleshooting

| Symptom | Cause → fix |
|---|---|
| `venv ... ensurepip is not available` | `sudo apt install python3.12-venv`, then `rm -rf .softai` and recreate (or use uv) |
| apt install 404 Not Found | stale package index → `sudo apt update`, retry |
| `usermod: group 'docker' does not exist` | docker.io install failed earlier — fix apt, reinstall, re-run usermod |
| `permission denied ... docker.sock` | not in the `docker` group yet, or not active in this session → `sudo usermod -aG docker $USER`, then `newgrp docker` now; for good: log out/in (WSL: `wsl --shutdown` in PowerShell) — §3.1 |
| `EACCES: permission denied, open '…/.hitech_automation_ai/devices.yaml'` (VS Code) or `Permission denied` editing it | the folder is owned by root (made with sudo, or by a container) → `sudo chown -R $USER:$USER ~/.hitech_automation_ai` — §1 |
| `bash: …/devices.yaml: Permission denied` after typing the path | the path alone tries to run the file → open it: `code ~/.hitech_automation_ai/devices.yaml` |
| **select device** list empty | no active entries in devices.yaml, or a YAML spacing error → §1.2 (`cat` the file, `curl -s localhost:7071/api/devices`), or add devices in the browser (§1.1) |
| Devices panel empty | devices.yaml in the wrong place — must be `~/.hitech_automation_ai/devices.yaml` (leading dot, underscores), NOT the repo dir; then ↻ Reload |
| Devices empty under Docker despite correct file | container created with sudo → mount Source is /root/... → `docker compose down && docker compose up -d` without sudo |
| devices.yaml rejected / odd behavior | mixed flat + pyATS formats, duplicate `name:` values, or multiple `default: true` — one format, unique names, one default |
| Env-var credentials not resolving (systemd) | vars must be in the service env: `EnvironmentFile=` in the unit, then daemon-reload + restart — .bashrc does not apply |
| Env-var credentials not resolving (Docker) | add `env_file:` to the compose service pointing at a chmod-600 file |
| `CERTIFICATE_VERIFY_FAILED ... self-signed certificate in certificate chain` (pip, Docker build) | company network inspects HTTPS → Docker: §3.1a. venv: `pip config set global.cert /etc/ssl/certs/ca-certificates.crt` (the host's list, which has the company root), then pip again |
| `Failed to disable unit ... does not exist` while uninstalling Method A | the service was never created (§2.4 not done) — harmless, carry on with the `rm` lines |
| Port 7071 already in use | the other install method is still running — stop/disable it (see §0) |
| UI up but device connects fail | host cannot reach the lab subnet — `ping 192.168.89.71` first; DUP! ICMP replies from the CML bridge are harmless |
| AI panels report missing packages | intentional — install the AI extras (§2.2) or rebuild with WITH_AI=1 (§3.2) |

## 5. Update quick reference

| Method | Commands |
|---|---|
| systemd | `git pull` → `pip install -r build/requirements.txt` → `systemctl --user restart hitech_automation_ai` |
| Docker | `git pull` → `docker compose up -d --build` (in docker/) |
