"""Offline catalog identities shared by comparison, ECO planning and procurement."""
import math
import re
from typing import Any, Optional


DEFAULT_LDO_CANDIDATES = (
    ("tlv755p.pdf", "TLV75533PDBVR", "C404027"),
    ("tps7a02.pdf", "TPS7A0233PDBVR", None),
    ("ap2112.pdf", "AP2112K-3.3TRG1", None),
    ("rt9193.pdf", "RT9193-33GB", None),
    ("me6211.pdf", "ME6211C33M5G-N", "C82942"),
    ("tps7a20.pdf", "TPS7A2033PDBVR", "C2862740"),
)
DEFAULT_MOSFET_CANDIDATES = (
    ("si2302cds.pdf", "Si2302CDS-T1-GE3", "C10488"),
    ("dmg2302u.pdf", "DMG2302U", None),
    ("ao3400a.pdf", "AO3400A", "C20917"),
)
LIBRARY_IDS = {part.upper(): code for _, part, code in (*DEFAULT_LDO_CANDIDATES, *DEFAULT_MOSFET_CANDIDATES) if code}
# Project owner's catalog check. External conflicts only, never board-verified SKU grants.
EXTERNAL_PROVENANCE = {
    "C6186": {"manufacturer": "Advanced Monolithic Systems", "mpn": "AMS1117-3.3",
              "package": "SOT-223", "source": "LCSC official catalog (C6186)", "verified_at": "2026-12-13"},
}
_KNOWN_EXTERNAL_LCSC_OWNERS = {code: p["mpn"] for code, p in EXTERNAL_PROVENANCE.items()}
LCSC_PARTS = {**_KNOWN_EXTERNAL_LCSC_OWNERS, **{code: part for part, code in LIBRARY_IDS.items()}}

