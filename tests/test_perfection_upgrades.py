"""Regression & security suite covering the 7 perfection upgrades."""
from __future__ import annotations

import csv
import io
import json
import shutil
import tempfile
import threading
from pathlib import Path

import httpx
import pymupdf
import pytest

from specguard_eda import cli, eco_transaction, web_workbench as web
from specguard_eda.compare_engine import compare_candidates, render_compare_html, render_compare_markdown
from specguard_eda.datasheet_evidence import extract_datasheet, load_evidence_json
from specguard_eda.eprj3_parser import _parse_voltage_from_net, load_board_snapshot, scan_board_substitution_risks
from specguard_eda.manual_evidence import apply_manual_overrides, assert_manual_overrides_did_not_clear_reject, normalize_manual_overrides
from specguard_eda.models import MosfetOperatingCondition, OperatingCondition, RdsOnTemperatureLimit, RefdesSignOffResult, SignOffStatus
from specguard_eda.multi_category_signoff import evaluate_mosfet_substitution
from specguard_eda.part_catalog import LIBRARY_IDS, is_verified_catalog_lcsc, resolve_candidate_lcsc
from specguard_eda.pdf_grounding import extract_mosfet_datasheet, search_pdf_evidence
from specguard_eda.reporting import render_lcsc_bom_csv
from specguard_eda.signoff_engine import evaluate_ldo_substitution
from specguard_eda.supply_intel import load_pricing_catalog, lookup_quote, parse_pricing_payload

ROOT = Path(__file__).resolve().parents[1]
LDO_BOARD = ROOT / "cases/Case1_Industrial_DualLDO_Board"
MOS_BOARD = ROOT / "cases/Case2_Dual_MOSFET_LoadSwitch_Board"
HELD_BOARD = ROOT / "cases/Case3_HeldOut_Domestic_LDO_Board"
EXT_LDO = ROOT / "tests/fixtures/ldo_fallback"
PRICING_SNAPSHOT = ROOT / "cases/pricing/sample_lcsc_quotes.json"


# The following are small, original layout fixtures. They are not vendor claims.
def _pdf(tmp_path, lines, tables=(), filename="layout.pdf"):
    path = tmp_path / filename
    with pymupdf.open() as doc:
        page = doc.new_page(width=760, height=1000)
        # Use the font embedded in PyMuPDF so theta/psi survive text extraction offline.
        font = pymupdf.Font("cjk" if any("①" in ln for ln in lines) else "helv")
        page.insert_font(fontname="fixture", fontbuffer=font.buffer)
        for i, line in enumerate(lines):
            page.insert_text((30, 30+i*16), line, fontname="fixture", fontsize=10)
        y = 58 + len(lines)*16
        for title, rows in tables:
            page.insert_text((30, y), title, fontsize=9)
            y += 10
            for row in rows:
                x = 30
                for value, width in zip(row, (156, 196, 62, 62, 62, 70)):
                    page.draw_rect((x, y, x+width, y+20))
                    if value:
                        page.insert_text((x+3, y+14), value, fontsize=8)
                    x += width
                y += 20
            y += 26
        doc.save(path, garbage=4, deflate=True)
    return path


_COLUMNS = ("Parameter", "Conditions", "Min", "Typ", "Max", "Unit")


def _ldo(tmp_path, extra=(), *, part="ZX9100-3.3", order="ZX9100-3.3", tables=()):
    lines = ["ZX9100  Rev. A", "Manufacturer: Layout Lab", "Features", *extra,
             "Ordering Information", "Orderable Part   Output Voltage   Package", f"{order}  3.3 V  SOT-23-5"]
    return extract_datasheet(_pdf(tmp_path, lines, tables), part)


@pytest.mark.parametrize("family,part,identity,package,current,abs_v,lo,hi,pins", [
    ("AP2210", "AP2210K-3.3TRG1", "Diodes Incorporated DS37517 Rev. 4 - 2", "SOT-23-5", 300, 15, 2.5, 13.2,
     ["VIN", "GND", "EN", "BYP/ADJ", "VOUT"]),
    ("XC6206", "XC6206P332MR", "Torex ETR0305_007", "SOT-23", 200, 7, 1.8, 6, ["VSS", "VOUT", "VIN"]),
    ("LM1117", "LM1117IMPX-3.3", "Texas Instruments SNOS412Q", "SOT-223", 800, 20, 1.5, 15,
     ["GND", "VOUT", "VIN"]),
    ("AMS1117", "AMS1117-3.3", "SLKOR Rev. A", "SOT-223", 800, 18, 2.5, 12, ["GND", "VOUT", "VIN"]),
])
def test_synthetic_vendor_layouts(tmp_path, family, part, identity, package, current, abs_v, lo, hi, pins):
    lines = [family, identity, "Features", f"Continuous output current: {current} mA.",
             "Ordering Information", "Orderable Part   Output Voltage   Package", f"{part}  3.3 V  {package}",
             f"RJA {package} 200 °C/W"]
    tables = [
        ("Pin Descriptions", [(package, "Pin Name"), *[(str(i), name) for i, name in enumerate(pins, 1)]]),
        ("Absolute Maximum Ratings", [("Parameter", "Conditions", "Rating", "Unit"),
                                      ("VIN", "", f"-0.3 ~ {abs_v}", "V")]),
        ("Recommended Operating Conditions", [_COLUMNS, ("VIN", "", str(lo), "", str(hi), "V"),
                                              ("TJ", "", "-40", "", "125", "°C")]),
        ("Electrical Characteristics TJ=25°C", [_COLUMNS, ("VDO", "IOUT=200 mA", "", "0.2", "0.5", "V"),
                                                 ("VIH", "", "2.0", "", "", "V"), ("VIL", "", "", "", "0.18", "V")]),
    ]
    sheet = extract_datasheet(_pdf(tmp_path, lines, tables), part)
    assert sheet.manufacturer and sheet.doc_revision and "part_number" not in sheet.missing_fields
    assert sheet.package == package and sheet.pinout == {str(i): v for i, v in enumerate(pins, 1)}
    expected = {"vin_abs_max": abs_v, "vin_rec_min": lo, "vin_rec_max": hi, "vout_nom": 3.3,
                "iout_max": current, "tj_min": -40, "tj_max": 125, "rtheta_ja": 200, "dropout_v": .5,
                "ven_ih_min": 2, "ven_il_max": .18}
    assert {k: sheet.params[k].value for k in expected} == expected


@pytest.mark.parametrize("qualifier", ["peak", "pulse", "pulsed", "typical", "typ.", "typ", "absolute maximum",
                                        "abs max", "current limit", "short-circuit", "foldback", "shutdown", "quiescent"])
def test_current_exclusions_preserve_full_context(tmp_path, qualifier):
    s = _ldo(tmp_path, [f"Continuous output current: 800 mA ({qualifier})."])
    assert "iout_max" not in s.params and "iout_max" in s.missing_fields


def test_current_wrapping_sections_and_table_qualifiers(tmp_path):
    s = _ldo(tmp_path, ["Continuous output current: 800 mA", "pulsed for 5 ms."])
    assert "iout_max" not in s.params
    s = _ldo(tmp_path, ["Absolute Maximum Ratings", "Continuous output current: 800 mA."],
             tables=[("Electrical Characteristics", [_COLUMNS, ("Maximum Output Current", "", "", "800", "", "mA")]),
                     ("Recommended Operating Conditions", [_COLUMNS, ("IOUT", "peak", "", "", "800", "mA")])])
    assert "iout_max" not in s.params
    text = "Continuous output current: 0.3 A under rated conditions."
    p = _ldo(tmp_path, [text]).params["iout_max"]
    assert p.value == 300 and p.evidence.quote == text and p.evidence.section == "Features"


@pytest.mark.parametrize("line", ["Thermal resistance SOT-23-5 85 °C/W", "Junction-to-case SOT-23-5 85 °C/W",
                                   "RθJC SOT-23-5 85 °C/W", "RJA SOT-23-5 85 220 °C/W",
                                   "RJA SOT-23-5 85 °C/W SOT-23-3 220 °C/W", "RJA SOT-23-3 85 °C/W",
                                   "RJA case SOT-23-5 85 °C/W", "RJA board SOT-23-5 85 °C/W",
                                   "RJA θJB SOT-23-5 85 °C/W", "RJA ΨJT SOT-23-5 85 °C/W",
                                   "RJA ΨJB SOT-23-5 85 °C/W", "RJA junction-to-board SOT-23-5 85 °C/W"])
def test_ambiguous_or_non_ambient_thermal_metrics_are_not_rja(tmp_path, line):
    assert "rtheta_ja" not in _ldo(tmp_path, [line]).params


@pytest.mark.parametrize("metric", ["RJA", "junction-to-ambient", "RθJA", "θJA"])
def test_single_ambient_metric(tmp_path, metric):
    assert _ldo(tmp_path, [f"{metric} SOT-23-5 220 °C/W"]).params["rtheta_ja"].value == 220


@pytest.mark.parametrize("family,part,listed", [
    ("XC6206", "XC6206P992MR", "XC6206P332MR"),
    ("AP2210", "AP2210K-3.3XYZ", "AP2210K-3.3TRG1"),
    ("AP2210", "AP2210N-2.5TRG1", "AP2210K-2.5TRG1"),
    ("LM1117", "LM1117-1.2", "LM1117IMPX-3.3"),
    ("ZX9100", "ZX9100-3.3XYZ", "ZX9100-3.3"),
    ("ZX9100", "ZX9100-3.3", "ZX9100-3.3XYZ"),
])
def test_series_or_title_cannot_prove_orderability(tmp_path, family, part, listed):
    pdf = _pdf(tmp_path, [f"{part} Rev. A", family, "Output Voltage 1.2 V to 5.0 V", "Accuracy 2 +2%",
                          "Features", "Continuous output current: 300 mA.", "Ordering Information",
                          "Orderable Part  Output Voltage  Package", f"{listed}   3.3 V   SOT-23-5"])
    s = extract_datasheet(pdf, part)
    assert "part_number" in s.missing_fields
    assert evaluate_ldo_substitution(s, s, OperatingCondition(refdes="U1")).status != SignOffStatus.PASS


@pytest.mark.parametrize("temperature,covered", [("TJ=25°C", False), ("TA=25°C", False),
                                                 ("-40°C <= TJ <= 125°C", True)])
def test_grade_and_temperature_inherited_once(tmp_path, temperature, covered):
    tables = [("Recommended Operating Conditions", [_COLUMNS, ("TJ", "", "-40", "", "125", "°C")]),
              ("ZX9100K-1.8 Electrical Characteristics", [_COLUMNS, ("VDO", "IOUT=500 mA", "", "", "0.05", "V")]),
              (f"ZX9100-3.3 Electrical Characteristics {temperature}",
               [_COLUMNS, ("VDO", "IOUT=300 mA", "", "", "0.5", "V")])]
    s = _ldo(tmp_path, tables=tables)
    p = s.params["dropout_v"]
    assert p.value == .5 and temperature in p.condition
    cond = OperatingCondition(refdes="U1", vin_min_v=4.8, iout_max_ma=200, vout_expected_v=3.3, ambient_temp_max_c=85)
    check = next(c for c in evaluate_ldo_substitution(s, s, cond, require_thermal_check=True).checks if c.check_id == "dropout")
    assert check.status == (SignOffStatus.PASS if covered else SignOffStatus.MANUAL_REVIEW)


# ---------------------------------------------------------------------------
# Item 2: Full-Board Risk Radar Denoising & Net Voltage Parsing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("net", "expected"), [
    ("+3.3V", 3.3), ("3.3V", 3.3), ("+5V", 5.0), ("+12V", 12.0), ("+24V", 24.0),
    ("VCC3V3", 3.3), ("P5V0", 5.0), ("VIN_5V25_A", 5.25), ("VDD_3V3_B", 3.3),
    ("GND", None), ("VSS", None), ("VSS_3V3", None), ("-5V", None), ("PWM_A", None), ("SIG_NET", None),
])
def test_voltage_net_parser_covers_common_rails_and_rejects_ground_or_negative(net, expected):
    assert _parse_voltage_from_net(net) == expected


def test_risk_radar_denoises_passives_and_keeps_active_ic_prefixes():
    r1 = scan_board_substitution_risks(load_board_snapshot(LDO_BOARD))
    assert r1["high_risk_groups"] == 1 and r1["active_groups"] == 1 and r1["passive_groups"] == 6
    assert r1["groups"][0]["risk"] == "SPLIT_RAIL_HIGH_RISK"
    assert [p["refdes"] for p in r1["groups"][0]["placements"]] == ["U3", "U7"]

    r2 = scan_board_substitution_risks(load_board_snapshot(MOS_BOARD))
    assert r2["high_risk_groups"] == 1 and r2["active_groups"] == 1

    r3 = scan_board_substitution_risks(load_board_snapshot(HELD_BOARD))
    assert r3["high_risk_groups"] == 0 and r3["active_groups"] == 1

    # Active ICs starting with R/L/D (REG1, LDO1, DRV1) must NOT be misclassified as passives!
    snap = load_board_snapshot(LDO_BOARD)
    reg1 = snap.components["U3"].model_copy(update={"refdes": "REG1", "pin_nets": {"1": "VCC3V3", "2": "GND", "5": "OUT_A"}})
    reg2 = snap.components["U7"].model_copy(update={"refdes": "REG2", "pin_nets": {"1": "+3.3V", "2": "GND", "5": "OUT_B"}})
    snap.components["REG1"], snap.components["REG2"] = reg1, reg2
    snap.bom_groups["SYNTH_REG"] = ["REG1", "REG2"]
    synth = scan_board_substitution_risks(snap)
    grp = next(g for g in synth["groups"] if g["part"] == "SYNTH_REG")
    # Same inferred voltage (3.3V vs 3.3V) -> SAME_VOLTAGE_MULTI_RAIL (not PASSIVE_REVIEW, not SPLIT_RAIL_HIGH_RISK!)
    assert grp["risk"] == "SAME_VOLTAGE_MULTI_RAIL"


