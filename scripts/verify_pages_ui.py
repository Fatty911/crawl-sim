"""Check public SIM data and exercise all three paginated views in Chromium."""
from __future__ import annotations

import argparse
import contextlib
from datetime import datetime
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from threading import Thread
import urllib.request

if __package__:
    from .audit_pages_payload import audit_payload
    from .catalog import BEIJING, sale_status, valid_origin
    from .prepare_cnb_pages import checked_assets
    from .merge_data import classify
    from .tariff import flow_values
else:
    from audit_pages_payload import audit_payload
    from catalog import BEIJING, sale_status, valid_origin
    from prepare_cnb_pages import checked_assets
    from merge_data import classify
    from tariff import flow_values

BASE = "https://sim.jiucai.eu.org"


def has_explicit_traffic_text(text):
    return any(amount >= 500 for amount in flow_values(text))


@contextlib.contextmanager
def preview(site):
    checked_assets(site, json.loads((site / "data/manifest.json").read_bytes()))
    handler = partial(SimpleHTTPRequestHandler, directory=str(site))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def fetch_json(url):
    req = urllib.request.Request(url, headers={"Cache-Control": "no-cache", "User-Agent": "SIM-Pages-Verification"})
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.load(response)


def check_data(report, base=BASE):
    manifest, rows, shown = [fetch_json(f"{base}/data/{name}.json") for name in ("manifest", "filtered", "latest")]
    errors = audit_payload(rows, shown, manifest)
    counts = manifest["sourceCounts"]
    report.update(row_count=len(rows), sources=sorted(counts), default_show_count=len(shown),
                  broadband_count=sum(bool(r.get("is_broadband")) for r in rows))
    if len(rows) < 50 or len(counts) < 3 or len(shown) < 5:
        errors.append("catalogue or recommendation coverage below publication minimum")
    if not any(r.get("is_broadband") and r.get("broadband_mbps") for r in rows):
        errors.append("no verified broadband speed")
    day = datetime.now(BEIJING).date()
    expected = {"all": set(), "broadband": set(), "default": set(), "origins": {}}
    for row in rows:
        key = row["variant_id"]
        expected["all"].add(key)
        expected["origins"][key] = (row.get("raw_url") if valid_origin(row) else None, row.get("report_no"))
        if row.get("is_broadband"):
            expected["broadband"].add(key)
        recalculated = classify(row)
        if (row.get("general_traffic_gb") or 0) > 512 and not has_explicit_traffic_text(
                " ".join(str(row.get(k) or "") for k in ("plan_name", "service_content", "raw_traffic_text"))):
            errors.append(f"unsubstantiated traffic above 512 GB for {key}")
        qualifies = bool(recalculated["default_show"] and not row.get("stale") and not row.get("conflicts"))
        if qualifies and sale_status(row, day) == "在售":
            expected["default"].add(key)
        if row.get("default_show") != (qualifies and row["sale_status"] == "在售"):
            errors.append(f"recommendation does not match evidence for {key}")
    return errors, expected


def check_ui(report, expected, base=BASE, executable=None):
    from playwright.sync_api import sync_playwright

    errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=executable)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 960}, locale="zh-CN")
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(base + "/", wait_until="domcontentloaded", timeout=45000)
            page.locator("#catalogue").wait_for(state="visible")
            if "资费" not in page.title():
                errors.append("unexpected title")
            for view, label in (("default", "默认推荐"), ("broadband", "宽带套餐"), ("all", "全部资费")):
                button = page.locator("#btn-" + view)
                if button.inner_text().strip() != label:
                    errors.append(f"missing {label} view")
                button.click()
                if view != "default":
                    page.locator("#clear-all").click()
                total = int(page.locator("#count").get_attribute("data-total"))
                seen = []
                for _ in range(len(expected[view]) + 1):
                    batch = page.locator("#tbody tr[data-variant]").evaluate_all("rows => rows.map(r=>r.dataset.variant)")
                    if not batch or batch[0] in seen:
                        break
                    if view == "all":
                        evidence = page.locator("#tbody .detail-open").evaluate_all("""buttons => buttons.map(btn => {
                            btn.click();
                            const dialog = document.getElementById('detail');
                            const link = dialog.querySelector('a');
                            const text = dialog.textContent;
                            dialog.close();
                            return [link?.getAttribute('href') || null, text];
                        })""")
                        if len(evidence) != len(batch):
                            errors.append("a tariff has no accessible details")
                        for key, (href, content) in zip(batch, evidence):
                            url, number = expected["origins"][key]
                            if href != url or (number and str(number) not in content):
                                errors.append(f"wrong rendered evidence: {key}")
                    seen.extend(batch)
                    if len(seen) >= total or page.locator("#next").is_disabled():
                        break
                    page.locator("#next").click()
                report[view + "_view_rows"] = total
                if not total or total != len(seen) or len(set(seen)) != total or set(seen) != expected[view]:
                    errors.append(f"{view} rendered {len(seen)} / expected {len(expected[view])} variants, total {total}")
                if view == "broadband":
                    header = page.locator("#th-broadband").inner_text()
                    if "带宽" not in header or "接入方式" not in header:
                        errors.append("broadband fields missing")
        finally:
            browser.close()
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--site", type=Path)
    mode.add_argument("--base", default=BASE)
    parser.add_argument("--browser-bin")
    parser.add_argument("--output", type=Path, default=Path("pages-verify-report.json"))
    args = parser.parse_args()
    report = {"checked_at": datetime.now(BEIJING).isoformat()}
    errors = []
    try:
        with (preview(args.site) if args.site else contextlib.nullcontext(args.base.rstrip("/"))) as base:
            data_errors, expected = check_data(report, base)
            errors.extend(data_errors)
            errors.extend(check_ui(report, expected, base, args.browser_bin))
    except Exception as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
    report.update(errors=errors, ok=not errors)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
