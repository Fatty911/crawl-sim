from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path

import pytest
import yaml

from scripts import catalog, prepare_cnb_pages as bridge
from scripts.audit_pages_payload import audit_payload
from scripts.merge_data import dedupe
from scripts.prepare_pages_payload import build, dump, previous, stage
from scripts.verify_publish_superset import verify_retained

NOW = datetime(2026, 12, 26, 3, tzinfo=timezone.utc)
TODAY = NOW.date()
ROOT = Path(__file__).resolve().parents[1]


def tariff(**extra):
    return {"source": "中国联通", "region": "全国", "report_no": "T1", "plan_name": "畅享套餐",
            "plan_type": "套餐", "monthly_fee": 49, "general_traffic_gb": 30,
            "fee_text": "49元/月", "crawled_at": NOW.isoformat(), **extra}


def test_variants_survive_reordering_and_missing_ids():
    national = tariff(report_no="")
    local = tariff(report_no="", region="北京", monthly_fee=29, fee_text="29元/月")
    assert dedupe([local, national, national]) == dedupe([national, local])
    variants = dedupe([national, local])
    assert len(variants) == 2 and len({r["family_id"] for r in variants}) == 1
    assert len(dedupe([tariff(), tariff(region="北京")])) == 2
    assert len(dedupe([tariff(use_scope="新用户"), tariff(use_scope="老用户")])) == 2


def test_conflicting_evidence_is_preserved_but_never_ranked():
    rows = dedupe([tariff(), tariff(monthly_fee=39, fee_text="39元/月")])
    assert len(rows) == 2
    assert all(r["conflicts"] == ["月租"] and not r["default_show"] for r in rows)
    assert all("证据冲突" in item["reasons"] for item in catalog.gaps(rows, TODAY))


@pytest.mark.parametrize("start,end,expected", [
    ("20261226", "2026年12月26日", "在售"),
    ("", "2026/12/25", "已下线"), ("2026-12-27", "", "未上线"),
    ("2026-12-31", "2026年12月1日", "日期待核"),
    ("", "20260229", "日期待核"), ("", "长期有效", "在售"),
    ("永久", "—", "在售"), ("—", " 永久 ", "在售"),
])
def test_sale_window_includes_last_day(start, end, expected):
    assert catalog.sale_status(tariff(online_date=start, offline_date=end), TODAY) == expected


def test_legacy_combined_dates_and_off_sale():
    row = catalog.identify([tariff(online_date="2025-09-10至2026-11-20", default_show=True,
                                   recommendation_eligible=True)], TODAY)[0]
    assert row["sale_status"] == "已下线" and not row["default_show"]
    assert row["offline_date"] == "2026-11-20"
    assert not catalog.gaps([row], TODAY)


def test_publication_scope_is_independent_of_preference():
    rows = dedupe([tariff(), tariff(plan_name="校园宽带300M", broadband="300M"),
                   tariff(plan_name="预存送手机 合约机"), tariff(plan_name="月费高", monthly_fee=201, fee_text="201元/月"),
                   tariff(plan_name="普通79元套餐", monthly_fee=79, fee_text="79元/月"),
                   tariff(plan_name="存量合约", contract=True)])
    public = [r for r in rows if catalog.published(r)]
    assert {r["plan_name"] for r in public} == {"畅享套餐", "普通79元套餐", "存量合约"}
    assert [r["plan_name"] for r in public if r["default_show"]] == ["畅享套餐"]


def test_purchase_exclusions_apply_to_all_public_paths(tmp_path):
    keywords = catalog.RULES["phone_contract_keywords"]
    blocked = dedupe([tariff(plan_name=word + "合约") for word in keywords] + [
        tariff(service_content="办理后得电子券"), tariff(contract_desc="预存500元返购物券")])
    assert all(r["excluded_phone_contract"] and not r["default_show"] for r in blocked)
    assert not catalog.published(tariff(excluded_phone_contract=True))
    assert not catalog.published(tariff(plan_name="送手机合约"))
    assert not catalog.published(tariff(plan_name="得电子券"))
    assert "ineligible tariff" in audit_payload(blocked)
    allowed = dedupe([tariff(), tariff(plan_name="预存240元月返10元合约", contract=True)])
    stage(allowed + blocked, tmp_path, {}, NOW, minimum=1)
    assert json.loads((tmp_path / "data/filtered.json").read_bytes()) == allowed
    assert json.loads((tmp_path / "data/latest.json").read_bytes()) == [allowed[0]]


