import os

from cryptography.fernet import Fernet, InvalidToken

import config

_fernet = None


def _get_fernet():
    global _fernet
    if _fernet is not None:
        return _fernet
    key_path = config.FERNET_KEY_FILE
    os.makedirs(os.path.dirname(key_path), exist_ok=True)
    if os.path.exists(key_path):
        with open(key_path, "rb") as f:
            key = f.read().strip()
    else:
        key = Fernet.generate_key()
        with open(key_path, "wb") as f:
            f.write(key)
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass
    _fernet = Fernet(key)
    return _fernet


def encrypt_secret(value):
    if not value:
        return None
    return _get_fernet().encrypt(value.encode("utf-8")).decode("utf-8")


def decrypt_secret(value):
    if not value:
        return None
    try:
        return _get_fernet().decrypt(value.encode("utf-8")).decode("utf-8")
    except InvalidToken:
        # 密钥文件被替换后无法解密旧数据；返回 None，让上层提示重新填写凭据。
        return None
