#!/usr/bin/env python3
"""Crawl China Unicom (中国联通) tariff data from the 资费专区 API.

API reverse-engineered from https://imgxx.client.10010.com/zifeizhuanquwt/
  - indexData          -> province list + category tree
  - threeLevelName     -> plan id list (POST form)
  - operateData/{ids}  -> plan details (POST form)

No login required. Works over the mihomo proxy via standard env vars.
"""

from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime, timezone
from typing import Any

import requests

if __package__:
    from .collection_state import Collection, traffic_gb as _to_gb, traffic_cell
else:
    from collection_state import Collection, traffic_gb as _to_gb, traffic_cell

BASE = "https://mxx.client.10010.com/servicequerybusiness"
SOURCE = "中国联通"
SOURCE_SHORT = "联通"


def session() -> requests.Session:
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": "https://imgxx.client.10010.com/",
            "Origin": "https://imgxx.client.10010.com",
        }
    )
    return s


def post(s: requests.Session, path: str, params: dict[str, str], state: Collection) -> dict[str, Any]:
    body = {
        "duanlianjieabc": "",
        "channelCode": "",
        "serviceType": "",
        "saleChannel": "",
        "externalSources": "",
        "contactCode": "",
        "version": "WT",
        **params,
        "behaviorId": "CRWLSIM20260810",
    }
    for attempt in range(4):
        try:
            resp = s.post(f"{BASE}/{path}", data=body, timeout=state.remaining(30))
            resp.raise_for_status()
            data = resp.json()
            if data.get("code") == "0000":
                return data
            if data.get("code") == "0001":  # 当前目录下暂无资费信息 -> normal empty
                return {"code": "0000", "data": {"dataList": []}}
            raise RuntimeError(f"api error code={data.get('code')} msg={data.get('msg')}")
        except (requests.RequestException, ValueError, RuntimeError) as exc:
            if attempt == 3:
                raise
            print(f"  retry {attempt + 1} after {type(exc).__name__}")
            state.pause(3 * (attempt + 1))
    raise RuntimeError("unreachable")


def fetch_plans(s, province_id, city_id, state: Collection, delay: float) -> None:
    """Process each detail batch before the next request can time out."""
    categories = [
        ("1", "1001", "套餐/移网"), ("1", "1002", "套餐/宽带"),
        ("1", "1004", "套餐/融合"), ("2", "2001", "加装包/流量包"),
    ]
    for region in sorted(("北京", "全国"), key=state.region_priority):
        region_params = {"provinceId": province_id, "cityId": city_id} if region == "北京" else {}
        priority_ids = {str(g.get("source_product_id")) for g in state.gaps if g.get("region") == region}
        order = sorted(categories, key=lambda c: state.category_priority(
            region, c[2], "套餐" if c[0] == "1" else "流量包"))
        for first, second, category in order:
            params = {
                "tariffAttributes": "1" if region == "北京" else "2",
                "firstLevel": first, "secondLevel": second,
                "provinceId": "", "cityId": "", **region_params,
            }
            label = f"{region}/{category}"
            try:
                data = post(s, "queryTariffNew/threeLevelName", params, state)
                items = data["data"]["dataList"]
                if not isinstance(items, list):
                    raise ValueError("invalid ID list")
                ids = []
                for item in items:
                    key = item.get("id") if isinstance(item, dict) else None
                    if key is None or not re.fullmatch(r"[A-Za-z0-9_-]+", str(key)):
                        state.issue(f"invalid_id:{label}")
                        continue
                    ids.append(str(key))
                # Only request IDs returned by this source, never IDs taken from a gap report.
                ids = sorted(dict.fromkeys(ids), key=lambda key: key not in priority_ids)
                for i in range(0, len(ids), 50):
                    batch = ids[i:i + 50]
                    data = post(s, f"queryTariffNew/operateData/{'_'.join(batch)}",
                                {"page": "1", "size": str(len(batch)), **region_params}, state)
                    records = data["data"]["dataList"]
                    if not isinstance(records, list):
                        raise ValueError("invalid detail list")
                    found = set()
                    for raw in records:
                        if not isinstance(raw, dict) or not isinstance(raw.get("detailsList"), list) or not raw["detailsList"]:
                            state.issue(f"missing_details:{label}")
                            continue
                        if raw.get("id") is not None:
                            found.add(str(raw["id"]))
                        for detail in raw["detailsList"]:
                            if not isinstance(detail, dict):
                                state.issue(f"invalid_detail:{label}")
                                continue
                            row = normalize({**raw, "detailsList": [detail]}, region, category)
                            if not row["plan_name"]:
                                state.issue(f"missing_name:{label}")
                                continue
                            state.rows.append(row)
                    if len(records) < len(batch) or (found and not found.issuperset(batch)):
                        state.issue(f"short_batch:{label}")
                    state.checkpoint()
                    print(f"  {label}: +{len(records)} (total {len(state.rows)})")
                    state.pause(delay)
            except (requests.RequestException, ValueError, RuntimeError, KeyError, TypeError) as exc:
                state.issue(f"{label}:{type(exc).__name__}")


def _traffic_text(detail, key, unit_key):
    value = detail.get(key)
    if value is None:
        return ""
    value = str(value).strip()
    return value + str(detail.get(unit_key) or "").strip() if re.fullmatch(r"\d+(\.\d+)?", value) else value


