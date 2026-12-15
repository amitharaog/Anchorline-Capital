"""Command line: python -m anchorline <command>

  tick            one pass of the autonomous loop (run by the scheduler)
  check           verify credentials for Alpaca, Claude, email and the database
  report-preview  print today's report without sending it
  close-all       close every open position (manual emergency stop)
"""
from __future__ import annotations

import sys


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "tick"
    if cmd == "tick":
        from .engine import tick
        return 0 if tick() else 1
    if cmd == "check":
        from .checks import run_checks
        return run_checks()
    if cmd == "report-preview":
        from datetime import datetime, timedelta, timezone
        from .market_time import today_et
        from .report import _body
        subject, body = _body(today_et(), datetime.now(timezone.utc) - timedelta(hours=24))
        print(subject + "\n\n" + body)
        return 0
    if cmd == "close-all":
        from .engine import close_all
        close_all("manual close-all")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
