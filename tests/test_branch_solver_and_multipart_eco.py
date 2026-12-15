"""TOP 1 回归测试：电源支路拓扑识别、外围阻容联合求解、多物料原子事务 ECO 与受限正交旋角等价证明。"""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from specguard_eda.agent_runner import SpecGuardToolSession
from specguard_eda.branch_solver import (
    DEFAULT_MLCC_CATALOG,
    estimate_mlcc_effective_uf,
    extract_power_branch,
    normalize_smd_footprint,
    parse_resistance_ohm,
    solve_ldo_branch_substitution,
)
from specguard_eda.cli import main as cli_main
from specguard_eda.datasheet_evidence import extract_datasheet
from specguard_eda.eco_transaction import (
    apply_board_provenance_gate,
    directory_digest,
    execute_multipart_transactional_eco,
    solve_orthogonal_rotation_alignment,
    verify_orthogonal_pad_equivalence,
)
from specguard_eda.eprj3_parser import load_board_snapshot
from specguard_eda.mcp_server import SpecGuardMCPServer
from specguard_eda.models import OperatingCondition
from specguard_eda.signoff_engine import evaluate_ldo_substitution

REPO_ROOT = Path(__file__).resolve().parents[1]
DATASHEETS_DIR = REPO_ROOT / "datasheets"
CASES_DIR = REPO_ROOT / "cases"
CASE1_DIR = CASES_DIR / "Case1_Industrial_DualLDO_Board"
CASE3_ARCHIVE = REPO_ROOT / "reports" / "showcase" / "case3_heldout_domestic_ldo" / "eco_audit_report.json"


def _u3_base_condition(**overrides: Any) -> OperatingCondition:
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
        "source_note": "case1_u3_unit_test",
    }
    data.update(overrides)
    return OperatingCondition(**data)


def test_branch_topology_extraction_and_helpers_on_real_case1():
    snap = load_board_snapshot(CASE1_DIR)
    branch_u3 = extract_power_branch(snap, "U3")
    assert branch_u3["refdes"] == "U3"
    assert branch_u3["nets"]["supply_net"] == "VIN_5V25_A"
    assert branch_u3["nets"]["output_net"] == "VDD_3V3_A"
    assert [c["refdes"] for c in branch_u3["input_caps"]] == ["C1"]
    assert [c["refdes"] for c in branch_u3["output_caps"]] == ["C2"]
    assert branch_u3["output_caps"][0]["footprint_norm"] == "0603"
    assert branch_u3["output_caps"][0]["nominal_uf"] == pytest.approx(2.2)
    assert any(r["refdes"] == "R1" and r["resistance_ohm"] == pytest.approx(10000.0) for r in branch_u3["en_network"]["resistors"])

    # 辅助解析与保守偏压边界
    assert normalize_smd_footprint("C0603") == "0603"
    assert normalize_smd_footprint("R0402") == "0402"
    assert parse_resistance_ohm("47kΩ") == pytest.approx(47000.0)
    assert parse_resistance_ohm("4.7K") == pytest.approx(4700.0)
    assert parse_resistance_ohm("470R") == pytest.approx(470.0)
    # 超过 80% 额定耐压必须拒绝估算
    cap_6v3 = next(c for c in DEFAULT_MLCC_CATALOG if c["rated_voltage_v"] == 6.3)
    assert estimate_mlcc_effective_uf(cap_6v3, 3.3) == pytest.approx(0.85)
    assert estimate_mlcc_effective_uf(cap_6v3, 5.5) is None


def test_branch_solver_state1_direct_pass_no_unnecessary_bom_churn():
    snap = load_board_snapshot(CASE1_DIR)
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")
    res = solve_ldo_branch_substitution(orig, cand, _u3_base_condition(), snapshot=snap)
    assert res["ok"] is True
    assert res["resolution"] == "DIRECT_PASS"
    assert res["direct_verdict"] == "PASS"
    assert res["joint_verdict"] == "PASS"
    assert res["peripheral_changes"] == []
    assert [it["refdes"] for it in res["multi_part_eco_plan"]] == ["U3"]
    assert res["multi_part_eco_plan"][0]["to_lcsc"] == "C404027"


