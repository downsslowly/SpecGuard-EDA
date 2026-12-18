"""独立严苛审计（GPT-6.3-Astra Max）全量 P0/P1 反例永久回归测试集。

将独立审校构造的每一条可复现反例全部固化为自动化回归测试，确保：
- P0-1：LCSC 默认阻容目录核验、支路求解溯源门控、10mΩ 大小写、多并联电容防均摊、严格 > 遍历及空目录边界、包络确定性重验与无量纲瓶颈；
- P0-2：多物料 ECO 必备外围强制绑定、暂存目录原子提升与半成品清理、signoff_batch_id 参数/布局敏感性、失败签核禁导陈旧结果、diff_board_snapshots 空料号与旁改防护、正交焊盘缺失网络与非正交椭圆拦截；
- P0-3 & P1-4：齐套 >4096 完整分组签名、未核验原件（LDO Case4 / MOSFET Case2）工程放行归零、MOQ×包装倍数、未达阶梯门槛回退、300 套阶梯价断点、多板防抢占与合单包装倍数、supply_intel 保留字段与 CLI --scenario-json；
- P1-5：追问剪枝 vout_nom 非本征区分、Web/Agent 严格布尔校验与 pricing_mode=none、4-Arm 无答案泄漏与诚实口径。
"""
from __future__ import annotations

import copy
import csv
import io
import json
import re
import shutil
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

from specguard_eda.ablation_4arm import (
    FourArmCase,
    build_arm_b_blind_cases,
    build_arm_b_context_prompt,
    render_4arm_comparison_markdown,
    run_4arm_offline_eval,
    summarize_frozen_arm_a_baseline,
    summarize_frozen_arm_b_open_book,
)
from specguard_eda.agent_runner import SpecGuardToolSession
from specguard_eda.branch_solver import (
    DEFAULT_MLCC_CATALOG,
    DEFAULT_RESISTOR_CATALOG,
    extract_power_branch,
    parse_resistance_ohm,
    solve_ldo_branch_substitution,
)
from specguard_eda.cli import main as cli_main
from specguard_eda.datasheet_evidence import extract_datasheet
from specguard_eda.eco_transaction import (
    apply_board_provenance_gate,
    check_pending_sch_pcb_sync_drift,
    create_sandbox_copy,
    directory_digest,
    execute_multipart_transactional_eco,
    execute_transactional_eco,
    snapshot_fingerprint,
    verify_orthogonal_pad_equivalence,
)
from specguard_eda.envelope_analyzer import analyze_ldo_envelope
from specguard_eda.eprj3_parser import diff_board_snapshots, load_board_snapshot, locate_refdes_context
from specguard_eda.kitting_optimizer import (
    compute_required_and_purchase_qty,
    optimize_multi_board_kitting,
    optimize_single_board_kitting,
    resolve_tiered_unit_price,
)
from specguard_eda.models import (
    EcoAuditReport,
    MosfetOperatingCondition,
    OperatingCondition,
    RefdesSignOffResult,
    SignOffStatus,
)
from specguard_eda.question_pruner import prune_and_rank_follow_up_questions
from specguard_eda.reporting import (
    render_audit_html,
    render_eco_order_markdown,
    render_lcsc_bom_csv,
    render_signoff_markdown,
)
from specguard_eda.signoff_engine import evaluate_ldo_substitution
from specguard_eda.supply_intel import parse_pricing_payload
from specguard_eda.web_workbench import create_workbench_server


class _MutatingStep2FailBridge:
    """第 1 步真实改写沙箱 .esch2，第 2 步注入失败的离线替身（用于验证暂存清理）。"""

    def __init__(self, fail_on_refdes: str = "C2") -> None:
        self.fail_on_refdes = fail_on_refdes
        self.opened_eprj3: Path | None = None

    def doctor(self) -> dict[str, Any]:
        return {"ok": True, "value": {"connected": True}}

    def open_project(self, eprj3_file: str | Path, headless: bool = False) -> dict[str, Any]:
        self.opened_eprj3 = Path(eprj3_file)
        return {"sessionId": "mock-staging-sid"}

    def close_session(self, session_id: str, destroy: bool = True) -> dict[str, Any]:
        return {"ok": True}

    def lookup_lcsc_device(self, session_id: str, query: str) -> dict[str, Any] | None:
        return {
            "C404027": {"libraryUuid": "lib-tlv", "name": "TLV75533PDBVR", "manufacturerPart": "TLV75533PDBVR", "supplierId": "C404027"},
            "C15849": {"libraryUuid": "lib-c1u", "name": "CL10A105KB8NNNC", "manufacturerPart": "CL10A105KB8NNNC", "supplierId": "C15849"},
            "C19666": {"libraryUuid": "lib-c4u7", "name": "CL10A475KO8NNNC", "manufacturerPart": "CL10A475KO8NNNC", "supplierId": "C19666"},
        }.get(query)

    def replace_component_and_sync(self, **kwargs: Any) -> dict[str, Any]:
        ref = kwargs["refdes"]
        if ref == self.fail_on_refdes:
            return {"replaced": False, "replaceResult": {"ok": False, "code": "STEP2_FAIL"}}
        # 第 1 步真实改写沙箱副本中的文件，模拟已落盘半成品状态
        if self.opened_eprj3 is not None:
            for fpath in self.opened_eprj3.parent.rglob("*.esch2"):
                txt = fpath.read_text(encoding="utf-8")
                fpath.write_text(txt + "\n", encoding="utf-8")
                break
        return {
            "replaced": True,
            "drcBeforeErrors": 0, "drcAfterErrors": 0,
            "drcBeforeWarnings": 0, "drcAfterWarnings": 0,
            "pcbDrcBeforeState": "passed", "pcbDrcAfterState": "passed",
            "pcbDrcBeforeViolations": 0, "pcbDrcAfterViolations": 0,
            "pcbDrcAfterFailedItems": 0,
            "ratlinesBefore": 0, "ratlinesAfter": 0,
        }

REPO_ROOT = Path(__file__).resolve().parents[1]
DATASHEETS_DIR = REPO_ROOT / "datasheets"
CASES_DIR = REPO_ROOT / "cases"
CASE1_DIR = CASES_DIR / "Case1_Industrial_DualLDO_Board"
CASE2_DIR = CASES_DIR / "Case2_Dual_MOSFET_LoadSwitch_Board"


def _u3_cond(**overrides: Any) -> OperatingCondition:
    data: dict[str, Any] = {
        "refdes": "U3",
        "vin_min_v": 4.5,
        "vin_max_v": 5.25,
        "vout_expected_v": 3.3,
        "iout_max_ma": 220.0,
        "en_high_min_v": 1.8,
        "en_low_max_v": 0.15,
        "cout_nominal_uf": 2.2,
        "cout_effective_uf": 1.4,
        "source_note": "astra_regression",
    }
    data.update(overrides)
    return OperatingCondition(**data)


# ===================== Group 1: Branch Solver & Envelope =====================


def test_p0_1_default_lcsc_catalog_verified_and_mpn_consistent():
    by_mpn = {r["part_number"]: r["lcsc"] for r in DEFAULT_RESISTOR_CATALOG}
    assert by_mpn["0603WAF5102T5E"] == "C23196"
    assert by_mpn["0603WAF3302T5E"] == "C4216"
    all_lcsc = {r["lcsc"] for r in DEFAULT_RESISTOR_CATALOG}
    assert "C25821" not in all_lcsc
    assert "C25890" not in all_lcsc
    assert "C22977" not in all_lcsc
    assert "C25824" not in all_lcsc

    for cap in DEFAULT_MLCC_CATALOG:
        assert cap.get("catalog_verified") is True
        assert cap.get("verified_source") == "jlcpcb.com/partdetail"
    for res in DEFAULT_RESISTOR_CATALOG:
        assert res.get("catalog_verified") is True
        assert res.get("verified_source") == "jlcpcb.com/partdetail"
        assert parse_resistance_ohm(None, res["part_number"]) == pytest.approx(res["resistance_ohm"])


def test_p0_1_branch_solver_provenance_gate_rejects_capacitor_c2_as_ldo():
    snap = load_board_snapshot(CASE1_DIR)
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")

    res = solve_ldo_branch_substitution(orig, cand, _u3_cond(refdes="C2"), snapshot=snap)
    assert res["resolution"] == "INFEASIBLE"
    assert res["direct_verdict"] == "REJECT"
    assert res["multi_part_eco_plan"] == []
    assert "board_provenance" in res["intrinsic_blockers"]


def test_p0_1_parse_resistance_ohm_milliohm_vs_megaohm():
    assert parse_resistance_ohm("10mΩ") == pytest.approx(0.01)
    assert parse_resistance_ohm("100mR") == pytest.approx(0.1)
    assert parse_resistance_ohm("1MΩ") == pytest.approx(1_000_000.0)
    assert parse_resistance_ohm("10kΩ") == pytest.approx(10_000.0)
    assert parse_resistance_ohm("4R7") == pytest.approx(4.7)


