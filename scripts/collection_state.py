"""Per-operator crawl budget, gap ordering and durable progress."""

from __future__ import annotations

import json
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path


def _write(path: Path, data) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    temporary.replace(path)


def traffic_gb(amount: float, unit: str) -> float:
    unit = (unit or "GB").strip().upper()
    if unit in ("KB", "K"):
        return round(amount / 1024 / 1024, 4)
    if unit in ("MB", "M"):
        return round(amount / 1024, 2)
    return round(amount * 1024 if unit in ("TB", "T") else amount, 2)


def traffic_cell(text: str) -> float | None:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMGT]B?)", text.strip(), re.I)
    return traffic_gb(float(match[1]), match[2]) if match else None


class Collection:
    def __init__(self, source, args):
        self.out = Path(args.output)
        self.out.parent.mkdir(parents=True, exist_ok=True)
        self.status = self.out.with_suffix(".status.json")
        self.source = source
        self.deadline = time.monotonic() + args.soft_limit
        self.minimum = max(1, args.min_records)
        self.rows = []
        self.issues = []
        self.gaps = []
        # First invalidate any previous success even if the process dies during startup.
        self.save_status("running")
        _write(self.out, [])
        path = self.out.with_name("gaps.json")
        if path.is_file():
            try:
                gaps = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(gaps, list):
                    self.gaps = [g for g in gaps if isinstance(g, dict) and g.get("source") == source]
            except (ValueError, OSError) as exc:
                print(f"ignoring invalid optional gap list: {type(exc).__name__}", file=sys.stderr)

    def region_priority(self, region):
        return -sum(g.get("region") == region for g in self.gaps)

    def category_priority(self, region, category, plan_type):
        return -sum(2 if g.get("source_category") == category else g.get("plan_type") == plan_type
                    for g in self.gaps if g.get("region") == region)

    def remaining(self, cap=None):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("crawl budget exhausted")
        return min(left, cap) if cap is not None else left

    def pause(self, seconds):
        if seconds > 0:
            time.sleep(self.remaining(seconds))

    def issue(self, reason):
        if reason not in self.issues:
            self.issues.append(reason)

    def cards(self, texts, seen, region, parse, *, category="", plan_type=""):
        before = len(self.rows)
        for text in texts:
            if text in seen:
                continue
            seen.add(text)
            card = parse(text)
            if not card or not (card.get("report_no") or card.get("fee_text")):
                self.issue(f"invalid_card:{region}/{category}")
                continue
            if card.get("source_region") in ("全国", "全网", "北京", "北京市") and card["region"] != region:
                self.issue(f"wrong_region:{region}")
                continue
            card["region"] = region
            if category:
                card["source_category"] = category
            if plan_type:
                card["plan_type"] = plan_type
            self.rows.append(card)
        if len(self.rows) > before:
            self.checkpoint()

    def save_status(self, reason):
        _write(self.status, {
            "source": self.source, "complete": reason == "complete", "reason": reason,
            "row_count": len(self.rows), "regions": dict(Counter(r["region"] for r in self.rows)),
            "issues": self.issues, "priority_count": len(self.gaps),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })

    def checkpoint(self):
        _write(self.out, self.rows)
        self.save_status("running")

    def collect(self, fetch):
        try:
            self.remaining()
            fetch(self)
            self.remaining()
        except TimeoutError:
            self.issue("timeout")
        except Exception as exc:
            # Browser errors can contain credentials from the proxy URL.
            self.issue(f"error:{type(exc).__name__}")
        if len(self.rows) < self.minimum:
            self.issue("below_minimum")
        for region in ("北京", "全国"):
            if not any(r["region"] == region for r in self.rows):
                self.issue(f"missing_region:{region}")
        reason = "timeout" if "timeout" in self.issues else next(iter(self.issues), "complete")
        _write(self.out, self.rows)
        self.save_status(reason)
        print(f"{self.source}: {len(self.rows)} rows -> {self.out}, {reason}, issues={self.issues}")
        return 0 if reason == "complete" else 3 if reason == "timeout" else 2
