"""Datasheet-to-signoff regressions using the six shipped manufacturer LDO PDFs."""
from functools import lru_cache
import json
from pathlib import Path

import pymupdf as fitz
import pytest

from specguard_eda.datasheet_evidence import REQUIRED_PARAMS, extract_datasheet, load_evidence_json
from specguard_eda.models import (
    ComponentInstance, OperatingCondition, RefdesContext, SignOffStatus, SpecValueType,
)
from specguard_eda.signoff_engine import evaluate_ldo_substitution, evaluate_multi_refdes

PDFS = Path(__file__).resolve().parents[1] / "datasheets"
TPS = "TPS7A2033PDBVR"
TLV = "TLV75533PDBVR"
TPS02 = "TPS7A0233PDBVR"
AP = "AP2112K-3.3TRG1"
RT = "RT9193-33GB"
ME = "ME6211C33M5G-N"
PASS, REJECT, REVIEW = SignOffStatus.PASS, SignOffStatus.REJECT, SignOffStatus.MANUAL_REVIEW


@lru_cache
def read(part):
    files = {"TPS7A20": "tps7a20.pdf", "TLV755": "tlv755p.pdf", "TPS7A02": "tps7a02.pdf",
             "AP2112": "ap2112.pdf", "RT9193": "rt9193.pdf", "ME6211": "me6211.pdf"}
    filename = next(name for prefix, name in files.items() if part.startswith(prefix))
    return extract_datasheet(PDFS / filename, part)


def board(**updates):
    data = dict(refdes="U3", vin_min_v=4.5, vin_max_v=5.25, vout_expected_v=3.3,
                iout_max_ma=220, en_high_min_v=1.8, en_low_max_v=0.15,
                cout_nominal_uf=2.2, cout_effective_uf=1.4, source_note="test board envelope")
    return OperatingCondition(**{**data, **updates})


def evaluate(candidate=None, **updates):
    return evaluate_ldo_substitution(read(TPS), candidate or read(TLV), board(**updates))


def check(result, key):
    return next(c for c in result.checks if c.check_id == key)


@pytest.mark.parametrize(
    "part,revision,ratings,elec,en,pins,order,nomenclature,vin_min,vin_max,abs_max,current,dropout,vih,cap",
    [(TPS, "SBVS338H", 5, 6, 7, 4, 45, 33, 1.6, 6.0, 6.5, 300, .145, .9, 5),
     (TLV, "SBVS320D", 4, 6, 6, 3, 28, 23, 1.45, 5.5, 6.0, 500, .238, 1.0, 3)],
)
def test_real_datasheet_values_and_citations(part, revision, ratings, elec, en, pins, order, nomenclature,
                                             vin_min, vin_max, abs_max, current, dropout, vih, cap):
    sheet = read(part)
    assert sheet.part_number == part
    assert sheet.doc_revision == revision
    assert sheet.manufacturer == "Texas Instruments"
    assert sheet.missing_fields == []
    assert sheet.package == "SOT-23-5 (DBV)"
    assert sheet.pinout == {"1": "IN", "2": "GND", "3": "EN", "4": "NC", "5": "OUT"}
    assert sheet.params["pinout"].evidence.page == pins
    assert sheet.params["pinout"].evidence.section == "4 Pin Configuration and Functions"
    assert "Pin Functions" in sheet.params["pinout"].evidence.table_or_clause
    assert sheet.params["package_pin_count"].value == 5
    assert sheet.params["package_pin_count"].evidence.page == order
    assert part in sheet.params["package_pin_count"].evidence.quote
    assert sheet.params["vout_nom"].evidence.page == nomenclature
    assert "two digits" in sheet.params["vout_nom"].evidence.quote
    assert sheet.params["vout_nom"].value == 3.3
    expected = {
        "vin_rec_min": (vin_min, ratings, "V"), "vin_rec_max": (vin_max, ratings, "V"),
        "vin_abs_max": (abs_max, ratings, "V"), "iout_max": (current, ratings, "mA"),
        "tj_min": (-40, ratings, "°C"), "tj_max": (125, ratings, "°C"),
        "dropout_v": (dropout, elec, "V"), "ven_ih_min": (vih, en, "V"),
        "ven_il_max": (.3, en, "V"), "cout_nominal_min_uf": (1.0, ratings, "uF"),
        "cout_min_uf": (.47, cap, "uF"),
    }
    with fitz.open(sheet.datasheet_file) as pdf:
        for key, (value, page, unit) in expected.items():
            p = sheet.params[key]
            assert (p.value, p.unit, p.evidence.page) == (value, unit, page)
            assert (p.evidence.doc_revision, p.evidence.part_number) == (revision, part)
            words = pdf[page - 1].get_text("words")
            # Check every quoted token against the source page, including merged test-condition cells.
            assert set(p.evidence.quote.split()) <= {w[4] for w in words}
            assert p.evidence.table_or_clause
        for key in ("vout_nom", "package_pin_count"):
            ev = sheet.params[key].evidence
            assert ev.quote in " ".join(pdf[ev.page - 1].get_text(sort=True).split())
    assert sheet.params["vin_abs_max"].evidence.section == "5.1 Absolute Maximum Ratings"
    for key in ("vin_rec_min", "vin_rec_max", "iout_max", "tj_min", "tj_max"):
        assert sheet.params[key].evidence.section == "5.3 Recommended Operating Conditions"
    assert sheet.params["dropout_v"].value_type == SpecValueType.GUARANTEED_MAX
    assert sheet.params["dropout_v"].evidence.section.startswith("5.5 Electrical Characteristics")
    assert str(current) in sheet.params["dropout_v"].condition
    assert "VOUT" in sheet.params["dropout_v"].condition
    assert "125" in sheet.params["dropout_v"].condition
    assert sheet.params["ven_ih_min"].value_type == SpecValueType.GUARANTEED_MIN
    assert sheet.params["ven_il_max"].value_type == SpecValueType.GUARANTEED_MAX
    assert "effective" in sheet.params["cout_min_uf"].condition


