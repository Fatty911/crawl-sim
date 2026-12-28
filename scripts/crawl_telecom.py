#!/usr/bin/env python3
"""Crawl China Telecom (中国电信) tariff data from 网厅资费专区.

https://www.189.cn/tariffZone/ is protected by 瑞数 (Riversafe) anti-bot JS.
The challenge is only passable with the playwright chromium build that matches
version 1.61.0 (chromium 1208). Pin `playwright==1.61.0` in the workflow and
parse the rendered DOM (API responses carry a per-request dynamic token).

Tabs: 北京资费 (default) / 集团资费公示; categories: 套餐/加装包/营销活动/...
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any

if __package__:
    from .collection_state import Collection, traffic_cell
else:
    from collection_state import Collection, traffic_cell

SOURCE = "中国电信"
SOURCE_SHORT = "电信"
URL = "https://www.189.cn/tariffZone/"

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"

# category labels to click: (tab, category) -> plan_type
CATEGORIES = [
    ("套餐", "套餐"),
    ("加装包", "流量包"),
]


def new_browser(playwright):
    return playwright.chromium.launch(
        headless=True,
        args=["--no-sandbox", "--disable-blink-features=AutomationControlled", "--disable-dev-shm-usage"],
    )


def wait_for_content(page, timeout_s: int = 150) -> bool:
    """Wait until the tariff list rendered (ruishu challenge solved, may navigate)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            text = page.evaluate("() => document.body ? document.body.innerText.slice(0, 500) : ''")
        except Exception:
            # navigation during ruishu challenge -> keep waiting
            page.wait_for_timeout(2000)
            continue
        if "方案编号" in text and "资费" in text:
            return True
        page.wait_for_timeout(2000)
    return False


COUNT_JS = r"""() => {
    const text = document.body.innerText || '';
    const hit = text.match(/本分类下共\s*(\d+)\s*条资费信息/);
    if (!hit) return null;
    const total = Number(hit[1]);
    if (!total && !text.includes('筛选无结果')) return null;
    return total;
}"""


EXTRACT_JS = """() => {
        const out = [];
        const seen = new Set();
        const all = [...document.querySelectorAll('div,section,li')];
        for (const el of all) {
        if (!(el.textContent || '').includes('方案编号')) continue;
            const t = (el.innerText || '').trim();
            if (!t.includes('方案编号')) continue;
            if ((t.match(/方案编号/g) || []).length !== 1) continue;
            if (t.length < 100 || t.length > 6000) continue;
            let parent = el.parentElement;
            let captured = false;
            for (let i = 0; i < 5 && parent; i++) {
                const pt = (parent.innerText || '');
                if (seen.has(pt)) { captured = true; break; }
                parent = parent.parentElement;
            }
            if (captured) continue;
            if (!seen.has(t)) { seen.add(t); out.push(t); }
        }
        return out;
    }"""


def extract_cards(page) -> list[str]:
    """Grab per-tariff cards from DOM (kept for API compatibility)."""
    return page.evaluate(EXTRACT_JS)


