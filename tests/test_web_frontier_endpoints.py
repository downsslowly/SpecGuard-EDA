"""Web Workbench 前沿求解三大端点（/api/branch-solve、/api/kit-optimize、/api/question-prune）与 #frontier 面板测试。"""
from __future__ import annotations

import threading
from pathlib import Path

import httpx
import pytest

from specguard_eda.web_workbench import create_workbench_server

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def client():
    server = create_workbench_server(REPO_ROOT, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        with httpx.Client(base_url=base_url, timeout=60.0, trust_env=False) as http:
            yield http
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def test_frontier_tab_rendered_in_workbench_html(client: httpx.Client):
    resp = client.get("/")
    assert resp.status_code == 200
    body = resp.text
    assert 'href="#frontier"' in body
    assert 'id="frontier"' in body
    assert 'id="fr-branch-cap"' in body
    assert 'id="fr-kit-100"' in body
    assert 'id="fr-prune-case1"' in body


def test_api_branch_solve_joint_upgrade_infeasible_and_security(client: httpx.Client):
    # 1. U3 输出有效电容不足 → 同封装 0603 联动升级 U3+C2
    r_cap = client.post("/api/branch-solve", json={
        "preset": "case1",
        "conditions": [{
            "refdes": "U3",
            "vin_min_v": 4.5,
            "vin_max_v": 5.25,
            "vout_expected_v": 3.3,
            "iout_max_ma": 220.0,
            "en_high_min_v": 1.8,
            "en_low_max_v": 0.15,
            "cout_nominal_uf": 0.47,
            "cout_effective_uf": 0.30,
        }],
    })
    assert r_cap.status_code == 200
    d_cap = r_cap.json()
    assert d_cap["ok"] is True
    sol = d_cap["solutions"][0]
    assert sol["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"
    assert [it["refdes"] for it in sol["multi_part_eco_plan"]] == ["U3", "C2"]

    # 2. U7 5.80V 硬拦截 + 基线风险保留
    r_u7 = client.post("/api/branch-solve", json={
        "preset": "case1",
        "conditions": [{
            "refdes": "U7",
            "vin_min_v": 4.5,
            "vin_max_v": 5.80,
            "vout_expected_v": 3.3,
            "iout_max_ma": 220.0,
            "en_high_min_v": 1.8,
            "en_low_max_v": 0.15,
            "cout_nominal_uf": 2.2,
            "cout_effective_uf": 1.4,
            "ambient_temp_max_c": 25.0,
        }],
    })
    assert r_u7.status_code == 200
    sol_u7 = r_u7.json()["solutions"][0]
    assert sol_u7["resolution"] == "INFEASIBLE"
    assert sol_u7["original_baseline"]["has_baseline_risk"] is True

    # 3. 路径越权与跨站 CSRF 必须 403 拦截
    assert client.post("/api/branch-solve", json={"preset": "case1", "project": "../outside"}).status_code == 403
    assert client.post(
        "/api/branch-solve",
        json={"preset": "case1"},
        headers={"Origin": "http://evil.invalid"},
    ).status_code == 403


def test_api_kit_optimize_rescue_two_variants_and_zero_stock_invariants(client: httpx.Client):
    # 1. 经典 100/100 缺料挽救：50 套 → 100 套
    r100 = client.post("/api/kit-optimize", json={
        "preset": "case1",
        "target_qty": 100,
        "max_bom_variants": 2,
        "stock_overrides": {"TPS7A2033PDBVR": 100, "TLV75533PDBVR": 100},
    })
    assert r100.status_code == 200
    d100 = r100.json()
    assert d100["plans"]["baseline_original"]["kitting_upper_bound_boards"] == 50
    assert d100["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 100
    assert d100["kitting_rescued_boards"] == 50

    # 2. 双变体拆单 120+80 → 80+20 = 100 套
    r_split = client.post("/api/kit-optimize", json={
        "preset": "case1",
        "target_qty": 100,
        "max_bom_variants": 2,
        "stock_overrides": {"TPS7A2033PDBVR": 120, "TLV75533PDBVR": 80},
    })
    assert r_split.status_code == 200
    mk = r_split.json()["plans"]["max_buildable_kitting"]
    assert mk["kitting_upper_bound_boards"] == 100
    assert mk["bom_variant_count"] == 2

    # 3. 原件 0 库存压力测试：严禁翻白 REJECT 或计入 MANUAL_REVIEW
    r_zero = client.post("/api/kit-optimize", json={
        "preset": "case1",
        "target_qty": 100,
        "stock_overrides": {"TPS7A2033PDBVR": 0, "TLV75533PDBVR": 500},
    })
    assert r_zero.status_code == 200
    d_zero = r_zero.json()
    assert d_zero["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 0
    assert d_zero["manual_review_upside_hint"]["counted_in_cleared_kitting"] is False

    # 4. 非法参数拦截
    assert client.post("/api/kit-optimize", json={"preset": "case1", "target_qty": -1}).status_code == 400


def test_api_question_prune_case1_pinout_and_mosfet(client: httpx.Client):
    r1 = client.post("/api/question-prune", json={
        "project": "cases/Case1_Industrial_DualLDO_Board",
        "refdes_list": ["U3", "U7"],
        "category": "ldo",
        "orig_pdf": "datasheets/tps7a20.pdf",
        "orig_part": "TPS7A2033PDBVR",
        "cand_pdf": "datasheets/tlv755p.pdf",
        "cand_part": "TLV75533PDBVR",
    })
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["pruning_enabled"] is True
    assert d1["early_rejected_refdes"] == ["U7"]
    assert d1["question_reduction_pct"] >= 38.0

    r_pin = client.post("/api/question-prune", json={
        "project": "cases/Case1_Industrial_DualLDO_Board",
        "refdes_list": ["U3", "U7"],
        "category": "ldo",
        "orig_pdf": "datasheets/tps7a20.pdf",
        "orig_part": "TPS7A2033PDBVR",
        "cand_pdf": "datasheets/rt9193.pdf",
        "cand_part": "RT9193-33GB",
    })
    assert r_pin.status_code == 200
    assert r_pin.json()["question_reduction_pct"] == 100.0
    assert r_pin.json()["minimal_question_count"] == 0

    r_mos = client.post("/api/question-prune", json={
        "project": "cases/Case2_Dual_MOSFET_LoadSwitch_Board",
        "refdes_list": ["Q1", "Q2"],
        "category": "mosfet",
        "orig_pdf": "datasheets/ao3400a.pdf",
        "orig_part": "AO3400A",
        "cand_pdf": "datasheets/si2302cds.pdf",
        "cand_part": "Si2302CDS-T1-GE3",
    })
    assert r_mos.status_code == 200
    assert "Q2" in r_mos.json()["early_rejected_refdes"]
