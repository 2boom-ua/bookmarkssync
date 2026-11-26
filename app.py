import argparse
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from functools import wraps

from flask import Flask, g, jsonify, request, send_from_directory, send_file
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash


# Constants
MAX_CONTENT_LENGTH = 10 * 1024 * 1024
DEFAULT_DB_PATH = "./bookmarks.db"
ROOT_FOLDER_ROLES = ("bookmark_bar", "other", "mobile")
HISTORY_LIMIT = 5
PASSWORD_MIN_LENGTH = 12
DEFAULT_PASSWORD = "admin"

RATE_WINDOW_SECONDS = 60
RATE_MAX_FAILURES = 10
RATE_BLOCK_SECONDS = 300

ALLOWED_BROWSERS = ("slot1", "slot2", "slot3", "slot4", "slot5", "slot6", "slot7", "slot8")

# Public paths that do not require password change to be completed
MUST_CHANGE_ALLOWED_PATHS = ("/health", "/auth/status", "/auth/change")


logging.basicConfig(
	level=logging.INFO,
	stream=sys.stdout,
	format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("bookmarks-sync")


app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = MAX_CONTENT_LENGTH
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)


# Locks
sync_lock = threading.Lock()
rate_lock = threading.Lock()

# In-memory rate limit state: ip -> {"window_start": float, "failures": int, "blocked_until": float}
rate_state = {}


def get_db_path():
	return os.environ.get("BM_DB_PATH", DEFAULT_DB_PATH)


def get_db():
	if "db" not in g:
		conn = sqlite3.connect(get_db_path(), isolation_level=None)
		conn.row_factory = sqlite3.Row
		conn.execute("PRAGMA busy_timeout=5000")
		conn.execute("PRAGMA journal_mode=WAL")
		g.db = conn
	return g.db


@app.teardown_appcontext
def close_db(exception):
	conn = g.pop("db", None)
	if conn is not None:
		conn.close()


def utc_now_iso():
	return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def init_db():
	conn = sqlite3.connect(get_db_path(), isolation_level=None)
	conn.row_factory = sqlite3.Row
	conn.execute("PRAGMA busy_timeout=5000")
	conn.execute("PRAGMA journal_mode=WAL")
	try:
		conn.execute("BEGIN IMMEDIATE")
		conn.execute(
			"""
			CREATE TABLE IF NOT EXISTS canonical (
				id INTEGER PRIMARY KEY CHECK (id = 1),
				tree_json TEXT NOT NULL,
				updated_at TEXT
			)
			"""
		)
		conn.execute(
			"""
			CREATE TABLE IF NOT EXISTS snapshots (
				browser TEXT PRIMARY KEY,
				tree_json TEXT NOT NULL,
				updated_at TEXT
			)
			"""
		)
		conn.execute(
			"""
			CREATE TABLE IF NOT EXISTS pending (
				browser TEXT PRIMARY KEY,
				sync_id TEXT NOT NULL,
				canonical_json TEXT NOT NULL
			)
			"""
		)
		conn.execute(
			"""
			CREATE TABLE IF NOT EXISTS history (
				id INTEGER PRIMARY KEY AUTOINCREMENT,
				tree_json TEXT NOT NULL,
				added INTEGER,
				removed INTEGER,
				created_at TEXT NOT NULL
			)
			"""
		)
		conn.execute(
			"""
			CREATE TABLE IF NOT EXISTS settings (
				key TEXT PRIMARY KEY,
				value TEXT NOT NULL
			)
			"""
		)
		conn.execute(
			"""
			CREATE TABLE IF NOT EXISTS slots (
				id TEXT PRIMARY KEY,
				comment TEXT NOT NULL,
				client_id TEXT,
				browser_name TEXT,
				is_locked INTEGER DEFAULT 0
			)
			"""
		)


		conn.execute("COMMIT")
	except Exception:
		conn.execute("ROLLBACK")
		raise
	finally:
		conn.close()


def get_setting(conn, key, default=None):
	row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
	if row is None:
		return default
	return row["value"]


def set_setting(conn, key, value):
	conn.execute(
		"INSERT INTO settings(key, value) VALUES(?, ?) "
		"ON CONFLICT(key) DO UPDATE SET value = excluded.value",
		(key, value),
	)


def ensure_initial_password():
	conn = sqlite3.connect(get_db_path(), isolation_level=None)
	conn.row_factory = sqlite3.Row
	conn.execute("PRAGMA busy_timeout=5000")
	try:
		conn.execute("BEGIN IMMEDIATE")
		password_hash = get_setting(conn, "password_hash")
		if password_hash is None:
			conn.execute(
				"INSERT INTO settings(key, value) VALUES(?, ?)",
				("password_hash", generate_password_hash(DEFAULT_PASSWORD)),
			)
			conn.execute(
				"INSERT INTO settings(key, value) VALUES(?, ?)",
				("must_change_password", "1"),
			)
			log.warning(
				"Initial password 'admin' created, password change required"
			)
		conn.execute("COMMIT")
	except Exception:
		conn.execute("ROLLBACK")
		raise
	finally:
		conn.close()


def reset_password_cli():
	init_db()
	ensure_initial_password()
	conn = sqlite3.connect(get_db_path(), isolation_level=None)
	conn.row_factory = sqlite3.Row
	conn.execute("PRAGMA busy_timeout=5000")
	try:
		conn.execute("BEGIN IMMEDIATE")
		set_setting(conn, "password_hash", generate_password_hash(DEFAULT_PASSWORD))
		set_setting(conn, "must_change_password", "1")
		conn.execute("COMMIT")
	except sqlite3.OperationalError:
		try:
			conn.execute("ROLLBACK")
		except Exception:
			pass
		print("Database is busy, try again")
		sys.exit(1)
	except Exception:
		conn.execute("ROLLBACK")
		raise
	finally:
		conn.close()
	print("Password reset to 'admin', change required")
	log.info("Password reset via CLI")


def get_client_ip():
	return request.remote_addr or "unknown"


