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


def test_real_three_vendor_mosfet_pdfs_extract_cleanly_and_signoff():
    ao = extract_mosfet_datasheet(DS / "ao3400a.pdf", "AO3400A")
    si = extract_mosfet_datasheet(DS / "si2302cds.pdf", "Si2302CDS-T1-GE3")
    dmg = extract_mosfet_datasheet(DS / "dmg2302u.pdf", "DMG2302U-7")

    for sheet in (ao, si, dmg):
        assert sheet.missing_fields == [], f"{sheet.part_number} 意外缺证: {sheet.missing_fields}"
        assert sheet.package == "SOT-23-3"
        assert sheet.pinout == {"1": "G", "2": "S", "3": "D"}

    assert ao.params["vds_max"].value == 30.0
    assert si.params["vds_max"].value == 20.0
    assert si.params["rds_on_max"].value == 57.0
    assert dmg.params["vds_max"].value == 20.0
    assert dmg.params["rds_on_max"].value == 90.0

    # 同板双 MOSFET：Q1 (12V/1.2A) PASS，Q2 (24V/1.2A) 因 VDS_max=20V REJECT (-4.00V)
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
    assert {r.refdes: r.status for r in results} == {"Q1": SignOffStatus.PASS, "Q2": SignOffStatus.REJECT}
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
        part_number="RT9193-33GB",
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
    res_typ_only = evaluate_ldo_substitution(tlv, me_sheet, cond_pass, ctx)
    assert res_typ_only.status == SignOffStatus.MANUAL_REVIEW
    drop_ck = next(c for c in res_typ_only.checks if c.check_id == "dropout")
    assert "candidate.dropout_v.guaranteed_max" in drop_ck.missing_evidence
