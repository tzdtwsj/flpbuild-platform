import os

import ssh_utils


class BuildTransfer:
    """构建机器的文件传输：优先 SFTP，可在 SFTP 不可用时回退到 SSH cat 管道。"""

    def __init__(self, client, machine):
        self.client = client
        self.machine = machine
        mode = (machine.get("transfer_mode") or "auto").strip().lower()
        if mode not in ("auto", "sftp", "cat"):
            mode = "auto"
        self.mode = mode
        self.sftp = None
        self.sftp_failed = False
        self.used_method = None

    def _sftp_allowed(self):
        return self.mode in ("auto", "sftp") and not self.sftp_failed

    def _open_sftp(self):
        if self.sftp is not None:
            return self.sftp
        try:
            self.sftp = self.client.open_sftp()
        except Exception:
            self.sftp_failed = True
            if self.mode == "sftp":
                raise
            return None
        return self.sftp

    def _disable_sftp(self):
        if self.sftp is not None:
            try:
                self.sftp.close()
            except Exception:
                pass
            self.sftp = None
        self.sftp_failed = True

    def _with_sftp(self, operation, fallback):
        if self._sftp_allowed():
            sftp = self._open_sftp()
            if sftp is not None:
                try:
                    operation(sftp)
                    self.used_method = "sftp"
                    return
                except Exception:
                    if self.mode == "sftp":
                        raise
                    self._disable_sftp()
        self.used_method = "cat"
        fallback()

    def put(self, local_path, remote_path):
        self._with_sftp(
            lambda sftp: sftp.put(local_path, remote_path),
            lambda: ssh_utils.cat_upload_file(self.client, local_path, remote_path),
        )

    def put_bytes(self, remote_path, data):
        def sftp_write(sftp):
            with sftp.open(remote_path, "wb") as f:
                f.write(data)

        self._with_sftp(
            sftp_write,
            lambda: ssh_utils.cat_upload_bytes(self.client, data, remote_path),
        )

    def get(self, remote_path, local_path):
        def cat_get():
            try:
                os.remove(local_path)
            except FileNotFoundError:
                pass
            ssh_utils.cat_download_file(self.client, remote_path, local_path)

        self._with_sftp(
            lambda sftp: sftp.get(remote_path, local_path),
            cat_get,
        )

    def close(self):
        if self.sftp is not None:
            try:
                self.sftp.close()
            except Exception:
                pass
            self.sftp = None
