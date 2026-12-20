<div align="center">  
    <img src="https://github.com/2boom-ua/bookmarkssync-ext/blob/main/icons/icon128.png?raw=true" alt="" width="128" height="128">
</div>

# Bookmarks Sync

Self-hosted server that merges bookmarks from multiple browser profiles
("slots") into one canonical set and keeps every client in sync. Includes a
web UI for status, browsing, search, version history, rollback, backups and
slot management, plus a browser extension for Chromium-based browsers
(Manifest V3).

The browser extension is in a separate repository:
[2boom-ua/bookmarkssync-ext](https://github.com/2boom-ua/bookmarkssync-ext)
(see section 13). The HTTP API is described in [api.md](api.md).

### Web UI at a glance

- **Status** — the merged set and every slot with bookmark counts, browser
  name, comment, last sync time, and a warning if a slot has not synced for
  over a day. Refreshes automatically every 60 seconds.
- **Bookmarks** — browse the merged tree and search by title or URL (the
  first 300 matches are shown). The merged tree can be exported as JSON or
  as a browser-importable HTML file.
- **Versions** — the last 5 saved versions of the merged tree, each with a
  *Restore* action.
- **Slot actions** — *Reset* (delete the slot snapshot), *Unbind*, *Lock* /
  *Unlock*.
- **Maintenance** — *Backup JSON*, *Backup SQLite*, *Restore Backup*,
  *Vacuum DB*, *Clear History*.
- The page can be installed as a PWA (`manifest.webmanifest`).
- The password is kept in `sessionStorage` and is forgotten when the tab is
  closed or you sign out.

---

## Requirements

There are two ways to install the server:

- **A. systemd + nginx** — sections 1–6, with nginx and HTTPS in sections 7 and 8.
- **B. Docker** — section 9.

Sections 7 and 8 apply to both ways. The commands in sections 11, 14, 15 and 16
are written for way A; for Docker see the matching subsections of section 9.

The list below is for way A. Way B needs only Docker with the Compose plugin.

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
├── README.md
├── api.md
├── bookmarks-sync.service
└── static/
    ├── index.html
    ├── manifest.webmanifest
    ├── favicon.svg
    └── apple-touch-icon.png
```

The database file `bookmarks.db` is created automatically in the **current
working directory** of the process (`./bookmarks.db`) unless `BM_DB_PATH` is
set. When started by systemd with `WorkingDirectory=/opt/bookmark-sync`
this is next to `app.py`.

### Configuration

| Variable | Default | Description |
|---|---|---|
| `BM_DB_PATH` | `./bookmarks.db` | Path to the SQLite database. |

Other settings are constants at the top of `app.py`: `HISTORY_LIMIT` (5),
`PASSWORD_MIN_LENGTH` (12), rate-limit values (10 failures per 60 s, 5 min
block) and the 10 MB request limit.

---

## 1. Install system packages

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip nginx sqlite3
```

`sqlite3` is only needed for the cron backup and for manual database
checks in sections 14 and 15.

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

`index.html`, `manifest.webmanifest` and the icons must be inside
`/opt/bookmark-sync/static/`.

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

**Always use exactly one worker** (`--workers 1`). The sync lock and the
login rate limiter live in process memory; with several workers they would
not be shared and concurrent syncs could conflict. Threads are fine.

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
cannot spoof its IP to bypass the rate limiter. The app trusts exactly one
proxy hop (`X-Forwarded-For` / `X-Forwarded-Proto`), so keep port 8122 bound
to `127.0.0.1` and reachable only through nginx.

`client_max_body_size 10m` matches the application limit. It also limits
uploads in the web UI (*Restore Backup*): backups larger than 10 MB cannot
be restored from the UI and must be restored manually (section 14).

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

## 9. Docker

An alternative to sections 1–6: the app runs in a container instead of a
`venv` and systemd. The nginx and HTTPS steps (sections 7 and 8) above apply
to this method too, with `proxy_pass http://127.0.0.1:8122;`.

Requires Docker with the Compose plugin.

### Files

The prebuilt image is published in GitHub Container Registry:
`ghcr.io/2boom-ua/bookmark-sync-bookmarks`. In this case only
`docker-compose.yml` is needed; the project files are not required.

To build the image yourself instead, put these files next to `app.py` (the
`static/` directory is the same as in the project layout above):

```
Dockerfile
docker-compose.yml
.dockerignore
requirements.txt
```

and in `docker-compose.yml` replace the `image:` line with `build: .`.

### Run

```bash
docker compose up -d
curl -s http://127.0.0.1:8122/health
# {"status":"ok"}
```

The image is pulled automatically on the first start. If you build it
yourself, use `docker compose up -d --build`.

The container runs gunicorn with **one worker** and four threads, for the
same reason as in section 5. Do not raise `--workers` in the `Dockerfile`.

Logs:

```bash
docker compose logs -f
```

### Port exposure

`docker-compose.yml` publishes `8122:8122`, which means all interfaces. If
the server is behind nginx, bind it to loopback only, so the rate limiter
cannot be bypassed with a spoofed `X-Forwarded-For` (see section 7):

```yaml
    ports:
      - "127.0.0.1:8122:8122"
```

### Data

The database is stored in the named volume `bookmarks_data`, mounted at
`/data`. The path is set with `BM_DB_PATH=/data/bookmarks.db`. The volume
survives `docker compose down` and image rebuilds. It is removed only by
`docker compose down -v`.

The image does not contain the `sqlite3` command-line tool, so use the web
UI backups (section 14) or Python:

```bash
docker compose exec bookmarks python -c "import sqlite3; s = sqlite3.connect('/data/bookmarks.db'); d = sqlite3.connect('/data/bookmarks.weekly.bak'); s.backup(d); d.close(); s.close()"
docker compose cp bookmarks:/data/bookmarks.weekly.bak ./bookmarks.weekly.bak
```

### Forgot the password

```bash
docker compose exec bookmarks python app.py --reset-password
```

No restart is needed, same as in section 11.

### After restoring a SQLite backup

When the web UI reports "Database imported. Please restart":

```bash
docker compose restart
```

### Updating

Prebuilt image:

```bash
docker compose pull
docker compose up -d
```

Image built from source:

```bash
git pull          # if using git
docker compose up -d --build
```

The database in the volume is kept.

---

## 10. First login

Open `https://bookmarks.example.com/` in a browser.

- The initial password is `admin`.
- The server will refuse all API calls until the password is changed.
- The UI shows the password change dialog automatically.

Password rules:

- Minimum 12 characters.
- Must not be `admin`.
- Must differ from the current password.

You can change the password later with the **Change password** button in the
page header.

---

## 11. Forgot the password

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

## 12. Slots

A **slot** is a server-side channel for one browser profile. The server has
eight slots, `slot1` … `slot8`; the web UI shows them as **Slot 1** …
**Slot 8**.

A slot is **not** a browser name. It does not matter whether the client is
Chrome, Edge, Brave, or Opera; what matters is that each client has its own
slot.

Each slot stores:

- **comment** — free-form string, usually the browser account email. The
  extension sends it on every sync, so it is overwritten each time.
- **client_id** — 16 hex characters, a per-client binding.
- **browser_name** — detected browser (`chrome`, `edge`, `brave`, `opera`,
  `firefox`, `vivaldi`, `arc`, `yandex`, `samsung`, `chromium`, `other`).
  The web UI shows it as text next to the slot name.
- **lock flag** — see below.

`client_id` enforces "one client per slot": once bound, another client
that tries to sync to the same slot receives `409 slot_in_use`. Use
**Unbind** in the web UI to release the slot.

A slot appears in the web UI after its first completed sync.

### Slot actions in the web UI

- **Reset** — deletes the slot's snapshot on the server. The merged
  bookmarks stay. The next sync of that slot is treated as a first sync:
  everything the client has is added, nothing is removed.
- **Unbind** — clears `client_id`; the next client that syncs takes the slot.
- **Lock / Unlock** — while a slot is locked, its syncs are refused with
  `423 slot_locked`. Use it to temporarily pause a client without losing the
  binding. Comment, browser name and snapshot are kept.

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

A slot is designed for **one client**. If two clients use the same slot,
the server sees each tree as a deletion of the other's bookmarks. Since
`client_id` is enforced, the second client receives `409 slot_in_use` and
must be unbound first.

### What is synchronized

- Bookmarks are matched by folder path, title and URL. A rename or a move is
  a removal plus an addition.
- Only folders that contain bookmarks are kept; empty folders are not
  synchronized.
- The order of bookmarks inside a folder is not preserved.
- Roots the client does not have (for example, `mobile` in desktop Chrome)
  are left untouched in the merged tree.

---

## 13. Browser extension

The server is used together with the
[**bookmarkssync-ext**](https://github.com/2boom-ua/bookmarkssync-ext)
browser extension (repository: `2boom-ua/bookmarkssync-ext`). It is a
Manifest V3 extension that works in Chromium-based browsers (Chrome, Edge,
Brave, Opera, Chromium, Vivaldi, Arc, Yandex, Samsung Internet) and talks to
this server over the HTTP API described in [api.md](api.md).

### Install

1. Download or clone the extension repository:

   ```bash
   git clone https://github.com/2boom-ua/bookmarkssync-ext.git
   ```

2. Open `chrome://extensions` (or the equivalent page in your browser).
3. Enable **Developer mode**.
4. Click **Load unpacked** and choose the extension directory.
5. Open the extension popup and enter:
   - **Server URL** — `https://bookmarks.example.com`
   - **Password** — the one you set above
   - **Slot** — `Slot 1` … `Slot 8`; each client must have its own slot
   - **Sync every** — interval from 5 minutes to 2 hours
   - Enable **Automatic sync**
6. Click **Save**, then **Sync now**.

To update the extension, run `git pull` in its directory and click the reload
button for it on the extensions page.

### What the extension does

On the first `Save`, the extension:

- generates a 16-character `client_id` and binds the slot to it;
- reads the browser account email (via `chrome.identity.getProfileUserInfo`)
  and sends it as the slot `comment`;
- detects the browser from the user agent and sends it as `browser_name`.

On every sync it:

1. sends the full bookmark tree to `POST /sync`;
2. adds and removes the bookmarks the server returns;
3. confirms with `POST /sync/ack` (with `client_id`, `comment` and
   `browser_name`).

The slot then shows `Slot N`, the browser name, the comment, and the last
sync time in the web UI.

### Popup actions

- **Sync now** — runs a sync immediately.

### Compatibility

The extension and the server must use the same protocol version. If you
update the server and syncs start failing, update the extension from its
repository as well.

---

## 14. Backup and restore

There are three ways to back up the server: from the web UI, with cron, or
by copying the file manually.

### Backups from the web UI (Maintenance)

| Button | What it does |
|---|---|
| **Backup JSON** | Downloads `bookmarks-backup.json`: merged tree, slot snapshots, slot info (comment, `client_id`, browser name) and version history. Does **not** contain the password or lock flags. |
| **Backup SQLite** | Downloads `bookmarks-backup.db`, a consistent copy of the whole database. **Contains the password hash** and lock flags — keep the file private. |
| **Restore Backup** | Accepts a `.json` or `.db` file. You must type `RESTORE` to confirm. |
| **Vacuum DB** | Compacts the database file. |
| **Clear History** (Versions panel) | Deletes all saved versions. The merged tree and slots stay. |

Restoring a **JSON** backup replaces the merged tree, snapshots and history
immediately; no restart is needed. Slots in the file are written over the
existing ones; other slots, lock flags and the password stay as they are.

Restoring a **SQLite** backup replaces the database file. The previous
database is saved as `bookmarks.db.bak` next to it, and **the service must
be restarted afterwards**. The password and lock flags come from the
restored file. The app does not remove `bookmarks.db-wal` / `-shm`, so for
important restores prefer the manual procedure below.

Both uploads are limited to 10 MB.

### Weekly backup with cron

Create `/etc/cron.d/bookmarks-backup`:

```cron
0 1 * * 0 root sqlite3 /opt/bookmark-sync/bookmarks.db ".backup /opt/bookmark-sync/bookmarks.weekly.bak"
```

A different file name is used on purpose: `bookmarks.db.bak` is overwritten
by the web UI when a SQLite backup is restored.

Set the correct permissions:

```bash
sudo chown root:root /etc/cron.d/bookmarks-backup
sudo chmod 644 /etc/cron.d/bookmarks-backup
```

Verify the backup is valid:

```bash
sqlite3 /opt/bookmark-sync/bookmarks.weekly.bak "PRAGMA integrity_check;"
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
sudo cp /opt/bookmark-sync/bookmarks.weekly.bak /opt/bookmark-sync/bookmarks.db
sudo chown bookmarks:bookmarks /opt/bookmark-sync/bookmarks.db
sudo rm -f /opt/bookmark-sync/bookmarks.db-wal /opt/bookmark-sync/bookmarks.db-shm
sudo systemctl start bookmarks-sync
```

Removing `-wal` and `-shm` is required. Otherwise SQLite will try to apply
old transactions to the restored file and may corrupt it.

### Starting over

If the database is lost entirely, every browser still holds its own
bookmarks. Start the service with a new database, set the password, and
sync every client: the first sync of each slot adds all of its bookmarks,
and the merged set is rebuilt.

If the database still exists and you reset the merged tree (the **Reset**
link on the *Merged* card), also **Reset every slot** before syncing again.
Otherwise the slots' old snapshots make the server think the clients have not
changed, and it tells them to remove all their bookmarks.

---

## 15. Updating the app

```bash
cd /opt/bookmark-sync
sudo -u bookmarks git pull          # if using git
sudo -u bookmarks ./venv/bin/pip install -r requirements.txt
sudo systemctl restart bookmarks-sync
```

If `requirements.txt` changed, the second command picks it up. Otherwise it
is a no-op.

The app creates missing tables on start, but it does not migrate existing
ones. If you upgrade a database created before slot locking was added (the
`slots` table has no `is_locked` column), the web UI and `/status` will fail
with `500`. Add the column once:

```bash
sudo systemctl stop bookmarks-sync
sudo -u bookmarks sqlite3 /opt/bookmark-sync/bookmarks.db \
	"ALTER TABLE slots ADD COLUMN is_locked INTEGER DEFAULT 0;"
sudo systemctl start bookmarks-sync
```

Check with `sqlite3 bookmarks.db ".schema slots"` first; skip this if
`is_locked` is already there.

---

## 16. Troubleshooting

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

**`413 payload_too_large`.** The request is over 10 MB. Nginx may answer
with its own HTML page instead of JSON. For very large bookmark sets raise
`client_max_body_size` in nginx **and** `MAX_CONTENT_LENGTH` in `app.py`.
Backups over 10 MB must be restored manually (section 14).

**`423 slot_locked`.** The slot was locked in the web UI. Click **Unlock**
on the slot.

**`429 Too many attempts`.** Too many failed password attempts from your IP.
Wait 5 minutes or restart the service (rate limit state is in memory).

**`409 mass_delete_blocked`.** The server refused to apply a large deletion:
either the client sent a tree with no bookmarks while the slot had some, or
it removed more than 50 bookmarks and more than 30% of the slot. This usually
means the browser profile was reset or bookmarks were cleared locally. If the
deletion is intended, click **Force sync** in the extension popup.

**`409 slot_in_use`.** Another client is already bound to this slot. Open
the web UI, find the slot card, and click **Unbind**. Then
**Save** and **Sync now** in the extension.

**`409 sync_id_mismatch`.** The acknowledgement does not match the last
sync of that slot (for example, a rollback cleared pending syncs). The
extension recovers on the next sync.

**A client lost all its bookmarks after the merged tree was reset.** The
slot snapshots were not reset together with the merged tree (section 14,
*Starting over*). Restore a backup or a version, or re-add the bookmarks
from another browser and sync.

**Slot comment is empty in the web UI.** The browser is not signed in, or
the account is an on-premises account that does not expose an email. This
does not affect syncing.

**Browser name shows Chrome instead of Chromium.** Chromium cannot be
distinguished from Chrome by user agent. Chromium is treated as Chrome.

**The web UI reports "Database imported. Please restart".** A SQLite
backup was restored. Run `sudo systemctl restart bookmarks-sync`.

## License

Copyright © 2boom, 2026.
