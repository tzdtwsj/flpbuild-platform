import hashlib
import json
import posixpath
import stat

import crypto
import source_repo
import ssh_utils

METADATA_FILENAME = "metadata"
SIGNATURE_MARKER = "-----BEGIN PGP SIGNATURE-----"


def metadata_path(root):
    return posixpath.join(root, METADATA_FILENAME)


def index_rel_path(source_name, architecture):
    return posixpath.join("packages", source_name, architecture, "Packages.xz")


def canonical_json(metadata):
    return json.dumps(
        metadata,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def encode_metadata(metadata, signature_text):
    json_bytes = canonical_json(metadata)
    signature_bytes = signature_text.strip().encode("utf-8")
    return json_bytes + b"\n" + signature_bytes + b"\n"


def decode_metadata(raw):
    marker = SIGNATURE_MARKER.encode("utf-8")
    position = raw.find(marker)
    if position == -1:
        raise ValueError("metadata 中缺少 PGP 签名")
    json_bytes = raw[:position].rstrip(b"\r\n")
    signature = raw[position:].decode("utf-8", "replace").strip()
    try:
        metadata = json.loads(json_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError("metadata 的 JSON 部分无法解析: " + str(e))
    if not isinstance(metadata, dict):
        raise ValueError("metadata 的 JSON 必须是对象")
    metadata.setdefault("repos", {})
    metadata.setdefault("sha256s", {})
    if not isinstance(metadata["repos"], dict):
        raise ValueError("metadata.repos 必须是对象")
    if not isinstance(metadata["sha256s"], dict):
        raise ValueError("metadata.sha256s 必须是对象")
    return metadata, signature


def normalize_metadata(metadata, source_name=None):
    """兼容并迁移旧的 architectures 结构到 repos 结构。"""
    sha256s = metadata.get("sha256s")
    if not isinstance(sha256s, dict):
        raise ValueError("metadata.sha256s 必须是对象")
    repos = metadata.get("repos")
    had_repos = isinstance(repos, dict)
    if not isinstance(repos, dict):
        repos = {}
    normalized = {}
    for repo, arches in repos.items():
        if isinstance(arches, (list, tuple, set)):
            normalized[str(repo)] = sorted(set(str(arch) for arch in arches))
        else:
            normalized[str(repo)] = []
    # 从 sha256s 路径反推 repo/arch，避免旧数据丢失
    for rel_path in sha256s:
        parts = str(rel_path).split("/")
        if len(parts) == 4 and parts[0] == "packages" and parts[3] == "Packages.xz":
            repo, arch = parts[1], parts[2]
            normalized.setdefault(repo, [])
            if arch not in normalized[repo]:
                normalized[repo].append(arch)
                normalized[repo].sort()
    legacy = metadata.get("architectures")
    if isinstance(legacy, list) and source_name and not had_repos:
        normalized.setdefault(source_name, [])
        normalized[source_name] = sorted(
            set(str(arch) for arch in legacy) | set(normalized[source_name])
        )
    metadata["repos"] = {repo: arches for repo, arches in normalized.items() if arches}
    metadata["sha256s"] = sha256s
    metadata.pop("architectures", None)
    return metadata


def sign_metadata(metadata, key_text, passphrase):
    json_bytes = canonical_json(metadata)
    signature = source_repo.sign_bytes(key_text, passphrase, json_bytes)
    return json_bytes + b"\n" + signature.strip().encode("utf-8") + b"\n"


def _listdir_attrs(sftp, path):
    try:
        return sftp.listdir_attr(path)
    except FileNotFoundError:
        return None
    except IOError as e:
        if getattr(e, "errno", None) == 2:
            return None
        raise


def _scan_metadata(sftp, root, source_name=None):
    packages_root = posixpath.join(root, "packages")
    repo_attrs = _listdir_attrs(sftp, packages_root) or []
    repos = {}
    sha256s = {}
    for repo_attr in sorted(repo_attrs, key=lambda item: item.filename):
        if not stat.S_ISDIR(getattr(repo_attr, "st_mode", 0) or 0):
            continue
        repo = repo_attr.filename
        arch_attrs = _listdir_attrs(sftp, posixpath.join(packages_root, repo)) or []
        arches = []
        for arch_attr in sorted(arch_attrs, key=lambda item: item.filename):
            if not stat.S_ISDIR(getattr(arch_attr, "st_mode", 0) or 0):
                continue
            architecture = arch_attr.filename
            index_path = posixpath.join(packages_root, repo, architecture, "Packages.xz")
            raw = ssh_utils.sftp_read_bytes(sftp, index_path)
            if raw is None:
                continue
            arches.append(architecture)
            sha256s[index_rel_path(repo, architecture)] = hashlib.sha256(raw).hexdigest()
        if arches:
            repos[repo] = sorted(arches)
    return {"repos": repos, "sha256s": sha256s}


def load_or_build_metadata(sftp, root, source_name):
    raw = ssh_utils.sftp_read_bytes(sftp, metadata_path(root))
    if raw is not None:
        metadata, _ = decode_metadata(raw)
        normalize_metadata(metadata, source_name)
        return metadata, True
    return _scan_metadata(sftp, root, source_name), False


def write_metadata(sftp, root, metadata, key_text, passphrase):
    path = metadata_path(root)
    temporary = path + ".tmp"
    raw = sign_metadata(metadata, key_text, passphrase)
    ssh_utils.sftp_write_bytes(sftp, temporary, raw)
    ssh_utils.sftp_replace(sftp, temporary, path)


def ensure_metadata(machine):
    """如果 metadata 不存在则扫描现有索引并创建（签名）。返回是否新建。"""
    source_name = (machine.get("source_name") or "main").strip()
    key_text = crypto.decrypt_secret(machine.get("pgp_key_enc"))
    if not key_text:
        raise RuntimeError("源机器没有配置 PGP 私钥，无法创建 metadata")
    passphrase = crypto.decrypt_secret(machine.get("pgp_passphrase_enc"))
    with ssh_utils.sftp_client(machine) as sftp:
        root = ssh_utils.sftp_expand_path(
            sftp, machine.get("remote_dir") or "~/flp-source"
        )
        metadata, existed = load_or_build_metadata(sftp, root, source_name)
        if not existed:
            write_metadata(sftp, root, metadata, key_text, passphrase)
            return True
        return False
