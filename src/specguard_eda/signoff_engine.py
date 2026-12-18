"""Deterministic per-designator signoff for fixed-output LDO substitutions."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from typing import Optional

from .datasheet_evidence import (
    _CURRENT_EXCLUSIONS, _fallback_rated_load_current, dropout_current_ma, dropout_temperature, dropout_voltage_applies,
    quantity_in, rated_load_current,
)
from .eprj3_parser import _parse_cap_nominal_uf, installed_rail_caps, primary_topology_errors
from .models import (
    CheckItemResult, DeviceSpecSheet, EngineerAttestation, EvidenceRef, OperatingCondition, RefdesContext,
    RefdesSignOffResult, SignOffStatus, SpecValueType, normalize_refdes_contexts,
)
from .part_catalog import DEFAULT_MLCC_CATALOG, estimate_mlcc_effective_uf, lookup_mlcc_catalog_entry, unresolved_cap_values

_MIN = SpecValueType.GUARANTEED_MIN
_MAX = SpecValueType.GUARANTEED_MAX
_NOM = SpecValueType.NOMINAL
_TYP = SpecValueType.TYPICAL
_RANGE = SpecValueType.RANGE
_REC = re.compile(r"recommended operating|operating (?:conditions|ratings|range)|推荐工作|建议工作", re.I)
_VIN_REC = re.compile(_REC.pattern + r"|\boperating voltage range\b", re.I)
_ABS = re.compile(r"absolute max|绝对最大", re.I)


def _difference(a: float, b: float) -> float:
    # Adjacent decimal limits and exact equality must survive unit conversion.
    return float(Decimal(str(a)) - Decimal(str(b)))


def _signed(value: float) -> str:
    integer, _, fraction = format(Decimal(str(value)), "+f").partition(".")
    return integer + "." + fraction.rstrip("0").ljust(2, "0")


@dataclass
class _Check:
    check_id: str
    title: str
    unit: str | None = None
    evidence: list[EvidenceRef] = field(default_factory=list)
    gaps: dict[str, str] = field(default_factory=dict)
    failures: list[str] = field(default_factory=list)
    formulas: list[str] = field(default_factory=list)
    margins: list[float] = field(default_factory=list)

    def cite(self, ref):
        if ref not in self.evidence:
            self.evidence.append(ref)

    def board(self, condition, key, *, nonnegative=False):
        value = getattr(condition, key)
        if value is None or not math.isfinite(value) or (nonnegative and value < 0):
            self.gaps["condition." + key] = f"需提供有效工况 {key}"
            return None
        return value

    def spec(self, sheet, role, key, kind, unit, *, section=None, allow_typ=False):
        p = sheet.params.get(key)
        gap = f"{role}.{key}"
        if not p or key in sheet.missing_fields:
            self.gaps[gap] = f"缺少 {sheet.part_number} 的 {key}"
            return None
        ev = p.evidence
        self.cite(ev)
        manual = isinstance(ev, EngineerAttestation)
        if (p.name != key or not ev.quote.strip() or ev.part_number.upper() != sheet.part_number.upper()
                or not manual and (ev.page < 1 or not ev.section.strip() or not ev.datasheet_file.strip()
                                   or not ev.doc_revision or sheet.doc_revision and sheet.doc_revision != ev.doc_revision)):
            self.gaps[gap] = f"{key} 缺少匹配该料号及版本的原句、页码或章节"
            return None
        location = ev.section + " " + (ev.table_or_clause or "")
        if key == "iout_max" and _CURRENT_EXCLUSIONS.search(" ".join((ev.section, ev.quote, p.condition or ""))):
            self.gaps[gap] = "电流引文含峰值、典型值或保护条件，不能证明持续负载能力"
            return None
        if not manual and ((section and not section.search(location))
                           or (key not in ("vin_abs_max", "rtheta_ja") and _ABS.search(location))):
            self.gaps[gap] = f"{key} 的引文未来自对应额定值表（{ev.section}）"
            return None
        if p.value_type == _TYP and allow_typ:
            value = p.value
        elif kind == _NOM and p.value_type == _NOM:
            value = p.value
        elif kind in (_MIN, _MAX) and p.value_type in (kind, _RANGE):
            bound = p.min_value if kind == _MIN else p.max_value
            if p.value_type == _RANGE:
                value = bound
            else:
                if bound is not None and p.value is not None and bound != p.value:
                    self.gaps[gap] = f"{key} 的数值与所声明的保证边界冲突"
                    return None
                value = bound if bound is not None else p.value
        else:
            self.gaps[gap] = f"{key} 需要 {kind.value} 边界，实际为 {p.value_type.value}"
            return None
        converted = quantity_in(value, p.unit, unit)
        if (converted is None or (unit in ("mA", "uF") or key == "dropout_v") and converted < 0
                or key == "rtheta_ja" and converted <= 0):
            self.gaps[gap] = f"{key} 缺少可换算至 {unit} 的有限数值"
            return None
        return converted

    def compare(self, upper, lower, expression, failure, *, strict=False):
        if upper is None or lower is None:
            return
        margin = _difference(upper, lower)
        self.margins.append(margin)
        self.formulas.append(f"{expression} = {upper:g} - {lower:g} = {_signed(margin)} {self.unit}")
        if margin < 0 or strict and margin == 0:
            self.failures.append(failure)

    def result(self, passed):
        status = SignOffStatus.PASS
        if self.failures:
            status = SignOffStatus.REJECT
        elif self.gaps:
            status = SignOffStatus.MANUAL_REVIEW
        return CheckItemResult(
            check_id=self.check_id, title=self.title, status=status,
            margin=min(self.margins, default=None), unit=self.unit, formula="；".join(self.formulas),
            reason="。".join([*self.failures, *self.gaps.values()]) or passed,
            evidence=self.evidence, missing_evidence=list(self.gaps),
        )


def _pin_name(name):
    name = name.strip().upper()
    return {
        "VIN": "IN", "VOUT": "OUT", "ENABLE": "EN", "CE": "EN",
        "GROUND": "GND", "VSS": "GND", "N/C": "NC", "DNC": "NC",
    }.get(name, name)


def _pinout(original, candidate):
    c = _Check("pinout_package", "封装与逐引脚功能")
    maps = []
    incomplete = False
    for role, sheet in (("original", original), ("candidate", candidate)):
        for key in ("package_pin_count", "pinout"):
            if key in sheet.params:
                c.cite(sheet.params[key].evidence)
        if not sheet.package or "package" in sheet.missing_fields:
            c.gaps[role + ".package"] = f"缺少 {sheet.part_number} 的封装"
        pins = {k.strip().upper(): _pin_name(v) for k, v in sheet.pinout.items()}
        count = sheet.params.get("package_pin_count")
        if (not pins or "pinout" in sheet.missing_fields or any(not v for v in pins.values())
                or count and count.value is not None and len(pins) < count.value):
            c.gaps[role + ".pinout"] = f"缺少 {sheet.part_number} 的完整引脚定义"
            incomplete = True
        maps.append(pins)
    if original.package and candidate.package:
        def normalized(pkg):
            compact = re.sub(r"[\s_-]+", "", pkg.upper())
            # 仅对明确无散热焊盘的标准 JEDEC SOT-23-5 / SOT25 同义封装做等价归并；
            # 保留 (DYD)/EP/THIN/WSON/X2SON/SC70 等不同机械焊盘后缀严禁混同
            if compact in ("SOT235", "SOT25", "SOT235(DBV)", "SOT235(M5G)", "SOT25(DBV)"):
                return "SOT235"
            return compact
        c.formulas.append(f"{original.package} / {candidate.package}")
        if normalized(original.package) != normalized(candidate.package):
            c.failures.append(f"封装不兼容（{original.package} → {candidate.package}）")
    a, b = maps
    for pin in sorted(a.keys() | b.keys()):
        left, right = a.get(pin), b.get(pin)
        c.formulas.append(f"pin {pin}: {left or '?'} → {right or '?'}")
        if (left and right and left != right) or (not incomplete and (pin not in a or pin not in b)):
            c.failures.append(f"引脚 {pin} 功能不兼容（{left or '无'} → {right or '无'}）")
    return c.result("封装及每个引脚的功能一致")


def _vout(original, candidate, condition):
    c = _Check("vout_nom", "固定输出电压", "V")
    old = c.spec(original, "original", "vout_nom", _NOM, "V")
    new = c.spec(candidate, "candidate", "vout_nom", _NOM, "V")
    expected = c.board(condition, "vout_expected_v")
    for value, ref in ((old, "原器件"), (expected, "位号期望")):
        if new is not None and value is not None:
            c.formulas.append(f"VOUT(candidate) = {new:g} V, VOUT({ref}) = {value:g} V")
            c.margins.append(0.0 - abs(_difference(new, value)))
            if new != value:
                c.failures.append(f"候选固定输出 {new:g} V 与{ref} {value:g} V 不一致")
    return c.result("候选固定输出与原件及位号期望一致")


def _operating_limit(candidate, condition, key, board_key, title, unit, upper):
    c = _Check(key, title, unit)
    section = _VIN_REC if key in ("vin_rec_min", "vin_rec_max") else _REC
    kind = _MAX if upper else _MIN
    p = candidate.params.get(key)
    if key == "iout_max" and p and p.value_type in (_MIN, _NOM):
        # A minimum guaranteed continuous capability bounds the allowed board load.
        # A current explicitly printed as the regulator rating has the same use.
        printed = rated_load_current(p.evidence.quote)
        if not printed:
            printed = _fallback_rated_load_current(p.evidence.quote)
        current = quantity_in(p.value if p.value is not None else p.min_value, p.unit, unit)
        if printed and (current, p.value_type) == printed[:2]:
            kind, section = p.value_type, None
    rating = c.spec(candidate, "candidate", key, kind, unit, section=section)
    board = c.board(condition, board_key, nonnegative=unit == "mA")
    if upper:
        c.compare(rating, board, key + " - " + board_key, f"{board_key} 超出推荐工作上限")
    else:
        c.compare(board, rating, board_key + " - " + key, f"{board_key} 低于推荐工作下限")
    if key == "vin_rec_max" and board is not None:
        if c.failures or rating is None:
            absolute = c.spec(candidate, "candidate", "vin_abs_max", _MAX, "V", section=_ABS)
            if absolute is not None:
                if board > absolute:
                    c.compare(absolute, board, "vin_abs_max - " + board_key,
                              f"最高输入 {board:g} V 超出绝对最大值 {absolute} V")
                elif rating is not None:
                    c.failures.append(f"虽未超绝对最大值，但已违反推荐工作上限（绝对最大值 {absolute} V，推荐上限 {rating:g} V）")
        else:
            probe = _Check("vin_abs_max", title, "V")
            absolute = probe.spec(candidate, "candidate", "vin_abs_max", _MAX, "V", section=_ABS)
            if absolute is not None and board > absolute:
                for ev in probe.evidence:
                    c.cite(ev)
                c.compare(absolute, board, "vin_abs_max - " + board_key,
                          f"最高输入 {board:g} V 超出绝对最大值 {absolute} V")
    return c.result("位号工况满足推荐工作边界")


def _dropout(candidate, condition):
    c = _Check("dropout", "负载及输出电压对应的压差", "V")
    vin = c.board(condition, "vin_min_v")
    vout = c.board(condition, "vout_expected_v")
    load = c.board(condition, "iout_max_ma", nonnegative=True)
    drop = c.spec(candidate, "candidate", "dropout_v", _MAX, "V", allow_typ=True)
    if drop is None:
        return c.result("")
    p = candidate.params["dropout_v"]
    test = p.condition or ""
    test_load = dropout_current_ma(test)
    if p.value_type == _TYP:
        c.gaps["candidate.dropout_v.guaranteed_max"] = "手册仅给出典型压差，缺少保证最大值"
    if test_load is None:
        c.gaps["candidate.dropout_v.test_current"] = "缺少手册压差对应的测试电流"
    elif load is not None and load > test_load:
        c.gaps["candidate.dropout_v.test_current"] = f"手册测试电流 {test_load:g} mA 低于板上 {load:g} mA"
    if vout is not None and dropout_voltage_applies(test, vout) is not True:
        c.gaps["candidate.dropout_v.test_voltage"] = f"压差测试条件未覆盖位号期望输出 {vout:g} V"
    if re.search(r"\bT_?[JA]\b", test, re.I):
        limits = dropout_temperature(test)
        tj_min = c.spec(candidate, "candidate", "tj_min", _MIN, "°C", section=_REC)
        tj_max = c.spec(candidate, "candidate", "tj_max", _MAX, "°C", section=_REC)
        ambient = condition.ambient_temp_max_c
        if (not limits or (tj_min is not None and limits[0] > tj_min)
                or (tj_max is not None and limits[1] < tj_max)
                or (ambient is not None and not limits[0] <= ambient <= limits[1])):
            c.gaps["candidate.dropout_v.test_temperature"] = "压差温度条件未覆盖推荐结温范围，需补充板上结温证据"
    if test:
        c.formulas.append(test)
    if vin is not None and vout is not None:
        headroom = _difference(vin, vout)
        c.formulas.append(f"VIN_min - VOUT_expected = {vin:g} - {vout:g} = {headroom:g} V")
        if not c.gaps:
            c.compare(headroom, drop, "可用压差 - VDO_max", "最低输入时可用压差小于手册保证上界")
    return c.result("最低输入时的压差裕量满足相应负载、电压及手册保证值")


def _active_caps_on_rail(
    caps: list[dict],
    rail_net: str,
    gnd_net: str,
) -> tuple[list[dict], list[dict]]:
    """按严格 SCH/PCB 一致性筛选挂载在 (rail_net, gnd_net) 上的入 BOM 电容，并分离网络冲突电容。"""
    rail_cf = rail_net.strip().casefold()
    gnd_cf = gnd_net.strip().casefold()
    valid: list[dict] = []
    conflicts: list[dict] = []
    for cap in caps or []:
        if cap.get("add_into_bom", True) is False:
            continue
        shared = cap.get("shared_nets") or []
        all_nets = cap.get("other_nets") or []
        sch_nets = cap.get("sch_nets") if "sch_nets" in cap else all_nets
        pcb_nets = cap.get("pcb_nets") or []
        touches_rail = any(str(n).strip().casefold() == rail_cf for n in (*shared, *sch_nets, *pcb_nets))
        if not touches_rail:
            continue
        if cap.get("net_conflict", False):
            conflicts.append(cap)
            continue
        sch_ok = (
            not sch_nets
            or (
                any(str(n).strip().casefold() == rail_cf for n in sch_nets)
                and any(str(n).strip().casefold() == gnd_cf for n in sch_nets)
            )
        )
        pcb_ok = (
            not pcb_nets
            or (
                any(str(n).strip().casefold() == rail_cf for n in pcb_nets)
                and any(str(n).strip().casefold() == gnd_cf for n in pcb_nets)
            )
        )
        if (sch_nets or pcb_nets) and sch_ok and pcb_ok:
            valid.append(cap)
    return valid, conflicts


def _enable(candidate, condition):
    c = _Check("en_threshold", "使能高低电平", "V")
    if not candidate.pinout or "pinout" in candidate.missing_fields:
        c.gaps["candidate.pinout"] = "引脚资料不足以确认 EN 功能"
    elif not any(_pin_name(n) == "EN" for n in candidate.pinout.values()):
        if any(re.search(r"(?:^|[/~_])(?:N?EN(?:ABLE|B)?|CE|SHDN|SHUTDOWN|ON/?OFF|STBY|RUN)(?:$|[/#_])",
                         n.upper()) for n in candidate.pinout.values()):
            c.gaps["candidate.en_polarity"] = "需确认使能引脚的极性与逻辑阈值"
        return c.result("候选引脚表中没有使能控制脚")
    high = c.board(condition, "en_high_min_v")
    low = c.board(condition, "en_low_max_v")
    high_max = None
    if condition.en_high_max_v is not None:
        if not math.isfinite(condition.en_high_max_v):
            c.gaps["condition.en_high_max_v"] = "工况 en_high_max_v 不是有效有限数值"
        else:
            high_max = float(condition.en_high_max_v)
    low_min = None
    if condition.en_low_min_v is not None:
        if not math.isfinite(condition.en_low_min_v):
            c.gaps["condition.en_low_min_v"] = "工况 en_low_min_v 不是有效有限数值"
        else:
            low_min = float(condition.en_low_min_v)
    if high is not None and high_max is not None and high > high_max:
        c.failures.append(f"EN 高电平范围无效：en_high_min_v ({high:g} V) > en_high_max_v ({high_max:g} V)")
    if low_min is not None and low is not None and low_min > low:
        c.failures.append(f"EN 低电平范围无效：en_low_min_v ({low_min:g} V) > en_low_max_v ({low:g} V)")

    vih = c.spec(candidate, "candidate", "ven_ih_min", _MIN, "V")
    vil = c.spec(candidate, "candidate", "ven_il_max", _MAX, "V")
    c.compare(high, vih, "EN_high_min - VIH_min", "使能驱动高电平不足")
    c.compare(vil, low, "VIL_max - EN_low_max", "使能驱动低电平过高")

    # 核验 EN 高电平（含可选 en_high_max_v）不超过推荐上限与绝对最大额定值
    high_vals = [v for v in (high, high_max) if v is not None]
    if high_vals:
        eff_high = max(high_vals)
        high_lbl = "EN_high_max" if (high_max is not None and eff_high == high_max) else "EN_high_min"
        ven_abs_p = candidate.params.get("ven_abs_max")
        ven_rec_p = candidate.params.get("ven_rec_max")
        ven_abs = (
            quantity_in(ven_abs_p.max_value if ven_abs_p.max_value is not None else ven_abs_p.value, ven_abs_p.unit, "V")
            if ven_abs_p and "ven_abs_max" not in candidate.missing_fields else None
        )
        ven_rec = (
            quantity_in(ven_rec_p.max_value if ven_rec_p.max_value is not None else ven_rec_p.value, ven_rec_p.unit, "V")
            if ven_rec_p and "ven_rec_max" not in candidate.missing_fields else None
        )
        if ven_abs is not None and eff_high > ven_abs:
            c.cite(ven_abs_p.evidence)
            c.compare(ven_abs, eff_high, f"VEN_abs_max - {high_lbl}", f"使能高电平 {eff_high:g} V 超出绝对最大额定值 {ven_abs:g} V")
        elif ven_rec is not None and eff_high > ven_rec:
            c.cite(ven_rec_p.evidence)
            c.compare(ven_rec, eff_high, f"VEN_rec_max - {high_lbl}", f"使能高电平 {eff_high:g} V 超出推荐工作上限 {ven_rec:g} V")
            if ven_abs is not None:
                c.cite(ven_abs_p.evidence)
                c.failures.append(f"虽未超 EN 绝对最大值（{ven_abs:g} V），但已违反推荐工作上限（{ven_rec:g} V）")
        elif ven_rec is None and ven_abs is None:
            vin_abs_p = candidate.params.get("vin_abs_max")
            vin_abs = (
                quantity_in(vin_abs_p.max_value if vin_abs_p.max_value is not None else vin_abs_p.value, vin_abs_p.unit, "V")
                if vin_abs_p and "vin_abs_max" not in candidate.missing_fields else None
            )
            if vin_abs is not None and eff_high > vin_abs:
                c.cite(vin_abs_p.evidence)
                c.compare(vin_abs, eff_high, f"VIN_abs_max - {high_lbl}", f"使能高电平 {eff_high:g} V 超出输入绝对最大额定值 {vin_abs:g} V")

    # 核验 EN 低电平（含可选 en_low_min_v）不低于推荐下限与绝对最小额定值（拦截负压越限如 -0.31V/-1.0V）
    low_vals = [v for v in (low, low_min) if v is not None]
    if low_vals:
        eff_low = min(low_vals)
        low_lbl = "EN_low_min" if (low_min is not None and eff_low == low_min) else "EN_low_max"
        ven_abs_min_p = candidate.params.get("ven_abs_min")
        ven_rec_min_p = candidate.params.get("ven_rec_min")
        ven_abs_min = (
            quantity_in(ven_abs_min_p.min_value if ven_abs_min_p.min_value is not None else ven_abs_min_p.value, ven_abs_min_p.unit, "V")
            if ven_abs_min_p and "ven_abs_min" not in candidate.missing_fields else None
        )
        ven_rec_min = (
            quantity_in(ven_rec_min_p.min_value if ven_rec_min_p.min_value is not None else ven_rec_min_p.value, ven_rec_min_p.unit, "V")
            if ven_rec_min_p and "ven_rec_min" not in candidate.missing_fields else None
        )
        if ven_abs_min is not None and eff_low < ven_abs_min:
            c.cite(ven_abs_min_p.evidence)
            c.compare(eff_low, ven_abs_min, f"{low_lbl} - VEN_abs_min", f"使能低电平 {eff_low:g} V 低于绝对最小额定值 {ven_abs_min:g} V")
        elif ven_rec_min is not None and eff_low < ven_rec_min:
            c.cite(ven_rec_min_p.evidence)
            c.compare(eff_low, ven_rec_min, f"{low_lbl} - VEN_rec_min", f"使能低电平 {eff_low:g} V 低于推荐工作下限 {ven_rec_min:g} V")
            if ven_abs_min is not None:
                c.cite(ven_abs_min_p.evidence)
                c.failures.append(f"虽未超 EN 绝对最小额定值（{ven_abs_min:g} V），但已低于推荐工作下限（{ven_rec_min:g} V）")
        elif ven_abs_min is None and ven_rec_min is None and eff_low < 0.0:
            c.compare(eff_low, 0.0, f"{low_lbl} - 0", f"使能低电平 {eff_low:g} V 为负压，但手册未提供允许负压驱动的额定证据")

    return c.result("使能高、低两种驱动电平均满足手册阈值")


def output_cap_limit_uf(candidate: DeviceSpecSheet) -> Optional[float]:
    p = candidate.params.get("cout_max_uf")
    if p is None or "cout_max_uf" in candidate.missing_fields:
        return None
    return quantity_in(p.max_value if p.max_value is not None else p.value, p.unit, "uF")


def installed_nominal_uf(caps: list[dict]) -> float:
    """未知容值单独报缺证，已知部分自身越限时仍须拒绝。"""
    return math.fsum(v for cap in caps if (v := _parse_cap_nominal_uf(cap)) is not None)


def _capacitor(candidate, condition, context=None):
    c = _Check("cout_stability", "输出电容稳定性下限", "uF")
    effective = c.board(condition, "cout_effective_uf", nonnegative=True)
    minimum = c.spec(candidate, "candidate", "cout_min_uf", _MIN, "uF")
    p = candidate.params.get("cout_min_uf")
    basis = (p.condition or "").lower() if p else ""
    if p and not re.search(r"effective|nominal|nameplate|有效|标称", basis):
        basis = p.evidence.quote.lower()
    if minimum is not None:
        if "effective" in basis or "有效" in basis:
            strict = bool(re.search(r">(?!=)|greater than(?! or equal)|(?<!不)大于(?!等于)", basis))
            c.compare(effective, minimum, "COUT_effective - COUT_min", "有效输出电容未满足稳定性下限", strict=strict)
        else:
            strict = False
            c.gaps["candidate.cout_min_uf.effective"] = "缺少说明有效电容量下限的手册证据"
    else:
        strict = False
    cout_nom_min = None
    cout_nom_min_p = candidate.params.get("cout_nominal_min_uf")
    if cout_nom_min_p is not None and "cout_nominal_min_uf" not in candidate.missing_fields:
        cout_nom_min = quantity_in(
            cout_nom_min_p.min_value if cout_nom_min_p.min_value is not None else cout_nom_min_p.value,
            cout_nom_min_p.unit,
            "uF",
        )
    if condition.cout_nominal_uf is not None:
        nominal = c.board(condition, "cout_nominal_uf", nonnegative=True)
        if "cout_nominal_min_uf" in candidate.params:
            nameplate = c.spec(candidate, "candidate", "cout_nominal_min_uf", _MIN, "uF")
            c.compare(nominal, nameplate, "COUT_nominal - COUT_nominal_min", "标称输出电容低于推荐表下限")
        if effective is None:
            c.gaps["condition.cout_effective_uf"] = "仅有标称电容量，需提供偏压、温度和容差降额后的有效值"
    # 核验输出电容不超过手册推荐上限 cout_max_uf（如 TLV755P/TPS7A20 上限 200 uF）
    cout_max_p = candidate.params.get("cout_max_uf")
    cout_max = output_cap_limit_uf(candidate)
    if cout_max is not None:
        if condition.cout_nominal_uf is not None and condition.cout_nominal_uf > cout_max:
            c.cite(cout_max_p.evidence)
            c.compare(cout_max, condition.cout_nominal_uf, "COUT_max - COUT_nominal", f"标称输出电容 {condition.cout_nominal_uf:g} uF 超出手册推荐上限 {cout_max:g} uF")
        if effective is not None and effective > cout_max:
            c.cite(cout_max_p.evidence)
            c.compare(cout_max, effective, "COUT_max - COUT_effective", f"有效输出电容 {effective:g} uF 超出手册推荐上限 {cout_max:g} uF")

    has_real_board_topology = bool(context and context.refdes.strip() == condition.refdes.strip() and context.has_board_topology)
    if has_real_board_topology:
        for cap in installed_rail_caps(context):
            for key in unresolved_cap_values(cap):
                c.gaps[f"board.{cap['refdes']}.{key}"] = f"支路电容 {cap['refdes']} {key} 无法确认，需人工核实"
    if has_real_board_topology and not (context.supply_net and context.output_net and context.gnd_net):
        c.failures.append("实板输入、输出或回流地网缺失，无法核实外围电容")

    # 当关联真实工程位号拓扑时，同步核验实板输出电容（防止 C2 设为 DNP 或改为 100nF 时仍被旧工况误放行）
    if (
        has_real_board_topology
        and context.output_net
        and context.gnd_net
        and (minimum is not None or cout_nom_min is not None or cout_max is not None)
    ):
        out_caps, out_conflicts = _active_caps_on_rail(
            context.associated_caps or [], context.output_net, context.gnd_net,
        )
        if out_conflicts:
            c.failures.append(
                f"输出侧电容 {[cap['refdes'] for cap in out_conflicts]} 存在原理图与 PCB 网络冲突，无法确认有效回流，禁止放行"
            )
        elif not out_caps:
            if p is not None:
                c.cite(p.evidence)
            elif cout_nom_min_p is not None:
                c.cite(cout_nom_min_p.evidence)
            req_out_ref = cout_nom_min if cout_nom_min is not None else minimum
            c.compare(
                0.0,
                req_out_ref,
                "COUT_board - COUT_min",
                f"输出轨 {context.output_net} 未检测到回流至同地网 {context.gnd_net} 且入 BOM 的有效输出电容（可能已设为 DNP 或接至异地网）",
            )
        else:
            out_nom_total = installed_nominal_uf(out_caps)
            if cout_max is not None and out_nom_total > cout_max:
                c.cite(cout_max_p.evidence)
                c.compare(cout_max, out_nom_total, "COUT_max - COUT_board_nom",
                          f"实装输出电容标称合计 {out_nom_total:g} uF 超出手册推荐上限 {cout_max:g} uF")
            out_vals = [_parse_cap_nominal_uf(cap) for cap in out_caps]
            if any(v is None for v in out_vals):
                unk = [cap.get("refdes", "?") for cap, v in zip(out_caps, out_vals) if v is None]
                c.gaps["board.output_caps.value"] = f"板上输出电容 {unk} 标称容值无法解析，需人工核实"
            else:
                if cout_nom_min is not None and out_nom_total < cout_nom_min - 1e-9:
                    if cout_nom_min_p is not None:
                        c.cite(cout_nom_min_p.evidence)
                    c.compare(
                        out_nom_total,
                        cout_nom_min,
                        "COUT_board_nom - COUT_nominal_min",
                        f"板上实装输出电容标称合计仅 {out_nom_total:g} uF，低于手册推荐下限 {cout_nom_min:g} uF（以实板为准，覆盖旧工况声明）",
                    )
                if minimum is not None and (
                    (strict and out_nom_total <= minimum + 1e-12)
                    or (not strict and out_nom_total < minimum - 1e-12)
                ):
                    if p is not None:
                        c.cite(p.evidence)
                    c.compare(
                        out_nom_total,
                        minimum,
                        "COUT_board_nom - COUT_min",
                        f"板上实装输出电容标称合计仅 {out_nom_total:g} uF，物理上无法满足有效容值下限 {'>' if strict else '≥'} {minimum:g} uF",
                        strict=strict,
                    )
                if minimum is not None and condition.vout_expected_v is not None:
                    out_effs: list[float] = []
                    all_out_matched = True
                    out_over_v = False
                    for cap in out_caps:
                        if cap.get("effective_uf") is not None:
                            out_effs.append(float(cap["effective_uf"]))
                            continue
                        entry = lookup_mlcc_catalog_entry(cap, DEFAULT_MLCC_CATALOG)
                        if entry is None:
                            all_out_matched = False
                            break
                        eff_val = estimate_mlcc_effective_uf(entry, float(condition.vout_expected_v))
                        if eff_val is None:
                            out_over_v = True
                            c.failures.append(
                                f"板上输出电容 {cap.get('refdes', '?')} ({entry['part_number']}) 在 {condition.vout_expected_v:g} V 下超出耐压折减上限"
                            )
                            break
                        out_effs.append(eff_val)
                    if all_out_matched and not out_over_v and out_effs:
                        out_eff_total = round(sum(out_effs), 4)
                        if (strict and out_eff_total <= minimum) or (not strict and out_eff_total < minimum):
                            if p is not None:
                                c.cite(p.evidence)
                            c.compare(
                                out_eff_total,
                                minimum,
                                "COUT_board_eff - COUT_min",
                                f"板上实装输出电容在 {condition.vout_expected_v:g} V 偏压下参考有效容值合计仅 {out_eff_total:g} uF，"
                                f"不满足手册下限 {'>' if strict else '≥'} {minimum:g} uF",
                                strict=strict,
                            )

    # 当关联真实工程位号拓扑时，同步核验输入侧去耦电容标称、EIA 码、回流地网及偏压有效容值
    cin_min_p = candidate.params.get("cin_min_uf")
    cin_eff_p = candidate.params.get("cin_eff_min_uf")
    cin_min = (
        quantity_in(
            cin_min_p.min_value if cin_min_p.min_value is not None else cin_min_p.value,
            cin_min_p.unit,
            "uF",
        )
        if cin_min_p is not None and "cin_min_uf" not in candidate.missing_fields
        else None
    )
    cin_eff_min = (
        quantity_in(
            cin_eff_p.min_value if cin_eff_p.min_value is not None else cin_eff_p.value,
            cin_eff_p.unit,
            "uF",
        )
        if cin_eff_p is not None and "cin_eff_min_uf" not in candidate.missing_fields
        else None
    )
    cin_eff_basis = (
        ((cin_eff_p.condition or "") + " " + (cin_eff_p.evidence.quote if cin_eff_p.evidence else "")).lower()
        if cin_eff_p is not None else ""
    )
    cin_strict_eff = bool(re.search(r">(?!=)|greater than(?! or equal)|(?<!不)大于(?!等于)", cin_eff_basis))

    if (
        has_real_board_topology
        and context.supply_net
        and context.gnd_net
        and (cin_min is not None or cin_eff_min is not None)
    ):
        in_caps, in_conflicts = _active_caps_on_rail(
            context.associated_caps or [], context.supply_net, context.gnd_net,
        )
        if in_conflicts:
            c.failures.append(
                f"输入侧电容 {[cap['refdes'] for cap in in_conflicts]} 存在原理图与 PCB 网络冲突，无法确认有效回流，禁止放行"
            )
        elif not in_caps:
            if cin_min_p is not None:
                c.cite(cin_min_p.evidence)
            elif cin_eff_p is not None:
                c.cite(cin_eff_p.evidence)
            req_in_ref = cin_min if cin_min is not None else cin_eff_min
            c.compare(
                0.0,
                req_in_ref,
                "CIN_board - CIN_min",
                f"输入轨 {context.supply_net} 未检测到回流至同地网 {context.gnd_net} 且入 BOM 的输入去耦电容，低于手册下限 CIN ≥ {req_in_ref:g} uF",
            )
        else:
            vals = [_parse_cap_nominal_uf(cap) for cap in in_caps]
            if any(v is None for v in vals):
                unk = [cap.get("refdes", "?") for cap, v in zip(in_caps, vals) if v is None]
                c.gaps["board.input_caps.value"] = f"板上输入电容 {unk} 标称容值无法解析，需人工核实"
            else:
                in_total = round(sum(float(v) for v in vals), 6)
                if cin_min is not None and in_total < cin_min - 1e-9:
                    if cin_min_p is not None:
                        c.cite(cin_min_p.evidence)
                    c.compare(
                        in_total,
                        cin_min,
                        "CIN_board - CIN_min",
                        f"板上输入去耦电容标称合计 {in_total:g} uF，低于手册推荐下限 CIN ≥ {cin_min:g} uF",
                    )
                if cin_eff_min is not None and (
                    (cin_strict_eff and in_total <= cin_eff_min + 1e-12)
                    or (not cin_strict_eff and in_total < cin_eff_min - 1e-12)
                ):
                    if cin_eff_p is not None:
                        c.cite(cin_eff_p.evidence)
                    c.compare(
                        in_total,
                        cin_eff_min,
                        "CIN_board_nom - CIN_eff_min",
                        f"板上输入去耦电容标称合计 {in_total:g} uF，无法满足手册有效容值下限 {'>' if cin_strict_eff else '≥'} {cin_eff_min:g} uF",
                        strict=cin_strict_eff,
                    )
                if cin_eff_min is not None:
                    vin_bias = condition.vin_max_v if condition.vin_max_v is not None else condition.vin_min_v
                    if vin_bias is None:
                        c.gaps["board.input_caps.vin_bias"] = "缺少输入工作电压，无法核算实装输入电容的直流偏压有效容值"
                    else:
                        in_effs: list[float] = []
                        unverified_in_refs: list[str] = []
                        in_over_v = False
                        for cap in in_caps:
                            if cap.get("effective_uf") is not None:
                                in_effs.append(float(cap["effective_uf"]))
                                continue
                            entry = lookup_mlcc_catalog_entry(cap, DEFAULT_MLCC_CATALOG)
                            if entry is None:
                                unverified_in_refs.append(str(cap.get("refdes", "?")))
                                continue
                            eff_val = estimate_mlcc_effective_uf(entry, float(vin_bias))
                            if eff_val is None:
                                in_over_v = True
                                c.failures.append(
                                    f"板上实装输入电容 {cap.get('refdes', '?')} ({entry['part_number']}) 在 {vin_bias:g} V 偏压下超出额定耐压折减上限"
                                )
                                break
                            in_effs.append(eff_val)
                        if not in_over_v:
                            if not unverified_in_refs and in_effs:
                                in_eff_total = round(sum(in_effs), 4)
                                if (cin_strict_eff and in_eff_total <= cin_eff_min) or (
                                    not cin_strict_eff and in_eff_total < cin_eff_min
                                ):
                                    if cin_eff_p is not None:
                                        c.cite(cin_eff_p.evidence)
                                    c.compare(
                                        in_eff_total,
                                        cin_eff_min,
                                        "CIN_eff_board - CIN_eff_min",
                                        f"板上实装输入电容在 {vin_bias:g} V 直流偏压下参考有效容值仅 {in_eff_total:g} uF，"
                                        f"低于手册有效下限 {'>' if cin_strict_eff else '≥'} {cin_eff_min:g} uF",
                                        strict=cin_strict_eff,
                                    )
                            elif unverified_in_refs and not c.failures:
                                c.gaps["board.input_caps.effective_uf"] = (
                                    f"板上输入电容 {unverified_in_refs} 未命中偏压参考目录且缺少有效容值实测证据，"
                                    f"无法确认 {vin_bias:g} V 下是否满足 {'>' if cin_strict_eff else '≥'} {cin_eff_min:g} uF"
                                )
    return c.result("有效输出电容满足手册稳定性下限")


def _sources(original, candidate, condition, context):
    c = _Check("datasheet_evidence", "料号、额定值来源与工况一致性")
    for role, sheet in (("original", original), ("candidate", candidate)):
        for key in ("part_number", "doc_revision", "datasheet_file"):
            if not getattr(sheet, key) or key in sheet.missing_fields:
                c.gaps[f"{role}.{key}"] = f"需核实 {sheet.part_number} 的 {key}"
    c.spec(candidate, "candidate", "vin_abs_max", _MAX, "V", section=_ABS)
    c.spec(candidate, "candidate", "tj_min", _MIN, "°C", section=_REC)
    c.spec(candidate, "candidate", "tj_max", _MAX, "°C", section=_REC)
    if condition.vin_min_v is not None and condition.vin_max_v is not None and condition.vin_min_v > condition.vin_max_v:
        c.gaps["condition.vin_range"] = "位号输入下限高于输入上限，需核实工况"
    if context and context.refdes.strip() != condition.refdes.strip():
        c.gaps["context.refdes"] = "工程上下文与工况位号不一致"
    elif context and context.schematic_component is not None:
        errors = primary_topology_errors(context, "ldo", original.pinout, candidate.pinout,
                                         original_part=original.part_number, condition=condition)
        if errors:
            # 支路求解和齐套均把板级证据矛盾视为不可豁免、不可通过换料修复。
            c.check_id = "board_provenance"
            c.failures.extend(errors)
    return c.result("完整料号、手册版本、额定值来源及位号工况已核对")


def _thermal_tj(candidate, condition):
    c = _Check("thermal_tj", "稳态功耗与结温热裕量 (Tj)", "°C")
    vin = c.board(condition, "vin_max_v")
    vout = c.board(condition, "vout_expected_v")
    load = c.board(condition, "iout_max_ma", nonnegative=True)
    metric = candidate.params.get("rtheta_ja")
    kind = _NOM if metric and metric.value_type == _NOM else _MAX
    theta = c.spec(candidate, "candidate", "rtheta_ja", kind, "°C/W", allow_typ=True)
    ceiling = c.spec(candidate, "candidate", "tj_max", _MAX, "°C", section=_REC)
    ambient = c.board(condition, "ambient_temp_max_c")
    if None in (vin, vout, load, theta, ceiling):
        return c.result(""), None

    with localcontext() as ctx:
        ctx.prec = 64  # retain products of three decimal-valued measurements before comparison
        vin, vout, load, theta, ceiling = (Decimal(str(v)) for v in (vin, vout, load, theta, ceiling))
        power = max(Decimal(0), vin - vout) * (load / 1000)
        safe_ambient = math.floor((ceiling - power * theta) * 100) / 100
        c.formulas.append(f"Pd = max(0, {vin:g} - {vout:g}) × ({load:g} / 1000) = {power.normalize():f} W")
        c.formulas.append(f"Ta_max = Tj_max - Pd × RθJA = {ceiling:g} - {power.normalize():f} × {theta:g} ≈ {safe_ambient:.2f} °C")
        if ambient is None:
            return c.result(""), safe_ambient
        ambient = Decimal(str(ambient))
        junction = ambient + power * theta
        margin = ceiling - junction
        c.formulas.extend((
            f"Tj_est = {ambient:g} °C + {power.normalize():f} W × {theta:g} °C/W = {junction.normalize():f} °C",
            f"tj_max - Tj_est = {ceiling:g} - {junction.normalize():f} = {_signed(margin)} °C",
        ))
        c.margins.append(float(margin))
        if margin < 0:
            c.failures.append("稳态估算结温超过手册推荐工作结温上限")
    return c.result("稳态估算结温满足手册推荐工作结温上限"), safe_ambient


def evaluate_ldo_substitution(original: DeviceSpecSheet, candidate: DeviceSpecSheet,
                              condition: OperatingCondition, context: Optional[RefdesContext] = None,
                              *, require_thermal_check: bool = False
                              ) -> RefdesSignOffResult:
    """Evaluate independent constraints and retain all known violations and evidence gaps."""
    checks = [
        _pinout(original, candidate), _vout(original, candidate, condition),
        _operating_limit(candidate, condition, "vin_rec_max", "vin_max_v", "推荐输入电压上限", "V", True),
        _operating_limit(candidate, condition, "vin_rec_min", "vin_min_v", "推荐输入电压下限", "V", False),
        _operating_limit(candidate, condition, "iout_max", "iout_max_ma", "推荐输出电流上限", "mA", True),
        _dropout(candidate, condition), _enable(candidate, condition), _capacitor(candidate, condition, context),
        _sources(original, candidate, condition, context),
    ]
    thermal, safe_ambient = _thermal_tj(candidate, condition)
    thermal_evaluated = thermal.margin is not None
    warnings = []
    if condition.ambient_temp_max_c is None:
        detail = (f"按手册热阻反推最高允许环温仅 {safe_ambient:.2f} °C" if safe_ambient is not None
                  else "缺少反推允许环温所需的工况或手册参数")
        warnings.append(f"未填环境温度上限，仅完成 9 项电气初筛。{detail}，量产前必须补齐板级最高环温。")
    elif not thermal_evaluated:
        warnings.append(f"结温热裕量尚未验证。{thermal.reason}")
    if condition.ambient_temp_max_c is not None or require_thermal_check:
        checks.append(thermal)
    rejected = [c.check_id for c in checks if c.status == SignOffStatus.REJECT]
    review = [c.check_id for c in checks if c.status == SignOffStatus.MANUAL_REVIEW]
    status = SignOffStatus.REJECT if rejected else SignOffStatus.MANUAL_REVIEW if review else SignOffStatus.PASS
    notes = []
    if rejected:
        notes.append("越限或不兼容项 " + "、".join(rejected))
    if review:
        notes.append("待补证项 " + "、".join(review))
    ctx = context if context and context.refdes.strip() == condition.refdes.strip() else None
    return RefdesSignOffResult(
        refdes=condition.refdes, original_part=original.part_number, candidate_part=candidate.part_number,
        original_manufacturer=original.manufacturer, candidate_manufacturer=candidate.manufacturer,
        status=status, summary="。".join(notes) if notes else ("电气与结温核验通过" if thermal_evaluated else "9 项电气初筛通过，结温待核验"),
        thermal_evaluated=thermal_evaluated, max_safe_ambient_c=safe_ambient, warnings=warnings,
        signoff_scope="electrical_and_thermal" if thermal_evaluated else "electrical_only_thermal_unverified",
        checks=checks, condition=condition, supply_net=ctx.supply_net if ctx else None,
        board_pinout=original.pinout | candidate.pinout,
        board_cap_limits={key: param for key, param in candidate.params.items()
                          if key.startswith(("cin_", "cout_")) and key not in candidate.missing_fields},
        output_net=ctx.output_net if ctx else None, en_net=ctx.en_net if ctx else None,
        gnd_net=ctx.gnd_net if ctx else None,
        associated_caps=[str(cap["refdes"]) for cap in ctx.associated_caps if cap.get("refdes")] if ctx else [],
    )


def evaluate_multi_refdes(original: DeviceSpecSheet, candidate: DeviceSpecSheet,
                          conditions: list[OperatingCondition], contexts: Optional[dict[str, RefdesContext]] = None,
                          *, require_thermal_check: bool = False
                          ) -> list[RefdesSignOffResult]:
    """Evaluate in input order. Board conditions always belong to one reference designator."""
    by_ref = normalize_refdes_contexts(contexts)
    return [evaluate_ldo_substitution(original, candidate, c, by_ref.get(c.refdes.strip()),
                                      require_thermal_check=require_thermal_check) for c in conditions]

