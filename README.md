<div align="center"> <img src="https://github.com/2boom-ua/bookmarkssync-ext/blob/main/icons/icon128.png?raw=true" alt="" width="128" height="128"> </div>

# Bookmarks Sync Server

A self-hosted server that keeps browser bookmarks identical across all your browsers and devices. Built with Python and Flask, with a small web UI for account and device management. The companion browser extension, [bookmarkssync-ext](https://github.com/2boom-ua/bookmarkssync-ext), talks to this server over a REST API.

## Table of Contents

- [Features](#features)
- [Architecture](#architecture)
- [Tech Stack](#tech-stack)
- [Browser Extension](#browser-extension)
- [How Sync Works](#how-sync-works)
- [Data Model](#data-model)
- [API](#api)
- [Web UI](#web-ui)
- [Configuration](#configuration)
- [Installation and Running](#installation-and-running)
- [Background Jobs](#background-jobs)
- [Security](#security)
- [Testing](#testing)
- [Docker](#docker)
- [Project Structure](#project-structure)
- [License](#license)

## Features

- Incremental sync through an append-only change log (push and pull), not full-state uploads
- Offline-friendly: clients generate UUIDs and queue changes until the network is back
- Conflict resolution on the server (newer `updated_at` wins), with a separate log of lost updates for debugging
- Soft deletes (tombstones), so deleted bookmarks never come back from stale devices
- Folder tree support with fractional-index ordering (no renumbering when items are moved)
- Per-device tokens: any single device can be revoked without logging out the others
- Small Flask web UI: register, log in, browse bookmarks, manage devices
- Idempotent push: safe retries after network failures
- 🔌 Browser client: [bookmarkssync-ext](https://github.com/2boom-ua/bookmarkssync-ext)

## Architecture

```
[Extension A] ─┐
[Extension B] ─┼── HTTPS / REST (/api/v1) ──► [Flask app] ──► [PostgreSQL]
[Extension C] ─┘                                  │
                                                  └──► Web UI (Jinja2)

[Scheduler process] ──► periodic cleanup (tombstones, deleted accounts)
```

- The API (`/api/v1`) is used by browser extensions and authenticates with JWT.
- The web UI is used by people and authenticates with a Flask-Login session cookie.
- The two authentication systems are independent. They only share the `users` table.
- The server never pushes to clients. Extensions poll on a timer and on browser start.

## Tech Stack

| Component | Technology |
|---|---|
| Language | Python 3.11+ |
| Web framework | Flask |
| ORM | SQLAlchemy |
| Database | PostgreSQL |
| Migrations | Alembic |
| API auth | JWT (HS256) |
| UI auth | Flask-Login |
| Validation | Pydantic v2 |
| Rate limiting | Flask-Limiter |
| CSRF (UI forms) | Flask-WTF |
| UI templates | Jinja2 + Bootstrap (served locally from `static/`) |
| Background jobs | APScheduler (separate process) |
| WSGI server | gunicorn |
| Tests | pytest |

## Browser Extension

The client side of this project is the
[bookmarkssync-ext](https://github.com/2boom-ua/bookmarkssync-ext) browser extension.
It watches for bookmark changes in the browser, sends them to this server, and
applies changes made on your other devices.

### Connecting the extension

1. Start the server and make sure it is reachable over HTTPS.
2. Install the extension: `<link or install instructions from the extension repository>`.
3. In the extension settings, set the server address: `https://<your-domain>/api/v1`.
4. Sign in with an account created in the server's web UI and give the device a name.
5. Click "Sync now". The first device uploads all its bookmarks to the server; every later device receives them through a full sync.

### Compatibility

| Item | Value |
|---|---|
| API version | `v1` |
| Browsers | `<Chrome / Edge / Brave / Firefox: whichever the extension actually supports>` |
| Authentication | JWT (HS256), token bound to the device |

> Bookmarks are not synced until the extension is signed in.
> You can revoke a device in the web UI, under "Devices".

## How Sync Works

Every change is recorded as an operation (`create`, `update`, `delete`) in a change log. Each operation gets a monotonically increasing `seq_id`. Clients remember the last `seq_id` they have seen and ask only for what is newer.

### Push (client to server)

1. The client sends a batch of local operations, each with a client-generated `operation_id`.
2. The server keeps only the last operation per `entity_id` within the batch.
3. For each operation the server compares it with the stored record:
   - If `client.version > server.version`, the operation is applied without comparing time.
   - Otherwise the newer `updated_at` wins, and the winner's version becomes `max(client_version, server_version) + 1`.
   - A `create` for an entity that already exists is treated as an `update`.
4. Accepted operations are appended to the change log. Losing operations go to `conflict_log` and are not part of the change log.
5. The response lists accepted operations, conflicts, and the resulting `server_seq_id`.

Repeating the same push is safe: the server remembers processed `operation_id` values for 24 hours and returns the original result.

### Pull (server to client)

The client requests operations with `seq_id > since`, in ascending order and in pages. It applies them in order and continues from the returned `next_seq`. Operations made by the client's own device are returned too; clients ignore this echo.

### First connection of a new device

A device with no history uses `GET /api/v1/sync/full` (cursor-based pagination) to download the current state, then continues with incremental pulls.

### Deletes (tombstones)

Deleting never removes a row immediately. The record is marked `deleted = true` and the deletion travels through the change log like any other operation. Deleting a folder soft-deletes everything inside it on the server, with a separate change log entry for each item. Old tombstones are purged by a background job.

### Resync after a long absence

If a device was offline so long that the data it needs has already been purged, `pull` returns `409 Conflict` with code `RESYNC_REQUIRED`. The client then performs a full sync.

## Data Model

| Table | Purpose |
|---|---|
| `users` | Accounts (email, password hash) |
| `devices` | One row per connected browser; stores `last_synced_seq` and `last_seen_at` |
| `refresh_tokens` | Hashed refresh tokens bound to a user and device, with expiry and a revoked flag |
| `folders` | Folder tree (`parent_id`, `title`, `position`, `version`, `updated_at`, `deleted`) |
| `bookmarks` | Bookmarks (`folder_id`, `url`, `title`, `position`, `version`, `updated_at`, `deleted`) |
| `change_log` | Append-only operation journal with a global `seq_id` and a full JSON snapshot (`payload`) |
| `conflict_log` | Operations that lost a conflict, kept only for debugging |

Notes:

- IDs of bookmarks and folders are UUIDs generated by the client.
- `folder_id = NULL` means the root level.
- `position` is a variable-length base62 string (fractional indexing) generated by the client; the server only sorts it lexicographically.
- The server rejects cyclic folder parents with `400 CYCLIC_PARENT`.

## API

All endpoints live under `/api/v1` and, except registration and login, require `Authorization: Bearer <JWT>`. Errors use RFC 7807 Problem Details (`application/problem+json`):

```json
{
  "type": "about:blank",
  "title": "Cyclic parent reference",
  "status": 400,
  "code": "CYCLIC_PARENT",
  "detail": "..."
}
```

### Authentication

| Method | Endpoint | Description |
|---|---|---|
| POST | `/auth/register` | Create an account |
| POST | `/auth/login` | Returns a temporary user-scoped token |
| POST | `/auth/refresh` | Exchange a refresh token for a new access token |
| POST | `/devices/register` | Exchange the user-scoped token for a device-scoped access and refresh token pair |

The token is bound to a (user, device) pair, so one token cannot be used from another device.

### Sync

#### `POST /sync/push`

```json
{
  "device_id": "uuid",
  "operations": [
    {
      "operation_id": "uuid",
      "entity_type": "bookmark",
      "entity_id": "uuid",
      "operation": "update",
      "version": 3,
      "updated_at": "2026-09-21T10:00:00Z",
      "payload": {
        "url": "https://example.com",
        "title": "Example",
        "folder_id": "uuid",
        "position": "aV"
      }
    }
  ]
}
```

Response:

```json
{
  "accepted": ["entity_id_1", "entity_id_2"],
  "conflicts": [
    { "entity_id": "uuid", "resolution": "server_wins", "server_version": 4 }
  ],
  "server_seq_id": 10245
}
```

`server_seq_id` is the highest `seq_id` among the accepted operations. If nothing was accepted, the device's current `last_synced_seq` is returned unchanged.

#### `GET /sync/pull?since=<seq_id>&limit=500`

```json
{
  "operations": [
    {
      "seq_id": 10248,
      "entity_type": "bookmark",
      "entity_id": "uuid",
      "operation": "update",
      "version": 4,
      "updated_at": "2026-09-21T10:05:00Z",
      "payload": {}
    }
  ],
  "next_seq": 10248,
  "has_more": false
}
```

Pass `since = next_seq` on the next request (no +1). The server returns operations with `seq_id` strictly greater than `since`.

#### `GET /sync/full?cursor=<last_entity_id>&limit=1000`

Returns the full current state page by page, plus `next_cursor` (`null` at the end) and `max_seq_id`, which is fixed on the first page and carried through all pages.

### Rate limits

| Endpoint | Limit |
|---|---|
| `/auth/login`, `/auth/register` | 10 requests/min per IP |
| `/auth/refresh` | 30 requests/min per user |
| `/sync/push` | 60 requests/min per device |
| `/sync/pull` | 120 requests/min per device |

## Web UI

A small server-rendered interface (Ukrainian) for people, separate from the API:

| Route | Description |
|---|---|
| `/` | Login, registration, dashboard |
| `/bookmarks` | Read-only tree of your bookmarks |
| `/devices` | List of connected devices |
| `POST /devices/<id>/revoke` | Revoke a device (its tokens stop working) |

Account deletion is soft, with a 30-day recovery window. After that, a background job permanently deletes all of the user's data.

## Configuration

Settings are read from environment variables:

| Variable | Description | Default |
|---|---|---|
| `DATABASE_URL` | PostgreSQL connection string | required |
| `JWT_SECRET` | Secret for signing JWTs (HS256) | required |
| `SECRET_KEY` | Flask session secret for the web UI | required |
| `FLASK_ENV` | `development` or `production` | `production` |
| `TOMBSTONE_TTL_DAYS` | How long tombstones are kept before purging | `30` |

Remember to set the server address (`https://<your-domain>/api/v1`) in the settings of the
[bookmarkssync-ext](https://github.com/2boom-ua/bookmarkssync-ext) extension.

## Installation and Running

The server runs as a regular service. Docker packaging comes last, after full testing (see [Docker](#docker)).

### Requirements

- Python 3.11+
- PostgreSQL 14+

### Steps

```bash
git clone <this-repository-url>
cd <repository-directory>

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

export DATABASE_URL="postgresql://user:password@localhost:5432/bookmarks"
export JWT_SECRET="change-me"
export SECRET_KEY="change-me-too"

# Apply database migrations (run this as a separate step before starting the server)
flask db upgrade

# Development
flask run

# Production
gunicorn "app:create_app()" --bind 0.0.0.0:8000 --workers 4
```

Put a reverse proxy (nginx, Caddy) with HTTPS in front of gunicorn. The extension only works over HTTPS.

### Running as a systemd service

Run the web server and the scheduler as two separate units, for example `bookmarks-web.service` (gunicorn) and `bookmarks-scheduler.service` (`python -m app.scheduler`). Both need the same environment variables.

## Background Jobs

The scheduler runs as its own process, never inside the web workers, otherwise every gunicorn worker would run each job. It performs:

- Purging soft-deleted records older than `TOMBSTONE_TTL_DAYS`, together with their old change log entries
- Skipping change log entries that an active device still needs (a device counts as active if `last_seen_at` is within 90 days)
- Permanently deleting accounts after the 30-day recovery window
- Removing expired idempotency keys

## Security

- Passwords are hashed with bcrypt or argon2
- Short-lived access tokens (15 to 30 minutes), refresh tokens stored only as hashes and revocable per device
- HTTPS only
- Rate limiting on authentication and sync endpoints
- URL validation on bookmarks (schemes such as `javascript:` are rejected)
- CSRF protection on web UI forms
- Bootstrap is served from `static/`, with no third-party CDN dependencies at runtime

## Testing

```bash
pytest
```

Tests need a real PostgreSQL instance, because SQLite does not emulate `JSONB`, `bigserial`, or concurrent `seq_id` allocation well. Start a test database with testcontainers or a separate `docker-compose.test.yml`; set `DATABASE_URL` for the test run accordingly.

The conflict resolution logic must be covered completely: create, update and delete, each against a newer and an older version.

## Docker

Docker packaging is the final step, done after the service works locally and the full test suite passes. The planned layout:

- `web`: gunicorn serving the Flask app
- `scheduler`: the background jobs process
- `db`: PostgreSQL
- `migrate`: a one-shot init container running `alembic upgrade head` before `web` starts, to avoid race conditions with several replicas

## Project Structure

```
app/
├── models/      # SQLAlchemy models
├── api/         # REST API (/api/v1)
├── services/    # sync, conflict resolution, auth logic
├── ui/          # Flask web UI (Jinja2 templates)
└── scheduler.py # background jobs entry point
migrations/      # Alembic migrations
tests/
```

## License

`<license>`
