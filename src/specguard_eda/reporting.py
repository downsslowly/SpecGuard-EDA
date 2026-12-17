"""SpecGuard-EDA 审计报告渲染器（Markdown + 独立可视化 HTML）。

确保所有签核结论、量化公式、原厂手册条款/页码引用与重开四项硬断言均可一键导出并离线审阅。
"""
from __future__ import annotations

import csv
import html
import io
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from specguard_eda.models import (
    BoardSnapshot,
    EcoAuditReport,
    RefdesSignOffResult,
    SignOffStatus,
)
from .eco_transaction import _verify_manifest, check_signoff_board_provenance, delivered_parts
from .eprj3_parser import load_board_snapshot
from .part_catalog import is_verified_catalog_lcsc, resolve_candidate_lcsc
from .supply_intel import lookup_quote


def render_lcsc_bom_csv(snapshot: BoardSnapshot, signoff_results: list[RefdesSignOffResult] | None = None,
                        candidate_lcsc: str | None = None, candidate_part: str | None = None,
                        eco_report: EcoAuditReport | None = None,
                        pricing_catalog: dict | None = None) -> str:
    """Render every original placement once, using measured ECO outcomes when supplied."""
    results = signoff_results if signoff_results is not None else (eco_report.signoff_results if eco_report else [])
    by_ref = {r.refdes: r for r in results}
    if len(by_ref) != len(results) or by_ref.keys() - snapshot.components.keys():
        raise ValueError("签核位号重复或未出现在所选板上")
    placements = [ref for refs in snapshot.bom_groups.values() for ref in refs]
    if len(placements) != len(snapshot.components) or set(placements) != snapshot.components.keys():
        raise ValueError("BOM 分组与所选板的位号不一致")
    passed = {r.refdes for r in results if r.status == SignOffStatus.PASS}
    signed_peripherals: dict[str, dict[str, str]] = {}
    for r in results:
        if r.status != SignOffStatus.PASS:
            continue
        for item in r.required_peripheral_plan or []:
            if not isinstance(item, dict):
                continue
            pref = str(item.get("refdes") or "").strip()
            if not pref:
                continue
            if pref not in snapshot.components:
                raise ValueError(f"联合签核外围位号未出现在所选板上: {pref}")
            if pref in by_ref:
                raise ValueError(f"联合签核外围位号与主签核位号冲突: {pref}")
            norm_item = {
                "refdes": pref,
                "role": str(item.get("role") or "peripheral").strip(),
                "to_part": str(item.get("to_part") or "").strip(),
                "to_lcsc": str(item.get("to_lcsc") or "").strip().upper(),
            }
            prev = signed_peripherals.get(pref)
            if prev is not None and (
                prev["to_part"].casefold() != norm_item["to_part"].casefold()
                or prev["to_lcsc"] != norm_item["to_lcsc"]
            ):
                raise ValueError(f"联合签核外围位号 {pref} 存在目标物料冲突")
            signed_peripherals[pref] = norm_item

    allowed_replace = passed | set(signed_peripherals.keys())
    replacements = set(allowed_replace)
    basis = "签核替换计划"
    measured_parts = {}
    delivered = {}
    targets = set(by_ref) | set(signed_peripherals.keys())
    if eco_report is not None:
        targets.update(eco_report.target_refdes_preserved)
        targets.update(eco_report.target_refdes_replaced)
        if eco_report.rolled_back or eco_report.errors:
            replacements, basis = set(), "事务已拦截，保留原件"
        elif eco_report.success and not eco_report.diffs.get("dry_run"):
            replacements, basis = set(eco_report.target_refdes_replaced), "ECO 已执行"
            if eco_report.sandbox_project_dir:
                path = Path(eco_report.sandbox_project_dir)
                manifest = eco_report.diffs.get("audited_manifest")
                # 旧版归档可能只有历史路径。新事务须有可重读且清单匹配的交付副本。
                if path.is_dir() or manifest:
                    board = load_board_snapshot(path, board_name=snapshot.pcb_uuid)
                    delivered = delivered_parts(board, sorted(replacements))
                    if manifest:
                        _verify_manifest(path, manifest)
            for part, refs in eco_report.diffs.get("bom_after", {}).items():
                code = re.search(r" \((C[1-9][0-9]{3,})\)$", part)
                measured_parts.update(dict.fromkeys(refs, (part[:code.start()] if code else part, code[1] if code else "")))
        else:
            replacements = set(eco_report.diffs.get("planned_replace_refdes", ()))
            targets.update(eco_report.diffs.get("planned_preserve_refdes", ()))
            basis = "Dry-Run 预检计划"
    targets.update(replacements)
    if not targets <= snapshot.components.keys() or results and not replacements <= allowed_replace:
        raise ValueError("ECO 替换范围超出签核通过的位号")
    for r in results:
        if r.status == SignOffStatus.PASS and r.refdes in replacements and r.required_peripheral_plan:
            missing_p = [
                str(it.get("refdes") or "").strip()
                for it in r.required_peripheral_plan
                if isinstance(it, dict)
                and str(it.get("refdes") or "").strip()
                and str(it.get("refdes") or "").strip() not in replacements
            ]
            if missing_p:
                raise ValueError(f"联合签核主位号 {r.refdes} 缺少必备外围替换位号: {missing_p}")
    excluded_from_bom = [ref for ref in sorted(replacements) if not snapshot.components[ref].add_into_bom]
    if excluded_from_bom:
        raise ValueError(
            f"签核或联合方案要求替换的关键位号 {excluded_from_bom} 在工程中标记为不入 BOM（Add into BOM=no），"
            "导出采购清单将漏买关键物料，已阻断导出；请先在工程中恢复该位号入 BOM 后重新签核。"
        )
    mismatches = check_signoff_board_provenance(snapshot, [by_ref[r] for r in replacements if r in by_ref])
    if mismatches:
        raise ValueError(f"板上原件与签核来源不一致：{mismatches[0]['refdes']}")

    output = io.StringIO(newline="")
    output.write("\ufeff")
    writer = csv.writer(output)
    header = ["Comment", "Designator", "Footprint", "LCSC Part", "Manufacturer Part", "Quantity",
              "ECO_Action", "Notes"]
    if pricing_catalog is not None:
        header.extend(["Ref_Unit_Price_CNY", "Ref_Stock", "Quote_Source"])
    writer.writerow(header)

    def excel_text(value):
        return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value

    for refs in snapshot.bom_groups.values():
        refs = [ref for ref in refs if snapshot.components[ref].add_into_bom]
        if not refs:
            continue
        targeted = any(ref in targets for ref in refs)
        groups = {}
        for ref in refs:
            component, result = snapshot.components[ref], by_ref.get(ref)
            periph_spec = signed_peripherals.get(ref)
            part = component.manufacturer_part or component.device_name
            code = component.lcsc_part or ""
            action, notes = ("KEPT_ORIGINAL" if targeted else "UNCHANGED"), []
            if ref in replacements:
                measured_part, measured_code = measured_parts.get(ref, ("", ""))
                if ref in delivered:
                    actual = delivered[ref]
                    if ((measured_part and measured_part != actual["part"])
                            or (measured_code and measured_code != actual["lcsc"])):
                        raise ValueError(f"{ref} 交付副本与 ECO 实测 BOM 不符")
                    measured_part, measured_code = actual["part"], actual["lcsc"]
                if periph_spec is not None:
                    part = periph_spec["to_part"] or measured_part
                    if not part:
                        raise ValueError(f"联合签核外围位号 {ref} 缺少目标料号")
                    code = resolve_candidate_lcsc(part, periph_spec["to_lcsc"] or measured_code or None) or ""
                    if measured_code and code and code.upper() != measured_code.upper():
                        raise ValueError("导出的外围立创编号与重开实测 BOM 不符")
                    if measured_part and measured_part.casefold() != part.casefold():
                        raise ValueError("导出的外围目标料号与重开实测 BOM 不符")
                    action = "REPLACED"
                    notes.append(basis)
                    notes.append(f"联合外围联动升级({periph_spec['role']})")
                    if not code:
                        notes.append("目标立创编号待补")
                else:
                    part = candidate_part or (result.candidate_part if result else measured_part)
                    if not part or result and part.casefold() != result.candidate_part.casefold():
                        raise ValueError("导出的目标料号与签核候选不符")
                    code = resolve_candidate_lcsc(part, candidate_lcsc or measured_code or None) or ""
                    if measured_code and code != measured_code or measured_part and measured_part.casefold() != part.casefold():
                        raise ValueError("导出的目标料号或立创编号与重开实测 BOM 不符")
                    action = "REPLACED"
                    notes.append(basis)
                    if not code:
                        notes.append("目标立创编号待补")
                    if result is None or result.thermal_evaluated is None and not result.signoff_scope:
                        notes.append("历史记录未声明热学范围")
                    elif result.signoff_scope == "ambient_25c_only_unverified_high_temp":
                        notes.append("仅 25°C 初筛，未做高温降额")
                    elif result.signoff_scope == "ambient_derated_25c_rdson_unverified":
                        notes.append("高温导通电阻待核验")
                    elif result.thermal_evaluated is False:
                        if result.max_safe_ambient_c is not None:
                            notes.append(f"仅电气初筛(结温未核,Ta≤{result.max_safe_ambient_c:.2f}°C)")
                        else:
                            notes.append("仅电气初筛(结温未核)")
                if code and not is_verified_catalog_lcsc(part, code):
                    notes.append("UNVERIFIED_USER_SKU")
                if eco_report is not None:
                    expected = eco_report.diffs.get("expected_after_parts", {}).get(ref)
                    if expected and (part.casefold() != expected["part"].casefold() or code != expected["lcsc"]):
                        raise ValueError(f"{ref} 导出物料与 ECO 预检目标不符")
            elif result:
                notes.append(basis if result.status == SignOffStatus.PASS else result.status.value)
            if result:
                notes.extend(w for w in result.warnings if "人工核对补证" in w)
            footprint = delivered[ref]["footprint"] if ref in delivered else component.footprint
            key = (code, part, action, footprint)
            group_refs, group_notes = groups.setdefault(key, ([], []))
            group_refs.append(ref)
            group_notes.extend(n for n in notes if n not in group_notes)
        for (code, part, action, footprint), (group_refs, notes) in groups.items():
            values = {snapshot.components[r].value for r in group_refs}
            comment = values.pop() if action != "REPLACED" and len(values) == 1 else part
            fields = [comment or part, ",".join(group_refs), footprint or "", code, part,
                      str(len(group_refs)), action, " · ".join(notes)]
            if pricing_catalog is not None:
                quote = lookup_quote(pricing_catalog, part, code)
                if quote:
                    price_str = f"{quote['unit_price_cny']:.4f}".rstrip("0").rstrip(".") if quote.get("unit_price_cny") is not None else ""
                    stock_str = str(quote["stock_qty"]) if quote.get("stock_qty") is not None else ""
                    src_str = f"{quote.get('source', 'reference_snapshot')} ({quote.get('snapshot_date') or 'custom'})"
                else:
                    price_str, stock_str, src_str = "", "", "报价待查"
                fields.extend([price_str, stock_str, src_str])
            writer.writerow([excel_text(field) for field in fields])
    return output.getvalue()


