"""Validate actual SIM arrays, not a wrapper from another market."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path

if __package__:
    from .catalog import observation, published, SOURCES
else:
    from catalog import observation, published, SOURCES


def audit_payload(rows, shown=None, manifest=None):
    errors = []
    if not isinstance(rows, list) or not rows or any(not isinstance(r, dict) for r in rows):
        return ["expected non-empty tariff array"]
    keys = [r.get("variant_id") for r in rows]
    if not all(keys) or len(keys) != len(set(keys)):
        errors.append("missing or duplicate variant ID")
    for r in rows:
        if r.get("source") not in SOURCES.values() or not r.get("plan_name") or not published(r):
            errors.append("ineligible tariff")
        elif r.get("variant_id") != observation(r):
            errors.append("variant does not match its evidence")
        if r.get("default_show") and (
            not r.get("recommendation_eligible") or r.get("sale_status") != "在售"
            or r.get("conflicts") or r.get("quality_flags") or r.get("stale")
            or r.get("restricted") or r.get("excluded_phone_contract")
            or not (r.get("monthly_fee") or 0) > 0 or not (r.get("monthly_general_gb") or 0) > 0
        ):
            errors.append("unsafe recommendation")
    expected = [r for r in rows if r.get("default_show")]
    if shown is not None and expected != shown:
        errors.append("latest must be the exact ordered recommended subset")
    if manifest is not None:
        counts = Counter(r["source"] for r in rows)
        if (manifest.get("rowCount") != len(rows) or manifest.get("shownCount") != len(expected)
                or manifest.get("sources") != sorted(counts) or manifest.get("sourceCounts") != counts):
            errors.append("inconsistent aggregate counts")
    return sorted(set(errors))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload", type=Path, required=True)
    parser.add_argument("--latest", type=Path)
    parser.add_argument("--manifest", type=Path)
    args = parser.parse_args()
    errors = audit_payload(*(json.loads(p.read_bytes()) if p else None
                             for p in (args.payload, args.latest, args.manifest)))
    if errors:
        raise SystemExit(", ".join(errors))
    print("SIM catalog audit passed")


if __name__ == "__main__":
    main()
