"""Compare original vendor PDFs against the same set of board operating conditions."""
from __future__ import annotations

import html
import math
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .datasheet_evidence import extract_datasheet
from .eco_transaction import apply_board_provenance_gate
from .eprj3_parser import load_board_snapshot, locate_refdes_context
from .manual_evidence import apply_manual_overrides, assert_manual_overrides_did_not_clear_reject, normalize_manual_overrides
from .models import MosfetOperatingCondition, OperatingCondition, SignOffStatus
from .multi_category_signoff import evaluate_multi_mosfet
from .part_catalog import DEFAULT_LDO_CANDIDATES, DEFAULT_MOSFET_CANDIDATES, resolve_candidate_lcsc
from .pdf_grounding import extract_mosfet_datasheet
from .reporting import _status_badge_html
from .signoff_engine import evaluate_multi_refdes
from .supply_intel import load_pricing_catalog, lookup_quote


_CATALOG = {"ldo": DEFAULT_LDO_CANDIDATES, "mosfet": DEFAULT_MOSFET_CANDIDATES}
# Comparison metric, sign-off check ID, unit. Order also defines the tie-break.
_METRICS = {
    "ldo": (("vin_rec_max", "vin_rec_max", "V"), ("thermal_tj", "thermal_tj", "°C")),
    "mosfet": (("vds_max", "vds_max", "V"), ("pd_loss", "rds_on_power", "W")),
}
_TITLE = "SpecGuard-EDA 多厂商候选器件横向比选"
_FOOTER = "SpecGuard-EDA · #嘉立创EDA AI生态热身赛"


def default_candidate_catalog(category: str, orig_part: str) -> list[tuple[str, str, str | None]]:
    """Return catalog identities only. Electrical limits always come from a supplied PDF."""
    if category not in _CATALOG:
        raise ValueError("category 可选 ldo 或 mosfet")
    return [entry for entry in _CATALOG[category] if entry[1].casefold() != orig_part.strip().casefold()]


def candidate_entry(entry) -> tuple[str | Path, str, str | None]:
    """Accept a Python tuple or the JSON representation used by the workbench and tools."""
    if isinstance(entry, dict):
        entry = (entry.get("pdf_path", entry.get("pdf")),
                 entry.get("part_number", entry.get("part")), entry.get("lcsc"))
    if not isinstance(entry, (tuple, list)) or len(entry) not in (2, 3):
        raise ValueError("每个候选需提供 PDF 路径、完整料号及可选立创编号")
    path, part = entry[:2]
    lcsc = entry[2] if len(entry) == 3 else None
    if not isinstance(path, (str, Path)) or not str(path).strip():
        raise ValueError("请提供候选 PDF 路径")
    if not isinstance(part, str) or not part.strip():
        raise ValueError("请提供候选完整料号")
    if lcsc is not None and not isinstance(lcsc, str):
        raise ValueError("立创编号需要字符串")
    return path, part.strip(), lcsc


def validate_conditions(category, rows):
    if category not in _CATALOG:
        raise ValueError("category 可选 ldo 或 mosfet")
    model = OperatingCondition if category == "ldo" else MosfetOperatingCondition
    if not isinstance(rows, (list, tuple)) or not rows:
        raise ValueError("conditions 需要含位号工况的非空数组")
    conditions = []
    seen = set()
    for row in rows:
        if isinstance(row, model):
            row = row.model_dump()
        if not isinstance(row, dict):
            raise ValueError("工况对象须与器件品类匹配")
        unknown = row.keys() - model.model_fields.keys()
        if unknown:
            raise ValueError("未知工况字段 " + ", ".join(sorted(unknown)))
        ref = row.get("refdes")
        if not isinstance(ref, str) or not ref.strip():
            raise ValueError("请提供 位号")
        ref = ref.strip()
        if ref.casefold() in seen:
            raise ValueError("同一次签核包含重复位号")
        seen.add(ref.casefold())
        values = {**row, "refdes": ref}
        ambient = values.get("ambient_temp_max_c")
        if isinstance(ambient, str) and not ambient.strip():
            values["ambient_temp_max_c"] = None
        item = model.model_validate(values)
        if any(isinstance(v, float) and not math.isfinite(v) for v in item.model_dump().values()):
            raise ValueError("工况数值必须有限，缺证字段请留空")
        conditions.append(item)
    return conditions


def _margin_order(margins, metrics):
    # Missing optional margins sort after measured values and never become fictitious zeroes.
    return tuple(-margins[name] if name in margins else math.inf for name, _, _ in metrics)


