"""Agent 20 工具闭环、宿主带外 ECO 确认门控、安全工作包络反推、支路外围求解、缺料齐套优化与零依赖 MCP Server 回归测试。"""
from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import specguard_eda.agent_runner as agent_runner
from specguard_eda.agent_runner import (
    TOOL_DEFINITIONS,
    ProviderConfig,
    SpecGuardToolSession,
    run_interactive_agent_session,
)
from specguard_eda.cli import main as cli_main
from specguard_eda.datasheet_evidence import extract_datasheet
from specguard_eda.envelope_analyzer import analyze_ldo_envelope, analyze_mosfet_envelope
from specguard_eda.mcp_server import SpecGuardMCPServer, serve_stdio_mcp
from specguard_eda.models import EcoAuditReport, MosfetOperatingCondition, OperatingCondition
from specguard_eda.pdf_grounding import extract_mosfet_datasheet

REPO_ROOT = Path(__file__).resolve().parents[1]
DATASHEETS_DIR = REPO_ROOT / "datasheets"
CASES_DIR = REPO_ROOT / "cases"


def test_ldo_envelope_case1_u3_exact_boundary_and_85c_derating():
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")

    u3_base = OperatingCondition(
        refdes="U3",
        vin_min_v=4.5,
        vin_max_v=5.25,
        vout_expected_v=3.3,
        iout_max_ma=220.0,
        en_high_min_v=1.8,
        en_low_max_v=0.15,
        cout_nominal_uf=2.2,
        cout_effective_uf=1.4,
    )
    res_no_ta = analyze_ldo_envelope(orig, cand, u3_base)
    assert res_no_ta["ok"] is True
    assert res_no_ta["verdict"] == "PASS"
    assert res_no_ta["signoff_scope"] == "electrical_only_thermal_unverified"
    assert res_no_ta["envelope"]["pd_est_w"] == pytest.approx(0.429, abs=1e-6)
    assert res_no_ta["envelope"]["ta_max_safe_c"] == 25.85

    curve = {row["ambient_c"]: row for row in res_no_ta["ambient_derating_curve"]}
    assert set(curve.keys()) == {25.0, 45.0, 65.0, 85.0}
    assert curve[25.0]["thermal_pass_at_board_load"] is True
    assert curve[85.0]["thermal_pass_at_board_load"] is False
    assert curve[85.0]["iout_max_thermal_ma"] == 88.76
    assert curve[85.0]["vin_max_thermal_v"] == 4.08

    # 精确临界温度验证：25.85 °C PASS，25.86 °C REJECT
    res_pass = analyze_ldo_envelope(orig, cand, u3_base.model_copy(update={"ambient_temp_max_c": 25.85}))
    res_fail = analyze_ldo_envelope(orig, cand, u3_base.model_copy(update={"ambient_temp_max_c": 25.86}))
    assert res_pass["verdict"] == "PASS"
    assert res_fail["verdict"] == "REJECT"
    assert res_fail["tightest_bottleneck"]["check_id"] == "thermal_tj"

    res_85 = analyze_ldo_envelope(orig, cand, u3_base.model_copy(update={"ambient_temp_max_c": 85.0}))
    assert res_85["verdict"] == "REJECT"
    assert res_85["envelope"]["iout_max_combined_at_board_ta_ma"] == 88.76
    assert res_85["envelope"]["vin_max_combined_at_board_ta_v"] == 4.08
    assert any("88.76" in r and "4.08" in r for r in res_85["recommendations"])

    # U7 5.80V 输入越限
    res_u7 = analyze_ldo_envelope(orig, cand, u3_base.model_copy(update={"refdes": "U7", "vin_max_v": 5.80}))
    assert res_u7["verdict"] == "REJECT"
    assert res_u7["tightest_bottleneck"]["check_id"] == "vin_rec_max"


