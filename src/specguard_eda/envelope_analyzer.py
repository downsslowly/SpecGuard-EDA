"""确定性安全工作包络与边界敏感度反推引擎（LDO / MOSFET）。

基于已核验的原厂手册参数与签核引擎公式，反推每个位号的真实物理边界：
- LDO：给定负载反推最高允许环温 Ta_max（向下取整至 0.01 °C）、各标准环温档（25/45/65/85 °C）
  下的热学最大安全负载电流 Iout_max_thermal_ma、热学最高输入电压 vin_max_thermal_v 与最紧瓶颈项；
- MOSFET：给定驱动与环温反推稳态导通功耗极限下的最大有效电流 id_rms_max_by_pd_a、
  最大允许 RDS(on) 预算 rds_on_max_budget_mohm、耐压/电流利用率与最紧瓶颈项。

绝不凭空编造手册参数；缺少依据的参数一律保留 null 并明确列出待补证项。
"""
from __future__ import annotations

import math
from decimal import Decimal, localcontext
from typing import Any, Optional

from specguard_eda.datasheet_evidence import quantity_in
from specguard_eda.models import (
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


def _tightest_check(result: RefdesSignOffResult) -> Optional[dict[str, Any]]:
    rejected = [c for c in result.checks if c.status == SignOffStatus.REJECT]
    if rejected:
        worst = min(rejected, key=lambda c: (c.margin if c.margin is not None else float("-inf")))
        return {
            "check_id": worst.check_id,
            "title": worst.title,
            "status": worst.status.value,
            "margin": worst.margin,
            "unit": worst.unit,
            "reason": worst.reason,
        }
    with_margin = [c for c in result.checks if c.margin is not None]
    if with_margin:
        tight = min(with_margin, key=lambda c: c.margin)
        return {
            "check_id": tight.check_id,
            "title": tight.title,
            "status": tight.status.value,
            "margin": tight.margin,
            "unit": tight.unit,
            "reason": tight.reason,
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
            "reason": first.reason,
        }
    return None


def analyze_ldo_envelope(
    original: DeviceSpecSheet,
    candidate: DeviceSpecSheet,
    condition: OperatingCondition,
    context: Optional[RefdesContext] = None,
    *,
    require_thermal_check: bool = False,
    ambient_corners_c: tuple[float, ...] = _STANDARD_AMBIENTS_C,
) -> dict[str, Any]:
    """反推固定输出 LDO 候选件在目标位号上的确定性安全工作包络与敏感度。"""
    signoff = evaluate_ldo_substitution(
        original, candidate, condition, context, require_thermal_check=require_thermal_check,
    )
    checks_by_id = {c.check_id: c for c in signoff.checks}

    rtheta = _param_in(candidate, "rtheta_ja", "°C/W")
    tj_max = _param_in(candidate, "tj_max", "°C")
    vin_rec_max = _param_in(candidate, "vin_rec_max", "V")
    vin_abs_max = _param_in(candidate, "vin_abs_max", "V")
    iout_rated_ma = _param_in(candidate, "iout_max", "mA")

    vin = condition.vin_max_v
    vout = condition.vout_expected_v
    iout = condition.iout_max_ma
    ambient = condition.ambient_temp_max_c

    pd_w: Optional[float] = None
    ta_max_safe_c: Optional[float] = signoff.max_safe_ambient_c
    iout_max_thermal_at_board_ta_ma: Optional[float] = None
    iout_max_combined_at_board_ta_ma: Optional[float] = None
    vin_max_thermal_at_board_ta_v: Optional[float] = None
    vin_max_combined_at_board_ta_v: Optional[float] = None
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
                    iout_max_thermal_at_board_ta_ma = at_board["iout_max_thermal_ma"]
                    iout_max_combined_at_board_ta_ma = at_board["iout_max_combined_ma"]
                    vin_max_thermal_at_board_ta_v = at_board["vin_max_thermal_v"]
                    vin_max_combined_at_board_ta_v = at_board["vin_max_combined_v"]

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
                extra = (
                    f"在 {ambient:g} °C 下须将负载降至 ≤ {iout_max_combined_at_board_ta_ma:g} mA，"
                    f"或将最高输入降至 ≤ {vin_max_combined_at_board_ta_v:g} V，或改用更低热阻封装/DC-DC 降压。"
                    if (ambient is not None and iout_max_combined_at_board_ta_ma is not None
                        and vin_max_combined_at_board_ta_v is not None)
                    else "请降低压差/负载电流，或改用更低热阻封装/同步降压方案。"
                )
                recommendations.append(f"结温热失控越限：{extra}")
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

    return {
        "ok": True,
        "category": "ldo",
        "refdes": condition.refdes,
        "original_part": original.part_number,
        "candidate_part": candidate.part_number,
        "verdict": signoff.status.value,
        "signoff_scope": signoff.signoff_scope,
        "tightest_bottleneck": _tightest_check(signoff),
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
            "margins": {
                cid: {"margin": ck.margin, "unit": ck.unit, "status": ck.status.value}
                for cid, ck in checks_by_id.items()
                if ck.margin is not None
            },
        },
        "ambient_derating_curve": ambient_derating_curve,
        "missing_for_envelope": missing_for_envelope,
        "thermal_basis_note": "热学反推基于原厂手册 JEDEC 标准板 RθJA，不替代整板实测温升与铺铜热仿真。",
        "warnings": signoff.warnings,
        "recommendations": recommendations,
    }


def analyze_mosfet_envelope(
    original: DeviceSpecSheet,
    candidate: DeviceSpecSheet,
    condition: MosfetOperatingCondition,
    context: Optional[RefdesContext] = None,
) -> dict[str, Any]:
    """反推功率 MOSFET 候选件在目标位号上的确定性安全工作包络与敏感度。"""
    signoff = evaluate_mosfet_substitution(original, candidate, condition, context)
    checks_by_id = {c.check_id: c for c in signoff.checks}

    vds_rating = _param_in(candidate, "vds_max", "V")
    vgs_rating = _param_in(candidate, "vgs_max", "V")
    rds_check = checks_by_id.get("rds_on_power")
    id_check = checks_by_id.get("id_max")
    selected_tier = rds_check.selected_rds_on_tier if rds_check else None

    irms = condition.id_rms_a if condition.id_rms_a is not None else condition.id_max_a
    pd_est_w = rds_check.pd_est_w if rds_check else None
    pd_limit_w: Optional[float] = None
    if rds_check and rds_check.margin is not None and pd_est_w is not None:
        pd_limit_w = round(pd_est_w + rds_check.margin, 6)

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

    vds_util_pct = (
        round((condition.vds_max_v / vds_rating) * 100.0, 2)
        if (condition.vds_max_v is not None and vds_rating and vds_rating > 0)
        else None
    )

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

    return {
        "ok": True,
        "category": "mosfet",
        "refdes": condition.refdes,
        "original_part": original.part_number,
        "candidate_part": candidate.part_number,
        "verdict": signoff.status.value,
        "signoff_scope": signoff.signoff_scope,
        "tightest_bottleneck": _tightest_check(signoff),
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
            "margins": {
                cid: {"margin": ck.margin, "unit": ck.unit, "status": ck.status.value}
                for cid, ck in checks_by_id.items()
                if ck.margin is not None
            },
        },
        "warnings": signoff.warnings,
        "recommendations": recommendations,
    }
