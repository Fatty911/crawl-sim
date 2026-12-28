"""Offline AWS transport and fail-closed collector contracts."""
from datetime import datetime, timezone, timedelta
import json
from unittest.mock import MagicMock, Mock

import pytest

from scripts import aws_sim, aws_sim_bundle as bundle

NOW = datetime(2026, 12, 28, tzinfo=timezone.utc)
COMMIT = "a" * 40
BASE = bundle.sha256(b"baseline")


def sample():
    sources = {name: {"rows": [], "status": {"source": label, "complete": False, "row_count": 0}}
               for name, label in bundle.SOURCES.items()}
    sources["unicom"]["rows"].append({"source": "中国联通", "region": "全国", "plan_name": "样本",
                                       "crawled_at": NOW.isoformat()})
    sources["unicom"]["status"]["row_count"] = 1
    return {"schema": 1, "baseline": BASE, "producer": COMMIT, "started": NOW.isoformat(), "sources": sources}


def draft(body):
    digest = bundle.sha256(body)
    return {"draft": True, "tag_name": "aws-sim-raw-" + digest[:24], "target_commitish": COMMIT,
            "assets": [{"name": bundle.ASSET, "size": len(body), "state": "uploaded", "digest": "sha256:" + digest}]}


@pytest.mark.parametrize("change", ["expired", "future", "commit", "baseline", "source", "alias", "complete",
                                    "count", "timestamp", "empty", "missing"])
def test_only_fresh_attributed_batches_are_consumed(change):
    data = sample()
    operator = data["sources"]["unicom"]
    row = operator["rows"][0]
    if change == "expired":
        data["started"] = (NOW - timedelta(hours=5)).isoformat()
    elif change == "future":
        data["started"] = (NOW + timedelta(hours=1)).isoformat()
    elif change == "commit":
        data["producer"] = "c" * 40
    elif change == "baseline":
        data["baseline"] = "b" * 64
    elif change == "source":
        row["source"] = "中国移动"
    elif change == "alias":
        row["stale"] = False
    elif change == "complete":
        operator["status"]["complete"] = True
    elif change == "count":
        operator["status"]["row_count"] = 8
    elif change == "timestamp":
        row["crawled_at"] = (NOW - timedelta(minutes=10)).isoformat()
    elif change == "empty":
        operator["rows"].clear()
        operator["status"]["row_count"] = 0
    else:
        del data["sources"]["mobile"]
    with pytest.raises(ValueError):
        bundle.validate(data, COMMIT, BASE, NOW)


def test_private_draft_delivery_and_tampering(monkeypatch, tmp_path):
    body = json.dumps(sample()).encode()
    digest = bundle.sha256(body)
    release = draft(body)
    api = Mock()
    api.request.return_value = release
    baseline = tmp_path / "before"
    baseline.write_bytes(b"baseline")
    dest = tmp_path / "data"

    def fetch(client, meta, names, dest):
        assert client is api and meta is release and names == [bundle.ASSET]
        (dest / names[0]).write_bytes(body)

    monkeypatch.setattr(bundle, "download_assets", fetch)
    for invalid in ({"draft": False}, {"assets": []}, {"tag_name": "wrong"}, {"target_commitish": "b"*40}):
        with pytest.raises(ValueError):
            bundle.check_draft(dict(release, **invalid), COMMIT, digest)
    bundle.receive(api, "32", COMMIT, digest, baseline, dest, NOW)
    assert len(list(dest.iterdir())) == 8
    assert json.loads((dest / "unicom.json").read_bytes())[0]["source"] == "中国联通"
    assert not json.loads((dest / "telecom.status.json").read_bytes())["complete"]
    body += b" "
    with pytest.raises(ValueError, match="checksum"):
        bundle.receive(api, "32", COMMIT, digest, baseline, tmp_path / "other", NOW)


def test_reject_direct_fallback_or_no_rotating_nodes():
    nodes = {"proxies": [{"name": key, "alive": True} for key in ["a", "b"]]}
    group = {"type": "LoadBalance", "emptyFallback": "REJECT", "all": ["a", "b"]}
    rules = [{"type": "Match", "proxy": "CRAWL"}]
    aws_sim.verify_runtime(group, nodes, rules)
    for invalid in (dict(group, all=["a"]), dict(group, all=["a","b","DIRECT"]), dict(group, emptyFallback="DIRECT")):
        with pytest.raises(ValueError):
            aws_sim.verify_runtime(invalid, nodes, rules)
    with pytest.raises(ValueError):
        aws_sim.verify_runtime(group, nodes, rules + [{"type": "Match", "proxy": "DIRECT"}])


def test_worker_is_locked_to_loopback_and_separate_account(monkeypatch, tmp_path):
    import socket
    capture = Mock()
    monkeypatch.setattr(socket, "create_connection", MagicMock())
    monkeypatch.setattr(aws_sim.subprocess, "check_output", lambda *args, **kw: "10.0.0.8")
    monkeypatch.setattr(aws_sim.subprocess, "run", capture)
    aws_sim.launch(tmp_path)
    args = capture.call_args[0][0]
    assert {"User=crawl-sim", "IPAddressDeny=any", "IPAddressAllow=localhost", "ProtectHome=true",
            "PrivateTmp=true", "ProtectSystem=strict", "MemoryMax=1400M"} <= set(args)
    assert not any("TOKEN" in a for a in args)


def test_ambiguous_dispatch_is_recorded_before_post(tmp_path, monkeypatch):
    body = json.dumps(sample()).encode()
    path = tmp_path / bundle.ASSET
    path.write_bytes(body)
    monkeypatch.setattr(aws_sim, "STATE", tmp_path)
    api = Mock()
    api.request.side_effect = [{"id": 25, "draft": True}, draft(body)]
    dispatch = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(aws_sim, "cnb", dispatch)
    with pytest.raises(TimeoutError):
        aws_sim.submit(api, "fake", path, COMMIT)
    assert json.loads((tmp_path / "latest.json").read_bytes())["phase"] == "dispatching"
    assert dispatch.call_count == 1
    assert dispatch.call_args.args[2]["env"]["AWS_RAW_SHA256"] == bundle.sha256(body)
    assert api.upload.call_count == 1


def test_only_a_confirmed_optional_mirror_failure_can_enter_primary_readback():
    stages = [{"name": n, "status": "success"} for n in
              ["合并-校验-保留基线", "推送数据到GitHub Release", "发布到Cloudflare Pages", "线上验收"]]
    stages.append({"name": "发布到Codeberg Pages", "status": "error"})
    result = {"pipelinesStatus": {"one": {"stages": stages}}}
    assert aws_sim.mirror_only_failure(result)
    stages[3]["status"] = "skipped"
    assert not aws_sim.mirror_only_failure(result)
    stages[3]["status"] = "error"
    assert not aws_sim.mirror_only_failure(result)
    assert not aws_sim.mirror_only_failure({})
