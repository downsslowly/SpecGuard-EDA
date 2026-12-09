"""针对 .eprj3 整目录解析、位号上下文定位、防旁改 Diff 与事务沙箱保全的实测单元测试。"""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import shutil

import pytest

from specguard_eda.cli_bridge import LcedaCliBridge, LcedaCliError
from specguard_eda.eprj3_parser import (
    diff_board_snapshots,
    load_board_snapshot,
    locate_refdes_context,
)
from specguard_eda.eco_transaction import (
    check_pending_sch_pcb_sync_drift,
    directory_digest,
    execute_transactional_eco,
    render_eco_markdown,
)
from specguard_eda.models import (
    OperatingCondition,
    RefdesSignOffResult,
    SignOffStatus,
)

SAMPLE_555_DIR = Path(r"D:\Backup\Documents\LCEDA-Pro\projects\锂电TypeC-555呼吸灯板")
OFFICIAL_EXAMPLE_DIR = Path(r"D:\JLC-AI-Competition\skills\easyeda-eprj3\example\eprj3-example")


class RecordingBridge(LcedaCliBridge):
    """Same page names on both boards, with the nontarget PCB listed first."""
    def __init__(self):
        self.operations = []
        self.closed = []
        self.pcbs = [{"uuid": "pa", "name": "MainPCB", "title": "Main layout", "parentBoardName": "Main"},
                     {"uuid": "pb", "name": "AuxPCB", "title": "Aux layout", "parentBoardName": "Aux"}]

    def open_project(self, *_args, **_kwargs):
        return {"sessionId": "reopened"}

    def close_session(self, session_id, destroy=True):
        self.closed.append(session_id)

    def invoke(self, session_id, code, args_obj=None, timeout_ms=60000):
        if "getAllPcbsInfo" in code:
            return {"pcbs": self.pcbs, "schematics": [
                {"uuid": "sa", "name": "Control", "parentBoardName": "Main"},
                {"uuid": "sb", "name": "Control", "parentBoardName": "Aux"}],
                "pages": [{"uuid": "page-a", "name": "P1", "parentSchematicUuid": "sa"},
                          {"uuid": "page-b", "name": "P1", "parentSchematicUuid": "sb"}]}
        self.operations.append((session_id, args_obj["pcbUuid"], args_obj["schObj"]["uuid"], args_obj["pageObj"]["uuid"]))
        return {"pcbUuid": args_obj["pcbUuid"]}


@pytest.mark.parametrize("selector", ["Aux", "AuxPCB", "Aux layout", "pb"])
def test_cli_selects_exact_board_before_writes_and_after_reopen(selector):
    bridge = RecordingBridge()
    bridge.replace_component_and_sync("editing", "Control", "P1", "comp", "lib", "part", board_name=selector)
    bridge.pcbs.reverse()
    bridge.audit_reopened_project("project.eprj3", "Control", "P1", board_name=selector)
    assert bridge.operations == [("editing", "pb", "sb", "page-b"), ("reopened", "pb", "sb", "page-b")]
    assert bridge.closed == ["reopened"]


@pytest.mark.parametrize("selector", [None, "", "Au", "aux", "duplicate"])
def test_cli_missing_or_ambiguous_board_stops_before_document_open(selector):
    bridge = RecordingBridge()
    for pcb in bridge.pcbs:
        pcb["title"] = "duplicate"
    with pytest.raises(LcedaCliError, match="PCB"):
        bridge.replace_component_and_sync("editing", "Control", "P1", "comp", "lib", "part", board_name=selector)
    with pytest.raises(LcedaCliError, match="PCB"):
        bridge.audit_reopened_project("project.eprj3", "Control", "P1", board_name=selector)
    assert not bridge.operations and bridge.closed == ["reopened"]