def rate_check_and_block(ip):
	now = time.time()
	with rate_lock:
		entry = rate_state.get(ip)
		if entry is not None:
			if entry.get("blocked_until", 0) > now:
				return True
			if entry.get("window_start", 0) + RATE_WINDOW_SECONDS < now:
				del rate_state[ip]
				return False
			if entry.get("failures", 0) >= RATE_MAX_FAILURES:
				entry["blocked_until"] = now + RATE_BLOCK_SECONDS
				log.warning("Rate limit block for ip=%s", ip)
				return True
		return False


def rate_record_failure(ip):
	now = time.time()
	with rate_lock:
		entry = rate_state.get(ip)
		if entry is None or entry.get("window_start", 0) + RATE_WINDOW_SECONDS < now:
			entry = {"window_start": now, "failures": 0, "blocked_until": 0}
			rate_state[ip] = entry
		entry["failures"] = entry.get("failures", 0) + 1
		if entry["failures"] >= RATE_MAX_FAILURES:
			entry["blocked_until"] = now + RATE_BLOCK_SECONDS
			log.warning("Rate limit block for ip=%s", ip)


def rate_reset(ip):
	with rate_lock:
		rate_state.pop(ip, None)


def rate_lazy_cleanup():
	now = time.time()
	with rate_lock:
		stale = []
		for ip, entry in rate_state.items():
			blocked_until = entry.get("blocked_until", 0)
			window_start = entry.get("window_start", 0)
			if blocked_until > now:
				continue
			if window_start + RATE_WINDOW_SECONDS >= now:
				continue
			stale.append(ip)
		for ip in stale:
			del rate_state[ip]


def get_bearer_password():
	header = request.headers.get("Authorization", "")
	parts = header.split(" ", 1)
	if len(parts) != 2:
		return None
	if parts[0].lower() != "bearer":
		return None
	if parts[1] == "":
		return None
	return parts[1]


def check_password(password):
	conn = get_db()
	password_hash = get_setting(conn, "password_hash")
	if password_hash is None:
		return False
	return check_password_hash(password_hash, password)


def require_auth(view):
	@wraps(view)
	def wrapper(*args, **kwargs):
		ip = get_client_ip()
		rate_lazy_cleanup()
		if rate_check_and_block(ip):
			return jsonify({"error": "too_many_attempts"}), 429, {"Retry-After": str(RATE_BLOCK_SECONDS)}

		password = get_bearer_password()
		if password is None:
			rate_record_failure(ip)
			return jsonify({"error": "unauthorized"}), 401
		if not check_password(password):
			rate_record_failure(ip)
			return jsonify({"error": "unauthorized"}), 401

		conn = get_db()
		must_change = get_setting(conn, "must_change_password", "0")
		if must_change == "1" and request.path not in MUST_CHANGE_ALLOWED_PATHS:
			return jsonify({"error": "password_change_required"}), 403

		rate_reset(ip)
		return view(*args, **kwargs)

	return wrapper


def check_change_password_fields(data):
	if not isinstance(data, dict):
		return "body must be a JSON object"
	old = data.get("old")
	new = data.get("new")
	if not isinstance(old, str) or not isinstance(new, str):
		return "old and new must be strings"
	if len(new) < PASSWORD_MIN_LENGTH:
		return "new password too short"
	if new == DEFAULT_PASSWORD:
		return "new password must not be 'admin'"
	if new == old:
		return "new password must differ from old"
	return None


# Tree helpers


def normalize_node(node, depth, detail_holder):
	if depth > 50:
		detail_holder.append("tree depth exceeds 50")
		return None
	if not isinstance(node, dict):
		detail_holder.append("node must be an object")
		return None
	title = node.get("title")
	if not isinstance(title, str):
		detail_holder.append("title must be a string")
		return None
	has_children = "children" in node
	has_url = "url" in node
	if has_children and has_url:
		detail_holder.append("node cannot have both children and url")
		return None
	if has_children:
		children = node.get("children")
		if not isinstance(children, list):
			detail_holder.append("children must be an array")
			return None
		normalized_children = []
		for child in children:
			normalized = normalize_node(child, depth + 1, detail_holder)
			if normalized is None:
				return None
			normalized_children.append(normalized)
		return {"title": title, "children": normalized_children}
	url = node.get("url")
	if not isinstance(url, str):
		detail_holder.append("url must be a string")
		return None
	date_added = node.get("dateAdded")
	if date_added is not None and not isinstance(date_added, (int, float)):
		detail_holder.append("dateAdded must be a number or null")
		return None
	normalized = {"title": title, "url": url}
	if date_added is not None:
		normalized["dateAdded"] = date_added
	return normalized


def validate_tree(tree):
	detail_holder = []
	if not isinstance(tree, list):
		detail_holder.append("tree must be an array")
		return None, detail_holder
	normalized_roots = []
	for root in tree:
		if not isinstance(root, dict):
			detail_holder.append("root must be an object")
			return None, detail_holder
		role = root.get("title")
		if role not in ROOT_FOLDER_ROLES:
			detail_holder.append("unknown root folder role")
			return None, detail_holder
		children = root.get("children", [])
		if not isinstance(children, list):
			detail_holder.append("root children must be an array")
			return None, detail_holder
		normalized_children = []
		for child in children:
			normalized = normalize_node(child, 1, detail_holder)
			if normalized is None:
				return None, detail_holder
			normalized_children.append(normalized)
		normalized_roots.append({"title": role, "children": normalized_children})
	return normalized_roots, detail_holder


def make_key(folder_path, title, url):
	return json.dumps(
		[folder_path, title, url],
		ensure_ascii=False,
		separators=(",", ":"),
	)


def flatten_tree(tree):
	result = {}
	for root in tree:
		role = root.get("title")
		walk_node(root, [role], result)
	return result


def walk_node(node, path, result):
	title = node.get("title")
	if "children" in node:
		for child in node.get("children", []):
			walk_node(child, path, result)
		return
	url = node.get("url")
	folder_path = list(path)
	key = make_key(folder_path, title, url)
	if key in result:
		return
	entry = {
		"folder_path": folder_path,
		"title": title,
		"url": url,
	}
	if "dateAdded" in node:
		entry["dateAdded"] = node["dateAdded"]
	result[key] = entry


