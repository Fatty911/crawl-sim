"""One SIM catalog builder for CNB, artifact processing and Pages redeploys."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil

if __package__:
    from .audit_pages_payload import audit_payload
    from .catalog import BEIJING, SOURCES, gaps, identify, protect, published, usable
    from .merge_data import classify, load_records
    from .verify_publish_superset import verify_retained
else:
    from audit_pages_payload import audit_payload
    from catalog import BEIJING, SOURCES, gaps, identify, protect, published, usable
    from merge_data import classify, load_records
    from verify_publish_superset import verify_retained

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ("index.html", "app.js", "style.css", "config/filter_conditions.json")


def dump(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode())


def observations(directory, now):
    rows, complete = [], {}
    for key, source in SOURCES.items():
        path = directory / f"{key}.json"
        status = directory / f"{key}.status.json"
        complete[source] = False
        if not path.is_file():
            continue
        try:
            batch = load_records(path)
            if not all(isinstance(r, dict) and r.get("source") == source and r.get("plan_name") for r in batch):
                raise ValueError("mismatched or incomplete source identity")
            normalized = [classify(r) for r in batch]
            for row in normalized:
                if not usable(row, now):
                    raise ValueError("outdated or missing observation timestamp")
        except (KeyError, ValueError, TypeError, AttributeError) as error:
            print(f"{source}: rejected malformed batch ({type(error).__name__})")
            continue
        rows.extend(normalized)
        if status.is_file():
            try:
                state = json.loads(status.read_bytes())
                complete[source] = bool(batch and isinstance(state, dict) and state.get("source") == source
                                        and state.get("row_count") == len(batch)
                                        and state.get("complete") is True and not state.get("issues"))
            except ValueError:
                print(f"{source}: invalid completion marker")
    if not rows:
        raise ValueError("all operators failed, refusing to republish old rows as a new crawl")
    return identify(rows, now.astimezone(BEIJING).date()), complete


def previous(path, now):
    rows = load_records(path)
    return identify([classify(r) for r in rows], now.astimezone(BEIJING).date())


def build(directory, baseline, now):
    fresh, complete = observations(directory, now)
    rows = protect(fresh, baseline, complete, now)
    verify_retained(baseline, rows, complete, now)
    print(f"fresh={len(fresh)} retained={sum(r['stale'] for r in rows)} complete={complete}")
    return rows, complete


def stage(rows, site, complete, now, *, minimum=30, replay=False, aws=None):
    filtered = [r for r in rows if published(r)]
    if len(filtered) < minimum:
        raise ValueError(f"too few publishable tariffs: {len(filtered)} < {minimum}")
    shown = [r for r in filtered if r.get("default_show")]
    counts = Counter(r["source"] for r in filtered)
    today = now.astimezone(BEIJING).date()
    queue = gaps(filtered, today)
    files = {"latestJson": "data/latest.json", "filteredJson": "data/filtered.json", "gapsJson": "data/gaps.json"}
    times = [datetime.fromisoformat(r["last_verified_at"].replace("Z", "+00:00"))
             for r in filtered if usable(r, now)]
    manifest = {
        "schemaVersion": 2, "updatedAt": now.isoformat(), "date": today.strftime("%Y%m%d"),
        "observedAt": max(times).isoformat() if times else None, "replay": replay,
        "rowCount": len(filtered), "shownCount": len(shown), "sources": sorted(counts),
        "sourceCounts": dict(counts), "sourceComplete": complete,
        "staleCount": sum(bool(r.get("stale")) for r in filtered),
        "gapCount": len(queue), "files": files,
    }
    if aws and not replay:
        manifest["aws"] = aws
    errors = audit_payload(filtered, shown, manifest)
    if errors:
        raise ValueError(", ".join(errors))
    site.mkdir(parents=True, exist_ok=True)
    for name in (*FRONTEND, "CNAME"):
        source = ROOT / "config/filter_conditions.json" if name.startswith("config/") else ROOT / "docs" / name
        dest = site / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
    (site / ".nojekyll").touch()
    for key, payload in (("filteredJson", filtered), ("latestJson", shown), ("gapsJson", queue)):
        dump(site / files[key], payload)
    inventory = {}
    for name in (*FRONTEND, *files.values()):
        data = (site / name).read_bytes()
        inventory[name] = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    manifest["assets"] = inventory
    dump(site / "data/manifest.json", manifest)
    print(f"published candidates={len(filtered)} recommended={len(shown)} gaps={len(queue)} sources={counts}")
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--input", type=Path, help="reprocess a verified release without claiming a new observation")
    mode.add_argument("--data-dir", type=Path)
    mode.add_argument("--plan", type=Path, help="write missing fields for prioritized fetching")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--site", type=Path, default=Path("site"))
    parser.add_argument("--min-records", type=int, default=30)
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    if args.input:
        rows = previous(args.input, now)
        for row in rows:
            if not usable(row, now):
                row.update(stale=True, recommendation_eligible=False, default_show=False)
        complete = {}
    else:
        if not args.baseline:
            parser.error("provide a verified --baseline")
        baseline = previous(args.baseline, now)
        if args.plan:
            dump(args.plan, gaps(baseline, now.astimezone(BEIJING).date()))
            return
        rows, complete = build(args.data_dir, baseline, now)
    if args.site.exists() and any(args.site.iterdir()):
        raise ValueError("site destination must be empty")
    aws = None
    if args.data_dir and os.getenv("AWS_RAW_ID"):
        aws = {"producer": os.environ["AWS_PRODUCER_SHA"], "sha256": os.environ["AWS_RAW_SHA256"]}
    stage(rows, args.site, complete, now, minimum=args.min_records, replay=bool(args.input), aws=aws)


if __name__ == "__main__":
    main()