# ---------------------------------------------------------------------------
# Item 3: Generic IC CLI + Web Endpoints (/api/generic-signoff, /api/pdf-search)
# ---------------------------------------------------------------------------

def test_generic_signoff_cli_and_si_unit_conversion(tmp_path):
    preset = web._generic_presets()[1]
    orig_p = tmp_path / "orig.json"
    cand_p = tmp_path / "cand.json"
    cond_p = tmp_path / "cond.json"
    out_json = tmp_path / "out.json"
    orig_p.write_text(json.dumps(preset["original_sheet"]), encoding="utf-8")
    cand_p.write_text(json.dumps(preset["candidate_sheet"]), encoding="utf-8")
    cond_p.write_text(json.dumps(preset["condition"]), encoding="utf-8")
    rc = cli.main(["generic-signoff", "--orig-json", str(orig_p), "--cand-json", str(cand_p),
                   "--conditions", str(cond_p), "--out-json", str(out_json)])
    assert rc == 0
    results = json.loads(out_json.read_text(encoding="utf-8"))
    assert results[0]["status"] == "PASS"
    iout = next(c for c in results[0]["checks"] if c["check_id"] == "iout_max")
    assert iout["unit"] == "A" and iout["margin"] == pytest.approx(0.5)

    # Exceeding recommended current via SI units (3.2A > 3000mA -> -0.2A REJECT)
    bad = json.loads(json.dumps(preset["condition"]))
    bad["constraints"][1]["board_value"] = 3.2
    cond_p.write_text(json.dumps(bad), encoding="utf-8")
    assert cli.main(["generic-signoff", "--orig-json", str(orig_p), "--cand-json", str(cand_p),
                     "--conditions", str(cond_p)]) == 2


# ---------------------------------------------------------------------------
# Item 4: Manual Evidence Anti-Abuse + Compare/CLI Integration
# ---------------------------------------------------------------------------

def test_manual_evidence_anti_abuse_blocks_short_note_missing_reviewer_and_reject_flip():
    orig = extract_mosfet_datasheet(ROOT / "datasheets/ao3400a.pdf", "AO3400A")
    cand = extract_mosfet_datasheet(ROOT / "datasheets/si2302cds.pdf", "Si2302CDS-T1-GE3")

    # Missing reviewer or short note (<6 chars) must raise ValueError.
    with pytest.raises(ValueError, match="reviewer"):
        apply_manual_overrides(orig, cand, "mosfet", [
            {"target": "original", "field": "pinout", "value": {"1": "G", "2": "S", "3": "D"}, "note": "valid long note"}
        ])
    with pytest.raises(ValueError, match="6 个字符"):
        apply_manual_overrides(orig, cand, "mosfet", [
            {"target": "original", "field": "pinout", "value": {"1": "G", "2": "S", "3": "D"}, "reviewer": "EE", "note": "ok"}
        ])

    # Cannot add a higher-VGS rds_on_tier (5.0V -> 5mOhm) to override an existing 4.5V/2.5V PDF tier that REJECTs!
    with pytest.raises(ValueError, match="禁止新增|不能覆盖"):
        apply_manual_overrides(orig, cand, "mosfet", [
            {"target": "candidate", "field": "rds_on_max_mohm", "value": {"vgs_test_v": 5.0, "rds_on_max_mohm": 5.0},
             "reviewer": "Attacker", "note": "attempting to inject lower resistance at 5V"}
        ])

    # Monotonic guard directly blocks any scenario where a pre-existing REJECT disappears.
    cond_fail = MosfetOperatingCondition(
        refdes="Q1", channel="N", vds_max_v=12.0, vgs_drive_max_v=5.0,
        vgs_drive_min_v=4.5, id_max_a=4.0, id_rms_a=4.0, ambient_temp_max_c=25.0,
    )
    base = [evaluate_mosfet_substitution(orig, cand, cond_fail)]
    assert base[0].status == SignOffStatus.REJECT
    fake_pass = [base[0].model_copy(update={"status": SignOffStatus.PASS, "checks": []})]
    with pytest.raises(ValueError, match="禁止消除"):
        assert_manual_overrides_did_not_clear_reject(base, fake_pass)


def test_cli_manual_evidence_and_compare_forwarding(tmp_path):
    manual_file = tmp_path / "manual.json"
    manual_file.write_text(json.dumps([
        {"target": "original", "field": "pinout", "value": {"1": "G", "2": "S", "3": "D"},
         "reviewer": "EE-Lead", "page": 1, "note": "依据 AO3400A Rev 3.1 P.1 顶视图核对脚序"}
    ], ensure_ascii=False), encoding="utf-8")
    out_json = tmp_path / "cmp.json"
    rc = cli.main([
        "compare", "--category", "mosfet",
        "--orig-pdf", str(ROOT / "datasheets/ao3400a.pdf"), "--orig-part", "AO3400A",
        "--conditions", str(ROOT / "cases/conditions/case5_dual_mosfet_q1_q2.json"),
        "--datasheets-dir", str(ROOT / "datasheets"),
        "--manual-evidence", str(manual_file),
        "--pricing", str(PRICING_SNAPSHOT),
        "--out-json", str(out_json),
    ])
    assert rc == 0
    rep = json.loads(out_json.read_text(encoding="utf-8"))
    # With original pinout attested, Si2302CDS Q1 becomes PASS in compare!
    si = next(r for r in rep["ranking"] if r["part_number"] == "Si2302CDS-T1-GE3")
    assert si["per_refdes"]["Q1"]["status"] == "PASS"
    assert si["quote"]["unit_price_cny"] == pytest.approx(0.31)
    assert rep["pricing_meta"]["source"] == "reference_snapshot"


# ---------------------------------------------------------------------------
# Item 5: Supply Intel Snapshot/CSV, BOM Exclusion, SKU Conflict & Thermal Note
# ---------------------------------------------------------------------------

def test_supply_intel_never_overrides_electrical_safety_ranking():
    catalog = load_pricing_catalog(PRICING_SNAPSHOT)
    # Make REJECT candidate RT9193 ultra-cheap (0.01 CNY); TLV75533PDBVR must STILL rank #1!
    catalog["by_part"]["rt9193-33gb"]["unit_price_cny"] = 0.01
    rows = json.loads((ROOT / "cases/conditions/case3_dual_u3_u7.json").read_text(encoding="utf-8"))["conditions"]
    rep = compare_candidates("ldo", ROOT / "datasheets/tps7a20.pdf", "TPS7A2033PDBVR", rows,
                             datasheets_dir=ROOT / "datasheets", pricing_catalog=catalog)
    assert rep["ranking"][0]["part_number"] == "TLV75533PDBVR"
    assert rep["ranking"][0]["quote"]["unit_price_cny"] == pytest.approx(0.92)
    assert "参考单价" in render_compare_markdown(rep)
    assert "参考单价" in render_compare_html(rep)

    csv_cat = parse_pricing_payload("Manufacturer Part,LCSC Part,Unit_Price,Stock\nTLV75533PDBVR,C404027,0.88,50000\n")
    assert csv_cat["by_part"]["tlv75533pdbvr"]["unit_price_cny"] == pytest.approx(0.88)


