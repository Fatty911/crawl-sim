#!/usr/bin/env python3
"""Crawl China Broadnet (中国广电) tariff data from 资费公示 API.

API reverse-engineered from https://m.10099.com.cn/costNotice/
  - /contact-web/api/busi/qryAreaList       -> area codes (BJ00=北京, ZZZZ=全国)
  - /contact-web/api/goods/queryTariffCondition -> category tree
  - /contact-web/api/goods/queryTariffAllByCond -> plan details (POST JSON)

No login required. Works over the mihomo proxy via standard env vars.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any

import requests

if __package__:
    from .collection_state import Collection
else:
    from collection_state import Collection

BASE = "https://m.10099.com.cn/contact-web/api/goods"
SOURCE = "中国广电"
SOURCE_SHORT = "广电"
CHANNEL_ID = "cd_20220914_514144"


def session() -> requests.Session:
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Content-Type": "application/json",
            "Referer": "https://m.10099.com.cn/costNotice/",
            "Origin": "https://m.10099.com.cn",
        }
    )
    return s


def post(s: requests.Session, path: str, payload: dict[str, Any], state: Collection) -> dict[str, Any]:
    payload = {**payload, "timestamp": int(time.time() * 1000)}
    for attempt in range(4):
        try:
            resp = s.post(f"{BASE}/{path}", json=payload, timeout=state.remaining(30))
            resp.raise_for_status()
            data = resp.json()
            if data.get("status") == "000000":
                return data
            if data.get("status") == "704":  # 查询无数据 -> normal empty result
                return {"status": "000000", "data": []}
            raise RuntimeError(f"api error status={data.get('status')} msg={data.get('message')}")
        except (requests.RequestException, ValueError, RuntimeError) as exc:
            if attempt == 3:
                raise
            print(f"  retry {attempt + 1} after {type(exc).__name__}")
            state.pause(3 * (attempt + 1))
    raise RuntimeError("unreachable")


def fetch_all(s: requests.Session, area_code: str, region_label: str, state: Collection, delay: float) -> None:
    """Fetch all plans for one area (ZZZZ=全国, BJ00=北京)."""
    # category tree
    tree = post(s, "queryTariffCondition", {"channelId": CHANNEL_ID, "applicableArea": area_code}, state)
    categories: list[tuple[str, str, str]] = []
    for top in tree.get("data", []):
        type1 = top.get("typeCode", "")
        for second in top.get("childTariffTypes", []):
            type2 = second.get("typeCode", "")
            for third in second.get("childTariffTypes", []):
                type3 = third.get("typeCode", "")
                categories.append((type1, type2, type3))
            if not second.get("childTariffTypes"):
                categories.append((type1, type2, ""))
    if not categories:
        state.issue(f"missing_categories:{region_label}")
        categories = [("GZ", "GZ_TC", "")]
    print(f"  {region_label}: {len(categories)} categories")

    seen = set()
    categories.sort(key=lambda parts: state.category_priority(
        region_label, "/".join(parts), "套餐" if "TC" in parts[1] else "流量包"))
    start = len(state.rows)
    for type1, type2, type3 in categories:
        data = post(
            s,
            "queryTariffAllByCond",
            {
                "channelId": CHANNEL_ID,
                "type1": type1,
                "type2": type2,
                "type3": type3,
                "productName": "",
                "stateFlag": "1",
                "minPrice": "",
                "maxPrice": "",
                "applicableArea": area_code,
                "productLikeCond": "",
            }, state,
        )
        category = "/".join((type1, type2, type3))
        records = data.get("data")
        if not isinstance(records, list):
            state.issue(f"invalid_response:{region_label}/{category}")
            continue
        for record in records:
            if not isinstance(record, dict) or not record.get("productName"):
                state.issue(f"invalid_record:{region_label}/{category}")
                continue
            # Missing IDs and price variants must not collapse into a single offer.
            key = json.dumps(record, sort_keys=True, ensure_ascii=False)
            if key in seen:
                continue
            seen.add(key)
            row = normalize(record, region_label)
            row["source_category"] = category
            state.rows.append(row)
        state.checkpoint()
        print(f"  {region_label} {category}: +{len(records)} (unique {len(state.rows) - start})")
        state.pause(delay)


def _yearly_tier_price(name: str) -> float | None:
    """产品名里的年付档位价（如 一年100M靓号宽带双享包48元档 → 48 元/年）。

    广电资费公示中"一年…XX元档"命名携带真实档位价；API 的 productPrice
    对档位产品常返回统一基础价（2026-08-11 实测 48/58/68 元档三产品均为
    10000 分/年），不可靠，需用档位价兜底。
    """
    m = re.search(r"一年.{0,20}?(\d+(?:\.\d+)?)\s*元档", name)
    if not m:
        return None
    return float(m.group(1))


def normalize(raw: dict[str, Any], region: str) -> dict[str, Any]:
    name = str(raw.get("productName") or "").strip()
    fee = _num(raw.get("productPrice"))  # unit: 分
    fee_unit = str(raw.get("productPriceUnit") or "").strip()
    # Preserve the API price and the actual charge separately from the monthly average.
    tier = _yearly_tier_price(name) if fee_unit == "年" else None
    api_price = round(fee / 100, 2) if fee is not None else None
    charge = tier if tier is not None else api_price
    months = {"年": 12, "半年": 6, "季": 3, "月": 1}.get(fee_unit)
    fee_yuan = round(charge / months, 2) if charge is not None and months else None
    traffic = _num(raw.get("domesticTraffic"))
    orient = _num(raw.get("orientTraffic"))
    voice = _num(raw.get("domesticCall"))
    sms = _num(raw.get("sms"))
    broadband = str(raw.get("bandwidth") or "").strip()
    if not broadband or broadband == "无":
        if re.search(r"宽带|光纤|FTTH|全光|方宽|长宽", name):
            broadband = name
    service_content = str(raw.get("otherContent") or raw.get("tariffAttr") or "").strip()
    overage = str(raw.get("tariffAttr") or "").strip()
    return {
        "source": SOURCE,
        "source_product_id": str(raw["id"]).strip() if raw.get("id") is not None else "",
        "atomic_source_names": [SOURCE_SHORT],
        "plan_name": name,
        "report_no": str(raw.get("filingNumber") or "").strip(),
        "region": region,
        "plan_type": "套餐" if "TC" in str(raw.get("parentTypeCode") or "") else "流量包",
        "monthly_fee": fee_yuan,
        "fee_text": f"{charge:g}元/{fee_unit or '未知'}" if charge is not None else "",
        "source_fee": api_price,
        "source_fee_unit": fee_unit,
        "charged_fee": charge,
        "fee_evidence": (
            f"名称年付档位 {tier:g} 元，接口 {api_price:g} 元/年"
            if tier is not None and api_price is not None else
            "名称年付档位" if tier is not None else "广电接口"
        ),
        "general_traffic_gb": traffic,
        "orient_traffic_gb": orient,
        "voice_minutes": voice,
        "sms": sms,
        "broadband": broadband,
        "contract": is_contract(name, service_content),
        "contract_desc": contract_desc(name, service_content),
        "valid_period": str(raw.get("validPeriod") or "").strip(),
        "sale_channel": str(raw.get("saleChannel") or "").strip(),
        "use_scope": str(raw.get("applicablePeople") or "").strip(),
        "overage": overage,
        "service_content": service_content,
        "online_date": str(raw.get("onlineDay") or "").strip(),
        "offline_date": str(raw.get("offlineDay") or "").strip(),
        "raw_url": "https://m.10099.com.cn/costNotice/",
        "crawled_at": datetime.now(timezone.utc).isoformat(),
    }


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


CONTRACT_KEYWORDS = [
    "合约", "预存", "送手机", "购机", "0元购", "终端", "电子券", "购机款",
    "得手机", "话费购", "保底", "分期", "违约金",
]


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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="data/broadnet.json")
    parser.add_argument("--min-records", type=int, default=20)
    parser.add_argument("--delay", type=float, default=0.5)
    parser.add_argument("--soft-limit", type=int, default=480)
    args = parser.parse_args()

    def fetch(state):
        areas = [("ZZZZ", "全国"), ("BJ00", "北京")]
        with session() as s:
            for code, region in sorted(areas, key=lambda area: state.region_priority(area[1])):
                try:
                    fetch_all(s, code, region, state, args.delay)
                except (requests.RequestException, ValueError, RuntimeError) as exc:
                    state.issue(f"{region}:{type(exc).__name__}")

    return Collection(SOURCE, args).collect(fetch)


if __name__ == "__main__":
    sys.exit(main())
