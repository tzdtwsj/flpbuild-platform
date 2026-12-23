import json
import os
import posixpath
import re
import secrets
import socket
import tempfile
import zlib
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from flask import (
    Flask,
    Response,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.serving import make_server

import builder_worker
import config
import crypto
import db
import pkgmeta
import retention
import source_ops
import source_repo
import source_view
import ssh_utils
import transfer

HOOK_NAMES = [
    "pre_install", "post_install", "pre_remove", "post_remove",
    "pre_purge", "post_purge", "pre_upgrade", "post_upgrade", "trigger",
]
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._-]*$")
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._!-]*$")
ARCH_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*$")

STATUS_LABELS = {
    "queued": "排队中",
    "running": "运行中",
    "success": "成功",
    "failed": "失败",
    "cancelled": "已取消",
}


def _load_secret_key():
    path = config.SECRET_KEY_FILE
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    value = secrets.token_hex(32)
    with open(path, "w", encoding="utf-8") as f:
        f.write(value)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return value


app = Flask(__name__)
app.secret_key = _load_secret_key()
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

db.init_db()
db.mark_interrupted_builds()
builder_worker.dispatch_all()
retention.start_retention_loop()


def _local_time(value):
    if not value:
        return "-"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return value
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(ZoneInfo(config.TIMEZONE)).strftime("%Y-%m-%d %H:%M:%S")


def _human_size(value):
    if value is None:
        return "-"
    try:
        size = float(value)
    except (TypeError, ValueError):
        return "-"
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GiB"


def _pretty_json(value):
    try:
        return json.dumps(json.loads(value or "{}"), ensure_ascii=False, indent=2)
    except (TypeError, json.JSONDecodeError):
        return value or ""


app.jinja_env.filters["datetimefmt"] = _local_time
app.jinja_env.filters["filesize"] = _human_size
app.jinja_env.filters["prettyjson"] = _pretty_json


@app.context_processor
def inject_globals():
    return {
        "retention_days": config.RETENTION_DAYS,
        "status_labels": STATUS_LABELS,
        "hook_names": HOOK_NAMES,
        "logged_in": bool(session.get("authenticated")),
    }


def _parse_json_object(field_name, label, errors):
    raw = (request.form.get(field_name) or "").strip()
    if raw == "":
        return {}, raw
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        errors.append(f"{label} 不是合法 JSON: {e}")
        return {}, raw
    if not isinstance(parsed, dict):
        errors.append(f"{label} 必须是 JSON 对象")
        return {}, raw
    return parsed, raw


def _package_form_data():
    errors = []
    name = (request.form.get("name") or "").strip()
    version = (request.form.get("version") or "").strip()
    arch = (request.form.get("arch") or "x86_64").strip()
    if not NAME_RE.match(name):
        errors.append("软件包名称只能包含字母、数字以及 + . _ -，且必须以字母或数字开头")
    if not VERSION_RE.match(version):
        errors.append("版本号格式不正确")
    if not ARCH_RE.match(arch):
        errors.append("架构名称格式不正确")
    depends, _ = _parse_json_object("depends_json", "依赖 (depends)", errors)
    breaks, _ = _parse_json_object("breaks_json", "冲突 (breaks)", errors)
    src_dir = (request.form.get("src_dir") or "src").strip() or "src"
    dist_dir = (request.form.get("dist_dir") or "dist").strip() or "dist"
    for field, value in (("src_dir", src_dir), ("dist_dir", dist_dir)):
        if os.path.isabs(value) or ".." in value.replace("\\", "/").split("/"):
            errors.append(f"{field} 必须是相对路径，不能包含 ..")

    hooks = {}
    for hook_name in HOOK_NAMES:
        value = request.form.get("hook_" + hook_name) or ""
        if value.strip():
            hooks[hook_name] = value

    data = {
        "name": name,
        "version": version,
        "arch": arch,
        "description": (request.form.get("description") or "").strip(),
        "license": (request.form.get("license") or "").strip(),
        "builder": (request.form.get("builder") or "").strip(),
        "homepage": (request.form.get("homepage") or "").strip(),
        "depends_json": json.dumps(depends, ensure_ascii=False),
        "breaks_json": json.dumps(breaks, ensure_ascii=False),
        "sources_text": request.form.get("sources_text") or "",
        "prepare_text": request.form.get("prepare_text") or "",
        "build_text": request.form.get("build_text") or "",
        "prevent_file_text": request.form.get("prevent_file_text") or "",
        "triggers_text": request.form.get("triggers_text") or "",
        "exclude_text": request.form.get("exclude_text") or "",
        "src_dir": src_dir,
        "dist_dir": dist_dir,
        "hooks_json": json.dumps(hooks, ensure_ascii=False),
    }
    return data, errors


