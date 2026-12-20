"""
Presenter control over the grid, for a changeover on demand.

The facility's outage schedule is realistic, which means hour-scale and irregular. That is
correct for history and useless for a meeting: nobody wants to wait for a scheduled outage
to show a changeover. This forces one.

    python -m demos.schimaticblue.outage on      # grid fails now
    python -m demos.schimaticblue.outage off     # grid restored, held on
    python -m demos.schimaticblue.outage auto    # back to the schedule
    python -m demos.schimaticblue.outage         # report current state

The simulator re-reads the flag every poll, so the effect is immediate: the source tag
flips, the generator picks up after the changeover dead time, and diesel starts burning.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

FLAG = Path(os.environ.get("SBE_OUTAGE_FLAG", "/tmp/sbe-demo-outage"))
STATES = {"on", "off", "auto"}


def read_override() -> bool | None:
    """True = grid forced available, False = forced out, None = follow the schedule."""
    try:
        state = FLAG.read_text().strip()
    except OSError:
        return None
    if state == "on":       # outage ON -> grid NOT available
        return False
    if state == "off":      # outage OFF -> grid held available
        return True
    return None


def main() -> None:
    if len(sys.argv) < 2:
        cur = read_override()
        print({None: "auto (following the schedule)",
               True: "off (grid held available)",
               False: "on (grid forced out)"}[cur])
        return
    state = sys.argv[1].lower()
    if state not in STATES:
        raise SystemExit(f"usage: outage.py [{'|'.join(sorted(STATES))}]")
    if state == "auto":
        FLAG.unlink(missing_ok=True)
        print("grid: following the schedule")
    else:
        FLAG.write_text(state)
        print("grid: FORCED OUT, generator will pick up after the changeover"
              if state == "on" else "grid: held available")


if __name__ == "__main__":
    main()
