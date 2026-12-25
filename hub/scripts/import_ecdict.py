#!/usr/bin/env python3
"""Build the read-only dictionary DB from ECDICT's CSV.

    curl -L -o /tmp/ecdict.csv https://raw.githubusercontent.com/skywind3000/ECDICT/master/ecdict.csv
    hub/.venv/bin/python hub/scripts/import_ecdict.py /tmp/ecdict.csv /var/lib/oral-hub/ecdict.db

(ECDICT is MIT-licensed; ~770k rows, the DB is ~200 MB and is not part of the nightly backup.)
"""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from oral_hub.dictionary import import_csv  # noqa: E402


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    t0 = time.time()
    n = import_csv(Path(sys.argv[1]), Path(sys.argv[2]))
    print(f"imported {n} entries into {sys.argv[2]} in {time.time() - t0:.1f}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
