"""确定性安全工作包络、原设计基线风险与联合可行域反推引擎（LDO / MOSFET）。

基于已核验的原厂手册参数与签核引擎公式，输出三联工程结论：
1. **原设计基线风险（original_baseline）**：独立核查保留原件本身在相同工况下的电气与热学风险，
   避免“拒换后默认原件一定安全”的盲区；
2. **候选替代净变化（substitution_delta）**：明确区分替换引入的新增风险、消除的基线风险、
   双方共有的持续风险以及最高允许环温/裕量变化；
3. **联合可行域与物理包络（envelope + joint_feasibility）**：
   - LDO：反推最高允许环温 Ta_max（向下取整至 0.01 °C）、各标准环温档（25/45/65/85 °C）降额曲线、
     核对输入电压下限约束下的联合可行域（绝不推荐低于 vin_min_v 或 Vout+Vdo 的无效降压方案），
     并反推保持现有轨压与负载所需的候选封装最大热阻 `required_candidate_rtheta_ja_max_c_per_w`；
   - MOSFET：反推稳态导通功耗极限下的最大有效电流 id_rms_max_by_pd_a、最大允许 RDS(on) 预算
     rds_on_max_budget_mohm 与按无量纲利用率排序的最紧物理瓶颈项。

绝不凭空编造手册参数；缺少依据的参数一律保留 null 并明确列出待补证项。
"""
from __future__ import annotations

import math
from decimal import Decimal, localcontext
from typing import Any, Optional

from specguard_eda.datasheet_evidence import quantity_in
from specguard_eda.eco_transaction import _canonical_manufacturer
from specguard_eda.models import (
    CheckItemResult,
    DeviceSpecSheet,
    MosfetOperatingCondition,
    OperatingCondition,
    RefdesContext,
    RefdesSignOffResult,
    SignOffStatus,
)
from specguard_eda.multi_category_signoff import evaluate_mosfet_substitution
from specguard_eda.signoff_engine import evaluate_ldo_substitution

_STANDARD_AMBIENTS_C = (25.0, 45.0, 65.0, 85.0)

# 等值匹配或身份核验类条目：PASS 时 margin=0 属于理想匹配，不应被误判为“最紧物理瓶颈”。
_NON_CONTINUOUS_PASS_CHECKS = frozenset({
    "vout_nom",
    "pinout_package",
    "channel_polarity",
    "datasheet_evidence",
})


def _floor2(value: Decimal) -> float:
    return math.floor(value * Decimal("100")) / 100.0


def _param_in(sheet: DeviceSpecSheet, key: str, target_unit: str) -> Optional[float]:
    if key in sheet.missing_fields:
        return None
    p = sheet.params.get(key)
    if p is None:
        return None
    raw = p.max_value if p.max_value is not None else p.value
    if raw is None:
        raw = p.min_value
    return quantity_in(raw, p.unit, target_unit)


def _param_min_in(sheet: DeviceSpecSheet, key: str, target_unit: str) -> Optional[float]:
    if key in sheet.missing_fields:
        return None
    p = sheet.params.get(key)
    if p is None:
        return None
    raw = p.min_value if p.min_value is not None else p.value
    if raw is None:
        raw = p.max_value
    return quantity_in(raw, p.unit, target_unit)


def _tightest_check(
    result: RefdesSignOffResult,
    utilization_by_check: Optional[dict[str, float]] = None,
) -> Optional[dict[str, Any]]:
    """分层识别最紧约束：先 REJECT（按无量纲越限利用率），再 MANUAL_REVIEW，最后 PASS 连续物理项（排除等值匹配项）。"""
    util = utilization_by_check or {}
    rejected = [c for c in result.checks if c.status == SignOffStatus.REJECT]
    if rejected:
        def _reject_rank(ck) -> tuple[int, float, float]:
            u = util.get(ck.check_id)
            if u is not None:
                return (0, -u, ck.margin if ck.margin is not None else float("-inf"))
            return (1, 0.0, ck.margin if ck.margin is not None else float("-inf"))

        worst = min(rejected, key=_reject_rank)
        return {
            "check_id": worst.check_id,
            "title": worst.title,
            "status": worst.status.value,
            "margin": worst.margin,
            "unit": worst.unit,
            "utilization_pct": util.get(worst.check_id),
            "all_rejected_check_ids": [c.check_id for c in rejected],
            "reason": worst.reason,
        }

    review = [c for c in result.checks if c.status == SignOffStatus.MANUAL_REVIEW]
    if review:
        first = review[0]
        return {
            "check_id": first.check_id,
            "title": first.title,
            "status": first.status.value,
            "margin": None,
            "unit": first.unit,
            "utilization_pct": None,
            "all_review_check_ids": [c.check_id for c in review],
            "reason": first.reason,
        }

    continuous_pass = [
        c for c in result.checks
        if c.status == SignOffStatus.PASS and c.check_id not in _NON_CONTINUOUS_PASS_CHECKS
    ]
    with_util = [c for c in continuous_pass if c.check_id in util]
    if with_util:
        tight = max(with_util, key=lambda c: (util[c.check_id], -(c.margin if c.margin is not None else float("inf"))))
        return {
            "check_id": tight.check_id,
            "title": tight.title,
            "status": tight.status.value,
            "margin": tight.margin,
            "unit": tight.unit,
            "utilization_pct": util[tight.check_id],
            "reason": tight.reason,
        }

    with_margin = [c for c in continuous_pass if c.margin is not None]
    if with_margin:
        tight = min(with_margin, key=lambda c: c.margin)
        return {
            "check_id": tight.check_id,
            "title": tight.title,
            "status": tight.status.value,
            "margin": tight.margin,
            "unit": tight.unit,
            "utilization_pct": None,
            "reason": tight.reason,
        }
    return None


