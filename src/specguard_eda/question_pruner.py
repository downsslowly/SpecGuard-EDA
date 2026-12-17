"""基于约束支配与字段依赖的确定性追问剪枝与优先级排序引擎（TOP 2 核心模块）。

核心目标：
在硬件替代料审查的工况起草阶段，杜绝“机械式逐字段盘问”：
1. 若候选器件对某位号已存在**本征硬冲突**（脚序冲突、原件/候选件自身标称输出电压不匹配、MOSFET 沟道极性冲突），
   该位号全部板级工况提问均为零决策杠杆，全部自动剪枝并说明剪枝原因；
   （注：若原件与候选件标称输出电压相同，仅因未确认的板级草案 `vout_expected_v` 与之不符触发 `vout_nom`，
   则不视作本征冲突，而保留 `vout_expected_v` 高优确认项！）
2. 若原理图网络名已初推出**硬越限触发项**（如 `VIN_5V80_B -> 5.80V > 5.50V` 或 `VBUS_24V -> 24V > 20V`），
   - 若该触发项尚未经工程师确认 → 仅保留 **1 条高优确认问项**（确认该轨最高压是否属实），
     其余全部非触发字段（EN 电平、有效电容、负载电流、环境温度等）受硬越限支配，全部自动剪枝；
   - 若该触发项已由工程师确认 → 该位号剩余提问数量直接降为 **0 条**；
3. 对仍有通过可能的位号，按决策杠杆对剩余问题分级排序：
   - Tier 1 (`CRITICAL_DECISION_BLOCKER`)：当前导致 `MANUAL_REVIEW` 的必填缺证字段；
   - Tier 2 (`THERMAL_HIGH_RISK`)：`ambient_temp_max_c`（并在 `Ta_max < 65°C` 时给出精确热警戒值）；
   - Tier 3 (`CONFIRM_INFERRED_DRAFT`)：已由拓扑初推、仅需工程师一键复核的字段；
   - Tier 4 (`OPTIONAL_ENRICHMENT`)：非阻塞补充字段。
"""
from __future__ import annotations

from typing import Any, Optional

from specguard_eda.datasheet_evidence import quantity_in
from specguard_eda.models import (
    DeviceSpecSheet,
    normalize_refdes_contexts,
    MosfetOperatingCondition,
    OperatingCondition,
    RefdesContext,
    SignOffStatus,
)
from specguard_eda.multi_category_signoff import evaluate_mosfet_substitution
from specguard_eda.signoff_engine import evaluate_ldo_substitution

_INTRINSIC_LDO_CHECKS = frozenset({"pinout_package"})
_INTRINSIC_MOSFET_CHECKS = frozenset({"pinout_package", "channel_polarity"})

_CHECK_TO_TRIGGER_FIELDS: dict[str, tuple[str, ...]] = {
    "vout_nom": ("vout_expected_v",),
    "vin_rec_max": ("vin_max_v",),
    "vin_rec_min": ("vin_min_v",),
    "iout_max": ("iout_max_ma",),
    "dropout": ("vin_min_v", "vout_expected_v", "iout_max_ma"),
    "en_threshold": ("en_high_min_v", "en_low_max_v"),
    "cout_stability": ("cout_effective_uf", "cout_nominal_uf"),
    "thermal_tj": ("ambient_temp_max_c", "vin_max_v", "iout_max_ma"),
    "vds_max": ("vds_max_v",),
    "vgs_max": ("vgs_drive_max_v",),
    "id_max": ("id_max_a",),
    "vgs_th_turnon": ("vgs_drive_min_v",),
    "rds_on_power": ("id_rms_a", "id_max_a", "vgs_drive_min_v", "pd_budget_w"),
}

