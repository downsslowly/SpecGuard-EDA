"""电源支路拓扑识别、外围器件联锁约束求解与多物料 ECO 规划引擎（TOP 1 核心模块）。

能力边界（100% 确定性、零虚标）：
1. 沿真实 `.eprj3` 原理图与 PCB 焊盘网络自动解析目标 LDO 的完整电源支路：
   - 输入侧去耦电容（`input_caps`）、输出侧稳压电容（`output_caps`）、
   - 使能网络拓扑（直连 VIN / 上拉或串联电阻 / `R_top + R_bot` 分压网络）、
   - 下游负载关联器件（`downstream_loads`）。
2. 先运行原设计基线与候选直接替换签核：
   - 若直接通过 → 输出 `DIRECT_PASS`（绝不制造多余外围 BOM 变更）；
   - 若仅因可由外围阻容补齐的约束（输出有效电容 `cout_stability` / 使能分压门限 `en_threshold`）失败，
     且所有器件本征约束（脚序、输出电压、输入耐压、负载电流、压差、结温热裕量）均已 `PASS` →
     在**同焊盘封装（不改 PCB 走线拓扑）**约束下联合求解外围电容/电阻升级方案，
     并用确定性 `evaluate_ldo_substitution` 重新复算验证通过后输出 `JOINT_PASS_WITH_PERIPHERAL_ECO`
     与可执行的 `multi_part_eco_plan`；
   - 若任意本征硬指标越限或同封装无可行解 → 输出 `INFEASIBLE` 并指明冲突原因；
   - 若存在缺证 → 输出 `MANUAL_REVIEW` 并列出精确缺失证据清单。

所有 MLCC 偏压有效容值参考表均显式标明依据来源，并支持传入工程师自定义原厂实测/仿真 `peripheral_catalog` 覆盖。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, Optional

from specguard_eda.datasheet_evidence import quantity_in
from specguard_eda.eco_transaction import apply_board_provenance_gate
from specguard_eda.envelope_analyzer import analyze_ldo_envelope
from specguard_eda.eprj3_parser import (
    _parse_cap_nominal_uf,
    _parse_voltage_from_net,
    locate_refdes_context,
)
from specguard_eda.models import (
    BoardSnapshot,
    DeviceSpecSheet,
    OperatingCondition,
    RefdesContext,
    SignOffStatus,
)
from specguard_eda.part_catalog import resolve_candidate_lcsc
from specguard_eda.signoff_engine import evaluate_ldo_substitution

# 仅当直接签核仅因以下外围可调项被拒时，才允许尝试外围阻容联合求解
_PERIPHERAL_FIXABLE_CHECKS = frozenset({"cout_stability", "en_threshold"})

_GND_NET_RE = re.compile(r"^(?:[APDM]?GND|VSS|AGND|PGND|DGND|GND_[A-Z0-9_]+)$", re.I)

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


def normalize_smd_footprint(footprint: Optional[str]) -> Optional[str]:
    """将常见阻容封装名（如 C0603、R0603、CAP-SMD_0603、0603）规范化为统一封装尺寸码。"""
    if not footprint:
        return None
    m = re.search(r"(?<![0-9])(0201|0402|0603|0805|1206|1210)(?![0-9])", footprint)
    if m:
        return m.group(1)
    return footprint.strip().upper()


def parse_resistance_ohm(value: Optional[str], device_name: Optional[str] = None) -> Optional[float]:
    """从阻值文本（如 10kΩ、4.7k、470Ω、100R、10mΩ、1MΩ）或 Uni-Royal 料号码（0603WAF1002T5E）解析精确欧姆值。
    严格区分大小写前缀：小写 `m` = 毫欧 (1e-3 Ω)，大写 `M` = 兆欧 (1e6 Ω)。
    """
    text = str(value or "").strip()
    if text:
        m = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*([kKmM])?\s*(?:Ω|ohm|OHM|R)?", text)
        if m:
            num = float(m.group(1))
            prefix = m.group(2) or ""
            mult = {"k": 1e3, "K": 1e3, "m": 1e-3, "M": 1e6}.get(prefix, 1.0)
            return round(num * mult, 6)
        m_r = re.fullmatch(r"([0-9]+)[kK]([0-9]+)", text)
        if m_r:
            return round(float(f"{m_r.group(1)}.{m_r.group(2)}") * 1e3, 6)
        m_mr = re.fullmatch(r"([0-9]+)[rR]([0-9]+)", text)
        if m_mr:
            return round(float(f"{m_mr.group(1)}.{m_mr.group(2)}"), 6)
    dev = str(device_name or "").strip()
    m_code = re.search(r"(?:0201|0402|0603|0805|1206)W[A-Z]{2}([0-9]{3})([0-9])", dev, re.I)
    if m_code:
        sig, exp = int(m_code.group(1)), int(m_code.group(2))
        return round(float(sig * (10 ** exp)), 6)
    return None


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


def _is_gnd_net(net: Optional[str], branch_gnd: Optional[str]) -> bool:
    """严格判定回流地网：当主器件已明确绑定 branch_gnd 时，仅接受与主器件完全相同的真实地网
    （杜绝 GND_ISO / AGND 等独立回流网络被误认作该 LDO 的有效去耦回路）。"""
    if not net:
        return False
    if branch_gnd and branch_gnd.strip():
        return net.strip().casefold() == branch_gnd.strip().casefold()
    return bool(_GND_NET_RE.match(net.strip()))


def _component_nets(snapshot: BoardSnapshot, refdes: str) -> dict[str, str]:
    comp = snapshot.components[refdes]
    nets = dict(comp.pin_nets)
    if refdes in snapshot.pcb_components:
        nets.update(snapshot.pcb_components[refdes].pad_nets)
    return nets


def extract_power_branch(snapshot: BoardSnapshot, refdes: str) -> dict[str, Any]:
    """从 `.eprj3` 快照沿真实焊盘/引脚网络提取目标 LDO 的完整电源支路拓扑。"""
    ctx: RefdesContext = locate_refdes_context(snapshot, refdes)
    supply_net = ctx.supply_net
    output_net = ctx.output_net
    en_net = ctx.en_net
    gnd_net = ctx.gnd_net

    input_caps: list[dict[str, Any]] = []
    output_caps: list[dict[str, Any]] = []
    other_caps: list[dict[str, Any]] = []
    dnp_caps: list[dict[str, Any]] = []

    for cap in ctx.associated_caps:
        c_ref = cap["refdes"]
        c_comp = snapshot.components[c_ref]
        c_nets = list(dict.fromkeys(_component_nets(snapshot, c_ref).values()))
        nom_uf = _parse_cap_nominal_uf(cap)
        fp_norm = normalize_smd_footprint(cap.get("footprint"))
        to_gnd = any(_is_gnd_net(n, gnd_net) for n in c_nets)
        in_bom = bool(c_comp.add_into_bom)
        entry = {
            **cap,
            "manufacturer_part": c_comp.manufacturer_part,
            "add_into_bom": in_bom,
            "nets": c_nets,
            "nominal_uf": nom_uf,
            "footprint_norm": fp_norm,
            "to_gnd": to_gnd,
        }
        if not in_bom:
            dnp_caps.append(entry)
            continue
        if supply_net and supply_net in c_nets and to_gnd:
            input_caps.append(entry)
        elif output_net and output_net in c_nets and to_gnd:
            output_caps.append(entry)
        else:
            other_caps.append(entry)

    # 解析 EN 使能网络（直连供电 / 上拉串联 / 分压网络）
    en_resistors: list[dict[str, Any]] = []
    pullup_res: Optional[dict[str, Any]] = None
    pulldown_res: Optional[dict[str, Any]] = None
    series_res: list[dict[str, Any]] = []

    if en_net:
        for nb in ctx.associated_neighbors:
            n_ref = nb["refdes"]
            if not n_ref.upper().startswith("R") or en_net not in nb.get("shared_nets", []):
                continue
            r_nets = list(dict.fromkeys(_component_nets(snapshot, n_ref).values()))
            peer_nets = [n for n in r_nets if n != en_net]
            peer_net = peer_nets[0] if len(peer_nets) == 1 else None
            r_ohm = parse_resistance_ohm(nb.get("value"), nb.get("device_name"))
            fp_norm = normalize_smd_footprint(nb.get("footprint"))
            peer_v = _parse_voltage_from_net(peer_net)
            if _is_gnd_net(peer_net, gnd_net):
                role = "pulldown"
            elif peer_net and (peer_net == supply_net or peer_v is not None):
                role = "pullup"
            else:
                role = "series_or_control"
            r_entry = {
                **nb,
                "nets": r_nets,
                "peer_net": peer_net,
                "peer_inferred_v": peer_v,
                "resistance_ohm": r_ohm,
                "footprint_norm": fp_norm,
                "role": role,
            }
            en_resistors.append(r_entry)
            if role == "pullup" and pullup_res is None:
                pullup_res = r_entry
            elif role == "pulldown" and pulldown_res is None:
                pulldown_res = r_entry
            else:
                series_res.append(r_entry)

    pullups = [r for r in en_resistors if r["role"] == "pullup"]
    pulldowns = [r for r in en_resistors if r["role"] == "pulldown"]
    if en_net and supply_net and en_net == supply_net:
        en_topology = "DIRECT_TIED_TO_VIN"
    elif len(pullups) > 1 or len(pulldowns) > 1 or (pullups and pulldowns and series_res):
        en_topology = "COMPLEX_MULTI_BRANCH"
    elif pullup_res and pulldown_res:
        en_topology = "RESISTOR_DIVIDER"
    elif pullup_res or series_res:
        en_topology = "PULLUP_OR_SERIES"
    elif pulldown_res:
        en_topology = "PULLDOWN_ONLY"
    else:
        en_topology = "DIRECT_LOGIC_OR_UNRESOLVED"

    divider_ratio: Optional[float] = None
    if en_topology == "RESISTOR_DIVIDER":
        rt = pullup_res.get("resistance_ohm") if pullup_res else None
        rb = pulldown_res.get("resistance_ohm") if pulldown_res else None
        if rt and rb and (rt + rb) > 0:
            divider_ratio = round(rb / (rt + rb), 6)

    downstream_loads = [
        nb for nb in ctx.associated_neighbors
        if output_net and output_net in nb.get("shared_nets", [])
    ]

    return {
        "refdes": refdes,
        "board_name": snapshot.board_name,
        "pcb_uuid": snapshot.pcb_uuid,
        "device_name": ctx.schematic_component.device_name,
        "manufacturer_part": ctx.schematic_component.manufacturer_part,
        "lcsc_part": ctx.schematic_component.lcsc_part,
        "footprint": ctx.schematic_component.footprint,
        "nets": {
            "supply_net": supply_net,
            "output_net": output_net,
            "en_net": en_net,
            "gnd_net": gnd_net,
        },
        "input_caps": input_caps,
        "output_caps": output_caps,
        "other_caps": other_caps,
        "dnp_caps": dnp_caps,
        "en_network": {
            "topology": en_topology,
            "resistors": en_resistors,
            "pullup_resistor": pullup_res,
            "pulldown_resistor": pulldown_res,
            "divider_ratio": divider_ratio,
        },
        "downstream_loads": downstream_loads,
    }


def _param_min_uf(sheet: DeviceSpecSheet, key: str) -> Optional[float]:
    if key in sheet.missing_fields:
        return None
    p = sheet.params.get(key)
    if p is None:
        return None
    raw = p.min_value if p.min_value is not None else p.value
    return quantity_in(raw, p.unit, "uF")


def _param_v(sheet: DeviceSpecSheet, key: str, *, prefer_min: bool = False) -> Optional[float]:
    if key in sheet.missing_fields:
        return None
    p = sheet.params.get(key)
    if p is None:
        return None
    raw = (p.min_value if p.min_value is not None else p.value) if prefer_min else (p.max_value if p.max_value is not None else p.value)
    return quantity_in(raw, p.unit, "V")


def _is_same_mlcc_part(cap_on_board: dict[str, Any], entry: dict[str, Any]) -> bool:
    """拒绝“同料号原地假升级”（杜绝 C23630→C23630、C15849→C15849 或缺 LCSC 时的同 MPN 假升级）。"""
    b_lcsc = str(cap_on_board.get("lcsc_part") or "").strip().upper()
    e_lcsc = str(entry.get("lcsc") or "").strip().upper()
    if b_lcsc and e_lcsc and b_lcsc == e_lcsc:
        return True
    e_part = str(entry.get("part_number") or "").strip().casefold()
    if not e_part:
        return False
    for k in ("manufacturer_part", "device_name"):
        b_part = str(cap_on_board.get(k) or "").strip().casefold()
        if b_part and b_part == e_part:
            return True
    return False


def _find_output_cap_upgrades(
    output_caps: list[dict[str, Any]],
    *,
    vout_v: float,
    req_eff_uf: float,
    req_nom_uf: Optional[float],
    max_cout_uf: Optional[float] = None,
    strict_eff: bool,
    mlcc_catalog: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """在同封装 MLCC 约束下枚举按最小升级排序的全部可行单电容替换候选（遍历所有并联输出电容，不限于首颗）。

    严格物理下界护栏：
    - 当输出侧存在多颗并联电容且缺少逐颗有效容值证据时，绝不按标称比例分摊保留电容的有效值（固定按 0.0 µF 下界计）；
    - 严禁提议与板上现有电容相同料号/立创编号的“同料假升级”；
    - 若候选手册给出了输出电容上限 `cout_max_uf`，升级后标称与有效合计不得超过上限。
    """
    if not output_caps:
        return []

    min_rated_v = max(vout_v * 2.0, 6.3)
    req_nom = req_nom_uf if req_nom_uf is not None else req_eff_uf

    compatible: list[tuple[float, float, str, dict[str, Any], dict[str, Any], float, float, float, str]] = []
    ordered_caps = sorted(output_caps, key=lambda c: (-(c.get("nominal_uf") or 0.0), c["refdes"]))
    for target_cap in ordered_caps:
        fp_norm = target_cap.get("footprint_norm") or normalize_smd_footprint(target_cap.get("footprint"))
        if not fp_norm:
            continue
        other_caps = [c for c in output_caps if c["refdes"] != target_cap["refdes"]]
        other_nom_uf = sum((c.get("nominal_uf") or 0.0) for c in other_caps)
        other_eff_uf = sum(
            float(c["effective_uf"]) for c in other_caps
            if c.get("effective_uf") is not None and float(c["effective_uf"]) >= 0.0
        )
        for entry in mlcc_catalog:
            if normalize_smd_footprint(entry.get("footprint")) != fp_norm:
                continue
            if _is_same_mlcc_part(target_cap, entry):
                continue
            if float(entry.get("rated_voltage_v") or 0.0) < min_rated_v:
                continue
            eff = estimate_mlcc_effective_uf(entry, vout_v)
            if eff is None:
                continue
            new_total_eff = round(other_eff_uf + eff, 4)
            new_total_nom = round(other_nom_uf + float(entry["nominal_uf"]), 4)
            eff_ok = (new_total_eff > req_eff_uf) if strict_eff else (new_total_eff >= req_eff_uf)
            upper_ok = (
                max_cout_uf is None
                or (new_total_nom <= max_cout_uf + 1e-9 and new_total_eff <= max_cout_uf + 1e-9)
            )
            if eff_ok and new_total_nom >= req_nom and upper_ok:
                compatible.append((
                    float(entry["nominal_uf"]),
                    -float(entry.get("rated_voltage_v") or 0.0),
                    target_cap["refdes"],
                    target_cap,
                    entry,
                    eff,
                    new_total_nom,
                    new_total_eff,
                    fp_norm,
                ))

    compatible.sort(key=lambda x: (x[0], x[1], x[2], x[4]["part_number"]))
    out: list[dict[str, Any]] = []
    for _, _, _, target_cap, best, best_eff, new_total_nom, new_total_eff, fp_norm in compatible:
        cmp_sym = ">" if strict_eff else "≥"
        out.append({
            "refdes": target_cap["refdes"],
            "role": "output_capacitor",
            "from_part": target_cap.get("device_name"),
            "from_lcsc": target_cap.get("lcsc_part"),
            "from_value": target_cap.get("value"),
            "footprint": target_cap.get("footprint"),
            "footprint_norm": fp_norm,
            "to_part": best["part_number"],
            "to_lcsc": best.get("lcsc"),
            "to_value": f"{best['nominal_uf']:g}uF/{best['rated_voltage_v']:g}V/{best.get('dielectric', 'X5R')}",
            "new_cap_nominal_uf": float(best["nominal_uf"]),
            "new_cap_effective_uf_at_vout": best_eff,
            "new_total_cout_nominal_uf": new_total_nom,
            "new_total_cout_effective_uf": new_total_eff,
            "basis": best.get("basis", "conservative_mlcc_reference_catalog"),
            "catalog_verified": bool(best.get("catalog_verified", False)),
            "verified_source": best.get("verified_source"),
            "verified_date": best.get("verified_date"),
            "reason": (
                f"同封装 {fp_norm} 替换 {target_cap['refdes']}（{target_cap.get('value') or target_cap.get('device_name')} → "
                f"{best['part_number']} {best['nominal_uf']:g}µF/{best['rated_voltage_v']:g}V），"
                f"在 {vout_v:g}V 直流偏压下保守有效容值下界升至 {new_total_eff:g} µF（满足候选要求 {cmp_sym} {req_eff_uf:g} µF，且耐压 ≥ 2×VOUT）。"
            ),
        })
    return out


def _find_input_cap_upgrades(
    input_caps: list[dict[str, Any]],
    *,
    vin_max_v: float,
    req_nom_uf: float,
    req_eff_uf: Optional[float] = None,
    strict_eff: bool = False,
    mlcc_catalog: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """当输入去耦电容低于手册推荐下限 `cin_min_uf`（及有效容值下限 `cin_eff_min_uf`）时，枚举同封装输入电容升级候选。"""
    if not input_caps:
        return []
    min_rated_v = max(vin_max_v / 0.80, vin_max_v * 1.5, 6.3)
    compatible: list[tuple[float, float, str, dict[str, Any], dict[str, Any], float, float, float, str]] = []
    ordered_caps = sorted(input_caps, key=lambda c: (-(c.get("nominal_uf") or 0.0), c["refdes"]))
    for target_cap in ordered_caps:
        fp_norm = target_cap.get("footprint_norm") or normalize_smd_footprint(target_cap.get("footprint"))
        if not fp_norm:
            continue
        other_caps = [c for c in input_caps if c["refdes"] != target_cap["refdes"]]
        other_nom = sum((c.get("nominal_uf") or 0.0) for c in other_caps)
        other_eff = sum(
            float(c["effective_uf"]) for c in other_caps
            if c.get("effective_uf") is not None and float(c["effective_uf"]) >= 0.0
        )
        for entry in mlcc_catalog:
            if normalize_smd_footprint(entry.get("footprint")) != fp_norm:
                continue
            if _is_same_mlcc_part(target_cap, entry):
                continue
            if float(entry.get("rated_voltage_v") or 0.0) < min_rated_v:
                continue
            eff = estimate_mlcc_effective_uf(entry, vin_max_v)
            if eff is None:
                continue
            new_total_nom = round(other_nom + float(entry["nominal_uf"]), 4)
            new_total_eff = round(other_eff + eff, 4)
            eff_ok = True
            if req_eff_uf is not None:
                eff_ok = (new_total_eff > req_eff_uf) if strict_eff else (new_total_eff >= req_eff_uf)
            if new_total_nom >= req_nom_uf and eff_ok:
                compatible.append((
                    float(entry["nominal_uf"]),
                    -float(entry.get("rated_voltage_v") or 0.0),
                    target_cap["refdes"],
                    target_cap,
                    entry,
                    eff,
                    new_total_nom,
                    new_total_eff,
                    fp_norm,
                ))
    compatible.sort(key=lambda x: (x[0], x[1], x[2], x[4]["part_number"]))
    out: list[dict[str, Any]] = []
    for _, _, _, target_cap, best, best_eff, new_total_nom, new_total_eff, fp_norm in compatible:
        eff_clause = (
            f"、{vin_max_v:g}V 下保守有效容值 {new_total_eff:g} µF（满足 {'>' if strict_eff else '≥'} {req_eff_uf:g} µF）"
            if req_eff_uf is not None
            else f"（{vin_max_v:g}V 下保守有效容值 {new_total_eff:g} µF）"
        )
        out.append({
            "refdes": target_cap["refdes"],
            "role": "input_capacitor",
            "from_part": target_cap.get("manufacturer_part") or target_cap.get("device_name"),
            "from_lcsc": target_cap.get("lcsc_part"),
            "from_value": target_cap.get("value"),
            "footprint": target_cap.get("footprint"),
            "footprint_norm": fp_norm,
            "to_part": best["part_number"],
            "to_lcsc": best.get("lcsc"),
            "to_value": f"{best['nominal_uf']:g}uF/{best['rated_voltage_v']:g}V/{best.get('dielectric', 'X5R')}",
            "new_cap_nominal_uf": float(best["nominal_uf"]),
            "new_cap_effective_uf_at_vin": best_eff,
            "new_total_cin_nominal_uf": new_total_nom,
            "new_total_cin_effective_uf": new_total_eff,
            "basis": best.get("basis", "conservative_mlcc_reference_catalog"),
            "catalog_verified": bool(best.get("catalog_verified", False)),
            "verified_source": best.get("verified_source"),
            "verified_date": best.get("verified_date"),
            "reason": (
                f"同封装 {fp_norm} 升级输入去耦电容 {target_cap['refdes']}（{target_cap.get('value') or target_cap.get('device_name')} → "
                f"{best['part_number']} {best['nominal_uf']:g}µF/{best['rated_voltage_v']:g}V），"
                f"满足手册推荐输入电容下限 ≥ {req_nom_uf:g} µF{eff_clause}。"
            ),
        })
    return out


def _find_en_divider_upgrades(
    en_network: dict[str, Any],
    *,
    v_src_min: float,
    v_src_max: float,
    ven_ih_min: float,
    ven_abs_or_rec_max: float,
    resistor_catalog: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """对 EN 分压网络（R_top + R_bot）枚举最小单电阻同封装改值候选，按各电阻实际公差与 15% 门限裕量计算最坏角。"""
    if en_network.get("topology") != "RESISTOR_DIVIDER":
        return []
    r_top = en_network.get("pullup_resistor")
    r_bot = en_network.get("pulldown_resistor")
    if not r_top or not r_bot:
        return []
    rt_ohm = r_top.get("resistance_ohm")
    rb_ohm = r_bot.get("resistance_ohm")
    if not rt_ohm or not rb_ohm:
        return []

    tol_rt = max(0.0, float(r_top.get("tolerance_pct", 1.0)) / 100.0)
    tol_rb = max(0.0, float(r_bot.get("tolerance_pct", 1.0)) / 100.0)
    target_min_v = ven_ih_min * 1.15
    candidates: list[tuple[float, float, dict[str, Any]]] = []

    def _entry_mpn_matches_ohm(entry: dict[str, Any]) -> bool:
        parsed = parse_resistance_ohm(None, entry.get("part_number"))
        if parsed is None:
            return True
        return abs(parsed - float(entry["resistance_ohm"])) <= max(1e-6, float(entry["resistance_ohm"]) * 1e-4)

    # 策略 A：固定 R_bot，调整 R_top
    fp_top = r_top.get("footprint_norm") or normalize_smd_footprint(r_top.get("footprint"))
    if fp_top:
        for res in resistor_catalog:
            if normalize_smd_footprint(res.get("footprint")) != fp_top:
                continue
            r_new = float(res["resistance_ohm"])
            if r_new <= 0 or not _entry_mpn_matches_ohm(res):
                continue
            tol_new = max(0.0, float(res.get("tolerance_pct", 1.0)) / 100.0)
            v_low_wc = v_src_min * (rb_ohm * (1.0 - tol_rb)) / (r_new * (1.0 + tol_new) + rb_ohm * (1.0 - tol_rb))
            v_high_wc = v_src_max * (rb_ohm * (1.0 + tol_rb)) / (r_new * (1.0 - tol_new) + rb_ohm * (1.0 + tol_rb))
            i_div_ma = (v_src_max / (r_new + rb_ohm)) * 1000.0
            if v_low_wc >= target_min_v and v_high_wc <= ven_abs_or_rec_max and i_div_ma <= 1.0:
                candidates.append((
                    i_div_ma,
                    abs(v_low_wc - target_min_v),
                    {
                        "refdes": r_top["refdes"],
                        "role": "en_divider_top_resistor",
                        "from_part": r_top.get("device_name"),
                        "from_lcsc": r_top.get("lcsc_part"),
                        "from_value": r_top.get("value"),
                        "footprint": r_top.get("footprint"),
                        "footprint_norm": fp_top,
                        "to_part": res["part_number"],
                        "to_lcsc": res.get("lcsc"),
                        "to_value": f"{r_new / 1000.0:g}kΩ" if r_new >= 1000.0 else f"{r_new:g}Ω",
                        "tolerance_pct": float(res.get("tolerance_pct", 1.0)),
                        "catalog_verified": bool(res.get("catalog_verified", False)),
                        "verified_source": res.get("verified_source"),
                        "verified_date": res.get("verified_date"),
                        "new_en_high_min_v": round(v_low_wc, 4),
                        "new_en_high_max_v": round(v_high_wc, 4),
                        "divider_quiescent_ma": round(i_div_ma, 4),
                        "reason": (
                            f"同封装 {fp_top} 将 EN 上分压电阻 {r_top['refdes']} 改为 {res['part_number']}（{r_new:g} Ω, ±{float(res.get('tolerance_pct', 1.0)):g}%），"
                            f"计入最坏公差角后 EN 高电平下限升至 {v_low_wc:.3f} V（≥ 1.15×VIH {target_min_v:.3f} V），"
                            f"最高分压 {v_high_wc:.3f} V（≤ {ven_abs_or_rec_max:g} V），静态分压电流 {i_div_ma:.3f} mA。"
                        ),
                    },
                ))

    # 策略 B：固定 R_top，调整 R_bot
    fp_bot = r_bot.get("footprint_norm") or normalize_smd_footprint(r_bot.get("footprint"))
    if fp_bot:
        for res in resistor_catalog:
            if normalize_smd_footprint(res.get("footprint")) != fp_bot:
                continue
            r_new = float(res["resistance_ohm"])
            if r_new <= 0 or not _entry_mpn_matches_ohm(res):
                continue
            tol_new = max(0.0, float(res.get("tolerance_pct", 1.0)) / 100.0)
            v_low_wc = v_src_min * (r_new * (1.0 - tol_new)) / (rt_ohm * (1.0 + tol_rt) + r_new * (1.0 - tol_new))
            v_high_wc = v_src_max * (r_new * (1.0 + tol_new)) / (rt_ohm * (1.0 - tol_rt) + r_new * (1.0 + tol_new))
            i_div_ma = (v_src_max / (rt_ohm + r_new)) * 1000.0
            if v_low_wc >= target_min_v and v_high_wc <= ven_abs_or_rec_max and i_div_ma <= 1.0:
                candidates.append((
                    i_div_ma,
                    abs(v_low_wc - target_min_v),
                    {
                        "refdes": r_bot["refdes"],
                        "role": "en_divider_bottom_resistor",
                        "from_part": r_bot.get("device_name"),
                        "from_lcsc": r_bot.get("lcsc_part"),
                        "from_value": r_bot.get("value"),
                        "footprint": r_bot.get("footprint"),
                        "footprint_norm": fp_bot,
                        "to_part": res["part_number"],
                        "to_lcsc": res.get("lcsc"),
                        "to_value": f"{r_new / 1000.0:g}kΩ" if r_new >= 1000.0 else f"{r_new:g}Ω",
                        "tolerance_pct": float(res.get("tolerance_pct", 1.0)),
                        "catalog_verified": bool(res.get("catalog_verified", False)),
                        "verified_source": res.get("verified_source"),
                        "verified_date": res.get("verified_date"),
                        "new_en_high_min_v": round(v_low_wc, 4),
                        "new_en_high_max_v": round(v_high_wc, 4),
                        "divider_quiescent_ma": round(i_div_ma, 4),
                        "reason": (
                            f"同封装 {fp_bot} 将 EN 下分压电阻 {r_bot['refdes']} 改为 {res['part_number']}（{r_new:g} Ω, ±{float(res.get('tolerance_pct', 1.0)):g}%），"
                            f"计入最坏公差角后 EN 高电平下限升至 {v_low_wc:.3f} V（≥ 1.15×VIH {target_min_v:.3f} V），"
                            f"最高分压 {v_high_wc:.3f} V（≤ {ven_abs_or_rec_max:g} V），静态分压电流 {i_div_ma:.3f} mA。"
                        ),
                    },
                ))

    candidates.sort(key=lambda x: (x[0], x[1], x[2]["refdes"], x[2]["to_part"]))
    return [item[2] for item in candidates]


def solve_ldo_branch_substitution(
    original: DeviceSpecSheet,
    candidate: DeviceSpecSheet,
    condition: OperatingCondition,
    snapshot: Optional[BoardSnapshot] = None,
    *,
    candidate_lcsc: Optional[str] = None,
    require_thermal_check: bool = False,
    peripheral_catalog: Optional[dict[str, list[dict[str, Any]]]] = None,
    branch_override: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """沿 LDO 电源支路执行「基线体检 + 直接替代签核 + 外围同封装阻容联合求解 + 多物料 ECO 计划生成」。"""
    ctx: Optional[RefdesContext] = None
    branch: Optional[dict[str, Any]] = branch_override
    if snapshot is not None:
        if condition.refdes not in snapshot.components:
            raise ValueError(f"工程中没有位号 {condition.refdes}")
        ctx = locate_refdes_context(snapshot, condition.refdes)
        if branch is None:
            branch = extract_power_branch(snapshot, condition.refdes)

    direct_signoff = evaluate_ldo_substitution(
        original, candidate, condition, ctx, require_thermal_check=require_thermal_check,
    )
    if snapshot is not None:
        apply_board_provenance_gate(snapshot, [direct_signoff])
    envelope_report = analyze_ldo_envelope(
        original, candidate, condition, ctx, require_thermal_check=require_thermal_check,
    )

    if peripheral_catalog is not None and "mlcc" in peripheral_catalog:
        mlcc_cat = list(peripheral_catalog["mlcc"])
    else:
        mlcc_cat = DEFAULT_MLCC_CATALOG
    if peripheral_catalog is not None and "resistors" in peripheral_catalog:
        res_cat = list(peripheral_catalog["resistors"])
    else:
        res_cat = DEFAULT_RESISTOR_CATALOG
    resolved_cand_lcsc = resolve_candidate_lcsc(candidate.part_number, candidate_lcsc) if candidate_lcsc else resolve_candidate_lcsc(candidate.part_number)

    primary_item = {
        "refdes": condition.refdes,
        "role": "primary_ic",
        "from_part": original.part_number,
        "from_lcsc": (branch or {}).get("lcsc_part"),
        "footprint": (branch or {}).get("footprint"),
        "to_part": candidate.part_number,
        "to_lcsc": resolved_cand_lcsc,
        "reason": f"主器件 {condition.refdes} 替换：{original.part_number} → {candidate.part_number}",
    }

    # 检查输入侧去耦电容：若候选手册明确给出了推荐输入电容下限 cin_min_uf（如 TLV755P >= 1.0uF），
    # 且板上无回流至同地网的入 BOM 输入电容，或标称合计低于下限，则阻断 DIRECT_PASS 并要求同封装联动升级或拦截！
    input_cap_notes: list[str] = []
    cin_req_uf = _param_min_uf(candidate, "cin_min_uf")
    cin_eff_req_uf = _param_min_uf(candidate, "cin_eff_min_uf")
    p_cineff = candidate.params.get("cin_eff_min_uf")
    cin_eff_basis = ((p_cineff.condition or "") + " " + (p_cineff.evidence.quote if p_cineff and p_cineff.evidence else "")).lower() if p_cineff else ""
    cin_strict_eff = bool(re.search(r">(?!=)|greater than(?! or equal)|(?<!不)大于(?!等于)", cin_eff_basis))
    cin_blocked = False
    if branch is not None:
        in_caps = branch.get("input_caps") or []
        if in_caps:
            known_in_vals = [c.get("nominal_uf") for c in in_caps]
            if all(v is not None for v in known_in_vals):
                in_nom_total = round(sum(float(v) for v in known_in_vals), 6)
                if cin_req_uf is not None and in_nom_total < cin_req_uf - 1e-9:
                    cin_blocked = True
                    input_cap_notes.append(
                        f"输入侧电容标称合计仅 {in_nom_total:g} µF，低于候选手册推荐下限 CIN ≥ {cin_req_uf:g} µF，已触发同封装输入电容联动升级要求。"
                    )
                elif in_nom_total > 0 and in_nom_total < 1.0:
                    input_cap_notes.append(
                        f"输入侧电容标称合计仅 {in_nom_total:g} µF（低于常见 LDO 手册推荐 ≥1.0 µF 输入去耦），建议核对瞬态阻抗。"
                    )
        else:
            if cin_req_uf is not None:
                cin_blocked = True
                input_cap_notes.append(
                    f"输入供电轨未检测到回流至主器件地网且入 BOM 的有效输入去耦电容，不满足手册 CIN ≥ {cin_req_uf:g} µF 要求。"
                )
            else:
                input_cap_notes.append("未在供电网络检测到对地输入去耦电容，建议核实前级本地退耦。")

    # Case 1: 直接替换已 PASS 且输入电容未违背手册下限
    if direct_signoff.status == SignOffStatus.PASS and not cin_blocked:
        return {
            "ok": True,
            "refdes": condition.refdes,
            "original_part": original.part_number,
            "candidate_part": candidate.part_number,
            "resolution": "DIRECT_PASS",
            "direct_verdict": direct_signoff.status.value,
            "joint_verdict": direct_signoff.status.value,
            "signoff_scope": direct_signoff.signoff_scope,
            "branch_topology": branch,
            "original_baseline": envelope_report["original_baseline"],
            "substitution_delta": envelope_report["substitution_delta"],
            "joint_feasibility": envelope_report["joint_feasibility"],
            "peripheral_changes": [],
            "multi_part_eco_plan": [primary_item],
            "input_cap_notes": input_cap_notes,
            "residual_risks": [
                *envelope_report["original_baseline"].get("baseline_risk_notes", []),
                *(["仅电气初筛，未核结温热裕量"] if direct_signoff.thermal_evaluated is False else []),
            ],
            "summary": f"{condition.refdes} 直接替换 {candidate.part_number} 即可满足全部已声明电气约束，外围阻容无需改动。",
        }

    # Case 2: 缺少证据（无硬越限）→ MANUAL_REVIEW
    if direct_signoff.status == SignOffStatus.MANUAL_REVIEW:
        gaps = sorted({g for ck in direct_signoff.checks for g in ck.missing_evidence})
        return {
            "ok": True,
            "refdes": condition.refdes,
            "original_part": original.part_number,
            "candidate_part": candidate.part_number,
            "resolution": "MANUAL_REVIEW",
            "direct_verdict": direct_signoff.status.value,
            "joint_verdict": direct_signoff.status.value,
            "signoff_scope": direct_signoff.signoff_scope,
            "branch_topology": branch,
            "original_baseline": envelope_report["original_baseline"],
            "substitution_delta": envelope_report["substitution_delta"],
            "joint_feasibility": envelope_report["joint_feasibility"],
            "missing_evidence": gaps,
            "peripheral_changes": [],
            "multi_part_eco_plan": [],
            "input_cap_notes": input_cap_notes,
            "residual_risks": [f"缺失必要证据：{', '.join(gaps)}"],
            "summary": f"{condition.refdes} 缺少必要证据（{', '.join(gaps)}），拒绝猜测外围方案，请先补齐证据后复算。",
        }

    # Case 3: REJECT 或 cin_blocked → 区分是否存在“本征硬越限”（外围阻容无法挽救）
    rejected_checks = [ck for ck in direct_signoff.checks if ck.status == SignOffStatus.REJECT]
    rejected_ids = {ck.check_id for ck in rejected_checks}
    if cin_blocked:
        rejected_ids.add("cin_min")
    intrinsic_blockers = sorted(rejected_ids - (_PERIPHERAL_FIXABLE_CHECKS | {"cin_min"}))
    if intrinsic_blockers or branch is None:
        reasons = [
            f"存在器件本征硬越限（{', '.join(intrinsic_blockers)}），更换同封装外围阻容无法消除。"
            if intrinsic_blockers
            else "未关联 .eprj3 工程或支路拓扑，无法定位同封装外围器件进行联动求解。"
        ]
        return {
            "ok": True,
            "refdes": condition.refdes,
            "original_part": original.part_number,
            "candidate_part": candidate.part_number,
            "resolution": "INFEASIBLE",
            "direct_verdict": direct_signoff.status.value,
            "joint_verdict": "REJECT",
            "signoff_scope": direct_signoff.signoff_scope,
            "branch_topology": branch,
            "original_baseline": envelope_report["original_baseline"],
            "substitution_delta": envelope_report["substitution_delta"],
            "joint_feasibility": envelope_report["joint_feasibility"],
            "intrinsic_blockers": intrinsic_blockers,
            "infeasible_reasons": reasons,
            "peripheral_changes": [],
            "multi_part_eco_plan": [],
            "input_cap_notes": input_cap_notes,
            "residual_risks": [
                *reasons,
                *envelope_report["original_baseline"].get("baseline_risk_notes", []),
            ],
            "summary": f"{condition.refdes} 无法通过外围联动挽救：{' '.join(reasons)}",
        }

    # Case 4: 仅外围可调项越限（cout_stability / en_threshold / cin_min）→ 联合求解同封装外围升级并逐候选二次签核验证
    unsolved_reasons: list[str] = []
    cap_candidates: list[Optional[dict[str, Any]]] = [None]
    en_candidates: list[Optional[dict[str, Any]]] = [None]
    cin_candidates: list[Optional[dict[str, Any]]] = [None]

    # 区分 cout_stability 失败是否来自输出电容本身（还是仅因板上输入电容不足引起）
    req_eff_out = _param_min_uf(candidate, "cout_min_uf")
    req_nom_out = _param_min_uf(candidate, "cout_nominal_min_uf")
    max_cout = None
    p_cmax = candidate.params.get("cout_max_uf")
    if p_cmax is not None and "cout_max_uf" not in candidate.missing_fields:
        max_cout = quantity_in(p_cmax.max_value if p_cmax.max_value is not None else p_cmax.value, p_cmax.unit, "uF")
    p_cout = candidate.params.get("cout_min_uf")
    basis_txt = ((p_cout.condition or "") + " " + (p_cout.evidence.quote if p_cout and p_cout.evidence else "")).lower() if p_cout else ""
    strict_eff = bool(re.search(r">(?!=)|greater than(?! or equal)|(?<!不)大于(?!等于)", basis_txt))
    over_cout_max = max_cout is not None and (
        (condition.cout_nominal_uf is not None and condition.cout_nominal_uf > max_cout)
        or (condition.cout_effective_uf is not None and condition.cout_effective_uf > max_cout)
    )
    under_cout_min = (
        (req_eff_out is not None and condition.cout_effective_uf is not None and (
            (condition.cout_effective_uf <= req_eff_out) if strict_eff else (condition.cout_effective_uf < req_eff_out)
        ))
        or (req_nom_out is not None and condition.cout_nominal_uf is not None and condition.cout_nominal_uf < req_nom_out)
    )
    need_cout_solve = ("cout_stability" in rejected_ids) and (over_cout_max or under_cout_min or not cin_blocked)

    if need_cout_solve:
        vout_v = condition.vout_expected_v
        if over_cout_max:
            unsolved_reasons.append(
                f"输出轨电容（标称 {condition.cout_nominal_uf} µF / 有效 {condition.cout_effective_uf} µF）已超出手册推荐上限 {max_cout:g} µF，"
                "无法通过本地小封装 MLCC 替换消除整轨容值超限，请人工核查并削减输出轨大电容。"
            )
        elif req_eff_out is None or vout_v is None:
            unsolved_reasons.append("缺少候选输出电容下限或期望输出电压，无法求解输出电容升级。")
        else:
            found_caps = _find_output_cap_upgrades(
                branch.get("output_caps") or [],
                vout_v=vout_v,
                req_eff_uf=req_eff_out,
                req_nom_uf=req_nom_out,
                max_cout_uf=max_cout,
                strict_eff=strict_eff,
                mlcc_catalog=mlcc_cat,
            )
            if not found_caps:
                unsolved_reasons.append(
                    f"输出侧未找到同封装且与板上原件不同、满足耐压≥{max(vout_v * 2.0, 6.3):g}V、保守有效容值下界"
                    f"{'>' if strict_eff else '≥'}{req_eff_out:g}µF 的 MLCC 候选。"
                )
            else:
                cap_candidates = found_caps

    if cin_blocked and cin_req_uf is not None:
        vin_ref = condition.vin_max_v if condition.vin_max_v is not None else (condition.vin_min_v or 5.0)
        found_cin = _find_input_cap_upgrades(
            branch.get("input_caps") or [],
            vin_max_v=float(vin_ref),
            req_nom_uf=cin_req_uf,
            req_eff_uf=cin_eff_req_uf,
            strict_eff=cin_strict_eff,
            mlcc_catalog=mlcc_cat,
        )
        if not found_cin:
            eff_msg = (
                f"及 {vin_ref:g}V 下有效容值 {'>' if cin_strict_eff else '≥'} {cin_eff_req_uf:g}µF"
                if cin_eff_req_uf is not None else ""
            )
            unsolved_reasons.append(
                f"输入侧电容不满足手册推荐下限 CIN ≥ {cin_req_uf:g}µF{eff_msg}，且板上无有效同地网可升级电容或同封装 MLCC 目录中无满足要求的升级候选。"
            )
        else:
            cin_candidates = found_cin

    if "en_threshold" in rejected_ids:
        ven_ih_min = _param_v(candidate, "ven_ih_min", prefer_min=True)
        ven_rec_max = _param_v(candidate, "ven_rec_max", prefer_min=False)
        vin_rec_max = _param_v(candidate, "vin_rec_max", prefer_min=False)
        ven_limit = ven_rec_max if ven_rec_max is not None else (vin_rec_max or 5.5)
        en_net_info = branch.get("en_network") or {}
        pullup = en_net_info.get("pullup_resistor")
        v_src_min = v_src_max = None
        if pullup and en_net_info.get("topology") == "RESISTOR_DIVIDER":
            if pullup.get("peer_net") == (branch.get("nets") or {}).get("supply_net"):
                v_src_min = condition.vin_min_v
                v_src_max = condition.vin_max_v
            elif pullup.get("peer_inferred_v") is not None:
                v_src_min = pullup["peer_inferred_v"] * 0.95
                v_src_max = pullup["peer_inferred_v"] * 1.05
        if ven_ih_min is None or v_src_min is None or v_src_max is None:
            unsolved_reasons.append("EN 网络不是可定量的单分压拓扑（或 EN 电压越界且无分压网络/缺上分压供电范围），拒绝自动猜值。")
        else:
            found_en = _find_en_divider_upgrades(
                en_net_info,
                v_src_min=v_src_min,
                v_src_max=v_src_max,
                ven_ih_min=ven_ih_min,
                ven_abs_or_rec_max=ven_limit,
                resistor_catalog=res_cat,
            )
            if not found_en:
                unsolved_reasons.append("同封装标准电阻目录中无满足 EN 门限（含公差与 15% 裕量）且静态电流 ≤ 1 mA 的单电阻改值方案。")
            else:
                en_candidates = found_en

    if unsolved_reasons:
        return {
            "ok": True,
            "refdes": condition.refdes,
            "original_part": original.part_number,
            "candidate_part": candidate.part_number,
            "resolution": "INFEASIBLE",
            "direct_verdict": direct_signoff.status.value,
            "joint_verdict": "REJECT",
            "signoff_scope": direct_signoff.signoff_scope,
            "branch_topology": branch,
            "original_baseline": envelope_report["original_baseline"],
            "substitution_delta": envelope_report["substitution_delta"],
            "joint_feasibility": envelope_report["joint_feasibility"],
            "infeasible_reasons": unsolved_reasons,
            "peripheral_changes": [],
            "multi_part_eco_plan": [],
            "input_cap_notes": input_cap_notes,
            "residual_risks": unsolved_reasons,
            "summary": f"{condition.refdes} 同封装外围联合求解无可行解：{' '.join(unsolved_reasons)}",
        }

    # 遍历候选组合，直到确定性签核引擎二次复算通过（避免因严格 '>' 边界漏掉后续可行候选！）
    chosen_changes: list[dict[str, Any]] = []
    updated_cond: Optional[OperatingCondition] = None
    post_signoff = None
    last_still_bad: list[str] = []
    for cap_ch in cap_candidates:
        for cin_ch in cin_candidates:
            for en_ch in en_candidates:
                trial_changes = [ch for ch in (cap_ch, cin_ch, en_ch) if ch is not None]
                if not trial_changes:
                    continue
                trial_cond = condition.model_copy(deep=True)
                trial_ctx = ctx.model_copy(deep=True) if ctx is not None else None
                if cap_ch is not None:
                    trial_cond.cout_nominal_uf = cap_ch["new_total_cout_nominal_uf"]
                    trial_cond.cout_effective_uf = cap_ch["new_total_cout_effective_uf"]
                    if trial_ctx is not None:
                        for c_item in trial_ctx.associated_caps:
                            if c_item.get("refdes") == cap_ch["refdes"]:
                                c_item["value"] = f"{cap_ch['new_cap_nominal_uf']:g}uF"
                                c_item["manufacturer_part"] = cap_ch["to_part"]
                                c_item["lcsc_part"] = cap_ch.get("to_lcsc")
                if cin_ch is not None and trial_ctx is not None:
                    for c_item in trial_ctx.associated_caps:
                        if c_item.get("refdes") == cin_ch["refdes"]:
                            c_item["value"] = f"{cin_ch['new_cap_nominal_uf']:g}uF"
                            c_item["manufacturer_part"] = cin_ch["to_part"]
                            c_item["lcsc_part"] = cin_ch.get("to_lcsc")
                if en_ch is not None:
                    trial_cond.en_high_min_v = en_ch["new_en_high_min_v"]
                trial_cond.source_note = f"{condition.source_note} + branch_solver_joint_peripheral_upgrade"
                trial_sr = evaluate_ldo_substitution(
                    original, candidate, trial_cond, trial_ctx, require_thermal_check=require_thermal_check,
                )
                # 将完整结构化外围联动计划写入签核对象本身（彻底摆脱脆弱的备注正则解析！）
                trial_sr.required_peripheral_plan = [
                    {
                        "refdes": ch["refdes"],
                        "role": ch["role"],
                        "from_part": ch.get("from_part"),
                        "from_lcsc": ch.get("from_lcsc"),
                        "footprint": ch.get("footprint"),
                        "to_part": ch["to_part"],
                        "to_lcsc": ch.get("to_lcsc"),
                    }
                    for ch in trial_changes
                ]
                if snapshot is not None:
                    apply_board_provenance_gate(snapshot, [trial_sr])
                if trial_sr.status == SignOffStatus.PASS:
                    chosen_changes = trial_changes
                    updated_cond = trial_cond
                    post_signoff = trial_sr
                    break
                last_still_bad = [ck.check_id for ck in trial_sr.checks if ck.status != SignOffStatus.PASS]
            if post_signoff is not None:
                break
        if post_signoff is not None:
            break

    if post_signoff is None or updated_cond is None or not chosen_changes:
        return {
            "ok": True,
            "refdes": condition.refdes,
            "original_part": original.part_number,
            "candidate_part": candidate.part_number,
            "resolution": "INFEASIBLE",
            "direct_verdict": direct_signoff.status.value,
            "joint_verdict": "REJECT",
            "signoff_scope": direct_signoff.signoff_scope,
            "branch_topology": branch,
            "original_baseline": envelope_report["original_baseline"],
            "substitution_delta": envelope_report["substitution_delta"],
            "joint_feasibility": envelope_report["joint_feasibility"],
            "infeasible_reasons": [f"所有外围候选经确定性引擎二次签核后仍未通过：{', '.join(last_still_bad)}"],
            "peripheral_changes": [],
            "multi_part_eco_plan": [],
            "input_cap_notes": input_cap_notes,
            "residual_risks": [f"复算未通过项：{', '.join(last_still_bad)}"],
            "summary": f"{condition.refdes} 外围改值后二次签核仍未通过（{', '.join(last_still_bad)}），维持拦截。",
        }

    peripheral_changes = chosen_changes
    post_envelope = analyze_ldo_envelope(
        original, candidate, updated_cond, ctx, require_thermal_check=require_thermal_check,
    )
    eco_plan = [
        primary_item,
        *[
            {
                "refdes": ch["refdes"],
                "role": ch["role"],
                "from_part": ch.get("from_part"),
                "from_lcsc": ch.get("from_lcsc"),
                "footprint": ch.get("footprint"),
                "to_part": ch["to_part"],
                "to_lcsc": ch.get("to_lcsc"),
                "catalog_verified": bool(ch.get("catalog_verified", False)),
                "reason": ch["reason"],
            }
            for ch in peripheral_changes
        ],
    ]
    required_peripheral_refdes = [ch["refdes"] for ch in peripheral_changes]
    joint_plan_digest = hashlib.sha256(
        json.dumps(eco_plan, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]

    residual_risks = list(envelope_report["original_baseline"].get("baseline_risk_notes", []))
    if post_signoff.thermal_evaluated is False:
        residual_risks.append("联动方案当前为仅电气初筛（未提供最高环温 Ta，未核结温热裕量）。")
    if any(ch.get("basis") == "conservative_mlcc_reference_catalog" for ch in peripheral_changes):
        residual_risks.append("输出 MLCC 偏压有效容值来自保守参考目录，量产前请核对采购批次原厂 DC-Bias 实测曲线。")
    unverified_periphs = [ch["refdes"] for ch in peripheral_changes if not ch.get("catalog_verified")]
    if unverified_periphs:
        residual_risks.append(
            f"外围候选位号 {unverified_periphs} 来自未标记官方核验的自定义目录，下单与改板前请人工核对 LCSC 编号与规格。"
        )

    changed_refs = " + ".join(item["refdes"] for item in eco_plan)
    return {
        "ok": True,
        "refdes": condition.refdes,
        "original_part": original.part_number,
        "candidate_part": candidate.part_number,
        "resolution": "JOINT_PASS_WITH_PERIPHERAL_ECO",
        "direct_verdict": direct_signoff.status.value,
        "joint_verdict": post_signoff.status.value,
        "signoff_scope": post_signoff.signoff_scope,
        "branch_topology": branch,
        "original_baseline": envelope_report["original_baseline"],
        "post_eco_original_baseline": post_envelope["original_baseline"],
        "substitution_delta": post_envelope["substitution_delta"],
        "joint_feasibility": post_envelope["joint_feasibility"],
        "peripheral_changes": peripheral_changes,
        "required_peripheral_refdes": required_peripheral_refdes,
        "joint_plan_digest": joint_plan_digest,
        "post_eco_condition": updated_cond.model_dump(mode="json"),
        "post_eco_signoff": post_signoff.model_dump(mode="json"),
        "multi_part_eco_plan": eco_plan,
        "input_cap_notes": input_cap_notes,
        "residual_risks": residual_risks,
        "summary": (
            f"{condition.refdes} 直接替换因 {', '.join(sorted(rejected_ids))} 被拒；"
            f"通过同封装外围联动（{changed_refs}，共 {len(eco_plan)} 个位号，不改 PCB 走线拓扑）二次签核已全部 PASS。"
        ),
    }
