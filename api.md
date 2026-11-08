# Bookmarks Sync — API

All endpoints accept and return JSON unless noted otherwise.

Base URL: `https://<your-host>/`

Authentication: `Authorization: Bearer <password>` header. The header is
required for every endpoint except `GET /`, `GET /health`, and the
`/auth/*` endpoints. `/auth/change` uses the password in the request body
instead of the header.

The server is single-instance. There is no session state; every request is
authenticated independently.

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
| 404 | `not_found` | Resource does not exist. |
| 405 | `method_not_allowed` | Wrong HTTP method. |
| 409 | `mass_delete_blocked` | Sync refused because it would delete too much. |
| 409 | `sync_id_mismatch` | The `sync_id` does not match the pending record. |
| 409 | `slot_in_use` | Another client is already bound to this slot. |
| 413 | `payload_too_large` | Body exceeds 10 MB. ||
| 429 | `too_many_attempts` | Rate limit triggered. `Retry-After` header is set. |
| 500 | `internal_error` | Unexpected server error. |

When `429` is returned, the response includes `Retry-After: 300` (seconds).

---

## Slots

The server has eight slots: `slot1` … `slot8`. A slot is a server-side
channel for one browser profile. It is not a browser name.

Every slot may have:

- **comment** — free-form string, usually the browser account email.
- **client_id** — 16 hex characters, a per-client binding.
- **browser_name** — detected browser (`chrome`, `edge`, `brave`, `opera`,
  `firefox`, `vivaldi`, `arc`, `yandex`, `samsung`, `chromium`, `other`).

`comment` and `browser_name` do not affect syncing. `client_id` enforces
"one client per slot": once a slot is bound to a `client_id`, another
client that tries to sync to the same slot receives `409 slot_in_use`.

A slot is created lazily on the first `/sync/ack` for that slot. A slot
without a snapshot does not appear in `/status`.

---

## Authentication

### `GET /auth/status`

Returns whether the password change flag is set. No authentication required.

**Response**

```json
{"must_change": true}
```

While `must_change` is `true`, all endpoints except `/health`,
`/auth/status`, and `/auth/change` return
`403 {"error": "password_change_required"}`.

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

- `400 bad_request` with `detail` when validation fails.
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
| `tree` | array | Array of root nodes. Each root must have `title` (`bookmark_bar`, `other`, or `mobile`) and `children`. |
| `force` | boolean | Optional, default `false`. When `true`, skips the mass-delete protection. |

**Node format**

- A folder: `{"title": string, "children": [ ... ]}`
- A bookmark: `{"title": string, "url": string, "dateAdded": number|null}`

A node with both `children` and `url` is rejected. Maximum depth is 50.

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
both and then call `/sync/ack`.

**Mass-delete protection**

Without `force: true`, the request is rejected with
`409 mass_delete_blocked` when either:

- The client's tree contains no bookmarks and the snapshot for this slot
  contains at least one, **or**
- More than 50 bookmarks would be removed **and** more than 30% of the
  snapshot's total node count.

The check counts only bookmarks that the client itself removed, i.e.
`snapshot − tree`. Roles the client does not have are not counted.

**Roles the client does not have**

If the client's tree does not contain a root folder (for example, `mobile`),
bookmarks from that role are not counted as removed, and they are not
returned in `add` or `remove`. They stay in the canonical tree.

**Errors**

- `400 bad_request` for invalid body, `browser`, `tree`, or node shape.
- `401 unauthorized`.
- `403 password_change_required`.
- `409 mass_delete_blocked`.
- `429 too_many_attempts`.

### `POST /sync/ack`

Confirms that the client has applied the changes from a previous `/sync`.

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
| `client_id` | string | **Required.** 16 hex characters. Binds the slot to this client. |
| `comment` | string | Optional. Slot comment, usually the browser account email. An empty string is allowed. Non-string values are rejected with `400`. |
| `browser_name` | string | Optional. Detected browser: `chrome`, `edge`, `brave`, `opera`, `firefox`, `vivaldi`, `arc`, `yandex`, `samsung`, `chromium`, `other`. Non-string values are rejected with `400`. |

**Response**

```json
{"status": "ok"}
```

On success:

- If the canonical tree changed, a version is written to `history`.
- History entries created within the last 120 seconds are merged into the
  previous entry (`added` and `removed` are summed, `created_at` is updated).
- The pending tree becomes the new canonical tree.
- The snapshot for the slot is updated to what the client reported.
- The `slots` row for this slot is upserted with `comment`, `client_id`,
  and `browser_name`.
- The pending record is deleted.

`comment` and `browser_name` are written even when the canonical tree did
not change.

**Errors**