def test_mosfet_envelope_case2_q1_and_q2():
    orig = extract_mosfet_datasheet(DATASHEETS_DIR / "ao3400a.pdf", "AO3400A")
    cand = extract_mosfet_datasheet(DATASHEETS_DIR / "si2302cds.pdf", "Si2302CDS-T1-GE3")

    q1 = MosfetOperatingCondition(
        refdes="Q1", channel="N", vds_max_v=12.0, id_max_a=1.2, vgs_drive_min_v=3.3, vgs_drive_max_v=5.0,
    )
    res_q1 = analyze_mosfet_envelope(orig, cand, q1)
    assert res_q1["verdict"] == "MANUAL_REVIEW"
    assert res_q1["envelope"]["vds_rating_v"] == 20.0
    assert res_q1["envelope"]["vds_utilization_pct"] == 60.0
    assert res_q1["envelope"]["selected_vgs_test_v"] == 2.5
    assert res_q1["envelope"]["selected_rds_on_max_mohm"] == 75.0
    assert res_q1["envelope"]["id_rms_max_by_pd_a"] == 3.07
    assert res_q1["envelope"]["rds_on_max_budget_mohm"] == 493.05

    q2 = q1.model_copy(update={"refdes": "Q2", "vds_max_v": 24.0})
    res_q2 = analyze_mosfet_envelope(orig, cand, q2)
    assert res_q2["verdict"] == "REJECT"
    assert res_q2["tightest_bottleneck"]["check_id"] == "vds_max"
    assert res_q2["envelope"]["vds_utilization_pct"] == 120.0


