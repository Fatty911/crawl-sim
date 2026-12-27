"""Verify the local controller, HTTPS targets and independent CNB crawl gates."""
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


def test_cnb_only_launches_verified_operators_and_never_crawls_on_replay(tmp_path):
    workflow = yaml.safe_load((Path(__file__).parents[1] / ".cnb.yml").read_bytes())["main"]
    config = tmp_path / "proxy.sh"
    config.write_bytes(b"export PROXY_ENABLED=true SIM_READY_TELECOM=true SIM_READY_UNICOM=true "
                       b"SIM_READY_BROADNET=false SIM_READY_MOBILE=false\n")
    for mode in ("api_trigger", "crontab: 0 4 7,22 * *"):
        stages = {stage["name"]: stage["script"] for stage in workflow[mode][0]["stages"]}
        assert "--require-proxy --sim-sources" in stages["启动Mihomo代理"]
        prefix = 'python() { echo "$1" >> launched; }\n'
        script = prefix + stages["爬取-四源并行"].replace("/tmp/proxy.sh", "./proxy.sh")
        launched = tmp_path / "launched"
        subprocess.run(["sh", "-c", "export REPLAY_VERIFIED=false\n" + script], cwd=tmp_path,
                       capture_output=True, timeout=15, check=True)
        assert sorted(launched.read_text().splitlines()) == ["scripts/crawl_telecom.py", "scripts/crawl_unicom.py"]
        launched.unlink()
        if mode == "api_trigger":
            subprocess.run(["sh", "-c", "export REPLAY_VERIFIED=true\n" + script], cwd=tmp_path,
                           capture_output=True, timeout=15, check=True)
            assert not launched.exists()
            assert "--input /tmp/cnb-baseline/baseline.json" in stages["合并-校验-保留基线"]
        else:
            assert "REPLAY_VERIFIED" not in script