def _margin_text(margins, metrics):
    return "、".join(f"{name} {margins[name]:+g} {unit}"
                    for name, _, unit in metrics if name in margins) or "—"


def _comparison_cell(result, metrics):
    checks = {}
    for check in result.checks:
        omitted = {k for k in ("selected_rds_on_tier", "pd_est_w") if getattr(check, k) is None}
        data = check.model_dump(mode="json", exclude=omitted)
        sources = list(data["evidence"])
        if check.selected_rds_on_tier:
            sources.append(data["selected_rds_on_tier"])
        for evidence in sources:
            if evidence["datasheet_file"]:
                evidence["datasheet_file"] = Path(evidence["datasheet_file"]).as_posix()
        checks[check.check_id] = data
    return {
        "status": result.status.value,
        **({"thermal_evaluated": result.thermal_evaluated, "signoff_scope": result.signoff_scope,
            "max_safe_ambient_c": result.max_safe_ambient_c} if result.thermal_evaluated is not None else {}),
        "warnings": result.warnings,
        "key_margins": {name: checks[cid]["margin"] for name, cid, _ in metrics
                        if cid in checks and checks[cid]["margin"] is not None},
        "missing_evidence": sorted({gap for c in checks.values() for gap in c["missing_evidence"]}),
        "bottlenecks": [cid for cid, c in checks.items() if c["status"] != "PASS"],
        "checks": checks,
    }


def _recommend(ref, ranking, metrics, orig_part):
    passed = [r for r in ranking if r["per_refdes"][ref]["status"] == "PASS"]
    if passed:
        best = min(passed, key=lambda r: (_margin_order(r["per_refdes"][ref]["key_margins"], metrics),
                                          r["part_number"].casefold()))
        margins = best["per_refdes"][ref]["key_margins"]
        return {"action": "REPLACE", "part_number": best["part_number"], "missing_evidence": [],
                "reason": "签核通过。关键裕量为 " + _margin_text(margins, metrics) + "。"}
    review = [r for r in ranking if r["per_refdes"][ref]["status"] == "MANUAL_REVIEW"]
    if review:
        best = min(review, key=lambda r: (len(r["per_refdes"][ref]["missing_evidence"]),
                                          r["part_number"].casefold()))
        gaps = best["per_refdes"][ref]["missing_evidence"]
        return {"action": "VERIFY_MISSING_EVIDENCE", "part_number": best["part_number"],
                "missing_evidence": gaps, "reason": f"保留原件，优先补齐 {len(gaps)} 项证据后复核。"}
    causes = []
    for row in ranking:
        checks = row["per_refdes"][ref]["checks"]
        failed = [cid for cid, c in checks.items() if c["status"] == "REJECT"]
        causes.append(f"{row['part_number']}（{'、'.join(failed)}）")
    return {"action": "KEEP_ORIGINAL", "part_number": orig_part, "missing_evidence": [],
            "reason": "全部候选均有越限或不兼容项。" + "，".join(causes) + "。"}


def _board_plan(ranking, recommendations, orig_part):
    first = ranking[0]
    if first["pass_count"] == len(recommendations):
        part = first["part_number"]
        refs = list(recommendations)
        return ("SINGLE_PART_FULL_REPLACE", {part: refs},
                f"{part} 通过全部 {len(refs)} 个目标位号签核，可用同一料号替换 {'、'.join(refs)}。")
    plan = {}
    review = []
    for ref, rec in recommendations.items():
        part = rec["part_number"] if rec["action"] == "REPLACE" else orig_part
        plan.setdefault(part, []).append(ref)
        if rec["action"] == "VERIFY_MISSING_EVIDENCE":
            review.append(f"{ref} 的 {rec['part_number']}")
    instructions = []
    if first["pass_count"]:
        strategy = "SELECTIVE_BOM_SPLIT"
        instructions.append("按位号拆分 BOM。")
    elif review:
        strategy = "MANUAL_REVIEW_REQUIRED"
    else:
        strategy = "KEEP_ALL_ORIGINAL"
    for part, refs in plan.items():
        action = "保留原件" if part == orig_part else "替换为"
        instructions.append(f"{'、'.join(refs)} {action} {part}。")
    if review:
        instructions.append(f"按缺证清单复核 {'、'.join(review)}。")
    return strategy, plan, "".join(instructions)