def _build_delta_summary(
    orig_part: str,
    cand_part: str,
    orig_verdict: str,
    cand_verdict: str,
    new_risks: list[str],
    resolved_risks: list[str],
    persistent_risks: list[str],
    ta_delta_c: Optional[float] = None,
) -> str:
    parts: list[str] = [f"原件 {orig_part} 基线={orig_verdict}，候选 {cand_part}={cand_verdict}"]
    if new_risks:
        parts.append(f"替换新增越限: {', '.join(new_risks)}")
    if resolved_risks:
        parts.append(f"替换消除原基线越限: {', '.join(resolved_risks)}")
    if persistent_risks:
        parts.append(f"原件与候选共同存在基线越限: {', '.join(persistent_risks)}（保留原件仍须整改或复核实板散热/工况）")
    if ta_delta_c is not None:
        parts.append(f"最高允许环温变化 {ta_delta_c:+.2f} °C")
    return "；".join(parts) + "。"


def _apply_context_provenance_gate(
    original: DeviceSpecSheet,
    context: Optional[RefdesContext],
    result: RefdesSignOffResult,
) -> RefdesSignOffResult:
    """当提供板级位号上下文时，强制核验板上实际放置器件与原件手册料号/厂商一致
    （杜绝如将电容 C2 冒充 LDO TPS7A2033PDBVR 误放行包络或齐套基线）。"""
    if context is None or context.schematic_component is None:
        return result
    comp = context.schematic_component
    mismatches: list[str] = []
    if comp.add_into_bom is False:
        mismatches.append(f"{context.refdes} PRIMARY_COMPONENT_DNP 板上器件已设为不入 BOM (Add into BOM=no / DNP)")
    placed = (comp.manufacturer_part or comp.device_name or "").strip()
    if placed.casefold() != original.part_number.strip().casefold():
        mismatches.append(f"{context.refdes} ORIGINAL_MPN_MISMATCH 板上 {placed or '?'} / 手册 {original.part_number}")
    board_mfr = comp.properties.get("Manufacturer")
    c_board = _canonical_manufacturer(str(board_mfr) if board_mfr else None)
    c_sheet = _canonical_manufacturer(original.manufacturer)
    if c_board and c_sheet and c_board != c_sheet:
        mismatches.append(
            f"{context.refdes} MANUFACTURER_MISMATCH 板上 {board_mfr} / 手册 {original.manufacturer}"
        )
    if mismatches:
        reason = "板上原件与所选手册溯源不符。" + "。".join(mismatches)
        if not any(c.check_id == "board_provenance" for c in result.checks):
            result.checks.insert(0, CheckItemResult(
                check_id="board_provenance",
                title="板上原件与所选手册溯源一致",
                status=SignOffStatus.REJECT,
                reason=reason,
            ))
        result.status = SignOffStatus.REJECT
        result.summary = reason
    return result