def test_agent_session_new_tools_pricing_compare_and_deliverables(tmp_path: Path):
    assert len(TOOL_DEFINITIONS) == 20
    session = SpecGuardToolSession()
    project = str(CASES_DIR / "Case1_Industrial_DualLDO_Board")
    pricing_file = str(CASES_DIR / "pricing" / "sample_lcsc_quotes.json")

    # 1. 全板风险雷达
    scan = session.dispatch("scan_board_risks", {"project_dir": project})
    assert scan["ok"] is True
    assert scan["high_risk_groups"] == 1
    assert scan["active_groups"] == 1
    assert scan["board_uuid"]

    # 2. 工况草案与追问清单
    draft = session.dispatch("draft_operating_conditions", {"project_dir": project, "refdes_list": ["U3", "U7"]})
    assert draft["ok"] is True
    assert len(draft["drafts"]) == 2
    assert len(draft["follow_up_questions"]) == 2
    u3_q = {q["field"]: q for q in draft["follow_up_questions"][0]["questions"]}
    assert u3_q["vin_max_v"]["status"] == "inferred_needs_confirm"
    assert u3_q["iout_max_ma"]["status"] == "missing_required_or_optional"

    # 3. 含离线参考报价的多厂商比选
    conds = json.loads((CASES_DIR / "conditions" / "case3_dual_u3_u7.json").read_text(encoding="utf-8"))["conditions"]
    cmp_res = session.dispatch(
        "compare_candidate_substitutes",
        {
            "category": "ldo",
            "orig_pdf": str(DATASHEETS_DIR / "tps7a20.pdf"),
            "orig_part": "TPS7A2033PDBVR",
            "conditions": conds,
            "datasheets_dir": str(DATASHEETS_DIR),
            "project_dir": project,
            "pricing_path": pricing_file,
        },
    )
    assert cmp_res["ok"] is True
    assert cmp_res["board_strategy"] == "SELECTIVE_BOM_SPLIT"
    assert cmp_res["bom_plan"] == {"TLV75533PDBVR": ["U3"], "TPS7A2033PDBVR": ["U7"]}
    assert "pricing_meta" in cmp_res
    tlv_row = next(r for r in cmp_res["ranking"] if r["part_number"] == "TLV75533PDBVR")
    assert tlv_row["unit_price_delta_cny"] == pytest.approx(-0.93, abs=1e-6)

    # 4. 抽取 + 签核 + 包络反推 + 会话状态 + 一键导出交付包
    assert session.dispatch(
        "extract_datasheet_specs",
        {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"},
    )["ok"]
    assert session.dispatch(
        "extract_datasheet_specs",
        {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"},
    )["ok"]
    so = session.dispatch(
        "run_ldo_signoff",
        {
            "original_part": "TPS7A2033PDBVR",
            "candidate_part": "TLV75533PDBVR",
            "conditions": conds,
            "project_dir": project,
            "board_uuid": scan["board_uuid"],
        },
    )
    assert so["ok"] is True
    assert session.structured_verdicts == {"U3": "PASS", "U7": "REJECT"}

    env = session.dispatch(
        "analyze_operating_envelope",
        {
            "category": "ldo",
            "original_part": "TPS7A2033PDBVR",
            "candidate_part": "TLV75533PDBVR",
            "condition": conds[0],
            "project_dir": project,
        },
    )
    assert env["ok"] is True
    assert env["envelope"]["ta_max_safe_c"] == 25.85

    state = session.dispatch("get_session_audit_state", {})
    assert state["ok"] is True
    assert state["all_verdicts"] == {"U3": "PASS", "U7": "REJECT"}
    assert state["eco_policy"]["write_eco_authorized_oob"] is False
    assert state["tool_call_count"] >= 7

    out_dir = tmp_path / "deliverables"
    exp = session.dispatch(
        "export_signoff_deliverables",
        {"out_dir": str(out_dir), "pricing_path": pricing_file},
    )
    assert exp["ok"] is True
    written = exp["written_files"]
    for key in ("signoff_markdown", "audit_html", "split_bom_csv", "agent_trace_json"):
        assert Path(written[key]).is_file()
    bom_text = Path(written["split_bom_csv"]).read_text(encoding="utf-8-sig")
    assert "REPLACED" in bom_text and "C404027" in bom_text
    assert "KEPT_ORIGINAL" in bom_text and "C2862740" in bom_text
    assert "Ref_Unit_Price_CNY" in bom_text
    trace_bundle = json.loads(Path(written["agent_trace_json"]).read_text(encoding="utf-8"))
    assert len(trace_bundle["tool_trace"]) >= 8


def test_agent_manual_attestations_and_monotonic_anti_abuse_case2():
    session = SpecGuardToolSession()
    project = str(CASES_DIR / "Case2_Dual_MOSFET_LoadSwitch_Board")
    conds = json.loads((CASES_DIR / "conditions" / "case5_dual_mosfet_q1_q2.json").read_text(encoding="utf-8"))["conditions"]

    assert session.dispatch(
        "extract_mosfet_specs",
        {"pdf_path": str(DATASHEETS_DIR / "ao3400a.pdf"), "part_number": "AO3400A", "role": "original"},
    )["ok"]
    assert session.dispatch(
        "extract_mosfet_specs",
        {"pdf_path": str(DATASHEETS_DIR / "si2302cds.pdf"), "part_number": "Si2302CDS-T1-GE3", "role": "candidate"},
    )["ok"]

    # 初始签核：Q1 因原件缺编号脚序为 MANUAL_REVIEW，Q2 因 24V>20V 为 REJECT
    r0 = session.dispatch(
        "run_mosfet_signoff",
        {"original_part": "AO3400A", "candidate_part": "Si2302CDS-T1-GE3", "conditions": conds, "project_dir": project},
    )
    assert r0["ok"] is True
    assert {x["refdes"]: x["status"] for x in r0["results"]} == {"Q1": "MANUAL_REVIEW", "Q2": "REJECT"}

    # 校验拦截不合规补证（缺少 reviewer / note 过短）
    bad = session.dispatch(
        "apply_manual_attestations",
        {"overrides": [{"target": "original", "field": "pinout", "value": {"1": "G", "2": "S", "3": "D"}, "reviewer": "QA", "note": "ok"}]},
    )
    assert bad["ok"] is False

    # 合法人工补证：补齐原件 AO3400A 编号脚序
    good = session.dispatch(
        "apply_manual_attestations",
        {
            "overrides": [
                {
                    "target": "original",
                    "field": "pinout",
                    "value": {"1": "G", "2": "S", "3": "D"},
                    "reviewer": "HW_QA_01",
                    "note": "依据 AOS AO3400A SOT-23 封装图核对引脚 1=G, 2=S, 3=D",
                    "part_number": "AO3400A",
                    "page": 1,
                }
            ]
        },
    )
    assert good["ok"] is True
    assert good["stored_count"] == 1

    # 补证后重签：Q1 晋升 PASS，Q2 严格保持 REJECT，且告警记录审签留痕
    r1 = session.dispatch(
        "run_mosfet_signoff",
        {"original_part": "AO3400A", "candidate_part": "Si2302CDS-T1-GE3", "conditions": conds, "project_dir": project},
    )
    assert r1["ok"] is True
    assert {x["refdes"]: x["status"] for x in r1["results"]} == {"Q1": "PASS", "Q2": "REJECT"}
    assert any("HW_QA_01" in w for w in r1["results"][0]["warnings"])

    # 包络反推同步继承会话人工补证
    env_q1 = session.dispatch(
        "analyze_operating_envelope",
        {
            "category": "mosfet",
            "original_part": "AO3400A",
            "candidate_part": "Si2302CDS-T1-GE3",
            "condition": conds[0],
            "project_dir": project,
        },
    )
    assert env_q1["ok"] is True
    assert env_q1["verdict"] == "PASS"

    # 单调防滥用护栏：试图覆盖已知 candidate.vds_max 翻转 Q2 REJECT 必须被拒绝
    abuse = session.dispatch(
        "run_mosfet_signoff",
        {
            "original_part": "AO3400A",
            "candidate_part": "Si2302CDS-T1-GE3",
            "conditions": conds,
            "manual_overrides": [
                {
                    "target": "candidate",
                    "field": "vds_max",
                    "value": 30.0,
                    "reviewer": "Evil",
                    "note": "attempting to override known 20V limit",
                }
            ],
        },
    )
    assert abuse["ok"] is False


def test_agent_oob_eco_confirmation_gate_and_path_sandbox(tmp_path: Path, monkeypatch):
    project = str(CASES_DIR / "Case1_Industrial_DualLDO_Board")
    conds = json.loads((CASES_DIR / "conditions" / "case3_dual_u3_u7.json").read_text(encoding="utf-8"))["conditions"]

    def _prepare_session(**kwargs) -> tuple[SpecGuardToolSession, str]:
        s = SpecGuardToolSession(**kwargs)
        b_uuid = s.dispatch("inspect_eprj3_board", {"project_dir": project})["board_uuid"]
        assert s.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"})["ok"]
        assert s.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"})["ok"]
        assert s.dispatch("run_ldo_signoff", {"original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR", "conditions": conds, "project_dir": project, "board_uuid": b_uuid})["ok"]
        return s, b_uuid

    # 1. 默认会话：模型独自传 user_confirmed=True 必须被宿主写盘门控拦截
    s_default, b_uuid = _prepare_session()
    eco_args = {
        "project_dir": project,
        "board_uuid": b_uuid,
        "candidate_lcsc_or_name": "C404027",
        "sandbox_root": str(tmp_path / "sb1"),
        "dry_run": False,
        "user_confirmed": True,
    }
    blocked = s_default.dispatch("execute_sandbox_eco", eco_args)
    assert blocked["ok"] is False
    assert blocked.get("confirmation_required") is True
    assert blocked.get("host_write_gate_blocked") is True
    assert not (tmp_path / "sb1").exists()

    # Dry-run 仍然允许
    dry = s_default.dispatch("execute_sandbox_eco", {**eco_args, "dry_run": True})
    assert dry["ok"] is True

    # 2. 宿主带外回调拒绝：必须拦截并传递完整计划摘要
    seen_plans: list[dict] = []

    def _deny(plan: dict) -> bool:
        seen_plans.append(plan)
        return False

    s_deny, b_uuid2 = _prepare_session(confirm_eco_callback=_deny)
    denied = s_deny.dispatch("execute_sandbox_eco", {**eco_args, "board_uuid": b_uuid2})
    assert denied["ok"] is False
    assert denied.get("oob_confirmation_denied") is True
    assert len(seen_plans) == 1
    assert seen_plans[0]["pass_refdes"] == ["U3"]
    assert seen_plans[0]["preserve_refdes"] == ["U7"]

    # 3. 宿主带外回调放行（mock 事务写盘避免触发真实桌面端）
    called_write: list[dict] = []

    def _fake_eco(**kwargs):
        called_write.append(kwargs)
        return EcoAuditReport(
            success=True,
            rolled_back=False,
            original_project_dir=str(kwargs["original_project_dir"]),
            sandbox_project_dir=str(Path(kwargs["sandbox_root"]) / "mock_sb"),
            target_refdes_replaced=["U3"],
            target_refdes_preserved=["U7"],
            signoff_results=kwargs["signoff_results"],
        )

    monkeypatch.setattr(agent_runner, "execute_transactional_eco", _fake_eco)
    s_approve, b_uuid3 = _prepare_session(confirm_eco_callback=lambda _p: True)
    ok_res = s_approve.dispatch("execute_sandbox_eco", {**eco_args, "board_uuid": b_uuid3})
    assert ok_res["ok"] is True
    assert len(called_write) == 1 and called_write[0]["dry_run"] is False

    # 3b. 宿主显式 allow_write_eco=True 放行
    s_allow, b_uuid4 = _prepare_session(allow_write_eco=True)
    ok_res2 = s_allow.dispatch("execute_sandbox_eco", {**eco_args, "board_uuid": b_uuid4})
    assert ok_res2["ok"] is True
    assert len(called_write) == 2 and called_write[1]["dry_run"] is False

    # 4. 路径白名单拦截越界目录
    s_sandbox = SpecGuardToolSession(allowed_base_dirs=[CASES_DIR])
    assert s_sandbox.dispatch("inspect_eprj3_board", {"project_dir": project})["ok"] is True
    out_of_scope = s_sandbox.dispatch(
        "extract_datasheet_specs",
        {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"},
    )
    assert out_of_scope["ok"] is False
    assert "白名单" in out_of_scope["error"]


def test_mcp_server_ndjson_and_content_length_protocols(tmp_path: Path):
    project = str(CASES_DIR / "Case1_Industrial_DualLDO_Board")
    conds = json.loads((CASES_DIR / "conditions" / "case3_dual_u3_u7.json").read_text(encoding="utf-8"))["conditions"]

    # NDJSON 端到端会话
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "clientInfo": {"name": "pytest"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "scan_board_risks", "arguments": {"project_dir": project}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "extract_datasheet_specs", "arguments": {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"}}},
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "extract_datasheet_specs", "arguments": {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"}}},
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "analyze_operating_envelope", "arguments": {"category": "ldo", "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR", "condition": conds[0]}}},
        {"jsonrpc": "2.0", "id": 8, "method": "unknown/method"},
    ]
    raw_in = "\n".join(json.dumps(r, ensure_ascii=False) for r in requests) + "\n{bad json\n"
    stdin = io.BytesIO(raw_in.encode("utf-8"))
    stdout = io.BytesIO()
    stderr = io.StringIO()

    rc = serve_stdio_mcp(
        allowed_base_dirs=[REPO_ROOT, tmp_path],
        allow_write_eco=False,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
    )
    assert rc == 0
    assert "[specguard-mcp] ready" in stderr.getvalue()

    lines = [line for line in stdout.getvalue().decode("utf-8").splitlines() if line.strip()]
    responses = [json.loads(line) for line in lines]
    by_id = {r["id"]: r for r in responses if r.get("id") is not None}

    assert by_id[1]["result"]["protocolVersion"] == "2025-03-26"
    assert by_id[1]["result"]["serverInfo"]["name"] == "specguard-eda"
    assert by_id[2]["result"] == {}
    assert len(by_id[3]["result"]["tools"]) == 20
    assert by_id[4]["result"]["isError"] is False
    assert by_id[4]["result"]["structuredContent"]["high_risk_groups"] == 1
    assert by_id[7]["result"]["isError"] is False
    assert by_id[7]["result"]["structuredContent"]["envelope"]["ta_max_safe_c"] == 25.85
    assert by_id[8]["error"]["code"] == -32601
    parse_errs = [r for r in responses if r.get("id") is None and r.get("error", {}).get("code") == -32700]
    assert len(parse_errs) == 1

    # 默认 MCP 禁止模型越权写盘 ECO，且 --allowed-dir 拦截越界路径
    srv_eco = SpecGuardMCPServer(allowed_base_dirs=[REPO_ROOT, tmp_path], allow_write_eco=False)
    b_uuid_mcp = srv_eco.handle_message({
        "jsonrpc": "2.0", "id": 90, "method": "tools/call",
        "params": {"name": "inspect_eprj3_board", "arguments": {"project_dir": project}},
    })["result"]["structuredContent"]["board_uuid"]
    srv_eco.handle_message({
        "jsonrpc": "2.0", "id": 91, "method": "tools/call",
        "params": {"name": "extract_datasheet_specs", "arguments": {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"}},
    })
    srv_eco.handle_message({
        "jsonrpc": "2.0", "id": 92, "method": "tools/call",
        "params": {"name": "extract_datasheet_specs", "arguments": {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"}},
    })
    srv_eco.handle_message({
        "jsonrpc": "2.0", "id": 93, "method": "tools/call",
        "params": {"name": "run_ldo_signoff", "arguments": {"original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR", "conditions": conds, "project_dir": project, "board_uuid": b_uuid_mcp}},
    })
    mcp_write_blocked = srv_eco.handle_message({
        "jsonrpc": "2.0", "id": 94, "method": "tools/call",
        "params": {
            "name": "execute_sandbox_eco",
            "arguments": {
                "project_dir": project,
                "board_uuid": b_uuid_mcp,
                "candidate_lcsc_or_name": "C404027",
                "sandbox_root": str(tmp_path / "mcp_sb"),
                "dry_run": False,
                "user_confirmed": True,
            },
        },
    })
    assert mcp_write_blocked["result"]["isError"] is True
    assert mcp_write_blocked["result"]["structuredContent"].get("host_write_gate_blocked") is True
    assert not (tmp_path / "mcp_sb").exists()

    srv = SpecGuardMCPServer(allowed_base_dirs=[CASES_DIR], allow_write_eco=False)
    blocked_path = srv.handle_message({
        "jsonrpc": "2.0",
        "id": 99,
        "method": "tools/call",
        "params": {
            "name": "extract_datasheet_specs",
            "arguments": {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"},
        },
    })
    assert blocked_path["result"]["isError"] is True
    assert "白名单" in blocked_path["result"]["structuredContent"]["error"]

    # Content-Length 帧兼容测试
    msg1 = json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"}).encode("utf-8")
    cl_in = io.BytesIO(f"Content-Length: {len(msg1)}\r\n\r\n".encode("ascii") + msg1)
    cl_out = io.BytesIO()
    assert serve_stdio_mcp(stdin=cl_in, stdout=cl_out, stderr=io.StringIO()) == 0
    raw_out = cl_out.getvalue()
    assert raw_out.startswith(b"Content-Length:")
    _, body = raw_out.split(b"\r\n\r\n", 1)
    assert json.loads(body.decode("utf-8")) == {"jsonrpc": "2.0", "id": 10, "result": {}}


def test_cli_envelope_and_interactive_agent_session(tmp_path: Path, capsys):
    ldo_out = tmp_path / "ldo_env.json"
    rc = cli_main([
        "envelope",
        "--category", "ldo",
        "--orig-pdf", str(DATASHEETS_DIR / "tps7a20.pdf"),
        "--orig-part", "TPS7A2033PDBVR",
        "--cand-pdf", str(DATASHEETS_DIR / "tlv755p.pdf"),
        "--cand-part", "TLV75533PDBVR",
        "--conditions", str(CASES_DIR / "conditions" / "case3_dual_u3_u7.json"),
        "--project", str(CASES_DIR / "Case1_Industrial_DualLDO_Board"),
        "--out-json", str(ldo_out),
        "--json",
    ])
    assert rc == 0
    payload = json.loads(ldo_out.read_text(encoding="utf-8"))
    by_ref = {e["refdes"]: e for e in payload["envelopes"]}
    assert by_ref["U3"]["envelope"]["ta_max_safe_c"] == 25.85
    assert by_ref["U7"]["verdict"] == "REJECT"

    mos_out = tmp_path / "mos_env.json"
    rc_m = cli_main([
        "envelope",
        "--category", "mosfet",
        "--orig-pdf", str(DATASHEETS_DIR / "ao3400a.pdf"),
        "--orig-part", "AO3400A",
        "--cand-pdf", str(DATASHEETS_DIR / "si2302cds.pdf"),
        "--cand-part", "Si2302CDS-T1-GE3",
        "--conditions", str(CASES_DIR / "conditions" / "case5_dual_mosfet_q1_q2.json"),
        "--out-json", str(mos_out),
    ])
    assert rc_m == 0
    mos_payload = json.loads(mos_out.read_text(encoding="utf-8"))
    mos_by_ref = {e["refdes"]: e for e in mos_payload["envelopes"]}
    assert mos_by_ref["Q1"]["envelope"]["id_rms_max_by_pd_a"] == 3.07
    assert mos_by_ref["Q2"]["verdict"] == "REJECT"

    # 多轮交互式 Agent 会话测试（含 /state 与 /exit）
    class _StubClient:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=self)

        def create(self, **kwargs):
            return SimpleNamespace(
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
                choices=[SimpleNamespace(message=SimpleNamespace(content="已收到工况并完成审查。", tool_calls=[]))],
            )

    prompts = iter(["/state", "/exit"])
    outputs: list[str] = []
    res = run_interactive_agent_session(
        ProviderConfig(vendor="stub", model="stub-model"),
        initial_prompt="检查 U3 和 U7",
        client_factory=lambda _p: _StubClient(),
        input_fn=lambda _prompt: next(prompts),
        output_fn=outputs.append,
    )
    assert len(res["turns"]) == 1
    assert res["final_answer"] == "已收到工况并完成审查。"
    assert any('"eco_policy"' in line for line in outputs)


def test_ldo_envelope_joint_feasibility_empty_region_and_dimensionless_bottleneck():
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")

    u3_25 = OperatingCondition(
        refdes="U3",
        vin_min_v=4.5,
        vin_max_v=5.25,
        vout_expected_v=3.3,
        iout_max_ma=220.0,
        en_high_min_v=1.8,
        en_low_max_v=0.15,
        cout_nominal_uf=2.2,
        cout_effective_uf=1.4,
        ambient_temp_max_c=25.0,
    )
    res_25 = analyze_ldo_envelope(orig, cand, u3_25)
    assert res_25["verdict"] == "PASS"
    # 不得将完全匹配的 vout_nom (0 V) 错判为最紧瓶颈；25°C 下按温升比 (Tj_est - Ta)/(Tj_max - Ta) 得 99.14% 才是真正最紧项
    assert res_25["tightest_bottleneck"]["check_id"] == "thermal_tj"
    assert res_25["tightest_bottleneck"]["utilization_pct"] == pytest.approx(99.14, abs=0.05)

    res_85 = analyze_ldo_envelope(orig, cand, u3_25.model_copy(update={"ambient_temp_max_c": 85.0}))
    assert res_85["verdict"] == "REJECT"
    jf = res_85["joint_feasibility"]
    assert jf["feasible_at_current_condition"] is False
    assert jf["vin_lower_bound_v"] == 4.5
    assert jf["feasible_by_lowering_vin_only"] is False
    assert jf["feasible_by_lowering_iout_only"] is True
    assert jf["required_candidate_rtheta_ja_max_c_per_w"] == 93.24
    assert any("可行域为空" in c for c in jf["conflicting_constraints"])
    assert any("可行域为空" in r and "88.76" in r and "93.24" in r for r in res_85["recommendations"])


def test_ldo_envelope_original_baseline_risk_u7_and_substitution_delta():
    orig = extract_datasheet(DATASHEETS_DIR / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand = extract_datasheet(DATASHEETS_DIR / "tlv755p.pdf", "TLV75533PDBVR")

    u7_no_ta = OperatingCondition(
        refdes="U7",
        vin_min_v=4.5,
        vin_max_v=5.80,
        vout_expected_v=3.3,
        iout_max_ma=220.0,
        en_high_min_v=1.8,
        en_low_max_v=0.15,
        cout_nominal_uf=2.2,
        cout_effective_uf=1.4,
    )
    res_no_ta = analyze_ldo_envelope(orig, cand, u7_no_ta)
    base = res_no_ta["original_baseline"]
    assert base["part_number"] == "TPS7A2033PDBVR"
    assert base["ta_max_safe_c"] == 22.09
    assert base["tj_est_at_25c"] == pytest.approx(127.91, abs=0.05)
    assert base["has_baseline_risk"] is True
    assert any("原设计基线热风险" in n for n in base["baseline_risk_notes"])
    delta = res_no_ta["substitution_delta"]
    assert delta["new_risks_introduced"] == ["vin_rec_max"]
    assert delta["ta_max_safe_delta_c"] == pytest.approx(-24.20, abs=0.05)

    res_25 = analyze_ldo_envelope(orig, cand, u7_no_ta.model_copy(update={"ambient_temp_max_c": 25.0}))
    assert res_25["original_baseline"]["verdict"] == "REJECT"
    assert res_25["original_baseline"]["failed_checks"] == ["thermal_tj"]
    assert res_25["substitution_delta"]["persistent_baseline_risks"] == ["thermal_tj"]
    assert res_25["substitution_delta"]["new_risks_introduced"] == ["vin_rec_max"]


def test_agent_signoff_batch_id_consistency_and_mismatch_guard(tmp_path: Path):
    session = SpecGuardToolSession()
    project = str(CASES_DIR / "Case1_Industrial_DualLDO_Board")
    conds = json.loads((CASES_DIR / "conditions" / "case3_dual_u3_u7.json").read_text(encoding="utf-8"))["conditions"]

    b_uuid = session.dispatch("inspect_eprj3_board", {"project_dir": project})["board_uuid"]
    assert session.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"})["ok"]
    assert session.dispatch("extract_datasheet_specs", {"pdf_path": str(DATASHEETS_DIR / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"})["ok"]

    so1 = session.dispatch(
        "run_ldo_signoff",
        {
            "original_part": "TPS7A2033PDBVR",
            "candidate_part": "TLV75533PDBVR",
            "conditions": conds,
            "project_dir": project,
            "board_uuid": b_uuid,
        },
    )
    batch1 = so1["signoff_batch_id"]
    assert isinstance(batch1, str) and batch1.startswith("sgb_") and len(batch1) == 20

    state = session.dispatch("get_session_audit_state", {})
    assert state["last_signoff_batch_id"] == batch1

    # 错配 signoff_batch_id 必须拒绝跨批次 ECO
    mismatch = session.dispatch(
        "execute_sandbox_eco",
        {
            "project_dir": project,
            "board_uuid": b_uuid,
            "candidate_lcsc_or_name": "C404027",
            "sandbox_root": str(tmp_path / "sb_bad"),
            "dry_run": True,
            "signoff_batch_id": "sgb_0000000000000000",
        },
    )
    assert mismatch["ok"] is False
    assert "不匹配" in mismatch["error"]

    # 未确认计划摘要应携带批次号、料号与未核热学提示
    need_cfm = session.dispatch(
        "execute_sandbox_eco",
        {
            "project_dir": project,
            "board_uuid": b_uuid,
            "candidate_lcsc_or_name": "C404027",
            "sandbox_root": str(tmp_path / "sb_plan"),
            "dry_run": False,
            "user_confirmed": False,
            "signoff_batch_id": batch1,
        },
    )
    assert need_cfm["ok"] is False and need_cfm["confirmation_required"] is True
    assert need_cfm["plan"]["signoff_batch_id"] == batch1
    assert need_cfm["plan"]["thermal_unverified_refdes"] == ["U3"]

    # 匹配批次号执行 dry_run 并导出交付包，确认全链一致
    dry = session.dispatch(
        "execute_sandbox_eco",
        {
            "project_dir": project,
            "board_uuid": b_uuid,
            "candidate_lcsc_or_name": "C404027",
            "sandbox_root": str(tmp_path / "sb_ok"),
            "dry_run": True,
            "signoff_batch_id": batch1,
        },
    )
    assert dry["ok"] is True
    assert dry["signoff_batch_id"] == batch1
    assert dry["execution_mode"] == "sandbox_copy_preview_dry_run"

    exp1 = session.dispatch("export_signoff_deliverables", {"out_dir": str(tmp_path / "out1")})
    assert exp1["ok"] is True and exp1["signoff_batch_id"] == batch1
    trace1 = json.loads(Path(exp1["written_files"]["agent_trace_json"]).read_text(encoding="utf-8"))
    assert trace1["signoff_batch_id"] == batch1
    assert trace1["eco_batch_id"] == batch1

    # 工况变更后生成不同批次号
    conds_25 = [dict(c, ambient_temp_max_c=25.0) for c in conds]
    so2 = session.dispatch(
        "run_ldo_signoff",
        {
            "original_part": "TPS7A2033PDBVR",
            "candidate_part": "TLV75533PDBVR",
            "conditions": conds_25,
            "project_dir": project,
            "board_uuid": b_uuid,
        },
    )
    batch2 = so2["signoff_batch_id"]
    assert batch2 != batch1
    assert session.dispatch("get_session_audit_state", {})["last_signoff_batch_id"] == batch2
