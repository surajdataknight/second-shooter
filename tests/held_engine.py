"""the engine with every file but the first held back until a gate file appears (tests/test_window.py).

    python -m tests.held_engine GATE FIRST_REL_PATH
"""

import sys
import time
from pathlib import Path

from second_shooter import engine, importer


def main() -> int:
    gate, first = Path(sys.argv[1]), sys.argv[2]
    read_entry = importer.read_entry

    def held(entry, *args):
        if entry.rel_path != first:
            end = time.monotonic() + 30
            while not gate.exists() and time.monotonic() < end:
                time.sleep(0.02)
        return read_entry(entry, *args)

    importer.read_entry = held
    # no batch is due for an hour, so a picture can only show if the first photo is committed on its own
    importer.COMMIT_EVERY_S = 3600
    return engine.main()


if __name__ == "__main__":
    sys.exit(main())
