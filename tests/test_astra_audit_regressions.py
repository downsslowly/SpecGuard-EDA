"""独立严苛审计（GPT-6.3-Astra Max）全量 P0/P1 反例永久回归测试集。

将独立审校构造的每一条可复现反例全部固化为自动化回归测试，确保：
- P0-1：LCSC 默认阻容目录核验、支路求解溯源门控、10mΩ 大小写、多并联电容防均摊、严格 > 遍历及空目录边界、包络确定性重验与无量纲瓶颈；
- P0-2：多物料 ECO 必备外围强制绑定、暂存目录原子提升与半成品清理、signoff_batch_id 参数/布局敏感性、失败签核禁导陈旧结果、diff_board_snapshots 空料号与旁改防护、正交焊盘缺失网络与非正交椭圆拦截；
- P0-3 & P1-4：齐套 >4096 完整分组签名、未核验原件（LDO Case4 / MOSFET Case2）工程放行归零、MOQ×包装倍数、未达阶梯门槛回退、300 套阶梯价断点、多板防抢占与合单包装倍数、supply_intel 保留字段与 CLI --scenario-json；
- P1-5：追问剪枝 vout_nom 非本征区分、Web/Agent 严格布尔校验与 pricing_mode=none、4-Arm 无答案泄漏与诚实口径。
"""
from __future__ import annotations

import copy
import json
import shutil
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

from specguard_eda.ablation_4arm import (
    FourArmCase,
    build_arm_b_context_prompt,
    render_4arm_comparison_markdown,
    run_4arm_offline_eval,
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
    directory_digest,
    execute_multipart_transactional_eco,
    execute_transactional_eco,
    snapshot_fingerprint,
    verify_orthogonal_pad_equivalence,
)
from specguard_eda.envelope_analyzer import analyze_ldo_envelope
from specguard_eda.eprj3_parser import diff_board_snapshots, load_board_snapshot
from specguard_eda.kitting_optimizer import (
    compute_required_and_purchase_qty,
    optimize_multi_board_kitting,
    optimize_single_board_kitting,
    resolve_tiered_unit_price,
)
from specguard_eda.models import OperatingCondition, RefdesSignOffResult
from specguard_eda.question_pruner import prune_and_rank_follow_up_questions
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
        with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", timeout=60.0) as http:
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
