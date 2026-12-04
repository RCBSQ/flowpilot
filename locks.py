import os
import time
from contextlib import contextmanager
from pathlib import Path


class LockBusy(Exception):
    pass


def _pid_alive(pid):
    try:
        import psutil

        return psutil.pid_exists(pid)
    except Exception:  # noqa: BLE001
        return True


def _owner_pid(path):
    try:
        owner = path.read_text(encoding="utf-8", errors="ignore").split()
        return int(owner[0])
    except (OSError, ValueError, IndexError):
        return None


def try_acquire(path, stale_seconds=1800):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, ("%d %.6f\n" % (os.getpid(), time.time())).encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                age = time.time() - path.stat().st_mtime
            except OSError:
                continue
            owner = _owner_pid(path)
            if age > stale_seconds or (owner and not _pid_alive(owner)):
                try:
                    path.unlink()
                except OSError:
                    pass
                continue
            return False
    return False


def release(path):
    path = Path(path)
    try:
        owner = path.read_text(encoding="utf-8", errors="ignore").split()
        if owner and owner[0] == str(os.getpid()):
            path.unlink()
    except OSError:
        pass


def lock_active(path, stale_seconds):
    path = Path(path)
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return False
    if age > stale_seconds:
        return False
    owner = _owner_pid(path)
    return not owner or _pid_alive(owner)


@contextmanager
def acquire_lock(path, stale_seconds=1800):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + 2
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, ("%d %.6f\n" % (os.getpid(), time.time())).encode())
            os.close(fd)
            break
        except FileExistsError:
            try:
                age = time.time() - path.stat().st_mtime
            except OSError:
                age = stale_seconds + 1
            owner = _owner_pid(path)
            if age > stale_seconds or (owner and not _pid_alive(owner)):
                try:
                    path.unlink()
                except OSError:
                    pass
                continue
            if time.time() >= deadline:
                raise LockBusy("锁被占用：%s" % path)
            time.sleep(0.1)
    try:
        yield
    finally:
        try:
            owner = path.read_text(encoding="utf-8", errors="ignore").split()
            if owner and owner[0] == str(os.getpid()):
                path.unlink()
        except OSError:
            pass