def analyze_ldo_envelope(
    original: DeviceSpecSheet,
    candidate: DeviceSpecSheet,
    condition: OperatingCondition,
    context: Optional[RefdesContext] = None,
    *,
    require_thermal_check: bool = False,
    ambient_corners_c: tuple[float, ...] = _STANDARD_AMBIENTS_C,
) -> dict[str, Any]:
    """反推固定输出 LDO 候选件在目标位号上的确定性安全工作包络、原设计基线风险与联合可行域。"""
    signoff = _apply_context_provenance_gate(
        original,
        context,
        evaluate_ldo_substitution(
            original, candidate, condition, context, require_thermal_check=require_thermal_check,
        ),
    )
    orig_signoff = _apply_context_provenance_gate(
        original,
        context,
        evaluate_ldo_substitution(
            original, original, condition, context, require_thermal_check=require_thermal_check,
        ),
    )
    checks_by_id = {c.check_id: c for c in signoff.checks}

    rtheta = _param_in(candidate, "rtheta_ja", "°C/W")
    tj_max = _param_in(candidate, "tj_max", "°C")
    vin_rec_max = _param_in(candidate, "vin_rec_max", "V")
    vin_rec_min = _param_min_in(candidate, "vin_rec_min", "V")
    vin_abs_max = _param_in(candidate, "vin_abs_max", "V")
    iout_rated_ma = _param_in(candidate, "iout_max", "mA")
    vdo_v = _param_in(candidate, "dropout_v", "V")
    cout_min_uf = _param_min_in(candidate, "cout_min_uf", "uF")
    ven_ih_min = _param_min_in(candidate, "ven_ih_min", "V")
    ven_il_max = _param_in(candidate, "ven_il_max", "V")

    orig_rtheta = _param_in(original, "rtheta_ja", "°C/W")
    orig_tj_max = _param_in(original, "tj_max", "°C")

    vin = condition.vin_max_v
    vin_min = condition.vin_min_v
    vout = condition.vout_expected_v
    iout = condition.iout_max_ma
    ambient = condition.ambient_temp_max_c

    pd_w: Optional[float] = None
    ta_max_safe_c: Optional[float] = signoff.max_safe_ambient_c
    orig_ta_max_safe_c: Optional[float] = orig_signoff.max_safe_ambient_c
    orig_tj_est_at_25c: Optional[float] = None
    cand_tj_est_at_board: Optional[float] = None
    iout_max_thermal_at_board_ta_ma: Optional[float] = None
    iout_max_combined_at_board_ta_ma: Optional[float] = None
    vin_max_thermal_at_board_ta_v: Optional[float] = None
    vin_max_combined_at_board_ta_v: Optional[float] = None
    required_candidate_rtheta_ja_max_c_per_w: Optional[float] = None
    ambient_derating_curve: list[dict[str, Any]] = []
    missing_for_envelope: list[str] = []

    if rtheta is None or rtheta <= 0:
        missing_for_envelope.append("candidate.rtheta_ja")
    if tj_max is None:
        missing_for_envelope.append("candidate.tj_max")
    if vin is None:
        missing_for_envelope.append("condition.vin_max_v")
    if vout is None:
        missing_for_envelope.append("condition.vout_expected_v")
    if iout is None or iout < 0:
        missing_for_envelope.append("condition.iout_max_ma")

    with localcontext() as ctx:
        ctx.prec = 64
        if vin is not None and vout is not None and iout is not None and iout >= 0:
            d_vin, d_vout, d_iout = Decimal(str(vin)), Decimal(str(vout)), Decimal(str(iout))
            d_drop = max(Decimal(0), d_vin - d_vout)
            d_pd = d_drop * (d_iout / Decimal(1000))
            pd_w = round(float(d_pd), 6)

            if orig_rtheta is not None and orig_rtheta > 0 and orig_tj_max is not None:
                d_orth, d_otj = Decimal(str(orig_rtheta)), Decimal(str(orig_tj_max))
                if orig_ta_max_safe_c is None:
                    orig_ta_max_safe_c = _floor2(d_otj - d_pd * d_orth)
                orig_tj_est_at_25c = round(float(Decimal("25") + d_pd * d_orth), 2)

            if rtheta is not None and rtheta > 0 and tj_max is not None:
                d_rth, d_tj = Decimal(str(rtheta)), Decimal(str(tj_max))
                if ta_max_safe_c is None:
                    ta_max_safe_c = _floor2(d_tj - d_pd * d_rth)

                def _limits_at(ta_val: float) -> dict[str, Any]:
                    d_ta = Decimal(str(ta_val))
                    pd_budget = max(Decimal(0), (d_tj - d_ta) / d_rth)
                    if d_drop > 0:
                        iout_th = _floor2((pd_budget / d_drop) * Decimal(1000))
                    else:
                        iout_th = iout_rated_ma
                    iout_comb = (
                        min(iout_th, iout_rated_ma)
                        if (iout_th is not None and iout_rated_ma is not None)
                        else (iout_th if iout_th is not None else iout_rated_ma)
                    )
                    vin_th = _floor2(d_vout + (pd_budget / (d_iout / Decimal(1000)))) if d_iout > 0 else vin_rec_max
                    vin_comb = (
                        min(vin_th, vin_rec_max)
                        if (vin_th is not None and vin_rec_max is not None)
                        else (vin_th if vin_th is not None else vin_rec_max)
                    )
                    tj_est = float(d_ta + d_pd * d_rth)
                    return {
                        "ambient_c": ta_val,
                        "pd_budget_w": round(float(pd_budget), 4),
                        "tj_est_at_board_load_c": round(tj_est, 2),
                        "thermal_pass_at_board_load": tj_est <= tj_max,
                        "iout_max_thermal_ma": iout_th,
                        "iout_max_combined_ma": iout_comb,
                        "vin_max_thermal_v": vin_th,
                        "vin_max_combined_v": vin_comb,
                    }

                corners = list(ambient_corners_c)
                if ambient is not None and ambient not in corners:
                    corners = sorted(set([*corners, ambient]))
                for ta_c in corners:
                    ambient_derating_curve.append(_limits_at(ta_c))

                if ambient is not None:
                    at_board = _limits_at(ambient)
                    cand_tj_est_at_board = at_board["tj_est_at_board_load_c"]
                    iout_max_thermal_at_board_ta_ma = at_board["iout_max_thermal_ma"]
                    iout_max_combined_at_board_ta_ma = at_board["iout_max_combined_ma"]
                    vin_max_thermal_at_board_ta_v = at_board["vin_max_thermal_v"]
                    vin_max_combined_at_board_ta_v = at_board["vin_max_combined_v"]

            if ambient is not None and tj_max is not None and d_pd > 0:
                d_delta_t = Decimal(str(tj_max)) - Decimal(str(ambient))
                required_candidate_rtheta_ja_max_c_per_w = (
                    _floor2(d_delta_t / d_pd) if d_delta_t > 0 else 0.0
                )

    # 无量纲利用率（统一使用 signoff_engine 真实 check_id，且热利用率采用与温标零点无关的温升比值）
    utilization_by_check: dict[str, float] = {}
    if vin is not None and vin_rec_max and vin_rec_max > 0:
        utilization_by_check["vin_rec_max"] = round((vin / vin_rec_max) * 100.0, 2)
    if vin is not None and vin_abs_max and vin_abs_max > 0:
        utilization_by_check["vin_abs_max"] = round((vin / vin_abs_max) * 100.0, 2)
    if vin_min is not None and vin_min > 0 and vin_rec_min is not None:
        utilization_by_check["vin_rec_min"] = round((vin_rec_min / vin_min) * 100.0, 2)
    if iout is not None and iout_rated_ma and iout_rated_ma > 0:
        utilization_by_check["iout_max"] = round((iout / iout_rated_ma) * 100.0, 2)
    if vin_min is not None and vin_min > 0 and vout is not None and vdo_v is not None:
        utilization_by_check["dropout"] = round(((vout + vdo_v) / vin_min) * 100.0, 2)
    if condition.cout_effective_uf is not None and condition.cout_effective_uf > 0 and cout_min_uf is not None:
        utilization_by_check["cout_stability"] = round((cout_min_uf / condition.cout_effective_uf) * 100.0, 2)
    elif condition.cout_effective_uf == 0 and cout_min_uf is not None and cout_min_uf > 0:
        utilization_by_check["cout_stability"] = 999.99
    en_utils: list[float] = []
    if condition.en_high_min_v is not None and ven_ih_min is not None and ven_ih_min > 0:
        if condition.en_high_min_v > 0:
            en_utils.append((ven_ih_min / condition.en_high_min_v) * 100.0)
        else:
            en_utils.append(999.99)
    ven_rec_max = _param_in(candidate, "ven_rec_max", "V")
    if condition.en_high_min_v is not None and ven_rec_max and ven_rec_max > 0:
        en_utils.append((condition.en_high_min_v / ven_rec_max) * 100.0)
    if condition.en_low_max_v is not None and ven_il_max and ven_il_max > 0:
        en_utils.append((condition.en_low_max_v / ven_il_max) * 100.0)
    if en_utils:
        utilization_by_check["en_threshold"] = round(max(en_utils), 2)
    if "thermal_tj" in checks_by_id and cand_tj_est_at_board is not None and tj_max is not None and ambient is not None:
        allowed_rise = tj_max - ambient
        actual_rise = max(0.0, cand_tj_est_at_board - ambient)
        utilization_by_check["thermal_tj"] = (
            round((actual_rise / allowed_rise) * 100.0, 2) if allowed_rise > 0 else 999.99
        )

    # 联合可行域约束求解（所有单变量调整建议必须经完整签核引擎二次复算通过才允许宣称 True！）
    vin_floor_candidates: list[tuple[float, str]] = []
    if vin_min is not None:
        vin_floor_candidates.append((vin_min, f"condition.vin_min_v={vin_min:g} V"))
    if vout is not None and vdo_v is not None:
        vin_floor_candidates.append((round(vout + vdo_v, 4), f"VOUT+VDO={vout + vdo_v:g} V"))
    if vin_rec_min is not None:
        vin_floor_candidates.append((vin_rec_min, f"candidate.vin_rec_min={vin_rec_min:g} V"))
    vin_floor_v: Optional[float] = None
    vin_floor_source: Optional[str] = None
    if vin_floor_candidates:
        vin_floor_v, vin_floor_source = max(vin_floor_candidates, key=lambda x: x[0])

    conflicting_constraints: list[str] = []
    feasible_by_lowering_vin_only: Optional[bool] = None
    if vin_max_combined_at_board_ta_v is not None and ambient is not None:
        if vin_floor_v is not None and vin_max_combined_at_board_ta_v < vin_floor_v:
            feasible_by_lowering_vin_only = False
            conflicting_constraints.append(
                f"热学输入上限 {vin_max_combined_at_board_ta_v:g} V < 最低输入下限 {vin_floor_v:g} V（来自 {vin_floor_source}），单靠降输入电压可行域为空"
            )
        else:
            trial_vin_cond = condition.model_copy(update={"vin_max_v": vin_max_combined_at_board_ta_v})
            trial_vin_sr = _apply_context_provenance_gate(
                original,
                context,
                evaluate_ldo_substitution(
                    original, candidate, trial_vin_cond, context, require_thermal_check=require_thermal_check,
                ),
            )
            feasible_by_lowering_vin_only = trial_vin_sr.status == SignOffStatus.PASS
            if not feasible_by_lowering_vin_only:
                rem = [ck.check_id for ck in trial_vin_sr.checks if ck.status != SignOffStatus.PASS]
                conflicting_constraints.append(
                    f"即使将输入上限降至 {vin_max_combined_at_board_ta_v:g} V，仍有未通过项（{', '.join(rem)}），单靠降压不可行"
                )

    feasible_by_lowering_iout_only: Optional[bool] = None
    if iout_max_combined_at_board_ta_ma is not None and ambient is not None:
        if iout_max_combined_at_board_ta_ma <= 0:
            feasible_by_lowering_iout_only = False
            conflicting_constraints.append("当前环温下热学允许电流已降至 0 mA，单靠限流不可行")
        else:
            trial_iout_cond = condition.model_copy(update={"iout_max_ma": iout_max_combined_at_board_ta_ma})
            trial_iout_sr = _apply_context_provenance_gate(
                original,
                context,
                evaluate_ldo_substitution(
                    original, candidate, trial_iout_cond, context, require_thermal_check=require_thermal_check,
                ),
            )
            feasible_by_lowering_iout_only = trial_iout_sr.status == SignOffStatus.PASS
            if not feasible_by_lowering_iout_only:
                rem = [ck.check_id for ck in trial_iout_sr.checks if ck.status != SignOffStatus.PASS]
                conflicting_constraints.append(
                    f"即使将负载电流降至 {iout_max_combined_at_board_ta_ma:g} mA，仍有未通过项（{', '.join(rem)}），单靠限流不可行"
                )

    joint_feasibility = {
        "feasible_at_current_condition": signoff.status == SignOffStatus.PASS,
        "vin_lower_bound_v": vin_floor_v,
        "vin_lower_bound_source": vin_floor_source,
        "feasible_by_lowering_vin_only": feasible_by_lowering_vin_only,
        "feasible_by_lowering_iout_only": feasible_by_lowering_iout_only,
        "required_candidate_rtheta_ja_max_c_per_w": required_candidate_rtheta_ja_max_c_per_w,
        "conflicting_constraints": conflicting_constraints,
    }

    # 原设计基线风险与替换净变化（同时捕获原件自身 REJECT 与 MANUAL_REVIEW 缺证）
    orig_rejects = sorted({c.check_id for c in orig_signoff.checks if c.status == SignOffStatus.REJECT})
    orig_reviews = sorted({c.check_id for c in orig_signoff.checks if c.status == SignOffStatus.MANUAL_REVIEW})
    cand_rejects = sorted({c.check_id for c in signoff.checks if c.status == SignOffStatus.REJECT})
    baseline_risk_notes: list[str] = []
    if orig_rejects:
        baseline_risk_notes.append(
            f"原件 {original.part_number} 在当前工况下自身存在越限项：{', '.join(orig_rejects)}。"
        )
    if orig_reviews:
        baseline_risk_notes.append(
            f"原件 {original.part_number} 基线签核存在未补齐缺证（MANUAL_REVIEW：{', '.join(orig_reviews)}），补齐前不可视作已放行基线。"
        )
    if (
        orig_ta_max_safe_c is not None
        and orig_tj_est_at_25c is not None
        and orig_tj_max is not None
        and orig_rtheta is not None
        and orig_ta_max_safe_c < 25.0
    ):
        baseline_risk_notes.append(
            f"原设计基线热风险提示：按原件手册 JEDEC 参考板 RθJA={orig_rtheta:g} °C/W 估算，"
            f"{original.part_number} 在当前工况下最高允许环温仅 {orig_ta_max_safe_c:.2f} °C"
            f"（25 °C 稳态估算结温 {orig_tj_est_at_25c:.2f} °C > TJ_max {orig_tj_max:g} °C）；"
            "即使拒绝替换并保留原件，仍须结合实板铺铜散热与负载占空比复核原设计热裕量。"
        )
    original_baseline = {
        "part_number": original.part_number,
        "verdict": orig_signoff.status.value,
        "signoff_scope": orig_signoff.signoff_scope,
        "failed_checks": orig_rejects,
        "review_checks": orig_reviews,
        "rtheta_ja_c_per_w": orig_rtheta,
        "tj_max_c": orig_tj_max,
        "ta_max_safe_c": orig_ta_max_safe_c,
        "tj_est_at_25c": orig_tj_est_at_25c,
        "has_baseline_risk": bool(orig_rejects or orig_reviews or baseline_risk_notes),
        "baseline_risk_notes": baseline_risk_notes,
    }

    new_risks = sorted(set(cand_rejects) - set(orig_rejects))
    resolved_risks = sorted(set(orig_rejects) - set(cand_rejects))
    persistent_risks = sorted(set(cand_rejects) & set(orig_rejects))
    ta_delta_c = (
        round(ta_max_safe_c - orig_ta_max_safe_c, 2)
        if (ta_max_safe_c is not None and orig_ta_max_safe_c is not None)
        else None
    )
    substitution_delta = {
        "new_risks_introduced": new_risks,
        "baseline_risks_resolved": resolved_risks,
        "persistent_baseline_risks": persistent_risks,
        "ta_max_safe_delta_c": ta_delta_c,
        "summary": _build_delta_summary(
            original.part_number, candidate.part_number,
            orig_signoff.status.value, signoff.status.value,
            new_risks, resolved_risks, persistent_risks, ta_delta_c,
        ),
    }

    recommendations: list[str] = []
    if signoff.status == SignOffStatus.REJECT:
        for ck in signoff.checks:
            if ck.status != SignOffStatus.REJECT:
                continue
            if ck.check_id == "vin_rec_max":
                recommendations.append(
                    f"输入耐压越限（{ck.reason}）：保留原件 {original.part_number}，或改选推荐输入上限高于 {vin:g} V 的候选料（如 6.0 V/15 V 耐压级）。"
                )
            elif ck.check_id == "thermal_tj":
                rtheta_hint = (
                    f"改选 RθJA ≤ {required_candidate_rtheta_ja_max_c_per_w:g} °C/W 的更低热阻封装（如 WSON/DFN 带散热焊盘或 SOT-223）或同步降压 DC-DC"
                    if required_candidate_rtheta_ja_max_c_per_w is not None and required_candidate_rtheta_ja_max_c_per_w > 0
                    else "改用更低热阻封装或同步降压 DC-DC 方案"
                )
                if ambient is not None and iout_max_combined_at_board_ta_ma is not None and vin_max_combined_at_board_ta_v is not None:
                    vin_below_floor = vin_floor_v is not None and vin_max_combined_at_board_ta_v < vin_floor_v - 1e-9
                    if vin_below_floor:
                        iout_part = (
                            f"须将负载降至 ≤ {iout_max_combined_at_board_ta_ma:g} mA，或{rtheta_hint}。"
                            if feasible_by_lowering_iout_only is True
                            else f"单靠限流亦无法满足全部约束，须先消除非热学越限并同步将负载降至 ≤ {iout_max_combined_at_board_ta_ma:g} mA 或{rtheta_hint}。"
                        )
                        extra = (
                            f"在 {ambient:g} °C 下按热学反推最高输入仅 {vin_max_combined_at_board_ta_v:g} V，"
                            f"低于当前供电下限 {vin_floor_v:g} V（单靠降输入电压联合可行域为空）；{iout_part}"
                        )
                    elif feasible_by_lowering_vin_only is False and feasible_by_lowering_iout_only is False:
                        extra = (
                            f"在 {ambient:g} °C 下热学反推上限为 VIN ≤ {vin_max_combined_at_board_ta_v:g} V / "
                            f"IOUT ≤ {iout_max_combined_at_board_ta_ma:g} mA，但因同时存在其他非热学越限项，"
                            f"单独降压或单独限流均无法通过签核；须先消除非热学越限并配合{rtheta_hint}。"
                        )
                    elif feasible_by_lowering_vin_only is False:
                        extra = (
                            f"在 {ambient:g} °C 下单靠降输入电压无法通过签核；"
                            f"须将负载降至 ≤ {iout_max_combined_at_board_ta_ma:g} mA，或{rtheta_hint}。"
                        )
                    elif feasible_by_lowering_iout_only is False:
                        extra = (
                            f"在 {ambient:g} °C 下单靠限流无法通过签核；"
                            f"须将最高输入降至 ≤ {vin_max_combined_at_board_ta_v:g} V，或{rtheta_hint}。"
                        )
                    else:
                        extra = (
                            f"在 {ambient:g} °C 下须将负载降至 ≤ {iout_max_combined_at_board_ta_ma:g} mA，"
                            f"或将最高输入降至 ≤ {vin_max_combined_at_board_ta_v:g} V，或{rtheta_hint}。"
                        )
                else:
                    extra = f"请降低压差/负载电流，或{rtheta_hint}。"
                recommendations.append(f"结温热裕量越限：{extra}")
            elif ck.check_id == "pinout_package":
                recommendations.append("封装或引脚定义不兼容：禁止直接替换，须重新选型同脚序料号或修改 PCB 走线。")
            else:
                recommendations.append(f"{ck.title} 越限（{ck.reason}）：不建议直接替换。")
    elif signoff.status == SignOffStatus.MANUAL_REVIEW:
        gaps = [g for ck in signoff.checks for g in ck.missing_evidence]
        recommendations.append(f"当前待人工补证，缺失项：{', '.join(dict.fromkeys(gaps))}。补齐后可重新签核。")
    elif ta_max_safe_c is not None and ambient is None:
        recommendations.append(
            f"电气初筛通过，但按手册 JEDEC RθJA={rtheta:g} °C/W 反推最高允许环温仅 {ta_max_safe_c:.2f} °C，"
            "量产前请补充真实板级最高环温 ambient_temp_max_c 做热核验。"
        )
    else:
        recommendations.append("当前工况位于电气与热学安全工作包络内，可进入沙箱 ECO 预检。")

    if original_baseline["has_baseline_risk"]:
        recommendations.extend(baseline_risk_notes)

    return {
        "ok": True,
        "category": "ldo",
        "refdes": condition.refdes,
        "original_part": original.part_number,
        "candidate_part": candidate.part_number,
        "verdict": signoff.status.value,
        "signoff_scope": signoff.signoff_scope,
        "tightest_bottleneck": _tightest_check(signoff, utilization_by_check),
        "original_baseline": original_baseline,
        "substitution_delta": substitution_delta,
        "joint_feasibility": joint_feasibility,
        "envelope": {
            "pd_est_w": pd_w,
            "rtheta_ja_c_per_w": rtheta,
            "tj_max_c": tj_max,
            "ta_max_safe_c": ta_max_safe_c,
            "board_ambient_c": ambient,
            "iout_rated_max_ma": iout_rated_ma,
            "iout_max_thermal_at_board_ta_ma": iout_max_thermal_at_board_ta_ma,
            "iout_max_combined_at_board_ta_ma": iout_max_combined_at_board_ta_ma,
            "vin_rec_max_v": vin_rec_max,
            "vin_abs_max_v": vin_abs_max,
            "vin_max_thermal_at_board_ta_v": vin_max_thermal_at_board_ta_v,
            "vin_max_combined_at_board_ta_v": vin_max_combined_at_board_ta_v,
            "required_candidate_rtheta_ja_max_c_per_w": required_candidate_rtheta_ja_max_c_per_w,
            "utilization_pct": utilization_by_check,
            "margins": {
                cid: {"margin": ck.margin, "unit": ck.unit, "status": ck.status.value}
                for cid, ck in checks_by_id.items()
                if ck.margin is not None
            },
        },
        "ambient_derating_curve": ambient_derating_curve,
        "missing_for_envelope": missing_for_envelope,
        "thermal_basis_note": "热学反推基于原厂手册 JEDEC 标准板 RθJA 一阶稳态模型，不替代整板实测温升、铺铜热仿真或脉冲占空比分析。",
        "warnings": signoff.warnings,
        "recommendations": recommendations,
    }