def test_u3_all_checks_pass_with_quantitative_margin():
    r = evaluate()
    assert r.refdes == "U3" and r.status == PASS
    assert all(c.status == PASS and c.evidence for c in r.checks)
    vin = check(r, "vin_rec_max")
    assert vin.margin == .25 and vin.unit == "V"
    assert "+0.25 V" in vin.formula
    assert check(r, "dropout").margin == .962


def test_u7_recommended_maximum_overrides_absolute_rating():
    r = evaluate(refdes="U7", vin_max_v=5.80)
    vin = check(r, "vin_rec_max")
    assert r.status == vin.status == REJECT
    assert vin.margin == -.30
    assert "-0.30 V" in vin.formula
    assert "虽未超绝对最大值，但已违反推荐工作上限" in vin.reason
    assert "6.0 V" in vin.reason
    assert {ev.section for ev in vin.evidence} == {
        "5.1 Absolute Maximum Ratings", "5.3 Recommended Operating Conditions",
    }


def test_multi_refdes_conditions_and_context_stay_with_each_designator():
    u3, u7 = board(), board(refdes="U7", vin_max_v=5.8)
    ctx = RefdesContext(refdes="U7", schematic_component=ComponentInstance(
        primitive_id="p7", refdes="U7", device_name=TPS), supply_net="BOOST",
        output_net="3V3_B", en_net="ENA_B", gnd_net="GND", associated_caps=[{"refdes": "C27"}])
    r3, r7 = evaluate_multi_refdes(read(TPS), read(TLV), [u3, u7], {"U7": ctx})
    assert [(r.refdes, r.status) for r in (r3, r7)] == [("U3", PASS), ("U7", REJECT)]
    assert r3.supply_net is None and r3.associated_caps == []
    assert (r7.supply_net, r7.output_net, r7.en_net, r7.gnd_net, r7.associated_caps) == (
        "BOOST", "3V3_B", "ENA_B", "GND", ["C27"])
    assert evaluate_multi_refdes(read(TPS), read(TLV), []) == []


@pytest.mark.parametrize("part,voltage,dropout", [
    ("TPS7A2018PDBVR", 1.8, .205), ("TPS7A2050PDBVR", 5., .145),
    ("TLV75518PDBVR", 1.8, .400), ("TLV75533PDYDR", 3.3, .258),
    ("TLV755185PDQNRM3", 1.85, .400),
])
def test_voltage_suffix_and_package_specific_dropout_rows(part, voltage, dropout):
    sheet = read(part)
    assert sheet.params["vout_nom"].value == voltage
    assert sheet.params["dropout_v"].value == dropout
    assert sheet.params["package_pin_count"].evidence.quote.startswith(part + " ")


def test_unlisted_5v_tlv_and_unrelated_parts_do_not_acquire_an_orderable_or_pinout():
    s = read("TLV75550PDBVR")
    assert s.params["vout_nom"].value == 5.0  # nomenclature only
    assert {"part_number", "package", "pinout", "dropout_v"} <= set(s.missing_fields)
    assert not s.pinout  # the last TLV VDO band explicitly ends at VOUT < 5.0 V
    for part in ("TLV755P", "UNRELATED123"):
        s = extract_datasheet(PDFS / "tlv755p.pdf", part)
        assert "part_number" in s.missing_fields
        assert not s.params


@pytest.mark.parametrize("changes,key,status,margin", [
    ({"vin_min_v": 1.4}, "vin_rec_min", REJECT, -.05),
    ({"iout_max_ma": 501.}, "iout_max", REJECT, -1.),
    ({"vin_max_v": 5.5}, "vin_rec_max", PASS, 0.),
    ({"vin_min_v": 3.538}, "dropout", PASS, 0.),
    ({"vin_min_v": 3.5379}, "dropout", REJECT, -.0001),
    ({"en_high_min_v": .99}, "en_threshold", REJECT, -.01),
    ({"en_low_max_v": .31}, "en_threshold", REJECT, -.01),
    ({"cout_effective_uf": .47}, "cout_stability", REJECT, 0.),  # TLV pin-table footnote: greater than
    ({"cout_effective_uf": .469}, "cout_stability", REJECT, -.001),
    ({"cout_nominal_uf": .82, "cout_effective_uf": .8}, "cout_stability", REJECT, -.18),
])
def test_board_boundaries(changes, key, status, margin):
    r = evaluate(**changes)
    c = check(r, key)
    assert r.status == c.status == status
    assert c.margin == pytest.approx(margin)