def test_branch_solver_state2a_joint_pass_output_mlcc_same_footprint_upgrade():
    """直接签核因输出有效电容不足（0.30uF < 0.47uF）被 REJECT，同封装 0603 电容联动升级后二次签核 PASS。"""
    snap = load_board_snapshot(CASE1_DIR)
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")

    undersized_cond = _u3_base_condition(cout_nominal_uf=0.47, cout_effective_uf=0.30)
    res = solve_ldo_branch_substitution(orig, cand, undersized_cond, snapshot=snap)

    assert res["ok"] is True
    assert res["direct_verdict"] == "REJECT"
    assert res["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"
    assert res["joint_verdict"] == "PASS"
    assert len(res["peripheral_changes"]) == 1
    ch = res["peripheral_changes"][0]
    assert ch["refdes"] == "C2"
    assert ch["role"] == "output_capacitor"
    assert ch["footprint_norm"] == "0603"
    assert ch["new_total_cout_effective_uf"] >= 0.47
    assert ch["new_total_cout_nominal_uf"] >= 1.0
    assert [it["refdes"] for it in res["multi_part_eco_plan"]] == ["U3", "C2"]
    assert res["post_eco_signoff"]["status"] == "PASS"
    assert any("参考目录" in note for note in res["residual_risks"])


def test_branch_solver_state2b_joint_pass_en_resistor_divider_upgrade():
    """直接签核因 EN 分压偏低（0.78V < 1.0V）被 REJECT，同封装 0603 单电阻改值后二次签核 PASS。"""
    snap = load_board_snapshot(CASE1_DIR)
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")

    branch = extract_power_branch(snap, "U3")
    # 注入真实分压网络：VIN_5V25_A(4.5~5.25V) -- R1(47k 0603) -- EN_A -- R5(10k 0603) -- GND
    # 分压下限 4.5 * 10 / 57 = 0.789V < TLV755P VIH_min 1.0V
    branch["en_network"] = {
        "topology": "RESISTOR_DIVIDER",
        "resistors": [
            {
                "refdes": "R1",
                "device_name": "0603WAF4702T5E",
                "lcsc_part": "C25819",
                "value": "47kΩ",
                "footprint": "R0603",
                "footprint_norm": "0603",
                "resistance_ohm": 47000.0,
                "peer_net": "VIN_5V25_A",
                "peer_inferred_v": 5.25,
                "to_gnd": False,
            },
            {
                "refdes": "R5",
                "device_name": "0603WAF1002T5E",
                "lcsc_part": "C25804",
                "value": "10kΩ",
                "footprint": "R0603",
                "footprint_norm": "0603",
                "resistance_ohm": 10000.0,
                "peer_net": "GND",
                "peer_inferred_v": None,
                "to_gnd": True,
            },
        ],
        "pullup_resistor": {
            "refdes": "R1",
            "device_name": "0603WAF4702T5E",
            "lcsc_part": "C25819",
            "value": "47kΩ",
            "footprint": "R0603",
            "footprint_norm": "0603",
            "resistance_ohm": 47000.0,
            "peer_net": "VIN_5V25_A",
            "peer_inferred_v": 5.25,
            "to_gnd": False,
        },
        "pulldown_resistor": {
            "refdes": "R5",
            "device_name": "0603WAF1002T5E",
            "lcsc_part": "C25804",
            "value": "10kΩ",
            "footprint": "R0603",
            "footprint_norm": "0603",
            "resistance_ohm": 10000.0,
            "peer_net": "GND",
            "peer_inferred_v": None,
            "to_gnd": True,
        },
        "divider_ratio": round(10000.0 / 57000.0, 5),
    }

    low_en_cond = _u3_base_condition(en_high_min_v=0.78)
    res = solve_ldo_branch_substitution(
        orig, cand, low_en_cond, snapshot=snap, branch_override=branch,
    )
    assert res["ok"] is True
    assert res["direct_verdict"] == "REJECT"
    assert res["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"
    assert res["joint_verdict"] == "PASS"
    assert len(res["peripheral_changes"]) == 1
    ch = res["peripheral_changes"][0]
    assert ch["refdes"] in ("R1", "R5")
    assert ch["footprint_norm"] == "0603"
    assert ch["new_en_high_min_v"] >= 1.15  # 1.0V * 1.15 含公差门限裕量
    assert ch["new_en_high_max_v"] <= 5.5
    assert ch["divider_quiescent_ma"] <= 1.0
    assert res["post_eco_signoff"]["status"] == "PASS"
    assert len(res["multi_part_eco_plan"]) == 2


def test_branch_solver_state3_infeasible_intrinsic_vin_blocker_and_baseline_preserved():
    """U7 5.80V 输入超推荐上限属于本征硬越限，严禁通过外围阻容放行，并保留原设计热基线风险告警。"""
    snap = load_board_snapshot(CASE1_DIR)
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")

    u7_cond = _u3_base_condition(refdes="U7", vin_min_v=5.4, vin_max_v=5.80, ambient_temp_max_c=25.0)
    res = solve_ldo_branch_substitution(orig, cand, u7_cond, snapshot=snap)
    assert res["ok"] is True
    assert res["resolution"] == "INFEASIBLE"
    assert res["direct_verdict"] == "REJECT"
    assert res["joint_verdict"] == "REJECT"
    assert "vin_rec_max" in res["intrinsic_blockers"]
    assert res["peripheral_changes"] == []
    assert res["multi_part_eco_plan"] == []
    assert res["original_baseline"]["has_baseline_risk"] is True
    assert "thermal_tj" in res["substitution_delta"]["persistent_baseline_risks"]


def test_branch_solver_state4_manual_review_refuses_to_guess():
    """缺失有效输出电容或使能电平时必须保持 MANUAL_REVIEW，绝不凭空猜测外围方案。"""
    snap = load_board_snapshot(CASE1_DIR)
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")

    missing_cond = _u3_base_condition(cout_effective_uf=None, en_high_min_v=None)
    res = solve_ldo_branch_substitution(orig, cand, missing_cond, snapshot=snap)
    assert res["ok"] is True
    assert res["resolution"] == "MANUAL_REVIEW"
    assert res["direct_verdict"] == "MANUAL_REVIEW"
    assert res["joint_verdict"] == "MANUAL_REVIEW"
    assert res["peripheral_changes"] == []
    assert res["multi_part_eco_plan"] == []
    assert "condition.cout_effective_uf" in res["missing_evidence"]
    assert "condition.en_high_min_v" in res["missing_evidence"]


def test_orthogonal_pad_equivalence_proof_on_real_case3_archive_and_fail_closed():
    """在真实 Case 3 留出国产板归档数据上验证正交旋角对齐求解与铜区覆盖数学证明。"""
    archive = json.loads(CASE3_ARCHIVE.read_text(encoding="utf-8"))
    step = archive["diffs"]["cli_steps"][0]["result"]
    u1_before = step["native_pads_before"]["U1"]
    u1_after = step["native_pads_after"]["U1"]
    u1_import = step["native_u1_at_import"]

    # 1. 改后 180° 精确通过全 5 引脚铜区包含证明
    proof_ok = verify_orthogonal_pad_equivalence(
        u1_before["pads"],
        u1_after["pads"],
        orig_rotation_deg=u1_before["rotation"],
        new_rotation_deg=u1_after["rotation"],
    )
    assert proof_ok["verified"] is True
    assert proof_ok["pin_count"] == 5
    assert proof_ok["min_clearance_mil"] == pytest.approx(11.8, abs=0.05)

    # 2. 初始盲目导入 270° 必须 fail-closed 拦截
    proof_bad_import = verify_orthogonal_pad_equivalence(
        u1_before["pads"],
        u1_import["pads"],
        orig_rotation_deg=u1_before["rotation"],
        new_rotation_deg=u1_import["rotation"],
    )
    assert proof_bad_import["verified"] is False
    assert len(proof_bad_import["errors"]) >= 4

    # 3. 刚体四正交角搜索在真实 Case 3 导入态上唯一求解出 180°
    align = solve_orthogonal_rotation_alignment(
        u1_before["pads"],
        u1_import["pads"],
        center_x=u1_import["x"],
        center_y=u1_import["y"],
        orig_rotation_deg=u1_before["rotation"],
        imported_rotation_deg=u1_import["rotation"],
    )
    assert align["solved"] is True
    assert align["unique_solution"] is True
    assert align["recommended_rotation_deg"] == 180.0
    assert align["min_clearance_mil"] == pytest.approx(11.8, abs=0.05)

    # 4. 校验 ELLIPSE 焊盘（真实 J1/J2 通孔椭圆焊盘）支持
    j1_before = step["native_pads_before"]["J1"]
    j1_after = step["native_pads_after"]["J1"]
    proof_j1 = verify_orthogonal_pad_equivalence(
        j1_before["pads"],
        j1_after["pads"],
        orig_rotation_deg=j1_before["rotation"],
        new_rotation_deg=j1_after["rotation"],
    )
    assert proof_j1["verified"] is True

    # 5. 非正交角、网络漂移、不支持多边形一律 fail-closed
    bad_angle = verify_orthogonal_pad_equivalence(
        u1_before["pads"], u1_after["pads"], orig_rotation_deg=270.0, new_rotation_deg=45.0,
    )
    assert bad_angle["verified"] is False

    bad_net_pads = {k: dict(v) for k, v in u1_after["pads"].items()}
    bad_net_pads["1"]["net"] = "GND"
    assert verify_orthogonal_pad_equivalence(
        u1_before["pads"], bad_net_pads, orig_rotation_deg=270.0, new_rotation_deg=180.0,
    )["verified"] is False

    bad_poly_pads = {k: dict(v) for k, v in u1_after["pads"].items()}
    bad_poly_pads["1"]["shape"] = ["POLYGON", 0, 0, 10, 0, 10, 10]
    assert verify_orthogonal_pad_equivalence(
        u1_before["pads"], bad_poly_pads, orig_rotation_deg=270.0, new_rotation_deg=180.0,
    )["verified"] is False


class _MockMultipartBridge:
    """可注入第 2 步局部失败的离线多物料事务桥接替身。"""

    def __init__(self, *, fail_on_refdes: str | None = None, mutate_project: bool = False) -> None:
        self.fail_on_refdes = fail_on_refdes
        self.mutate_project = mutate_project
        self.opened_eprj3: Path | None = None
        self.replaced_calls: list[str] = []

    def doctor(self) -> dict[str, Any]:
        return {"ok": True, "value": {"connected": True}}

    def open_project(self, eprj3_file: str | Path, headless: bool = False) -> dict[str, Any]:
        self.opened_eprj3 = Path(eprj3_file)
        return {"sessionId": "mock-sid-multipart"}

    def close_session(self, session_id: str, destroy: bool = True) -> dict[str, Any]:
        return {"ok": True}

    def lookup_lcsc_device(self, session_id: str, query: str) -> dict[str, Any] | None:
        catalog = {
            "C404027": {
                "libraryUuid": "lib-tlv755",
                "name": "TLV75533PDBVR",
                "manufacturerPart": "TLV75533PDBVR",
                "supplierId": "C404027",
            },
            "C15849": {
                "libraryUuid": "lib-mlcc-1u",
                "name": "CL10A105KB8NNNC",
                "manufacturerPart": "CL10A105KB8NNNC",
                "supplierId": "C15849",
            },
            "C19666": {
                "libraryUuid": "lib-mlcc-4u7",
                "name": "CL10A475KO8NNNC",
                "manufacturerPart": "CL10A475KO8NNNC",
                "supplierId": "C19666",
            },
        }
        return catalog.get(query)

    def replace_component_and_sync(self, **kwargs: Any) -> dict[str, Any]:
        ref = kwargs["refdes"]
        self.replaced_calls.append(ref)
        if self.fail_on_refdes == ref:
            return {
                "replaced": False,
                "replaceResult": {"ok": False, "code": "INJECTED_PARTIAL_FAIL", "message": f"模拟 {ref} 替换失败"},
            }
        if self.mutate_project and self.opened_eprj3 is not None:
            # 在沙箱副本文本中模拟目标器件更新（仅修改对应位号所在文档片段）
            sandbox_dir = self.opened_eprj3.parent
            if ref == "U3":
                self._patch_refdes_device(sandbox_dir, "U3", "TPS7A2033PDBVR", "TLV75533PDBVR", "C2862740", "C404027")
            elif ref == "C2":
                self._patch_refdes_device(sandbox_dir, "C2", "CL10A225KO8NNNC", "CL10A475KO8NNNC", "C23630", "C19666")
        return {
            "replaced": True,
            "drcBeforeErrors": 0,
            "drcAfterErrors": 0,
            "drcBeforeWarnings": 0,
            "drcAfterWarnings": 0,
            "pcbDrcBeforeState": "passed",
            "pcbDrcAfterState": "passed",
            "pcbDrcBeforeViolations": 0,
            "pcbDrcAfterViolations": 0,
            "pcbDrcAfterFailedItems": 0,
            "ratlinesBefore": 0,
            "ratlinesAfter": 0,
        }

    @staticmethod
    def _patch_refdes_device(
        sandbox_dir: Path, refdes: str, old_part: str, new_part: str, old_lcsc: str, new_lcsc: str
    ) -> None:
        # 解析 .esch2 / .epcb2 的管道分隔 JSON 行，仅修改目标 refdes 对应 parentId 的器件属性，确保 U7/C1/布线零旁改
        for fpath in list(sandbox_dir.rglob("*.esch2")) + list(sandbox_dir.rglob("*.epcb2")):
            lines = fpath.read_text(encoding="utf-8").splitlines()
            target_ids: set[str] = set()
            for line in lines:
                if "||" not in line:
                    continue
                head_s, tail_s = line.split("||", 1)
                try:
                    head = json.loads(head_s)
                    body = json.loads(tail_s.rstrip("|"))
                except Exception:
                    continue
                if head.get("type") == "ATTR" and body.get("key") == "Designator" and body.get("value") == refdes:
                    if body.get("parentId"):
                        target_ids.add(str(body["parentId"]))

            if not target_ids:
                continue

            out_lines: list[str] = []
            seen_devname_attr: set[str] = set()
            for line in lines:
                if "||" not in line:
                    out_lines.append(line)
                    continue
                head_s, tail_s = line.split("||", 1)
                suffix = "|" if tail_s.endswith("|") else ""
                try:
                    head = json.loads(head_s)
                    body = json.loads(tail_s.rstrip("|"))
                except Exception:
                    out_lines.append(line)
                    continue

                changed = False
                if head.get("type") == "COMPONENT" and str(head.get("id")) in target_ids:
                    if isinstance(body.get("partId"), str):
                        body["partId"] = body["partId"].replace(old_part, new_part)
                        changed = True
                    if isinstance(body.get("attrs"), dict):
                        body["attrs"]["DeviceName"] = new_part
                        if fpath.suffix.lower() == ".epcb2":
                            body["attrs"]["Supplier Part"] = new_lcsc
                            body["attrs"]["Manufacturer Part"] = new_part
                        changed = True
                elif head.get("type") == "ATTR" and str(body.get("parentId")) in target_ids:
                    k = body.get("key")
                    if k in ("Manufacturer Part", "DeviceName"):
                        body["value"] = new_part
                        if k == "DeviceName":
                            seen_devname_attr.add(str(body.get("parentId")))
                        changed = True
                    elif k == "Supplier Part":
                        body["value"] = new_lcsc
                        changed = True
                    elif k == "Value" and refdes == "C2":
                        body["value"] = "4.7uF"
                        changed = True
                if changed:
                    out_lines.append(
                        f"{json.dumps(head, ensure_ascii=False, separators=(',', ':'))}||"
                        f"{json.dumps(body, ensure_ascii=False, separators=(',', ':'))}{suffix}"
                    )
                else:
                    out_lines.append(line)
            if fpath.suffix.lower() == ".esch2":
                for tid in sorted(target_ids - seen_devname_attr):
                    out_lines.append(
                        json.dumps({"type": "ATTR", "id": f"mock_dev_{tid}"}, separators=(",", ":"))
                        + "||"
                        + json.dumps({"parentId": tid, "key": "DeviceName", "value": new_part}, separators=(",", ":"))
                        + "|"
                    )
            fpath.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

    def format_validate(self, fpath: Path) -> dict[str, Any]:
        return {"ok": True, "value": {"ok": True}}

    def audit_reopened_project(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "pcbUuid": kwargs.get("board_name") or "",
            "schDrcErrors": 0,
            "schDrcWarnings": 0,
            "schDrcTotal": 0,
            "pcbState": "passed",
            "pcbTotalCount": 0,
            "pcbFailedItems": 0,
            "pcbViolationsCount": 0,
            "ratlinesTotal": 0,
        }


def test_multipart_transactional_eco_dry_run_success_and_step2_partial_rollback(tmp_path: Path):
    """验证多物料事务 ECO：Dry-Run、全成功（U3+C2 改后 U7 零旁改）、以及第 2 步注入失败的全事务回滚。"""
    proj_copy = tmp_path / "Case1_Orig"
    shutil.copytree(CASE1_DIR, proj_copy)
    orig_digest = directory_digest(proj_copy)

    snap = load_board_snapshot(proj_copy)
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")

    u3_pass = evaluate_ldo_substitution(orig, cand, _u3_base_condition())
    u7_rej = evaluate_ldo_substitution(orig, cand, _u3_base_condition(refdes="U7", vin_max_v=5.80))

    eco_plan = [
        {
            "refdes": "U3",
            "role": "primary_ic",
            "to_part": "TLV75533PDBVR",
            "to_lcsc": "C404027",
        },
        {
            "refdes": "C2",
            "role": "output_capacitor",
            "to_part": "CL10A475KO8NNNC",
            "to_lcsc": "C19666",
        },
    ]
    # 绑定经签核授权的外围联动计划，验证默认严格模式（strict_peripheral_plan=True）下的多物料事务闭环
    u3_pass.required_peripheral_plan = [eco_plan[1]]
    signoff_results = apply_board_provenance_gate(snap, [u3_pass, u7_rej])

    # 1. Dry-Run 预检
    dry_report = execute_multipart_transactional_eco(
        proj_copy, signoff_results, eco_plan, tmp_path / "sb_dry", dry_run=True, require_bound_snapshot=True,
    )
    assert dry_report.errors == []
    assert dry_report.diffs["planned_replace_refdes"] == ["U3", "C2"]
    assert dry_report.diffs["planned_preserve_refdes"] == ["U7"]
    assert dry_report.diffs["original_digest_unchanged"] is True

    # 2. 注入第 2 步（C2）失败 → 触发全事务回滚，原工程 SHA-256 逐字节不变
    fail_bridge = _MockMultipartBridge(fail_on_refdes="C2")
    abort_report = execute_multipart_transactional_eco(
        proj_copy,
        signoff_results,
        eco_plan,
        tmp_path / "sb_abort",
        cli_bridge=fail_bridge,
        require_bound_snapshot=True,
    )
    assert abort_report.success is False
    assert abort_report.rolled_back is True
    assert abort_report.target_refdes_replaced == []
    assert abort_report.diffs["partial_failure_aborted"] is True
    assert abort_report.diffs["completed_before_abort"] == ["U3"]
    assert abort_report.diffs["original_digest_unchanged"] is True
    assert directory_digest(proj_copy) == orig_digest

    # 3. 模拟完整多物料成功替换（U3 + C2 更新，U7 与全部走线零旁改）
    ok_bridge = _MockMultipartBridge(fail_on_refdes=None, mutate_project=True)
    ok_report = execute_multipart_transactional_eco(
        proj_copy,
        signoff_results,
        eco_plan,
        tmp_path / "sb_ok",
        cli_bridge=ok_bridge,
        require_bound_snapshot=True,
    )
    assert ok_report.success is True
    assert ok_report.rolled_back is False
    assert ok_report.target_refdes_replaced == ["U3", "C2"]
    assert ok_report.target_refdes_preserved == ["U7"]
    assert ok_report.bom_verified is True
    assert ok_report.pad_net_verified is True
    assert ok_report.zero_collateral_drift is True
    assert ok_report.diffs["original_digest_unchanged"] is True
    assert directory_digest(proj_copy) == orig_digest


def test_branch_solver_agent_mcp_and_cli_integration(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """端到端验证 Agent 工具、MCP 19 工具暴露以及 `specguard branch-solve` CLI 子命令。"""
    # 1. Agent Session 调用第 19 项工具 solve_power_branch_eco
    session = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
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
    res = session.dispatch("solve_power_branch_eco", {
        "original_part": "TPS7A2033PDBVR",
        "candidate_part": "TLV75533PDBVR",
        "project_dir": str(CASE1_DIR),
        "condition": _u3_base_condition(cout_nominal_uf=0.47, cout_effective_uf=0.30).model_dump(),
    })
    assert res["ok"] is True
    assert res["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"
    assert [it["refdes"] for it in res["multi_part_eco_plan"]] == ["U3", "C2"]

    # 2. MCP tools/list 包含 solve_power_branch_eco（共 19 项工具）
    server = SpecGuardMCPServer(allowed_base_dirs=[REPO_ROOT])
    resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert resp is not None
    tool_names = [t["name"] for t in resp["result"]["tools"]]
    assert len(tool_names) == 20
    assert "solve_power_branch_eco" in tool_names

    # 3. CLI `specguard branch-solve`
    cond_file = tmp_path / "conds_branch.json"
    cond_file.write_text(
        json.dumps({
            "conditions": [
                _u3_base_condition(cout_nominal_uf=0.47, cout_effective_uf=0.30).model_dump(),
                _u3_base_condition(refdes="U7", vin_max_v=5.80).model_dump(),
            ]
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    out_json = tmp_path / "branch_out.json"
    rc = cli_main([
        "branch-solve",
        "--orig-pdf", str(DATASHEETS_DIR / "tps7a20.pdf"),
        "--orig-part", "TPS7A2033PDBVR",
        "--cand-pdf", str(DATASHEETS_DIR / "tlv755p.pdf"),
        "--cand-part", "TLV75533PDBVR",
        "--conditions", str(cond_file),
        "--project", str(CASE1_DIR),
        "--out-json", str(out_json),
        "--json",
    ])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    by_ref = {s["refdes"]: s for s in cli_out["solutions"]}
    assert by_ref["U3"]["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"
    assert by_ref["U7"]["resolution"] == "INFEASIBLE"
    assert out_json.exists()