def test_partial_source_protects_history_without_resetting_age(tmp_path):
    old = dedupe([tariff(), tariff(region="北京"), tariff(source="中国广电", report_no="B"),
                  tariff(source="中国电信", crawled_at=(NOW - timedelta(days=36)).isoformat())])
    dump(tmp_path / "unicom.json", [tariff(monthly_fee=59, fee_text="59元/月")])
    dump(tmp_path / "unicom.status.json", {"source": "中国联通", "complete": True, "row_count": 1})
    dump(tmp_path / "mobile.json", [tariff(source="中国移动", report_no="M")])
    (tmp_path / "broadnet.json").write_text("bad")
    rows, complete = build(tmp_path, old, NOW)
    assert not complete["中国联通"] and len(rows) == 4
    assert [r["monthly_fee"] for r in rows if r["source"] == "中国联通" and r["region"] == "全国"] == [59]
    assert {r["source"] for r in rows if r["stale"]} == {"中国广电", "中国联通"}
    assert not any(r["default_show"] for r in rows if r["stale"])
    with pytest.raises(ValueError, match="lost"):
        verify_retained(old, [r for r in rows if not r["stale"]], complete, NOW)
    assert all(not catalog.usable(r, NOW + timedelta(days=36)) for r in rows)


def test_empty_run_cannot_replace_baseline(tmp_path):
    with pytest.raises(ValueError, match="all operators failed"):
        build(tmp_path, dedupe([tariff()]), NOW)


def test_lookup_evidence_and_sale_channels():
    assert catalog.channels("中国联通网上营业厅、中国联通APP、10010号") == ["线上", "APP", "客服"]
    assert catalog.channels("线下营业厅、短信") == ["线下", "营业厅", "短信"]
    source = tariff(raw_url="https://imgxx.client.10010.com/zifeizhuanquwt/")
    assert catalog.valid_origin(source)
    for forged in ("https://10010.com.example.org/", "https://m.10099.com.cn/", "https://user@10010.com/"):
        assert "来源待核" in catalog.gaps([dict(source, raw_url=forged)], TODAY)[0]["reasons"]


def test_upgraded_crawler_adopts_old_id_only_for_matching_scope():
    old = dedupe([tariff(), tariff(region="北京")])
    fresh = dedupe([tariff(source_product_id="id-112")])
    rows = catalog.protect(fresh, old, {}, NOW)
    assert len(rows) == 2
    assert [r["region"] for r in rows if r["stale"]] == ["北京"]


def test_stale_artifact_cannot_be_presented_as_fresh(tmp_path):
    dump(tmp_path / "unicom.json", [tariff(crawled_at=(NOW - timedelta(days=42)).isoformat())])
    with pytest.raises(ValueError, match="all operators failed"):
        build(tmp_path, [], NOW)


def test_confirmed_complete_snapshot_retires_missing_offers(tmp_path):
    old = dedupe([tariff(), tariff(report_no="T2")])
    dump(tmp_path / "unicom.json", [tariff()])
    dump(tmp_path / "unicom.status.json", {"complete": True, "row_count": 1, "source": "中国联通"})
    rows, complete = build(tmp_path, old, NOW)
    assert complete["中国联通"] and len(rows) == 1


def test_release_counts_replay_and_byte_verification(tmp_path, monkeypatch):
    site = tmp_path / "site"
    rows = dedupe([tariff(), tariff(source="中国电信", report_no="T2", restricted=True, contract=True)])
    manifest = stage(rows, site, {}, NOW, minimum=1)
    full = site / "data/filtered.json"
    shown = json.loads((site / "data/latest.json").read_bytes())
    assert (manifest["rowCount"], manifest["shownCount"]) == (2, 1)
    assert len(manifest["sources"]) == 2 and not audit_payload(rows, shown, manifest)
    assert audit_payload(rows, rows, manifest)
    assert previous(full, NOW) == rows

    def fetch(req, timeout):
        data = (site / req.selector.split("?")[0].lstrip("/")).read_bytes()
        return BytesIO(data)

    monkeypatch.setattr(bridge.urllib.request, "urlopen", fetch)
    bridge.verify(site, "https://example.org/", attempts=1)
    monkeypatch.setattr(bridge.urllib.request, "urlopen",
                        lambda req, timeout: BytesIO(b"old") if "/app.js?" in req.selector else fetch(req, timeout))
    with pytest.raises(ValueError, match="did not match"):
        bridge.verify(site, "https://example.org/", attempts=1)
    (site / "data/filtered.json").write_bytes(b"[]")
    with pytest.raises(ValueError, match="checksum"):
        bridge.checked_assets(site, manifest)


def test_all_build_entrypoints_use_the_same_gate():
    pipelines = yaml.safe_load((ROOT / ".cnb.yml").read_bytes())["main"]
    assert not any(str(key).startswith("crontab:") for key in pipelines)
    combined = "\n".join(s.get("script", "") for s in pipelines["api_trigger"][0]["stages"])
    assert "scripts/crawl_" not in combined and "--sim-sources" not in combined
    assert combined.index("scripts.aws_sim_bundle") < combined.index("prepare_pages_payload.py --data-dir data --baseline")
    assert combined.index("verify_publish_superset.py") < combined.index("publish_github_release.py")
    assert "verify_pages_ui.py --site site" in combined and "--verify-url https://sim2" in combined
    assert "json.dump(shown" not in combined
    for name in ("merge-and-filter", "deploy-pages"):
        workflow = (ROOT / ".github/workflows" / (name + ".yml")).read_text("utf8")
        assert "prepare_pages_payload.py" in workflow and "verify_pages_ui.py --site" in workflow
