"""跨平台非阻塞文件锁；Windows 用 msvcrt，POSIX 用 fcntl。"""
from __future__ import annotations

import sys

if sys.platform == "win32":
    import msvcrt

    def acquire(stream):
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)

    def release(stream):
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def acquire(stream):
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def release(stream):
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