def _status_badge_html(status: SignOffStatus) -> str:
    colors = {
        SignOffStatus.PASS: ("#0f5132", "#d1e7dd", "#badbcc"),
        SignOffStatus.REJECT: ("#842029", "#f8d7da", "#f5c2c7"),
        SignOffStatus.MANUAL_REVIEW: ("#664d03", "#fff3cd", "#ffecb5"),
    }
    fg, bg, bd = colors[status]
    return (
        f'<span style="display:inline-block;padding:2px 10px;border-radius:999px;'
        f'font-weight:700;font-size:12px;color:{fg};background:{bg};border:1px solid {bd};">'
        f"{html.escape(status.value)}</span>"
    )


def _bool_badge_html(ok: bool, label_ok: str = "PASS", label_fail: str = "FAIL/SKIP") -> str:
    if ok:
        return (
            '<span style="display:inline-block;padding:2px 9px;border-radius:6px;'
            'font-weight:700;font-size:12px;color:#0f5132;background:#d1e7dd;">'
            f"{html.escape(label_ok)}</span>"
        )
    return (
        '<span style="display:inline-block;padding:2px 9px;border-radius:6px;'
        'font-weight:700;font-size:12px;color:#842029;background:#f8d7da;">'
        f"{html.escape(label_fail)}</span>"
    )