def flatten_entries_only(tree):
	result = {}
	for root in tree:
		role = root.get("title")
		walk_entry(root, [role], result)
	return result


def walk_entry(node, path, result):
	title = node.get("title")
	if "children" in node:
		# Skip redundant folder with the same name as its root role
		if len(path) == 1 and title == path[0]:
			for child in node.get("children", []):
				walk_entry(child, path, result)
			return
		for child in node.get("children", []):
			walk_entry(child, path + [title], result)
		return
	url = node.get("url")
	folder_path = list(path)
	key = make_key(folder_path, title, url)
	if key in result:
		return
	entry = {
		"folder_path": folder_path,
		"title": title,
		"url": url,
	}
	if "dateAdded" in node:
		entry["dateAdded"] = node["dateAdded"]
	result[key] = entry


def folder_paths_of(tree):
	paths = set()
	for root in tree:
		role = root.get("title")
		walk_folder(root, [role], paths)
	return paths


def walk_folder(node, path, paths):
	if "children" not in node:
		return
	folder_path = path[:-1] if path else []
	key = make_key(folder_path, node.get("title"), None)
	paths.add(key)
	for child in node.get("children", []):
		walk_folder(child, path + [child.get("title")], paths)


def diff_keys(old_flat, new_flat):
	added = [k for k in new_flat if k not in old_flat]
	removed = [k for k in old_flat if k not in new_flat]
	return added, removed


def materialize_tree(flat_map, folder_keys_order):
	nodes = {}
	for key, entry in flat_map.items():
		node = {"title": entry["title"]}
		if entry.get("url") is not None:
			node["url"] = entry["url"]
			if "dateAdded" in entry:
				node["dateAdded"] = entry["dateAdded"]
		nodes[key] = node
	# Build parent -> children mapping
	children = {}
	roots = {}
	iter_keys = list(flat_map.keys())
	index = 0
	while index < len(iter_keys):
		key = iter_keys[index]
		index += 1
		entry = flat_map[key]
		path = entry["folder_path"]
		if not path:
			roots[entry["title"]] = key
			continue
		parent_path = path[:-1]
		parent_key = make_key(parent_path, path[-1], None)
		if parent_key not in flat_map:
			# Missing parent folder - create implicit
			parent_entry = {
				"folder_path": parent_path,
				"title": path[-1],
				"url": None,
			}
			parent_node = {"title": path[-1]}
			flat_map[parent_key] = parent_entry
			nodes[parent_key] = parent_node
			iter_keys.append(parent_key)
		children.setdefault(parent_key, []).append(key)
	result = []
	for role in ROOT_FOLDER_ROLES:
		if role in roots:
			key = roots[role]
			result.append(build_node(key, nodes, children))
	return result


def build_node(key, nodes, children):
	node = dict(nodes[key])
	if key in children:
		node["children"] = [build_node(c, nodes, children) for c in children[key]]
	return node


# Sync endpoints

def is_slot_locked(conn, browser):
	row = conn.execute("SELECT is_locked FROM slots WHERE id = ?", (browser,)).fetchone()
	return row is not None and row["is_locked"] == 1


def load_canonical(conn):
	row = conn.execute(
		"SELECT tree_json, updated_at FROM canonical WHERE id = 1"
	).fetchone()
	if row is None:
		return [], None
	return json.loads(row["tree_json"]), row["updated_at"]


def load_snapshot(conn, browser):
	row = conn.execute(
		"SELECT tree_json, updated_at FROM snapshots WHERE browser = ?",
		(browser,),
	).fetchone()
	if row is None:
		return None, None
	return json.loads(row["tree_json"]), row["updated_at"]


def load_pending(conn, browser):
	row = conn.execute(
		"SELECT sync_id, canonical_json FROM pending WHERE browser = ?",
		(browser,),
	).fetchone()
	if row is None:
		return None, None
	return row["sync_id"], json.loads(row["canonical_json"])


def save_pending(conn, browser, sync_id, canonical_tree):
	conn.execute(
		"INSERT INTO pending(browser, sync_id, canonical_json) VALUES(?, ?, ?) "
		"ON CONFLICT(browser) DO UPDATE SET sync_id = excluded.sync_id, "
		"canonical_json = excluded.canonical_json",
		(browser, sync_id, json.dumps(canonical_tree, ensure_ascii=False)),
	)


def delete_pending(conn, browser):
	conn.execute("DELETE FROM pending WHERE browser = ?", (browser,))


def count_nodes(tree):
	total = 0
	for root in tree:
		total += count_node(root)
	return total


def count_node(node):
	total = 1
	for child in node.get("children", []):
		total += count_node(child)
	return total


def has_non_root_nodes(tree):
	for root in tree:
		if root.get("children"):
			return True
	return False


def record_history(conn, canonical_tree, added_count, removed_count):
	conn.execute(
		"INSERT INTO history(tree_json, added, removed, created_at) VALUES(?, ?, ?, ?)",
		(
			json.dumps(canonical_tree, ensure_ascii=False),
			added_count,
			removed_count,
			utc_now_iso(),
		),
	)
	conn.execute(
		"DELETE FROM history WHERE id NOT IN "
		"(SELECT id FROM history ORDER BY id DESC LIMIT ?)",
		(HISTORY_LIMIT,),
	)


HISTORY_DEBOUNCE_SECONDS = 120


