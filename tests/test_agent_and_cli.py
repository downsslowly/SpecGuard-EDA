"""Agent 工具会话、多模型评测套件、CLI 子命令与 HTML/Markdown 报告渲染集成测试。"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from specguard_eda.agent_runner import ProviderConfig, SpecGuardToolSession
from specguard_eda.benchmark_models import (
    DeterministicHarnessClient,
    build_standard_benchmark_cases,
    run_benchmark_suite,
)
from specguard_eda.cli import main as cli_main

REPO_ROOT = Path(__file__).resolve().parents[1]
DATASHEETS_DIR = REPO_ROOT / "datasheets"
REAL_555_PROJECT = Path(r"D:\Backup\Documents\LCEDA-Pro\projects\锂电TypeC-555呼吸灯板")


def test_tool_session_blocks_eco_before_signoff_and_extracts_real_pdfs():
    session = SpecGuardToolSession()
    # 严禁跳过签核直接 ECO
    res_skip = session.dispatch(
        "execute_sandbox_eco",
        {
            "project_dir": str(REAL_555_PROJECT),
            "candidate_lcsc_or_name": "C2845238",
            "sandbox_root": str(REPO_ROOT / "reports" / "tmp"),
            "dry_run": True,
        },
    )
    assert res_skip["ok"] is False
    assert "严禁跳过签核" in res_skip["error"]

    # 真实抽取 TI 原厂 PDF 并做同板双位号签核
    r_orig = session.dispatch(
        "extract_datasheet_specs",
        {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"},
    )
    r_cand = session.dispatch(
        "extract_datasheet_specs",
        {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"},
    )
    assert r_orig["ok"] and r_orig["doc_revision"] == "SBVS338H"
    assert r_cand["ok"] and r_cand["doc_revision"] == "SBVS320D"

    project = str(REPO_ROOT / "cases" / "Case1_Industrial_DualLDO_Board")
    board_uuid = session.dispatch("inspect_eprj3_board", {"project_dir": project})["board_uuid"]
    r_so = session.dispatch(
        "run_ldo_signoff",
        {
            "project_dir": project, "board_uuid": board_uuid,
            "original_part": "TPS7A2033PDBVR",
            "candidate_part": "TLV75533PDBVR",
            "conditions": [
                {
                    "refdes": "U3",
                    "vin_min_v": 4.5,
                    "vin_max_v": 5.25,
                    "vout_expected_v": 3.3,
                    "iout_max_ma": 220.0,
                    "en_high_min_v": 1.8,
                    "en_low_max_v": 0.15,
                    "cout_nominal_uf": 2.2,
                    "cout_effective_uf": 1.4,
                },
                {
                    "refdes": "U7",
                    "vin_min_v": 4.5,
                    "vin_max_v": 5.80,
                    "vout_expected_v": 3.3,
                    "iout_max_ma": 220.0,
                    "en_high_min_v": 1.8,
                    "en_low_max_v": 0.15,
                    "cout_nominal_uf": 2.2,
                    "cout_effective_uf": 1.4,
                },
            ],
        },
    )
    assert r_so["ok"] is True
    verdicts = {item["refdes"]: item["status"] for item in r_so["results"]}
    assert verdicts == {"U3": "PASS", "U7": "REJECT"}

    # 未获用户显式确认时，dry_run=False 必须拦截并返回人工改版指引
    res_need_confirm = session.dispatch(
        "execute_sandbox_eco",
        {
            "project_dir": project,
            "candidate_lcsc_or_name": "C404027",
            "sandbox_root": str(REPO_ROOT / "reports" / "tmp"),
            "dry_run": False,
            "user_confirmed": False,
        },
    )
    assert res_need_confirm["ok"] is False
    assert res_need_confirm.get("confirmation_required") is True
    assert any(g["refdes"] == "U7" for g in res_need_confirm.get("manual_rework_guidance", []))


def test_agent_pass_authorizes_only_its_project_pcb_refdes_and_part_pair(tmp_path):
    cases = REPO_ROOT / "cases"
    project = tmp_path / "two-ldo-boards"
    shutil.copytree(cases / "Case1_Industrial_DualLDO_Board", project)
    other = cases / "SpecGuard-DualLDO-Case"
    index = next(project.glob("*.eprj3"))
    combined = json.loads(index.read_text("utf-8"))
    extra = json.loads(next(other.glob("*.eprj3")).read_text("utf-8"))["profile"]
    next(iter(extra["boards"].values()))["title"] = "BoardB"
    for section in ("boards", "schematics", "sheets", "pcbs"):
        combined["profile"][section].update(extra[section])
    index.write_text(json.dumps(combined), encoding="utf-8")
    shutil.copytree(other / "sch/Schematic1", project / "sch/other")
    shutil.copy2(other / "pcb/PCB1.epcb2", project / "pcb/other.epcb2")

    session = SpecGuardToolSession()
    scope = {"project_dir": str(project)}
    a, b = [session.dispatch("inspect_eprj3_board", {**scope, "board_name": name}) for name in ("Board1", "BoardB")]
    original, candidate = "TPS7A2033PDBVR", "TLV75533PDBVR"
    assert a["pcb_uuid"] != b["pcb_uuid"]
    assert all(any(c["refdes"] == "U3" and c["manufacturer_part"] == original for c in board["components"])
               for board in (a, b))
    for role, pdf, part in (("original", "tps7a20.pdf", original), ("candidate", "tlv755p.pdf", candidate)):
        assert session.dispatch("extract_datasheet_specs", dict(role=role, pdf_path=str(DATASHEETS_DIR/pdf), part_number=part))["ok"]
    conditions = json.loads((cases / "conditions/case3_dual_u3_u7.json").read_text("utf-8"))["conditions"]
    sign = dict(**scope, board_name="Board1", original_part=original, candidate_part=candidate, conditions=conditions)
    sandbox = tmp_path / "eco"
    eco = dict(**scope, sandbox_root=str(sandbox), candidate_lcsc_or_name="C404027", dry_run=False, user_confirmed=True)

    assert session.dispatch("run_ldo_signoff", sign)["results"][0]["status"] == "PASS"
    unbound = session.dispatch("execute_sandbox_eco", {**eco, "board_uuid": a["pcb_uuid"]})
    assert not unbound["ok"] and "board_uuid" in unbound["error"]

    assert session.dispatch("run_ldo_signoff", {**sign, "board_uuid": a["board_uuid"]})["results"][0]["status"] == "PASS"
    for change in ({"board_name": "BoardB"}, {"board_uuid": b["pcb_uuid"]},
                   {"board_name": "BoardB", "board_uuid": a["pcb_uuid"]},
                   {"project_dir": str(cases / "Case1_Industrial_DualLDO_Board")}):
        denied = session.dispatch("execute_sandbox_eco", {**eco, **change})
        assert not denied["ok"] and "board_uuid" in denied["error"]
    wrong_target = session.dispatch("execute_sandbox_eco", {**eco, "board_uuid": a["pcb_uuid"], "candidate_lcsc_or_name": "C10488"})
    assert not wrong_target["ok"] and "料号" in wrong_target["error"]
    assert not sandbox.exists()
    plan = session.dispatch("execute_sandbox_eco", {**eco, "board_uuid": a["pcb_uuid"], "dry_run": True})
    assert plan["ok"] and plan["report"]["diffs"]["planned_replace_refdes"] == ["U3"]

    # A same-manufacturer board part changed after sign-off also invalidates the key.
    schematic = project / "sch/Schematic1/P1.esch2"
    schematic.write_text(schematic.read_text("utf-8").replace(original, "OTHER_MPN"), encoding="utf-8")
    changed = session.dispatch("execute_sandbox_eco", {**eco, "board_uuid": a["pcb_uuid"]})
    assert not changed["ok"] and "料号" in changed["error"]


@pytest.mark.parametrize("wrong_role", ["original", "candidate"])
def test_mosfet_signoff_compare_and_agent_share_pdf_identity_gate(tmp_path, wrong_role):
    pdf = str(DATASHEETS_DIR / "si2302cds.pdf")
    original, candidate = ("AO3400A", "Si2302CDS") if wrong_role == "original" else ("Si2302CDS", "AO3400A")
    rows = [{"refdes": "Q1", "channel": "N", "vds_max_v": 12, "vgs_drive_min_v": 3.3,
             "vgs_drive_max_v": 5, "id_max_a": 1.2}]
    conditions = tmp_path / "conditions.json"
    conditions.write_text(json.dumps(rows), encoding="utf-8")
    out = tmp_path / "signoff.json"
    common = ["--orig-pdf", pdf, "--orig-part", original, "--conditions", str(conditions), "--out-json", str(out)]
    assert cli_main(["mosfet-signoff", *common, "--cand-pdf", pdf, "--cand-part", candidate]) == 2
    single, = json.loads(out.read_text("utf-8"))
    assert cli_main(["compare", "--category", "mosfet", *common, "--candidate", f"{pdf}::{candidate}"]) == 0
    cell = json.loads(out.read_text("utf-8"))["ranking"][0]["per_refdes"]["Q1"]

    session = SpecGuardToolSession()
    for role, part in (("original", original), ("candidate", candidate)):
        assert session.dispatch("extract_mosfet_specs", dict(pdf_path=pdf, role=role, part_number=part))["ok"]
    agent, = session.dispatch("run_mosfet_signoff", dict(original_part=original, candidate_part=candidate,
                                                        conditions=rows))["results"]
    assert agent == single and single["status"] == cell["status"] == "MANUAL_REVIEW"
    identity = next(c for c in single["checks"] if c["check_id"] == "datasheet_evidence")
    assert identity["missing_evidence"] == cell["checks"]["datasheet_evidence"]["missing_evidence"] == [f"{wrong_role}.part_number"]


def test_benchmark_suite_harness_runs_all_6_standard_cases(tmp_path: Path):
    cases = build_standard_benchmark_cases(DATASHEETS_DIR)
    assert len(cases) == 6
    providers = [ProviderConfig(vendor="HARNESS_SELFTEST", model="deterministic-driver")]
    out_dir = tmp_path / "bench_out"

    summary = run_benchmark_suite(
        providers=providers,
        cases=cases,
        out_dir=out_dir,
        client_factory=lambda _p: DeterministicHarnessClient(DATASHEETS_DIR),
    )
    assert summary["vendor_summaries"][0]["passed_count"] == 6
    assert summary["vendor_summaries"][0]["total_cases"] == 6
    assert summary["vendor_summaries"][0]["pass_rate_pct"] == 100.0
    assert (out_dir / "benchmark_matrix.md").is_file()
    assert (out_dir / "benchmark_summary.json").is_file()
    raw_logs = list((out_dir / "raw").glob("*.json"))
    assert len(raw_logs) == 6

    # 专项核验 Case 5：9 项电气全 PASS，唯独 thermal_tj 触发 REJECT
    case5_log = json.loads((out_dir / "raw" / "HARNESS_SELFTEST__case5_thermal_tj_reject_85c.json").read_text(encoding="utf-8"))
    assert case5_log["structured_verdicts"] == {"U3": "REJECT"}
    c5_checks = {c["check_id"]: c for c in case5_log["signoff_results"][0]["checks"]}
    assert c5_checks["thermal_tj"]["status"] == "REJECT"
    assert all(c["status"] == "PASS" for cid, c in c5_checks.items() if cid != "thermal_tj")

    # 专项核验 Case 6：跨品类功率 MOSFET 工具链调用与选择性签核
    case6_log = json.loads((out_dir / "raw" / "HARNESS_SELFTEST__case6_mosfet_dual_selective.json").read_text(encoding="utf-8"))
    assert case6_log["structured_verdicts"] == {"Q1": "MANUAL_REVIEW", "Q2": "REJECT"}
    called = [t["tool"] for t in case6_log["tool_trace"]]
    assert "extract_mosfet_specs" in called and "run_mosfet_signoff" in called


def test_tool_session_mosfet_summary_and_split_refdes_verdicts():
    session = SpecGuardToolSession()
    r1 = session.dispatch(
        "extract_mosfet_specs",
        {"pdf_path": str(DATASHEETS_DIR / "ao3400a.pdf"), "part_number": "AO3400A", "role": "original"},
    )
    r2 = session.dispatch(
        "extract_mosfet_specs",
        {"pdf_path": str(DATASHEETS_DIR / "si2302cds.pdf"), "part_number": "Si2302CDS-T1-GE3", "role": "candidate"},
    )
    assert r1["ok"] and r1["document_revision"] and r1["vds_max_v"] == 30.0
    assert r2["ok"] and r2["document_revision"] and r2["vds_max_v"] == 20.0

    # 分两次按位号独立调用，应完整累积 Q1 与 Q2 结论
    s1 = session.dispatch(
        "run_mosfet_signoff",
        {
            "original_part": "AO3400A",
            "candidate_part": "Si2302CDS-T1-GE3",
            "conditions": [{"refdes": "Q1", "channel": "N", "vds_max_v": 12.0, "id_max_a": 1.2, "vgs_drive_min_v": 3.3, "vgs_drive_max_v": 5.0}],
        },
    )
    s2 = session.dispatch(
        "run_mosfet_signoff",
        {
            "original_part": "AO3400A",
            "candidate_part": "Si2302CDS-T1-GE3",
            "conditions": [{"refdes": "Q2", "channel": "N", "vds_max_v": 24.0, "id_max_a": 1.2, "vgs_drive_min_v": 3.3, "vgs_drive_max_v": 5.0}],
        },
    )
    assert s1["ok"] and s2["ok"]
    assert session.structured_verdicts == {"Q1": "MANUAL_REVIEW", "Q2": "REJECT"}


def test_cli_extract_pdf_exports_all_three_mosfet_tables_with_numbered_pin_evidence(tmp_path: Path):
    for name, voltages, numbered in [("ao3400a", [2.5, 4.5, 10], False),
                                     ("si2302cds", [2.5, 4.5], True), ("dmg2302u", [2.5, 4.5], False)]:
        out = tmp_path / f"{name}.json"
        assert cli_main(["extract-pdf", str(DATASHEETS_DIR / f"{name}.pdf"), name.upper(), "--out", str(out)]) == 0
        sheet = json.loads(out.read_text("utf-8"))
        assert sheet["category"] == "MOSFET"
        assert [t["vgs_test_v"] for t in sheet["rds_on_tiers"]] == voltages
        assert all(t["page"] == 2 and t["rating_basis"] == "GUARANTEED_MAX" for t in sheet["rds_on_tiers"])
        assert bool(sheet["pinout"]) is numbered


def test_cli_signoff_and_inspect_generate_valid_md_and_html_reports(tmp_path: Path):
    cond_path = tmp_path / "conditions.json"
    cond_path.write_text(
        json.dumps(
            [
                {
                    "refdes": "U3",
                    "vin_min_v": 4.5,
                    "vin_max_v": 5.25,
                    "vout_expected_v": 3.3,
                    "iout_max_ma": 220.0,
                    "en_high_min_v": 1.8,
                    "en_low_max_v": 0.15,
                    "cout_nominal_uf": 2.2,
                    "cout_effective_uf": 1.4,
                    "source_note": "cli_test_u3",
                },
                {
                    "refdes": "U7",
                    "vin_min_v": 4.5,
                    "vin_max_v": 5.80,
                    "vout_expected_v": 3.3,
                    "iout_max_ma": 220.0,
                    "en_high_min_v": 1.8,
                    "en_low_max_v": 0.15,
                    "cout_nominal_uf": 2.2,
                    "cout_effective_uf": 1.4,
                    "source_note": "cli_test_u7",
                },
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    md_out = tmp_path / "signoff.md"
    html_out = tmp_path / "signoff.html"
    json_out = tmp_path / "signoff.json"

    rc = cli_main([
        "signoff",
        "--orig-pdf", str(DATASHEETS_DIR / "tps7a20.pdf"),
        "--orig-part", "TPS7A2033PDBVR",
        "--cand-pdf", str(DATASHEETS_DIR / "tlv755p.pdf"),
        "--cand-part", "TLV75533PDBVR",
        "--conditions", str(cond_path),
        "--out-md", str(md_out),
        "--out-html", str(html_out),
        "--out-json", str(json_out),
    ])
    # 因为 U7 REJECT，退出码应为 2（提醒存在未通过位号）
    assert rc == 2
    assert md_out.is_file() and "TPS7A2033PDBVR" in md_out.read_text(encoding="utf-8")
    html_text = html_out.read_text(encoding="utf-8")
    assert "PASS" in html_text and "REJECT" in html_text and "SBVS320D" in html_text
    loaded = json.loads(json_out.read_text(encoding="utf-8"))
    assert {r["refdes"]: r["status"] for r in loaded} == {"U3": "PASS", "U7": "REJECT"}

    if REAL_555_PROJECT.is_dir():
        rc_ins = cli_main(["inspect", str(REAL_555_PROJECT), "--refdes", "U1"])
        assert rc_ins == 0
    assert cli_main(["doctor"]) == 0
    assert cli_main(["pdf-search", str(DATASHEETS_DIR / "ap2112.pdf"), "--max-pages", "3"]) == 0
    assert cli_main([
        "mosfet-signoff",
        "--orig-pdf", str(DATASHEETS_DIR / "ao3400a.pdf"),
        "--orig-part", "AO3400A",
        "--cand-pdf", str(DATASHEETS_DIR / "si2302cds.pdf"),
        "--cand-part", "Si2302CDS-T1-GE3",
        "--conditions", str(REPO_ROOT / "cases" / "conditions" / "case5_dual_mosfet_q1_q2.json"),
        "--out-md", str(tmp_path / "mosfet.md"),
        "--out-html", str(tmp_path / "mosfet.html"),
    ]) == 2
    assert (tmp_path / "mosfet.html").is_file()
