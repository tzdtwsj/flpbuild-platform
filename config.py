import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INSTANCE_DIR = os.environ.get("FLPBUILD_INSTANCE", os.path.join(BASE_DIR, "instance"))
DB_PATH = os.path.join(INSTANCE_DIR, "platform.db")
ARTIFACT_DIR = os.path.join(INSTANCE_DIR, "artifacts")
LOG_DIR = os.path.join(INSTANCE_DIR, "logs")
SECRET_KEY_FILE = os.path.join(INSTANCE_DIR, "flask_secret.key")
FERNET_KEY_FILE = os.path.join(INSTANCE_DIR, "fernet.key")
PKGBUILDER_PATH = os.path.join(BASE_DIR, "remote", "pkgbuilder.py")

RETENTION_DAYS = int(os.environ.get("FLPBUILD_RETENTION_DAYS", "30"))
TIMEZONE = os.environ.get("FLPBUILD_TIMEZONE", "Asia/Shanghai")
COMMAND_TIMEOUT = int(os.environ.get("FLPBUILD_COMMAND_TIMEOUT", "3600"))

for _directory in (INSTANCE_DIR, ARTIFACT_DIR, LOG_DIR):
    os.makedirs(_directory, exist_ok=True)