def compare_candidates(
    category: str, orig_pdf: str | Path, orig_part: str,
    conditions: Sequence[OperatingCondition | MosfetOperatingCondition | dict],
    candidates: Sequence[tuple[str | Path, str, str | None]] | None = None,
    datasheets_dir: str | Path = "datasheets", project_dir: str | Path | None = None,
    board_name: str | None = None, *, require_thermal_check: bool = False,
    manual_overrides: Sequence[dict[str, Any]] | None = None,
    pricing_catalog: dict[str, Any] | None = None,
    pricing_path: str | Path | None = None,
) -> dict[str, Any]:
    """Rank candidates by verdict counts, then by the worst PASS margin in each native unit."""
    conditions = validate_conditions(category, conditions)
    if not isinstance(orig_part, str) or not orig_part.strip():
        raise ValueError("请提供原器件完整料号")
    orig_part = orig_part.strip()
    if not Path(orig_pdf).is_file():
        raise FileNotFoundError(f"未找到原器件 PDF {orig_pdf}")
    if pricing_catalog is None and pricing_path is not None:
        pricing_catalog = load_pricing_catalog(pricing_path)
    if manual_overrides is not None and not isinstance(manual_overrides, (list, tuple)):
        raise ValueError("manual_overrides 需要数组")
    override_list = normalize_manual_overrides(list(manual_overrides or []))
    applied = []
    if candidates is None:
        directory = Path(datasheets_dir)
        candidates = [(directory / name, part, lcsc)
                      for name, part, lcsc in default_candidate_catalog(category, orig_part)
                      if (directory / name).is_file()]
    entries = []
    seen = set()
    for entry in candidates:
        path, part, lcsc = candidate_entry(entry)
        key = part.casefold()
        if key == orig_part.casefold():
            continue
        if key in seen:
            raise ValueError(f"候选料号重复 {part}")
        if not Path(path).is_file():
            raise FileNotFoundError(f"未找到候选 PDF {path}")
        seen.add(key)
        entries.append((path, part, resolve_candidate_lcsc(part, lcsc)))
    if not entries:
        raise ValueError("未找到原件以外的候选 PDF，请核对候选清单或手册目录")

    refs = [c.refdes for c in conditions]
    contexts = {}
    if project_dir is not None:
        snapshot = load_board_snapshot(project_dir, board_name=board_name)
        board_name = snapshot.board_name
        for ref in refs:
            if ref not in snapshot.components:
                raise ValueError(f"工程中没有位号 {ref}")
            contexts[ref] = locate_refdes_context(snapshot, ref)

    extract = extract_datasheet if category == "ldo" else extract_mosfet_datasheet
    original = extract(orig_pdf, orig_part)
    orig_quote = lookup_quote(pricing_catalog, orig_part, resolve_candidate_lcsc(orig_part))
    metrics = _METRICS[category]
    ranking = []
    for path, part, lcsc in entries:
        sheet = extract(path, part)
        applicable = [
            item for item in override_list
            if isinstance(item, dict) and (
                item.get("target") == "original"
                or (item.get("target") == "candidate" and (
                    (item.get("part_number") is not None and str(item["part_number"]).strip().casefold() == part.casefold())
                    or (item.get("part_number") is None and len(entries) == 1)
                ))
            )
        ]
        if category == "ldo":
            base_results = evaluate_multi_refdes(original, sheet, conditions, contexts, require_thermal_check=require_thermal_check)
        else:
            base_results = evaluate_multi_mosfet(original, sheet, conditions, contexts)
        if applicable:
            orig_use, sheet_use, audit = apply_manual_overrides(original, sheet, category, applicable)
            if category == "ldo":
                results = evaluate_multi_refdes(orig_use, sheet_use, conditions, contexts, require_thermal_check=require_thermal_check)
            else:
                results = evaluate_multi_mosfet(orig_use, sheet_use, conditions, contexts)
            assert_manual_overrides_did_not_clear_reject(base_results, results)
            for r in results:
                r.warnings.extend(audit)
        else:
            results = base_results
        applied.extend(item for item in applicable if item not in applied)
        if project_dir is not None:
            apply_board_provenance_gate(snapshot, results)
        cells = {r.refdes: _comparison_cell(r, metrics) for r in results}
        passed = [c for c in cells.values() if c["status"] == "PASS"]
        pass_margins = {}
        review_margins = {}
        for name, _, _ in metrics:
            values = [c["key_margins"][name] for c in passed if name in c["key_margins"]]
            if values:
                pass_margins[name] = min(values)
        if category == "mosfet":
            for name, cid, _ in metrics:
                measured = [c["key_margins"][name] for c in cells.values() if c["status"] == "MANUAL_REVIEW"
                            and c["checks"][cid]["status"] == "PASS" and name in c["key_margins"]]
                if measured:
                    review_margins[name] = min(measured)
        quote = lookup_quote(pricing_catalog, part, lcsc)
        price_delta = None
        if quote and orig_quote and quote.get("unit_price_cny") is not None and orig_quote.get("unit_price_cny") is not None:
            price_delta = round(quote["unit_price_cny"] - orig_quote["unit_price_cny"], 6)
        ranking.append({
            "part_number": part, "pdf_path": Path(path).as_posix(), "lcsc": lcsc,
            "manufacturer": sheet.manufacturer, "doc_revision": sheet.doc_revision,
            "pass_count": len(passed), "reject_count": sum(c["status"] == "REJECT" for c in cells.values()),
            "manual_review_count": sum(c["status"] == "MANUAL_REVIEW" for c in cells.values()),
            "pass_margins": pass_margins, "pass_margin_summary": _margin_text(pass_margins, metrics),
            **({"review_margins": review_margins, "review_margin_summary": _margin_text(review_margins, metrics)}
               if category == "mosfet" else {}),
            **({"quote": quote, "unit_price_delta_cny": price_delta} if pricing_catalog is not None else {}),
            "per_refdes": cells,
        })
    ranking.sort(key=lambda r: (-r["pass_count"], r["reject_count"], r["manual_review_count"],
                                _margin_order(r["pass_margins"], metrics), _margin_order(r.get("review_margins", {}), metrics),
                                r["part_number"].casefold()))
    for rank, row in enumerate(ranking, 1):
        row["rank"] = rank
    recommendations = {ref: _recommend(ref, ranking, metrics, orig_part) for ref in refs}
    strategy, plan, summary = _board_plan(ranking, recommendations, orig_part)
    order = "、".join(f"{name}（{unit}）" for name, _, unit in metrics)
    result = {
        "category": category, "orig_part": orig_part, "orig_pdf": Path(orig_pdf).as_posix(),
        "project_dir": Path(project_dir).as_posix() if project_dir is not None else None, "board_name": board_name,
        "refdes": refs,
        "conditions": [
            c.model_dump(
                mode="json",
                exclude={k for k in ("en_high_max_v", "en_low_min_v") if getattr(c, k, None) is None},
            )
            for c in conditions
        ],
        "ranking": ranking,
        "ranking_rule": f"先按通过数降序、拒绝数升序、待复核数升序，再依次比较 {order}。"
                        "每项取通过位号中有该项数据的最小裕量，裕量大的优先，缺测项排后。"
                        + ("若仍同分，比较待复核位号已通过电气项的最小裕量。待复核位号保留原件。" if category == "mosfet" else "")
                        + "同分按料号字母序。"
                        + ("（参考单价与库存仅作供应链辅助参考，绝不覆盖电气安全排序。）" if pricing_catalog is not None else ""),
        "per_refdes_recommendations": recommendations, "board_strategy": strategy,
        "bom_plan": plan, "strategy_summary": summary,
    }
    if override_list:
        result["applied_manual_overrides"] = applied
        result["unapplied_manual_overrides"] = [
            {"override": item, "reason": "多候选补证需要指定候选完整料号" if item.get("target") == "candidate"
             and not item.get("part_number") else "目标或候选料号与本次比选不匹配"}
            for item in override_list if item not in applied
        ]
    if pricing_catalog is not None:
        result["pricing_meta"] = {
            "snapshot_date": pricing_catalog.get("snapshot_date"),
            "currency": pricing_catalog.get("currency", "CNY"),
            "source": pricing_catalog.get("source"),
            "snapshot_notice": pricing_catalog.get("snapshot_notice"),
            "orig_quote": orig_quote,
        }
    return result


