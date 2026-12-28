"""AWS coordinator and Linux loopback-only SIM collector. See deploy/crawl-sim-aws.service."""
from __future__ import annotations

import concurrent.futures
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import urllib.request

import requests
import yaml

from .aws_sim_bundle import ASSET, LIMIT, MINIMUM, REPO, SOURCES, check_draft, ensure, sha256, validate
from .download_verified_release import download_assets, select_release
from .publish_github_release import GitHub

ROOT = Path(__file__).resolve().parents[1]
STATE = Path("/var/lib/crawl-sim")
PROXY = "http://127.0.0.1:17890"
CONTROLLER = "http://127.0.0.1:19090"
MIRROR = "https://api.cnb.cool/xuerui911-mirror/crawl-sim/-/"


def verify_config(config):
    groups = [g for g in config["proxy-groups"] if g["name"] == "CRAWL"]
    ensure(config["mixed-port"] == 17890 and config["external-controller"] == "127.0.0.1:19090"
           and config["rules"] == ["MATCH,CRAWL"] and len(groups) == 1
           and groups[0]["type"] == "load-balance" and groups[0]["strategy"] == "round-robin"
           and groups[0]["empty-fallback"] == "REJECT" and groups[0]["use"] == ["crawler-nodes"],
           "Mihomo must use the dedicated rotating airport group")


def verify_runtime(group, provider, rules):
    members = set(group["all"])
    nodes = {n["name"] for n in provider["proxies"] if n.get("alive") is True}
    ensure(group["type"] == "LoadBalance" and group["emptyFallback"] == "REJECT"
           and not members.intersection({"DIRECT", "REJECT", "GLOBAL", "COMPATIBLE"})
           and len(nodes & members) >= 2 and len(rules) == 1
           and rules[0]["type"] == "Match" and rules[0]["proxy"] == "CRAWL",
           "invalid live Mihomo routing or insufficient healthy airport nodes")
    print("healthy rotating nodes:", len(nodes & members), flush=True)


def check_mihomo():
    pid = subprocess.check_output(["systemctl", "show", "crawl-cars-mihomo.service", "-p", "MainPID", "--value"],
                                  text=True, timeout=10).strip()
    ensure(re.fullmatch("[1-9][0-9]*", pid), "Mihomo service not running")
    args = (Path("/proc") / pid / "cmdline").read_bytes().split(b"\0")
    path = Path("/opt/crawl-cars-runtime/config.yaml")
    ensure(any(flag in args and args[args.index(flag) + 1] == bytes(path)
               for flag in (b"-f", b"--config")) and not path.is_symlink() and path.stat().st_uid == 0
           and not path.stat().st_mode & 0o022, "unexpected proxy configuration")
    verify_config(yaml.safe_load(path.read_bytes()))


def worker(directory):
    import socket
    ensure(os.geteuid() != 0 and "/crawl-sim-collector.service" in Path("/proc/self/cgroup").read_text(),
           "collector must run inside the dedicated systemd unit")
    # The parent first verifies the host-local, non-loopback probe is reachable.
    try:
        socket.create_connection((os.environ["SIM_PROBE_IP"], 22), timeout=2).close()
    except (TimeoutError, PermissionError):
        pass
    else:
        raise RuntimeError("direct egress was not isolated")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def controller(path):
        with opener.open(CONTROLLER + path, timeout=5) as response:
            return json.load(response)

    verify_runtime(controller("/proxies/CRAWL"), controller("/providers/proxies/crawler-nodes"),
                   controller("/rules")["rules"])
    env = {"HOME": "/tmp", "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "TZ": "Asia/Shanghai",
           "PLAYWRIGHT_BROWSERS_PATH": "/opt/crawl-sim-runtime/browsers", "PROXY_ENABLED": "true"}
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        env[key] = env[key.lower()] = PROXY
    env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1"

    def run(key):
        path = directory / f"{key}.json"
        print(f"collecting {key}", flush=True)
        try:
            result = subprocess.run([sys.executable, "-B", "-u", "-m", "scripts.crawl_" + key,
                                     "--output", str(path), "--min-records", str(MINIMUM[key]),
                                     "--soft-limit", "480"], env=env, timeout=515)
            rc = result.returncode
        except subprocess.TimeoutExpired:
            rc = 124
        if rc:
            (directory / (key + ".incomplete")).write_text(str(rc))
        print(f"finished {key}: {rc}", flush=True)

    # Keep at most one Chromium tree alive on the two-core host.
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(run, key) for key in ("unicom", "broadnet")]
        for key in ("telecom", "mobile"):
            run(key)
        for job in jobs:
            job.result()