def _package_form_values(package=None):
    if request.method == "POST":
        values = dict(request.form)
        hooks = {
            name: request.form.get("hook_" + name) or ""
            for name in HOOK_NAMES
        }
        return values, hooks
    if package is None:
        return {
            "name": "", "version": "", "arch": "x86_64", "description": "",
            "license": "", "builder": "", "homepage": "", "depends_json": "{}",
            "breaks_json": "{}", "sources_text": "", "prepare_text": "",
            "build_text": "", "prevent_file_text": "", "triggers_text": "",
            "exclude_text": "", "src_dir": "src", "dist_dir": "dist",
        }, {}
    try:
        hooks = json.loads(package.get("hooks_json") or "{}")
    except json.JSONDecodeError:
        hooks = {}
    values = dict(package)
    return values, hooks if isinstance(hooks, dict) else {}


def _split_form_list(value):
    if not value:
        return []
    return [item.strip() for item in re.split(r"[,\n]+", value) if item.strip()]


def _machine_form_values(machine=None):
    if request.method == "POST":
        return dict(request.form)
    if machine is None:
        return {
            "kind": "build", "name": "", "host": "", "port": 22,
            "username": "root", "remote_dir": "~/flpbuild",
            "notes": "", "auth_method": "password",
            "source_name": "main", "python_min_version": "3.10",
            "python_modules": "", "system_commands": "", "transfer_mode": "auto",
        }
    values = dict(machine)
    values.update({
        "password": "", "private_key": "", "passphrase": "",
        "pgp_key": "", "pgp_passphrase": "",
    })
    return values


def _machine_form_data(existing=None):
    errors = []
    kind = existing["kind"] if existing else (request.form.get("kind") or "build")
    if kind not in ("build", "source"):
        errors.append("机器类型必须是 build 或 source")
        kind = "build"
    name = (request.form.get("name") or "").strip()
    host = (request.form.get("host") or "").strip()
    username = (request.form.get("username") or "").strip()
    if not name:
        errors.append("机器名称不能为空")
    if not host:
        errors.append("主机地址不能为空")
    if not username:
        errors.append("用户名不能为空")
    try:
        port = int(request.form.get("port") or 22)
        if not (1 <= port <= 65535):
            raise ValueError
    except ValueError:
        errors.append("端口必须是 1-65535 的整数")
        port = 22
    remote_dir = (request.form.get("remote_dir") or "").strip()
    if not remote_dir:
        remote_dir = "~/flpbuild" if kind == "build" else "~/flp-source"
    notes = request.form.get("notes") or ""
    data = {
        "kind": kind,
        "name": name,
        "host": host,
        "port": port,
        "username": username,
        "remote_dir": remote_dir,
        "notes": notes,
    }

    if kind == "source":
        source_name = (request.form.get("source_name") or "main").strip()
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]*$", source_name):
            errors.append("源名称只能包含字母、数字以及 . _ -")
        data["source_name"] = source_name
        pgp_key = request.form.get("pgp_key") or ""
        pgp_passphrase = request.form.get("pgp_passphrase") or ""
        if pgp_key:
            try:
                source_repo.validate_signing_key(pgp_key, pgp_passphrase)
            except ValueError as e:
                errors.append("PGP 私钥无法用于签名: " + str(e))
            else:
                data["pgp_key_enc"] = crypto.encrypt_secret(pgp_key)
                data["pgp_passphrase_enc"] = crypto.encrypt_secret(pgp_passphrase) if pgp_passphrase else None
        elif existing and existing.get("pgp_key_enc"):
            if pgp_passphrase:
                existing_key = crypto.decrypt_secret(existing.get("pgp_key_enc"))
                try:
                    source_repo.validate_signing_key(existing_key, pgp_passphrase)
                except ValueError as e:
                    errors.append("PGP 私钥口令校验失败: " + str(e))
                else:
                    data["pgp_passphrase_enc"] = crypto.encrypt_secret(pgp_passphrase)
        else:
            errors.append("请提供用于签名 Packages.xz 的 PGP 私钥")
    else:
        python_min_version = (request.form.get("python_min_version") or "3.10").strip()
        if not re.match(r"^\d+\.\d+(?:\.\d+)?$", python_min_version):
            errors.append("Python 最低版本格式不正确，例如 3.10")
        modules = _split_form_list(request.form.get("python_modules"))
        commands = _split_form_list(request.form.get("system_commands"))
        for module in modules:
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", module):
                errors.append("Python 模块名非法: " + module)
        for command in commands:
            if not re.match(r"^[A-Za-z0-9._-]+$", command):
                errors.append("系统命令名非法: " + command)
        transfer_mode = (request.form.get("transfer_mode") or "auto").strip().lower()
        if transfer_mode not in ("auto", "sftp", "cat"):
            errors.append("文件传输方式必须是 auto、sftp 或 cat")
            transfer_mode = "auto"
        data["source_name"] = "main"
        data["python_min_version"] = python_min_version
        data["python_modules"] = "\n".join(modules)
        data["system_commands"] = "\n".join(commands)
        data["transfer_mode"] = transfer_mode
        raw_limit = (request.form.get("max_concurrent_builds") or "").strip()
        if raw_limit == "":
            max_concurrent = 0
        else:
            try:
                max_concurrent = int(raw_limit)
            except ValueError:
                max_concurrent = 0
                errors.append("最大同时构建数量必须是大于等于 1 的整数，留空表示无上限")
            else:
                if max_concurrent < 1:
                    errors.append("最大同时构建数量必须大于等于 1，留空表示无上限")
                    max_concurrent = 0
        data["max_concurrent_builds"] = max_concurrent

    auth_method = request.form.get("auth_method") or "password"
    if auth_method not in ("password", "key"):
        auth_method = "password"
    password = request.form.get("password") or ""
    private_key = request.form.get("private_key") or ""
    passphrase = request.form.get("passphrase") or ""
    if auth_method == "key":
        if private_key:
            data["private_key_enc"] = crypto.encrypt_secret(private_key)
            data["passphrase_enc"] = crypto.encrypt_secret(passphrase) if passphrase else None
            data["password_enc"] = None
        elif existing and existing.get("private_key_enc"):
            data["password_enc"] = None
            if passphrase:
                data["passphrase_enc"] = crypto.encrypt_secret(passphrase)
        else:
            errors.append("请填写私钥，或切换到密码认证")
    else:
        if password:
            data["password_enc"] = crypto.encrypt_secret(password)
            data["private_key_enc"] = None
            data["passphrase_enc"] = None
        elif existing and existing.get("password_enc"):
            data["private_key_enc"] = None
            data["passphrase_enc"] = None
        else:
            errors.append("请填写密码，或切换到私钥认证")
    return data, errors