def _traffic_amount(text):
    return float(text) if re.fullmatch(r"\d+(\.\d+)?", text) else traffic_cell(text)


def normalize(raw: dict[str, Any], scope: str, category: str) -> dict[str, Any]:
    details = raw.get("detailsList")
    detail = details[0] if isinstance(details, list) and details and isinstance(details[0], dict) else {}
    name = str(raw.get("name") or detail.get("name") or "").strip()
    report_no = str(raw.get("reportNo") or detail.get("reportNo") or "").strip()
    price = detail.get("feesStandard")
    fee_text = str(price).strip() if price is not None else ""
    match = re.search(r"(\d+(?:\.\d+)?)\s*元", fee_text) or re.fullmatch(r"(\d+(?:\.\d+)?)", fee_text)
    fee = float(match[1]) if match else None
    traffic_text = _traffic_text(detail, "commonData", "dataUnit")
    orient_text = _traffic_text(detail, "orientTraffic", "orientTrafficUnit")
    traffic = _traffic_amount(traffic_text)
    orient = _traffic_amount(orient_text)
    voice_text = str(detail.get("minute", "")).strip()
    voice = None
    m = re.search(r"(\d+(?:\.\d+)?)", voice_text)
    if m:
        voice = float(m.group(1))
    broadband = str(detail.get("broadBand") or "").strip()
    if not broadband or broadband in ("无", "0", "-"):
        # fall back to plan name hints
        if re.search(r"宽带|光纤|FTTH|全光|方宽|长宽", name):
            broadband = name
        else:
            broadband = ""
    raw_service_content = str(detail.get("serviceContent") or "").strip()
    # fold the numeric traffic/voice facts into service_content so downstream
    # quality checks and the UI have text evidence (e.g. 臻宽带 1000GB fusion)
    feature_parts = []
    if traffic:
        feature_parts.append(f"通用流量{traffic:g}GB")
    if orient:
        feature_parts.append(f"定向流量{orient:g}GB")
    if voice:
        feature_parts.append(f"语音{voice:g}分钟")
    feature_prefix = "、".join(feature_parts)
    service_content = " ".join(x for x in (feature_prefix, raw_service_content) if x)
    overage = str(detail.get("extraFees") or "").strip()
    return {
        "source": SOURCE,
        "atomic_source_names": [SOURCE_SHORT],
        "plan_name": name,
        "report_no": report_no,
        "source_product_id": str(raw["id"]).strip() if raw.get("id") is not None else "",
        "source_category": category,
        "raw_service_content": raw_service_content,
        "raw_traffic_text": traffic_text,
        "region": "全国" if scope == "全国" else "北京",
        "plan_type": "套餐" if category.startswith("套餐") else "流量包",
        "monthly_fee": fee,
        "fee_text": fee_text,
        "general_traffic_gb": traffic,
        "orient_traffic_gb": orient,
        "voice_minutes": voice,
        "sms": _to_float(detail.get("sms")),
        "broadband": broadband,
        "contract": is_contract(name, service_content),
        "contract_desc": contract_desc(name, service_content),
        "valid_period": str(detail.get("validPeriod") or "").strip(),
        "sale_channel": str(detail.get("saleChnl") or "").strip(),
        "use_scope": str(detail.get("useScope") or "").strip(),
        "overage": overage,
        "service_content": service_content,
        "online_date": str(detail.get("startDate") or "").strip(),
        "offline_date": str(detail.get("endDate") or "").strip(),
        "raw_url": f"https://imgxx.client.10010.com/zifeizhuanquwt/",
        "crawled_at": datetime.now(timezone.utc).isoformat(),
    }


def _to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


CONTRACT_KEYWORDS = [
    "合约", "预存", "送手机", "购机", "0元购", "终端", "电子券", "购机款",
    "得手机", "话费购", "保底", "分期", "违约金", "在网要求",
]


def is_contract(name: str, content: str) -> bool:
    text = f"{name} {content}"
    hits = [k for k in CONTRACT_KEYWORDS if k in text]
    # pure data plans / discounts are not phone-contract plans; require a strong signal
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
    # CNB 对"连续 10 分钟无输出"的 job 会强杀（600084ms 实证，Job 级 timeout 声明不覆盖该机制）；
    # stdout 在管道下是全缓冲，慢源的小量 print 长时间凑不满缓冲块即表现为"无输出"——切行缓冲保活
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", default="data/unicom.json")
    parser.add_argument("--province-id", default="011")
    parser.add_argument("--city-id", default="110")
    parser.add_argument("--min-records", type=int, default=20)
    parser.add_argument("--delay", type=float, default=1.0)
    # 软超时：到点优雅退出（落盘已有行、exit 3），让流水线的 `|| echo 单源失败` 兜底接住、
    # 合并/发布照常执行。09-30 两次实证联通源在 CNB 出口下会以 600s 强杀 / 680s 挂死两种
    # 形态失败——外部强杀连 `|| echo` 都接不住，必须自己按时收场。
    parser.add_argument("--soft-limit", type=int, default=480)
    args = parser.parse_args()

    def fetch(state):
        with session() as s:
            post(s, "queryTariffNew/indexData", {"provinceId": args.province_id, "cityId": args.city_id}, state)
            fetch_plans(s, args.province_id, args.city_id, state, args.delay)

    return Collection(SOURCE, args).collect(fetch)


if __name__ == "__main__":
    sys.exit(main())
