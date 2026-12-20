import hashlib
import json
import os
import posixpath
import secrets
import shlex
import threading
import traceback

import config
import crypto
import db
import source_repo
import ssh_utils


class BuildCancelled(Exception):
    pass


def _log(log_path, text):
    if not log_path:
        return
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(text)
        if not text.endswith("\n"):
            f.write("\n")


def _safe_temp_name(package_name):
    cleaned = "".join(c for c in package_name if c.isalnum() or c in "._-")
    if not cleaned:
        cleaned = "package"
    return f"{cleaned}_{secrets.token_hex(4)}"


def _cancel_requested(build_id):
    build = db.get_build(build_id)
    return bool(build and build.get("cancel_requested"))


def _check_cancel(build_id):
    if _cancel_requested(build_id):
        raise BuildCancelled("用户取消了构建")


def _update_progress(build_id, percent, message):
    try:
        percent = max(0, min(100, int(percent)))
    except (TypeError, ValueError):
        return
    db.update_build(
        build_id,
        {"progress": percent, "progress_message": message, "status": "running"},
    )


def start_build(build_id):
    thread = threading.Thread(target=run_build, args=(build_id,), daemon=True, name=f"build-{build_id}")
    thread.start()


def run_build(build_id):
    build = db.get_build(build_id)
    if build is None:
        return
    if build.get("cancel_requested"):
        db.update_build(
            build_id,
            {
                "status": "cancelled",
                "progress_message": "已取消",
                "finished_at": db.utc_now(),
                "error": None,
            },
        )
        return
    machine = db.get_machine(build.get("machine_id"))
    log_path = os.path.join(config.LOG_DIR, f"build_{build_id}.log")
    os.makedirs(config.LOG_DIR, exist_ok=True)
    db.update_build(
        build_id,
        {
            "status": "running",
            "started_at": db.utc_now(),
            "log_path": log_path,
            "progress": 2,
            "progress_message": "连接构建机器",
            "error": None,
        },
    )
    client = None
    sftp = None
    remote_dir = None
    try:
        if machine is None:
            raise RuntimeError("构建机器不存在")
        _log(log_path, f"开始构建 #{build_id}: {build['package_name']} {build['package_version']}")
        _log(log_path, f"构建机器: {machine['name']} ({machine['username']}@{machine['host']}:{machine['port']})")

        client = ssh_utils.open_client(machine)
        _update_progress(build_id, 5, "已连接构建机器")
        _check_cancel(build_id)

        environment_ok, environment_message = ssh_utils.check_build_environment(machine, client=client)
        _log(log_path, "环境检查:\n" + environment_message)
        if not environment_ok:
            raise RuntimeError("构建机器环境检查失败:\n" + environment_message)
        _update_progress(build_id, 6, "构建环境检查通过")
        _check_cancel(build_id)

        sftp = client.open_sftp()
        base_dir = ssh_utils.ensure_remote_dir(client, machine["remote_dir"])
        remote_dir = posixpath.join(base_dir, _safe_temp_name(build["package_name"]))
        exit_code, output = ssh_utils.run_command(
            client, "mkdir -p " + shlex.quote(remote_dir)
        )
        if exit_code != 0:
            raise RuntimeError("无法创建远程临时目录: " + output.strip())
        db.update_build(build_id, {"remote_workdir": remote_dir})

        spec_path = posixpath.join(remote_dir, "spec.json")
        builder_path = posixpath.join(remote_dir, "pkgbuilder.py")
        ssh_utils.sftp_write_text(sftp, spec_path, build["spec_json"])
        ssh_utils.sftp_upload(sftp, config.PKGBUILDER_PATH, builder_path)
        _update_progress(build_id, 8, "pkgbuilder 与构建参数已上传")
        _check_cancel(build_id)

        artifact_name = None
        remote_cancelled = False

        def on_line(line):
            nonlocal artifact_name, remote_cancelled
            _log(log_path, line)
            stripped = line.strip()
            if stripped.startswith("@@FMPM_PROGRESS "):
                parts = stripped.split(" ", 2)
                if len(parts) == 3:
                    _update_progress(build_id, parts[1], parts[2])
            elif stripped.startswith("@@FMPM_ARTIFACT "):
                name = stripped.split(" ", 1)[1].strip()
                artifact_name = os.path.basename(name)
                _log(log_path, f"检测到产物: {artifact_name}")
            elif stripped == "@@FMPM_CANCELLED":
                remote_cancelled = True

        command = (
            "cd " + shlex.quote(remote_dir)
            + " && PYTHONUNBUFFERED=1 python3 pkgbuilder.py spec.json"
        )
        _update_progress(build_id, 10, "开始在远端构建")
        exit_code, output = ssh_utils.run_command(client, command, on_line=on_line)
        if remote_cancelled or _cancel_requested(build_id):
            raise BuildCancelled("用户取消了构建")
        if exit_code != 0:
            raise RuntimeError(f"远端构建失败，退出码 {exit_code}")
        if not artifact_name or not artifact_name.endswith(".flp"):
            raise RuntimeError("远端构建完成但没有找到 .flp 产物")
        _check_cancel(build_id)

        remote_artifact = posixpath.join(remote_dir, artifact_name)
        local_artifact_dir = os.path.join(config.ARTIFACT_DIR, str(build_id))
        os.makedirs(local_artifact_dir, exist_ok=True)
        local_artifact = os.path.join(local_artifact_dir, artifact_name)
        _update_progress(build_id, 99, "正在拉取软件包")
        sftp.get(remote_artifact, local_artifact)
        size = os.path.getsize(local_artifact)
        digest = hashlib.sha256()
        with open(local_artifact, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        expires_at = db.utc_after(config.RETENTION_DAYS)
        db.update_build(
            build_id,
            {
                "status": "success",
                "progress": 100,
                "progress_message": "构建成功",
                "finished_at": db.utc_now(),
                "artifact_path": local_artifact,
                "artifact_name": artifact_name,
                "artifact_size": size,
                "artifact_sha256": digest.hexdigest(),
                "expires_at": expires_at,
                "artifact_deleted": 0,
                "error": None,
            },
        )
        _log(log_path, f"构建成功，产物 {artifact_name}，{size} 字节，保留至 {expires_at}")
        if build.get("keep_remote"):
            _log(log_path, f"已选择保留构建机器上的产物，远端目录: {remote_dir}")
    except BuildCancelled as e:
        _log(log_path, "构建已取消: " + str(e))
        db.update_build(
            build_id,
            {
                "status": "cancelled",
                "progress_message": "已取消",
                "error": None,
                "finished_at": db.utc_now(),
            },
        )
    except BaseException as e:
        error_message = str(e) or e.__class__.__name__
        _log(log_path, "构建失败: " + error_message)
        _log(log_path, traceback.format_exc())
        db.update_build(
            build_id,
            {
                "status": "failed",
                "progress_message": "构建失败",
                "error": error_message,
                "finished_at": db.utc_now(),
            },
        )
    finally:
        try:
            if sftp is not None:
                sftp.close()
        except Exception:
            pass
        try:
            if client is not None and remote_dir:
                if build.get("keep_remote"):
                    _log(log_path, "保留远端构建目录（未删除）")
                else:
                    ssh_utils.remove_remote_path(client, remote_dir)
        except Exception:
            pass
        try:
            if client is not None:
                client.close()
        except Exception:
            pass


def request_cancel(build_id):
    """向构建机器发送取消信号：在远端工作目录写入 CANCEL 文件。"""
    threading.Thread(
        target=_write_cancel_marker,
        args=(build_id,),
        daemon=True,
        name=f"cancel-{build_id}",
    ).start()


def _write_cancel_marker(build_id):
    build = db.get_build(build_id)
    if build is None or not build.get("remote_workdir"):
        return
    machine = db.get_machine(build.get("machine_id"))
    if machine is None:
        return
    try:
        with ssh_utils.sftp_client(machine) as sftp:
            ssh_utils.sftp_write_text(
                sftp, posixpath.join(build["remote_workdir"], "CANCEL"), ""
            )
    except Exception:
        # 工作目录可能还没创建或机器已离线；构建线程仍会检查数据库中的取消标记。
        pass


def start_source_upload(upload_id):
    thread = threading.Thread(
        target=run_source_upload,
        args=(upload_id,),
        daemon=True,
        name=f"upload-{upload_id}",
    )
    thread.start()


def _sftp_replace(sftp, source, destination):
    try:
        sftp.posix_rename(source, destination)
    except (AttributeError, IOError, OSError):
        try:
            sftp.remove(destination)
        except IOError:
            pass
        sftp.rename(source, destination)


def run_source_upload(upload_id):
    upload = db.get_source_upload(upload_id)
    if upload is None:
        return
    build = db.get_build(upload["build_id"])
    machine = db.get_machine(upload["machine_id"])
    log_parts = []
    try:
        if build is None:
            raise RuntimeError("对应的构建记录不存在")
        if machine is None:
            raise RuntimeError("源机器不存在")
        artifact_path = build.get("artifact_path")
        if build.get("status") != "success" or not artifact_path or not os.path.exists(artifact_path):
            raise RuntimeError("软件包产物不存在或已被清理")

        source_name = (machine.get("source_name") or "main").strip()
        key_text = crypto.decrypt_secret(machine.get("pgp_key_enc"))
        key_passphrase = crypto.decrypt_secret(machine.get("pgp_passphrase_enc"))
        if not key_text:
            raise RuntimeError("源机器没有配置 PGP 私钥，无法签名 Packages.xz")
        db.update_source_upload(
            upload_id,
            {"status": "running", "message": "连接源机器 (SFTP)"},
        )

        spec = json.loads(build["spec_json"])
        with ssh_utils.sftp_client(machine) as sftp:
            root = ssh_utils.sftp_ensure_dir(sftp, machine["remote_dir"])
            package_dir = ssh_utils.sftp_ensure_dir(
                sftp, posixpath.join(root, "packages", source_name, build["package_arch"])
            )
            remote_artifact = posixpath.join(package_dir, build["artifact_name"])
            sftp.put(artifact_path, remote_artifact)
            log_parts.append("已通过 SFTP 上传: " + remote_artifact)
            db.update_source_upload(
                upload_id,
                {"status": "running", "remote_path": remote_artifact, "message": "已上传 .flp"},
            )

            index_path = posixpath.join(package_dir, "Packages.xz")
            signature_path = index_path + ".sig"
            existing_raw = ssh_utils.sftp_read_bytes(sftp, index_path)
            try:
                index = source_repo.decode_index(existing_raw)
            except Exception as e:
                raise RuntimeError("无法解析源上的 Packages.xz: " + str(e))
            entry = source_repo.build_index_entry(build, spec, artifact_path)
            index = source_repo.update_index(index, entry)
            compressed = source_repo.encode_index(index)
            signature = source_repo.sign_bytes(key_text, key_passphrase, compressed)

            index_tmp = index_path + ".tmp"
            signature_tmp = signature_path + ".tmp"
            ssh_utils.sftp_write_bytes(sftp, index_tmp, compressed)
            ssh_utils.sftp_write_text(sftp, signature_tmp, signature)
            _sftp_replace(sftp, index_tmp, index_path)
            _sftp_replace(sftp, signature_tmp, signature_path)
            log_parts.append("已更新索引: " + index_path + f"（共 {len(index)} 个条目）")
            log_parts.append("已更新签名: " + signature_path)

        db.update_source_upload(
            upload_id,
            {
                "status": "success",
                "message": "上传成功并更新 Packages.xz 签名",
                "remote_path": remote_artifact,
                "log": "\n".join(log_parts),
                "finished_at": db.utc_now(),
            },
        )
    except BaseException as e:
        message = str(e) or e.__class__.__name__
        log_parts.append("上传失败: " + message)
        log_parts.append(traceback.format_exc())
        db.update_source_upload(
            upload_id,
            {
                "status": "failed",
                "message": message,
                "log": "\n".join(log_parts),
                "finished_at": db.utc_now(),
            },
        )
