"""TOP 3 回归测试：缺料整板齐套优化、多版本 BOM 协同、多板共享库存与电气硬约束不变量测试。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from specguard_eda.agent_runner import SpecGuardToolSession
from specguard_eda.cli import main as cli_main
from specguard_eda.kitting_optimizer import (
    compute_required_and_purchase_qty,
    optimize_multi_board_kitting,
    optimize_single_board_kitting,
    resolve_tiered_unit_price,
)
from specguard_eda.mcp_server import SpecGuardMCPServer

REPO_ROOT = Path(__file__).resolve().parents[1]
DATASHEETS_DIR = REPO_ROOT / "datasheets"
CASES_DIR = REPO_ROOT / "cases"
CASE1_DIR = CASES_DIR / "Case1_Industrial_DualLDO_Board"
PRICING_PATH = CASES_DIR / "pricing" / "sample_lcsc_quotes.json"


def _case1_u3_u7_placements(*, u7_baseline_risk: bool = False) -> list[dict]:
    return [
        {
            "refdes": "U3",
            "original_part": "TPS7A2033PDBVR",
            "original_baseline_risk": False,
            "candidates": [
                {"part_number": "TLV75533PDBVR", "verdict": "PASS"},
                {"part_number": "AP2112K-3.3TRG1", "verdict": "MANUAL_REVIEW", "missing_evidence": ["candidate.cout_min_uf"]},
                {"part_number": "RT9193-33GB", "verdict": "REJECT", "reason": "Pin4 脚序冲突 (NC vs BP)"},
            ],
        },
        {
            "refdes": "U7",
            "original_part": "TPS7A2033PDBVR",
            "original_baseline_risk": u7_baseline_risk,
            "original_baseline_notes": ["25°C 下 JEDEC RθJA 估算原件结温 127.91°C > 125°C"] if u7_baseline_risk else [],
            "candidates": [
                {"part_number": "TLV75533PDBVR", "verdict": "REJECT", "reason": "5.80V > 5.50V 推荐上限"},
                {"part_number": "AP2112K-3.3TRG1", "verdict": "MANUAL_REVIEW", "missing_evidence": ["candidate.cout_min_uf", "candidate.tj_max"]},
                {"part_number": "RT9193-33GB", "verdict": "REJECT", "reason": "Pin4 脚序冲突 + 5.80V 越限"},
            ],
        },
    ]


def test_signature_100_board_rescue_50_to_100_and_baseline_risk_separation():
    """核心场景：100 块板每板 2 颗原件，原件库存 100 + 替代料库存 100 → 原 BOM 仅 50 套，按位号拆分挽救至 100 套。"""
    inv = {
        "TPS7A2033PDBVR": {"lcsc": "C2862740", "available_qty": 100, "unit_price_cny": 1.85, "moq": 5},
        "TLV75533PDBVR": {"lcsc": "C404027", "available_qty": 100, "unit_price_cny": 0.92, "moq": 5},
        "AP2112K-3.3TRG1": {"available_qty": 90000, "unit_price_cny": 0.68, "moq": 5},
        "RT9193-33GB": {"available_qty": 80000, "unit_price_cny": 0.45, "moq": 10},
    }
    res = optimize_single_board_kitting(
        _case1_u3_u7_placements(u7_baseline_risk=False),
        inv,
        target_qty=100,
        max_bom_variants=2,
        board_name="Case1_DualLDO",
    )
    assert res["ok"] is True
    assert res["kitting_rescued_boards"] == 50

    base = res["plans"]["baseline_original"]
    mk = res["plans"]["max_buildable_kitting"]
    assert base["kitting_upper_bound_boards"] == 50
    assert base["shortfall_boards"] == 50
    assert base["total_procurement_cost_cny"] == pytest.approx(185.0)
    assert base["unit_ic_cost_per_board_cny"] == pytest.approx(3.70)

    assert mk["kitting_upper_bound_boards"] == 100
    assert mk["engineering_cleared_boards"] == 100
    assert mk["shortfall_boards"] == 0
    assert mk["bom_variant_count"] == 1
    assert mk["total_procurement_cost_cny"] == pytest.approx(277.0)
    assert mk["unit_ic_cost_per_board_cny"] == pytest.approx(2.77)
    assign = mk["bom_variants"][0]["refdes_assignment"]
    assert assign["U3"]["part_number"] == "TLV75533PDBVR"
    assert assign["U7"]["part_number"] == "TPS7A2033PDBVR"

    # 若 U7 存在未解除的原设计热基线风险：物理齐套上界仍为 100，但工程放行上界严格为 0！
    res_br = optimize_single_board_kitting(
        _case1_u3_u7_placements(u7_baseline_risk=True),
        inv,
        target_qty=100,
        max_bom_variants=2,
        acknowledge_baseline_risks=False,
    )
    mk_br = res_br["plans"]["max_buildable_kitting"]
    assert mk_br["kitting_upper_bound_boards"] == 100
    assert mk_br["engineering_cleared_boards"] == 0
    assert len(mk_br["baseline_risk_blockers"]) == 1
    assert mk_br["baseline_risk_blockers"][0]["refdes"] == "U7"

    # 工程师显式确认基线热处置后，工程放行套数恢复为 100
    res_br_ack = optimize_single_board_kitting(
        _case1_u3_u7_placements(u7_baseline_risk=True),
        inv,
        target_qty=100,
        max_bom_variants=2,
        acknowledge_baseline_risks=True,
    )
    assert res_br_ack["plans"]["max_buildable_kitting"]["engineering_cleared_boards"] == 100


def test_two_bom_variants_exact_split_120_orig_80_alt_delivers_all_100():
    """120 颗原件 + 80 颗替代料、目标 100 套：1 变体上限 80 套，2 变体精确拆 80+20=100 套。"""
    inv = {
        "TPS7A2033PDBVR": {"available_qty": 120, "unit_price_cny": 1.85},
        "TLV75533PDBVR": {"available_qty": 80, "unit_price_cny": 0.92},
    }
    res_v1 = optimize_single_board_kitting(
        _case1_u3_u7_placements(), inv, target_qty=100, max_bom_variants=1,
    )
    assert res_v1["plans"]["baseline_original"]["kitting_upper_bound_boards"] == 60
    assert res_v1["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 80
    assert res_v1["plans"]["max_buildable_kitting"]["bom_variant_count"] == 1

    res_v2 = optimize_single_board_kitting(
        _case1_u3_u7_placements(), inv, target_qty=100, max_bom_variants=2,
    )
    mk2 = res_v2["plans"]["max_buildable_kitting"]
    assert mk2["kitting_upper_bound_boards"] == 100
    assert mk2["bom_variant_count"] == 2
    assert sorted(v["build_qty"] for v in mk2["bom_variants"]) == [20, 80]
    assert mk2["sku_breakdown"]["TPS7A2033PDBVR"]["raw_qty"] == 120
    assert mk2["sku_breakdown"]["TLV75533PDBVR"]["raw_qty"] == 80


def test_invariants_reject_never_flipped_and_manual_review_never_counted_even_when_zero_orig_stock():
    """极端缺货压力测试：原件库存=0，仅剩超便宜的 REJECT 与 MANUAL_REVIEW 料号 → 严格 0 套可交付！"""
    inv = {
        "TPS7A2033PDBVR": {"available_qty": 0, "unit_price_cny": 1.85},
        "TLV75533PDBVR": {"available_qty": 500, "unit_price_cny": 0.92},
        "AP2112K-3.3TRG1": {"available_qty": 50000, "unit_price_cny": 0.10},  # MANUAL_REVIEW
        "RT9193-33GB": {"available_qty": 50000, "unit_price_cny": 0.05},      # REJECT
    }
    res = optimize_single_board_kitting(
        _case1_u3_u7_placements(), inv, target_qty=100, max_bom_variants=3,
    )
    mk = res["plans"]["max_buildable_kitting"]
    assert mk["kitting_upper_bound_boards"] == 0
    assert mk["engineering_cleared_boards"] == 0
    assert any(x["part_number"] == "RT9193-33GB" for x in res["excluded_reject_candidates"])
    assert any(x["part_number"] == "AP2112K-3.3TRG1" for x in res["blocked_manual_review_candidates"])
    # 潜在补证提示单独列出，且显式标记未计入当前齐套
    hint = res["manual_review_upside_hint"]
    assert hint is not None
    assert hint["counted_in_cleared_kitting"] is False
    assert hint["unverified_potential_extra_boards"] == 100

    # 未知库存（available_qty=None）必须 fail-closed 视为 0，严禁虚构无限库存
    res_missing = optimize_single_board_kitting(
        _case1_u3_u7_placements(),
        {
            "TPS7A2033PDBVR": {"available_qty": None, "unit_price_cny": 1.85},
            "TLV75533PDBVR": {"available_qty": 100, "unit_price_cny": 0.92},
        },
        target_qty=10,
    )
    assert res_missing["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 0
    assert "TPS7A2033PDBVR" in res_missing["missing_stock_skus"]


def test_attrition_feeder_loss_moq_order_multiple_and_tiered_pricing():
    """验证贴片损耗、飞达抛料、MOQ、包装倍数与阶梯单价对精确可交付数与最低成本方案的约束。"""
    req, pur = compute_required_and_purchase_qty(100, attrition_pct=5.0, feeder_loss_qty=2, moq=20, order_multiple=10)
    assert req == 107
    assert pur == 110

    sku_tiered = {
        "available_qty": 500,
        "unit_price_cny": 2.0,
        "price_breaks": [
            {"min_qty": 1, "unit_price_cny": 2.0},
            {"min_qty": 50, "unit_price_cny": 1.5},
            {"min_qty": 100, "unit_price_cny": 1.0},
        ],
    }
    assert resolve_tiered_unit_price(sku_tiered, 49) == 2.0
    assert resolve_tiered_unit_price(sku_tiered, 50) == 1.5
    assert resolve_tiered_unit_price(sku_tiered, 100) == 1.0

    # 两款均 PASS 的替代料：Alt_A 单价便宜但在 100 颗档位 Alt_B 阶梯价更低 → lowest_cost_full_order 应选 Alt_B
    placements = [
        {
            "refdes": "U1",
            "original_part": "ORIG_LDO",
            "candidates": [
                {"part_number": "ALT_A", "verdict": "PASS"},
                {"part_number": "ALT_B", "verdict": "PASS"},
            ],
        }
    ]
    inv = {
        "ORIG_LDO": {"available_qty": 200, "unit_price_cny": 2.50, "moq": 5},
        "ALT_A": {"available_qty": 200, "unit_price_cny": 1.10, "moq": 5},
        "ALT_B": {
            "available_qty": 200,
            "price_breaks": [
                {"min_qty": 1, "unit_price_cny": 1.40},
                {"min_qty": 100, "unit_price_cny": 0.80},
            ],
            "moq": 10,
            "order_multiple": 10,
        },
    }
    res = optimize_single_board_kitting(
        placements, inv, target_qty=100, default_attrition_pct=5.0, default_feeder_loss_qty=2,
    )
    lc = res["plans"]["lowest_cost_full_order"]
    assert lc["kitting_upper_bound_boards"] == 100
    assert lc["bom_variants"][0]["refdes_assignment"]["U1"]["part_number"] == "ALT_B"
    # 100 颗 + 5% + 2 = 107 → 10 倍数向上取整采购 110 颗 × 0.80 = 88.00 CNY
    assert lc["sku_breakdown"]["ALT_B"]["purchase_qty"] == 110
    assert lc["total_procurement_cost_cny"] == pytest.approx(88.0)


def test_multi_board_shared_stock_conservation():
    """多板共享有限库存池：两块板竞争同一批 TPS7A20 + TLV755P，全局库存严格守恒不超卖。"""
    inv = {
        "TPS7A2033PDBVR": {"available_qty": 100, "unit_price_cny": 1.85, "moq": 5},
        "TLV75533PDBVR": {"available_qty": 100, "unit_price_cny": 0.92, "moq": 5},
    }
    boards = [
        {"board_name": "Board_A_Urgent", "priority": 1, "target_qty": 60, "placements": _case1_u3_u7_placements()},
        {"board_name": "Board_B_Normal", "priority": 2, "target_qty": 60, "placements": _case1_u3_u7_placements()},
    ]
    res = optimize_multi_board_kitting(boards, inv)
    assert res["ok"] is True
    assert res["global_inventory_conserved"] is True
    assert res["total_target_boards"] == 120
    assert res["total_kitting_upper_bound_boards"] == 100
    assert res["per_board_allocations"][0]["allocated_kitting_boards"] == 60
    assert res["per_board_allocations"][1]["allocated_kitting_boards"] == 40
    assert res["shared_inventory_summary"]["TPS7A2033PDBVR"]["raw_qty"] == 100
    assert res["shared_inventory_summary"]["TLV75533PDBVR"]["raw_qty"] == 100
    assert res["remaining_inventory_after_all_boards"]["TPS7A2033PDBVR"] == 0
    assert res["remaining_inventory_after_all_boards"]["TLV75533PDBVR"] == 0


def test_kitting_end_to_end_agent_mcp_and_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    """端到端验证 Agent 第 20 项工具 optimize_board_kitting、MCP 20 工具与 CLI `specguard kit-optimize`。"""
    # 1. Agent 联算模式：直连 Case 1 真实 PDF + 100/100 缺料库存
    session = SpecGuardToolSession(allowed_base_dirs=[REPO_ROOT, tmp_path])
    conds = json.loads((CASES_DIR / "conditions" / "case3_dual_u3_u7.json").read_text(encoding="utf-8"))["conditions"]
    res = session.dispatch("optimize_board_kitting", {
        "category": "ldo",
        "orig_pdf": str(DATASHEETS_DIR / "tps7a20.pdf"),
        "orig_part": "TPS7A2033PDBVR",
        "conditions": conds,
        "project_dir": str(CASE1_DIR),
        "datasheets_dir": str(DATASHEETS_DIR),
        "pricing_path": str(PRICING_PATH),
        "stock_overrides": {"TPS7A2033PDBVR": 100, "TLV75533PDBVR": 100},
        "target_qty": 100,
    })
    assert res["ok"] is True
    assert res["plans"]["baseline_original"]["kitting_upper_bound_boards"] == 50
    assert res["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 100
    assert res["kitting_rescued_boards"] == 50

    # 2. MCP tools/list 包含 optimize_board_kitting（共 20 项工具）
    server = SpecGuardMCPServer(allowed_base_dirs=[REPO_ROOT])
    resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert resp is not None
    names = [t["name"] for t in resp["result"]["tools"]]
    assert len(names) == 20
    assert "optimize_board_kitting" in names

    # 3. CLI `specguard kit-optimize` 联算模式 + 场景 JSON 模式
    out_json = tmp_path / "kit_out.json"
    rc = cli_main([
        "kit-optimize",
        "--category", "ldo",
        "--orig-pdf", str(DATASHEETS_DIR / "tps7a20.pdf"),
        "--orig-part", "TPS7A2033PDBVR",
        "--conditions", str(CASES_DIR / "conditions" / "case3_dual_u3_u7.json"),
        "--project", str(CASE1_DIR),
        "--datasheets-dir", str(DATASHEETS_DIR),
        "--pricing", str(PRICING_PATH),
        "--stock-override", "TPS7A2033PDBVR=100",
        "--stock-override", "TLV75533PDBVR=100",
        "--target-qty", "100",
        "--out-json", str(out_json),
        "--json",
    ])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["plans"]["baseline_original"]["kitting_upper_bound_boards"] == 50
    assert cli_out["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 100
    assert out_json.exists()
