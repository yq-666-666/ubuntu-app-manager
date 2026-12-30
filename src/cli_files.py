"""只读命令入口、安装记录和用于确认操作的文件标识。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path


COMMAND = re.compile(r"[\w][\w.+-]{0,199}")


def metadata(path: Path, limit=512 * 1024) -> dict:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return {}
        value = json.loads(path.read_bytes())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def revision(paths) -> str:
    """文件被同名替换或链接改指其他位置后，使旧确认失效。"""
    digest = hashlib.sha256()
    for path in paths:
        info = path.lstat()
        digest.update(os.fsencode(path))
        digest.update(str((info.st_dev, info.st_ino, info.st_ctime_ns, info.st_size)).encode())
    return digest.hexdigest()
