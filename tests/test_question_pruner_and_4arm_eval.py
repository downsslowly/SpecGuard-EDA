"""TOP 2 回归测试：最小信息增益追问剪枝、四组对照评测框架（Arm A/B/C/D）与陌生非目录 LDO 盲测。"""
from __future__ import annotations

from pathlib import Path

import pytest

from specguard_eda.ablation_4arm import (
    FourArmCase,
    build_arm_b_context_prompt,
    render_4arm_comparison_markdown,
    run_4arm_offline_eval,
    summarize_frozen_arm_a_baseline,
    summarize_frozen_arm_b_open_book,
)
from specguard_eda.agent_runner import SpecGuardToolSession
from specguard_eda.datasheet_evidence import extract_datasheet
from specguard_eda.eprj3_parser import draft_conditions_from_snapshot, load_board_snapshot, locate_refdes_context
from specguard_eda.pdf_grounding import extract_mosfet_datasheet
from specguard_eda.question_pruner import prune_and_rank_follow_up_questions

REPO_ROOT = Path(__file__).resolve().parents[1]
DATASHEETS_DIR = REPO_ROOT / "datasheets"
CASES_DIR = REPO_ROOT / "cases"
CASE1_DIR = CASES_DIR / "Case1_Industrial_DualLDO_Board"
CASE2_DIR = CASES_DIR / "Case2_Dual_MOSFET_LoadSwitch_Board"


def test_question_pruner_prunes_u7_zero_gain_questions_and_ranks_u3_blockers():
    """Case 1 双位号（U3 5.25V + U7 5.80V）：U7 受 vin_rec_max 支配自动剪枝其余 7 项零增益问题。"""
    snap = load_board_snapshot(CASE1_DIR)
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")
    drafts = draft_conditions_from_snapshot(snap, ["U3", "U7"], category="ldo")
    ctxs = {r: locate_refdes_context(snap, r) for r in ("U3", "U7")}

    res = prune_and_rank_follow_up_questions(
        drafts, original_sheet=orig, candidate_sheet=cand, contexts_by_refdes=ctxs,
    )
    assert res["pruning_enabled"] is True
    assert res["early_rejected_refdes"] == ["U7"]
    assert res["actionable_refdes"] == ["U3"]
    assert res["pruned_question_count"] >= 7
    assert res["question_reduction_pct"] >= 38.0

    by_ref = {row["refdes"]: row for row in res["per_refdes"]}
    # U7 仅保留 1 条一票否决复核（vin_max_v），其余全部剪枝
    u7_q = by_ref["U7"]["questions"]
    assert [q["field"] for q in u7_q] == ["vin_max_v"]
    assert u7_q[0]["tier"] == "VERIFY_HARD_REJECT_TRIGGER"
    u7_pruned_fields = {p["field"] for p in by_ref["U7"]["pruned_questions"]}
    assert {"cout_effective_uf", "en_high_min_v", "iout_max_ma", "ambient_temp_max_c"} <= u7_pruned_fields

    # 若工程师已确认 U7 vin_max_v=5.80V，则 U7 剩余提问数量彻底归零！
    res_confirmed = prune_and_rank_follow_up_questions(
        drafts,
        original_sheet=orig,
        candidate_sheet=cand,
        known_conditions={"U7": {"vin_max_v": 5.80}},
        contexts_by_refdes=ctxs,
    )
    by_ref_c = {row["refdes"]: row for row in res_confirmed["per_refdes"]}
    assert by_ref_c["U7"]["minimal_question_count"] == 0

    # U3 必须将阻塞性缺失字段排在最前（priority=1），网络初推字段排在后面（priority=3）
    u3_q = by_ref["U3"]["questions"]
    prios = {q["field"]: q["priority"] for q in u3_q}
    assert prios["cout_effective_uf"] == 1
    assert prios["en_high_min_v"] == 1
    assert prios["vin_max_v"] == 3


def test_question_pruner_intrinsic_pinout_conflict_prunes_100_percent_and_mosfet_q2_pruned():
    """RT9193 Pin4 脚序本征冲突 → 100% 剪枝所有板级测量问题；Case 2 Q2 24V 越限 → 剪除其余 MOSFET 测量问题。"""
    snap1 = load_board_snapshot(CASE1_DIR)
    orig_ldo = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    rt9193 = extract_datasheet(DATASHEETS_DIR / "rt9193.pdf", "RT9193-33GB")
    drafts1 = draft_conditions_from_snapshot(snap1, ["U3", "U7"], category="ldo")
    res_pinout = prune_and_rank_follow_up_questions(
        drafts1, original_sheet=orig_ldo, candidate_sheet=rt9193,
    )
    assert res_pinout["minimal_question_count"] == 0
    assert res_pinout["question_reduction_pct"] == 100.0
    assert set(res_pinout["early_rejected_refdes"]) == {"U3", "U7"}

    snap2 = load_board_snapshot(CASE2_DIR)
    orig_mos = extract_mosfet_datasheet(DATASHEETS_DIR / "ao3400a.pdf", "AO3400A")
    cand_mos = extract_mosfet_datasheet(DATASHEETS_DIR / "si2302cds.pdf", "Si2302CDS-T1-GE3")
    drafts2 = draft_conditions_from_snapshot(snap2, ["Q1", "Q2"], category="mosfet")
    res_mos = prune_and_rank_follow_up_questions(
        drafts2, original_sheet=orig_mos, candidate_sheet=cand_mos,
    )
    assert "Q2" in res_mos["early_rejected_refdes"]
    q2_row = next(r for r in res_mos["per_refdes"] if r["refdes"] == "Q2")
    assert [q["field"] for q in q2_row["questions"]] == ["vds_max_v"]
    assert q2_row["pruned_question_count"] >= 5


