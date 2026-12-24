#!/usr/bin/env python3
"""在远端构建机器上执行的构建脚本。

平台会把 spec.json 和本脚本上传到 ~/flpbuild/<包名>_<随机串>/，
然后执行 `python3 pkgbuilder.py spec.json`。
脚本只依赖 Python 标准库。
"""

import fnmatch
import hashlib
import io
import json
import os
import posixpath
import queue
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import threading
import time
import traceback
import urllib.request
import zipfile
from pathlib import Path

HOOK_NAMES = [
    "pre_install", "post_install", "pre_remove", "post_remove",
    "pre_purge", "post_purge", "pre_upgrade", "post_upgrade",
    "trigger", "prevent_file",
]
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._-]*$")
VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._!-]*$")
ARCH_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*$")


def progress(percent, message):
    print(f"@@FMPM_PROGRESS {int(percent)} {message}", flush=True)


class BuildCancelled(Exception):
    pass


def cancel_file_path():
    return os.path.join(os.getcwd(), "CANCEL")


def check_cancel():
    if os.path.exists(cancel_file_path()):
        raise BuildCancelled("用户取消了构建")


def run_shell(command, cwd, timeout):
    """执行 shell 命令并实时输出；支持超时和通过 CANCEL 文件取消。"""
    print(f"$ {command}", flush=True)
    check_cancel()
    process = subprocess.Popen(
        command,
        shell=True,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        start_new_session=True,
    )
    timed_out = threading.Event()
    cancelled = threading.Event()
    finished = threading.Event()

    def kill_process_group():
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                process.kill()
            except ProcessLookupError:
                pass

    def on_timeout():
        timed_out.set()
        kill_process_group()

    def watch_cancel():
        while not finished.wait(0.5):
            if os.path.exists(cancel_file_path()):
                cancelled.set()
                kill_process_group()
                return

    timer = threading.Timer(timeout, on_timeout)
    timer.start()
    watcher = threading.Thread(target=watch_cancel, daemon=True)
    watcher.start()
    try:
        if process.stdout is not None:
            for line in process.stdout:
                print(line, end="", flush=True)
        return_code = process.wait()
    finally:
        finished.set()
        timer.cancel()
        watcher.join(timeout=1)
        if process.stdout is not None:
            process.stdout.close()
    if cancelled.is_set():
        raise BuildCancelled("用户取消了构建")
    if timed_out.is_set():
        raise RuntimeError(f"命令执行超时（{timeout} 秒）: {command}")
    if return_code != 0:
        raise RuntimeError(f"命令执行失败（退出码 {return_code}）: {command}")


