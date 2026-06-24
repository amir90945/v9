from __future__ import annotations

import os
from pathlib import Path
from typing import BinaryIO

_HANDLE: BinaryIO | None = None


def acquire_single_instance(lock_file: Path) -> None:
    """Hold a non-blocking OS file lock for the lifetime of the process."""
    global _HANDLE
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_file.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            if handle.read(1) == b"":
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, BlockingIOError) as exc:
        handle.close()
        raise RuntimeError("Another VordexFX bot process is already using this database") from exc
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()).encode("ascii"))
    handle.flush()
    _HANDLE = handle
