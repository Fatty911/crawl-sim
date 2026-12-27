"""Stable tariff identity, eligibility, and recovery from partial observations."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import re
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

BEIJING = timezone(timedelta(hours=8))
SOURCES = {"unicom": "中国联通", "mobile": "中国移动", "telecom": "中国电信", "broadnet": "中国广电"}
# Two missed semi-monthly cycles plus a small scheduling margin.
MAX_AGE = timedelta(days=35)
RULES = json.loads((Path(__file__).resolve().parents[1] / "config/filter_conditions.json").read_bytes())["publication_rules"]
DOMAINS = {"中国联通": "10010.com", "中国广电": "10099.com.cn", "中国电信": "189.cn", "中国移动": "10086.cn"}


def valid_origin(row):
    domain = DOMAINS.get(row.get("source"))
    try:
        url = urlsplit(str(row.get("raw_url") or ""))
        return bool(domain and url.scheme == "https" and not url.username and not url.password
                    and url.port in (None, 443) and url.hostname
                    and (url.hostname == domain or url.hostname.endswith("." + domain)))
    except ValueError:
        return False


def channels(value):
    text = re.sub(r"[（(][^）)]*(?:地区|省内)[^）)]*[）)]", "", str(value or ""))
    tags = []
    store = re.search(r"(?<!网上)(?<!线上)(?<!手机)营业厅", text)
    if re.search(r"线上|网上|互联网|电商|电子渠道|手机营业厅|app|微信|小程序", text, re.I):
        tags.append("线上")
    if store or "线下" in text:
        tags.append("线下")
    if store:
        tags.append("营业厅")
    for label, pattern in (("APP", "app|手机营业厅"), ("客服", r"客服|热线|100(?:00|10|86|99)"), ("短信", "短信")):
        if re.search(pattern, text, re.I):
            tags.append(label)
    return tags


def sale_status(row, today):
    dates = []
    for field in ("online_date", "offline_date"):
        value = str(row.get(field) or "").strip()
        if value in ("", "-", "—", "无", "长期", "长期有效", "不限", "永久"):
            dates.append(None)
            continue
        match = re.fullmatch(r"(\d{4})[-年/.]?(\d{1,2})[-月/.]?(\d{1,2})日?(?:[ T].*)?", value)
        if not match:
            return "日期待核"
        try:
            dates.append(date(*map(int, match.groups())))
        except ValueError:
            return "日期待核"
    start, end = dates
    if start and end and start > end:
        return "日期待核"
    if end and end < today:
        return "已下线"
    if start and start > today:
        return "未上线"
    return "在售"


def phone_contract(row):
    """Match the configured purchase and voucher exclusions separately from ordinary terms."""
    text = " ".join(normalize(row.get(k)) for k in (
        "plan_name", "service_content", "contract_desc", "fee_text", "use_scope"))
    if any(normalize(word) in text for word in RULES["phone_contract_keywords"] if word.strip()):
        return True
    return bool(re.search(r"(?:送|赠)[^\s，。；]{0,6}手机|手机(?:0元|直降|补贴|分期)"
                          r"|终端(?:补贴|直降|优惠)|预存[^\s，。；]{0,12}(?:得|送|返)[^\s，。；]{0,8}券", text))


def published(row):
    return not ((RULES["exclude_campus_broadband"] and row.get("excluded_campus"))
                or row.get("excluded_high_fee") or (row.get("monthly_fee") or 0) > RULES["monthly_fee_max"]
                or (RULES["exclude_phone_contract"] and (row.get("excluded_phone_contract") or phone_contract(row))))


def normalize(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or ""))).casefold()


def fingerprint(fields):
    material = json.dumps(fields, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest()[:24]


def family(row):
    name = normalize(row.get("plan_name"))
    base = re.sub(r"\((北京|全国)\)|\d+(?:\.\d+)?(?:元(?:/月)?(?:档)?|gb?|mbps|分钟)(?![a-z])", "", name)
    base = base.strip("-/()·") or name
    return fingerprint([row["source"], base, row.get("plan_type")])


def slot(row):
    # Never use a missing ID as a shared key. Geographic scope is part of the product.
    key = normalize(row.get("report_no")) or normalize(row.get("source_product_id"))
    if key in ("-", "无", "null", "none", "暂无", "0"):
        key = ""
    return (row["source"], normalize(row.get("region")), key or normalize(row["plan_name"]),
            normalize(row.get("plan_type")), normalize(row.get("use_scope")), normalize(row.get("online_date")))


def offer(row):
    return (slot(row), normalize(row.get("plan_name")), normalize(row.get("sale_channel")),
            normalize(row.get("valid_period")), normalize(row.get("billing_period")),
            normalize(row.get("source_product_id")))


def observation(row):
    return fingerprint([offer(row)] + [row.get(k) for k in (
        "monthly_fee", "original_fee", "fee_text", "general_traffic_gb", "orient_traffic_gb",
        "voice_minutes", "broadband_mbps", "upload_mbps", "access_methods", "contract_desc",
        "service_content", "overage", "offline_date", "restricted", "contract")])


def identify(rows, today):
    by_id = {}
    for item in rows:
        if item.get("source") not in SOURCES.values() or not normalize(item.get("plan_name")):
            raise ValueError("missing operator or tariff name")
        row = dict(item)
        window = str(row.get("online_date") or "")
        if "至" in window and not row.get("offline_date"):
            row["sale_window_text"] = window
            row["online_date"], row["offline_date"] = map(str.strip, window.split("至", 1))
        row["sale_channels"] = channels(row.get("sale_channel"))
        row["family_id"] = family(row)
        row["variant_id"] = key = observation(row)
        row["sale_status"] = sale_status(row, today)
        row["conflicts"] = []
        row["stale"] = bool(row.get("stale"))
        row["last_verified_at"] = row.get("last_verified_at") or row.get("crawled_at")
        # Keep the freshest observation. A stable tie-break makes iteration order immaterial.
        rank = (not row["stale"], str(row["last_verified_at"]), fingerprint(row))
        if key not in by_id or rank > by_id[key][0]:
            by_id[key] = (rank, row)
    grouped = defaultdict(list)
    for _, row in by_id.values():
        grouped[offer(row)].append(row)
    for group in grouped.values():
        different = [label for field, label in (("monthly_fee", "月租"), ("general_traffic_gb", "流量"),
                     ("voice_minutes", "语音"), ("broadband_mbps", "带宽"), ("offline_date", "下线日期"))
                     if len({r[field] for r in group if r.get(field) not in (None, "")}) > 1]
        for row in group:
            row["conflicts"] = different
            if different or row["stale"] or not published(row):
                row["recommendation_eligible"] = False
            if not row.get("recommendation_eligible") or row["sale_status"] != "在售":
                row["default_show"] = False
    return sorted((r for _, r in by_id.values()), key=lambda r: (
        not r.get("default_show"), r["source"], r.get("monthly_fee") is None,
        r.get("monthly_fee") or 0, r["variant_id"]))


def usable(row, now):
    timestamp = row.get("last_verified_at") or row.get("crawled_at")
    try:
        when = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
        return when.tzinfo is not None and timedelta(0) <= now - when <= MAX_AGE
    except ValueError:
        return False


def uncovered(old, fresh):
    """Allow legacy records without product IDs to match only one unambiguous new offer."""
    exact = {offer(r) for r in fresh}
    legacy = Counter(k[:-1] for k in exact)
    for row in old:
        key = offer(row)
        if key in exact or (not key[-1] and row.get("report_no") and legacy[key[:-1]] == 1):
            continue
        yield row


def protect(fresh, baseline, complete, now):
    """Keep missing offers only for a failed or suspiciously truncated source."""
    old = [r for r in baseline if published(r) and usable(r, now)]
    counts = Counter(slot(r)[:2] for r in fresh)
    for partition, previous in Counter(slot(r)[:2] for r in old).items():
        if counts[partition] == 0 or (previous >= 10 and counts[partition] < previous * 0.65):
            complete[partition[0]] = False
    retained = [dict(r, stale=True, default_show=False) for r in uncovered(old, fresh)
                if not complete.get(r["source"])]
    return identify(fresh + retained, now.astimezone(BEIJING).date())


def gaps(rows, today):
    """Bound the repair queue and store only public lookup fields."""
    queue = []
    for row in rows:
        if sale_status(row, today) == "已下线":
            continue
        reasons = []
        if row.get("stale"):
            reasons.append("上轮缺失")
        if row.get("conflicts") or row.get("quality_flags"):
            reasons.append("证据冲突")
        if not row.get("report_no") or not valid_origin(row):
            reasons.append("来源待核")
        if row.get("monthly_fee") is None:
            reasons.append("资费待核")
        if row.get("is_broadband"):
            if not row.get("broadband_mbps") or not row.get("access_method"):
                reasons.append("宽带待核")
        elif row.get("general_traffic_gb") is None or (row.get("general_traffic_gb") and row.get("traffic_period") == "未知"):
            reasons.append("流量待核")
        if sale_status(row, today) == "日期待核":
            reasons.append("日期待核")
        if reasons:
            item = {k: row.get(k) for k in ("source", "region", "plan_name", "report_no",
                                            "source_product_id", "source_category", "plan_type")}
            item["reasons"] = reasons
            queue.append(item)
    queue.sort(key=lambda r: ("上轮缺失" not in r["reasons"], "证据冲突" not in r["reasons"],
                              -len(r["reasons"]), str(r["report_no"]), str(r["plan_name"])))
    return [r for source in SOURCES.values() for r in [x for x in queue if x["source"] == source][:100]]
