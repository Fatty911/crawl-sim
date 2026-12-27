"""Regression cases for pricing, quota, eligibility and line-rate evidence."""

from scripts import crawl_broadnet
from scripts.merge_data import FILTERS, classify


def plan(**changes):
    row = {
        "source": "中国联通", "plan_name": "全国测试套餐", "plan_type": "套餐",
        "monthly_fee": 59, "general_traffic_gb": 30, "region": "全国",
    }
    return classify({**row, **changes})


def test_broadnet_preserves_original_price_and_id():
    raw = {"productName": "一年100M靓号宽带双享包48元档", "productPrice": 10000,
           "productPriceUnit": "年", "id": 0}
    row = classify(crawl_broadnet.normalize(raw, "北京"))
    assert row["source_product_id"] == "0"
    assert row["fee_text"] == "48元/年"
    assert row["source_fee"] == 100 and row["original_fee"] == 48
    assert row["monthly_fee"] == 4 and row["period_months"] == 12
    assert "档位" in row["fee_evidence"]
    assert classify(row) == row


def test_expensive_broadnet_annual_not_divided_twice():
    raw = {"productName": "一年1000M宽带", "productPrice": 129900, "productPriceUnit": "年"}
    fresh = classify(crawl_broadnet.normalize(raw, "北京"))
    assert fresh["monthly_fee"] == 108.25 and fresh["original_fee"] == 1299
    legacy = plan(source="中国广电", plan_name=raw["productName"], fee_type="total_period",
                  fee_text="108.25元/年", monthly_fee=9, original_fee=108.25)
    assert legacy["monthly_fee"] == 108.25 and legacy["original_fee"] is None
    assert classify(fresh) == fresh and classify(legacy) == legacy


def test_total_price_or_one_off_with_the_same_payment_unit():
    for name in ("600元包年卡", "线上纯流量年卡600元-12月", "无线宽带（FWA）-1年"):
        row = plan(plan_name=name, fee_text="600元/次", monthly_fee=600, valid_period="12个月")
        assert row["monthly_fee"] == 50 and row["original_fee"] == 600
    visit = plan(plan_name="宽带上门服务", fee_text="600元/次", monthly_fee=600, valid_period="12个月")
    assert visit["period_months"] is None and visit["monthly_fee"] is None
    assert visit["original_fee"] == 600 and not visit["default_show"]
    unknown = plan(fee_text="59元/未知")
    assert unknown["monthly_fee"] is None and "fee_unverified" in unknown["quality_flags"]
    row = plan(plan_name="单宽促销资费-1000M（二年）1200", monthly_fee=None, fee_text="1200元",
               service_content="1200元，一次性收取，包含一条FTTH宽带，上行速率50M、下行速率1000M")
    assert row["monthly_fee"] == 50 and row["period_months"] == 24
    assert row["upload_mbps"] == 50 and row["broadband_mbps"] == 1000


def test_return_is_not_rent_and_monthly_bill_beats_validity():
    row = plan(plan_name="预存240元每月返还10元", fee_text="59元/月", valid_period="24个月")
    assert row["monthly_fee"] == 59 and row["monthly_return"] == 10
    assert row["contract_months"] == 24 and row["prepaid_fee"] == 240
    assert row["period_months"] == 1 and not row["recommendation_eligible"]
    row = plan(plan_name="三年期宽带", fee_text="159元/月", monthly_fee=159)
    assert row["monthly_fee"] == 159
    for name in ("10元10GB流量王月包（24个月）", "10元10GB购机补贴合约-24个月",
                 "10元30GB10年长网龄用户流量月包（12个月）"):
        row = plan(plan_name=name, monthly_fee=10, fee_text="10")
        assert row["monthly_fee"] == 10 and row["period_months"] == 1


def test_discount_later_price_and_prorating():
    promo = plan(fee_text="10元/月", monthly_fee=10, use_scope="活动抽中用户",
                 service_content="前3个月每月1元，第4月起每月10元。")
    assert promo["monthly_fee"] == 1 and promo["promo_months"] == 3
    assert promo["expiry_fee"] == 10 and not promo["recommendation_eligible"]
    normal = plan(service_content="新入网首月按日收费，资源按日提供。套外流量5元/GB。")
    assert normal["overage_per_gb"] == 5 and normal["default_show"]