@pytest.mark.parametrize("changes,key,gaps", [
    ({"en_high_min_v": None, "en_low_max_v": None}, "en_threshold",
     {"condition.en_high_min_v", "condition.en_low_max_v"}),
    ({"cout_effective_uf": None}, "cout_stability", {"condition.cout_effective_uf"}),
    ({"vout_expected_v": None}, "vout_nom", {"condition.vout_expected_v"}),
    ({"vin_max_v": float("nan")}, "vin_rec_max", {"condition.vin_max_v"}),
    ({"vin_min_v": 5.4}, "datasheet_evidence", {"condition.vin_range"}),
])
def test_incomplete_board_evidence_preserves_gap_names(changes, key, gaps):
    r = evaluate(**changes)
    c = check(r, key)
    assert r.status == c.status == REVIEW
    assert gaps <= set(c.missing_evidence)


def test_effective_cout_alone_is_usable_and_nominal_alone_is_not():
    assert evaluate(cout_nominal_uf=None).status == PASS
    c = check(evaluate(cout_effective_uf=None, cout_nominal_uf=100), "cout_stability")
    assert c.status == REVIEW and "降额" in c.reason


@pytest.mark.parametrize("case,gap", [
    ("typical", "candidate.dropout_v.guaranteed_max"), ("underload", "candidate.dropout_v.test_current"),
    ("unknown_load", "candidate.dropout_v.test_current"), ("wrong_voltage", "candidate.dropout_v.test_voltage"),
    ("limited_temperature", "candidate.dropout_v.test_temperature"),
])
def test_dropout_requires_applicable_guaranteed_maximum(case, gap):
    s = read(TLV).model_copy(deep=True)
    p = s.params["dropout_v"]
    if case == "typical":
        p.value_type = SpecValueType.TYPICAL
    elif case == "underload":
        p.condition = "IOUT = 100 mA, VOUT = 3.3 V"
    elif case == "unknown_load":
        p.condition = "VOUT = 3.3 V"
    elif case == "wrong_voltage":
        p.condition = "IOUT = 500 mA, 1.8 V ≤ VOUT < 2.5 V"
    else:
        p.condition = "IOUT = 500 mA, −40°C ≤ TJ ≤ +85°C, VOUT = 3.3 V"
    r = evaluate(s)
    assert r.status == REVIEW
    assert gap in check(r, "dropout").missing_evidence


@pytest.mark.parametrize("key,check_id", [
    ("dropout_v", "dropout"), ("ven_ih_min", "en_threshold"),
    ("cout_min_uf", "cout_stability"), ("vin_rec_max", "vin_rec_max"),
    ("tj_max", "datasheet_evidence"), ("vin_abs_max", "datasheet_evidence"),
])
def test_missing_manual_parameter(key, check_id):
    s = read(TLV).model_copy(deep=True)
    del s.params[key]
    r = evaluate(s)
    assert r.status == REVIEW
    assert "candidate." + key in check(r, check_id).missing_evidence


def test_reject_dominates_unrelated_or_same_check_gaps():
    r = evaluate(refdes="U7", vin_max_v=5.80, en_high_min_v=None, en_low_max_v=.5)
    assert r.status == check(r, "vin_rec_max").status == REJECT
    en = check(r, "en_threshold")
    assert en.status == REJECT and "condition.en_high_min_v" in en.missing_evidence


def test_abs_max_mislabeled_as_recommended_is_reviewed():
    s = read(TLV).model_copy(deep=True)
    s.params["vin_rec_max"] = s.params["vin_abs_max"].model_copy(update={"name": "vin_rec_max"})
    c = check(evaluate(s, vin_max_v=5.8), "vin_rec_max")
    assert c.status == REVIEW and "candidate.vin_rec_max" in c.missing_evidence


def test_known_absolute_violation_rejects_even_with_recommended_limit_missing():
    s = read(TLV).model_copy(deep=True)
    del s.params["vin_rec_max"]
    r = evaluate(s, vin_max_v=6.01)
    c = check(r, "vin_rec_max")
    assert r.status == c.status == REJECT
    assert "绝对最大值 6.0 V" in c.reason and "candidate.vin_rec_max" in c.missing_evidence


def test_incompatible_packages_pin_functions_and_output_options():
    wrong_pin = read(TLV).model_copy(deep=True)
    wrong_pin.pinout["1"], wrong_pin.pinout["5"] = "OUT", "IN"
    assert check(evaluate(wrong_pin), "pinout_package").status == REJECT
    assert check(evaluate(read("TLV75533PDYDR")), "pinout_package").status == REJECT
    assert check(evaluate(read("TLV75518PDBVR")), "vout_nom").status == REJECT
    s = read(TLV).model_copy(update={"pinout": {}})
    r = evaluate(s)
    assert r.status == REVIEW
    assert "candidate.pinout" in check(r, "pinout_package").missing_evidence


