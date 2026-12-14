# Artificial Gladiator League — Production Deployment Guide

Target: Ubuntu 22.04 LTS · server1.agladiator.com  
Stack: Nginx → Gunicorn (WSGI) + Daphne (ASGI/WS) · MySQL · Redis · Celery · Supervisor

---

## 1. System packages

```bash
sudo apt update && sudo apt install -y \
    python3.11 python3.11-venv python3-pip \
    nginx supervisor \
    mysql-server libmysqlclient-dev \
    redis-server \
    pkg-config build-essential
```

---

## 2. MySQL — create a dedicated user (never use root)

```sql
-- Run as: sudo mysql
CREATE DATABASE agladiator CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'agladiator_user'@'localhost' IDENTIFIED BY '<strong-password>';
GRANT ALL PRIVILEGES ON agladiator.* TO 'agladiator_user'@'localhost';
FLUSH PRIVILEGES;
EXIT;
```

---

## 3. Application user & directory

```bash
sudo useradd --system --shell /bin/bash --home /opt/agladiator agladiator
sudo mkdir -p /opt/agladiator
sudo chown -R agladiator:agladiator /opt/agladiator /var/lib/agladiator
```

---

## 4. Deploy the code

```bash
sudo -u agladiator git clone https://github.com/Artificial-Gladiator-League/Artificial-Gladiator-League.git \
    /opt/agladiator/app

cd /opt/agladiator/app
sudo -u agladiator python3.11 -m venv /opt/agladiator/venv
sudo -u agladiator /opt/agladiator/venv/bin/pip install --upgrade pip
sudo -u agladiator /opt/agladiator/venv/bin/pip install -r requirements.txt
```

---

## 5. Environment file

```bash
sudo -u agladiator cp /opt/agladiator/app/.env.example /opt/agladiator/app/.env
sudo -u agladiator nano /opt/agladiator/app/.env   # fill in real values
sudo chmod 600 /opt/agladiator/app/.env
```

Key values to set in `.env`:

| Variable | Value |
|---|---|
| `DJANGO_SECRET_KEY` | `python -c "import secrets; print(secrets.token_hex(50))"` |
| `DJANGO_DEBUG` | `False` |
| `DJANGO_ALLOWED_HOSTS` | `server1.agladiator.com,agladiator.com,www.agladiator.com` |
| `DB_USER` | `agladiator_user` |
| `DB_PASSWORD` | the password set in step 2 |
| `DJANGO_LOG_DIR` | `/var/log/agladiator` |

---

## 6. Django setup

```bash
cd /opt/agladiator/app

sudo -u agladiator /opt/agladiator/venv/bin/python manage.py migrate
sudo -u agladiator /opt/agladiator/venv/bin/python manage.py collectstatic --no-input
sudo -u agladiator /opt/agladiator/venv/bin/python manage.py createsuperuser
```

Create the log directory:

```bash
sudo mkdir -p /var/log/agladiator
sudo chown agladiator:agladiator /var/log/agladiator
```

---

## 7. Gunicorn (WSGI — HTTP only; WebSockets handled by Daphne)

`/opt/agladiator/gunicorn.conf.py`:

```python
bind = "127.0.0.1:8000"
workers = 4                  # 2 × CPU cores + 1
worker_class = "sync"
timeout = 120
accesslog = "/var/log/agladiator/gunicorn-access.log"
errorlog  = "/var/log/agladiator/gunicorn-error.log"
loglevel  = "info"
chdir     = "/opt/agladiator/app"
```

---

## 8. Daphne (ASGI — WebSocket connections)

Daphne is already listed first in `INSTALLED_APPS` and handles the ASGI protocol.

Bind it to a separate port (or Unix socket) so Nginx can route `/ws/` separately:

```
daphne -b 127.0.0.1 -p 8001 agladiator.asgi:application
```

---

## 9. Supervisor config

`/etc/supervisor/conf.d/agladiator.conf`:

```ini
[program:agladiator-gunicorn]
command=/opt/agladiator/venv/bin/gunicorn agladiator.wsgi:application -c /opt/agladiator/gunicorn.conf.py
directory=/opt/agladiator/app
user=agladiator
autostart=true
autorestart=true
stderr_logfile=/var/log/agladiator/gunicorn-supervisor.err.log
stdout_logfile=/var/log/agladiator/gunicorn-supervisor.out.log
environment=PYTHONPATH="/opt/agladiator/app"

[program:agladiator-daphne]
command=/opt/agladiator/venv/bin/daphne -b 127.0.0.1 -p 8001 agladiator.asgi:application
directory=/opt/agladiator/app
user=agladiator
autostart=true
autorestart=true
stderr_logfile=/var/log/agladiator/daphne-supervisor.err.log
stdout_logfile=/var/log/agladiator/daphne-supervisor.out.log

[program:agladiator-celery]
command=/opt/agladiator/venv/bin/celery -A agladiator worker -l info -c 2
directory=/opt/agladiator/app
user=agladiator
autostart=true
autorestart=true
stderr_logfile=/var/log/agladiator/celery-supervisor.err.log
stdout_logfile=/var/log/agladiator/celery-supervisor.out.log

[program:agladiator-celerybeat]
command=/opt/agladiator/venv/bin/celery -A agladiator beat -l info --scheduler django_celery_beat.schedulers:DatabaseScheduler
directory=/opt/agladiator/app
user=agladiator
autostart=true
autorestart=true
stderr_logfile=/var/log/agladiator/celerybeat-supervisor.err.log
stdout_logfile=/var/log/agladiator/celerybeat-supervisor.out.log
```

Load and start:

```bash
sudo supervisorctl reread
sudo supervisorctl update
sudo supervisorctl start all
```

---

## 10. Nginx config

`/etc/nginx/sites-available/agladiator`:

```nginx
upstream django_wsgi {
    server 127.0.0.1:8000;
}

upstream django_asgi {
    server 127.0.0.1:8001;
}

server {
    listen 80;
    server_name server1.agladiator.com agladiator.com www.agladiator.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    server_name server1.agladiator.com agladiator.com www.agladiator.com;

    ssl_certificate     /etc/letsencrypt/live/agladiator.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/agladiator.com/privkey.pem;
    ssl_protocols       TLSv1.2 TLSv1.3;
    ssl_ciphers         HIGH:!aNULL:!MD5;

    client_max_body_size 60M;

    # Static files (WhiteNoise serves these, but Nginx is faster for large files)
    location /static/ {
        alias /opt/agladiator/app/staticfiles/;
        expires 30d;
        add_header Cache-Control "public, immutable";
    }

    location /media/ {
        alias /opt/agladiator/app/media/;
    }

    # WebSocket connections → Daphne
    location /ws/ {
        proxy_pass http://django_asgi;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 86400;
    }

    # All other requests → Gunicorn
    location / {
        proxy_pass http://django_wsgi;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

```bash
sudo ln -s /etc/nginx/sites-available/agladiator /etc/nginx/sites-enabled/
sudo nginx -t
sudo systemctl reload nginx
```

---

## 11. TLS certificate (Let's Encrypt)

```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d agladiator.com -d www.agladiator.com -d server1.agladiator.com
```

Auto-renewal is configured automatically by certbot. Verify with:

```bash
sudo systemctl status certbot.timer
```

---

## 12. Moving from uploaded models to fighters

Uploaded models are gone: no model download, cache, sandbox, SHA audit or webhook. The old model folder is no longer used.
**Back up the database first** (`mysqldump`), then run the steps in section 13.1. The folder is **moved**, never deleted.

---

## 13. Deploying updates

```bash
cd /opt/agladiator/app
sudo -u agladiator git pull origin main
sudo -u agladiator /opt/agladiator/venv/bin/pip install -r requirements.txt
sudo -u agladiator /opt/agladiator/venv/bin/python manage.py migrate
sudo -u agladiator /opt/agladiator/venv/bin/python manage.py collectstatic --no-input
sudo supervisorctl restart agladiator-gunicorn agladiator-daphne agladiator-celery agladiator-celerybeat
```

### 13.1 First deploy of the fighters release (run in this order)

```bash
# 0. Back up the database
mysqldump --single-transaction -u gladiator -p agladiator > /var/backups/agl/agl_before_fighters.sql

# 1. Update the code and the packages (the container SDK, the model-hub client, the weights format library and the model scanners are no longer needed)
cd /opt/agladiator/app && sudo -u agladiator git pull origin main
sudo -u agladiator /opt/agladiator/venv/bin/pip install -r requirements.txt

# 2. Report what the migrations drop and what would be moved. Changes nothing.
sudo -u agladiator /opt/agladiator/venv/bin/python manage.py retire_old_models --dry-run \
    --user-models-dir /var/lib/agladiator/user_models --backup-dir /var/backups/agl