def test_p0_1_parallel_caps_no_prorating_and_strict_eff_search_and_empty_catalog():
    snap = load_board_snapshot(CASE1_DIR)
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")

    # 1. 双并联输出电容 C2(1uF)+C3(1uF) 且总有效 0.30uF；候选只有 0.36uF 有效值，严禁均摊 C3=0.15uF 拼出 0.51uF 误通过！
    branch = extract_power_branch(snap, "U3")
    branch["output_caps"] = [
        {"refdes": "C2", "device_name": "C1U", "lcsc_part": "C15849", "value": "1uF", "footprint": "C0603", "footprint_norm": "0603", "nominal_uf": 1.0},
        {"refdes": "C3", "device_name": "C1U", "lcsc_part": "C15849", "value": "1uF", "footprint": "C0603", "footprint_norm": "0603", "nominal_uf": 1.0},
    ]
    cat_small = {
        "mlcc": [{
            "part_number": "TEST_CAP_036",
            "lcsc": "C999991",
            "footprint": "0603",
            "nominal_uf": 1.0,
            "rated_voltage_v": 16.0,
            "dielectric": "X7R",
            "dc_bias_effective_uf": {0.0: 0.45, 3.3: 0.36, 5.0: 0.30},
        }]
    }
    res_par = solve_ldo_branch_substitution(
        orig, cand, _u3_cond(cout_nominal_uf=2.0, cout_effective_uf=0.30),
        snapshot=snap, branch_override=branch, peripheral_catalog=cat_small,
    )
    assert res_par["resolution"] == "INFEASIBLE"
    assert res_par["multi_part_eco_plan"] == []

    # 2. 两款候选（0.47uF 触碰严格 > 失败，0.60uF 应被继续遍历并二次签核 PASS，不得提前报错 INFEASIBLE）
    cat_two = {
        "mlcc": [
            {
                "part_number": "TEST_CAP_047",
                "lcsc": "C999992",
                "footprint": "0603",
                "nominal_uf": 1.0,
                "rated_voltage_v": 16.0,
                "dielectric": "X7R",
                "dc_bias_effective_uf": {0.0: 0.60, 3.3: 0.47, 5.0: 0.40},
            },
            {
                "part_number": "TEST_CAP_060",
                "lcsc": "C999993",
                "footprint": "0603",
                "nominal_uf": 2.2,
                "rated_voltage_v": 16.0,
                "dielectric": "X7R",
                "dc_bias_effective_uf": {0.0: 0.80, 3.3: 0.60, 5.0: 0.50},
            },
        ]
    }
    res_two = solve_ldo_branch_substitution(
        orig, cand, _u3_cond(cout_nominal_uf=0.47, cout_effective_uf=0.30),
        snapshot=snap, peripheral_catalog=cat_two,
    )
    assert res_two["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"
    assert res_two["peripheral_changes"][0]["to_part"] == "TEST_CAP_060"
    assert res_two["post_eco_signoff"]["status"] == "PASS"

    # 3. 显式传入空电容目录 {"mlcc": []} 必须严格返回 INFEASIBLE（严禁回退默认目录）
    res_empty = solve_ldo_branch_substitution(
        orig, cand, _u3_cond(cout_nominal_uf=0.47, cout_effective_uf=0.30),
        snapshot=snap, peripheral_catalog={"mlcc": []},
    )
    assert res_empty["resolution"] == "INFEASIBLE"
    assert res_empty["multi_part_eco_plan"] == []


def test_p0_1_envelope_deterministic_recheck_bottleneck_and_unverified_baseline():
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")

    # 1. 3.4V 压差不足（< 3.3 + 0.238 = 3.538V）：单降 VIN 或单降 IOUT 均不可行（dropout 用 max 压差）
    res_do = analyze_ldo_envelope(orig, cand, _u3_cond(vin_min_v=3.4, vin_max_v=3.4, ambient_temp_max_c=25.0))
    assert res_do["verdict"] == "REJECT"
    assert res_do["joint_feasibility"]["feasible_by_lowering_vin_only"] is False
    assert res_do["joint_feasibility"]["feasible_by_lowering_iout_only"] is False

    # 2. 0.30uF 输出电容不足：单降 VIN 或单降 IOUT 均无法解决电容缺口
    res_cap = analyze_ldo_envelope(orig, cand, _u3_cond(cout_effective_uf=0.30, ambient_temp_max_c=25.0))
    assert res_cap["verdict"] == "REJECT"
    assert res_cap["joint_feasibility"]["feasible_by_lowering_vin_only"] is False
    assert res_cap["joint_feasibility"]["feasible_by_lowering_iout_only"] is False

    # 3. 同时 EN=0.30V（333% 越限）与 VIN=5.60V（101.8% 越限）→ 最紧瓶颈必须识别为 en_threshold
    res_en = analyze_ldo_envelope(orig, cand, _u3_cond(en_high_min_v=0.30, vin_max_v=5.60))
    assert res_en["tightest_bottleneck"]["check_id"] == "en_threshold"
    assert res_en["tightest_bottleneck"]["utilization_pct"] == pytest.approx(333.33, abs=0.1)

    # 4. 缺失 EN/COUT 工况下原件自身处于 MANUAL_REVIEW → original_baseline.has_baseline_risk 必须为 True
    res_missing = analyze_ldo_envelope(
        orig, cand, _u3_cond(en_high_min_v=None, en_low_max_v=None, cout_effective_uf=None),
    )
    assert res_missing["original_baseline"]["has_baseline_risk"] is True


# ===================== Group 2: Multipart ECO, Staging, Diff & Batch ID =====================


def test_p0_2_joint_signoff_required_peripheral_gate_and_staging_cleanup(tmp_path: Path):
    proj = tmp_path / "Case1_Joint"
    shutil.copytree(CASE1_DIR, proj)
    orig_digest = directory_digest(proj)

    snap = load_board_snapshot(proj)
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")

    sol = solve_ldo_branch_substitution(
        orig, cand, _u3_cond(cout_nominal_uf=0.47, cout_effective_uf=0.30), snapshot=snap,
    )
    assert sol["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"
    assert sol["required_peripheral_refdes"] == ["C2"]
    assert sol["post_eco_signoff"]["board_uuid"] == snap.pcb_uuid
    assert sol["post_eco_signoff"]["project_fingerprint"] == snapshot_fingerprint(snap)
    assert sol["joint_feasibility"]["feasible_at_current_condition"] is True

    post_sr = RefdesSignOffResult(**sol["post_eco_signoff"])

    # 1. 企图省略 C2 只传 U3 给多物料 ECO → 必须 fail-closed 拦截
    only_u3 = [it for it in sol["multi_part_eco_plan"] if it["refdes"] == "U3"]
    omit_rep = execute_multipart_transactional_eco(
        proj, [post_sr], only_u3, tmp_path / "sb_omit", dry_run=True, require_bound_snapshot=True,
    )
    assert omit_rep.rolled_back is True
    assert omit_rep.diffs.get("missing_required_peripherals") == ["C2"]

    # 2. 企图用单物料 execute_transactional_eco 绕过外围联动 → 同样必须 fail-closed 拦截
    single_rep = execute_transactional_eco(
        proj, [post_sr], "C404027", tmp_path / "sb_single", dry_run=True, require_bound_snapshot=True,
    )
    assert single_rep.rolled_back is True
    assert "U3" in (single_rep.diffs.get("missing_required_peripherals") or {})

    # 3. 传入完整 U3+C2 计划但第 1 步真改文件后第 2 步失败 → 必须清理半成品暂存目录，不遗留任何交付副本！
    sb_abort_root = tmp_path / "sb_abort_clean"
    fail_mutating_bridge = _MutatingStep2FailBridge(fail_on_refdes="C2")
    abort_rep = execute_multipart_transactional_eco(
        proj,
        [post_sr],
        sol["multi_part_eco_plan"],
        sb_abort_root,
        cli_bridge=fail_mutating_bridge,
        require_bound_snapshot=True,
    )
    assert abort_rep.success is False
    assert abort_rep.rolled_back is True
    assert abort_rep.sandbox_project_dir is None
    assert abort_rep.diffs["aborted_staging_cleaned"] is True
    assert abort_rep.diffs["completed_before_abort"] == ["U3"]
    assert abort_rep.diffs["original_digest_unchanged"] is True
    assert list(sb_abort_root.iterdir()) == []
    assert directory_digest(proj) == orig_digest


def test_p0_2_signoff_batch_id_sensitivity_and_failed_signoff_blocks_stale_export(tmp_path: Path):
    session = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
    session.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"})
    session.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"})

    snap = load_board_snapshot(CASE1_DIR)
    r1 = session.dispatch("run_ldo_signoff", {
        "original_part": "TPS7A2033PDBVR",
        "candidate_part": "TLV75533PDBVR",
        "conditions": [_u3_cond().model_dump()],
        "project_dir": str(CASE1_DIR),
        "board_uuid": snap.pcb_uuid,
    })
    assert r1["ok"] is True
    bid1 = r1["signoff_batch_id"]

    # 修改候选热阻参数值（保持 param_keys 集合不变）→ signoff_batch_id 必须发生变化
    cand_copy = copy.deepcopy(session.sheets["TLV75533PDBVR"])
    cand_copy.params["rtheta_ja"].value = 200.0
    session.sheets["TLV75533PDBVR"] = cand_copy
    r2 = session.dispatch("run_ldo_signoff", {
        "original_part": "TPS7A2033PDBVR",
        "candidate_part": "TLV75533PDBVR",
        "conditions": [_u3_cond().model_dump()],
        "project_dir": str(CASE1_DIR),
        "board_uuid": snap.pcb_uuid,
    })
    assert r2["ok"] is True
    assert r2["signoff_batch_id"] != bid1

    # 旋转 PCB 上 U3 90° → snapshot_fingerprint 必须发生变化
    snap_rot = copy.deepcopy(snap)
    snap_rot.pcb_components["U3"].rotation = (snap_rot.pcb_components["U3"].rotation + 90.0) % 360.0
    assert snapshot_fingerprint(snap_rot) != snapshot_fingerprint(snap)

    # 随后触发一次失败的签核 → export_signoff_deliverables 必须拒绝回退导出陈旧历史结果！
    bad = session.dispatch("run_ldo_signoff", {
        "original_part": "NON_EXISTENT_PART",
        "candidate_part": "TLV75533PDBVR",
        "conditions": [_u3_cond().model_dump()],
    })
    assert bad["ok"] is False
    exp = session.dispatch("export_signoff_deliverables", {"out_dir": str(tmp_path / "stale_export")})
    assert exp["ok"] is False
    assert not (tmp_path / "stale_export" / "signoff_report.md").exists()


def test_p0_2_agent_multipart_eco_dry_run_via_solve_power_branch_eco(tmp_path: Path):
    """验证 Agent 会话中 solve_power_branch_eco(board_uuid=...) 与 execute_sandbox_eco(eco_plan_items=...) 端到端打通。"""
    snap = load_board_snapshot(CASE1_DIR)
    session = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
    session.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"})
    session.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"})

    # 大小写不敏感查找 + board_uuid 自动登记联合签核批次
    sol = session.dispatch("solve_power_branch_eco", {
        "original_part": "tps7a2033pdbvr",
        "candidate_part": "tlv75533pdbvr",
        "project_dir": str(CASE1_DIR),
        "board_uuid": snap.pcb_uuid,
        "condition": _u3_cond(cout_nominal_uf=0.47, cout_effective_uf=0.30).model_dump(),
    })
    assert sol["ok"] is True
    assert sol["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"
    assert sol.get("signoff_batch_id")

    eco_res = session.dispatch("execute_sandbox_eco", {
        "project_dir": str(CASE1_DIR),
        "board_uuid": snap.pcb_uuid,
        "candidate_lcsc_or_name": "C404027",
        "sandbox_root": str(tmp_path / "sb_agent_mp"),
        "signoff_batch_id": sol["signoff_batch_id"],
        "eco_plan_items": sol["multi_part_eco_plan"],
        "dry_run": True,
    })
    assert eco_res["ok"] is True
    assert eco_res["execution_mode"] == "multipart_sandbox_preview_dry_run"
    assert eco_res["report"]["diffs"]["planned_replace_refdes"] == ["U3", "C2"]


def test_p1_diff_board_snapshots_empty_mpn_and_collateral_value_drift():
    snap_before = load_board_snapshot(CASE1_DIR)
    # 1. 目标 U3 被改成空料号/空器件名 → 不得因 "" in exp_part 误判匹配
    snap_empty = copy.deepcopy(snap_before)
    snap_empty.components["U3"].manufacturer_part = ""
    snap_empty.components["U3"].device_name = ""
    snap_empty.components["U3"].lcsc_part = ""
    diff_empty = diff_board_snapshots(
        snap_before, snap_empty, ["U3"], ["U7"],
        expected_after_parts={"U3": {"part": "TLV75533PDBVR", "lcsc": "C404027"}},
    )
    assert diff_empty["bom_ok"] is False

    # 2. 非目标 C1 value 遭篡改、U7 manufacturer_part 遭篡改 → zero_collateral_drift 必须为 False
    snap_drift = copy.deepcopy(snap_before)
    snap_drift.components["C1"].value = "100nF"
    snap_drift.components["U7"].manufacturer_part = "TAMPERED_PART"
    diff_drift = diff_board_snapshots(snap_before, snap_drift, ["U3"], ["U7"])
    assert diff_drift["zero_collateral_drift"] is False
    drifted_refs = {d["refdes"] for d in diff_drift["collateral_drifts"] if d.get("scope") == "SCH"}
    assert {"C1", "U7"} <= drifted_refs


def test_p1_orthogonal_pad_equivalence_rejects_missing_net_and_45deg_ellipse():
    # 1. 两侧均缺失 net（None）→ 严禁 verified=True
    p_no_net = {"1": {"x": 0.0, "y": 0.0, "net": None, "shape": ["RECT", 20, 20], "rotation": 0.0}}
    res_no_net = verify_orthogonal_pad_equivalence(p_no_net, p_no_net, orig_rotation_deg=0.0, new_rotation_deg=0.0)
    assert res_no_net["verified"] is False

    # 2. 45° 非正交旋转的 ELLIPSE 焊盘 → 严禁 verified=True
    p_before = {"1": {"x": 0.0, "y": 0.0, "net": "VIN", "shape": ["ELLIPSE", 40, 20], "rotation": 0.0}}
    p_after = {"1": {"x": 0.0, "y": 0.0, "net": "VIN", "shape": ["ELLIPSE", 40, 20], "rotation": 45.0}}
    res_rot = verify_orthogonal_pad_equivalence(p_before, p_after, orig_rotation_deg=0.0, new_rotation_deg=0.0)
    assert res_rot["verified"] is False


# ===================== Group 3: Kitting Optimizer & Supply Intel =====================


def test_p0_3_kitting_large_board_gt_4096_distinct_peripherals_both_orders():
    """Astra P0-08 反例：13 位号（2^13=8192 > 4096），U1 需 B+X，U2..U13 需 B+Y，Y 库存=0 → 正反序均必须为 0 套！"""
    pl_u1 = {
        "refdes": "U1",
        "original_part": "A",
        "candidates": [{
            "part_number": "B",
            "verdict": "JOINT_PASS_WITH_PERIPHERAL_ECO",
            "joint_verdict": "PASS",
            "peripheral_changes": [{"to_part": "X"}],
        }],
    }
    pl_rest = [
        {
            "refdes": f"U{i}",
            "original_part": "A",
            "candidates": [{
                "part_number": "B",
                "verdict": "JOINT_PASS_WITH_PERIPHERAL_ECO",
                "joint_verdict": "PASS",
                "peripheral_changes": [{"to_part": "Y"}],
            }],
        }
        for i in range(2, 14)
    ]
    inv = {
        "A": {"available_qty": 0},
        "B": {"available_qty": 13},
        "X": {"available_qty": 13},
        "Y": {"available_qty": 0},
    }
    res_fwd = optimize_single_board_kitting([pl_u1, *pl_rest], inv, target_qty=1)
    res_rev = optimize_single_board_kitting([*pl_rest, pl_u1], inv, target_qty=1)
    assert res_fwd["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 0
    assert res_rev["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 0


def test_p0_3_kitting_joint_pass_requires_explicit_joint_verdict_and_peripherals():
    placements = [{
        "refdes": "U1",
        "original_part": "A",
        "candidates": [
            {"part_number": "B_NO_JV", "verdict": "JOINT_PASS_WITH_PERIPHERAL_ECO", "peripheral_changes": [{"to_part": "C_UP"}]},
            {"part_number": "B_NO_PERIPH", "verdict": "JOINT_PASS_WITH_PERIPHERAL_ECO", "joint_verdict": "PASS", "peripheral_changes": []},
        ],
    }]
    inv = {"A": {"available_qty": 0}, "B_NO_JV": {"available_qty": 100}, "B_NO_PERIPH": {"available_qty": 100}, "C_UP": {"available_qty": 100}}
    res = optimize_single_board_kitting(placements, inv, target_qty=10)
    assert res["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 0
    assert len(res["excluded_reject_candidates"]) == 2


def test_p1_kitting_procurement_math_tiered_300_multiboard_and_cli_scenario(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    # 1. MOQ=11 + order_multiple=10 → 采购量必须为 20（而非 11）
    req, pur = compute_required_and_purchase_qty(1, moq=11, order_multiple=10)
    assert (req, pur) == (1, 20)

    # 2. 采购量 1 未达阶梯门槛 min_qty=10 → 必须回退基准单价 10.0（而非错用 0.5）
    assert resolve_tiered_unit_price(
        {"unit_price_cny": 10.0, "price_breaks": [{"min_qty": 10, "unit_price_cny": 0.5}]}, 1
    ) == pytest.approx(10.0)
    assert resolve_tiered_unit_price(
        {"price_breaks": [{"min_qty": 10, "unit_price_cny": 0.5}]}, 1
    ) is None

    # 3. 300 套阶梯价断点（A: 150+->¥2 else ¥10, stock=300; B: ¥1, stock=200）→ 必须精确找到 150×2 + 150×1 = 450 CNY！
    res_300 = optimize_single_board_kitting(
        [{"refdes": "U1", "original_part": "A", "candidates": [{"part_number": "B", "verdict": "PASS"}]}],
        {
            "A": {"available_qty": 300, "unit_price_cny": 10.0, "price_breaks": [{"min_qty": 150, "unit_price_cny": 2.0}]},
            "B": {"available_qty": 200, "unit_price_cny": 1.0},
        },
        target_qty=300,
        max_bom_variants=2,
    )
    lc = res_300["plans"]["lowest_cost_full_order"]
    assert lc["kitting_upper_bound_boards"] == 300
    assert lc["total_procurement_cost_cny"] == pytest.approx(450.0)

    # 4. 多板共享防抢占：Board_1(A/B) + Board_2(A-only)，A=1, B=1 → 合计交付 2 套！
    res_mb = optimize_multi_board_kitting(
        [
            {"board_name": "Board_1", "priority": 1, "target_qty": 1, "placements": [{"refdes": "U1", "original_part": "A", "candidates": [{"part_number": "B", "verdict": "PASS"}]}]},
            {"board_name": "Board_2", "priority": 2, "target_qty": 1, "placements": [{"refdes": "U1", "original_part": "A", "candidates": []}]},
        ],
        {"A": {"available_qty": 1}, "B": {"available_qty": 1}},
    )
    assert res_mb["total_kitting_upper_bound_boards"] == 2
    assert res_mb["global_inventory_conserved"] is True

    # 5. 多板合单共享 10 连包装（order_multiple=10, stock=10），两板各需 1 颗 A → 合计交付 2 套！
    res_reel = optimize_multi_board_kitting(
        [
            {"board_name": "B1", "priority": 1, "target_qty": 1, "placements": [{"refdes": "U1", "original_part": "A", "candidates": []}]},
            {"board_name": "B2", "priority": 2, "target_qty": 1, "placements": [{"refdes": "U1", "original_part": "A", "candidates": []}]},
        ],
        {"A": {"available_qty": 10, "moq": 1, "order_multiple": 10, "unit_price_cny": 1.0}},
    )
    assert res_reel["total_kitting_upper_bound_boards"] == 2
    assert res_reel["shared_inventory_summary"]["A"]["purchase_qty"] == 10

    # 6. supply_intel.parse_pricing_payload 保留 order_multiple 与 price_breaks
    cat = parse_pricing_payload({
        "currency": "CNY",
        "quotes": [{
            "part_number": "TEST_SKU",
            "lcsc": "C12345",
            "unit_price_cny": 5.0,
            "stock_qty": 500,
            "moq": 10,
            "order_multiple": 10,
            "price_breaks": [{"min_qty": 100, "unit_price_cny": 2.0}],
        }],
    })
    entry = cat["by_part"]["test_sku"]
    assert entry["order_multiple"] == 10
    assert entry["price_breaks"] == [{"min_qty": 100, "unit_price_cny": 2.0}]

    # 7. CLI kit-optimize --scenario-json 不得被 --max-bom-variants 默认值 2 覆盖 scenario 中的 1
    sc_path = tmp_path / "scenario_v1.json"
    sc_path.write_text(json.dumps({
        "board_name": "ScenarioV1",
        "target_qty": 100,
        "max_bom_variants": 1,
        "placements": [
            {"refdes": "U3", "original_part": "A", "candidates": [{"part_number": "B", "verdict": "PASS"}]},
            {"refdes": "U7", "original_part": "A", "candidates": []},
        ],
        "inventory": {"A": {"available_qty": 120}, "B": {"available_qty": 80}},
    }), encoding="utf-8")
    rc = cli_main(["kit-optimize", "--scenario-json", str(sc_path), "--json"])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["max_bom_variants"] == 1
    assert cli_out["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 80


# ===================== Group 4: Question Pruner, Web & Agent =====================


def test_p1_question_pruner_vout_nom_not_intrinsic_when_parts_match():
    """原件与候选件均为 3.3V，仅因未确认草案 vout_expected_v=3.0V 触发 vout_nom → 必须保留 vout_expected_v 确认问项！"""
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")
    draft = [{
        "refdes": "U3",
        "category": "ldo",
        "supply_net": "VIN_5V",
        "output_net": "VDD_3V0_TYPO",
        "condition": {
            "refdes": "U3",
            "vin_max_v": 5.0,
            "vout_expected_v": 3.0,
            "source_note": "auto_draft",
        },
        "inferred_fields": {"vin_max_v": "5V", "vout_expected_v": "3.0V"},
        "unconfirmed_fields": ["vin_min_v", "vin_max_v", "vout_expected_v", "iout_max_ma", "cout_effective_uf"],
    }]
    res = prune_and_rank_follow_up_questions(draft, original_sheet=orig, candidate_sheet=cand)
    u3_row = res["per_refdes"][0]
    assert [q["field"] for q in u3_row["questions"]] == ["vout_expected_v"]
    assert u3_row["questions"][0]["tier"] == "VERIFY_HARD_REJECT_TRIGGER"


def test_p1_web_and_agent_strict_bool_pricing_none_mosfet_baseline_and_effective_conds():
    # 1. Agent 拒绝字符串 "false" 作为 acknowledge_baseline_risks
    session = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT])
    bad_ag = session.dispatch("optimize_board_kitting", {
        "placements": [{"refdes": "U1", "original_part": "A", "candidates": []}],
        "inventory": {"A": {"available_qty": 10}},
        "target_qty": 5,
        "acknowledge_baseline_risks": "false",
    })
    assert bad_ag["ok"] is False

    # 2. Web Workbench 严格布尔校验、pricing_mode=none、Case2 MOSFET 基线拦截、question-prune 返回 effective_conditions
    server = create_workbench_server(REPO_ROOT, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", timeout=60.0, trust_env=False) as http:
            # 字符串 "false" 必须 400
            r_bad_bool = http.post("/api/kit-optimize", json={
                "preset": "case1",
                "target_qty": 10,
                "acknowledge_baseline_risks": "false",
                "stock_overrides": {"TPS7A2033PDBVR": 20},
            })
            assert r_bad_bool.status_code == 400

            # pricing_mode="none" 不得偷偷加载 sample_lcsc_quotes.json 价格
            r_no_price = http.post("/api/kit-optimize", json={
                "preset": "case1",
                "target_qty": 10,
                "pricing_mode": "none",
                "stock_overrides": {"TPS7A2033PDBVR": 10, "TLV75533PDBVR": 10},
            })
            assert r_no_price.status_code == 200
            d_np = r_no_price.json()
            assert d_np["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 10
            assert d_np["plans"]["max_buildable_kitting"]["total_procurement_cost_cny"] is None

            # Case 2 MOSFET 原件 AO3400A 缺少编号脚序（自检 MANUAL_REVIEW）→ engineering_cleared_boards 必须为 0
            r_mos = http.post("/api/kit-optimize", json={
                "preset": "case2",
                "target_qty": 10,
                "pricing_mode": "none",
                "stock_overrides": {"AO3400A": 100, "Si2302CDS-T1-GE3": 100},
            })
            assert r_mos.status_code == 200
            d_mos = r_mos.json()
            assert d_mos["plans"]["max_buildable_kitting"]["engineering_cleared_boards"] == 0
            assert len(d_mos["baseline_risk_placements"]) >= 1

            # /api/question-prune 返回合并 known_conditions 后的 effective_conditions
            r_qp = http.post("/api/question-prune", json={
                "project": "cases/Case1_Industrial_DualLDO_Board",
                "refdes_list": ["U7"],
                "category": "ldo",
                "orig_pdf": "datasheets/tps7a20.pdf",
                "orig_part": "TPS7A2033PDBVR",
                "cand_pdf": "datasheets/tlv755p.pdf",
                "cand_part": "TLV75533PDBVR",
                "known_conditions": {"U7": {"vin_max_v": 5.80}},
            })
            assert r_qp.status_code == 200
            d_qp = r_qp.json()
            assert d_qp["effective_conditions"][0]["vin_max_v"] == 5.80
            assert d_qp["per_refdes"][0]["zero_question_reason"] == "confirmed_hard_reject"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


# ===================== Round-2 Adversarial Audit Regressions (8 P0 + 6 P1 + 3 P2) =====================


def test_r2_p0_01_en_over_rec_and_abs_max_rejected():
    """R2 P0-01：EN 高电平超出推荐上限 (5.5V) 或绝对最大值 (6.0V/12.0V) 必须一律 REJECT/INFEASIBLE。"""
    snap = load_board_snapshot(CASE1_DIR)
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")

    assert "ven_rec_max" in cand.params and "ven_abs_max" in cand.params
    for en_v, cout_eff in [(5.6, 1.4), (6.1, 1.4), (12.0, 1.4), (6.1, 0.30)]:
        cond = _u3_cond(en_high_min_v=en_v, cout_effective_uf=cout_eff, ambient_temp_max_c=25.0)
        sr = evaluate_ldo_substitution(orig, cand, cond, require_thermal_check=True)
        assert sr.status == SignOffStatus.REJECT
        en_ck = next(c for c in sr.checks if c.check_id == "en_threshold")
        assert en_ck.status == SignOffStatus.REJECT
        sol = solve_ldo_branch_substitution(orig, cand, cond, snapshot=snap, require_thermal_check=True)
        assert sol["resolution"] == "INFEASIBLE"
        assert sol["joint_verdict"] == "REJECT"

    # 正常 1.8V EN 仍保持 PASS
    ok_sr = evaluate_ldo_substitution(orig, cand, _u3_cond(en_high_min_v=1.8, ambient_temp_max_c=25.0), require_thermal_check=True)
    assert ok_sr.status == SignOffStatus.PASS


def test_r2_p0_02_isolated_return_net_cin_min_and_cout_max_rejected():
    """R2 P0-02：独立回流地网 GND_ISO/AGND 不得充当输出电容；输入电容不足 1uF 须阻断直通并要求升级 C1；COUT 超 200uF 须 REJECT。"""
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")

    # 1. C2 改接孤立回流网 GND_ISO 或 AGND（与 U3.GND 不连通）→ 不可识别为有效输出电容，支路求解必须 INFEASIBLE
    for iso_net in ("GND_ISO", "AGND"):
        snap_iso = load_board_snapshot(CASE1_DIR)
        snap_iso.components["C2"].pin_nets["2"] = iso_net
        snap_iso.pcb_components["C2"].pad_nets["2"] = iso_net
        sol_iso = solve_ldo_branch_substitution(
            orig, cand, _u3_cond(cout_effective_uf=0.30, ambient_temp_max_c=25.0),
            snapshot=snap_iso, require_thermal_check=True,
        )
        assert sol_iso["resolution"] == "INFEASIBLE"

    # 2. C1 改为 100nF (< 1uF 手册最小输入电容) → 绝不能 DIRECT_PASS；空目录须 INFEASIBLE，默认目录须联动升级 C1
    snap_cin = load_board_snapshot(CASE1_DIR)
    for component in (snap_cin.components["C1"], snap_cin.pcb_components["C1"]):
        component.value = "100nF"
        component.device_name = component.manufacturer_part = "CL10B104KB8NNNC"
        component.lcsc_part = "C1591"
    sol_cin_empty = solve_ldo_branch_substitution(
        orig, cand, _u3_cond(cout_effective_uf=1.4, ambient_temp_max_c=25.0),
        snapshot=snap_cin, require_thermal_check=True, peripheral_catalog={"mlcc": []},
    )
    assert sol_cin_empty["resolution"] == "INFEASIBLE"
    sol_cin_fix = solve_ldo_branch_substitution(
        orig, cand, _u3_cond(cout_effective_uf=1.4, ambient_temp_max_c=25.0),
        snapshot=snap_cin, require_thermal_check=True,
    )
    assert sol_cin_fix["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"
    assert any(ch["refdes"] == "C1" and ch["role"] == "input_capacitor" for ch in sol_cin_fix["peripheral_changes"])

    # 3. COUT 220uF / 有效 207uF 超出手册 200uF 上限 → 必须 REJECT / INFEASIBLE
    cond_over_cout = _u3_cond(cout_nominal_uf=220.0, cout_effective_uf=207.0, ambient_temp_max_c=25.0)
    sr_over = evaluate_ldo_substitution(orig, cand, cond_over_cout, require_thermal_check=True)
    assert sr_over.status == SignOffStatus.REJECT
    sol_over = solve_ldo_branch_substitution(
        orig, cand, cond_over_cout, snapshot=load_board_snapshot(CASE1_DIR), require_thermal_check=True,
    )
    assert sol_over["resolution"] == "INFEASIBLE"


def test_r2_p0_03_structured_peripheral_binding_immune_to_source_note_and_tamper(tmp_path: Path):
    """R2 P0-03：source_note 注入 `[required_peripherals=,]` 不得消除外围约束；篡改 C2 料号为 C1591 或塞入 C4 必须全部拦截。"""
    proj = tmp_path / "Case1_P03"
    shutil.copytree(CASE1_DIR, proj)
    snap = load_board_snapshot(proj)
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")

    # 反例 A：恶意 source_note 注入
    cond_inj = _u3_cond(
        cout_nominal_uf=2.2, cout_effective_uf=0.30, ambient_temp_max_c=25.0,
        source_note="[required_peripherals=,]",
    )
    sol_inj = solve_ldo_branch_substitution(orig, cand, cond_inj, snapshot=snap, require_thermal_check=True)
    assert sol_inj["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"
    assert sol_inj["required_peripheral_refdes"] == ["C2"]
    post_sr = RefdesSignOffResult(**sol_inj["post_eco_signoff"])
    assert len(post_sr.required_peripheral_plan) == 1
    assert post_sr.required_peripheral_plan[0]["refdes"] == "C2"
    assert post_sr.required_peripheral_plan[0]["to_lcsc"] == "C15849"

    # 单物料绕行必须拦截
    single_rep = execute_transactional_eco(
        proj, [post_sr], "C404027", tmp_path / "sb_single", dry_run=True, require_bound_snapshot=True,
    )
    assert single_rep.rolled_back is True and single_rep.errors

    # 多物料仅传 U3 必须拦截
    only_u3 = [it for it in sol_inj["multi_part_eco_plan"] if it["refdes"] == "U3"]
    u3_only_rep = execute_multipart_transactional_eco(
        proj, [post_sr], only_u3, tmp_path / "sb_u3_only", dry_run=True, require_bound_snapshot=True,
    )
    assert u3_only_rep.rolled_back is True
    assert "C2" in (u3_only_rep.diffs.get("missing_required_peripherals") or [])

    # 反例 B：保持原批次将 C2 篡改为 100nF (C1591) → 直接 API 与 Agent 预检均必须拦截
    tampered_plan = [
        {"refdes": "U3", "role": "primary_ic", "to_part": "TLV75533PDBVR", "to_lcsc": "C404027"},
        {"refdes": "C2", "role": "output_capacitor", "to_part": "CL10B104KB8NNNC", "to_lcsc": "C1591"},
    ]
    tamper_rep = execute_multipart_transactional_eco(
        proj, [post_sr], tampered_plan, tmp_path / "sb_tamper", dry_run=True, require_bound_snapshot=True,
    )
    assert tamper_rep.rolled_back is True
    assert len(tamper_rep.diffs.get("peripheral_plan_mismatches") or []) >= 1

    # 反例 C：额外塞入未签核 C4 → 必须拦截
    extra_c4_plan = [
        *sol_inj["multi_part_eco_plan"],
        {"refdes": "C4", "role": "output_capacitor", "to_part": "CL10A105KB8NNNC", "to_lcsc": "C15849"},
    ]
    extra_rep = execute_multipart_transactional_eco(
        proj, [post_sr], extra_c4_plan, tmp_path / "sb_extra", dry_run=True, require_bound_snapshot=True,
    )
    assert extra_rep.rolled_back is True
    assert extra_rep.diffs.get("unapproved_extra_peripherals") == ["C4"]

    # Agent 端同步拦截单物料、篡改 C1591 与额外 C4
    sess = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
    sess.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"})
    sess.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"})
    s_out = sess.dispatch("solve_power_branch_eco", {
        "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR",
        "project_dir": str(proj), "board_uuid": snap.pcb_uuid,
        "require_thermal_check": True, "condition": cond_inj.model_dump(),
    })
    assert s_out["signoff_batch_id"]
    for bad_args in (
        {"project_dir": str(proj), "candidate_lcsc_or_name": "C404027", "sandbox_root": str(tmp_path / "ag1"), "dry_run": True},
        {"project_dir": str(proj), "candidate_lcsc_or_name": "C404027", "sandbox_root": str(tmp_path / "ag2"), "dry_run": True, "eco_plan_items": tampered_plan},
        {"project_dir": str(proj), "candidate_lcsc_or_name": "C404027", "sandbox_root": str(tmp_path / "ag3"), "dry_run": True, "eco_plan_items": extra_c4_plan},
    ):
        r = sess.dispatch("execute_sandbox_eco", bad_args)
        assert r["ok"] is False


def test_r2_p0_04_joint_signoff_bom_csv_includes_c2_before_and_after_dry_run(tmp_path: Path):
    """R2 P0-04：联合求解后直接导出或先 U3+C2 dry-run 再导出，BOM CSV 均须正确拆出 C2->C15849 且不抛 ValueError。"""
    proj = tmp_path / "Case1_P04"
    shutil.copytree(CASE1_DIR, proj)
    snap = load_board_snapshot(proj)

    sess = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
    sess.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"})
    sess.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"})
    sol = sess.dispatch("solve_power_branch_eco", {
        "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR",
        "project_dir": str(proj), "board_uuid": snap.pcb_uuid, "require_thermal_check": True,
        "condition": _u3_cond(cout_nominal_uf=2.2, cout_effective_uf=0.30, ambient_temp_max_c=25.0).model_dump(),
    })
    assert sol["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"

    def _check_bom(out_dir: Path, expect_note: str) -> None:
        exp = sess.dispatch("export_signoff_deliverables", {"out_dir": str(out_dir)})
        assert exp["ok"] is True
        csv_text = Path(exp["written_files"]["split_bom_csv"]).read_text(encoding="utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(csv_text)))
        c2_rows = [r for r in rows if r["Designator"] == "C2"]
        assert len(c2_rows) == 1
        assert c2_rows[0]["LCSC Part"] == "C15849"
        assert c2_rows[0]["Manufacturer Part"] == "CL10A105KB8NNNC"
        assert c2_rows[0]["ECO_Action"] == "REPLACED"
        assert expect_note in c2_rows[0]["Notes"]
        orig_cap_rows = [r for r in rows if "C1" in r["Designator"].split(",")]
        assert len(orig_cap_rows) == 1 and orig_cap_rows[0]["Quantity"] == "3"
        assert "C2" not in orig_cap_rows[0]["Designator"].split(",")
        assert sum(int(r["Quantity"]) for r in rows) == sum(1 for c in snap.components.values() if c.add_into_bom)

    # 1. 直接导出
    _check_bom(tmp_path / "exp_before_dry", "签核替换计划")

    # 2. 先完整 U3+C2 dry-run 再导出（此前触发 ValueError）
    dry = sess.dispatch("execute_sandbox_eco", {
        "project_dir": str(proj), "candidate_lcsc_or_name": "C404027",
        "sandbox_root": str(tmp_path / "sb_p04"), "dry_run": True,
        "eco_plan_items": sol["multi_part_eco_plan"],
    })
    assert dry["ok"] is True
    _check_bom(tmp_path / "exp_after_dry", "Dry-Run 预检计划")


def test_r2_p0_05_failed_branch_solve_invalidates_stale_signoff_batch(tmp_path: Path):
    """R2 P0-05：联合求解失败（INFEASIBLE 或候选未加载）必须立即失效历史签核批次，禁止导出或预检旧 PASS。"""
    proj = tmp_path / "Case1_P05"
    shutil.copytree(CASE1_DIR, proj)
    snap = load_board_snapshot(proj)

    def _setup_passing_session() -> tuple[SpecGuardToolSession, str, list[dict[str, Any]]]:
        sess = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
        sess.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"})
        sess.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"})
        sol = sess.dispatch("solve_power_branch_eco", {
            "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR",
            "project_dir": str(proj), "board_uuid": snap.pcb_uuid, "require_thermal_check": True,
            "condition": _u3_cond(cout_nominal_uf=2.2, cout_effective_uf=0.30, ambient_temp_max_c=25.0).model_dump(),
        })
        assert sol["signoff_batch_id"]
        return sess, sol["signoff_batch_id"], sol["multi_part_eco_plan"]

    # 1. 第二次求解 INFEASIBLE (VIN=5.80V) → 历史批次失效
    s1, b1, plan1 = _setup_passing_session()
    sol_fail = s1.dispatch("solve_power_branch_eco", {
        "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR",
        "project_dir": str(proj), "board_uuid": snap.pcb_uuid, "require_thermal_check": True,
        "condition": _u3_cond(vin_max_v=5.80, cout_effective_uf=0.30, ambient_temp_max_c=25.0).model_dump(),
    })
    assert sol_fail["resolution"] == "INFEASIBLE"
    assert s1.last_signoff_batch_id is None
    assert s1.dispatch("export_signoff_deliverables", {"out_dir": str(tmp_path / "stale1")})["ok"] is False
    assert s1.dispatch("execute_sandbox_eco", {
        "project_dir": str(proj), "candidate_lcsc_or_name": "C404027",
        "sandbox_root": str(tmp_path / "sb_stale1"), "dry_run": True,
        "signoff_batch_id": b1, "eco_plan_items": plan1,
    })["ok"] is False

    # 2. 第二次求解候选未加载 ok=False → 历史批次同样失效
    s2, b2, _ = _setup_passing_session()
    sol_err = s2.dispatch("solve_power_branch_eco", {
        "original_part": "TPS7A2033PDBVR", "candidate_part": "NOT_LOADED_PART",
        "project_dir": str(proj), "board_uuid": snap.pcb_uuid,
        "condition": _u3_cond().model_dump(),
    })
    assert sol_err["ok"] is False
    assert s2.last_signoff_batch_id is None
    assert s2.dispatch("export_signoff_deliverables", {"out_dir": str(tmp_path / "stale2")})["ok"] is False


def test_r2_p0_06_c2_impersonation_blocked_in_envelope_and_all_kitting_entries(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """R2 P0-06：电容 C2 冒充 LDO TPS7A2033PDBVR 时，包络、支路可行域及 Web/Agent/CLI 齐套三入口工程放行均必须为 0。"""
    snap = load_board_snapshot(CASE1_DIR)
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")
    c2_cond = _u3_cond(refdes="C2", cout_effective_uf=1.4, ambient_temp_max_c=25.0)
    c2_ctx = locate_refdes_context(snap, "C2")

    # 1. 包络直接校验 + 支路可行域
    env = analyze_ldo_envelope(orig, cand, c2_cond, c2_ctx, require_thermal_check=True)
    assert env["verdict"] == "REJECT"
    assert env["original_baseline"]["has_baseline_risk"] is True
    assert env["joint_feasibility"]["feasible_at_current_condition"] is False
    sol = solve_ldo_branch_substitution(orig, cand, c2_cond, snapshot=snap, require_thermal_check=True)
    assert sol["resolution"] == "INFEASIBLE"
    assert sol["joint_feasibility"]["feasible_at_current_condition"] is False

    # 2. Agent 包络 + Agent 齐套
    sess = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
    sess.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"})
    sess.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"})
    ag_env = sess.dispatch("analyze_operating_envelope", {
        "category": "ldo", "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR",
        "project_dir": str(CASE1_DIR), "require_thermal_check": True, "condition": c2_cond.model_dump(),
    })
    assert ag_env["verdict"] == "REJECT"

    ag_kit = sess.dispatch("optimize_board_kitting", {
        "category": "ldo", "orig_pdf": str(DATASHEETS_DIR / "tps7a20.pdf"), "orig_part": "TPS7A2033PDBVR",
        "project_dir": str(CASE1_DIR), "datasheets_dir": str(DATASHEETS_DIR),
        "conditions": [c2_cond.model_dump()], "target_qty": 10,
        "inventory": {"TPS7A2033PDBVR": {"available_qty": 20}, "TLV75533PDBVR": {"available_qty": 20}},
    })
    assert ag_kit["plans"]["max_buildable_kitting"]["engineering_cleared_boards"] == 0

    # 3. CLI 齐套
    cond_f = tmp_path / "c2_impersonate.json"
    cond_f.write_text(json.dumps([c2_cond.model_dump()]), encoding="utf-8")
    rc = cli_main([
        "kit-optimize", "--category", "ldo",
        "--orig-pdf", str(DATASHEETS_DIR / "tps7a20.pdf"), "--orig-part", "TPS7A2033PDBVR",
        "--conditions", str(cond_f), "--project", str(CASE1_DIR),
        "--datasheets-dir", str(DATASHEETS_DIR),
        "--stock-override", "TPS7A2033PDBVR=20", "--target-qty", "10", "--json",
    ])
    assert rc == 0
    cli_kit = json.loads(capsys.readouterr().out)
    assert cli_kit["plans"]["max_buildable_kitting"]["engineering_cleared_boards"] == 0

    # 4. Web 齐套
    server = create_workbench_server(REPO_ROOT, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", timeout=60.0, trust_env=False) as http:
            r_web = http.post("/api/kit-optimize", json={
                "category": "ldo",
                "project": "cases/Case1_Industrial_DualLDO_Board",
                "orig_pdf": "datasheets/tps7a20.pdf",
                "orig_part": "TPS7A2033PDBVR",
                "conditions": [c2_cond.model_dump()],
                "target_qty": 10,
                "pricing_mode": "none",
                "stock_overrides": {"TPS7A2033PDBVR": 20},
            })
            assert r_web.status_code == 200
            assert r_web.json()["plans"]["max_buildable_kitting"]["engineering_cleared_boards"] == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def test_r2_p0_07_kitting_physical_peripheral_refdes_conflict_and_missing_to_part():
    """R2 P0-07：同一外围焊位 C2 被同时要求安装 X 与 Y 时必须判不可装配 (0 套)；外围项缺 to_part 必须整项拒入。"""
    # 1. C2->X 与 C2->Y 物理焊位冲突
    placements_conflict = [
        {"refdes": "U1", "original_part": "A", "candidates": [
            {"part_number": "B", "verdict": "JOINT_PASS_WITH_PERIPHERAL_ECO", "joint_verdict": "PASS",
             "peripheral_changes": [{"refdes": "C2", "to_part": "X"}]},
        ]},
        {"refdes": "U2", "original_part": "A", "candidates": [
            {"part_number": "B", "verdict": "JOINT_PASS_WITH_PERIPHERAL_ECO", "joint_verdict": "PASS",
             "peripheral_changes": [{"refdes": "C2", "to_part": "Y"}]},
        ]},
    ]
    res_conf = optimize_single_board_kitting(
        placements_conflict,
        {"A": {"available_qty": 0}, "B": {"available_qty": 2}, "X": {"available_qty": 1}, "Y": {"available_qty": 1}},
        target_qty=1,
    )
    assert res_conf["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 0
    assert res_conf["plans"]["max_buildable_kitting"]["engineering_cleared_boards"] == 0
    assert res_conf["optimality_status"] == "INFEASIBLE"

    # 2. 外围清单包含缺失 to_part 的 R9 → 禁止静默忽略，整条联合候选必须剔除
    placements_missing_part = [{
        "refdes": "U1", "original_part": "A", "candidates": [
            {"part_number": "B", "verdict": "JOINT_PASS_WITH_PERIPHERAL_ECO", "joint_verdict": "PASS",
             "peripheral_changes": [{"refdes": "C2", "to_part": "X"}, {"refdes": "R9"}]},
        ],
    }]
    res_miss = optimize_single_board_kitting(
        placements_missing_part,
        {"A": {"available_qty": 0}, "B": {"available_qty": 10}, "X": {"available_qty": 10}},
        target_qty=1,
    )
    assert res_miss["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 0
    assert len(res_miss["excluded_reject_candidates"]) == 1


def test_r2_p0_08_same_part_noop_cap_blocked_and_pre_eco_baseline_preserved():
    """R2 P0-08：禁止 C23630→C23630 / C15849→C15849 同料号自替换凭空消险，并保留联合改前 original_baseline 风险。"""
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")
    cond_low = _u3_cond(cout_nominal_uf=2.2, cout_effective_uf=0.30, ambient_temp_max_c=25.0)

    # 1. 目录仅提供板上已有 C23630 → 必须拒绝同料号自替换，返回 INFEASIBLE
    only_c23630 = [m for m in DEFAULT_MLCC_CATALOG if m["lcsc"] == "C23630"]
    sol_same = solve_ldo_branch_substitution(
        orig, cand, cond_low, snapshot=load_board_snapshot(CASE1_DIR),
        require_thermal_check=True, peripheral_catalog={"mlcc": only_c23630},
    )
    assert sol_same["resolution"] == "INFEASIBLE"

    # 2. 板上 C2 原本就是 C15849 → 默认目录绝不得输出 C15849→C15849
    snap_c15849 = load_board_snapshot(CASE1_DIR)
    for component in (snap_c15849.components["C2"], snap_c15849.pcb_components["C2"]):
        component.lcsc_part = "C15849"
        component.device_name = component.manufacturer_part = "CL10A105KB8NNNC"
        component.value = "1uF"
    sol_c15849 = solve_ldo_branch_substitution(
        orig, cand, _u3_cond(cout_nominal_uf=1.0, cout_effective_uf=0.30, ambient_temp_max_c=25.0),
        snapshot=snap_c15849, require_thermal_check=True,
    )
    if sol_c15849["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO":
        for ch in sol_c15849["peripheral_changes"]:
            assert ch["to_lcsc"] != "C15849"

    # 3. 联合求解成功时，original_baseline 保留改前原始工况风险 (has_baseline_risk=True)，不得被改后工况覆盖
    sol_ok = solve_ldo_branch_substitution(
        orig, cand, cond_low, snapshot=load_board_snapshot(CASE1_DIR), require_thermal_check=True,
    )
    assert sol_ok["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"
    assert sol_ok["original_baseline"]["has_baseline_risk"] is True


def test_r2_p1_01_strict_nested_booleans_across_agent_cli_web_and_kitting(tmp_path: Path):
    """R2 P1-01：嵌套布尔字段（boards[].acknowledge_baseline_risks、placements[].original_allowed、CLI scenario、user_confirmed）严禁接受字符串 'false'。"""
    # 1. 多板嵌套 boards[0].acknowledge_baseline_risks="false"
    with pytest.raises(ValueError):
        optimize_multi_board_kitting(
            [{"board_name": "B1", "target_qty": 1, "acknowledge_baseline_risks": "false",
              "placements": [{"refdes": "U1", "original_part": "A", "original_baseline_risk": True, "candidates": []}]}],
            {"A": {"available_qty": 10}},
        )

    # 2. 单板嵌套 placements[0].original_allowed="false"
    with pytest.raises(ValueError):
        optimize_single_board_kitting(
            [{"refdes": "U1", "original_part": "A", "original_allowed": "false", "candidates": []}],
            {"A": {"available_qty": 10}},
            target_qty=1,
        )

    # 3. CLI --scenario-json 字符串 "false" 必须返回非 0 退出码
    sc_bad = tmp_path / "bad_bool_scenario.json"
    sc_bad.write_text(json.dumps({
        "target_qty": 1, "acknowledge_baseline_risks": "false",
        "placements": [{"refdes": "U1", "original_part": "A", "original_baseline_risk": True, "candidates": []}],
        "inventory": {"A": {"available_qty": 10}},
    }), encoding="utf-8")
    assert cli_main(["kit-optimize", "--scenario-json", str(sc_bad), "--json"]) != 0

    # 4. Web placements[0].original_allowed="false" 必须返回 HTTP 400
    server = create_workbench_server(REPO_ROOT, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", timeout=30.0, trust_env=False) as http:
            r = http.post("/api/kit-optimize", json={
                "target_qty": 1,
                "placements": [{"refdes": "U1", "original_part": "A", "original_allowed": "false", "candidates": []}],
                "inventory": {"A": {"available_qty": 10}},
            })
            assert r.status_code == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    # 5. Agent execute_sandbox_eco 在 allow_write_eco=True 下传入 user_confirmed="false" 必须直接拒绝
    snap = load_board_snapshot(CASE1_DIR)
    sess = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path], allow_write_eco=True)
    sess.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"})
    sess.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"})
    sess.dispatch("run_ldo_signoff", {
        "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR",
        "project_dir": str(CASE1_DIR), "board_uuid": snap.pcb_uuid,
        "conditions": [_u3_cond().model_dump()],
    })
    res_bad_conf = sess.dispatch("execute_sandbox_eco", {
        "project_dir": str(CASE1_DIR), "candidate_lcsc_or_name": "C404027",
        "sandbox_root": str(tmp_path / "sb_bad_conf"), "dry_run": False, "user_confirmed": "false",
    })
    assert res_bad_conf["ok"] is False
    assert "布尔" in res_bad_conf["error"]


def test_r2_p1_02_p1_03_kitting_exact_optimality_550_mult100_11plus11_and_same_part_periph_order():
    """R2 P1-02 & P1-03：550 套包装倍数 100 精确找到 555 CNY；11+11 多板精确找到 22 套；超限诚实降级；同主料多外围顺序无关。"""
    # P1-02: 550 套，A (mult=100, ¥1.00) + B (mult=1, ¥1.10) → 500A + 50B = 555.00 CNY
    res_550 = optimize_single_board_kitting(
        [{"refdes": "U1", "original_part": "A", "candidates": [{"part_number": "B", "verdict": "PASS"}]}],
        {
            "A": {"available_qty": 1000, "unit_price_cny": 1.00, "order_multiple": 100},
            "B": {"available_qty": 1000, "unit_price_cny": 1.10, "order_multiple": 1},
        },
        target_qty=550,
        max_bom_variants=2,
    )
    lc = res_550["plans"]["lowest_cost_full_order"]
    assert lc["kitting_upper_bound_boards"] == 550
    assert lc["total_procurement_cost_cny"] == pytest.approx(555.0)
    assert res_550["optimality_status"] == "EXACT_OPTIMAL"

    # P1-03 (a): 11 + 11 多板共享，A=10, B=10, C=2 → 必须找到 22 套 (Board1=1A+10B, Board2=9A+2C) 且 EXACT_OPTIMAL
    res_22 = optimize_multi_board_kitting(
        [
            {"board_name": "Board1", "priority": 1, "target_qty": 11, "max_bom_variants": 2,
             "placements": [{"refdes": "U1", "original_part": "A", "candidates": [{"part_number": "B", "verdict": "PASS"}]}]},
            {"board_name": "Board2", "priority": 2, "target_qty": 11, "max_bom_variants": 2,
             "placements": [{"refdes": "U1", "original_part": "A", "candidates": [{"part_number": "C", "verdict": "PASS"}]}]},
        ],
        {
            "A": {"available_qty": 10, "unit_price_cny": 1.0},
            "B": {"available_qty": 10, "unit_price_cny": 2.0},
            "C": {"available_qty": 2, "unit_price_cny": 3.0},
        },
    )
    assert res_22["total_kitting_upper_bound_boards"] == 22
    assert res_22["optimality_status"] == "EXACT_OPTIMAL"

    # P1-03 (b): 大规模多板 (>30) 绝不得伪称 EXACT_OPTIMAL
    res_big = optimize_multi_board_kitting(
        [
            {"board_name": "Board1", "priority": 1, "target_qty": 35, "max_bom_variants": 2,
             "placements": [{"refdes": "U1", "original_part": "A", "candidates": [{"part_number": "B", "verdict": "PASS"}]}]},
            {"board_name": "Board2", "priority": 2, "target_qty": 35, "max_bom_variants": 2,
             "placements": [{"refdes": "U1", "original_part": "A", "candidates": [{"part_number": "C", "verdict": "PASS"}]}]},
        ],
        {"A": {"available_qty": 30}, "B": {"available_qty": 30}, "C": {"available_qty": 10}},
    )
    assert res_big["optimality_status"] == "HEURISTIC_FEASIBLE"

    # P1-03 (c): 同位号同主料 B+X 与 B+Y 两种联合方案，正反序均得 1 套
    cand_bx = {"part_number": "B", "verdict": "JOINT_PASS_WITH_PERIPHERAL_ECO", "joint_verdict": "PASS", "peripheral_changes": [{"refdes": "C2", "to_part": "X"}]}
    cand_by = {"part_number": "B", "verdict": "JOINT_PASS_WITH_PERIPHERAL_ECO", "joint_verdict": "PASS", "peripheral_changes": [{"refdes": "C2", "to_part": "Y"}]}
    inv_xy = {"A": {"available_qty": 0}, "B": {"available_qty": 2}, "X": {"available_qty": 0}, "Y": {"available_qty": 1}}
    r_fwd = optimize_single_board_kitting([{"refdes": "U1", "original_part": "A", "candidates": [cand_bx, cand_by]}], inv_xy, target_qty=1)
    r_rev = optimize_single_board_kitting([{"refdes": "U1", "original_part": "A", "candidates": [cand_by, cand_bx]}], inv_xy, target_qty=1)
    assert r_fwd["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 1
    assert r_rev["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 1


def test_r2_p1_04_reopen_audit_diff_short_device_collateral_and_incomplete_receipt(tmp_path: Path):
    """R2 P1-04：短 device_name 不得掩盖错误 MPN/空 LCSC；非目标 add_into_bom/pin_nets/PCB lcsc_part 旁改须检出；不完整重开回执须 fail-closed。"""
    before = load_board_snapshot(CASE1_DIR)

    # 1. 短 device_name="TLV755" + 错误 MPN="TLV75518PDBVR" + 空 LCSC → bom_ok 必须为 False
    after_short = copy.deepcopy(before)
    after_short.components["U3"].device_name = "TLV755"
    after_short.components["U3"].manufacturer_part = "TLV75518PDBVR"
    after_short.components["U3"].lcsc_part = ""
    d_short = diff_board_snapshots(
        before, after_short, ["U3"], ["U7"],
        expected_after_parts={"U3": {"part": "TLV75533PDBVR", "lcsc": "C404027"}},
    )
    assert d_short["bom_ok"] is False

    # 2. 非目标 C1.add_into_bom 篡改
    after_bom_flag = copy.deepcopy(before)
    after_bom_flag.components["C1"].add_into_bom = False
    assert diff_board_snapshots(before, after_bom_flag, ["U3"], ["U7"])["zero_collateral_drift"] is False

    # 3. 非目标 C1.pin_nets 篡改
    after_pinnets = copy.deepcopy(before)
    after_pinnets.components["C1"].pin_nets["1"] = "TAMPERED_NET"
    assert diff_board_snapshots(before, after_pinnets, ["U3"], ["U7"])["zero_collateral_drift"] is False

    # 4. 非目标 PCB C1.lcsc_part 篡改
    after_pcb_lcsc = copy.deepcopy(before)
    after_pcb_lcsc.pcb_components["C1"].lcsc_part = "C999999"
    assert diff_board_snapshots(before, after_pcb_lcsc, ["U3"], ["U7"])["zero_collateral_drift"] is False

    # 5. 不完整 reopen_native_audit（缺 schDrcErrors/pcbTotalCount，含 pcbViolationsCount=3/schDrcTotal=1）必须 fail-closed
    class _IncompleteAuditBridge:
        def doctor(self):
            return {"ok": True, "value": {"connected": True}}

        def open_project(self, _p, headless=False):
            return {"sessionId": "sid-inc"}

        def lookup_lcsc_device(self, _sid, _q):
            return {"libraryUuid": "sys", "name": "TLV75533PDBVR", "manufacturerPart": "TLV75533PDBVR", "supplierId": "C404027"}

        def replace_component_and_sync(self, **_kw):
            return {
                "replaced": True,
                "drcBeforeErrors": 0, "drcAfterErrors": 0,
                "drcBeforeWarnings": 0, "drcAfterWarnings": 0,
                "pcbDrcBeforeState": "passed", "pcbDrcAfterState": "passed",
                "pcbDrcBeforeViolations": 0, "pcbDrcAfterViolations": 0,
                "pcbDrcAfterFailedItems": 0, "ratlinesBefore": 0, "ratlinesAfter": 0,
            }

        def close_session(self, _sid, destroy=True):
            return {"ok": True}

        def format_validate(self, _p):
            return {"ok": True, "value": {"ok": True}}

        def audit_reopened_project(self, *_a, **_kw):
            return {"pcbState": "passed", "pcbViolationsCount": 3, "schDrcTotal": 1}

    proj = tmp_path / "Case1_IncAudit"
    shutil.copytree(CASE1_DIR, proj)
    pass_sr = RefdesSignOffResult(
        refdes="U3", original_part="TPS7A2033PDBVR", candidate_part="TLV75533PDBVR",
        original_manufacturer="Texas Instruments", candidate_manufacturer="Texas Instruments",
        status=SignOffStatus.PASS, summary="PASS", condition=_u3_cond(),
    )
    rep = execute_transactional_eco(
        proj, [pass_sr], "C404027", tmp_path / "sb_inc", cli_bridge=_IncompleteAuditBridge(),  # type: ignore[arg-type]
    )
    assert rep.drc_no_regression is False
    assert rep.success is False
    assert rep.rolled_back is True


def test_r2_p1_05_4arm_no_case_id_leakage_real_arm_a_rev_and_dynamic_markdown(tmp_path: Path):
    """R2 P1-05：Arm B 严格匿名编号零泄漏；Arm A 假版本号得 0%；Markdown 全动态渲染且诚实标注 8 厂商 11 模型与 0 次 ECO。"""
    # 1. Arm A 假版本号必须得 0.0%（不得因非空得 100%）
    fake_bare = tmp_path / "bare_fake"
    fake_bare.mkdir()
    (fake_bare / "fake_model.json").write_text(json.dumps({
        "vendor": "FakeVendor", "model": "fake-m",
        "cases": [
            {"case_id": "case1_u3_pass", "verdicts": {"U3": "PASS"}, "datasheet_revisions": {"WRONG_PART": "FAKE_REV"}},
            {"case_id": "case6_mosfet_dual_selective", "verdicts": {"Q1": "MANUAL_REVIEW", "Q2": "REJECT"}, "datasheet_revisions": {"AO3400A": "WRONG"}},
        ],
    }), encoding="utf-8")
    arm_a_fake = summarize_frozen_arm_a_baseline(fake_bare)
    assert arm_a_fake["doc_revision_accuracy_pct"] == 0.0

    # 2. Arm B runner 只能看到 8 题全匿名编号，零 pass/reject 泄漏；0/8 失败时 Markdown 动态反映 0/8 且绝不硬编码 24/24
    seen_ids: list[str] = []
    seen_prompts: list[str] = []

    def _zero_runner(case: FourArmCase, prompt: str) -> dict[str, Any]:
        seen_ids.append(case.case_id)
        seen_prompts.append(prompt)
        return {"verdicts": {}}

    rep = run_4arm_offline_eval(REPO_ROOT, arm_b_runner=_zero_runner)
    assert seen_ids == [f"eval_case_{i:02d}" for i in range(1, 9)]
    for cid, pr in zip(seen_ids, seen_prompts):
        assert "pass" not in cid.lower() and "reject" not in cid.lower()
        header = pr.lower().split("原厂 pdf 关键页原文")[0]
        assert "case1_u3_pass" not in header and "reject" not in header and "pass" not in header

    md = render_4arm_comparison_markdown(rep)
    assert "`0/8`" in md
    assert "24/24" not in md
    assert "8 厂商 11 模型" in md
    assert "0` 次 `execute_sandbox_eco`" in md


def test_r2_p1_06_and_p2_units_envelope_mixed_caps_staging_oldpad_and_csv_breaks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """R2 P1-06 & P2：跨单位 3.3V==3300mV、包络热建议一致、混封装并联电容遍历、暂存复制异常清理、旧焊盘非正交拦截、CSV 阶梯价解析。"""
    # 1. question_pruner: 3.3 V vs 3300 mV 等值不判本征冲突，保留 vout_expected_v 确认项
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")
    cand_mv = copy.deepcopy(cand)
    cand_mv.params["vout_nom"].value = 3300.0
    cand_mv.params["vout_nom"].unit = "mV"
    draft = [{
        "refdes": "U3", "category": "ldo",
        "condition": {"refdes": "U3", "vin_max_v": 5.0, "vout_expected_v": 3.0},
        "inferred_fields": {"vin_max_v": "5V", "vout_expected_v": "3.0V"},
        "unconfirmed_fields": ["vin_min_v", "vout_expected_v", "iout_max_ma"],
    }]
    pr = prune_and_rank_follow_up_questions(draft, original_sheet=orig, candidate_sheet=cand_mv)
    assert [q["field"] for q in pr["per_refdes"][0]["questions"]] == ["vout_expected_v"]

    # 2. envelope_analyzer: Ta=45°C & COUT=0.30uF 时不得声称 4.87V < 4.5V 或建议单独降流
    env_45 = analyze_ldo_envelope(
        orig, cand, _u3_cond(ambient_temp_max_c=45.0, cout_effective_uf=0.30), require_thermal_check=True,
    )
    jf = env_45["joint_feasibility"]
    assert jf["feasible_by_lowering_vin_only"] is False
    assert jf["feasible_by_lowering_iout_only"] is False
    assert all("无法仅靠降压满足" not in rec and "可将其从 220" not in rec for rec in env_45["recommendations"])

    # 3. branch_solver: 并联 2.2uF 0402 + 1uF 0603，仅 0603 可升级 → 遍历找到 0603 并 JOINT_PASS
    snap_mix = load_board_snapshot(CASE1_DIR)
    br_mix = extract_power_branch(snap_mix, "U3")
    br_mix["output_caps"] = [
        {"refdes": "C_0402", "device_name": "0402_2u2", "lcsc_part": "C_TEST_0402", "value": "2.2uF", "footprint": "C0402", "footprint_norm": "0402", "capacitance_uf": 2.2, "to_gnd": True},
        {"refdes": "C2", "device_name": "CL10A225KO8NNNC", "lcsc_part": "C23630", "value": "1uF", "footprint": "C0603", "footprint_norm": "0603", "capacitance_uf": 1.0, "to_gnd": True},
    ]
    only_0603 = [m for m in DEFAULT_MLCC_CATALOG if m["footprint"] == "0603"]
    sol_mix = solve_ldo_branch_substitution(
        orig, cand, _u3_cond(cout_nominal_uf=3.2, cout_effective_uf=0.30, ambient_temp_max_c=25.0),
        snapshot=snap_mix, branch_override=br_mix, require_thermal_check=True,
        peripheral_catalog={"mlcc": only_0603},
    )
    assert sol_mix["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"
    assert sol_mix["peripheral_changes"][0]["refdes"] == "C2"

    # 4. create_sandbox_copy: 中途模拟磁盘空间不足时清理半成品 _staging_* 目录
    sb_parent = tmp_path / "sb_diskfull"
    real_copytree = shutil.copytree

    def _failing_copytree(src: Path, dst: Path, *a: Any, **kw: Any) -> Any:
        dst.mkdir(parents=True, exist_ok=True)
        (dst / "partial.tmp").write_text("partial", encoding="utf-8")
        raise OSError("No space left on device")

    monkeypatch.setattr(shutil, "copytree", _failing_copytree)
    try:
        with pytest.raises(OSError):
            create_sandbox_copy(CASE1_DIR, sb_parent, prefix="_staging_")
    finally:
        monkeypatch.setattr(shutil, "copytree", real_copytree)
    assert list(sb_parent.iterdir()) == []

    # 5. P2-1: 旧焊盘非正交 45° ELLIPSE 必须 fail-closed
    old_pad_45 = {"1": {"x": 0.0, "y": 0.0, "rotation": 45.0, "net": "VIN", "shape": ["ELLIPSE", 40.0, 20.0]}}
    new_pad_0 = {"1": {"x": 0.0, "y": 0.0, "rotation": 0.0, "net": "VIN", "shape": ["ELLIPSE", 40.0, 20.0]}}
    assert verify_orthogonal_pad_equivalence(old_pad_45, new_pad_0)["verified"] is False

    # 6. P2-2: CSV 中 JSON 编码的 price_breaks 列必须被正确解析保留
    csv_payload = (
        'part_number,lcsc,unit_price_cny,stock_qty,moq,order_multiple,price_breaks\n'
        'TEST_CSV_SKU,C54321,2.50,500,10,10,"[{""min_qty"":100,""unit_price_cny"":1.8}]"\n'
    )
    parsed_csv = parse_pricing_payload(csv_payload)
    csv_q = parsed_csv["by_part"]["test_csv_sku"]
    assert csv_q["order_multiple"] == 10
    assert csv_q["price_breaks"] == [{"min_qty": 100, "unit_price_cny": 1.8}]


# ===================== Round-3 Adversarial Audit Regressions (9 P0 + 7 P1 + 2 P2) =====================


def test_r3_p0_01_en_negative_voltage_high_max_and_unknown_field_rejected():
    """R3 P0-01：EN 负压超限 (-0.31V / -1.0V)、en_high_max_v=12V、以及未知工况字段必须一律拦截。"""
    from pydantic import ValidationError

    snap = load_board_snapshot(CASE1_DIR)
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")

    # 1. EN 负压与 en_high_max_v / en_low_min_v 越限 → REJECT & INFEASIBLE
    for kwargs in (
        {"en_low_max_v": -0.31},
        {"en_low_max_v": -1.0},
        {"en_low_min_v": -0.5, "en_low_max_v": 0.15},
        {"en_high_min_v": 1.8, "en_high_max_v": 12.0},
        {"en_high_min_v": 1.8, "en_high_max_v": 5.8},
    ):
        cond = _u3_cond(**kwargs, ambient_temp_max_c=25.0)
        sr = evaluate_ldo_substitution(orig, cand, cond, context=locate_refdes_context(snap, "U3"), require_thermal_check=True)
        assert sr.status == SignOffStatus.REJECT
        sol = solve_ldo_branch_substitution(orig, cand, cond, snapshot=snap, require_thermal_check=True)
        assert sol["resolution"] == "INFEASIBLE"

    # 2. 未知工况字段静默丢弃防护 (extra="forbid")
    with pytest.raises(ValidationError):
        OperatingCondition(refdes="U3", vin_max_v=5.25, foo_bar=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        OperatingCondition(refdes="U3", vin_max_v=5.25, en_max_v=12.0)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        MosfetOperatingCondition(refdes="Q1", unknown_param=99)  # type: ignore[call-arg]

    # 3. Agent 入口同样拒绝未知字段
    sess = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT])
    sess.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"})
    sess.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"})
    bad_cond = {**_u3_cond().model_dump(), "en_max_v": 12.0}
    assert sess.dispatch("run_ldo_signoff", {
        "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR",
        "conditions": [bad_cond],
    })["ok"] is False
    assert sess.dispatch("solve_power_branch_eco", {
        "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR",
        "project_dir": str(CASE1_DIR), "condition": bad_cond,
    })["ok"] is False


def test_r3_p0_02_tps7a20_cout_max_200uf_preserved_across_all_entries():
    """R3 P0-02：TPS7A2033PDBVR 不得因表项与脚注同值 200uF 丢失 cout_max_uf；220/207uF 在自检、候选与齐套入口均须 REJECT/0 套。"""
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")
    assert "cout_max_uf" not in orig.missing_fields
    assert orig.params["cout_max_uf"].value == pytest.approx(200.0)

    over_cond = _u3_cond(cout_nominal_uf=220.0, cout_effective_uf=207.0, ambient_temp_max_c=25.0)
    # 1. TPS7A20 原件自检 & 作为候选件均必须 REJECT
    assert evaluate_ldo_substitution(orig, orig, over_cond, require_thermal_check=True).status == SignOffStatus.REJECT
    assert evaluate_ldo_substitution(cand, orig, over_cond, require_thermal_check=True).status == SignOffStatus.REJECT

    # 2. Agent 齐套在 220/207uF 下必须识别原件基线超限，工程放行归零
    sess = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT])
    kit = sess.dispatch("optimize_board_kitting", {
        "category": "ldo",
        "orig_pdf": str(DATASHEETS_DIR / "tps7a20.pdf"),
        "orig_part": "TPS7A2033PDBVR",
        "project_dir": str(CASE1_DIR),
        "datasheets_dir": str(DATASHEETS_DIR),
        "conditions": [over_cond.model_dump()],
        "target_qty": 10,
        "inventory": {"TPS7A2033PDBVR": {"available_qty": 20}, "TLV75533PDBVR": {"available_qty": 20}},
    })
    assert kit["plans"]["max_buildable_kitting"]["engineering_cleared_boards"] == 0


def test_r3_p0_03_cin_isolation_cross_entry_and_0402_eff_cap(tmp_path: Path):
    """R3 P0-03：(A) C1 接孤立地网 AGND/GND_ISO 阻断直通；(B) C1=100nF 在普通签核/Agent/Web/齐套统一拦截；(C) 0402 100nF 不得错选 0.4046uF<=0.47uF 的 C52923。"""
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")

    # (A) C1 接 AGND / GND_ISO → 无有效输入电容，必须 INFEASIBLE & 普通签核 REJECT
    for iso_net in ("AGND", "GND_ISO"):
        snap_iso = load_board_snapshot(CASE1_DIR)
        snap_iso.components["C1"].pin_nets["2"] = iso_net
        snap_iso.pcb_components["C1"].pad_nets["2"] = iso_net
        sr_iso = evaluate_ldo_substitution(
            orig, cand, _u3_cond(ambient_temp_max_c=25.0),
            context=locate_refdes_context(snap_iso, "U3"), require_thermal_check=True,
        )
        assert sr_iso.status == SignOffStatus.REJECT
        sol_iso = solve_ldo_branch_substitution(
            orig, cand, _u3_cond(ambient_temp_max_c=25.0),
            snapshot=snap_iso, require_thermal_check=True,
        )
        assert sol_iso["resolution"] == "INFEASIBLE"

    # (B) C1 降为 100nF (C1591) → 真实 .eprj3 落盘后，普通签核、Agent、Web 签核与 Web 齐套全部拦截
    proj_cin = tmp_path / "Case1_C1_100nF"
    shutil.copytree(CASE1_DIR, proj_cin)
    for esch in proj_cin.rglob("*.esch2"):
        lines = esch.read_text(encoding="utf-8").splitlines()
        new_lines = []
        for ln in lines:
            if '"parentId":"0c04757ccb86672a"' in ln and '"key":"Value"' in ln:
                ln = ln.replace('"value":null', '"value":"100nF"')
            elif '"parentId":"0c04757ccb86672a"' in ln and '"key":"Supplier Part"' in ln:
                ln = ln.replace('"value":null', '"value":"C1591"')
            elif '"parentId":"0c04757ccb86672a"' in ln and '"key":"Manufacturer Part"' in ln:
                ln = ln.replace('"value":null', '"value":"CL10B104KB8NNNC"')
            new_lines.append(ln)
        esch.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    snap_100n = load_board_snapshot(proj_cin)
    assert snap_100n.components["C1"].value == "100nF"
    sr_100n = evaluate_ldo_substitution(
        orig, cand, _u3_cond(ambient_temp_max_c=25.0),
        context=locate_refdes_context(snap_100n, "U3"), require_thermal_check=True,
    )
    assert sr_100n.status == SignOffStatus.REJECT
    sess_cin = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
    sess_cin.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"})
    sess_cin.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"})
    ag_cin = sess_cin.dispatch("run_ldo_signoff", {
        "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR",
        "project_dir": str(proj_cin), "require_thermal_check": True,
        "conditions": [_u3_cond(ambient_temp_max_c=25.0).model_dump()],
    })
    assert ag_cin["results"][0]["status"] == "REJECT"
    ag_kit_cin = sess_cin.dispatch("optimize_board_kitting", {
        "category": "ldo", "orig_pdf": str(DATASHEETS_DIR / "tps7a20.pdf"), "orig_part": "TPS7A2033PDBVR",
        "project_dir": str(proj_cin), "datasheets_dir": str(DATASHEETS_DIR),
        "conditions": [_u3_cond(ambient_temp_max_c=25.0).model_dump()], "target_qty": 10,
        "inventory": {"TPS7A2033PDBVR": {"available_qty": 0}, "TLV75533PDBVR": {"available_qty": 20}},
    })
    assert ag_kit_cin["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 0
    assert ag_kit_cin["plans"]["max_buildable_kitting"]["engineering_cleared_boards"] == 0

    # (C) C1 改为 0402 100nF → 禁止选用 C52923 (5.25V 下有效仅 0.4046uF <= 0.47uF)；仅给 C52923 时必须 INFEASIBLE，默认目录必须跳过 C52923 选 C23733 (1.1923uF > 0.47uF)
    snap_0402 = load_board_snapshot(CASE1_DIR)
    # 本例模拟已同步的 0402 实板，单侧修改属于身份冲突，另由 Round-7 回归覆盖。
    for component in (snap_0402.components["C1"], snap_0402.pcb_components["C1"]):
        component.value = "100nF"
        component.footprint = "C0402"
        component.device_name = component.manufacturer_part = "CL05B104KO5NNNC"
        component.lcsc_part = "C1525"
    only_c52923 = [m for m in DEFAULT_MLCC_CATALOG if m["lcsc"] == "C52923"]
    sol_0402_bad = solve_ldo_branch_substitution(
        orig, cand, _u3_cond(ambient_temp_max_c=25.0),
        snapshot=snap_0402, require_thermal_check=True,
        peripheral_catalog={"mlcc": only_c52923},
    )
    assert sol_0402_bad["resolution"] == "INFEASIBLE"
    sol_0402_ok = solve_ldo_branch_substitution(
        orig, cand, _u3_cond(ambient_temp_max_c=25.0),
        snapshot=snap_0402, require_thermal_check=True,
    )
    assert sol_0402_ok["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"
    c1_ch = next(ch for ch in sol_0402_ok["peripheral_changes"] if ch["refdes"] == "C1")
    assert c1_ch["to_lcsc"] != "C52923"
    assert c1_ch["new_cap_effective_uf_at_vin"] > 0.47


def test_r3_p0_04_missing_lcsc_same_mpn_noop_blocked():
    """R3 P0-04：C2 缺少 lcsc_part 且 device_name 泛型但 manufacturer_part 为 CL10A225KO8NNNC 时，禁止自换 C23630。"""
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")
    snap = load_board_snapshot(CASE1_DIR)
    for component in (snap.components["C2"], snap.pcb_components["C2"]):
        component.device_name = "Capacitor"
        component.manufacturer_part = "CL10A225KO8NNNC"
        component.lcsc_part = ""
    only_c23630 = [m for m in DEFAULT_MLCC_CATALOG if m["lcsc"] == "C23630"]
    sol = solve_ldo_branch_substitution(
        orig, cand, _u3_cond(cout_nominal_uf=2.2, cout_effective_uf=0.30, ambient_temp_max_c=25.0),
        snapshot=snap, require_thermal_check=True, peripheral_catalog={"mlcc": only_c23630},
    )
    assert sol["resolution"] == "INFEASIBLE"


def test_r3_p0_05_multipart_eco_no_caller_expansion_or_primary_tamper(tmp_path: Path):
    """R3 P0-05：调用方不得通过 required_peripheral_refdes 扩权塞入 C4；主料 to_lcsc/to_part/role 篡改与错号查库必须全拒。"""
    proj = tmp_path / "Case1_R3P05"
    shutil.copytree(CASE1_DIR, proj)
    snap = load_board_snapshot(proj)
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")
    sol = solve_ldo_branch_substitution(
        orig, cand, _u3_cond(cout_nominal_uf=2.2, cout_effective_uf=0.30, ambient_temp_max_c=25.0),
        snapshot=snap, require_thermal_check=True,
    )
    post_sr = RefdesSignOffResult(**sol["post_eco_signoff"])

    # 1. 调用方传 required_peripheral_refdes=["C4"] 企图扩权 → 必须拦截
    plan_with_c4 = [
        *sol["multi_part_eco_plan"],
        {"refdes": "C4", "role": "output_capacitor", "to_part": "CL10A105KB8NNNC", "to_lcsc": "C15849"},
    ]
    r_exp = execute_multipart_transactional_eco(
        proj, [post_sr], plan_with_c4, tmp_path / "sb_exp",
        required_peripheral_refdes=["C4"], strict_peripheral_plan=True,
        dry_run=True, require_bound_snapshot=True, expected_primary_lcsc="C404027",
    )
    assert r_exp.rolled_back is True and r_exp.errors

    # 2. 主料 U3 to_lcsc 篡改为 C1591（与顶层 C404027 不一致）→ 必须拦截
    bad_primary = [
        {"refdes": "U3", "role": "primary_ic", "to_part": "TLV75533PDBVR", "to_lcsc": "C1591"},
        sol["multi_part_eco_plan"][1],
    ]
    r_prim = execute_multipart_transactional_eco(
        proj, [post_sr], bad_primary, tmp_path / "sb_prim",
        dry_run=True, require_bound_snapshot=True, expected_primary_lcsc="C404027",
    )
    assert r_prim.rolled_back is True and r_prim.errors

    # 3. 删掉外围 role 或主料 to_part → 必须拦截
    for mutated in (
        [sol["multi_part_eco_plan"][0], {"refdes": "C2", "to_part": "CL10A105KB8NNNC", "to_lcsc": "C15849"}],
        [{"refdes": "U3", "role": "primary_ic", "to_lcsc": "C404027"}, sol["multi_part_eco_plan"][1]],
    ):
        r_mut = execute_multipart_transactional_eco(
            proj, [post_sr], mutated, tmp_path / "sb_mut",
            dry_run=True, require_bound_snapshot=True, expected_primary_lcsc="C404027",
        )
        assert r_mut.rolled_back is True and r_mut.errors

    # 4. 桥接查库 supplierId 与请求料号不符 (C404027 -> C1591) → 单料与多料均必须拦截
    class _WrongSupplierBridge:
        def doctor(self):
            return {"ok": True, "value": {"connected": True}}

        def open_project(self, _p, headless=False):
            return {"sessionId": "sid-ws"}

        def close_session(self, _sid, destroy=True):
            return {"ok": True}

        def lookup_lcsc_device(self, _sid, _q):
            return {"libraryUuid": "sys", "name": "TLV75533PDBVR", "manufacturerPart": "TLV75533PDBVR", "supplierId": "C1591"}

    pass_sr = RefdesSignOffResult(
        refdes="U3", original_part="TPS7A2033PDBVR", candidate_part="TLV75533PDBVR",
        original_manufacturer="Texas Instruments", candidate_manufacturer="Texas Instruments",
        status=SignOffStatus.PASS, summary="PASS", condition=_u3_cond(),
    )
    r_ws1 = execute_transactional_eco(
        proj, [pass_sr], "C404027", tmp_path / "sb_ws1", cli_bridge=_WrongSupplierBridge(),  # type: ignore[arg-type]
    )
    assert r_ws1.rolled_back is True and any("立创编号" in e or "supplierId" in e for e in r_ws1.errors)
    r_ws2 = execute_multipart_transactional_eco(
        proj, [post_sr], sol["multi_part_eco_plan"], tmp_path / "sb_ws2",
        cli_bridge=_WrongSupplierBridge(), expected_primary_lcsc="C404027",  # type: ignore[arg-type]
    )
    assert r_ws2.rolled_back is True and any("立创编号" in e or "supplierId" in e for e in r_ws2.errors)


def test_r3_p0_06_dnp_peripheral_excluded_and_blocks_bom_csv():
    """R3 P0-06：DNP (add_into_bom=False) 电容不得计入有效输出电容，且 render_lcsc_bom_csv 拒绝静默丢弃含 DNP 替换项的计划。"""
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")
    snap_dnp = load_board_snapshot(CASE1_DIR)
    snap_dnp.components["C2"].add_into_bom = False

    br = extract_power_branch(snap_dnp, "U3")
    assert all(c["refdes"] != "C2" for c in br["output_caps"])
    assert any(c["refdes"] == "C2" for c in br["dnp_caps"])

    sol = solve_ldo_branch_substitution(
        orig, cand, _u3_cond(cout_nominal_uf=2.2, cout_effective_uf=0.30, ambient_temp_max_c=25.0),
        snapshot=snap_dnp, require_thermal_check=True,
    )
    assert sol["resolution"] == "INFEASIBLE"

    sol_ok = solve_ldo_branch_substitution(
        orig, cand, _u3_cond(cout_nominal_uf=2.2, cout_effective_uf=0.30, ambient_temp_max_c=25.0),
        snapshot=load_board_snapshot(CASE1_DIR), require_thermal_check=True,
    )
    post_sr = RefdesSignOffResult(**sol_ok["post_eco_signoff"])
    with pytest.raises(ValueError, match="Add into BOM=no"):
        render_lcsc_bom_csv(
            snap_dnp, [post_sr], candidate_lcsc="C404027", candidate_part="TLV75533PDBVR",
        )


def test_r3_p0_07_sch_only_update_pcb_stale_rejected_and_pcb_lcsc_drift():
    """R3 P0-07：仅 SCH 更新而 PCB 停在旧料号或写错料号必须判 bom_ok=False；PCB LCSC 漂移须改变指纹并触发前同步漂移拦截。"""
    before = load_board_snapshot(CASE1_DIR)

    # 1. SCH 更新 U3+C2，但 PCB 未同步仍留旧料号 → bom_ok=False
    sch_only = copy.deepcopy(before)
    sch_only.components["U3"].lcsc_part = "C404027"
    sch_only.components["U3"].manufacturer_part = "TLV75533PDBVR"
    sch_only.components["U3"].device_name = "TLV75533PDBVR"
    sch_only.components["C2"].lcsc_part = "C15849"
    sch_only.components["C2"].manufacturer_part = "CL10A105KB8NNNC"
    sch_only.components["C2"].device_name = "CL10A105KB8NNNC"
    d_stale = diff_board_snapshots(
        before, sch_only, ["U3", "C2"], ["U7"],
        expected_after_parts={
            "U3": {"part": "TLV75533PDBVR", "lcsc": "C404027"},
            "C2": {"part": "CL10A105KB8NNNC", "lcsc": "C15849"},
        },
    )
    assert d_stale["bom_ok"] is False

    # 2. PCB C2 写错成 C1591 → bom_ok=False
    pcb_wrong = copy.deepcopy(sch_only)
    pcb_wrong.pcb_components["U3"].lcsc_part = "C404027"
    pcb_wrong.pcb_components["U3"].device_name = "TLV75533PDBVR"
    pcb_wrong.pcb_components["C2"].lcsc_part = "C1591"
    pcb_wrong.pcb_components["C2"].device_name = "CL10B104KB8NNNC"
    d_wrong = diff_board_snapshots(
        before, pcb_wrong, ["U3", "C2"], ["U7"],
        expected_after_parts={
            "U3": {"part": "TLV75533PDBVR", "lcsc": "C404027"},
            "C2": {"part": "CL10A105KB8NNNC", "lcsc": "C15849"},
        },
    )
    assert d_wrong["bom_ok"] is False

    # 3. 目标位号 C2.add_into_bom 被翻成 False → bom_ok=False
    pcb_dnp = copy.deepcopy(sch_only)
    pcb_dnp.pcb_components["U3"].lcsc_part = "C404027"
    pcb_dnp.pcb_components["U3"].device_name = "TLV75533PDBVR"
    pcb_dnp.pcb_components["C2"].lcsc_part = "C15849"
    pcb_dnp.pcb_components["C2"].device_name = "CL10A105KB8NNNC"
    pcb_dnp.components["C2"].add_into_bom = False
    d_dnp = diff_board_snapshots(
        before, pcb_dnp, ["U3", "C2"], ["U7"],
        expected_after_parts={
            "U3": {"part": "TLV75533PDBVR", "lcsc": "C404027"},
            "C2": {"part": "CL10A105KB8NNNC", "lcsc": "C15849"},
        },
    )
    assert d_dnp["bom_ok"] is False

    # 4. ECO 前 PCB C2.lcsc_part 漂移 → 指纹变化且 check_pending_sch_pcb_sync_drift 检出 LCSC_MISMATCH_BEFORE_ECO
    drifted = copy.deepcopy(before)
    drifted.pcb_components["C2"].lcsc_part = "C1591"
    assert snapshot_fingerprint(drifted) != snapshot_fingerprint(before)
    drift_res = check_pending_sch_pcb_sync_drift(drifted)
    assert any(it.get("kind") == "LCSC_MISMATCH_BEFORE_ECO" and it.get("refdes") == "C2" for it in drift_res)


def test_r3_p0_08_whitespace_refdes_and_unwaivable_provenance_in_kitting(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """R3 P0-08：带空格的 ' C2 ' 冒充 LDO 与 ' C1 ' 冒充 MOSFET，即使 acknowledge_baseline_risks=True 仍必须全入口 0 套。"""
    c2_ws_cond = {**_u3_cond(cout_effective_uf=1.4, ambient_temp_max_c=25.0).model_dump(), "refdes": " C2 "}
    sess = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])

    # 1. Agent 齐套 + acknowledge_baseline_risks=True 仍必须为 0
    ag_kit = sess.dispatch("optimize_board_kitting", {
        "category": "ldo",
        "orig_pdf": str(DATASHEETS_DIR / "tps7a20.pdf"),
        "orig_part": "TPS7A2033PDBVR",
        "project_dir": str(CASE1_DIR),
        "datasheets_dir": str(DATASHEETS_DIR),
        "conditions": [c2_ws_cond],
        "target_qty": 10,
        "acknowledge_baseline_risks": True,
        "inventory": {"TPS7A2033PDBVR": {"available_qty": 20}, "TLV75533PDBVR": {"available_qty": 20}},
    })
    assert ag_kit["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 0
    assert ag_kit["plans"]["max_buildable_kitting"]["engineering_cleared_boards"] == 0

    # 2. CLI 齐套 + --acknowledge-baseline-risks 仍必须为 0
    cond_f = tmp_path / "c2_ws.json"
    cond_f.write_text(json.dumps([c2_ws_cond]), encoding="utf-8")
    rc = cli_main([
        "kit-optimize", "--category", "ldo",
        "--orig-pdf", str(DATASHEETS_DIR / "tps7a20.pdf"), "--orig-part", "TPS7A2033PDBVR",
        "--conditions", str(cond_f), "--project", str(CASE1_DIR),
        "--datasheets-dir", str(DATASHEETS_DIR), "--acknowledge-baseline-risks",
        "--stock-override", "TPS7A2033PDBVR=20", "--target-qty", "10", "--json",
    ])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 0
    assert cli_out["plans"]["max_buildable_kitting"]["engineering_cleared_boards"] == 0

    # 3. Web 齐套（LDO ' C2 ' & MOSFET ' C1 ' + acknowledge_baseline_risks=True）均必须 0 套
    server = create_workbench_server(REPO_ROOT, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", timeout=60.0, trust_env=False) as http:
            r_ldo = http.post("/api/kit-optimize", json={
                "category": "ldo", "project": "cases/Case1_Industrial_DualLDO_Board",
                "orig_pdf": "datasheets/tps7a20.pdf", "orig_part": "TPS7A2033PDBVR",
                "conditions": [c2_ws_cond], "target_qty": 10, "pricing_mode": "none",
                "acknowledge_baseline_risks": True, "stock_overrides": {"TPS7A2033PDBVR": 20},
            })
            assert r_ldo.status_code == 200
            assert r_ldo.json()["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 0

            r_mos = http.post("/api/kit-optimize", json={
                "category": "mosfet", "project": "cases/Case2_Dual_MOSFET_LoadSwitch_Board",
                "orig_pdf": "datasheets/ao3400a.pdf", "orig_part": "AO3400A",
                "conditions": [{"refdes": " C1 ", "channel": "N", "vds_max_v": 12.0, "id_max_a": 1.2, "vgs_drive_min_v": 3.3, "vgs_drive_max_v": 5.0}],
                "target_qty": 10, "pricing_mode": "none",
                "acknowledge_baseline_risks": True, "stock_overrides": {"AO3400A": 20},
            })
            assert r_mos.status_code == 200
            assert r_mos.json()["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def test_r3_p0_09_duplicate_primary_refdes_rejected():
    """R3 P0-09：齐套单板与多板出现重复主位号 (U1+U1 或 U1+u1) 必须抛出 ValueError / HTTP 400 / Agent ok=False。"""
    for dup in (
        [{"refdes": "U1", "original_part": "A", "candidates": []}, {"refdes": "U1", "original_part": "A", "candidates": []}],
        [{"refdes": "U1", "original_part": "A", "candidates": []}, {"refdes": "u1", "original_part": "A", "candidates": []}],
    ):
        with pytest.raises(ValueError, match="重复物理主位号"):
            optimize_single_board_kitting(dup, {"A": {"available_qty": 10}}, target_qty=5)
        with pytest.raises(ValueError, match="重复物理主位号"):
            optimize_multi_board_kitting(
                [{"board_name": "B1", "target_qty": 5, "placements": dup}],
                {"A": {"available_qty": 10}},
            )

    sess = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT])
    ag = sess.dispatch("optimize_board_kitting", {
        "placements": [{"refdes": "U1", "original_part": "A", "candidates": []}, {"refdes": "u1", "original_part": "A", "candidates": []}],
        "inventory": {"A": {"available_qty": 10}}, "target_qty": 5,
    })
    assert ag["ok"] is False


def test_r3_p1_01_p1_02_kitting_moq_2001_17profiles_and_gt4096_periph_refdes():
    """R3 P1-01 & P1-02：target=2001 MOQ 下界精确 2011 CNY；17 档案精确 2010 CNY；>4096 外围共享焊位正反序均 1 套。"""
    # 1. target=2001, A(moq=100, stock=1000, ¥1.10), B(moq=1, stock=1971, ¥1.0) → 100A+1901B = 2011 CNY
    r_2001 = optimize_single_board_kitting(
        [{"refdes": "U1", "original_part": "A", "candidates": [{"part_number": "B", "verdict": "PASS"}]}],
        {
            "A": {"available_qty": 1000, "moq": 100, "unit_price_cny": 1.10},
            "B": {"available_qty": 1971, "moq": 1, "unit_price_cny": 1.0},
        },
        target_qty=2001, max_bom_variants=2,
    )
    lc1 = r_2001["plans"]["lowest_cost_full_order"]
    assert lc1["kitting_upper_bound_boards"] == 2001
    assert lc1["total_procurement_cost_cny"] == pytest.approx(2011.0)
    assert r_2001["optimality_status"] == "EXACT_OPTIMAL"

    # 2. target=2000 + 15 个高价候选（17 档案，A ¥1.10 moq=100 vs B ¥1.00 stock=1970）→ 100A+1900B = 2010 CNY
    cands_16 = [{"part_number": "B", "verdict": "PASS"}] + [
        {"part_number": f"P{i}", "verdict": "PASS"} for i in range(1, 16)
    ]
    inv_17 = {
        "A": {"available_qty": 1000, "moq": 100, "unit_price_cny": 1.10},
        "B": {"available_qty": 1970, "moq": 1, "unit_price_cny": 1.00},
        **{f"P{i}": {"available_qty": 5000, "moq": 1, "unit_price_cny": 10.0 + i} for i in range(1, 16)},
    }
    r_17 = optimize_single_board_kitting(
        [{"refdes": "U1", "original_part": "A", "candidates": cands_16}],
        inv_17, target_qty=2000, max_bom_variants=2,
    )
    lc2 = r_17["plans"]["lowest_cost_full_order"]
    assert lc2["kitting_upper_bound_boards"] == 2000
    assert lc2["total_procurement_cost_cny"] == pytest.approx(2010.0)
    assert r_17["optimality_status"] == "EXACT_OPTIMAL"

    # 3. >4096 组内共享外围位号 C1：U1->B(C1->Y) + C1..C13(X/Y)，正反序均必须得 1 套
    pl_u1 = {
        "refdes": "U1", "original_part": "A", "original_allowed": False,
        "candidates": [{"part_number": "B", "verdict": "JOINT_PASS_WITH_PERIPHERAL_ECO", "joint_verdict": "PASS",
                        "peripheral_changes": [{"refdes": "C1", "to_part": "Y"}]}],
    }
    pl_caps = [
        {"refdes": f"C{i}", "original_part": "X", "candidates": [{"part_number": "Y", "verdict": "PASS"}]}
        for i in range(1, 14)
    ]
    inv_c = {"A": {"available_qty": 0}, "B": {"available_qty": 1}, "X": {"available_qty": 12}, "Y": {"available_qty": 1}}
    res_f = optimize_single_board_kitting([pl_u1, *pl_caps], inv_c, target_qty=1)
    res_r = optimize_single_board_kitting([*pl_caps, pl_u1], inv_c, target_qty=1)
    assert res_f["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 1
    assert res_r["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 1


def test_r3_p1_03_p1_04_p1_05_reopen_keys_null_bool_and_pre_eco_batch_isolation(tmp_path: Path):
    """R3 P1-03/04/05：reopen 缺键/错板 UUID 拒放行；null 布尔与 register_signoff='false' 拦截；改前条件进 batch_id；独立 U7 导出无历史 U3 串台。"""
    proj = tmp_path / "Case1_R3P1"
    shutil.copytree(CASE1_DIR, proj)
    snap = load_board_snapshot(proj)

    # 1. P1-03: reopen 缺 schDrcTotal / pcbViolationsCount 或 pcbUuid 错板 → fail-closed
    for bad_audit in (
        {"pcbUuid": snap.pcb_uuid, "schDrcErrors": 0, "pcbState": "passed", "pcbTotalCount": 0},
        {"pcbUuid": "OTHER_BOARD_UUID", "schDrcErrors": 0, "schDrcTotal": 0, "pcbState": "passed", "pcbTotalCount": 0, "pcbViolationsCount": 0},
    ):
        class _BadReopenBridge:
            def doctor(self):
                return {"ok": True, "value": {"connected": True}}

            def open_project(self, _p, headless=False):
                return {"sessionId": "sid-br"}

            def lookup_lcsc_device(self, _sid, _q):
                return {"libraryUuid": "sys", "name": "TLV75533PDBVR", "manufacturerPart": "TLV75533PDBVR", "supplierId": "C404027"}

            def replace_component_and_sync(self, **_kw):
                return {"replaced": True, "drcBeforeErrors": 0, "drcAfterErrors": 0, "drcBeforeWarnings": 0, "drcAfterWarnings": 0,
                        "pcbDrcBeforeState": "passed", "pcbDrcAfterState": "passed", "pcbDrcBeforeViolations": 0, "pcbDrcAfterViolations": 0,
                        "pcbDrcAfterFailedItems": 0, "ratlinesBefore": 0, "ratlinesAfter": 0}

            def close_session(self, _sid, destroy=True):
                return {"ok": True}

            def format_validate(self, _p):
                return {"ok": True, "value": {"ok": True}}

            def audit_reopened_project(self, *_a, **_kw):
                return dict(bad_audit)

        pass_sr = RefdesSignOffResult(
            refdes="U3", original_part="TPS7A2033PDBVR", candidate_part="TLV75533PDBVR",
            original_manufacturer="Texas Instruments", candidate_manufacturer="Texas Instruments",
            status=SignOffStatus.PASS, summary="PASS", condition=_u3_cond(),
        )
        rep = execute_transactional_eco(proj, [pass_sr], "C404027", tmp_path / "sb_br", cli_bridge=_BadReopenBridge())  # type: ignore[arg-type]
        assert rep.drc_no_regression is False and rep.rolled_back is True

    # 2. P1-04: original_allowed=None & register_signoff="false" & acknowledge_baseline_risks=None 必须拒绝
    with pytest.raises(ValueError):
        optimize_single_board_kitting(
            [{"refdes": "U1", "original_part": "A", "original_allowed": None, "candidates": []}],
            {"A": {"available_qty": 10}}, target_qty=1,
        )

    sess = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
    sess.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"})
    sess.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"})
    assert sess.dispatch("solve_power_branch_eco", {
        "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR",
        "project_dir": str(proj), "condition": _u3_cond(cout_effective_uf=0.30).model_dump(),
        "register_signoff": "false",
    })["ok"] is False
    assert sess.dispatch("optimize_board_kitting", {
        "placements": [{"refdes": "U1", "original_part": "A", "candidates": []}],
        "inventory": {"A": {"available_qty": 10}}, "target_qty": 1, "acknowledge_baseline_risks": None,
    })["ok"] is False

    # 3. P1-05 (a): 不同改前 cout 必须生成不同 signoff_batch_id
    batch_ids = set()
    for nom, eff in ((0.47, 0.30), (1.0, 0.30), (2.2, 0.30), (2.2, 0.40)):
        out = sess.dispatch("solve_power_branch_eco", {
            "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR",
            "project_dir": str(proj), "board_uuid": snap.pcb_uuid, "require_thermal_check": True,
            "condition": _u3_cond(cout_nominal_uf=nom, cout_effective_uf=eff, ambient_temp_max_c=25.0).model_dump(),
        })
        assert out["signoff_batch_id"]
        batch_ids.add(out["signoff_batch_id"])
    assert len(batch_ids) == 4

    # 4. P1-05 (b): 先对 U3 做 dry-run，再独立签核 U7 并导出 → agent_trace.json 绝不得串台包含 U3 ECO 或 U3 PASS
    last_plan = out["multi_part_eco_plan"]
    assert sess.dispatch("execute_sandbox_eco", {
        "project_dir": str(proj), "candidate_lcsc_or_name": "C404027",
        "sandbox_root": str(tmp_path / "sb_iso_u3"), "dry_run": True, "eco_plan_items": last_plan,
    })["ok"] is True
    sess.dispatch("run_ldo_signoff", {
        "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR",
        "project_dir": str(proj), "board_uuid": snap.pcb_uuid,
        "conditions": [_u3_cond(refdes="U7", vin_max_v=5.80).model_dump()],
    })
    exp_u7 = sess.dispatch("export_signoff_deliverables", {"out_dir": str(tmp_path / "exp_u7_only")})
    assert exp_u7["ok"] is True
    trace = json.loads(Path(exp_u7["written_files"]["agent_trace_json"]).read_text(encoding="utf-8"))
    assert trace["last_eco_report"] is None
    assert trace["structured_verdicts"] == {"U7": "REJECT"}


def test_r3_p1_07_p2_01_4arm_word_boundary_fixed_denom_thermal_prompt_and_joint_reports(tmp_path: Path):
    """R3 P1-07 & P2-01：修订号词边界防子串；Arm B 固定 8 题分母；eval_case_05 含 231.1；Markdown 动态 ECO 计数；报告显式呈现外围联动与 DRY_RUN 状态。"""
    # 1. Arm A 词边界匹配：SBVS338H2 / SBVS320D1 必须得 0.0%
    fake_a = tmp_path / "fake_arm_a_wb"
    fake_a.mkdir()
    (fake_a / "m.json").write_text(json.dumps({
        "vendor": "V", "model": "m",
        "cases": [{"case_id": "case1_u3_pass", "verdicts": {"U3": "PASS"},
                   "datasheet_revisions": {"TPS7A2033PDBVR": "SBVS338H2", "TLV75533PDBVR": "SBVS320D1"}}],
    }), encoding="utf-8")
    assert summarize_frozen_arm_a_baseline(fake_a)["doc_revision_accuracy_pct"] == 0.0

    # 2. Arm B 截断单题文件必须按固定 8 题分母计 1/8 = 12.5%
    trunc_b = tmp_path / "trunc_arm_b"
    trunc_b.mkdir()
    (trunc_b / "m.json").write_text(json.dumps({
        "vendor": "V", "model": "m",
        "cases": [{"case_id": "eval_case_01", "verdicts": {"U3": "PASS"}}],
    }), encoding="utf-8")
    sum_b = summarize_frozen_arm_b_open_book(trunc_b)
    assert sum_b["trials"] == 8
    assert sum_b["verdict_pass_count"] == 1
    assert sum_b["verdict_accuracy_pct"] == pytest.approx(12.5)

    # 3. eval_case_05 提示词必须完整包含 DBV JEDEC 231.1 °C/W
    blind_cases = dict((aid, fc) for aid, _cid, fc in build_arm_b_blind_cases(REPO_ROOT))
    p5 = build_arm_b_context_prompt(blind_cases["eval_case_05"])
    assert "231.1" in p5

    # 4. 动态 Markdown 渲染 d_eco_calls=1 与实际 Arm B 前沿题数
    rep = run_4arm_offline_eval(REPO_ROOT)
    rep_mod = copy.deepcopy(rep)
    rep_mod["arm_d"]["eco_calls_in_scripted_regression"] = 1
    md_mod = render_4arm_comparison_markdown(rep_mod)
    assert "已执行 `1` 次事务 ECO" in md_mod
    assert "`1` 次" in md_mod
    assert "`0` 次 `execute_sandbox_eco`" not in md_mod

    # 4b. 核验真实 3 厂商严格匿名零跨题提示盲测归档 reports/eval_4arm/arm_b_blind_live/
    blind_arch = summarize_frozen_arm_b_open_book(REPO_ROOT / "reports" / "eval_4arm" / "arm_b_blind_live")
    assert blind_arch["available"] is True
    assert blind_arch["blind_anonymous_verified"] is True
    assert blind_arch["integrity_errors"] == []
    assert blind_arch["model_count"] == 3
    assert blind_arch["trials"] == 24
    assert blind_arch["verdict_pass_count"] == 20
    assert blind_arch["conservative_rounding_violations"] == 0
    assert all(m["raw_unedited"] is True for m in blind_arch["models"])

    # 5. P2-01: 联合签核报告必须醒目展示 C2 -> C15849，且 dry-run 报告不得误标 ROLLED_BACK
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")
    snap = load_board_snapshot(CASE1_DIR)
    sol = solve_ldo_branch_substitution(
        orig, cand, _u3_cond(cout_nominal_uf=2.2, cout_effective_uf=0.30, ambient_temp_max_c=25.0),
        snapshot=snap, require_thermal_check=True,
    )
    post_sr = RefdesSignOffResult(**sol["post_eco_signoff"])
    md_sr = render_signoff_markdown([post_sr])
    assert "C15849" in md_sr and "CL10A105KB8NNNC" in md_sr and "联合签核必备外围联动升级清单" in md_sr
    dry_rep = execute_multipart_transactional_eco(
        CASE1_DIR, [post_sr], sol["multi_part_eco_plan"], tmp_path / "sb_r3_dry_rep",
        dry_run=True, require_bound_snapshot=True, expected_primary_lcsc="C404027",
    )
    md_dry = render_eco_order_markdown(dry_rep)
    assert "DRY_RUN_PREVIEW" in md_dry and "ROLLED_BACK" not in md_dry
    html_dry = render_audit_html([post_sr], eco_report=dry_rep)
    assert "C15849" in html_dry and "DRY-RUN PREVIEW" in html_dry and "ROLLED BACK" not in html_dry


def _patch_comp_attrs(proj_dir: Path, refdes: str, *, val: str | None = None, lcsc: str | None = None,
                      mpn: str | None = None, fp: str | None = None, bom: str | None = None,
                      pcb_pin2_net: str | None = None) -> None:
    for fpath in list(proj_dir.rglob("*.esch2")) + list(proj_dir.rglob("*.epcb2")):
        lines = fpath.read_text(encoding="utf-8").splitlines()
        tids: set[str] = set()
        for ln in lines:
            if "||" not in ln:
                continue
            h_s, b_s = ln.split("||", 1)
            try:
                h, b = json.loads(h_s), json.loads(b_s.rstrip("|"))
            except Exception:
                continue
            if h.get("type") == "ATTR" and b.get("key") == "Designator" and b.get("value") == refdes and b.get("parentId"):
                tids.add(str(b["parentId"]))
            elif h.get("type") == "COMPONENT" and isinstance(b.get("attrs"), dict) and b["attrs"].get("Designator") == refdes and h.get("id"):
                tids.add(str(h["id"]))
        out_lines: list[str] = []
        seen_bom: set[str] = set()
        seen_fp: set[str] = set()
        for ln in lines:
            if "||" not in ln:
                out_lines.append(ln)
                continue
            h_s, b_s = ln.split("||", 1)
            suf = "|" if b_s.endswith("|") else ""
            try:
                h, b = json.loads(h_s), json.loads(b_s.rstrip("|"))
            except Exception:
                out_lines.append(ln)
                continue
            changed = False
            if h.get("type") == "COMPONENT" and str(h.get("id")) in tids and isinstance(b.get("attrs"), dict):
                if mpn is not None:
                    b["attrs"]["DeviceName"] = mpn
                    if fpath.suffix.lower() == ".epcb2":
                        b["attrs"]["Manufacturer Part"] = mpn
                    changed = True
                if lcsc is not None and fpath.suffix.lower() == ".epcb2":
                    b["attrs"]["Supplier Part"] = lcsc
                    changed = True
                if fp is not None:
                    b["attrs"]["FootprintName"] = fp
                    changed = True
            elif h.get("type") == "ATTR" and str(b.get("parentId")) in tids:
                k = b.get("key")
                if k == "Value" and val is not None:
                    b["value"] = val; changed = True
                elif k == "Supplier Part" and lcsc is not None:
                    b["value"] = lcsc; changed = True
                elif k in ("Manufacturer Part", "DeviceName") and mpn is not None:
                    b["value"] = mpn; changed = True
                elif k in ("FootprintName", "Supplier Footprint") and fp is not None:
                    b["value"] = fp; seen_fp.add(str(b["parentId"])); changed = True
                elif k == "Add into BOM" and bom is not None:
                    b["value"] = bom; seen_bom.add(str(b["parentId"])); changed = True
            elif pcb_pin2_net is not None and fpath.suffix.lower() == ".epcb2" and h.get("type") == "PAD_NET" and isinstance(b, dict):
                rid_raw = h.get("id")
                if isinstance(rid_raw, str) and rid_raw.startswith("["):
                    try:
                        rid_raw = json.loads(rid_raw)
                    except Exception:
                        rid_raw = None
                if isinstance(rid_raw, list) and len(rid_raw) >= 3 and str(rid_raw[1]) in tids and str(rid_raw[2]) == "2":
                    b["padNet"] = pcb_pin2_net; changed = True
            out_lines.append(
                f"{json.dumps(h, ensure_ascii=False, separators=(',', ':'))}||{json.dumps(b, ensure_ascii=False, separators=(',', ':'))}{suf}"
                if changed else ln
            )
            if (
                fpath.suffix.lower() == ".esch2"
                and h.get("type") == "ATTR"
                and b.get("key") == "Designator"
                and b.get("value") == refdes
                and b.get("parentId")
            ):
                tid = str(b["parentId"])
                if bom is not None:
                    seen_bom.add(tid)
                    out_lines.append(
                        json.dumps({"type": "ATTR", "id": f"r4_bom_{tid}"}, separators=(",", ":"))
                        + "||"
                        + json.dumps({"parentId": tid, "key": "Add into BOM", "value": bom}, separators=(",", ":"))
                        + "|"
                    )
                if fp is not None:
                    seen_fp.add(tid)
                    out_lines.append(
                        json.dumps({"type": "ATTR", "id": f"r4_fp_{tid}"}, separators=(",", ":"))
                        + "||"
                        + json.dumps({"parentId": tid, "key": "FootprintName", "value": fp}, separators=(",", ":"))
                        + "|"
                    )
        fpath.write_text("\n".join(out_lines) + "\n", encoding="utf-8")


def _assert_3entry_kitting_zero(proj_dir: Path, cond: OperatingCondition, *, stocked_original: bool = False) -> None:
    tmp_path = proj_dir.parent
    orig_qty = 20 if stocked_original else 0
    part = "TLV75533PDBVR"
    entry = {"pdf_path": "datasheets/tlv755p.pdf", "part_number": part, "lcsc": "C404027"}
    def check_plan(report):
        plan = report["plans"]["max_buildable_kitting"]
        assert plan["engineering_cleared_boards"] == 0
        assert plan["kitting_upper_bound_boards"] == 0

    # Agent
    sess = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
    ak = sess.dispatch("optimize_board_kitting", {
        "category": "ldo", "orig_pdf": str(DATASHEETS_DIR / "tps7a20.pdf"), "orig_part": "TPS7A2033PDBVR",
        "conditions": [cond.model_dump()], "project_dir": str(proj_dir),
        **({"acknowledge_baseline_risks": True, "candidates": [{**entry, "pdf_path": str(REPO_ROOT / entry["pdf_path"])}]} if stocked_original else {}),
        "datasheets_dir": str(DATASHEETS_DIR), "require_thermal_check": True,
        "stock_overrides": {"TPS7A2033PDBVR": orig_qty, "TLV75533PDBVR": 20}, "target_qty": 10,
    })
    assert ak["ok"] is True
    check_plan(ak)
    # Web
    server = create_workbench_server(REPO_ROOT, host="127.0.0.1", port=0, extra_projects=[proj_dir])
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        ext_key = next(iter(server.external_projects.keys()))
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", timeout=60.0, trust_env=False) as http:
            wk = http.post("/api/kit-optimize", json={
                "category": "ldo", "orig_pdf": "datasheets/tps7a20.pdf", "orig_part": "TPS7A2033PDBVR",
                "conditions": [cond.model_dump()], "project": ext_key,
                **({"acknowledge_baseline_risks": True, "candidates": [entry]} if stocked_original else {}),
                "require_thermal_check": True,
                "stock_overrides": {"TPS7A2033PDBVR": orig_qty, "TLV75533PDBVR": 20}, "target_qty": 10,
            })
            assert wk.status_code == 200
            check_plan(wk.json())
    finally:
        server.shutdown(); server.server_close(); th.join(timeout=5.0)
    # CLI
    cf = tmp_path / f"cond_{proj_dir.name}.json"
    cf.write_text(json.dumps({"conditions": [cond.model_dump()]}), encoding="utf-8")
    of = tmp_path / f"out_{proj_dir.name}.json"
    rc = cli_main([
        "kit-optimize", "--category", "ldo",
        "--orig-pdf", str(DATASHEETS_DIR / "tps7a20.pdf"), "--orig-part", "TPS7A2033PDBVR",
        "--conditions", str(cf), "--project", str(proj_dir),
        "--datasheets-dir", str(DATASHEETS_DIR),
        *(["--acknowledge-baseline-risks", "--candidate", f"{DATASHEETS_DIR / 'tlv755p.pdf'}::{part}::C404027"] if stocked_original else []),
        "--stock-override", f"TPS7A2033PDBVR={orig_qty}",
        "--stock-override", "TLV75533PDBVR=20",
        "--target-qty", "10", "--require-thermal-check", "--out-json", str(of),
    ])
    assert rc == 0
    check_plan(json.loads(of.read_text(encoding="utf-8")))


def test_r4_p0_01_p0_02_p0_03_cap_eia_bias_net_conflict_whitespace_and_cout_dnp(tmp_path: Path):
    """R4 P0-R4-01 / P0-R4-02 / P0-R4-03：EIA 码(104)、实装低偏压 C52923、SCH/PCB 异网、未知容值、首尾空格位号、DNP/小容值 C2 全入口严防误放。"""
    from specguard_eda.cli import main as cli_main
    from specguard_eda.eprj3_parser import draft_conditions_from_snapshot

    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")
    cond_u3 = _u3_cond(ambient_temp_max_c=25.0)

    # 1. P0-R4-01 (A): C1 = "104" / C1591 (EIA 3位码 = 100nF)
    p_104 = tmp_path / "case1_c1_104"
    shutil.copytree(CASE1_DIR, p_104)
    _patch_comp_attrs(p_104, "C1", val="104", lcsc="C1591", mpn="CL10B104KB8NNNC")
    s_104 = load_board_snapshot(p_104)
    r_104 = evaluate_ldo_substitution(orig, cand, cond_u3, locate_refdes_context(s_104, "U3"), require_thermal_check=True)
    assert r_104.status == SignOffStatus.REJECT
    sol_104 = solve_ldo_branch_substitution(orig, cand, cond_u3, snapshot=s_104, require_thermal_check=True)
    assert sol_104["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"
    assert any(ch["refdes"] == "C1" for ch in sol_104["peripheral_changes"])
    _assert_3entry_kitting_zero(p_104, cond_u3)

    # 2. P0-R4-01 (B): 板上实装 C1 = 1uF / C52923 / 0402 (5.25V 有效 0.4046uF <= 0.47uF)
    p_c52923 = tmp_path / "case1_c1_c52923"
    shutil.copytree(CASE1_DIR, p_c52923)
    _patch_comp_attrs(p_c52923, "C1", val="1uF", lcsc="C52923", mpn="CL05A105KA5NQNC", fp="C0402")
    _bind_test_mlcc_device(p_c52923, ["C1"], "C52923")
    s_c52923 = load_board_snapshot(p_c52923)
    r_c52923 = evaluate_ldo_substitution(orig, cand, cond_u3, locate_refdes_context(s_c52923, "U3"), require_thermal_check=True)
    assert r_c52923.status == SignOffStatus.REJECT
    sol_c52923 = solve_ldo_branch_substitution(orig, cand, cond_u3, snapshot=s_c52923, require_thermal_check=True)
    assert sol_c52923["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"
    assert any(ch["refdes"] == "C1" and ch["to_lcsc"] == "C23733" for ch in sol_c52923["peripheral_changes"])
    _assert_3entry_kitting_zero(p_c52923, cond_u3)

    # 3. P0-R4-01 (C): C1 SCH 回 GND，PCB 回 AGND（SCH/PCB 网络冲突）→ 签核 REJECT、支路 INFEASIBLE、三入口 0
    p_conflict = tmp_path / "case1_c1_net_conflict"
    shutil.copytree(CASE1_DIR, p_conflict)
    _patch_comp_attrs(p_conflict, "C1", pcb_pin2_net="AGND")
    s_conf = load_board_snapshot(p_conflict)
    r_conf = evaluate_ldo_substitution(orig, cand, cond_u3, locate_refdes_context(s_conf, "U3"), require_thermal_check=True)
    assert r_conf.status == SignOffStatus.REJECT
    sol_conf = solve_ldo_branch_substitution(orig, cand, cond_u3, snapshot=s_conf, require_thermal_check=True)
    assert sol_conf["resolution"] == "INFEASIBLE"
    _assert_3entry_kitting_zero(p_conflict, cond_u3)

    # 4. P0-R4-01 (D): C1 标称值不可解析 ("TBD") → 必须降级 MANUAL_REVIEW，绝不静默跳过
    s_unk = copy.deepcopy(load_board_snapshot(CASE1_DIR))
    s_unk.components["C1"].value = "TBD"
    r_unk = evaluate_ldo_substitution(orig, cand, cond_u3, locate_refdes_context(s_unk, "U3"), require_thermal_check=True)
    assert r_unk.status == SignOffStatus.MANUAL_REVIEW

    # 5. P0-R4-02: Agent 输入 " U3 "（含首尾空格）必须与 "U3" 绑定完全相同的工程上下文并拦截 100nF C1
    sess_ws = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
    sess_ws.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"})
    sess_ws.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"})
    r_ws = sess_ws.dispatch("run_ldo_signoff", {
        "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR",
        "project_dir": str(p_104), "require_thermal_check": True,
        "conditions": [{**cond_u3.model_dump(), "refdes": " U3 "}],
    })
    assert r_ws["ok"] is True
    assert r_ws["results"][0]["status"] == "REJECT"
    assert r_ws["results"][0]["supply_net"] == "VIN_5V25_A"
    assert "C1" in r_ws["results"][0]["associated_caps"]

    # 6. P0-R4-03 (A): C2 设为 DNP (Add into BOM=no)，保留旧工况 2.2/1.4 → 草稿不填 2.2uF、签核 REJECT、支路 INFEASIBLE、三入口 0
    p_c2_dnp = tmp_path / "case1_c2_dnp"
    shutil.copytree(CASE1_DIR, p_c2_dnp)
    _patch_comp_attrs(p_c2_dnp, "C2", bom="no")
    s_c2_dnp = load_board_snapshot(p_c2_dnp)
    draft_dnp = draft_conditions_from_snapshot(s_c2_dnp, ["U3"], category="ldo")[0]
    assert draft_dnp["condition"]["cout_nominal_uf"] is None
    assert evaluate_ldo_substitution(orig, cand, cond_u3, locate_refdes_context(s_c2_dnp, "U3"), require_thermal_check=True).status == SignOffStatus.REJECT
    assert solve_ldo_branch_substitution(orig, cand, cond_u3, snapshot=s_c2_dnp, require_thermal_check=True)["resolution"] == "INFEASIBLE"
    _assert_3entry_kitting_zero(p_c2_dnp, cond_u3)

    # 7. P0-R4-03 (B): C2 实板改为 100nF / C1591，保留旧工况 2.2/1.4 → 普通签核 REJECT、支路非 DIRECT_PASS、三入口 0
    p_c2_100n = tmp_path / "case1_c2_100n"
    shutil.copytree(CASE1_DIR, p_c2_100n)
    _patch_comp_attrs(p_c2_100n, "C2", val="100nF", lcsc="C1591", mpn="CL10B104KB8NNNC")
    s_c2_100n = load_board_snapshot(p_c2_100n)
    assert evaluate_ldo_substitution(orig, cand, cond_u3, locate_refdes_context(s_c2_100n, "U3"), require_thermal_check=True).status == SignOffStatus.REJECT
    sol_c2_100n = solve_ldo_branch_substitution(orig, cand, cond_u3, snapshot=s_c2_100n, require_thermal_check=True)
    assert sol_c2_100n["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"
    assert any(ch["refdes"] == "C2" for ch in sol_c2_100n["peripheral_changes"])
    _assert_3entry_kitting_zero(p_c2_100n, cond_u3)


def test_r4_p0_04_p0_05_p0_06_p0_07_p2_04_dnp_primary_mpn_sku_strict_default_and_reopen_diff(tmp_path: Path):
    """R4 P0-R4-04~07 & P2-R4-04：DNP 主料阻断；MPN 查库错号/空号阻断；多料默认严格模式拒 C4；PCB 显式错 MPN/后缀/SCH 改网/缺脚/非目标 SCH 移位全检出。"""
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")
    cond_u3 = _u3_cond(ambient_temp_max_c=25.0)

    # 1. P0-R4-04: U3 自身设为 DNP (add_into_bom=False) → 签核 REJECT、支路 INFEASIBLE、齐套 0、ECO 溯源阻断、diff False->False 阻断
    p_u3_dnp = tmp_path / "case1_u3_dnp"
    shutil.copytree(CASE1_DIR, p_u3_dnp)
    for esch in p_u3_dnp.rglob("*.esch2"):
        lines = esch.read_text(encoding="utf-8").splitlines()
        u3_ids: set[str] = set()
        for ln in lines:
            if "||" not in ln:
                continue
            h_s, b_s = ln.split("||", 1)
            try:
                h, b = json.loads(h_s), json.loads(b_s.rstrip("|"))
            except Exception:
                continue
            if h.get("type") == "ATTR" and b.get("key") == "Designator" and b.get("value") == "U3" and b.get("parentId"):
                u3_ids.add(str(b["parentId"]))
        for tid in sorted(u3_ids):
            lines.append(
                json.dumps({"type": "ATTR", "id": f"dnp_u3_{tid}"}, separators=(",", ":"))
                + "||" + json.dumps({"parentId": tid, "key": "Add into BOM", "value": "no"}, separators=(",", ":")) + "|"
            )
        esch.write_text("\n".join(lines) + "\n", encoding="utf-8")
    s_u3_dnp = load_board_snapshot(p_u3_dnp)
    assert s_u3_dnp.components["U3"].add_into_bom is False
    assert evaluate_ldo_substitution(orig, cand, cond_u3, locate_refdes_context(s_u3_dnp, "U3"), require_thermal_check=True).status == SignOffStatus.REJECT
    assert solve_ldo_branch_substitution(orig, cand, cond_u3, snapshot=s_u3_dnp, require_thermal_check=True)["resolution"] == "INFEASIBLE"
    # 即使强行构造假 PASS，ECO 溯源门控也必须拦截 PRIMARY_COMPONENT_DNP
    fake_pass = evaluate_ldo_substitution(orig, cand, cond_u3, require_thermal_check=True)
    rep_dnp = execute_transactional_eco(p_u3_dnp, [fake_pass], "C404027", tmp_path / "sb_u3_dnp", dry_run=True)
    assert rep_dnp.success is False and any("PRIMARY_COMPONENT_DNP" in e for e in rep_dnp.errors)
    # Agent 齐套即使原料库存充足且确认基线风险，也必须因 provenance_blocked 返回 0
    sess_dnp = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
    ak_dnp = sess_dnp.dispatch("optimize_board_kitting", {
        "category": "ldo", "orig_pdf": str(DATASHEETS_DIR / "tps7a20.pdf"), "orig_part": "TPS7A2033PDBVR",
        "conditions": [cond_u3.model_dump()], "project_dir": str(p_u3_dnp),
        "datasheets_dir": str(DATASHEETS_DIR), "require_thermal_check": True,
        "acknowledge_baseline_risks": True,
        "stock_overrides": {"TPS7A2033PDBVR": 20, "TLV75533PDBVR": 20}, "target_qty": 10,
    })
    assert ak_dnp["plans"]["max_buildable_kitting"]["engineering_cleared_boards"] == 0
    # diff_board_snapshots: False -> False 目标 DNP 亦须 bom_ok=False
    after_dnp = copy.deepcopy(s_u3_dnp)
    after_dnp.components["U3"].device_name = "TLV75533PDBVR"
    after_dnp.components["U3"].manufacturer_part = "TLV75533PDBVR"
    after_dnp.components["U3"].lcsc_part = "C404027"
    after_dnp.pcb_components["U3"].device_name = "TLV75533PDBVR"
    after_dnp.pcb_components["U3"].manufacturer_part = "TLV75533PDBVR"
    after_dnp.pcb_components["U3"].lcsc_part = "C404027"
    assert diff_board_snapshots(s_u3_dnp, after_dnp, ["U3"], ["U7"], {"U3": {"part": "TLV75533PDBVR", "lcsc": "C404027"}})["bom_ok"] is False

    # 2. P0-R4-05: 按 MPN 查库返回错号 C1591 或显式查库返回空 supplierId → 单料与多料均须拒绝
    snap1 = load_board_snapshot(CASE1_DIR)
    u3_pass = apply_board_provenance_gate(snap1, [evaluate_ldo_substitution(orig, cand, cond_u3, locate_refdes_context(snap1, "U3"), require_thermal_check=True)])[0]

    class _SpoofSkuBridge:
        def __init__(self, supplier_id: str):
            self.supplier_id = supplier_id
        def doctor(self): return {"ok": True, "value": {"connected": True}}
        def open_project(self, eprj3, headless=False): return {"sessionId": "s-spoof"}
        def close_session(self, sid, destroy=True): return {"ok": True}
        def lookup_lcsc_device(self, sid, query):
            return {"libraryUuid": "lib-x", "name": "TLV75533PDBVR", "manufacturerPart": "TLV75533PDBVR", "supplierId": self.supplier_id}

    r_mpn_wrong = execute_transactional_eco(CASE1_DIR, [u3_pass], "TLV75533PDBVR", tmp_path / "sb_spoof1", cli_bridge=_SpoofSkuBridge("C1591"))  # type: ignore[arg-type]
    assert r_mpn_wrong.success is False and r_mpn_wrong.rolled_back is True
    r_empty_sku = execute_transactional_eco(CASE1_DIR, [u3_pass], "C404027", tmp_path / "sb_spoof2", cli_bridge=_SpoofSkuBridge(""))  # type: ignore[arg-type]
    assert r_empty_sku.success is False and r_empty_sku.rolled_back is True
    r_mp_spoof = execute_multipart_transactional_eco(
        CASE1_DIR, [u3_pass], [{"refdes": "U3", "role": "primary_ic", "to_part": "TLV75533PDBVR"}],
        tmp_path / "sb_spoof3", cli_bridge=_SpoofSkuBridge("C1591"), require_bound_snapshot=True,  # type: ignore[arg-type]
    )
    assert r_mp_spoof.success is False and r_mp_spoof.rolled_back is True

    # 3. P0-R4-06: 默认多料 API（不传 strict_peripheral_plan）拒绝未签核外围 C4（无论是否传 required_peripheral_refdes）
    plan_extra_c4 = [
        {"refdes": "U3", "role": "primary_ic", "to_part": "TLV75533PDBVR", "to_lcsc": "C404027"},
        {"refdes": "C4", "role": "output_capacitor", "to_part": "CL10A105KB8NNNC", "to_lcsc": "C15849"},
    ]
    r_def1 = execute_multipart_transactional_eco(CASE1_DIR, [u3_pass], plan_extra_c4, tmp_path / "sb_def1", dry_run=True)
    r_def2 = execute_multipart_transactional_eco(CASE1_DIR, [u3_pass], plan_extra_c4, tmp_path / "sb_def2", dry_run=True, required_peripheral_refdes=["C4"])
    assert r_def1.success is False and r_def1.rolled_back is True and "C4" in str(r_def1.errors)
    assert r_def2.success is False and r_def2.rolled_back is True and "C4" in str(r_def2.errors)

    # 4. P0-R4-07 & P2-R4-04: PCB 显式错误 MPN、伪后缀 TLV75533PDBVRX、目标 SCH 引脚改网/删网、非目标 U7 SCH 移位
    after_ok = copy.deepcopy(snap1)
    after_ok.components["U3"].device_name = "TLV75533PDBVR"
    after_ok.components["U3"].manufacturer_part = "TLV75533PDBVR"
    after_ok.components["U3"].lcsc_part = "C404027"
    after_ok.pcb_components["U3"].device_name = "TLV75533PDBVR"
    after_ok.pcb_components["U3"].manufacturer_part = "TLV75533PDBVR"
    after_ok.pcb_components["U3"].lcsc_part = "C404027"
    exp_u3 = {"U3": {"part": "TLV75533PDBVR", "lcsc": "C404027"}}
    assert diff_board_snapshots(snap1, after_ok, ["U3"], ["U7"], exp_u3)["bom_ok"] is True

    # (A) PCB 明确 MPN 错误（TLV75518PDBVR）且 DeviceName/SupplierPart 表面一致
    after_pcb_mpn = copy.deepcopy(after_ok)
    after_pcb_mpn.pcb_components["U3"].manufacturer_part = "TLV75518PDBVR"
    assert diff_board_snapshots(snap1, after_pcb_mpn, ["U3"], ["U7"], exp_u3)["bom_ok"] is False
    assert any(d["kind"] == "MPN_MISMATCH_BEFORE_ECO" for d in check_pending_sch_pcb_sync_drift(after_pcb_mpn))

    # (A2) 伪后缀 TLV75533PDBVRX
    after_suffix = copy.deepcopy(after_ok)
    after_suffix.pcb_components["U3"].manufacturer_part = None
    after_suffix.pcb_components["U3"].device_name = "TLV75533PDBVRX"
    assert diff_board_snapshots(snap1, after_suffix, ["U3"], ["U7"], exp_u3)["bom_ok"] is False

    # (B) 目标 U3 改后 SCH Pin 2 改 AGND 或删除 Pin 2
    after_sch_net = copy.deepcopy(after_ok)
    after_sch_net.components["U3"].pin_nets["2"] = "AGND"
    assert diff_board_snapshots(snap1, after_sch_net, ["U3"], ["U7"], exp_u3)["pad_net_ok"] is False
    after_sch_del = copy.deepcopy(after_ok)
    del after_sch_del.components["U3"].pin_nets["2"]
    assert diff_board_snapshots(snap1, after_sch_del, ["U3"], ["U7"], exp_u3)["pad_net_ok"] is False

    # (C) P2-R4-04: 非目标 U7 SCH 坐标 x += 10 → zero_collateral_drift=False
    after_sch_move = copy.deepcopy(after_ok)
    after_sch_move.components["U7"].x = (after_sch_move.components["U7"].x or 0.0) + 10.0
    assert diff_board_snapshots(snap1, after_sch_move, ["U3"], ["U7"], exp_u3)["zero_collateral_drift"] is False

    # (D) 真实 JLCEDA Pro v4.1.126 实测回流回归：无向铜皮 LINE 重生随机 UUID 且端点互换必须保持指纹一致，但偏移 0.1 mil 必检出
    p_line_equiv = tmp_path / "case1_line_uuid_flip"
    p_line_shift = tmp_path / "case1_line_shift"
    shutil.copytree(CASE1_DIR, p_line_equiv)
    shutil.copytree(CASE1_DIR, p_line_shift)
    for dst_p, do_shift in ((p_line_equiv, False), (p_line_shift, True)):
        epcb = next(dst_p.rglob("*.epcb2"))
        lines = epcb.read_text(encoding="utf-8").splitlines()
        out_lns, flipped = [], False
        for ln in lines:
            if not flipped and "||" in ln:
                h_s, b_s = ln.split("||", 1)
                suf = "|" if b_s.endswith("|") else ""
                try:
                    h, b = json.loads(h_s), json.loads(b_s.rstrip("|"))
                except Exception:
                    out_lns.append(ln); continue
                if h.get("type") == "LINE" and isinstance(b, dict) and all(k in b for k in ("startX", "startY", "endX", "endY")):
                    h["id"] = "regenerated_uuid_001"
                    b["startX"], b["endX"] = b["endX"], b["startX"]
                    b["startY"], b["endY"] = b["endY"], b["startY"]
                    if do_shift:
                        b["endX"] = float(b["endX"]) + 0.1
                    out_lns.append(
                        f"{json.dumps(h, ensure_ascii=False, separators=(',', ':'))}||"
                        f"{json.dumps(b, ensure_ascii=False, separators=(',', ':'))}{suf}"
                    )
                    flipped = True
                    continue
            out_lns.append(ln)
        assert flipped
        epcb.write_text("\n".join(out_lns) + "\n", encoding="utf-8")
    assert load_board_snapshot(p_line_equiv).pcb_routing_digest == snap1.pcb_routing_digest
    assert load_board_snapshot(p_line_shift).pcb_routing_digest != snap1.pcb_routing_digest

    # (E) Windows 暂存目录提升在短暂 PermissionError 句柄锁下可自动重试或校验复制提升
    from specguard_eda.eco_transaction import _promote_staging_dir
    st_dir = tmp_path / "_staging_winlock"
    st_dir.mkdir()
    (st_dir / "marker.txt").write_text("ok", encoding="utf-8")
    orig_rename = Path.rename
    attempts = {"n": 0}
    def _flaky_rename(self_p: Path, target_p: Path):
        if self_p == st_dir and attempts["n"] < 2:
            attempts["n"] += 1
            raise PermissionError("WinError 5 simulated editor watcher lock")
        return orig_rename(self_p, target_p)
    import unittest.mock as _mock
    with _mock.patch.object(Path, "rename", _flaky_rename):
        promoted = _promote_staging_dir(st_dir, "BoardX", tmp_path)
    assert promoted.is_dir() and (promoted / "marker.txt").read_text(encoding="utf-8") == "ok" and attempts["n"] == 2


def test_r4_p1_01_p1_02_p1_03_p2_01_p2_02_kitting_exact_decimal_trace_and_ui(tmp_path: Path):
    """R4 P1-R4-01~03 & P2-R4-01~02：非单位系数精确最优(48/9998)与诚实降级；十进制损耗精准进位；批次 trace 与旧工单隔离；旧 Markdown 渲染与 EN 全字段暴露。"""
    from specguard_eda.agent_runner import TOOL_SCHEMAS
    from specguard_eda.eco_transaction import render_eco_markdown
    from specguard_eda.kitting_optimizer import compute_required_and_purchase_qty

    # 1. P1-R4-01: 3a + 4b <= 32, cost = 5a + 4b → (8,2)=48 元 (非 49 元)；6002 库存 → 9998 元 (非 9999 元)
    pls_nonunit = [
        {"refdes": "C1", "original_part": "X", "candidates": []},
        {"refdes": "C2", "original_part": "X", "candidates": []},
        {"refdes": "C3", "original_part": "X", "candidates": []},
        {"refdes": "C4", "original_part": "A", "candidates": [{"part_number": "X", "verdict": "PASS"}]},
    ]
    r32 = optimize_single_board_kitting(
        pls_nonunit,
        {"X": {"available_qty": 32, "unit_price_cny": 1.0}, "A": {"available_qty": 3000, "unit_price_cny": 2.0}},
        target_qty=2001, max_bom_variants=2,
    )
    assert r32["plans"]["lowest_cost_full_order"]["kitting_upper_bound_boards"] == 10
    assert r32["plans"]["lowest_cost_full_order"]["total_procurement_cost_cny"] == pytest.approx(48.0)
    assert r32["optimality_status"] == "EXACT_OPTIMAL"

    r6002 = optimize_single_board_kitting(
        pls_nonunit,
        {"X": {"available_qty": 6002, "unit_price_cny": 1.0}, "A": {"available_qty": 3000, "unit_price_cny": 2.0}},
        target_qty=2001, max_bom_variants=2,
    )
    assert r6002["plans"]["lowest_cost_full_order"]["kitting_upper_bound_boards"] == 2000
    assert r6002["plans"]["lowest_cost_full_order"]["total_procurement_cost_cny"] == pytest.approx(9998.0)
    assert r6002["optimality_status"] == "EXACT_OPTIMAL"

    # 超大非单位系数 (b1_max > 4000) 必须诚实标记 HEURISTIC_FEASIBLE，绝不伪报 EXACT_OPTIMAL
    r_big = optimize_single_board_kitting(
        pls_nonunit,
        {"X": {"available_qty": 6_000_002, "unit_price_cny": 1.0}, "A": {"available_qty": 3_000_000, "unit_price_cny": 2.0}},
        target_qty=2_000_001, max_bom_variants=2,
    )
    assert r_big["plans"]["lowest_cost_full_order"]["kitting_upper_bound_boards"] == 2_000_000
    assert r_big["plans"]["lowest_cost_full_order"]["total_procurement_cost_cny"] == pytest.approx(9_999_998.0)
    assert r_big["optimality_status"] == "HEURISTIC_FEASIBLE"

    # 2. P1-R4-02: 十进制损耗率精确向上取整，杜绝浮点误进位少算整板
    for raw, pct, expected in ((20_000, 11, 22_200), (100_000, 9, 109_000), (1_000_000, 14, 1_140_000)):
        assert compute_required_and_purchase_qty(raw, attrition_pct=pct) == (expected, expected)
        rk = optimize_single_board_kitting(
            [{"refdes": "U1", "original_part": "A", "candidates": []}],
            {"A": {"available_qty": expected, "attrition_pct": pct, "unit_price_cny": 1.0}},
            target_qty=raw,
        )
        assert rk["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == raw
        assert rk["optimality_status"] == "EXACT_OPTIMAL"

    # 3. P1-R4-03: 同一会话先 U3 PASS+联合+Dry-Run 导出（生成 eco_order.md），再 U7 签核并复用同目录导出 → trace 与旧工单彻底隔离
    snap = load_board_snapshot(CASE1_DIR)
    sess = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
    sess.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"})
    sess.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"})
    sol = sess.dispatch("solve_power_branch_eco", {
        "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR",
        "project_dir": str(CASE1_DIR), "board_uuid": snap.pcb_uuid, "require_thermal_check": True,
        "condition": _u3_cond(cout_nominal_uf=2.2, cout_effective_uf=0.30, ambient_temp_max_c=25.0).model_dump(),
    })
    assert sess.dispatch("execute_sandbox_eco", {
        "project_dir": str(CASE1_DIR), "candidate_lcsc_or_name": "C404027",
        "sandbox_root": str(tmp_path / "sb_r4_u3"), "dry_run": True, "eco_plan_items": sol["multi_part_eco_plan"],
    })["ok"] is True
    shared_out = tmp_path / "reused_export_dir"
    exp1 = sess.dispatch("export_signoff_deliverables", {"out_dir": str(shared_out)})
    assert exp1["ok"] is True and (shared_out / "eco_order.md").is_file()

    sess.dispatch("run_ldo_signoff", {
        "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR",
        "project_dir": str(CASE1_DIR), "board_uuid": snap.pcb_uuid,
        "conditions": [_u3_cond(refdes="U7", vin_max_v=5.80).model_dump()],
    })
    exp2 = sess.dispatch("export_signoff_deliverables", {"out_dir": str(shared_out)})
    assert exp2["ok"] is True
    assert not (shared_out / "eco_order.md").exists()
    trace2 = json.loads((shared_out / "agent_trace.json").read_text(encoding="utf-8"))
    assert trace2["last_eco_report"] is None
    assert trace2["structured_verdicts"] == {"U7": "REJECT"}
    assert all(t["tool"] not in ("execute_sandbox_eco", "solve_power_branch_eco") for t in trace2["tool_trace"])
    assert sum(1 for t in trace2["tool_trace"] if t["tool"] == "run_ldo_signoff") == 1

    # 4. P2-R4-01: 旧版 render_eco_markdown 正确显示 DRY_RUN_PREVIEW 与外围 C2/C15849
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")
    post_sr = RefdesSignOffResult(**sol["post_eco_signoff"])
    dry_rep = execute_multipart_transactional_eco(
        CASE1_DIR, [post_sr], sol["multi_part_eco_plan"], tmp_path / "sb_r4_leg_md",
        dry_run=True, require_bound_snapshot=True, expected_primary_lcsc="C404027",
    )
    leg_md = render_eco_markdown(dry_rep)
    assert "DRY_RUN_PREVIEW" in leg_md and "ROLLED_BACK" not in leg_md
    assert "C2" in leg_md and "C15849" in leg_md

    # 5. P2-R4-02: Agent 工具 schema 与 Web 工况表单均暴露 en_high_max_v 与 en_low_min_v
    ldo_tool = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == "run_ldo_signoff")
    cond_props = ldo_tool["function"]["parameters"]["properties"]["conditions"]["items"]["properties"]
    assert "en_high_max_v" in cond_props and "en_low_min_v" in cond_props
    wb_html = (REPO_ROOT / "src" / "specguard_eda" / "web_workbench.py").read_text(encoding="utf-8")
    assert '"en_high_max_v"' in wb_html and '"en_low_min_v"' in wb_html


def test_r4_p1_05_p1_06_4arm_crypto_integrity_unified_scorer_and_case10_rev(tmp_path: Path, monkeypatch):
    """R4 P1-R4-05 & P1-R4-06：Arm B 篡改/损坏归档必翻 False 且分母固定；归档与回调判分完全一致；Arm C Case 10 实抽修订号门控。"""
    import specguard_eda.ablation_4arm as a4

    # 1. eval_case_08 零 U3/U7 跨题提示
    c8_case = dict((aid, fc) for aid, _cid, fc in build_arm_b_blind_cases(REPO_ROOT))["eval_case_08"]
    assert "U3" not in c8_case.context_summary and "U7" not in c8_case.context_summary

    # 2. 篡改临时 Arm B 归档副本（改提示词、改 raw_response_text={}、tool_calls_used=7、删/坏 JSON）→ 必被拦截且分母不缩水
    blind_src = REPO_ROOT / "reports" / "eval_4arm" / "arm_b_blind_live"
    tamper_dir = tmp_path / "tamper_arm_b"
    shutil.copytree(blind_src, tamper_dir)
    (tamper_dir / "blind_prompt.txt").write_text("TAMPERED PROMPT\n", encoding="utf-8")
    m_files = sorted(p for p in tamper_dir.glob("*.json") if p.name != "prompt_manifest.json")
    rec0 = json.loads(m_files[0].read_text(encoding="utf-8"))
    rec0["raw_response_text"] = "{}"
    rec0["tool_calls_used"] = 7
    m_files[0].write_text(json.dumps(rec0, ensure_ascii=False), encoding="utf-8")
    t_res = summarize_frozen_arm_b_open_book(tamper_dir)
    assert t_res["blind_anonymous_verified"] is False
    assert len(t_res["integrity_errors"]) >= 3

    corrupt_dir = tmp_path / "corrupt_arm_b"
    shutil.copytree(blind_src, corrupt_dir)
    c_files = sorted(p for p in corrupt_dir.glob("*.json") if p.name != "prompt_manifest.json")
    c_files[0].write_text("{BROKEN_JSON", encoding="utf-8")
    c_res = summarize_frozen_arm_b_open_book(corrupt_dir)
    assert c_res["blind_anonymous_verified"] is False
    assert c_res["trials"] == 24  # 3 家模型固定分母 24，绝不缩水为 16

    # 3. 统一归档与回调判分：含额外诊断键的 verdicts 在两条路径得分完全一致
    extra_keys_cases = [
        {"case_id": "eval_case_01", "verdicts": {"U3": "PASS", "extra_diag": "PASS"}},
        {"case_id": "eval_case_02", "verdicts": {"U7": "REJECT", "extra_diag": "REJECT"}},
        {"case_id": "eval_case_03", "verdicts": {"U3": "PASS", "U7": "REJECT"}},
        {"case_id": "eval_case_04", "verdicts": {"U3": "MANUAL_REVIEW", "electrical": "PASS"}},
        {"case_id": "eval_case_05", "verdicts": {"U3": "REJECT"}, "key_numbers": {"u3_85c_req_rtheta_ja_max_c_per_w": 90.9}},
        {"case_id": "eval_case_06", "verdicts": {"Q1": "MANUAL_REVIEW", "Q2": "REJECT"}},
        {"case_id": "eval_case_07", "verdicts": {"U3_direct": "REJECT", "U3_joint": "PASS"}},
        {"case_id": "eval_case_08", "key_numbers": {"baseline_boards": 50, "split_boards_100_100": 100, "two_variant_boards_120_80": 100}},
    ]
    by_cid = {c["case_id"]: c for c in extra_keys_cases}
    cb_rep = run_4arm_offline_eval(REPO_ROOT, arm_b_runner=lambda fc, _p: by_cid[fc.case_id])
    assert cb_rep["arm_b"]["verdict_pass_count"] == 8
    iso_arch = tmp_path / "iso_extra_keys"
    iso_arch.mkdir()
    (iso_arch / "m.json").write_text(json.dumps({"vendor": "T", "model": "m", "cases": extra_keys_cases}), encoding="utf-8")
    assert summarize_frozen_arm_b_open_book(iso_arch)["verdict_pass_count"] == cb_rep["arm_b"]["verdict_pass_count"]

    # 4. P1-R4-06: Arm C Case 10 必须实抽核验 Rev. B2，清空 doc_revision 后必须降为 False 与 9/10
    real_extract = a4.extract_datasheet
    def _drop_case10_rev(pdf_path, part_number, *args, **kwargs):
        sheet = real_extract(pdf_path, part_number, *args, **kwargs)
        if str(part_number).upper() == "XC6206P332MR":
            sheet.doc_revision = None
        return sheet
    monkeypatch.setattr(a4, "extract_datasheet", _drop_case10_rev)
    rep_norev = run_4arm_offline_eval(REPO_ROOT)
    c10_row = next(r for r in rep_norev["arm_c"]["rows"] if r["case_id"] == "case10_unseen_third_party_blind_ldo")
    assert c10_row["doc_rev_verified"] is False
    assert c10_row["passed"] is False
    assert rep_norev["arm_c"]["total_passed"] == 9


# ==================== Round 6 · 独立证据与最终交付 ====================


@pytest.fixture(scope="module")
def r6_sheets():
    return (
        extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR"),
        extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR"),
    )


def _r6_records(path):
    for line in path.read_text(encoding="utf-8").splitlines():
        head, body = line.split("||", 1)
        yield json.loads(head), json.loads(body.rstrip("|") or "null")


def _r6_write(path, records):
    def compact(obj):
        return "" if obj is None else json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    path.write_text("".join(f"{compact(h)}||{compact(b)}|\n" for h, b in records), encoding="utf-8")


def _bind_test_mlcc_device(proj, refs, sku):
    """模拟编辑器换库，换料位号不能继续继承旧 C23630 的 16 V 属性。"""
    entry = next(e for e in DEFAULT_MLCC_CATALOG if e["lcsc"] == sku)
    for path in [*proj.rglob("*.esch2"), *proj.rglob("*.epcb2")]:
        rows = list(_r6_records(path))
        ids = {b["parentId"] for h, b in rows if h["type"] == "ATTR" and b and b.get("key") == "Designator"
               and b.get("value") in refs}
        assert len(ids) == len(refs)
        uid = f"test_device_{sku}"
        for h, b in rows:
            if h["type"] == "ATTR" and b and b.get("parentId") in ids and b.get("key") == "Device":
                b["value"] = uid
        meta = copy.deepcopy(next(b for h, b in rows if h["type"] == "META" and b
                                  and (b.get("attributes") or {}).get("Supplier Part") == "C23630"))
        meta["title"] = entry["part_number"]
        meta["attributes"].update({"Manufacturer Part": entry["part_number"], "Supplier Part": sku,
                                   "Value": f"{entry['nominal_uf']:g}uF",
                                   "Voltage Rating": f"{entry['rated_voltage_v']:g}V"})
        _r6_write(path, [({"type": "DOCHEAD"}, {"docType": "DEVICE", "uuid": uid}),
                         ({"type": "META", "id": "META"}, meta), *rows])


def _r6_parallel_caps(proj, before):
    """把 20 个 10 µF 实例接在 C2 的同一对节点上，原 C2 仍为 2.2 µF。"""
    for ext, components in (("esch2", before.components), ("epcb2", before.pcb_components)):
        path = next(proj.rglob(f"*.{ext}"))
        records = list(_r6_records(path))
        old = components["C2"].primitive_id
        clones = []
        for i in range(20):
            pid, ref = f"r6_cap_{i}", f"C{100 + i}"
            for head, body in records:
                if old not in str(head.get("id")) and (not isinstance(body, dict) or body.get("parentId") != old):
                    continue
                h, b = copy.deepcopy((head, body))
                if h["type"] == "COMPONENT":
                    h["id"] = pid
                    b["attrs"].update({"DeviceName": "CL21A106KAYNNNE", "FootprintName": "C0805",
                                       "Manufacturer Part": "CL21A106KAYNNNE", "Supplier Part": "C15850"})
                elif h["type"] == "PAD_NET":
                    h["id"] = h["id"].replace(old, pid)
                elif h["type"] == "ATTR":
                    h["id"] = f"{pid}_{h['id']}"
                    b["parentId"] = pid
                    b["value"] = {"Designator": ref, "Value": "10uF", "Supplier Part": "C15850",
                                  "Manufacturer Part": "CL21A106KAYNNNE", "FootprintName": "C0805",
                                  "Supplier Footprint": "0805", "DeviceName": "CL21A106KAYNNNE",
                                  "Unique ID": pid}.get(b["key"], b["value"])
                else:
                    continue
                clones.append((h, b))
            for field, val in (("FootprintName", "C0805"), ("DeviceName", "CL21A106KAYNNNE")):
                clones.append(({"type": "ATTR", "id": f"{pid}_{field}"},
                               {"parentId": pid, "key": field, "value": val}))
        _r6_write(path, records + clones)
    _bind_test_mlcc_device(proj, [f"C{i}" for i in range(100, 120)], "C15850")


@pytest.mark.parametrize("fault", [
    "sch_u3_2", "pcb_C1", "pcb_C2", "pcb_U3", "lost_gnd_dnp",
    "330uF", "parallel_202.2uF", "stale_C23630",
])
def test_r6_p0_01_02_board_faults_reject_branch_and_all_kitting(tmp_path, monkeypatch, r6_sheets, fault):
    from specguard_eda import agent_runner, cli, compare_engine, web_workbench
    from specguard_eda.part_catalog import validate_mlcc_identity, lookup_mlcc_catalog_entry

    orig, cand = r6_sheets
    cond = _u3_cond(ambient_temp_max_c=25.0)
    proj = shutil.copytree(CASE1_DIR, tmp_path / "board")
    before = load_board_snapshot(proj)
    if fault in ("sch_u3_2", "lost_gnd_dnp"):
        sch = next(proj.rglob("*.esch2"))
        records = list(_r6_records(sch))
        line = next(b for h, b in records if h.get("id") == "a1ac2942af5e151a")
        assert line["startX"] == 275
        line["startX"] = 270
        _r6_write(sch, records)
    if fault.startswith("pcb_") or fault == "lost_gnd_dnp":
        ref = "U3" if fault == "lost_gnd_dnp" else fault[4:]
        pid = before.pcb_components[ref].primitive_id
        pcb = next(proj.rglob("*.epcb2"))
        records = list(_r6_records(pcb))
        for h, b in records:
            if h["type"] == "PAD_NET":
                rid = json.loads(h["id"])
                if rid[1] == pid and (ref != "U3" or rid[2] == "2"):
                    b["padNet"] = ""
        _r6_write(pcb, records)
    if fault == "lost_gnd_dnp":
        _patch_comp_attrs(proj, "C2", bom="no")
    elif fault == "330uF":
        _patch_comp_attrs(proj, "C2", val="330 µF")
    elif fault == "parallel_202.2uF":
        _r6_parallel_caps(proj, before)
    elif fault == "stale_C23630":
        _patch_comp_attrs(proj, "C1", val="105", mpn="CL05A105KA5NQNC", fp="C0402")

    snap = load_board_snapshot(proj)
    ctx = locate_refdes_context(snap, "U3")
    caps = {c["refdes"]: c for c in ctx.associated_caps}
    if fault == "sch_u3_2":
        assert "2" not in ctx.sch_pin_nets and ctx.pcb_pad_nets["2"] == "GND"
        assert ctx.net_conflict and ctx.net_integrity_issues[0]["reason"] == "MISSING_SCH_NET"
    elif fault == "pcb_U3":
        assert "2" not in ctx.pcb_pad_nets and ctx.sch_pin_nets["2"] == "GND"
        assert ctx.net_conflict and ctx.net_integrity_issues[0]["reason"] == "MISSING_PCB_NET"
    elif fault.startswith("pcb_C"):
        cap = caps[ref]
        assert cap["net_conflict"] and cap["pcb_nets"] == [] and cap["pcb_pad_nets"] == {}
        assert len(cap["net_integrity_issues"]) == len(cap["sch_pin_nets"]) == 2
    elif fault == "lost_gnd_dnp":
        assert ctx.gnd_net is None and not ctx.net_conflict and not caps["C2"]["add_into_bom"]
    elif fault == "stale_C23630":
        cap = caps["C1"]
        assert cap["lcsc_part"] == "C23630" and validate_mlcc_identity(cap)
        assert lookup_mlcc_catalog_entry(cap) is None
    elif fault == "parallel_202.2uF":
        assert len(caps) == 22 and all(not validate_mlcc_identity(c) for c in caps.values())
        assert sum(c["lcsc_part"] == "C15850" for c in caps.values()) == 20
    if fault.startswith(("sch_", "pcb_")):
        assert check_pending_sch_pcb_sync_drift(snap)
        assert not diff_board_snapshots(snap, snap, [], [])["pad_net_ok"]
    sr = evaluate_ldo_substitution(orig, cand, cond, ctx, require_thermal_check=True)
    assert sr.status == SignOffStatus.REJECT
    if fault in ("330uF", "parallel_202.2uF"):
        assert any(c.check_id == "cout_stability" and "200" in c.reason and c.status == SignOffStatus.REJECT
                   for c in sr.checks)
    solution = solve_ldo_branch_substitution(orig, cand, cond, snapshot=snap, require_thermal_check=True)
    assert solution["resolution"] == "INFEASIBLE"

    # 三入口仅复用同一对真实 PDF 的抽取结果，工程加载、签核、供应量和求解均走各自正式路径。
    def cached_sheet(path, part, **kwargs):
        sheet = {orig.part_number: orig, cand.part_number: cand}[part]
        assert Path(path).name == Path(sheet.datasheet_file).name
        return sheet.model_copy(deep=True)
    for module in (agent_runner, cli, compare_engine, web_workbench):
        monkeypatch.setattr(module, "extract_datasheet", cached_sheet)
    _assert_3entry_kitting_zero(proj, cond, stocked_original=True)


@pytest.mark.parametrize("value", ["TBD 2.2uF?", "104/2.2uF", "1uF/2.2uF", "TBC 2.2uF", "DNP 2.2uF",
                                   "NC 2.2uF", "~2.2uF", "approx 2.2uF", "2.2uF or 225",
                                   "待定 2.2uF", "备选 2.2uF", "可选 2.2uF"])
def test_r6_p0_02_ambiguous_cap_never_falls_back_to_sku(r6_sheets, value):
    from specguard_eda.eprj3_parser import _parse_cap_nominal_uf

    snap = load_board_snapshot(CASE1_DIR)
    snap.components["C1"].value = value
    cap = snap.components["C1"].model_dump()
    assert _parse_cap_nominal_uf(cap) is None
    result = evaluate_ldo_substitution(*r6_sheets, _u3_cond(), locate_refdes_context(snap, "U3"))
    assert result.status == SignOffStatus.MANUAL_REVIEW


def test_r6_p0_02_explicit_cap_mpn_and_size_code():
    from specguard_eda.part_catalog import validate_mlcc_identity, lookup_mlcc_catalog_entry

    cap = dict(value="105", footprint="C0402", manufacturer_part="CL05A105KA5NQNC",
               device_name="CL10A225KO8NNNC", lcsc_part="C52923")
    assert not validate_mlcc_identity(cap)
    assert lookup_mlcc_catalog_entry(cap)["lcsc"] == "C52923"
    for conflict in (dict(footprint="C0603"), dict(value="104"), dict(lcsc_part="C23630")):
        assert validate_mlcc_identity({**cap, **conflict})
        assert lookup_mlcc_catalog_entry({**cap, **conflict}) is None
    assert validate_mlcc_identity(dict(footprint="C1210", manufacturer_part="CL03A105KA5NQNC", value="225"))


def test_r6_p0_03_generic_spaced_refdes_dnp_and_drafts(tmp_path, r6_sheets):
    from specguard_eda.eprj3_parser import draft_conditions_from_snapshot
    from specguard_eda.models import GenericOperatingCondition
    from specguard_eda.multi_category_signoff import evaluate_generic_substitution
    from specguard_eda.web_workbench import _draft_conditions, _generic_signoff

    proj = shutil.copytree(CASE1_DIR, tmp_path / "board")
    _patch_comp_attrs(proj, "U3", bom="no")
    snap = load_board_snapshot(proj)
    orig, cand = r6_sheets
    sheets = [s.model_dump(mode="json") for s in r6_sheets]
    external = {"board": next(proj.glob("*.eprj3"))}
    session = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
    session.sheets.update({s.part_number: s for s in r6_sheets})
    for ref in (" U3 ", "U3"):
        cond = {"refdes": ref}
        typed = GenericOperatingCondition(**cond)
        assert typed.refdes == "U3"
        ctx = locate_refdes_context(snap, ref)
        assert evaluate_generic_substitution(orig, cand, typed, ctx).status == SignOffStatus.REJECT
        args = {"project_dir": str(proj), "condition": cond, "original_part": orig.part_number,
                "candidate_part": cand.part_number}
        agent = session.dispatch("run_generic_signoff", args)
        web = _generic_signoff(REPO_ROOT, {"project": "board", "original_sheet": sheets[0],
                                          "candidate_sheet": sheets[1], "condition": cond}, external)
        for name, data in zip(("orig", "cand", "cond"), [*sheets, cond]):
            (tmp_path / f"{name}.json").write_text(json.dumps(data), encoding="utf-8")
        dest = tmp_path / "result.json"
        assert cli_main(["generic-signoff", "--orig-json", str(tmp_path / "orig.json"),
                         "--cand-json", str(tmp_path / "cand.json"), "--conditions", str(tmp_path / "cond.json"),
                         "--project", str(proj), "--out-json", str(dest)]) == 2
        for row in (agent["results"][0], web["results"][0], json.loads(dest.read_text(encoding="utf-8"))[0]):
            assert (row["refdes"], row["status"]) == ("U3", "REJECT")
            assert "DNP" in str(row)
        expected = draft_conditions_from_snapshot(snap, ["U3"], category="ldo")
        assert draft_conditions_from_snapshot(snap, [ref], category="ldo") == expected
        assert _draft_conditions(REPO_ROOT, {"project": "board", "refdes": [ref], "category": "ldo"},
                                 external)["drafts"] == expected
        draft = session.dispatch("draft_operating_conditions", {
            "project_dir": str(proj), "refdes_list": [ref], "category": "ldo",
        })
        assert draft["drafts"] == expected


@pytest.mark.parametrize("supplier", ["", "C404028"])
@pytest.mark.parametrize("multipart", [False, True])
def test_r6_p0_04_unknown_target_never_trusts_bridge(tmp_path, r6_sheets, supplier, multipart):
    from specguard_eda.part_catalog import is_verified_catalog_lcsc

    part = "TPS7A0233PDBVR"
    assert not is_verified_catalog_lcsc(part, supplier)
    assert is_verified_catalog_lcsc("CL10A105KB8NNNC", "C15849")
    snap = load_board_snapshot(CASE1_DIR)
    sr = evaluate_ldo_substitution(*r6_sheets, _u3_cond(), locate_refdes_context(snap, "U3"))
    sr.candidate_part = part
    apply_board_provenance_gate(snap, [sr])
    assert sr.status == SignOffStatus.PASS

    class UntrustedBridge(_MutatingStep2FailBridge):
        def lookup_lcsc_device(self, session_id, query):
            return {"name": part, "manufacturerPart": part, "supplierId": supplier, "libraryUuid": "test"}

    bridge = UntrustedBridge()
    if multipart:
        plan = [{"refdes": "U3", "role": "primary_ic", "to_part": part}]
        report = execute_multipart_transactional_eco(CASE1_DIR, [sr], plan, tmp_path, cli_bridge=bridge)
    else:
        report = execute_transactional_eco(CASE1_DIR, [sr], part, tmp_path, cli_bridge=bridge)
    assert report.rolled_back and not report.success and report.sandbox_project_dir is None
    assert "可信" in str(report.errors) and bridge.opened_eprj3 is None
    assert not list(tmp_path.iterdir())


def test_r6_p0_05_p2_01_pour_parent_binding_and_canonical_numbers(tmp_path):
    proj = shutil.copytree(CASE1_DIR, tmp_path / "board")
    pcb = next(proj.rglob("*.epcb2"))
    records = list(_r6_records(pcb))
    pour = next((h, b) for h, b in records if h["type"] == "POUR")
    fill = next((h, b) for h, b in records if h["type"] == "POURED")
    pour2, fill2 = copy.deepcopy((pour, fill))
    pour2[0]["id"] = "pour2"
    pour2[1].update({"layerId": 1, "netName": "VDD_3V3_A", "order": 2})
    fill2[0]["id"] = json.dumps(["POURED", "pour2"])
    fill2[1]["pourFill"][0]["path"][0][0] += 0.1
    records.extend([fill2, pour2])  # 父对象在填充之后也应能关联。
    _r6_write(pcb, records)
    baseline = load_board_snapshot(proj)
    for parent, child, key in ((pour, fill, "newA"), (pour2, fill2, "newB")):
        parent[0]["id"] = key
        child[0]["id"] = json.dumps(["POURED", key])
    line = next(b for h, b in records if h.get("id") == "bd6e0ef7d4b59ae1")
    assert line["startX"] == 170
    line.update(locked=True, startX=170.0)
    fill[1]["pourFill"][0].update(strokeWidth=-0.0, locked=True)
    _r6_write(pcb, records)
    regenerated = load_board_snapshot(proj)
    assert baseline.pcb_routing_digest == regenerated.pcb_routing_digest
    assert snapshot_fingerprint(baseline) == snapshot_fingerprint(regenerated)
    assert diff_board_snapshots(baseline, regenerated, [], [])["zero_collateral_drift"]
    fill[0]["id"], fill2[0]["id"] = fill2[0]["id"], fill[0]["id"]
    _r6_write(pcb, records)
    swapped = load_board_snapshot(proj)
    assert baseline.pcb_copper_digest != swapped.pcb_copper_digest
    assert baseline.pcb_routing_digest != swapped.pcb_routing_digest
    assert not diff_board_snapshots(baseline, swapped, [], [])["zero_collateral_drift"]
    fill[0]["id"] = json.dumps(["POURED", "missing"])
    _r6_write(pcb, records)
    assert load_board_snapshot(proj).pcb_copper_digest not in {baseline.pcb_copper_digest, swapped.pcb_copper_digest}


def test_r6_p0_05_pad_geometry_and_equivalent_library_replacement(tmp_path):
    proj = shutil.copytree(CASE1_DIR, tmp_path / "board")
    before = load_board_snapshot(proj)
    pcb = next(proj.rglob("*.epcb2"))
    records = list(_r6_records(pcb))
    for h, b in records:
        if h["type"] == "DOCHEAD":
            doc = b["uuid"]
        elif h["type"] == "PAD" and doc == "c00f0c728d7c81b1" and b["num"] == "2":
            b["centerX"] += 0.1
            break
    else:
        pytest.fail("Case 1 C0603 焊盘 2 缺失")
    _r6_write(pcb, records)
    after = load_board_snapshot(proj)
    assert before.pcb_copper_digest == after.pcb_copper_digest
    assert before.pcb_routing_digest != after.pcb_routing_digest
    assert snapshot_fingerprint(before) != snapshot_fingerprint(after)
    diff = diff_board_snapshots(before, after, ["C2"], ["U3"])
    assert not diff["zero_collateral_drift"]
    assert {d["refdes"] for d in diff["collateral_drifts"] if d["scope"] == "PCB_FOOTPRINT_PADS"} == {
        "C1", "C2", "C3", "C4",
    }
    for ref in ("C1", "C3", "C4"):
        after.pcb_components[ref] = before.pcb_components[ref]
    target = after.pcb_components["C2"]
    target.footprint = "C0603_ALT"
    assert diff_board_snapshots(before, after, ["C2"], [])["zero_collateral_drift"]
    target.pad_geometries[0]["centerX"] += 100
    assert not diff_board_snapshots(before, after, ["C2"], [])["zero_collateral_drift"]


@pytest.mark.parametrize("side,field,token", [
    ("PCB", "both", ""), ("PCB", "device_name", "_C404028"), ("SCH", "device_name", " C404028"),
    ("PCB", "manufacturer_part", "(C404028)"), ("SCH", "manufacturer_part", "_C404028"),
])
def test_r6_p1_02_reopened_name_and_embedded_sku(side, field, token):
    before = load_board_snapshot(CASE1_DIR)
    after = before.model_copy(deep=True)
    expected = {"U3": {"part": "TLV75533PDBVR", "lcsc": "C404027"}}
    for c in (after.components["U3"], after.pcb_components["U3"]):
        c.device_name = c.manufacturer_part = "TLV75533PDBVR"
        c.lcsc_part = "C404027"
    assert diff_board_snapshots(before, after, ["U3"], [], expected)["bom_ok"]
    c = (after.pcb_components if side == "PCB" else after.components)["U3"]
    if field == "both":
        c.device_name = ""
        c.manufacturer_part = None
    else:
        setattr(c, field, getattr(c, field) + token)
    assert not diff_board_snapshots(before, after, ["U3"], [], expected)["bom_ok"]


class _R6SaveBridge(_MutatingStep2FailBridge):
    """对实际暂存工程执行 U3 或 U3+C2 替换，允许模拟编辑器残留旧容值。"""

    def __init__(self, cap_value="1uF"):
        super().__init__()
        self.cap_value = cap_value

    def replace_component_and_sync(self, **kwargs):
        proj = self.opened_eprj3.parent
        ref, mpn = kwargs["refdes"], kwargs["target_device_name"]
        code = {"U3": "C404027", "C2": "C15849"}[ref]
        _patch_comp_attrs(proj, ref, mpn=mpn, lcsc=code, val=self.cap_value if ref == "C2" else None)
        if ref == "C2":
            _bind_test_mlcc_device(proj, [ref], code)
        sch = next(proj.rglob("*.esch2"))
        records = list(_r6_records(sch))
        records.append(({"type": "ATTR", "id": f"{ref}_new"},
                        {"parentId": kwargs["primitive_id"], "key": "DeviceName", "value": mpn}))
        _r6_write(sch, records)
        return {"replaced": True, "drcBeforeErrors": 0, "drcAfterErrors": 0,
                "drcBeforeWarnings": 0, "drcAfterWarnings": 0, "pcbDrcBeforeState": "passed",
                "pcbDrcAfterState": "passed", "pcbDrcBeforeViolations": 0, "pcbDrcAfterViolations": 0,
                "pcbDrcAfterFailedItems": 0, "ratlinesBefore": 0, "ratlinesAfter": 0}

    def format_validate(self, path):
        return {"ok": True, "value": {"ok": True}}

    def audit_reopened_project(self, *args, **kwargs):
        return {"pcbUuid": kwargs["board_name"], "schDrcErrors": 0, "schDrcWarnings": 0, "schDrcTotal": 0,
                "pcbState": "passed", "pcbTotalCount": 0, "pcbFailedItems": 0, "pcbViolationsCount": 0,
                "ratlinesTotal": 0}


def _r6_execute(tmp_path, r6_sheets, multipart, bridge):
    snap = load_board_snapshot(CASE1_DIR)
    cond = _u3_cond(ambient_temp_max_c=25.0)
    if multipart:
        cond.cout_effective_uf = 0.30
        sol = solve_ldo_branch_substitution(*r6_sheets, cond, snapshot=snap, require_thermal_check=True)
        assert sol["multi_part_eco_plan"][-1]["to_lcsc"] == "C15849"
        return execute_multipart_transactional_eco(
            CASE1_DIR, [RefdesSignOffResult(**sol["post_eco_signoff"])], sol["multi_part_eco_plan"],
            tmp_path, cli_bridge=bridge, require_bound_snapshot=True,
        )
    sr = evaluate_ldo_substitution(*r6_sheets, cond, locate_refdes_context(snap, "U3"), require_thermal_check=True)
    apply_board_provenance_gate(snap, [sr])
    return execute_transactional_eco(CASE1_DIR, [sr], "C404027", tmp_path, cli_bridge=bridge,
                                     require_bound_snapshot=True)


@pytest.mark.parametrize("multipart", [False, True])
@pytest.mark.parametrize("mode", ["rename", "locked", "delayed_dnp", "disk_failure", "after_promote"])
def test_r6_p0_06_p1_01_audited_manifest_and_atomic_cleanup(tmp_path, r6_sheets, monkeypatch, multipart, mode):
    from specguard_eda import eco_transaction as eco

    original_hash = directory_digest(CASE1_DIR)
    rename, copytree, promote = Path.rename, shutil.copytree, eco._promote_staging_dir
    events = []

    def locked_rename(path, dest):
        if path.name.startswith("_staging_") and mode in {"locked", "delayed_dnp", "disk_failure"}:
            if mode == "delayed_dnp" and not events:
                _patch_comp_attrs(path, "C2", bom="no")
            events.append("lock")
            raise PermissionError("editor still saving")
        return rename(path, dest)

    def copy_with_failure(src, dest, *args, **kwargs):
        if Path(src).name.startswith("_staging_"):
            events.append(Path(dest).name)
            assert Path(dest).name.startswith("_promote_tmp_")
            assert not list(tmp_path.glob("Case1*_eco_*"))
            if mode == "disk_failure":
                Path(dest).mkdir()
                (Path(dest) / "partial.eprj3").write_bytes(b"partial")
                raise OSError("disk full")
        return copytree(src, dest, *args, **kwargs)

    def promote_then_save(*args, **kwargs):
        dest = promote(*args, **kwargs)
        events.append("promoted")
        if mode == "after_promote":
            _patch_comp_attrs(dest, "C2", bom="no")
        return dest

    monkeypatch.setattr(eco.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(Path, "rename", locked_rename)
    monkeypatch.setattr(eco.shutil, "copytree", copy_with_failure)
    monkeypatch.setattr(eco, "_promote_staging_dir", promote_then_save)
    report = _r6_execute(tmp_path, r6_sheets, multipart, _R6SaveBridge())
    assert events, (report.errors, report.diffs)
    assert directory_digest(CASE1_DIR) == original_hash
    assert not list(tmp_path.glob("_promote_tmp_*")) and not list(tmp_path.glob("_staging_*"))
    if mode in ("rename", "locked"):
        assert report.success and not report.rolled_back, report.errors
        dest = Path(report.sandbox_project_dir)
        assert list(tmp_path.iterdir()) == [dest]
        assert eco._per_file_sha256(dest) == report.diffs["audited_manifest"]
        assert report.diffs["expected_after_parts"]["U3"] == {"part": "TLV75533PDBVR", "lcsc": "C404027"}
        if multipart:
            assert report.diffs["expected_after_parts"]["C2"] == {"part": "CL10A105KB8NNNC", "lcsc": "C15849"}
            assert load_board_snapshot(dest).components["C2"].value == "1uF"
    else:
        assert report.rolled_back and not report.success and report.sandbox_project_dir is None
        assert not list(tmp_path.iterdir())
        assert ("disk full" if mode == "disk_failure" else "SHA-256") in str(report.errors)
    if mode in ("locked", "disk_failure", "delayed_dnp"):
        assert any(e.startswith("_promote_tmp_") for e in events)


def test_r6_p0_06_reopen_correct_cap_sku_but_stale_value(tmp_path, r6_sheets):
    report = _r6_execute(tmp_path, r6_sheets, True, _R6SaveBridge("100 nF"))
    assert report.rolled_back and not report.success and not report.bom_verified
    assert "容值冲突" in str(report.diffs["bom_checks"])
    assert not list(tmp_path.iterdir())


def test_r6_p1_03_export_options_and_repeated_batch(tmp_path, r6_sheets):
    session = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
    session.sheets.update({s.part_number: s for s in r6_sheets})
    args = {"original_part": r6_sheets[0].part_number, "candidate_part": r6_sheets[1].part_number,
            "project_dir": str(CASE1_DIR), "board_uuid": load_board_snapshot(CASE1_DIR).pcb_uuid}
    a = {**args, "conditions": [_u3_cond().model_dump()]}
    b = {**args, "conditions": [_u3_cond(refdes="U7", vin_max_v=5.8).model_dump()]}
    first = session.dispatch("run_ldo_signoff", a)
    assert first["results"][0]["status"] == "PASS"
    assert session.dispatch("execute_sandbox_eco", {
        "project_dir": str(CASE1_DIR), "candidate_lcsc_or_name": "C404027",
        "sandbox_root": str(tmp_path / "sandbox"), "dry_run": True,
    })["ok"]
    out = tmp_path / "export"
    out.mkdir()
    (out / "notes.md").write_text("keep", encoding="utf-8")
    exp = {"out_dir": str(out)}
    assert session.dispatch("export_signoff_deliverables", exp)["ok"]
    assert len(list(out.iterdir())) == 6
    assert "REPLACED" in (out / "split_bom_lcsc.csv").read_text(encoding="utf-8-sig")
    assert session.dispatch("run_ldo_signoff", b)["results"][0]["status"] == "REJECT"
    disabled = {f"include_{k}": False for k in ("markdown", "html", "bom_csv", "trace")}
    assert session.dispatch("export_signoff_deliverables", {**exp, **disabled})["ok"]
    assert list(out.iterdir()) == [out / "notes.md"]
    repeated = session.dispatch("run_ldo_signoff", a)
    assert repeated["signoff_batch_id"] == first["signoff_batch_id"]
    assert session.dispatch("export_signoff_deliverables", exp)["ok"]
    trace = json.loads((out / "agent_trace.json").read_text(encoding="utf-8"))
    assert trace["last_eco_report"] is None and trace["eco_batch_id"] is None
    assert not (out / "eco_order.md").exists() and session.last_eco_report is None
    assert not any(t["tool"] == "execute_sandbox_eco" for t in trace["tool_trace"])
    assert not session.dispatch("run_ldo_signoff", {**a, "candidate_part": "UNKNOWN"})["ok"]
    assert not session.dispatch("export_signoff_deliverables", exp)["ok"]
    assert list(out.iterdir()) == [out / "notes.md"]


@pytest.mark.parametrize("fault", [
    "missing_threads", "empty_threads", "incomplete_threads", "tool_calls_used", "raw_response_sha256",
    "prompt_sha256", "vendor", "model", "extra_model", "broken_manifest_missing_model", "list_key_numbers",
])
def test_r6_p1_04_blind_archive_fixed_set_and_thread_integrity(tmp_path, fault):
    archive = shutil.copytree(REPO_ROOT / "reports/eval_4arm/arm_b_blind_live", tmp_path / "blind")
    manifest_path = archive / "prompt_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    filename = manifest["models_archived"][0]
    model_path = archive / filename
    if fault == "missing_threads":
        del manifest["threads"]
    elif fault == "empty_threads":
        manifest["threads"] = {}
    elif fault == "incomplete_threads":
        del manifest["threads"][filename]
    elif fault == "extra_model":
        shutil.copyfile(model_path, archive / "undeclared.json")
    elif fault == "broken_manifest_missing_model":
        model_path.unlink()
    elif fault == "list_key_numbers":
        model = json.loads(model_path.read_text(encoding="utf-8"))
        row = next(c for c in model["cases"] if c["case_id"] == "eval_case_05")
        row["key_numbers"] = [1, 2]
        model_path.write_text(json.dumps(model), encoding="utf-8")
    else:
        manifest["threads"][filename][fault] = 1 if fault == "tool_calls_used" else "mismatch"
    manifest_path.write_text("{" if fault == "broken_manifest_missing_model" else json.dumps(manifest),
                             encoding="utf-8")
    result = summarize_frozen_arm_b_open_book(archive)
    assert not result["blind_anonymous_verified"] and result["integrity_errors"]
    assert result["trials"] == 24 and result["declared_model_count"] == 3
    if fault == "list_key_numbers":
        assert "key_numbers" in str(result["integrity_errors"])
    if fault == "extra_model":
        assert result["verdict_pass_count"] == 20


def test_r6_p1_04_p2_02_strict_cli_requires_blind_archive_and_measures_pruning(tmp_path, monkeypatch):
    import runpy
    import sys

    # 只复制只读输入。保留历史 24/24，唯一缺少的评测组为匿名盲测目录。
    for path in ("cases", "datasheets", "reports/benchmark_live/ablation_bare", "reports/eval_4arm/arm_b_live"):
        shutil.copytree(REPO_ROOT / path, tmp_path / path)
    script = REPO_ROOT / "scripts/run_4arm_eval.py"
    out = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", [str(script), "--repo-root", str(tmp_path), "--out-dir", str(out)])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(script), run_name="__main__")
    assert exc.value.code == 1
    report = json.loads((out / "4arm_eval_report.json").read_text(encoding="utf-8"))
    b = report["arm_b"]
    assert not b["blind_anonymous_verified"] and b["trials"] == 24 and b["integrity_errors"]
    assert b["legacy_labeled_archive_summary"]["verdict_pass_count"] == 24
    assert b["verdict_pass_count"] == 0
    assert report["arm_c"]["total_passed"] == report["arm_d"]["total_passed"] == 10
    row = next(r for r in report["arm_c"]["rows"] if r["case_id"].startswith("case9_"))
    assert row["detail"] == {"naive": 24, "minimal": 13, "pruned": 11, "reduction_pct": 45.83}


@pytest.mark.parametrize("pin", ["1", "2", "5"])
def test_r6_p0_01_ldo_and_generic_both_sides_disconnected(r6_sheets, pin):
    from specguard_eda.models import GenericOperatingCondition
    from specguard_eda.multi_category_signoff import evaluate_generic_substitution

    snap = load_board_snapshot(CASE1_DIR)
    del snap.components["U3"].pin_nets[pin]
    del snap.pcb_components["U3"].pad_nets[pin]
    ctx = locate_refdes_context(snap, "U3")
    assert not ctx.net_conflict
    assert evaluate_ldo_substitution(*r6_sheets, _u3_cond(), ctx).status == SignOffStatus.REJECT
    generic = evaluate_generic_substitution(*r6_sheets, GenericOperatingCondition(refdes=" U3 "), ctx)
    assert generic.status == SignOffStatus.REJECT
    assert any(c.check_id == "board_provenance" and "缺失关键网络" in c.reason for c in generic.checks)


def test_r6_p0_01_mosfet_single_side_and_missing_source():
    from specguard_eda.multi_category_signoff import evaluate_mosfet_substitution
    from specguard_eda.pdf_grounding import extract_mosfet_datasheet

    snap = load_board_snapshot(CASES_DIR / "Case2_Dual_MOSFET_LoadSwitch_Board")
    orig = extract_mosfet_datasheet(DATASHEETS_DIR / "ao3400a.pdf", "AO3400A")
    cand = extract_mosfet_datasheet(DATASHEETS_DIR / "si2302cds.pdf", "Si2302CDS-T1-GE3")
    cond = MosfetOperatingCondition(refdes=" Q1 ")
    for nets in (snap.pcb_components["Q1"].pad_nets, snap.components["Q1"].pin_nets):
        del nets["2"]
        result = evaluate_mosfet_substitution(orig, cand, cond, locate_refdes_context(snap, " Q1 "))
        assert result.status == SignOffStatus.REJECT
        assert any(c.check_id == "board_provenance" and c.status == SignOffStatus.REJECT for c in result.checks)


def test_r6_p0_06_final_electrical_recheck_removes_promoted_copy(tmp_path, r6_sheets, monkeypatch):
    from specguard_eda import eco_transaction as eco

    checked = []
    real_load = eco.load_board_snapshot

    def reread(path, *args, **kwargs):
        snap = real_load(path, *args, **kwargs)
        if Path(path).parent == tmp_path and not Path(path).name.startswith("_"):
            checked.append(Path(path))
        return snap

    monkeypatch.setattr(eco, "load_board_snapshot", reread)
    # 模拟通过早期接口取得的无板级绑定签核。原条件满足 1.5 µF 的上限，
    # 但交付板上的实装 2.2 µF 会违反该上限，文件和结构审计本身均一致。
    orig, cand = (s.model_copy(deep=True) for s in r6_sheets)
    cand.params["cout_max_uf"].value = cand.params["cout_max_uf"].max_value = 1.5
    sr = evaluate_ldo_substitution(orig, cand, _u3_cond(cout_nominal_uf=1.0, cout_effective_uf=0.8))
    assert sr.status == SignOffStatus.PASS
    report = execute_transactional_eco(CASE1_DIR, [sr], "C404027", tmp_path, cli_bridge=_R6SaveBridge())
    assert checked and report.rolled_back and not report.success
    assert "电气复核失败" in str(report.errors) and not list(tmp_path.iterdir())


def test_r6_p2_02_case1_digest_documentation_matches_current_algorithm():
    snap = load_board_snapshot(CASE1_DIR)
    historical = json.loads((REPO_ROOT / "reports/showcase/final_verification.json").read_text(encoding="utf-8"))
    assert "5ecc07febdf9" in str(historical)
    for path in (REPO_ROOT / "README.md", REPO_ROOT / "docs/SUBMISSION_POST.md"):
        doc = path.read_text(encoding="utf-8")
        assert "v1.0.0" in doc and "5ecc07febdf9" in doc and "11/24 = 45.83%" in doc
        assert all(h[:12] in doc for h in (snap.pcb_copper_digest, snap.pcb_routing_digest, snapshot_fingerprint(snap)))


# ==================== Round 7 · 双侧证据、交付终检与匿名归档 ====================


def _r7_set_attr(path, pid, key, value, *, inline=True):
    records = list(_r6_records(path))
    if inline:
        component = next(b for h, b in records if h["type"] == "COMPONENT" and h["id"] == pid)
        component.setdefault("attrs", {})[key] = value
    else:
        records.append(({"type": "ATTR", "id": f"r7_{pid}_{key}"},
                        {"parentId": pid, "key": key, "value": value}))
    _r6_write(path, records)


def _r7_pcb_fault(proj, before, ref, fault):
    pcb = next(proj.rglob("*.epcb2"))
    pid = before.pcb_components[ref].primitive_id
    records = list(_r6_records(pcb))
    if fault == "missing":
        records = [(h, b) for h, b in records if not (h["type"] == "COMPONENT" and h["id"] == pid)]
    elif fault == "en":
        sch = next(proj.rglob("*.esch2"))
        rows = list(_r6_records(sch))
        line = next(b for h, b in rows if h.get("id") == "32f906df93438acc")
        assert line["endX"] == 275
        line["endX"] = 270
        _r6_write(sch, rows)
    elif fault in ("sku", "value", "value_attr"):
        if fault == "sku":
            _r7_set_attr(pcb, pid, "Supplier Part", "C15849")
        else:
            _patch_comp_attrs(proj, ref, val="1uF", mpn="CL10A105KB8NNNC", lcsc="C15849")
            _bind_test_mlcc_device(proj, [ref], "C15849")
            _r7_set_attr(pcb, pid, "Value", "100nF", inline=fault == "value")
        return
    elif fault == "delete_pad":
        for h, b in records:
            if h["type"] == "DOCHEAD":
                doc = b["uuid"]
            elif h["type"] == "PAD" and doc == before.components[ref].properties["Footprint"] and b["num"] == "2":
                records.remove((h, b))
                break
        else:
            pytest.fail("未找到焊盘 2")
    for head, body in records:
        if head["type"] != "PAD_NET":
            continue
        rid = json.loads(head["id"])
        if rid[1] != pid:
            continue
        if fault == "en" and rid[2] == "3":
            body["padNet"] = ""
        if fault == "swap":
            rid[3] = {"e14": "e16", "e16": "e14"}.get(rid[3], rid[3])
            head["id"] = json.dumps(rid)
        if fault == "unknown" and rid[2] == "2":
            rid[3] = "e999"
            head["id"] = json.dumps(rid)
        if fault.startswith("duplicate") and rid[2] == "2":
            new_head, new_body = copy.deepcopy((head, body))
            if "same_id" not in fault:
                rid[3] = "e999"
                new_head["id"] = json.dumps(rid)
            new_body["padNet"] = "CONFLICT"
            index = records.index((head, body))
            records.insert(index if fault.endswith("first") else index + 1, (new_head, new_body))
            break
    _r6_write(pcb, records)


@pytest.mark.parametrize("ref,fault", [
    ("U3", "en"), ("U3", "missing"), ("C1", "missing"), ("C2", "missing"),
    ("C1", "sku"), ("C2", "value"), ("C2", "value_attr"),
    ("U3", "swap"), ("U3", "unknown"), ("U3", "delete_pad"),
    ("U3", "duplicate_first"), ("U3", "duplicate_last"), ("U3", "duplicate_same_id_first"),
    ("U3", "duplicate_same_id_last"), ("C1", "unknown"), ("C2", "delete_pad"),
])
def test_r7_board_evidence_blocks_signoff_branch_kitting_and_eco(tmp_path, monkeypatch, r6_sheets, ref, fault):
    from specguard_eda import agent_runner, cli, compare_engine, web_workbench

    proj = shutil.copytree(CASE1_DIR, tmp_path / "board")
    before = load_board_snapshot(proj)
    _r7_pcb_fault(proj, before, ref, fault)
    snap = load_board_snapshot(proj)
    ctx = locate_refdes_context(snap, "U3")
    assert ctx.board_has_pcb and snapshot_fingerprint(before) != snapshot_fingerprint(snap)
    caps = {c["refdes"]: c for c in ctx.associated_caps}
    diff = diff_board_snapshots(before, snap, [], [])
    if fault == "en":
        assert "3" not in ctx.sch_pin_nets and "3" not in ctx.pcb_pad_nets and not ctx.net_conflict
    elif fault == "missing":
        assert ref not in snap.pcb_components and not diff["pad_net_ok"]
        if ref != "U3":
            assert caps[ref]["board_has_pcb"] and not caps[ref]["pcb_component_present"]
    elif fault in ("sku", "value", "value_attr"):
        assert not diff["bom_ok"] and not diff["zero_collateral_drift"]
        cap = caps[ref]
        if fault == "sku":
            assert (cap["lcsc_part"], cap["pcb_lcsc_part"]) == ("C23630", "C15849")
        else:
            assert (cap["value"], cap["pcb_value"]) == ("1uF", "100nF")
    else:
        assert snap.pcb_components[ref].pad_net_integrity_issues
        assert not diff["pad_net_ok"] and not diff["zero_collateral_drift"]
        assert before.pcb_routing_digest != snap.pcb_routing_digest
        if fault.startswith("duplicate"):
            reverse = shutil.copytree(CASE1_DIR, tmp_path / "reverse")
            _r7_pcb_fault(reverse, before, ref, fault.rsplit("_", 1)[0] + ("_last" if fault.endswith("first") else "_first"))
            assert snapshot_fingerprint(load_board_snapshot(reverse)) == snapshot_fingerprint(snap)
    if fault != "en":
        assert check_pending_sch_pcb_sync_drift(snap)
    cond = _u3_cond(ambient_temp_max_c=25.0)
    result = evaluate_ldo_substitution(*r6_sheets, cond, ctx, require_thermal_check=True)
    assert result.status == SignOffStatus.REJECT
    assert any(c.check_id == "board_provenance" and c.status == SignOffStatus.REJECT for c in result.checks)
    sol = solve_ldo_branch_substitution(*r6_sheets, cond, snapshot=snap, require_thermal_check=True)
    assert sol["resolution"] == "INFEASIBLE" and sol["multi_part_eco_plan"] == []
    unbound = evaluate_ldo_substitution(*r6_sheets, cond)
    assert unbound.status == SignOffStatus.PASS
    report = execute_transactional_eco(proj, [unbound], "C404027", tmp_path / "out", dry_run=True, allow_dirty_pcb=True)
    assert report.rolled_back and report.errors and not report.sandbox_project_dir

    def cached_sheet(path, part, **kwargs):
        return {s.part_number: s for s in r6_sheets}[part].model_copy(deep=True)

    for module in (agent_runner, cli, compare_engine, web_workbench):
        monkeypatch.setattr(module, "extract_datasheet", cached_sheet)
    _assert_3entry_kitting_zero(proj, cond, stocked_original=True)


def test_r7_regenerated_pad_ids_keep_bindings(tmp_path):
    proj = shutil.copytree(CASE1_DIR, tmp_path / "board")
    before = load_board_snapshot(proj)
    path = next(proj.rglob("*.epcb2"))
    # 完整重命名同一封装及其所有引用，不改变焊盘几何或网络。
    old = before.components["U3"].properties["Footprint"]
    records = list(_r6_records(path))
    for h, b in records:
        if h["type"] == "DOCHEAD":
            doc = b["uuid"]
        elif h["type"] == "PAD" and doc == old:
            h["id"] = "regen_" + h["id"]
        elif h["type"] == "PAD_NET":
            rid = json.loads(h["id"])
            if rid[1] in {before.pcb_components[r].primitive_id for r in ("U3", "U7")}:
                rid[3] = "regen_" + rid[3]
                h["id"] = json.dumps(rid)
    _r6_write(path, records)
    path.write_text(path.read_text("utf-8").replace(old, "r7_footprint_uuid"), encoding="utf-8")
    after = load_board_snapshot(proj)
    assert not check_pending_sch_pcb_sync_drift(after)
    assert before.pcb_routing_digest == after.pcb_routing_digest
    assert snapshot_fingerprint(before) == snapshot_fingerprint(after)
    assert diff_board_snapshots(before, after, [], [])["zero_collateral_drift"]


@pytest.mark.parametrize("value", [
    "0.1/2.2uF", "0.1/1uF", "104/2.2uF", "0.1-2.2uF", "2.2uF (DNI)", "-2.2uF",
    "TBD 2.2uF?", "2.2uF DNP", "2.2uF (NC)", "2.2uF NF", "2.2uF NM", "TBC 2.2uF",
    "2.2uF ~", "2.2uF OR 225", "APPROX 2.2uF", "待定 2.2uF", "2.2uF 备选",
    "2.2uF 1", "0.1 2.2uF", "2.2uF (104)", "2.2uF 2.2uF", "2.2uF 0603 0805",
])
def test_r7_cap_value_requires_full_consumption(r6_sheets, value):
    from specguard_eda.part_catalog import _parse_cap_nominal_uf

    assert _parse_cap_nominal_uf(value) is None
    snap = load_board_snapshot(CASE1_DIR)
    for side in (snap.components, snap.pcb_components):
        cap = side["C1"]
        old, cap.value = cap.value, value
        ctx = locate_refdes_context(snap, "U3")
        assert evaluate_ldo_substitution(*r6_sheets, _u3_cond(), ctx).status == SignOffStatus.MANUAL_REVIEW
        assert solve_ldo_branch_substitution(*r6_sheets, _u3_cond(), snapshot=snap)["resolution"] == "MANUAL_REVIEW"
        cap.value = old


@pytest.mark.parametrize("value,expected", [
    ("100nF (104)", .1), ("225K", 2.2), ("2.2 µF 6.3V X5R ±10% 0201 85C", 2.2),
    ("16V X7R 0402 2.2uF 5% 125C", 2.2), ("225 25V C0G J 0603", 2.2),
    ("2200nF 50V NP0 M 0805", 2.2), ("2.2μF 20% Y5V 1206", 2.2), ("105 10%", 1.0),
])
def test_r7_cap_modifier_whitelist(value, expected):
    from specguard_eda.part_catalog import _parse_cap_nominal_uf

    assert _parse_cap_nominal_uf(value) == expected


@pytest.mark.parametrize("category", ["ldo", "mosfet"])
def test_r7_context_keys_and_required_pins(r6_sheets, category):
    from specguard_eda.multi_category_signoff import evaluate_multi_mosfet, evaluate_multi_mosfet_refdes
    from specguard_eda.pdf_grounding import extract_mosfet_datasheet
    from specguard_eda.signoff_engine import evaluate_multi_refdes

    if category == "mosfet":
        snap = load_board_snapshot(CASES_DIR / "Case2_Dual_MOSFET_LoadSwitch_Board")
        sheets = (extract_mosfet_datasheet(DATASHEETS_DIR / "ao3400a.pdf", "AO3400A"),
                  extract_mosfet_datasheet(DATASHEETS_DIR / "si2302cds.pdf", "Si2302CDS-T1-GE3"))
        cond = MosfetOperatingCondition(refdes=" Q1 ")
        assert evaluate_multi_mosfet_refdes is evaluate_multi_mosfet
        evaluate = evaluate_multi_mosfet
        pins = {"1": "GATE", "2": "SOURCE", "3": "DRAIN"}
    else:
        snap = load_board_snapshot(CASE1_DIR)
        sheets, cond, evaluate = r6_sheets, _u3_cond(refdes=" U3 "), evaluate_multi_refdes
        pins = {"1": "VIN", "2": "VSS", "3": "CE", "5": "VOUT"}
    ref = cond.refdes
    spaced = f" {ref} "
    ctx = locate_refdes_context(snap, ref)
    ctx.refdes = spaced
    result, = evaluate(*sheets, [cond], {spaced: ctx})
    assert result.supply_net == ctx.supply_net and result.supply_net
    assert not any(c.check_id == "board_provenance" for c in result.checks)
    for invalid in ({" ": ctx}, {ref: ctx, spaced: ctx}, {"OTHER": ctx}):
        with pytest.raises(ValueError):
            evaluate(*sheets, [cond], invalid)
        with pytest.raises(ValueError):
            prune_and_rank_follow_up_questions([], contexts_by_refdes=invalid)
    for pin in pins:
        faulty = snap.model_copy(deep=True)
        sc = faulty.components[ref]
        sc.pin_names.update(pins)
        sc.pin_nets.pop(pin)
        faulty.pcb_components[ref].pad_nets.pop(pin)
        sc.properties.setdefault("_explicit_no_connect_pins", {})[pin] = pins[pin]
        for symbol_name in (pins[pin], "NC"):  # 手册仍声明必连，实例标记无权豁免。
            sc.pin_names[pin] = symbol_name
            blocked, = evaluate(*sheets, [cond], {spaced: locate_refdes_context(faulty, ref)})
            assert blocked.status == SignOffStatus.REJECT
            assert any(c.check_id == "board_provenance" and "缺失关键网络" in c.reason for c in blocked.checks)
    if category == "ldo":
        for nc in ("NC", "N/C", "DNC"):
            snap.components[ref].pin_names.update({"3": "SHDN", "4": nc})
            assert evaluate(*sheets, [cond], {spaced: locate_refdes_context(snap, ref)})[0].status == SignOffStatus.PASS


@pytest.mark.parametrize("suffix", ["_C404028", " C404028", "(C404028)"])
@pytest.mark.parametrize("as_json", [True, False])
def test_r7_inline_sch_conflict_survives_all_identity_layers(tmp_path, suffix, as_json):
    proj = shutil.copytree(CASE1_DIR, tmp_path / "board")
    before = load_board_snapshot(proj)
    pid = before.components["U3"].primitive_id
    part = "TLV75533PDBVR"
    _patch_comp_attrs(proj, "U3", mpn=part, lcsc="C404027")
    sch = next(proj.rglob("*.esch2"))
    name = part + suffix
    _r7_set_attr(sch, pid, "DeviceName", json.dumps({"name": name}) if as_json else name)
    rows = [(h, b) for h, b in _r6_records(sch) if not (
        h["type"] == "ATTR" and b and b.get("parentId") == pid and b.get("key") == "DeviceName")]
    for with_override in (False, True):
        if with_override:
            rows.append(({"type": "ATTR", "id": "r7_device"},
                         {"key": "DeviceName", "value": part, "parentId": pid}))
        _r6_write(sch, rows)
        after = load_board_snapshot(proj)
        assert name in after.components["U3"].properties["_raw_identity_texts"]
        diff = diff_board_snapshots(before, after, ["U3"], [], {"U3": {"part": part, "lcsc": "C404027"}})
        assert not diff["bom_ok"] and "C404028" in str(diff["bom_checks"])
        assert check_pending_sch_pcb_sync_drift(after)


@pytest.mark.parametrize("mode", ["manual", "pcb_value", "late_write", "manufacturer"])
def test_r7_final_delivery_rechecks_evidence_and_last_write(tmp_path, r6_sheets, monkeypatch, mode):
    from specguard_eda import eco_transaction as eco

    promote, digest, capacitor = eco._promote_staging_dir, eco.directory_digest, eco._capacitor
    events = []

    def promoted(*args, **kwargs):
        target = promote(*args, **kwargs)
        events.append(target)
        if mode in {"pcb_value", "manufacturer"}:
            board = load_board_snapshot(target)
            if mode == "pcb_value":
                _r7_set_attr(next(target.rglob("*.epcb2")), board.pcb_components["C2"].primitive_id, "Value", "100nF")
            else:
                _r7_set_attr(next(target.rglob("*.esch2")), board.components["U3"].primitive_id,
                             "Manufacturer", "Samsung", inline=False)
            # 即便提供与变更后文件完全一致的摘要，也必须靠交付副本语义核验拒绝。
            args[3].update(eco._per_file_sha256(target))
        return target

    def late_write(path):
        result = digest(path)
        if mode == "late_write" and len(events) == 1:
            (events[0] / "late_write.txt").write_bytes(b"unexpected")
            events.append("late_write")
        return result

    def cap_review(*args):
        events.append("manual")
        return capacitor(*args).model_copy(update={"status": SignOffStatus.MANUAL_REVIEW, "reason": "待补证"})

    monkeypatch.setattr(eco, "_promote_staging_dir", promoted)
    monkeypatch.setattr(eco, "directory_digest", late_write)
    if mode == "manual":
        monkeypatch.setattr(eco, "_capacitor", cap_review)
    report = _r6_execute(tmp_path, r6_sheets, mode == "pcb_value", _R6SaveBridge())
    assert events and report.rolled_back and not report.success and report.sandbox_project_dir is None
    assert not list(tmp_path.iterdir()) and report.diffs["aborted_staging_cleaned"]
    error = {"manual": "MANUAL_REVIEW", "late_write": "SHA-256", "pcb_value": "交付副本",
             "manufacturer": "MANUFACTURER_MISMATCH"}[mode]
    assert error in str(report.errors)


def _r7_hold_file(stack, path, monkeypatch):
    """Windows 普通文件句柄不共享删除权限。POSIX 上等效注入禁止 unlink 的行为。"""
    import os

    stack.enter_context(path.open("rb"))
    if os.name != "nt":
        unlink = os.unlink

        def deny_locked_file(name, *args, **kwargs):
            if Path(name).name == path.name:
                raise PermissionError("file in use")
            return unlink(name, *args, **kwargs)

        monkeypatch.setattr(os, "unlink", deny_locked_file)


@pytest.mark.parametrize("stage", ["delivery", "staging", "promote_tmp"])
def test_r7_real_locked_rollback_reports_actual_residual(tmp_path, r6_sheets, monkeypatch, stage):
    from contextlib import ExitStack
    from specguard_eda import eco_transaction as eco

    promote, rename, copytree = eco._promote_staging_dir, Path.rename, shutil.copytree
    with ExitStack() as stack:
        def hold(path):
            locked = path / "locked.dat"
            locked.write_bytes(b"not deliverable")
            _r7_hold_file(stack, locked, monkeypatch)

        def promoted(*args, **kwargs):
            if stage == "staging":
                hold(args[0])
                raise RuntimeError("abort while staging")
            final = promote(*args, **kwargs)
            hold(final)
            return final

        def force_copy(src, dst):
            if src.name.startswith("_staging_"):
                raise PermissionError("rename unavailable")
            return rename(src, dst)

        def copy_locked(src, dst, *args, **kwargs):
            if Path(dst).name.startswith("_promote_tmp_"):
                Path(dst).mkdir()
                hold(Path(dst))
                raise OSError("partial copy")
            return copytree(src, dst, *args, **kwargs)

        if stage == "promote_tmp":
            monkeypatch.setattr(Path, "rename", force_copy)
            monkeypatch.setattr(shutil, "copytree", copy_locked)
        monkeypatch.setattr(eco.time, "sleep", lambda _: None)
        monkeypatch.setattr(eco, "_promote_staging_dir", promoted)
        report = _r6_execute(tmp_path, r6_sheets, False, _R6SaveBridge())
        assert report.rolled_back and not report.success and report.sandbox_project_dir is None
        assert report.diffs["aborted_staging_cleaned"] is False
        residual = [Path(p) for p in report.diffs["residual_locked_paths"]]
        assert residual == list(tmp_path.iterdir()) and len(residual) == 1
        assert (residual[0] / "locked.dat").exists() and str(residual[0]) in " ".join(report.errors)
        if stage == "delivery" and not re.fullmatch(r"_abrt_[0-9a-f]{8}", residual[0].name):
            # 若仍处正式名，必须确实是 Windows 拒绝了改名。
            with pytest.raises(PermissionError):
                residual[0].rename(tmp_path / "quarantine")
        elif stage != "delivery":
            assert residual[0].name.startswith(f"_{stage}_")
    monkeypatch.undo()
    assert eco._cleanup_paths(residual) == [] and not list(tmp_path.iterdir())


def test_r7_bom_uses_delivered_library_footprints_for_ic_and_cap(tmp_path, r6_sheets):
    class LibraryBridge(_R6SaveBridge):
        def replace_component_and_sync(self, **kwargs):
            result = super().replace_component_and_sync(**kwargs)
            ref = kwargs["refdes"]
            _patch_comp_attrs(self.opened_eprj3.parent, ref, fp=footprints[ref])
            return result

    footprints = {"U3": "SOT-23-5_L3.0-W1.7-P0.95-LS2.8-BR", "C2": "C0603_ALT"}
    snap = load_board_snapshot(CASE1_DIR)
    report = _r6_execute(tmp_path, r6_sheets, True, LibraryBridge())
    assert report.success, report.errors

    def read_bom():
        text = render_lcsc_bom_csv(snap, eco_report=report)
        return {row["Designator"]: row["Footprint"] for row in csv.DictReader(io.StringIO(text[1:]))}

    rows = read_bom()
    for ref, fp in footprints.items():
        assert rows[ref] == report.diffs["delivered_parts"][ref]["footprint"] == fp
        assert fp != snap.components[ref].footprint
    assert rows["U7"] == snap.components["U7"].footprint
    report.success = False
    report.diffs.update(dry_run=True, planned_replace_refdes=["U3", "C2"])
    rows = read_bom()
    assert all(rows[r] == snap.components[r].footprint for r in footprints)


def test_r7_locked_old_markdown_clears_all_other_managed_exports(tmp_path, monkeypatch, r6_sheets):
    from contextlib import ExitStack

    session = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
    session.sheets.update({s.part_number: s for s in r6_sheets})
    result = session.dispatch("run_ldo_signoff", {
        "original_part": r6_sheets[0].part_number, "candidate_part": r6_sheets[1].part_number,
        "project_dir": str(CASE1_DIR), "conditions": [_u3_cond().model_dump()],
    })
    assert result["ok"]
    names = ("signoff_report.md", "eco_order.md", "signoff_audit.html", "split_bom_lcsc.csv", "agent_trace.json")
    for name in (*names, "notes.md"):
        (tmp_path / name).write_bytes(b"old")
    locked = [tmp_path / name for name in names[:2]]
    with ExitStack() as stack:
        for path in locked:
            _r7_hold_file(stack, path, monkeypatch)
        out = session.dispatch("export_signoff_deliverables", {"out_dir": str(tmp_path)})
        assert not out["ok"] and out["error"]
        assert out["locked_stale_files"] == list(map(str, locked))
        assert set(tmp_path.iterdir()) == {*locked, tmp_path / "notes.md"}
        assert all(p.read_bytes() == b"old" for p in tmp_path.iterdir())
    monkeypatch.undo()
    assert session.dispatch("export_signoff_deliverables", {"out_dir": str(tmp_path)})["ok"]
    assert (tmp_path / "split_bom_lcsc.csv").read_bytes() != b"old"


@pytest.mark.parametrize("fault", [
    "cross_case_hints_removed", "pre_filled_eco_flag_removed", "prompt_hash", "answer_hash", "rebuild",
])
def test_r7_blind_archive_independent_anchors_and_cli(tmp_path, monkeypatch, fault):
    import hashlib
    import runpy
    import sys
    from specguard_eda import ablation_4arm as a4

    for rel in ("cases", "datasheets", "reports/eval_4arm/arm_b_blind_live"):
        shutil.copytree(REPO_ROOT / rel, tmp_path / rel)
    archive = tmp_path / "reports/eval_4arm/arm_b_blind_live"
    manifest_path = archive / "prompt_manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    if fault == "prompt_hash":
        prompt = archive / "blind_prompt.txt"
        data = prompt.read_bytes().replace(b"eval_case_01", b"eval_CASE_01", 1)
        assert data != prompt.read_bytes()
        prompt.write_bytes(data)
        sha = hashlib.sha256(data).hexdigest()
        manifest["prompt_sha256"] = sha
        for name in manifest["models_archived"]:
            path = archive / name
            model = json.loads(path.read_bytes())
            model["prompt_sha256"] = sha
            manifest["threads"][name]["prompt_sha256"] = sha
            path.write_text(json.dumps(model), encoding="utf-8")
    elif fault == "answer_hash":
        for name in manifest["models_archived"]:
            path = archive / name
            model = json.loads(path.read_bytes())
            model["cases"][0]["verdicts"]["U3"] = "MANUAL_REVIEW"
            model["raw_response_text"] = json.dumps({"cases": model["cases"]})
            sha = hashlib.sha256(model["raw_response_text"].encode()).hexdigest()
            manifest["threads"][name]["raw_response_sha256"] = model["raw_response_sha256"] = sha
            path.write_text(json.dumps(model), encoding="utf-8")
    elif fault == "rebuild":
        original = a4.build_arm_b_combined_blind_prompt
        monkeypatch.setattr(a4, "build_arm_b_combined_blind_prompt", lambda root: original(root) + "\n")
    else:
        assert manifest[fault] is True
        manifest[fault] = False
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    base = summarize_frozen_arm_b_open_book(archive)
    assert base["blind_anonymous_verified"] is (fault == "rebuild")
    if fault == "answer_hash":
        assert len([e for e in base["integrity_errors"] if "raw_response_sha256" in e]) == 3
    script = REPO_ROOT / "scripts/run_4arm_eval.py"
    out = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", [str(script), "--repo-root", str(tmp_path), "--out-dir", str(out)])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(script), run_name="__main__")
    assert exc.value.code == 1
    report = json.loads((out / "4arm_eval_report.json").read_bytes())
    assert not report["ok"] and not report["arm_b"]["blind_anonymous_verified"]
    assert report["arm_b"]["integrity_errors"] and report["arm_b"]["trials"] == 24
    if fault == "rebuild":
        assert "逐字节" in str(report["arm_b"]["integrity_errors"])


@pytest.mark.parametrize("ref,value,mpn,sku,footprint", [
    ("C1", "100nF", "CL10B104KB8NNNC", "C1591", "C0603"),
    ("C1", "100nF", "CL05B104KO5NNNC", "C1525", "C0402"),
    ("C2", "1uF", "CL10A105KB8NNNC", "C15849", "C0603"),
])
def test_r7_sch_only_cap_replacement_cannot_authorize_joint_eco(r6_sheets, ref, value, mpn, sku, footprint):
    snap = load_board_snapshot(CASE1_DIR)
    cap = snap.components[ref]
    cap.value, cap.device_name, cap.manufacturer_part, cap.lcsc_part, cap.footprint = value, mpn, mpn, sku, footprint
    cond = _u3_cond(ambient_temp_max_c=25.0)
    assert evaluate_ldo_substitution(*r6_sheets, cond, locate_refdes_context(snap, "U3")).status == SignOffStatus.REJECT
    branch = extract_power_branch(snap, "U3")
    for kwargs in ({"snapshot": snap}, {"branch_override": branch}):
        sol = solve_ldo_branch_substitution(*r6_sheets, cond, **kwargs)
        assert sol["resolution"] == "INFEASIBLE" and not sol["multi_part_eco_plan"]


def test_r7_ambiguous_cap_cannot_be_repaired_by_trial_or_baseline_ack(tmp_path, r6_sheets, monkeypatch):
    from specguard_eda import agent_runner, cli, compare_engine, web_workbench
    from specguard_eda.part_catalog import lookup_mlcc_catalog_entry

    proj = shutil.copytree(CASE1_DIR, tmp_path / "board")
    _patch_comp_attrs(proj, "C2", val="2.2uF (DNI)")
    snap = load_board_snapshot(proj)
    assert lookup_mlcc_catalog_entry(snap.components["C2"].model_dump()) is None
    cond = _u3_cond(ambient_temp_max_c=25.0)
    trial = cond.model_copy(update={"cout_effective_uf": .30})
    for kwargs in ({"snapshot": snap}, {"branch_override": extract_power_branch(snap, "U3")}):
        assert solve_ldo_branch_substitution(*r6_sheets, cond, **kwargs)["resolution"] == "MANUAL_REVIEW"
        assert not solve_ldo_branch_substitution(*r6_sheets, trial, **kwargs)["multi_part_eco_plan"]

    def cached_sheet(path, part, **kwargs):
        return {s.part_number: s for s in r6_sheets}[part].model_copy(deep=True)

    for module in (agent_runner, cli, compare_engine, web_workbench):
        monkeypatch.setattr(module, "extract_datasheet", cached_sheet)
    _assert_3entry_kitting_zero(proj, cond, stocked_original=True)


def test_r7_each_sample_pad_net_has_unique_physical_binding():
    boards = list(CASES_DIR.glob("*/pcb/*.epcb2"))
    assert len(boards) == 5
    for path in boards:
        snap = load_board_snapshot(path.parents[1])
        assert not check_pending_sch_pcb_sync_drift(snap)
        for placed in snap.pcb_components.values():
            assert not placed.pad_net_integrity_issues
            assert len(placed.pad_net_bindings) == len(placed.pad_geometries) > 0
            assert all(len(digest) == 64 for _, _, digest in placed.pad_net_bindings)
            assert {pin: net for pin, net, _ in placed.pad_net_bindings if net} == placed.pad_nets


# Round-7 封箱复验。所有故障均注入临时副本，归档和案例工程只读。
@pytest.fixture
def release_sheets(r6_sheets, monkeypatch):
    from specguard_eda import agent_runner, cli, compare_engine, web_workbench

    def cached_sheet(path, part, **kwargs):
        sheet = {s.part_number: s for s in r6_sheets}[part]
        assert Path(path).name == Path(sheet.datasheet_file).name
        return sheet.model_copy(deep=True)

    for module in (agent_runner, cli, compare_engine, web_workbench):
        monkeypatch.setattr(module, "extract_datasheet", cached_sheet)
    return r6_sheets


def _assert_release_blocked(proj, sheets, reason):
    snap = load_board_snapshot(proj)
    ctx = locate_refdes_context(snap, "U3")
    cond = _u3_cond(ambient_temp_max_c=25.0)
    result = evaluate_ldo_substitution(*sheets, cond, ctx, require_thermal_check=True)
    assert result.status == SignOffStatus.REJECT
    assert any(c.check_id == "board_provenance" and c.status == SignOffStatus.REJECT and reason in c.reason
               for c in result.checks), result.checks
    for kwargs in ({"snapshot": snap}, {"branch_override": extract_power_branch(snap, "U3")}):
        solution = solve_ldo_branch_substitution(*sheets, cond, **kwargs)
        assert solution["resolution"] == "INFEASIBLE" and not solution["multi_part_eco_plan"]
    # 独立生成未绑板 PASS，证明允许脏板也不能绕过实板门控。
    unbound = evaluate_ldo_substitution(*sheets, cond)
    assert unbound.status == SignOffStatus.PASS
    out = proj.parent / "sandbox"
    plan = [{"role": "primary_ic", "refdes": "U3", "to_part": sheets[1].part_number, "to_lcsc": "C404027"}]
    for func, item in ((execute_transactional_eco, "C404027"), (execute_multipart_transactional_eco, plan)):
        report = func(proj, [unbound], item, out, dry_run=True, allow_dirty_pcb=True)
        assert report.rolled_back and report.errors and not report.sandbox_project_dir
        assert not out.exists() and report.diffs["original_digest_unchanged"]
    _assert_3entry_kitting_zero(proj, cond, stocked_original=True)
    return result


@pytest.mark.parametrize("fault,reason", [
    ("EN_A", "EN 直接接地"), ("VIN_5V25_A", "VIN 短接地网"), ("VDD_3V3_A", "VOUT 短接地网"),
    ("short", "VIN/VOUT"), ("r1_dnp", "R1"), ("r1_missing", "R1"),
])
def test_release_ldo_shorts_and_unpopulated_en_path(tmp_path, release_sheets, fault, reason):
    proj = shutil.copytree(CASE1_DIR, tmp_path / "board")
    before = load_board_snapshot(proj)
    if fault == "r1_dnp":
        _patch_comp_attrs(proj, "R1", bom="no")
    elif fault == "r1_missing":
        _r7_pcb_fault(proj, before, "R1", "missing")
    else:
        old, new = ("VDD_3V3_A", "VIN_5V25_A") if fault == "short" else (fault, "GND")
        for path in [*proj.rglob("*.esch2"), *proj.rglob("*.epcb2")]:
            text = path.read_text("utf-8")
            assert old in text
            path.write_text(text.replace(old, new), encoding="utf-8")
    snap = load_board_snapshot(proj)
    ctx = locate_refdes_context(snap, "U3")
    assert not ctx.net_conflict
    if fault.startswith("r1"):
        assert not extract_power_branch(snap, "U3")["en_network"]["resistors"]
    if fault == "EN_A":
        assert ctx.en_net == ctx.gnd_net
        for high in (0, None):
            sr = evaluate_ldo_substitution(*release_sheets, _u3_cond(en_high_min_v=high), ctx)
            assert sr.status == SignOffStatus.REJECT
    _assert_release_blocked(proj, release_sheets, reason)


def test_release_en_direct_supply_and_alternate_fitted_drive(r6_sheets):
    snap = load_board_snapshot(CASE1_DIR)
    ctx = locate_refdes_context(snap, "U3")
    r1 = next(n for n in ctx.associated_neighbors if n["refdes"] == "R1")
    r1["add_into_bom"] = False
    ctx.associated_neighbors.append({**r1, "refdes": "R9", "add_into_bom": True})
    assert evaluate_ldo_substitution(*r6_sheets, _u3_cond(), ctx).status == SignOffStatus.PASS
    snap.components["R1"].add_into_bom = False
    snap.components["U3"].pin_nets["3"] = snap.pcb_components["U3"].pad_nets["3"] = ctx.supply_net
    direct = locate_refdes_context(snap, "U3")
    assert evaluate_ldo_substitution(*r6_sheets, _u3_cond(), direct).status == SignOffStatus.PASS


@pytest.mark.parametrize("ref,side,field,value,reason", [
    ("C1", "sch", "Voltage Rating", "2.5V", "低于电源轨 5.25 V"),
    ("C2", "pcb", "Voltage Rating", "2.5 V", "低于电源轨 3.3 V"),
    ("C2", "sch", "Voltage Rating", "25V", "耐压冲突"),
    ("C1", "pcb", "DEVICE", "2.5V", "低于电源轨 5.25 V"),
    ("C2", "sch", "DEVICE", "2.5V", "低于电源轨 3.3 V"),
    ("C1", "pcb", "Value", "2.2uF 2.5V", "低于电源轨 5.25 V"),
    ("C2", "sch", "Value", "2.2uF 2.5V", "低于电源轨 3.3 V"),
    ("C1", "sch", "Value", "2.2uF 0402", "封装尺寸冲突"),
    ("C2", "pcb", "Value", "2.2uF 0402", "封装尺寸冲突"),
    ("C2", "pcb", "layers", "100nF", "容值冲突"),
    ("C1", "sch", "layers", "100nF", "容值冲突"),
])
def test_release_mlcc_evidence_and_fingerprint(tmp_path, release_sheets, ref, side, field, value, reason):
    proj = shutil.copytree(CASE1_DIR, tmp_path / "board")
    before = load_board_snapshot(proj)
    path = next(proj.rglob("*.esch2" if side == "sch" else "*.epcb2"))
    pid = (before.components if side == "sch" else before.pcb_components)[ref].primitive_id
    if field == "DEVICE":
        records = list(_r6_records(path))
        meta = next(b for h, b in records if h["type"] == "META" and b
                    and (b.get("attributes") or {}).get("Supplier Part") == "C23630")
        meta["attributes"]["Voltage Rating"] = value
        _r6_write(path, records)
    elif field == "layers":
        _r7_set_attr(path, pid, "Value", value)
        _r7_set_attr(path, pid, "Value", "2.2uF", inline=False)
    else:
        _r7_set_attr(path, pid, field, value, inline=field == "Value")
    snap = load_board_snapshot(proj)
    cap = (snap.components if side == "sch" else snap.pcb_components)[ref]
    if field == "layers":
        assert cap.value == "2.2uF" and cap.raw_values == ["100nF", "2.2uF"]
    if field in ("Voltage Rating", "DEVICE"):
        assert cap.voltage_rating == value
    assert snapshot_fingerprint(snap) != snapshot_fingerprint(before)
    diff = diff_board_snapshots(before, snap, [], [])
    assert not diff["bom_ok"] and not diff["zero_collateral_drift"]
    assert check_pending_sch_pcb_sync_drift(snap)
    _assert_release_blocked(proj, release_sheets, reason)


def test_release_mlcc_equivalent_annotations_and_uncatalogued_rail_limits(r6_sheets):
    from specguard_eda.part_catalog import validate_mlcc_identity, lookup_mlcc_catalog_entry

    snap = load_board_snapshot(CASE1_DIR)
    ctx = locate_refdes_context(snap, "U3")
    for cap in ctx.associated_caps:
        cap.update(raw_values=["2.2µF 16 V 0603", "2200nF"], pcb_raw_values=["225K"], pcb_value="225K")
        assert not validate_mlcc_identity(cap)
        assert lookup_mlcc_catalog_entry(cap)["lcsc"] == "C23630"
    assert evaluate_ldo_substitution(*r6_sheets, _u3_cond(), ctx).status == SignOffStatus.PASS
    for field in ({"voltage_rating": "2.5V"}, {"value": "2.2uF 2.5V"}):
        assert validate_mlcc_identity(field, [], rail_v=3.3)
        assert not validate_mlcc_identity(field, [], rail_v=2.5)
    assert validate_mlcc_identity({"lcsc_part": "C23630", "value": "2.2uF 25V"})
    assert validate_mlcc_identity({"footprint": "C0603", "pcb_value": "2.2uF 0402"})


def test_release_original_sku_conflict_on_either_side_and_both(tmp_path, release_sheets):
    from specguard_eda.eco_transaction import check_signoff_board_provenance
    from specguard_eda.models import GenericOperatingCondition
    from specguard_eda.multi_category_signoff import evaluate_generic_substitution

    proj = shutil.copytree(CASE1_DIR, tmp_path / "board")
    _patch_comp_attrs(proj, "U3", lcsc="C404027")
    snap = load_board_snapshot(proj)
    unbound = evaluate_ldo_substitution(*release_sheets, _u3_cond())
    for side in ("sch", "pcb", "both"):
        board = snap.model_copy(deep=True)
        if side != "both":
            (board.components if side == "pcb" else board.pcb_components)["U3"].lcsc_part = None
        issues = check_signoff_board_provenance(board, [unbound])
        assert any(i["kind"] == "ORIGINAL_LCSC_MISMATCH" and "C404027" in str(i) for i in issues)
        ctx = locate_refdes_context(board, "U3")
        assert evaluate_ldo_substitution(*release_sheets, _u3_cond(), ctx).status == SignOffStatus.REJECT
        generic = evaluate_generic_substitution(*release_sheets, GenericOperatingCondition(refdes="U3"), ctx)
        assert any(c.check_id == "board_provenance" and "C404027" in c.reason for c in generic.checks)
    _assert_release_blocked(proj, release_sheets, "C404027")


@pytest.mark.parametrize("side,kind", [
    ("sch", "duplicate"), ("pcb", "duplicate"),
    ("sch", "COMPONENT"), ("pcb", "COMPONENT"), ("sch", "ATTR"),
    ("pcb", "PAD_NET"), ("pcb", "PAD_NET_live"), ("sch", "COMPONENT_live"),
])
def test_release_ambiguous_log_reversed_order(tmp_path, release_sheets, side, kind):
    from specguard_eda.eprj3_parser import parse_v3_log_file

    base = load_board_snapshot(CASE1_DIR)
    pid = (base.components if side == "sch" else base.pcb_components)["U3"].primitive_id
    fingerprints, results = [], []
    for first in (True, False):
        proj = shutil.copytree(CASE1_DIR, tmp_path / ("first" if first else "last"))
        path = next(proj.rglob("*.esch2" if side == "sch" else "*.epcb2"))
        rows = list(_r6_records(path))
        if kind.startswith("PAD_NET"):
            idx = next(i for i, (h, b) in enumerate(rows) if h["type"] == "PAD_NET"
                       and json.loads(h["id"])[1:3] == [pid, "2"])
        elif kind == "ATTR":
            idx = next(i for i, (h, b) in enumerate(rows) if h["type"] == "ATTR" and b
                       and b.get("parentId") == pid and b["key"] == "Designator")
        else:
            idx = next(i for i, (h, b) in enumerate(rows) if h["type"] == "COMPONENT" and h["id"] == pid)
        head, body = copy.deepcopy(rows[idx])
        if kind == "duplicate":
            head["id"] = "000_duplicate"
            body["attrs"].update({"Designator": "U3", "Manufacturer Part": "UNEXPECTED"})
            body["x"] += 25
        elif kind.endswith("_live"):
            if kind.startswith("PAD_NET"):
                body["padNet"] = "ANOTHER_NET"
            else:
                body["x"] += 25
        else:
            body = None
        rows.insert(idx if first else idx + 1, (head, body))
        _r6_write(path, rows)
        snap = load_board_snapshot(proj)
        if kind == "duplicate":
            issue, = snap.duplicate_refdes_issues
            assert issue["refdes"] == "U3" and issue["side"] == side.upper()
            assert [row["primitive_id"] for row in issue["instances"]] == sorted([pid, head["id"]])
            reason = "重复位号"
        else:
            issue, = snap.ticket_conflicts
            assert parse_v3_log_file(path).ticket_conflicts == [issue]
            assert issue["has_tombstone"] is (body is None) and issue["ticket"] == head["ticket"]
            assert issue["record_type"] == head["type"] and len(issue["variants"]) == 2
            if kind.startswith("PAD_NET"):
                assert snap.pcb_components["U3"].pad_net_integrity_issues
                assert "2" not in snap.pcb_components["U3"].pad_nets
            reason = "最高 ticket"
        assert check_pending_sch_pcb_sync_drift(snap)
        for old, new in ((base, snap), (snap, base), (snap, snap)):
            diff = diff_board_snapshots(old, new, [], [])
            assert not diff["bom_ok"] and not diff["pad_net_ok"] and not diff["zero_collateral_drift"]
        fingerprints.append(snapshot_fingerprint(snap))
        results.append(_assert_release_blocked(proj, release_sheets, reason))
    assert fingerprints[0] == fingerprints[1] != snapshot_fingerprint(base)
    assert results[0] == results[1]


def test_release_only_distinct_highest_ticket_in_live_doc_is_ambiguous(tmp_path):
    from specguard_eda.eprj3_parser import parse_v3_log_file

    path = tmp_path / "log.esch2"
    doc = ({"type": "DOCHEAD"}, {"docType": "SCH_PAGE", "uuid": "active"})
    h = {"type": "COMPONENT", "id": "u", "ticket": 4}
    live = {"attrs": {"Designator": "U3"}}
    rows = [(h, None), (h, live), ({**h, "ticket": 5}, live), ({**h, "ticket": 5}, live)]
    for order in (rows, rows[::-1]):
        _r6_write(path, [doc, *order, (doc[0], {**doc[1], "uuid": "old"}),
                         (h, None), (h, live), ({"type": "DELETE_DOC"}, None)])
        docs = parse_v3_log_file(path)
        assert not docs.ticket_conflicts
        assert list(docs) == [("SCH_PAGE", "active")]
        assert list(docs["SCH_PAGE", "active"].values()) == [(5, "u", live)]


def test_release_duplicate_across_schematic_pages_is_always_blocked(tmp_path, r6_sheets):
    proj = shutil.copytree(CASE1_DIR, tmp_path / "board")
    other_page = next(proj.rglob("*.esch2")).with_name("P2.esch2")
    _r6_write(other_page, [
        ({"type": "DOCHEAD"}, {"docType": "SCH_PAGE", "uuid": "second_page"}),
        ({"type": "COMPONENT", "id": "other"}, {"attrs": {"Designator": "R9"}}),
        ({"type": "COMPONENT", "id": "third"}, {"attrs": {"Designator": "R1"}}),
    ])
    snap = load_board_snapshot(proj)
    issue, = snap.duplicate_refdes_issues
    assert issue["refdes"] == "R1" and len(issue["instances"]) == 2
    assert evaluate_ldo_substitution(*r6_sheets, _u3_cond(), locate_refdes_context(snap, "U3")).status == SignOffStatus.REJECT
    snap.pcb_files.clear()
    snap.pcb_components.clear()
    assert check_pending_sch_pcb_sync_drift(snap) == [issue]


@pytest.mark.parametrize("multipart", [False, True])
@pytest.mark.parametrize("changed", ["source", "delivery"])
def test_release_last_recheck_rolls_back_both_eco_paths(tmp_path, r6_sheets, monkeypatch, multipart, changed):
    from specguard_eda import eco_transaction as eco

    source = shutil.copytree(CASE1_DIR, tmp_path / "source")
    out = tmp_path / "out"
    verify = eco._verify_delivery
    seen = []

    def mutate_after_verification(target, *args):
        verify(target, *args)
        seen.append(target)
        root = source if changed == "source" else target
        (root / "late_save.dat").write_bytes(b"changed after verification")

    monkeypatch.setitem(globals(), "CASE1_DIR", source)
    monkeypatch.setattr(eco, "_verify_delivery", mutate_after_verification)
    report = _r6_execute(out, r6_sheets, multipart, _R6SaveBridge())
    assert len(seen) == 1 and not seen[0].exists() and not list(out.iterdir())
    assert report.rolled_back and not report.success and not report.sandbox_project_dir
    assert report.diffs["original_digest_unchanged"] is False
    assert report.diffs["source_digest_matches_after_rollback"] is (changed == "delivery")
    assert report.diffs["aborted_staging_cleaned"] and not report.target_refdes_replaced
    assert "SHA-256" in str(report.errors) and "delivered_parts" not in report.diffs


def test_release_short_quarantine_name_never_appends_project_name(tmp_path, monkeypatch):
    from specguard_eda import eco_transaction as eco

    target = tmp_path / ("project" * 8 + "_eco_20261218_111111")
    target.mkdir()
    (target / "locked.dat").write_bytes(b"locked")
    with monkeypatch.context() as patch:
        patch.setattr(eco.time, "sleep", lambda _: None)
        patch.setattr(eco.shutil, "rmtree", lambda *args, **kwargs: None)
        residual, = eco._cleanup_paths([target])
    assert not target.exists() and residual.parent == tmp_path
    assert re.fullmatch(r"_abrt_[0-9a-f]{8}", residual.name)
    assert (residual / "locked.dat").read_bytes() == b"locked"
    assert not eco._cleanup_paths([residual])


@pytest.mark.parametrize("fault", ["pricing", "render", "staging", "publish", "boolean", "sku"])
def test_release_export_prepares_every_file_before_publish(tmp_path, monkeypatch, r6_sheets, fault):
    from specguard_eda import agent_runner

    session = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
    session.sheets.update({s.part_number: s for s in r6_sheets})
    result = session.dispatch("run_ldo_signoff", {
        "original_part": r6_sheets[0].part_number, "candidate_part": r6_sheets[1].part_number,
        "project_dir": str(CASE1_DIR), "conditions": [_u3_cond().model_dump()],
    })
    assert result["ok"]
    out = tmp_path / "package"
    out.mkdir()
    notes = out / "notes.md"
    notes.write_bytes(b"user")
    args = {"out_dir": str(out)}
    if fault == "pricing":
        args["pricing_path"] = str(tmp_path / "missing.json")
    elif fault == "boolean":
        args["include_trace"] = "false"
    elif fault == "sku":
        args["candidate_lcsc"] = "C2862740"
    elif fault == "render":
        def fail_render(*args, **kwargs):
            raise ValueError("cannot render HTML")

        monkeypatch.setattr(agent_runner, "render_audit_html", fail_render)
    else:
        method = "write_bytes" if fault == "staging" else "replace"
        original = getattr(Path, method)

        def late_error(path, *args, **kwargs):
            if path.name == "agent_trace.json":
                raise OSError("out of space")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, method, late_error)
    failed = session.dispatch("export_signoff_deliverables", args)
    assert not failed["ok"] and failed["error"]
    assert list(out.iterdir()) == [notes] and notes.read_bytes() == b"user"
    if fault != "publish":
        old = out / "signoff_report.md"
        old.write_bytes(b"old")
        failed = session.dispatch("export_signoff_deliverables", args)
        assert not failed["ok"] and set(out.iterdir()) == {notes, old}
        assert old.read_bytes() == b"old"


@pytest.mark.parametrize("field", ["thread_id", "provider_instance_id", "thread_link"])
def test_release_blind_arm_b_joint_metadata_tampering(tmp_path, field):
    archive = shutil.copytree(REPO_ROOT / "reports/eval_4arm/arm_b_blind_live", tmp_path / "blind")
    path = archive / "prompt_manifest.json"
    manifest = json.loads(path.read_bytes())
    for filename, thread in manifest["threads"].items():
        model_path = archive / filename
        model = json.loads(model_path.read_bytes())
        thread[field] = model[field] = f"tampered-{field}"
        model_path.write_text(json.dumps(model), encoding="utf-8")
    path.write_text(json.dumps(manifest), encoding="utf-8")
    summary = summarize_frozen_arm_b_open_book(archive)
    assert not summary["blind_anonymous_verified"] and summary["trials"] == 24
    for filename in manifest["threads"]:
        for origin in ("threads", "archive"):
            assert any(filename in msg and f"{origin}.{field}" in msg for msg in summary["integrity_errors"])


def test_release_mosfet_placed_catalog_mismatch():
    from specguard_eda.multi_category_signoff import evaluate_mosfet_substitution
    from specguard_eda.pdf_grounding import extract_mosfet_datasheet

    snap = load_board_snapshot(CASE2_DIR)
    snap.components["Q1"].lcsc_part = snap.pcb_components["Q1"].lcsc_part = "C10488"
    res = evaluate_mosfet_substitution(
        extract_mosfet_datasheet(DATASHEETS_DIR / "ao3400a.pdf", "AO3400A"),
        extract_mosfet_datasheet(DATASHEETS_DIR / "si2302cds.pdf", "Si2302CDS-T1-GE3"),
        MosfetOperatingCondition(refdes="Q1"), locate_refdes_context(snap, "Q1"),
    )
    assert res.status == SignOffStatus.REJECT
    assert any(c.check_id == "board_provenance" and "C10488" in c.reason for c in res.checks)


def test_release_different_attr_ids_preserve_all_values_and_voltage_only_invalidates_pass(tmp_path, r6_sheets):
    from specguard_eda.eco_transaction import check_signoff_board_provenance

    proj = shutil.copytree(CASE1_DIR, tmp_path / "board")
    snap = load_board_snapshot(proj)
    sr = evaluate_ldo_substitution(*r6_sheets, _u3_cond(), locate_refdes_context(snap, "U3"))
    apply_board_provenance_gate(snap, [sr])
    assert sr.status == SignOffStatus.PASS
    pid = snap.pcb_components["C2"].primitive_id
    path = next(proj.rglob("*.epcb2"))
    _r7_set_attr(path, pid, "Voltage Rating", "25V", inline=False)
    after = load_board_snapshot(proj)
    assert any(i["kind"] == "PROJECT_FINGERPRINT_MISMATCH"
               for i in check_signoff_board_provenance(after, [sr]))
    original = list(_r6_records(next(CASE1_DIR.rglob("*.epcb2"))))
    values = [({"type": "ATTR", "id": v}, {"parentId": pid, "key": "Value", "value": v})
              for v in ("2.2uF", "100nF")]
    fps = []
    for order in (values, values[::-1]):
        _r6_write(path, original + order)
        board = load_board_snapshot(proj)
        assert board.pcb_components["C2"].raw_values == ["100nF", "2.2uF"]
        assert evaluate_ldo_substitution(*r6_sheets, _u3_cond(), locate_refdes_context(board, "U3")).status == SignOffStatus.REJECT
        fps.append(snapshot_fingerprint(board))
    assert fps[0] == fps[1]


def test_release_eco_rejects_stale_device_rating_on_replaced_mlcc(tmp_path, r6_sheets, monkeypatch):
    # 只更新 C2 的 SKU、MPN 和容值。残留的 DEVICE 16 V 与 C15849 目录 50 V 冲突。
    monkeypatch.setitem(globals(), "_bind_test_mlcc_device", lambda *args: None)
    report = _r6_execute(tmp_path, r6_sheets, True, _R6SaveBridge())
    assert report.rolled_back and not report.success and not report.bom_verified
    assert "耐压冲突" in str(report.diffs["bom_checks"]) and not list(tmp_path.iterdir())
