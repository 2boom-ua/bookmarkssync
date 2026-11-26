# Bookmarks Sync — API

All endpoints accept and return JSON unless noted otherwise.

Base URL: `https://<your-host>/`

Authentication: `Authorization: Bearer <password>` header. The header is
required for every endpoint except `GET /`, `GET /static/*`, `GET /health`,
and the `/auth/*` endpoints. `/auth/change` uses the password in the request
body instead of the header.

The server is single-instance and must be run with **one gunicorn worker**
(threads are fine): the sync lock and the rate-limit state live in process
memory. There is no session state; every request is authenticated
independently.

---

## Endpoint overview

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/` | no | Web UI (`static/index.html`). |
| GET | `/static/<path>` | no | Static files (icons, manifest). |
| GET | `/health` | no | Liveness check. |
| GET | `/auth/status` | no | Is a password change required? |
| POST | `/auth/change` | body | Change the password. |
| POST | `/sync` | yes | Send a client tree, receive the diff. |
| POST | `/sync/ack` | yes | Confirm the diff was applied. |
| GET | `/bookmarks` | yes | Canonical tree, or a slot snapshot. |
| GET | `/bookmarks/flat` | yes | Flat list of bookmarks of all snapshots. |
| GET | `/status` | yes | Counts, timestamps, slot info. |
| GET | `/history` | yes | Saved versions of the canonical tree. |
| POST | `/slots/<slot>` | yes | Set a slot comment. |
| POST | `/slot/<slot>/lock` | yes | Block `/sync` for a slot. |
| POST | `/slot/<slot>/unlock` | yes | Allow `/sync` for a slot again. |
| POST | `/slot/<slot>/unbind` | yes | Clear the slot's `client_id`. |
| POST | `/reset/<slot>` | yes | Delete a slot's snapshot. |
| POST | `/reset/canonical` | yes | Delete the canonical tree and history. |
| POST | `/rollback/<id>` | yes | Restore a version from history. |
| GET | `/maintenance/export_json` | yes | Download a JSON backup. |
| GET | `/maintenance/export_db` | yes | Download a SQLite backup. |
| POST | `/maintenance/import_json` | yes | Restore from a JSON backup. |
| POST | `/maintenance/import_db` | yes | Restore from a SQLite backup. |
| POST | `/maintenance/reset_history` | yes | Delete all saved versions. |
| POST | `/maintenance/vacuum` | yes | Compact the database file. |

---

## Error format

All errors are returned as JSON:

```json
{"error": "<code>"}
```

Some `400` responses also include a `detail` field with a human-readable
description of the validation failure:

```json
{"error": "bad_request", "detail": "tree must be an array"}
```

| HTTP | `error` value | Meaning |
|---|---|---|
| 400 | `bad_request` | Malformed request body or invalid fields. |
| 401 | `unauthorized` | Missing, malformed, or wrong password. |
| 403 | `password_change_required` | The initial `admin` password has not been changed. |
| 404 | `not_found` | Resource or route does not exist. |
| 405 | `method_not_allowed` | Wrong HTTP method. |
| 409 | `mass_delete_blocked` | Sync refused because it would delete too much. |
| 409 | `sync_id_mismatch` | The `sync_id` does not match the pending record. |
| 409 | `slot_in_use` | Another client is already bound to this slot. |
| 413 | `payload_too_large` | Body exceeds 10 MB. |
| 423 | `slot_locked` | The slot is locked; `/sync` is refused. |
| 429 | `too_many_attempts` | Rate limit triggered. `Retry-After` header is set. |
| 500 | `internal_error` | Unexpected server error. |
| 500 | `vacuum_failed` | `VACUUM` failed (`/maintenance/vacuum` only). |

When `429` is returned, the response includes `Retry-After: 300` (seconds).

If nginx rejects an oversized body first, it returns its own HTML `413`
page instead of the JSON error.

---

## Slots

The server has eight slots: `slot1` … `slot8`. A slot is a server-side
channel for one browser profile. It is not a browser name.

Every slot may have:

- **comment** — free-form string, usually the browser account email.
- **client_id** — a per-client binding. The extension sends 16 hex
  characters; the server only requires a non-empty string.
- **browser_name** — detected browser. The extension sends one of `chrome`,
  `edge`, `brave`, `opera`, `firefox`, `vivaldi`, `arc`, `yandex`,
  `samsung`, `chromium`, `other`; the server stores any string.
- **is_locked** — boolean. A locked slot is refused by `/sync` with
  `423 slot_locked`.

`comment`, `browser_name` and `is_locked` do not affect the merge itself.
`client_id` enforces "one client per slot": once a slot is bound to a
`client_id`, another client that tries to acknowledge a sync for the same
slot receives `409 slot_in_use`.

A slot row is created lazily on the first `/sync/ack` (or the first
`POST /slots/<slot>`) for that slot. A slot without a snapshot does not
appear in `/status`, even if it has a row.

---

## Authentication

### `GET /auth/status`

Returns whether the password change flag is set. No authentication required.

**Response**

```json
{"must_change": true}
```

While `must_change` is `true`, all authenticated endpoints return
`403 {"error": "password_change_required"}` (a wrong password still returns
`401`).

### `POST /auth/change`

Changes the password. Uses the current password in the body — the
`Authorization` header is not required and is ignored.

**Request**

```json
{
  "old": "admin",
  "new": "a-very-long-password"
}
```

**Rules for `new`**

- At least 12 characters.
- Must not be `admin`.
- Must not equal `old`.

**Response**

```json
{"status": "ok"}
```

On success, `must_change` is cleared. The hash is written to the database;
no restart is needed.

**Errors**

- `400 bad_request` with `detail` when validation fails (checked before the
  old password is verified).
- `401 unauthorized` when `old` is wrong.
- `429 too_many_attempts` when the IP is rate-limited.

---

## Health

### `GET /health`

Liveness check. No authentication.

**Response**

```json
{"status": "ok"}
```

---

## Web UI and static files

### `GET /`

Serves `static/index.html` with `Cache-Control: no-store`. No authentication;
the page itself asks for the password and calls the API with it.

### `GET /static/<path>`

Serves files from the `static/` directory (favicon, `apple-touch-icon.png`,
`manifest.webmanifest`). No authentication, `Cache-Control: no-store`.

---

## Synchronization

### `POST /sync`

Sends the client's full bookmark tree. The server computes the diff against
the stored snapshot for the slot, applies it to the canonical tree, and
returns the changes the client must apply.

**Request**

```json
{
  "browser": "slot1",
  "tree": [
    {"title": "bookmark_bar", "children": [
      {"title": "Example", "url": "https://example.com", "dateAdded": 1700000000000}
    ]},
    {"title": "other", "children": []},
    {"title": "mobile", "children": []}
  ],
  "force": false
}
```

**Fields**

| Field | Type | Description |
|---|---|---|
| `browser` | string | Slot identifier: `slot1` … `slot8`. |
| `tree` | array | Array of root nodes. Each root must have `title` (`bookmark_bar`, `other`, or `mobile`); `children` is optional and defaults to `[]`. |
| `force` | boolean | Optional, default `false`. When truthy, skips the mass-delete protection. |

**Node format**

- A folder: `{"title": string, "children": [ ... ]}`
- A bookmark: `{"title": string, "url": string, "dateAdded": number|null}`

A node with both `children` and `url` is rejected. `title` and `url` must be
strings, `dateAdded` must be a number or `null`. Maximum depth is 50.

**Response**

```json
{
  "sync_id": "b7c3f1e2-...",
  "add": [
    {"folder_path": ["bookmark_bar"], "title": "Example", "url": "https://example.com"}
  ],
  "remove": [
    {"folder_path": ["other"], "title": "Old bookmark", "url": "https://old.example"}
  ]
}
```

`add` contains bookmarks the client does not have. `remove` contains
bookmarks the client has but the merged set does not. The client must apply
both and then call `/sync/ack`. The result is stored as a pending record
(one per slot; a new `/sync` replaces the previous one).

**Slot lock**

If the slot is locked, the request is rejected with `423 slot_locked` before
the tree is validated.

**Mass-delete protection**

Without `force: true`, the request is rejected with
`409 mass_delete_blocked` when either:

- The client's tree has nothing below the root folders while the snapshot
  for this slot has at least one node, **or**
- More than 50 bookmarks would be removed **and** more than 30% of the
  snapshot's total node count (roots, folders and bookmarks together).

The check counts only bookmarks that the client itself removed, i.e.
`snapshot − tree`. Roles the client does not have are not counted. The
protection is not applied to the first sync of a slot (no snapshot yet).

**Roles the client does not have**

If the client's tree does not contain a root folder (for example, `mobile`),
bookmarks from that role are not counted as removed, and they are not
returned in `add` or `remove`. They stay in the canonical tree.

**Errors**

- `400 bad_request` for invalid body, `browser`, `tree`, or node shape
  (including an unknown root `title`).
- `401 unauthorized`.
- `403 password_change_required`.
- `409 mass_delete_blocked`.
- `423 slot_locked`.
- `429 too_many_attempts`.

### `POST /sync/ack`

Confirms that the client has applied the changes from a previous `/sync`.
This is not blocked by a slot lock.

**Request**

```json
{
  "browser": "slot1",
  "sync_id": "b7c3f1e2-...",
  "client_id": "a2f386d1e1978337",
  "comment": "user@example.com",
  "browser_name": "chrome"
}
```

**Fields**

| Field | Type | Description |
|---|---|---|
| `browser` | string | Slot identifier. |
| `sync_id` | string | Value returned by the preceding `/sync`. |
| `client_id` | string | **Required**, non-empty. Binds the slot to this client. |
| `comment` | string | Optional. Slot comment, usually the browser account email. An empty string is allowed. **If omitted, the stored comment is overwritten with `""`.** Non-string values are rejected with `400`. |
| `browser_name` | string or null | Optional. If omitted or `null`, the stored value is kept. Non-string values are rejected with `400`. |

**Response**

```json
{"status": "ok"}
```

On success:

- The `slot_in_use` check runs first, then the `sync_id` check.
- The pending tree is merged with the canonical bookmarks of roles the
  client does not have, and the result is compared with the current
  canonical tree.
- If the canonical tree changed, it is stored and a version is written to
  `history`. If it did not change, the canonical tree and its `updated_at`
  are left untouched.
- History entries created within the last 120 seconds are merged into the
  previous entry (`added` and `removed` are summed, the stored tree and
  `created_at` are updated).
- The snapshot for the slot is set to the merged tree, i.e. the state the
  client has after applying `add` and `remove`.
- The `slots` row is upserted: `comment` is always overwritten;
  `client_id` is set only if the slot is not yet bound; `browser_name` is
  overwritten only when a value is sent.
- The pending record is deleted.

`comment` and `browser_name` are written even when the canonical tree did
not change.

**Errors**

- `400 bad_request` for invalid body, a non-string `sync_id`, a non-string
  `comment`, a non-string `browser_name`, or a missing/empty `client_id`.
- `401 unauthorized`.
- `403 password_change_required`.
- `409 sync_id_mismatch` when the `sync_id` does not match the pending
  record for the slot (or there is none).
- `409 slot_in_use` when the slot is already bound to a different
  `client_id`. Use `POST /slot/<slot>/unbind` to release it.

---

## Bookmarks

### `GET /bookmarks`

Returns the canonical (merged) tree.

**Query parameter**

- `browser` — optional. Slot identifier. When given, returns the stored
  snapshot for that slot instead of the canonical tree.

**Response**

Array of root nodes, same shape as the request `tree` in `/sync`. Empty
tree is returned as `[]`. Roots that contain no bookmarks are omitted.

**Errors**

- `400 bad_request` when `browser` is not one of the allowed slot
  identifiers.
- `404 not_found` when `?browser=` is given but no snapshot exists for that
  slot.

### `GET /bookmarks/flat`

Returns a flat list of bookmarks across all stored snapshots. Useful for
diffing and for external tools.

**Response**

```json
[
  {
    "browser": "slot1",
    "title": "Example",
    "url": "https://example.com",
    "folder_path": ["bookmark_bar"],
    "date_added": 1700000000000
  }
]
```

`date_added` is a Unix timestamp in milliseconds, or `null` when the browser
did not provide one. Slots without a snapshot are skipped.

---

## Status and history

### `GET /status`

Returns counts and last-update timestamps for the canonical tree and every
slot that has a snapshot.

**Response**

```json
{
  "canonical": {
    "count": 54,
    "updated_at": "2026-09-25T18:00:00Z"
  },
  "slots": {
    "slot1": {
      "comment": "user@example.com",
      "client_id": "a2f386d1e1978337",
      "browser_name": "chrome",
      "count": 54,
      "updated_at": "2026-09-25T17:59:00Z",
      "is_locked": false
    }
  }
}
```

- `count` is the number of bookmarks (nodes with a `url`). Folders are not
  counted.
- `updated_at` is ISO 8601 in UTC with a trailing `Z`, or `null` when the
  canonical tree has never been written (or was reset). For a slot it is the
  time of the last acknowledged sync.
- `slots` contains only slots that have a snapshot.
- `client_id` is `null` if the slot has no binding.
- `comment` is `""` when no comment has been stored.
- `browser_name` is `null` when not stored.
- `is_locked` is `true` when the slot is locked.

### `GET /history`

Returns the most recent versions of the canonical tree: at most the last
**5** (`HISTORY_LIMIT` in `app.py`). Versions created within 120 seconds of
each other are merged into one entry.

**Response**

```json
[
  {"id": 12, "created_at": "2026-09-25T18:00:00Z", "added": 2, "removed": 0},
  {"id": 11, "created_at": "2026-09-25T17:30:00Z", "added": 0, "removed": 1}
]
```

`added` and `removed` are cumulative counts for the merged entry. They can
be `null` only for entries imported from a backup that lacked them.

Order: newest first.

---

## Slot management

### `POST /slots/<browser>`

Sets the comment for a slot without performing a full sync. Useful for
external tools. The browser extension does not call this endpoint; it sends
the comment via `/sync/ack`.

If the slot has no row yet, one is created (without a `client_id`).

**Path parameter**

- `<browser>` — slot identifier: `slot1` … `slot8`.

**Request**

```json
{"comment": "user@example.com"}
```

`comment` must be a string. An empty string is allowed.

**Response**

```json
{"status": "ok"}
```

**Errors**

- `400 bad_request` when `<browser>` is not a valid slot, the body is not a
  JSON object, or `comment` is not a string.

### `POST /slot/<browser>/lock`

Locks a slot. While locked, `/sync` for this slot returns
`423 {"error": "slot_locked"}`. `/sync/ack` is not affected, so a sync that
is already in flight can still be acknowledged.

Only an existing slot row is changed; locking a slot that has never been
used has no effect (the response is still `200`).

**Response**

```json
{"status": "ok"}
```

**Errors**

- `400 bad_request` when `<browser>` is not a valid slot.

### `POST /slot/<browser>/unlock`

Clears the lock set by `/slot/<browser>/lock`.

**Response**

```json
{"status": "ok"}
```

**Errors**

- `400 bad_request` when `<browser>` is not a valid slot.

### `POST /slot/<browser>/unbind`

Clears the `client_id` of a slot. The next `/sync/ack` from any client will
rebind the slot to that client. Comment, browser name, lock flag and
snapshot are preserved.

**Path parameter**

- `<browser>` — slot identifier.

**Response**

```json
{"status": "ok"}
```

**Errors**

- `400 bad_request` when `<browser>` is not a valid slot.

### `POST /reset/<browser>`

Deletes the snapshot and the pending record of a slot. The canonical tree
and history are not touched. The next `/sync` from that slot is treated as a
first-time sync: every bookmark in the client's tree is added, nothing is
removed.

The slot comment, `client_id`, `browser_name` and lock flag are preserved.

**Path parameter**

- `<browser>` — slot identifier.

**Response**

```json
{"status": "ok"}
```

**Errors**

- `400 bad_request` when `<browser>` is not a valid slot.

---

## Maintenance

### `POST /reset/canonical`

Deletes the canonical tree, the whole history and all pending records.
Snapshots, slot rows and bindings are kept.

**Response**

```json
{"status": "ok"}
```

> **Warning.** Slot snapshots still describe the old state. If a client
> syncs after this call without its snapshot being reset, the server sees "no
> changes" from the client, the canonical tree is empty, and the response
> asks the client to **remove** every bookmark it has. After resetting the
> canonical tree, also call `POST /reset/<slot>` for every slot (the web UI
> offers a *Reset* link on each slot) before the next sync.

### `POST /rollback/<id>`

Restores a version from history as the new canonical tree.

**Path parameter**

- `<id>` — integer ID from `/history`.

**Response**

```json
{"status": "ok"}
```

Behaviour:

- The version from history is written as the new canonical tree.
- The restored tree is also recorded as a new, latest history entry (with
  `added` / `removed` counted against the previous canonical tree). The
  previous canonical tree is not saved separately.
- The original history entry is **not** deleted. History is pruned to the
  last 5 entries.
- All pending records are cleared. Slots must call `/sync` again to receive
  the difference.
- Snapshots are **not** modified. On the next `/sync`, each slot will see
  the difference between its snapshot and the new canonical tree as `add`
  and `remove` lists, with no `409` protection applied to those automatic
  changes.

**Errors**

- `404 not_found` when `<id>` does not exist or is not an integer.

### `POST /maintenance/reset_history`

Deletes all saved versions. The canonical tree, snapshots and slots are not
touched. Rollback is not possible until new versions are recorded.

**Response**

```json
{"status": "ok"}
```

### `POST /maintenance/vacuum`

Runs SQLite `VACUUM` to compact the database file.

**Response**

```json
{"status": "ok"}
```

**Errors**

- `500 vacuum_failed` when `VACUUM` fails.

### `GET /maintenance/export_json`

Downloads a JSON backup (`Content-Disposition: attachment;
filename=bookmarks-backup.json`).

**Response**

```json
{
  "version": 1,
  "exported_at": "2026-09-25T18:00:00Z",
  "canonical": {"tree": [ ... ], "updated_at": "2026-09-25T18:00:00Z"},
  "snapshots": {
    "slot1": {"tree": [ ... ], "updated_at": "2026-09-25T17:59:00Z"}
  },
  "slots": {
    "slot1": {"comment": "user@example.com", "client_id": "a2f386d1e1978337", "browser_name": "chrome"}
  },
  "history": [
    {"tree": [ ... ], "added": 2, "removed": 0, "created_at": "2026-09-25T18:00:00Z"}
  ]
}
```

`snapshots` contains only slots that have a snapshot, `slots` only slots that
have a row. `history` is ordered oldest first. The backup does **not**
contain the password hash or lock flags.

### `POST /maintenance/import_json`

Restores a JSON backup in the format produced by `export_json`.

**Request**

The backup object itself as the JSON body. Only `canonical.tree` is
required; `snapshots`, `slots` and `history` are optional.

**Behaviour** (one transaction)

- The canonical tree is validated like a `/sync` tree and replaced.
- All existing history, pending records and snapshots are deleted, then
  snapshots and the first 5 history entries from the file are inserted.
  Their trees are only checked to be arrays.
- Slot rows from the file are upserted (`comment`, `client_id`,
  `browser_name`). Slots not in the file are kept; lock flags and the
  password are not changed.

**Response**

```json
{"status": "ok"}
```

**Errors**

- `400 bad_request` when the body is not an object, `canonical.tree` is
  missing, or the tree is invalid.
- `413 payload_too_large` above 10 MB.

### `GET /maintenance/export_db`

Downloads a consistent copy of the SQLite database
(`bookmarks-backup.db`, created with `VACUUM INTO`). It contains **everything,
including the password hash** and lock flags — treat the file as a secret.

### `POST /maintenance/import_db`

Replaces the database file with an uploaded SQLite file.

**Request**

`multipart/form-data` with a `file` field. The file name must end with
`.db`.

**Behaviour**

- The upload is checked to be openable as a SQLite file (a shallow check, not
  an integrity check).
- The current database is copied to `<BM_DB_PATH>.bak` (overwriting any
  previous file with that name), then replaced by the upload.
- `-wal` and `-shm` files are not touched.
- The password hash and lock flags come from the uploaded file.
- The service must be restarted afterwards.

**Response**

```json
{"status": "ok", "detail": "restart_required"}
```

**Errors**

- `400 bad_request` with `detail`: `file is required`,
  `file must be a .db file`, or `invalid sqlite file`.
- `413 payload_too_large` above 10 MB. Larger databases must be restored
  manually (see the README).

---

## Bookmark keys

Bookmarks are identified by the tuple `(folder_path, title, url)` where
`folder_path` is an array of folder titles from the root down to the parent
folder, including the root role. For example:

- A bookmark directly in `bookmark_bar`: `folder_path = ["bookmark_bar"]`.
- A bookmark in `bookmark_bar/Work`: `folder_path = ["bookmark_bar", "Work"]`.
- A bookmark in a folder nested three levels deep: `folder_path` has four
  elements (root role + three folder names).

Root folders themselves are not bookmarks and are not returned in `add` or
`remove`. They appear only in the tree structure.

A first-level folder whose title equals its root role (for example a folder
named `bookmark_bar` directly inside the `bookmark_bar` root) is collapsed:
its children get the root's `folder_path`.

Folder titles are matched exactly, case-sensitive.

Renaming a bookmark or moving it to another folder is treated as a removal
plus an addition. There is no rename or move operation in the protocol.

Only folders that contain at least one bookmark (directly or in a
subfolder) are stored. Empty folders are not synchronized.

---

## Ordering and duplicates

- The order of bookmarks inside a folder is not preserved across syncs.
- If two bookmarks in the same folder have the same title and URL, only one
  is stored.

---

## Rate limit

Failed authentication attempts are counted per IP address in memory. After
10 failures within a 60-second window, the IP is blocked for 5 minutes.

- A missing or malformed `Authorization` header counts as a failure.
- The window opens on the first failure.
- A successful authentication from the same IP resets the counter.
- While blocked, all authenticated endpoints return
  `429 {"error": "too_many_attempts"}` with `Retry-After: 300`, even if the
  password is correct.
- The counter lives in the process. Restarting the service clears it.
- The client IP is taken from `X-Forwarded-For` as set by one trusted proxy
  (nginx, see the README). Do not expose the app port directly, otherwise
  clients can spoof their IP.

The rate limit applies to `/auth/change` as well as to the `Authorization`
header. It is not applied to `/health`, `/`, `/static/*` or `/auth/status`.

---

## Limits

| Limit | Value | Where |
|---|---|---|
| Request body | 10 MB | Enforced by the server and by nginx. Applies to uploads (`import_json`, `import_db`) too. |
| Tree depth | 50 | Each node is checked. |
| History versions | 5 (`HISTORY_LIMIT` in `app.py`) | Oldest versions are removed when a new one is written. |
| History debounce | 120 seconds | Entries created within 120 seconds are merged. |
| Password length | minimum 12 characters | Enforced by `/auth/change`. |
| Slots | 8 | `slot1` … `slot8`. |

---

## Time format

All timestamps in API responses (`updated_at`, `created_at`, `exported_at`)
are ISO 8601 in UTC with a trailing `Z`, for example:

```
2026-09-25T18:00:00Z
```

`dateAdded` fields inside bookmark nodes are Unix timestamps in
milliseconds, as provided by the browser. They are not converted.