# 同封装 MLCC 保守偏压折减参考目录（标称容值、耐压与不同直流偏压下的保守有效容值 uF）
# 明确声明为保守工程参考目录，支持外部传入原厂实测 JSON 替换；绝不冒充实板电桥测试。
DEFAULT_MLCC_CATALOG: list[dict[str, Any]] = [
    {
        "part_number": "CL05A105KA5NQNC",
        "lcsc": "C52923",
        "footprint": "0402",
        "nominal_uf": 1.0,
        "rated_voltage_v": 25.0,
        "dielectric": "X5R",
        "tolerance_pct": 10.0,
        "dc_bias_effective_uf": {0.0: 0.90, 1.8: 0.72, 3.3: 0.56, 5.0: 0.42, 6.3: 0.34},
        "basis": "conservative_mlcc_reference_catalog",
        "catalog_verified": True,
        "verified_source": "jlcpcb.com/partdetail",
        "verified_date": "2026-12-15",
    },
    {
        "part_number": "CL05A225MQ5NSNC",
        "lcsc": "C12530",
        "footprint": "0402",
        "nominal_uf": 2.2,
        "rated_voltage_v": 6.3,
        "dielectric": "X5R",
        "tolerance_pct": 20.0,
        "dc_bias_effective_uf": {0.0: 1.76, 1.8: 1.25, 3.3: 0.85, 5.0: 0.52},
        "basis": "conservative_mlcc_reference_catalog",
        "catalog_verified": True,
        "verified_source": "jlcpcb.com/partdetail",
        "verified_date": "2026-12-15",
    },
    {
        "part_number": "CL05A475MP5NRNC",
        "lcsc": "C23733",
        "footprint": "0402",
        "nominal_uf": 4.7,
        "rated_voltage_v": 10.0,
        "dielectric": "X5R",
        "tolerance_pct": 20.0,
        "dc_bias_effective_uf": {0.0: 3.76, 1.8: 2.85, 3.3: 1.90, 5.0: 1.25, 6.3: 0.95},
        "basis": "conservative_mlcc_reference_catalog",
        "catalog_verified": True,
        "verified_source": "jlcpcb.com/partdetail",
        "verified_date": "2026-12-15",
    },
    {
        "part_number": "CL10A105KB8NNNC",
        "lcsc": "C15849",
        "footprint": "0603",
        "nominal_uf": 1.0,
        "rated_voltage_v": 50.0,
        "dielectric": "X5R",
        "tolerance_pct": 10.0,
        "dc_bias_effective_uf": {0.0: 0.90, 1.8: 0.84, 3.3: 0.76, 5.0: 0.68, 6.3: 0.62},
        "basis": "conservative_mlcc_reference_catalog",
        "catalog_verified": True,
        "verified_source": "jlcpcb.com/partdetail",
        "verified_date": "2026-12-15",
    },
    {
        "part_number": "CL10A225KO8NNNC",
        "lcsc": "C23630",
        "footprint": "0603",
        "nominal_uf": 2.2,
        "rated_voltage_v": 16.0,
        "dielectric": "X5R",
        "tolerance_pct": 10.0,
        "dc_bias_effective_uf": {0.0: 1.98, 1.8: 1.70, 3.3: 1.40, 5.0: 1.12, 6.3: 0.95},
        "basis": "conservative_mlcc_reference_catalog",
        "catalog_verified": True,
        "verified_source": "jlcpcb.com/partdetail",
        "verified_date": "2026-12-15",
    },
    {
        "part_number": "CL10A475KO8NNNC",
        "lcsc": "C19666",
        "footprint": "0603",
        "nominal_uf": 4.7,
        "rated_voltage_v": 16.0,
        "dielectric": "X5R",
        "tolerance_pct": 10.0,
        "dc_bias_effective_uf": {0.0: 4.23, 1.8: 3.50, 3.3: 2.70, 5.0: 2.05, 6.3: 1.70},
        "basis": "conservative_mlcc_reference_catalog",
        "catalog_verified": True,
        "verified_source": "jlcpcb.com/partdetail",
        "verified_date": "2026-12-15",
    },
    {
        "part_number": "CL10A106KP8NNNC",
        "lcsc": "C19702",
        "footprint": "0603",
        "nominal_uf": 10.0,
        "rated_voltage_v": 10.0,
        "dielectric": "X5R",
        "tolerance_pct": 10.0,
        "dc_bias_effective_uf": {0.0: 9.00, 1.8: 6.80, 3.3: 4.80, 5.0: 3.30, 6.3: 2.40},
        "basis": "conservative_mlcc_reference_catalog",
        "catalog_verified": True,
        "verified_source": "jlcpcb.com/partdetail",
        "verified_date": "2026-12-15",
    },
    {
        "part_number": "CL21A475KAQNNNE",
        "lcsc": "C1779",
        "footprint": "0805",
        "nominal_uf": 4.7,
        "rated_voltage_v": 25.0,
        "dielectric": "X5R",
        "tolerance_pct": 10.0,
        "dc_bias_effective_uf": {0.0: 4.23, 1.8: 3.90, 3.3: 3.45, 5.0: 2.95, 6.3: 2.60},
        "basis": "conservative_mlcc_reference_catalog",
        "catalog_verified": True,
        "verified_source": "jlcpcb.com/partdetail",
        "verified_date": "2026-12-15",
    },
    {
        "part_number": "CL21A106KAYNNNE",
        "lcsc": "C15850",
        "footprint": "0805",
        "nominal_uf": 10.0,
        "rated_voltage_v": 25.0,
        "dielectric": "X5R",
        "tolerance_pct": 10.0,
        "dc_bias_effective_uf": {0.0: 9.00, 1.8: 7.90, 3.3: 6.60, 5.0: 5.40, 6.3: 4.60},
        "basis": "conservative_mlcc_reference_catalog",
        "catalog_verified": True,
        "verified_source": "jlcpcb.com/partdetail",
        "verified_date": "2026-12-15",
    },
]