def build_manual_rework_guidance(results: list[RefdesSignOffResult]) -> list[dict[str, str]]:
    """针对非同焊盘、脚位冲突、极性冲突或推荐边界越限位号，输出结构化人工改版指引。"""
    guidance: list[dict[str, str]] = []
    for r in results:
        if r.status == SignOffStatus.PASS:
            continue
        for ck in r.checks:
            if ck.status == SignOffStatus.PASS:
                continue
            if ck.check_id == "pinout_package" and ck.status == SignOffStatus.REJECT:
                guidance.append({
                    "refdes": r.refdes,
                    "issue": f"封装或引脚冲突（{ck.reason}）",
                    "action": (
                        "严禁原地替换！若为引脚功能冲突（如 Pin 4 为 BP/BYPASS 而非 NC），"
                        "需在原理图按候选手册补齐外围电路（例如 BP 脚加 10nF 旁路电容至 GND）并在 PCB 改线，"
                        "或改选与原焊盘/脚位 100% 兼容的替代料；若为封装不一致，需重新扇出焊盘并完整重跑 DRC/DFM。"
                    ),
                })
            elif ck.check_id == "channel_polarity" and ck.status == SignOffStatus.REJECT:
                guidance.append({
                    "refdes": r.refdes,
                    "issue": f"半导体极性冲突（{ck.reason}）",
                    "action": "N/P 沟道不可直接互换，请更换相同沟道极性候选料，或重新设计栅极驱动极性与高/低边拓扑。",
                })
            elif ck.status == SignOffStatus.REJECT:
                guidance.append({
                    "refdes": r.refdes,
                    "issue": f"{ck.title} 越限（{ck.formula or ck.reason}）",
                    "action": (
                        f"保留位号 `{r.refdes}` 原器件 `{r.original_part}`（同板其他 PASS 位号可独立替换并自动拆分 BOM），"
                        f"或为 `{r.refdes}` 另选满足该项边界的候选料（例如高耐压/大电流档位）。"
                    ),
                })
            elif ck.status == SignOffStatus.MANUAL_REVIEW:
                gaps = ", ".join(ck.missing_evidence) or "缺失证据"
                guidance.append({
                    "refdes": r.refdes,
                    "issue": f"{ck.title} 待补证（{gaps}）",
                    "action": "请补充对应原厂手册条款（带版本号与页码）或实测板卡工况后重新执行签核，未补证前禁止盲目改版。",
                })
    return guidance


