"""Offline radar, engineer evidence and procurement outputs through their public entry points."""
import codecs
import csv
import io
import json
from pathlib import Path

import pytest

from specguard_eda import cli, web_workbench
from specguard_eda.datasheet_evidence import extract_datasheet
from specguard_eda.eprj3_parser import load_board_snapshot, scan_board_substitution_risks
from specguard_eda.manual_evidence import apply_manual_overrides
from specguard_eda.models import EcoAuditReport, OperatingCondition, MosfetOperatingCondition
from specguard_eda.multi_category_signoff import evaluate_mosfet_substitution
from specguard_eda.part_catalog import LIBRARY_IDS, resolve_candidate_lcsc
from specguard_eda.pdf_grounding import extract_mosfet_datasheet
from specguard_eda.reporting import render_lcsc_bom_csv
from specguard_eda.signoff_engine import evaluate_ldo_substitution


ROOT = Path(__file__).resolve().parents[1]
LDO = ROOT / "cases/Case1_Industrial_DualLDO_Board"
MOS = ROOT / "cases/Case2_Dual_MOSFET_LoadSwitch_Board"
HELD = ROOT / "cases/Case3_HeldOut_Domestic_LDO_Board"


@pytest.mark.parametrize(("project", "count", "part", "volts"), [
    (LDO, 16, "TPS7A2033PDBVR", {"U3": 5.25, "U7": 5.8}),
    (MOS, 12, "AO3400A", {"Q1": 12, "Q2": 24}),
])
def test_scan_json_and_rich_cover_entire_selected_board(project, count, part, volts, capsys, monkeypatch):
    monkeypatch.setattr(cli, "extract_datasheet", lambda *a: pytest.fail("scan opened a PDF"))
    snapshot = load_board_snapshot(project)
    assert cli.main(["scan", str(project), "--board", snapshot.pcb_uuid, "--json"]) == 0
    radar = json.loads(capsys.readouterr().out)
    assert radar == scan_board_substitution_risks(snapshot)
    assert radar["total_components"] == count and radar["total_bom_groups"] == len(snapshot.bom_groups)
    groups = radar["groups"]
    assert [g["risk"] for g in groups[:radar["high_risk_groups"]]] == ["SPLIT_RAIL_HIGH_RISK"] * radar["high_risk_groups"]
    group = next(g for g in groups if g["part"].startswith(part))
    assert group["risk"] == "SPLIT_RAIL_HIGH_RISK" and group["action"]
    assert {p["refdes"]: p["inferred_voltage_v"] for p in group["placements"]} == volts
    assert all(p["supply_net"] and p["output_net"] and p["voltage_net"] == p["supply_net"] for p in group["placements"])
    assert all(p["refdes"] in p["action"] for p in group["placements"])
    assert {p["refdes"] for g in groups for p in g["placements"]} == snapshot.components.keys()
    assert cli.main(["scan", str(project)]) == 0
    assert "全板换料风险雷达" in capsys.readouterr().out


def test_radar_named_signals_and_singletons_never_invent_a_voltage():
    radar = scan_board_substitution_risks(load_board_snapshot(MOS))
    group = next(g for g in radar["groups"] if set(p["refdes"] for p in g["placements"]) == {"R2", "R4"})
    assert group["risk"] == "PASSIVE_REVIEW" and all(p["inferred_voltage_v"] is None for p in group["placements"])
    singles = scan_board_substitution_risks(load_board_snapshot(HELD))
    assert next(g for g in singles["groups"] if g["part"].startswith("ME6211"))["risk"] == "SINGLE_INSTANCE_LOW_RISK"
    assert radar["high_risk_groups"] == 1 and singles["high_risk_groups"] == 0


def test_ui_cli_forwards_every_authorized_project(monkeypatch):
    called = {}
    monkeypatch.setattr(web_workbench, "serve_workbench", lambda **kwargs: called.update(kwargs))
    assert cli.main(["ui", "--repo-root", str(ROOT), "--project", str(LDO), "--project", str(MOS)]) == 0
    assert called["extra_projects"] == [str(LDO), str(MOS)]
    subcommands = cli.build_parser()._subparsers._group_actions[0].choices
    assert len(subcommands) == 18 and {"scan", "generic-signoff", "envelope", "branch-solve", "kit-optimize", "mcp"} <= set(subcommands)


@pytest.mark.parametrize("part,code", [("TLV75533PDBVR", "C404027"), ("Si2302CDS-T1-GE3", "C10488"),
                                     ("ME6211C33M5G-N", "C82942"), ("TPS7A2033PDBVR", "C2862740"), ("AO3400A", "C20917")])
def test_known_catalog_mappings(part, code):
    assert LIBRARY_IDS[part.upper()] == resolve_candidate_lcsc(part) == resolve_candidate_lcsc(part.lower(), code) == code
    with pytest.raises(ValueError):
        resolve_candidate_lcsc(part, "C999999")


@pytest.mark.parametrize("field,value,check", [("tj_min", -40, "datasheet_evidence"), ("tj_max", 125, "thermal_tj"),
                                              ("cout_min_uf", 1, "cout_stability")])