def test_two_board_index_binds_snapshot_transaction_and_reopen_to_same_pcb(tmp_path):
    case_dir = Path(__file__).resolve().parents[1] / "cases"
    first = case_dir / "Case2_Dual_MOSFET_LoadSwitch_Board"
    second = case_dir / "Case1_Industrial_DualLDO_Board"
    project = tmp_path / "two_boards"
    shutil.copytree(first, project)
    index = next(project.glob("*.eprj3"))
    combined = json.loads(index.read_text("utf-8"))
    extra = json.loads(next(second.glob("*.eprj3")).read_text("utf-8"))["profile"]
    board_id, owner = next(iter(extra["boards"].items()))
    pcb_id, pcb = next(iter(extra["pcbs"].items()))
    owner["title"], pcb["title"] = "Regulators", "LayoutB"
    # Both boards have native Schematic1/P1 names. Disk folder names are not editor identities.
    for key in ("boards", "schematics", "sheets", "pcbs"):
        combined["profile"][key].update(extra[key])
    index.write_text(json.dumps(combined), encoding="utf-8")
    shutil.copytree(second / "sch/Schematic1", project / "sch/SchematicB")
    shutil.copy2(second / "pcb/PCB1.epcb2", project / "pcb/LayoutB.epcb2")
    for selector in ("Regulators", board_id, "LayoutB", pcb_id):
        snapshot = load_board_snapshot(project, selector)
        assert snapshot.pcb_uuid == pcb_id and snapshot.board_name == "Regulators"
        assert set(snapshot.components) == set(snapshot.pcb_components)
        assert "U3" in snapshot.components and "Q1" not in snapshot.components
    for selector in (None, "MissingBoard"):
        with pytest.raises(ValueError, match="PCB"):
            execute_transactional_eco(project, [], "part", tmp_path / "eco", board_name=selector)
    assert not (tmp_path / "eco").exists()

    bound = []
    class TransactionBridge(RecordingBridge):
        def doctor(self):
            return {"ok": True, "value": {"connected": True}}

        def lookup_lcsc_device(self, *_):
            return {"libraryUuid": "lib", "name": "TLV75533PDBVR", "supplierId": "C404027"}

        def replace_component_and_sync(self, **kw):
            bound.append((kw["board_name"], kw["schematic_name"]))
            return {"replaced": True}

        def format_validate(self, _):
            return {"ok": True, "value": {"ok": True}}

        def audit_reopened_project(self, _, **kw):
            bound.append((kw["board_name"], kw["schematic_name"]))
            return {"pcbState": "passed"}

    result = RefdesSignOffResult(refdes="U3", original_part="TPS7A2033PDBVR", candidate_part="TLV75533PDBVR",
                                 status=SignOffStatus.PASS, summary="fixture", condition=OperatingCondition(refdes="U3"))
    audit = execute_transactional_eco(project, [result], "C404027", tmp_path / "eco",
                                      board_name="Regulators", cli_bridge=TransactionBridge())
    assert bound == [(pcb_id, "Schematic1"), (pcb_id, "Schematic1")]
    assert audit.rolled_back and audit.diffs["original_digest_unchanged"]  # mock never performed the replacement


def test_multiple_pcbs_without_native_parent_cannot_bind_an_unrelated_schematic():
    bridge = RecordingBridge()
    del bridge.pcbs[1]["parentBoardName"]
    with pytest.raises(LcedaCliError, match="所属板"):
        bridge.replace_component_and_sync("editing", "Control", "P1", "comp", "lib", "part", board_name="pb")
    assert not bridge.operations


@pytest.mark.skipif(not SAMPLE_555_DIR.is_dir(), reason="本地 555 样板工程不存在")
def test_load_real_555_eprj3_isolates_instances_from_libraries() -> None:
    snap = load_board_snapshot(SAMPLE_555_DIR)
    assert snap.project_name == "锂电TypeC-555呼吸灯板"
    assert snap.board_name == "Board1"
    # 必须严格分离 24 颗板上真实器件，绝不混入图框/网络符号/库定义
    assert len(snap.components) == 24
    assert len(snap.pcb_components) == 24
    assert "U1" in snap.components and "U2" in snap.components
    assert snap.components["U1"].device_name == "TP4056-42-ESOP8"
    assert snap.components["U1"].lcsc_part == "C16581"
    assert snap.components["U2"].device_name == "TLC555CDR"
    assert snap.components["U2"].lcsc_part == "C6986"

    # 验证 PCB 权威 PAD_NET 映射完整
    assert snap.pcb_components["U1"].pad_nets.get("4") == "VBUS_5V"
    assert snap.pcb_components["U1"].pad_nets.get("5") == "VBAT"
    assert snap.pcb_components["U2"].pad_nets.get("8") == "VDD"
    assert snap.pcb_components["U2"].pad_nets.get("1") == "GND"

    # 干净工程预检不应误报脏 PCB
    assert check_pending_sch_pcb_sync_drift(snap) == []


