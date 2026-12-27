"""Tariff evidence shared by the merge and baseline reclassification paths."""
from __future__ import annotations

import math
import re
from typing import Any

Row = dict[str, Any]
AMOUNT = r"(\d+(?:\.\d+)?)"
DURATION = r"(?:[1-9]\d*|十一|十二|[一二两三四五六七八九十])\s*个?[年月]"
CN = dict(zip("一二三四五六七八九十", range(1, 11)), 两=2, 十一=11, 十二=12)


def number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def duration(text: str) -> int | None:
    """Read a duration, excluding dates such as 至2029年12月31日."""
    text = re.sub(r"\d{4}年(?:\d+月(?:\d+日)?)?", "", text)
    found = re.search(rf"(?<!\d)({DURATION})", text)
    if not found:
        return None
    word = found[1][:-1].strip().rstrip("个").strip()
    count = int(word) if word.isdigit() else CN[word]
    return count * (12 if found[1].endswith("年") else 1)


def amount(pattern: str, text: str) -> float | None:
    match = re.search(pattern, text, re.I)
    return number(float(match[1])) if match else None


def terms(row: Row, text: str) -> Row:
    """Keep cash deposits, credits and recurring prices in distinct columns."""
    promo = re.search(rf"(?:优惠期(?:为)?|优惠持续)\s*({DURATION})|(?:首|前)({DURATION})(?=[^，。；]{{0,10}}(?:优惠|免费|\d+元))", text)
    first_month = re.search(r"首月(?:免费|免月租|优惠|仅需|月租|\d+元)", text)
    stay = str(row.get("stay_requirement") or "")
    term = re.search(rf"(?:合约期?|在网|协议期)(?:为|限|不少于|[:：])?\s*({DURATION})|({DURATION})合约", text)
    period = duration(stay) or (duration(term[0]) if term else None)
    prepaid = amount(rf"预存(?:款|话费)?\s*{AMOUNT}\s*元", text)
    rebate = amount(rf"(?:每?月返(?:还|话费)?|按月返还)\s*{AMOUNT}\s*元", text)
    if not period and (prepaid is not None or rebate is not None):
        period = duration(str(row.get("valid_period") or "")) or duration(text)
    overage = str(row.get("overage") or "")
    if not overage and "套外" in text:
        overage = text.partition("套外")[2]
    unit_price = amount(rf"{AMOUNT}\s*元\s*/\s*1?GB?(?![A-Za-z])", overage)
    if unit_price is None:
        unit_price = amount(rf"每\s*1?GB?\s*(?:收费|收取|按)?\s*{AMOUNT}\s*元", overage)
    return {
        "prepaid_fee": prepaid,
        "monthly_return": rebate,
        "expiry_fee": amount(rf"(?:到期后|期满后|之后|恢复|随后|第\d+个?月起)(?:恢复)?(?:原价|月租|月费|每月|主?套餐|标准资费|至|为|按|\s)*{AMOUNT}\s*元", text),
        "promo_months": duration(promo[0]) if promo else (1 if first_month else None),
        "contract_months": period,
        "overage_per_gb": unit_price,
    }


def total_period(name: str, row: Row, raw: float | None, unit: str) -> int | None:
    """Look for a sold period. Never amortize equipment using its validity alone."""
    if "半年包" in name or "包半年" in name:
        return 6
    if "季包" in name:
        return 3
    if "年包" in name or "包年" in name or "年卡" in name or "元/年" in name:
        return duration(name) or 12
    quoted = re.search(rf"{AMOUNT}元\s*/?\s*({DURATION})", name)
    if quoted and float(quoted[1]) == raw:
        return duration(quoted[2])
    if unit in {"次", "ONCE"} or "一次性收取" in str(row.get("service_content") or ""):
        suffix = re.search(rf"[-（(]\s*({DURATION})", name)
        if suffix:
            return duration(suffix[1])
    if "趸交" in name or (row["prepaid_fee"] is not None and row["prepaid_fee"] == raw):
        return duration(name) or duration(str(row.get("valid_period") or ""))
    return None


