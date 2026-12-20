import io
import posixpath
import re
import shlex
from contextlib import contextmanager

import paramiko

from crypto import decrypt_secret


def _load_pkey(machine):
    key_text = decrypt_secret(machine.get("private_key_enc"))
    if not key_text:
        return None
    passphrase = decrypt_secret(machine.get("passphrase_enc")) or None
    key_classes = [paramiko.Ed25519Key, paramiko.ECDSAKey, paramiko.RSAKey]
    if hasattr(paramiko, "DSSKey"):
        key_classes.append(paramiko.DSSKey)
    last_error = None
    for key_class in key_classes:
        try:
            return key_class.from_private_key(io.StringIO(key_text), password=passphrase)
        except Exception as e:  # 尝试下一种私钥格式
            last_error = e
    raise RuntimeError("无法解析私钥: " + str(last_error))


def _auth_kwargs(machine):
    pkey = _load_pkey(machine)
    if pkey is not None:
        return {"pkey": pkey}
    password = decrypt_secret(machine.get("password_enc"))
    if password:
        return {"password": password}
    raise RuntimeError("机器没有可用的密码或私钥，请编辑机器重新填写凭据")


def open_client(machine, timeout=15):
    """根据数据库中的机器记录建立 SSH 连接。"""
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    kwargs = {
        "hostname": machine["host"],
        "port": int(machine.get("port") or 22),
        "username": machine["username"],
        "timeout": timeout,
        "banner_timeout": timeout,
        "auth_timeout": timeout,
        "allow_agent": False,
        "look_for_keys": False,
    }
    kwargs.update(_auth_kwargs(machine))
    client.connect(**kwargs)
    transport = client.get_transport()
    if transport is not None:
        transport.set_keepalive(30)
    return client


@contextmanager
def machine_client(machine, timeout=15):
    client = open_client(machine, timeout=timeout)
    try:
        yield client
    finally:
        client.close()


@contextmanager
def sftp_client(machine, timeout=15):
    """只建立 SFTP 会话，不执行任何远程 shell 命令。

    SFTP 本身运行在 SSH transport 之上，但这里不会打开 exec 通道。
    """
    transport = paramiko.Transport((machine["host"], int(machine.get("port") or 22)))
    if hasattr(transport, "banner_timeout"):
        transport.banner_timeout = timeout
    if hasattr(transport, "auth_timeout"):
        transport.auth_timeout = timeout
    auth = _auth_kwargs(machine)
    transport.connect(username=machine["username"], **auth)
    sftp = None
    try:
        sftp = paramiko.SFTPClient.from_transport(transport)
        if sftp is None:
            raise RuntimeError("无法建立 SFTP 会话")
        sftp.get_channel().settimeout(timeout)
        yield sftp
    finally:
        if sftp is not None:
            sftp.close()
        transport.close()


def run_command(client, command, on_line=None):
    """执行远程命令，合并标准输出和错误输出，返回 (退出码, 全部输出)。"""
    channel = client.get_transport().open_session()
    channel.set_combine_stderr(True)
    channel.exec_command(command)
    stream = channel.makefile("rb")
    output = []
    try:
        for raw_line in iter(stream.readline, b""):
            line = raw_line.decode("utf-8", "replace")
            output.append(line)
            if on_line is not None:
                on_line(line.rstrip("\r\n"))
    finally:
        stream.close()
    return channel.recv_exit_status(), "".join(output)


def _remote_home(client):
    exit_code, output = run_command(client, 'printf %s "$HOME"')
    if exit_code != 0:
        raise RuntimeError("无法获取远程 HOME 目录: " + output.strip())
    home = output.strip()
    if not home:
        raise RuntimeError("远程 HOME 目录为空")
    return home


def expand_remote_path(client, remote_path):
    remote_path = (remote_path or "").strip()
    if remote_path in ("", "~"):
        return _remote_home(client)
    if remote_path.startswith("~/"):
        return posixpath.join(_remote_home(client), remote_path[2:])
    if not remote_path.startswith("/"):
        return posixpath.join(_remote_home(client), remote_path)
    return remote_path


def ensure_remote_dir(client, remote_path):
    """确保远程目录存在，返回展开后的绝对路径。"""
    absolute = expand_remote_path(client, remote_path)
    exit_code, output = run_command(
        client, f"mkdir -p {shlex.quote(absolute)}"
    )
    if exit_code != 0:
        raise RuntimeError("无法创建远程目录 " + absolute + ": " + output.strip())
    return absolute


def remove_remote_path(client, remote_path):
    exit_code, output = run_command(
        client, f"rm -rf -- {shlex.quote(remote_path)}"
    )
    return exit_code == 0, output


