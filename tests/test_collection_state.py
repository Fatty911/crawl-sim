"""No network or live browser is needed to exercise the crawler boundaries."""

from types import SimpleNamespace
from unittest.mock import Mock
import json

from scripts import crawl_broadnet, crawl_mobile, crawl_telecom, crawl_unicom
from scripts.collection_state import Collection


def collection(tmp_path, source, gaps=(), minimum=1):
    (tmp_path / "gaps.json").write_text(json.dumps(gaps), encoding="utf-8")
    args = SimpleNamespace(output=tmp_path / "result.json", soft_limit=60, min_records=minimum)
    return Collection(source, args)


def test_initial_state_invalidates_old_files_and_partial_regions_survive(tmp_path):
    (tmp_path / "result.status.json").write_text('{"complete": true}')
    (tmp_path / "result.json").write_text('[{"old": true}]')
    state = collection(tmp_path, crawl_mobile.SOURCE)
    assert json.loads(state.status.read_bytes())["complete"] is False
    assert json.loads(state.out.read_bytes()) == []

    def partial(state):
        state.cards(["优选\n方案编号：A\n资费标准：39元/月"], set(), "全国", crawl_mobile.parse_card)
        assert len(json.loads(state.out.read_bytes())) == 1
        raise RuntimeError("browser closed")

    assert state.collect(partial) == 2
    status = json.loads(state.status.read_bytes())
    assert status["complete"] is False and status["regions"] == {"全国": 1}
    assert "missing_region:北京" in status["issues"]


def test_unicom_prioritizes_real_ids_and_preserves_entire_batch_at_timeout(tmp_path, monkeypatch):
    gaps = [{"source": crawl_unicom.SOURCE, "region": "全国", "source_product_id": key,
             "source_category": "加装包/流量包"} for key in ["51", "unknown"]]
    state = collection(tmp_path, crawl_unicom.SOURCE, gaps)
    calls = []

    def reply(session, path, params, state):
        calls.append((path, params))
        if path.endswith("threeLevelName"):
            return {"data": {"dataList": [{"id": n} for n in range(1, 52)]}}
        if len(calls) == 3:
            raise TimeoutError()
        ids = path.split("/")[-1].split("_")
        return {"data": {"dataList": [
            {"id": key, "name": "套餐" + key, "detailsList": [{"feesStandard": "30元/月"}]} for key in ids
        ]}}

    monkeypatch.setattr(crawl_unicom, "post", reply)
    assert state.collect(lambda c: crawl_unicom.fetch_plans(None, "011", "110", c, 0)) == 3
    assert calls[0][1]["tariffAttributes"] == "2" and calls[0][1]["secondLevel"] == "2001"
    assert calls[1][0].endswith("_49") and "operateData/51_" in calls[1][0] and "unknown" not in calls[1][0]
    assert len(json.loads(state.out.read_bytes())) == 50
    assert json.loads(state.status.read_bytes())["reason"] == "timeout"


def test_unicom_incomplete_batch_is_not_complete_despite_enough_rows(tmp_path, monkeypatch):
    state = collection(tmp_path, crawl_unicom.SOURCE)

    def reply(session, path, params, state):
        if path.endswith("threeLevelName"):
            if params["tariffAttributes"] == "1":
                assert params["cityId"] == "110"
            return {"data": {"dataList": [{"id": 1}, {"id": 2}]}}
        return {"data": {"dataList": [{"id": 1, "name": "多档",
                                        "detailsList": [{"feesStandard": "48元/月"}, {"feesStandard": "58元/月"}]}]}}

    monkeypatch.setattr(crawl_unicom, "post", reply)
    assert state.collect(lambda c: crawl_unicom.fetch_plans(None, "011", "110", c, 0)) == 2
    assert {row["monthly_fee"] for row in state.rows} == {48, 58}
    assert {row["region"] for row in state.rows} == {"北京", "全国"}
    assert any(reason.startswith("short_batch:") for reason in state.issues)


def test_broadnet_missing_id_does_not_collapse_distinct_products(tmp_path, monkeypatch):
    state = collection(tmp_path, crawl_broadnet.SOURCE)

    def reply(session, path, params, state):
        if path == "queryTariffCondition":
            return {"data": [{"typeCode": "GZ", "childTariffTypes": [{"typeCode": "GZ_TC"}]}]}
        return {"data": [{"productName": name} for name in ["甲", "乙", "甲"]]}

    monkeypatch.setattr(crawl_broadnet, "post", reply)
    assert state.collect(lambda c: [crawl_broadnet.fetch_all(None, code, region, c, 0)
                                    for code, region in [("ZZZZ", "全国"), ("BJ00", "北京")]]) == 0
    assert [r["plan_name"] for r in state.rows] == ["甲", "乙", "甲", "乙"]
    assert json.loads(state.status.read_bytes())["complete"] is True


def test_telecom_uses_table_headers_and_preserves_sale_dates():
    row = crawl_telecom.parse_card(
        "双享\n资费标准：360元/年\n上下线时间：2026-01-01 至 2026-12-31\n在网要求：一年\n"
        "服务内容\n语音\t通用流量\t定向流量\n100分钟\t1024MB\t5GB\n其他服务内容：包含20GB定向流量"
    )
    assert (row["voice_minutes"], row["general_traffic_gb"], row["orient_traffic_gb"]) == (100, 1, 5)
    assert (row["online_date"], row["offline_date"]) == ("2026-01-01", "2026-12-31")
    assert row["fee_text"] == "360元/年" and row["stay_requirement"] == "一年"
    assert row["raw_traffic_text"] == "1024MB" and row["raw_service_content"] == "包含20GB定向流量"
    assert crawl_telecom.parse_card("合约\n其他服务内容：包含30GB定向流量")["general_traffic_gb"] is None