# 同封装 1% 贴片电阻标准目录（全部 16 条已于 2026-12-15 逐条对照 jlcpcb.com/partdetail 官方器件页核验）
DEFAULT_RESISTOR_CATALOG: list[dict[str, Any]] = [
    {"part_number": "0603WAF1001T5E", "lcsc": "C21190", "footprint": "0603", "resistance_ohm": 1000.0, "tolerance_pct": 1.0, "catalog_verified": True, "verified_source": "jlcpcb.com/partdetail", "verified_date": "2026-12-15"},
    {"part_number": "0603WAF2201T5E", "lcsc": "C4190", "footprint": "0603", "resistance_ohm": 2200.0, "tolerance_pct": 1.0, "catalog_verified": True, "verified_source": "jlcpcb.com/partdetail", "verified_date": "2026-12-15"},
    {"part_number": "0603WAF4701T5E", "lcsc": "C23162", "footprint": "0603", "resistance_ohm": 4700.0, "tolerance_pct": 1.0, "catalog_verified": True, "verified_source": "jlcpcb.com/partdetail", "verified_date": "2026-12-15"},
    {"part_number": "0603WAF1002T5E", "lcsc": "C25804", "footprint": "0603", "resistance_ohm": 10000.0, "tolerance_pct": 1.0, "catalog_verified": True, "verified_source": "jlcpcb.com/partdetail", "verified_date": "2026-12-15"},
    {"part_number": "0603WAF1502T5E", "lcsc": "C22809", "footprint": "0603", "resistance_ohm": 15000.0, "tolerance_pct": 1.0, "catalog_verified": True, "verified_source": "jlcpcb.com/partdetail", "verified_date": "2026-12-15"},
    {"part_number": "0603WAF2002T5E", "lcsc": "C4184", "footprint": "0603", "resistance_ohm": 20000.0, "tolerance_pct": 1.0, "catalog_verified": True, "verified_source": "jlcpcb.com/partdetail", "verified_date": "2026-12-15"},
    {"part_number": "0603WAF3302T5E", "lcsc": "C4216", "footprint": "0603", "resistance_ohm": 33000.0, "tolerance_pct": 1.0, "catalog_verified": True, "verified_source": "jlcpcb.com/partdetail", "verified_date": "2026-12-15"},
    {"part_number": "0603WAF4702T5E", "lcsc": "C25819", "footprint": "0603", "resistance_ohm": 47000.0, "tolerance_pct": 1.0, "catalog_verified": True, "verified_source": "jlcpcb.com/partdetail", "verified_date": "2026-12-15"},
    {"part_number": "0603WAF5102T5E", "lcsc": "C23196", "footprint": "0603", "resistance_ohm": 51000.0, "tolerance_pct": 1.0, "catalog_verified": True, "verified_source": "jlcpcb.com/partdetail", "verified_date": "2026-12-15"},
    {"part_number": "0603WAF1003T5E", "lcsc": "C25803", "footprint": "0603", "resistance_ohm": 100000.0, "tolerance_pct": 1.0, "catalog_verified": True, "verified_source": "jlcpcb.com/partdetail", "verified_date": "2026-12-15"},
    {"part_number": "0603WAF2003T5E", "lcsc": "C25811", "footprint": "0603", "resistance_ohm": 200000.0, "tolerance_pct": 1.0, "catalog_verified": True, "verified_source": "jlcpcb.com/partdetail", "verified_date": "2026-12-15"},
    {"part_number": "0402WGF4701TCE", "lcsc": "C25900", "footprint": "0402", "resistance_ohm": 4700.0, "tolerance_pct": 1.0, "catalog_verified": True, "verified_source": "jlcpcb.com/partdetail", "verified_date": "2026-12-15"},
    {"part_number": "0402WGF1002TCE", "lcsc": "C25744", "footprint": "0402", "resistance_ohm": 10000.0, "tolerance_pct": 1.0, "catalog_verified": True, "verified_source": "jlcpcb.com/partdetail", "verified_date": "2026-12-15"},
    {"part_number": "0402WGF2002TCE", "lcsc": "C25765", "footprint": "0402", "resistance_ohm": 20000.0, "tolerance_pct": 1.0, "catalog_verified": True, "verified_source": "jlcpcb.com/partdetail", "verified_date": "2026-12-15"},
    {"part_number": "0402WGF4702TCE", "lcsc": "C25792", "footprint": "0402", "resistance_ohm": 47000.0, "tolerance_pct": 1.0, "catalog_verified": True, "verified_source": "jlcpcb.com/partdetail", "verified_date": "2026-12-15"},
    {"part_number": "0402WGF1003TCE", "lcsc": "C25741", "footprint": "0402", "resistance_ohm": 100000.0, "tolerance_pct": 1.0, "catalog_verified": True, "verified_source": "jlcpcb.com/partdetail", "verified_date": "2026-12-15"},
]

