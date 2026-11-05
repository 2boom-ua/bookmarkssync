<div align="center">  
    <img src="https://github.com/2boom-ua/bookmarkssync-ext/blob/main/icons/icon128.png?raw=true" alt="" width="128" height="128">
</div>

# Bookmarks Sync

Self-hosted server that merges bookmarks from multiple browser profiles
("slots") into one canonical set and keeps every client in sync. Includes a
web UI for status, browsing, search, version history, and rollback, plus a
browser extension for Chrome and Edge (Manifest V3).

---

## Requirements

- Debian 12 or newer (or any distro with Python 3.11+).
- Python 3.11 or newer.
- nginx (for HTTPS reverse proxy).
- A domain name pointing to the server (optional, for HTTPS).
- Root or sudo access for systemd and nginx configuration.

---

## Project layout

```
bookmarks-sync/
├── app.py
├── requirements.txt
├── static/
│   ├── index.html
│   └── favicon.svg
├── bookmarks-sync.service
└── README.md
```

The database file `bookmarks.db` is created automatically next to `app.py`
unless `BM_DB_PATH` is set.

---

## 1. Install system packages

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip nginx
```

If you plan to use HTTPS with Let's Encrypt:

```bash
sudo apt install -y certbot python3-certbot-nginx
```

---

## 2. Create a system user (optional)

Running the service under a dedicated user is safer than `root`.
If you prefer to run it as your own user, skip this step and use that user
in the systemd unit below.

```bash
sudo useradd --system --home /opt/bookmark-sync --shell /usr/sbin/nologin bookmarks
sudo mkdir -p /opt/bookmark-sync
sudo chown bookmarks:bookmarks /opt/bookmark-sync
```

---

## 3. Copy the project

Copy the project files into `/opt/bookmark-sync`:

```bash
sudo rsync -a ./ /opt/bookmark-sync/
sudo chown -R bookmarks:bookmarks /opt/bookmark-sync
```

---

## 4. Create the virtual environment

`venv` isolates the app's dependencies from the system Python.
This is the standard approach for Python projects and is what the systemd
unit expects.

```bash
cd /opt/bookmark-sync
sudo -u bookmarks python3 -m venv venv
sudo -u bookmarks ./venv/bin/pip install --upgrade pip
sudo -u bookmarks ./venv/bin/pip install -r requirements.txt
```

Verify:

```bash
./venv/bin/python -c "import flask, gunicorn; print(flask.__version__)"
```

**Note on moving the project later.** A `venv` stores absolute paths.
If you move the project to a different directory, delete `venv/` and
recreate it with the three commands above. Do not copy `venv/` between
machines.

---

## 5. First run (test manually)

Run gunicorn manually once to confirm the app starts and creates the
database:

```bash
cd /opt/bookmark-sync
sudo -u bookmarks BM_DB_PATH=/opt/bookmark-sync/bookmarks.db \
	./venv/bin/gunicorn --workers 1 --threads 4 --bind 127.0.0.1:8122 app:app
```

In another terminal:

```bash
curl -s http://127.0.0.1:8122/health
# {"status":"ok"}
```

On the first start the log will show:

```
WARNING Initial password 'admin' created, password change required
```

Stop gunicorn with `Ctrl+C` when done.

---

## 6. systemd unit

Create `/etc/systemd/system/bookmarks-sync.service`:

```ini
[Unit]
Description=Bookmarks sync server
After=network.target

[Service]
User=bookmarks
Group=bookmarks
WorkingDirectory=/opt/bookmark-sync
Environment=BM_DB_PATH=/opt/bookmark-sync/bookmarks.db
ExecStart=/opt/bookmark-sync/venv/bin/gunicorn --workers 1 --threads 4 --bind 127.0.0.1:8122 app:app
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
```

If you skipped the dedicated user, replace `User=` / `Group=` with your own
user and adjust `WorkingDirectory` accordingly.

Enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable bookmarks-sync
sudo systemctl start bookmarks-sync
sudo systemctl status bookmarks-sync
```

Logs:

```bash
journalctl -u bookmarks-sync -f
```

---

## 7. nginx reverse proxy

Create `/etc/nginx/sites-available/bookmarks-sync`:

```nginx
server {
	listen 80;
	server_name bookmarks.example.com;

	client_max_body_size 10m;

	location / {
		proxy_pass http://127.0.0.1:8122;
		proxy_set_header X-Forwarded-For $remote_addr;
		proxy_set_header X-Forwarded-Proto $scheme;
		proxy_set_header Host $host;
	}
}
```

Enable:

```bash
sudo ln -s /etc/nginx/sites-available/bookmarks-sync /etc/nginx/sites-enabled/
sudo nginx -t
sudo systemctl reload nginx
```

`$remote_addr` is used instead of `$proxy_add_x_forwarded_for` so a client
cannot spoof its IP to bypass the rate limiter.

---

## 8. HTTPS with Let's Encrypt

If the domain resolves to a public IP:

```bash
sudo certbot --nginx -d bookmarks.example.com
```

Certbot will add the SSL configuration and set up automatic renewal.

If the domain is internal only, use a self-signed certificate or a local CA
instead. Let's Encrypt requires a publicly reachable domain.

---

## 9. First login

Open `https://bookmarks.example.com/` in a browser.

- The initial password is `admin`.
- The server will refuse all API calls until the password is changed.
- The UI shows the password change dialog automatically.

Password rules:

- Minimum 12 characters.
- Must not be `admin`.
- Must differ from the current password.

---

## 10. Forgot the password

If you lose the password, reset it locally:

```bash
cd /opt/bookmark-sync
sudo -u bookmarks BM_DB_PATH=/opt/bookmark-sync/bookmarks.db \
	./venv/bin/python app.py --reset-password
```