def launch(directory):
    import ipaddress
    import socket
    address = subprocess.check_output(["hostname", "-I"], text=True).split()[0]
    ip = ipaddress.IPv4Address(address)
    ensure(ip.is_private and not ip.is_loopback, "invalid local probe")
    with socket.create_connection((address, 22), timeout=3):
        pass
    subprocess.run([
        "systemd-run", "--quiet", "--wait", "--pipe", "--collect", "--unit=crawl-sim-collector",
        "-p", "User=crawl-sim", "-p", "IPAddressDeny=any", "-p", "IPAddressAllow=localhost",
        "-p", "ProtectSystem=strict", "-p", "ProtectHome=true", "-p", "NoNewPrivileges=true",
        "-p", "PrivateTmp=true", "-p", "PrivateDevices=true", "-p", "UMask=0077",
        "-p", f"ReadWritePaths={directory}", "-p", "MemoryMax=1400M", "-p", "TasksMax=160",
        "-p", "CPUQuota=110%", "-p", "Nice=10", "-p", "RuntimeMaxSec=19min",
        "-E", f"SIM_PROBE_IP={address}", f"--working-directory={ROOT}", sys.executable,
        "-B", "-u", "-m", "scripts.aws_sim", "--worker", str(directory)
    ], check=True, timeout=1200)


def collect_batch(directory, producer, baseline):
    import pwd
    directory.mkdir(mode=0o700)
    (directory / "gaps.json").write_bytes((baseline.parent / "gaps.json").read_bytes())
    (directory / "gaps.json").chmod(0o644)
    user = pwd.getpwnam("crawl-sim")
    os.chown(directory, user.pw_uid, user.pw_gid)
    started = datetime.now(timezone.utc).isoformat()
    launch(directory)
    os.chown(directory, 0, 0)
    sources = {}
    for name, label in SOURCES.items():
        def read(suffix, default):
            p = directory / (name + suffix)
            if not p.exists():
                return default
            ensure(not p.is_symlink() and p.is_file() and p.stat().st_uid == user.pw_uid
                   and p.stat().st_size <= LIMIT, "invalid collection output")
            return json.loads(p.read_bytes())

        rows = read(".json", [])
        state = read(".status.json", {"source": label, "complete": False, "reason": "missing"})
        if (directory / (name + ".incomplete")).exists() or state.get("row_count") != len(rows):
            state.update(complete=False, row_count=len(rows))
        print(name, len(rows), state.get("reason"), state.get("regions"), flush=True)
        sources[name] = {"rows": rows, "status": state}
    check_mihomo()
    batch = {"schema": 1, "started": started, "baseline": sha256(baseline.read_bytes()),
             "producer": producer, "sources": sources}
    validate(batch, producer, batch["baseline"], datetime.now(timezone.utc))
    return batch


def cnb(token, endpoint, body=None):
    response = requests.request("GET" if body is None else "POST", MIRROR + endpoint,
        headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.cnb.api+json"},
        json=body, timeout=40, allow_redirects=False)
    ensure(response.status_code == 200, f"CNB {endpoint}: {response.status_code}")
    return response.json()


def verify_main(api, token, producer):
    ensure(api.request("GET", "/commits/main")["sha"] == producer
           and cnb(token, "git/branches/main")["commit"]["sha"] == producer, "deployed code differs from main")


def save(state):
    path = STATE / "latest.json"
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, path)


def submit(api, token, path, producer):
    digest = sha256(path.read_bytes())
    ensure(path.stat().st_size <= LIMIT, "batch exceeds size limit")
    tag = "aws-sim-raw-" + digest[:24]
    draft = api.request("POST", "/releases", {"name": tag, "tag_name": tag, "draft": True,
                        "make_latest": "false", "target_commitish": producer})
    state = {"producer": producer, "sha256": digest, "draft": draft["id"], "phase": "upload"}
    save(state)
    ensure(draft["draft"] is True, "raw destination is not private")
    api.upload(draft, ASSET, path)
    check_draft(api.request("GET", f"/releases/{draft['id']}"), producer, digest)
    state["phase"] = "dispatching"
    save(state)
    response = cnb(token, "build/start", {"branch": "main", "sha": producer, "event": "api_trigger",
        "title": "AWS SIM " + digest[:24], "env": {"AWS_RAW_ID": str(draft["id"]),
        "AWS_RAW_SHA256": digest, "AWS_PRODUCER_SHA": producer, "REPLAY_VERIFIED": "false"}})
    ensure(response.get("success") is True and re.fullmatch(r"cnb-[a-z0-9-]+", response.get("sn", "")),
           "ambiguous CNB dispatch; inspect latest.json and reconcile before retry")
    state.update(phase="processing", sn=response["sn"])
    save(state)
    print("CNB processing", state["sn"], flush=True)
    return state