@pytest.mark.skipif(not SAMPLE_555_DIR.is_dir(), reason="本地 555 样板工程不存在")
def test_locate_refdes_context_finds_supply_and_caps() -> None:
    snap = load_board_snapshot(SAMPLE_555_DIR)
    ctx_u2 = locate_refdes_context(snap, "U2")
    assert ctx_u2.supply_net == "VDD"
    assert ctx_u2.gnd_net == "GND"
    cap_refs = {c["refdes"] for c in ctx_u2.associated_caps}
    assert {"C3", "C4"}.issubset(cap_refs)


@pytest.mark.skipif(not OFFICIAL_EXAMPLE_DIR.is_dir(), reason="官方 eprj3-example 不存在")
def test_load_official_example_captures_routing_digest() -> None:
    snap = load_board_snapshot(OFFICIAL_EXAMPLE_DIR)
    assert len(snap.components) > 0
    assert len(snap.pcb_components) > 0
    assert snap.pcb_track_count + snap.pcb_copper_count > 0
    assert len(snap.pcb_routing_digest) == 64


@pytest.mark.skipif(not SAMPLE_555_DIR.is_dir(), reason="本地 555 样板工程不存在")
def test_diff_board_snapshots_verifies_selective_replace_and_catches_drift() -> None:
    before = load_board_snapshot(SAMPLE_555_DIR)

    # 1. 模拟干净的同封装选择性换型（仅改 U2 料号，U1 保留，PCB pad->net 与布局布线均零旁改）
    after_ok = deepcopy(before)
    after_ok.components["U2"].device_name = "LMC555CMX"
    after_ok.components["U2"].lcsc_part = "C999999"
    after_ok.pcb_components["U2"].device_name = "LMC555CMX"
    after_ok.pcb_components["U2"].lcsc_part = "C999999"

    res_ok = diff_board_snapshots(before, after_ok, replaced_refdes=["U2"], preserved_refdes=["U1"])
    assert res_ok["bom_ok"] is True
    assert res_ok["pad_net_ok"] is True
    assert res_ok["zero_collateral_drift"] is True

    # 2. 模拟焊盘网络被意外破坏 → 必须拦截
    after_bad_net = deepcopy(after_ok)
    after_bad_net.pcb_components["U2"].pad_nets["8"] = "WRONG_NET"
    res_bad_net = diff_board_snapshots(before, after_bad_net, replaced_refdes=["U2"], preserved_refdes=["U1"])
    assert res_bad_net["pad_net_ok"] is False

    # 3. 模拟非目标器件坐标旁改或布线指纹变化 → 必须拦截
    after_drift = deepcopy(after_ok)
    after_drift.pcb_components["U1"].x = (after_drift.pcb_components["U1"].x or 0.0) + 10.0
    res_drift = diff_board_snapshots(before, after_drift, replaced_refdes=["U2"], preserved_refdes=["U1"])
    assert res_drift["zero_collateral_drift"] is False