def render_eco_order_markdown(report: EcoAuditReport) -> str:
    """生成标准化 ECO 工程变更单（含改前/改后 BOM 对比、替换策略、四项硬断言与人工改版指引）。"""
    bom_before = (report.diffs.get("bom_before") or {}) if isinstance(report.diffs, dict) else {}
    bom_after = (report.diffs.get("bom_after") or {}) if isinstance(report.diffs, dict) else {}
    cli_steps = (report.diffs.get("cli_steps") or []) if isinstance(report.diffs, dict) else []
    guidance = build_manual_rework_guidance(report.signoff_results)

    is_dry_preview = (not report.success) and (not report.rolled_back) and (not report.errors)
    status_label = (
        "SUCCESS"
        if report.success
        else ("DRY_RUN_PREVIEW (预检通过，未写盘)" if is_dry_preview else "ROLLED_BACK / PRESERVED")
    )
    planned_items = (report.diffs.get("planned_multipart_items") or []) if isinstance(report.diffs, dict) else []
    planned_replace = (report.diffs.get("planned_replace_refdes") or []) if isinstance(report.diffs, dict) else []
    lines = [
        "# SpecGuard-EDA 工程变更单（ECO）与重开复验审计报告",
        "",
        "## 一、ECO 变更单摘要",
        "",
        f"- **生成时间**：`{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`",
        f"- **原始工程目录（只读保全）**：`{report.original_project_dir}`",
        f"- **事务工作副本目录**：`{report.sandbox_project_dir or '未写入（已拦截保全原件）'}`",
        f"- **事务最终状态**：`{status_label}`",
        f"- **{'计划替换位号（Dry-Run）' if is_dry_preview else '已替换位号'}**：`{', '.join(planned_replace if is_dry_preview else report.target_refdes_replaced) or '无'}`",
        f"- **保留原件位号**：`{', '.join(report.target_refdes_preserved) or '无'}`",
        "",
    ]
    if planned_items:
        lines.extend([
            "### 多物料联动替换计划明细",
            "",
            "| 位号 | 角色 | 目标料号 | 目标立创编号 |",
            "| :--- | :--- | :--- | :--- |",
            *(
                f"| `{it.get('refdes')}` | `{it.get('role') or '-'}` | `{it.get('to_part') or '-'}` | `{it.get('to_lcsc') or '-'}` |"
                for it in planned_items
                if isinstance(it, dict)
            ),
            "",
        ])

    if cli_steps:
        lines.extend([
            "### 替换执行链路明细",
            "",
            "| 位号 | 执行策略 | SCH DRC (Err/Warn) | PCB DRC (State / Total / FailedItems) | 飞线数 | PCB 坐标复位 |",
            "| :--- | :--- | :---: | :---: | :---: | :---: |",
        ])
        for st in cli_steps:
            res = st.get("result") or {}
            lines.append(
                f"| `{st.get('refdes')}` | `{res.get('swapStrategy', 'native_replace')}` | "
                f"`{res.get('drcBeforeErrors', 0)}/{res.get('drcBeforeWarnings', 0)}` → "
                f"`{res.get('drcAfterErrors', 0)}/{res.get('drcAfterWarnings', 0)}` | "
                f"`{res.get('pcbDrcAfterState', 'N/A')} / {res.get('pcbDrcAfterViolations', 0)} / {res.get('pcbDrcAfterFailedItems', 0)}` | "
                f"`{res.get('ratlinesBefore', 0)} → {res.get('ratlinesAfter', 0)}` | "
                f"`{res.get('pcbPoseRestored', False)}` |"
            )
        lines.append("")

    reopen_audit = (report.diffs.get("reopen_native_audit") or {}) if isinstance(report.diffs, dict) else {}
    if reopen_audit:
        lines.extend([
            "### 真实客户端重开复验原生快照",
            "",
            f"- **SCH DRC**：`{reopen_audit.get('schDrcErrors', 0)} error / {reopen_audit.get('schDrcWarnings', 0)} warning`",
            f"- **PCB DRC**：`state={reopen_audit.get('pcbState')}` ｜ `totalCount={reopen_audit.get('pcbTotalCount', 0)}` ｜ `failedItems={reopen_audit.get('pcbFailedItems', 0)}`",
            f"- **PCB 飞线（Ratlines）**：`{reopen_audit.get('ratlinesTotal', 0)}`",
            "",
        ])

    if bom_before or bom_after:
        lines.extend([
            "### BOM 变更与同料拆分对比",
            "",
            "| 料号 / 器件名 | 改前位号（数量） | 改后位号（数量） | 变更说明 |",
            "| :--- | :--- | :--- | :--- |",
        ])
        for key in sorted(set(bom_before.keys()) | set(bom_after.keys())):
            b_refs = bom_before.get(key, [])
            a_refs = bom_after.get(key, [])
            if b_refs == a_refs:
                note = "未变更"
            elif not b_refs and a_refs:
                note = "新增替代料分组（BOM 拆分）"
            elif b_refs and not a_refs:
                note = "全部替换为新料"
            else:
                note = "部分位号替换，其余保留原件"
            b_s = f"{', '.join(b_refs)} ({len(b_refs)})" if b_refs else "-"
            a_s = f"{', '.join(a_refs)} ({len(a_refs)})" if a_refs else "-"
            lines.append(f"| `{key}` | {b_s} | {a_s} | {note} |")
        lines.append("")

    lines.extend([
        "## 二、保存重开四项硬断言核验",
        "",
        "| 核验项 | 状态 |",
        "| :--- | :---: |",
        f"| 预检无脏 PCB 待同步差异 | {'PASS' if report.precheck_clean else 'FAIL/SKIP'} |",
        f"| 断言 1：目标位号 BOM 更新与同料拆分 | {'PASS' if report.bom_verified else 'FAIL/SKIP'} |",
        f"| 断言 2：全部 PCB 焊盘→网络（pad→net）100% 保持 | {'PASS' if report.pad_net_verified else 'FAIL/SKIP'} |",
        f"| 断言 3：非目标布局、走线与铺铜零旁改 | {'PASS' if report.zero_collateral_drift else 'FAIL/SKIP'} |",
        f"| 断言 4：原理图 DRC 零回归 | {'PASS' if report.drc_no_regression else 'FAIL/SKIP'} |",
        f"| 原生 `lceda-pro format validate` 校验 | {'PASS' if report.format_validate_ok else 'FAIL/SKIP'} |",
        f"| 原始工程字节级 SHA-256 指纹零改动 | {'PASS' if report.diffs.get('original_digest_unchanged', True) else 'FAIL'} |",
        "",
    ])

    if guidance:
        lines.extend([
            "## 三、拦截项与人工改版指引",
            "",
            "| 位号 | 拦截/待复核问题 | 工程处理建议 |",
            "| :--- | :--- | :--- |",
        ])
        for g in guidance:
            lines.append(f"| `{g['refdes']}` | {g['issue']} | {g['action']} |")
        lines.append("")

    lines.append("## 四、逐位号跨手册电气签核依据")
    lines.append("")
    lines.append(render_signoff_markdown(report.signoff_results, title="逐位号签核明细", project_dir=report.original_project_dir))

    if report.errors:
        lines.append("## 五、错误与拦截记录")
        for err in report.errors:
            lines.append(f"- {err}")
        lines.append("")
    if report.warnings:
        lines.append("## 六、提示信息")
        for w in report.warnings:
            lines.append(f"- {w}")
        lines.append("")
    return "\n".join(lines)