def test_missing_pdf_reports_all_required_fields(tmp_path):
    s = extract_datasheet(tmp_path / "absent.pdf", TLV)
    assert not s.params and not s.pinout
    assert {"datasheet_file", "doc_revision", "part_number", "package", "pinout", *REQUIRED_PARAMS} <= set(s.missing_fields)
    assert evaluate(s).status == REVIEW


def test_removed_max_cell_never_recovered_from_feature_text_or_absolute_max(tmp_path):
    changed = tmp_path / "redacted-review-copy.pdf"
    with fitz.open(PDFS / "tlv755p.pdf") as doc:
        p = doc[3]
        heading = p.search_for("5.3 Recommended Operating Conditions")[0]
        words = p.get_text("words")
        vin = next(w for w in words if w[4] == "VIN" and w[1] > heading.y1)
        maximum = next(w for w in words if w[4] == "5.5" and abs(w[1] - vin[1]) < 4)
        p.add_redact_annot(fitz.Rect(maximum[:4]))
        p.apply_redactions(images=0, graphics=0)
        doc.save(changed)
    s = extract_datasheet(changed, TLV)
    assert "vin_rec_max" in s.missing_fields and "vin_rec_max" not in s.params
    assert s.params["vin_abs_max"].value == 6
    assert s.params["vin_rec_min"].value == 1.45
    assert evaluate(s, vin_max_v=5.8).status == REVIEW


def test_real_dropout_table_with_only_typical_dbv_cells_remaining(tmp_path):
    changed = tmp_path / "typical-only-review-copy.pdf"
    with fitz.open(PDFS / "tlv755p.pdf") as doc:
        p = doc[5]
        words = p.get_text("words")
        table = p.find_tables().tables[0]
        max_col = table.rows[0].cells[table.extract()[0].index("MAX")]
        removed = []
        for w in words:
            if not (w[4].isdigit() and max_col[0] < (w[0] + w[2]) / 2 < max_col[2]):
                continue
            same_line = sorted((v for v in words if abs(v[1] - w[1]) < 3), key=lambda v: v[0])
            text = " ".join(v[4] for v in same_line)
            if "3.3V ≤ VOUT < 5.0V" in text and "DYD" not in text:
                p.add_redact_annot(fitz.Rect(w[:4]))
                removed.append(w[4])
        assert removed == ["215", "238"]
        p.apply_redactions(images=0, graphics=0)
        doc.save(changed)
    s = extract_datasheet(changed, TLV)
    p = s.params["dropout_v"]
    assert p.value_type == SpecValueType.TYPICAL and p.value == .150
    assert p.evidence.page == 6 and "150 mV" in p.evidence.quote
    assert "typical values at TJ = 25°C" in p.condition
    assert check(evaluate(s), "dropout").status == REVIEW


def test_json_load_overlay_and_part_revision_binding(tmp_path):
    s = read(TLV)
    path = tmp_path / "evidence.json"
    path.write_text(s.model_dump_json(), encoding="utf-8")
    assert load_evidence_json(path) == s
    item = s.params["vin_rec_max"].model_dump(mode="json")
    overlay = {"part_number": TLV, "params": {"vin_rec_max": item}}
    path.write_text(json.dumps(overlay), encoding="utf-8")
    patched = extract_datasheet(PDFS / "tlv755p.pdf", TLV, evidence_json=path)
    assert patched == s
    incomplete = s.model_copy(deep=True)
    del incomplete.params["vin_rec_max"]
    incomplete.missing_fields.append("vin_rec_max")
    restored = load_evidence_json(path, base=incomplete)
    assert evaluate(restored).status == PASS and restored.missing_fields == []
    assert "[JSON: evidence.json]" in restored.params["vin_rec_max"].evidence.table_or_clause
    assert restored.params["vin_rec_max"].evidence.quote == item["evidence"]["quote"]
    assert "vin_rec_max" in incomplete.missing_fields and "vin_rec_max" not in incomplete.params
    for field, setting in (("part_number", TPS), ("doc_revision", "other revision")):
        path.write_text(json.dumps({**overlay, field: setting}), encoding="utf-8")
        with pytest.raises(ValueError, match="mismatch"):
            load_evidence_json(path, base=s)
    for field, setting in (("quote", ""), ("page", 0), ("part_number", TPS)):
        bad = {**item, "evidence": {**item["evidence"], field: setting}}
        path.write_text(json.dumps({**overlay, "params": {"vin_rec_max": bad}}), encoding="utf-8")
        with pytest.raises(ValueError, match="Invalid JSON evidence"):
            load_evidence_json(path, base=s)
    path.write_text(json.dumps({**overlay, "params": {"vin_rec_max": 6}}), encoding="utf-8")
    with pytest.raises(ValueError):
        load_evidence_json(path, base=s)