def test_numeric_attestations_fill_real_signoff_gaps_and_retain_numeric_limits(field, value, check):
    orig = extract_datasheet(ROOT / "datasheets/tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(ROOT / "datasheets/tlv755p.pdf", "TLV75533PDBVR")
    cand.params.pop(field)
    cand.missing_fields.append(field)
    row = json.loads((ROOT / "cases/conditions/case1_u3_pass.json").read_bytes())["conditions"][0]
    cond = OperatingCondition(**{**row, "ambient_temp_max_c": 20})
    assert evaluate_ldo_substitution(orig, cand, cond).status.value == "MANUAL_REVIEW"
    _, updated, audit = apply_manual_overrides(orig, cand, "ldo", [
        {"target": "candidate", "field": field, "value": value, "reviewer": "EE-QA",
         "note": "QA record 12, guaranteed operating bound"}])
    assert field not in cand.params and field in cand.missing_fields
    result = evaluate_ldo_substitution(orig, updated, cond)
    assert result.status.value == "PASS" and f"candidate.{field}" in audit[0]
    item = next(c for c in result.checks if c.check_id == check)
    assert any(e.table_or_clause == "[MANUAL_OVERRIDE]" and e.page == 0 for e in item.evidence)
    bad = cond.model_copy(update={"vin_max_v": 5.8})
    assert evaluate_ldo_substitution(orig, updated, bad).status.value == "REJECT"


def test_attested_resistance_needs_a_matching_gate_voltage_and_cannot_certify_higher_voltage_tier():
    orig = extract_mosfet_datasheet(ROOT / "datasheets/ao3400a.pdf", "AO3400A")
    cand = extract_mosfet_datasheet(ROOT / "datasheets/si2302cds.pdf", "Si2302CDS-T1-GE3")
    cand.rds_on_tiers.clear()
    cand.missing_fields.append("rds_on_tiers")
    row = json.loads((ROOT / "cases/conditions/case5_dual_mosfet_q1_q2.json").read_bytes())["conditions"][0]
    cond = MosfetOperatingCondition(**row)
    def power_at(test_gate):
        _, updated, _ = apply_manual_overrides(orig, cand, "mosfet", [
            {"target": "candidate", "field": "rds_on_max_mohm", "value": {"vgs_test_v": test_gate, "rds_on_max_mohm": 75},
             "reviewer": "EE-QA", "note": "verified maximum at the stated gate bias"}])
        return next(c for c in evaluate_mosfet_substitution(orig, updated, cond).checks if c.check_id == "rds_on_power")
    assert power_at(4.5).status.value == "MANUAL_REVIEW"
    power = power_at(2.5)
    assert power.margin == 0.602 and power.selected_rds_on_tier.table_or_clause == "[MANUAL_OVERRIDE]"


@pytest.mark.parametrize("project,total", [(LDO, 16), (MOS, 12), (HELD, 6)])
def test_original_bom_keeps_every_group_and_designator(project, total):
    snapshot = load_board_snapshot(project)
    data = render_lcsc_bom_csv(snapshot)
    assert data.startswith("\ufeff")
    rows = list(csv.DictReader(io.StringIO(data.lstrip("\ufeff"))))
    assert len(rows) == len(snapshot.bom_groups)
    assert all(row["ECO_Action"] == "UNCHANGED" for row in rows)
    assert sorted(r for row in rows for r in row["Designator"].split(",")) == sorted(snapshot.components)
    assert total == sum(int(row["Quantity"]) for row in rows)


def test_measured_eco_and_roll_back_override_an_earlier_plan():
    report = EcoAuditReport.model_validate_json((ROOT / "reports/showcase/case1_dual_ldo_eco/eco_audit_report.json").read_bytes())
    snapshot = load_board_snapshot(LDO)
    def rows():
        return list(csv.DictReader(io.StringIO(render_lcsc_bom_csv(snapshot, eco_report=report)[1:])))
    replaced, = [row for row in rows() if row["ECO_Action"] == "REPLACED"]
    assert (replaced["Designator"], replaced["LCSC Part"]) == ("U3", "C404027")
    assert "ECO 已执行" in replaced["Notes"]
    assert "历史记录未声明热学范围" in replaced["Notes"]
    report.rolled_back, report.success = True, False
    assert all(row["ECO_Action"] != "REPLACED" for row in rows())
    assert any(r["Designator"] == "U3,U7" and r["LCSC Part"] == "C2862740" for r in rows())


@pytest.mark.parametrize("command,case,project,total,rc", [
    ("signoff", "case1", LDO, 16, 2), ("eco", "case1", LDO, 16, 0),
    ("mosfet-signoff", "case2", MOS, 12, 2), ("mosfet-eco", "case2", MOS, 12, 0),
])
def test_bom_via_four_cli_commands(tmp_path, command, case, project, total, rc):
    preset = web_workbench._PRESETS[case]
    dest = tmp_path / command / "工程配单.csv"
    args = [command, "--project", str(project), "--orig-pdf", str(ROOT / preset["orig_pdf"]), "--orig-part", preset["orig_part"],
            "--cand-pdf", str(ROOT / preset["cand_pdf"]), "--cand-part", preset["cand_part"],
            "--conditions", str(ROOT / preset["conditions"]), "--out-bom-csv", str(dest)]
    if command.endswith("eco"):
        args += ["--candidate-lcsc", LIBRARY_IDS[preset["cand_part"].upper()], "--sandbox-root", str(tmp_path / "sandboxes"), "--dry-run"]
    assert cli.main(args) == rc
    assert dest.read_bytes().startswith(codecs.BOM_UTF8) and b"\r\r\n" not in dest.read_bytes()
    with dest.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert sum(int(r["Quantity"]) for r in rows) == total
    assert {r["Designator"] for r in rows if r["ECO_Action"] == "REPLACED"} == ({"U3"} if case == "case1" else set())