def _report_tables(report):
    refs = report["refdes"]
    metrics = _METRICS[report["category"]]
    key_checks = {cid for _, cid, _ in metrics}
    has_pricing = bool(report.get("pricing_meta"))
    matrix, decisions, details = [], [], []
    for row in report["ranking"]:
        cells = row["per_refdes"]
        extra_pricing = []
        if has_pricing:
            q = row.get("quote") or {}
            price_txt = f"¥{q['unit_price_cny']:g}" if q.get("unit_price_cny") is not None else "报价待查"
            if row.get("unit_price_delta_cny") is not None:
                price_txt += f" ({row['unit_price_delta_cny']:+g})"
            stock_txt = f"{q['stock_qty']:,}" if q.get("stock_qty") is not None else "—"
            extra_pricing = [price_txt, stock_txt]
        matrix.append([str(row["rank"]), row["manufacturer"] or "待核实", row["part_number"],
                       *(cells[ref]["status"] for ref in refs), row["pass_margin_summary"]]
                      + ([row.get("review_margin_summary", "—")] if report["category"] == "mosfet" else [])
                      + extra_pricing)
        for ref, cell in cells.items():
            for warning in cell.get("warnings", []):
                item = "thermal_tj" if report["category"] == "ldo" else "ID / PD 环温降额"
                details.append([row["part_number"], ref, item, "待核验", warning, "—"])
            for cid, check in cell["checks"].items():
                if cid not in cell["bottlenecks"] and cid not in key_checks:
                    continue
                citations = dict.fromkeys(f"{Path(ev['datasheet_file']).name} · {ev['doc_revision'] or '版本待补'} · "
                                          f"{ev['section']} P.{ev['page']}" for ev in check["evidence"])
                explanation = [check["reason"], check["formula"], "、".join(check["missing_evidence"])]
                details.append([row["part_number"], ref, cid, check["status"],
                                " · ".join(filter(None, explanation)), " / ".join(citations) or "待补"])
    for ref, rec in report["per_refdes_recommendations"].items():
        decisions.append([ref, rec["action"], rec["part_number"], rec["reason"],
                          "、".join(rec["missing_evidence"]) or "—"])
    return [
        ("多厂商候选 × 位号矩阵", ["排名", "厂商", "候选料号", *refs, "通过位号最小裕量"]
         + (["待复核位号已通过电气项裕量"] if report["category"] == "mosfet" else [])
         + (["参考单价(快照)", "参考库存(快照)"] if has_pricing else []), matrix),
        ("逐位号推荐", ["位号", "动作", "料号", "工程依据", "待补证项"], decisions),
        ("瓶颈项与关键裕量依据", ["候选料号", "位号", "核验项", "状态", "原因、公式与缺证项", "手册依据"], details),
    ]


