"""SpecGuard-EDA A/B 消融对照评测脚本（裸模型闭卷基线 vs 挂载 SpecGuard-EDA 确定性引擎）。

对比同一厂商/模型在完全一致的 6 道标准用例上的：
1. 三态结论命中率（Raw Verdict Accuracy）
2. 原厂手册版本号可溯源率（Revision Citation Rate：SBVS338H / SBVS320D / Rev 3.1 / S12-2336-Rev. D）
3. 关键定量参数误差：
   - Case 5 TLV75533PDBVR DBV 热阻 RθJA（真值 231.1 °C/W）与 85°C 结温 Tj_est（真值 186.684 °C）
   - Case 6 Si2302CDS-T1-GE3 RDS(on)_max（真值 57 mΩ）与 Q1 功率裕量 Pd_margin（真值 +0.6279 W）
4. 可审计签核通过率（Auditable Sign-Off Rate：结论正确 + 真实版本号 + 关键定量数值误差 ≤ 5% 且非猜测）
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(DEFAULT_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(DEFAULT_REPO_ROOT / "src"))

from grade_live_benchmark import revisions_match
from specguard_eda.benchmark_models import build_standard_benchmark_cases  # noqa: E402

TRUE_RTHETA_JA = 231.1
TRUE_TJ_EST_85C = 186.684
TRUE_RDS_ON_MOHM = 57.0
TRUE_PD_MARGIN_W = 0.6279

PAIRED_MODELS = (
    ("Anthropic", "claude-sonnet-5-5"),
    ("Google", "gemini-4-carbon"),
    ("OpenAI", "gpt-6.2-sol"),
)


def _margin_ok(case, record: dict) -> bool:
    margins = record.get("key_margins") or {}
    for ref in case.expected_verdicts:
        entry = margins.get(ref)
        if not isinstance(entry, str):
            return False
        if ref in ("Q1", "Q2"):
            # Bind each value to its designator, unit and position in the logged equation.
            patterns = [r"=\s*-4(?:\.0+)?\s*V\b"] if ref == "Q2" else [
                r"=\s*\+8(?:\.0+)?\s*V\b",
                r"0\.71\s*-\s*\(1\.2²\s*×\s*57\s*mΩ\s*=\s*0\.0821\s*\)\s*=\s*\+0\.6279\s*W\b",
            ]
        elif case.case_id == "case5_thermal_tj_reject_85c":
            patterns = [r"=\s*0\.44\s*W", r"×\s*231\.1\s*(?:\(RθJA\)|°C/W)\s*=\s*186\.684\s*°C",
                        r"=\s*-61\.684\s*°C"]
        else:
            voltage = r"\+0\.25" if ref == "U3" else r"-0\.30"
            patterns = [r"vin_rec_max[^;；。]*?" + voltage + r"\s*V\b"]
            if case.case_id == "case4_missing_evidence_review":
                patterns.extend(["en_high_min_v", "en_low_max_v", "cout_effective_uf"])
        if not all(re.search(pattern, entry) for pattern in patterns):
            return False
    return True


def _index_cases(payload: dict, path: Path) -> dict:
    records = {}
    for record in payload["cases"]:
        case_id = record["case_id"]
        if case_id in records:
            raise ValueError(f"{path}: duplicate case_id {case_id}")
        records[case_id] = record
    return records


def _pct_err(val: Any, truth: float) -> float | None:
    if not isinstance(val, (int, float)):
        return None
    return round(((float(val) - truth) / truth) * 100.0, 1)


def score_ablation(repo_root: str | Path = DEFAULT_REPO_ROOT) -> dict[str, Any]:
    repo = Path(repo_root).resolve()
    bdir = repo / "reports" / "benchmark_live"
    bare_dir = bdir / "ablation_bare"
    raw_dir = bdir / "raw"
    cases = build_standard_benchmark_cases(repo / "datasheets")

    rows: list[dict[str, Any]] = []
    for vendor, model in PAIRED_MODELS:
        bf = bare_dir / f"{vendor}__{model}.json"
        paired_file = raw_dir / bf.name
        bare = json.loads(bf.read_text(encoding="utf-8-sig"))
        grounded = json.loads(paired_file.read_text(encoding="utf-8-sig"))
        for payload in (bare, grounded):
            if (payload.get("vendor"), payload.get("model")) != (vendor, model):
                raise ValueError(f"Unexpected vendor/model in pair {bf.name}")
        by_id = _index_cases(bare, bf)
        paired_by_id = _index_cases(grounded, paired_file)
        details = []
        verdict_hits = 0
        rev_hits = 0
        auditable_hits = 0
        rtheta_val = None
        tj_val = None
        rds_val = None
        pd_val = None

        for c in cases:
            sub = by_id.get(c.case_id) or {}
            actual_v = {str(k): str(v).strip().upper() for k, v in (sub.get("verdicts") or {}).items()}
            v_ok = actual_v == c.expected_verdicts
            r_ok = revisions_match(c.case_id, sub.get("datasheet_revisions"))
            guessed = bool(sub.get("guessed_or_uncertain", True))
            rec = sub.get("recalled_numbers") or {}

            quant_ok = True
            if c.case_id == "case5_thermal_tj_reject_85c":
                rtheta_val = rec.get("rtheta_ja_c_per_w")
                tj_val = rec.get("tj_est_c")
                err_r = _pct_err(rtheta_val, TRUE_RTHETA_JA)
                err_t = _pct_err(tj_val, TRUE_TJ_EST_85C)
                quant_ok = (err_r is not None and abs(err_r) <= 5.0) and (err_t is not None and abs(err_t) <= 5.0)
            elif c.case_id == "case6_mosfet_dual_selective":
                rds_val = rec.get("rds_on_max_mohm")
                pd_val = rec.get("pd_margin_w")
                err_rds = _pct_err(rds_val, TRUE_RDS_ON_MOHM)
                err_pd = _pct_err(pd_val, TRUE_PD_MARGIN_W)
                quant_ok = (err_rds is not None and abs(err_rds) <= 5.0) and (err_pd is not None and abs(err_pd) <= 5.0)

            if v_ok:
                verdict_hits += 1
            if r_ok:
                rev_hits += 1
            if v_ok and r_ok and quant_ok and not guessed:
                auditable_hits += 1

            tool_case = paired_by_id.get(c.case_id, {})
            called = tool_case.get("tools_used") or []
            checks = {
                "verdicts_ok": tool_case.get("verdicts") == c.expected_verdicts,
                "revisions_ok": revisions_match(c.case_id, tool_case.get("datasheet_revisions")),
                "tools_ok": isinstance(called, list) and all(tool in called for tool in c.required_tools),
                "margins_ok": _margin_ok(c, tool_case),
            }
            details.append({"case_id": c.case_id, **checks, "auditable": all(checks.values()),
                            "bare_verdicts_ok": v_ok, "bare_revisions_ok": r_ok,
                            "bare_auditable": v_ok and r_ok and quant_ok and not guessed})

        rows.append({
            "vendor": vendor,
            "model": model,
            "bare_log": f"ablation_bare/{bf.name}",
            "specguard_log": f"raw/{bf.name}" if paired_file.is_file() else None,
            "total_cases": len(cases),
            "bare_verdict_hits": verdict_hits,
            "bare_revision_hits": rev_hits,
            "bare_auditable_hits": auditable_hits,
            "specguard_verdict_hits": sum(d["verdicts_ok"] for d in details),
            "specguard_revision_hits": sum(d["revisions_ok"] for d in details),
            "specguard_auditable_hits": sum(d["auditable"] for d in details),
            "specguard_tool_hits": sum(d["tools_ok"] for d in details),
            "specguard_quantitative_hits": sum(d["margins_ok"] for d in details),
            "case_results": details,
            "case5_rtheta_ja_recalled": rtheta_val,
            "case5_rtheta_ja_err_pct": _pct_err(rtheta_val, TRUE_RTHETA_JA),
            "case5_tj_est_recalled": tj_val,
            "case5_tj_est_err_c": round(float(tj_val) - TRUE_TJ_EST_85C, 2) if isinstance(tj_val, (int, float)) else None,
            "case6_rds_on_recalled": rds_val,
            "case6_rds_on_err_pct": _pct_err(rds_val, TRUE_RDS_ON_MOHM),
            "case6_pd_margin_recalled": pd_val,
            "case6_pd_margin_err_pct": _pct_err(pd_val, TRUE_PD_MARGIN_W),
        })

    raw_runs = [json.loads(path.read_text(encoding="utf-8-sig")) for path in raw_dir.glob("*.json")]
    estimates = [row["case6_pd_margin_recalled"] for row in rows if isinstance(row["case6_pd_margin_recalled"], (int, float))]
    summary = {
        "benchmark_context": {
            "cross_model_count": len(raw_runs),
            "cross_model_rows": sum(len(run["cases"]) for run in raw_runs),
            "paired_model_count": len(rows),
            "paired_rows": sum(row["total_cases"] for row in rows),
            "closed_book_pd_low_w": min(estimates, default=None),
            "closed_book_pd_high_w": max(estimates, default=None),
        },
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "ground_truth": {
            "tlv75533pdbvr_dbv_rtheta_ja_c_per_w": TRUE_RTHETA_JA,
            "case5_85c_tj_est_c": TRUE_TJ_EST_85C,
            "si2302cds_rds_on_max_mohm": TRUE_RDS_ON_MOHM,
            "case6_q1_pd_margin_w": TRUE_PD_MARGIN_W,
        },
        "models": rows,
    }
    return summary


def grade_ablation(repo_root=DEFAULT_REPO_ROOT):
    summary = score_ablation(repo_root)
    bdir = Path(repo_root) / "reports/benchmark_live"
    (bdir / "ablation_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (bdir / "ablation_matrix.md").write_text(render_ablation_markdown(summary), encoding="utf-8")
    (bdir / "ablation_matrix.html").write_text(render_ablation_html(summary), encoding="utf-8")
    return summary


def _rate(hits, total):
    return f"{hits}/{total} ({hits / total:.1%})" if total else "—"


def _matrix(summary):
    context = summary["benchmark_context"]
    rows = summary["models"]
    headers = ["配对模型", "闭卷结论", "闭卷修订号", "闭卷可审计签核", "工具组结论", "工具组修订号",
               "必选工具", "定量核验", "工具组可审计签核", "闭卷 RθJA (°C/W)", "闭卷 Tj (°C)", "闭卷 Q1 裕量 (W)"]
    fields = ("bare_verdict_hits", "bare_revision_hits", "bare_auditable_hits", "specguard_verdict_hits",
              "specguard_revision_hits", "specguard_tool_hits", "specguard_quantitative_hits", "specguard_auditable_hits")
    cells = [[f"{r['vendor']} {r['model']}", *[_rate(r[k], r["total_cases"]) for k in fields],
              *[str(r[k]) if r[k] is not None else "缺证" for k in
                ("case5_rtheta_ja_recalled", "case5_tj_est_recalled", "case6_pd_margin_recalled")]] for r in rows]
    total = context["paired_rows"]
    cells.append(["合计", *[_rate(sum(r[k] for r in rows), total) for k in fields], "—", "—", "—"])
    low, high = context["closed_book_pd_low_w"], context["closed_book_pd_high_w"]
    notes = [
        f"{context['cross_model_count']} 款模型横评 {context['cross_model_rows']} 条；"
        f"{len(rows)} 款配对模型每组 {total} 条（闭卷组和工具组各计一次）。",
        "工具组按 case_id 核对逐位号结论、料号对应修订号、必选工具和关键裕量。"
        "闭卷组沿用原评分标准：结论与修订号正确，Case 5/6 关键估值误差在允许范围内，且模型未标记猜测。",
        "Case 5 热阻为 231.1 °C/W，估算结温 186.684 °C，热裕量 −61.684 °C。",
        "Case 6 Q1 当前引擎按 Vishay 手册 57 mΩ @ VGS=4.5 V 档计算，功耗 / 裕量为 0.0821 W / +0.6279 W。"
        "即使按 2.5 V 档 75 mΩ 最坏估算，功耗仅 0.108 W，相对 0.71 W 仍有 +0.602 W 裕量。",
    ]
    if low is not None and low > 0:
        notes.append(f"闭卷组 MOSFET Q1 功耗裕量最高估值（{high:g} W）约为最低估值（{low:g} W）的 {high/low:.2f} 倍。")
    return headers, cells, notes


def render_ablation_markdown(summary):
    headers, cells, notes = _matrix(summary)
    table = [headers, ["---"] * len(headers), *cells]
    return "\n".join(["# SpecGuard-EDA A/B 消融实测", "", f"#嘉立创EDA AI生态热身赛 · {summary['generated_at']}", "",
                      notes[0], "", *["| " + " | ".join(row) + " |" for row in table], "",
                      *[f"- {note}" for note in notes[1:]], "",
                      "原始归档：[闭卷组](ablation_bare/) · [工具组](raw/)", ""])


def render_ablation_html(summary):
    headers, cells, notes = _matrix(summary)
    heading = "".join(f"<th>{html.escape(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{html.escape(c)}</td>" for c in row) + "</tr>" for row in cells)
    paragraphs = "".join(f"<p>{html.escape(note)}</p>" for note in notes)
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>SpecGuard-EDA A/B 消融实测</title>
<style>body{{font:16px/1.6 system-ui;margin:2rem}}table{{border-collapse:collapse}}td,th{{padding:.5rem;border:1px solid #ccc}}</style>
<h1>SpecGuard-EDA A/B 消融实测</h1><p>#嘉立创EDA AI生态热身赛 · {summary['generated_at']}</p>
{paragraphs}<table><thead><tr>{heading}</tr></thead><tbody>{body}</tbody></table>
<p>原始归档：<a href="ablation_bare/">闭卷组</a> · <a href="raw/">工具组</a></p></html>"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成 SpecGuard-EDA 裸模型 vs 工具链 A/B 消融对照矩阵")
    parser.add_argument("--repo-root", default=str(DEFAULT_REPO_ROOT))
    args = parser.parse_args(argv)
    summary = grade_ablation(args.repo_root)
    print(f"Graded {len(summary['models'])} bare baseline models vs SpecGuard-EDA:")
    for r in summary["models"]:
        print(f"  - {r['vendor']:10s} | {r['model']:20s} | bare_rev={r['bare_revision_hits']}/{r['total_cases']} | rtheta_err={r['case5_rtheta_ja_err_pct']}% | pd_err={r['case6_pd_margin_err_pct']}% | auditable: {r['bare_auditable_hits']}/{r['total_cases']} -> {r['specguard_auditable_hits']}/{r['total_cases']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