@pytest.mark.skipif(not SAMPLE_555_DIR.is_dir(), reason="本地 555 样板工程不存在")
def test_transactional_eco_preserves_original_on_reject(tmp_path: Path) -> None:
    orig_digest = directory_digest(SAMPLE_555_DIR)
    reject_sr = RefdesSignOffResult(
        refdes="U2",
        original_part="TPS7A2033PDBVR",
        candidate_part="TLV75533PDBVR",
        status=SignOffStatus.REJECT,
        summary="VIN 5.80V 超出候选推荐上限 5.50V（-0.30V），拦截替换。",
        condition=OperatingCondition(refdes="U2", vin_max_v=5.80, vout_expected_v=3.3, iout_max_ma=200.0),
    )
    report = execute_transactional_eco(
        original_project_dir=SAMPLE_555_DIR,
        signoff_results=[reject_sr],
        candidate_lcsc_or_name="TLV75533PDBVR",
        sandbox_root=tmp_path / "sandboxes",
    )
    assert report.success is False
    assert report.rolled_back is True
    assert report.sandbox_project_dir is None
    assert report.target_refdes_replaced == []
    assert report.target_refdes_preserved == ["U2"]
    assert directory_digest(SAMPLE_555_DIR) == orig_digest

    md = render_eco_markdown(report)
    assert "REJECT" in md
    assert "TPS7A2033PDBVR" in md


def test_case1_extracts_explicit_no_connect_and_case2_traces_mosfet_gsd_supply_caps() -> None:
    repo = Path(__file__).resolve().parents[1]
    c1_dir = repo / "cases" / "Case1_Industrial_DualLDO_Board"
    c2_dir = repo / "cases" / "Case2_Dual_MOSFET_LoadSwitch_Board"
    if c1_dir.is_dir():
        s1 = load_board_snapshot(c1_dir)
        assert s1.components["U3"].properties.get("_explicit_no_connect_pins") == {"4": "NC"}
        assert s1.components["U7"].properties.get("_explicit_no_connect_pins") == {"4": "NC"}
        u3 = locate_refdes_context(s1, "U3")
        assert (u3.supply_net, u3.output_net, u3.en_net, u3.gnd_net) == ("VIN_5V25_A", "VDD_3V3_A", "EN_A", "GND")

    if c2_dir.is_dir():
        s2 = load_board_snapshot(c2_dir)
        q1 = locate_refdes_context(s2, "Q1")
        q2 = locate_refdes_context(s2, "Q2")
        assert (q1.gate_net, q1.source_net, q1.drain_net, q1.supply_net) == ("GATE_DRV_1", "GND", "LOAD_12V_SW", "VBUS_12V")
        assert [c["refdes"] for c in q1.associated_caps] == ["C1"]
        assert (q2.gate_net, q2.source_net, q2.drain_net, q2.supply_net) == ("GATE_DRV_2", "GND", "LOAD_24V_SW", "VBUS_24V")
        assert [c["refdes"] for c in q2.associated_caps] == ["C2"]


def test_eco_gate_catches_pcb_total_count_violation_when_failed_items_is_zero(tmp_path: Path) -> None:
    """回归验证：v4.1.126 中 failedItems=0 但 totalCount=14/state='failed' 时必须判 DRC 回归并回滚。"""
    repo = Path(__file__).resolve().parents[1]
    c1_dir = repo / "cases" / "Case1_Industrial_DualLDO_Board"
    if not c1_dir.is_dir():
        return

    class _FakeViolatingBridge:
        def doctor(self):
            return {"ok": True, "value": {"connected": True}}

        def open_project(self, _p, headless=False):
            return {"sessionId": "fake-sid"}

        def lookup_lcsc_device(self, _sid, _q):
            return {"libraryUuid": "sys", "name": "TLV75533PDBVR"}

        def replace_component_and_sync(self, **_kw):
            return {
                "replaced": True,
                "swapStrategy": "native_replace",
                "drcBeforeErrors": 0,
                "drcAfterErrors": 0,
                "drcBeforeWarnings": 0,
                "drcAfterWarnings": 0,
                "pcbDrcBeforeState": "passed",
                "pcbDrcAfterState": "failed",
                "pcbDrcBeforeViolations": 0,
                "pcbDrcAfterViolations": 14,
                "pcbDrcBeforeFailedItems": 0,
                "pcbDrcAfterFailedItems": 0,
                "ratlinesBefore": 0,
                "ratlinesAfter": 0,
            }

        def close_session(self, _sid, destroy=True):
            return {"ok": True}

        def format_validate(self, _p):
            return {"ok": True, "value": {"ok": True}}

        def audit_reopened_project(self, *_a, **_kw):
            return {
                "schDrcErrors": 0,
                "schDrcWarnings": 0,
                "pcbState": "failed",
                "pcbTotalCount": 14,
                "pcbFailedItems": 0,
                "ratlinesTotal": 0,
            }

    pass_sr = RefdesSignOffResult(
        refdes="U3", original_part="TPS7A2033PDBVR", candidate_part="TLV75533PDBVR",
        status=SignOffStatus.PASS, summary="PASS",
        condition=OperatingCondition(refdes="U3", vin_max_v=5.25),
    )
    report = execute_transactional_eco(
        original_project_dir=c1_dir,
        signoff_results=[pass_sr],
        candidate_lcsc_or_name="C404027",
        sandbox_root=tmp_path / "sb",
        cli_bridge=_FakeViolatingBridge(),  # type: ignore[arg-type]
    )
    assert report.drc_no_regression is False
    assert report.success is False
    assert report.rolled_back is True


