import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from pgpy import PGPKey, PGPSignature, PGPUID
from pgpy.constants import (
    CompressionAlgorithm,
    HashAlgorithm,
    KeyFlags,
    PubKeyAlgorithm,
    SymmetricKeyAlgorithm,
)
from werkzeug.security import generate_password_hash

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

INSTANCE_DIR = tempfile.mkdtemp(prefix="flpbuild-test-instance-")
os.environ["FLPBUILD_INSTANCE"] = INSTANCE_DIR

import builder_worker
import config
import crypto
import db
import pkgmeta as pkgmeta_parser
import retention
import source_repo
from app import app


def _new_test_pgp_key():
    key = PGPKey.new(PubKeyAlgorithm.RSAEncryptOrSign, 2048)
    key.add_uid(
        PGPUID.new("fmpm test <test@example.com>"),
        usage={KeyFlags.Sign},
        hashes=[HashAlgorithm.SHA256],
        ciphers=[SymmetricKeyAlgorithm.AES256],
        compression=[CompressionAlgorithm.ZLIB],
    )
    return str(key)


TEST_PGP_KEY = _new_test_pgp_key()


class PlatformTestCase(unittest.TestCase):
    def setUp(self):
        with db.connection() as conn:
            for table in ("source_uploads", "builds", "packages", "machines", "settings"):
                conn.execute(f"DELETE FROM {table}")
            conn.execute("DELETE FROM sqlite_sequence")
        for directory in (config.ARTIFACT_DIR, config.LOG_DIR):
            shutil.rmtree(directory, ignore_errors=True)
            os.makedirs(directory, exist_ok=True)
        db.set_setting("password_hash", generate_password_hash("test-password"))
        self.client = app.test_client()
        self.client.post("/login", data={"password": "test-password"})

    def create_build_machine(self, **overrides):
        data = {
            "kind": "build",
            "name": "builder",
            "host": "127.0.0.1",
            "port": 22,
            "username": "builder",
            "password_enc": crypto.encrypt_secret("secret"),
            "private_key_enc": None,
            "passphrase_enc": None,
            "remote_dir": "~/flpbuild",
            "notes": "",
            "python_min_version": "3.10",
            "python_modules": "",
            "system_commands": "",
        }
        data.update(overrides)
        return db.create_machine(data)

    def create_source_machine(self, **overrides):
        data = {
            "kind": "source",
            "name": "source",
            "host": "127.0.0.1",
            "port": 22,
            "username": "source",
            "password_enc": crypto.encrypt_secret("secret"),
            "private_key_enc": None,
            "passphrase_enc": None,
            "remote_dir": "~/flp-source",
            "notes": "",
            "source_name": "main",
            "pgp_key_enc": crypto.encrypt_secret(TEST_PGP_KEY),
            "pgp_passphrase_enc": None,
        }
        data.update(overrides)
        return db.create_machine(data)

    def create_package(self, **overrides):
        data = {
            "name": "hello",
            "version": "1.0.0",
            "arch": "x86_64",
            "description": "demo",
            "license": "MIT",
            "builder": "tester",
            "homepage": "",
            "depends_json": "{}",
            "breaks_json": "{}",
            "sources_text": "",
            "prepare_text": "echo prepare",
            "build_text": "mkdir -p ../dist\n echo hi > ../dist/hello",
            "src_dir": "src",
            "dist_dir": "dist",
            "hooks_json": json.dumps({"post_install": "#!/bin/sh\nexit 0\n"}),
        }
        data.update(overrides)
        return db.create_package(data)

    def test_pages_load(self):
        for path in ("/", "/machines", "/packages", "/builds", "/uploads"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)

    def test_machine_form_encrypts_password(self):
        response = self.client.post("/machines/new", data={
            "kind": "build", "name": "b1", "host": "192.0.2.10", "port": "2222",
            "username": "builder", "remote_dir": "~/flpbuild",
            "auth_method": "password", "password": "super-secret-password",
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        machine = db.list_machines()[0]
        self.assertEqual(machine["port"], 2222)
        self.assertNotEqual(machine["password_enc"], "super-secret-password")
        self.assertEqual(crypto.decrypt_secret(machine["password_enc"]), "super-secret-password")

    def test_machine_form_validation(self):
        response = self.client.post("/machines/new", data={
            "kind": "build", "name": "b1", "host": "", "port": "22",
            "username": "builder", "remote_dir": "~/flpbuild",
            "auth_method": "password", "password": "secret",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("主机地址不能为空", response.get_data(as_text=True))
        self.assertEqual(len(db.list_machines()), 0)

    def test_machine_edit_and_delete(self):
        machine_id = self.create_build_machine()
        response = self.client.post(f"/machines/{machine_id}/edit", data={
            "kind": "build", "name": "renamed", "host": "192.0.2.11", "port": "2200",
            "username": "other", "remote_dir": "~/work", "auth_method": "password",
            "password": "",
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        machine = db.get_machine(machine_id)
        self.assertEqual(machine["name"], "renamed")
        self.assertEqual(crypto.decrypt_secret(machine["password_enc"]), "secret")
        response = self.client.post(f"/machines/{machine_id}/delete", follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(db.get_machine(machine_id))

    def test_package_create_and_spec(self):
        self.create_build_machine()
        response = self.client.post("/packages/new", data={
            "name": "hello", "version": "1.0.0", "arch": "x86_64",
            "description": "demo", "license": "MIT", "builder": "tester", "homepage": "",
            "depends_json": '{"dep": ">=1.0.0"}', "breaks_json": '{"old": ""}',
            "sources_text": "git+https://example.com/demo.git\nhttps://example.com/demo.tar.gz",
            "prepare_text": "echo prepare", "build_text": "make",
            "prevent_file_text": "/etc/hello/hello.conf\n/etc/hello/extra.conf",
            "src_dir": "src", "dist_dir": "dist",
            "hook_post_install": "#!/bin/sh\nexit 0\n",
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        package = db.list_packages()[0]
        spec = db.package_to_spec(package)
        self.assertEqual(spec["name"], "hello")
        self.assertEqual(spec["dependencies"], {"dep": ">=1.0.0"})
        self.assertEqual(spec["breaks"], {"old": ""})
        self.assertEqual(spec["sources"], [
            "git+https://example.com/demo.git",
            "https://example.com/demo.tar.gz",
        ])
        self.assertEqual(spec["prepare"], ["echo prepare"])
        self.assertEqual(spec["build"], ["make"])
        self.assertEqual(spec["prevent_file"], ["/etc/hello/hello.conf", "/etc/hello/extra.conf"])
        self.assertEqual(spec["hooks"], {"post_install": "#!/bin/sh\nexit 0\n"})

    def test_package_validation(self):
        response = self.client.post("/packages/new", data={
            "name": "../evil", "version": "1.0.0", "arch": "x86_64",
            "depends_json": "{}", "breaks_json": "{}",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("软件包名称", response.get_data(as_text=True))
        self.assertEqual(len(db.list_packages()), 0)

    def test_package_duplicate_rejected(self):
        self.create_package()
        response = self.client.post("/packages/new", data={
            "name": "hello", "version": "1.0.0", "arch": "x86_64",
            "depends_json": "{}", "breaks_json": "{}",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("已存在相同名称", response.get_data(as_text=True))
        self.assertEqual(len(db.list_packages()), 1)

    def test_build_failure_without_machine(self):
        package = db.get_package(self.create_package())
        build_id = db.create_build({
            "package_id": package["id"],
            "package_name": package["name"],
            "package_version": package["version"],
            "package_arch": package["arch"],
            "machine_id": 9999,
            "machine_name": "missing",
            "spec_json": json.dumps(db.package_to_spec(package)),
        })
        builder_worker.run_build(build_id)
        build = db.get_build(build_id)
        self.assertEqual(build["status"], "failed")
        self.assertIn("构建机器不存在", build["error"])
        self.assertTrue(os.path.exists(build["log_path"]))

    def test_artifact_download_and_expiry_flag(self):
        artifact_dir = os.path.join(config.ARTIFACT_DIR, "1")
        os.makedirs(artifact_dir, exist_ok=True)
        artifact_path = os.path.join(artifact_dir, "hello_1.0.0.flp")
        with open(artifact_path, "wb") as f:
            f.write(b"fake-flp-content")
        build_id = db.create_build({
            "package_id": None,
            "package_name": "hello",
            "package_version": "1.0.0",
            "package_arch": "x86_64",
            "spec_json": "{}",
            "status": "success",
            "progress": 100,
            "artifact_path": artifact_path,
            "artifact_name": "hello_1.0.0.flp",
        })
        response = self.client.get(f"/builds/{build_id}/artifact")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"fake-flp-content")
        response.close()
        db.update_build(build_id, {"artifact_deleted": 1})
        self.assertEqual(self.client.get(f"/builds/{build_id}/artifact").status_code, 404)

    def test_retention_cleanup(self):
        artifact_dir = os.path.join(config.ARTIFACT_DIR, "2")
        os.makedirs(artifact_dir, exist_ok=True)
        artifact_path = os.path.join(artifact_dir, "demo_1.0.0.flp")
        with open(artifact_path, "wb") as f:
            f.write(b"data")
        expired = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
        build_id = db.create_build({
            "package_id": None,
            "package_name": "demo",
            "package_version": "1.0.0",
            "package_arch": "x86_64",
            "spec_json": "{}",
            "status": "success",
            "artifact_path": artifact_path,
            "artifact_name": "demo_1.0.0.flp",
            "expires_at": expired,
        })
        removed = retention.cleanup_expired()
        self.assertGreaterEqual(removed, 1)
        self.assertFalse(os.path.exists(artifact_path))
        build = db.get_build(build_id)
        self.assertEqual(build["artifact_deleted"], 1)
        self.assertEqual(build["status"], "success")

    def test_source_upload_requires_artifact(self):
        build_id = db.create_build({
            "package_id": None,
            "package_name": "hello",
            "package_version": "1.0.0",
            "package_arch": "x86_64",
            "spec_json": "{}",
            "status": "success",
        })
        self.create_source_machine()
        source = db.list_machines("source")[0]
        response = self.client.post(
            f"/builds/{build_id}/upload",
            data={"machine_id": source["id"]},
            follow_redirects=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("产物不存在", response.get_data(as_text=True))
        self.assertEqual(len(db.list_source_uploads()), 0)

    def test_source_upload_worker_fails_without_artifact(self):
        build_id = db.create_build({
            "package_id": None,
            "package_name": "hello",
            "package_version": "1.0.0",
            "package_arch": "x86_64",
            "spec_json": "{}",
            "status": "success",
        })
        machine_id = self.create_source_machine()
        upload_id = db.create_source_upload({
            "build_id": build_id,
            "machine_id": machine_id,
            "machine_name": "source",
        })
        builder_worker.run_source_upload(upload_id)
        upload = db.get_source_upload(upload_id)
        self.assertEqual(upload["status"], "failed")
        self.assertIn("产物不存在", upload["message"])

    def test_machine_delete_blocked_by_active_build(self):
        machine_id = self.create_build_machine()
        package = db.get_package(self.create_package())
        db.create_build({
            "package_id": package["id"],
            "package_name": package["name"],
            "package_version": package["version"],
            "package_arch": package["arch"],
            "machine_id": machine_id,
            "machine_name": "builder",
            "spec_json": json.dumps(db.package_to_spec(package)),
            "status": "running",
        })
        response = self.client.post(f"/machines/{machine_id}/delete", follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(db.get_machine(machine_id))

    def test_api_build_status(self):
        log_path = os.path.join(config.LOG_DIR, "test.log")
        with open(log_path, "w") as f:
            f.write("line-1\nline-2\n")
        build_id = db.create_build({
            "package_id": None,
            "package_name": "hello",
            "package_version": "1.0.0",
            "package_arch": "x86_64",
            "spec_json": "{}",
            "status": "running",
            "progress": 42,
            "progress_message": "测试中",
            "log_path": log_path,
        })
        response = self.client.get(f"/api/builds/{build_id}")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data["status"], "running")
        self.assertEqual(data["progress"], 42)
        self.assertIn("line-2", data["log_tail"])


    def test_source_machine_requires_pgp_key(self):
        response = self.client.post("/machines/new", data={
            "kind": "source", "name": "src", "host": "192.0.2.20", "port": "22",
            "username": "source", "remote_dir": "~/flp-source",
            "source_name": "main", "auth_method": "password", "password": "secret",
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn("PGP 私钥", response.get_data(as_text=True))
        self.assertEqual(len(db.list_machines()), 0)

    def test_source_machine_pgp_key_is_encrypted(self):
        response = self.client.post("/machines/new", data={
            "kind": "source", "name": "src", "host": "192.0.2.20", "port": "22",
            "username": "source", "remote_dir": "~/flp-source",
            "source_name": "roll", "pgp_key": TEST_PGP_KEY,
            "auth_method": "password", "password": "secret",
        }, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        machine = db.list_machines()[0]
        self.assertEqual(machine["source_name"], "roll")
        self.assertNotEqual(machine["pgp_key_enc"], TEST_PGP_KEY)
        self.assertEqual(crypto.decrypt_secret(machine["pgp_key_enc"]), TEST_PGP_KEY)

    def test_first_run_setup_and_login(self):
        self.client.post("/logout")
        with db.connection() as conn:
            conn.execute("DELETE FROM settings")
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/setup", response.headers["Location"])

        response = self.client.post("/setup", data={"password": "short", "confirm": "short"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("至少需要 8 位", response.get_data(as_text=True))

        response = self.client.post("/setup", data={"password": "password123", "confirm": "password124"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("两次输入的密码不一致", response.get_data(as_text=True))

        response = self.client.post("/setup", data={"password": "password123", "confirm": "password123"}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("仪表盘", response.get_data(as_text=True))

        self.client.post("/logout")
        response = self.client.get("/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("/login", response.headers["Location"])
        response = self.client.post("/login", data={"password": "wrong"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("密码错误", response.get_data(as_text=True))
        response = self.client.post("/login", data={"password": "password123"}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("仪表盘", response.get_data(as_text=True))

    def test_build_keep_remote_option(self):
        machine_id = self.create_build_machine()
        package_id = self.create_package()
        with patch.object(builder_worker, "start_build") as start_build:
            response = self.client.post(
                f"/packages/{package_id}/build",
                data={"machine_id": machine_id, "keep_remote": "1"},
            )
        self.assertEqual(response.status_code, 302)
        start_build.assert_called_once()
        build = db.list_builds()[0]
        self.assertEqual(build["keep_remote"], 1)

    def test_build_cancel_route(self):
        machine_id = self.create_build_machine()
        package = db.get_package(self.create_package())
        build_id = db.create_build({
            "package_id": package["id"],
            "package_name": package["name"],
            "package_version": package["version"],
            "package_arch": package["arch"],
            "machine_id": machine_id,
            "machine_name": "builder",
            "spec_json": json.dumps(db.package_to_spec(package)),
            "status": "running",
            "remote_workdir": "/home/builder/flpbuild/hello_test",
        })
        with patch.object(builder_worker, "request_cancel") as request_cancel:
            response = self.client.post(f"/builds/{build_id}/cancel")
        self.assertEqual(response.status_code, 302)
        request_cancel.assert_called_once_with(build_id)
        build = db.get_build(build_id)
        self.assertEqual(build["cancel_requested"], 1)

    def test_build_retry_route(self):
        machine_id = self.create_build_machine()
        package = db.get_package(self.create_package())
        original_id = db.create_build({
            "package_id": package["id"],
            "package_name": package["name"],
            "package_version": package["version"],
            "package_arch": package["arch"],
            "machine_id": machine_id,
            "machine_name": "builder",
            "spec_json": json.dumps(db.package_to_spec(package)),
            "status": "failed",
            "error": "boom",
        })
        with patch.object(builder_worker, "start_build") as start_build:
            response = self.client.post(f"/builds/{original_id}/retry")
        self.assertEqual(response.status_code, 302)
        start_build.assert_called_once()
        new_build = db.list_builds()[0]
        self.assertEqual(new_build["retry_of"], original_id)
        self.assertEqual(new_build["spec_json"], db.get_build(original_id)["spec_json"])

    def test_build_delete_removes_files(self):
        artifact_dir = os.path.join(config.ARTIFACT_DIR, "9")
        os.makedirs(artifact_dir, exist_ok=True)
        artifact_path = os.path.join(artifact_dir, "hello_1.0.0.flp")
        log_path = os.path.join(config.LOG_DIR, "build_9.log")
        with open(artifact_path, "wb") as f:
            f.write(b"artifact")
        with open(log_path, "w") as f:
            f.write("log")
        build_id = db.create_build({
            "package_id": None,
            "package_name": "hello",
            "package_version": "1.0.0",
            "package_arch": "x86_64",
            "spec_json": "{}",
            "status": "success",
            "artifact_path": artifact_path,
            "artifact_name": "hello_1.0.0.flp",
            "log_path": log_path,
        })
        response = self.client.post(f"/builds/{build_id}/delete", follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(db.get_build(build_id))
        self.assertFalse(os.path.exists(artifact_path))
        self.assertFalse(os.path.exists(log_path))

    def test_pkgmeta_parser(self):
        text = """# PKGMETA
NAME = "demo"
VERSION = "1.2.3"
ARCH = "x86_64"
DEPEND = {"dep": ">=1.0"}
BREAK = {"old": ""}
SOURCE = ["git+https://example.com/a.git", "/tmp/src"]
PREPARE = ["echo prepare"]
BUILD = ["make", "mkdir -p ../dist"]
DESCRIPTION = "desc"
LICENSE = "MIT"
BUILDER = "builder"
HOMEPAGE = "https://example.com"
SRCDIR = "src"
DISTDIR = "dist"
UNKNOWN = __import__("os").getcwd()
"""
        values = pkgmeta_parser.parse_pkgmeta(text)
        self.assertEqual(values["name"], "demo")
        self.assertEqual(values["version"], "1.2.3")
        self.assertEqual(values["depends_json"], '{"dep": ">=1.0"}')
        self.assertEqual(values["sources_text"], "git+https://example.com/a.git\n/tmp/src")
        self.assertEqual(values["prepare_text"], "echo prepare")
        self.assertEqual(values["build_text"], "make\nmkdir -p ../dist")
        self.assertEqual(values["src_dir"], "src")
        self.assertEqual(values["dist_dir"], "dist")

        with self.assertRaises(ValueError):
            pkgmeta_parser.parse_pkgmeta('NAME = __import__("os").getcwd()')
        with self.assertRaises(ValueError):
            pkgmeta_parser.parse_pkgmeta('DEPEND = ["not", "a", "dict"]')
        with self.assertRaises(ValueError):
            pkgmeta_parser.parse_pkgmeta("this is not valid python")
        with self.assertRaises(ValueError):
            pkgmeta_parser.parse_pkgmeta("UNKNOWN = 1")

    def test_pkgmeta_parser_hooks_and_prevent_file(self):
        text = (
            'NAME = "hookpkg"\n'
            'PRE_INSTALL = "#!/bin/sh\\necho hi\\n"\n'
            'POST_REMOVE = "#!/bin/sh\\nexit 0\\n"\n'
            'PREVENT_FILE = ["/etc/hookpkg/a.conf", "/etc/hookpkg/b.conf"]\n'
        )
        values = pkgmeta_parser.parse_pkgmeta(text)
        self.assertEqual(values["hook_pre_install"], "#!/bin/sh\necho hi\n")
        self.assertEqual(values["hook_post_remove"], "#!/bin/sh\nexit 0\n")
        self.assertEqual(values["prevent_file_text"], "/etc/hookpkg/a.conf\n/etc/hookpkg/b.conf")

    def test_pkgmeta_download_roundtrip(self):
        package_id = self.create_package(
            name="exportme",
            version="2.0.0",
            prevent_file_text="/etc/exportme/conf\n/var/lib/exportme/data",
            hooks_json=json.dumps({
                "pre_install": "#!/bin/sh\necho pre\n",
                "post_remove": "#!/bin/sh\nexit 0\n",
            }),
        )
        response = self.client.get(f"/packages/{package_id}/pkgmeta")
        self.assertEqual(response.status_code, 200)
        self.assertIn("PKGMETA", response.headers["Content-Disposition"])
        text = response.get_data(as_text=True)
        self.assertIn("PRE_INSTALL", text)
        self.assertIn("PREVENT_FILE", text)
        parsed = pkgmeta_parser.parse_pkgmeta(text)
        self.assertEqual(parsed["name"], "exportme")
        self.assertEqual(parsed["version"], "2.0.0")
        self.assertEqual(parsed["hook_pre_install"], "#!/bin/sh\necho pre\n")
        self.assertEqual(parsed["hook_post_remove"], "#!/bin/sh\nexit 0\n")
        self.assertEqual(parsed["hook_post_install"], "")
        self.assertEqual(parsed["prevent_file_text"], "/etc/exportme/conf\n/var/lib/exportme/data")

    def test_pkgmeta_api_and_upload_ui(self):
        page = self.client.get("/packages/new").get_data(as_text=True)
        self.assertIn("从 PKGMETA 填充", page)
        self.assertIn("pkgmeta-file", page)
        self.assertIn("prevent_file_text", page)
        self.assertIn('id="hook_pre_install"', page)
        text = 'NAME = "demo"\nVERSION = "1.0.0"\nARCH = "x86_64"\nBUILD = ["make"]\n'
        response = self.client.post(
            "/api/pkgmeta/parse",
            data={"pkgmeta": (io.BytesIO(text.encode()), "PKGMETA")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["values"]["name"], "demo")
        self.assertEqual(data["values"]["build_text"], "make")

        bad = self.client.post(
            "/api/pkgmeta/parse",
            data={"pkgmeta": (io.BytesIO(b'NAME = __import__("os")'), "PKGMETA")},
            content_type="multipart/form-data",
        )
        self.assertEqual(bad.status_code, 400)
        self.assertFalse(bad.get_json()["ok"])

    def test_build_environment_check(self):
        import ssh_utils

        def fake_run(_client, command, on_line=None):
            if "python3 --version" in command:
                return 0, "Python 3.8.2\n"
            return 0, ""

        machine = {"python_min_version": "3.10", "python_modules": "", "system_commands": ""}
        with patch.object(ssh_utils, "run_command", side_effect=fake_run):
            ok, message = ssh_utils.check_build_environment(machine, client=object())
        self.assertFalse(ok)
        self.assertIn("版本过低", message)

        def fake_run_missing(_client, command, on_line=None):
            if "python3 --version" in command:
                return 0, "Python 3.12.3\n"
            if "find_spec" in command and "requests" in command:
                return 1, ""
            if "command -v make" in command:
                return 1, ""
            return 0, "/usr/bin/tool"

        machine = {
            "python_min_version": "3.10",
            "python_modules": "requests,json",
            "system_commands": "git,make",
        }
        with patch.object(ssh_utils, "run_command", side_effect=fake_run_missing):
            ok, message = ssh_utils.check_build_environment(machine, client=object())
        self.assertFalse(ok)
        self.assertIn("缺少 Python 模块: requests", message)
        self.assertIn("缺少系统命令: make", message)

    def test_source_repo_entry_and_signature(self):
        with tempfile.TemporaryDirectory() as workdir:
            artifact = os.path.join(workdir, "hello_1.0.0.flp")
            with open(artifact, "wb") as f:
                f.write(b"package-content")
            spec = {
                "name": "hello", "version": "1.0.0", "architecture": "x86_64",
                "description": "demo", "license": "MIT", "builder": "tester",
                "homepage": "", "dependencies": {"dep": ">=1.0.0"}, "breaks": {},
            }
            build = {"package_name": "hello", "package_version": "1.0.0", "package_arch": "x86_64"}
            entry = source_repo.build_index_entry(build, spec, artifact)
            self.assertEqual(entry["name"], "hello")
            self.assertEqual(entry["hash"]["sha256"], source_repo.__dict__["hashlib"].sha256(b"package-content").hexdigest())
            self.assertEqual(entry["size"], len(b"package-content"))
            index = source_repo.update_index([], entry)
            index = source_repo.update_index(index, dict(entry, size=999))
            self.assertEqual(len(index), 1)
            self.assertEqual(index[0]["size"], 999)
            raw = source_repo.encode_index(index)
            self.assertEqual(source_repo.decode_index(raw)[0]["name"], "hello")
            signature = source_repo.sign_bytes(TEST_PGP_KEY, None, raw)
            key = PGPKey.from_blob(TEST_PGP_KEY)[0]
            self.assertTrue(key.verify(raw, PGPSignature.from_blob(signature)))


class RemoteBuilderTest(unittest.TestCase):
    def test_local_build_and_artifact(self):
        with tempfile.TemporaryDirectory() as workdir:
            os.makedirs(os.path.join(workdir, "src"))
            spec = {
                "meta_version": 1,
                "name": "demo",
                "version": "1.0.0",
                "architecture": "x86_64",
                "description": "demo",
                "license": "MIT",
                "builder": "tester",
                "homepage": "",
                "dependencies": {},
                "breaks": {},
                "sources": [],
                "prepare": ["echo prepare-ok"],
                "build": [
                    "mkdir -p ../dist/usr/bin",
                    "printf '#!/bin/sh\\necho hi\\n' > ../dist/usr/bin/demo",
                    "chmod +x ../dist/usr/bin/demo",
                ],
                "src_dir": "src",
                "dist_dir": "dist",
                "hooks": {"post_install": "#!/bin/sh\nexit 0\n"},
                "prevent_file": ["/etc/demo/demo.conf"],
            }
            spec_path = os.path.join(workdir, "spec.json")
            with open(spec_path, "w") as f:
                json.dump(spec, f)
            script = os.path.join(PROJECT_ROOT, "remote", "pkgbuilder.py")
            result = subprocess.run(
                [sys.executable, script, "spec.json"],
                cwd=workdir,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("@@FMPM_ARTIFACT demo_1.0.0.flp", result.stdout)
            artifact = os.path.join(workdir, "demo_1.0.0.flp")
            self.assertTrue(os.path.exists(artifact))
            with tarfile.open(artifact, "r") as tar:
                names = tar.getnames()
                self.assertIn("package.json", names)
                self.assertIn("data.tar.xz", names)
                self.assertIn("post_install", names)
                self.assertIn("prevent_file", names)
                prevent_file = tar.extractfile("prevent_file").read().decode()
                self.assertEqual(prevent_file.strip(), "/etc/demo/demo.conf")
                package_json = json.loads(tar.extractfile("package.json").read())
                self.assertEqual(package_json["name"], "demo")
                self.assertEqual(package_json["architecture"], "x86_64")
                self.assertEqual(package_json["breaks"], {})

    def test_phase_environment_and_builtins(self):
        with tempfile.TemporaryDirectory() as workdir:
            os.makedirs(os.path.join(workdir, "src"))
            spec = {
                "meta_version": 1, "name": "envtest", "version": "1.0.0",
                "architecture": "x86_64", "dependencies": {}, "breaks": {},
                "sources": [],
                "prepare": [
                    "export PREP_ONLY=prep-value",
                    "cd src",
                    "printf '%s\n' \"$PREP_ONLY\" > prep.txt",
                    "pwd > prep_pwd.txt",
                ],
                "build": [
                    "test -z \"${PREP_ONLY:-}\"",
                    "test \"$(pwd)\" = \"$SRC_DIR\"",
                    "mkdir -p \"$DIST_DIR\"",
                    "printf '%s\n' \"$BUILD_DIR|$SRC_DIR|$DIST_DIR|$PACKAGE_NAME|$PACKAGE_VERSION|$PACKAGE_ARCH\" > \"$DIST_DIR/env.txt\"",
                ],
                "src_dir": "src", "dist_dir": "dist", "hooks": {},
            }
            spec_path = os.path.join(workdir, "spec.json")
            with open(spec_path, "w") as f:
                json.dump(spec, f)
            script = os.path.join(PROJECT_ROOT, "remote", "pkgbuilder.py")
            result = subprocess.run(
                [sys.executable, script, "spec.json"],
                cwd=workdir, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            with open(os.path.join(workdir, "src", "prep.txt")) as f:
                self.assertEqual(f.read().strip(), "prep-value")
            with open(os.path.join(workdir, "src", "prep_pwd.txt")) as f:
                self.assertEqual(f.read().strip(), os.path.join(workdir, "src"))
            with open(os.path.join(workdir, "dist", "env.txt")) as f:
                self.assertEqual(
                    f.read().strip().split("|"),
                    [
                        workdir,
                        os.path.join(workdir, "src"), os.path.join(workdir, "dist"),
                        "envtest", "1.0.0", "x86_64",
                    ],
                )

    def test_cancel_mid_command(self):
        with tempfile.TemporaryDirectory() as workdir:
            os.makedirs(os.path.join(workdir, "src"))
            spec = {
                "meta_version": 1, "name": "cancelmid", "version": "1.0.0",
                "architecture": "x86_64", "dependencies": {}, "breaks": {},
                "sources": [], "prepare": [], "build": ["sleep 5"],
                "src_dir": "src", "dist_dir": "dist", "hooks": {},
            }
            with open(os.path.join(workdir, "spec.json"), "w") as f:
                json.dump(spec, f)
            script = os.path.join(PROJECT_ROOT, "remote", "pkgbuilder.py")
            process = subprocess.Popen(
                [sys.executable, script, "spec.json"],
                cwd=workdir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True,
            )
            time.sleep(0.8)
            with open(os.path.join(workdir, "CANCEL"), "w") as f:
                f.write("")
            stdout, _ = process.communicate(timeout=15)
            self.assertEqual(process.returncode, 130)
            self.assertIn("@@FMPM_CANCELLED", stdout)

    def test_cancel_marker_stops_builder(self):
        with tempfile.TemporaryDirectory() as workdir:
            os.makedirs(os.path.join(workdir, "src"))
            with open(os.path.join(workdir, "spec.json"), "w") as f:
                json.dump({
                    "meta_version": 1, "name": "demo", "version": "1.0.0",
                    "architecture": "x86_64", "dependencies": {}, "breaks": {},
                    "sources": [], "prepare": [], "build": [], "hooks": {},
                }, f)
            with open(os.path.join(workdir, "CANCEL"), "w") as f:
                f.write("")
            script = os.path.join(PROJECT_ROOT, "remote", "pkgbuilder.py")
            result = subprocess.run(
                [sys.executable, script, "spec.json"],
                cwd=workdir,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(result.returncode, 130)
            self.assertIn("@@FMPM_CANCELLED", result.stdout)


if __name__ == "__main__":
    unittest.main()
