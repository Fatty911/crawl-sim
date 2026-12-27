"""Offline audit fixtures. No network, browser service or model calls."""
from datetime import date
import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts import audit_pages_ai as audit
from scripts.merge_data import dedupe


def test_audit_command_starts_from_another_directory(tmp_path):
    result = subprocess.run([sys.executable, "-B", audit.__file__, "--help"], cwd=tmp_path,
                            capture_output=True, check=True)
    assert b"--output" in result.stdout and b"--prompt" in result.stdout


class FakePage:
    def __init__(self, batches, total):
        self.batches = batches
        self.total = total
        self.index = 0

    def locator(self, selector):
        if selector == "#count":
            return SimpleNamespace(get_attribute=lambda _: str(self.total))
        if selector == "#tbody tr":
            return SimpleNamespace(evaluate_all=lambda _: [{"id": key} for key in self.batches[self.index]])
        if selector == "#next":
            return SimpleNamespace(is_disabled=lambda: self.index == len(self.batches)-1,
                                   click=lambda: setattr(self, "index", self.index + 1))
        assert selector in ("#btn-all", "#clear-all")
        return SimpleNamespace(click=lambda: None)


def test_audit_walks_last_page_and_fails_on_stuck_or_truncated_pagination():
    rows = audit.render_rows(FakePage([["a", "b"], ["c"]], 3), "all", 3)
    assert [r["id"] for r in rows] == ["a", "b", "c"]
    with pytest.raises(ValueError, match="重复档位"):
        audit.render_rows(FakePage([["a"], ["a"]], 2), "all", 2)
    with pytest.raises(ValueError, match="逐页合计"):
        audit.render_rows(FakePage([["a"]], 3), "all", 3)


def test_amount_precision_and_one_time_charge():
    annual = dict(fee_type="total_period", period_months=12, billing_period="1年", fee_text="350元/次",
                  original_fee=350, monthly_fee=29.17)
    assert audit.conversion_ok(annual)
    assert not audit.conversion_ok(dict(annual, monthly_fee=29.2))
    assert audit.conversion_ok(dict(annual, fee_text="350元", monthly_fee=29.2))
    assert not audit.conversion_ok(dict(annual, period_months=0))
    assert audit.number_text(0.005) == "<0.01"
    assert audit.number_text(100.0) == "100"
    row = dict(annual, monthly_fee=None, original_fee=12.5, billing_period="次付",
               general_traffic_gb=300, monthly_general_gb=None)
    cells = audit.expected_cells(row, False)
    assert cells["monthly_fee"] == "12.5元 · 次付"
    assert cells["monthly_general_gb"] == "—"


def test_access_method_speed_and_combination_stay_together():
    row = {"access_options": [
        {"access_method": "光纤", "broadband_mbps": 1000, "upload_mbps": 100},
        {"access_method": "同轴(HFC)", "broadband_mbps": 500, "upload_mbps": 20},
    ]}
    cells = audit.expected_cells(row, True)
    assert cells["broadband_mbps"] == "1000 上行 100"
    assert cells["access_method"] == "光纤 含 2 种方式"


def test_variants_and_dynamic_sale_window_are_checked_by_id():
    original = dict(source="中国联通", plan_name="同名套餐\n+5G流量", report_no="A", plan_type="套餐",
                    monthly_fee=59, fee_text="59元/月", general_traffic_gb=30, service_content="通用流量30GB")
    rows = dedupe([dict(original, region="全国", offline_date="20260101"), dict(original, region="北京")])
    views = {"default": [], "all": [], "broadband": []}
    for row in rows:
        past = row["region"] == "全国"
        fields = audit.expected_cells(row, False)
        assert fields["plan_name"] == "同名套餐 +5G流量"
        item = {"id": row["variant_id"], "badges": ["已下线"] if past else [],
                "cells": [(k, fields.get(k, "查看详情")) for k in audit.TRAFFIC]}
        views["all"].append(item)
        if not past:
            views["default"].append(item)
    report = {"issues": [], "checks": {}, "samples": []}
    audit.audit_views(report, rows, views, date(2026, 1, 2), 20, 42)
    assert report["issues"] == []
    assert report["sample_hit"] == 2
    views["all"][0]["cells"][5] = ("monthly_general_gb", "300")
    views["all"][1]["id"] = views["all"][0]["id"]
    report = {"issues": [], "checks": {}, "samples": []}
    audit.audit_views(report, rows, views, date(2026, 1, 2), 20, 42)
    assert not report["checks"]["all_view_matches_data"]
    assert {"accuracy", "render"} <= {issue["check"] for issue in report["issues"]}