PERIPHERAL_LCSC_BY_MPN: dict[str, str] = {
    entry["part_number"].upper(): entry["lcsc"]
    for entry in (*DEFAULT_MLCC_CATALOG, *DEFAULT_RESISTOR_CATALOG)
    if entry.get("part_number") and entry.get("lcsc")
}
PERIPHERAL_MPN_BY_LCSC: dict[str, str] = {
    entry["lcsc"].upper(): entry["part_number"]
    for entry in (*DEFAULT_MLCC_CATALOG, *DEFAULT_RESISTOR_CATALOG)
    if entry.get("part_number") and entry.get("lcsc")
}


def normalize_smd_footprint(footprint: Optional[str]) -> Optional[str]:
    """将常见阻容封装名（如 C0603、R0603、CAP-SMD_0603、0603）规范化为统一封装尺寸码。"""
    if not footprint:
        return None
    m = re.search(r"(?<![0-9])(0201|0402|0603|0805|1206|1210)(?![0-9])", footprint)
    if m:
        return m.group(1)
    return footprint.strip().upper()


def estimate_mlcc_effective_uf(entry: dict[str, Any], bias_v: float) -> Optional[float]:
    """根据 MLCC 偏压曲线在 bias_v 下做分段线性插值；超耐压上限（>0.8×额定电压）拒绝返回有效值。"""
    rated_v = entry.get("rated_voltage_v")
    if rated_v is not None and bias_v > float(rated_v) * 0.80:
        return None
    curve_raw = entry.get("dc_bias_effective_uf") or {}
    points = sorted((float(k), float(v)) for k, v in curve_raw.items())
    if not points:
        return None
    if bias_v <= points[0][0]:
        return round(points[0][1], 4)
    if bias_v > points[-1][0]:
        return None
    for (v0, c0), (v1, c1) in zip(points, points[1:]):
        if v0 <= bias_v <= v1:
            if v1 == v0:
                return round(c0, 4)
            ratio = (bias_v - v0) / (v1 - v0)
            return round(c0 + (c1 - c0) * ratio, 4)
    return None


# Samsung Electro-Mechanics MLCC Part Numbering Guide，英制尺寸与三位 pF 容值码。
_CL_SIZE = {"03": "0201", "05": "0402", "10": "0603", "21": "0805", "31": "1206", "32": "1210"}
_CL_MPN = re.compile(r"CL([0-9]{2})[A-Z]([1-9][0-9][0-7])[A-Z][A-Z0-9]+", re.I)
# 从当前位置连续消费整串。只有 SI 值后可附一个等值的括号 EIA 码。
_CAP_TOKEN = re.compile(
    r"(?P<si>[0-9]+(?:\.[0-9]+)?)\s*(?P<unit>[uµμnpm])F(?:\s*\(\s*(?P<alias>[1-9][0-9][0-7])\s*\))?"
    r"|(?P<code>[1-9][0-9][0-7])", re.I,
)
_CAP_MODIFIER = re.compile(
    r"(?P<voltage>(?:[1-9][0-9]*(?:\.[0-9]+)?|0\.[0-9]+)\s*V)"
    r"|(?P<dielectric>X5R|X7R|C0G|NP0|Y5V)"
    r"|(?P<tolerance>±?\s*(?:5|10|20)%|[JKM])"
    r"|(?P<package>0201|0402|0603|0805|1206|1210)"
    r"|(?P<temperature>(?:85|125)\s*°?C)", re.I,
)


def _cap_mpn(cap: dict[str, Any]) -> str:
    name = str(cap.get("manufacturer_part") or "").strip() or str(cap.get("device_name") or "").strip()
    return re.sub(r"(?:[_\-\s]+C[1-9][0-9]{3,}|\(\s*C[1-9][0-9]{3,}\s*\))$", "", name.upper())


def _eia_uf(code: str) -> float:
    return int(code[:2]) * 10 ** int(code[2]) / 1e6