def render_signoff_markdown(
    results: list[RefdesSignOffResult],
    title: str = "SpecGuard-EDA 跨手册板级替代料签核报告",
    project_dir: Optional[str] = None,
) -> str:
    """将一组逐位号签核结果渲染为可溯源的 Markdown 报告。"""
    now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        f"# {title}",
        "",
        f"- **生成时间**：`{now_s}`",
    ]
    if project_dir:
        lines.append(f"- **关联工程**：`{project_dir}`")

    pass_refs = [r.refdes for r in results if r.status == SignOffStatus.PASS]
    reject_refs = [r.refdes for r in results if r.status == SignOffStatus.REJECT]
    review_refs = [r.refdes for r in results if r.status == SignOffStatus.MANUAL_REVIEW]
    lines.extend([
        f"- **签核汇总**：PASS `{len(pass_refs)}` ({', '.join(pass_refs) or '无'}) ｜ "
        f"REJECT `{len(reject_refs)}` ({', '.join(reject_refs) or '无'}) ｜ "
        f"MANUAL_REVIEW `{len(review_refs)}` ({', '.join(review_refs) or '无'})",
        "",
        "| 位号 | 原器件 | 候选器件 | 结论 | 摘要 |",
        "| :--- | :--- | :--- | :---: | :--- |",
    ])
    for r in results:
        lines.append(
            f"| `{r.refdes}` | `{r.original_part}` | `{r.candidate_part}` | **{r.status.value}** | {r.summary} |"
        )
    lines.append("")

    for r in results:
        lines.extend([
            f"## 位号 `{r.refdes}`：`{r.original_part}` → `{r.candidate_part}` —— **{r.status.value}**",
            f"- **摘要**：{r.summary}",
            *(f"- **签核提示**　{warning}" for warning in r.warnings),
            f"- **工况来源**：`{r.condition.source_note}`",
            f"- **关联网络**：供电 `{r.supply_net}` ｜ 输出 `{r.output_net}` ｜ 使能 `{r.en_net}` ｜ 地 `{r.gnd_net}`",
            f"- **关联电容**：`{', '.join(r.associated_caps) or '未识别/未提供工程'}`",
            "",
        ])
        if r.required_peripheral_plan:
            lines.extend([
                "### 联合签核必备外围联动升级清单",
                "",
                "| 外围位号 | 角色 | 原器件 / 编号 | 必备目标料号 | 目标立创编号 | 封装 |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
                *(
                    f"| `{it.get('refdes')}` | `{it.get('role') or 'peripheral'}` | `{it.get('from_part') or '-'} ({it.get('from_lcsc') or '-'})` | `{it.get('to_part') or '-'}` | `{it.get('to_lcsc') or '-'}` | `{it.get('footprint') or '-'}` |"
                    for it in r.required_peripheral_plan
                    if isinstance(it, dict)
                ),
                "",
            ])
        lines.extend([
            "| 核验项 | 结论 | 量化公式 / 裕量 | 说明与原厂手册依据 |",
            "| :--- | :---: | :--- | :--- |",
        ])
        for ck in r.checks:
            ev_text = "; ".join(
                (f"{e.section} [MANUAL_OVERRIDE] {e.quote}" if e.table_or_clause == "[MANUAL_OVERRIDE]"
                 else f"{e.part_number} ({e.doc_revision or 'N/A'}) {e.section} P.{e.page}")
                for e in ck.evidence
            )
            detail = ck.reason
            if ck.missing_evidence:
                detail += f" [缺证: {', '.join(ck.missing_evidence)}]"
            if ev_text:
                detail += f" — 依据: {ev_text}"
            formula_s = ck.formula.replace("|", "\\|")
            detail_s = detail.replace("|", "\\|")
            lines.append(f"| {ck.title} | **{ck.status.value}** | `{formula_s}` | {detail_s} |")
        lines.append("")

    return "\n".join(lines)