class PhaseShell:
    """一个阶段（PREPARE 或 BUILD）共用的持久 shell。

    同一阶段内的 export / cd 会保留；阶段结束后 shell 退出，不会污染下一个阶段。
    """

    def __init__(self, cwd, env):
        self.marker = "__FMPM_RC_" + secrets.token_hex(8) + "__"
        self.process = subprocess.Popen(
            ["/bin/sh"],
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        self.lines = queue.Queue()
        self.reader = threading.Thread(target=self._read_output, daemon=True)
        self.reader.start()

    def _read_output(self):
        try:
            if self.process.stdout is not None:
                for line in self.process.stdout:
                    self.lines.put(line)
        finally:
            self.lines.put(None)

    def _kill(self):
        try:
            os.killpg(os.getpgid(self.process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                self.process.kill()
            except ProcessLookupError:
                pass

    def run(self, command, timeout):
        if self.process.poll() is not None:
            raise RuntimeError("阶段 shell 已退出")
        print(f"$ {command}", flush=True)
        try:
            stdin = self.process.stdin
            stdin.write(command + "\n")
            stdin.write("__fmpm_rc=$?\n")
            stdin.write(f"printf '\\n{self.marker} %s\\n' \"$__fmpm_rc\"\n")
            stdin.flush()
        except (BrokenPipeError, OSError) as e:
            raise RuntimeError("无法向阶段 shell 发送命令: " + str(e))
        deadline = time.monotonic() + timeout
        exit_code = None
        while True:
            if os.path.exists(cancel_file_path()):
                self._kill()
                raise BuildCancelled("用户取消了构建")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._kill()
                raise RuntimeError(f"命令执行超时（{timeout} 秒）: {command}")
            try:
                line = self.lines.get(timeout=min(0.5, remaining))
            except queue.Empty:
                continue
            if line is None:
                exit_code = self.process.wait()
                raise RuntimeError(f"命令执行失败（shell 退出，退出码 {exit_code}）: {command}")
            stripped = line.strip()
            if stripped.startswith(self.marker + " "):
                try:
                    exit_code = int(stripped[len(self.marker) + 1:].strip())
                except ValueError:
                    exit_code = 1
                break
            print(line, end="", flush=True)
        if exit_code != 0:
            raise RuntimeError(f"命令执行失败（退出码 {exit_code}）: {command}")

    def close(self):
        try:
            if self.process.poll() is None:
                if self.process.stdin is not None:
                    try:
                        self.process.stdin.write("exit\n")
                        self.process.stdin.flush()
                        self.process.stdin.close()
                    except (BrokenPipeError, OSError):
                        pass
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self._kill()
                    try:
                        self.process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
            else:
                if self.process.stdin is not None:
                    try:
                        self.process.stdin.close()
                    except OSError:
                        pass
        finally:
            if self.process.stdout is not None:
                try:
                    self.process.stdout.close()
                except OSError:
                    pass
            if self.reader.is_alive():
                self.reader.join(timeout=1)


def safe_member_target(dest, name):
    normalized = name.replace("\\", "/")
    if normalized.startswith("/"):
        raise ValueError("压缩包包含绝对路径: " + name)
    if any(part == ".." for part in normalized.split("/")):
        raise ValueError("压缩包包含非法路径: " + name)
    dest_abs = os.path.abspath(dest)
    target = os.path.abspath(os.path.join(dest_abs, normalized))
    if os.path.commonpath([dest_abs, target]) != dest_abs:
        raise ValueError("压缩包路径越界: " + name)
    return target


def safe_extract_tar(archive_path, dest):
    dest_abs = os.path.abspath(dest)
    with tarfile.open(archive_path, "r:*") as tar:
        members = tar.getmembers()
        for member in members:
            target = safe_member_target(dest_abs, member.name)
            if member.isdev():
                raise ValueError("压缩包包含设备文件: " + member.name)
            if member.issym() or member.islnk():
                link = member.linkname
                if os.path.isabs(link):
                    raise ValueError("压缩包包含绝对链接: " + member.name)
                link_target = os.path.abspath(os.path.join(os.path.dirname(target), link))
                if os.path.commonpath([dest_abs, link_target]) != dest_abs:
                    raise ValueError("压缩包包含越界链接: " + member.name)
        kwargs = {"filter": "tar"} if hasattr(tarfile, "data_filter") else {}
        tar.extractall(dest_abs, members=members, **kwargs)


def safe_extract_zip(archive_path, dest):
    dest_abs = os.path.abspath(dest)
    with zipfile.ZipFile(archive_path, "r") as archive:
        for info in archive.infolist():
            safe_member_target(dest_abs, info.filename)
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise ValueError("zip 压缩包包含符号链接: " + info.filename)
        archive.extractall(dest_abs)


def download_file(url, destination):
    check_cancel()
    request = urllib.request.Request(url, headers={"User-Agent": "flpbuild/1.0"})
    with urllib.request.urlopen(request, timeout=60) as response, open(destination, "wb") as f:
        total = response.headers.get("Content-Length")
        total = int(total) if total and total.isdigit() else 0
        downloaded = 0
        while True:
            check_cancel()
            chunk = response.read(1024 * 256)
            if not chunk:
                break
            f.write(chunk)
            downloaded += len(chunk)
            if total:
                percent = min(100, int(downloaded * 100 / total))
                print(f"  下载 {percent}% ({downloaded}/{total})", flush=True)


def fetch_sources(sources, srcdir):
    os.makedirs(srcdir, exist_ok=True)
    total = len(sources)
    for index, source in enumerate(sources, start=1):
        check_cancel()
        base = 10 + int((index - 1) * 20 / max(total, 1))
        progress(base, f"获取源码 ({index}/{total})")
        if source.startswith("git+"):
            url = source[4:]
            repo_name = posixpath.basename(url.rstrip("/")) or "repo"
            if repo_name.endswith(".git"):
                repo_name = repo_name[:-4]
            destination = os.path.join(srcdir, repo_name)
            if os.path.exists(destination):
                print(f"更新 git 仓库: {url}", flush=True)
                run_shell(
                    "git -C " + shlex.quote(destination) + " pull --progress",
                    os.getcwd(),
                    timeout=3600,
                )
            else:
                print(f"克隆 git 仓库: {url}", flush=True)
                run_shell(
                    "git clone --progress " + shlex.quote(url) + " " + shlex.quote(destination),
                    os.getcwd(),
                    timeout=3600,
                )
            continue

        filename = posixpath.basename(source.split("?", 1)[0].split("#", 1)[0]) or "source"
        if source.startswith(("http://", "https://")):
            print(f"下载: {source}", flush=True)
            destination = os.path.join(srcdir, filename)
            download_file(source, destination)
        else:
            local_source = Path(source).expanduser()
            if not local_source.exists():
                raise FileNotFoundError("本地路径不存在: " + str(local_source))
            destination = os.path.join(srcdir, local_source.name)
            if local_source.is_dir():
                print(f"复制目录: {local_source}", flush=True)
                shutil.copytree(local_source, destination, dirs_exist_ok=True)
                continue
            print(f"复制文件: {local_source}", flush=True)
            shutil.copy(local_source, destination)

        if filename.endswith((".tar.gz", ".tar.xz", ".tar.bz2", ".tar")):
            print(f"解压 tar 包: {filename}", flush=True)
            safe_extract_tar(destination, srcdir)
            print(f"保留源码包: {filename}", flush=True)
        elif filename.endswith(".zip"):
            print(f"解压 zip 包: {filename}", flush=True)
            safe_extract_zip(destination, srcdir)
            print(f"保留源码包: {filename}", flush=True)
        else:
            print(f"保留文件: {filename}", flush=True)
        progress(base + 5 if total else 30, f"已获取 {index}/{total}")


def run_commands(commands, cwd, start_percent, end_percent, label, timeout, env):
    commands = [command for command in commands if command and command.strip()]
    if not commands:
        return
    shell = PhaseShell(cwd, env)
    try:
        span = end_percent - start_percent
        for index, command in enumerate(commands, start=1):
            check_cancel()
            percent = start_percent + int(span * (index - 1) / max(len(commands), 1))
            progress(percent, f"{label} ({index}/{len(commands)})")
            shell.run(command, timeout)
    finally:
        shell.close()


def _exclude_match_segments(pattern_parts, path_parts):
    if not pattern_parts:
        return not path_parts
    if pattern_parts[0] == "**":
        return any(
            _exclude_match_segments(pattern_parts[1:], path_parts[index:])
            for index in range(len(path_parts) + 1)
        )
    if not path_parts:
        return False
    return fnmatch.fnmatchcase(path_parts[0], pattern_parts[0]) and _exclude_match_segments(
        pattern_parts[1:], path_parts[1:]
    )


def is_excluded(relpath, patterns):
    """判断 DISTDIR 内的相对路径是否命中 EXCLUDE 规则。

    * 只匹配单级路径中的任意字符，** 可跨多级路径，? 匹配单个字符。
    * 命中某个路径或它的任一父目录前缀时，都视为排除；因此目录规则会排除整棵子树。
    """
    path_parts = [
        part for part in str(relpath).replace("\\", "/").split("/")
        if part and part != "."
    ]
    if not path_parts:
        return False
    for item in patterns or []:
        pattern = str(item).strip().replace("\\", "/")
        while pattern.startswith("./"):
            pattern = pattern[2:]
        pattern = pattern.lstrip("/").strip("/")
        if not pattern:
            continue
        pattern_parts = [part for part in pattern.split("/") if part and part != "."]
        if not pattern_parts:
            continue
        for index in range(1, len(path_parts) + 1):
            if _exclude_match_segments(pattern_parts, path_parts[:index]):
                return True
    return False


def normalize_triggers(items):
    """按 fmpm v1 规则去空、规范化路径触发器并去重保序。"""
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


class DataCompressionUnavailable(Exception):
    pass


def _compress_zstd(source, destination):
    try:
        import zstandard
    except ImportError:
        zstandard = None
    if zstandard is not None:
        with open(source, "rb") as source_file, open(destination, "wb") as destination_file:
            zstandard.ZstdCompressor().copy_stream(source_file, destination_file)
        return
    executable = shutil.which("zstd")
    if not executable:
        raise DataCompressionUnavailable("zstd")
    with open(destination, "wb") as destination_file:
        result = subprocess.run(
            [executable, "-q", "-c", source],
            stdout=destination_file,
            stderr=subprocess.PIPE,
            check=False,
        )
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError("zstd 压缩失败: " + (message or f"退出码 {result.returncode}"))


def _compress_xz(source, destination):
    try:
        import lzma
    except ImportError as e:
        raise DataCompressionUnavailable("xz") from e
    with open(source, "rb") as source_file, lzma.open(
        destination, "wb", format=lzma.FORMAT_XZ
    ) as destination_file:
        shutil.copyfileobj(source_file, destination_file)


def _compress_bz2(source, destination):
    try:
        import bz2
    except ImportError as e:
        raise DataCompressionUnavailable("bz2") from e
    with open(source, "rb") as source_file, bz2.open(destination, "wb") as destination_file:
        shutil.copyfileobj(source_file, destination_file)


def _compress_gz(source, destination):
    try:
        import gzip
    except ImportError as e:
        raise DataCompressionUnavailable("gz") from e
    with open(source, "rb") as source_file, gzip.open(destination, "wb") as destination_file:
        shutil.copyfileobj(source_file, destination_file)


def _build_data_payload(raw_path, workdir):
    """按 zstd → xz → bz2 → gz 的顺序压缩 data.tar，返回实际负载路径。"""
    attempts = [
        ("zst", _compress_zstd),
        ("xz", _compress_xz),
        ("bz2", _compress_bz2),
        ("gz", _compress_gz),
    ]
    for suffix, compressor in attempts:
        destination = os.path.join(workdir, "data.tar." + suffix)
        try:
            if os.path.exists(destination):
                os.remove(destination)
            compressor(raw_path, destination)
        except DataCompressionUnavailable:
            print(f"  {suffix} 压缩不可用，回退", flush=True)
            if os.path.exists(destination):
                try:
                    os.remove(destination)
                except OSError:
                    pass
            continue
        except Exception as e:
            print(f"  {suffix} 压缩失败（{e}），回退", flush=True)
            if os.path.exists(destination):
                try:
                    os.remove(destination)
                except OSError:
                    pass
            continue
        print(f"  负载压缩格式: data.tar.{suffix}", flush=True)
        return destination
    raise RuntimeError("没有可用的 data.tar 压缩方式（已尝试 zstd、xz、bz2、gz）")


def validate_spec(spec):
    if not isinstance(spec, dict):
        raise ValueError("spec 不是 JSON 对象")
    name = spec.get("name")
    version = spec.get("version")
    arch = spec.get("architecture", "x86_64")
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise ValueError("非法软件包名称: " + repr(name))
    if not isinstance(version, str) or not VERSION_RE.match(version):
        raise ValueError("非法版本号: " + repr(version))
    if not isinstance(arch, str) or not ARCH_RE.match(arch):
        raise ValueError("非法架构: " + repr(arch))
    for key in ("sources", "prepare", "build", "prevent_file", "triggers", "exclude"):
        value = spec.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(key + " 必须是字符串数组")
    for key in ("dependencies", "breaks", "hooks"):
        value = spec.get(key, {})
        if not isinstance(value, dict):
            raise ValueError(key + " 必须是 JSON 对象")
    for key in ("src_dir", "dist_dir"):
        value = spec.get(key) or key.replace("_dir", "")
        if not isinstance(value, str) or os.path.isabs(value) or ".." in value.split("/"):
            raise ValueError(key + " 必须是相对路径")
    return spec


def build_package(spec, workdir):
    spec = validate_spec(spec)
    src_dir = os.path.join(workdir, spec.get("src_dir") or "src")
    dist_dir = os.path.join(workdir, spec.get("dist_dir") or "dist")
    timeout = int(os.environ.get("FLPBUILD_COMMAND_TIMEOUT", "3600"))

    env = os.environ.copy()
    env.update({
        "BUILD_DIR": os.path.abspath(workdir),
        "SRC_DIR": os.path.abspath(src_dir),
        "DIST_DIR": os.path.abspath(dist_dir),
        "PACKAGE_NAME": spec["name"],
        "PACKAGE_VERSION": spec["version"],
        "PACKAGE_ARCH": spec.get("architecture", "x86_64"),
    })

    progress(3, "初始化构建目录")
    os.makedirs(workdir, exist_ok=True)
    os.makedirs(src_dir, exist_ok=True)
    os.makedirs(dist_dir, exist_ok=True)

    sources = spec.get("sources") or []
    if sources:
        progress(8, "开始获取源码")
        fetch_sources(sources, src_dir)
    progress(32, "源码准备完成")

    run_commands(spec.get("prepare") or [], workdir, 34, 54, "执行 PREPARE", timeout, env)
    progress(56, "PREPARE 完成")

    run_commands(spec.get("build") or [], src_dir, 58, 86, "执行 BUILD", timeout, env)
    progress(88, "BUILD 完成")
    check_cancel()

    # 写入包生命周期脚本
    for hook_name, content in (spec.get("hooks") or {}).items():
        if hook_name not in HOOK_NAMES:
            continue
        if content is None or not str(content).strip():
            continue
        hook_path = os.path.join(workdir, hook_name)
        with open(hook_path, "w", encoding="utf-8") as f:
            f.write(str(content))
        os.chmod(hook_path, 0o755)

    prevent_files = [path.strip() for path in (spec.get("prevent_file") or []) if path.strip()]
    if prevent_files:
        with open(os.path.join(workdir, "prevent_file"), "w", encoding="utf-8") as f:
            f.write("\n".join(prevent_files) + "\n")

    flp_format = str(spec.get("format") or spec.get("flp_format") or "v1").strip().lower()
    if flp_format == "v2":
        return _pack_v2_flp(spec, workdir, dist_dir)

    progress(92, "打包 data.tar（优先 zstd）")
    raw_data_path = os.path.join(workdir, "data.tar.raw")
    exclude_patterns = spec.get("exclude") or []

    def tar_filter(tarinfo):
        if is_excluded(tarinfo.name, exclude_patterns):
            print("  排除: " + tarinfo.name, flush=True)
            return None
        return tarinfo

    try:
        with tarfile.open(raw_data_path, "w") as tar:
            if not os.path.isdir(dist_dir):
                raise FileNotFoundError("dist 目录不存在，构建命令没有产生输出: " + dist_dir)
            for entry in sorted(os.listdir(dist_dir)):
                tar.add(
                    os.path.join(dist_dir, entry),
                    arcname=entry,
                    filter=tar_filter,
                )
        data_path = _build_data_payload(raw_data_path, workdir)
    finally:
        if os.path.exists(raw_data_path):
            try:
                os.remove(raw_data_path)
            except OSError:
                pass

    package_json = {
        "meta_version": 1,
        "name": spec["name"],
        "version": spec["version"],
        "architecture": spec.get("architecture", "x86_64"),
        "description": spec.get("description", ""),
        "license": spec.get("license", ""),
        "builder": spec.get("builder", ""),
        "homepage": spec.get("homepage", ""),
        "dependencies": spec.get("dependencies") or {},
        "breaks": spec.get("breaks") or {},
        "triggers": normalize_triggers(spec.get("triggers") or []),
    }
    with open(os.path.join(workdir, "package.json"), "w", encoding="utf-8") as f:
        json.dump(package_json, f, ensure_ascii=False, indent=4)

    artifact_name = f"{spec['name']}_{spec['version']}.flp"
    artifact_path = os.path.join(workdir, artifact_name)
    with tarfile.open(artifact_path, "w") as tar:
        tar.add(os.path.join(workdir, "package.json"), arcname="package.json")
        tar.add(data_path, arcname=os.path.basename(data_path))
        for hook_name in HOOK_NAMES:
            hook_path = os.path.join(workdir, hook_name)
            if os.path.exists(hook_path):
                tar.add(hook_path, arcname=hook_name)

    progress(98, "软件包生成完成")
    print("@@FMPM_ARTIFACT " + artifact_name, flush=True)
    progress(100, "构建成功")
    return artifact_path


def main():
    if len(sys.argv) != 2:
        print("用法: pkgbuilder.py spec.json", file=sys.stderr)
        return 2
    spec_path = sys.argv[1]
    with open(spec_path, "r", encoding="utf-8") as f:
        spec = json.load(f)
    workdir = os.getcwd()
    check_cancel()
    artifact_path = build_package(spec, workdir)
    print("软件包路径: " + artifact_path, flush=True)
    return 0


if __name__ == "__main__":
    try:
        exit_code = main()
    except BuildCancelled:
        print("@@FMPM_CANCELLED", flush=True)
        exit_code = 130
    except Exception:
        traceback.print_exc()
        print("@@FMPM_ERROR build failed", flush=True)
        exit_code = 1
    sys.exit(exit_code)


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _normalize_v2_deps(deps):
    if isinstance(deps, list):
        return [str(x).strip() for x in deps if str(x).strip()]
    if isinstance(deps, dict):
        out = []
        for k in sorted(deps.keys()):
            v = str(deps[k] or "").strip()
            out.append(f"{k}{v}" if v else str(k))
        return out
    return []


def _normalize_v2_licenses(lic):
    if isinstance(lic, list):
        return [str(x).strip() for x in lic if str(x).strip()]
    if isinstance(lic, str) and lic.strip() and lic.strip().lower() != "none":
        return [p.strip() for p in lic.split(",") if p.strip()]
    return []


def _pack_v2_flp(spec, workdir, dist_dir):
    """按 FMPM v2 规范打包 .flp（PAX tar.zst，强制头部顺序：meta.json -> files.tsv -> post_commit -> rootfs）。"""
    if not os.path.isdir(dist_dir):
        raise FileNotFoundError("dist 目录不存在，构建命令没有产生输出: " + dist_dir)

    progress(92, "扫描产物并生成 .FLP v2 清单")
    exclude_patterns = spec.get("exclude") or []
    entries = []
    seen_inodes = {}
    install_size = 0

    for root, dirs, files in os.walk(dist_dir):
        dirs.sort()
        files.sort()
        for name in list(dirs) + list(files):
            full_path = os.path.join(root, name)
            rel = os.path.relpath(full_path, dist_dir).replace(os.sep, "/")
            if rel == ".FLP" or rel.startswith(".FLP/"):
                raise ValueError(f"产物中不允许包含保留路径: {rel}")
            if is_excluded(rel, exclude_patterns):
                print("  排除: " + rel, flush=True)
                if name in dirs:
                    dirs.remove(name)
                continue

            st = os.lstat(full_path)
            tar_mode = stat.S_IMODE(st.st_mode)
            uid = st.st_uid
            gid = st.st_gid
            size = 0
            sha = "-"
            link_target = "-"

            if stat.S_ISLNK(st.st_mode):
                etype = "sym"
                link_target = os.readlink(full_path)
            elif stat.S_ISDIR(st.st_mode):
                etype = "dir"
            elif stat.S_ISREG(st.st_mode):
                key = (st.st_dev, st.st_ino)
                if key in seen_inodes:
                    etype = "lnk"
                    link_target = seen_inodes[key]
                else:
                    seen_inodes[key] = rel
                    etype = "reg"
                    size = st.st_size
                    sha = _sha256_file(full_path)
                    install_size += size
            else:
                continue

            entries.append({
                "rel": rel,
                "full": full_path,
                "type": etype,
                "mode": tar_mode,
                "uid": uid,
                "gid": gid,
                "size": size,
                "sha256": sha,
                "link_target": link_target,
                "mtime": int(st.st_mtime),
            })

    entries.sort(key=lambda e: e["rel"])
    tsv_lines = [
        f"/{e['rel']}\t{e['type']}\t{e['mode']:04o}\t{e['uid']}\t{e['gid']}\t{e['size']}\t{e['sha256']}\t{e['link_target']}"
        for e in entries
    ]
    tsv_bytes = ("\n".join(tsv_lines) + ("\n" if tsv_lines else "")).encode("utf-8")

    release = int(spec.get("release") or 1)
    arch = spec.get("architecture") or spec.get("arch") or "x86_64"
    build_time = int(spec.get("build_time") or time.time())
    prevent_files = [p.strip() for p in (spec.get("backup") or spec.get("prevent_file") or []) if str(p).strip()]

    meta = {
        "meta_version": 2,
        "name": spec["name"],
        "version": spec["version"],
        "release": release,
        "arch": arch,
        "licenses": _normalize_v2_licenses(spec.get("licenses") or spec.get("license") or []),
        "tags": [str(t) for t in (spec.get("tags") or [])],
        "build_time": build_time,
        "install_size": install_size,
        "essential": bool(spec.get("essential", False)),
        "multi_arch": spec.get("multi_arch") or "none",
        "impact": spec.get("impact") or "none",
        "depends": _normalize_v2_deps(spec.get("depends") or spec.get("dependencies") or []),
        "provides": [str(p) for p in (spec.get("provides") or [])],
        "conflicts": _normalize_v2_deps(spec.get("conflicts") or spec.get("breaks") or []),
        "replaces": [str(r) for r in (spec.get("replaces") or [])],
        "backup": prevent_files,
    }
    if spec.get("description"):
        meta["description"] = spec["description"]
    if spec.get("homepage"):
        meta["homepage"] = spec["homepage"]
    if spec.get("builder"):
        meta["builder"] = spec["builder"]
    if spec.get("optdepends"):
        meta["optdepends"] = spec["optdepends"]
    if spec.get("notices"):
        meta["notices"] = [str(n) for n in spec["notices"]]

    meta_bytes = (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    post_commit = spec.get("post_commit") or ""
    if not str(post_commit).strip():
        post_commit = (spec.get("hooks") or {}).get("post_install") or ""
    post_commit_bytes = str(post_commit).encode("utf-8") if str(post_commit).strip() else b""

    raw_tar_path = os.path.join(workdir, "v2_payload.tar.raw")
    artifact_name = f"{spec['name']}-{spec['version']}-{release}-{arch}.flp"
    artifact_path = os.path.join(workdir, artifact_name)

    def write_mem_entry(tw, arcname, data, mode):
        ti = tarfile.TarInfo(name=arcname)
        ti.size = len(data)
        ti.mode = mode
        ti.mtime = build_time
        ti.type = tarfile.REGTYPE
        tw.addfile(ti, io.BytesIO(data))

    try:
        with tarfile.open(raw_tar_path, "w", format=tarfile.PAX_FORMAT) as tw:
            write_mem_entry(tw, ".FLP/meta.json", meta_bytes, 0o644)
            write_mem_entry(tw, ".FLP/files.tsv", tsv_bytes, 0o644)
            if post_commit_bytes:
                write_mem_entry(tw, ".FLP/post_commit", post_commit_bytes, 0o755)
            for e in entries:
                ti = tarfile.TarInfo(name=e["rel"] + ("/" if e["type"] == "dir" else ""))
                ti.mode = e["mode"]
                ti.uid = e["uid"]
                ti.gid = e["gid"]
                ti.mtime = e["mtime"]
                if e["type"] == "dir":
                    ti.type = tarfile.DIRTYPE
                    tw.addfile(ti)
                elif e["type"] == "sym":
                    ti.type = tarfile.SYMTYPE
                    ti.linkname = e["link_target"]
                    tw.addfile(ti)
                elif e["type"] == "lnk":
                    ti.type = tarfile.LNKTYPE
                    ti.linkname = e["link_target"]
                    tw.addfile(ti)
                elif e["type"] == "reg":
                    ti.type = tarfile.REGTYPE
                    ti.size = e["size"]
                    with open(e["full"], "rb") as rf:
                        tw.addfile(ti, rf)

        if _compress_zstd(raw_tar_path, artifact_path):
            pass
        elif _compress_xz(raw_tar_path, artifact_path):
            pass
        else:
            _compress_gz(raw_tar_path, artifact_path)
    finally:
        if os.path.exists(raw_tar_path):
            try:
                os.remove(raw_tar_path)
            except OSError:
                pass

    progress(98, "v2 软件包生成完成")
    print("@@FMPM_ARTIFACT " + artifact_name, flush=True)
    progress(100, "构建成功")
    return artifact_path