_DEFAULT_FIELD_PROMPTS: dict[str, str] = {
    "vin_min_v": "最低输入电压 VIN_min (V)",
    "vin_max_v": "最高输入电压 VIN_max (V)",
    "vout_expected_v": "期望输出电压 VOUT (V)",
    "iout_max_ma": "最大持续负载电流 IOUT_max (mA)",
    "en_high_min_v": "EN 使能高电平下限 EN_high_min (V)",
    "en_low_max_v": "EN 关断低电平上限 EN_low_max (V)",
    "cout_nominal_uf": "输出电容标称容量 COUT_nominal (µF)",
    "cout_effective_uf": "输出电容偏压/温度/容差降额后有效容量 COUT_effective (µF)",
    "ambient_temp_max_c": "板级最高环境温度 ambient_temp_max_c (°C)",
    "channel": "MOSFET 沟道极性 (N / P)",
    "vds_max_v": "漏源最高电压 VDS_max (V)",
    "id_max_a": "最大持续漏极电流 ID_max (A)",
    "id_rms_a": "导通有效电流 ID_rms (A，省略时按 ID_max 估算)",
    "vgs_drive_min_v": "栅极驱动最低高电平 VGS_drive_min (V)",
    "vgs_drive_max_v": "栅极驱动最高电压 VGS_drive_max (V)",
    "pd_budget_w": "允许稳态功耗预算 PD_budget (W，可选)",
}


def _extract_condition_missing_fields(missing_evidence: list[str]) -> set[str]:
    fields: set[str] = set()
    for gap in missing_evidence:
        if gap.startswith("condition."):
            fields.add(gap.split(".", 1)[1])
    return fields


