# Use gpt-oss-120b in AI Chat

gpt-oss-120b is an open AI model. It needs a very large graphics card, so Google runs it for you and you
pay Google for each question. You use **your own Google account**. No API key.

- **Price** (Google, December 2026): USD 0.09 for a million tokens in, USD 0.36 for a million tokens out.
  A question with a few device commands costs less than one US cent.
- **Where it runs**: in the US. Use it for lab devices, never for customer configs.
- On [software-automation.hitech007.ai](https://software-automation.hitech007.ai) it is ready, with nothing to set up.

You need the app installed first ([INSTALL.md](INSTALL.md)), **with the AI packages**.

---

## 1. Google project (once)

1. Open <https://console.cloud.google.com>, sign in and create a project.
2. Turn on billing for it: <https://console.cloud.google.com/billing>
3. Tip: make a budget with an email alert there, for example 5 dollars.
4. Note the **project ID** (not the name), for example `my-lab-123456`.

## 2. Sign in on the computer that runs the app

Install the Google tool (Ubuntu):

```bash
sudo snap install google-cloud-cli --classic
```

Sign in. It prints a link: open it, choose your account, allow it.

```bash
gcloud auth login
```

Sign in once more, this time for the app:

```bash
gcloud auth application-default login
```

Turn on the API, with **your** project ID:

```bash
gcloud services enable aiplatform.googleapis.com --project my-lab-123456
```

Do not use `sudo` for the `gcloud` commands: the sign-in must be saved in your own home folder.

## 3a. App installed with systemd (Method A)

Open the settings of the service:

```bash
systemctl --user edit hitech_automation_ai
```

Add these two lines at the place the file shows you, with your project ID, and save:

```ini
[Service]
Environment=GOOGLE_AI_PROJECT=my-lab-123456
```

Restart the app:

```bash
systemctl --user restart hitech_automation_ai
```

## 3b. App installed with Docker (Method B)

Make a small settings file:

```bash
cd ~/hitech-automation-ai/docker
nano .env
```

Put these lines in it, with your project ID, and save:

```ini
WITH_AI=1
COMPOSE_FILE=docker-compose.yml:google-ai.yml
GOOGLE_AI_PROJECT=my-lab-123456
```

Start it (without `sudo`):

```bash
docker compose up -d --build
```

The container can only read your Google sign-in file, not change it.

## 4. Try it

1. Open `http://localhost:7071` and click **💬 Chat with AI**.
2. In the model box choose **gpt-oss-120b**. The label says **CLOUD**.
3. Ask: `Say hi in three words`
4. With **Agentic** on, ask: `Show the interfaces of cat8Kv71 with their IP addresses`
5. Then: `Configure Loopback777 on cat8Kv71 with IP 10.77.77.1/32 using netmiko`.
   A window shows the change. Nothing is sent before you click **Approve**.

## 5. When to use which model

| Task | Model |
|---|---|
| Show commands, compare devices, simple changes | gpt-oss-120b |
| Theory, troubleshooting, writing code | Claude |
| No internet, or private configs | a local model in Ollama |

gpt-oss-120b makes more mistakes when it answers from memory. Ask it to look on the device.

## 6. If it does not work

| You see | Do this |
|---|---|
| gpt-oss-120b is not in the list | `GOOGLE_AI_PROJECT` is not set, or you are not signed in: steps 2 and 3, then restart the app |
| `Google sign-in failed` | `gcloud auth application-default login`, then ask again |
| `403` or `permission` | billing is off, the API is off (step 2), or your account has no rights in the project (roles **Vertex AI User** and **Service Usage Consumer**) |
| It still says the model is not available | open the model's page in Google's Model Garden and click **Enable**: <https://console.cloud.google.com/vertex-ai/publishers/openai/model-garden/gpt-oss-120b-maas> |
| `Google is busy` | wait a minute and send it again |
| Docker: `bind source path does not exist` | step 2, the second sign-in, was not done as this user |

**Stop using it:** remove the line with `GOOGLE_AI_PROJECT` (Docker: also `COMPOSE_FILE`) and restart the app.
To stop all costs: `gcloud services disable aiplatform.googleapis.com --project my-lab-123456`

Ollama's own copy, if you have a computer for it, is called `gpt-oss:120b` (with `:`) and runs at home.