def test_provenance_guard_blocks_huashuo_c700953_signed_with_aos_pdf(tmp_path: Path) -> None:
    """回归验证：板上实际为华朔 C700953 时，严禁用 AOS 原厂手册签核放行（同名异厂拦截）。"""
    import shutil

    repo = Path(__file__).resolve().parents[1]
    c2_dir = repo / "cases" / "Case2_Dual_MOSFET_LoadSwitch_Board"
    if not c2_dir.is_dir():
        return
    mismatched_board = tmp_path / "Case2_Huashuo_Board"
    shutil.copytree(c2_dir, mismatched_board)
    esch = mismatched_board / "sch" / "Schematic1" / "P1.esch2"
    txt = esch.read_text(encoding="utf-8")
    assert '"value":"AOS"' in txt or '"AOS"' in txt
    esch.write_text(txt.replace('"AOS"', '"HUASHUO"').replace('"C20917"', '"C700953"'), encoding="utf-8")

    orig_digest = directory_digest(mismatched_board)
    aos_signed_sr = RefdesSignOffResult(
        refdes="Q1",
        original_part="AO3400A",
        candidate_part="Si2302CDS-T1-GE3",
        original_manufacturer="Alpha & Omega Semiconductor",
        candidate_manufacturer="Vishay Siliconix",
        status=SignOffStatus.PASS,
        summary="PASS",
        condition=OperatingCondition(refdes="Q1", vin_max_v=12.0),
    )
    report = execute_transactional_eco(
        original_project_dir=mismatched_board,
        signoff_results=[aos_signed_sr],
        candidate_lcsc_or_name="C10488",
        sandbox_root=tmp_path / "sb_prov",
        dry_run=False,
    )
    assert report.success is False
    assert report.rolled_back is True
    assert any("溯源拦截" in e for e in report.errors)
    assert report.diffs.get("provenance_mismatches")[0]["kind"] == "MANUFACTURER_MISMATCH"
    assert directory_digest(mismatched_board) == orig_digest