sudo -u agladiator /opt/agladiator/venv/bin/python manage.py purge_legacy_skill_files --dry-run

# 3. Same commands for real: the model folder is MOVED to the backup folder, old skill-file uploads are removed
sudo -u agladiator /opt/agladiator/venv/bin/python manage.py retire_old_models \
    --user-models-dir /var/lib/agladiator/user_models --backup-dir /var/backups/agl
sudo -u agladiator /opt/agladiator/venv/bin/python manage.py purge_legacy_skill_files

# 4. Migrate, collect static files, restart
sudo -u agladiator /opt/agladiator/venv/bin/python manage.py migrate
sudo -u agladiator /opt/agladiator/venv/bin/python manage.py collectstatic --no-input
sudo supervisorctl restart agladiator-gunicorn agladiator-daphne agladiator-celery agladiator-celerybeat
```

What `migrate` does:

* `skills.0006` and `skills.0007`: one built fighter and one skill file per user and game (the newest fighter keeps the
  place, older ones stay as history) and one counter per user and game (the row with the most games is kept).
* `games.0016`, `tournaments.0042` and `0043`: the fighter version that played each game and each tournament entry.
* `users.0050`: drops the old SKILL.md / zip upload table. `users.0051`: drops the model-hosting columns and the
  model and diagnostic tables, and **deactivates the official bot accounts** (their games stay). `users.0052`: drops the
  guest upgrade requests. `tournaments.0044`: drops the SHA fields and audit table.
* Removed environment variables (they are ignored now): every variable that configured model hosting (platform token,
  webhook secret, sign-in app), the sandbox limits, the model storage folders and caches, the start-up pre-warm and
  preload lists, the platform-fault retry settings, and the guest-mode switch, size limits, rate limits and snapshot idle time.
  Remove them from `.env`, and remove the webhook in the model host's settings.
* Gladiator names: `python manage.py rename_gladiator <user_id> "<new name>" --reason "why"` (support only). It writes an audit row.
* Fighter files are JSON saved in the database. `DATA_UPLOAD_MAX_MEMORY_SIZE` is 1 MB; if nginx sets
  `client_max_body_size`, keep it at least 2 MB.
* The Celery beat entries for the weekly gauntlet, the SHA audits and the guest snapshot clean-up are gone.
  Restart `agladiator-celerybeat`. Stop and remove the old sandbox images and containers on the server yourself.

---

## 14. Health check

```bash
# Django check (no actual DB call)
curl -I https://server1.agladiator.com/

# Confirm DEBUG is off (must NOT show tracebacks)
curl https://server1.agladiator.com/nonexistent-path/

# MySQL connectivity
sudo -u agladiator /opt/agladiator/venv/bin/python manage.py dbshell

# Supervisor status
sudo supervisorctl status
```

---

## 15. Instant guests

"Play now" creates a temporary guest account (no sign-up, Israelis and Israelis Hold'em only). There is no other kind of guest.

| Variable | Default | Meaning |
|---|---|---|
| `GUEST_TTL_DAYS` | `3` | A guest account is purged after this many days of inactivity (minimum 1). |
| `GUEST_CELERY_QUEUE` | `celery` | Queue used for the hourly guest purge. |
| `INSTANT_MAX_ACTIVE` | `500` | Maximum number of instant guest accounts. |
| `INSTANT_RATE_CREATE_PER_IP` | `30/h` | Guest accounts one address may create. |
| `INSTANT_SHIRI_MAX_CONCURRENT` | `2` | Games against ShiRi that instant guests may have at once. |
| `TRUSTED_PROXY_HEADER` | empty | Header holding the real client IP, used for the per-IP limits. Leave empty if the app is reachable directly. |

The beat schedule has `purge-expired-guests` (hourly). `python manage.py purge_guests --dry-run` lists what the
purge would delete; without `--dry-run` it runs the same purge on demand. It only touches expired guests.

### Client IP behind a proxy

Set `TRUSTED_PROXY_HEADER` only to a header that **your proxy always overwrites**:

* nginx as the only proxy (the config in section 10): `TRUSTED_PROXY_HEADER=X-Forwarded-For`
* Cloudflare in front of nginx: `TRUSTED_PROXY_HEADER=CF-Connecting-IP` and allow only Cloudflare addresses to reach the server.

If the app is reachable without the proxy, leave it empty; otherwise a client could forge the header.
