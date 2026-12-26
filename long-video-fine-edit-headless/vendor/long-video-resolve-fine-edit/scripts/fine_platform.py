"""Cross-platform locking and safe atomic file helpers for macOS and Windows."""
from contextlib import contextmanager
import os
from pathlib import Path
import time


@contextmanager
def file_lock(path, *, wait=False, error_cls=ValueError, busy_message='文件锁已被占用', timeout=10.0):
    """Advisory file lock supporting POSIX fcntl and Windows msvcrt."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = 'a+b' if os.name == 'nt' else 'a+'
    with target.open(mode) as stream:
        if os.name == 'nt':
            import msvcrt
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b'\0')
                stream.flush()
            deadline = time.monotonic() + timeout
            while True:
                stream.seek(0)
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if not wait or time.monotonic() >= deadline:
                        raise error_cls(busy_message) from exc
                    time.sleep(0.05)
            try:
                yield
            finally:
                stream.seek(0)
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl
            flags = fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB
            try:
                fcntl.flock(stream, flags)
            except BlockingIOError as exc:
                raise error_cls(busy_message) from exc
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)


def atomic_publish_no_clobber(temporary, target):
    """Publish a staged file to target without overwriting an existing file."""
    temp = Path(temporary)
    dst = Path(target)
    if dst.exists() or dst.is_symlink():
        raise FileExistsError(str(dst))
    try:
        os.link(temp, dst)
    except OSError:
        if dst.exists() or dst.is_symlink():
            raise FileExistsError(str(dst))
        os.replace(temp, dst)