def test_borderless_generic_ldo_uses_printed_columns_units_and_exact_ordering_row(tmp_path):
    # A separate, explicitly synthetic layout exercises the generic path without any TI part names.
    path = tmp_path / "layout-fixture.pdf"
    with fitz.open() as doc:
        page = doc.new_page()
        doc.set_metadata({"author": "Layout fixture"})
        def line(y, *columns):
            for x, value in columns:
                if value:
                    page.insert_text((x, y), value, fontsize=8)
        line(25, (48, "EX9-28 fixed-output LDO"), (430, "Rev. B"))
        line(37, (48, "Manufacturer: Layout fixture"))
        line(50, (48, "Ordering Information"))
        line(64, (48, "Orderable Part"), (185, "Output Voltage"), (320, "Package"))
        line(78, (48, "EX9-28"), (185, "2.8 V"), (320, "SOT-23-5"))
        headings = [(48, "Parameter"), (165, "Test conditions"), (365, "Min"),
                    (413, "Typ"), (463, "Max"), (520, "Unit")]
        def row(y, label, cond="", minimum="", typical="", maximum="", unit="V"):
            line(y, (48, label), (165, cond), (365, minimum), (413, typical), (463, maximum), (520, unit))
        line(108, (48, "3.1 Absolute Maximum Ratings"))
        line(124, *headings)
        row(138, "VIN", minimum="-0.2", maximum="7.2")
        line(168, (48, "4.2 Recommended Operating Conditions"))
        line(184, *headings)
        row(198, "VIN Input voltage", minimum="1500", maximum="4900", unit="mV")
        row(205, "VIN Input voltage", "VOUT = 1.8 V", minimum="900", maximum="6500", unit="mV")
        row(212, "IOUT Output current", minimum="0", maximum="0.24", unit="A")
        row(226, "TJ Junction temperature", minimum="-20", maximum="90", unit="°C")
        row(240, "COUT Effective output capacitance", minimum="330", unit="nF")
        line(272, (48, "6.3 Electrical Characteristics"))
        line(288, *headings)
        row(302, "VDO Dropout voltage", "IOUT = 240 mA, VOUT = 2.8 V", typical="136", unit="mV")
        row(316, "VIH", minimum="0.85")
        row(330, "VIL", maximum="0.25")
        line(368, (48, "7 Pin Descriptions"))
        line(382, (48, "Pin"), (145, "Name"), (220, "Description"))
        for i, name in enumerate(["VIN", "GND", "EN", "N/C", "VOUT"], 1):
            line(382 + 14*i, (48, str(i)), (145, name))
        doc.save(path)
    sheet = extract_datasheet(path, "EX9-28")
    assert sheet.doc_revision == "Rev. B" and sheet.params["vout_nom"].value == 2.8
    for field, expected in {"vin_abs_max": 7.2, "vin_rec_min": 1.5, "vin_rec_max": 4.9, "iout_max": 240,
                            "tj_min": -20, "tj_max": 90, "ven_ih_min": .85, "ven_il_max": .25,
                            "cout_min_uf": .33, "dropout_v": .136}.items():
        assert sheet.params[field].value == expected
        assert sheet.params[field].evidence.page == 1
    assert sheet.params["dropout_v"].value_type == SpecValueType.TYPICAL
    assert "240 mA" in sheet.params["dropout_v"].condition
    assert sheet.pinout == {"1": "VIN", "2": "GND", "3": "EN", "4": "NC", "5": "VOUT"}
    assert sheet.params["pinout"].evidence.section == "7 Pin Descriptions"
    assert sheet.manufacturer == "Layout fixture"
    assert sheet.params["vin_rec_max"].evidence.section == "4.2 Recommended Operating Conditions"
    r = evaluate_ldo_substitution(sheet, sheet, board(vout_expected_v=2.8, vin_max_v=4.8))
    assert [c.check_id for c in r.checks if c.status != PASS] == ["dropout"]
    assert r.status == REVIEW


@pytest.mark.parametrize("part,maker,revision,package,pin_page,order_page", [
    (TPS02, "Texas Instruments", "SBVS277C", "SOT-23-5 (DBV)", 3, 32),
    (AP, "Diodes Incorporated", "DS39724 Rev. 2 - 2", "SOT25", 1, 12),
    (RT, "Richtek", "DS9193-18", "SOT-23-5", 2, 1),
    (ME, "Microne", "V14", "SOT23-5", 4, 3),
])
def test_cross_vendor_evidence_belongs_to_part_revision_and_printed_page(part, maker, revision, package,
                                                                        pin_page, order_page):
    sheet = read(part)
    assert (sheet.part_number, sheet.manufacturer, sheet.doc_revision, sheet.package) == (part, maker, revision, package)
    assert "part_number" not in sheet.missing_fields
    assert sheet.params["package_pin_count"].value == 5
    assert sheet.params["package_pin_count"].evidence.page == order_page
    assert sheet.params["pinout"].evidence.page == pin_page
    assert sheet.params["vout_nom"].value == 3.3
    with fitz.open(sheet.datasheet_file) as pdf:
        for p in sheet.params.values():
            ev = p.evidence
            assert (ev.part_number, ev.doc_revision, ev.datasheet_file) == (part, revision, sheet.datasheet_file)
            assert 1 <= ev.page <= len(pdf) and ev.section and ev.table_or_clause and ev.quote
            # In diagrams and merged tables adjacent physical columns can interrupt a
            # sentence in text reading order. Check the printed fragments on the cited page.
            text = pdf[ev.page - 1].get_text(sort=True)
            for token in ev.quote.split():
                assert token in text, (p.name, ev.page, token)


