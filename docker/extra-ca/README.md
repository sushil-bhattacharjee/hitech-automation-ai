# Extra trusted certificates (company networks)

Some company networks inspect HTTPS (Netskope, Zscaler, Palo Alto …): they show their own
certificate for every site, and a clean Docker image does not trust it, so the build stops at
`pip install` with `CERTIFICATE_VERIFY_FAILED ... self-signed certificate in certificate chain`.

Put your company's root certificate here (PEM, file name ending in `.crt`), then build:

```bash
cp /usr/local/share/ca-certificates/<your-company-root>.crt ~/hitech-automation-ai/docker/extra-ca/
cd ~/hitech-automation-ai/docker && docker compose up -d --build
```

The image adds every `*.crt` in this folder to its trusted certificates, for the build (apt, pip,
Ansible Galaxy, Terraform, git) and for the running app. `.crt` files here are never committed
(see `.gitignore`), so `git pull` leaves yours in place. An empty folder changes nothing.