def _parse_cap_value(value: str) -> Optional[tuple[float, dict[str, str]]]:
    """整串解析，容值与修饰必须来自同一份无歧义的标注。"""
    nominal = None
    modifiers = {}
    rest = value.strip()
    while rest:
        mod = _CAP_MODIFIER.match(rest)
        if mod:
            if mod.lastgroup in modifiers:
                return None
            modifier = "".join(mod[0].upper().split())
            if mod.lastgroup == "voltage" and not 0 < float(modifier[:-1]) < math.inf:
                return None
            modifiers[mod.lastgroup] = modifier
            rest = rest[mod.end():]
        else:
            token = _CAP_TOKEN.match(rest)
            if not token or nominal is not None:
                return None
            if token["code"]:
                nominal = _eia_uf(token["code"])
            else:
                power = {"m": 3, "n": -3, "p": -6}.get(token["unit"].lower(), 0)
                nominal = float(f"{token['si']}e{power}")
                if not math.isfinite(nominal) or nominal <= 0:
                    return None
                if token["alias"] and _eia_uf(token["alias"]) != nominal:
                    return None
            rest = rest[token.end():]
        # 数字之间必须有空格，杜绝把残余数字拼成另一种标注。
        if rest and not rest[0].isspace() and rest[0].upper() not in "±JKM":
            return None
        rest = rest.lstrip()
    return (nominal, modifiers) if nominal is not None else None


def _parse_cap_nominal_uf(cap_info: Any) -> Optional[float]:
    """只接受无歧义的容值。显式 Value 未定时，严禁回退到库料号。"""
    if isinstance(cap_info, str):
        cap_info = {"value": cap_info}
    if not isinstance(cap_info, dict):
        return None
    raw = cap_info.get("value")
    if raw is None or not str(raw).strip():
        cl = _CL_MPN.fullmatch(_cap_mpn(cap_info))
        return _eia_uf(cl[2]) if cl else None
    parsed = _parse_cap_value(str(raw))
    return parsed[0] if parsed else None


def _cap_texts(cap: dict, key: str, raw_key: str) -> set[str]:
    return {str(v).strip() for v in (cap.get(key), *(cap.get(raw_key) or []))
            if v is not None and str(v).strip()}


def unresolved_cap_values(cap: dict[str, Any]) -> list[str]:
    """只核对显式标注。PCB 未标明 Value 时不得补用库的默认值。"""
    return [prefix + "value" for prefix in ("", "pcb_")
            if any(_parse_cap_value(v) is None
                   for v in _cap_texts(cap, prefix + "value", prefix + "raw_values"))]


