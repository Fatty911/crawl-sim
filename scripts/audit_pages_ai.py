#!/usr/bin/env python3
"""AI 页面审计收集器：渲染线上 Pages（JS 解析）→ 扫描条目准确性与可读性。

部署后由 Deploy Pages workflow 的 ai-audit job 调用：
  1. headless Chromium 打开 https://sim.jiucai.eu.org（三视图逐一渲染）
  2. 从 DOM 提取渲染后的表格行（JSON 化）
  3. 与 filtered.json/manifest.json 对比，扫描：
     - 渲染完整性（各视图行数 vs 数据行数）
     - 单元格异常（NaN/undefined/[object Object]/Infinity/负值）
     - 乱码（�/锟斤拷/GBK 残留）
     - 月租准确性（总价未折算残留 >1000、折算值一致性）
     - 宽带列结构（9 列、带宽格式、接入方式值域、计费周期完整性）
     - 重复档位和逐页身份核验（variant_id）
     - 名称/备注可读性（超长、空备注比例）
     - 抽样 20 条：页面显示 vs 数据文件逐字段比对
  4. 输出 audit JSON 报告 + AI 审查 prompt（供 opencode CLI 审查）

用法：
  python scripts/audit_pages_ai.py --output report.json --prompt prompt.md [--base URL]
"""

from __future__ import annotations

import argparse
import json
import random
import re
from collections import Counter
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

if __package__:
    from .catalog import BEIJING, sale_status
    from .merge_data import classify
else:
    from catalog import BEIJING, sale_status
    from merge_data import classify

BASE = "https://sim.jiucai.eu.org"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"

BAD_CELL = re.compile(r"NaN|undefined|null|[oO]bject\s*Object|Infinity|^-\d+(?:\.\d+)?$")
GARBAGE = re.compile(r"[\ufffd]|锟斤拷|â€|Ã[\x80-\xbf]")


def fetch_json(url: str, timeout: int = 30):
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


COMMON = ("source", "plan_name", "region")
TRAFFIC = COMMON + ("plan_type", "monthly_fee", "monthly_general_gb", "orient_traffic_gb",
                    "voice_minutes", "cny_per_gb", "detail")
BROADBAND = COMMON + ("monthly_fee", "billing_period", "monthly_general_gb", "broadband_mbps",
                      "access_method", "detail")
METHODS = {"光纤", "FTTR", "同轴", "无线", "ADSL", "无线(FWA)", "同轴(HFC)"}


def render_rows(page, view: str, limit: int) -> list[dict]:
    """Read the actual DOM until Next is disabled. Reject stalled or skipped pages."""
    page.locator("#btn-" + view).click()
    if view != "default":
        page.locator("#clear-all").click()
    count = int(page.locator("#count").get_attribute("data-total"))
    rows = []
    seen = set()
    for _ in range(limit + 1):
        batch = page.locator("#tbody tr").evaluate_all("""trs => trs.map(tr => ({
            id: tr.dataset.variant,
            badges: [...tr.querySelectorAll(".plan_name .badge")].map(el => el.innerText.trim()),
            cells: [...tr.cells].map(cell => [cell.className,
                (cell.className === "plan_name" ? (cell.querySelector("b")?.innerText || "")
                : cell.innerText).trim().replace(/\\s+/g, " ")])
        }))""")
        for row in batch:
            if not row.get("id") or row["id"] in seen:
                raise ValueError(f"{view} 页面缺少档位 ID 或翻页后出现重复档位")
            seen.add(row["id"])
        rows.extend(batch)
        if page.locator("#next").is_disabled():
            if count != len(rows):
                raise ValueError(f"{view} 页面标示 {count} 条，逐页合计 {len(rows)} 条")
            return rows
        if not batch or len(rows) > limit:
            break
        page.locator("#next").click()
    raise ValueError(f"{view} 分页超过数据上限或页面未前进")