def _remove_build_file(path, base_dir):
    if not path:
        return
    try:
        real_path = os.path.realpath(path)
        base = os.path.realpath(base_dir)
        if os.path.commonpath([real_path, base]) != base or not os.path.isfile(real_path):
            return
        os.remove(real_path)
        directory = os.path.dirname(real_path)
        if directory != base:
            try:
                os.rmdir(directory)
            except OSError:
                pass
    except OSError:
        pass


def _build_artifact_exists(build):
    artifact_path = build.get("artifact_path")
    if not artifact_path or build.get("artifact_deleted"):
        return False
    try:
        real_path = os.path.realpath(artifact_path)
        base = os.path.realpath(config.ARTIFACT_DIR)
        return os.path.commonpath([real_path, base]) == base and os.path.isfile(real_path)
    except OSError:
        return False


def _read_log_tail(log_path, limit=30000):
    if not log_path or not os.path.exists(log_path):
        return ""
    try:
        size = os.path.getsize(log_path)
        with open(log_path, "rb") as f:
            if size > limit:
                f.seek(size - limit)
            return f.read().decode("utf-8", "replace")
    except OSError:
        return ""


def _build_log_file(build):
    log_path = build.get("log_path")
    if not log_path:
        return None
    try:
        real_path = os.path.realpath(log_path)
        base = os.path.realpath(config.LOG_DIR)
        if os.path.commonpath([real_path, base]) != base or not os.path.isfile(real_path):
            return None
        return real_path
    except OSError:
        return None


@app.before_request
def require_authentication():
    if request.endpoint in ("login", "setup", "static"):
        return None
    password_hash = db.get_setting("password_hash")
    if not password_hash:
        return redirect(url_for("setup"))
    if not session.get("authenticated"):
        return redirect(url_for("login"))
    return None


