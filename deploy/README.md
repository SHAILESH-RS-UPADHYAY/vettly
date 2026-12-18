# Vettly on the Oracle server

https://vettly.80-225-226-224.sslip.io goes to Caddy, then to uvicorn on 127.0.0.1:8001, which pm2 keeps running.
The database is Postgres outside this server. Other apps run on the same machine, so use only the commands below.

## First setup

1. Check there is room and that port 8001 is free:
   ```bash
   free -h; df -h /; ss -ltn | grep 8001
   ```
2. Get the code and its packages (needs `python3-venv`):
   ```bash
   git clone https://github.com/SHAILESH-RS-UPADHYAY/vettly.git ~/apps/vettly
   cd ~/apps/vettly
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```
3. Create the settings file and fill it in:
   ```bash
   cp .env.production.example .env.production
   chmod 600 .env.production
   nano .env.production
   ```
4. Start the app and check it answers `{"ok":true}`:
   ```bash
   pm2 start deploy/ecosystem.config.cjs
   curl http://127.0.0.1:8001/healthz
   pm2 save
   ```
5. Add the site to Caddy. Reload only if validate passes:
   ```bash
   sudo cp deploy/Caddyfile.vettly /etc/caddy/vettly.caddy
   sudo cp /etc/caddy/Caddyfile /etc/caddy/Caddyfile.before-vettly
   echo 'import /etc/caddy/vettly.caddy' | sudo tee -a /etc/caddy/Caddyfile
   sudo caddy validate --config /etc/caddy/Caddyfile
   sudo systemctl reload caddy
   ```
6. Check the certificate and headers:
   ```bash
   curl -I https://vettly.80-225-226-224.sslip.io
   ```

## Update

```bash
bash ~/apps/vettly/deploy/deploy.sh
```

The app is down for a few seconds while it restarts. If `Caddyfile.vettly` changed, copy it again, validate and reload.

## Roll back

To an older version: `git checkout <commit>` in `~/apps/vettly`, then `pm2 reload vettly`. Run `git checkout main` before the next update.

To take Vettly off the server:

1. `pm2 delete vettly`, then `pm2 save`
2. Remove the `import /etc/caddy/vettly.caddy` line from `/etc/caddy/Caddyfile`
3. `sudo caddy validate --config /etc/caddy/Caddyfile`, and only if it passes, `sudo systemctl reload caddy`

The database and the Vercel project are not touched by any of this.
