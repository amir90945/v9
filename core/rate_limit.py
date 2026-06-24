from __future__ import annotations

import time
from threading import RLock

_LOCK = RLock()
_LAST_SEEN: dict[tuple[int, str], float] = {}
_MAX_ENTRIES = 20_000


def allow(user_id: int | str, action: str, cooldown_seconds: float) -> bool:
    """Return False when the same user repeats an action inside its cooldown."""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    now = time.monotonic()
    key = (uid, str(action))
    with _LOCK:
        previous = _LAST_SEEN.get(key)
        if previous is not None and now - previous < max(0.0, float(cooldown_seconds)):
            return False
        _LAST_SEEN[key] = now
        if len(_LAST_SEEN) > _MAX_ENTRIES:
            threshold = now - 3600
            stale = [item for item, stamp in _LAST_SEEN.items() if stamp < threshold]
            for item in stale[: len(_LAST_SEEN) // 2]:
                _LAST_SEEN.pop(item, None)
        return True


def reset_for_tests() -> None:
    with _LOCK:
        _LAST_SEEN.clear()
