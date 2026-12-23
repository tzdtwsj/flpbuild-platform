import hashlib
import json
import lzma
import os
import warnings

from pgpy import PGPKey

warnings.filterwarnings("ignore", module="pgpy")


def build_index_entry(build, spec, artifact_path):
    """构造模块与 fmupm add-pkg 写入 Packages.xz 的相同结构。"""
    hashes = {"md5": hashlib.md5(), "sha1": hashlib.sha1(), "sha256": hashlib.sha256(), "sha512": hashlib.sha512()}
    with open(artifact_path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            for digest in hashes.values():
                digest.update(chunk)
    return {
        "meta_version": 1,
        "name": spec["name"],
        "version": spec["version"],
        "architecture": spec.get("architecture", "x86_64"),
        "description": spec.get("description", ""),
        "license": spec.get("license", ""),
        "dependencies": spec.get("dependencies") or {},
        "breaks": spec.get("breaks") or {},
        "triggers": spec.get("triggers") or [],
        "builder": spec.get("builder", ""),
        "homepage": spec.get("homepage", ""),
        "hash": {name: digest.hexdigest() for name, digest in hashes.items()},
        "size": os.path.getsize(artifact_path),
    }


def update_index(index, entry):
    result = [
        package for package in index
        if not (
            package.get("name") == entry["name"]
            and package.get("architecture") == entry["architecture"]
            and package.get("version") == entry["version"]
        )
    ]
    result.append(entry)
    return result


def decode_index(raw):
    if raw is None:
        return []
    data = json.loads(lzma.decompress(raw))
    if not isinstance(data, list):
        raise ValueError("Packages.xz 内容不是 JSON 数组")
    return data


def encode_index(index):
    return lzma.compress(json.dumps(index, ensure_ascii=False).encode("utf-8"))


def _load_key(key_text):
    if not key_text or not key_text.strip():
        raise ValueError("没有配置 PGP 私钥")
    try:
        keys = PGPKey.from_blob(key_text)
    except Exception as e:
        raise ValueError("无法解析 PGP 私钥: " + str(e))
    if not keys:
        raise ValueError("PGP 密钥文件中没有可用密钥")
    return keys[0]


def sign_bytes(key_text, passphrase, data):
    key = _load_key(key_text)
    try:
        if not key.is_unlocked:
            if not passphrase:
                raise ValueError("PGP 私钥已加密，需要提供口令")
            with key.unlock(passphrase):
                signature = key.sign(data)
        else:
            signature = key.sign(data)
        return str(signature)
    except ValueError:
        raise
    except Exception as e:
        raise ValueError("PGP 签名失败: " + str(e))


def validate_signing_key(key_text, passphrase=None):
    """确认密钥能实际签名，避免保存一个公钥或错误口令。"""
    sign_bytes(key_text, passphrase, b"flpbuild-key-check")
    return True
