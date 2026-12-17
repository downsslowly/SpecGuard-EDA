"""SpecGuard-EDA 统一命令行入口（`specguard`）。

提供 18 个面向硬件工程师与评委复现的子命令：
- `specguard ui`             ：启动零额外依赖本地交互式 Web Workbench 工作台
- `specguard doctor`         ：检查嘉立创EDA CLI 连接状态、版本与本地运行环境
- `specguard inspect`        ：解析 `.eprj3` 整目录工程（BOM、器件实例、目标位号拓扑）
- `specguard scan`           ：离线扫描全板同料多位号的供电轨差异（有源/无源分级降噪）
- `specguard extract-pdf`    ：从真实原厂 PDF 抽取带文档版本、热阻与页码引用的结构化规格
- `specguard pdf-search`     ：面向任意中英文原厂 PDF 的通用额定值/引脚证据检索
- `specguard signoff`        ：执行固定输出 LDO 10 项（含 thermal_tj）确定性三态签核并生成报告
- `specguard envelope`       ：确定性安全工作包络与边界敏感度反推（LDO 最高环温/降额曲线、MOSFET 电流/RDS(on) 预算）
- `specguard branch-solve`   ：LDO 电源支路联合约束求解与同封装外围阻容联动多物料 ECO 规划
- `specguard kit-optimize`   ：缺料条件下的整板可交付数量（齐套率）联合优化与多版本 BOM 协同求解
- `specguard compare`        ：按位号比较多个厂商的 LDO 或 MOSFET 并生成 BOM 策略与参考报价对照
- `specguard eco`            ：在整目录隔离工作副本执行 LDO 选择性替代料 ECO 与重开四项硬断言审计
- `specguard mosfet-signoff` ：执行功率 MOSFET 7 项确定性三态签核并生成报告
- `specguard mosfet-eco`     ：在整目录隔离工作副本执行功率 MOSFET 选择性 ECO 与重开审计
- `specguard generic-signoff`：面向任意 IC 品类（DC-DC / 运放 / 电平转换等）的通用三态签核
- `specguard agent`          ：使用任意 OpenAI 兼容模型运行单轮或多轮交互式工具调用 Agent（含宿主带外 ECO 确认门控）
- `specguard mcp`            ：启动零外部依赖 Stdio JSON-RPC 2.0 MCP Server（向 Claude Code/Cursor/Codex/T3 Code 暴露全部 20 项工具）
- `specguard benchmark`      ：跨多家主流大模型厂商运行 6 用例同版本兼容性横评
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.table import Table
from rich.text import Text

from specguard_eda.agent_runner import ProviderConfig, run_agent_task, run_interactive_agent_session
from specguard_eda.benchmark_models import (
    DeterministicHarnessClient,
    build_standard_benchmark_cases,
    load_providers_config,
    run_benchmark_suite,
)
from specguard_eda.branch_solver import solve_ldo_branch_substitution
from specguard_eda.cli_bridge import LcedaCliBridge, LcedaCliError
from specguard_eda.compare_engine import compare_candidates, render_compare_html, render_compare_markdown, validate_conditions
from specguard_eda.datasheet_evidence import extract_datasheet, load_evidence_json
from specguard_eda.eco_transaction import apply_board_provenance_gate, execute_transactional_eco, render_eco_markdown
from specguard_eda.envelope_analyzer import analyze_ldo_envelope, analyze_mosfet_envelope
from specguard_eda.eprj3_parser import draft_conditions_from_snapshot, load_board_snapshot, locate_refdes_context, scan_board_substitution_risks
from specguard_eda.kitting_optimizer import (
    build_inventory_from_pricing_catalog,
    build_kitting_placements_from_compare_report,
    ldo_baseline_blocks_original,
    optimize_multi_board_kitting,
    optimize_single_board_kitting,
)
from specguard_eda.manual_evidence import apply_manual_overrides, assert_manual_overrides_did_not_clear_reject, normalize_manual_overrides
from specguard_eda.mcp_server import serve_stdio_mcp
from specguard_eda.models import DeviceSpecSheet, MosfetOperatingCondition, OperatingCondition, RefdesContext, SignOffStatus
from specguard_eda.multi_category_signoff import evaluate_generic_substitution, evaluate_multi_mosfet, validate_generic_conditions
from specguard_eda.pdf_grounding import extract_mosfet_datasheet, search_pdf_evidence, verify_grounded_spec_sheet
from specguard_eda.part_catalog import resolve_candidate_lcsc
from specguard_eda.reporting import (
    build_manual_rework_guidance,
    render_audit_html,
    render_eco_order_markdown,
    render_lcsc_bom_csv,
    render_signoff_markdown,
)
from specguard_eda.signoff_engine import evaluate_multi_refdes
from specguard_eda.supply_intel import load_pricing_catalog

console = Console()


def _load_conditions(path: str | Path) -> list[OperatingCondition]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    items = raw.get("conditions") if isinstance(raw, dict) else raw
    return validate_conditions("ldo", items)


def _load_manual_evidence(path: Optional[str]) -> list[dict]:
    if not path:
        return []
    raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    items = raw.get("manual_overrides") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError("manual-evidence 文件需为 JSON 数组或包含 manual_overrides 数组的对象")
    return normalize_manual_overrides(items)


def _load_sheet(pdf_or_json: str, part_number: str, evidence_json: Optional[str] = None):
    p = Path(pdf_or_json)
    if p.suffix.lower() == ".json":
        return load_evidence_json(p)
    return extract_datasheet(p, part_number, evidence_json=evidence_json)


def cmd_doctor(_args: argparse.Namespace) -> int:
    table = Table(title="SpecGuard-EDA 环境自检")
    table.add_column("检查项", style="bold")
    table.add_column("状态")
    table.add_column("详情")

    table.add_row("Python", "[green]OK[/green]", sys.version.split()[0])
    try:
        bridge = LcedaCliBridge()
        doc = bridge.doctor()
        connected = bool(doc.get("ok") and (doc.get("value") or {}).get("connected"))
        val = doc.get("value") or {}
        ver = val.get("clientVersion") or val.get("bridgeVersion") or "unknown"
        if connected:
            table.add_row("lceda-pro CLI", "[green]CONNECTED[/green]", f"{bridge.executable} (v{ver})")
        else:
            table.add_row(
                "lceda-pro CLI",
                "[yellow]OFFLINE[/yellow]",
                f"{bridge.executable} 已定位，但桌面客户端未打开（离线签核可用，写盘 ECO 需先打开桌面端）",
            )
    except LcedaCliError as exc:
        table.add_row("lceda-pro CLI", "[red]NOT FOUND[/red]", str(exc))

    console.print(table)
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    snap = load_board_snapshot(args.project_dir, board_name=args.board)
    contexts = {}
    for raw_ref in args.refdes or []:
        ref = raw_ref.strip()
        contexts[ref] = locate_refdes_context(snap, ref).model_dump(mode="json")

    drafts = draft_conditions_from_snapshot(snap, args.refdes) if args.draft_conditions and args.refdes else []

    if args.json:
        payload = {"snapshot": snap.model_dump(mode="json"), "located_refdes": contexts}
        if drafts:
            payload["condition_drafts"] = drafts
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    console.print(
        f"[bold cyan]工程[/bold cyan]: {snap.project_name} | [bold]Board[/bold]: {snap.board_name} | "
        f"原理图器件: {len(snap.components)} | PCB器件: {len(snap.pcb_components)} | "
        f"布线指纹: {snap.pcb_routing_digest[:12]}"
    )

    bom_tbl = Table(title="板上实例 BOM 分组（已隔离内嵌库定义）")
    bom_tbl.add_column("料号 / 器件名")
    bom_tbl.add_column("数量", justify="right")
    bom_tbl.add_column("位号列表")
    for k, refs in sorted(snap.bom_groups.items()):
        bom_tbl.add_row(k, str(len(refs)), ", ".join(refs))
    console.print(bom_tbl)

    if contexts:
        ref_tbl = Table(title="目标位号拓扑定位")
        ref_tbl.add_column("位号", style="bold")
        ref_tbl.add_column("器件名 / 封装")
        ref_tbl.add_column("供电 / 输出 / EN / GND")
        ref_tbl.add_column("关联电容")
        for ref, ctx in contexts.items():
            sc = ctx["schematic_component"]
            caps = ", ".join(f"{c['refdes']}({c.get('value') or c.get('device_name')})" for c in ctx["associated_caps"])
            if ctx.get("gate_net") or ctx.get("drain_net") or ctx.get("source_net"):
                net_col = (
                    f"Supply={ctx['supply_net']} | G={ctx.get('gate_net')} / "
                    f"D={ctx.get('drain_net')} / S={ctx.get('source_net')}"
                )
            else:
                net_col = f"{ctx['supply_net']} / {ctx['output_net']} / {ctx['en_net']} / {ctx['gnd_net']}"
            ref_tbl.add_row(
                ref,
                f"{sc['device_name']} ({sc.get('footprint') or '-'})",
                net_col,
                caps or "-",
            )
        console.print(ref_tbl)
    for draft in drafts:
        console.print(f"工况草案 {draft['refdes']} ({draft['category']})", style="bold", markup=False)
        for field, source in draft["inferred_fields"].items():
            console.print(f"  {field} = {draft['condition'][field]}：{source}", markup=False)
        console.print("  待确认：" + ", ".join(draft["unconfirmed_fields"]), markup=False)
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    snapshot = load_board_snapshot(args.project_dir, board_name=args.board)
    radar = scan_board_substitution_risks(snapshot)
    if args.json:
        print(json.dumps(radar, ensure_ascii=False, indent=2))
        return 0
    console.print(f"{snapshot.project_name} · {snapshot.board_name} · {radar['total_components']} 个器件 · "
                  f"{radar['total_bom_groups']} 个 BOM 组（有源 {radar.get('active_groups', radar['total_bom_groups'])} / "
                  f"无源 {radar.get('passive_groups', 0)}）· {radar['high_risk_groups']} 个跨轨高危组", markup=False)
    table = Table(title="全板换料风险雷达")
    for heading in ("风险 / 料号", "位号 · 供电 / 输出", "网名推断", "建议动作"):
        table.add_column(heading)
    for group in radar["groups"]:
        placements = group["placements"]
        nets = "\n".join(f"{p['refdes']} · {p['supply_net'] or '—'} / {p['output_net'] or '—'}" for p in placements)
        volts = "\n".join(f"{p['inferred_voltage_v']:g} V" if p["inferred_voltage_v"] is not None else "待核"
                          for p in placements)
        row_style = ("bold red" if group["risk"] == "SPLIT_RAIL_HIGH_RISK"
                     else "dim" if group["risk"] == "PASSIVE_REVIEW" else None)
        table.add_row(Text(group["risk"] + "\n" + group["part"]), Text(nets), volts, group["action"], style=row_style)
    console.print(table)
    return 0


def cmd_extract_pdf(args: argparse.Namespace) -> int:
    sheet = _load_sheet(args.pdf_path, args.part_number, evidence_json=args.evidence_json)
    if (Path(args.pdf_path).suffix.lower() == ".pdf" and not args.evidence_json
            and not sheet.params and "datasheet_file" not in sheet.missing_fields):
        mosfet = extract_mosfet_datasheet(args.pdf_path, args.part_number)
        if "part_number" not in mosfet.missing_fields and "channel" in mosfet.params and mosfet.rds_on_tiers:
            sheet = mosfet
    if args.out:
        Path(args.out).write_text(sheet.model_dump_json(indent=2), encoding="utf-8")
        console.print(f"[green]已保存结构化手册证据至[/green] {args.out}")
        return 0

    tbl = Table(title=f"{sheet.part_number} ({sheet.doc_revision or 'N/A'}) · 封装 {sheet.package or '未知'}")
    tbl.add_column("参数", style="bold")
    tbl.add_column("值 / 范围")
    tbl.add_column("性质")
    tbl.add_column("条件")
    tbl.add_column("原厂引文")
    for k, p in sheet.params.items():
        val_s = (
            f"{p.min_value}~{p.max_value} {p.unit}"
            if p.min_value is not None and p.max_value is not None
            else f"{p.value} {p.unit}"
        )
        tbl.add_row(k, val_s, p.value_type.value, p.condition or "-", f"{p.evidence.section} P.{p.evidence.page}")
    for tier in sheet.rds_on_tiers:
        gate = f"VGS={tier.vgs_test_v:g} V"
        source = f"{tier.section} P.{tier.page}"
        tbl.add_row("RDS(on)_max", f"{tier.rds_on_max_mohm:g} mΩ", tier.rating_basis.value,
                    " · ".join(filter(None, (gate, tier.temperature_condition))), source)
        for hot in tier.temperature_limits:
            tbl.add_row("RDS(on)_max", f"{hot.rds_on_max_mohm:g} mΩ", tier.rating_basis.value,
                        f"{gate} · TJ={hot.tj_c:g} °C", source)
    for rating in sheet.ambient_ratings:
        unit = "A" if rating.param_key == "id_max" else "W"
        tbl.add_row(rating.param_key, f"{rating.value:g} {unit}", "稳态" if rating.steady_state else "限时",
                    f"TA={rating.temp_c:g} °C", f"{rating.section} P.{rating.page}")
    console.print(tbl)
    if sheet.missing_fields:
        console.print(f"[yellow]缺证字段[/yellow]: {', '.join(sheet.missing_fields)}")
    return 0


def _run_signoff_core(args: argparse.Namespace):
    orig = _load_sheet(args.orig_pdf, args.orig_part, evidence_json=args.orig_evidence_json)
    cand = _load_sheet(args.cand_pdf, args.cand_part, evidence_json=args.cand_evidence_json)
    conditions = _load_conditions(args.conditions)

    snap = None
    contexts: dict[str, RefdesContext] = {}
    if getattr(args, "project", None):
        snap = load_board_snapshot(args.project, board_name=args.board)
        for cond in conditions:
            if cond.refdes not in snap.components:
                raise ValueError(f"工程中没有位号 {cond.refdes}")
            contexts[cond.refdes] = locate_refdes_context(snap, cond.refdes)

    base_results = evaluate_multi_refdes(orig, cand, conditions, contexts=contexts or None,
                                         require_thermal_check=args.require_thermal_check)
    overrides = _load_manual_evidence(getattr(args, "manual_evidence", None))
    if overrides:
        orig_u, cand_u, audit = apply_manual_overrides(orig, cand, "ldo", overrides)
        results = evaluate_multi_refdes(orig_u, cand_u, conditions, contexts=contexts or None,
                                        require_thermal_check=args.require_thermal_check)
        assert_manual_overrides_did_not_clear_reject(base_results, results)
        for r in results:
            r.warnings.extend(audit)
    else:
        results = base_results
    if snap is not None:
        apply_board_provenance_gate(snap, results)
    return results, snap


def _write_bom(args, snapshot, results, report=None):
    if args.out_bom_csv:
        pricing = load_pricing_catalog(args.pricing) if getattr(args, "pricing", None) else None
        data = render_lcsc_bom_csv(snapshot, results, args.candidate_lcsc, args.cand_part, report,
                                   pricing_catalog=pricing)
        path = Path(args.out_bom_csv)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode("utf-8"))
        console.print(f"立创配单 BOM 已写入 {path}", markup=False)


def _print_signoff_summary(results) -> None:
    tbl = Table(title="SpecGuard-EDA 逐位号三态签核结果")
    tbl.add_column("位号", style="bold")
    tbl.add_column("原器件 → 候选器件")
    tbl.add_column("结论")
    tbl.add_column("摘要")
    color_map = {
        SignOffStatus.PASS: "green",
        SignOffStatus.REJECT: "red",
        SignOffStatus.MANUAL_REVIEW: "yellow",
    }
    for r in results:
        c = color_map[r.status]
        tbl.add_row(r.refdes, f"{r.original_part} → {r.candidate_part}", f"[{c}]{r.status.value}[/{c}]",
                    "\n".join([r.summary, *r.warnings]))
    console.print(tbl)


def cmd_signoff(args: argparse.Namespace) -> int:
    results, snapshot = _run_signoff_core(args)
    _print_signoff_summary(results)
    _write_bom(args, snapshot, results)

    if args.out_json:
        Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_json).write_text(
            json.dumps([r.model_dump(mode="json") for r in results], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    if args.out_md:
        Path(args.out_md).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_md).write_text(
            render_signoff_markdown(results, project_dir=args.project),
            encoding="utf-8",
        )
    if args.out_html:
        Path(args.out_html).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_html).write_text(render_audit_html(results), encoding="utf-8")

    return 0 if all(r.status == SignOffStatus.PASS for r in results) else 2


def _confirm_eco_or_abort(results, args: argparse.Namespace) -> bool:
    pass_refs = [r.refdes for r in results if r.status == SignOffStatus.PASS]
    keep_refs = [r.refdes for r in results if r.status != SignOffStatus.PASS]
    if args.dry_run or not pass_refs or getattr(args, "yes", False):
        return True
    console.print(
        f"\n[bold yellow]待确认 ECO 计划[/bold yellow]：将在隔离副本（{args.sandbox_root}）"
        f"仅替换 [green]{pass_refs}[/green]，保留原件 [red]{keep_refs or '无'}[/red]（原工程绝不改动）。"
    )
    if not sys.stdin.isatty():
        console.print("[red]非交互终端下需显式传入 --yes 确认写盘 ECO，已安全中止。[/red]")
        return False
    ans = input("确认执行上述选择性工作副本 ECO？[y/N]: ").strip().lower()
    if ans not in ("y", "yes"):
        console.print("[yellow]用户取消改版，原工程零改动。[/yellow]")
        return False
    return True


def cmd_eco(args: argparse.Namespace) -> int:
    results, snapshot = _run_signoff_core(args)
    _print_signoff_summary(results)
    if not _confirm_eco_or_abort(results, args):
        return 3

    report = execute_transactional_eco(
        original_project_dir=args.project,
        signoff_results=results,
        candidate_lcsc_or_name=args.candidate_lcsc,
        sandbox_root=args.sandbox_root,
        board_name=args.board,
        allow_dirty_pcb=args.allow_dirty_pcb,
        dry_run=args.dry_run, require_bound_snapshot=True,
    )

    _write_bom(args, snapshot, results, report)
    status_tag = "[green]SUCCESS[/green]" if report.success else "[yellow]ROLLED BACK / PRESERVED[/yellow]"
    console.print(f"\n事务 ECO 结论: {status_tag}")
    console.print(f"替换位号: {report.target_refdes_replaced or '无'} | 保留位号: {report.target_refdes_preserved or '无'}")
    if report.sandbox_project_dir:
        console.print(f"工作副本目录: {report.sandbox_project_dir}")
    for err in report.errors:
        console.print(f"[red]错误/拦截[/red]: {err}")
    for warn in report.warnings:
        console.print(f"[yellow]提示[/yellow]: {warn}")

    if args.out_dir:
        od = Path(args.out_dir)
        od.mkdir(parents=True, exist_ok=True)
        (od / "eco_audit_report.json").write_text(report.model_dump_json(indent=2), encoding="utf-8")
        (od / "eco_audit_report.md").write_text(render_eco_order_markdown(report), encoding="utf-8")
        (od / "eco_audit_report.html").write_text(render_audit_html(results, eco_report=report), encoding="utf-8")
        console.print(f"[green]ECO 变更单与审计报告已写入[/green]: {od}")

    return 0 if report.success or (args.dry_run and not report.errors) else 1


def _load_mosfet_conditions(path: str | Path) -> list[MosfetOperatingCondition]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    items = raw.get("conditions") if isinstance(raw, dict) else raw
    return validate_conditions("mosfet", items)


def _compare_candidate(value: str):
    fields = [field.strip() for field in value.split("::")]
    if len(fields) not in (2, 3) or not all(fields):
        raise argparse.ArgumentTypeError("请使用 pdf::part 或 pdf::part::lcsc")
    return fields[0], fields[1], fields[2] if len(fields) == 3 else None


def cmd_compare(args: argparse.Namespace) -> int:
    try:
        raw = json.loads(Path(args.conditions).read_text(encoding="utf-8-sig"))
        overrides = _load_manual_evidence(getattr(args, "manual_evidence", None))
        report = compare_candidates(
            args.category, args.orig_pdf, args.orig_part,
            raw.get("conditions") if isinstance(raw, dict) else raw,
            candidates=args.candidate, datasheets_dir=args.datasheets_dir,
            project_dir=args.project, board_name=args.board,
            require_thermal_check=args.require_thermal_check,
            manual_overrides=overrides or None,
            pricing_path=getattr(args, "pricing", None),
        )
        outputs = [(args.out_json, lambda r: json.dumps(r, ensure_ascii=False, indent=2)),
                   (args.out_md, render_compare_markdown), (args.out_html, render_compare_html)]
        for name, render in outputs:
            if name:
                path = Path(name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(render(report), encoding="utf-8")
    except (ValueError, OSError) as exc:
        console.print(Text(str(exc), style="red"))
        return 1

    refs = report["refdes"]
    colors = {"PASS": "green", "REJECT": "red", "MANUAL_REVIEW": "yellow"}
    matrix = Table(title="多厂商候选 × 位号矩阵")
    for label in ["排名", "厂商", "候选料号", *refs, "通过位号最小裕量"]:
        matrix.add_column(Text(label))
    if report["category"] == "mosfet":
        matrix.add_column("待复核位号已通过电气项裕量")
    for row in report["ranking"]:
        statuses = [row["per_refdes"][ref]["status"] for ref in refs]
        matrix.add_row(str(row["rank"]), Text(row["manufacturer"] or "待核实"), Text(row["part_number"]),
                       *(Text(state, style=colors[state]) for state in statuses), Text(row["pass_margin_summary"]),
                       *([Text(row["review_margin_summary"])] if report["category"] == "mosfet" else []))
    console.print(matrix)
    for pending in report.get("unapplied_manual_overrides", []):
        console.print(Text("未应用补证 · " + pending["reason"], style="yellow"))
    decisions = Table(title="逐位号推荐")
    for label in ("位号", "动作", "料号", "工程依据"):
        decisions.add_column(label)
    for ref, rec in report["per_refdes_recommendations"].items():
        details = " ".join([rec["reason"], "、".join(rec["missing_evidence"])]).strip()
        decisions.add_row(Text(ref), rec["action"], Text(rec["part_number"]), Text(details))
    console.print(decisions)
    console.print(Text(f"{report['board_strategy']}　{report['strategy_summary']}"))
    return 0


def cmd_pdf_search(args: argparse.Namespace) -> int:
    res = search_pdf_evidence(args.pdf_path, query_terms=args.keywords or None, max_pages=args.max_pages)
    if not res.get("ok"):
        console.print(f"[red]错误[/red]: {res.get('error')}")
        return 1
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    console.print(
        f"[bold cyan]PDF[/bold cyan]: {res['pdf_path']} ({res['page_count']} 页) | "
        f"命中高相关页码: {res['returned_pages']}"
    )
    for pg in res["pages"]:
        console.print(f"\n[bold]--- 第 {pg['page']} 页 (关键词: {', '.join(pg['matched_keywords'][:6])}) ---[/bold]")
        console.print(pg["text"][:900])
    return 0


def _run_mosfet_signoff_core(args: argparse.Namespace):
    orig = extract_mosfet_datasheet(args.orig_pdf, args.orig_part)
    cand = extract_mosfet_datasheet(args.cand_pdf, args.cand_part)
    conditions = _load_mosfet_conditions(args.conditions)
    snap = None
    contexts: dict[str, RefdesContext] = {}
    if getattr(args, "project", None):
        snap = load_board_snapshot(args.project, board_name=args.board)
        for cond in conditions:
            if cond.refdes not in snap.components:
                raise ValueError(f"工程中没有位号 {cond.refdes}")
            contexts[cond.refdes] = locate_refdes_context(snap, cond.refdes)
    base_results = evaluate_multi_mosfet(orig, cand, conditions, contexts=contexts or None)
    overrides = _load_manual_evidence(getattr(args, "manual_evidence", None))
    if overrides:
        orig_u, cand_u, audit = apply_manual_overrides(orig, cand, "mosfet", overrides)
        results = evaluate_multi_mosfet(orig_u, cand_u, conditions, contexts=contexts or None)
        assert_manual_overrides_did_not_clear_reject(base_results, results)
        for r in results:
            r.warnings.extend(audit)
    else:
        results = base_results
    if snap is not None:
        apply_board_provenance_gate(snap, results)
    return results, snap


def cmd_generic_signoff(args: argparse.Namespace) -> int:
    orig = DeviceSpecSheet.model_validate_json(Path(args.orig_json).read_text(encoding="utf-8-sig"))
    cand = DeviceSpecSheet.model_validate_json(Path(args.cand_json).read_text(encoding="utf-8-sig"))
    if args.orig_pdf:
        orig, _ = verify_grounded_spec_sheet(args.orig_pdf, orig)
    if args.cand_pdf:
        cand, _ = verify_grounded_spec_sheet(args.cand_pdf, cand)
    origin = "pdf_grounded" if args.orig_pdf and args.cand_pdf else "user_json"
    if any(s.part_number.startswith("DEMO-BUCK-") for s in (orig, cand)):
        origin = "synthetic_demo"
    raw = json.loads(Path(args.conditions).read_text(encoding="utf-8-sig"))
    items = raw.get("conditions") if isinstance(raw, dict) and "conditions" in raw else (raw if isinstance(raw, list) else [raw])
    conditions = validate_generic_conditions(items)
    snap = None
    contexts: dict[str, RefdesContext] = {}
    if getattr(args, "project", None):
        snap = load_board_snapshot(args.project, board_name=args.board)
        for cond in conditions:
            if cond.refdes not in snap.components:
                raise ValueError(f"工程中没有位号 {cond.refdes}")
            contexts[cond.refdes] = locate_refdes_context(snap, cond.refdes)
    results = [evaluate_generic_substitution(orig, cand, c, contexts.get(c.refdes)) for c in conditions]
    for result in results:
        result.evidence_origin = origin
    print(f"evidence_origin={origin}")
    if snap is not None:
        apply_board_provenance_gate(snap, results)
    _print_signoff_summary(results)
    if args.out_json:
        Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_json).write_text(
            json.dumps([r.model_dump(mode="json") for r in results], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    if args.out_md:
        Path(args.out_md).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_md).write_text(render_signoff_markdown(results, project_dir=args.project), encoding="utf-8")
    if args.out_html:
        Path(args.out_html).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_html).write_text(render_audit_html(results), encoding="utf-8")
    return 0 if all(r.status == SignOffStatus.PASS for r in results) else 2


def cmd_mosfet_signoff(args: argparse.Namespace) -> int:
    results, snapshot = _run_mosfet_signoff_core(args)
    _print_signoff_summary(results)
    _write_bom(args, snapshot, results)
    if args.out_json:
        Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_json).write_text(
            json.dumps([r.model_dump(mode="json") for r in results], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    if args.out_md:
        Path(args.out_md).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_md).write_text(render_signoff_markdown(results, project_dir=args.project), encoding="utf-8")
    if args.out_html:
        Path(args.out_html).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_html).write_text(render_audit_html(results), encoding="utf-8")
    return 0 if all(r.status == SignOffStatus.PASS for r in results) else 2


def cmd_mosfet_eco(args: argparse.Namespace) -> int:
    results, snapshot = _run_mosfet_signoff_core(args)
    _print_signoff_summary(results)
    if not _confirm_eco_or_abort(results, args):
        return 3
    report = execute_transactional_eco(
        original_project_dir=args.project,
        signoff_results=results,
        candidate_lcsc_or_name=args.candidate_lcsc,
        sandbox_root=args.sandbox_root,
        board_name=args.board,
        allow_dirty_pcb=args.allow_dirty_pcb,
        dry_run=args.dry_run, require_bound_snapshot=True,
    )
    _write_bom(args, snapshot, results, report)
    status_tag = "[green]SUCCESS[/green]" if report.success else "[yellow]ROLLED BACK / PRESERVED[/yellow]"
    console.print(f"\n事务 ECO 结论: {status_tag}")
    console.print(f"替换位号: {report.target_refdes_replaced or '无'} | 保留位号: {report.target_refdes_preserved or '无'}")
    if report.sandbox_project_dir:
        console.print(f"工作副本目录: {report.sandbox_project_dir}")
    for err in report.errors:
        console.print(f"[red]错误/拦截[/red]: {err}")
    for warn in report.warnings:
        console.print(f"[yellow]提示[/yellow]: {warn}")
    if args.out_dir:
        od = Path(args.out_dir)
        od.mkdir(parents=True, exist_ok=True)
        (od / "eco_audit_report.json").write_text(report.model_dump_json(indent=2), encoding="utf-8")
        (od / "eco_audit_report.md").write_text(render_eco_order_markdown(report), encoding="utf-8")
        (od / "eco_audit_report.html").write_text(render_audit_html(results, eco_report=report), encoding="utf-8")
        console.print(f"[green]ECO 变更单与审计报告已写入[/green]: {od}")
    return 0 if report.success or (args.dry_run and not report.errors) else 1


def _terminal_oob_eco_confirm(plan: dict) -> bool:
    orig_str = ", ".join(plan.get("original_parts") or []) or "—"
    cand_str = ", ".join(plan.get("candidate_parts") or []) or "—"
    console.print(
        f"\n[bold yellow]宿主带外 ECO 写盘确认[/bold yellow]\n"
        f"  签核批次: [cyan]{plan.get('signoff_batch_id') or '—'}[/cyan]\n"
        f"  工程 / PCB: {plan.get('project_dir')} · {plan.get('board_name')} ({plan.get('pcb_uuid')})\n"
        f"  替换物料: {orig_str} → {cand_str} (目标库标识: {plan.get('candidate_lcsc_or_name')})\n"
        f"  隔离副本目录: {plan['sandbox_root']}（原工程绝不改动）\n"
        f"  计划替换位号: [green]{plan['pass_refdes']}[/green] | 保留原件位号: [red]{plan['preserve_refdes'] or '无'}[/red]"
    )
    unverified = plan.get("thermal_unverified_refdes") or []
    if unverified:
        scopes = plan.get("signoff_scopes") or {}
        detail = ", ".join(f"{r}({scopes.get(r) or '未核热学'})" for r in unverified)
        console.print(f"  [bold red]⚠ 风险提示[/bold red]：以下 PASS 位号尚未完成高温热学全量核验：{detail}")
    ans = input("请输入 YES 确认执行隔离副本写盘 ECO（其他任意输入取消）: ").strip()
    return ans == "YES"


def cmd_agent(args: argparse.Namespace) -> int:
    if not args.interactive and not args.prompt:
        console.print("[red]非交互模式必须提供 --prompt，或传入 --interactive 进入多轮审查会话[/red]")
        return 2
    provider = ProviderConfig(
        vendor=args.vendor,
        model=args.model,
        base_url=args.base_url,
        api_key=args.api_key,
        api_key_env=args.api_key_env,
    )
    confirm_cb = None
    if not args.allow_write_eco and sys.stdin.isatty():
        confirm_cb = _terminal_oob_eco_confirm

    if args.interactive:
        run_log = run_interactive_agent_session(
            provider=provider,
            max_rounds=args.max_rounds,
            initial_prompt=args.prompt,
            allow_write_eco=args.allow_write_eco,
            confirm_eco_callback=confirm_cb,
            allowed_base_dirs=args.allowed_dir or None,
        )
    else:
        run_log = run_agent_task(
            provider=provider,
            user_prompt=args.prompt,
            max_rounds=args.max_rounds,
            allow_write_eco=args.allow_write_eco,
            confirm_eco_callback=confirm_cb,
            allowed_base_dirs=args.allowed_dir or None,
        )
        console.print(run_log["final_answer"])
    if args.out_log:
        Path(args.out_log).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out_log).write_text(json.dumps(run_log, ensure_ascii=False, indent=2), encoding="utf-8")
        console.print(f"[dim]完整运行轨迹已保存至 {args.out_log}[/dim]")
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    return serve_stdio_mcp(
        allowed_base_dirs=args.allowed_dir or None,
        allow_write_eco=bool(args.allow_write_eco),
    )


def cmd_envelope(args: argparse.Namespace) -> int:
    try:
        overrides = _load_manual_evidence(getattr(args, "manual_evidence", None))
        snap = load_board_snapshot(args.project, board_name=args.board) if args.project else None
        if args.category == "ldo":
            orig = load_evidence_json(args.orig_pdf) if Path(args.orig_pdf).suffix.lower() == ".json" else extract_datasheet(args.orig_pdf, args.orig_part)
            cand = load_evidence_json(args.cand_pdf) if Path(args.cand_pdf).suffix.lower() == ".json" else extract_datasheet(args.cand_pdf, args.cand_part)
            conditions = _load_conditions(args.conditions)
            contexts = {}
            if snap:
                for cond in conditions:
                    if cond.refdes not in snap.components:
                        raise ValueError(f"工程中没有位号 {cond.refdes}")
                    contexts[cond.refdes] = locate_refdes_context(snap, cond.refdes)
            audit_warnings: list[str] = []
            if overrides:
                base_res = evaluate_multi_refdes(orig, cand, conditions, contexts=contexts or None,
                                                 require_thermal_check=args.require_thermal_check)
                orig, cand, audit_warnings = apply_manual_overrides(orig, cand, "ldo", overrides)
                upd_res = evaluate_multi_refdes(orig, cand, conditions, contexts=contexts or None,
                                                require_thermal_check=args.require_thermal_check)
                assert_manual_overrides_did_not_clear_reject(base_res, upd_res)
            reports = []
            for cond in conditions:
                rep = analyze_ldo_envelope(
                    orig, cand, cond, contexts.get(cond.refdes),
                    require_thermal_check=args.require_thermal_check,
                )
                if audit_warnings:
                    rep["warnings"] = [*rep.get("warnings", []), *audit_warnings]
                reports.append(rep)
        else:
            orig = extract_mosfet_datasheet(args.orig_pdf, args.orig_part)
            cand = extract_mosfet_datasheet(args.cand_pdf, args.cand_part)
            conditions_m = _load_mosfet_conditions(args.conditions)
            contexts = {}
            if snap:
                for cond in conditions_m:
                    if cond.refdes not in snap.components:
                        raise ValueError(f"工程中没有位号 {cond.refdes}")
                    contexts[cond.refdes] = locate_refdes_context(snap, cond.refdes)
            audit_warnings = []
            if overrides:
                base_res = evaluate_multi_mosfet(orig, cand, conditions_m, contexts=contexts or None)
                orig, cand, audit_warnings = apply_manual_overrides(orig, cand, "mosfet", overrides)
                upd_res = evaluate_multi_mosfet(orig, cand, conditions_m, contexts=contexts or None)
                assert_manual_overrides_did_not_clear_reject(base_res, upd_res)
            reports = []
            for cond in conditions_m:
                rep = analyze_mosfet_envelope(orig, cand, cond, contexts.get(cond.refdes))
                if audit_warnings:
                    rep["warnings"] = [*rep.get("warnings", []), *audit_warnings]
                reports.append(rep)
    except (ValueError, OSError) as exc:
        console.print(Text(str(exc), style="red"))
        return 1

    payload = {
        "category": args.category,
        "original_part": orig.part_number,
        "candidate_part": cand.part_number,
        "envelopes": reports,
    }
    if args.out_json:
        out_p = Path(args.out_json)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    tbl = Table(title=f"SpecGuard-EDA 安全工作包络反推 ({args.category.upper()})")
    tbl.add_column("位号", style="bold")
    tbl.add_column("结论")
    tbl.add_column("最紧瓶颈")
    if args.category == "ldo":
        tbl.add_column("最高安全环温 Ta_max")
        tbl.add_column("板级环温安全 Iout_max")
    else:
        tbl.add_column("功耗极限 Id_rms_max")
        tbl.add_column("RDS(on) 最大预算")
    tbl.add_column("工程建议")
    color_map = {"PASS": "green", "REJECT": "red", "MANUAL_REVIEW": "yellow"}
    for rep in reports:
        env = rep["envelope"]
        bn = rep.get("tightest_bottleneck") or {}
        bn_str = f"{bn.get('check_id', '—')} ({bn.get('margin'):+g} {bn.get('unit', '')})" if bn.get("margin") is not None else bn.get("check_id", "—")
        c = color_map.get(rep["verdict"], "white")
        if args.category == "ldo":
            ta_str = f"{env['ta_max_safe_c']:.2f} °C" if env.get("ta_max_safe_c") is not None else "—"
            i_str = f"{env['iout_max_combined_at_board_ta_ma']:.2f} mA" if env.get("iout_max_combined_at_board_ta_ma") is not None else "—"
            tbl.add_row(rep["refdes"], f"[{c}]{rep['verdict']}[/{c}]", bn_str, ta_str, i_str, " ".join(rep.get("recommendations", [])))
        else:
            id_str = f"{env['id_rms_max_by_pd_a']:.2f} A" if env.get("id_rms_max_by_pd_a") is not None else "—"
            rds_str = f"{env['rds_on_max_budget_mohm']:.2f} mΩ" if env.get("rds_on_max_budget_mohm") is not None else "—"
            tbl.add_row(rep["refdes"], f"[{c}]{rep['verdict']}[/{c}]", bn_str, id_str, rds_str, " ".join(rep.get("recommendations", [])))
    console.print(tbl)
    return 0


def cmd_branch_solve(args: argparse.Namespace) -> int:
    try:
        overrides = _load_manual_evidence(getattr(args, "manual_evidence", None))
        snap = load_board_snapshot(args.project, board_name=args.board)
        orig = _load_sheet(args.orig_pdf, args.orig_part)
        cand = _load_sheet(args.cand_pdf, args.cand_part)
        conditions = _load_conditions(args.conditions)
        peripheral_catalog = (
            json.loads(Path(args.peripheral_catalog).read_text(encoding="utf-8-sig"))
            if getattr(args, "peripheral_catalog", None)
            else None
        )
        contexts = {}
        for cond in conditions:
            if cond.refdes not in snap.components:
                raise ValueError(f"工程中没有位号 {cond.refdes}")
            contexts[cond.refdes] = locate_refdes_context(snap, cond.refdes)
        audit_warnings: list[str] = []
        if overrides:
            base_res = evaluate_multi_refdes(
                orig, cand, conditions, contexts=contexts, require_thermal_check=args.require_thermal_check,
            )
            orig, cand, audit_warnings = apply_manual_overrides(orig, cand, "ldo", overrides)
            upd_res = evaluate_multi_refdes(
                orig, cand, conditions, contexts=contexts, require_thermal_check=args.require_thermal_check,
            )
            assert_manual_overrides_did_not_clear_reject(base_res, upd_res)

        solutions = []
        for cond in conditions:
            sol = solve_ldo_branch_substitution(
                orig,
                cand,
                cond,
                snapshot=snap,
                candidate_lcsc=args.candidate_lcsc,
                require_thermal_check=args.require_thermal_check,
                peripheral_catalog=peripheral_catalog,
            )
            if audit_warnings:
                sol["warnings"] = [*sol.get("warnings", []), *audit_warnings]
            solutions.append(sol)
    except (ValueError, OSError) as exc:
        console.print(Text(str(exc), style="red"))
        return 1

    payload = {
        "project_name": snap.project_name,
        "board_name": snap.board_name,
        "original_part": orig.part_number,
        "candidate_part": cand.part_number,
        "solutions": solutions,
    }
    if args.out_json:
        out_p = Path(args.out_json)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    tbl = Table(title="SpecGuard-EDA 电源支路联合约束求解与多物料 ECO 规划")
    tbl.add_column("位号", style="bold")
    tbl.add_column("直接签核")
    tbl.add_column("联合判定")
    tbl.add_column("外围联动改动")
    tbl.add_column("多物料 ECO 计划")
    tbl.add_column("说明")
    color_map = {
        "DIRECT_PASS": "green",
        "JOINT_PASS_WITH_PERIPHERAL_ECO": "cyan",
        "INFEASIBLE": "red",
        "MANUAL_REVIEW": "yellow",
    }
    for sol in solutions:
        res = sol["resolution"]
        c = color_map.get(res, "white")
        periph = ", ".join(
            f"{ch['refdes']}:{ch.get('from_value') or ch.get('from_part')}->{ch.get('to_value') or ch['to_part']}"
            for ch in (sol.get("peripheral_changes") or [])
        ) or "无"
        plan_s = " + ".join(item["refdes"] for item in (sol.get("multi_part_eco_plan") or [])) or "保留原件"
        tbl.add_row(sol["refdes"], sol["direct_verdict"], f"[{c}]{res}[/{c}]", periph, plan_s, sol["summary"])
    console.print(tbl)
    return 0


def cmd_kit_optimize(args: argparse.Namespace) -> int:
    try:
        if args.scenario_json:
            scenario = json.loads(Path(args.scenario_json).read_text(encoding="utf-8-sig"))
            if "acknowledge_baseline_risks" in scenario and type(scenario["acknowledge_baseline_risks"]) is not bool:
                raise ValueError(
                    f"scenario.acknowledge_baseline_risks 必须为严格布尔类型（true/false），禁止传入 {scenario['acknowledge_baseline_risks']!r}"
                )
            raw_sc_ack = bool(scenario.get("acknowledge_baseline_risks", False))
            eff_ack = bool(args.acknowledge_baseline_risks) or raw_sc_ack
            if "boards" in scenario:
                payload = optimize_multi_board_kitting(
                    scenario["boards"],
                    scenario["inventory"],
                    default_attrition_pct=float(args.attrition_pct if args.attrition_pct is not None else scenario.get("default_attrition_pct", 0.0)),
                    default_feeder_loss_qty=int(args.feeder_loss if args.feeder_loss is not None else scenario.get("default_feeder_loss_qty", 0)),
                    acknowledge_baseline_risks=eff_ack,
                )
            else:
                payload = optimize_single_board_kitting(
                    scenario["placements"],
                    scenario["inventory"],
                    target_qty=int(args.target_qty if args.target_qty is not None else scenario["target_qty"]),
                    max_bom_variants=int(args.max_bom_variants if args.max_bom_variants is not None else scenario.get("max_bom_variants", 2)),
                    board_name=str(scenario.get("board_name") or args.board or "Board1"),
                    default_attrition_pct=float(args.attrition_pct if args.attrition_pct is not None else scenario.get("default_attrition_pct", 0.0)),
                    default_feeder_loss_qty=int(args.feeder_loss if args.feeder_loss is not None else scenario.get("default_feeder_loss_qty", 0)),
                    acknowledge_baseline_risks=eff_ack,
                )
        else:
            if not (args.orig_pdf and args.orig_part and args.conditions and args.target_qty is not None):
                raise ValueError("未传 --scenario-json 时，必须提供 --orig-pdf、--orig-part、--conditions 与 --target-qty")
            overrides = _load_manual_evidence(getattr(args, "manual_evidence", None))
            raw_conds = json.loads(Path(args.conditions).read_text(encoding="utf-8-sig"))
            cond_items = raw_conds.get("conditions") if isinstance(raw_conds, dict) else raw_conds
            cmp_report = compare_candidates(
                args.category,
                args.orig_pdf,
                args.orig_part,
                cond_items,
                candidates=args.candidate,
                datasheets_dir=args.datasheets_dir,
                project_dir=args.project,
                board_name=args.board,
                require_thermal_check=args.require_thermal_check,
                manual_overrides=overrides or None,
                pricing_path=args.pricing,
            )
            br_map: dict[str, tuple[bool, list[str]]] = {}
            prov_blocked: set[str] = set()
            snap = load_board_snapshot(args.project, board_name=args.board) if args.project else None
            if args.category == "ldo":
                orig_sheet = _load_sheet(args.orig_pdf, args.orig_part)
                orig_eval = orig_sheet
                orig_ovs = [o for o in (overrides or []) if o.get("target") == "original"]
                if orig_ovs:
                    orig_eval, _, _ = apply_manual_overrides(orig_sheet, orig_sheet, "ldo", orig_ovs)
                for item in cond_items:
                    cond_obj = OperatingCondition(**item)
                    ref_s = cond_obj.refdes.strip()
                    if snap is not None and ref_s not in snap.components:
                        br_map[ref_s] = (True, [f"位号 {ref_s} 未出现在板上"])
                        prov_blocked.add(ref_s)
                        continue
                    ctx = locate_refdes_context(snap, ref_s) if (snap and ref_s in snap.components) else None
                    env = analyze_ldo_envelope(orig_eval, orig_eval, cond_obj, ctx, require_thermal_check=args.require_thermal_check)
                    ob = env.get("original_baseline") or {}
                    if ldo_baseline_blocks_original(ob):
                        prov_blocked.add(ref_s)
                    if ob.get("has_baseline_risk"):
                        br_map[ref_s] = (True, list(ob.get("baseline_risk_notes") or []))
            elif args.category == "mosfet":
                orig_sheet = extract_mosfet_datasheet(args.orig_pdf, args.orig_part)
                orig_eval = orig_sheet
                orig_ovs = [o for o in (overrides or []) if o.get("target") == "original"]
                if orig_ovs:
                    orig_eval, _, _ = apply_manual_overrides(orig_sheet, orig_sheet, "mosfet", orig_ovs)
                for item in cond_items:
                    cond_obj = MosfetOperatingCondition(**item)
                    ref_s = cond_obj.refdes.strip()
                    if snap is not None and ref_s not in snap.components:
                        br_map[ref_s] = (True, [f"位号 {ref_s} 未出现在板上"])
                        prov_blocked.add(ref_s)
                        continue
                    ctx = locate_refdes_context(snap, ref_s) if (snap and ref_s in snap.components) else None
                    self_res = evaluate_multi_mosfet(
                        orig_eval, orig_eval, [cond_obj], {ref_s: ctx} if ctx else None,
                    )[0]
                    if snap is not None:
                        apply_board_provenance_gate(snap, [self_res])
                    if any(ck.check_id == "board_provenance" and ck.status == SignOffStatus.REJECT for ck in self_res.checks):
                        prov_blocked.add(ref_s)
                    if self_res.status != SignOffStatus.PASS:
                        notes = [
                            f"原件 {orig_eval.part_number} 自检 {ck.check_id} ({ck.status.value}): {ck.reason}"
                            for ck in self_res.checks
                            if ck.status != SignOffStatus.PASS
                        ]
                        br_map[ref_s] = (True, notes or [self_res.summary])
            placements = build_kitting_placements_from_compare_report(
                cmp_report,
                baseline_risk_by_refdes=br_map,
                provenance_blocked_refdes=prov_blocked,
            )
            stock_ov: dict[str, int] = {}
            for pair in (args.stock_override or []):
                if "=" not in pair:
                    raise ValueError(f"--stock-override 格式应为 PART=QTY，收到: {pair!r}")
                p_name, q_str = pair.split("=", 1)
                stock_ov[p_name.strip()] = int(q_str.strip())
            if args.pricing:
                pricing_cat = load_pricing_catalog(args.pricing)
                inv = build_inventory_from_pricing_catalog(pricing_cat, stock_overrides=stock_ov)
            elif stock_ov:
                inv = {p: {"part_number": p, "available_qty": q} for p, q in stock_ov.items()}
            else:
                raise ValueError("必须提供 --pricing 或 --stock-override PART=QTY 作为库存输入")
            payload = optimize_single_board_kitting(
                placements,
                inv,
                target_qty=int(args.target_qty),
                max_bom_variants=int(args.max_bom_variants or 2),
                board_name=str(args.board or (Path(args.project).name if args.project else "Board1")),
                default_attrition_pct=float(args.attrition_pct or 0.0),
                default_feeder_loss_qty=int(args.feeder_loss or 0),
                acknowledge_baseline_risks=bool(args.acknowledge_baseline_risks),
            )
    except (ValueError, OSError, KeyError) as exc:
        console.print(Text(str(exc), style="red"))
        return 1

    if args.out_json:
        out_p = Path(args.out_json)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if "plans" in payload:
        tbl = Table(title=f"SpecGuard-EDA 缺料齐套与多版本 BOM 优化（目标 {payload['target_qty']} 套）")
        tbl.add_column("方案", style="bold")
        tbl.add_column("齐套上界", justify="right")
        tbl.add_column("工程放行", justify="right")
        tbl.add_column("缺口", justify="right")
        tbl.add_column("BOM 变体数", justify="right")
        tbl.add_column("采购总价 (CNY)", justify="right")
        for key in ("baseline_original", "max_buildable_kitting", "lowest_cost_full_order"):
            pl = payload["plans"][key]
            cost_s = f"{pl['total_procurement_cost_cny']:.2f}" if pl["total_procurement_cost_cny"] is not None else "—"
            tbl.add_row(
                key,
                str(pl["kitting_upper_bound_boards"]),
                str(pl["engineering_cleared_boards"]),
                str(pl["shortfall_boards"]),
                str(pl["bom_variant_count"]),
                cost_s,
            )
        console.print(tbl)
        console.print(f"[bold cyan]{payload['summary']}[/bold cyan]")
    else:
        console.print(f"[bold cyan]{payload['summary']}[/bold cyan]")
    return 0


def cmd_ui(args: argparse.Namespace) -> int:
    from specguard_eda.web_workbench import serve_workbench

    repo_root = Path(args.repo_root).resolve() if args.repo_root else Path.cwd().resolve()
    serve_workbench(
        repo_root=repo_root,
        host=args.host,
        port=args.port,
        open_browser=args.open_browser,
        extra_projects=args.project,
    )
    return 0


def cmd_benchmark(args: argparse.Namespace) -> int:
    cases = build_standard_benchmark_cases(args.datasheets_dir, project_dir=args.project)
    if args.offline_selftest:
        providers = [ProviderConfig(vendor="HARNESS_SELFTEST", model="deterministic-driver")]
        client_factory = lambda _p: DeterministicHarnessClient(args.datasheets_dir)
    else:
        if not args.providers:
            console.print("[red]请提供 --providers JSON 配置文件，或使用 --offline-selftest 执行流水线自检[/red]")
            return 2
        providers = load_providers_config(args.providers)
        client_factory = None

    summary = run_benchmark_suite(providers=providers, cases=cases, out_dir=args.out_dir, client_factory=client_factory)
    tbl = Table(title="SpecGuard-EDA 多模型兼容性横评结果")
    tbl.add_column("厂商", style="bold")
    tbl.add_column("模型")
    tbl.add_column("通过数")
    tbl.add_column("通过率")
    tbl.add_column("平均耗时(s)")
    for row in summary["vendor_summaries"]:
        tbl.add_row(
            row["vendor"],
            row["model"],
            f"{row['passed_count']}/{row['total_cases']}",
            f"{row['pass_rate_pct']:.1f}%",
            f"{row['avg_duration_sec']:.2f}",
        )
    console.print(tbl)
    console.print(f"[green]横评矩阵与原始日志已保存至[/green] {Path(args.out_dir).resolve()}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="specguard",
        description="SpecGuard-EDA：板级替代料适配审查与事务级 ECO 复验 Agent",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="检查运行环境与嘉立创EDA CLI 连接状态")
    p_doc.set_defaults(func=cmd_doctor)

    p_ins = sub.add_parser("inspect", help="解析 .eprj3 整目录工程并定位目标位号拓扑")
    p_ins.add_argument("project_dir", help=".eprj3 工程目录路径")
    p_ins.add_argument("--board", help="精确匹配板名、标题或 UUID，多 PCB 工程必填")
    p_ins.add_argument("--refdes", nargs="*", help="待定位的位号列表，例如 U3 U7")
    p_ins.add_argument("--draft-conditions", action="store_true", help="从目标位号拓扑生成待确认工况草案")
    p_ins.add_argument("--json", action="store_true", help="输出原始 JSON")
    p_ins.set_defaults(func=cmd_inspect)

    p_scan = sub.add_parser("scan", help="离线扫描全板同料多位号的供电轨差异")
    p_scan.add_argument("project_dir", help=".eprj3 工程目录路径")
    p_scan.add_argument("--board", help="精确匹配板名、标题或 UUID，多 PCB 工程必填")
    p_scan.add_argument("--json", action="store_true", help="输出结构化全板风险清单")
    p_scan.set_defaults(func=cmd_scan)

    p_pdf = sub.add_parser("extract-pdf", help="从原厂 PDF 抽取带章节与页码引用的结构化规格")
    p_pdf.add_argument("pdf_path", help="PDF 手册路径或证据 JSON 路径")
    p_pdf.add_argument("part_number", help="完整订货料号")
    p_pdf.add_argument("--evidence-json", help="可选补充证据 JSON 路径")
    p_pdf.add_argument("--out", help="输出 JSON 路径")
    p_pdf.set_defaults(func=cmd_extract_pdf)

    def _add_signoff_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--orig-pdf", required=True, help="原器件手册 PDF 或 JSON")
        sp.add_argument("--orig-part", required=True, help="原器件完整料号")
        sp.add_argument("--orig-evidence-json", help="原器件可选补充证据 JSON")
        sp.add_argument("--cand-pdf", required=True, help="候选器件手册 PDF 或 JSON")
        sp.add_argument("--cand-part", required=True, help="候选器件完整料号")
        sp.add_argument("--cand-evidence-json", help="候选器件可选补充证据 JSON")
        sp.add_argument("--conditions", required=True, help="逐位号工况 JSON 文件路径")
        sp.add_argument("--project", help="关联 .eprj3 工程目录")
        sp.add_argument("--board", help="精确匹配板名、标题或 UUID，多 PCB 工程必填")
        sp.add_argument("--require-thermal-check", action="store_true", help="要求结温核验，缺少 Ta 时转人工复核")

    p_so = sub.add_parser("signoff", help="执行确定性跨手册逐位号三态签核")
    _add_signoff_args(p_so)
    p_so.add_argument("--out-json", help="输出签核 JSON 路径")
    p_so.add_argument("--out-md", help="输出签核 Markdown 路径")
    p_so.add_argument("--out-html", help="输出签核 HTML 路径")
    p_so.set_defaults(func=cmd_signoff)

    p_cmp = sub.add_parser("compare", help="按板级工况横评多个厂商的候选替代料")
    p_cmp.add_argument("--category", choices=("ldo", "mosfet"), default="ldo")
    p_cmp.add_argument("--orig-pdf", required=True, help="原器件 PDF 手册路径")
    p_cmp.add_argument("--orig-part", required=True, help="原器件完整订货料号")
    p_cmp.add_argument("--conditions", required=True, help="逐位号工况 JSON 文件路径")
    p_cmp.add_argument("--project", help="关联 .eprj3 工程目录")
    p_cmp.add_argument("--board", help="精确匹配板名、标题或 UUID，多 PCB 工程必填")
    p_cmp.add_argument("--require-thermal-check", action="store_true", help="要求 LDO 结温核验")
    p_cmp.add_argument("--candidate", action="append", type=_compare_candidate, metavar="PDF::PART[::LCSC]",
                       help="可重复指定候选 PDF 路径、完整订货料号和可选立创编号")
    p_cmp.add_argument("--datasheets-dir", default="datasheets", help="默认候选目录的 PDF 所在路径")
    p_cmp.add_argument("--out-json", help="输出结构化比选报告")
    p_cmp.add_argument("--out-md", help="输出 Markdown 比选报告")
    p_cmp.add_argument("--out-html", help="输出独立离线 HTML 比选报告")
    p_cmp.set_defaults(func=cmd_compare)

    p_eco = sub.add_parser("eco", help="执行签核 + 整目录工作副本事务级 ECO 与重开四项硬断言审计")
    _add_signoff_args(p_eco)
    p_eco.add_argument("--candidate-lcsc", required=True, help="候选器件立创编号或名称")
    p_eco.add_argument("--sandbox-root", required=True, help="事务工作副本父目录")
    p_eco.add_argument("--out-dir", help="输出 Markdown/HTML/JSON 审计报告目录")
    p_eco.add_argument("--dry-run", action="store_true", help="仅做预检与副本规划，不写盘")
    p_eco.add_argument("--yes", "-y", action="store_true", help="显式确认在独立工作副本中写盘执行 ECO（跳过交互式确认）")
    p_eco.add_argument("--allow-dirty-pcb", action="store_true", help="允许在脏 PCB 状态下强行继续（默认禁止）")
    p_eco.set_defaults(func=cmd_eco)

    p_ps = sub.add_parser("pdf-search", help="面向任意中英文原厂 PDF 的通用额定值/引脚证据检索")
    p_ps.add_argument("pdf_path", help="PDF 手册路径")
    p_ps.add_argument("--keywords", nargs="*", help="可选自定义关键词")
    p_ps.add_argument("--max-pages", type=int, default=5)
    p_ps.add_argument("--json", action="store_true")
    p_ps.set_defaults(func=cmd_pdf_search)

    p_ms = sub.add_parser("mosfet-signoff", help="执行功率 MOSFET 跨手册逐位号确定性三态签核")
    p_ms.add_argument("--orig-pdf", required=True)
    p_ms.add_argument("--orig-part", required=True)
    p_ms.add_argument("--cand-pdf", required=True)
    p_ms.add_argument("--cand-part", required=True)
    p_ms.add_argument("--conditions", required=True)
    p_ms.add_argument("--project")
    p_ms.add_argument("--board")
    p_ms.add_argument("--out-json")
    p_ms.add_argument("--out-md")
    p_ms.add_argument("--out-html")
    p_ms.set_defaults(func=cmd_mosfet_signoff)

    p_me = sub.add_parser("mosfet-eco", help="执行功率 MOSFET 签核 + 整目录工作副本事务级 ECO 与重开四项硬断言审计")
    p_me.add_argument("--orig-pdf", required=True)
    p_me.add_argument("--orig-part", required=True)
    p_me.add_argument("--cand-pdf", required=True)
    p_me.add_argument("--cand-part", required=True)
    p_me.add_argument("--conditions", required=True)
    p_me.add_argument("--project", required=True)
    p_me.add_argument("--board")
    p_me.add_argument("--candidate-lcsc", required=True)
    p_me.add_argument("--sandbox-root", required=True)
    p_me.add_argument("--out-dir")
    p_me.add_argument("--dry-run", action="store_true")
    p_me.add_argument("--yes", "-y", action="store_true", help="显式确认写盘执行 MOSFET 选择性 ECO")
    p_me.add_argument("--allow-dirty-pcb", action="store_true")
    p_me.set_defaults(func=cmd_mosfet_eco)

    p_gs = sub.add_parser("generic-signoff", help="面向任意 IC 品类（DC-DC / 运放 / 电平转换等）的通用确定性三态签核")
    p_gs.add_argument("--orig-json", required=True, help="原器件带引文结构化规格 JSON")
    p_gs.add_argument("--cand-json", required=True, help="候选器件带引文结构化规格 JSON")
    p_gs.add_argument("--orig-pdf", help="按原件 PDF 逐页核验引文")
    p_gs.add_argument("--cand-pdf", help="按候选 PDF 逐页核验引文")
    p_gs.add_argument("--conditions", required=True, help="通用 IC 约束工况 JSON（单对象或 conditions 数组）")
    p_gs.add_argument("--project", help="可选，关联 .eprj3 工程目录")
    p_gs.add_argument("--board", help="可选，精确匹配板名、标题或 UUID")
    p_gs.add_argument("--out-json", help="输出签核 JSON 路径")
    p_gs.add_argument("--out-md", help="输出签核 Markdown 路径")
    p_gs.add_argument("--out-html", help="输出签核 HTML 路径")
    p_gs.set_defaults(func=cmd_generic_signoff)

    for command in (p_so, p_eco, p_ms, p_me):
        command.add_argument("--out-bom-csv", metavar="PATH", help="导出所选工程的全板立创配单 CSV")
    for command in (p_so, p_eco, p_ms, p_me, p_cmp):
        command.add_argument("--manual-evidence", metavar="JSON", help="工程师人工核对补证 JSON 文件路径（须含 reviewer 与 note）")
        command.add_argument("--pricing", metavar="FILE", help="离线参考报价/库存 JSON 或 CSV 文件路径（仅作供应链参考）")
    for command in (p_so, p_ms):
        command.add_argument("--candidate-lcsc", help="导出 BOM 时使用的目标立创编号")

    p_ag = sub.add_parser("agent", help="调用 OpenAI 兼容大模型运行工具调用 Agent（支持单轮与 --interactive 多轮会话）")
    p_ag.add_argument("--vendor", default="openai-compat", help="模型厂商名称")
    p_ag.add_argument("--model", required=True, help="模型名称")
    p_ag.add_argument("--base-url", help="OpenAI 兼容 API Base URL")
    p_ag.add_argument("--api-key", help="API Key（建议优先用环境变量）")
    p_ag.add_argument("--api-key-env", help="存放 API Key 的环境变量名")
    p_ag.add_argument("--prompt", help="工程师提问内容（非交互模式必填，交互模式可作首轮提问）")
    p_ag.add_argument("--interactive", "-i", action="store_true", help="启动多轮交互式硬件替代审查会话（支持 /state 与 /export）")
    p_ag.add_argument("--allow-write-eco", action="store_true", help="显式授权宿主写盘隔离副本 ECO（默认需终端带外 YES 确认或拦截）")
    p_ag.add_argument("--allowed-dir", action="append", default=[], metavar="DIR", help="可选，限制 Agent 可访问的文件目录白名单（可重复）")
    p_ag.add_argument("--max-rounds", type=int, default=12)
    p_ag.add_argument("--out-log", help="保存完整轨迹 JSON 路径")
    p_ag.set_defaults(func=cmd_agent)

    p_mcp = sub.add_parser("mcp", help="启动零外部依赖 Stdio JSON-RPC 2.0 MCP Server（向外部 AI IDE/CLI 暴露全部 20 项工具）")
    p_mcp.add_argument("--allow-write-eco", action="store_true", help="显式允许隔离副本写盘 ECO（默认关闭，仅开放 Dry-Run 与只读审查）")
    p_mcp.add_argument("--allowed-dir", action="append", default=[], metavar="DIR", help="限制 MCP Server 可访问的工作目录白名单（可重复）")
    p_mcp.set_defaults(func=cmd_mcp)

    p_env = sub.add_parser("envelope", help="确定性安全工作包络与边界敏感度反推（LDO 最高环温/降额曲线、MOSFET 电流/RDS(on) 预算）")
    p_env.add_argument("--category", choices=("ldo", "mosfet"), default="ldo")
    p_env.add_argument("--orig-pdf", required=True, help="原器件 PDF 手册路径")
    p_env.add_argument("--orig-part", required=True, help="原器件完整订货料号")
    p_env.add_argument("--cand-pdf", required=True, help="候选器件 PDF 手册路径")
    p_env.add_argument("--cand-part", required=True, help="候选器件完整订货料号")
    p_env.add_argument("--conditions", required=True, help="逐位号工况 JSON 文件路径")
    p_env.add_argument("--project", help="可选，关联 .eprj3 工程目录")
    p_env.add_argument("--board", help="可选，精确匹配板名、标题或 UUID")
    p_env.add_argument("--manual-evidence", metavar="JSON", help="工程师人工核对补证 JSON 文件路径")
    p_env.add_argument("--require-thermal-check", action="store_true", help="仅 LDO：强制要求结温核验")
    p_env.add_argument("--out-json", help="输出结构化安全包络 JSON 路径")
    p_env.add_argument("--json", action="store_true", help="直接向 stdout 打印结构化 JSON")
    p_env.set_defaults(func=cmd_envelope)

    p_bs = sub.add_parser("branch-solve", help="LDO 电源支路联合约束求解与同封装外围阻容联动多物料 ECO 规划")
    p_bs.add_argument("--orig-pdf", required=True, help="原器件 PDF 手册或证据 JSON 路径")
    p_bs.add_argument("--orig-part", required=True, help="原器件完整订货料号")
    p_bs.add_argument("--cand-pdf", required=True, help="候选器件 PDF 手册或证据 JSON 路径")
    p_bs.add_argument("--cand-part", required=True, help="候选器件完整订货料号")
    p_bs.add_argument("--conditions", required=True, help="逐位号工况 JSON 文件路径")
    p_bs.add_argument("--project", required=True, help="关联 .eprj3 工程目录（必填，用于解析真实电源支路）")
    p_bs.add_argument("--board", help="可选，精确匹配板名、标题或 UUID")
    p_bs.add_argument("--candidate-lcsc", help="可选，指定候选器件立创编号")
    p_bs.add_argument("--manual-evidence", metavar="JSON", help="工程师人工核对补证 JSON 文件路径")
    p_bs.add_argument("--peripheral-catalog", metavar="JSON", help="可选，自定义原厂 MLCC/电阻目录 JSON 路径")
    p_bs.add_argument("--require-thermal-check", action="store_true", help="强制要求结温核验")
    p_bs.add_argument("--out-json", help="输出结构化支路求解 JSON 路径")
    p_bs.add_argument("--json", action="store_true", help="直接向 stdout 打印结构化 JSON")
    p_bs.set_defaults(func=cmd_branch_solve)

    p_ko = sub.add_parser("kit-optimize", help="缺料条件下的整板可交付数量（齐套率）联合优化与多版本 BOM 协同求解")
    p_ko.add_argument("--scenario-json", help="直接模式/多板共享库存场景 JSON 路径（可选；省略时走联算模式）")
    p_ko.add_argument("--category", choices=("ldo", "mosfet"), default="ldo")
    p_ko.add_argument("--orig-pdf", help="联算模式：原器件 PDF 手册路径")
    p_ko.add_argument("--orig-part", help="联算模式：原器件完整订货料号")
    p_ko.add_argument("--conditions", help="联算模式：逐位号工况 JSON 文件路径")
    p_ko.add_argument("--project", help="联算模式：关联 .eprj3 工程目录")
    p_ko.add_argument("--board", help="可选，板名、标题或 UUID")
    p_ko.add_argument("--candidate", action="append", type=_compare_candidate, metavar="PDF::PART[::LCSC]",
                      help="可重复指定候选 PDF、料号与可选立创编号")
    p_ko.add_argument("--datasheets-dir", default="datasheets", help="默认候选手册目录")
    p_ko.add_argument("--pricing", metavar="FILE", help="离线参考报价/库存 JSON 或 CSV 文件路径")
    p_ko.add_argument("--stock-override", action="append", metavar="PART=QTY",
                      help="覆盖指定料号的可用库存颗数，例如 TPS7A2033PDBVR=100（可重复）")
    p_ko.add_argument("--target-qty", type=int, help="目标生产套数")
    p_ko.add_argument("--max-bom-variants", type=int, default=None, help="最大允许 BOM 变体数（未传时沿用 --scenario-json 中的设定，默认 2）")
    p_ko.add_argument("--attrition-pct", type=float, default=None, help="贴片损耗百分比（默认 0）")
    p_ko.add_argument("--feeder-loss", type=int, default=None, help="飞达抛料余量颗数（默认 0）")
    p_ko.add_argument("--require-thermal-check", action="store_true", help="仅 LDO：强制要求结温核验")
    p_ko.add_argument("--acknowledge-baseline-risks", action="store_true", help="显式确认已处置原设计基线风险")
    p_ko.add_argument("--manual-evidence", metavar="JSON", help="工程师人工核对补证 JSON 路径")
    p_ko.add_argument("--out-json", help="输出结构化齐套求解 JSON 路径")
    p_ko.add_argument("--json", action="store_true", help="直接向 stdout 打印结构化 JSON")
    p_ko.set_defaults(func=cmd_kit_optimize)

    p_ui = sub.add_parser("ui", help="启动零依赖本地交互式 Web Workbench 工作台")
    p_ui.add_argument("--repo-root", default=".", help="SpecGuard-EDA 工程根目录（默认当前目录）")
    p_ui.add_argument("--host", default="127.0.0.1", help="监听主机（默认 127.0.0.1）")
    p_ui.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    p_ui.add_argument("--open-browser", action="store_true", help="启动后自动打开系统浏览器")
    p_ui.add_argument("--project", action="append", default=[], metavar="DIR", help="授权外部 .eprj3 工程目录，可重复")
    p_ui.set_defaults(func=cmd_ui)

    p_bm = sub.add_parser("benchmark", help="运行跨多家主流模型厂商的同版本同用例兼容性评测")
    p_bm.add_argument("--datasheets-dir", required=True, help="存放真实 PDF 手册的目录")
    p_bm.add_argument("--project", help="可选，关联 .eprj3 工程目录")
    p_bm.add_argument("--providers", help="待评测厂商 JSON 配置文件路径")
    p_bm.add_argument("--out-dir", required=True, help="横评报告与原始日志输出目录")
    p_bm.add_argument("--offline-selftest", action="store_true", help="使用离线确定性驱动做流水线自检")
    p_bm.set_defaults(func=cmd_benchmark)

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "out_bom_csv", None):
        if not args.project:
            parser.error("--out-bom-csv 需要 --project 指定全板工程")
        try:
            resolve_candidate_lcsc(args.cand_part, args.candidate_lcsc)
        except ValueError as exc:
            parser.error(str(exc))
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
