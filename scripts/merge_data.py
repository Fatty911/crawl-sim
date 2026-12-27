#!/usr/bin/env python3
"""Merge crawler outputs from the four operators and apply publication rules.

Publication rules (config/filter_conditions.json):
  - retain ordinary contracts for inspection, exclude them from recommendations
  - default display: general (non-directed) traffic >= 20 GB and monthly fee <= 69 CNY
  - also show cost-effective data add-on packs (流量包): >= 10 GB and <= 1 CNY/GB and fee <= 30
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if __package__:
    from .catalog import phone_contract
    from .tariff import audiences, normalize_monthly_fee, region_restrictions, traffic_facts
else:
    from catalog import phone_contract
    from tariff import audiences, normalize_monthly_fee, region_restrictions, traffic_facts

FILTERS = json.loads((Path(__file__).resolve().parents[1] / "config/filter_conditions.json").read_text(encoding="utf-8"))

SOURCE_FILES = {
    "unicom": "unicom.json",
    "broadnet": "broadnet.json",
    "mobile": "mobile.json",
    "telecom": "telecom.json",
}


def load_records(path: Path | str) -> list[dict[str, Any]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("items", "records", "data"):
            if isinstance(data.get(key), list):
                return data[key]
    raise ValueError(f"cannot load records from {path}")


def load_sources(data_dir: Path, source_files: dict[str, str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for key, rel in source_files.items():
        path = data_dir / rel
        if not path.exists():
            print(f"  missing source: {path} (skip)")
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            print(f"  invalid source (not a list): {path}")
            continue
        rows.extend(data)
        print(f"  {key}: {len(data)} rows")
    return rows


def dedupe(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if __package__:
        from .catalog import BEIJING, identify
    else:
        from catalog import BEIJING, identify
    return identify([classify(r) for r in rows], datetime.now(BEIJING).date())


RESTRICTED_PATTERNS = [
    r"成长计划",
    r"档及以上",
    r"及以上档位",
    r"以上档位用户",
    r"限[^，。；（）]{0,10}(?:用户|客户|套餐|档)",
    r"专属",
    r"专享",
    r"需[^，。；]{0,12}套餐",
    r"校园",
    r"学生",
    r"特定用户",
    r"副卡办理",
    r"(?:仅限|限于|限定)[^，。；（）]{0,8}(?:用户|客户)",
]


def is_restricted(row: dict[str, Any]) -> bool:
    """True if the plan has an ordering threshold (main-plan tier / campus / exclusive).

    Only the plan name and use_scope are inspected: service_content contains
    marketing prose ("仅限新入网用户", "可办理副卡") that is NOT an ordering gate.
    """
    name = str(row.get("plan_name") or "")
    use_scope = str(row.get("use_scope") or row.get("适用范围") or "")
    text = f"{name} {use_scope}"
    for pattern in RESTRICTED_PATTERNS:
        if re.search(pattern, text):
            return True
    return False


def fix_region(row: dict[str, Any]) -> dict[str, Any]:
    """Refine region from the plan name's province mark (e.g. 畅越…（北京）)."""
    out = dict(row)
    name = str(out.get("plan_name") or "")
    m = re.search(r"（(北京|上海|广东|深圳|天津|重庆)）", name)
    if m and out.get("region") == "全国":
        out["region"] = m.group(1)
    return out


def quality_flags(row: dict[str, Any]) -> list[str]:
    """Keep uncertain evidence visible without using it for recommendations."""
    out = row if "traffic_flags" in row else normalize_monthly_fee(row)
    flags = list(out.get("fee_flags", []))
    flags.extend(out["traffic_flags"] if "traffic_flags" in out else traffic_facts(out)["traffic_flags"])
    if (out.get("monthly_fee") or 0) > 1000 and out.get("original_fee") is None:
        flags.append("fee_outlier")
    return flags


BROADBAND_KEYWORDS = ["宽带", "光纤", "FTTH", "FTTR", "全光", "单宽", "方宽", "长宽", "FWA", "HFC", "ADSL"]

