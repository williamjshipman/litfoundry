"""File locks that prove whether the process that took them is still alive."""

import os
import sys
from pathlib import Path

# Lock one byte far past the end, so Windows' mandatory locks never block reads.
_LOCK_OFFSET = 1 << 30


class ProcessLock:
    """An exclusive lock the operating system releases when its holder dies.

    Unlike an expiring lease, a paused or slow process keeps this lock. The
    data root must be on a local disk, so every process sees the same locks.
    """

    def __init__(self, path: Path):
        """Prepare a lock on a file without opening it."""
        self.path = path
        self._fd: int | None = None

    def acquire(self, *, create: bool = True) -> bool:
        """Take the lock without waiting.

        Args:
            create: Create a missing file; otherwise a missing file is not lockable.

        Returns:
            True if this object now holds the lock

        """
        flags = os.O_RDWR | (os.O_CREAT if create else 0) | getattr(os, "O_NOINHERIT", 0)
        try:
            fd = os.open(self.path, flags, 0o600)
        except FileNotFoundError:
            if create:
                raise
            return False
        try:
            if sys.platform == "win32":
                import msvcrt

                os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def release(self, *, unlink: bool = True) -> None:
        """Release the lock.

        Args:
            unlink: Remove the file too. Only for names that are never used again:
                POSIX can remove a file that another process has just locked, and
                the next process would then lock a new file with the same name.

        """
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        os.close(fd)  # Closing the only handle releases the lock on every platform.
        if unlink:
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass  # Another process is probing it; an unlocked file is harmless.