def parse_card(text: str) -> dict[str, Any] | None:
    def grab(pattern: str) -> str:
        m = re.search(pattern, text, re.S)
        return m.group(1).strip() if m else ""

    name = grab(r"^([^\n]+)")
    report_no = grab(r"方案编号[:：]\s*([^\n]+)")
    plan_type_label = grab(r"资费类型[:：]\s*([^\n]+)")
    fee_text = grab(r"资费标准[:：]\s*([^\n]+)")
    use_scope = grab(r"适用范围[:：]\s*([^\n]+)")
    sale_channel = grab(r"销售渠道[:：]\s*([^\n]+)")
    online_offline = grab(r"上下线时间[:：]\s*([^\n]+)")
    valid = grab(r"有效期限[:：]\s*([^\n]+)")
    stay = grab(r"在网要求[:：]\s*([^\n]+)")
    breach = grab(r"违约责任[:：]\s*([^\n]+)")
    other_content = grab(r"其他服务内容[:：]\s*([^\n]+)")

    dates = re.split(r"\s*(?:至|~|～|—)\s*", online_offline, maxsplit=1)
    if len(dates) == 1:
        pair = re.findall(r"\d{4}[-年./]\d{1,2}[-月./]\d{1,2}日?", online_offline)
        if len(pair) == 2:
            dates = pair
    fee = None
    m = re.search(r"(\d+(?:\.\d+)?)\s*元\s*[/／]\s*(?:\d+)?(?:月|次|年|个月)", fee_text)
    if m:
        fee = float(m.group(1))

    # Match cells by header. Voice can precede traffic, and directional GB must
    # never be counted towards a general-traffic threshold.
    traffic = orient = voice = None
    raw_traffic = ""
    table = re.search(r"(?<!其他)服务内容\s*([^\n]+)\n\s*([^\n]+)", text)
    if table:
        headers = table[1].split()
        values = re.sub(r"(?<=\d) +(?=[KMGT]B?|分钟)", "", table[2], flags=re.I)
        cells = values.split("\t") if "\t" in values else values.split()
        for label, cell in zip(headers, cells):
            cell = cell.strip()
            if label in ("通用流量", "国内流量", "国内通用流量"):
                traffic = traffic_cell(cell)
                raw_traffic = cell
            elif label == "定向流量":
                orient = traffic_cell(cell)
            elif label in ("语音", "国内通话") and re.fullmatch(r"\d+(\.\d+)?分钟", cell):
                voice = float(cell[:-2])

    # FWA cards sometimes have only a narrative service description.
    if traffic is None:
        for clause in re.split(r"[，。；\n]", other_content):
            if "定向" in clause or "专属" in clause or "流量" not in clause:
                continue
            match = re.search(r"(\d+(?:\.\d+)?\s*(?:TB?|GB|MB))(?![0-9A-Za-z])[^，。；\n]{0,25}流量", clause, re.I)
            if match:
                raw_traffic = match[1]
                traffic = traffic_cell(raw_traffic)
                break

    if not name:
        return None
    service_content = other_content
    broadband = ""
    if re.search(r"宽带|光纤|FTTH|全光|单宽|方宽|长宽", name) or re.search(r"宽带|FTTH|光宽", service_content):
        broadband = name if "宽带" in name or "单宽" in name else service_content[:80]
    return {
        "source": SOURCE,
        "atomic_source_names": [SOURCE_SHORT],
        "plan_name": name,
        "report_no": report_no,
        "raw_traffic_text": raw_traffic,
        "raw_service_content": other_content,
        "stay_requirement": stay,
        "breach_terms": breach,
        "region": "北京",
        "plan_type": "流量包" if "加装" in plan_type_label else "套餐",
        "monthly_fee": fee,
        "fee_text": fee_text,
        "general_traffic_gb": traffic,
        "orient_traffic_gb": orient,
        "voice_minutes": voice,
        "sms": None,
        "broadband": broadband,
        "contract": is_contract(name, service_content + " " + fee_text),
        "contract_desc": contract_desc(name, service_content + " " + fee_text),
        "valid_period": valid,
        "sale_channel": sale_channel,
        "use_scope": use_scope,
        "overage": "",
        "service_content": service_content,
        "online_date": dates[0] if dates else "",
        "offline_date": dates[1] if len(dates) > 1 else "",
        "raw_date_text": online_offline,
        "raw_url": URL,
        "crawled_at": datetime.now(timezone.utc).isoformat(),
    }


def is_contract(name: str, content: str) -> bool:
    text = f"{name} {content}"
    strong = ("合约" in text or "预存" in text) and (
        "手机" in text or "终端" in text or "购机" in text or "电子券" in text or "话费" in text
    )
    return bool(strong)


def contract_desc(name: str, content: str) -> str:
    text = f"{name} {content}"
    for key in ("预存", "合约", "赠送"):
        idx = text.find(key)
        if idx != -1:
            return text[idx : idx + 120]
    return ""


def _proxy_server() -> str | None:
    """Playwright does not read HTTP_PROXY env vars; pass the mihomo proxy explicitly."""
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        val = (os.environ.get(key) or "").strip()
        if val and not val.lower().startswith("socks"):
            return val
    return None