# 提速/加装/子产品/附加服务不含宽带线路本体（2026-08-12 分类审计 26 条实锤）：
# - 电信提速包/提速小合约/上行提速/提速到（千兆提速包、200M提速到300M宽带提速包）：仅速率
# - 加装包/流量补充/补充月包（FWA通用流量加装包、臻宽带…20GB流量补充月包）：流量加装
# - 公网IP（固网宽带-开通公网IP服务）：宽带附加服务
# - 移网主卡（联通智家…套餐5G移网主卡）：融合套餐的子产品，本身是移网卡，宽带仅营销词
BOLT_ON_OR_SUBPRODUCT_RE = re.compile(
    r"提速包|提速小合约|上行提速包|加装包|公网IP|流量补充|补充月包|移网主卡"
)

# plan_type 语义（2026-08-12 分类审计 7 条实锤：Mini会员/奔马权益会员/5G-A场景包/5G升级功能包/
# 云智手机服务/公网IP/提速包 被源站标"流量包"——会员/场景包/功能包/服务/附加件不是数据包）
# DATA_PACK 用"流量年包"而非裸"年包"（防"宽带年包/宽带包年"等宽带年付误判为流量包）；
# 补充月包是流量补充包（归流量包），不在 NON_DATA_PACK
DATA_PACK_NAME_RE = re.compile(r"流量年包|流量包|加量包|加油包|日租包|补充月包|权益流量包")
NON_DATA_PACK_NAME_RE = re.compile(r"会员|场景包|功能包|服务包|服务高配|公网IP|提速包|提速小合约")

# service_content 中"宽带"字样不一定是宽带产品：营销文案常见功能描述/否定语境
# （"亲情守护-宽带上网安全"、"不可同时办理含宽带的营销案"）。
# content 命中规则：速率+宽带、宽带+产品词、含/加装等实体前缀；并排除否定前缀窗口。
BROADBAND_CONTENT_PATTERN = re.compile(
    r"\d+(?:\.\d+)?\s*M\s*宽带"
    r"|宽带(?:融合|套餐|提速|包年|包月|一年|两年|单月|光网|千兆|速率|光纤)"
    r"|(?:含|加装|叠加|绑定|融合|赠送|送|提供|可办理|可叠加|开通|办理|新增|增配|第二条|含一条)[^，。；（）]{0,10}宽带"
    r"|光纤|FTTH|FTTR|全光|单宽|方宽|长宽|HFC网络|ADSL|无线宽带"
)
BROADBAND_NEGATION_PREFIX = (
    "不可", "不支持", "不含", "不能", "无需", "不得", "互斥", "禁止", "排除", "不适用", "无法", "不提供",
)


def _content_is_broadband(content: str) -> bool:
    """service_content 是否表达宽带产品实体（排除否定与功能描述语境）。"""
    for m in BROADBAND_CONTENT_PATTERN.finditer(content):
        # 否定词检查覆盖匹配点前后（"…与FTTR类、宽带类…互斥"的互斥在后方）
        window = content[max(0, m.start() - 20) : min(len(content), m.end() + 25)]
        if any(n in window for n in BROADBAND_NEGATION_PREFIX):
            continue
        return True
    return False


def is_broadband(row: dict[str, Any]) -> bool:
    """True if the plan includes broadband (standalone or bundled with mobile)."""
    name = str(row.get("plan_name") or "")
    broadband = str(row.get("broadband") or "")
    content = str(row.get("service_content") or "")[:200]
    # 提速包/加装包/公网IP/移网主卡等加装件与子产品不含宽带线路本体。
    # 仅匹配产品名称（26 条审计实锤全部在名称命中；content/broadband 不参与，
    # 防真实融合套餐的附加权益描述（含"提速/流量补充"字样）被误伤）。
    if BOLT_ON_OR_SUBPRODUCT_RE.search(name):
        return False
    if broadband and broadband not in ("无", "0", "-"):
        return True
    if any(kw in name for kw in BROADBAND_KEYWORDS):
        return True
    return _content_is_broadband(content)


CAMPUS_KEYWORDS = ("校园", "高校", "学生")