def prune_and_rank_follow_up_questions(
    drafts: list[dict[str, Any]],
    *,
    original_sheet: Optional[DeviceSpecSheet] = None,
    candidate_sheet: Optional[DeviceSpecSheet] = None,
    known_conditions: Optional[dict[str, dict[str, Any]]] = None,
    contexts_by_refdes: Optional[dict[str, RefdesContext]] = None,
    field_prompts: Optional[dict[str, str]] = None,
    require_thermal_check: bool = False,
) -> dict[str, Any]:
    """基于最小信息增益原则对工况追问列表进行确定性剪枝与优先级排序。"""
    prompts_map = {**_DEFAULT_FIELD_PROMPTS, **(field_prompts or {})}
    known_map = known_conditions or {}
    ctx_map = normalize_refdes_contexts(contexts_by_refdes)

    naive_total = 0
    minimal_total = 0
    pruned_total = 0
    per_refdes_results: list[dict[str, Any]] = []
    early_rejected_refdes: list[str] = []
    actionable_refdes: list[str] = []

    for draft in drafts:
        ref = str(draft["refdes"]).strip()
        kind = str(draft["category"])
        inferred = dict(draft.get("inferred_fields") or {})
        base_cond = dict(draft.get("condition") or {})
        confirmed_overrides = dict(known_map.get(ref) or {})
        confirmed_fields = {
            k for k, v in confirmed_overrides.items()
            if k not in ("refdes", "source_note") and v is not None
        }
        merged_cond = {**base_cond, **{k: v for k, v in confirmed_overrides.items() if v is not None}}
        unconfirmed = [
            f for f in draft.get("unconfirmed_fields", [])
            if f not in confirmed_fields
        ]
        naive_total += len(unconfirmed)

        # 若已加载原件与候选件手册，执行一次确定性局部证据预检以计算每个未确认字段的信息增益
        preview_status: Optional[str] = None
        rejected_checks: list[dict[str, Any]] = []
        blocking_condition_fields: set[str] = set()
        ta_max_safe_c: Optional[float] = None
        intrinsic_rejects: list[str] = []
        trigger_fields: set[str] = set()

        if original_sheet is not None and candidate_sheet is not None:
            ctx = ctx_map.get(ref)
            if kind == "mosfet":
                cond_obj = MosfetOperatingCondition(**{
                    k: v for k, v in merged_cond.items()
                    if k in MosfetOperatingCondition.model_fields
                })
                sr = evaluate_mosfet_substitution(original_sheet, candidate_sheet, cond_obj, ctx)
                intrinsic_set = _INTRINSIC_MOSFET_CHECKS
            else:
                cond_obj = OperatingCondition(**{
                    k: v for k, v in merged_cond.items()
                    if k in OperatingCondition.model_fields
                })
                sr = evaluate_ldo_substitution(
                    original_sheet, candidate_sheet, cond_obj, ctx,
                    require_thermal_check=require_thermal_check,
                )
                ta_max_safe_c = sr.max_safe_ambient_c
                intrinsic_set = _INTRINSIC_LDO_CHECKS

            preview_status = sr.status.value
            vout_intrinsic_mismatch = False
            if kind != "mosfet":
                orig_vout = original_sheet.params.get("vout_nom")
                cand_vout = candidate_sheet.params.get("vout_nom")
                if (
                    orig_vout is not None
                    and cand_vout is not None
                    and orig_vout.value is not None
                    and cand_vout.value is not None
                ):
                    orig_v = quantity_in(orig_vout.value, orig_vout.unit, "V")
                    cand_v = quantity_in(cand_vout.value, cand_vout.unit, "V")
                    if orig_v is not None and cand_v is not None and abs(orig_v - cand_v) > 1e-6:
                        vout_intrinsic_mismatch = True

            for ck in sr.checks:
                if ck.status == SignOffStatus.REJECT:
                    rejected_checks.append({
                        "check_id": ck.check_id,
                        "title": ck.title,
                        "reason": ck.reason,
                        "formula": ck.formula,
                    })
                    if ck.check_id in intrinsic_set or (ck.check_id == "vout_nom" and vout_intrinsic_mismatch):
                        intrinsic_rejects.append(ck.check_id)
                    else:
                        for tf in _CHECK_TO_TRIGGER_FIELDS.get(ck.check_id, ()):
                            trigger_fields.add(tf)
                elif ck.status == SignOffStatus.MANUAL_REVIEW:
                    blocking_condition_fields.update(_extract_condition_missing_fields(ck.missing_evidence))

        active_questions: list[dict[str, Any]] = []
        pruned_questions: list[dict[str, Any]] = []

        if preview_status == "REJECT":
            early_rejected_refdes.append(ref)
            if intrinsic_rejects:
                # 器件本征硬冲突（脚序/输出电压/沟道极性）：全部板级工况提问信息增益=0，全量剪枝
                reason_s = (
                    f"候选已因本征硬冲突（{', '.join(intrinsic_rejects)}）确定 REJECT，"
                    "任何板级工况数值均无法翻转结论（信息增益 = 0），已自动剪枝。"
                )
                for fname in unconfirmed:
                    pruned_questions.append({
                        "field": fname,
                        "information_gain": "ZERO_DOMINATED_BY_INTRINSIC_REJECT",
                        "prune_reason": reason_s,
                    })
            else:
                # 拓扑初推或已确认工况已触发硬越限：仅保留未确认的“触发字段”作 1 次复核，其余全剪枝
                rej_ids = ", ".join(r["check_id"] for r in rejected_checks)
                for fname in unconfirmed:
                    desc = prompts_map.get(fname, f"确认 {fname}")
                    if fname in trigger_fields:
                        val = merged_cond.get(fname)
                        active_questions.append({
                            "field": fname,
                            "priority": 1,
                            "tier": "VERIFY_HARD_REJECT_TRIGGER",
                            "status": "inferred_needs_confirm" if fname in inferred else "missing_required_or_optional",
                            "draft_value": val,
                            "basis": inferred.get(fname),
                            "information_gain": "HIGH_DECISION_TERMINATOR",
                            "question": (
                                f"【高优一票否决复核】请确认 {ref} 的 {desc} 是否确为 {val}；"
                                f"若属实则触发 {rej_ids} 硬越限（直接 REJECT），其余参数无需再测。"
                            ),
                        })
                    else:
                        pruned_questions.append({
                            "field": fname,
                            "information_gain": "ZERO_DOMINATED_BY_HARD_REJECT",
                            "prune_reason": (
                                f"受 {rej_ids} 硬越限支配，在触发边界未消除前回答 {fname} 无法改变 REJECT 结论（信息增益 = 0），已自动剪枝。"
                            ),
                        })
        else:
            actionable_refdes.append(ref)
            for fname in unconfirmed:
                desc = prompts_map.get(fname, f"确认 {fname}")
                is_inferred = fname in inferred
                val = merged_cond.get(fname)
                if fname in blocking_condition_fields and not is_inferred:
                    prio, tier, ig = 1, "CRITICAL_DECISION_BLOCKER", "HIGH_UNBLOCKS_VERDICT"
                    q_text = f"【必填阻塞项】请提供 {ref} 的 {desc}（当前导致 MANUAL_REVIEW）"
                elif fname == "ambient_temp_max_c":
                    prio, tier = 2, "THERMAL_HIGH_RISK"
                    if ta_max_safe_c is not None and ta_max_safe_c < 65.0:
                        prio = 1
                        ig = "HIGH_THERMAL_RISK"
                        q_text = (
                            f"【热风险优先项】按手册参考热阻估算 {ref} 最高允许环温仅 {ta_max_safe_c:.2f} °C，"
                            f"请优先提供 {desc}"
                        )
                    else:
                        ig = "MEDIUM_THERMAL_CLOSURE"
                        q_text = f"请提供 {ref} 的 {desc}（用于完成第 10 项结温热裕量签核）"
                elif is_inferred:
                    prio, tier, ig = 3, "CONFIRM_INFERRED_DRAFT", "LOW_FAST_CONFIRM"
                    q_text = f"请快速复核 {ref} 的 {desc}（拓扑初推为 {val}）"
                else:
                    prio, tier, ig = 4, "OPTIONAL_ENRICHMENT", "LOW_OPTIONAL"
                    q_text = f"请提供 {ref} 的 {desc}"
                active_questions.append({
                    "field": fname,
                    "priority": prio,
                    "tier": tier,
                    "status": "inferred_needs_confirm" if is_inferred else "missing_required_or_optional",
                    "draft_value": val,
                    "basis": inferred.get(fname),
                    "information_gain": ig,
                    "question": q_text,
                })
            active_questions.sort(key=lambda item: (item["priority"], item["field"]))

        minimal_total += len(active_questions)
        pruned_total += len(pruned_questions)
        if len(active_questions) == 0:
            if not unconfirmed:
                zero_reason = "all_fields_confirmed"
            elif intrinsic_rejects:
                zero_reason = "intrinsic_reject"
            elif preview_status == "REJECT":
                zero_reason = "confirmed_hard_reject"
            else:
                zero_reason = "no_pending_questions"
        else:
            zero_reason = None
        per_refdes_results.append({
            "refdes": ref,
            "category": kind,
            "supply_net": draft.get("supply_net"),
            "output_net": draft.get("output_net"),
            "effective_condition": merged_cond,
            "decision_status_preview": preview_status,
            "zero_question_reason": zero_reason,
            "early_rejected_checks": rejected_checks,
            "ta_max_safe_c_preview": ta_max_safe_c,
            "naive_question_count": len(unconfirmed),
            "minimal_question_count": len(active_questions),
            "pruned_question_count": len(pruned_questions),
            "questions": active_questions,
            "pruned_questions": pruned_questions,
        })

    reduction_pct = round((pruned_total / naive_total) * 100.0, 2) if naive_total > 0 else 0.0
    return {
        "pruning_enabled": bool(original_sheet is not None and candidate_sheet is not None),
        "original_part": original_sheet.part_number if original_sheet else None,
        "candidate_part": candidate_sheet.part_number if candidate_sheet else None,
        "naive_question_count": naive_total,
        "minimal_question_count": minimal_total,
        "pruned_question_count": pruned_total,
        "question_reduction_pct": reduction_pct,
        "early_rejected_refdes": early_rejected_refdes,
        "actionable_refdes": actionable_refdes,
        "per_refdes": per_refdes_results,
    }
