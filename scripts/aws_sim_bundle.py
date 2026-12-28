"""Private AWS observation handoff. No remote code, archives or dynamic output paths."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from .catalog import SOURCES
from .download_verified_release import download_assets
from .publish_github_release import GitHub

REPO = "Fatty911/crawl-sim"
ASSET = "sim-observations.json"
LIMIT = 24 * 1024 * 1024
MINIMUM = {"unicom": 100, "broadnet": 50, "mobile": 60, "telecom": 80}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def ensure(ok, message):
    if not ok:
        raise ValueError(message)


def validate(data, commit, baseline, now):
    ensure(data["schema"] == 1 and data["producer"] == commit and re.fullmatch("[a-f0-9]{40}", commit),
           "wrong AWS producer")
    ensure(data["baseline"] == baseline and re.fullmatch("[a-f0-9]{64}", baseline), "baseline changed")
    start = datetime.fromisoformat(data["started"])
    ensure(timedelta(0) <= now - start < timedelta(hours=4), "expired AWS batch")
    sources = data["sources"]
    ensure(set(sources) == set(SOURCES), "expected four operator results")
    total = 0
    for name, operator in SOURCES.items():
        result = sources[name]
        rows, state = result["rows"], result["status"]
        ensure(isinstance(rows, list) and state["source"] == operator and state["row_count"] == len(rows)
               and type(state["complete"]) is bool, "operator metadata mismatch")
        if state["complete"]:
            ensure(len(rows) >= MINIMUM[name] and not state.get("issues")
                   and {"全国", "北京"} <= {r.get("region") for r in rows}, "unsubstantiated coverage")
        for row in rows:
            ensure(row["source"] == operator and row.get("plan_name")
                   and not any(k in row for k in ("last_verified_at", "tariff_schema", "stale", "default_show"))
                   and start <= datetime.fromisoformat(row["crawled_at"]) <= now + timedelta(minutes=1),
                   "unexpected or outdated observation")
        total += len(rows)
    ensure(total, "no fresh observations")
    return sources


def check_draft(release, commit, digest):
    ensure(release["draft"] is True and release["target_commitish"] == commit
           and release["tag_name"] == "aws-sim-raw-" + digest[:24], "invalid AWS draft identity")
    assets = release["assets"]
    ensure(len(assets) == 1 and assets[0]["name"] == ASSET and assets[0]["state"] == "uploaded"
           and 0 < assets[0]["size"] <= LIMIT and assets[0]["digest"] == "sha256:" + digest,
           "unexpected AWS draft content")


def receive(api, release_id, commit, digest, baseline_path, directory, now):
    ensure(re.fullmatch(r"[1-9]\d{0,18}", release_id) and re.fullmatch("[a-f0-9]{64}", digest),
           "invalid AWS reference")
    release = api.request("GET", "/releases/" + release_id)
    check_draft(release, commit, digest)
    with tempfile.TemporaryDirectory() as tmp:
        download_assets(api, release, [ASSET], Path(tmp))
        body = (Path(tmp) / ASSET).read_bytes()
    ensure(sha256(body) == digest, "download checksum mismatch")
    data = json.loads(body)
    sources = validate(data, commit, sha256(baseline_path.read_bytes()), now)
    directory.mkdir(parents=True, exist_ok=False)
    counts = {}
    for name, result in sources.items():
        for suffix, key in ((".json", "rows"), (".status.json", "status")):
            (directory / (name + suffix)).write_bytes(json.dumps(result[key], ensure_ascii=False,
                                                                  allow_nan=False).encode())
        counts[name] = len(result["rows"])
    print("verified AWS input", digest, counts)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    ensure(commit == os.environ["AWS_PRODUCER_SHA"], "CNB checkout differs from AWS")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or os.environ["GITHUB_PAT"]
    receive(GitHub(REPO, token), os.environ["AWS_RAW_ID"], commit, os.environ["AWS_RAW_SHA256"],
            args.baseline, args.directory, datetime.now(timezone.utc))


if __name__ == "__main__":
    main()