@app.route("/setup", methods=["GET", "POST"])
def setup():
    if db.get_setting("password_hash"):
        if session.get("authenticated"):
            return redirect(url_for("dashboard"))
        return redirect(url_for("login"))
    if request.method == "POST":
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm") or ""
        if len(password) < 8:
            flash("密码至少需要 8 位", "error")
        elif password != confirm:
            flash("两次输入的密码不一致", "error")
        else:
            db.set_setting("password_hash", generate_password_hash(password))
            session.clear()
            session["authenticated"] = True
            flash("登录密码已设置", "success")
            return redirect(url_for("dashboard"))
    return render_template("setup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if not db.get_setting("password_hash"):
        return redirect(url_for("setup"))
    if session.get("authenticated"):
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        password = request.form.get("password") or ""
        if check_password_hash(db.get_setting("password_hash"), password):
            session.clear()
            session["authenticated"] = True
            flash("登录成功", "success")
            return redirect(url_for("dashboard"))
        flash("密码错误", "error")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    flash("已退出登录", "message")
    return redirect(url_for("login"))


@app.route("/")
def dashboard():
    stats = db.dashboard_stats()
    recent_builds = db.list_builds(limit=10)
    uploads = db.list_source_uploads(limit=5)
    return render_template(
        "dashboard.html",
        stats=stats,
        recent_builds=recent_builds,
        uploads=uploads,
    )


@app.route("/settings/pkgmeta", methods=["GET", "POST"])
def global_pkgmeta_settings():
    if request.method == "POST":
        for key, _ in db.GLOBAL_COMMAND_SETTINGS:
            db.set_setting(key, request.form.get(key) or "")
        db.set_setting("global_exclude_text", request.form.get("global_exclude_text") or "")
        flash("已保存全局 PKGMETA 设置", "success")
        return redirect(url_for("global_pkgmeta_settings"))
    global_settings = {key: db.get_setting(key) or "" for key, _ in db.GLOBAL_COMMAND_SETTINGS}
    global_settings["global_exclude_text"] = db.get_setting("global_exclude_text") or ""
    return render_template(
        "global_pkgmeta.html",
        global_settings=global_settings,
        command_fields=db.GLOBAL_COMMAND_SETTINGS,
    )


@app.route("/machines")
def machines():
    active_kind = request.args.get("kind")
    if active_kind not in ("build", "source"):
        active_kind = None
    return render_template(
        "machines.html",
        machines=db.list_machines(active_kind),
        active_kind=active_kind,
    )


@app.route("/machines/new", methods=["GET", "POST"])
def machine_new():
    kind = request.args.get("kind") or request.form.get("kind") or "build"
    if kind not in ("build", "source"):
        kind = "build"
    if request.method == "POST":
        data, errors = _machine_form_data()
        values = _machine_form_values()
        if errors:
            for error in errors:
                flash(error, "error")
            return render_template(
                "machine_form.html",
                mode="new",
                machine=None,
                values=values,
                auth_method=request.form.get("auth_method") or "password",
                default_kind=kind,
            )
        machine_id = db.create_machine(data)
        flash("已添加机器", "success")
        return redirect(url_for("machines", kind=data["kind"]))
    values = {
        "kind": kind,
        "name": "",
        "host": "",
        "port": 22,
        "username": "root",
        "remote_dir": "~/flpbuild" if kind == "build" else "~/flp-source",
        "notes": "",
        "source_name": "main",
        "python_min_version": "3.10",
        "python_modules": "",
        "system_commands": "",
        "transfer_mode": "auto",
        "max_concurrent_builds": "",
    }
    return render_template(
        "machine_form.html",
        mode="new",
        machine=None,
        values=values,
        auth_method="password",
        default_kind=kind,
    )


@app.route("/machines/<int:machine_id>/edit", methods=["GET", "POST"])
def machine_edit(machine_id):
    machine = db.get_machine(machine_id)
    if machine is None:
        abort(404)
    if request.method == "POST":
        data, errors = _machine_form_data(existing=machine)
        values = _machine_form_values(machine)
        if errors:
            for error in errors:
                flash(error, "error")
            return render_template(
                "machine_form.html",
                mode="edit",
                machine=machine,
                values=values,
                auth_method=request.form.get("auth_method") or "password",
                default_kind=machine["kind"],
            )
        db.update_machine(machine_id, data)
        if machine["kind"] == "build":
            builder_worker.dispatch_machine(machine_id)
        flash("已更新机器", "success")
        return redirect(url_for("machines", kind=machine["kind"]))
    values = _machine_form_values(machine)
    auth_method = "key" if machine.get("private_key_enc") else "password"
    values["auth_method"] = auth_method
    return render_template(
        "machine_form.html",
        mode="edit",
        machine=machine,
        values=values,
        auth_method=auth_method,
        default_kind=machine["kind"],
    )


def _test_build_transfer(machine):
    """在构建机器上做一次小文件往返，验证当前传输方式。"""
    probe_name = ".flpbuild-transfer-test-" + secrets.token_hex(4)
    local_path = None
    with ssh_utils.machine_client(machine) as client:
        base_dir = ssh_utils.ensure_remote_dir(client, machine["remote_dir"])
        probe_dir = posixpath.join(base_dir, probe_name)
        probe_file = posixpath.join(probe_dir, "probe.bin")
        transfer_manager = None
        try:
            ssh_utils.ensure_remote_dir(client, probe_dir)
            transfer_manager = transfer.BuildTransfer(client, machine)
            data = b"flpbuild-transfer-probe\x00\x01\x02\n"
            transfer_manager.put_bytes(probe_file, data)
            fd, local_path = tempfile.mkstemp(prefix="flpbuild-transfer-")
            os.close(fd)
            transfer_manager.get(probe_file, local_path)
            with open(local_path, "rb") as f:
                received = f.read()
            if received != data:
                raise RuntimeError("文件传输内容校验失败")
            method = transfer_manager.used_method or "unknown"
            return "文件传输测试通过（" + method + "）"
        finally:
            if transfer_manager is not None:
                transfer_manager.close()
            if local_path:
                try:
                    os.remove(local_path)
                except OSError:
                    pass
            ssh_utils.remove_remote_path(client, probe_dir)


@app.route("/machines/<int:machine_id>/test", methods=["POST"])
def machine_test(machine_id):
    machine = db.get_machine(machine_id)
    if machine is None:
        abort(404)
    try:
        if machine["kind"] == "source":
            output = ssh_utils.test_source_connection(machine)
            key_text = crypto.decrypt_secret(machine.get("pgp_key_enc"))
            key_passphrase = crypto.decrypt_secret(machine.get("pgp_passphrase_enc"))
            source_repo.validate_signing_key(key_text, key_passphrase)
            metadata_created = source_ops.ensure_metadata(machine)
            message = "SFTP 连接成功，PGP 签名密钥可用:\n" + output[:1500]
            if metadata_created:
                message += "\n已自动创建 metadata"
            flash(message, "success")
        else:
            output = ssh_utils.test_machine(machine)
            environment_ok, environment_message = ssh_utils.check_build_environment(machine)
            if environment_ok:
                transfer_message = _test_build_transfer(machine)
                flash(
                    "连接成功，环境检查通过:\n"
                    + output[:1000] + "\n" + environment_message[:1500]
                    + "\n" + transfer_message,
                    "success",
                )
            else:
                flash(
                    "连接成功，但环境检查未通过:\n" + environment_message[:2000],
                    "error",
                )
    except Exception as e:
        flash("测试失败: " + str(e), "error")
    return redirect(url_for("machines", kind=machine["kind"]))


@app.route("/machines/<int:machine_id>/packages")
def machine_packages(machine_id):
    machine = db.get_machine(machine_id)
    if machine is None:
        abort(404)
    if machine["kind"] != "source":
        abort(404)
    tree = None
    error = None
    try:
        tree = source_view.load_source_tree(machine)
    except Exception as e:
        error = str(e)
    return render_template(
        "source_packages.html",
        machine=machine,
        tree=tree,
        error=error,
    )


@app.route("/machines/<int:machine_id>/packages/view")
def machine_package_json(machine_id):
    machine = db.get_machine(machine_id)
    if machine is None:
        abort(404)
    if machine["kind"] != "source":
        abort(404)
    architecture = (request.args.get("architecture") or "").strip()
    name = (request.args.get("name") or "").strip()
    version = (request.args.get("version") or "").strip()
    entry = None
    error = None
    if not ARCH_RE.match(architecture) or not NAME_RE.match(name) or not VERSION_RE.match(version):
        error = "参数不合法"
    else:
        try:
            entry = source_view.load_package_entry(machine, architecture, name, version)
        except Exception as e:
            error = str(e)
    json_text = json.dumps(entry, ensure_ascii=False, indent=4) if entry is not None else ""
    return render_template(
        "source_package_json.html",
        machine=machine,
        entry=entry,
        error=error,
        json_text=json_text,
        architecture=architecture,
        package_name=name,
        package_version=version,
    )


@app.route("/machines/<int:machine_id>/packages/delete", methods=["POST"])
def machine_package_delete(machine_id):
    machine = db.get_machine(machine_id)
    if machine is None:
        abort(404)
    if machine["kind"] != "source":
        abort(404)
    architecture = (request.form.get("architecture") or "").strip()
    name = (request.form.get("name") or "").strip()
    version = (request.form.get("version") or "").strip()
    if not ARCH_RE.match(architecture) or not NAME_RE.match(name) or not VERSION_RE.match(version):
        flash("删除参数不合法", "error")
        return redirect(url_for("machine_packages", machine_id=machine_id))
    try:
        result = source_ops.delete_package(machine, architecture, name, version)
        flash(
            f"已从源删除 {name} {version} ({architecture})，"
            f"剩余 {result['remaining']} 个索引条目，metadata 已重新签名",
            "success",
        )
        if result.get("architecture_removed"):
            flash("该架构已经没有软件包，已从 metadata 移除并删除 Packages.xz", "message")
        if result.get("file_error"):
            flash("索引已更新，但删除 .flp 文件失败: " + result["file_error"], "error")
        elif not result.get("file_removed"):
            flash("索引已更新，但对应的 .flp 文件原本就不存在", "message")
    except Exception as e:
        flash("删除失败: " + str(e), "error")
    return redirect(url_for("machine_packages", machine_id=machine_id))


@app.route("/machines/<int:machine_id>/delete", methods=["POST"])
def machine_delete(machine_id):
    machine = db.get_machine(machine_id)
    if machine is None:
        abort(404)
    if db.active_jobs_for_machine(machine_id) > 0:
        flash("该机器还有进行中的构建或上传任务，无法删除", "error")
    else:
        db.delete_machine(machine_id)
        flash("已删除机器", "success")
    return redirect(url_for("machines", kind=machine["kind"]))


@app.route("/api/pkgmeta/parse", methods=["POST"])
def api_parse_pkgmeta():
    upload = request.files.get("pkgmeta")
    if upload is None or not upload.filename:
        return jsonify({"ok": False, "error": "请选择 PKGMETA 文件"}), 400
    try:
        text = upload.read().decode("utf-8-sig")
        if len(text) > 1024 * 1024:
            raise ValueError("PKGMETA 文件过大")
        values = pkgmeta.parse_pkgmeta(text)
    except (UnicodeDecodeError, ValueError) as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": True, "values": values, "fields": sorted(values.keys())})


@app.route("/packages")
def packages():
    return render_template("packages.html", packages=db.list_packages())


@app.route("/packages/new", methods=["GET", "POST"])
def package_new():
    if request.method == "POST":
        data, errors = _package_form_data()
        values, hooks = _package_form_values()
        if not errors and db.package_exists(data["name"], data["version"], data["arch"]):
            errors.append("已存在相同名称、版本和架构的软件包定义")
        if errors:
            for error in errors:
                flash(error, "error")
            return render_template(
                "package_form.html",
                mode="new",
                package=None,
                values=values,
                hooks=hooks,
            )
        package_id = db.create_package(data)
        flash("已添加软件包定义", "success")
        return redirect(url_for("package_detail", package_id=package_id))
    values, hooks = _package_form_values()
    return render_template(
        "package_form.html",
        mode="new",
        package=None,
        values=values,
        hooks=hooks,
    )


@app.route("/packages/<int:package_id>")
def package_detail(package_id):
    package = db.get_package(package_id)
    if package is None:
        abort(404)
    build_machines = db.list_machines("build")
    builds = db.list_builds(package_id=package_id)
    try:
        hooks = json.loads(package.get("hooks_json") or "{}")
    except json.JSONDecodeError:
        hooks = {}
    return render_template(
        "package_detail.html",
        package=package,
        builds=builds,
        build_machines=build_machines,
        hooks=hooks if isinstance(hooks, dict) else {},
    )


@app.route("/packages/<int:package_id>/pkgmeta")
def package_pkgmeta(package_id):
    package = db.get_package(package_id)
    if package is None:
        abort(404)
    try:
        hooks = json.loads(package.get("hooks_json") or "{}")
    except json.JSONDecodeError:
        hooks = {}
    if not isinstance(hooks, dict):
        hooks = {}
    content = pkgmeta.generate_pkgmeta(package, hooks)
    response = Response(content, mimetype="text/plain; charset=utf-8")
    response.headers["Content-Disposition"] = 'attachment; filename="PKGMETA"'
    return response


@app.route("/packages/<int:package_id>/edit", methods=["GET", "POST"])
def package_edit(package_id):
    package = db.get_package(package_id)
    if package is None:
        abort(404)
    if request.method == "POST":
        data, errors = _package_form_data()
        values, hooks = _package_form_values(package)
        if not errors and db.package_exists(
            data["name"], data["version"], data["arch"], exclude_id=package_id
        ):
            errors.append("已存在相同名称、版本和架构的软件包定义")
        if errors:
            for error in errors:
                flash(error, "error")
            return render_template(
                "package_form.html",
                mode="edit",
                package=package,
                values=values,
                hooks=hooks,
            )
        db.update_package(package_id, data)
        flash("已更新软件包定义", "success")
        return redirect(url_for("package_detail", package_id=package_id))
    values, hooks = _package_form_values(package)
    return render_template(
        "package_form.html",
        mode="edit",
        package=package,
        values=values,
        hooks=hooks,
    )


@app.route("/packages/<int:package_id>/delete", methods=["POST"])
def package_delete(package_id):
    package = db.get_package(package_id)
    if package is None:
        abort(404)
    db.delete_package(package_id)
    flash("已删除软件包定义（历史构建记录保留）", "success")
    return redirect(url_for("packages"))


@app.route("/packages/<int:package_id>/build", methods=["POST"])
def package_build(package_id):
    package = db.get_package(package_id)
    if package is None:
        abort(404)
    try:
        machine_id = int(request.form.get("machine_id") or 0)
    except ValueError:
        machine_id = 0
    machine = db.get_machine(machine_id)
    if machine is None or machine["kind"] != "build":
        flash("请选择有效的构建机器", "error")
        return redirect(url_for("package_detail", package_id=package_id))
    spec = db.package_to_spec(package)
    keep_remote = 1 if request.form.get("keep_remote") else 0
    build_id = db.create_build({
        "package_id": package_id,
        "package_name": package["name"],
        "package_version": package["version"],
        "package_arch": package["arch"],
        "machine_id": machine_id,
        "machine_name": machine["name"],
        "spec_json": json.dumps(spec, ensure_ascii=False),
        "status": "queued",
        "progress": 0,
        "progress_message": "排队中",
        "keep_remote": keep_remote,
    })
    builder_worker.start_build(build_id)
    if (db.get_build(build_id) or {}).get("status") == "queued":
        flash("构建任务已排队，等待前面的构建结束后自动开始", "success")
    else:
        flash("构建任务已开始", "success")
    return redirect(url_for("build_detail", build_id=build_id))


@app.route("/builds")
def builds():
    status = request.args.get("status")
    if status not in STATUS_LABELS:
        status = None
    return render_template(
        "builds.html",
        builds=db.list_builds(status=status),
        active_status=status,
    )


@app.route("/builds/<int:build_id>")
def build_detail(build_id):
    build = db.get_build(build_id)
    if build is None:
        abort(404)
    package = db.get_package(build["package_id"]) if build.get("package_id") else None
    source_machines = db.list_machines("source")
    uploads = db.list_source_uploads(build_id=build_id)
    return render_template(
        "build_detail.html",
        build=build,
        package=package,
        source_machines=source_machines,
        uploads=uploads,
        artifact_exists=_build_artifact_exists(build),
        log_exists=_build_log_file(build) is not None,
        log_tail=_read_log_tail(build.get("log_path")),
    )


@app.route("/builds/<int:build_id>/artifact")
def build_artifact(build_id):
    build = db.get_build(build_id)
    if build is None:
        abort(404)
    if not _build_artifact_exists(build):
        abort(404)
    return send_file(
        build["artifact_path"],
        as_attachment=True,
        download_name=build["artifact_name"],
    )


@app.route("/builds/<int:build_id>/log.gz")
def build_log_gz(build_id):
    build = db.get_build(build_id)
    if build is None:
        abort(404)
    log_path = _build_log_file(build)
    if log_path is None:
        abort(404)

    def generate_gzip():
        compressor = zlib.compressobj(wbits=31)
        with open(log_path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                compressed = compressor.compress(chunk)
                if compressed:
                    yield compressed
        tail = compressor.flush()
        if tail:
            yield tail

    response = Response(generate_gzip(), mimetype="application/gzip")
    response.headers["Content-Disposition"] = (
        f'attachment; filename="build_{build_id}.log.gz"'
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/builds/<int:build_id>")
def build_api(build_id):
    build = db.get_build(build_id)
    if build is None:
        abort(404)
    return jsonify({
        "id": build["id"],
        "status": build["status"],
        "status_label": STATUS_LABELS.get(build["status"], build["status"]),
        "progress": build["progress"],
        "progress_message": build.get("progress_message") or "",
        "error": build.get("error"),
        "artifact_exists": _build_artifact_exists(build),
        "artifact_name": build.get("artifact_name"),
        "artifact_deleted": bool(build.get("artifact_deleted")),
        "cancel_requested": bool(build.get("cancel_requested")),
        "keep_remote": bool(build.get("keep_remote")),
        "retry_of": build.get("retry_of"),
        "log_tail": _read_log_tail(build.get("log_path")),
    })


@app.route("/builds/<int:build_id>/upload", methods=["POST"])
def build_upload(build_id):
    build = db.get_build(build_id)
    if build is None:
        abort(404)
    if not _build_artifact_exists(build):
        flash("产物不存在或已过期清理，无法上传", "error")
        return redirect(url_for("build_detail", build_id=build_id))
    try:
        machine_id = int(request.form.get("machine_id") or 0)
    except ValueError:
        machine_id = 0
    machine = db.get_machine(machine_id)
    if machine is None or machine["kind"] != "source":
        flash("请选择有效的源机器", "error")
        return redirect(url_for("build_detail", build_id=build_id))
    upload_id = db.create_source_upload({
        "build_id": build_id,
        "machine_id": machine_id,
        "machine_name": machine["name"],
        "status": "queued",
        "message": "排队中",
    })
    builder_worker.start_source_upload(upload_id)
    if (db.get_source_upload(upload_id) or {}).get("status") == "queued":
        flash("该源机器已有上传任务，当前任务已排队等待", "success")
    else:
        flash("上传任务已开始", "success")
    return redirect(url_for("build_detail", build_id=build_id))


@app.route("/builds/<int:build_id>/cancel", methods=["POST"])
def build_cancel(build_id):
    build = db.get_build(build_id)
    if build is None:
        abort(404)
    if build["status"] not in ("queued", "running"):
        flash("只有排队中或运行中的构建可以取消", "error")
        return redirect(url_for("build_detail", build_id=build_id))
    if build["status"] == "queued" and db.cancel_queued_build(build_id):
        flash("已取消排队中的构建", "success")
        return redirect(url_for("build_detail", build_id=build_id))
    db.update_build(
        build_id,
        {"cancel_requested": 1, "progress_message": "正在取消…"},
    )
    builder_worker.request_cancel(build_id)
    flash("已发送取消请求，远端命令会在收到信号后终止", "success")
    return redirect(url_for("build_detail", build_id=build_id))


@app.route("/builds/<int:build_id>/retry", methods=["POST"])
def build_retry(build_id):
    build = db.get_build(build_id)
    if build is None:
        abort(404)
    machine = db.get_machine(build.get("machine_id"))
    if machine is None or machine["kind"] != "build":
        flash("原构建机器已不存在，无法重试，请重新选择机器发起构建", "error")
        return redirect(url_for("build_detail", build_id=build_id))
    new_build_id = db.create_build({
        "package_id": build.get("package_id"),
        "package_name": build["package_name"],
        "package_version": build["package_version"],
        "package_arch": build["package_arch"],
        "machine_id": machine["id"],
        "machine_name": machine["name"],
        "spec_json": build["spec_json"],
        "status": "queued",
        "progress": 0,
        "progress_message": "排队中",
        "keep_remote": build.get("keep_remote") or 0,
        "retry_of": build_id,
    })
    builder_worker.start_build(new_build_id)
    if (db.get_build(new_build_id) or {}).get("status") == "queued":
        flash("已创建重试任务并加入队列", "success")
    else:
        flash("已创建重试任务", "success")
    return redirect(url_for("build_detail", build_id=new_build_id))


@app.route("/builds/<int:build_id>/delete", methods=["POST"])
def build_delete(build_id):
    build = db.get_build(build_id)
    if build is None:
        abort(404)
    if build["status"] in ("queued", "running"):
        flash("进行中的构建不能删除，请先取消", "error")
        return redirect(url_for("build_detail", build_id=build_id))
    _remove_build_file(build.get("artifact_path"), config.ARTIFACT_DIR)
    _remove_build_file(build.get("log_path"), config.LOG_DIR)
    db.delete_build(build_id)
    flash("已删除构建记录及其产物/日志", "success")
    return redirect(url_for("builds"))


@app.route("/uploads")
def uploads():
    return render_template("uploads.html", uploads=db.list_source_uploads())


@app.errorhandler(404)
def not_found(_error):
    return render_template("404.html"), 404


def _bind_dual_stack_socket(port):
    """创建同时接受 IPv4 和 IPv6 的监听 socket。"""
    sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    try:
        sock.bind(("::", port))
        sock.listen(128)
    except BaseException:
        sock.close()
        raise
    return sock


def run_server():
    host = (os.environ.get("FLPBUILD_HOST") or "::").strip()
    port = int(os.environ.get("FLPBUILD_PORT", "5000"))
    debug = os.environ.get("FLPBUILD_DEBUG") == "1"

    if host in ("", "dual", "::", "[::]"):
        try:
            sock = _bind_dual_stack_socket(port)
        except OSError as e:
            print("IPv6 双栈监听失败，回退到 IPv4 0.0.0.0:", e, flush=True)
            app.run(host="0.0.0.0", port=port, debug=debug, threaded=True)
            return
        # 用已经绑定好的 socket 启动 Werkzeug，强制 IPV6_V6ONLY=0，IPv4 映射地址也可访问。
        server = make_server("::", port, app, threaded=True, fd=sock.fileno())
        sock.close()
        try:
            server.server_name = "::"
            server.server_port = server.port
        except Exception:
            pass
        if debug:
            app.debug = True
            print("调试模式已开启（双栈自定义 server 不启用自动重载）", flush=True)
        print(
            "FLP 构建平台已启动（IPv4 + IPv6 双栈）: http://[::]:" + str(server.port) + "/",
            flush=True,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    else:
        app.run(host=host, port=port, debug=debug, threaded=True)


if __name__ == "__main__":
    run_server()
