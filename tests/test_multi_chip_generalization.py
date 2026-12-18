"""跨厂商、跨品类泛化能力、防幻觉原句回查门控与脏 PCB 容错综合测试。

验证 SpecGuard-EDA 并非绑定单一 TI LDO 芯片，而是可严格泛化至：
1. 三家不同半导体厂商的真实功率 MOSFET PDF（Alpha & Omega AO3400A / Vishay Si2302CDS / Diodes DMG2302U）；
2. 非 TI 厂商 LDO 真实 PDF（Diodes AP2112K-3.3TRG1 在 U7=5.80V 通过；Richtek RT9193-33GB 因 Pin4=BP 被拒）；
3. 防幻觉原句门控（伪造引文、数值不符、绝对最大值冒充推荐工作上限一律被剔除）；
4. 通用 IC 签核引擎（DC-DC / 运放等任意品类约束）；
5. 真实 `.eprj3` 工程的“脏 PCB 待同步差异”预检拦截与原件字节级保全。
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pymupdf
import pytest

from specguard_eda.eco_transaction import (
    check_pending_sch_pcb_sync_drift,
    directory_digest,
    execute_transactional_eco,
)
from specguard_eda.eprj3_parser import load_board_snapshot
from specguard_eda.models import (
    DeviceSpecSheet,
    EvidenceRef,
    GenericConstraint,
    GenericOperatingCondition,
    MosfetOperatingCondition,
    OperatingCondition,
    RefdesSignOffResult,
    SignOffStatus,
    SpecParameter,
    SpecValueType,
)
from specguard_eda.multi_category_signoff import (
    evaluate_generic_substitution,
    evaluate_mosfet_substitution,
    evaluate_multi_mosfet,
)
from specguard_eda.pdf_grounding import (
    extract_mosfet_datasheet,
    search_pdf_evidence,
    verify_grounded_spec_sheet,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DS = REPO_ROOT / "datasheets"
DUAL_LDO_CASE = REPO_ROOT / "cases" / "SpecGuard-DualLDO-Case"


@pytest.mark.parametrize(("name", "expected"), [
    ("ao3400a", {2.5: 48, 4.5: 32, 10: 26.5}),
    ("si2302cds", {2.5: 75, 4.5: 57}),
    ("dmg2302u", {2.5: 120, 4.5: 90}),
])
def test_all_printed_gate_tiers_are_sourced_from_the_max_column(name, expected):
    sheet = extract_mosfet_datasheet(DS / f"{name}.pdf", name)
    assert {t.vgs_test_v: t.rds_on_max_mohm for t in sheet.rds_on_tiers} == expected
    assert sheet.params["rds_on_max"].max_value == expected[4.5]
    with pymupdf.open(sheet.datasheet_file) as doc:
        for t in sheet.rds_on_tiers:
            assert t.rating_basis == SpecValueType.GUARANTEED_MAX and t.page == 2 and t.section
            assert " ".join(t.quote.split()) in " ".join(doc[t.page-1].get_text(sort=True).split())
            assert t.temperature_condition in doc[t.page - 1].get_text(sort=True)
        if name == "ao3400a":
            ten_volt = next(t for t in sheet.rds_on_tiers if t.vgs_test_v == 10)
            hot, = ten_volt.temperature_limits
            assert (ten_volt.temperature_condition, ten_volt.rds_on_max_mohm) == ("TJ=25°C", 26.5)
            assert (hot.tj_c, hot.rds_on_max_mohm) == (125, 38)
            assert hot.quote in " ".join(doc[ten_volt.page - 1].get_text(sort=True).split())


def gate_condition(drive):
    return MosfetOperatingCondition(refdes="Q1", channel="N", vds_max_v=12, vgs_drive_max_v=5,
                                    vgs_drive_min_v=drive, id_max_a=1.2, id_rms_a=1.2)


@pytest.mark.parametrize("ambient", [60, 70])
def test_mosfet_uses_printed_steady_state_column_at_covering_ambient(ambient):
    si = extract_mosfet_datasheet(DS / "si2302cds.pdf", "Si2302CDS")
    assert {(r.param_key, r.temp_c, r.value, r.page) for r in si.ambient_ratings if r.steady_state} == {
        ("id_max", 25, 2.6, 1), ("id_max", 70, 2.1, 1),
        ("pd_max", 25, 0.71, 1), ("pd_max", 70, 0.46, 1),
    }
    cond = gate_condition(3.3).model_copy(update=dict(ambient_temp_max_c=ambient, id_max_a=2.5, id_rms_a=2.5))
    result = evaluate_mosfet_substitution(si, si, cond)
    checks = {c.check_id: c for c in result.checks}
    assert result.status == checks["id_max"].status == checks["rds_on_power"].status == SignOffStatus.REJECT
    assert checks["id_max"].margin == -0.4 and "-0.40 A" in checks["id_max"].formula
    assert checks["rds_on_power"].margin == -0.00875 and "0.46 - 0.46875" in checks["rds_on_power"].formula
    assert "2.1" in checks["id_max"].evidence[0].quote and "70 °C" in checks["id_max"].evidence[0].quote
    assert result.condition.ambient_temp_max_c == ambient
    assert any("正温度系数" in w for w in result.warnings)
    assert result.signoff_scope == "ambient_derated_25c_rdson_unverified"


def test_missing_hot_rating_is_reported_independently_for_id_and_pd():
    si = extract_mosfet_datasheet(DS / "si2302cds.pdf", "Si2302CDS")
    dmg = extract_mosfet_datasheet(DS / "dmg2302u.pdf", "DMG2302U")
    id_tiers = {(r.temp_c, r.value, r.page) for r in dmg.ambient_ratings if r.param_key == "id_max"}
    assert id_tiers == {(25, 4.2, 2), (70, 3.4, 2)}
    for candidate, temp, missing in [(dmg, 70, {"rds_on_power"}), (si, 71, {"id_max", "rds_on_power"})]:
        result = evaluate_mosfet_substitution(si, candidate, gate_condition(3.3).model_copy(update={"ambient_temp_max_c": temp}))
        checks = {c.check_id: c for c in result.checks}
        assert result.status == SignOffStatus.MANUAL_REVIEW
        for key in missing:
            assert checks[key].status == SignOffStatus.MANUAL_REVIEW and checks[key].margin is None
            assert any(f">= {temp} °C" in gap for gap in checks[key].missing_evidence)
        if candidate is dmg:
            assert checks["id_max"].margin == 2.2
    room = evaluate_mosfet_substitution(si, si, gate_condition(3.3))
    assert room.status == SignOffStatus.PASS and "按 25 °C 额定值核算，未做高温降额核验" in room.warnings


def test_registration_cannot_relabel_ambient_or_promote_time_limited_pd():
    pdf = DS / "ao3400a.pdf"
    sheet = extract_mosfet_datasheet(pdf, "AO3400A")
    for r in sheet.ambient_ratings:
        if r.param_key == "pd_max":
            assert not r.steady_state and "≤10s" in r.mounting_note.quote
            r.steady_state = True
        else:
            r.temp_c = 100
    checked, rejected = verify_grounded_spec_sheet(pdf, sheet)
    assert not checked.ambient_ratings and {r["param"] for r in rejected} == {"id_max", "pd_max"}
    checks = evaluate_mosfet_substitution(sheet, checked, gate_condition(3.3)).checks
    assert {c.check_id for c in checks if c.status == SignOffStatus.MANUAL_REVIEW} >= {"id_max", "rds_on_power"}


@pytest.mark.parametrize(("drive", "gate", "resistance", "power", "margin"), [
    (2.5, 2.5, 75, 0.108, 0.602), (3.3, 2.5, 75, 0.108, 0.602),
    (4.4999, 2.5, 75, 0.108, 0.602), (4.5, 4.5, 57, 0.08208, 0.62792),
])
def test_gate_selection_uses_nearest_guaranteed_lower_or_equal(drive, gate, resistance, power, margin):
    si = extract_mosfet_datasheet(DS / "si2302cds.pdf", "Si2302CDS")
    result = evaluate_mosfet_substitution(si, si, gate_condition(drive))
    assert result.status == SignOffStatus.PASS
    power_check = next(c for c in result.checks if c.check_id == "rds_on_power")
    assert power_check.selected_rds_on_tier.vgs_test_v == gate
    assert power_check.selected_rds_on_tier.rds_on_max_mohm == resistance
    assert (power_check.pd_est_w, power_check.margin) == (power, margin)
    assert f"@ VGS={gate:g} V" in power_check.formula and "FR4 board" in power_check.reason
    threshold = next(c for c in result.checks if c.check_id == "vgs_th_turnon")
    assert "250 μA" in threshold.reason and f"@ VGS={gate:g} V" in threshold.reason


@pytest.mark.parametrize("low_tier", ["absent", "typical", "legacy_scalar_only"])
def test_missing_low_gate_guarantee_blocks_even_with_legacy_scalar(low_tier):
    si = extract_mosfet_datasheet(DS / "si2302cds.pdf", "Si2302CDS")
    cand = si.model_copy(deep=True)
    if low_tier == "typical":
        cand.rds_on_tiers[0].rating_basis = SpecValueType.TYPICAL
    else:
        cand.rds_on_tiers = [t for t in cand.rds_on_tiers if t.vgs_test_v > 3.3] if low_tier == "absent" else []
    result = evaluate_mosfet_substitution(si, cand, gate_condition(3.3))
    check = next(c for c in result.checks if c.check_id == "rds_on_power")
    assert result.status == check.status == SignOffStatus.MANUAL_REVIEW
    assert check.margin is check.selected_rds_on_tier is check.pd_est_w is None
    assert any("VGS_test <= 3.3 V" in g for g in check.missing_evidence)


@pytest.mark.parametrize(("caption", "mapping", "expected"), [
    ("1=Source, 2=Gate, 3=Drain", {"1": "S", "2": "G", "3": "D"}, SignOffStatus.REJECT),
    ("D  G  S", {}, SignOffStatus.MANUAL_REVIEW),
    ("1=G, 2=S, 3=D\n1=S, 2=G, 3=D", {}, SignOffStatus.MANUAL_REVIEW),
])
def test_parse_actual_numbered_pins_or_leave_gap(tmp_path, caption, mapping, expected):
    pdf = tmp_path / "pin-fixture.pdf"
    with pymupdf.open() as doc:
        doc.new_page().insert_text((48, 60), "TESTMOS Rev. A N-Channel\nSOT-23 Pin Configuration\nTop View\n" + caption)
        doc.save(pdf)
    cand = extract_mosfet_datasheet(pdf, "TESTMOS")
    assert cand.pinout == mapping
    if mapping:
        assert cand.params["pinout"].evidence.page == 1 and "1=Source" in cand.params["pinout"].evidence.quote
    si = extract_mosfet_datasheet(DS / "si2302cds.pdf", "Si2302CDS")
    result = evaluate_mosfet_substitution(si, cand, gate_condition(3.3))
    assert result.checks[0].status == result.status == expected


def test_registered_sheet_cannot_change_numbered_mapping_or_relabel_a_max_column():
    pdf = DS / "si2302cds.pdf"
    sheet = extract_mosfet_datasheet(pdf, "Si2302CDS")
    sheet.pinout["1"], sheet.pinout["2"] = "S", "G"
    sheet.rds_on_tiers[0].rds_on_max_mohm = 56  # Printed Typ at 2.5 V.
    checked, rejected = verify_grounded_spec_sheet(pdf, sheet.model_dump(mode="json"))
    assert not checked.pinout and {r["param"] for r in rejected} == {"pinout", "rds_on_tiers"}
    power = evaluate_mosfet_substitution(sheet, checked, gate_condition(3.3)).checks[-1]
    assert power.status == SignOffStatus.MANUAL_REVIEW and power.margin is None


def test_numbers_in_an_unrelated_diagram_do_not_ground_an_unnumbered_package(tmp_path):
    path = tmp_path / "two_diagrams.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((90, 60), "SOT-23")
        page.insert_text((90, 100), "G   D   S")
        page.insert_text((90, 140), "Top View")
        for x, num, label in [(360, "1", "G"), (410, "2", "S"), (460, "3", "D")]:
            page.insert_text((x, 440), num, fontsize=8)
            page.insert_text((x, 452), label, fontsize=8)
        doc.save(path)
    candidate = extract_mosfet_datasheet(path, "TEST")
    assert candidate.pinout == {} and "pinout" in candidate.missing_fields


@pytest.mark.parametrize("foreign", ["TO-92", "SO-8", "DFN", "SOT-223", "TO-220", "QFN", "SOT-23-6"])
def test_same_page_numbered_pins_belong_only_to_their_package(tmp_path, foreign):
    pdf = tmp_path / "two-packages.pdf"
    with pymupdf.open(DS / "dmg2302u.pdf") as doc:
        page = doc.new_page()
        page.insert_text((50, 60), "SOT-23 Pin Configuration\nG  S  D\n" + foreign + "\n1=G, 2=S, 3=D")
        doc.save(pdf)
    candidate = extract_mosfet_datasheet(pdf, "DMG2302U")
    assert not candidate.pinout and "pinout" in candidate.missing_fields
    si = extract_mosfet_datasheet(DS / "si2302cds.pdf", "Si2302CDS")
    result = evaluate_mosfet_substitution(si, candidate, gate_condition(3.3))
    assert result.status == SignOffStatus.MANUAL_REVIEW
    assert [c.check_id for c in result.checks if c.status != SignOffStatus.PASS] == ["pinout_package"]


def test_partial_pin_map_is_missing_evidence_even_if_both_partial_maps_match():
    si = extract_mosfet_datasheet(DS / "si2302cds.pdf", "Si2302CDS")
    partial = si.model_copy(deep=True)
    del partial.pinout["3"]
    for original in (si, partial):
        result = evaluate_mosfet_substitution(original, partial, gate_condition(3.3))
        assert result.status == result.checks[0].status == SignOffStatus.MANUAL_REVIEW
        assert "candidate.pinout" in result.checks[0].missing_evidence


def _cite_mechanical_fields(sheet):
    sheet.doc_revision = sheet.doc_revision or "Test A"
    for key, quote in (("package_pin_count", sheet.package), ("pinout", str(sheet.pinout))):
        sheet.params[key] = SpecParameter(
            name=key, value=len(sheet.pinout), unit="pins", value_type=SpecValueType.NOMINAL,
            evidence=EvidenceRef(part_number=sheet.part_number, datasheet_file="fixture", page=1,
                                 section="Pin configuration", doc_revision=sheet.doc_revision, quote=quote),
        )


def test_empty_generic_constraints_cannot_authorize_a_replacement():
    sheet = DeviceSpecSheet(part_number="TEST", package="TEST-PKG", category="GENERIC", pinout={"1": "IN"})
    _cite_mechanical_fields(sheet)
    result = evaluate_generic_substitution(sheet, sheet, GenericOperatingCondition(refdes="U1"))
    assert result.checks[0].status == SignOffStatus.PASS
    assert result.status == result.checks[1].status == SignOffStatus.MANUAL_REVIEW
    assert "未提供任何电气参数约束，不能仅凭封装与引脚签发 PASS" in result.checks[1].missing_evidence


@pytest.mark.parametrize(("spec_value", "spec_unit", "operator", "board_value", "board_unit", "unit", "margin"), [
    (500, "mA", "max_le", 0.6, "A", "A", -0.1),
    (1, "A", "min_ge", 900, "mA", "A", -0.1),
    (1800, "mV", "eq", 1.8, "V", "V", 0),
    (0.5, "W", "max_le", 550, "mW", "W", -0.05),
    (50, "mΩ", "max_le", 0.055, "Ω", "Ω", -0.005),
    (100, "nF", "eq", 0.1, "µF", "F", 0),
    (1000, "pF", "min_ge", 0.001, "uF", "F", 0),
    (16, "MHz", "max_le", 16500, "kHz", "Hz", -500000),
    (85, "℃", "min_ge", 84.99, "°C", "°C", -0.01),
    (500, "mA", "max_le", 0.6, "V", None, None),
    (500, "unknown", "max_le", 0.6, "unknown", None, None),
])
def test_generic_constraints_compare_physical_units(spec_value, spec_unit, operator, board_value, board_unit, unit, margin):
    sheet = DeviceSpecSheet(part_number="IC", doc_revision="Test A", package="DIP", pinout={"1": "OUT"})
    sheet.params["rating"] = SpecParameter(
        name="rating", value=spec_value, unit=spec_unit, value_type=SpecValueType.NOMINAL,
        evidence=EvidenceRef(part_number="IC", datasheet_file="fixture", page=1, section="Operating Conditions",
                             doc_revision="Test A", quote=f"Rating {spec_value} {spec_unit}"))
    con = GenericConstraint(param_key="rating", title="board limit", operator=operator, board_value=board_value, unit=board_unit)
    _cite_mechanical_fields(sheet)
    result = evaluate_generic_substitution(sheet, sheet, GenericOperatingCondition(refdes="U1", constraints=[con]))
    check = result.checks[-1]
    assert check.margin == margin
    if margin is None:
        assert result.status == check.status == SignOffStatus.MANUAL_REVIEW and check.missing_evidence
    else:
        assert result.status == check.status == (SignOffStatus.REJECT if margin < 0 else SignOffStatus.PASS)
        assert check.unit == unit
    if spec_unit == "mA" and board_unit == "A":
        assert "0.5 - 0.6 = -0.10 A" in check.formula
        # A separate absolute ceiling uses the same conversion when the recommended limit is missing.
        con.param_key, con.abs_max_param_key = "missing_recommended", "rating"
        absolute = evaluate_generic_substitution(sheet, sheet, GenericOperatingCondition(refdes="U1", constraints=[con]))
        assert absolute.status == SignOffStatus.REJECT and absolute.checks[-1].margin == -0.1
        con.unit = "V"
        assert evaluate_generic_substitution(sheet, sheet, GenericOperatingCondition(refdes="U1", constraints=[con])).status == SignOffStatus.MANUAL_REVIEW


@pytest.mark.parametrize("field", ["package_pin_count", "pin_count", "package"])
def test_mechanical_constraint_alone_cannot_sign_off_an_ic(field):
    sheet = DeviceSpecSheet(part_number="IC", doc_revision="Test A", package="SOT-23-5", pinout={str(n): f"P{n}" for n in range(1, 6)})
    sheet.params[field] = SpecParameter(name=field, value=5, unit="pins", value_type=SpecValueType.NOMINAL,
        evidence=EvidenceRef(part_number="IC", datasheet_file="fixture", page=1, section="Package",
                             doc_revision="Test A", quote="5 pins"))
    con = GenericConstraint(param_key=field, operator="eq", board_value=5, unit="pins", title=field)
    _cite_mechanical_fields(sheet)
    result = evaluate_generic_substitution(sheet, sheet, GenericOperatingCondition(refdes="U1", constraints=[con]))
    assert result.status == SignOffStatus.MANUAL_REVIEW
    assert [(c.check_id, c.missing_evidence[0]) for c in result.checks if c.missing_evidence] == [
        ("electrical_constraints", "condition.constraints")]
    assert result.checks[-1].status == SignOffStatus.PASS


def test_real_three_vendor_mosfet_pdfs_extract_cleanly_and_signoff():
    ao = extract_mosfet_datasheet(DS / "ao3400a.pdf", "AO3400A")
    si = extract_mosfet_datasheet(DS / "si2302cds.pdf", "Si2302CDS-T1-GE3")
    dmg = extract_mosfet_datasheet(DS / "dmg2302u.pdf", "DMG2302U-7")

    for sheet in (ao, si, dmg):
        assert sheet.package == "SOT-23-3"
    assert si.missing_fields == [] and si.pinout == {"1": "G", "2": "S", "3": "D"}
    assert si.params["pinout"].evidence.page == 1
    assert all(not s.pinout and s.missing_fields == ["pinout"] for s in (ao, dmg))

    assert ao.params["vds_max"].value == 30.0
    assert si.params["vds_max"].value == 20.0
    assert si.params["rds_on_max"].value == 57.0
    assert dmg.params["vds_max"].value == 20.0
    assert dmg.params["rds_on_max"].value == 90.0

    # 同板双 MOSFET：Q1 (12V/1.2A) 缺原件脚序，Q2 (24V/1.2A) 因 VDS_max=20V REJECT (-4.00V)
    results = evaluate_multi_mosfet(
        ao,
        si,
        [
            MosfetOperatingCondition(
                refdes="Q1", channel="N", vds_max_v=12.0, vgs_drive_max_v=5.0,
                vgs_drive_min_v=3.3, id_max_a=1.2, id_rms_a=1.2, source_note="12v_switch",
            ),
            MosfetOperatingCondition(
                refdes="Q2", channel="N", vds_max_v=24.0, vgs_drive_max_v=5.0,
                vgs_drive_min_v=3.3, id_max_a=1.2, id_rms_a=1.2, source_note="24v_switch",
            ),
        ],
    )
    assert {r.refdes: r.status for r in results} == {"Q1": SignOffStatus.MANUAL_REVIEW, "Q2": SignOffStatus.REJECT}
    q2_vds = next(c for c in results[1].checks if c.check_id == "vds_max")
    assert q2_vds.status == SignOffStatus.REJECT
    assert q2_vds.margin == -4.0

    # 沟道极性冲突（需要 P-Channel，候选为 N-Channel）必须 REJECT
    p_conflict = evaluate_mosfet_substitution(
        ao,
        si,
        MosfetOperatingCondition(
            refdes="Q3", channel="P", vds_max_v=12.0, vgs_drive_max_v=5.0,
            vgs_drive_min_v=3.3, id_max_a=1.0, id_rms_a=1.0,
        ),
    )
    assert p_conflict.status == SignOffStatus.REJECT
    assert any(c.check_id == "channel_polarity" and c.status == SignOffStatus.REJECT for c in p_conflict.checks)

    # 栅极驱动低于 VGS(th)_max 必须 REJECT
    low_gate = evaluate_mosfet_substitution(
        ao,
        si,
        MosfetOperatingCondition(
            refdes="Q4", channel="N", vds_max_v=12.0, vgs_drive_max_v=5.0,
            vgs_drive_min_v=0.80, id_max_a=1.0, id_rms_a=1.0,
        ),
    )
    assert low_gate.status == SignOffStatus.REJECT
    assert any(c.check_id == "vgs_th_turnon" and c.status == SignOffStatus.REJECT for c in low_gate.checks)


def test_universal_pdf_grounding_verifies_diodes_ap2112_and_blocks_hallucinations():
    # 1. 通用 PDF 检索可命中 Diodes AP2112 与 Richtek RT9193 的真实页码
    ap_search = search_pdf_evidence(DS / "ap2112.pdf")
    rt_search = search_pdf_evidence(DS / "rt9193.pdf")
    assert ap_search["ok"] and 3 in ap_search["returned_pages"]
    assert rt_search["ok"] and 3 in rt_search["returned_pages"]

    # 2. 对 AP2112K-3.3TRG1 提交真实引文 + 3 条蓄意造假/越界引文，验证门控精准放行真值、剔除假值
    ap_pdf = str(DS / "ap2112.pdf")
    raw_ap = DeviceSpecSheet(
        part_number="AP2112K-3.3TRG1",
        manufacturer="Diodes Incorporated",
        package="SOT-23-5",
        doc_revision="DS39724 Rev. 2 - 2",
        pinout={"1": "VIN", "2": "GND", "3": "EN", "4": "NC", "5": "VOUT"},
        params={
            # 真实存在：P.3 Absolute Maximum Ratings VCC=6.5V
            "vin_abs_max": SpecParameter(
                name="vin_abs_max", value=6.5, max_value=6.5, unit="V",
                value_type=SpecValueType.GUARANTEED_MAX,
                evidence=EvidenceRef(
                    part_number="AP2112K-3.3TRG1", datasheet_file=ap_pdf,
                    doc_revision="DS39724 Rev. 2 - 2", section="Absolute Maximum Ratings",
                    page=3, quote="VCC Power Supply Voltage 6.5 V",
                ),
            ),
            # 真实存在：P.3 Recommended Operating Conditions VIN max = 6.0V（P.7 Line Regulation 3.6V <= VIN <= 6V）
            "vin_rec_max": SpecParameter(
                name="vin_rec_max", value=6.0, max_value=6.0, unit="V",
                value_type=SpecValueType.GUARANTEED_MAX,
                evidence=EvidenceRef(
                    part_number="AP2112K-3.3TRG1", datasheet_file=ap_pdf,
                    doc_revision="DS39724 Rev. 2 - 2", section="Recommended Operating Conditions",
                    page=7, quote="3.6V ≤ VIN ≤ 6V, IOUT = 30mA",
                ),
            ),
            # 造假 1：原句在 P.3 根本不存在（模型幻觉）
            "fake_quote_param": SpecParameter(
                name="fake_quote_param", value=999.0, max_value=999.0, unit="mA",
                value_type=SpecValueType.GUARANTEED_MAX,
                evidence=EvidenceRef(
                    part_number="AP2112K-3.3TRG1", datasheet_file=ap_pdf,
                    doc_revision="DS39724 Rev. 2 - 2", section="Recommended Operating Conditions",
                    page=3, quote="Totally Hallucinated Output Current 999 mA",
                ),
            ),
            # 造假 2：原句真实存在，但数值被篡改（原句是 6.5V，篡改成 12.0V）
            "tampered_num_param": SpecParameter(
                name="tampered_num_param", value=12.0, max_value=12.0, unit="V",
                value_type=SpecValueType.GUARANTEED_MAX,
                evidence=EvidenceRef(
                    part_number="AP2112K-3.3TRG1", datasheet_file=ap_pdf,
                    doc_revision="DS39724 Rev. 2 - 2", section="Absolute Maximum Ratings",
                    page=3, quote="VCC Power Supply Voltage 6.5 V",
                ),
            ),
            # 造假 3：企图把 Absolute Maximum Ratings 章节冒充为 iout_max 推荐参数
            "iout_max": SpecParameter(
                name="iout_max", value=6.5, max_value=6.5, unit="mA",
                value_type=SpecValueType.GUARANTEED_MAX,
                evidence=EvidenceRef(
                    part_number="AP2112K-3.3TRG1", datasheet_file=ap_pdf,
                    doc_revision="DS39724 Rev. 2 - 2", section="Absolute Maximum Ratings",
                    page=3, quote="VCC Power Supply Voltage 6.5 V",
                ),
            ),
        },
    )

    verified, rejected = verify_grounded_spec_sheet(DS / "ap2112.pdf", raw_ap)
    assert "vin_abs_max" in verified.params
    assert "vin_rec_max" in verified.params
    rejected_keys = {item["param"] for item in rejected}
    assert rejected_keys == {"fake_quote_param", "tampered_num_param", "iout_max"}
    assert "fake_quote_param" in verified.missing_fields
    assert "iout_max" in verified.missing_fields

    # 3. 通用签核：用 AP2112K-3.3TRG1 核验 U7 (VIN_max=5.80V) -> PASS (+0.20V)，并用 Richtek RT9193 Pin4=BP 触发 REJECT
    orig_ldo = DeviceSpecSheet(
        part_number="TPS7A2033PDBVR",
        package="SOT-23-5",
        pinout={"1": "IN", "2": "GND", "3": "EN", "4": "NC", "5": "OUT"},
    )
    _cite_mechanical_fields(orig_ldo)
    _cite_mechanical_fields(verified)
    u7_ap = evaluate_generic_substitution(
        orig_ldo,
        verified,
        GenericOperatingCondition(
            refdes="U7",
            constraints=[
                GenericConstraint(
                    param_key="vin_rec_max", title="推荐输入电压上限",
                    operator="max_le", board_value=5.80, unit="V", abs_max_param_key="vin_abs_max",
                ),
            ],
            source_note="u7_5v80_alt_diodes_ap2112",
        ),
    )
    assert u7_ap.status == SignOffStatus.PASS
    assert u7_ap.checks[1].margin == 0.2

    # Richtek RT9193-33GB：Pin 4 为 BP（参考噪声旁路）而非 NC，且推荐上限 5.5V -> 双重 REJECT
    rt_sheet = DeviceSpecSheet(
        part_number="RT9193-33GB", doc_revision="DS9193-18",
        package="SOT-23-5",
        pinout={"1": "VIN", "2": "GND", "3": "EN", "4": "BP", "5": "VOUT"},
        params={
            "vin_rec_max": SpecParameter(
                name="vin_rec_max", value=5.5, max_value=5.5, unit="V",
                value_type=SpecValueType.GUARANTEED_MAX,
                evidence=EvidenceRef(
                    part_number="RT9193-33GB", datasheet_file=str(DS / "rt9193.pdf"),
                    doc_revision="DS9193-18", section="Recommended Operating Conditions",
                    page=4, quote="VIN = 3V to 5.5V, Shutdown",
                ),
            ),
        },
    )
    rt_verified, rt_rej = verify_grounded_spec_sheet(DS / "rt9193.pdf", rt_sheet)
    assert rt_rej == []
    _cite_mechanical_fields(rt_verified)
    u7_rt = evaluate_generic_substitution(
        orig_ldo,
        rt_verified,
        GenericOperatingCondition(
            refdes="U7",
            constraints=[
                GenericConstraint(param_key="vin_rec_max", title="推荐输入电压上限", operator="max_le", board_value=5.80, unit="V"),
            ],
        ),
    )
    assert u7_rt.status == SignOffStatus.REJECT
    assert any(c.check_id == "pinout_package" and c.status == SignOffStatus.REJECT for c in u7_rt.checks)
    assert any(c.check_id == "vin_rec_max" and c.status == SignOffStatus.REJECT and c.margin == -0.3 for c in u7_rt.checks)


def test_dirty_pcb_pending_diff_is_intercepted_before_eco(tmp_path: Path):
    if not DUAL_LDO_CASE.is_dir():
        return
    dirty_proj = tmp_path / "Dirty_DualLDO"
    shutil.copytree(DUAL_LDO_CASE, dirty_proj)
    # 故意篡改原理图 P1.esch2 中的器件名而不更新 PCB，制造真实“脏 PCB 未同步差异”
    esch = dirty_proj / "sch" / "Schematic1" / "P1.esch2"
    txt = esch.read_text(encoding="utf-8")
    assert "TPS7A2033PDBVR" in txt
    esch.write_text(txt.replace("TPS7A2033PDBVR", "TPS7A2033_DIRTY_UNSYNCED"), encoding="utf-8")

    snap = load_board_snapshot(dirty_proj)
    drifts = check_pending_sch_pcb_sync_drift(snap)
    assert any(d["kind"] == "DEVICE_MISMATCH_BEFORE_ECO" for d in drifts)

    orig_digest = directory_digest(dirty_proj)
    fake_pass = RefdesSignOffResult(
        refdes="U3", original_part="TPS7A2033PDBVR", candidate_part="TLV75533PDBVR",
        status=SignOffStatus.PASS, summary="PASS",
        condition=OperatingCondition(refdes="U3", vin_max_v=5.25),
    )
    report = execute_transactional_eco(
        original_project_dir=dirty_proj,
        signoff_results=[fake_pass],
        candidate_lcsc_or_name="C404027",
        sandbox_root=tmp_path / "sandboxes",
        dry_run=False,
    )
    assert report.success is False
    assert report.rolled_back is True
    assert report.precheck_clean is False
    assert any("预检拦截" in e for e in report.errors)
    assert directory_digest(dirty_proj) == orig_digest


def test_case3_heldout_microne_me6211_board_independent_generalization():
    """G4 留出泛化复测：国产微盟 ME6211C33M5G-N (C82942) 实板 + 官方 V14 手册多候选对比验证。"""
    from specguard_eda.datasheet_evidence import extract_datasheet
    from specguard_eda.eprj3_parser import locate_refdes_context
    from specguard_eda.signoff_engine import evaluate_ldo_substitution

    c3_dir = REPO_ROOT / "cases" / "Case3_HeldOut_Domestic_LDO_Board"
    me_pdf = DS / "me6211.pdf"
    assert c3_dir.is_dir() and me_pdf.is_file()

    snap = load_board_snapshot(c3_dir)
    ctx = locate_refdes_context(snap, "U1")
    assert (ctx.supply_net, ctx.output_net, ctx.en_net, ctx.gnd_net) == ("VIN_5V", "VDD_3V3", "EN", "GND")
    assert snap.components["U1"].lcsc_part == "C82942"

    # 1. 从官方 me6211.pdf (V14) 构建带真实页码与原句的微盟规格，并通过确定性防幻觉原句门控核验
    me_raw = DeviceSpecSheet(
        part_number="ME6211C33M5G-N",
        manufacturer="MICRONE",
        package="SOT-23-5",
        doc_revision="V14",
        datasheet_file=str(me_pdf),
        pinout={"1": "VIN", "2": "VSS", "3": "CE", "4": "NC", "5": "VOUT"},
        params={
            "vout_nom": SpecParameter(
                name="vout_nom", value=3.3, unit="V", value_type=SpecValueType.NOMINAL,
                evidence=EvidenceRef(
                    part_number="ME6211C33M5G-N", datasheet_file=str(me_pdf), doc_revision="V14",
                    section="Selection Guide", page=3, quote="ME6211C33M5G Enable can be set 3.3V SOT23-5",
                ),
            ),
            "vin_abs_max": SpecParameter(
                name="vin_abs_max", value=6.5, max_value=6.5, unit="V", value_type=SpecValueType.GUARANTEED_MAX,
                evidence=EvidenceRef(
                    part_number="ME6211C33M5G-N", datasheet_file=str(me_pdf), doc_revision="V14",
                    section="Absolute Maximum Ratings", page=5, quote="Input Voltage VIN 6.5 V",
                ),
            ),
            "vin_rec_max": SpecParameter(
                name="vin_rec_max", value=6.0, max_value=6.0, unit="V", value_type=SpecValueType.GUARANTEED_MAX,
                evidence=EvidenceRef(
                    part_number="ME6211C33M5G-N", datasheet_file=str(me_pdf), doc_revision="V14",
                    section="Recommended Operating Conditions", page=1, quote="Operating Voltage Range: 2V～6.0V",
                ),
            ),
            "dropout_v": SpecParameter(
                name="dropout_v", value=0.100, unit="V", value_type=SpecValueType.TYPICAL,
                condition="IOUT = 100mA",
                evidence=EvidenceRef(
                    part_number="ME6211C33M5G-N", datasheet_file=str(me_pdf), doc_revision="V14",
                    section="Features", page=1, quote="Dropout Voltage: 100mV@ IOUT =100mA",
                ),
            ),
            "pinout": SpecParameter(
                name="pinout", value=5.0, unit="pins", value_type=SpecValueType.NOMINAL,
                evidence=EvidenceRef(
                    part_number="ME6211C33M5G-N", datasheet_file=str(me_pdf), doc_revision="V14",
                    section="Pin Configuration", page=4, quote="ME6211CXXG/ ME6211HXXG",
                ),
            ),
            "package_pin_count": SpecParameter(
                name="package_pin_count", value=5.0, unit="pins", value_type=SpecValueType.NOMINAL,
                evidence=EvidenceRef(
                    part_number="ME6211C33M5G-N", datasheet_file=str(me_pdf), doc_revision="V14",
                    section="Pin Configuration", page=4, quote="SOT23-5/SOT353",
                ),
            ),
        },
    )
    me_sheet, rejected_claims = verify_grounded_spec_sheet(me_pdf, me_raw)
    assert rejected_claims == [], f"ME6211 真实引文意外被拒: {rejected_claims}"

    # 2. 独立工况 A：U1 (ME6211C33M5G-N) -> TI TLV75533PDBVR，5.20V 轨 -> 预期 PASS (+0.30V)
    tlv = extract_datasheet(DS / "tlv755p.pdf", "TLV75533PDBVR")
    cond_pass = OperatingCondition(
        refdes="U1", vin_min_v=4.6, vin_max_v=5.20, vout_expected_v=3.3, iout_max_ma=200.0,
        en_high_min_v=1.8, en_low_max_v=0.15, cout_nominal_uf=2.2, cout_effective_uf=1.4,
        source_note="case3_heldout_5v20_rail",
    )
    res_pass = evaluate_ldo_substitution(me_sheet, tlv, cond_pass, ctx)
    assert res_pass.status == SignOffStatus.PASS
    vin_ck = next(c for c in res_pass.checks if c.check_id == "vin_rec_max")
    assert vin_ck.margin == 0.3

    # 3. 独立工况 B：同一候选 TLV75533PDBVR 在 5.75V 轨 -> 预期 REJECT (-0.25V)
    cond_rej = cond_pass.model_copy(update={"vin_max_v": 5.75, "source_note": "case3_heldout_5v75_surge"})
    res_rej = evaluate_ldo_substitution(me_sheet, tlv, cond_rej, ctx)
    assert res_rej.status == SignOffStatus.REJECT
    assert next(c for c in res_rej.checks if c.check_id == "vin_rec_max").margin == -0.25

    # 4. 反向评估：将仅提供典型压差的 ME6211C33M5G-N 作为候选料 -> 必然触发 MANUAL_REVIEW（绝不将典型值当保证上限）
    # 实板仍装有微盟 C82942，反向假设的 TLV 原件与它不符。将板级拒绝与纯手册缺证分别验证。
    bound_reverse = evaluate_ldo_substitution(tlv, me_sheet, cond_pass, ctx)
    assert bound_reverse.status == SignOffStatus.REJECT
    assert any(c.check_id == "board_provenance" and "C82942" in c.reason for c in bound_reverse.checks)
    res_typ_only = evaluate_ldo_substitution(tlv, me_sheet, cond_pass)
    assert res_typ_only.status == SignOffStatus.MANUAL_REVIEW
    drop_ck = next(c for c in res_typ_only.checks if c.check_id == "dropout")
    assert "candidate.dropout_v.guaranteed_max" in drop_ck.missing_evidence