def is_campus_broadband(row: dict[str, Any]) -> bool:
    """校园专属宽带（限制高校区域/校园内使用），不应进入公开 Pages。

    依据运营商 use_scope 实测：\"校园用户可办理\"、\"北京校园沃派用户且宽带校园内使用\"、
    \"北京联通WiFi新融合进线的高校学生用户\"——均为高校区域限定，普通用户不可办。
    仅对宽带行生效；校园流量卡等非宽带产品不在本次排除范围。
    """
    if not row.get("is_broadband"):
        return False
    text = " ".join(
        str(row.get(field) or "")
        for field in ("plan_name", "use_scope", "service_content", "broadband")
    )[:300]
    return any(kw in text for kw in CAMPUS_KEYWORDS)


ACCESS_METHOD_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("FTTR", re.compile(r"FTTR|全屋光|光纤到房间|光组网|光网WiFi", re.IGNORECASE)),
    ("光纤", re.compile(r"光纤|FTTH|全光|光网|光猫|GPON|XG-?PON|10G-?PON", re.IGNORECASE)),
    ("同轴(HFC)", re.compile(r"HFC|同轴|Cable", re.IGNORECASE)),
    ("无线(FWA)", re.compile(r"FWA|无线宽带|CPE|5G路由器|4G路由器", re.IGNORECASE)),
    ("ADSL", re.compile(r"ADSL|铜缆|电话线", re.IGNORECASE)),
]

# 移网速率语境（5G-A 峰值速率 / 移动上网速率 / 网络最高下行等），命中则跳过该带宽候选，
# 避免把移网速率（下行3Gbps）误当宽带带宽。裸"网络"不算（HFC网络/FTTH网络是宽带接入网）。
MOBILE_SPEED_MARKERS = re.compile(r"移动|5G|移网|上网|峰值速率|网络最高")


def _is_mobile_speed_context(text: str, match_start: int) -> bool:
    """True if the 15 chars before match_start suggest a mobile-network speed phrase."""
    pre = text[max(0, match_start - 15) : match_start]
    return bool(MOBILE_SPEED_MARKERS.search(pre))


SPEED = re.compile(r"(\d+(?:\.\d+)?)\s*(Gbps|Mbps|M)(?![0-9A-Za-z])|千兆|万兆", re.I)