def test_agent_draft_conditions_supports_optional_candidate_pruning_backward_compat():
    """不传候选料号时保持原有全量追问兼容；传入 original_part + candidate_part 自动启用剪枝。"""
    session = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT])
    raw = session.dispatch("draft_operating_conditions", {
        "project_dir": str(CASE1_DIR),
        "refdes_list": ["U3", "U7"],
    })
    assert raw["ok"] is True
    assert raw["question_pruning"]["pruning_enabled"] is False
    assert raw["question_pruning"]["pruned_question_count"] == 0

    session.dispatch("extract_datasheet_specs", {
        "pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"),
        "part_number": "TPS7A2033PDBVR",
        "role": "original",
    })
    session.dispatch("extract_datasheet_specs", {
        "pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"),
        "part_number": "TLV75533PDBVR",
        "role": "candidate",
    })
    pruned = session.dispatch("draft_operating_conditions", {
        "project_dir": str(CASE1_DIR),
        "refdes_list": ["U3", "U7"],
        "original_part": "TPS7A2033PDBVR",
        "candidate_part": "TLV75533PDBVR",
    })
    assert pruned["ok"] is True
    assert pruned["question_pruning"]["pruning_enabled"] is True
    assert pruned["question_pruning"]["pruned_question_count"] >= 7
    u7_fq = next(f for f in pruned["follow_up_questions"] if f["refdes"] == "U7")
    assert [q["field"] for q in u7_fq["questions"]] == ["vin_max_v"]
    assert len(u7_fq["pruned_questions"]) >= 7


def test_4arm_offline_eval_10_cases_and_arm_b_context_prompt():
    """验证 4-Arm 10 用例离线评测框架（Arm A 冻结归档 + Arm B 公平提示词 + Arm C 10/10 + Arm D 10/10）。"""
    arm_a = summarize_frozen_arm_a_baseline(REPO_ROOT / "reports" / "benchmark_live" / "ablation_bare")
    assert arm_a["available"] is True
    assert arm_a["model_count"] == 3
    assert arm_a["doc_revision_accuracy_pct"] == 0.0
    assert arm_a["auditable_signoff_rate_pct"] == 0.0

    arm_b_frozen = summarize_frozen_arm_b_open_book(REPO_ROOT / "reports" / "eval_4arm" / "arm_b_live")
    assert arm_b_frozen["available"] is True
    assert arm_b_frozen["model_count"] == 3
    assert arm_b_frozen["trials"] == 24
    assert arm_b_frozen["verdict_pass_count"] == 24
    assert arm_b_frozen["conservative_rounding_violations"] >= 1
    assert arm_b_frozen["can_execute_verified_eco"] is False

    # 验证 Arm B 公平 PDF+拓扑上下文提示词构造
    fc = FourArmCase(
        case_id="case2_u7_reject_rec_vs_abs",
        group="core_6",
        title="U7 5.80V REJECT",
        expected={"U7": "REJECT"},
        context_summary="U7 VIN_max=5.80V",
        pdf_paths=[str(DATASHEETS_DIR / "tlv755p.pdf")],
    )
    prompt_b = build_arm_b_context_prompt(fc)
    assert "Arm B" in prompt_b
    assert "tlv755p.pdf" in prompt_b
    assert "5.5" in prompt_b

    # 运行完整 10 用例 4-Arm 离线对比（含模拟 Arm B 8 题全匿名回调测试接口，严禁通过 case.expected 或 case_id 泄漏答案）
    mock_answers = {
        "eval_case_01": {"verdicts": {"U3": "PASS"}},
        "eval_case_02": {"verdicts": {"U7": "REJECT"}},
        "eval_case_03": {"verdicts": {"U3": "PASS", "U7": "REJECT"}},
        "eval_case_04": {"verdicts": {"U3": "MANUAL_REVIEW"}},
        "eval_case_05": {"verdicts": {"U3": "REJECT"}},
        "eval_case_06": {"verdicts": {"Q1": "MANUAL_REVIEW", "Q2": "REJECT"}},
        "eval_case_07": {"verdicts": {"U3_direct": "REJECT", "U3_joint": "PASS"}},
        "eval_case_08": {"key_numbers": {"baseline_boards": 50, "split_boards_100_100": 100, "two_variant_boards_120_80": 100}},
    }

    def _mock_arm_b(case: FourArmCase, prompt: str) -> dict:
        assert case.expected == {}
        assert "pass" not in case.case_id.lower() and "reject" not in case.case_id.lower()
        assert "U3 5.25V PASS" not in prompt
        assert "U7 5.80V REJECT" not in prompt
        return {**mock_answers[case.case_id], "eco_verified": False}

    report = run_4arm_offline_eval(REPO_ROOT, arm_b_runner=_mock_arm_b)
    assert report["ok"] is True
    assert report["arm_c"]["core_6_passed"] == 6
    assert report["arm_c"]["frontier_4_passed"] == 4
    assert report["arm_c"]["total_passed"] == 10
    assert report["arm_d"]["core_6_passed"] == 6
    assert report["arm_d"]["frontier_4_passed"] == 4
    assert report["arm_d"]["total_passed"] == 10
    assert report["arm_d"]["tool_calls_recorded"] == 16
    assert report["arm_d"]["question_reduction_pct"] >= 38.0
    assert report["arm_b"]["executed"] is True
    assert report["arm_b"]["can_execute_verified_eco"] is False

    md = render_4arm_comparison_markdown(report)
    assert "Arm A" in md and "Arm B" in md and "Arm C" in md and "Arm D-Scripted" in md
    assert "`N/A`" in md
    assert "`6/6`" in md and "`4/4`" in md