def render_audit_html(
    signoff_results: list[RefdesSignOffResult],
    eco_report: Optional[EcoAuditReport] = None,
    title: str = "SpecGuard-EDA 板级替代料签核与 ECO 审计报告",
) -> str:
    """渲染零外部依赖、可离线直接打开的 HTML 审计报告。"""
    now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    pass_cnt = sum(1 for r in signoff_results if r.status == SignOffStatus.PASS)
    reject_cnt = sum(1 for r in signoff_results if r.status == SignOffStatus.REJECT)
    review_cnt = sum(1 for r in signoff_results if r.status == SignOffStatus.MANUAL_REVIEW)

    eco_section = ""
    if eco_report is not None:
        orig_ok = bool(eco_report.diffs.get("original_digest_unchanged", True))
        is_dry_preview = (not eco_report.success) and (not eco_report.rolled_back) and (not eco_report.errors)
        if eco_report.success:
            eco_status_html = _bool_badge_html(True, label_ok="ECO SUCCESS")
        elif is_dry_preview:
            eco_status_html = '<span style="display:inline-block;padding:2px 8px;border-radius:999px;font-weight:700;font-size:12px;color:#055160;background:#cff4fc;border:1px solid #9eeaf9;">DRY-RUN PREVIEW</span>'
        else:
            eco_status_html = _bool_badge_html(False, label_fail="ROLLED BACK / PRESERVED")
        err_html = ""
        if eco_report.errors:
            items = "".join(f"<li>{html.escape(e)}</li>" for e in eco_report.errors)
            err_html = f'<div class="alert alert-err"><strong>拦截 / 错误记录：</strong><ul>{items}</ul></div>'
        warn_html = ""
        if eco_report.warnings:
            items = "".join(f"<li>{html.escape(w)}</li>" for w in eco_report.warnings)
            warn_html = f'<div class="alert alert-warn"><strong>提示：</strong><ul>{items}</ul></div>'

        eco_section = f"""
        <section class="card">
          <h2>事务级工作副本 ECO 与保存重开四项硬断言 {eco_status_html}</h2>
          <div class="meta-grid">
            <div><span class="label">原始工程目录</span><code>{html.escape(eco_report.original_project_dir)}</code></div>
            <div><span class="label">事务工作副本</span><code>{html.escape(eco_report.sandbox_project_dir or '未写入（原工程保全）')}</code></div>
            <div><span class="label">已替换位号</span><code>{html.escape(', '.join(eco_report.target_refdes_replaced) or '无')}</code></div>
            <div><span class="label">保留原件位号</span><code>{html.escape(', '.join(eco_report.target_refdes_preserved) or '无')}</code></div>
          </div>
          <table>
            <thead><tr><th>审计断言</th><th>结论</th></tr></thead>
            <tbody>
              <tr><td>ECO 前脏 PCB 待同步差异预检</td><td>{_bool_badge_html(eco_report.precheck_clean)}</td></tr>
              <tr><td>断言 1：目标位号 BOM 更新与同料拆分</td><td>{_bool_badge_html(eco_report.bom_verified)}</td></tr>
              <tr><td>断言 2：全部 PCB 焊盘→网络（pad→net）100% 保持</td><td>{_bool_badge_html(eco_report.pad_net_verified)}</td></tr>
              <tr><td>断言 3：非目标器件坐标与物理走线/过孔/铺铜零旁改</td><td>{_bool_badge_html(eco_report.zero_collateral_drift)}</td></tr>
              <tr><td>断言 4：原理图 DRC 零回归</td><td>{_bool_badge_html(eco_report.drc_no_regression)}</td></tr>
              <tr><td>原生 <code>lceda-pro format validate</code> 校验</td><td>{_bool_badge_html(eco_report.format_validate_ok)}</td></tr>
              <tr><td>原始工程目录字节级 SHA-256 指纹零改动</td><td>{_bool_badge_html(orig_ok, 'UNCHANGED', 'MODIFIED')}</td></tr>
            </tbody>
          </table>
          {err_html}
          {warn_html}
        </section>
        """

    cards_html: list[str] = []
    for r in signoff_results:
        rows: list[str] = []
        for ck in r.checks:
            ev_badges = "".join(
                (f'<div class="ev">{html.escape(e.section)} [MANUAL_OVERRIDE] · {html.escape(e.quote)}</div>'
                 if e.table_or_clause == "[MANUAL_OVERRIDE]" else f'<div class="ev">{html.escape(e.part_number)} '
                f'({html.escape(e.doc_revision or "N/A")}) · '
                f'{html.escape(e.section)} · P.{e.page}</div>')
                for e in ck.evidence
            )
            gaps = (
                f'<div class="gap">缺证: {html.escape(", ".join(ck.missing_evidence))}</div>'
                if ck.missing_evidence
                else ""
            )
            rows.append(
                f"<tr>"
                f"<td><strong>{html.escape(ck.title)}</strong><div class='sub'>{html.escape(ck.check_id)}</div></td>"
                f"<td>{_status_badge_html(ck.status)}</td>"
                f"<td><code>{html.escape(ck.formula or '-')}</code></td>"
                f"<td>{html.escape(ck.reason)}{gaps}{ev_badges}</td>"
                f"</tr>"
            )
        periph_html = ""
        if r.required_peripheral_plan:
            p_rows = "".join(
                f"<tr><td><code>{html.escape(str(it.get('refdes') or ''))}</code></td>"
                f"<td><code>{html.escape(str(it.get('role') or 'peripheral'))}</code></td>"
                f"<td><code>{html.escape(str(it.get('from_part') or '-'))}</code> ({html.escape(str(it.get('from_lcsc') or '-'))})</td>"
                f"<td><strong><code>{html.escape(str(it.get('to_part') or '-'))}</code></strong></td>"
                f"<td><strong><code>{html.escape(str(it.get('to_lcsc') or '-'))}</code></strong></td>"
                f"<td><code>{html.escape(str(it.get('footprint') or '-'))}</code></td></tr>"
                for it in r.required_peripheral_plan
                if isinstance(it, dict)
            )
            periph_html = (
                "<div class='alert alert-warn'><strong>联合签核必备外围联动升级清单（执行 ECO 与采购配单必须同步替换以下位号）：</strong>"
                "<table><thead><tr><th>外围位号</th><th>角色</th><th>原器件</th><th>必备目标料号</th><th>目标立创编号</th><th>封装</th></tr></thead>"
                f"<tbody>{p_rows}</tbody></table></div>"
            )
        cards_html.append(f"""
        <section class="card">
          <div class="card-head">
            <h2>位号 <code>{html.escape(r.refdes)}</code>：{html.escape(r.original_part)} &rarr; {html.escape(r.candidate_part)}</h2>
            {_status_badge_html(r.status)}
          </div>
          <p class="summary">{html.escape(r.summary)}</p>
          {''.join('<p class="gap">' + html.escape(w) + '</p>' for w in r.warnings)}
          {periph_html}
          <div class="meta-grid">
            <div><span class="label">工况来源</span><code>{html.escape(r.condition.source_note)}</code></div>
            <div><span class="label">供电 / 输出网络</span><code>{html.escape(str(r.supply_net))} / {html.escape(str(r.output_net))}</code></div>
            <div><span class="label">使能 / 地网络</span><code>{html.escape(str(r.en_net))} / {html.escape(str(r.gnd_net))}</code></div>
            <div><span class="label">关联电容</span><code>{html.escape(', '.join(r.associated_caps) or '无')}</code></div>
          </div>
          <table>
            <thead><tr><th style="width:18%">核验项</th><th style="width:12%">结论</th><th style="width:30%">量化公式与裕量</th><th>判定说明与手册条款引用</th></tr></thead>
            <tbody>{''.join(rows)}</tbody>
          </table>
        </section>
        """)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{html.escape(title)}</title>