def test_eco_mid_sync_abort_preserves_original_per_file_sha256(tmp_path: Path) -> None:
    """故障注入验证：PCB 同步中途异常中断时自动回滚，原工程目录逐文件 SHA-256 100% 不变。"""
    from specguard_eda.cli_bridge import LcedaCliError
    from specguard_eda.eco_transaction import _per_file_sha256

    repo = Path(__file__).resolve().parents[1]
    c1_dir = repo / "cases" / "Case1_Industrial_DualLDO_Board"
    if not c1_dir.is_dir():
        return

    before_hashes = _per_file_sha256(c1_dir)
    closed_sessions: list[str] = []

    class _AbortMidSyncBridge:
        def doctor(self):
            return {"ok": True, "value": {"connected": True}}

        def open_project(self, _p, headless=False):
            return {"sessionId": "abort-test-sid"}

        def lookup_lcsc_device(self, _sid, _q):
            return {"libraryUuid": "sys", "name": "TLV75533PDBVR", "supplierId": "C404027"}

        def replace_component_and_sync(self, **_kw):
            raise LcedaCliError("模拟 PCB_Document.importChanges 同步中途异常断连")

        def close_session(self, sid, destroy=True):
            closed_sessions.append(sid)
            return {"ok": True}

    pass_sr = RefdesSignOffResult(
        refdes="U3", original_part="TPS7A2033PDBVR", candidate_part="TLV75533PDBVR",
        original_manufacturer="Texas Instruments", candidate_manufacturer="Texas Instruments",
        status=SignOffStatus.PASS, summary="PASS",
        condition=OperatingCondition(refdes="U3", vin_max_v=5.25),
    )
    report = execute_transactional_eco(
        original_project_dir=c1_dir,
        signoff_results=[pass_sr],
        candidate_lcsc_or_name="C404027",
        sandbox_root=tmp_path / "sb_abort",
        cli_bridge=_AbortMidSyncBridge(),  # type: ignore[arg-type]
    )
    after_hashes = _per_file_sha256(c1_dir)
    assert report.success is False
    assert report.rolled_back is True
    assert closed_sessions == ["abort-test-sid"]
    assert any("同步中途异常断连" in e for e in report.errors)
    assert before_hashes == after_hashes
    assert report.diffs.get("original_digest_unchanged") is True


def test_eco_gate_blocks_skipped_reopen_pcb_audit_when_board_has_pcb(tmp_path: Path) -> None:
    """回归验证：存在 PCB 的工程在重开复验若 pcbState='skipped'/'missing_pcb'/'unknown' 必须阻止签核。"""
    repo = Path(__file__).resolve().parents[1]
    c1_dir = repo / "cases" / "Case1_Industrial_DualLDO_Board"
    if not c1_dir.is_dir():
        return

    class _FakeSkippedReopenBridge:
        def doctor(self):
            return {"ok": True, "value": {"connected": True}}

        def open_project(self, _p, headless=False):
            return {"sessionId": "fake-sid"}

        def lookup_lcsc_device(self, _sid, _q):
            return {"libraryUuid": "sys", "name": "TLV75533PDBVR"}

        def replace_component_and_sync(self, **_kw):
            return {
                "replaced": True, "swapStrategy": "native_replace",
                "drcBeforeErrors": 0, "drcAfterErrors": 0,
                "drcBeforeWarnings": 0, "drcAfterWarnings": 0,
                "pcbDrcBeforeState": "passed", "pcbDrcAfterState": "passed",
                "pcbDrcBeforeViolations": 0, "pcbDrcAfterViolations": 0,
                "pcbDrcBeforeFailedItems": 0, "pcbDrcAfterFailedItems": 0,
                "ratlinesBefore": 0, "ratlinesAfter": 0,
            }

        def close_session(self, _sid, destroy=True):
            return {"ok": True}

        def format_validate(self, _p):
            return {"ok": True, "value": {"ok": True}}

        def audit_reopened_project(self, *_a, **_kw):
            return {
                "schDrcErrors": 0, "schDrcWarnings": 0,
                "pcbState": "skipped", "pcbTotalCount": 0, "pcbFailedItems": 0, "ratlinesTotal": 0,
            }

    pass_sr = RefdesSignOffResult(
        refdes="U3", original_part="TPS7A2033PDBVR", candidate_part="TLV75533PDBVR",
        status=SignOffStatus.PASS, summary="PASS",
        condition=OperatingCondition(refdes="U3", vin_max_v=5.25),
    )
    report = execute_transactional_eco(
        original_project_dir=c1_dir,
        signoff_results=[pass_sr],
        candidate_lcsc_or_name="C404027",
        sandbox_root=tmp_path / "sb_skip",
        cli_bridge=_FakeSkippedReopenBridge(),  # type: ignore[arg-type]
    )
    assert report.drc_no_regression is False
    assert report.success is False
    assert report.rolled_back is True


