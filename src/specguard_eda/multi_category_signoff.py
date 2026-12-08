"""多品类确定性三态签核引擎（MOSFET 功率开关 + 任意通用 IC 推荐边界核验）。

与 `signoff_engine.py`（固定输出 LDO 专用 9 项签核引擎）保持完全一致的三态契约与精度：
- `PASS`：全部已核约束定量满足保证边界；
- `REJECT`：任一约束越限或封装/引脚/极性不兼容（REJECT 优先于缺证）；
- `MANUAL_REVIEW`：缺少关键手册证据或缺少板卡工况，绝不静默放行。
"""
from __future__ import annotations

import math
import re
from decimal import Decimal
from typing import Optional

from specguard_eda.models import (
    CheckItemResult,
    DeviceSpecSheet,
    EvidenceRef,
    GenericOperatingCondition,
    MosfetOperatingCondition,
    OperatingCondition,
    RefdesContext,
    RefdesSignOffResult,
    SignOffStatus,
    SpecValueType,
)

_ABS_RE = re.compile(r"absolute\s+max|maximum\s+ratings|极限参数|绝对最大", re.I)


def _dec_diff(a: float, b: float) -> float:
    return float(Decimal(str(a)) - Decimal(str(b)))


def _fmt_signed(v: float) -> str:
    i, _, f = format(Decimal(str(v)), "+f").partition(".")
    return i + "." + f.rstrip("0").ljust(2, "0")


def _norm_pkg(pkg: str) -> str:
    return re.sub(r"[\s_-]+", "", pkg.upper())


def _norm_pin_fn(fn: str) -> str:
    s = fn.strip().upper()
    aliases = {
        "GATE": "G", "SOURCE": "S", "DRAIN": "D",
        "VIN": "IN", "VOUT": "OUT", "ENABLE": "EN", "GROUND": "GND", "VSS": "GND", "N/C": "NC",
    }
    return aliases.get(s, s)


def _check_package_and_pinout(original: DeviceSpecSheet, candidate: DeviceSpecSheet) -> CheckItemResult:
    gaps: list[str] = []
    failures: list[str] = []
    formulas: list[str] = []
    ev: list[EvidenceRef] = []

    for role, sheet in (("original", original), ("candidate", candidate)):
        for k in ("package_pin_count", "pinout"):
            if k in sheet.params and sheet.params[k].evidence not in ev:
                ev.append(sheet.params[k].evidence)
        if not sheet.package or "package" in sheet.missing_fields:
            gaps.append(f"{role}.package")
        if not sheet.pinout or "pinout" in sheet.missing_fields:
            gaps.append(f"{role}.pinout")

    if original.package and candidate.package:
        formulas.append(f"{original.package} / {candidate.package}")
        if _norm_pkg(original.package) != _norm_pkg(candidate.package):
            failures.append(f"封装不兼容（{original.package} → {candidate.package}）")

    a = {k.strip().upper(): _norm_pin_fn(v) for k, v in original.pinout.items()}
    b = {k.strip().upper(): _norm_pin_fn(v) for k, v in candidate.pinout.items()}
    if a and b:
        for pin in sorted(a.keys() | b.keys()):
            la, rb = a.get(pin), b.get(pin)
            formulas.append(f"pin {pin}: {la or '?'} → {rb or '?'}")
            if la != rb:
                failures.append(f"引脚 {pin} 功能不兼容（{la or '无'} → {rb or '无'}）")

    status = SignOffStatus.REJECT if failures else SignOffStatus.MANUAL_REVIEW if gaps else SignOffStatus.PASS
    reason = "。".join(failures) if failures else (f"缺少封装或引脚定义：{', '.join(gaps)}" if gaps else "封装与逐引脚功能一致")
    return CheckItemResult(
        check_id="pinout_package",
        title="封装与逐引脚功能",
        status=status,
        formula="；".join(formulas),
        reason=reason,
        evidence=ev,
        missing_evidence=gaps,
    )