def test_annual_flow_and_monthly_flow_have_different_denominators():
    data = dict(plan_type="流量包", plan_name="流量年包", general_traffic_gb=300,
                monthly_fee=350, fee_text="350元/次")
    annual = plan(**data)
    assert annual["traffic_period"] == "年" and annual["monthly_general_gb"] == 25
    assert annual["cny_per_gb"] == round(350 / 300, 6) and not annual["default_show"]
    monthly = plan(**data, service_content="每月300GB通用流量")
    assert monthly["monthly_general_gb"] == 300 and monthly["default_show"]
    unknown = plan(plan_name="年付套餐", fee_text="120元/年", monthly_fee=120)
    assert unknown["traffic_period"] == "未知" and unknown["monthly_general_gb"] is None
    assert unknown["cny_per_gb"] is None and not unknown["recommendation_eligible"]


def test_non_phone_allowances_are_not_recommendable():
    for name, label in (("FWA通用流量加装包", "FWA"), ("省内流量包", "地区"),
                        ("闲时流量包", "夜间"), ("副卡专属", "副卡"),
                        ("赠送30GB", "赠送"), ("定向流量包", "定向")):
        row = plan(plan_name=name)
        assert label in row["traffic_scope"]
        assert row["monthly_general_gb"] is None and not row["recommendation_eligible"]
    combo = plan(service_content="30GB通用流量+赠送50GB夜间流量+20GB定向流量")
    assert combo["monthly_general_gb"] == 30 and "夜间" in combo["traffic_scope"]
    fwa = plan(plan_name="FWA无线家宽", service_content="每月通用流量30GB")
    assert not fwa["recommendation_eligible"] and fwa["monthly_general_gb"] is None


def test_conflicts_and_synthetic_traffic_prefix_not_accepted_as_evidence():
    mismatch = plan(service_content="20GB通用流量", general_traffic_gb=30)
    assert "traffic_conflict" in mismatch["quality_flags"]
    synthesized = plan(general_traffic_gb=1024, raw_service_content="未注明",
                       raw_traffic_text="1024", service_content="通用流量1024GB 未注明")
    assert "traffic_unit_suspect" in synthesized["quality_flags"]
    mismatch = plan(monthly_fee=39, fee_text="59元/月")
    assert "fee_conflict" in mismatch["quality_flags"] and not mismatch["default_show"]


def test_scope_and_region_boundaries():
    for scope in ("30周岁以下用户", "面向30岁及以下用户办理", "仅中国广电有线电视用户可办理"):
        assert not plan(use_scope=scope)["recommendation_eligible"]
    row = plan(use_scope="全网用户（北京、广东除外）")
    assert row["excluded_regions"] == ["北京", "广东"] and not row["restricted"]
    assert plan(use_scope="仅限广东地区")["eligible_regions"] == ["广东"]


def test_multiple_access_options_cannot_mix_upload_and_download():
    row = plan(plan_name="双网宽带", service_content="HFC网络：下行500Mbps/上行11Mbps；FTTH网络：下行200Mbps/上行40Mbps")
    assert row["access_methods"] == ["光纤", "同轴(HFC)"]
    assert row["access_options"] == [
        {"access_method": "光纤", "broadband_mbps": 200, "upload_mbps": 40},
        {"access_method": "同轴(HFC)", "broadband_mbps": 500, "upload_mbps": 11},
    ]
    upload_only = plan(plan_name="家用宽带", broadband="上行100Mbps")
    assert upload_only["broadband_mbps"] is None and upload_only["upload_mbps"] == 100


def test_limits_are_adjustable_but_hard_exclusions_remain(monkeypatch):
    row = plan(monthly_fee=79)
    assert row["recommendation_eligible"] and not row["default_show"]
    monkeypatch.setitem(FILTERS["default_display"]["plan_requirement"], "monthly_fee_max", 300)
    assert plan(monthly_fee=79)["default_show"]
    for row in (plan(monthly_fee=201), plan(plan_name="校园宽带"), plan(plan_name="合约机")):
        assert not row["recommendation_eligible"] and not row["default_show"]