def test_mobile_and_unicom_retain_original_units_separately():
    row = crawl_mobile.parse_card("套餐\n国内通用流量\n512 MB\n定向流量\n2GB\n其他服务内容：含视频会员")
    assert row["general_traffic_gb"] == 0.5 and row["orient_traffic_gb"] == 2
    assert row["raw_traffic_text"] == "512 MB" and row["raw_service_content"] == "含视频会员"
    row = crawl_unicom.normalize({"id": 0, "detailsList": [
        {"name": "套餐", "commonData": "1024MB", "feesStandard": "首年 12 个月共 120元"}]}, "全国", "套餐/移网")
    assert row["source_product_id"] == "0" and row["monthly_fee"] == 120
    assert row["general_traffic_gb"] == 1 and row["raw_traffic_text"] == "1024MB"


def test_telecom_orders_real_clicks_and_does_not_relabel_a_missing_tab(tmp_path, monkeypatch):
    state = collection(tmp_path, crawl_telecom.SOURCE, [
        {"source": crawl_telecom.SOURCE, "region": "全国", "plan_type": "流量包"}])
    browser = Mock()
    page = browser.new_context.return_value.new_page.return_value
    clicks = []

    def evaluate(script, arg=None):
        if arg:
            clicks.append(arg)
            return arg != "北京资费"
        if script == crawl_telecom.EXTRACT_JS:
            return [f"{clicks[-1]}示例\n方案编号：{clicks[-1]}\n资费标准：38元/月"]
        return True

    monkeypatch.setattr(crawl_telecom, "wait_for_content", lambda *args: True)
    monkeypatch.setattr(crawl_telecom, "new_browser", lambda _: browser)
    page.evaluate.side_effect = evaluate
    assert state.collect(lambda c: crawl_telecom.run(None, c)) == 2
    assert clicks == ["集团资费公示", "加装包", "套餐", "北京资费"]
    assert [(r["region"], r["plan_type"]) for r in state.rows] == [("全国", "流量包"), ("全国", "套餐")]
    assert "missing_tab:北京" in state.issues
    browser.close.assert_called_once()


def test_mobile_does_not_attribute_stale_cards_to_another_tab(tmp_path):
    state = collection(tmp_path, crawl_mobile.SOURCE)
    state.cards(["特惠\n方案编号：A001\n适用地区：北京"], set(), "全国", crawl_mobile.parse_card)
    assert not state.rows and "wrong_region:全国" in state.issues


def test_elapsed_budget_stops_before_new_http_request(tmp_path):
    state = collection(tmp_path, crawl_unicom.SOURCE)
    session = Mock()
    state.deadline = 0
    assert state.collect(lambda c: crawl_unicom.post(session, "path", {}, c)) == 3
    assert not session.post.called
    assert json.loads(state.status.read_bytes())["reason"] == "timeout"


def test_telecom_published_totals_and_explicit_empty_category(tmp_path, monkeypatch):
    state = collection(tmp_path, crawl_telecom.SOURCE)
    browser = Mock()
    page = browser.new_context.return_value.new_page.return_value
    clicks = []

    def evaluate(script, arg=None):
        if arg:
            clicks.append(arg)
            return True
        empty = len(clicks) >= 5 and clicks[-1] == "套餐"
        if script == crawl_telecom.COUNT_JS:
            return 0 if empty else 1
        if script == crawl_telecom.EXTRACT_JS:
            return [] if empty else [f"测试套餐\n方案编号：{len(clicks)}\n资费标准：59元/月"]
        return False

    monkeypatch.setattr(crawl_telecom, "wait_for_content", lambda *args: True)
    monkeypatch.setattr(crawl_telecom, "new_browser", lambda _: browser)
    page.evaluate.side_effect = evaluate
    assert state.collect(lambda c: crawl_telecom.run(None, c)) == 0
    assert len(state.rows) == 3 and not state.issues
    assert not page.mouse.wheel.called


def test_mobile_reopens_failed_navigation_with_the_same_proxy(tmp_path, monkeypatch):
    import asyncio
    import sys
    from unittest.mock import AsyncMock
    from types import SimpleNamespace

    browser = AsyncMock()
    manager = AsyncMock()
    manager.__aenter__.return_value.chromium.launch.return_value = browser
    monkeypatch.setitem(sys.modules, "playwright.async_api", SimpleNamespace(async_playwright=lambda: manager))
    monkeypatch.setattr(crawl_mobile, "proxy_server", lambda: "http://127.0.0.1:17890")
    pages = [AsyncMock(), AsyncMock()]
    for page in pages:
        page.url = crawl_mobile.URL
        tab = Mock()
        tab.first.wait_for = AsyncMock()
        tab.first.get_attribute = AsyncMock(return_value="range-tab active")
        page.locator = Mock(return_value=tab)
        tab.filter.return_value = tab
        page.evaluate = AsyncMock(side_effect=lambda script: "scrollY" in script)
    pages[0].wait_for_function.side_effect = TimeoutError()
    browser.new_context.return_value.new_page.side_effect = pages
    monkeypatch.setattr(crawl_mobile, "extract_cards", AsyncMock(return_value=["测试\n方案编号：T1\n资费标准：30元/月"]))
    state = collection(tmp_path, crawl_mobile.SOURCE)
    asyncio.run(crawl_mobile.run(state))
    assert len(state.rows) == 2 and browser.new_context.await_count == 2
    assert all(call.kwargs["proxy"]["server"] == "http://127.0.0.1:17890"
               for call in browser.new_context.await_args_list)
