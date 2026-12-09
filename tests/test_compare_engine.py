"""Multi-vendor decisions across the engine, command line, Agent and workbench."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

import httpx
import pymupdf
import pytest

from specguard_eda.agent_runner import TOOL_DEFINITIONS, SpecGuardToolSession
from specguard_eda.compare_engine import compare_candidates, render_compare_html, render_compare_markdown
from specguard_eda.models import MosfetOperatingCondition, OperatingCondition
from specguard_eda.web_workbench import create_workbench_server


ROOT = Path(__file__).resolve().parents[1]
PDF = ROOT / "datasheets"
CONDITIONS = ROOT / "cases" / "conditions"
LDO_CASE = "case3_dual_u3_u7.json"
MOS_CASE = "case5_dual_mosfet_q1_q2.json"
ORIG = "TPS7A2033PDBVR"
TLV, AP, ME, RT, TPS = "TLV75533PDBVR", "AP2112K-3.3TRG1", "ME6211C33M5G-N", "RT9193-33GB", "TPS7A0233PDBVR"
DMG, SI = "DMG2302U", "Si2302CDS-T1-GE3"


def conditions(name):
    return json.loads((CONDITIONS / name).read_text(encoding="utf-8"))["conditions"]


def test_real_ldo_catalog_matrix_recommendations_and_offline_reports():
    rows = [OperatingCondition(**row) for row in conditions(LDO_CASE)]
    report = compare_candidates(
        "ldo", PDF / "tps7a20.pdf", ORIG, rows, datasheets_dir=PDF,
        project_dir=ROOT / "cases" / "Case1_Industrial_DualLDO_Board", board_name="Board1",
    )
    ranking = report["ranking"]
    assert [r["part_number"] for r in ranking] == [TLV, AP, ME, RT, TPS]
    assert [r["rank"] for r in ranking] == list(range(1, 6))
    assert ranking[0]["lcsc"] == "C404027"
    cells = {r["part_number"]: r["per_refdes"] for r in ranking}
    assert [cells[TLV][ref]["status"] for ref in report["refdes"]] == ["PASS", "REJECT"]
    assert cells[TLV]["U3"]["key_margins"] == {"vin_rec_max": 0.25}
    vin = cells[TLV]["U7"]["checks"]["vin_rec_max"]
    assert vin["margin"] == -0.3
    assert any(ev["page"] > 0 and ev["quote"] and ev["doc_revision"] for ev in vin["evidence"])
    for ref in ("U3", "U7"):
        assert cells[AP][ref]["status"] == cells[ME][ref]["status"] == "MANUAL_REVIEW"
        assert cells[RT][ref]["checks"]["pinout_package"]["status"] == "REJECT"
        assert cells[TPS][ref]["checks"]["iout_max"]["margin"] == -20
        assert cells[TPS][ref]["checks"]["iout_max"]["status"] == "REJECT"
    rec = report["per_refdes_recommendations"]
    assert (rec["U3"]["action"], rec["U3"]["part_number"]) == ("REPLACE", TLV)
    assert (rec["U7"]["action"], rec["U7"]["part_number"]) == ("VERIFY_MISSING_EVIDENCE", AP)
    assert set(rec["U7"]["missing_evidence"]) == {"candidate.cout_min_uf", "candidate.tj_min", "candidate.tj_max"}
    assert len(rec["U7"]["missing_evidence"]) < len(cells[ME]["U7"]["missing_evidence"])
    assert report["board_strategy"] == "SELECTIVE_BOM_SPLIT"
    assert report["bom_plan"] == {TLV: ["U3"], ORIG: ["U7"]}
    for document in (render_compare_markdown(report), render_compare_html(report)):
        for expected in (ORIG, *cells, "#嘉立创EDA AI生态热身赛", "逐位号推荐", "瓶颈",
                         "MANUAL_REVIEW", "VERIFY_MISSING_EVIDENCE", "candidate.cout_min_uf",
                         "pinout_package", "-0.30 V", "P.", report["board_strategy"]):
            assert expected in document


def test_real_mosfet_order_uses_measured_power_margins_and_is_input_order_independent():
    rows = [MosfetOperatingCondition(**row) for row in conditions(MOS_CASE)]
    report = compare_candidates("mosfet", PDF / "ao3400a.pdf", "AO3400A", rows, datasheets_dir=PDF)
    assert [r["part_number"] for r in report["ranking"]] == [DMG, SI]
    assert report["per_refdes_recommendations"]["Q1"]["part_number"] == SI
    assert report["per_refdes_recommendations"]["Q1"]["action"] == "VERIFY_MISSING_EVIDENCE"
    assert report["per_refdes_recommendations"]["Q2"]["action"] == "KEEP_ORIGINAL"
    assert report["bom_plan"] == {"AO3400A": ["Q1", "Q2"]}
    for row, margin in zip(report["ranking"], (0.6272, 0.602), strict=True):
        cells = row["per_refdes"]
        assert [cells[ref]["status"] for ref in ("Q1", "Q2")] == ["MANUAL_REVIEW", "REJECT"]
        assert row["pass_margins"] == {}
        assert row["review_margins"] == {"vds_max": 8, "pd_loss": margin}
        assert cells["Q2"]["checks"]["vds_max"]["margin"] == -4
        power = cells["Q1"]["checks"]["rds_on_power"]
        assert power["margin"] == margin and power["evidence"] and "RDS(on)" in power["formula"]
    reverse = [(PDF / "dmg2302u.pdf", DMG, None), (PDF / "si2302cds.pdf", SI, "C10488"),
               (PDF / "ao3400a.pdf", "ao3400a", None)]
    other = compare_candidates("mosfet", PDF / "ao3400a.pdf", "AO3400A", rows, reverse)
    assert other["ranking"] == report["ranking"]


def test_common_pass_part_can_consolidate_individually_different_recommendations(tmp_path):
    # Exercise the full-replacement branch with explicitly numbered test fixtures.
    # The unmodified manufacturer PDFs and their actual verdicts are tested above.
    for name in ("ao3400a", "dmg2302u"):
        with pymupdf.open(PDF / f"{name}.pdf") as doc:
            page = doc.new_page()
            page.insert_text((60, 65), "TEST FIXTURE - SOT-23 Pin Configuration\n1 Gate\n2 Source\n3 Drain")
            doc.save(tmp_path / f"{name}.pdf")
    rows = conditions(MOS_CASE)
    rows[0]["pd_budget_w"] = 0.4
    rows[1]["vds_max_v"] = 12
    report = compare_candidates("mosfet", tmp_path / "ao3400a.pdf", "AO3400A", rows,
                                [(PDF / "si2302cds.pdf", SI), (tmp_path / "dmg2302u.pdf", DMG)])
    assert report["board_strategy"] == "SINGLE_PART_FULL_REPLACE"
    assert report["bom_plan"] == {SI: ["Q1", "Q2"]}
    assert report["ranking"][0]["pass_margins"]["pd_loss"] == 0.292
    rec = report["per_refdes_recommendations"]
    assert [rec[ref]["part_number"] for ref in ("Q1", "Q2")] == [SI, DMG]
    assert all(item["action"] == "REPLACE" for item in rec.values())


def test_85c_thermal_rejection_changes_bom_and_exposes_review_gaps():
    rows = conditions("case6_thermal_runaway_85c.json")
    hot = compare_candidates("ldo", PDF / "tps7a20.pdf", ORIG, rows, datasheets_dir=PDF)
    by_part = {r["part_number"]: r["per_refdes"]["U3"] for r in hot["ranking"]}
    assert hot["board_strategy"] == "MANUAL_REVIEW_REQUIRED"
    assert hot["bom_plan"] == {ORIG: ["U3"]}
    assert by_part[TLV]["bottlenecks"] == ["thermal_tj"] and by_part[TLV]["status"] == "REJECT"
    thermal = by_part[TLV]["checks"]["thermal_tj"]
    assert thermal["margin"] == pytest.approx(-50.129) and "175.129" in thermal["formula"]
    assert "candidate.rtheta_ja" in by_part[ME]["missing_evidence"]
    assert hot["per_refdes_recommendations"]["U3"]["action"] == "VERIFY_MISSING_EVIDENCE"
    assert "thermal_tj" in render_compare_html(hot)

    # With only TI's TLV on hand the same hot position must retain the original.
    candidates = [(PDF / "tlv755p.pdf", TLV, "C404027")]
    limited = compare_candidates("ldo", PDF / "tps7a20.pdf", ORIG, rows, candidates)
    assert limited["board_strategy"] == "KEEP_ALL_ORIGINAL"
    assert limited["per_refdes_recommendations"]["U3"]["action"] == "KEEP_ORIGINAL"
    rows[0]["ambient_temp_max_c"] = 25
    cool = compare_candidates("ldo", PDF / "tps7a20.pdf", ORIG, rows, candidates)
    assert cool["board_strategy"] == "SINGLE_PART_FULL_REPLACE"
    assert cool["ranking"][0]["pass_margins"] == {"vin_rec_max": 0.25, "thermal_tj": 9.871}


def test_compare_cli_writes_three_reports_and_prints_matrix(tmp_path):
    launcher = shutil.which("specguard", path=str(Path(sys.executable).parent))
    command = [launcher] if launcher else [sys.executable, "-m", "specguard_eda.cli"]
    output = tmp_path / "reports"
    files = [output / ("compare." + ext) for ext in ("json", "md", "html")]
    proc = subprocess.run(
        [*command, "compare", "--category", "mosfet", "--orig-pdf", str(PDF / "ao3400a.pdf"),
         "--orig-part", "AO3400A", "--conditions", str(CONDITIONS / MOS_CASE),
         "--candidate", f"{PDF / 'si2302cds.pdf'}::{SI}::C10488",
         "--candidate", f"{PDF / 'dmg2302u.pdf'}::{DMG}",
         "--out-json", str(files[0]), "--out-md", str(files[1]), "--out-html", str(files[2])],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=90,
        env={**os.environ, "PYTHONIOENCODING": "utf-8", "COLUMNS": "160"},
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    for label in ("逐位号推荐", "位号矩阵", "KEEP_ORIGINAL", "Q1", DMG, SI):
        assert label in proc.stdout
    report = json.loads(files[0].read_text(encoding="utf-8"))
    assert [row["lcsc"] for row in report["ranking"]] == [None, "C10488"]
    assert files[1].read_text(encoding="utf-8") == render_compare_markdown(report)
    assert files[2].read_text(encoding="utf-8") == render_compare_html(report)


def test_agent_compare_is_compact_and_does_not_authorize_an_eco():
    name = "compare_candidate_substitutes"
    assert any(tool["function"]["name"] == name for tool in TOOL_DEFINITIONS)
    session = SpecGuardToolSession()
    data = session.dispatch(name, {
        "category": "mosfet", "orig_pdf": str(PDF / "ao3400a.pdf"), "orig_part": "AO3400A",
        "conditions": conditions(MOS_CASE), "project_dir": str(ROOT / "cases" / "Case2_Dual_MOSFET_LoadSwitch_Board"),
        "candidates": [{"pdf_path": str(PDF / "si2302cds.pdf"), "part_number": SI, "lcsc": "C10488"}],
    })
    assert data["ok"] and data["board_strategy"] == "MANUAL_REVIEW_REQUIRED"
    row, = data["ranking"]
    assert row["part_number"] == SI and row["per_refdes"]["Q2"]["bottlenecks"] == ["pinout_package", "vds_max"]
    assert "checks" not in row["per_refdes"]["Q1"]
    assert session.structured_verdicts == {} and session.last_signoff_results == []
    assert not session.dispatch("execute_sandbox_eco", {})["ok"]


@contextmanager
def workbench(root):
    with create_workbench_server(root, port=0) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False, timeout=90) as client:
                yield client
        finally:
            server.shutdown()
            thread.join()


def test_web_preset_and_custom_compare_yield_selectable_signoff_inputs():
    with workbench(ROOT) as client:
        preset = client.post("/api/compare", json={"preset": "case1"})
        assert preset.status_code == 200, preset.text
        data = preset.json()
        assert data["board_strategy"] == "SELECTIVE_BOM_SPLIT"
        assert [row["part_number"] for row in data["ranking"]] == [TLV, AP, ME, RT, TPS]
        assert "跨厂商候选一键比选" in client.get("/").text
        candidate = data["ranking"][1]
        assert candidate["pdf_path"] == "datasheets/ap2112.pdf"
        signed = client.post("/api/signoff", json={"preset": "case1", "cand_pdf": candidate["pdf_path"],
                                                  "cand_part": candidate["part_number"]})
        assert signed.status_code == 200
        assert all(row["status"] == "MANUAL_REVIEW" for row in signed.json()["results"])
        custom = client.post("/api/compare", json={
            "category": "mosfet", "orig_pdf": "datasheets/ao3400a.pdf", "orig_part": "AO3400A",
            "conditions": conditions(MOS_CASE)[:1],
            "candidates": [{"pdf_path": "datasheets/dmg2302u.pdf", "part_number": DMG}],
        })
        assert custom.status_code == 200, custom.text
        assert custom.json()["bom_plan"] == {"AO3400A": ["Q1"]}


def test_web_compare_enforces_path_origin_and_project_boundaries():
    with workbench(ROOT) as client:
        for override in ({"orig_pdf": "../test.pdf"}, {"conditions": "../conditions.json"},
                         {"project_dir": "../project"}, {"datasheets_dir": "cases"},
                         {"candidates": [["datasheets/../outside.pdf", ORIG, None]]},
                         {"candidates": [{"pdf_path": str(PDF / "tlv755p.pdf"), "part_number": TLV}]}):
            assert client.post("/api/compare", json={"preset": "case1", **override}).status_code == 403
        assert client.post("/api/compare", json={"preset": "case1"},
                           headers={"Origin": "https://elsewhere.invalid"}).status_code == 403
        assert client.post("/api/compare", json={"preset": "case1", "candidates": []}).status_code == 400
        assert client.post("/api/compare", json={"preset": "case1", "conditions": [{"refdes": "UNKNOWN"}]}).status_code == 400


def test_default_catalog_also_checks_file_links(tmp_path):
    directory = tmp_path / "datasheets"
    directory.mkdir()
    shutil.copyfile(PDF / "tps7a20.pdf", directory / "tps7a20.pdf")
    try:
        (directory / "tlv755p.pdf").symlink_to(PDF / "tlv755p.pdf")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"File links unavailable: {exc}")
    with workbench(tmp_path) as client:
        response = client.post("/api/compare", json={"orig_pdf": "datasheets/tps7a20.pdf", "orig_part": ORIG,
                                                     "conditions": conditions(LDO_CASE)})
    assert response.status_code == 403