<style>
  :root {{ --bg:#f5f7fb; --card:#ffffff; --text:#1e293b; --muted:#64748b; --border:#e2e8f0; --accent:#2563eb; }}
  body {{ font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif; background:var(--bg); color:var(--text); margin:0; padding:28px; line-height:1.55; }}
  .container {{ max-width:1180px; margin:0 auto; }}
  header {{ background:linear-gradient(135deg,#0f172a,#1e3a8a); color:#fff; padding:24px 28px; border-radius:14px; margin-bottom:20px; }}
  header h1 {{ margin:0 0 8px 0; font-size:22px; }}
  header .sub {{ color:#cbd5e1; font-size:13px; }}
  .kpi-row {{ display:grid; grid-template-columns:repeat(3,1fr); gap:14px; margin-bottom:20px; }}
  .kpi {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:16px 20px; }}
  .kpi .num {{ font-size:28px; font-weight:800; }}
  .kpi .lbl {{ color:var(--muted); font-size:13px; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:20px 24px; margin-bottom:18px; box-shadow:0 1px 3px rgba(15,23,42,.04); }}
  .card-head {{ display:flex; justify-content:space-between; align-items:center; gap:12px; }}
  .card h2 {{ margin:0 0 10px 0; font-size:17px; }}
  .summary {{ margin:6px 0 14px 0; color:#334155; }}
  .meta-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(240px,1fr)); gap:10px; background:#f8fafc; border:1px solid var(--border); border-radius:8px; padding:12px; margin-bottom:14px; font-size:13px; }}
  .meta-grid .label {{ display:block; color:var(--muted); font-size:11px; margin-bottom:2px; }}
  code {{ background:#f1f5f9; padding:1px 6px; border-radius:4px; font-family:Consolas,Menlo,monospace; font-size:12px; word-break:break-all; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ border-bottom:1px solid var(--border); padding:9px 10px; text-align:left; vertical-align:top; }}
  th {{ background:#f8fafc; color:#334155; font-weight:700; }}
  .sub {{ font-size:11px; color:var(--muted); }}
  .ev {{ font-size:11px; color:#1d4ed8; margin-top:4px; }}
  .gap {{ font-size:11px; color:#b45309; margin-top:4px; font-weight:600; }}
  .alert {{ margin-top:12px; padding:10px 14px; border-radius:8px; font-size:13px; }}
  .alert-err {{ background:#fef2f2; border:1px solid #fecaca; color:#991b1b; }}
  .alert-warn {{ background:#fffbeb; border:1px solid #fde68a; color:#92400e; }}
  footer {{ text-align:center; color:var(--muted); font-size:12px; margin-top:24px; }}
</style>
</head>
<body>
<div class="container">
  <header>
    <h1>{html.escape(title)}</h1>
    <div class="sub">SpecGuard-EDA · 面向嘉立创EDA专业版 .eprj3 工程的确定性跨手册签核与事务级 ECO 复验系统 · 生成时间 {html.escape(now_s)}</div>
  </header>
  <div class="kpi-row">
    <div class="kpi"><div class="num" style="color:#0f5132">{pass_cnt}</div><div class="lbl">PASS（满足已核约束，可改版）</div></div>
    <div class="kpi"><div class="num" style="color:#842029">{reject_cnt}</div><div class="lbl">REJECT（越限或不兼容，已拦截）</div></div>
    <div class="kpi"><div class="num" style="color:#664d03">{review_cnt}</div><div class="lbl">MANUAL_REVIEW（缺证转人工复核）</div></div>
  </div>
  {eco_section}
  {''.join(f'<section class="card"><h2>拦截项与人工改版指引</h2><table><thead><tr><th>位号</th><th>问题</th><th>工程处理建议</th></tr></thead><tbody>' + ''.join(f'<tr><td><code>{html.escape(g["refdes"])}</code></td><td>{html.escape(g["issue"])}</td><td>{html.escape(g["action"])}</td></tr>' for g in build_manual_rework_guidance(signoff_results)) + '</tbody></table></section>' if build_manual_rework_guidance(signoff_results) else '')}
  {''.join(cards_html)}
  <footer>SpecGuard-EDA · #嘉立创EDA AI生态热身赛</footer>
</div>
</body>
</html>
"""