def normalize_monthly_fee(row: Row) -> Row:
    """Only divide a documented periodic total. A validity date is not a bill."""
    out = dict(row)
    if row.get("tariff_schema") == 2:
        return out
    out["tariff_schema"] = 2
    name = str(row.get("plan_name") or "")
    fee_text = str(row.get("fee_text") or "").strip().replace("／", "/")
    conditions = " ".join(str(row.get(f) or "") for f in ("plan_name", "fee_text", "contract_desc", "service_content"))
    out.update(terms(row, conditions))
    # Retain parser input for reprocessing a verified baseline without dividing twice.
    previous = row.get("original_fee")
    raw = number(row.get("charged_fee", previous if previous is not None else row.get("monthly_fee")))
    if raw is None:
        raw = amount(rf"^{AMOUNT}\s*元", fee_text)
    out["charged_fee"] = raw
    issues = []
    evidence = [row.get("source_fee_evidence") or (row.get("fee_evidence") if "source_fee_unit" in row else "") or fee_text]
    out["source_fee_evidence"] = evidence[0]
    monthly, period, months, kind = raw, None, 1, "monthly"
    original = None
    period_rate = re.search(rf"{AMOUNT}\s*元\s*/\s*(?:每)?({DURATION}|半年|年|月|季|次|日|天|周|小时|未知|ONCE|\d+[天日])", fee_text)
    promo = amount(rf"月费由[\d.]+元?(?:优惠至?|降至|降为){AMOUNT}元?", conditions)
    monthly_price = amount(rf"(?:月费|月租|月缴费)(?:为|是|[:：])?\s*{AMOUNT}\s*元", name + " " + fee_text)
    if out["monthly_return"] is not None and monthly_price is None:
        monthly_price = amount(rf"(?:月费|月租|月缴费)(?:为|是|[:：])?\s*{AMOUNT}\s*元", conditions)
    unit = period_rate[2] if period_rate else ""
    if period_rate:
        price = number(float(period_rate[1]))
        if raw is not None and raw != price and promo is None:
            issues.append("fee_conflict")
        raw = price
    # In v1 Broadnet archives the crawler wrote the monthly average with
    # an annual suffix. Some were divided *again* by the merger, which
    # fortunately retained that first average in original_fee.
    if unit == "年" and row.get("source") == "中国广电" and "charged_fee" not in row and "fee_type" in row:
        raw = number(previous if previous is not None else row.get("monthly_fee"))
        annual = amount(rf"一年.{{0,20}}?{AMOUNT}元档", name)
        if annual is None:
            annual = amount(rf"{AMOUNT}元/年", name + " " + str(row.get("service_content") or ""))
        if raw is not None and annual is not None and round(annual / 12, 2) != raw:
            issues.append("fee_conflict")
        out.update(monthly_fee=raw, original_fee=annual, billing_period="1年",
                   fee_type="total_period", period_months=12, fee_flags=issues,
                   charged_fee=annual, fee_evidence="旧广电快照的年付字段已为月均，保留原月均")
        return out
    if unit in {"1月", "1个月", "月"}:
        if monthly_price is not None and monthly_price != raw and promo is None:
            issues.append("fee_conflict")
        monthly_price = raw
    sold_months = total_period(name, out, raw, unit)
    if out["promo_months"] and promo is None:
        promo = amount(rf"(?:首月|(?:前|首){DURATION})(?:月费|月租|每月|为|仅需|\s)*{AMOUNT}元", conditions)
    if promo is not None:
        monthly, original = promo, raw if raw != promo else None
        evidence.append(f"优惠月费 {promo:g} 元")
        issues.append("promo_terms")
    elif monthly_price is not None:
        monthly = monthly_price
        if raw != monthly and out["prepaid_fee"] is None:
            issues.append("fee_conflict")
    elif out["monthly_return"] is not None:
        monthly, original, months, kind = None, raw, None, "prepaid_monthly_return"
        period = "预存返费"
        evidence.append("月返金额不能确定月租")
    elif unit in {"次", "ONCE", "365天"} and sold_months and sold_months > 1:
        months = sold_months
        original, kind = raw, "total_period"
        monthly = round(raw / months, 2) if raw is not None else None
        period = f"{months}个月"
        evidence.append(f"一次支付，按所载 {months} 个月折算")
    elif (unit in {"次", "日", "天", "周", "小时", "未知", "ONCE"} or unit.endswith(("日", "天"))
          or "一次性" in fee_text or re.search(r"日租包|周包|小时包|按次计费", name)):
        monthly, original, months = None, raw, None
        kind = "unknown" if unit == "未知" else "one_off"
        period = {"次": "次付", "日": "日付", "天": "日付", "周": "周付", "小时": "小时", "未知": "未知"}.get(unit, unit if unit.endswith(("天", "日")) else "次付")
    else:
        total = re.search(rf"[\d.]+元\s*/?\s*({DURATION})(期)?", name)
        if unit:
            months = {"年": 12, "半年": 6, "季": 3}.get(unit) or duration(unit)
        elif sold_months:
            months = sold_months
        elif fee_text and (row.get("monthly_fee") is None or not re.fullmatch(r"\d+(?:\.\d+)?\s*元?", fee_text)):
            months = None
        if months and months > 1 and raw is not None:
            original, kind = raw, "total_period"
            monthly = round(raw / months, 2 if unit else 1)
            period = f"{months // 12}年" if months % 12 == 0 else f"{months}个月"
            if total and not unit and (total[2] or "月" in total[1]):
                period = total[1] + (total[2] or "")
            evidence.append(f"{raw:g}元 ÷ {months}个月")
        elif not months:
            monthly, original, period, kind = None, raw, "未知", "unknown"
    if monthly is None and kind not in ("one_off", "prepaid_monthly_return"):
        period, months, kind = "未知", None, "unknown"
    if kind in {"unknown", "prepaid_monthly_return"}:
        issues.append("fee_unverified")
    if out["promo_months"] is not None and "promo_terms" not in issues:
        issues.append("promo_terms")
    out.update(monthly_fee=monthly, original_fee=original, billing_period=period,
               fee_type=kind, period_months=months, fee_flags=list(dict.fromkeys(issues)),
               fee_evidence=" · ".join(filter(None, evidence)) or ("月租字段" if monthly is not None else "未载明"))
    return out


