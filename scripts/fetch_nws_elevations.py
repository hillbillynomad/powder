"""Save the elevations NWSProvider.query_point needs, so the export doesn't ask for them every time.

The provider picks a point near mid-mountain from rings of candidates around each US resort, by
elevation. Those never change, but looking them up live costs one unit of Open-Meteo's free quota
per point: 25 points for each of ~60 resorts, more than all the weather requests of an export.

Run after adding or moving a US resort, or changing the rings in powder/providers/nws.py
(tests/unit/test_nws_elevations.py fails when the file is out of date). Only resorts that are
missing are looked up; --all looks every one up again.

Usage:
    poetry run python scripts/fetch_nws_elevations.py [--all]
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from powder.providers import nws  # noqa: E402
from powder.resorts import load_resorts  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--all", action="store_true", help="look up every resort again")
    args = parser.parse_args()

    have = {} if args.all else nws.saved_elevations()
    out, failed = {}, []
    for resort in load_resorts():
        if resort.country != "US" or not nws.needs_lookup(resort):
            continue
        key = nws.elevation_key(resort.latitude, resort.longitude)
        points = nws.candidate_points(resort.latitude, resort.longitude)
        elevations = have.get(key)
        if elevations is None:
            print(f"{resort.name}...", flush=True)
            try:
                elevations = nws.fetch_elevations(points)
            except Exception as e:
                failed.append(f"{resort.name}: {e}")
                continue
        if len(elevations) != len(points):
            failed.append(f"{resort.name}: {len(elevations)} elevations for {len(points)} points")
            continue
        out[key] = elevations

    lines = ",\n".join(f"    {json.dumps(k)}: {json.dumps(out[k])}" for k in sorted(out))
    nws.ELEVATIONS_FILE.write_text(
        f'{{\n  "grid": {json.dumps(nws.search_grid())},\n  "elevations_m": {{\n{lines}\n  }}\n}}\n',
        encoding="utf-8", newline="\n")
    print(f"{len(out)} resorts in {nws.ELEVATIONS_FILE}")
    for f in failed:
        print(f"ERROR: {f}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
