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

from specguard_eda.datasheet_evidence import base_unit, quantity_in
from specguard_eda.eprj3_parser import primary_topology_errors
from specguard_eda.models import (
    CheckItemResult,
    DeviceSpecSheet,
    EngineerAttestation,
    EvidenceRef,
    GenericOperatingCondition,
    MosfetAmbientRating,
    MosfetOperatingCondition,
    OperatingCondition,
    RdsOnTemperatureLimit,
    RdsOnTier,
    RefdesContext,
    RefdesSignOffResult,
    SignOffStatus,
    SpecValueType,
    normalize_refdes_contexts,
)

_ABS_RE = re.compile(r"absolute\s+max|maximum\s+ratings|极限参数|绝对最大", re.I)


def _dec_diff(a: float, b: float) -> float:
    return float(Decimal(str(a)) - Decimal(str(b)))


def _fmt_signed(v: float) -> str:
    i, _, f = format(Decimal(str(v)), "+f").partition(".")
    return i + "." + f.rstrip("0").ljust(2, "0")


def _norm_pkg(pkg: str) -> str:
    return re.sub(r"[\s_-]+", "", pkg.upper())


def _tier_tj_c(tier: RdsOnTier) -> Optional[float]:
    if not tier.temperature_condition:
        return None
    m = re.search(r"\bTJ\s*[:=]\s*([+-]?\d+(?:\.\d+)?)\s*°?\s*C\b", tier.temperature_condition, re.I)
    return float(m.group(1)) if m else None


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
        count = sheet.params.get("package_pin_count")
        if (not sheet.pinout or "pinout" in sheet.missing_fields
                or any(not name.strip() for name in sheet.pinout.values())
                or (count and count.value is not None and len(sheet.pinout) != count.value)):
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
            if la and rb and la != rb:
                failures.append(f"引脚 {pin} 功能不兼容（{la} → {rb}）")
            elif not la or not rb:
                gap = f"{'original' if not la else 'candidate'}.pinout"
                if gap not in gaps:
                    gaps.append(gap)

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


def _get_spec_val(sheet: DeviceSpecSheet, key: str, *, forbid_abs: bool = False,
                  lower_bound: bool = False) -> tuple[Optional[float], Optional[EvidenceRef], Optional[str]]:
    p = sheet.params.get(key)
    if not p or key in sheet.missing_fields:
        return None, None, f"candidate.{key}"
    ev = p.evidence
    if forbid_abs and _ABS_RE.search(f"{ev.section} {ev.table_or_clause or ''}"):
        return None, ev, f"candidate.{key}.abs_max_forbidden"
    if p.value_type == SpecValueType.TYPICAL:
        return None, ev, f"candidate.{key}.typical_only"
    bound = p.min_value if lower_bound else p.max_value
    val = bound if bound is not None else p.value
    if val is None or not math.isfinite(val):
        return None, ev, f"candidate.{key}"
    return float(val), ev, None


def _ambient_limit(sheet: DeviceSpecSheet, key: str, ambient: float | None) -> tuple[MosfetAmbientRating | None, str | None]:
    if ambient is not None and not math.isfinite(ambient):
        return None, "condition.ambient_temp_max_c"
    required = 25.0 if ambient is None else ambient
    ratings = (r for r in sheet.ambient_ratings if r.param_key == key and r.steady_state
               and r.temp_c >= required and (ambient is not None or r.temp_c == 25)
               and r.part_number.casefold() == sheet.part_number.casefold() and r.doc_revision == sheet.doc_revision
               and r.page > 0 and r.quote.strip())
    rating = min(ratings, key=lambda r: (r.temp_c, r.value), default=None)
    if rating and key not in sheet.missing_fields:
        return rating, None
    return None, f"candidate.{key}.steady_state 缺少 TA {'=' if ambient is None else '>='} {required:g} °C 的稳态额定值"


