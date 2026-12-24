"""FMPM v2 static repository metadata & index helpers.

Layout under remote repository root:
    {channel}/{repo}/{arch}/
        Release.json
        Release.json.sig
        by-hash/
            packages.<sha16>.json.zst
            commands.<sha16>.json.zst
        pool/
            <first>/<name>/<file>.flp

This module is strictly additive and does not modify legacy v1 source_metadata.py.
"""

import hashlib
import io
import json
import posixpath
import shutil
import subprocess
import tarfile
import time

FORMAT_VERSION = 2
DEFAULT_EXPIRY_HOURS = 24 * 14  # 14 days
CMD_PREFIXES = ("/usr/bin/", "/usr/sbin/", "/bin/", "/sbin/")


def pool_rel_path(pkg_name, filename):
    first = (pkg_name[:1] or "_").lower()
    if not first.isalnum():
        first = "_"
    return posixpath.join("pool", first, pkg_name, filename)


def repo_arch_dir(root, channel, repo_name, arch):
    return posixpath.join(root, channel, repo_name, arch)


def _compress_zstd_bytes(data):
    """Compress bytes using zstd CLI if available; raise RuntimeError otherwise."""
    zstd_bin = shutil.which("zstd")
    if not zstd_bin:
        try:
            import zstandard  # type: ignore
            return zstandard.ZstdCompressor(level=10).compress(data)
        except ImportError as exc:
            raise RuntimeError("需要安装 zstd 命令或 Python zstandard 模块以生成 v2 by-hash 索引") from exc
    proc = subprocess.run(
        [zstd_bin, "-q", "-c", "-T0"],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return proc.stdout


def _decompress_stream_bytes(raw):
    if raw.startswith(b"\x28\xb5\x2f\xfd"):
        zstd_bin = shutil.which("zstd")
        if zstd_bin:
            proc = subprocess.run(
                [zstd_bin, "-q", "-d", "-c"],
                input=raw,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            )
            return proc.stdout
        import zstandard  # type: ignore
        return zstandard.ZstdDecompressor().decompress(raw)
    return raw


def read_flp_v2_header(flp_path):
    """Read .FLP/meta.json and .FLP/files.tsv from the head of a v2 .flp archive."""
    with open(flp_path, "rb") as f:
        raw_head = f.read(6)
        f.seek(0)
        if raw_head.startswith(b"\x28\xb5\x2f\xfd"):
            zstd_bin = shutil.which("zstd")
            if zstd_bin:
                proc = subprocess.Popen(
                    [zstd_bin, "-q", "-d", "-c", flp_path],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                try:
                    return _parse_v2_tar_header(proc.stdout)
                finally:
                    proc.stdout.close()
                    proc.terminate()
                    proc.wait(timeout=5)
            import zstandard  # type: ignore
            with zstandard.ZstdDecompressor().stream_reader(f) as reader:
                return _parse_v2_tar_header(reader)
        return _parse_v2_tar_header(f)


def _parse_v2_tar_header(stream):
    meta = None
    files_tsv = ""
    with tarfile.open(fileobj=stream, mode="r|*") as tf:
        for i, member in enumerate(tf):
            if i >= 4:
                break
            name = member.name
            while name.startswith("./"):
                name = name[2:]
            name = name.lstrip("/")
            if name == ".FLP/meta.json":
                extracted = tf.extractfile(member)
                if extracted is not None:
                    meta = json.loads(extracted.read().decode("utf-8"))
            elif name == ".FLP/files.tsv":
                extracted = tf.extractfile(member)
                if extracted is not None:
                    files_tsv = extracted.read().decode("utf-8")
            elif meta is not None:
                break
    if meta is None:
        raise ValueError("未在归档头部找到 .FLP/meta.json")
    return meta, files_tsv


def extract_commands_from_tsv(pkg_meta, files_tsv):
    """Extract command-not-found entries from a package's .FLP/files.tsv."""
    cmds = []
    name = pkg_meta.get("name", "")
    arch = pkg_meta.get("arch", "")
    for line in files_tsv.splitlines():
        cols = line.split("\t")
        if len(cols) < 2:
            continue
        path, ftype = cols[0], cols[1]
        if ftype not in ("reg", "sym", "lnk"):
            continue
        for prefix in CMD_PREFIXES:
            if path.startswith(prefix) and "/" not in path[len(prefix):]:
                cmds.append({
                    "command": path[len(prefix):],
                    "path": path,
                    "pkg_name": name,
                    "pkg_arch": arch,
                })
                break
    return cmds


def build_by_hash_entry(prefix, payload_obj):
    """Serialize payload_obj as zstd-compressed JSON and return (rel_path, bytes, file_ref)."""
    raw_json = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    compressed = _compress_zstd_bytes(raw_json)
    digest = hashlib.sha256(compressed).hexdigest()
    rel_path = f"by-hash/{prefix}.{digest[:16]}.json.zst"
    ref = {
        "path": rel_path,
        "sha256": digest,
        "size": len(compressed),
    }
    return rel_path, compressed, ref


def build_release_bundle(channel, repo_name, arch, packages, commands=None, prev_serial=0, expiry_hours=DEFAULT_EXPIRY_HOURS):
    """Build v2 Release.json bytes and by-hash compressed index blobs."""
    pkg_rel, pkg_blob, pkg_ref = build_by_hash_entry(
        "packages",
        {"format_version": FORMAT_VERSION, "packages": list(packages)},
    )
    cmd_rel, cmd_blob, cmd_ref = build_by_hash_entry(
        "commands",
        {"format_version": FORMAT_VERSION, "commands": list(commands or [])},
    )
    now = int(time.time())
    release = {
        "format_version": FORMAT_VERSION,
        "channel": channel,
        "repo": repo_name,
        "arch": arch,
        "serial": int(prev_serial) + 1,
        "generated_at": now,
        "expires_at": now + int(expiry_hours) * 3600,
        "files": {
            "packages": pkg_ref,
            "commands": cmd_ref,
        },
    }
    release_bytes = (json.dumps(release, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    return release, release_bytes, {pkg_rel: pkg_blob, cmd_rel: cmd_blob}


def publish_v2_release_sftp(sftp, ssh_utils, source_repo, root, channel, repo_name, arch,
                            packages, commands, key_text, passphrase,
                            expiry_hours=DEFAULT_EXPIRY_HOURS):
    """Atomically publish v2 index blobs, Release.json.sig, then Release.json over SFTP."""
    base_dir = repo_arch_dir(root, channel, repo_name, arch)
    prev_serial = 0
    existing_raw = ssh_utils.sftp_read_bytes(sftp, posixpath.join(base_dir, "Release.json"))
    if existing_raw is not None:
        try:
            prev_serial = int(json.loads(existing_raw.decode("utf-8")).get("serial", 0))
        except Exception:
            prev_serial = 0

    release, release_bytes, blobs = build_release_bundle(
        channel, repo_name, arch, packages, commands,
        prev_serial=prev_serial, expiry_hours=expiry_hours,
    )

    # 1. Upload immutable by-hash/* blobs first
    for rel_path, blob in blobs.items():
        full_path = posixpath.join(base_dir, rel_path)
        ssh_utils.sftp_write_bytes(sftp, full_path, blob)

    # 2. Upload Release.json.sig second
    if key_text:
        sig_text = source_repo.sign_bytes(key_text, passphrase, release_bytes)
        sig_bytes = sig_text.strip().encode("utf-8") + b"\n"
        sig_tmp = posixpath.join(base_dir, "Release.json.sig.tmp")
        sig_final = posixpath.join(base_dir, "Release.json.sig")
        ssh_utils.sftp_write_bytes(sftp, sig_tmp, sig_bytes)
        ssh_utils.sftp_replace(sftp, sig_tmp, sig_final)

    # 3. Atomically replace Release.json LAST
    rel_tmp = posixpath.join(base_dir, "Release.json.tmp")
    rel_final = posixpath.join(base_dir, "Release.json")
    ssh_utils.sftp_write_bytes(sftp, rel_tmp, release_bytes)
    ssh_utils.sftp_replace(sftp, rel_tmp, rel_final)
    return release