def _match_board_mlcc(
    cap_info: dict[str, Any], catalog: Optional[list[dict[str, Any]]], *, rail_v: Optional[float] = None,
) -> tuple[Optional[dict], list[str]]:
    """合并两侧所有可验证的物料证据，任一矛盾均不能再借用目录曲线。"""
    entries = DEFAULT_MLCC_CATALOG if catalog is None else catalog
    pcb = {k[4:]: v for k, v in cap_info.items() if k.startswith("pcb_")}
    issues = []
    sizes, values, ratings = set(), set(), set()
    match = None
    for side, cap in (("SCH", cap_info), ("PCB", pcb)):
        if not cap:
            continue
        code = str(cap.get("lcsc_part") or "").strip().upper()
        mpn = _cap_mpn(cap)
        fp = normalize_smd_footprint(cap.get("footprint"))
        if fp in _CL_SIZE.values():
            sizes.add(fp)
        cl = _CL_MPN.fullmatch(mpn)
        if cl:
            if cl[1] in _CL_SIZE:
                sizes.add(_CL_SIZE[cl[1]])
            values.add(_eia_uf(cl[2]))
        for text in _cap_texts(cap, "value", "raw_values"):
            parsed = _parse_cap_value(text)
            if parsed:
                nominal, modifiers = parsed
                values.add(nominal)
                if "package" in modifiers:
                    sizes.add(modifiers["package"])
                if "voltage" in modifiers:
                    ratings.add(float(modifiers["voltage"][:-1]))
        for text in sorted(_cap_texts(cap, "voltage_rating", "raw_voltage_ratings")):
            rating = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*(?:V(?:DC)?)?", text, re.I)
            if rating and math.isfinite(float(rating[1])):
                ratings.add(float(rating[1]))
            else:
                issues.append(f"{side} Voltage Rating 无法确认 {text}")
        for entry in entries:
            eid = str(entry.get("lcsc") or "").strip().upper()
            part = str(entry.get("part_number") or "").strip().upper()
            if not ((code and code == eid) or (mpn and mpn == part)):
                continue
            if side == "SCH":
                match = entry
            if (code and eid and code != eid) or (mpn and part and mpn != part):
                issues.append(f"{side} {mpn}/{code} 与目录 {part}/{eid} 不一致")
            size = normalize_smd_footprint(entry.get("footprint"))
            if size in _CL_SIZE.values():
                sizes.add(size)
            if entry.get("nominal_uf") is not None:
                values.add(float(entry["nominal_uf"]))
            if entry.get("rated_voltage_v") is not None:
                ratings.add(float(entry["rated_voltage_v"]))
    for field in ("lcsc_part", "manufacturer_part", "device_name", "footprint"):
        sch_text = str(cap_info.get(field) or "").strip().upper()
        pcb_text = str(pcb.get(field) or "").strip().upper()
        if not sch_text or not pcb_text:
            continue
        if field == "footprint":
            sch_text, pcb_text = map(normalize_smd_footprint, (sch_text, pcb_text))
        if sch_text != pcb_text:
            issues.append(f"SCH/PCB {field} 冲突 {sch_text} / {pcb_text}")
    if len(sizes) > 1:
        issues.append(f"封装尺寸冲突 {sorted(sizes)}")
    if len(values) > 1:
        issues.append(f"标称容值冲突 {sorted(values)} uF")
    if len(ratings) > 1:
        issues.append(f"额定耐压冲突 {sorted(ratings)} V")
    if ratings and rail_v is not None and min(ratings) < rail_v:
        issues.append(f"耐压 {min(ratings):g} V 低于电源轨 {rail_v:g} V")
    return match, issues


def validate_mlcc_identity(
    cap_info: dict[str, Any], catalog: Optional[list[dict[str, Any]]] = None, *, rail_v: Optional[float] = None,
) -> list[str]:
    """列出器件身份的确定矛盾。未知容值由签核引擎转人工复核。"""
    return _match_board_mlcc(cap_info, catalog, rail_v=rail_v)[1]


def lookup_mlcc_catalog_entry(
    cap_info: dict[str, Any], catalog: Optional[list[dict[str, Any]]] = None,
) -> Optional[dict[str, Any]]:
    """只有相互一致的物料证据才可引用对应偏压曲线。"""
    match, issues = _match_board_mlcc(cap_info, catalog)
    return None if issues or unresolved_cap_values(cap_info) else match


def trusted_catalog_lcsc(part: str) -> str | None:
    key = part.strip().upper()
    return LIBRARY_IDS.get(key) or PERIPHERAL_LCSC_BY_MPN.get(key)


def is_verified_catalog_lcsc(part: str, code: str | None) -> bool:
    """Return True only when (part, code) matches a known catalog mapping."""
    if not code:
        return False
    return trusted_catalog_lcsc(part) == code.strip().upper()


def resolve_candidate_lcsc(part: str, supplied: str | None = None) -> str | None:
    part_key = part.strip().upper()
    known = trusted_catalog_lcsc(part_key)
    if supplied is None or isinstance(supplied, str) and supplied.strip().upper() == part_key:
        return known
    if not isinstance(supplied, str) or not re.fullmatch(r"C[1-9][0-9]{3,}", supplied.strip()):
        raise ValueError("目标立创编号格式应为 C 加至少四位数字，首位非零")
    code = supplied.strip().upper()
    if known and code != known:
        raise ValueError(f"{part} 的已知立创编号为 {known}，与输入编号冲突")
    owner = LCSC_PARTS.get(code) or PERIPHERAL_MPN_BY_LCSC.get(code)
    if owner and owner.upper() != part_key:
        raise ValueError(f"{code} 已知属于 {owner}，不能用于 {part}")
    return code