def test_tps7a02_dbv_whole_temperature_band_and_footnoted_load():
    s = read(TPS02)
    assert s.missing_fields == []
    assert s.pinout == {"1": "IN", "2": "GND", "3": "EN", "4": "NC", "5": "OUT"}
    for key, (value, page) in {
        "vout_nom": (3.3, 29), "vin_abs_max": (6.5, 4), "vin_rec_min": (1.5, 5), "vin_rec_max": (6.0, 5),
        "iout_max": (200, 5), "tj_max": (125, 5), "tj_min": (-40, 5), "dropout_v": (.310, 6),
        "ven_ih_min": (1.1, 7), "ven_il_max": (.3, 7), "cout_min_uf": (.5, 5), "cout_nominal_min_uf": (1, 5),
    }.items():
        assert (s.params[key].value, s.params[key].evidence.page) == (value, page)
    drop = s.params["dropout_v"]
    assert drop.value_type == SpecValueType.GUARANTEED_MAX
    assert "3.3 V ≤ VOUT ≤ 5.0 V" in drop.evidence.quote
    assert "P.7 (4)" in drop.evidence.table_or_clause and "IOUT = 200 mA" in drop.condition
    r = evaluate(s, vin_max_v=5.8, iout_max_ma=200)
    assert r.status == PASS and check(r, "dropout").margin == .89


def test_diodes_u7_passes_input_pinout_and_load_with_only_published_limits():
    s = read(AP)
    assert s.pinout == {"1": "VIN", "2": "GND", "3": "EN", "4": "NC", "5": "VOUT"}
    assert s.params["package_pin_count"].evidence.quote == "K : SOT25"
    assert "EN 3 4 NC" in s.params["pinout"].evidence.quote
    assert s.params["vin_rec_min"].value == 2.5 and s.params["vin_abs_max"].value == 6.5
    vin = s.params["vin_rec_max"]
    assert (vin.value, vin.evidence.page, vin.evidence.section, vin.evidence.quote) == (
        6, 3, "Recommended Operating Conditions", "VIN Supply Voltage 2.5 6.0 V")
    assert s.params["iout_max"].value == 600 and "(min.) continuous load current" in s.params["iout_max"].evidence.quote
    assert s.params["dropout_v"].value == .4 and s.params["dropout_v"].evidence.page == 8
    r = evaluate(s, refdes="U7", vin_max_v=5.8, iout_max_ma=600)
    assert check(r, "vin_rec_max").status == PASS and check(r, "vin_rec_max").margin == .20
    assert check(r, "pinout_package").status == check(r, "iout_max").status == PASS
    assert check(r, "dropout").status == check(r, "en_threshold").status == PASS
    # Page 3 only rates ambient temperature for operation. Its absolute TJ must not certify junction margin.
    assert {"tj_min", "tj_max", "cout_min_uf"} <= set(s.missing_fields)
    assert r.status == REVIEW
    hot = check(evaluate(s, ambient_temp_max_c=75), "thermal_tj")
    assert hot.status == REVIEW and hot.missing_evidence == ["candidate.tj_max"]


def test_richtek_bypass_rejects_on_its_own_and_alongside_overvoltage():
    s = read(RT)
    assert s.pinout == {"1": "VIN", "2": "GND", "3": "EN", "4": "BP", "5": "VOUT"}
    assert s.params["pinout"].evidence.quote.startswith("VOUT BP\n5 4")
    assert s.params["iout_max"].value == 300 and s.params["iout_max"].evidence.page == 1
    assert s.params["vin_abs_max"].value == 6 and s.params["vin_rec_min"].value == 2.5
    assert s.params["dropout_v"].value == .300 and "VOUT > 2.8V" in s.params["dropout_v"].condition
    r = evaluate(s, vin_max_v=5.5, iout_max_ma=300)
    pins = check(r, "pinout_package")
    assert r.status == pins.status == REJECT and "NC → BP" in pins.reason
    assert check(r, "vin_rec_max").status == check(r, "iout_max").status == PASS
    u7 = evaluate(s, refdes="U7", vin_max_v=5.80)
    assert {c.check_id for c in u7.checks if c.status == REJECT} == {"pinout_package", "vin_rec_max"}
    assert check(u7, "vin_rec_max").margin == -.30


def test_microne_3v3_typical_and_missing_thermal_data_are_preserved():
    s = read(ME)
    assert s.pinout == {"1": "VIN", "2": "VSS", "3": "CE", "4": "NC", "5": "VOUT"}
    assert s.params["vin_abs_max"].value == 6.5 and s.params["vin_abs_max"].evidence.page == 5
    assert (s.params["vin_rec_min"].value, s.params["vin_rec_max"].value) == (2, 6)
    assert s.params["vin_rec_max"].evidence.quote == "Operating Voltage Range: 2V～6.0V"
    drop = s.params["dropout_v"]
    assert (drop.value, drop.unit, drop.value_type, drop.max_value) == (.260, "V", SpecValueType.TYPICAL, None)
    assert drop.evidence.page == 8 and "VDIF2 IOUT =200mA 260 mV" in drop.evidence.quote
    assert s.params["ven_ih_min"].evidence.page == 8 and s.params["ven_il_max"].evidence.page == 9
    assert s.params["iout_max"].value_type == SpecValueType.TYPICAL
    r = evaluate(s, iout_max_ma=200)
    assert r.status == check(r, "dropout").status == REVIEW
    assert "candidate.dropout_v.guaranteed_max" in check(r, "dropout").missing_evidence
    assert check(r, "pinout_package").status == check(r, "vin_rec_max").status == PASS
    assert "rtheta_ja" not in s.params and "tj_max" not in s.params
    hot = check(evaluate(s, ambient_temp_max_c=60), "thermal_tj")
    assert hot.status == REVIEW and set(hot.missing_evidence) == {"candidate.rtheta_ja", "candidate.tj_max"}