- `400 bad_request` for invalid body, a non-string `comment`, a non-string
  `browser_name`, or a missing/empty `client_id`.
- `401 unauthorized`.
- `403 password_change_required`.
- `409 sync_id_mismatch` when the `sync_id` does not match the pending
  record for the slot.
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
tree is returned as `[]`.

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
      "updated_at": "2026-09-25T17:59:00Z"
    }
  }
}
```

- `count` is the number of bookmarks (nodes with a `url`). Folders are not
  counted.
- `updated_at` is ISO 8601 in UTC with a trailing `Z`, or `null` when the
  canonical tree is empty.
- `slots` contains only slots that have a snapshot.
- `client_id` is `null` if the slot has no binding.
- `comment` is `""` when no comment has been stored.
- `browser_name` is `null` when not stored.

### `GET /history`

Returns the most recent versions of the canonical tree. Versions created
within 120 seconds of each other are merged into one entry.

**Response**

```json
[
  {"id": 12, "created_at": "2026-09-25T18:00:00Z", "added": 2, "removed": 0},
  {"id": 11, "created_at": "2026-09-25T17:30:00Z", "added": 0, "removed": 1}
]
```

`added` and `removed` are cumulative counts for the merged entry. For the
oldest stored version they are `null`.

Order: newest first.

---

## Slot comments

### `POST /slots/<browser>`

Sets the comment for a slot without performing a full sync. Useful for
external tools. The browser extension does not call this endpoint; it sends
the comment via `/sync/ack`.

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

- `400 bad_request` when `<browser>` is not a valid slot or `comment` is
  not a string.

---

## Maintenance

### `POST /slot/<browser>/unbind`

Clears the `client_id` of a slot. The next `/sync/ack` from any client will
rebind the slot to that client.

**Path parameter**

- `<browser>` — slot identifier.

**Response**

```json
{"status": "ok"}
```

**Errors**

400 bad_request when <browser> is not a valid slot.

Deletes the snapshot for a slot. The canonical tree and history are not
touched. The next `/sync` from that slot is treated as a first-time sync:
every bookmark in the client's tree is added, nothing is removed.

The slot comment, `client_id`, and `browser_name` are preserved.

**Path parameter**

- `<browser>` — slot identifier.

**Response**

```json
{"status": "ok"}
```

**Errors**

- `400 bad_request` when `<browser>` is not a valid slot.

### `POST /rollback/<id>`

Restores a version from history as the new canonical tree.

**Path parameter**

- `<id>` — integer ID from `/history`.

**Response**

```json
{"status": "ok"}
```

Behaviour:

- The current canonical tree is first added to history as a new version.
- The version from history is written as the new canonical tree.
- The version from history is **not** deleted from history.
- All pending records are cleared. Slots must call `/sync` again to receive
  the difference.
- Snapshots are **not** modified. On the next `/sync`, each slot will see
  the difference between its snapshot and the new canonical tree as `add`
  and `remove` lists, with no `409` protection applied to those automatic
  changes.

**Errors**

- `404 not_found` when `<id>` does not exist or is not an integer.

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

Folder titles are matched exactly, case-sensitive.

Renaming a bookmark or moving it to another folder is treated as a removal
plus an addition. There is no rename or move operation in the protocol.

---

## Ordering and duplicates

- The order of bookmarks inside a folder is not preserved across syncs.
- If two bookmarks in the same folder have the same title and URL, only one
  is stored.

---

## Rate limit

Failed authentication attempts are counted per IP address in memory. After
10 failures within a 60-second window, the IP is blocked for 5 minutes.

- The window opens on the first failure.
- A successful authentication from the same IP resets the counter.
- While blocked, all authenticated endpoints return
  `429 {"error": "too_many_attempts"}` with `Retry-After: 300`.
- The counter lives in the process. Restarting the service clears it.

The rate limit applies to `/auth/change` as well as to the `Authorization`
header. It is not applied to `/health`, `/`, or `/auth/status`.

---

## Limits

| Limit | Value | Where |
|---|---|---|
| Request body | 10 MB | Enforced by the server and by nginx. |
| Tree depth | 50 | Each node is checked. |
| History versions | set by `HISTORY_LIMIT` in `app.py` | Oldest versions are removed when a new one is written. |
| History debounce | 120 seconds | Entries created within 120 seconds are merged. |
| Password length | minimum 12 characters | Enforced by `/auth/change`. |

---

## Time format

All timestamps in API responses (`updated_at`, `created_at`) are ISO 8601
in UTC with a trailing `Z`, for example:

```
2026-09-25T18:00:00Z
```

`dateAdded` fields inside bookmark nodes are Unix timestamps in
milliseconds, as provided by the browser. They are not converted.
