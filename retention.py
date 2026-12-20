import os
import threading
import traceback

import config
import db

_started = False
_lock = threading.Lock()


def cleanup_expired():
    """删除超过保留期的构建产物，构建记录保留并标记产物已清理。"""
    count = 0
    base = os.path.realpath(config.ARTIFACT_DIR)
    for build in db.list_expired_builds():
        artifact_path = build.get("artifact_path")
        if artifact_path:
            try:
                real_path = os.path.realpath(artifact_path)
                if os.path.commonpath([real_path, base]) == base and os.path.isfile(real_path):
                    os.remove(real_path)
                    directory = os.path.dirname(real_path)
                    if directory != base:
                        try:
                            os.rmdir(directory)
                        except OSError:
                            pass
            except OSError:
                traceback.print_exc()
        db.update_build(
            build["id"],
            {
                "artifact_deleted": 1,
                "progress_message": "产物已过期清理",
            },
        )
        count += 1
    return count


def start_retention_loop(interval_seconds=3600):
    global _started
    with _lock:
        if _started:
            return
        _started = True

    def loop():
        while True:
            try:
                cleanup_expired()
            except BaseException:
                traceback.print_exc()
            threading.Event().wait(interval_seconds)

    threading.Thread(target=loop, daemon=True, name="retention").start()