def analyze_mosfet_envelope(
    original: DeviceSpecSheet,
    candidate: DeviceSpecSheet,
    condition: MosfetOperatingCondition,
    context: Optional[RefdesContext] = None,
) -> dict[str, Any]:
    """反推功率 MOSFET 候选件在目标位号上的确定性安全工作包络、原设计基线风险与瓶颈利用率。"""
    signoff = _apply_context_provenance_gate(
        original, context, evaluate_mosfet_substitution(original, candidate, condition, context),
    )
    orig_signoff = _apply_context_provenance_gate(
        original, context, evaluate_mosfet_substitution(original, original, condition, context),
    )
    checks_by_id = {c.check_id: c for c in signoff.checks}

    vds_rating = _param_in(candidate, "vds_max", "V")
    vgs_rating = _param_in(candidate, "vgs_max", "V")
    vgs_th_max = _param_in(candidate, "vgs_th_max", "V")
    rds_check = checks_by_id.get("rds_on_power")
    id_check = checks_by_id.get("id_max")
    selected_tier = rds_check.selected_rds_on_tier if rds_check else None

    irms = condition.id_rms_a if condition.id_rms_a is not None else condition.id_max_a
    pd_est_w = rds_check.pd_est_w if rds_check else None
    pd_limit_w: Optional[float] = None
    if rds_check and rds_check.margin is not None and pd_est_w is not None:
        pd_limit_w = round(pd_est_w + rds_check.margin, 6)

    id_limit_a: Optional[float] = None
    if id_check and id_check.margin is not None and condition.id_max_a is not None:
        id_limit_a = round(condition.id_max_a + id_check.margin, 6)

    id_rms_max_by_pd_a: Optional[float] = None
    rds_on_max_budget_mohm: Optional[float] = None
    with localcontext() as ctx:
        ctx.prec = 64
        if pd_limit_w is not None and pd_limit_w >= 0 and selected_tier and selected_tier.rds_on_max_mohm > 0:
            rds_ohm = Decimal(str(selected_tier.rds_on_max_mohm)) / Decimal(1000)
            id_rms_max_by_pd_a = _floor2((Decimal(str(pd_limit_w)) / rds_ohm).sqrt())
        if pd_limit_w is not None and pd_limit_w >= 0 and irms is not None and irms > 0:
            d_irms = Decimal(str(irms))
            rds_on_max_budget_mohm = _floor2((Decimal(str(pd_limit_w)) / (d_irms * d_irms)) * Decimal(1000))

    utilization_by_check: dict[str, float] = {}
    vds_util_pct = (
        round((condition.vds_max_v / vds_rating) * 100.0, 2)
        if (condition.vds_max_v is not None and vds_rating and vds_rating > 0)
        else None
    )
    if vds_util_pct is not None:
        utilization_by_check["vds_max"] = vds_util_pct
    if condition.vgs_drive_max_v is not None and vgs_rating and vgs_rating > 0:
        utilization_by_check["vgs_max"] = round((abs(condition.vgs_drive_max_v) / vgs_rating) * 100.0, 2)
    if condition.id_max_a is not None and id_limit_a and id_limit_a > 0:
        utilization_by_check["id_max"] = round((condition.id_max_a / id_limit_a) * 100.0, 2)
    if pd_est_w is not None and pd_limit_w and pd_limit_w > 0:
        utilization_by_check["rds_on_power"] = round((pd_est_w / pd_limit_w) * 100.0, 2)
    if condition.vgs_drive_min_v is not None and condition.vgs_drive_min_v > 0 and vgs_th_max is not None:
        utilization_by_check["vgs_th"] = round((vgs_th_max / condition.vgs_drive_min_v) * 100.0, 2)

    orig_rejects = sorted({c.check_id for c in orig_signoff.checks if c.status == SignOffStatus.REJECT})
    orig_reviews = sorted({c.check_id for c in orig_signoff.checks if c.status == SignOffStatus.MANUAL_REVIEW})
    cand_rejects = sorted({c.check_id for c in signoff.checks if c.status == SignOffStatus.REJECT})
    baseline_risk_notes: list[str] = []
    if orig_rejects:
        baseline_risk_notes.append(f"原件 {original.part_number} 在当前工况下自身存在越限项：{', '.join(orig_rejects)}。")
    if orig_reviews:
        baseline_risk_notes.append(
            f"原件 {original.part_number} 基线签核存在未补齐缺证（MANUAL_REVIEW：{', '.join(orig_reviews)}），补齐前不可视作已放行基线。"
        )
    original_baseline = {
        "part_number": original.part_number,
        "verdict": orig_signoff.status.value,
        "signoff_scope": orig_signoff.signoff_scope,
        "failed_checks": orig_rejects,
        "review_checks": orig_reviews,
        "has_baseline_risk": bool(orig_rejects or orig_reviews),
        "baseline_risk_notes": baseline_risk_notes,
    }
    new_risks = sorted(set(cand_rejects) - set(orig_rejects))
    resolved_risks = sorted(set(orig_rejects) - set(cand_rejects))
    persistent_risks = sorted(set(cand_rejects) & set(orig_rejects))
    substitution_delta = {
        "new_risks_introduced": new_risks,
        "baseline_risks_resolved": resolved_risks,
        "persistent_baseline_risks": persistent_risks,
        "summary": _build_delta_summary(
            original.part_number, candidate.part_number,
            orig_signoff.status.value, signoff.status.value,
            new_risks, resolved_risks, persistent_risks,
        ),
    }

    recommendations: list[str] = []
    if signoff.status == SignOffStatus.REJECT:
        for ck in signoff.checks:
            if ck.status == SignOffStatus.REJECT:
                recommendations.append(f"{ck.title} 越限（{ck.reason}）：保留原件 {original.part_number} 或更换更高规格候选 MOSFET。")
    elif signoff.status == SignOffStatus.MANUAL_REVIEW:
        gaps = [g for ck in signoff.checks for g in ck.missing_evidence]
        recommendations.append(
            f"当前为人工复核，缺证项：{', '.join(dict.fromkeys(gaps))}。如已核实原厂资料可通过 apply_manual_attestations 补录核验记录后重算。"
        )
    else:
        recommendations.append("当前工况位于 MOSFET 安全工作包络内，可进入沙箱 ECO 预检。")
    if baseline_risk_notes:
        recommendations.extend(baseline_risk_notes)

    return {
        "ok": True,
        "category": "mosfet",
        "refdes": condition.refdes,
        "original_part": original.part_number,
        "candidate_part": candidate.part_number,
        "verdict": signoff.status.value,
        "signoff_scope": signoff.signoff_scope,
        "tightest_bottleneck": _tightest_check(signoff, utilization_by_check),
        "original_baseline": original_baseline,
        "substitution_delta": substitution_delta,
        "envelope": {
            "vds_rating_v": vds_rating,
            "vds_utilization_pct": vds_util_pct,
            "vgs_rating_v": vgs_rating,
            "selected_vgs_test_v": selected_tier.vgs_test_v if selected_tier else None,
            "selected_rds_on_max_mohm": selected_tier.rds_on_max_mohm if selected_tier else None,
            "selected_rds_temp_condition": selected_tier.temperature_condition if selected_tier else None,
            "pd_est_w": pd_est_w,
            "pd_limit_w": pd_limit_w,
            "id_rms_max_by_pd_a": id_rms_max_by_pd_a,
            "rds_on_max_budget_mohm": rds_on_max_budget_mohm,
            "id_margin_a": id_check.margin if id_check else None,
            "utilization_pct": utilization_by_check,
            "margins": {
                cid: {"margin": ck.margin, "unit": ck.unit, "status": ck.status.value}
                for cid, ck in checks_by_id.items()
                if ck.margin is not None
            },
        },
        "warnings": signoff.warnings,
        "recommendations": recommendations,
    }