def _get_spec_val(sheet: DeviceSpecSheet, key: str, *, forbid_abs: bool = False) -> tuple[Optional[float], Optional[EvidenceRef], Optional[str]]:
    p = sheet.params.get(key)
    if not p or key in sheet.missing_fields:
        return None, None, f"candidate.{key}"
    ev = p.evidence
    if forbid_abs and _ABS_RE.search(f"{ev.section} {ev.table_or_clause or ''}"):
        return None, ev, f"candidate.{key}.abs_max_forbidden"
    if p.value_type == SpecValueType.TYPICAL:
        return None, ev, f"candidate.{key}.typical_only"
    val = p.max_value if p.max_value is not None else (p.min_value if p.min_value is not None else p.value)
    if val is None or not math.isfinite(val):
        return None, ev, f"candidate.{key}"
    return float(val), ev, None


def evaluate_mosfet_substitution(
    original: DeviceSpecSheet,
    candidate: DeviceSpecSheet,
    condition: MosfetOperatingCondition,
    context: Optional[RefdesContext] = None,
) -> RefdesSignOffResult:
    """功率 MOSFET（N/P 沟道）逐位号确定性三态签核引擎（7 项独立约束）。"""
    checks: list[CheckItemResult] = []
    checks.append(_check_package_and_pinout(original, candidate))

    # 2. 沟道极性校验（N vs P 绝不可混替）
    orig_ch_p = original.params.get("channel")
    cand_ch_p = candidate.params.get("channel")
    ch_ev = [p.evidence for p in (orig_ch_p, cand_ch_p) if p]
    orig_ch = ("N" if orig_ch_p.value > 0 else "P") if (orig_ch_p and orig_ch_p.value is not None) else None
    cand_ch = ("N" if cand_ch_p.value > 0 else "P") if (cand_ch_p and cand_ch_p.value is not None) else None
    exp_ch = condition.channel.strip().upper() if condition.channel else orig_ch
    if not cand_ch or not exp_ch:
        checks.append(CheckItemResult(
            check_id="channel_polarity", title="MOSFET 沟道极性",
            status=SignOffStatus.MANUAL_REVIEW, reason="缺少原件或候选件沟道极性证据",
            evidence=ch_ev, missing_evidence=["candidate.channel" if not cand_ch else "condition.channel"],
        ))
    elif cand_ch != exp_ch:
        checks.append(CheckItemResult(
            check_id="channel_polarity", title="MOSFET 沟道极性",
            status=SignOffStatus.REJECT, formula=f"{exp_ch}-Channel → {cand_ch}-Channel",
            reason=f"沟道极性冲突（需要 {exp_ch}-Channel，候选为 {cand_ch}-Channel）",
            evidence=ch_ev,
        ))
    else:
        checks.append(CheckItemResult(
            check_id="channel_polarity", title="MOSFET 沟道极性",
            status=SignOffStatus.PASS, formula=f"{exp_ch}-Channel → {cand_ch}-Channel",
            reason="沟道极性一致", evidence=ch_ev,
        ))

    def _upper_check(cid: str, title: str, spec_key: str, board_val: Optional[float], board_name: str, unit: str) -> CheckItemResult:
        sval, sev, sgap = _get_spec_val(candidate, spec_key)
        gaps: list[str] = []
        if sgap:
            gaps.append(sgap)
        if board_val is None or not math.isfinite(board_val) or board_val < 0:
            gaps.append(f"condition.{board_name}")
        if gaps:
            return CheckItemResult(
                check_id=cid, title=title, status=SignOffStatus.MANUAL_REVIEW, unit=unit,
                reason=f"缺少核验所需证据: {', '.join(gaps)}", evidence=[sev] if sev else [], missing_evidence=gaps,
            )
        margin = _dec_diff(sval, board_val)
        formula = f"{spec_key} - {board_name} = {sval:g} - {board_val:g} = {_fmt_signed(margin)} {unit}"
        st = SignOffStatus.REJECT if margin < 0 else SignOffStatus.PASS
        reason = f"{board_name} ({board_val:g} {unit}) 超出候选额定上限 {sval:g} {unit}" if st == SignOffStatus.REJECT else "满足额定上限"
        return CheckItemResult(
            check_id=cid, title=title, status=st, margin=margin, unit=unit,
            formula=formula, reason=reason, evidence=[sev] if sev else [],
        )

    # 3. 漏源耐压 VDS_max
    checks.append(_upper_check("vds_max", "漏源耐压上限 (VDS)", "vds_max", condition.vds_max_v, "vds_max_v", "V"))
    # 4. 栅源耐压 VGS_max
    checks.append(_upper_check("vgs_max", "栅源驱动耐压上限 (VGS)", "vgs_max", condition.vgs_drive_max_v, "vgs_drive_max_v", "V"))
    # 5. 连续漏极电流 ID_max
    checks.append(_upper_check("id_max", "连续漏极电流上限 (ID)", "id_max", condition.id_max_a, "id_max_a", "A"))

    # 6. 栅极充分导通裕量（VGS_drive_min > VGS(th)_max）
    vth_val, vth_ev, vth_gap = _get_spec_val(candidate, "vgs_th_max")
    vdrv_min = condition.vgs_drive_min_v
    vth_gaps = ([vth_gap] if vth_gap else []) + (["condition.vgs_drive_min_v"] if vdrv_min is None else [])
    if vth_gaps:
        checks.append(CheckItemResult(
            check_id="vgs_th_turnon", title="栅极开启阈值裕量 (VGS_drive_min vs VGS(th)_max)",
            status=SignOffStatus.MANUAL_REVIEW, unit="V",
            reason=f"缺少栅极开启核验证据: {', '.join(vth_gaps)}",
            evidence=[vth_ev] if vth_ev else [], missing_evidence=vth_gaps,
        ))
    else:
        m_vth = _dec_diff(vdrv_min, vth_val)
        st = SignOffStatus.REJECT if m_vth <= 0 else SignOffStatus.PASS
        checks.append(CheckItemResult(
            check_id="vgs_th_turnon", title="栅极开启阈值裕量 (VGS_drive_min vs VGS(th)_max)",
            status=st, margin=m_vth, unit="V",
            formula=f"VGS_drive_min - VGS(th)_max = {vdrv_min:g} - {vth_val:g} = {_fmt_signed(m_vth)} V",
            reason="最低栅极驱动电压不足以保证可靠开启" if st == SignOffStatus.REJECT else "最低栅极驱动高于最大开启阈值",
            evidence=[vth_ev] if vth_ev else [],
        ))

    # 7. 导通损耗与封装耗散功率校核（P_cond = I_rms^2 * RDS(on)_max <= min(PD_max, pd_budget_w)）
    rds_val, rds_ev, rds_gap = _get_spec_val(candidate, "rds_on_max")
    pd_val, pd_ev, pd_gap = _get_spec_val(candidate, "pd_max")
    irms = condition.id_rms_a if condition.id_rms_a is not None else condition.id_max_a
    p_gaps = ([rds_gap] if rds_gap else []) + ([pd_gap] if pd_gap else []) + (["condition.id_rms_a"] if irms is None else [])
    p_evs = [e for e in (rds_ev, pd_ev) if e]
    if p_gaps:
        checks.append(CheckItemResult(
            check_id="rds_on_power", title="导通电阻与稳态导通功耗 (I²·RDS(on) vs PD)",
            status=SignOffStatus.MANUAL_REVIEW, unit="W",
            reason=f"缺少导通损耗核验证据: {', '.join(p_gaps)}",
            evidence=p_evs, missing_evidence=p_gaps,
        ))
    else:
        rds_ohm = Decimal(str(rds_val)) / Decimal("1000")
        p_cond = float((Decimal(str(irms)) ** 2) * rds_ohm)
        limit_w = min(pd_val, condition.pd_budget_w) if condition.pd_budget_w is not None else pd_val
        margin_w = _dec_diff(limit_w, round(p_cond, 6))
        st = SignOffStatus.REJECT if margin_w < 0 else SignOffStatus.PASS
        checks.append(CheckItemResult(
            check_id="rds_on_power", title="导通电阻与稳态导通功耗 (I²·RDS(on) vs PD)",
            status=st, margin=round(margin_w, 4), unit="W",
            formula=f"PD_limit - I²·RDS(on) = {limit_w:g} - ({irms:g}² × {rds_val:g}mΩ = {p_cond:.4f}) = {_fmt_signed(round(margin_w, 4))} W",
            reason="稳态导通功耗超过允许耗散上限" if st == SignOffStatus.REJECT else "稳态导通功耗满足封装耗散上限",
            evidence=p_evs,
        ))

    rejected = [c.check_id for c in checks if c.status == SignOffStatus.REJECT]
    review = [c.check_id for c in checks if c.status == SignOffStatus.MANUAL_REVIEW]
    status = SignOffStatus.REJECT if rejected else SignOffStatus.MANUAL_REVIEW if review else SignOffStatus.PASS
    notes = []
    if rejected:
        notes.append("越限或不兼容项 " + "、".join(rejected))
    if review:
        notes.append("待补证项 " + "、".join(review))

    ctx = context if context and context.refdes == condition.refdes else None
    # 映射到统一 RefdesSignOffResult（复用全部报告、CLI 与事务 ECO 链路）
    compat_cond = OperatingCondition(
        refdes=condition.refdes,
        vin_max_v=condition.vds_max_v,
        iout_max_ma=condition.id_max_a * 1000.0 if condition.id_max_a is not None else None,
        en_high_min_v=condition.vgs_drive_min_v,
        source_note=condition.source_note,
    )
    return RefdesSignOffResult(
        refdes=condition.refdes,
        original_part=original.part_number,
        candidate_part=candidate.part_number,
        original_manufacturer=original.manufacturer,
        candidate_manufacturer=candidate.manufacturer,
        status=status,
        summary="。".join(notes) if notes else "该 MOSFET 位号的全部核验项通过",
        checks=checks,
        supply_net=ctx.supply_net if ctx else None,
        output_net=ctx.output_net if ctx else None,
        en_net=ctx.en_net if ctx else None,
        gnd_net=ctx.gnd_net if ctx else None,
        associated_caps=[str(cap["refdes"]) for cap in ctx.associated_caps if cap.get("refdes")] if ctx else [],
        condition=compat_cond,
    )