def number_text(value):
    """Match the browser's Number.toFixed(2) and its sub-cent indicator."""
    if value is None:
        return "—"
    if 0 < value < 0.01:
        return "<0.01"
    fixed = Decimal.from_float(float(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return format(fixed, "f").rstrip("0").rstrip(".")


def expected_cells(row, broadband):
    cells = {k: " ".join(str(row.get(k) or "—").split()) for k in COMMON}
    fee = row.get("monthly_fee")
    period = row.get("billing_period") or ("未知" if fee is None else "月付")
    cells["monthly_fee"] = number_text(fee)
    if fee is None and row.get("original_fee") is not None:
        cells["monthly_fee"] = f"{row['original_fee']:.15g}元 · {period}"
    cells["monthly_general_gb"] = number_text(row.get("monthly_general_gb"))
    if broadband:
        options = row.get("access_options") or []
        option = options[0] if options else row
        cells["billing_period"] = period
        cells["broadband_mbps"] = number_text(option.get("broadband_mbps"))
        if option.get("upload_mbps") is not None:
            cells["broadband_mbps"] += f" 上行 {option['upload_mbps']:.15g}"
        cells["access_method"] = option.get("access_method") or "—"
        if len(options) > 1:
            cells["access_method"] += f" 含 {len(options)} 种方式"
    else:
        cells["plan_type"] = row.get("plan_type") or "—"
        for key in ("orient_traffic_gb", "voice_minutes", "cny_per_gb"):
            cells[key] = number_text(row.get(key))
    return cells


def conversion_ok(row):
    if row.get("fee_type") != "total_period":
        return True
    months = row.get("period_months")
    if not months or months <= 0 or not row.get("billing_period") or row.get("monthly_fee") is None:
        return False
    original = row.get("original_fee")
    if original is None:
        # v1 广电归档可能只留下折算后的月均，不能倒推原价再校验自身。
        return row.get("source") == "中国广电" and "旧广电快照" in str(row.get("fee_evidence"))
    has_unit = re.search(r"元\s*[/／]", str(row.get("fee_text") or ""))
    precision = 2 if has_unit or "旧广电快照" in str(row.get("fee_evidence")) else 1
    return row["monthly_fee"] == round(original / months, precision)


def audit_views(report, filtered, views, today, sample_size, seed):
    checks = report["checks"]

    def issue(check, msg, details=(), severity="error"):
        report["issues"].append({"severity": severity, "check": check, "msg": msg, "detail": list(details)[:12]})

    if not filtered:
        issue("data", "公开资费为空")
    manifest = report.get("manifest", {})
    if manifest and (manifest.get("rowCount") != len(filtered)
                     or manifest.get("shownCount") != sum(bool(r.get("default_show")) for r in filtered)):
        issue("data", "清单与发布快照条数不一致")
    expected = {"all": filtered, "broadband": [r for r in filtered if r.get("is_broadband")],
                "default": [r for r in filtered if not r.get("stale") and not r.get("conflicts")
                            and sale_status(r, today) == "在售" and classify(r)["default_show"]]}
    checks["expected_rows"] = {view: len(rows) for view, rows in expected.items()}
    report["render_counts"] = {view: len(rows) for view, rows in views.items()}
    variants = Counter(r["variant_id"] for r in filtered)
    duplicate = [key for key, n in variants.items() if n > 1]
    checks["duplicate_variants"] = len(duplicate)
    if duplicate or not all(variants):
        issue("data", "档位 ID 缺失或重复", duplicate)
    lookup = {r["variant_id"]: r for r in filtered}
    anomalies, bad_bw, bad_access, no_period = [], [], set(), []
    missing_bw = 0
    checks["broadband_cols"] = len(views["broadband"][0]["cells"]) if views["broadband"] else 0
    mismatches = {}
    rendered = {}
    for view, rows in views.items():
        bb = view == "broadband"
        wanted = Counter(r["variant_id"] for r in expected[view])
        actual = Counter(r["id"] for r in rows)
        if view == "all":
            checks["all_view_matches_data"] = wanted == actual
        if wanted != actual:
            issue("render", f"{view} 档位不符，缺少 {sum((wanted-actual).values())}，多出 {sum((actual-wanted).values())}",
                  list(wanted-actual)[:6] + list(actual-wanted)[:6])
        bad_columns = []
        rendered[view] = {}
        mismatches[view] = {}
        for item in rows:
            key = item["id"]
            if tuple(k for k, _ in item["cells"]) != (BROADBAND if bb else TRAFFIC):
                bad_columns.append(key)
            cells = dict(item["cells"])
            rendered[view][key] = cells
            for field, text in item["cells"]:
                if BAD_CELL.search(text) or GARBAGE.search(text):
                    anomalies.append(f"{view}/{key}/{field}={text[:40]!r}")
            if bb:
                bw = cells.get("broadband_mbps", "")
                if bw.startswith("—"):
                    missing_bw += 1
                if not re.fullmatch(r"(?:—|\d+(?:\.\d+)?)(?: 上行 \d+(?:\.\d+)?)?", bw):
                    bad_bw.append(key)
                access = re.sub(r" 含 \d+ 种方式$", "", cells.get("access_method", ""))
                if access != "—" and access not in METHODS:
                    bad_access.add(access)
                if cells.get("billing_period") in ("—", "-", None, ""):
                    no_period.append(key)
            if key not in lookup:
                continue
            record = lookup[key]
            wrong = [k for k, value in expected_cells(record, bb).items() if cells.get(k) != value]
            status = sale_status(record, today)
            statuses = [b for b in item["badges"] if b in ("未上线", "已下线", "日期待核")]
            if statuses != ([] if status == "在售" else [status]):
                wrong.append("sale_status")
            if wrong:
                mismatches[view][key] = wrong
        checks[view + "_bad_col_rows"] = len(bad_columns)
        if bad_columns:
            issue("render", f"{view} 列数或顺序异常 {len(bad_columns)} 条", bad_columns)
        if mismatches[view]:
            issue("accuracy", f"{view} 字段不一致 {len(mismatches[view])} 条", mismatches[view].items())
    checks.update(cell_anomaly_count=len(anomalies), bb_bw_none=missing_bw, bb_bw_format_bad=len(bad_bw),
                  bb_access_values=sorted(bad_access)[:10])
    if anomalies:
        issue("render", f"单元格异常 {len(anomalies)} 处", anomalies)
    if bad_bw or bad_access or no_period:
        issue("render", "宽带速率、接入方式或计费周期异常", bad_bw + sorted(bad_access) + no_period, "warning")
    over1000 = [r["variant_id"] for r in filtered if (r.get("monthly_fee") or 0) > 1000]
    if over1000:
        issue("data", f"月租超过 1000 元，疑似未折算 {len(over1000)} 条", over1000)
    conv_bad = [r["variant_id"] for r in filtered if not conversion_ok(r)]
    checks["conversion_mismatch"] = len(conv_bad)
    if conv_bad:
        issue("data", f"折算值不一致 {len(conv_bad)} 条", conv_bad)
    long_names = [r["plan_name"] for r in filtered if len(r["plan_name"]) > 60]
    checks["long_names"] = len(long_names)
    if long_names:
        issue("readability", f"名称超 60 字 {len(long_names)} 条", long_names[:3], "info")
    empty = sum(not any(r.get(k) for k in ("service_content", "broadband", "contract_desc")) for r in filtered)
    checks["empty_note_ratio"] = round(empty / max(len(filtered), 1), 3)
    if checks["empty_note_ratio"] > 0.3:
        issue("readability", f"备注为空比例 {checks['empty_note_ratio']:.0%} 过高", severity="warning")

    rng = random.Random(seed)
    sample = rng.sample(filtered, min(sample_size, len(filtered)))
    for r in sample:
        key = r["variant_id"]
        report["samples"].append({"variant_id": key, "plan_name": r["plan_name"], "data_fee": r.get("monthly_fee"),
                                  "render_fee": rendered["all"].get(key, {}).get("monthly_fee"),
                                  "matched": key in rendered["all"], "ambiguous": variants[key] > 1})
    report["sample_hit"] = sum(s["matched"] for s in report["samples"])
    bb_sample = rng.sample(expected["broadband"], min(sample_size, len(expected["broadband"])))
    checks.update(sample_missing=len(sample)-report["sample_hit"], sample_ambiguous=len(duplicate),
                  sample_mismatch=sum(r["variant_id"] in mismatches["all"] for r in sample),
                  bb_sample_count=len(bb_sample),
                  bb_sample_mismatch=sum(r["variant_id"] in mismatches["broadband"] for r in bb_sample))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="pages-audit-report.json")
    parser.add_argument("--prompt", default="pages-audit-prompt.md")
    parser.add_argument("--base", default=BASE)
    parser.add_argument("--browser-bin")
    parser.add_argument("--sample", type=int, default=20)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    report: dict[str, Any] = {"base": args.base, "checks": {}, "issues": [], "samples": []}

    # ── data layer ────────────────────────────────────────────────
    try:
        manifest = fetch_json(f"{args.base}/data/manifest.json")
        report["manifest"] = {k: manifest.get(k) for k in ("updatedAt", "rowCount", "shownCount", "sources")}
    except Exception as exc:
        report["issues"].append({"severity": "error", "check": "data", "msg": f"manifest.json 无法加载: {exc}"})
        manifest = {}
    try:
        filtered = fetch_json(f"{args.base}/data/filtered.json")
        report["data_row_count"] = len(filtered)
    except Exception as exc:
        report["issues"].append({"severity": "error", "check": "data", "msg": f"filtered.json 无法加载: {exc}"})
        filtered = []

    # ── render layer ──────────────────────────────────────────────
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        report["issues"].append({"severity": "error", "check": "ui", "msg": "playwright 未安装"})
        return _finish(report, args)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=args.browser_bin)
        ctx = browser.new_context(user_agent=UA, viewport={"width": 1440, "height": 900}, locale="zh-CN")
        page = ctx.new_page()
        try:
            page.goto(args.base + "/", wait_until="domcontentloaded", timeout=60000)
            page.locator("#catalogue").wait_for(state="visible")
            report["page_title"] = page.title()
            report["tabs"] = page.locator(".view-toggle button").all_inner_texts()
            today = datetime.now(BEIJING).date()
            views = {view: render_rows(page, view, len(filtered)) for view in ("default", "broadband", "all")}
            audit_views(report, filtered, views, today, args.sample, args.seed)
        except Exception as exc:
            report["issues"].append({"severity": "error", "check": "ui", "msg": f"页面渲染/扫描异常: {type(exc).__name__}: {str(exc)[:200]}"})
        finally:
            browser.close()

    return _finish(report, args)


