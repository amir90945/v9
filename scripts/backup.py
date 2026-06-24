#!/usr/bin/env python3
from __future__ import annotations

import shutil
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import SETTINGS  # noqa: E402


def main() -> int:
    source = SETTINGS.db_file
    if not source.is_file():
        raise SystemExit(f"Database file not found: {source}")
    target_dir = SETTINGS.backup_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = target_dir / f"manual-{stamp}.json"
    shutil.copy2(source, target)
    cutoff = datetime.now(UTC) - timedelta(days=30)
    for item in target_dir.glob("manual-*.json"):
        try:
            modified = datetime.fromtimestamp(item.stat().st_mtime, UTC)
            if modified < cutoff:
                item.unlink()
        except OSError:
            continue
    print(f"Backup created: {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