def evaluate_multi_mosfet(
    original: DeviceSpecSheet,
    candidate: DeviceSpecSheet,
    conditions: list[MosfetOperatingCondition],
    contexts: Optional[dict[str, RefdesContext]] = None,
) -> list[RefdesSignOffResult]:
    return [evaluate_mosfet_substitution(original, candidate, c, (contexts or {}).get(c.refdes)) for c in conditions]


def evaluate_generic_substitution(
    original: DeviceSpecSheet,
    candidate: DeviceSpecSheet,
    condition: GenericOperatingCondition,
    context: Optional[RefdesContext] = None,
) -> RefdesSignOffResult:
    """任意 IC 品类通用确定性三态签核引擎（DC-DC / 运放 / 电平转换 / TVS / 比较器等）。"""
    checks: list[CheckItemResult] = [_check_package_and_pinout(original, candidate)]

    for con in condition.constraints:
        sval, sev, sgap = _get_spec_val(candidate, con.param_key, forbid_abs=not con.allow_abs_max_only)
        gaps: list[str] = []
        if sgap:
            gaps.append(sgap)
        if con.board_value is None or not math.isfinite(con.board_value):
            gaps.append(f"condition.{con.param_key}")

        evs = [sev] if sev else []
        if gaps:
            # 即使推荐值缺失，如果已知超过绝对最大值，仍必须确定性 REJECT！
            abs_fail = False
            if con.abs_max_param_key and con.board_value is not None and con.operator == "max_le":
                aval, aev, _ = _get_spec_val(candidate, con.abs_max_param_key, forbid_abs=False)
                if aev and aev not in evs:
                    evs.append(aev)
                if aval is not None and con.board_value > aval:
                    abs_fail = True
                    m_abs = _dec_diff(aval, con.board_value)
                    checks.append(CheckItemResult(
                        check_id=con.param_key, title=con.title, status=SignOffStatus.REJECT,
                        margin=m_abs, unit=con.unit,
                        formula=f"{con.abs_max_param_key} - board = {aval:g} - {con.board_value:g} = {_fmt_signed(m_abs)} {con.unit}",
                        reason=f"板上工况 {con.board_value:g} {con.unit} 已超出绝对最大值 {aval:g} {con.unit}",
                        evidence=evs, missing_evidence=gaps,
                    ))
            if not abs_fail:
                checks.append(CheckItemResult(
                    check_id=con.param_key, title=con.title, status=SignOffStatus.MANUAL_REVIEW,
                    unit=con.unit, reason=f"缺少核验证据: {', '.join(gaps)}",
                    evidence=evs, missing_evidence=gaps,
                ))
            continue

        if con.operator == "max_le":
            margin = _dec_diff(sval, con.board_value)
            formula = f"{con.param_key} - board = {sval:g} - {con.board_value:g} = {_fmt_signed(margin)} {con.unit}"
            st = SignOffStatus.REJECT if margin < 0 else SignOffStatus.PASS
            reason = f"板上工况超出推荐上限（裕量 {_fmt_signed(margin)} {con.unit}）" if st == SignOffStatus.REJECT else "满足推荐上限"
        elif con.operator == "min_ge":
            margin = _dec_diff(con.board_value, sval)
            formula = f"board - {con.param_key} = {con.board_value:g} - {sval:g} = {_fmt_signed(margin)} {con.unit}"
            st = SignOffStatus.REJECT if margin < 0 else SignOffStatus.PASS
            reason = f"板上工况低于推荐下限（裕量 {_fmt_signed(margin)} {con.unit}）" if st == SignOffStatus.REJECT else "满足推荐下限"
        else:
            margin = -abs(_dec_diff(sval, con.board_value))
            formula = f"spec({sval:g}) vs board({con.board_value:g}) {con.unit}"
            st = SignOffStatus.REJECT if margin < 0 else SignOffStatus.PASS
            reason = "规格定值不匹配" if st == SignOffStatus.REJECT else "规格定值一致"

        checks.append(CheckItemResult(
            check_id=con.param_key, title=con.title, status=st, margin=margin,
            unit=con.unit, formula=formula, reason=reason, evidence=evs,
        ))

    rejected = [c.check_id for c in checks if c.status == SignOffStatus.REJECT]
    review = [c.check_id for c in checks if c.status == SignOffStatus.MANUAL_REVIEW]
    status = SignOffStatus.REJECT if rejected else SignOffStatus.MANUAL_REVIEW if review else SignOffStatus.PASS
    notes = []
    if rejected:
        notes.append("越限或不兼容项 " + "、".join(rejected))
    if review:
        notes.append("待补证项 " + "、".join(review))

    ctx = context if context and context.refdes == condition.refdes else None
    return RefdesSignOffResult(
        refdes=condition.refdes,
        original_part=original.part_number,
        candidate_part=candidate.part_number,
        original_manufacturer=original.manufacturer,
        candidate_manufacturer=candidate.manufacturer,
        status=status,
        summary="。".join(notes) if notes else "该位号的全部通用约束核验项通过",
        checks=checks,
        supply_net=ctx.supply_net if ctx else None,
        output_net=ctx.output_net if ctx else None,
        en_net=ctx.en_net if ctx else None,
        gnd_net=ctx.gnd_net if ctx else None,
        associated_caps=[str(cap["refdes"]) for cap in ctx.associated_caps if cap.get("refdes")] if ctx else [],
        condition=OperatingCondition(refdes=condition.refdes, source_note=condition.source_note),
    )