AUDIENCES = {
    "校园": r"校园|高校|学生",
    "新用户": r"新入网|新办用户|新用户|新开户",
    "老用户": r"存量|老用户|在网满|续约用户|网龄",
    "携号转网": r"携号转网|携入用户",
    "老年人": r"长者|老年|银龄|岁以上",
    "副卡": r"副卡(?:用户|专享|专属|办理)|^副卡",
    "主套餐门槛": r"档及以上|及以上档位|以上档位|主套餐|需[^，。；]{0,10}套餐",
    "专属": r"专享|专属|特定用户|邀约用户|抽中|抽奖",
    "年龄限制": r"\d+周?岁(?:及)?(?:以上|以下|以内|至|到|[-—])",
    "指定终端": r"智能眼镜|指定终端|eSIM\s*Pad",
    "绑定其他业务": r"仅[^，。；]{0,12}有线电视用户|购买[^，。；]{0,12}用户",
}


def audiences(row: Row) -> list[str]:
    text = f"{row.get('plan_name', '')} {row.get('use_scope') or row.get('适用范围') or ''}"
    return [label for label, pattern in AUDIENCES.items() if re.search(pattern, text)]


REGIONS = re.compile("北京|天津|上海|重庆|河北|河南|山东|山西|辽宁|吉林|黑龙江|江苏|浙江|安徽|福建|江西|"
                     "湖北|湖南|广东|海南|四川|贵州|云南|陕西|甘肃|青海|内蒙古|广西|西藏|宁夏|新疆|深圳")


def region_restrictions(row: Row) -> Row:
    """Region of sale (use_scope) is distinct from where data may be used."""
    scope = str(row.get("use_scope") or row.get("适用范围") or "")
    blocked, allowed = set(), set()
    for clause in re.split(r"[；;。()（）]", scope):
        regions = set(REGIONS.findall(clause))
        if re.search(r"除外|不含|不包括|不支持|暂不|不可办理|无法办理|^除", clause):
            blocked.update(regions)
        elif re.search(r"仅限|限于|市用户|省用户|仅面向", clause):
            allowed.update(regions)
    return {"excluded_regions": sorted(blocked), "eligible_regions": sorted(allowed)}


