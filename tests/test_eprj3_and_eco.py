"""针对 .eprj3 整目录解析、位号上下文定位、防旁改 Diff 与事务沙箱保全的实测单元测试。"""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pytest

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