@pytest.mark.parametrize("part,theta,page,basis", [
    (TPS, 187.1, 6, "DBV"), (TPS02, 181.9, 5, "DBV"), (TLV, 231.1, 5, "DBV"),
    ("TLV75533PDYDR", 92.5, 5, "DYD"), (AP, 184, 3, "SOT25"), (RT, 250, 3, "SOT-23-5"),
])
def test_theta_ja_uses_selected_package_and_standard_board_column(part, theta, page, basis):
    p = read(part).params["rtheta_ja"]
    assert (p.value, p.unit, p.evidence.page) == (theta, "°C/W", page)
    assert basis in p.condition and f"{theta:g}" in p.evidence.quote
    if part.startswith("TLV"):
        assert "JEDEC" in p.condition
    assert "rtheta_ja" not in REQUIRED_PARAMS


def test_thermal_reject_even_when_all_nine_electrical_checks_pass():
    r = evaluate(vin_max_v=5.5, iout_max_ma=200, ambient_temp_max_c=85)
    assert len(r.checks) == 10 and all(c.status == PASS for c in r.checks[:-1])
    tj = check(r, "thermal_tj")
    assert r.status == tj.status == REJECT
    assert (tj.title, tj.margin, tj.unit) == ("稳态功耗与结温热裕量 (Tj)", -61.684, "°C")
    assert all(s in tj.formula for s in ("Pd =", "0.44 W", "Tj_est =", "186.684 °C", "tj_max - Tj_est", "-61.684 °C"))
    assert {ev.page for ev in tj.evidence} == {4, 5}


@pytest.mark.parametrize("changes,status,margin", [
    ({"ambient_temp_max_c": 23.316}, PASS, 0),
    ({"ambient_temp_max_c": 23.3160001}, REJECT, -.0000001),
    ({"vin_max_v": 3.0, "ambient_temp_max_c": 40}, PASS, 85),
    ({"iout_max_ma": 0, "ambient_temp_max_c": 125}, PASS, 0),
])
def test_thermal_exact_boundary_and_zero_dissipation(changes, status, margin):
    conditions = {"vin_max_v": 5.5, "iout_max_ma": 200, **changes}
    tj = check(evaluate(**conditions), "thermal_tj")
    assert (tj.status, tj.margin) == (status, margin)


def test_thermal_reports_each_missing_input_and_skips_when_ambient_is_absent():
    s = read(TLV).model_copy(deep=True)
    del s.params["rtheta_ja"]
    no_ambient = evaluate(s)
    assert len(no_ambient.checks) == 9 and no_ambient.status == PASS
    assert no_ambient.max_safe_ambient_c is None and not no_ambient.thermal_evaluated and no_ambient.warnings
    del s.params["tj_max"]
    tj = check(evaluate(s, vin_max_v=None, vout_expected_v=None, iout_max_ma=None,
                        ambient_temp_max_c=float("nan")), "thermal_tj")
    assert tj.status == REVIEW and tj.margin is None
    assert set(tj.missing_evidence) == {"condition.vin_max_v", "condition.vout_expected_v", "condition.iout_max_ma",
                                        "condition.ambient_temp_max_c", "candidate.rtheta_ja", "candidate.tj_max"}


@pytest.mark.parametrize(("strict", "status", "count"), [(False, PASS, 9), (True, REVIEW, 10)])
def test_missing_ambient_reports_scope_ceiling_and_strict_gate(strict, status, count):
    (r,) = evaluate_multi_refdes(read(TPS), read(TLV), [board()], require_thermal_check=strict)
    assert r.status == status and len(r.checks) == count
    assert r.thermal_evaluated is False and r.signoff_scope == "electrical_only_thermal_unverified"
    assert r.max_safe_ambient_c == 25.85 and any("25.85 °C" in w and "量产" in w for w in r.warnings)
    if strict:
        tj = check(r, "thermal_tj")
        assert tj.status == REVIEW and tj.missing_evidence == ["condition.ambient_temp_max_c"]
        assert "0.429 W" in tj.formula and "231.1" in tj.formula


def test_displayed_ambient_ceiling_can_be_entered_verbatim():
    ceiling = evaluate().max_safe_ambient_c
    assert ceiling == 25.85
    rated = evaluate(ambient_temp_max_c=ceiling)
    thermal = check(rated, "thermal_tj")
    assert rated.status == thermal.status == PASS
    assert thermal.margin == 0.0081 and "124.9919 °C" in thermal.formula
    assert evaluate(ambient_temp_max_c=25.86).status == REJECT


