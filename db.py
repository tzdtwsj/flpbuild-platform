import json
import os
import posixpath
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import config


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def utc_after(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(timespec="seconds")


GLOBAL_COMMAND_SETTINGS = (
    ("global_pre_prepare_text", "PREPARE 前"),
    ("global_post_prepare_text", "PREPARE 后"),
    ("global_pre_build_text", "BUILD 前"),
    ("global_post_build_text", "BUILD 后"),
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS machines (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK (kind IN ('build', 'source')),
    name TEXT NOT NULL,
    host TEXT NOT NULL,
    port INTEGER NOT NULL DEFAULT 22,
    username TEXT NOT NULL,
    password_enc TEXT,
    private_key_enc TEXT,
    passphrase_enc TEXT,
    remote_dir TEXT NOT NULL,
    notes TEXT,
    source_name TEXT NOT NULL DEFAULT 'main',
    pgp_key_enc TEXT,
    pgp_passphrase_enc TEXT,
    python_min_version TEXT NOT NULL DEFAULT '3.10',
    python_modules TEXT NOT NULL DEFAULT '',
    system_commands TEXT NOT NULL DEFAULT '',
    transfer_mode TEXT NOT NULL DEFAULT 'auto',
    max_concurrent_builds INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS packages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    version TEXT NOT NULL,
    arch TEXT NOT NULL DEFAULT 'x86_64',
    description TEXT,
    license TEXT,
    builder TEXT,
    homepage TEXT,
    depends_json TEXT NOT NULL DEFAULT '{}',
    breaks_json TEXT NOT NULL DEFAULT '{}',
    sources_text TEXT NOT NULL DEFAULT '',
    prepare_text TEXT NOT NULL DEFAULT '',
    build_text TEXT NOT NULL DEFAULT '',
    prevent_file_text TEXT NOT NULL DEFAULT '',
    triggers_text TEXT NOT NULL DEFAULT '',
    exclude_text TEXT NOT NULL DEFAULT '',
    src_dir TEXT NOT NULL DEFAULT 'src',
    dist_dir TEXT NOT NULL DEFAULT 'dist',
    hooks_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT,
    UNIQUE(name, version, arch)
);

CREATE TABLE IF NOT EXISTS builds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    package_id INTEGER,
    package_name TEXT NOT NULL,
    package_version TEXT NOT NULL,
    package_arch TEXT NOT NULL,
    machine_id INTEGER,
    machine_name TEXT,
    spec_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    progress INTEGER NOT NULL DEFAULT 0,
    progress_message TEXT,
    log_path TEXT,
    artifact_path TEXT,
    artifact_name TEXT,
    artifact_size INTEGER,
    artifact_sha256 TEXT,
    error TEXT,
    remote_workdir TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    expires_at TEXT,
    artifact_deleted INTEGER NOT NULL DEFAULT 0,
    keep_remote INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    retry_of INTEGER
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS source_uploads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    build_id INTEGER NOT NULL,
    machine_id INTEGER,
    machine_name TEXT,
    status TEXT NOT NULL DEFAULT 'queued',
    remote_path TEXT,
    message TEXT,
    log TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_builds_status ON builds(status);
CREATE INDEX IF NOT EXISTS idx_builds_created ON builds(created_at);
CREATE INDEX IF NOT EXISTS idx_builds_package ON builds(package_id);
CREATE INDEX IF NOT EXISTS idx_uploads_build ON source_uploads(build_id);
CREATE INDEX IF NOT EXISTS idx_machines_kind ON machines(kind);
"""


@contextmanager
def connection():
    os.makedirs(os.path.dirname(config.DB_PATH), exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


MIGRATIONS = {
    "machines": {
        "source_name": "TEXT NOT NULL DEFAULT 'main'",
        "pgp_key_enc": "TEXT",
        "pgp_passphrase_enc": "TEXT",
        "python_min_version": "TEXT NOT NULL DEFAULT '3.10'",
        "python_modules": "TEXT NOT NULL DEFAULT ''",
        "system_commands": "TEXT NOT NULL DEFAULT ''",
        "transfer_mode": "TEXT NOT NULL DEFAULT 'auto'",
        "max_concurrent_builds": "INTEGER NOT NULL DEFAULT 0",
    },
    "builds": {
        "keep_remote": "INTEGER NOT NULL DEFAULT 0",
        "cancel_requested": "INTEGER NOT NULL DEFAULT 0",
        "retry_of": "INTEGER",
    },
    "packages": {
        "prevent_file_text": "TEXT NOT NULL DEFAULT ''",
        "triggers_text": "TEXT NOT NULL DEFAULT ''",
        "exclude_text": "TEXT NOT NULL DEFAULT ''",
    },
}


def _migrate(db):
    for table, columns in MIGRATIONS.items():
        existing = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
        for column, definition in columns.items():
            if column not in existing:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db():
    with connection() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
        _migrate(db)


def _query(sql, params=()):
    with connection() as db:
        return [dict(row) for row in db.execute(sql, params).fetchall()]


def _query_one(sql, params=()):
    with connection() as db:
        row = db.execute(sql, params).fetchone()
        return dict(row) if row is not None else None


def _insert(table, allowed, fields, defaults=None):
    data = dict(defaults or {})
    data.update({key: value for key, value in fields.items() if key in allowed})
    columns = ", ".join(data.keys())
    placeholders = ", ".join(["?"] * len(data))
    with connection() as db:
        cursor = db.execute(
            f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
            list(data.values()),
        )
        return cursor.lastrowid


def _update(table, allowed, row_id, fields):
    data = {key: value for key, value in fields.items() if key in allowed}
    if not data:
        return
    assignments = ", ".join(key + " = ?" for key in data)
    with connection() as db:
        db.execute(
            f"UPDATE {table} SET {assignments} WHERE id = ?",
            list(data.values()) + [row_id],
        )


MACHINE_FIELDS = (
    "kind", "name", "host", "port", "username", "password_enc",
    "private_key_enc", "passphrase_enc", "remote_dir", "notes",
    "source_name", "pgp_key_enc", "pgp_passphrase_enc",
    "python_min_version", "python_modules", "system_commands",
    "transfer_mode", "max_concurrent_builds", "updated_at",
)


def list_machines(kind=None):
    if kind:
        return _query("SELECT * FROM machines WHERE kind = ? ORDER BY name", (kind,))
    return _query("SELECT * FROM machines ORDER BY kind, name")


def get_machine(machine_id):
    return _query_one("SELECT * FROM machines WHERE id = ?", (machine_id,))


def create_machine(fields):
    data = dict(fields)
    data.setdefault("max_concurrent_builds", 0)
    data["created_at"] = utc_now()
    return _insert("machines", set(MACHINE_FIELDS) | {"created_at"}, data)


def update_machine(machine_id, fields):
    data = dict(fields)
    data["updated_at"] = utc_now()
    _update("machines", set(MACHINE_FIELDS), machine_id, data)


def delete_machine(machine_id):
    with connection() as db:
        db.execute("DELETE FROM machines WHERE id = ?", (machine_id,))


PACKAGE_FIELDS = (
    "name", "version", "arch", "description", "license", "builder",
    "homepage", "depends_json", "breaks_json", "sources_text",
    "prepare_text", "build_text", "prevent_file_text", "triggers_text", "exclude_text", "src_dir", "dist_dir",
    "hooks_json", "updated_at",
)


def list_packages():
    return _query("SELECT * FROM packages ORDER BY name, version")


def get_package(package_id):
    return _query_one("SELECT * FROM packages WHERE id = ?", (package_id,))


def package_exists(name, version, arch, exclude_id=None):
    if exclude_id:
        row = _query_one(
            "SELECT id FROM packages WHERE name = ? AND version = ? AND arch = ? AND id != ?",
            (name, version, arch, exclude_id),
        )
    else:
        row = _query_one(
            "SELECT id FROM packages WHERE name = ? AND version = ? AND arch = ?",
            (name, version, arch),
        )
    return row is not None


def create_package(fields):
    data = dict(fields)
    data.setdefault("description", "")
    data.setdefault("license", "")
    data.setdefault("builder", "")
    data.setdefault("homepage", "")
    data.setdefault("depends_json", "{}")
    data.setdefault("breaks_json", "{}")
    data.setdefault("sources_text", "")
    data.setdefault("prepare_text", "")
    data.setdefault("build_text", "")
    data.setdefault("prevent_file_text", "")
    data.setdefault("triggers_text", "")
    data.setdefault("exclude_text", "")
    data.setdefault("src_dir", "src")
    data.setdefault("dist_dir", "dist")
    data.setdefault("hooks_json", "{}")
    data["created_at"] = utc_now()
    return _insert(
        "packages", set(PACKAGE_FIELDS) | {"created_at"}, data
    )


def update_package(package_id, fields):
    data = dict(fields)
    data["updated_at"] = utc_now()
    _update("packages", set(PACKAGE_FIELDS), package_id, data)


def delete_package(package_id):
    with connection() as db:
        db.execute("DELETE FROM packages WHERE id = ?", (package_id,))


def package_to_spec(package):
    """把 packages 表的一行转换成远程构建脚本使用的 JSON 规格。"""
    try:
        dependencies = json.loads(package.get("depends_json") or "{}")
    except json.JSONDecodeError:
        dependencies = {}
    try:
        breaks = json.loads(package.get("breaks_json") or "{}")
    except json.JSONDecodeError:
        breaks = {}
    try:
        hooks = json.loads(package.get("hooks_json") or "{}")
    except json.JSONDecodeError:
        hooks = {}
    if not isinstance(dependencies, dict):
        dependencies = {}
    if not isinstance(breaks, dict):
        breaks = {}
    if not isinstance(hooks, dict):
        hooks = {}
    prepare = split_commands(package.get("prepare_text") or "")
    build = split_commands(package.get("build_text") or "")
    prepare = (
        split_commands(get_setting("global_pre_prepare_text") or "")
        + prepare
        + split_commands(get_setting("global_post_prepare_text") or "")
    )
    build = (
        split_commands(get_setting("global_pre_build_text") or "")
        + build
        + split_commands(get_setting("global_post_build_text") or "")
    )
    return {
        "meta_version": 1,
        "name": package["name"],
        "version": package["version"],
        "architecture": package["arch"],
        "description": package.get("description") or "",
        "license": package.get("license") or "",
        "builder": package.get("builder") or "",
        "homepage": package.get("homepage") or "",
        "dependencies": dependencies,
        "breaks": breaks,
        "sources": split_commands(package.get("sources_text") or ""),
        "prepare": prepare,
        "build": build,
        "prevent_file": split_commands(package.get("prevent_file_text") or ""),
        "triggers": normalize_triggers(split_items(package.get("triggers_text") or "")),
        "exclude": merge_exclude_patterns(
            split_items(get_setting("global_exclude_text") or ""),
            split_items(package.get("exclude_text") or ""),
        ),
        "src_dir": package.get("src_dir") or "src",
        "dist_dir": package.get("dist_dir") or "dist",
        "hooks": {name: value for name, value in hooks.items() if value and str(value).strip()},
    }


def split_commands(text):
    commands = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            commands.append(stripped)
    return commands


def split_items(text):
    """把每行一项的文本拆成列表，保留以 # 开头的值。"""
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


def merge_exclude_patterns(global_patterns, package_patterns):
    """合并全局与包级 EXCLUDE，规范化后去重保序。"""
    result = []
    seen = set()
    for item in list(global_patterns or []) + list(package_patterns or []):
        value = str(item).strip().replace("\\", "/")
        while value.startswith("./"):
            value = value[2:]
        value = value.lstrip("/").strip("/")
        if not value or value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def normalize_triggers(items):
    """与 fmpm 的 v1 触发器规则一致：去空、规范化绝对路径并去重保序。"""
    result = []
    seen = set()
    for item in items or []:
        value = str(item).strip()
        if not value:
            continue
        if value.startswith("/"):
            value = posixpath.normpath(value)
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


BUILD_FIELDS = (
    "package_id", "package_name", "package_version", "package_arch",
    "machine_id", "machine_name", "spec_json", "status", "progress",
    "progress_message", "log_path", "artifact_path", "artifact_name",
    "artifact_size", "artifact_sha256", "error", "remote_workdir",
    "started_at", "finished_at", "expires_at", "artifact_deleted",
    "keep_remote", "cancel_requested", "retry_of",
)


def create_build(fields):
    data = dict(fields)
    data.setdefault("status", "queued")
    data.setdefault("progress", 0)
    data.setdefault("artifact_deleted", 0)
    data.setdefault("keep_remote", 0)
    data.setdefault("cancel_requested", 0)
    data["created_at"] = utc_now()
    return _insert(
        "builds", set(BUILD_FIELDS) | {"created_at"}, data
    )


def get_build(build_id):
    return _query_one("SELECT * FROM builds WHERE id = ?", (build_id,))


def delete_build(build_id):
    with connection() as db:
        db.execute("DELETE FROM source_uploads WHERE build_id = ?", (build_id,))
        db.execute("DELETE FROM builds WHERE id = ?", (build_id,))


def list_builds(status=None, package_id=None, limit=200):
    conditions = []
    params = []
    if status:
        conditions.append("status = ?")
        params.append(status)
    if package_id:
        conditions.append("package_id = ?")
        params.append(package_id)
    where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    params.append(limit)
    return _query(
        f"SELECT * FROM builds {where} ORDER BY id DESC LIMIT ?", tuple(params)
    )


def update_build(build_id, fields):
    _update("builds", set(BUILD_FIELDS), build_id, fields)


def count_running_builds(machine_id):
    return _query_one(
        "SELECT COUNT(*) AS count FROM builds WHERE machine_id = ? AND status = 'running'",
        (machine_id,),
    )["count"]


def list_queued_builds(machine_id):
    return _query(
        "SELECT * FROM builds WHERE machine_id = ? AND status = 'queued' ORDER BY id",
        (machine_id,),
    )


def list_machines_with_queued_builds():
    return _query(
        "SELECT DISTINCT machine_id FROM builds WHERE status = 'queued' AND machine_id IS NOT NULL"
    )


def claim_queued_build(build_id):
    """原子地把排队中的构建标记为 running，成功返回 True。"""
    with connection() as db:
        cursor = db.execute(
            "UPDATE builds SET status = 'running', started_at = ?, progress = 2, "
            "progress_message = ?, error = NULL "
            "WHERE id = ? AND status = 'queued'",
            (utc_now(), "连接构建机器", build_id),
        )
        return cursor.rowcount == 1


def cancel_queued_build(build_id):
    """原子地取消排队中的构建；如果已被调度器启动则返回 False。"""
    with connection() as db:
        cursor = db.execute(
            "UPDATE builds SET status = 'cancelled', progress_message = ?, "
            "error = NULL, finished_at = ? WHERE id = ? AND status = 'queued'",
            ("已取消", utc_now(), build_id),
        )
        return cursor.rowcount == 1


def mark_interrupted_builds():
    now = utc_now()
    with connection() as db:
        db.execute(
            "UPDATE builds SET status = 'failed', error = ?, progress_message = ?, finished_at = ? "
            "WHERE status = 'running'",
            ("平台重启，构建中断", "平台重启，构建中断", now),
        )
        db.execute(
            "UPDATE source_uploads SET status = 'failed', message = ?, finished_at = ? "
            "WHERE status = 'running'",
            ("平台重启，上传中断", now),
        )


def list_expired_builds(now=None):
    now = now or utc_now()
    return _query(
        "SELECT * FROM builds WHERE expires_at IS NOT NULL AND expires_at <= ? "
        "AND artifact_deleted = 0 AND artifact_path IS NOT NULL",
        (now,),
    )


UPLOAD_FIELDS = (
    "build_id", "machine_id", "machine_name", "status", "remote_path",
    "message", "log", "finished_at",
)


def create_source_upload(fields):
    data = dict(fields)
    data.setdefault("status", "queued")
    data["created_at"] = utc_now()
    return _insert(
        "source_uploads", set(UPLOAD_FIELDS) | {"created_at"}, data
    )


def get_source_upload(upload_id):
    return _query_one("SELECT * FROM source_uploads WHERE id = ?", (upload_id,))


def update_source_upload(upload_id, fields):
    _update("source_uploads", set(UPLOAD_FIELDS), upload_id, fields)


def list_source_uploads(build_id=None, limit=200):
    if build_id:
        return _query(
            "SELECT * FROM source_uploads WHERE build_id = ? ORDER BY id DESC LIMIT ?",
            (build_id, limit),
        )
    return _query(
        "SELECT * FROM source_uploads ORDER BY id DESC LIMIT ?", (limit,)
    )


def count_running_source_uploads(machine_id):
    return _query_one(
        "SELECT COUNT(*) AS count FROM source_uploads WHERE machine_id = ? AND status = 'running'",
        (machine_id,),
    )["count"]


def list_queued_source_uploads(machine_id):
    return _query(
        "SELECT * FROM source_uploads WHERE machine_id = ? AND status = 'queued' ORDER BY id",
        (machine_id,),
    )


def list_machines_with_queued_source_uploads():
    return _query(
        "SELECT DISTINCT machine_id FROM source_uploads "
        "WHERE status = 'queued' AND machine_id IS NOT NULL"
    )


def claim_queued_source_upload(upload_id):
    """原子地把排队中的源上传标记为 running，成功返回 True。"""
    with connection() as db:
        cursor = db.execute(
            "UPDATE source_uploads SET status = 'running', message = ? "
            "WHERE id = ? AND status = 'queued'",
            ("准备上传", upload_id),
        )
        return cursor.rowcount == 1


def active_jobs_for_machine(machine_id):
    build_count = _query_one(
        "SELECT COUNT(*) AS count FROM builds WHERE machine_id = ? AND status IN ('queued', 'running')",
        (machine_id,),
    )["count"]
    upload_count = _query_one(
        "SELECT COUNT(*) AS count FROM source_uploads WHERE machine_id = ? AND status IN ('queued', 'running')",
        (machine_id,),
    )["count"]
    return build_count + upload_count


def get_setting(key, default=None):
    row = _query_one("SELECT value FROM settings WHERE key = ?", (key,))
    return row["value"] if row is not None else default


def set_setting(key, value):
    with connection() as db:
        db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def dashboard_stats():
    def scalar(sql, params=()):
        return _query_one(sql, params)["c"]

    return {
        "build_machines": scalar("SELECT COUNT(*) AS c FROM machines WHERE kind = 'build'"),
        "source_machines": scalar("SELECT COUNT(*) AS c FROM machines WHERE kind = 'source'"),
        "packages": scalar("SELECT COUNT(*) AS c FROM packages"),
        "builds": scalar("SELECT COUNT(*) AS c FROM builds"),
        "running": scalar("SELECT COUNT(*) AS c FROM builds WHERE status IN ('queued', 'running')"),
        "success": scalar("SELECT COUNT(*) AS c FROM builds WHERE status = 'success'"),
        "failed": scalar("SELECT COUNT(*) AS c FROM builds WHERE status = 'failed'"),
        "artifacts": scalar(
            "SELECT COUNT(*) AS c FROM builds WHERE artifact_deleted = 0 AND artifact_path IS NOT NULL"
        ),
    }