def test_provenance_guard_blocks_huashuo_c700953_signed_with_aos_pdf(tmp_path: Path) -> None:
    """回归验证：板上实际为华朔 C700953 时，严禁用 AOS 原厂手册签核放行（同名异厂拦截）。"""
    import shutil

    repo = Path(__file__).resolve().parents[1]
    c2_dir = repo / "cases" / "Case2_Dual_MOSFET_LoadSwitch_Board"
    if not c2_dir.is_dir():
        return
    mismatched_board = tmp_path / "Case2_Huashuo_Board"
    shutil.copytree(c2_dir, mismatched_board)
    esch = mismatched_board / "sch" / "Schematic1" / "P1.esch2"
    txt = esch.read_text(encoding="utf-8")
    assert '"value":"AOS"' in txt or '"AOS"' in txt
    esch.write_text(txt.replace('"AOS"', '"HUASHUO"').replace('"C20917"', '"C700953"'), encoding="utf-8")

    orig_digest = directory_digest(mismatched_board)
    aos_signed_sr = RefdesSignOffResult(
        refdes="Q1",
        original_part="AO3400A",
        candidate_part="Si2302CDS-T1-GE3",
        original_manufacturer="Alpha & Omega Semiconductor",
        candidate_manufacturer="Vishay Siliconix",
        status=SignOffStatus.PASS,
        summary="PASS",
        condition=OperatingCondition(refdes="Q1", vin_max_v=12.0),
    )
    report = execute_transactional_eco(
        original_project_dir=mismatched_board,
        signoff_results=[aos_signed_sr],
        candidate_lcsc_or_name="C10488",
        sandbox_root=tmp_path / "sb_prov",
        dry_run=False,
    )
    assert report.success is False
    assert report.rolled_back is True
    assert any("溯源拦截" in e for e in report.errors)
    assert report.diffs.get("provenance_mismatches")[0]["kind"] == "MANUFACTURER_MISMATCH"
    assert directory_digest(mismatched_board) == orig_digest


def test_eco_mid_sync_abort_preserves_original_per_file_sha256(tmp_path: Path) -> None:
    """故障注入验证：PCB 同步中途异常中断时自动回滚，原工程目录逐文件 SHA-256 100% 不变。"""
    from specguard_eda.cli_bridge import LcedaCliError
    from specguard_eda.eco_transaction import _per_file_sha256

    repo = Path(__file__).resolve().parents[1]
    c1_dir = repo / "cases" / "Case1_Industrial_DualLDO_Board"
    if not c1_dir.is_dir():
        return

    before_hashes = _per_file_sha256(c1_dir)
    closed_sessions: list[str] = []

    class _AbortMidSyncBridge:
        def doctor(self):
            return {"ok": True, "value": {"connected": True}}

        def open_project(self, _p, headless=False):
            return {"sessionId": "abort-test-sid"}

        def lookup_lcsc_device(self, _sid, _q):
            return {"libraryUuid": "sys", "name": "TLV75533PDBVR", "supplierId": "C404027"}

        def replace_component_and_sync(self, **_kw):
            raise LcedaCliError("模拟 PCB_Document.importChanges 同步中途异常断连")

        def close_session(self, sid, destroy=True):
            closed_sessions.append(sid)
            return {"ok": True}

    pass_sr = RefdesSignOffResult(
        refdes="U3", original_part="TPS7A2033PDBVR", candidate_part="TLV75533PDBVR",
        original_manufacturer="Texas Instruments", candidate_manufacturer="Texas Instruments",
        status=SignOffStatus.PASS, summary="PASS",
        condition=OperatingCondition(refdes="U3", vin_max_v=5.25),
    )
    report = execute_transactional_eco(
        original_project_dir=c1_dir,
        signoff_results=[pass_sr],
        candidate_lcsc_or_name="C404027",
        sandbox_root=tmp_path / "sb_abort",
        cli_bridge=_AbortMidSyncBridge(),  # type: ignore[arg-type]
    )
    after_hashes = _per_file_sha256(c1_dir)
    assert report.success is False
    assert report.rolled_back is True
    assert closed_sessions == ["abort-test-sid"]
    assert any("同步中途异常断连" in e for e in report.errors)
    assert before_hashes == after_hashes
    assert report.diffs.get("original_digest_unchanged") is True