def test_bom_excludes_dnp_blocks_conflicting_sku_and_tags_unverified_sku_and_thermal():
    # Known external LCSC owner conflict (C6186 belongs to AMS1117-3.3, never AP2112!).
    with pytest.raises(ValueError, match="AMS1117-3.3"):
        resolve_candidate_lcsc("AP2112K-3.3TRG1", "C6186")

    snap = load_board_snapshot(LDO_BOARD)
    snap.components["R1"].add_into_bom = False  # DNP component must be excluded from BOM CSV
    orig = extract_datasheet(ROOT / "datasheets/tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(ROOT / "datasheets/tlv755p.pdf", "TLV75533PDBVR")
    conds = [OperatingCondition(**c) for c in json.loads((ROOT / "cases/conditions/case3_dual_u3_u7.json").read_text(encoding="utf-8"))["conditions"]]
    results = [evaluate_ldo_substitution(orig, cand, c) for c in conds]
    pricing = load_pricing_catalog(PRICING_SNAPSHOT)

    csv_text = render_lcsc_bom_csv(snap, results, pricing_catalog=pricing)
    rows = list(csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff"))))
    all_refs = [r for row in rows for r in row["Designator"].split(",")]
    assert "R1" not in all_refs and len(all_refs) == 15
    u3_row = next(row for row in rows if row["ECO_Action"] == "REPLACED")
    assert "仅电气初筛(结温未核" in u3_row["Notes"]
    assert u3_row["Ref_Unit_Price_CNY"] == "0.92"

    # Unrecognized user SKU for a non-catalog part gets UNVERIFIED_USER_SKU tag.
    cand_unlisted = cand.model_copy(deep=True)
    cand_unlisted.part_number = "CUSTOM-LDO-33"
    res_unlisted = [r.model_copy(update={"candidate_part": "CUSTOM-LDO-33"}) for r in results]
    csv_u = render_lcsc_bom_csv(snap, res_unlisted, candidate_lcsc="C987654", candidate_part="CUSTOM-LDO-33")
    rows_u = list(csv.DictReader(io.StringIO(csv_u.lstrip("\ufeff"))))
    u3_u = next(row for row in rows_u if row["ECO_Action"] == "REPLACED")
    assert "UNVERIFIED_USER_SKU" in u3_u["Notes"]


# ---------------------------------------------------------------------------
# Item 6: Cross-Board ECO Binding, MOSFET High-Temp Warning, Multi-Pkg Guard, Web UX
# ---------------------------------------------------------------------------

def test_cross_board_eco_binding_intercepts_replayed_signoff(tmp_path):
    snap1 = load_board_snapshot(LDO_BOARD)
    orig = extract_datasheet(ROOT / "datasheets/tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(ROOT / "datasheets/tlv755p.pdf", "TLV75533PDBVR")
    cond = OperatingCondition(**json.loads((ROOT / "cases/conditions/case1_u3_pass.json").read_text(encoding="utf-8"))["conditions"][0])
    res = eco_transaction.bind_results_to_snapshot([evaluate_ldo_substitution(orig, cand, cond)], snap1)
    assert res[0].board_uuid and res[0].project_fingerprint

    # Replaying Case1-bound signoff against a modified board copy must be intercepted before sandbox write!
    clone = shutil.copytree(LDO_BOARD, tmp_path / "board_copy")
    # Perturb board_uuid on signoff result to simulate cross-board replay
    replayed = [res[0].model_copy(update={"board_uuid": "other-board-uuid-999"})]
    report = eco_transaction.execute_transactional_eco(
        original_project_dir=clone, signoff_results=replayed,
        candidate_lcsc_or_name="C404027", sandbox_root=tmp_path / "sb", dry_run=True,
    )
    assert report.rolled_back and any("溯源拦截" in e for e in report.errors)
    assert any(m["kind"] == "BOARD_UUID_MISMATCH" for m in report.diffs["provenance_mismatches"])


def test_mosfet_high_temp_25c_rdson_drift_warning_and_multipkg_pdf_guard(tmp_path):
    orig = extract_mosfet_datasheet(ROOT / "datasheets/ao3400a.pdf", "AO3400A")
    cand = extract_mosfet_datasheet(ROOT / "datasheets/si2302cds.pdf", "Si2302CDS-T1-GE3")
    cond70 = MosfetOperatingCondition(
        refdes="Q1", channel="N", vds_max_v=12.0, vgs_drive_max_v=5.0,
        vgs_drive_min_v=2.5, id_max_a=2.05, id_rms_a=2.05, ambient_temp_max_c=70.0,
    )
    res = evaluate_mosfet_substitution(orig, cand, cond70)
    assert any("正温度系数" in w and "70" in w for w in res.warnings)

    # Multi-package same-page MOSFET PDF (TO-92 + SOT-23) must NOT bind TO-92 part to SOT-23-3!
    pdf_path = tmp_path / "multipkg_mosfet.pdf"
    with pymupdf.open() as doc:
        p = doc.new_page()
        p.insert_text((50, 60), "2N7000 / 2N7002 N-Channel MOSFET\nPackages: TO-92 (2N7000) and SOT-23 (2N7002)\nVDS = 60 V")
        doc.save(pdf_path)
    s_to92 = extract_mosfet_datasheet(pdf_path, "2N7000")
    assert s_to92.package is None


def test_web_workbench_new_endpoints_upfront_provenance_and_ux_polish():
    with tempfile.TemporaryDirectory(prefix="specguard-perf-") as d:
        root = Path(d).resolve()
        for folder in ("cases", "datasheets", "reports/showcase"):
            shutil.copytree(ROOT / folder, root / folder)
        with web.create_workbench_server(root, port=0) as server:
            t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            t.start()
            try:
                with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False, timeout=60) as http:
                    # 1. Masthead positioning line + PASS · 仅电气 + Generic IC tab + pricing toggle
                    page = http.get("/").text
                    assert "嘉立创EDA 替代料把关与安全改板工作台" in page
                    assert "PASS · 仅电气" in page and "mode-generic" in page and "pricing-mode" in page
                    assert "上电必烧" not in page

                    # 2. Upfront on-board MPN mismatch blocks green PASS on /api/signoff!
                    mm = http.post("/api/signoff", json={
                        "preset": "case3", "orig_pdf": "datasheets/tps7a20.pdf", "orig_part": "TPS7A2033PDBVR",
                    })
                    assert mm.status_code == 200
                    u1 = mm.json()["results"][0]
                    assert u1["status"] == "REJECT"
                    assert any(c["check_id"] == "board_provenance" and c["status"] == "REJECT" for c in u1["checks"])

                    # 3. POST /api/generic-signoff works on built-in preset + custom override
                    gs = http.post("/api/generic-signoff", json={"preset": "dcdc_buck_si"})
                    assert gs.status_code == 200 and gs.json()["results"][0]["status"] == "PASS"
                    gs2 = http.post("/api/generic-signoff", json={"preset": "dcdc_pin_conflict"})
                    assert gs2.status_code == 200 and gs2.json()["results"][0]["status"] == "REJECT"

                    # 4. POST /api/pdf-search works & enforces 403 path confinement
                    ps = http.post("/api/pdf-search", json={"pdf": "datasheets/tlv755p.pdf", "query_terms": ["Recommended", "VIN"]})
                    assert ps.status_code == 200 and ps.json()["ok"] and ps.json()["returned_pages"]
                    assert http.post("/api/pdf-search", json={"pdf": "../pyproject.toml"}).status_code == 403

                    # 5. POST /api/compare supports pricing_mode=snapshot + manual_overrides
                    cmp = http.post("/api/compare", json={"preset": "case1", "pricing_mode": "snapshot"})
                    assert cmp.status_code == 200
                    body = cmp.json()
                    assert body["pricing_meta"]["source"] == "reference_snapshot"
                    assert body["ranking"][0]["part_number"] == "TLV75533PDBVR"
                    assert body["ranking"][0]["quote"]["unit_price_cny"] == pytest.approx(0.92)
                    assert body["unapplied_manual_overrides"] == []
                    bad_scope = http.post("/api/generic-signoff", json={"preset": "dcdc_buck_si", "conditions": []})
                    assert bad_scope.status_code == 400
                    assert http.post("/api/generic-signoff", json={
                        "preset": "dcdc_buck_si", "cand_pdf": "../pyproject.toml",
                    }).status_code == 403
                    custom = {"preset": "case1", "pricing_mode": "custom",
                              "pricing_payload": "MPN,LCSC Part,Unit_Price,Currency\nTLV75533PDBVR,C404027,0.83,CNY\n"}
                    out = http.post("/api/export-bom-csv", json=custom)
                    assert out.status_code == 200
                    rows = list(csv.DictReader(io.StringIO(out.content.decode("utf-8-sig"))))
                    assert next(r for r in rows if r["Designator"] == "U3")["Ref_Unit_Price_CNY"] == "0.83"
            finally:
                server.shutdown()
                t.join(timeout=10)


def test_dcdc_presets_preserve_real_pin_conflict_and_demo_scope():
    real, demo = web._generic_presets()
    assert list(real["original_sheet"]["pinout"].values()) == "SW EN COMP FB GND FREQ VIN BST".split()
    assert list(real["candidate_sheet"]["pinout"].values()) == "BOOT VIN EN SS VSENSE COMP GND PH".split()
    result = web._generic_signoff(ROOT, {"preset": real["id"]})
    assert result["evidence_origin"] == "demo_preset"
    pin = result["results"][0]["checks"][0]
    assert pin["status"] == "REJECT" and "引脚 1 " in pin["reason"] and "引脚 8 " in pin["reason"]
    result = web._generic_signoff(ROOT, {"preset": demo["id"]})
    assert result["evidence_origin"] == "synthetic_demo"
    assert result["results"][0]["status"] == "PASS"
    assert [c["margin"] for c in result["results"][0]["checks"][-2:]] == [.5, 0]
    demo["condition"]["constraints"][1]["board_value"] = 3.2
    result = web._generic_signoff(ROOT, demo)["results"][0]
    assert result["status"] == "REJECT" and result["checks"][2]["margin"] == -.2


@pytest.mark.parametrize("field,bad", [("name", "stale"), ("part_number", "foreign"), ("quote", "  "),
                                        ("page", 0), ("section", ""), ("datasheet_file", " "), ("doc_revision", "x")])
def test_generic_bad_evidence_is_reviewed(field, bad):
    demo = web._generic_presets()[1]
    p = demo["candidate_sheet"]["params"]["iout_max"]
    (p if field == "name" else p["evidence"])[field] = bad
    result = web._generic_signoff(ROOT, demo)["results"][0]
    assert result["status"] == "MANUAL_REVIEW" and result["checks"][2]["missing_evidence"]


@pytest.mark.parametrize("recommended", [36, 25, None])
def test_absolute_ceiling_has_independent_veto(recommended):
    demo = web._generic_presets()[1]
    con = demo["condition"]["constraints"][0]
    con.update(board_value=31, abs_max_param_key="vin_abs_max")
    params = demo["candidate_sheet"]["params"]
    p = params["vin_rec_max"]
    params["vin_abs_max"] = dict(p, name="vin_abs_max", value=30, max_value=30,
                                 evidence=dict(p["evidence"], section="Absolute Maximum Ratings", quote="Absolute limit 30 V"))
    if recommended is None:
        del params["vin_rec_max"]
    else:
        p.update(value=recommended, max_value=recommended)
        p["evidence"]["quote"] = f"Operating limit {recommended} V"
    result = web._generic_signoff(ROOT, demo)["results"][0]
    check = result["checks"][1]
    assert result["status"] == "REJECT" and check["margin"] == -1 and "绝对最大值" in check["reason"]


@pytest.mark.parametrize("bad", [[], [{"refdes": "  "}], [{"refdes": "U1"}, {"refdes": " u1 "}]])
def test_invalid_generic_conditions_cli_and_web(tmp_path, bad):
    case = web._generic_presets()[1]
    with pytest.raises(ValueError):
        web._generic_signoff(ROOT, {"preset": case["id"], "conditions": bad})
    with pytest.raises(ValueError):
        cli.main(_generic_cli_args(tmp_path, case, bad))


def _generic_cli_args(tmp_path, case, rows):
    args = ["generic-signoff", "--out-json", str(tmp_path / "out.json")]
    for flag, data in (("--orig-json", case["original_sheet"]), ("--cand-json", case["candidate_sheet"]),
                       ("--conditions", rows)):
        path = tmp_path / f"{flag}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        args.extend((flag, str(path)))
    return args


def test_generic_grounding_rejects_unprinted_claims_in_both_interfaces(tmp_path):
    case = web._generic_presets()[1]
    source = tmp_path / "datasheets"
    source.mkdir()
    for role, mpn in [("original_sheet", "SYNTH-A"), ("candidate_sheet", "SYNTH-B")]:
        sheet = case[role]
        sheet["part_number"] = mpn
        for param in sheet["params"].values():
            param["evidence"]["part_number"] = mpn
    pdf = _pdf(source, ["No claims on this page."])
    result = web._generic_signoff(tmp_path, case)
    assert result["evidence_origin"] == "user_json"
    result = web._generic_signoff(tmp_path, dict(case, orig_pdf="datasheets/layout.pdf", cand_pdf="datasheets/layout.pdf"))
    assert result["evidence_origin"] == "pdf_grounded" and result["rejected_claims"]["cand_pdf"]
    assert result["results"][0]["status"] == "MANUAL_REVIEW"
    args = _generic_cli_args(tmp_path, case, [case["condition"]])
    assert cli.main(args + ["--orig-pdf", str(pdf), "--cand-pdf", str(pdf)]) == 2
    r, = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    assert r["evidence_origin"] == "pdf_grounded" and r["status"] == "MANUAL_REVIEW"
    with pytest.raises(ValueError, match="没有位号"):
        cli.main(args + ["--project", str(LDO_BOARD)])
    with pytest.raises(ValueError, match="没有位号"):
        web._generic_signoff(ROOT, dict(case, project=LDO_BOARD.relative_to(ROOT).as_posix()))
    case["condition"]["refdes"] = "U3"
    assert cli.main(_generic_cli_args(tmp_path, case, [case["condition"]]) + ["--project", str(LDO_BOARD)]) == 2
    r, = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    assert r["checks"][0]["check_id"] == "board_provenance" and r["status"] == "REJECT"


@pytest.mark.parametrize("other", ["DPAK", "D2PAK", "SOT-23-5", "SOT-23-6", "SOT-323", "TO-92", "TO-252",
                                   "TO-220", "TO-263", "SOT-223", "SOT-89", "SO-8", "SOIC-8", "DFN", "QFN",
                                   "SC-70", "TSSOP", "SuperSOT"])
def test_mosfet_exact_package_and_part_boundaries(tmp_path, other):
    path = _pdf(tmp_path, ["2N7002 / 2N7002K", f"2N7002 {other}", "2N7002K SOT-23"])
    assert extract_mosfet_datasheet(path, "2N7002").package is None
    assert extract_mosfet_datasheet(path, "2N7002K").package == "SOT-23-3"
    path = _pdf(tmp_path, [f"2N7002 SOT-23 / {other}"])
    assert extract_mosfet_datasheet(path, "2N7002").package is None


@pytest.mark.parametrize("rows,expected", [
    (["2N7002 VGS(th) 1.0 2.1 3.0 V", "2N7002K VGS(th) 1.2 1.9 2.2 V"], 3.0),
    (["2N7002K VGS(th) 1.2 1.9 2.2 V"], None),
    (["2N7002 VGS(th) 1.0 2.1 V"], None),
    (["2N7002 VGS(th) 1.0 2.1 - V"], None),
    (["2N7002 2N7002K VGS(th) 1.0 2.1 3.0 V"], None),
    (["VGS(th) 1.0 2.1 3.0 V"], None),
])
def test_threshold_column_and_model_ownership(tmp_path, rows, expected):
    path = _pdf(tmp_path, ["2N7002 / 2N7002K N-Channel", "Electrical Characteristics", "Parameter MIN TYP MAX Unit", *rows])
    p = extract_mosfet_datasheet(path, "2N7002").params.get("vgs_th_max")
    assert (p.value if p else None) == expected


def test_actual_hot_rdson_is_used_at_70c_and_changes_the_verdict():
    si = extract_mosfet_datasheet(ROOT / "datasheets/si2302cds.pdf", "Si2302CDS")
    condition = MosfetOperatingCondition(refdes="Q1", channel="N", vds_max_v=12, vgs_drive_max_v=5,
                                         vgs_drive_min_v=3.3, id_max_a=2, id_rms_a=2, pd_budget_w=.4)
    room = evaluate_mosfet_substitution(si, si, condition)
    assert room.thermal_evaluated is None and room.signoff_scope == "ambient_25c_only_unverified_high_temp"
    condition.ambient_temp_max_c = 70
    tier = next(t for t in si.rds_on_tiers if t.vgs_test_v == 2.5)
    tier.temperature_limits = [RdsOnTemperatureLimit(tj_c=50, rds_on_max_mohm=90, quote="Synthetic 50 C")]
    fallback = evaluate_mosfet_substitution(si, si, condition)
    assert fallback.status == SignOffStatus.PASS and fallback.checks[-1].pd_est_w == .3
    assert fallback.signoff_scope == "ambient_derated_25c_rdson_unverified" and fallback.warnings
    tier.temperature_limits.append(RdsOnTemperatureLimit(tj_c=125, rds_on_max_mohm=105, quote="Synthetic 125 C"))
    hot = evaluate_mosfet_substitution(si, si, condition)
    power = hot.checks[-1]
    assert hot.status == SignOffStatus.REJECT and hot.signoff_scope == "ambient_and_hot_rdson_verified"
    assert power.pd_est_w == .42 and power.margin == -.02 and "@ TJ=125 °C" in power.formula
    assert power.selected_rds_on_tier.rds_on_max_mohm == 105 and tier.rds_on_max_mohm == 75
    assert not any("正温度系数" in w for w in hot.warnings)


@pytest.mark.parametrize("name", ["GND1_5V", "VSSIO_3V3", "DGND4_12V", "+5V/-12V", "P5V0_-3V3"])
def test_mixed_ground_and_negative_tokens(name):
    assert _parse_voltage_from_net(name) is None


@pytest.mark.parametrize("first,second", [("3V3", "VBAT"), ("5V", "-12V")])
def test_controlled_led_is_active_and_unknown_rail_prevents_same_voltage(first, second):
    snap = load_board_snapshot(LDO_BOARD)
    refs = []
    for i, net in enumerate([first, second], 1):
        ref = f"LED{i}"
        snap.components[ref] = snap.components["U3"].model_copy(update={"refdes": ref,
            "pin_names": {"1": "VIN", "2": "GND", "3": "EN", "4": "OUT"},
            "pin_nets": {"1": net, "2": "GND", "3": "CONTROL", "4": "LIGHT"}})
        refs.append(ref)
    snap.bom_groups["synthetic-driver"] = refs
    item = next(g for g in scan_board_substitution_risks(snap)["groups"] if g["part"] == "synthetic-driver")
    assert item["risk"] == "MULTI_INSTANCE_CHECK_RAIL"


@pytest.mark.parametrize("data", [{"currency": "USD", "quotes": []}, [{"mpn": "X", "currency": "USD"}],
                                  "mpn,unit_price,currency\nX,2.75,USD\n"])
def test_foreign_currency_cannot_leak_into_cny(data):
    with pytest.raises(ValueError, match="CNY"):
        parse_pricing_payload(data)


def test_quote_does_not_grant_identity_or_override_conflicting_code():
    data = parse_pricing_payload([{"mpn": "DMG2302U", "lcsc": "C98765", "unit_price": .12}])
    assert not lookup_quote(data, "DMG2302U", "C98766") and not lookup_quote(data, "OTHER", "C98765")
    assert lookup_quote(data, "DMG2302U", "C98765")["unit_price_cny"] == .12
    rows = json.loads((ROOT / "cases/conditions/case5_dual_mosfet_q1_q2.json").read_text("utf-8"))["conditions"]
    report = compare_candidates("mosfet", ROOT / "datasheets/ao3400a.pdf", "AO3400A", rows,
                                candidates=[(ROOT / "datasheets/dmg2302u.pdf", "DMG2302U", None)], pricing_catalog=data,
                                manual_overrides=[{"target": "candidate", "part_number": "UNLISTED"}])
    row, = report["ranking"]
    assert row["lcsc"] is None and row["quote"]["lcsc"] == "C98765"
    assert report["unapplied_manual_overrides"][0]["reason"]
    assert {q["lcsc"] for q in json.loads(PRICING_SNAPSHOT.read_text("utf-8"))["quotes"] if q["lcsc"]} == set(LIBRARY_IDS.values())
    assert len(LIBRARY_IDS) == 5 and not is_verified_catalog_lcsc("AMS1117-3.3", "C6186")
    assert resolve_candidate_lcsc("AMS1117-3.3", "C6186") == "C6186"


@pytest.mark.parametrize("key,value", [("footprint", "NEW"), ("value", "alternate"), ("add_into_bom", False),
                                        ("pin_names", {"1": "OTHER"}), ("device_name", "alternate")])
def test_snapshot_fingerprint_covers_board_metadata(key, value):
    s = load_board_snapshot(LDO_BOARD)
    before = eco_transaction.snapshot_fingerprint(s)
    setattr(s.components["U3"], key, value)
    assert eco_transaction.snapshot_fingerprint(s) != before


def test_eco_rejects_missing_binding_before_copy(tmp_path):
    s = extract_mosfet_datasheet(ROOT / "datasheets/si2302cds.pdf", "Si2302CDS")
    c = MosfetOperatingCondition(refdes="Q1", channel="N", vds_max_v=12, vgs_drive_max_v=5,
                                  vgs_drive_min_v=3.3, id_max_a=1.2, id_rms_a=1.2)
    unbound = evaluate_mosfet_substitution(s, s, c)
    assert unbound.status == SignOffStatus.PASS
    report = eco_transaction.execute_transactional_eco(MOS_BOARD, [unbound], "C10488", tmp_path, dry_run=True,
                                                        require_bound_snapshot=True)
    assert report.rolled_back and not report.sandbox_project_dir
    assert any(m["kind"] == "UNBOUND_SNAPSHOT" for m in report.diffs["provenance_mismatches"])


@pytest.mark.parametrize("bad", ["2026-12-13", "2026-12-13T10:00:00", "2026-12-13 10:00:00Z",
                                  "2026-12-13T10:00:00+0800", "2026-13-13T10:00:00Z"])
def test_bad_attestation_timestamps(bad):
    with pytest.raises(ValueError):
        normalize_manual_overrides([{"verified_at": bad}])


def test_attestation_roundtrip_and_stable_receipt():
    item = {"target": "original", "field": "pinout", "value": {"1": "G", "2": "S", "3": "D"},
            "reviewer": "EE", "note": "Schematic test signoff"}
    args = web._arguments({"preset": "case2", "manual_overrides": [item]})
    snap, results, _ = web._signoff(ROOT, args)
    assert args["manual_overrides"][0]["verified_at"].endswith("Z")
    evidence = next(e for e in results[0].checks[0].model_dump()["evidence"] if e.get("reviewer"))
    assert evidence["reviewer"] == "EE" and evidence["verified_at"] == args["manual_overrides"][0]["verified_at"]
    again = RefdesSignOffResult.model_validate_json(results[0].model_dump_json())
    assert any(getattr(ev, "reviewer", "") == "EE" for ev in again.checks[0].evidence)
    assert "EngineerAttestation" in RefdesSignOffResult.model_json_schema()["$defs"]
    args["manual_overrides"][0]["verified_at"] = "2026-12-13T10:01:02+08:00"
    _, updated, _ = web._signoff(ROOT, args)
    assert web._bom_context(snap, results, "C10488") == web._bom_context(snap, updated, "C10488")
    args["manual_overrides"][0]["reviewer"] = "Other"
    _, updated, _ = web._signoff(ROOT, args)
    assert web._bom_context(snap, results, "C10488") != web._bom_context(snap, updated, "C10488")


def test_cross_entry_board_gate_and_manual_import_scope(tmp_path):
    case = web._arguments({"preset": "case1", "orig_pdf": "datasheets/tlv755p.pdf", "orig_part": "TLV75533PDBVR"})
    case.update(cand_pdf="datasheets/tps7a20.pdf", cand_part="TPS7A2033PDBVR")
    _, results, _ = web._signoff(ROOT, case)
    assert all(r.status == SignOffStatus.REJECT and r.checks[0].check_id == "board_provenance" for r in results)
    report = web._compare(ROOT, dict(case, candidates=[(case["cand_pdf"], case["cand_part"], None)]))
    assert all("board_provenance" in c["bottlenecks"] for c in report["ranking"][0]["per_refdes"].values())
    assert all(r["action"] != "REPLACE" for r in report["per_refdes_recommendations"].values())
    for command, board, orig, cand, conditions in [
        ("signoff", LDO_BOARD, ("tlv755p", "TLV75533PDBVR"), ("tps7a20", "TPS7A2033PDBVR"), "case3_dual_u3_u7"),
        ("mosfet-signoff", MOS_BOARD, ("si2302cds", "Si2302CDS-T1-GE3"), ("dmg2302u", "DMG2302U"), "case5_dual_mosfet_q1_q2"),
    ]:
        out = tmp_path / f"{command}.json"
        rc = cli.main([command, "--project", str(board), "--orig-part", orig[1], "--cand-part", cand[1],
                       "--orig-pdf", str(ROOT / f"datasheets/{orig[0]}.pdf"), "--cand-pdf", str(ROOT / f"datasheets/{cand[0]}.pdf"),
                       "--conditions", str(ROOT / f"cases/conditions/{conditions}.json"), "--out-json", str(out)])
        assert rc == 2
        assert all(r["status"] == "REJECT" and r["checks"][0]["check_id"] == "board_provenance"
                   for r in json.loads(out.read_text("utf-8")))
    key = web._PAGE.split("function manualStorageKey()", 1)[1].split("function loadStoredOverrides", 1)[0]
    assert all(f"draft.{k}" in key for k in ("project", "category", "orig_part", "cand_part", "orig_pdf", "cand_pdf"))
    validation = web._PAGE.split("async function validateAndStoreOverrides", 1)[1]
    assert validation.index('await api("/api/signoff"') < validation.index("saveStoredOverrides()")
    assert "version!==genericVersion" in web._PAGE and "PASS · 25°C初筛" in web._PAGE
    assert "...signPayload(),...pricingPayload()" in web._PAGE


def test_pdf_search_absent_keyword_is_an_explicit_miss(tmp_path):
    result = search_pdf_evidence(_pdf(tmp_path, ["A synthetic fixture"]), ["no-such-keyword"])
    assert result["no_matches"] and result["pages"] == result["returned_pages"] == []


def test_package_overlay_does_not_erase_identity_gap(tmp_path):
    sheet = _ldo(tmp_path, part="ZX9100-3.3XYZ")
    overlay = tmp_path / "overlay.json"
    param = sheet.params["package_pin_count"].model_dump(mode="json")
    overlay.write_text(json.dumps({"part_number": sheet.part_number, "params": {"package_pin_count": param}}), "utf-8")
    assert "part_number" in load_evidence_json(overlay, base=sheet).missing_fields


def test_order_code_requires_every_printed_segment_and_range(tmp_path):
    path = _pdf(tmp_path, ["XC6206 Torex ETR0305_007", "Ordering Information", "XC6206P ①②③④⑤-⑥",
                           "Output Voltage 12~50 example VOUT: 3.0V", "Accuracy 2 +2% (VOUT >=1.5V)", "MR  SOT-23"])
    good = extract_datasheet(path, "XC6206P332MR")
    assert "part_number" not in good.missing_fields and good.params["vout_nom"].value == 3.3
    assert good.package == "SOT-23"
    for code in ["XC6206P992MR", "XC6206P331MR", "XC6206P332MRXYZ", "XC6206P332PR", "XC6206P332MR-G"]:
        assert "part_number" in extract_datasheet(path, code).missing_fields


def test_only_board_verified_codes_skip_the_bom_warning():
    snapshot = load_board_snapshot(LDO_BOARD)
    result = RefdesSignOffResult(refdes="U3", original_part="TPS7A2033PDBVR", candidate_part="AMS1117-3.3",
                                status=SignOffStatus.PASS, summary="test", condition=OperatingCondition(refdes="U3"))
    data = render_lcsc_bom_csv(snapshot, [result], "C6186")
    row = next(r for r in csv.DictReader(io.StringIO(data[1:])) if r["Designator"] == "U3")
    assert row["LCSC Part"] == "C6186"
    assert "UNVERIFIED_USER_SKU" in row["Notes"] and "历史记录未声明热学范围" in row["Notes"]


def test_recommended_current_must_not_override_an_ambiguous_max_column(tmp_path):
    table = ("Recommended Operating Conditions", [
        ("Parameter", "Conditions", "Min", "Max", "Max", "Unit"),
        ("IOUT", "", "0", "700", "100", "mA")])
    assert "iout_max" not in _ldo(tmp_path, tables=[table]).params


# ---------------------------------------------------------------------------
# Adversarial Audit Closure Tests (10 Surgical Security Loopholes)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("first_k", [True, False])
def test_mosfet_multipart_vds_vgs_order_independent_and_rejects_ambiguous(tmp_path, first_k):
    rows = [
        ("2N7002K Drain-Source Voltage VDSS 60 V", "2N7002K Gate-Source Voltage VGSS ±20 V"),
        ("2N7002 Drain-Source Voltage VDSS 20 V", "2N7002 Gate-Source Voltage VGSS ±12 V"),
    ]
    if not first_k:
        rows.reverse()
    lines = [
        "2N7002 / 2N7002K N-Channel MOSFET Rev. A",
        "SOT-23",
        "1=Gate, 2=Source, 3=Drain",
        "Absolute Maximum Ratings",
        rows[0][0], rows[0][1],
        rows[1][0], rows[1][1],
    ]
    pdf = _pdf(tmp_path, lines, filename=f"multipart_{first_k}.pdf")
    s_base = extract_mosfet_datasheet(pdf, "2N7002")
    s_k = extract_mosfet_datasheet(pdf, "2N7002K")
    assert s_base.params["vds_max"].value == 20.0 and s_base.params["vgs_max"].value == 12.0
    assert s_k.params["vds_max"].value == 60.0 and s_k.params["vgs_max"].value == 20.0
    cond = MosfetOperatingCondition(refdes="Q2", channel="N", vds_max_v=24.0, vgs_drive_max_v=5.0,
                                    vgs_drive_min_v=3.3, id_max_a=0.2, id_rms_a=0.2)
    res = evaluate_mosfet_substitution(s_base, s_base, cond)
    vds_check = next(c for c in res.checks if c.check_id == "vds_max")
    assert res.status == vds_check.status == SignOffStatus.REJECT and vds_check.margin == -4.0

    # Unscoped conflicting multi-part rows or multi-column rows MUST stay missing (never first-match-wins).
    ambig_pdf = _pdf(tmp_path, [
        "2N7002 / 2N7002K N-Channel MOSFET Rev. A",
        "Absolute Maximum Ratings",
        "Drain-Source Voltage VDSS 60 V",
        "Drain-Source Voltage VDSS 20 V",
        "Gate-Source Voltage VGSS ±20 ±12 V",
    ], filename=f"ambig_{first_k}.pdf")
    s_amb = extract_mosfet_datasheet(ambig_pdf, "2N7002")
    assert "vds_max" not in s_amb.params and "vds_max" in s_amb.missing_fields
    assert "vgs_max" not in s_amb.params and "vgs_max" in s_amb.missing_fields


def test_verify_grounded_spec_sheet_rejects_substring_and_unit_mismatch(tmp_path):
    from specguard_eda.models import DeviceSpecSheet, EvidenceRef, SpecParameter, SpecValueType
    from specguard_eda.pdf_grounding import verify_grounded_spec_sheet

    pdf = _pdf(tmp_path, [
        "TESTIC-3000 Rev. A",
        "Output Current 0.3 A",
        "Standby Current 3 mA",
        "Voltage Reference 3 V",
        "Continuous Load 3000 mA",
        "IOUT 1 3 mA",
        "Operating Input Voltage VIN = 1.8-5.5V",
    ], filename="grounding_units.pdf")

    def _p(name, val, unit, quote):
        return SpecParameter(
            name=name, value=val, max_value=val, unit=unit, value_type=SpecValueType.GUARANTEED_MAX,
            evidence=EvidenceRef(part_number="TESTIC-3000", datasheet_file=str(pdf),
                                 doc_revision="Rev. A", section="Operating Conditions", page=1, quote=quote),
        )

    sheet = DeviceSpecSheet(
        part_number="TESTIC-3000", doc_revision="Rev. A", datasheet_file=str(pdf),
        package="SOIC-8", pinout={"1": "VIN"},
        params={
            "bad_sub": _p("bad_sub", 3.0, "A", "Output Current 0.3 A"),
            "bad_unit": _p("bad_unit", 3.0, "A", "Standby Current 3 mA"),
            "bad_dim": _p("bad_dim", 3.0, "A", "Voltage Reference 3 V"),
            "bad_row_unit": _p("bad_row_unit", 3.0, "A", "IOUT 1 3 mA"),
            "good_si": _p("good_si", 3.0, "A", "Continuous Load 3000 mA"),
            "good_range": _p("good_range", 5.5, "V", "Operating Input Voltage VIN = 1.8-5.5V"),
        },
    )
    verified, rejected = verify_grounded_spec_sheet(pdf, sheet)
    assert {r["param"] for r in rejected} == {"bad_sub", "bad_unit", "bad_dim", "bad_row_unit"}
    assert set(verified.params) == {"good_si", "good_range"}


def test_ldo_vin_abs_max_enforced_even_when_vin_rec_max_passes_across_entries(tmp_path):
    orig = extract_datasheet(ROOT / "datasheets/tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(ROOT / "datasheets/tlv755p.pdf", "TLV75533PDBVR")
    # Force contradictory vin_abs_max = 5.0 V while vin_rec_max = 5.5 V, tested at board 5.25 V.
    cand_mod = cand.model_copy(deep=True)
    cand_mod.params["vin_abs_max"] = cand_mod.params["vin_abs_max"].model_copy(update={"value": 5.0, "max_value": 5.0})
    cond = OperatingCondition(refdes="U3", vin_min_v=4.5, vin_max_v=5.25, vout_expected_v=3.3,
                              iout_max_ma=220.0, en_high_min_v=1.8, en_low_max_v=0.15, cout_effective_uf=1.4)

    direct = evaluate_ldo_substitution(orig, cand_mod, cond)
    vin_check = next(c for c in direct.checks if c.check_id == "vin_rec_max")
    assert direct.status == vin_check.status == SignOffStatus.REJECT
    assert vin_check.margin == -0.25 and "超出绝对最大值" in vin_check.reason

    # Verify CLI and compare_candidates also enforce vin_abs_max when supplied via evidence JSON.
    overlay = tmp_path / "tight_abs.json"
    overlay.write_text(json.dumps({
        "part_number": cand_mod.part_number,
        "params": {"vin_abs_max": cand_mod.params["vin_abs_max"].model_dump(mode="json")},
    }), encoding="utf-8")
    out_cli = tmp_path / "cli_abs.json"
    rc = cli.main([
        "signoff", "--project", str(LDO_BOARD),
        "--orig-part", "TPS7A2033PDBVR", "--cand-part", "TLV75533PDBVR",
        "--orig-pdf", str(ROOT / "datasheets/tps7a20.pdf"),
        "--cand-pdf", str(ROOT / "datasheets/tlv755p.pdf"),
        "--cand-evidence", str(overlay),
        "--conditions", str(ROOT / "cases/conditions/case1_u3_pass.json"),
        "--out-json", str(out_cli),
    ])
    assert rc == 2
    cli_rows = json.loads(out_cli.read_text(encoding="utf-8"))
    assert cli_rows[0]["status"] == "REJECT"


@pytest.mark.parametrize("line", [
    "Continuous output current: 800 mA (10 ms only, duty cycle 1%).",
    "Continuous output current: 800 mA (Ipk).",
    "Continuous output current: 800 mA (I_peak).",
    "Continuous output current: 800 mA (absolute-max).",
    "Continuous output current: 800 mA (500 µs surge).",
    "Continuous output current: 800 mA (1% duty).",
])
def test_current_exclusions_block_duration_duty_cycle_ipk_and_hyphenated_abs_max(tmp_path, line):
    s = _ldo(tmp_path, [line])
    assert "iout_max" not in s.params and "iout_max" in s.missing_fields


@pytest.mark.parametrize("status_text", [
    "Do not order", "NRND", "Not recommended for new designs",
    "End of life", "EOL", "Preview only", "Sample only",
])
def test_unorderable_rows_do_not_order_and_nrnd_rejected(tmp_path, status_text):
    s = _ldo(tmp_path, order=f"ZX9100-3.3  ({status_text})")
    assert "part_number" in s.missing_fields
    assert evaluate_ldo_substitution(s, s, OperatingCondition(refdes="U1")).status != SignOffStatus.PASS


def test_table_header_vout_mismatch_and_colon_temperature_syntax(tmp_path):
    tables = [
        ("Recommended Operating Conditions", [_COLUMNS, ("TJ", "", "-40", "", "125", "°C")]),
        ("Electrical Characteristics (VOUT = 1.8 V, TJ: 25 °C)",
         [_COLUMNS, ("VDO", "IOUT=500 mA", "", "", "0.05", "V")]),
        ("Electrical Characteristics (VOUT = 3.3 V, TJ: 25 °C)",
         [_COLUMNS, ("VDO", "IOUT=300 mA", "", "", "0.45", "V")]),
    ]
    s = _ldo(tmp_path, tables=tables)
    assert s.params["dropout_v"].value == 0.45
    assert "TJ: 25 °C" in (s.params["dropout_v"].condition or "")
    cond = OperatingCondition(refdes="U1", vin_min_v=4.8, iout_max_ma=200, vout_expected_v=3.3, ambient_temp_max_c=85)
    check = next(c for c in evaluate_ldo_substitution(s, s, cond, require_thermal_check=True).checks
                 if c.check_id == "dropout")
    assert check.status == SignOffStatus.MANUAL_REVIEW

    # If only the mismatched VOUT = 1.8 V table exists, 3.3 V candidate MUST NOT inherit its dropout.
    only_wrong = _ldo(tmp_path, tables=tables[:2])
    assert "dropout_v" not in only_wrong.params


def test_canonical_manufacturer_uses_word_boundaries():
    assert eco_transaction._canonical_manufacturer("Lattice Semiconductor") == "lattice semiconductor"
    assert eco_transaction._canonical_manufacturer("Active-Semi") == "active-semi"
    assert eco_transaction._canonical_manufacturer("Chaos Electronics") == "chaos electronics"
    assert eco_transaction._canonical_manufacturer("TI") == "texas instruments"
    assert eco_transaction._canonical_manufacturer("TI (Texas Instruments)") == "texas instruments"
    assert eco_transaction._canonical_manufacturer("德州仪器") == "texas instruments"
    assert eco_transaction._canonical_manufacturer("AOS") == "alpha & omega semiconductor"


def test_mosfet_multi_temp_rdson_picks_worst_case_and_warns_if_tj_unproven():
    si = extract_mosfet_datasheet(ROOT / "datasheets/si2302cds.pdf", "Si2302CDS")
    cond = MosfetOperatingCondition(refdes="Q1", channel="N", vds_max_v=12, vgs_drive_max_v=5,
                                    vgs_drive_min_v=3.3, id_max_a=2, id_rms_a=2, pd_budget_w=0.4,
                                    ambient_temp_max_c=70)
    tier = next(t for t in si.rds_on_tiers if t.vgs_test_v == 2.5)

    # Case 1: Both 75 °C (90 mΩ) and 125 °C (105 mΩ) present -> MUST choose conservative 105 mΩ -> REJECT!
    tier.temperature_limits = [
        RdsOnTemperatureLimit(tj_c=75, rds_on_max_mohm=90, quote="Synthetic 75 C 90 mOhm"),
        RdsOnTemperatureLimit(tj_c=125, rds_on_max_mohm=105, quote="Synthetic 125 C 105 mOhm"),
    ]
    res_both = evaluate_mosfet_substitution(si, si, cond)
    power_both = res_both.checks[-1]
    assert res_both.status == SignOffStatus.REJECT
    assert power_both.selected_rds_on_tier.rds_on_max_mohm == 105
    assert power_both.pd_est_w == 0.42 and power_both.margin == -0.02

    # Case 2: Only 75 °C (90 mΩ) present at TA=70 °C -> uses 90 mΩ but MUST NOT declare hot_rdson_verified!
    tier.temperature_limits = [
        RdsOnTemperatureLimit(tj_c=75, rds_on_max_mohm=90, quote="Synthetic 75 C 90 mOhm"),
    ]
    res_mid = evaluate_mosfet_substitution(si, si, cond)
    assert res_mid.signoff_scope == "ambient_derated_hot_tj_unproven"
    assert any("尚未证明实际结温" in w for w in res_mid.warnings)
    assert res_mid.checks[-1].pd_est_w == 0.36


@pytest.mark.parametrize("net", ["GNDA_3V3", "GNDD_5V", "SGND_12V", "AVSS_3V3", "GNDREF_3V3"])
def test_gnda_variants_never_parse_as_positive_rail(net):
    assert _parse_voltage_from_net(net) is None


def test_mixed_split_and_unknown_rail_stays_split_rail_high_risk():
    snap = load_board_snapshot(LDO_BOARD)
    snap.components["U9"] = snap.components["U3"].model_copy(update={
        "refdes": "U9", "pin_nets": {"1": "VBAT", "2": "GND", "3": "EN", "5": "OUT_9"},
    })
    part_key = next(k for k, refs in snap.bom_groups.items() if "U3" in refs and "U7" in refs)
    snap.bom_groups[part_key] = [*snap.bom_groups[part_key], "U9"]
    group = next(g for g in scan_board_substitution_risks(snap)["groups"] if g["part"] == part_key)
    assert group["risk"] == "SPLIT_RAIL_HIGH_RISK"


@pytest.mark.parametrize("price_str", ["$2.75", "€1.50", "£0.90", "USD 2.75", "EUR 1.20", "USD2.75", "2.75USD", "EUR1.50"])
def test_foreign_currency_symbols_rejected_in_price_strings(price_str):
    with pytest.raises(ValueError, match="CNY"):
        parse_pricing_payload([{"mpn": "X", "unit_price": price_str}])
    with pytest.raises(ValueError, match="CNY"):
        parse_pricing_payload(f"mpn,unit_price\nX,{price_str}\n")
    ok = parse_pricing_payload([{"mpn": "X", "unit_price": "¥0.45"}, {"mpn": "Y", "unit_price": "￥1,234.50"}])
    assert ok["by_part"]["x"]["unit_price_cny"] == 0.45
    assert ok["by_part"]["y"]["unit_price_cny"] == 1234.5


# ---------------------------------------------------------------------------
# Round-2 Adversarial Audit Closure Tests (Astra 6.3 Max Exact Repros)
# ---------------------------------------------------------------------------

def test_mosfet_multi_column_voltage_with_attached_v_unit_triggers_conflict(tmp_path):
    # Repro: adding "Si2302CDS VDSS 60 20V" on page 3 of real Si2302CDS PDF MUST NOT flip 24 V to PASS.
    copy_pdf = tmp_path / "si2302_conflict.pdf"
    with pymupdf.open(ROOT / "datasheets/si2302cds.pdf") as doc:
        page = doc.new_page(pno=2, width=612, height=792)
        page.insert_text((36, 60), "Absolute Maximum Ratings", fontsize=11)
        page.insert_text((36, 80), "Si2302CDS VDSS 60 20V", fontsize=11)
        doc.save(copy_pdf)
    sheet = extract_mosfet_datasheet(copy_pdf, "Si2302CDS")
    assert "vds_max" not in sheet.params and "vds_max" in sheet.missing_fields
    cond = MosfetOperatingCondition(refdes="Q2", channel="N", vds_max_v=24.0, vgs_drive_max_v=5.0,
                                    vgs_drive_min_v=3.3, id_max_a=1.2, id_rms_a=1.2)
    assert evaluate_mosfet_substitution(sheet, sheet, cond).status != SignOffStatus.PASS


def test_truncated_quote_cannot_bypass_grounding_on_decimal_or_negative(tmp_path):
    from specguard_eda.models import DeviceSpecSheet, EvidenceRef, SpecParameter, SpecValueType
    from specguard_eda.pdf_grounding import verify_grounded_spec_sheet

    pdf = _pdf(tmp_path, [
        "TRUNC-IC Rev. A",
        "IOUT 0.3 A",
        "Reverse Current -3 A",
        "Max Load 300 mA",
    ], filename="trunc_ground.pdf")
    sheet = DeviceSpecSheet(
        part_number="TRUNC-IC", doc_revision="Rev. A", datasheet_file=str(pdf),
        package="SOIC-8", pinout={"1": "VIN"},
        params={
            "left_trunc": SpecParameter(
                name="left_trunc", value=3.0, max_value=3.0, unit="A", value_type=SpecValueType.GUARANTEED_MAX,
                evidence=EvidenceRef(part_number="TRUNC-IC", datasheet_file=str(pdf),
                                     doc_revision="Rev. A", section="Operating Conditions", page=1, quote="3 A"),
            ),
            "right_unit_trunc": SpecParameter(
                name="right_unit_trunc", value=300.0, max_value=300.0, unit="A", value_type=SpecValueType.GUARANTEED_MAX,
                evidence=EvidenceRef(part_number="TRUNC-IC", datasheet_file=str(pdf),
                                     doc_revision="Rev. A", section="Operating Conditions", page=1, quote="Max Load 300"),
            ),
        },
    )
    verified, rejected = verify_grounded_spec_sheet(pdf, sheet)
    assert not verified.params and {r["param"] for r in rejected} == {"left_trunc", "right_unit_trunc"}


@pytest.mark.parametrize("cond_text", ["10-ms only", "duty=1%", "I(PK)", "10 s only", "t_on <= 10ms"])
def test_timed_or_duty_or_ipk_current_blocked_in_both_text_and_table(tmp_path, cond_text):
    s_text = _ldo(tmp_path, [f"Continuous output current: 500 mA ({cond_text})."])
    assert "iout_max" not in s_text.params
    table = ("Recommended Operating Conditions", [_COLUMNS, ("IOUT", cond_text, "0", "", "500", "mA")])
    s_tbl = _ldo(tmp_path, tables=[table])
    assert "iout_max" not in s_tbl.params


@pytest.mark.parametrize("status_text", ["EOL", "NRND", "Do not order", "Sample-only"])
def test_diodes_catalog_order_table_rejects_unorderable_status(tmp_path, status_text):
    lines = ["ZX9100", "Diodes Incorporated DS99999 Rev. 1 - 1", "Ordering Information"]
    tables = [
        ("Ordering Information", [
            ("Package", "Condition", "Part Number", "Status"),
            ("SOT25", "3.3V", "ZX9100-3.3", status_text),
        ]),
    ]
    sheet = extract_datasheet(_pdf(tmp_path, lines, tables, filename=f"diodes_{status_text}.pdf"), "ZX9100-3.3")
    assert "part_number" in sheet.missing_fields

    # TI PACKAGE OPTION ADDENDUM with hyphenated Sample-only / EOL / NRND must also reject orderability.
    ti_pdf = _pdf(tmp_path, [
        "ZX9100  SBVS111A", "Texas Instruments",
        "PACKAGE OPTION ADDENDUM",
        f"ZX9100-3.3  {status_text}  SOT-23 (DBV) | 5",
    ], filename=f"ti_addendum_{status_text}.pdf")
    assert "part_number" in extract_datasheet(ti_pdf, "ZX9100-3.3").missing_fields


def test_ti_read_tables_blocks_split_line_vout_mismatch_and_inherits_colon_temp(tmp_path):
    lines = [
        "ZX9200  SBVS999A",
        "Texas Instruments",
        "PACKAGE OPTION ADDENDUM",
        "ZX9200-3.3  SOT-23 (DBV) | 5",
        "Ordering Information",
        "Orderable Part   Output Voltage   Package",
        "ZX9200-3.3  3.3 V  SOT-23-5",
    ]
    tables = [
        ("Recommended Operating Conditions", [_COLUMNS, ("TJ", "", "-40", "", "125", "°C")]),
        ("Electrical Characteristics\nVOUT = 1.8 V, TJ: 25 °C",
         [_COLUMNS, ("VDO", "IOUT=500 mA", "", "", "0.05", "V")]),
        ("Electrical Characteristics\nVOUT = 3.3 V, TJ: 25 °C",
         [_COLUMNS, ("VDO", "IOUT=300 mA", "", "", "0.45", "V")]),
    ]
    # Write split-line headings explicitly above each ruled table
    path = tmp_path / "ti_split_heading.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=760, height=1000)
        y = 30
        for ln in lines:
            page.insert_text((30, y), ln, fontsize=10)
            y += 16
        y += 10
        for heading_block, rows in tables:
            for hline in heading_block.splitlines():
                page.insert_text((30, y), hline, fontsize=9)
                y += 12
            for row in rows:
                x = 30
                for value, width in zip(row, (156, 196, 62, 62, 62, 70)):
                    page.draw_rect((x, y, x + width, y + 20))
                    if value:
                        page.insert_text((x + 3, y + 14), value, fontsize=8)
                    x += width
                y += 20
            y += 20
        doc.save(path, garbage=4, deflate=True)
    sheet = extract_datasheet(path, "ZX9200-3.3")
    assert sheet.params["dropout_v"].value == 0.45
    assert "TJ: 25 °C" in (sheet.params["dropout_v"].condition or "")
    cond = OperatingCondition(refdes="U1", vin_min_v=4.8, iout_max_ma=200, vout_expected_v=3.3, ambient_temp_max_c=85)
    check = next(c for c in evaluate_ldo_substitution(sheet, sheet, cond, require_thermal_check=True).checks
                 if c.check_id == "dropout")
    assert check.status == SignOffStatus.MANUAL_REVIEW


@pytest.mark.parametrize("maker", [
    "Active-Semi (non-TI)", "非TI", "Not Texas Instruments", "Non TI Vendor",
    "Not TI (Texas Instruments)", "非TI（德州仪器）",
    "Not made by TI (Texas Instruments)", "非由TI（德州仪器）生产", "Not manufactured by Texas Instruments",
    "Isn't made by TI (Texas Instruments)", "不由TI（德州仪器）生产", "TI did not manufacture this part",
    "TI (Texas Instruments) did not manufacture this part", "TI（德州仪器）未生产此器件", "TI未生产此器件",
])
def test_negated_vendor_names_never_collapse_to_ti(maker):
    assert eco_transaction._canonical_manufacturer(maker) != "texas instruments"


@pytest.mark.parametrize("swap", [False, True])
def test_mosfet_duplicate_vgs_tiers_with_different_hot_limits_are_order_independent_and_25c_honest(swap):
    si = extract_mosfet_datasheet(ROOT / "datasheets/si2302cds.pdf", "Si2302CDS")
    base_25 = next(t for t in si.rds_on_tiers if t.vgs_test_v == 2.5)
    tier_75 = base_25.model_copy(deep=True)
    tier_75.temperature_limits = [RdsOnTemperatureLimit(tj_c=75, rds_on_max_mohm=90, quote="TJ=75C 90 mOhm")]
    tier_125 = base_25.model_copy(deep=True)
    tier_125.temperature_limits = [RdsOnTemperatureLimit(tj_c=125, rds_on_max_mohm=105, quote="TJ=125C 105 mOhm")]
    si.rds_on_tiers = [tier_125, tier_75] if swap else [tier_75, tier_125]

    cond_hot = MosfetOperatingCondition(refdes="Q1", channel="N", vds_max_v=12, vgs_drive_max_v=5,
                                        vgs_drive_min_v=3.3, id_max_a=2, id_rms_a=2, pd_budget_w=0.4,
                                        ambient_temp_max_c=70)
    res_hot = evaluate_mosfet_substitution(si, si, cond_hot)
    assert res_hot.status == SignOffStatus.REJECT
    assert res_hot.checks[-1].pd_est_w == 0.42 and res_hot.checks[-1].margin == -0.02

    # At TA=25°C, MUST NOT claim ambient_and_hot_rdson_verified!
    cond_25 = cond_hot.model_copy(update={"ambient_temp_max_c": 25})
    res_25 = evaluate_mosfet_substitution(si, si, cond_25)
    assert res_25.signoff_scope == "ambient_25c_verified_hot_untested"
    assert any("未涉及高温" in w for w in res_25.warnings)


@pytest.mark.parametrize("net", ["GROUND_3V3", "GROUND_5V25", "1VSS_3V3", "AGROUND_5V"])
def test_ground_and_digit_vss_variants_never_parse_as_positive_rail(net):
    assert _parse_voltage_from_net(net) is None


# ---------------------------------------------------------------------------
# Round-3 Structural P0 Closure Tests (Exact Astra 6.3 Max Repros)
# ---------------------------------------------------------------------------

def test_unmodified_tlv755p_truncated_unit_cannot_forge_500a_pass():
    # Exact P0 #1 repro on unmodified repository PDF datasheets/tlv755p.pdf:
    # Truncating "mA" off "IOUT Output current 0 500 mA" to claim 500 A MUST be rejected even when
    # page text continues with "CIN ..." on the next line (no compact-mode bypass).
    from specguard_eda.models import DeviceSpecSheet, EvidenceRef, GenericConstraint, GenericOperatingCondition, SpecParameter, SpecValueType
    from specguard_eda.multi_category_signoff import evaluate_generic_substitution
    from specguard_eda.pdf_grounding import verify_grounded_spec_sheet

    tlv_pdf = ROOT / "datasheets/tlv755p.pdf"
    cand_raw = DeviceSpecSheet(
        part_number="TLV75533PDBVR", doc_revision="SBVS320D", datasheet_file=str(tlv_pdf),
        package="SOT-23-5", pinout={"1": "IN", "2": "GND", "3": "EN", "4": "NC", "5": "OUT"},
        params={
            "iout_max": SpecParameter(
                name="iout_max", value=500.0, max_value=500.0, unit="A", value_type=SpecValueType.GUARANTEED_MAX,
                evidence=EvidenceRef(
                    part_number="TLV75533PDBVR", datasheet_file=str(tlv_pdf), doc_revision="SBVS320D",
                    section="Recommended Operating Conditions", page=4,
                    quote="IOUT Output current 0 500",
                ),
            ),
            # Also try space-mangled compact bypass AND SI-prefix splitting ("500 m A" for "500 mA")!
            "iout_compact": SpecParameter(
                name="iout_compact", value=500.0, max_value=500.0, unit="A", value_type=SpecValueType.GUARANTEED_MAX,
                evidence=EvidenceRef(
                    part_number="TLV75533PDBVR", datasheet_file=str(tlv_pdf), doc_revision="SBVS320D",
                    section="Recommended Operating Conditions", page=4,
                    quote="IOUTOutputcurrent0500",
                ),
            ),
            "iout_split_si": SpecParameter(
                name="iout_split_si", value=500.0, max_value=500.0, unit="A", value_type=SpecValueType.GUARANTEED_MAX,
                evidence=EvidenceRef(
                    part_number="TLV75533PDBVR", datasheet_file=str(tlv_pdf), doc_revision="SBVS320D",
                    section="Recommended Operating Conditions", page=4,
                    quote="IOUT Output current 0 500 m A",
                ),
            ),
            # Bare unitless "500" from page 6 dropout table (actually 500 mV!) MUST NEVER verify "500 A"!
            "iout_bare_dropout_cell": SpecParameter(
                name="iout_bare_dropout_cell", value=500.0, max_value=500.0, unit="A", value_type=SpecValueType.GUARANTEED_MAX,
                evidence=EvidenceRef(
                    part_number="TLV75533PDBVR", datasheet_file=str(tlv_pdf), doc_revision="SBVS320D",
                    section="Recommended Operating Conditions", page=6,
                    quote="1.2V ≤ VOUT < 1.5V, DYD package 500 650",
                ),
            ),
            # ESD ±500 extended to English article "a" ("with a standard") MUST NEVER match 500 A!
            "iout_esd_article_a": SpecParameter(
                name="iout_esd_article_a", value=500.0, max_value=500.0, unit="A", value_type=SpecValueType.GUARANTEED_MAX,
                evidence=EvidenceRef(
                    part_number="TLV75533PDBVR", datasheet_file=str(tlv_pdf), doc_revision="SBVS320D",
                    section="Recommended Operating Conditions", page=4,
                    quote="±500",
                ),
            ),
            # Current limit ICL (865 mA) MUST NEVER masquerade as continuous iout_max!
            "iout_icl_semantic": SpecParameter(
                name="iout_max", value=865.0, max_value=865.0, unit="mA", value_type=SpecValueType.GUARANTEED_MAX,
                evidence=EvidenceRef(
                    part_number="TLV75533PDBVR", datasheet_file=str(tlv_pdf), doc_revision="SBVS320D",
                    section="Electrical Characteristics", page=5,
                    quote="ICL Output current limit VOUT = 0.9 × VOUT(nom) 550 865 mA",
                ),
            ),
        },
    )
    # Also test a quote literally containing "±500 ... with a standard ESD" on page 4 via a dedicated check:
    cand_raw.params["iout_max"] = cand_raw.params.pop("iout_icl_semantic")
    verified, rejected = verify_grounded_spec_sheet(tlv_pdf, cand_raw)
    assert {r["param"] for r in rejected} >= {
        "iout_max", "iout_compact", "iout_split_si", "iout_bare_dropout_cell", "iout_esd_article_a",
    }
    assert "iout_max" not in verified.params

    # Direct unit test: English article "a" in a multi-word quote can NEVER bind to bare "±500" as Amperes!
    from specguard_eda.pdf_grounding import _quote_supports_value
    assert not _quote_supports_value("±500 V (1) Handle with a standard ESD control process", 500.0, "A", require_explicit_unit=True)
    assert not _quote_supports_value("±500 Handle with a standard ESD control process", 500.0, "A", require_explicit_unit=True)

    # Honest 500 mA quote still passes grounding and REJECTS a 1.2 A board load (-0.70 A).
    honest = cand_raw.model_copy(deep=True)
    honest.params = {
        "iout_max": SpecParameter(
            name="iout_max", value=500.0, max_value=500.0, unit="mA", value_type=SpecValueType.GUARANTEED_MAX,
            evidence=EvidenceRef(
                part_number="TLV75533PDBVR", datasheet_file=str(tlv_pdf), doc_revision="SBVS320D",
                section="Recommended Operating Conditions", page=4,
                quote="IOUT Output current 0 500 mA",
            ),
        ),
    }
    honest_v, honest_rej = verify_grounded_spec_sheet(tlv_pdf, honest)
    assert not honest_rej and "iout_max" in honest_v.params
    orig = extract_datasheet(ROOT / "datasheets/tps7a20.pdf", "TPS7A2033PDBVR")
    honest_v.params["package_pin_count"] = orig.params["package_pin_count"]
    honest_v.params["pinout"] = orig.params["pinout"]
    res = evaluate_generic_substitution(
        orig, honest_v,
        GenericOperatingCondition(
            refdes="U3",
            constraints=[GenericConstraint(param_key="iout_max", title="负载电流", operator="max_le", board_value=1.2, unit="A")],
        ),
    )
    assert res.status == SignOffStatus.REJECT and res.checks[-1].margin == -0.7


def test_ti_read_tables_path_excludes_1v8_table_from_plain_rows_and_blocks_msec_footnote(tmp_path):
    # Exact P0 #2 & #3 repros inside the dedicated TI _read_tables path (triggered via Device Nomenclature):
    # 1) Excluded 1.8 V ruled table MUST be registered in `parsed` so _plain_rows cannot re-read 0.05 V!
    # 2) IOUT row qualified by "10 msec only", "DC 100 mA; 500 mA for 10 msec only", or a post-table
    #    footnote ("(1) 500 mA for 10 ms only; continuous output current must not exceed 100 mA.") MUST be rejected.
    def _build_ti_pdf(filename, iout_row, footnote_lines=()):
        path = tmp_path / filename
        with pymupdf.open() as doc:
            page = doc.new_page(width=760, height=1100)
            y = 30
            header_lines = [
                "ZX9300  SBVS999A",
                "Texas Instruments",
                "PACKAGE OPTION ADDENDUM",
                "ZX930033PDBVR  ACTIVE  SOT-23 (DBV) | 5",
                "8.1 Device Nomenclature",
                "ZX9300xxPyyyz",
                "xx is the nominal output voltage. three digits are used for example (33 = 3.3 V).",
            ]
            for ln in header_lines:
                page.insert_text((30, y), ln, fontsize=9)
                y += 14
            tables = [
                (["5.3 Recommended Operating Conditions"], [
                    _COLUMNS,
                    ("VIN", "", "1.5", "", "5.5", "V"),
                    iout_row,
                    ("TJ", "", "-40", "", "125", "°C"),
                ], footnote_lines),
                (["5.5 Electrical Characteristics", "VOUT = 1.8 V, TJ: 25 °C"], [
                    _COLUMNS, ("VDO", "IOUT=500 mA", "", "", "0.05", "V"),
                ], ()),
                (["5.5 Electrical Characteristics", "VOUT = 3.3 V, TJ: 25 °C"], [
                    _COLUMNS, ("VDO", "IOUT=300 mA", "", "", "0.45", "V"),
                ], ()),
            ]
            for hlines, rows, fnotes in tables:
                y += 8
                for hl in hlines:
                    page.insert_text((30, y), hl, fontsize=9)
                    y += 13
                for row in rows:
                    x = 30
                    for value, width in zip(row, (156, 220, 56, 56, 56, 60)):
                        page.draw_rect((x, y, x + width, y + 18))
                        if value:
                            page.insert_text((x + 3, y + 13), value, fontsize=8)
                        x += width
                    y += 18
                for fn in fnotes:
                    y += 12
                    page.insert_text((30, y), fn, fontsize=8)
                y += 12
            doc.save(path, garbage=4, deflate=True)
        return path

    # Case A1: 1.8 V ruled table MUST NOT leak 0.05 V into 3.3 V device; 3.3 V keeps 0.45 V + TJ: 25 °C -> MANUAL_REVIEW at 85 °C.
    ok_pdf = _build_ti_pdf("ti_ok.pdf", ("IOUT Output current", "", "0", "", "500", "mA"))
    s_ok = extract_datasheet(ok_pdf, "ZX930033PDBVR")
    assert s_ok.params["iout_max"].value == 500.0
    assert s_ok.params["dropout_v"].value == 0.45
    assert "TJ: 25 °C" in (s_ok.params["dropout_v"].condition or "")
    cond = OperatingCondition(refdes="U3", vin_min_v=3.40, vin_max_v=3.75, vout_expected_v=3.3,
                              iout_max_ma=200.0, ambient_temp_max_c=85.0)
    dcheck = next(c for c in evaluate_ldo_substitution(s_ok, s_ok, cond, require_thermal_check=True).checks
                  if c.check_id == "dropout")
    assert dcheck.status == SignOffStatus.MANUAL_REVIEW and "candidate.dropout_v.test_temperature" in dcheck.missing_evidence

    # Case A2: Same TI _read_tables path when 3.3 V covers full TJ range (-40..125°C) while 1.8 V table offers 0.05 V:
    # 1.8 V table MUST stay excluded so 3.40 V board input gets REJECT (-0.35 V), never PASS (+0.05 V)!
    full_pdf = tmp_path / "ti_full_temp.pdf"
    with pymupdf.open(ok_pdf) as doc:
        page = doc[0]
        # Replace second 3.3 V heading with full-temp range by rebuilding cleanly:
    with pymupdf.open() as doc:
        page = doc.new_page(width=760, height=1100)
        y = 30
        for ln in [
            "ZX9300  SBVS999A", "Texas Instruments", "PACKAGE OPTION ADDENDUM",
            "ZX930033PDBVR  ACTIVE  SOT-23 (DBV) | 5", "8.1 Device Nomenclature", "ZX9300xxPyyyz",
            "xx is the nominal output voltage. three digits are used for example (33 = 3.3 V).",
        ]:
            page.insert_text((30, y), ln, fontsize=9)
            y += 14
        for hlines, rows in [
            (["5.3 Recommended Operating Conditions"], [_COLUMNS, ("VIN", "", "1.5", "", "5.5", "V"),
                                                        ("IOUT Output current", "", "0", "", "500", "mA"),
                                                        ("TJ", "", "-40", "", "125", "°C")]),
            (["5.5 Electrical Characteristics", "VOUT (NOMINAL) = 1800 mV, TJ = -40°C to +125°C"],
             [_COLUMNS, ("VDO", "IOUT=500 mA", "", "", "0.05", "V")]),
            (["5.5 Electrical Characteristics", "VOUT (NOMINAL) = 3300 mV, TJ = -40°C to +125°C"],
             [_COLUMNS, ("VDO", "IOUT=300 mA", "", "", "0.45", "V")]),
        ]:
            y += 8
            for hl in hlines:
                page.insert_text((30, y), hl, fontsize=9)
                y += 13
            for row in rows:
                x = 30
                for value, width in zip(row, (156, 220, 56, 56, 56, 60)):
                    page.draw_rect((x, y, x + width, y + 18))
                    if value:
                        page.insert_text((x + 3, y + 13), value, fontsize=8)
                    x += width
                y += 18
            y += 12
        doc.save(full_pdf, garbage=4, deflate=True)
    s_full = extract_datasheet(full_pdf, "ZX930033PDBVR")
    assert s_full.params["dropout_v"].value == 0.45
    dcheck_full = next(c for c in evaluate_ldo_substitution(s_full, s_full, cond, require_thermal_check=True).checks
                       if c.check_id == "dropout")
    assert dcheck_full.status == SignOffStatus.REJECT and dcheck_full.margin == -0.35

    # Case B: 10 msec / milliseconds / mixed DC+timed / timed post-table footnote MUST all exclude iout_max!
    for idx, (row, notes) in enumerate([
        (("IOUT Output current", "10 msec only", "0", "", "500", "mA"), ()),
        (("IOUT Output current", "DC 100 mA; 500 mA for 10 msec only", "0", "", "500", "mA"), ()),
        (("IOUT Output current", "DC 100 mA; 500 mA for 10 milliseconds only", "0", "", "500", "mA"), ()),
        (("IOUT Output current (1)", "", "0", "", "500", "mA"),
         ("(1) 500 mA is for 10 ms only; continuous output current must not exceed 100 mA.",)),
        (("IOUT Output current (1)", "", "0", "", "500", "mA"),
         ("(1) Continuous limit 100 mA; 500 mA is for 10 milliseconds only.",)),
        (("IOUT Output current (1)", "", "0", "", "500", "mA"),
         ("(1) Steady-state output current: 100 mA maximum.",)),
        (("IOUT Output current (1)", "", "0", "", "500", "mA"),
         ("(1) Maximum continuous load: 100 mA.",)),
        (("IOUT Output current (1)", "", "0", "", "500", "mA"),
         ("(1) DC load must not exceed 100 mA.",)),
    ]):
        bad_pdf = _build_ti_pdf(f"ti_bad_{idx}.pdf", row, notes)
        s_bad = extract_datasheet(bad_pdf, "ZX930033PDBVR")
        assert "iout_max" not in s_bad.params and "iout_max" in s_bad.missing_fields

    # Also verify VOUT (NOM.) and VOUT [NOM] and unreadable VOUT qualifier fail closed in dropout_voltage_applies!
    from specguard_eda.datasheet_evidence import dropout_voltage_applies
    assert dropout_voltage_applies("VOUT (NOMINAL) = 1800 mV", 3.3) is False
    assert dropout_voltage_applies("VOUT (NOM.) = 1800 mV", 3.3) is False
    assert dropout_voltage_applies("VOUT [NOM] = 1800 mV", 3.3) is False
    assert dropout_voltage_applies("VOUT custom_option = TBD", 3.3) is None
    assert dropout_voltage_applies("VOUT (NOMINAL) = 3300 mV", 3.3) is True


@pytest.mark.parametrize("swap", [False, True])
def test_mosfet_pdf_repeated_vgs_hot_row_still_governs_70c_signoff(tmp_path, swap):
    # Exact P0 #4 repro: real Si2302CDS copy with an RDS(on) block where 125°C / 105 mΩ repeats "VGS = 2.5 V"
    # while 75°C / 90 mΩ is a subrow or separate row -> MUST ALWAYS pick 105 mΩ (0.42 W -> REJECT -0.02 W).
    copy_pdf = tmp_path / f"si_hot_repeat_{swap}.pdf"
    with pymupdf.open(ROOT / "datasheets/si2302cds.pdf") as doc:
        page = doc.new_page(pno=2, width=612, height=792)
        font = pymupdf.Font("cjk")
        page.insert_font(fontname="uni", fontbuffer=font.buffer)
        page.insert_text((36, 50), "SPECIFICATIONS (TJ = 25 °C, unless otherwise noted)", fontname="uni", fontsize=10)
        page.insert_text((36, 75), "Parameter", fontname="uni", fontsize=9)
        page.insert_text((170, 75), "Symbol", fontname="uni", fontsize=9)
        page.insert_text((240, 75), "Test Conditions", fontname="uni", fontsize=9)
        page.insert_text((450, 75), "Max", fontname="uni", fontsize=9)
        page.insert_text((510, 75), "Unit", fontname="uni", fontsize=9)
        page.insert_text((170, 110), "RDS(on)", fontname="uni", fontsize=9)
        rows = [
            ("VGS = 2.5 V, ID = 2 A, TJ = 75 °C", "90", "mΩ"),
            ("VGS = 2.5 V, ID = 2 A, TJ = 125 °C", "105", "mΩ"),
        ]
        if swap:
            rows.reverse()
        y = 95
        for cond_s, val_s, unit_s in rows:
            page.insert_text((240, y), cond_s, fontname="uni", fontsize=9)
            page.insert_text((450, y), val_s, fontname="uni", fontsize=9)
            page.insert_text((510, y), unit_s, fontname="uni", fontsize=9)
            y += 18
        page.insert_text((170, 150), "gfs", fontname="uni", fontsize=9)
        doc.save(copy_pdf)

    sheet = extract_mosfet_datasheet(copy_pdf, "Si2302CDS")
    cond = MosfetOperatingCondition(refdes="Q1", channel="N", vds_max_v=12, vgs_drive_max_v=5,
                                    vgs_drive_min_v=3.3, id_max_a=2, id_rms_a=2, pd_budget_w=0.4,
                                    ambient_temp_max_c=70)
    res = evaluate_mosfet_substitution(sheet, sheet, cond)
    power = next(c for c in res.checks if c.check_id == "rds_on_power")
    assert res.status == power.status == SignOffStatus.REJECT
    assert power.pd_est_w == 0.42 and power.margin == -0.02 and "@ TJ=125 °C" in power.formula


@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize("max_header", ["Max", "Maximum"])
def test_mosfet_centered_max_header_right_aligned_values_and_merged_vgs_cell(tmp_path, swap, max_header):
    # Exact P0 #4 repro: bordered last-row RDS(on) with centered "Max"/"Maximum" header, right-aligned numbers (90 / 105),
    # AND vertically-merged "VGS = 2.5 V, ID = 2 A" cell spanning both TJ = 75 °C and TJ = 125 °C rows!
    copy_pdf = tmp_path / f"si_centered_merged_{max_header}_{swap}.pdf"
    with pymupdf.open(ROOT / "datasheets/si2302cds.pdf") as doc:
        page = doc.new_page(pno=2, width=612, height=792)
        font = pymupdf.Font("cjk")
        page.insert_font(fontname="uni", fontbuffer=font.buffer)
        page.insert_text((36, 48), "SPECIFICATIONS (TJ = 25 °C, unless otherwise noted)", fontname="uni", fontsize=10)
        cols = [(36, 110), (146, 66), (212, 130), (342, 86), (428, 76), (504, 54)]
        y = 64
        for (x, w), text in zip(cols, ("Parameter", "Symbol", "Gate Drive", "Temp", max_header, "Unit")):
            page.draw_rect((x, y, x + w, y + 20))
            tx = x + (w - 36) / 2 if text == max_header else x + 4
            page.insert_text((tx, y + 14), text, fontname="uni", fontsize=9)
        y += 20
        rows = [
            ("TJ = 75 °C", "90", "mΩ"),
            ("TJ = 125 °C", "105", "mΩ"),
        ]
        if swap:
            rows.reverse()
        row_h = 22
        total_h = row_h * len(rows)
        page.draw_rect((36, y, 146, y + total_h))
        page.insert_text((40, y + 26), "On-Resistance", fontname="uni", fontsize=9)
        page.draw_rect((146, y, 212, y + total_h))
        page.insert_text((150, y + 26), "RDS(on)", fontname="uni", fontsize=9)
        # Vertically merged VGS cell centered between the two temperature sub-rows!
        page.draw_rect((212, y, 342, y + total_h))
        page.insert_text((216, y + 26), "VGS = 2.5 V, ID = 2 A", fontname="uni", fontsize=8)
        for idx_r, (temp_s, val_s, unit_s) in enumerate(rows):
            ry = y + idx_r * row_h
            page.draw_rect((342, ry, 428, ry + row_h))
            page.insert_text((346, ry + 15), temp_s, fontname="uni", fontsize=8)
            # Right-aligned numeric value inside the 76pt-wide Max column (far right of centered "Max" text!)
            page.draw_rect((428, ry, 504, ry + row_h))
            page.insert_text((482, ry + 15), val_s, fontname="uni", fontsize=8)
            page.draw_rect((504, ry, 558, ry + row_h))
            page.insert_text((512, ry + 15), unit_s, fontname="uni", fontsize=8)
        doc.save(copy_pdf)

    sheet = extract_mosfet_datasheet(copy_pdf, "Si2302CDS")
    cond = MosfetOperatingCondition(refdes="Q1", channel="N", vds_max_v=12, vgs_drive_max_v=5,
                                    vgs_drive_min_v=3.3, id_max_a=2, id_rms_a=2, pd_budget_w=0.4,
                                    ambient_temp_max_c=70)
    res = evaluate_mosfet_substitution(sheet, sheet, cond)
    power = next(c for c in res.checks if c.check_id == "rds_on_power")
    assert res.status == power.status == SignOffStatus.REJECT
    assert power.pd_est_w == 0.42 and power.margin == -0.02 and "@ TJ=125 °C" in power.formula


def test_mosfet_unparseable_hot_rdson_table_fails_closed_at_70c(tmp_path):
    # If a PDF prints a hot TJ = 125 °C RDS(on) table with an exotic unparseable header ("Upper Limit"),
    # sign-off at TA = 70 °C MUST enter MANUAL_REVIEW rather than silently falling back to 25 °C PASS!
    copy_pdf = tmp_path / "si_exotic_hot.pdf"
    with pymupdf.open(ROOT / "datasheets/si2302cds.pdf") as doc:
        page = doc.new_page(pno=2, width=612, height=792)
        font = pymupdf.Font("cjk")
        page.insert_font(fontname="uni", fontbuffer=font.buffer)
        page.insert_text((36, 48), "SPECIFICATIONS (TJ = 25 °C, unless otherwise noted)", fontname="uni", fontsize=10)
        page.insert_text((36, 72), "Parameter   Symbol   Conditions   UpperLimit   Unit", fontname="uni", fontsize=9)
        page.insert_text((170, 96), "RDS(on)", fontname="uni", fontsize=9)
        page.insert_text((240, 96), "VGS = 2.5 V, TJ = 125 °C   105   mΩ", fontname="uni", fontsize=9)
        doc.save(copy_pdf)
    sheet = extract_mosfet_datasheet(copy_pdf, "Si2302CDS")
    assert "rds_on_hot_unparsed" in sheet.missing_fields
    cond = MosfetOperatingCondition(refdes="Q1", channel="N", vds_max_v=12, vgs_drive_max_v=5,
                                    vgs_drive_min_v=3.3, id_max_a=2, id_rms_a=2, pd_budget_w=0.4,
                                    ambient_temp_max_c=70)
    res = evaluate_mosfet_substitution(sheet, sheet, cond)
    assert res.status == SignOffStatus.MANUAL_REVIEW


@pytest.mark.parametrize("swap", [False, True])
def test_mosfet_bordered_table_last_row_rdson_captures_all_temp_subrows(tmp_path, swap):
    # Exact P0 #4 repro: RDS(on) is the LAST item in a bordered PDF table (NO parameter symbol below it!).
    # Both row orders (75°C -> 125°C and 125°C -> 75°C) MUST capture 125°C / 105 mΩ and output REJECT 0.42 W.
    copy_pdf = tmp_path / f"si_bordered_last_{swap}.pdf"
    with pymupdf.open(ROOT / "datasheets/si2302cds.pdf") as doc:
        page = doc.new_page(pno=2, width=612, height=792)
        font = pymupdf.Font("cjk")
        page.insert_font(fontname="uni", fontbuffer=font.buffer)
        page.insert_text((36, 48), "SPECIFICATIONS (TJ = 25 °C, unless otherwise noted)", fontname="uni", fontsize=10)
        cols = [(36, 130), (166, 70), (236, 210), (446, 54), (500, 54)]
        # Header row
        y = 64
        for (x, w), text in zip(cols, ("Parameter", "Symbol", "Test Conditions", "Max", "Unit")):
            page.draw_rect((x, y, x + w, y + 20))
            page.insert_text((x + 4, y + 14), text, fontname="uni", fontsize=9)
        y += 20
        # RDS(on) merged cell as the FINAL row of the bordered table (no row below it!)
        rows = [
            ("VGS = 2.5 V, ID = 2 A, TJ = 75 °C", "90", "mΩ"),
            ("VGS = 2.5 V, ID = 2 A, TJ = 125 °C", "105", "mΩ"),
        ]
        if swap:
            rows.reverse()
        row_h = 20
        total_h = row_h * len(rows)
        page.draw_rect((36, y, 166, y + total_h))
        page.insert_text((40, y + 14), "On-Resistance", fontname="uni", fontsize=9)
        page.draw_rect((166, y, 236, y + total_h))
        page.insert_text((170, y + 14), "RDS(on)", fontname="uni", fontsize=9)
        for idx_r, (cond_s, val_s, unit_s) in enumerate(rows):
            ry = y + idx_r * row_h
            for (x, w), text in zip(cols[2:], (cond_s, val_s, unit_s)):
                page.draw_rect((x, ry, x + w, ry + row_h))
                page.insert_text((x + 4, ry + 14), text, fontname="uni", fontsize=8)
        doc.save(copy_pdf)

    sheet = extract_mosfet_datasheet(copy_pdf, "Si2302CDS")
    cond = MosfetOperatingCondition(refdes="Q1", channel="N", vds_max_v=12, vgs_drive_max_v=5,
                                    vgs_drive_min_v=3.3, id_max_a=2, id_rms_a=2, pd_budget_w=0.4,
                                    ambient_temp_max_c=70)
    res = evaluate_mosfet_substitution(sheet, sheet, cond)
    power = next(c for c in res.checks if c.check_id == "rds_on_power")
    assert res.status == power.status == SignOffStatus.REJECT
    assert power.pd_est_w == 0.42 and power.margin == -0.02 and "@ TJ=125 °C" in power.formula


@pytest.mark.parametrize("swap", [False, True])
@pytest.mark.parametrize("max_header", ["Max", "Maximum"])
def test_mosfet_centered_max_header_right_aligned_values_and_merged_vgs_cell(tmp_path, swap, max_header):
    # Exact P0 #4 repro: bordered last-row RDS(on) with centered "Max"/"Maximum" header, right-aligned numbers (90 / 105),
    # AND vertically-merged "VGS = 2.5 V, ID = 2 A" cell spanning both TJ = 75 °C and TJ = 125 °C rows!
    copy_pdf = tmp_path / f"si_centered_merged_{max_header}_{swap}.pdf"
    with pymupdf.open(ROOT / "datasheets/si2302cds.pdf") as doc:
        page = doc.new_page(pno=2, width=612, height=792)
        font = pymupdf.Font("cjk")
        page.insert_font(fontname="uni", fontbuffer=font.buffer)
        page.insert_text((36, 48), "SPECIFICATIONS (TJ = 25 °C, unless otherwise noted)", fontname="uni", fontsize=10)
        cols = [(36, 110), (146, 66), (212, 130), (342, 86), (428, 76), (504, 54)]
        y = 64
        for (x, w), text in zip(cols, ("Parameter", "Symbol", "Gate Drive", "Temp", max_header, "Unit")):
            page.draw_rect((x, y, x + w, y + 20))
            tx = x + (w - 36) / 2 if text == max_header else x + 4
            page.insert_text((tx, y + 14), text, fontname="uni", fontsize=9)
        y += 20
        rows = [
            ("TJ = 75 °C", "90", "mΩ"),
            ("TJ = 125 °C", "105", "mΩ"),
        ]
        if swap:
            rows.reverse()
        row_h = 22
        total_h = row_h * len(rows)
        page.draw_rect((36, y, 146, y + total_h))
        page.insert_text((40, y + 26), "On-Resistance", fontname="uni", fontsize=9)
        page.draw_rect((146, y, 212, y + total_h))
        page.insert_text((150, y + 26), "RDS(on)", fontname="uni", fontsize=9)
        # Vertically merged VGS cell centered between the two temperature sub-rows!
        page.draw_rect((212, y, 342, y + total_h))
        page.insert_text((216, y + 26), "VGS = 2.5 V, ID = 2 A", fontname="uni", fontsize=8)
        for idx_r, (temp_s, val_s, unit_s) in enumerate(rows):
            ry = y + idx_r * row_h
            page.draw_rect((342, ry, 428, ry + row_h))
            page.insert_text((346, ry + 15), temp_s, fontname="uni", fontsize=8)
            # Right-aligned numeric value inside the 76pt-wide Max column (far right of centered "Max" text!)
            page.draw_rect((428, ry, 504, ry + row_h))
            page.insert_text((482, ry + 15), val_s, fontname="uni", fontsize=8)
            page.draw_rect((504, ry, 558, ry + row_h))
            page.insert_text((512, ry + 15), unit_s, fontname="uni", fontsize=8)
        doc.save(copy_pdf)

    sheet = extract_mosfet_datasheet(copy_pdf, "Si2302CDS")
    cond = MosfetOperatingCondition(refdes="Q1", channel="N", vds_max_v=12, vgs_drive_max_v=5,
                                    vgs_drive_min_v=3.3, id_max_a=2, id_rms_a=2, pd_budget_w=0.4,
                                    ambient_temp_max_c=70)
    res = evaluate_mosfet_substitution(sheet, sheet, cond)
    power = next(c for c in res.checks if c.check_id == "rds_on_power")
    assert res.status == power.status == SignOffStatus.REJECT
    assert power.pd_est_w == 0.42 and power.margin == -0.02 and "@ TJ=125 °C" in power.formula


def test_mosfet_unparseable_hot_rdson_table_fails_closed_at_70c(tmp_path):
    # If a PDF prints a hot TJ = 125 °C RDS(on) table with an exotic unparseable header ("Upper Limit"),
    # sign-off at TA = 70 °C MUST enter MANUAL_REVIEW rather than silently falling back to 25 °C PASS!
    copy_pdf = tmp_path / "si_exotic_hot.pdf"
    with pymupdf.open(ROOT / "datasheets/si2302cds.pdf") as doc:
        page = doc.new_page(pno=2, width=612, height=792)
        font = pymupdf.Font("cjk")
        page.insert_font(fontname="uni", fontbuffer=font.buffer)
        page.insert_text((36, 48), "SPECIFICATIONS (TJ = 25 °C, unless otherwise noted)", fontname="uni", fontsize=10)
        page.insert_text((36, 72), "Parameter   Symbol   Conditions   UpperLimit   Unit", fontname="uni", fontsize=9)
        page.insert_text((170, 96), "RDS(on)", fontname="uni", fontsize=9)
        page.insert_text((240, 96), "VGS = 2.5 V, TJ = 125 °C   105   mΩ", fontname="uni", fontsize=9)
        doc.save(copy_pdf)
    sheet = extract_mosfet_datasheet(copy_pdf, "Si2302CDS")
    assert "rds_on_hot_unparsed" in sheet.missing_fields
    cond = MosfetOperatingCondition(refdes="Q1", channel="N", vds_max_v=12, vgs_drive_max_v=5,
                                    vgs_drive_min_v=3.3, id_max_a=2, id_rms_a=2, pd_budget_w=0.4,
                                    ambient_temp_max_c=70)
    res = evaluate_mosfet_substitution(sheet, sheet, cond)
    assert res.status == SignOffStatus.MANUAL_REVIEW