def mirror_only_failure(result):
    pipelines = list(result.get("pipelinesStatus", {}).values())
    if len(pipelines) != 1:
        return False
    stages = pipelines[0]["stages"]
    failed = {s["name"] for s in stages if s["status"] in ("error", "failed", "cancel", "cancelled", "canceled")}
    passed = {s["name"] for s in stages if s["status"] == "success"}
    return (failed == {"发布到Codeberg Pages"} and
            {"合并-校验-保留基线", "推送数据到GitHub Release", "发布到Cloudflare Pages", "线上验收"} <= passed)


def monitor(token, state):
    deadline = time.monotonic() + 1500
    while time.monotonic() < deadline:
        time.sleep(25)
        try:
            result = cnb(token, "build/status/" + state["sn"])
        except requests.RequestException:
            continue
        mirror_failed = result["status"] in {"error", "failed"} and mirror_only_failure(result)
        if not mirror_failed and result["status"] in {"error", "failed", "cancel", "canceled", "cancelled"}:
            state["phase"] = "failed"
            save(state)
            raise RuntimeError("CNB processing failed: " + state["sn"])
        if result["status"] != "success" and not mirror_failed:
            continue
        manifests = []
        for url in ("https://sim.jiucai.eu.org/", "https://sim2.jiucai.eu.org/"):
            try:
                manifest = requests.get(url + "data/manifest.json", headers={"Cache-Control": "no-cache"},
                                        params={"batch": state["sha256"]}, timeout=25).json()
            except (requests.RequestException, ValueError):
                break
            if (manifest.get("replay") is not False or manifest.get("aws", {}).get("producer") != state["producer"] or
                    manifest.get("aws", {}).get("sha256") != state["sha256"]):
                break
            manifests.append(manifest)
        else:
            if manifests[0] != manifests[1]:
                continue
            if mirror_failed:
                print("WARNING: Codeberg failed; GitHub and Cloudflare verified")
            state.update(phase="verified_primary" if mirror_failed else "verified",
                         observed=manifest["observedAt"], count=manifest["rowCount"],
                         cnb_status=result["status"], codeberg_failed=mirror_failed)
            save(state)
            print("verified AWS release on both hosts", state["observed"], state["count"])
            return
    raise TimeoutError("unconfirmed AWS batch, inspect latest.json before retry")


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        worker(Path(sys.argv[2]))
        return
    ensure(len(sys.argv) == 1 and os.geteuid() == 0 and os.environ.get("INVOCATION_ID")
           and "/crawl-sim-aws.service" in Path("/proc/self/cgroup").read_text(), "use crawl-sim-aws.service")
    producer = ROOT.name
    ensure(re.fullmatch("[a-f0-9]{40}", producer), "deployment directory must be the pinned commit")
    credentials = yaml.safe_load((Path(os.environ["CREDENTIALS_DIRECTORY"]) / "delivery").read_bytes())
    api = GitHub(REPO, credentials["GITHUB_TOKEN"])
    token = credentials["CNB_AUTOFIX_TOKEN"]
    verify_main(api, token, producer)
    check_mihomo()
    current = STATE / "latest.json"
    if current.is_file():
        prior = json.loads(current.read_bytes())
        if prior["phase"] == "processing":
            return monitor(token, prior)
        ensure(prior["phase"] not in ("dispatching", "upload"), "unresolved handoff, inspect latest.json")
    with tempfile.TemporaryDirectory(dir=STATE) as tmp:
        job = Path(tmp)
        job.chmod(0o711)
        release = select_release(api, allow_legacy=False)
        download_assets(api, release, ["sim-filtered.json", "verified-site.zip", "manifest.json"], job)
        from .prepare_cnb_pages import prepare
        prepare(job / "verified-site.zip", job / "manifest.json", job / "verified")
        baseline = job / "verified/data/filtered.json"
        ensure(baseline.read_bytes() == (job / "sim-filtered.json").read_bytes(), "release baseline mismatch")
        batch = collect_batch(job / "data", producer, baseline)
        path = job / ASSET
        path.write_bytes(json.dumps(batch, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode())
        verify_main(api, token, producer)
        state = submit(api, token, path, producer)
    monitor(token, state)


if __name__ == "__main__":
    main()