def _check_board_context(context: Optional[RefdesContext], refdes: str, category: str,
                         original: DeviceSpecSheet, candidate: DeviceSpecSheet) -> list[CheckItemResult]:
    if context is None:
        return []
    if context.refdes.strip() != refdes.strip():
        errors = ["工程上下文与工况位号不一致"]
    else:
        errors = primary_topology_errors(context, category, original.pinout, candidate.pinout,
                                         original_part=original.part_number)
    return [CheckItemResult(
        check_id="board_provenance", title="板上原件入 BOM 与网络核验",
        status=SignOffStatus.REJECT, reason="。".join(errors),
    )] if errors else []


def evaluate_mosfet_substitution(
    original: DeviceSpecSheet,
    candidate: DeviceSpecSheet,
    condition: MosfetOperatingCondition,
    context: Optional[RefdesContext] = None,
) -> RefdesSignOffResult:
    """功率 MOSFET（N/P 沟道）逐位号确定性三态签核引擎（7 项独立约束）。"""
    checks: list[CheckItemResult] = []
    checks.append(_check_package_and_pinout(original, candidate))
    checks.extend(_check_board_context(context, condition.refdes, "mosfet", original, candidate))
    identity_gaps = [f"{role}.part_number" for role, spec in (("original", original), ("candidate", candidate))
                     if not spec.part_number.strip() or "part_number" in spec.missing_fields]
    if identity_gaps:
        checks.append(CheckItemResult(check_id="datasheet_evidence", title="手册料号依据",
                                      status=SignOffStatus.MANUAL_REVIEW, reason="需核实手册与所选料号的对应关系",
                                      missing_evidence=identity_gaps))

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
        if spec_key == "id_max":
            sev, sgap = _ambient_limit(candidate, spec_key, condition.ambient_temp_max_c)
            sval = sev.value if sev else None
        else:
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
        if isinstance(sev, MosfetAmbientRating):
            formula += f" (TA = {sev.temp_c:g} °C)"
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

    # VGS(th) only describes the onset of conduction at the printed test current.
    vth_val, vth_ev, vth_gap = _get_spec_val(candidate, "vgs_th_max")
    vdrv_min = condition.vgs_drive_min_v
    valid_drive = vdrv_min is not None and math.isfinite(vdrv_min) and vdrv_min >= 0
    vth_gaps = ([vth_gap] if vth_gap else []) + ([] if valid_drive else ["condition.vgs_drive_min_v"])
    valid_tiers = [t for t in candidate.rds_on_tiers
                   if valid_drive and "rds_on_tiers" not in candidate.missing_fields
                   and t.rating_basis == SpecValueType.GUARANTEED_MAX and 0 < t.vgs_test_v <= vdrv_min
                   and math.isfinite(t.rds_on_max_mohm) and t.rds_on_max_mohm > 0
                   and t.part_number.casefold() == candidate.part_number.casefold()
                   and t.doc_revision == candidate.doc_revision and (t.page > 0 or isinstance(t, EngineerAttestation))
                   and t.section.strip() and t.quote.strip()]
    best_vgs = max((t.vgs_test_v for t in valid_tiers), default=None)
    top_tiers = [t for t in valid_tiers if t.vgs_test_v == best_vgs] if best_vgs is not None else []
    room_tiers = [t for t in top_tiers if (_tier_tj_c(t) is None or _tier_tj_c(t) <= 25.0)] or top_tiers
    tier = max(room_tiers, key=lambda t: t.rds_on_max_mohm, default=None)
    gate_label = f"@ VGS={tier.vgs_test_v:g} V" if tier else "缺少适用保证档"
    threshold = candidate.params.get("vgs_th_max")
    test = f"（{threshold.condition}）" if threshold and threshold.condition else ""
    threshold_note = f"VGS(th) 仅代表小电流开启阈值{test}。满载导通需核验 RDS(on)_max（{gate_label}）。"
    if vth_gaps:
        checks.append(CheckItemResult(
            check_id="vgs_th_turnon", title="栅极开启阈值裕量 (VGS_drive_min vs VGS(th)_max)",
            status=SignOffStatus.MANUAL_REVIEW, unit="V",
            reason=f"缺少栅极开启核验证据 {', '.join(vth_gaps)}。{threshold_note}",
            evidence=[vth_ev] if vth_ev else [], missing_evidence=vth_gaps,
        ))
    else:
        m_vth = _dec_diff(vdrv_min, vth_val)
        st = SignOffStatus.REJECT if m_vth <= 0 else SignOffStatus.PASS
        checks.append(CheckItemResult(
            check_id="vgs_th_turnon", title="栅极开启阈值裕量 (VGS_drive_min vs VGS(th)_max)",
            status=st, margin=m_vth, unit="V",
            formula=f"VGS_drive_min - VGS(th)_max = {vdrv_min:g} - {vth_val:g} = {_fmt_signed(m_vth)} V",
            reason=("最低栅极驱动未超过最大开启阈值。" if st == SignOffStatus.REJECT else "") + threshold_note,
            evidence=[vth_ev] if vth_ev else [],
        ))

    # 7. 导通损耗与封装耗散功率校核（P_cond = I_rms^2 * RDS(on)_max <= min(PD_max, pd_budget_w)）
    pd_rating, pd_gap = _ambient_limit(candidate, "pd_max", condition.ambient_temp_max_c)
    irms = condition.id_rms_a if condition.id_rms_a is not None else condition.id_max_a
    p_gaps = [pd_gap] if pd_gap else []
    if not valid_drive:
        p_gaps.append("condition.vgs_drive_min_v")
    elif tier is None:
        p_gaps.append(f"candidate.rds_on_tiers 缺少 VGS_test <= {vdrv_min:g} V 的 RDS(on)_max 保证档位")
    if irms is None or not math.isfinite(irms) or irms < 0:
        p_gaps.append("condition.id_rms_a")
    budget = condition.pd_budget_w
    if budget is not None and (not math.isfinite(budget) or budget < 0):
        p_gaps.append("condition.pd_budget_w")
    mounting = pd_rating.mounting_note if pd_rating else None
    pd_note = ""
    if pd_rating:
        pd_note = f"PD_max = {pd_rating.value:g} W @ TA = {pd_rating.temp_c:g} °C。"
        if mounting:
            pd_note += f"手册散热测试条件（{mounting.quote}），板级散热须另核。"
    p_evs = [e for e in (tier, pd_rating, mounting) if e]
    if tier and not isinstance(tier, EngineerAttestation):
        p_evs.extend(t for t in candidate.rds_on_tiers if isinstance(t, EngineerAttestation)
                     and t.vgs_test_v == tier.vgs_test_v and t.rds_on_max_mohm == tier.rds_on_max_mohm)
    ambient = condition.ambient_temp_max_c
    hot_limit = None
    if top_tiers and ambient is not None and ambient > 25 and not p_gaps:
        # Aggregate across ALL qualifying tiers at best_vgs (both nested temperature_limits
        # AND standalone hot tiers whose own temperature_condition specifies TJ >= ambient).
        hot_pairs: list[tuple[RdsOnTier, RdsOnTemperatureLimit]] = [
            (t, lim)
            for t in top_tiers
            for lim in t.temperature_limits
            if lim.tj_c >= ambient and lim.quote.strip()
        ]
        for t in top_tiers:
            tj_self = _tier_tj_c(t)
            if tj_self is not None and tj_self >= ambient and tj_self > 25.0 and t.quote.strip():
                hot_pairs.append((
                    t,
                    RdsOnTemperatureLimit(tj_c=tj_self, rds_on_max_mohm=t.rds_on_max_mohm, quote=t.quote),
                ))
        if hot_pairs:
            chosen_tier, hot_limit = max(
                hot_pairs,
                key=lambda pair: (max(pair[0].rds_on_max_mohm, pair[1].rds_on_max_mohm), pair[1].tj_c, pair[0].rds_on_max_mohm),
            )
            if chosen_tier is not tier:
                tier = chosen_tier
                p_evs = [e for e in (tier, pd_rating, mounting) if e]
                if not isinstance(tier, EngineerAttestation):
                    p_evs.extend(t for t in candidate.rds_on_tiers if isinstance(t, EngineerAttestation)
                                 and t.vgs_test_v == tier.vgs_test_v and t.rds_on_max_mohm == tier.rds_on_max_mohm)
            gate_label += f" @ TJ={hot_limit.tj_c:g} °C"
            if hot_limit.quote != tier.quote:
                p_evs.append(tier.model_copy(update={"quote": hot_limit.quote}))
    if ambient is not None and ambient > 25 and "rds_on_hot_unparsed" in candidate.missing_fields:
        p_gaps.append("candidate.rds_on_hot_unparsed (检测到手册高温 RDS(on) 表行但未能可靠解析，禁止按低温档自动放行)")
    hot_tj_conservative = bool(hot_limit and hot_limit.tj_c >= 125.0)
    if hot_limit:
        used_mohm = max(tier.rds_on_max_mohm, hot_limit.rds_on_max_mohm) if tier else hot_limit.rds_on_max_mohm
        pd_note += f"已使用较保守的 TJ={hot_limit.tj_c:g} °C 保证电阻 {used_mohm:g} mΩ。"
        if not hot_tj_conservative:
            pd_note += f"实际结温尚未证明 <= {hot_limit.tj_c:g} °C，仍需复核更高结温裕量。"
    elif tier and tier.temperature_condition:
        pd_note += f"RDS(on)_max {gate_label} 的手册测试温度为 {tier.temperature_condition}。"
    if p_gaps:
        checks.append(CheckItemResult(
            check_id="rds_on_power", title="导通电阻与稳态导通功耗 (I²·RDS(on) vs PD)",
            status=SignOffStatus.MANUAL_REVIEW, unit="W",
            reason=f"缺少导通损耗核验证据 {', '.join(p_gaps)}。{pd_note}",
            selected_rds_on_tier=tier, evidence=p_evs, missing_evidence=p_gaps,
        ))
    else:
        resistance = max(tier.rds_on_max_mohm, hot_limit.rds_on_max_mohm) if hot_limit else tier.rds_on_max_mohm
        selected = tier.model_copy(update={"rds_on_max_mohm": resistance, "quote": hot_limit.quote,
                                          "temperature_condition": f"TJ={hot_limit.tj_c:g} °C"}) if hot_limit else tier
        rds_ohm = Decimal(str(resistance)) / 1000
        p_cond = Decimal(str(irms)) ** 2 * rds_ohm
        limit_w = min(pd_rating.value, budget) if budget is not None else pd_rating.value
        margin_w = Decimal(str(limit_w)) - p_cond
        st = SignOffStatus.REJECT if margin_w < 0 else SignOffStatus.PASS
        checks.append(CheckItemResult(
            check_id="rds_on_power", title="导通电阻与稳态导通功耗 (I²·RDS(on) vs PD)",
            status=st, margin=float(margin_w), unit="W", selected_rds_on_tier=selected, pd_est_w=float(p_cond),
            formula=f"Pd_est = {irms:g}² × {resistance:g} mΩ ({gate_label}) = {p_cond.normalize():f} W；"
                    f"PD_limit - I²·RDS(on) = {limit_w:g} - {p_cond.normalize():f} = {_fmt_signed(margin_w)} W",
            reason=("导通损耗超过允许耗散上限。" if st == SignOffStatus.REJECT else "导通损耗在额定上限内。") + pd_note,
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

    ctx = context if context and context.refdes.strip() == condition.refdes.strip() else None
    # 映射到统一 RefdesSignOffResult（复用全部报告、CLI 与事务 ECO 链路）
    compat_cond = OperatingCondition(
        refdes=condition.refdes,
        vin_max_v=condition.vds_max_v,
        iout_max_ma=condition.id_max_a * 1000.0 if condition.id_max_a is not None else None,
        en_high_min_v=condition.vgs_drive_min_v,
        ambient_temp_max_c=condition.ambient_temp_max_c,
        source_note=condition.source_note,
    )
    warnings: list[str] = []
    if ambient is None:
        scope = "ambient_25c_only_unverified_high_temp"
        warnings.append("按 25 °C 额定值核算，未做高温降额核验")
    elif p_gaps:
        scope = "ambient_ratings_unverified"
    elif ambient <= 25:
        scope = "ambient_25c_verified_hot_untested"
        warnings.append(
            f"按 TA = {ambient:g} °C 常温额定值核算（RDS(on)_max 仅按常温档），未涉及高温降额与高温温漂核验。"
        )
    elif not hot_limit:
        scope = "ambient_derated_25c_rdson_unverified"
        if tier:
            warnings.append(
                f"高温提示（TA = {ambient:g} °C）：仅有 25 °C 档 RDS(on)_max = {tier.rds_on_max_mohm:g} mΩ，"
                "未计入导通电阻正温度系数温漂，需复核高温损耗和板级散热裕量。"
            )
    elif not hot_tj_conservative:
        scope = "ambient_derated_hot_tj_unproven"
        used_mohm = max(tier.rds_on_max_mohm, hot_limit.rds_on_max_mohm) if tier else hot_limit.rds_on_max_mohm
        warnings.append(
            f"高温提示（TA = {ambient:g} °C）：已按 TJ={hot_limit.tj_c:g} °C 档 RDS(on)_max = {used_mohm:g} mΩ 核算，"
            f"但尚未证明实际结温 TJ <= {hot_limit.tj_c:g} °C，需复核更高结温下的正温度系数温漂与板级散热裕量。"
        )
    else:
        scope = "ambient_and_hot_rdson_verified"
    return RefdesSignOffResult(
        refdes=condition.refdes,
        original_part=original.part_number,
        candidate_part=candidate.part_number,
        original_manufacturer=original.manufacturer,
        candidate_manufacturer=candidate.manufacturer,
        board_pinout=original.pinout | candidate.pinout,
        status=status,
        summary="。".join(notes) if notes else "该 MOSFET 位号的全部核验项通过",
        checks=checks,
        supply_net=ctx.supply_net if ctx else None,
        output_net=ctx.output_net if ctx else None,
        en_net=ctx.en_net if ctx else None,
        gnd_net=ctx.gnd_net if ctx else None,
        associated_caps=[str(cap["refdes"]) for cap in ctx.associated_caps if cap.get("refdes")] if ctx else [],
        condition=compat_cond, signoff_scope=scope,
        warnings=warnings,
    )


def evaluate_multi_mosfet(
    original: DeviceSpecSheet,
    candidate: DeviceSpecSheet,
    conditions: list[MosfetOperatingCondition],
    contexts: Optional[dict[str, RefdesContext]] = None,
) -> list[RefdesSignOffResult]:
    by_ref = normalize_refdes_contexts(contexts)
    return [evaluate_mosfet_substitution(original, candidate, c, by_ref.get(c.refdes.strip())) for c in conditions]


evaluate_multi_mosfet_refdes = evaluate_multi_mosfet


def _mechanical_field(key: str) -> bool:
    key = key.strip().lower()
    return (key in {"pin_count", "pins", "number_of_pins", "pad_count", "pitch", "pin_pitch"}
            or key.startswith(("package", "footprint", "pinout", "mechanical")))


def validate_generic_conditions(rows):
    if not isinstance(rows, list) or not rows:
        raise ValueError("conditions 需要非空工况数组")
    conditions = [GenericOperatingCondition.model_validate(row) for row in rows]
    refs = set()
    for condition in conditions:
        condition.refdes = condition.refdes.strip()
        if not condition.refdes or condition.refdes.upper() in refs:
            raise ValueError("工况位号不能为空或重复")
        refs.add(condition.refdes.upper())
    return conditions


def _generic_evidence_ok(sheet, key):
    p = sheet.params.get(key)
    if not p or p.name != key or key in sheet.missing_fields:
        return False
    ev = p.evidence
    if (not ev.quote.strip() or not sheet.part_number.strip() or "part_number" in sheet.missing_fields
            or ev.part_number.casefold() != sheet.part_number.casefold() or ev.doc_revision != sheet.doc_revision):
        return False
    if isinstance(ev, EngineerAttestation):
        return bool(ev.reviewer.strip() and ev.verified_at)
    return (ev.page >= 1 and bool(ev.section.strip() and ev.datasheet_file.strip() and (ev.doc_revision or "").strip()))


def _generic_bound(sheet, key, operator, *, allow_absolute=False):
    lower = operator in {"min_ge", "capability_ge"}
    value, evidence, gap = _get_spec_val(sheet, key, forbid_abs=not allow_absolute, lower_bound=lower)
    if gap:
        return None, evidence, gap
    if not _generic_evidence_ok(sheet, key):
        return None, evidence, f"candidate.{key}.evidence"
    p = sheet.params[key]
    bound = p.min_value if lower else p.max_value
    wrong_direction = SpecValueType.GUARANTEED_MAX if lower else SpecValueType.GUARANTEED_MIN
    if (p.value_type == wrong_direction or (operator == "eq" and p.value_type != SpecValueType.NOMINAL)
            or (p.value_type == SpecValueType.RANGE and bound is None)
            or (p.value_type != SpecValueType.RANGE and bound is not None and p.value is not None and bound != p.value)
            or (operator == "capability_ge" and p.value_type not in (SpecValueType.GUARANTEED_MIN, SpecValueType.RANGE))):
        return None, evidence, f"candidate.{key}.bound"
    return value, evidence, None


def evaluate_generic_substitution(
    original: DeviceSpecSheet,
    candidate: DeviceSpecSheet,
    condition: GenericOperatingCondition,
    context: Optional[RefdesContext] = None,
) -> RefdesSignOffResult:
    """任意 IC 品类通用确定性三态签核引擎（DC-DC / 运放 / 电平转换 / TVS / 比较器等）。"""
    checks: list[CheckItemResult] = [_check_package_and_pinout(original, candidate)]
    checks.extend(_check_board_context(context, condition.refdes, "generic", original, candidate))

    for role, sheet in (("original", original), ("candidate", candidate)):
        for key in ("pinout", "package_pin_count"):
            if not _generic_evidence_ok(sheet, key):
                checks[0].missing_evidence.append(f"{role}.{key}.evidence")
        if "part_number" in sheet.missing_fields or not sheet.part_number.strip():
            checks[0].missing_evidence.append(f"{role}.part_number")
    if checks[0].missing_evidence and checks[0].status == SignOffStatus.PASS:
        checks[0].status = SignOffStatus.MANUAL_REVIEW
        checks[0].reason = "须补齐料号、封装或引脚引文"

    if not any(not _mechanical_field(c.param_key) and base_unit(c.unit) for c in condition.constraints):
        gap = "未提供任何电气参数约束，不能仅凭封装与引脚签发 PASS"
        checks.append(CheckItemResult(check_id="electrical_constraints", title="板级电气约束",
                                      status=SignOffStatus.MANUAL_REVIEW, reason=gap,
                                      missing_evidence=["condition.constraints", gap]))

    for con in condition.constraints:
        sval, sev, sgap = _generic_bound(candidate, con.param_key, con.operator,
                                          allow_absolute=con.allow_abs_max_only)
        gaps: list[str] = []
        if sgap:
            gaps.append(sgap)
        if con.board_value is None or not math.isfinite(con.board_value):
            gaps.append(f"condition.{con.param_key}")
        if con.operator not in {"max_le", "min_ge", "capability_ge", "eq"}:
            gaps.append(f"condition.{con.param_key}.operator")
        unit = base_unit(con.unit)
        spec = candidate.params.get(con.param_key)
        if _mechanical_field(con.param_key) and con.unit == "pins" and spec and spec.unit == "pins":
            board, unit = con.board_value, "pins"
        else:
            board = quantity_in(con.board_value, con.unit, unit) if unit else None
            if sval is not None:
                sval = quantity_in(sval, spec.unit, unit) if unit else None
            if unit is None or (not sgap and sval is None):
                gaps.append(f"{con.param_key}.unit ({spec.unit if spec else '?'} / {con.unit})")
            if unit and board is None and con.board_value is not None:
                gaps.append(f"condition.{con.param_key}.unit")

        evs = [sev] if sev else []
        abs_gap = None
        if con.abs_max_param_key:
            key = con.abs_max_param_key
            aval, aev, abs_gap = _generic_bound(candidate, key, "max_le", allow_absolute=True)
            if aev and aev not in evs:
                evs.append(aev)
            if aval is not None:
                aval = quantity_in(aval, candidate.params[key].unit, unit) if unit else None
                if aval is None:
                    abs_gap = f"candidate.{key}.unit"
            if aval is not None and board is not None and board > aval:
                m_abs = _dec_diff(aval, board)
                checks.append(CheckItemResult(
                    check_id=con.param_key, title=con.title, status=SignOffStatus.REJECT,
                    margin=m_abs, unit=unit,
                    formula=f"{key} - board = {aval:g} - {board:g} = {_fmt_signed(m_abs)} {unit}",
                    reason=f"板上工况 {board:g} {unit} 已超出绝对最大值 {aval:g} {unit}",
                    evidence=evs, missing_evidence=gaps,
                ))
                continue
        if gaps:
            checks.append(CheckItemResult(
                check_id=con.param_key, title=con.title, status=SignOffStatus.MANUAL_REVIEW,
                unit=con.unit, reason=f"缺少核验证据 {', '.join(gaps)}",
                evidence=evs, missing_evidence=gaps + ([abs_gap] if abs_gap else []),
            ))
            continue

        if con.operator in ("max_le", "capability_ge"):
            margin = _dec_diff(sval, board)
            formula = f"{con.param_key} - board = {sval:g} - {board:g} = {_fmt_signed(margin)} {unit}"
            st = SignOffStatus.REJECT if margin < 0 else SignOffStatus.PASS
            if con.operator == "capability_ge":
                reason = "保证能力低于板上要求" if margin < 0 else "保证能力覆盖板上要求"
            else:
                reason = f"板上工况超出推荐上限（裕量 {_fmt_signed(margin)} {unit}）" if margin < 0 else "满足推荐上限"
        elif con.operator == "min_ge":
            margin = _dec_diff(board, sval)
            formula = f"board - {con.param_key} = {board:g} - {sval:g} = {_fmt_signed(margin)} {unit}"
            st = SignOffStatus.REJECT if margin < 0 else SignOffStatus.PASS
            reason = f"板上工况低于推荐下限（裕量 {_fmt_signed(margin)} {unit}）" if st == SignOffStatus.REJECT else "满足推荐下限"
        else:
            margin = -abs(_dec_diff(sval, board))
            formula = f"spec({sval:g}) vs board({board:g}) {unit}"
            st = SignOffStatus.REJECT if margin < 0 else SignOffStatus.PASS
            reason = "规格定值不匹配" if st == SignOffStatus.REJECT else "规格定值一致"

        if abs_gap and st == SignOffStatus.PASS:
            st, reason = SignOffStatus.MANUAL_REVIEW, "需补齐绝对最大值证据"
        checks.append(CheckItemResult(
            check_id=con.param_key, title=con.title, status=st, margin=margin,
            missing_evidence=[abs_gap] if abs_gap else [],
            unit=unit, formula=formula, reason=reason, evidence=evs,
        ))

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
        refdes=condition.refdes,
        original_part=original.part_number,
        candidate_part=candidate.part_number,
        original_manufacturer=original.manufacturer,
        candidate_manufacturer=candidate.manufacturer,
        board_pinout=original.pinout | candidate.pinout,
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
