"""Offline catalog identities shared by comparison, ECO planning and procurement."""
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


def lookup_mlcc_catalog_entry(
    cap_info: dict[str, Any],
    catalog: Optional[list[dict[str, Any]]] = None,
) -> Optional[dict[str, Any]]:
    """按 LCSC 编号或原厂料号/器件名精确匹配 MLCC 偏压目录条目。"""
    cat = catalog if catalog is not None else DEFAULT_MLCC_CATALOG
    b_lcsc = str(cap_info.get("lcsc_part") or "").strip().upper()
    if b_lcsc:
        for entry in cat:
            e_lcsc = str(entry.get("lcsc") or "").strip().upper()
            if e_lcsc and e_lcsc == b_lcsc:
                return entry
    for key in ("manufacturer_part", "device_name"):
        b_part = str(cap_info.get(key) or "").strip().casefold()
        if b_part:
            for entry in cat:
                e_part = str(entry.get("part_number") or "").strip().casefold()
                if e_part and e_part == b_part:
                    return entry
    return None


def is_verified_catalog_lcsc(part: str, code: str | None) -> bool:
    """Return True only when (part, code) matches a known catalog mapping."""
    if not code:
        return False
    return LIBRARY_IDS.get(part.strip().upper()) == code.strip()


def resolve_candidate_lcsc(part: str, supplied: str | None = None) -> str | None:
    part_key = part.strip().upper()
    known = LIBRARY_IDS.get(part_key) or PERIPHERAL_LCSC_BY_MPN.get(part_key)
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