def sftp_expand_path(sftp, remote_path):
    """使用 SFTP 的当前目录展开 ~ 和相对路径，不执行远程命令。"""
    remote_path = (remote_path or "").strip()
    try:
        home = sftp.getcwd() or sftp.normalize(".")
    except OSError:
        home = sftp.normalize(".")
    if remote_path in ("", "~"):
        return home
    if remote_path.startswith("~/"):
        return posixpath.join(home, remote_path[2:])
    if not remote_path.startswith("/"):
        return posixpath.join(home, remote_path)
    return remote_path


def sftp_ensure_dir(sftp, remote_path):
    """仅使用 SFTP 创建多级目录，返回绝对路径。"""
    absolute = sftp_expand_path(sftp, remote_path)
    current = "/" if absolute.startswith("/") else ""
    for part in [p for p in absolute.split("/") if p]:
        current = posixpath.join(current, part) if current else part
        try:
            sftp.stat(current)
        except IOError:
            sftp.mkdir(current)
    return absolute


def sftp_read_bytes(sftp, remote_path):
    try:
        with sftp.open(remote_path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None
    except IOError as e:
        if getattr(e, "errno", None) == 2:
            return None
        raise


def sftp_write_bytes(sftp, remote_path, data):
    with sftp.open(remote_path, "wb") as f:
        f.write(data)


def sftp_write_text(sftp, remote_path, text):
    sftp_write_bytes(sftp, remote_path, text.encode("utf-8"))


def sftp_upload(sftp, local_path, remote_path):
    sftp.put(local_path, remote_path)


def test_machine(machine):
    """测试构建机器连接并返回远端环境信息。"""
    with machine_client(machine) as client:
        exit_code, output = run_command(
            client, 'uname -srm; python3 --version 2>&1; echo HOME=$HOME'
        )
    if exit_code != 0:
        raise RuntimeError("远程命令执行失败: " + output.strip())
    return output.strip()


def test_source_connection(machine):
    """测试源机器：只建立 SFTP 会话并准备目录，不执行任何远程命令。"""
    source_name = (machine.get("source_name") or "main").strip()
    with sftp_client(machine) as sftp:
        home = sftp.getcwd() or sftp.normalize(".")
        root = sftp_ensure_dir(sftp, machine.get("remote_dir") or "~/flp-source")
        target = sftp_ensure_dir(sftp, posixpath.join(root, "packages", source_name))
    return "SFTP 连接成功\nHOME=" + str(home) + "\n源目录=" + target + "\n源名称=" + source_name


def _split_dependency_list(value):
    if not value:
        return []
    return [item.strip() for item in re.split(r"[,\n]+", value) if item.strip()]


def _parse_version(value):
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", value or "")
    if not match:
        return None
    return (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3) or 0),
    )


def check_build_environment(machine, client=None):
    """检查构建机器的 Python3 版本以及用户配置的模块/命令。"""
    min_version = _parse_version(machine.get("python_min_version") or "3.10") or (3, 10, 0)
    modules = _split_dependency_list(machine.get("python_modules"))
    commands = _split_dependency_list(machine.get("system_commands"))

    def _check(active_client):
        messages = []
        exit_code, output = run_command(active_client, "python3 --version")
        if exit_code != 0:
            return False, "python3 不可用: " + output.strip()
        python_version = _parse_version(output)
        if python_version is None:
            return False, "无法识别 python3 版本: " + output.strip()
        version_text = ".".join(str(part) for part in python_version)
        if python_version < min_version:
            return False, f"Python 版本过低: {version_text}，需要至少 " + ".".join(str(part) for part in min_version)
        messages.append("Python " + version_text)

        missing_modules = []
        for module in modules:
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", module):
                missing_modules.append(module + " (名称非法)")
                continue
            code = (
                "import importlib.util,sys; "
                f"sys.exit(0 if importlib.util.find_spec({module!r}) else 1)"
            )
            exit_code, _ = run_command(active_client, "python3 -c " + shlex.quote(code))
            if exit_code != 0:
                missing_modules.append(module)
        missing_commands = []
        for command in commands:
            if not re.match(r"^[A-Za-z0-9._-]+$", command):
                missing_commands.append(command + " (名称非法)")
                continue
            exit_code, _ = run_command(active_client, "command -v " + shlex.quote(command))
            if exit_code != 0:
                missing_commands.append(command)

        if missing_modules:
            messages.append("缺少 Python 模块: " + ", ".join(missing_modules))
        if missing_commands:
            messages.append("缺少系统命令: " + ", ".join(missing_commands))
        if missing_modules or missing_commands:
            return False, "\n".join(messages)
        messages.append("环境检查通过")
        return True, "\n".join(messages)

    if client is not None:
        return _check(client)
    with machine_client(machine) as active_client:
        return _check(active_client)
