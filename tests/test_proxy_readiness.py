"""Verify the local controller, HTTPS targets and the data-only CNB boundary."""
from pathlib import Path
import subprocess
from unittest.mock import MagicMock, patch

import requests
import yaml

from scripts import setup_proxy_runtime as runtime


TARGET = "https://example.org/tariffs/"


def test_pool_starts_health_checks_before_the_first_crawl():
    config = yaml.safe_load(runtime.ClashConfigGenerator().generate_config_from_proxies(
        [{"name": "first"}, {"name": "second"}], health_check_url=TARGET))
    groups = {g["name"]: g for g in config["proxy-groups"]}
    assert groups["PROXY"]["proxies"][0] == "BALANCE"
    assert groups["BALANCE"]["lazy"] is False
    assert groups["BALANCE"]["url"] == TARGET
    assert groups["BALANCE"]["expected-status"] == "200-399"
    assert config["rules"][-1] == "MATCH,PROXY"


def test_unchecked_and_failed_nodes_are_not_reported_as_healthy():
    entries = {
        "BALANCE": {"all": ["a", "b", "c"]},
        "a": {"alive": True, "history": []},
        "b": {"alive": True, "extra": {TARGET: {"alive": False, "history": [{"delay": 0}]}}},
        "c": {"alive": True, "history": [{"delay": 35}]},
    }
    assert runtime.pool_progress({"proxies": entries}, TARGET) == (3, 2, 1)
    entries["a"]["history"] = [{"delay": 65535}]
    assert runtime.pool_progress({"proxies": entries}, TARGET) == (3, 3, 1)


def test_wait_ends_on_complete_history_before_probing():
    with patch.object(runtime.requests, "Session") as session, patch.object(runtime.time, "sleep") as sleep:
        client = session.return_value.__enter__.return_value
        obj = client.get.return_value.json
        obj.side_effect = [{"proxies": {}}, {"proxies": {
            "BALANCE": {"all": ["node"]}, "node": {"alive": True, "history": [{"delay": 7}]}}}]
        runtime.wait_for_pool(TARGET)
        assert client.trust_env is False
        assert obj.call_count == 2 and sleep.call_count == 1
        client.get.assert_called_with("http://127.0.0.1:9090/proxies", timeout=2)


def test_https_target_probe_fails_closed_even_when_controller_is_online():
    with patch.object(runtime.requests, "Session") as session, patch.object(runtime.time, "sleep"):
        get = session.return_value.get
        get.side_effect = [requests.exceptions.SSLError(), MagicMock(status_code=503)]
        assert not runtime.test_local_proxy([TARGET], max_retries=2)
        get.side_effect = [requests.exceptions.Timeout(), MagicMock(status_code=200)]
        assert runtime.test_local_proxy([TARGET], max_retries=2)
        for call in get.call_args_list:
            assert call.args == (TARGET,)
            assert call.kwargs["proxies"]["https"] == "http://127.0.0.1:7890"
            assert call.kwargs.get("verify", True) is True


def test_each_source_is_verified_independently():
    with patch.object(runtime, "test_local_proxy", side_effect=lambda urls: urls == [runtime.SIM_TARGETS["mobile"]]):
        assert runtime.check_operators() == {
            "SIM_READY_MOBILE": "true", "SIM_READY_UNICOM": "false",
            "SIM_READY_TELECOM": "false", "SIM_READY_BROADNET": "false",
        }
    with patch.object(runtime, "test_local_proxy", return_value=False):
        assert set(runtime.check_operators().values()) == {"false"}


def test_cnb_requires_a_batch_or_explicit_replay(tmp_path):
    workflow = yaml.safe_load((Path(__file__).parents[1] / ".cnb.yml").read_bytes())["main"]
    stages = {stage["name"]: stage["script"] for stage in workflow["api_trigger"][0]["stages"]}
    assert not any("scripts/crawl_" in s for s in stages.values())
    assert "--input /tmp/cnb-baseline/baseline.json" in stages["合并-校验-保留基线"]
    script = stages["检查发布输入"]
    for values, ok in [
        ("", False), ("REPLAY_VERIFIED=true", True),
        ("REPLAY_VERIFIED=true AWS_RAW_ID=123", False), ("AWS_RAW_ID=123", False),
        ("AWS_RAW_ID=123 AWS_RAW_SHA256=x AWS_PRODUCER_SHA=y", True),
    ]:
        case = "unset AWS_RAW_ID AWS_RAW_SHA256 AWS_PRODUCER_SHA REPLAY_VERIFIED\n" + values + "\n" + script
        result = subprocess.run(["sh", "-c", case], cwd=tmp_path, capture_output=True, timeout=15)
        assert (result.returncode == 0) == ok