SCOPE = {
    "定向": r"(?<!非)定向|专属APP",
    "地区": r"省内|市内|本地流量|地市|区内|区域流量|本省流量|北京本地",
    "夜间": r"夜间|夜闲|闲时|夜猫",
    "副卡": r"(?<!主)副卡(?:专属|可用|流量|共享)|仅限副卡",
    "赠送": r"赠送|加赠|获赠|赠流量|赠\d",
    "FWA": r"FWA|无线(?:家宽|宽带)|CPE",
}
FLOW = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*(TB?|GB?|MB)(?![0-9A-Za-z])", re.I)


def flow_values(text: str):
    for match in FLOW.finditer(text):
        factor = {"T": 1024, "TB": 1024, "MB": 1 / 1024}.get(match[2].upper(), 1)
        yield float(match[1]) * factor


def traffic_facts(row: Row) -> Row:
    """Compare only evidenced phone data, retaining original amounts and scope."""
    name = str(row.get("plan_name") or "")
    content = str(row.get("raw_service_content", row.get("service_content")) or "")
    text = name + "；" + content
    traffic = number(row.get("general_traffic_gb"))
    orient = number(row.get("orient_traffic_gb"))
    scopes = {label for label, pattern in SCOPE.items() if re.search(pattern, text, re.I)}
    if orient:
        scopes.add("定向")
    # Do not treat explicit FWA, gift, time or region-limited allowances as
    # generally available. Preserve the separate general allowance of a bundle.
    phone = False
    restricted = set()
    general_values = set()
    for clause in re.split(r"[；，、。,+＋;\n]", text):
        values = set(flow_values(clause))
        if not values:
            continue
        marks = {k for k in scopes if re.search(SCOPE[k], clause, re.I)}
        if marks:
            if traffic in values:
                restricted.update(marks)
        elif re.search(r"通用|国内流量|全国流量|手机流量|手机上网", clause):
            general_values.update(values)
            if traffic in values:
                phone = True
    issues = []
    if general_values and traffic and traffic not in general_values:
        issues.append("traffic_conflict")
    if traffic and traffic > 512:
        raw_text = str(row.get("raw_traffic_text") or "")
        if not any(math.isclose(traffic, n) for n in flow_values(text + " " + raw_text)):
            issues.append("traffic_unit_suspect")
    if traffic and not phone:
        limited_name = any(re.search(pattern, name, re.I) for pattern in SCOPE.values())
        restricted_only = limited_name or restricted or "FWA" in scopes
        phone = not restricted_only
    # The word “通用” on wireless home broadband refers to traffic on
    # the router itself. Only an explicitly separate phone quota counts.
    if "FWA" in scopes and not re.search(r"(?:手机|移网)(?:通用|国内|全国)?流量", content):
        phone = False
    if phone:
        scopes.add("手机通用")
    months = row["period_months"]
    if re.search(r"(?:每月|每自然月|按月)[^，。；]{0,15}(?:流量|\d+\s*[GT])|流量/月|[GT]B?/月", text, re.I):
        cycle = 1
    elif "半年包" in name or re.search(r"半年共|半年共享", text):
        cycle = 6
    elif "年包" in name or re.search(r"全年共|全年共享|年流量|[GT]B?/年", text, re.I):
        cycle = 12
    elif "季包" in name:
        cycle = 3
    elif re.search(r"周包|日租包|小时包", name) or row["fee_type"] == "one_off":
        cycle = 0
    elif months == 1 or (months and re.search(r"周期内共|合计流量|有效期内共", text)):
        cycle = months
    else:
        cycle = None
    monthly = traffic / cycle if cycle and phone and traffic and not issues else None
    fee = row["monthly_fee"]
    if row["fee_type"] == "total_period" and row["original_fee"] is not None:
        fee = row["original_fee"] / months
    price = fee / monthly if monthly and fee is not None and not row["fee_flags"] else None
    label = {0: "次", 1: "月", 6: "半年", 12: "年", None: "未知"}.get(cycle, f"{cycle}个月")
    return {
        "traffic_scope": sorted(scopes),
        "traffic_period": label if traffic or orient else "未知",
        "monthly_general_gb": round(monthly, 6) if monthly is not None else None,
        "cny_per_gb": round(price, 6) if price is not None else None,
        "traffic_flags": issues,
    }