def render_compare_markdown(report: dict[str, Any]) -> str:
    def escape(value):
        safe = html.escape(value, quote=False).replace("\n", " ")
        return re.sub(r"([\\|`*\[\]])", r"\\\1", safe)

    lines = [f"# {_TITLE}", "", f"原器件 {escape(report['orig_part'])} · {report['category'].upper()}", "",
             f"**{report['board_strategy']}**　{escape(report['strategy_summary'])}", "", report["ranking_rule"]]
    for title, headers, rows in _report_tables(report):
        lines.extend(["", f"## {title}", "", "| " + " | ".join(map(escape, headers)) + " |",
                      "| " + " | ".join("---" for _ in headers) + " |"])
        lines.extend("| " + " | ".join(map(escape, row)) + " |" for row in rows)
    return "\n".join([*lines, "", _FOOTER, ""])


def render_compare_html(report: dict[str, Any]) -> str:
    badges = {status.value: _status_badge_html(status) for status in SignOffStatus}

    def cell(value):
        return badges.get(value) or html.escape(value)

    sections = []
    for title, headers, rows in _report_tables(report):
        head = "".join(f'<th scope="col">{html.escape(h)}</th>' for h in headers)
        body = "".join("<tr>" + "".join(f"<td>{cell(v)}</td>" for v in row) + "</tr>" for row in rows)
        sections.append(f"<section><h2>{title}</h2><div class='scroll'><table><thead><tr>{head}</tr></thead>"
                        f"<tbody>{body}</tbody></table></div></section>")
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_TITLE}</title><style>
*{{box-sizing:border-box}}body{{margin:0;background:#f5f7fb;color:#1e293b;font:15px/1.55 "Segoe UI","Microsoft YaHei",sans-serif}}
main{{max-width:1180px;margin:auto;padding:clamp(12px,3vw,28px)}}header,section{{border-radius:12px;padding:20px;margin-bottom:16px}}
header{{color:white;background:linear-gradient(135deg,#0f172a,#1e3a8a)}}h1{{font-size:23px}}h2{{font-size:18px}}
h1,h2,p{{margin:0 0 8px}}section{{background:white;border:1px solid #e2e8f0}}.scroll{{overflow-x:auto}}
table{{width:100%;border-collapse:collapse;font-size:13px}}th,td{{padding:8px;text-align:left;vertical-align:top;border-bottom:1px solid #e2e8f0}}
th{{background:#f8fafc}}td{{overflow-wrap:anywhere}}footer{{text-align:center;color:#64748b;font-size:12px}}
</style></head><body><main><header><h1>{_TITLE}</h1><p>{html.escape(report['orig_part'])} · {html.escape(report['category'].upper())}</p></header>
<section><h2>全板 BOM 策略</h2><strong>{html.escape(report['board_strategy'])}</strong>
<p>{html.escape(report['strategy_summary'])}</p><p>{html.escape(report['ranking_rule'])}</p></section>
{''.join(sections)}<footer>{_FOOTER}</footer></main></body></html>"""