This sets the password back to `admin` and re-enables the
"password change required" flag. No restart is needed: the server reads the
hash from the database on every request.

---

## 11. Slots

A **slot** is a server-side channel for one browser profile. The server has
eight slots, `slot1` … `slot8`; the web UI shows them as **Slot 1** …
**Slot 8**.

A slot is **not** a browser name. It does not matter whether the client is
Chrome or Edge; what matters is that each client has its own slot.

### When one slot is enough

- Syncing bookmarks between **different browsers** (for example, Chrome and
  Edge) that have separate accounts and do not sync bookmarks with each
  other.
- Keeping a **backup** of bookmarks on your own server, in addition to the
  cloud sync provided by the browser.
- Keeping a **version history** and being able to roll back to a previous
  state.

In these cases one slot is enough. All clients send their state to the same
slot, and the server merges them into one canonical tree.

### When you need several slots

- Two computers with the **same Chrome account**. Chrome already syncs
  bookmarks between them, so installing the extension on both is
  unnecessary. If you still want to do it, use **different slots**, so the
  server sees them as two independent sources.
- Keeping bookmarks of different profiles (for example, *work* and *home*)
  isolated from each other, so they do not mix in the merged tree.
- Testing: you want to see how each client behaves separately.

### Why two clients must not share one slot

A slot is designed for **one client**. If two clients use the same slot:

- every `/sync` overwrites the slot snapshot with that client's tree;
- the server sees the difference between the two trees as deletions;
- bookmarks that exist on one client but not on the other are **deleted**
  from both;
- the result is chaotic add/remove cycles and lost bookmarks.

If you are about to install the extension on a second computer with the
same Chrome account, ask yourself: **why?** Chrome already syncs
bookmarks. The extension only adds value when you need cross-browser sync,
a server-side backup, or version history.

---

## 12. Browser extension

The extension lives in a separate directory. It is a Manifest V3 extension
that works in Chrome and Edge.

To install it:

1. Open `chrome://extensions` or `edge://extensions`.
2. Enable **Developer mode**.
3. Click **Load unpacked** and choose the extension directory.
4. Open the extension popup and enter:
   - **Server URL** — `https://bookmarks.example.com`
   - **Password** — the one you set above
   - **Slot** — `Slot 1` … `Slot 8`; each client must have its own slot
   - **Sync every** — interval from 5 minutes to 2 hours
   - Enable **Automatic sync**
5. Click **Save**, then **Sync now**.

The extension sends the browser account email (via
`chrome.identity.getProfileUserInfo`) as the slot **comment**. The comment is
shown in the web UI under each slot. If the browser is not signed in, the
comment is empty; this does not affect syncing.

---

## 13. Backup and restore

### Weekly backup with cron

Create `/etc/cron.d/bookmarks-backup`:

```cron
0 1 * * 0 root sqlite3 /opt/bookmark-sync/bookmarks.db ".backup /opt/bookmark-sync/bookmarks.db.bak"
```

Set the correct permissions:

```bash
sudo chown root:root /etc/cron.d/bookmarks-backup
sudo chmod 644 /etc/cron.d/bookmarks-backup
```

Verify the backup is valid:

```bash
sqlite3 /opt/bookmark-sync/bookmarks.db.bak "PRAGMA integrity_check;"
```

Expected output: `ok`.

### Manual backup

Stop the service briefly and copy the file:

```bash
sudo systemctl stop bookmarks-sync
sudo cp /opt/bookmark-sync/bookmarks.db /path/to/backup/bookmarks-$(date +%F).db
sudo systemctl start bookmarks-sync
```

Because the database uses WAL mode, also copy the `-wal` and `-shm` files if
they exist, or use `sqlite3 bookmarks.db ".backup /path/to/backup.db"` while
the service is running.

### Restore

```bash
sudo systemctl stop bookmarks-sync
sudo cp /opt/bookmark-sync/bookmarks.db.bak /opt/bookmark-sync/bookmarks.db
sudo rm -f /opt/bookmark-sync/bookmarks.db-wal /opt/bookmark-sync/bookmarks.db-shm
sudo systemctl start bookmarks-sync
```

Removing `-wal` and `-shm` is required. Otherwise SQLite will try to apply
old transactions to the restored file and may corrupt it.

If the database is lost entirely, every browser still holds its own
bookmarks. After resetting the snapshots from the UI (Maintenance section)
and syncing again, the merged set is rebuilt.

---

## 14. Updating the app

```bash
cd /opt/bookmark-sync
sudo -u bookmarks git pull          # if using git
sudo -u bookmarks ./venv/bin/pip install -r requirements.txt
sudo systemctl restart bookmarks-sync
```

If `requirements.txt` changed, the second command picks it up. Otherwise it
is a no-op.

---

## 15. Troubleshooting

**Service fails to start.**

```bash
journalctl -u bookmarks-sync -n 50 --no-pager
```

**Port 8122 is not reachable from outside.** That is intentional. Only
nginx should be exposed. Check that nginx is running and the proxy config
is correct.

**`401 Unauthorized` after changing the password.** The extension still uses
the old password. Update it in the extension popup.

**`403 password_change_required`.** The initial `admin` password was never
changed. Open the web UI and complete the password change.

**`429 Too many attempts`.** Too many failed password attempts from your IP.
Wait 5 minutes or restart the service (`rate limit state is in memory`).

**`409 mass_delete_blocked`.** The server refused to apply a large deletion.
This usually means the browser profile was reset or bookmarks were cleared
locally. In the extension popup, click **Force sync** to confirm.

**Slot comment is empty in the web UI.** The browser is not signed in, or
the account is an on-premises account that does not expose an email. This
does not affect syncing.

## License

Copyright © 2boom, 2026.