def _finish(report: dict[str, Any], args: argparse.Namespace) -> int:
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")

    # 生成 AI 审查 prompt
    prompt_path = Path(args.prompt)
    issues_txt = "\n".join(
        f"- [{i.get('severity')}] {i.get('check')}: {i.get('msg')}"
        + (f" | {i['detail']}" if i.get("detail") else "")
        for i in report.get("issues", [])
    ) or "（无自动扫描问题）"
    samples_txt = "\n".join(
        f"- {s.get('plan_name','')[:50]} | data_fee={s.get('data_fee')} render_fee={s.get('render_fee')} matched={s.get('matched')} ambiguous={s.get('ambiguous')}"
        for s in report.get("samples", [])
    )
    # 完整报告 JSON 一并嵌入（截断至 60KB），AI 可核对摘要之外的检查结果
    full_report = json.dumps(report, ensure_ascii=False)[:60000]
    prompt = f"""你是 crawl-sim 页面发布质量审查员。以下是一次 Pages 部署后的自动审计报告
（headless 渲染线上页面 JS 后的真实扫描结果 + 数据层对比）。

审计统计:
- 数据行数: {report.get('data_row_count')}
- 渲染行数: {report.get('render_counts', {})}
- 期望行数（按北京当日有效期和可比月通用流量核算）: {report.get('checks', {}).get('expected_rows')}
- 全部视图行数与数据一致: {report.get('checks', {}).get('all_view_matches_data')}
- 抽样命中: {report.get('sample_hit')}/{len(report.get('samples', []))}
- 宽带视图列数: {report.get('checks', {}).get('broadband_cols')}

自动扫描发现的问题:
{issues_txt}

抽样条目（数据 vs 渲染）:
{samples_txt}

完整审计报告 JSON（含全部 checks/明细，可核对摘要）:
{full_report}

请审查：
1. 上述自动问题中哪些是真实发布缺陷（严重度分级 error/warning/info），哪些可接受。
2. 抽样中字段渲染不一致/未命中的条目，判断是数据源问题还是前端问题。
3. 可读性整体评价（名称、备注、单位、排序默认态）。
4. 给出明确的结论：本次 Pages 发布是否存在需要人工介入的缺陷？如有，列出 TOP 问题及修复建议。

输出格式（严格 JSON）:
{{"conclusion": "OK|NEEDS_ATTENTION|BROKEN", "real_issues": [{{"severity": "...", "item": "...", "reason": "...", "suggestion": "..."}}], "summary": "一段中文总结"}}
"""
    prompt_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_path.write_text(prompt, encoding="utf-8")
    print(f"audit report -> {out}")
    print(f"ai prompt -> {prompt_path}")
    for i in report.get("issues", []):
        print(f"  [{i['severity']}] {i['check']}: {i['msg']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