def run(playwright, state: Collection) -> list[dict[str, Any]]:
    browser = new_browser(playwright)
    try:
        ctx = browser.new_context(
            user_agent=UA,
            viewport={"width": 1440, "height": 900},
            locale="zh-CN",
            timezone_id="Asia/Shanghai",
            **({"proxy": {"server": _proxy_server()}} if _proxy_server() else {}),
        )
        page = ctx.new_page()
        # telecom via airport nodes can return ERR_EMPTY_RESPONSE on some nodes;
        # retry a few times (mihomo round-robin rotates node between attempts)
        page_content = None
        for attempt in range(4):
            try:
                page.goto(URL, wait_until="domcontentloaded", timeout=state.remaining(60) * 1000)
                page_content = True
                break
            except Exception as exc:
                print(f"  goto attempt {attempt + 1} failed: {type(exc).__name__}")
                page.wait_for_timeout(state.remaining(8) * 1000)
        if not page_content:
            raise RuntimeError("telecom page unreachable via proxy after retries")
        if not wait_for_content(page, state.remaining(150)):
            state.remaining()
            raise RuntimeError("telecom tariff list unavailable")

        def safe_eval(script, arg=None):
            for _ in range(5):
                state.remaining()
                try:
                    return page.evaluate(script) if arg is None else page.evaluate(script, arg)
                except Exception:
                    page.wait_for_timeout(state.remaining(2) * 1000)
            return None

        click = """(label) => {
            const els = [...document.querySelectorAll('div,li,span,a,button')];
            const t = els.find(e => (e.innerText||'').trim() === label &&
                e.children.length <= 1 && e.getClientRects().length);
            if (!t) return false;
            t.click();
            return true;
        }"""
        tabs = [("北京资费", "北京"), ("集团资费公示", "全国")]
        for scope, region in sorted(tabs, key=lambda t: state.region_priority(t[1])):
            if not safe_eval(click, scope):
                state.issue(f"missing_tab:{region}")
                continue
            page.wait_for_timeout(state.remaining(5) * 1000)
            seen = set()
            for tab, plan_type in sorted(CATEGORIES, key=lambda c: state.category_priority(region, *c)):
                if not safe_eval(click, tab):
                    state.issue(f"missing_category:{region}/{tab}")
                    continue
                page.wait_for_timeout(state.remaining(6) * 1000)
                safe_eval("() => window.scrollTo(0, 0)")
                start = len(state.rows)
                stable = 0
                # 147 cards on the Beijing page span >100,000px. The DOM can
                # already contain the full list well before the scroll limit.
                expected = safe_eval(COUNT_JS)
                if type(expected) is not int or expected < 0:
                    expected = None
                for _ in range(25):
                    cards = safe_eval(EXTRACT_JS)
                    if cards is None:
                        state.issue(f"invalid_dom:{region}/{tab}")
                        break
                    before = len(seen)
                    state.cards(cards, seen, region, parse_card, category=tab, plan_type=plan_type)
                    if expected is not None and len(state.rows) - start == expected:
                        numbers = {r.get("report_no") for r in state.rows[start:]}
                        if (len(numbers) == expected and all(numbers) and
                                (expected or not cards) and safe_eval(COUNT_JS) == expected):
                            print(f"  {region}/{tab}: confirmed {expected} distinct filings")
                            break
                    bottom = safe_eval("() => window.scrollY + innerHeight >= document.documentElement.scrollHeight - 2")
                    stable = stable + 1 if bottom and len(seen) == before else 0
                    if stable >= 3:
                        break
                    page.mouse.wheel(0, 2200)
                    page.wait_for_timeout(state.remaining(1.2) * 1000)
                else:
                    state.issue(f"scroll_limit:{region}/{tab}")
                print(f"  {region}/{tab}: {len(state.rows) - start} cards")
                if expected is not None and len(state.rows) - start != expected:
                    state.issue(f"count_mismatch:{region}/{tab}")
                elif len(state.rows) == start and expected != 0:
                    state.issue(f"empty_category:{region}/{tab}")
        return state.rows
    finally:
        browser.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="data/telecom.json")
    parser.add_argument("--min-records", type=int, default=20)
    parser.add_argument("--soft-limit", type=int, default=480)
    args = parser.parse_args()

    def fetch(state):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            run(p, state)

    return Collection(SOURCE, args).collect(fetch)


if __name__ == "__main__":
    sys.exit(main())
