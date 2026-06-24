#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import SETTINGS  # noqa: E402
from core.heartbeat import heartbeat_age_seconds, process_is_alive, read_heartbeat  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-age", type=int, default=SETTINGS.heartbeat_max_age_seconds)
    args = parser.parse_args()
    try:
        data = read_heartbeat(SETTINGS.heartbeat_file)
        age = heartbeat_age_seconds(SETTINGS.heartbeat_file)
        if data.get("status") != "running":
            raise RuntimeError(f"bot status is {data.get('status')!r}")
        if age > max(1, args.max_age):
            raise RuntimeError(f"heartbeat is stale ({age:.1f}s)")
        pid = int(data.get("pid", 0) or 0)
        if not process_is_alive(pid):
            raise RuntimeError("bot process is not alive")
    except Exception as exc:
        print(f"UNHEALTHY: {exc}", file=sys.stderr)
        return 1
    print("HEALTHY")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