def record_history_debounced(conn, canonical_tree, added_count, removed_count):
	row = conn.execute(
		"SELECT id, added, removed, created_at FROM history ORDER BY id DESC LIMIT 1"
	).fetchone()
	now = datetime.now(timezone.utc)
	merge = False
	if row is not None:
		try:
			last_created = datetime.strptime(row["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
			if (now - last_created).total_seconds() < HISTORY_DEBOUNCE_SECONDS:
				merge = True
		except Exception:
			merge = False

	if merge:
		prev_added = row["added"] if row["added"] is not None else 0
		prev_removed = row["removed"] if row["removed"] is not None else 0
		conn.execute(
			"UPDATE history SET tree_json = ?, added = ?, removed = ?, created_at = ? WHERE id = ?",
			(
				json.dumps(canonical_tree, ensure_ascii=False),
				prev_added + added_count,
				prev_removed + removed_count,
				utc_now_iso(),
				row["id"],
			),
		)
	else:
		record_history(conn, canonical_tree, added_count, removed_count)


@app.route("/maintenance/export_json", methods=["GET"])
@require_auth
def export_json_endpoint():
	conn = get_db()
	canonical_tree, canonical_updated = load_canonical(conn)
	slots_data = {}
	snapshots_data = {}
	
	for browser in ALLOWED_BROWSERS:
		snapshot_tree, snapshot_updated = load_snapshot(conn, browser)
		if snapshot_tree is not None:
			snapshots_data[browser] = {"tree": snapshot_tree, "updated_at": snapshot_updated}
		row = conn.execute("SELECT comment, client_id, browser_name FROM slots WHERE id = ?", (browser,)).fetchone()
		if row is not None:
			slots_data[browser] = {"comment": row["comment"], "client_id": row["client_id"], "browser_name": row["browser_name"]}
	
	history_rows = conn.execute("SELECT tree_json, added, removed, created_at FROM history ORDER BY id ASC").fetchall()
	history_data = []
	for row in history_rows:
		history_data.append({"tree": json.loads(row["tree_json"]), "added": row["added"], "removed": row["removed"], "created_at": row["created_at"]})
	
	payload = {
		"version": 1,
		"exported_at": utc_now_iso(),
		"canonical": {"tree": canonical_tree, "updated_at": canonical_updated},
		"snapshots": snapshots_data,
		"slots": slots_data,
		"history": history_data,
	}
	
	response = jsonify(payload)
	response.headers["Content-Disposition"] = "attachment; filename=bookmarks-backup.json"
	return response


@app.route("/maintenance/reset_history", methods=["POST"])
@require_auth
def reset_history_endpoint():
	with sync_lock:
		conn = get_db()
		try:
			conn.execute("BEGIN IMMEDIATE")
			conn.execute("DELETE FROM history")
			conn.execute("COMMIT")
		except Exception:
			conn.execute("ROLLBACK")
			raise
	log.info("History cleared")
	return jsonify({"status": "ok"})


@app.route("/maintenance/export_db", methods=["GET"])
@require_auth
def export_db_endpoint():
	tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
	tmp_path = tmp.name
	tmp.close()
	
	try:
		conn = get_db()
		conn.execute("VACUUM INTO ?", (tmp_path,))
		response = send_file(tmp_path, as_attachment=True, download_name="bookmarks-backup.db")
		return response
	finally:
		if os.path.exists(tmp_path):
			os.remove(tmp_path)


@app.route("/maintenance/import_json", methods=["POST"])
@require_auth
def import_json_endpoint():
	data = request.get_json(silent=True)
	if not isinstance(data, dict):
		return jsonify({"error": "bad_request", "detail": "body must be a JSON object"}), 400
	
	canonical = data.get("canonical")
	if not isinstance(canonical, dict) or not isinstance(canonical.get("tree"), list):
		return jsonify({"error": "bad_request", "detail": "invalid canonical tree"}), 400
	
	normalized, detail = validate_tree(canonical["tree"])
	if normalized is None:
		return jsonify({"error": "bad_request", "detail": detail[0] if detail else "invalid canonical tree"}), 400
	
	with sync_lock:
		conn = get_db()
		try:
			conn.execute("BEGIN IMMEDIATE")
			conn.execute("DELETE FROM canonical")
			conn.execute("DELETE FROM history")
			conn.execute("DELETE FROM pending")
			conn.execute("DELETE FROM snapshots")
			
			conn.execute(
				"INSERT INTO canonical(id, tree_json, updated_at) VALUES(1, ?, ?)",
				(json.dumps(normalized, ensure_ascii=False), utc_now_iso()),
			)
			
			snapshots = data.get("snapshots", {})
			if isinstance(snapshots, dict):
				for browser, snap in snapshots.items():
					if browser in ALLOWED_BROWSERS and isinstance(snap, dict) and isinstance(snap.get("tree"), list):
						conn.execute(
							"INSERT INTO snapshots(browser, tree_json, updated_at) VALUES(?, ?, ?) "
							"ON CONFLICT(browser) DO UPDATE SET tree_json = excluded.tree_json, updated_at = excluded.updated_at",
							(browser, json.dumps(snap["tree"], ensure_ascii=False), snap.get("updated_at") or utc_now_iso()),
						)
			
			slots = data.get("slots", {})
			if isinstance(slots, dict):
				for browser, slot in slots.items():
					if browser in ALLOWED_BROWSERS and isinstance(slot, dict):
						conn.execute(
							"INSERT INTO slots(id, comment, client_id, browser_name) VALUES(?, ?, ?, ?) "
							"ON CONFLICT(id) DO UPDATE SET comment = excluded.comment, client_id = excluded.client_id, browser_name = excluded.browser_name",
							(browser, slot.get("comment", ""), slot.get("client_id"), slot.get("browser_name")),
						)
			
			history = data.get("history", [])
			if isinstance(history, list):
				for h in history[:HISTORY_LIMIT]:
					if isinstance(h, dict) and isinstance(h.get("tree"), list):
						conn.execute(
							"INSERT INTO history(tree_json, added, removed, created_at) VALUES(?, ?, ?, ?)",
							(json.dumps(h["tree"], ensure_ascii=False), h.get("added"), h.get("removed"), h.get("created_at") or utc_now_iso()),
						)
			
			conn.execute("COMMIT")
		except Exception:
			conn.execute("ROLLBACK")
			raise
	
	log.info("Imported JSON backup")
	return jsonify({"status": "ok"})


@app.route("/maintenance/import_db", methods=["POST"])
@require_auth
def import_db_endpoint():
	if "file" not in request.files:
		return jsonify({"error": "bad_request", "detail": "file is required"}), 400
	
	file = request.files["file"]
	if not file.filename.endswith(".db"):
		return jsonify({"error": "bad_request", "detail": "file must be a .db file"}), 400
	
	tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
	tmp_path = tmp.name
	tmp.close()
	
	try:
		file.save(tmp_path)
		
		# Verify it's a valid SQLite database
		check_conn = sqlite3.connect(tmp_path)
		try:
			check_conn.execute("SELECT 1 FROM sqlite_master LIMIT 1")
		except Exception:
			return jsonify({"error": "bad_request", "detail": "invalid sqlite file"}), 400
		finally:
			check_conn.close()
		
		db_path = get_db_path()
		backup_path = db_path + ".bak"
		shutil.copy2(db_path, backup_path)

		# Preserve the current password hash
		conn = get_db()
		current_hash = get_setting(conn, "password_hash")

		# Replace the database file
		shutil.copy2(tmp_path, db_path)

		# Remove stale WAL and SHM files
		for ext in ("-wal", "-shm"):
			wal_path = db_path + ext
			if os.path.exists(wal_path):
				os.remove(wal_path)

		# Restore the password hash in the new database
		if current_hash:
			new_conn = sqlite3.connect(db_path)
			try:
				new_conn.execute(
					"INSERT INTO settings(key, value) VALUES(?, ?) "
					"ON CONFLICT(key) DO UPDATE SET value = excluded.value",
					("password_hash", current_hash),
				)
				new_conn.commit()
			except Exception as e:
				log.error("Failed to restore password hash: %s", e)
			finally:
				new_conn.close()

		log.info("Imported SQLite database. Restart required.")
		return jsonify({"status": "ok", "detail": "restart_required"})
	finally:
		if os.path.exists(tmp_path):
			os.remove(tmp_path)


@app.route("/maintenance/vacuum", methods=["POST"])
@require_auth
def vacuum_endpoint():
	with sync_lock:
		conn = get_db()
		# Check for active pending syncs
		pending_row = conn.execute("SELECT 1 FROM pending LIMIT 1").fetchone()
		if pending_row is not None:
			return jsonify({
				"error": "pending_exists",
				"detail": "Cannot vacuum while syncs are pending. Wait or clear pending first."
			}), 409
		try:
			conn.execute("VACUUM")
		except Exception as e:
			log.error("VACUUM failed: %s", e)
			return jsonify({"error": "vacuum_failed"}), 500
	log.info("Database vacuumed")
	return jsonify({"status": "ok"})



@app.route("/sync", methods=["POST"])
@require_auth
def sync_endpoint():
	data = request.get_json(silent=True)
	if not isinstance(data, dict):
		return jsonify({"error": "bad_request", "detail": "body must be a JSON object"}), 400
	browser = data.get("browser")
	if browser not in ALLOWED_BROWSERS:
		return jsonify({"error": "bad_request", "detail": "browser must be a valid slot"}), 400
	if is_slot_locked(get_db(), browser):
		return jsonify({"error": "slot_locked"}), 423
	tree = data.get("tree")
	if not isinstance(tree, list):
		return jsonify({"error": "bad_request", "detail": "tree must be an array"}), 400
	force = bool(data.get("force", False))

	normalized, detail = validate_tree(tree)
	if normalized is None:
		return jsonify({"error": "bad_request", "detail": detail[0] if detail else "invalid tree"}), 400

	client_flat = flatten_entries_only(normalized)
	client_roles = set(root.get("title") for root in normalized)

	with sync_lock:
		conn = get_db()
		try:
			conn.execute("BEGIN IMMEDIATE")
			canonical_tree, canonical_updated = load_canonical(conn)
			snapshot_tree, snapshot_updated = load_snapshot(conn, browser)

			if snapshot_tree is None:
				added_keys = list(client_flat.keys())
				removed_keys = []
			else:
				snapshot_flat = flatten_entries_only(snapshot_tree)
				added_keys, removed_keys = diff_keys(snapshot_flat, client_flat)

				# Do not treat roles missing from the client as deletions.
				removed_keys = [
					k for k in removed_keys
					if snapshot_flat[k]["folder_path"]
					and snapshot_flat[k]["folder_path"][0] in client_roles
				]

			# Count client-side removals against snapshot for mass-delete protection
			removed_count = len(removed_keys)
			snapshot_node_count = count_nodes(snapshot_tree) if snapshot_tree is not None else 0
			empty_tree = not has_non_root_nodes(normalized)

			if not force:
				if snapshot_tree is not None and has_non_root_nodes(snapshot_tree) and empty_tree:
					conn.execute("ROLLBACK")
					return jsonify({"error": "mass_delete_blocked"}), 409
				if (
					removed_count > 50
					and snapshot_node_count > 0
					and removed_count > snapshot_node_count * 0.3
				):
					conn.execute("ROLLBACK")
					return jsonify({"error": "mass_delete_blocked"}), 409

			canonical_flat = flatten_entries_only(canonical_tree)
			canonical_folders = folder_paths_of(canonical_tree)

			# Apply removals first
			for key in removed_keys:
				canonical_flat.pop(key, None)

			# Apply additions
			for key in added_keys:
				canonical_flat[key] = dict(client_flat[key])
				# Restore missing parent folders
				path = client_flat[key]["folder_path"]
				ensure_parents(canonical_flat, path)

			# Preserve existing dateAdded when key already existed in canonical
			for key, entry in client_flat.items():
				if key in canonical_flat and "dateAdded" not in canonical_flat[key] and "dateAdded" in entry:
					canonical_flat[key]["dateAdded"] = entry["dateAdded"]

			new_canonical = materialize_tree(canonical_flat, canonical_folders)

			# Compute add/remove for client
			new_canonical_flat = flatten_entries_only(new_canonical)
			client_add_keys = [k for k in new_canonical_flat if k not in client_flat]
			client_remove_keys = [k for k in client_flat if k not in new_canonical_flat]

			# Filter client add/remove by roles the client actually has.
			client_add_keys = [
				k for k in client_add_keys
				if new_canonical_flat[k]["folder_path"]
				and new_canonical_flat[k]["folder_path"][0] in client_roles
			]
			client_remove_keys = [
				k for k in client_remove_keys
				if client_flat[k]["folder_path"]
				and client_flat[k]["folder_path"][0] in client_roles
			]

			response_add = [entry_for_response(new_canonical_flat[k]) for k in client_add_keys]
			response_remove = [entry_for_response(client_flat[k]) for k in client_remove_keys]

			sync_id = str(uuid.uuid4())
			save_pending(conn, browser, sync_id, new_canonical)
			conn.execute("COMMIT")
		except Exception:
			conn.execute("ROLLBACK")
			raise

	return jsonify(
		{
			"sync_id": sync_id,
			"add": response_add,
			"remove": response_remove,
		}
	)


def ensure_parents(flat_map, folder_path):
	# Ensure each ancestor folder exists as a folder entry
	for i in range(1, len(folder_path) + 1):
		ancestor_path = folder_path[:i]
		parent_path = ancestor_path[:-1]
		name = ancestor_path[-1]
		key = make_key(parent_path, name, None)
		if key not in flat_map:
			flat_map[key] = {
				"folder_path": parent_path,
				"title": name,
				"url": None,
			}
	# Ensure the root folders themselves exist (create with empty parent path)
	if folder_path:
		role = folder_path[0]
		key = make_key([], role, None)
		if key not in flat_map:
			flat_map[key] = {
				"folder_path": [],
				"title": role,
				"url": None,
			}


def entry_for_response(entry):
	result = {
		"folder_path": entry["folder_path"],
		"title": entry["title"],
		"url": entry["url"],
	}
	return result


@app.route("/sync/ack", methods=["POST"])
@require_auth
def sync_ack_endpoint():
	data = request.get_json(silent=True)
	if not isinstance(data, dict):
		return jsonify({"error": "bad_request", "detail": "body must be a JSON object"}), 400
	browser = data.get("browser")
	if browser not in ALLOWED_BROWSERS:
		return jsonify({"error": "bad_request", "detail": "browser must be a valid slot"}), 400
	sync_id = data.get("sync_id")
	if not isinstance(sync_id, str):
		return jsonify({"error": "bad_request", "detail": "sync_id must be a string"}), 400
	client_id = data.get("client_id")
	if not isinstance(client_id, str) or not client_id:
		return jsonify({"error": "bad_request", "detail": "client_id must be a non-empty string"}), 400
	comment = data.get("comment", "")
	if not isinstance(comment, str):
		return jsonify({"error": "bad_request", "detail": "comment must be a string"}), 400
	browser_name = data.get("browser_name")
	if browser_name is not None and not isinstance(browser_name, str):
		return jsonify({"error": "bad_request", "detail": "browser_name must be a string or null"}), 400

	with sync_lock:
		conn = get_db()
		try:
			conn.execute("BEGIN IMMEDIATE")
			row = conn.execute(
				"SELECT client_id FROM slots WHERE id = ?", (browser,)
			).fetchone()
			if row is not None and row["client_id"] and row["client_id"] != client_id:
				conn.execute("ROLLBACK")
				return jsonify({"error": "slot_in_use"}), 409

			pending_id, pending_tree = load_pending(conn, browser)
			if pending_id is None or pending_id != sync_id:
				conn.execute("ROLLBACK")
				return jsonify({"error": "sync_id_mismatch"}), 409

			old_canonical, _ = load_canonical(conn)
			old_flat = flatten_entries_only(old_canonical)
			new_flat = flatten_entries_only(pending_tree)

			# Do not treat roles missing from the client as deletions.
			# Merge: keep old entries whose role the client does not have.
			client_roles = set(root.get("title") for root in pending_tree)
			merged_flat = dict(new_flat)
			for key, entry in old_flat.items():
				if entry["folder_path"] and entry["folder_path"][0] not in client_roles:
					merged_flat[key] = entry

			if merged_flat != new_flat:
				pending_tree = materialize_tree(merged_flat, None)

			added_keys, removed_keys = diff_keys(old_flat, merged_flat)

			canonical_changed = bool(added_keys or removed_keys)

			if canonical_changed:
				conn.execute(
					"INSERT INTO canonical(id, tree_json, updated_at) VALUES(1, ?, ?) "
					"ON CONFLICT(id) DO UPDATE SET tree_json = excluded.tree_json, "
					"updated_at = excluded.updated_at",
					(json.dumps(pending_tree, ensure_ascii=False), utc_now_iso()),
				)
				record_history_debounced(conn, pending_tree, len(added_keys), len(removed_keys))

			conn.execute(
				"INSERT INTO snapshots(browser, tree_json, updated_at) VALUES(?, ?, ?) "
				"ON CONFLICT(browser) DO UPDATE SET tree_json = excluded.tree_json, "
				"updated_at = excluded.updated_at",
				(browser, json.dumps(pending_tree, ensure_ascii=False), utc_now_iso()),
			)
			delete_pending(conn, browser)
			conn.execute(
				"INSERT INTO slots(id, comment, client_id, browser_name) VALUES(?, ?, ?, ?) "
				"ON CONFLICT(id) DO UPDATE SET "
				"comment = excluded.comment, "
				"client_id = COALESCE(slots.client_id, excluded.client_id), "
				"browser_name = COALESCE(excluded.browser_name, slots.browser_name)",
				(browser, comment, client_id, browser_name),
			)
			conn.execute("COMMIT")
		except Exception:
			conn.execute("ROLLBACK")
			raise

	return jsonify({"status": "ok"})


@app.route("/", methods=["GET"])
def index():
	static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
	response = send_from_directory(static_dir, "index.html")
	response.headers["Cache-Control"] = "no-store, must-revalidate"
	response.headers["Pragma"] = "no-cache"
	response.headers["Expires"] = "0"
	return response


@app.route("/static/<path:filename>", methods=["GET"])
def static_files(filename):
	static_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
	response = send_from_directory(static_dir, filename)
	response.headers["Cache-Control"] = "no-store, must-revalidate"
	response.headers["Pragma"] = "no-cache"
	response.headers["Expires"] = "0"
	return response


@app.route("/bookmarks", methods=["GET"])
@require_auth
def bookmarks_endpoint():
	browser = request.args.get("browser")
	if browser is not None:
		if browser not in ALLOWED_BROWSERS:
			return jsonify({"error": "bad_request", "detail": "browser must be a valid slot"}), 400
		conn = get_db()
		snapshot_tree, snapshot_updated = load_snapshot(conn, browser)
		if snapshot_tree is None:
			return jsonify({"error": "not_found"}), 404
		return jsonify(snapshot_tree)
	conn = get_db()
	canonical_tree, _ = load_canonical(conn)
	return jsonify(canonical_tree)


@app.route("/bookmarks/flat", methods=["GET"])
@require_auth
def bookmarks_flat_endpoint():
	conn = get_db()
	result = []
	for browser in ALLOWED_BROWSERS:
		snapshot_tree, _ = load_snapshot(conn, browser)
		if snapshot_tree is None:
			continue
		flat = flatten_entries_only(snapshot_tree)
		for entry in flat.values():
			item = {
				"browser": browser,
				"title": entry["title"],
				"url": entry["url"],
				"folder_path": entry["folder_path"],
				"date_added": entry.get("dateAdded"),
			}
			result.append(item)
	return jsonify(result)


@app.route("/status", methods=["GET"])
@require_auth
def status_endpoint():
	conn = get_db()
	canonical_tree, canonical_updated = load_canonical(conn)
	canonical_flat = flatten_entries_only(canonical_tree)
	response = {
		"canonical": {
			"updated_at": canonical_updated,
			"count": len(canonical_flat),
		},
		"slots": {},
	}
	for browser in ALLOWED_BROWSERS:
		snapshot_tree, snapshot_updated = load_snapshot(conn, browser)
		if snapshot_tree is None:
			continue
		count = len(flatten_entries_only(snapshot_tree))
		row = conn.execute(
			"SELECT comment, client_id, browser_name, is_locked FROM slots WHERE id = ?", (browser,)
		).fetchone()
		comment = row["comment"] if row is not None else ""
		client_id = row["client_id"] if row is not None else None
		browser_name = row["browser_name"] if row is not None else None
		locked_val = row["is_locked"] if row is not None else 0
		pending_row = conn.execute("SELECT 1 FROM pending WHERE browser = ?", (browser,)).fetchone()
		has_pending = pending_row is not None
		response["slots"][browser] = {
			"comment": comment,
			"client_id": client_id,
			"browser_name": browser_name,
			"updated_at": snapshot_updated,
			"count": count,
			"is_locked": bool(locked_val),
			"has_pending": has_pending,
		}
	return jsonify(response)


@app.route("/slot/<browser>/lock", methods=["POST"])
@require_auth
def lock_slot_endpoint(browser):
	if browser not in ALLOWED_BROWSERS:
		return jsonify({"error": "bad_request", "detail": "browser must be a valid slot"}), 400
	with sync_lock:
		conn = get_db()
		try:
			conn.execute("BEGIN IMMEDIATE")
			conn.execute("UPDATE slots SET is_locked = 1 WHERE id = ?", (browser,))
			conn.execute("COMMIT")
		except Exception:
			conn.execute("ROLLBACK")
			raise
	log.info("Slot locked: %s", browser)
	return jsonify({"status": "ok"})


@app.route("/slot/<browser>/unlock", methods=["POST"])
@require_auth
def unlock_slot_endpoint(browser):
	if browser not in ALLOWED_BROWSERS:
		return jsonify({"error": "bad_request", "detail": "browser must be a valid slot"}), 400
	with sync_lock:
		conn = get_db()
		try:
			conn.execute("BEGIN IMMEDIATE")
			conn.execute("UPDATE slots SET is_locked = 0 WHERE id = ?", (browser,))
			conn.execute("COMMIT")
		except Exception:
			conn.execute("ROLLBACK")
			raise
	log.info("Slot unlocked: %s", browser)
	return jsonify({"status": "ok"})


@app.route("/slots/<browser>", methods=["POST"])
@require_auth
def slot_comment_endpoint(browser):
	if browser not in ALLOWED_BROWSERS:
		return jsonify({"error": "bad_request", "detail": "browser must be a valid slot"}), 400
	data = request.get_json(silent=True)
	if not isinstance(data, dict):
		return jsonify({"error": "bad_request", "detail": "body must be a JSON object"}), 400
	comment = data.get("comment")
	if not isinstance(comment, str):
		return jsonify({"error": "bad_request", "detail": "comment must be a string"}), 400
	conn = get_db()
	try:
		conn.execute("BEGIN IMMEDIATE")
		conn.execute(
			"INSERT INTO slots(id, comment) VALUES(?, ?) "
			"ON CONFLICT(id) DO UPDATE SET comment = excluded.comment",
			(browser, comment),
		)
		conn.execute("COMMIT")
	except Exception:
		conn.execute("ROLLBACK")
		raise
	return jsonify({"status": "ok"})

@app.route("/history", methods=["GET"])
@require_auth
def history_endpoint():
	conn = get_db()
	rows = conn.execute(
		"SELECT id, created_at, added, removed FROM history ORDER BY id DESC LIMIT ?",
		(HISTORY_LIMIT,),
	).fetchall()
	result = []
	for row in rows:
		result.append(
			{
				"id": row["id"],
				"created_at": row["created_at"],
				"added": row["added"],
				"removed": row["removed"],
			}
		)
	return jsonify(result)


@app.route("/slot/<browser>/unbind", methods=["POST"])
@require_auth
def unbind_endpoint(browser):
	if browser not in ALLOWED_BROWSERS:
		return jsonify({"error": "bad_request", "detail": "browser must be a valid slot"}), 400
	with sync_lock:
		conn = get_db()
		try:
			conn.execute("BEGIN IMMEDIATE")
			conn.execute("UPDATE slots SET client_id = NULL WHERE id = ?", (browser,))
			conn.execute("COMMIT")
		except Exception:
			conn.execute("ROLLBACK")
			raise
	log.info("Unbind slot=%s", browser)
	return jsonify({"status": "ok"})


@app.route("/slot/<browser>/clear_pending", methods=["POST"])
@require_auth
def clear_pending_endpoint(browser):
	if browser not in ALLOWED_BROWSERS:
		return jsonify({"error": "bad_request", "detail": "browser must be a valid slot"}), 400
	with sync_lock:
		conn = get_db()
		try:
			conn.execute("BEGIN IMMEDIATE")
			delete_pending(conn, browser)
			conn.execute("COMMIT")
		except Exception:
			conn.execute("ROLLBACK")
			raise
	log.info("Pending cleared for slot=%s", browser)
	return jsonify({"status": "ok"})


@app.route("/reset/<browser>", methods=["POST"])
@require_auth
def reset_endpoint(browser):
	if browser not in ALLOWED_BROWSERS:
		return jsonify({"error": "bad_request", "detail": "browser must be a valid slot"}), 400
	with sync_lock:
		conn = get_db()
		try:
			conn.execute("BEGIN IMMEDIATE")
			conn.execute("DELETE FROM snapshots WHERE browser = ?", (browser,))
			delete_pending(conn, browser)
			conn.execute("COMMIT")
		except Exception:
			conn.execute("ROLLBACK")
			raise
	log.info("Snapshot reset for browser=%s", browser)
	return jsonify({"status": "ok"})


@app.route("/reset/canonical", methods=["POST"])
@require_auth
def reset_canonical_endpoint():
	with sync_lock:
		conn = get_db()
		try:
			conn.execute("BEGIN IMMEDIATE")
			conn.execute("DELETE FROM canonical")
			conn.execute("DELETE FROM history")
			conn.execute("DELETE FROM pending")
			conn.execute("DELETE FROM snapshots")  # [ADDED] Prevent mass deletion on next sync
			conn.execute("COMMIT")
		except Exception:
			conn.execute("ROLLBACK")
			raise
	log.info("Canonical tree, history and snapshots reset")
	return jsonify({"status": "ok"})


@app.route("/rollback/<int:history_id>", methods=["POST"])
@require_auth
def rollback_endpoint(history_id):
	with sync_lock:
		conn = get_db()
		try:
			conn.execute("BEGIN IMMEDIATE")
			row = conn.execute(
				"SELECT tree_json FROM history WHERE id = ?",
				(history_id,),
			).fetchone()
			if row is None:
				conn.execute("ROLLBACK")
				return jsonify({"error": "not_found"}), 404

			target_tree = json.loads(row["tree_json"])

			old_canonical, _ = load_canonical(conn)
			old_flat = flatten_entries_only(old_canonical)
			new_flat = flatten_entries_only(target_tree)
			added_keys, removed_keys = diff_keys(old_flat, new_flat)

			conn.execute(
				"INSERT INTO canonical(id, tree_json, updated_at) VALUES(1, ?, ?) "
				"ON CONFLICT(id) DO UPDATE SET tree_json = excluded.tree_json, "
				"updated_at = excluded.updated_at",
				(json.dumps(target_tree, ensure_ascii=False), utc_now_iso()),
			)
			record_history(conn, target_tree, len(added_keys), len(removed_keys))

			# Clear pending for all browsers
			conn.execute("DELETE FROM pending")
			conn.execute("COMMIT")
		except Exception:
			conn.execute("ROLLBACK")
			raise
	log.info("Rollback to history id=%s", history_id)
	return jsonify({"status": "ok"})


@app.route("/health", methods=["GET"])
def health():
	return jsonify({"status": "ok"})


@app.route("/auth/status", methods=["GET"])
def auth_status():
	conn = get_db()
	must_change = get_setting(conn, "must_change_password", "0")
	return jsonify({"must_change": must_change == "1"})


@app.route("/auth/change", methods=["POST"])
def auth_change():
	ip = get_client_ip()
	rate_lazy_cleanup()
	if rate_check_and_block(ip):
		return jsonify({"error": "too_many_attempts"}), 429, {"Retry-After": str(RATE_BLOCK_SECONDS)}

	data = request.get_json(silent=True)
	detail = check_change_password_fields(data)
	if detail is not None:
		return jsonify({"error": "bad_request", "detail": detail}), 400

	conn = get_db()
	password_hash = get_setting(conn, "password_hash")
	if password_hash is None or not check_password_hash(password_hash, data["old"]):
		rate_record_failure(ip)
		return jsonify({"error": "unauthorized"}), 401

	try:
		conn.execute("BEGIN IMMEDIATE")
		set_setting(conn, "password_hash", generate_password_hash(data["new"]))
		set_setting(conn, "must_change_password", "0")
		conn.execute("COMMIT")
	except Exception:
		conn.execute("ROLLBACK")
		raise

	rate_reset(ip)
	log.info("Password changed from ip=%s", ip)
	return jsonify({"status": "ok"})


@app.errorhandler(HTTPException)
def handle_http_exception(exc):
	code = exc.code or 500
	mapping = {
		400: "bad_request",
		401: "unauthorized",
		403: "password_change_required",
		404: "not_found",
		405: "method_not_allowed",
		409: "mass_delete_blocked",
		413: "payload_too_large",
		429: "too_many_attempts",
	}
	error = mapping.get(code, "error")
	response = jsonify({"error": error})
	response.status_code = code
	if code == 429:
		response.headers["Retry-After"] = str(RATE_BLOCK_SECONDS)
	return response


@app.errorhandler(Exception)
def handle_unexpected_exception(exc):
	if isinstance(exc, HTTPException):
		return handle_http_exception(exc)
	log.exception("Unhandled exception: %s", exc)
	return jsonify({"error": "internal_error"}), 500


if __name__ == "__main__":
	parser = argparse.ArgumentParser(description="Bookmarks sync server CLI")
	parser.add_argument(
		"--reset-password",
		action="store_true",
		help="Reset password to 'admin' and require change",
	)
	args = parser.parse_args()
	if args.reset_password:
		reset_password_cli()
	else:
		parser.print_help()
		sys.exit(0)
else:
	init_db()
	ensure_initial_password()