def access_options(row: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep uplink and downlink paired with the same access technology."""
    if not row.get("is_broadband"):
        return []
    parts = [str(row.get(field) or "") for field in ("broadband", "plan_name", "service_content")]
    methods = [label for label, pattern in ACCESS_METHOD_RULES if any(pattern.search(t) for t in parts)]
    options = {key: {"access_method": key, "broadband_mbps": None, "upload_mbps": None}
               for key in methods or [None]}
    for index, text in enumerate(parts):
        for segment in re.split(r"[；;。\n]|[，,](?=\s*(?:HFC|FTTH|FTTR|ADSL|光纤|同轴))", text, flags=re.I):
            labels = [label for label, pattern in ACCESS_METHOD_RULES if pattern.search(segment)]
            if not labels and len(options) > 1:
                continue
            item = options[labels[0] if labels else next(iter(options))]
            for m in SPEED.finditer(segment):
                if _is_mobile_speed_context(segment, m.start()):
                    continue
                prefix = segment[max(0, m.start() - 14):m.start()]
                suffix = segment[m.end():m.end() + 5]
                if index == 2 and not re.search(r"宽带|加装|上行|下行|上传|下载|带宽|提速|光纤|速率|光网", prefix + suffix):
                    continue
                up = bool(re.search(r"(?:上行|上传)[^，。；、/（）]{0,8}$", prefix))
                key = "upload_mbps" if up else "broadband_mbps"
                speed = 1000 if m[0] == "千兆" else 10000
                if m[1]:
                    speed = round(float(m[1]) * (1000 if m[2].upper() == "GBPS" else 1))
                if item[key] is None:
                    item[key] = speed
    return list(options.values())


def extract_access_method(row: dict[str, Any]) -> str | None:
    return next((item["access_method"] for item in access_options(row)), None)


def extract_broadband_mbps(row: dict[str, Any]) -> int | None:
    return next((item["broadband_mbps"] for item in access_options(row)), None)


def recommendation_eligible(row: dict[str, Any]) -> bool:
    """User-adjustable limits apply only after basic comparability checks."""
    return (
        row.get("plan_type") in {"套餐", "流量包"}
        and not any(row.get(key) for key in (
            "excluded_phone_contract", "excluded_campus", "excluded_high_fee",
            "restricted", "quality_flags", "contract", "contract_months", "monthly_return", "prepaid_fee",
        ))
        and (row.get("monthly_fee") or 0) > 0
        and (row.get("monthly_general_gb") or 0) > 0
        and row.get("cny_per_gb") is not None
    )


def classify(row: dict[str, Any]) -> dict[str, Any]:
    """Attach tariff evidence, publication exclusions and configurable defaults."""
    out = fix_region(row)
    out = normalize_monthly_fee(out)
    # plan_type 语义规整（2026-08-12 分类审计 7 条实锤）：
    # 会员/场景包/功能包/服务包/公网IP/提速包 不是"流量包"（流量包仅限真数据包）。
    # 保护原值：仅当原 plan_type=流量包 且命中非数据包词 → 改套餐（修审计 7 条）；
    # DATA_PACK 命中仅用于原值缺失/异常时修正，不覆盖源站已正确标"套餐"的真流量包。
    _name = str(out.get("plan_name") or "")
    _pt = str(out.get("plan_type") or "")
    if _pt == "流量包" and NON_DATA_PACK_NAME_RE.search(_name):
        out["plan_type"] = "套餐"
    elif _pt not in ("套餐", "流量包"):
        if DATA_PACK_NAME_RE.search(_name):
            out["plan_type"] = "流量包"
        elif NON_DATA_PACK_NAME_RE.search(_name):
            out["plan_type"] = "套餐"
    # Legacy releases used one flag for both purchase offers and ordinary commitments.
    # Rebuild that distinction from the original terms when replaying a snapshot.
    purchase = phone_contract(out)
    out["excluded_phone_contract"] = FILTERS["publication_rules"]["exclude_phone_contract"] and purchase
    out["contract"] = bool(purchase or out.get("contract") or re.search(r"合约|预存", _name))
    out["audiences"] = audiences(out)
    out.update(region_restrictions(out))
    out["restricted"] = is_restricted(out) or bool(out["audiences"])
    out.update(traffic_facts(out))
    out["quality_flags"] = quality_flags(out)
    out["is_broadband"] = is_broadband(out)
    out["excluded_campus"] = is_campus_broadband(out)
    fee = out["monthly_fee"]
    out["excluded_high_fee"] = fee is not None and fee > FILTERS["publication_rules"]["monthly_fee_max"]
    options = access_options(out)
    out["access_options"] = options
    out["access_methods"] = [item["access_method"] for item in options if item["access_method"]]
    for key in ("access_method", "broadband_mbps", "upload_mbps"):
        out[key] = options[0][key] if options else None

    out["recommendation_eligible"] = recommendation_eligible(out)
    requirement = "data_pack_requirement" if out.get("plan_type") == "流量包" else "plan_requirement"
    limits = FILTERS["default_display"][requirement]
    out["default_show"] = (
        out["recommendation_eligible"]
        and fee <= limits["monthly_fee_max"]
        and out["monthly_general_gb"] >= limits["general_traffic_gb_min"]
        and ("max_cny_per_gb" not in limits or out["cny_per_gb"] <= limits["max_cny_per_gb"])
    )
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--output", default="data/merged.json")
    parser.add_argument("--min-records", type=int, default=30)
    args = parser.parse_args()

    data_dir = Path(args.data_dir)
    rows = load_sources(data_dir, SOURCE_FILES)
    if len(rows) < args.min_records:
        print(f"FAIL: only {len(rows)} raw rows (< {args.min_records})", file=sys.stderr)
        return 2

    classified = dedupe(rows)

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(classified, ensure_ascii=False, indent=1), encoding="utf-8")

    shown = [r for r in classified if r.get("default_show")]
    excluded = [r for r in classified if r.get("excluded_phone_contract")]
    print(f"merged: {len(classified)} rows (sources: {sorted({r.get('source') for r in classified})})")
    print(f"  excluded phone-contract: {len(excluded)}")
    print(f"  default shown: {len(shown)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
