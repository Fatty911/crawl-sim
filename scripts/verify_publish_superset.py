"""Verify that partial crawls did not silently drop live tariff variants."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path

if __package__:
    from .catalog import BEIJING, SOURCES, published, uncovered, usable
else:
    from catalog import BEIJING, SOURCES, published, uncovered, usable


def verify_retained(baseline, candidates, complete, now):
    missing = [r for r in uncovered(baseline, candidates)
               if not complete.get(r["source"]) and published(r) and usable(r, now)]
    if missing:
        raise ValueError(f"lost {len(missing)} offers from incomplete sources")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--data-dir", type=Path)
    args = parser.parse_args()
    if __package__:
        from .merge_data import dedupe
    else:
        from merge_data import dedupe
    base = dedupe(json.loads(args.baseline.read_bytes()))
    current = json.loads(args.candidate.read_bytes())
    completed = {}
    if args.manifest:
        completed = json.loads(args.manifest.read_bytes())["sourceComplete"]
    if args.data_dir:
        # A previously public offer may now exceed the fee cap or require a device.
        # Only current observations can prove that removing it was intentional.
        if __package__:
            from .prepare_pages_payload import observations
        else:
            from prepare_pages_payload import observations
        fresh, _ = observations(args.data_dir, datetime.now(BEIJING))
        current += [r for r in fresh if not published(r)]
    verify_retained(base, current, {s: completed.get(s) is True for s in SOURCES.values()},
                    datetime.now(BEIJING))
    print("incomplete source histories retained")


if __name__ == "__main__":
    main()