def test_thermal_evaluated_means_junction_was_actually_computed():
    measured = evaluate(ambient_temp_max_c=26)
    assert measured.status == REJECT and measured.thermal_evaluated is True
    assert measured.signoff_scope == "electrical_and_thermal" and measured.max_safe_ambient_c == 25.85
    assert measured.warnings == []
    missing = read(TLV).model_copy(deep=True)
    del missing.params["rtheta_ja"]
    unresolved = evaluate(missing, ambient_temp_max_c=25)
    assert unresolved.status == REVIEW and unresolved.thermal_evaluated is False
    assert unresolved.max_safe_ambient_c is None and "rtheta_ja" in unresolved.warnings[0]


def test_thermal_rejects_wrong_units_and_absolute_junction_limit_as_evidence():
    s = read(TLV).model_copy(deep=True)
    s.params["rtheta_ja"].unit = "°C"
    s.params["tj_max"].evidence.section = "Absolute Maximum Ratings"
    tj = check(evaluate(s, ambient_temp_max_c=25), "thermal_tj")
    assert tj.status == REVIEW and set(tj.missing_evidence) == {"candidate.rtheta_ja", "candidate.tj_max"}


@pytest.mark.parametrize("file,part", [
    ("ap2112.pdf", "AP2112K-3.3TRG9"), ("rt9193.pdf", "RT9193-33XB"),
    ("rt9193.pdf", "RT9193-55GB"), ("me6211.pdf", "ME6211C33M5G-BAD"),
])
def test_catalog_requires_supported_full_order_code(file, part):
    s = extract_datasheet(PDFS / file, part)
    assert "part_number" in s.missing_fields and not s.params and not s.pinout


def test_redacted_diodes_cells_do_not_inherit_another_package_or_the_stress_rating(tmp_path):
    path = tmp_path / "regulator.pdf"
    with fitz.open(PDFS / "ap2112.pdf") as pdf:
        p = pdf[2]
        for value in ("184", "6.0"):
            hit, = p.search_for(value)
            p.add_redact_annot(hit)
        p.apply_redactions(images=0, graphics=0)
        pdf.save(path)
    s = extract_datasheet(path, AP)
    assert s.params["vin_abs_max"].value == 6.5 and s.params["vin_rec_min"].value == 2.5
    assert "vin_rec_max" not in s.params and "rtheta_ja" not in s.params


def test_redacted_richtek_bypass_label_never_becomes_nc(tmp_path):
    path = tmp_path / "pin-review.pdf"
    with fitz.open(PDFS / "rt9193.pdf") as pdf:
        p = pdf[1]
        label = min((w for w in p.get_text("words") if w[4] == "BP"), key=lambda w: w[1])
        p.add_redact_annot(fitz.Rect(label[:4]))
        p.apply_redactions(images=0, graphics=0)
        pdf.save(path)
    s = extract_datasheet(path, RT)
    assert not s.pinout and "pinout" in s.missing_fields


def test_redacted_microne_200ma_row_uses_only_the_remaining_3v3_typical(tmp_path):
    path = tmp_path / "grade-review.pdf"
    with fitz.open(PDFS / "me6211.pdf") as pdf:
        p = pdf[7]
        cell, = p.search_for("260")
        p.add_redact_annot(cell)
        p.apply_redactions(images=0, graphics=0)
        pdf.save(path)
    drop = extract_datasheet(path, ME).params["dropout_v"]
    assert (drop.value, drop.value_type, drop.evidence.page) == (.120, SpecValueType.TYPICAL, 8)
    assert "100mA" in drop.condition and "120 mV" in drop.evidence.quote


def test_missing_jedec_dbv_cell_does_not_fall_back_to_evm_or_dyd(tmp_path):
    path = tmp_path / "thermal-review.pdf"
    with fitz.open(PDFS / "tlv755p.pdf") as pdf:
        p = pdf[4]
        cell, = p.search_for("231.1")
        p.add_redact_annot(cell)
        p.apply_redactions(images=0, graphics=0)
        pdf.save(path)
    s = extract_datasheet(path, TLV)
    assert "rtheta_ja" not in s.params and evaluate(s).status == PASS
    tj = check(evaluate(s, ambient_temp_max_c=25), "thermal_tj")
    assert tj.status == REVIEW and tj.missing_evidence == ["candidate.rtheta_ja"]


def test_tps7a02_requires_actual_footnote_current_to_use_its_dropout_limit(tmp_path):
    path = tmp_path / "load-review.pdf"
    with fitz.open(PDFS / "tps7a02.pdf") as pdf:
        p = pdf[6]
        load, = [w for w in p.get_text("words") if w[4] == "200"]
        p.add_redact_annot(fitz.Rect(load[:4]))
        p.apply_redactions(images=0, graphics=0)
        pdf.save(path)
    s = extract_datasheet(path, TPS02)
    assert s.params["dropout_v"].value == .310
    c = check(evaluate(s, iout_max_ma=200), "dropout")
    assert c.status == REVIEW and c.missing_evidence == ["candidate.dropout_v.test_current"]

