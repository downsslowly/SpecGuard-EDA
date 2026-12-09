"""SpecGuard-EDA A/B 消融对照评测脚本（裸模型闭卷基线 vs 挂载 SpecGuard-EDA 确定性引擎）。

对比同一厂商/模型在完全一致的 6 道标准用例上的：
1. 三态结论命中率（Raw Verdict Accuracy）
2. 原厂手册版本号可溯源率（Revision Citation Rate：SBVS338H / SBVS320D / Rev 3.1 / S12-2336-Rev. D）
3. 关键定量参数误差：
   - Case 5 TLV75533PDBVR DBV 热阻 RθJA（真值 231.1 °C/W）与 85°C 结温 Tj_est（真值 186.684 °C）
   - Case 6 历史分数使用 bbaa115 的 4.5 V 档。当前 v1.0.0 按最低驱动电压另行复算。
4. 可审计签核通过率（Auditable Sign-Off Rate：结论正确 + 真实版本号 + 关键定量数值误差 ≤ 5% 且非猜测）
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(DEFAULT_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(DEFAULT_REPO_ROOT / "src"))

from grade_live_benchmark import revisions_match
from specguard_eda.benchmark_models import build_standard_benchmark_cases  # noqa: E402
from specguard_eda.datasheet_evidence import extract_datasheet
from specguard_eda.models import MosfetOperatingCondition
from specguard_eda.multi_category_signoff import evaluate_mosfet_substitution
from specguard_eda.pdf_grounding import extract_mosfet_datasheet

PAIRED_MODELS = (
    ("Anthropic", "claude-sonnet-5-5"),
    ("Google", "gemini-4-carbon"),
    ("OpenAI", "gpt-6.2-sol"),
)


def _reference_values(repo, archive):
    prompts = {c["case_id"]: c["prompt"] for c in
               json.loads((archive / "benchmark_cases_v1.json").read_text("utf-8-sig"))["cases"]}

    def given(prompt, field):
        m = re.search(rf"\b{field}\s*=\s*(\d+(?:\.\d+)?)", prompt)
        if not m:
            raise ValueError(f"历史题包工况缺少 {field}")
        return Decimal(m[1])

    thermal = prompts["case5_thermal_tj_reject_85c"]
    pdf = repo / "datasheets"
    ldo = extract_datasheet(pdf / "tlv755p.pdf", "TLV75533PDBVR")
    theta = Decimal(str(ldo.params["rtheta_ja"].value))
    pd_ldo = (given(thermal, "VIN_max") - given(thermal, "VOUT_expected")) * given(thermal, "IOUT_max") / 1000
    tj = given(thermal, "ambient_temp_max_c") + pd_ldo * theta

    mos_lines = dict(re.findall(r"(?m)^- (Q\d+) (.+)$", prompts["case6_mosfet_dual_selective"]))
    mos = mos_lines["Q1"]
    condition = MosfetOperatingCondition(refdes="Q1", channel="N", **{
        key: float(given(mos, key)) for key in ("id_max_a", "vds_max_v", "vgs_drive_min_v", "vgs_drive_max_v")})
    orig = extract_mosfet_datasheet(pdf / "ao3400a.pdf", "AO3400A")
    cand = extract_mosfet_datasheet(pdf / "si2302cds.pdf", "Si2302CDS-T1-GE3")
    vds_max = Decimal(str(cand.params["vds_max"].max_value))
    vin_max = Decimal(str(ldo.params["vin_rec_max"].max_value))
    historical = next(t for t in cand.rds_on_tiers if t.vgs_test_v == 4.5)
    pd_max = Decimal(str(cand.params["pd_max"].max_value))
    loss = given(mos, "id_max_a") ** 2 * Decimal(str(historical.rds_on_max_mohm)) / 1000
    result = evaluate_mosfet_substitution(orig, cand, condition)
    check = next(c for c in result.checks if c.check_id == "rds_on_power")
    if not check.selected_rds_on_tier:
        raise ValueError("当前引擎缺少 Q1 保证档依据")
    return {
        "tlv75533pdbvr_dbv_rtheta_ja_c_per_w": float(theta), "case5_85c_tj_est_c": float(tj),
        "case5_pd_w": float(pd_ldo), "case5_margin_c": float(Decimal(str(ldo.params["tj_max"].max_value)) - tj),
        "ldo_vin_margins_v": {ref: float(vin_max - given(prompts[case_id], "VIN_max")) for ref, case_id in
                              (("U3", "case1_u3_pass"), ("U7", "case2_u7_reject_rec_vs_abs"))},
        "baseline_commit": "bbaa115", "vgs_test_v": historical.vgs_test_v,
        "case6_vds_margins_v": {ref: float(vds_max - given(line, "vds_max_v")) for ref, line in mos_lines.items()},
        "si2302cds_rds_on_max_mohm": historical.rds_on_max_mohm, "case6_q1_pd_max_w": float(pd_max),
        "case6_q1_irms_a": condition.id_max_a, "case6_q1_loss_w": float(round(loss, 4)),
        "case6_q1_pd_margin_w": float(round(pd_max - loss, 4)),
    }, {
        "version": "v1.0.0", "drive_min_v": condition.vgs_drive_min_v, "vgs_test_v": check.selected_rds_on_tier.vgs_test_v,
        "rds_on_max_mohm": check.selected_rds_on_tier.rds_on_max_mohm, "pd_est_w": check.pd_est_w,
        "pd_margin_w": check.margin, "status": result.status.value,
    }


def _margin_ok(case, record: dict, truth: dict) -> bool:
    margins = record.get("key_margins") or {}
    for ref in case.expected_verdicts:
        entry = margins.get(ref)
        if not isinstance(entry, str):
            return False
        if ref in ("Q1", "Q2"):
            # Bind each value to its designator, unit and position in the logged equation.
            vds = re.escape(f"{truth['case6_vds_margins_v'][ref]:+g}")
            patterns = [rf"=\s*{vds}(?:\.0+)?\s*V\b"]
            if ref == "Q1":
                patterns.append(_historical_pd_pattern(truth))
        elif case.case_id == "case5_thermal_tj_reject_85c":
            pd, theta, tj, margin = (re.escape(f"{truth[k]:g}") for k in
                                    ("case5_pd_w", "tlv75533pdbvr_dbv_rtheta_ja_c_per_w", "case5_85c_tj_est_c", "case5_margin_c"))
            patterns = [rf"=\s*{pd}\s*W", rf"×\s*{theta}\s*(?:\(RθJA\)|°C/W)\s*=\s*{tj}\s*°C",
                        rf"=\s*{margin}\s*°C"]
        else:
            voltage = re.escape(f"{truth['ldo_vin_margins_v'][ref]:+.2f}")
            patterns = [r"vin_rec_max[^;；。]*?" + voltage + r"\s*V\b"]
            if case.case_id == "case4_missing_evidence_review":
                patterns.extend(["en_high_min_v", "en_low_max_v", "cout_effective_uf"])
        if not all(re.search(pattern, entry) for pattern in patterns):
            return False
    return True


def _historical_pd_pattern(truth):
    def number(key):
        return re.escape(format(truth[key], "g"))
    return (rf"{number('case6_q1_pd_max_w')}\s*-\s*\({number('case6_q1_irms_a')}²\s*×\s*"
            rf"{number('si2302cds_rds_on_max_mohm')}\s*mΩ\s*=\s*{number('case6_q1_loss_w')}\s*\)\s*=\s*"
            rf"\+{number('case6_q1_pd_margin_w')}\s*W\b")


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
    cases = build_standard_benchmark_cases(repo / "datasheets", historical_bbaa115=True)
    truth, current = _reference_values(repo, bdir)
    rtheta = truth["tlv75533pdbvr_dbv_rtheta_ja_c_per_w"]
    tj = truth["case5_85c_tj_est_c"]
    rds = truth["si2302cds_rds_on_max_mohm"]
    pd_margin = truth["case6_q1_pd_margin_w"]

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
                err_r = _pct_err(rtheta_val, rtheta)
                err_t = _pct_err(tj_val, tj)
                quant_ok = (err_r is not None and abs(err_r) <= 5.0) and (err_t is not None and abs(err_t) <= 5.0)
            elif c.case_id == "case6_mosfet_dual_selective":
                rds_val = rec.get("rds_on_max_mohm")
                pd_val = rec.get("pd_margin_w")
                err_rds = _pct_err(rds_val, rds)
                err_pd = _pct_err(pd_val, pd_margin)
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
                "margins_ok": _margin_ok(c, tool_case, truth),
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
            "case5_rtheta_ja_err_pct": _pct_err(rtheta_val, rtheta),
            "case5_tj_est_recalled": tj_val,
            "case5_tj_est_err_c": round(float(tj_val) - tj, 2) if isinstance(tj_val, (int, float)) else None,
            "case6_rds_on_recalled": rds_val,
            "case6_rds_on_err_pct": _pct_err(rds_val, rds),
            "case6_pd_margin_recalled": pd_val,
            "case6_pd_margin_err_pct": _pct_err(pd_val, pd_margin),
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
        "ground_truth": truth,
        "current_engine_q1": current,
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
    truth, current = summary["ground_truth"], summary["current_engine_q1"]
    notes = [
        f"{context['cross_model_count']} 款模型横评 {context['cross_model_rows']} 条；"
        f"{len(rows)} 款配对模型每组 {total} 条（闭卷组和工具组各计一次）。",
        "工具组按 case_id 核对逐位号结论、料号对应修订号、必选工具和关键裕量。"
        "闭卷组沿用原评分标准：结论与修订号正确，Case 5/6 关键估值误差在允许范围内，且模型未标记猜测。",
        f"Case 5 热阻为 {truth['tlv75533pdbvr_dbv_rtheta_ja_c_per_w']:g} °C/W，"
        f"估算结温 {truth['case5_85c_tj_est_c']:g} °C，热裕量 {truth['case5_margin_c']:+g} °C。",
        f"历史 bbaa115 同引擎的 11 模型日志按 {truth['vgs_test_v']:g} V、{truth['si2302cds_rds_on_max_mohm']:g} mΩ 判分，"
        f"Q1 功耗 {truth['case6_q1_loss_w']:g} W，裕量 {truth['case6_q1_pd_margin_w']:+g} W。"
        f"当前 v1.0.0 在 {current['drive_min_v']:g} V 驱动下选 {current['vgs_test_v']:g} V、{current['rds_on_max_mohm']:g} mΩ，"
        f"功耗 {current['pd_est_w']:g} W，裕量 {current['pd_margin_w']:+g} W。AO3400A 缺少编号脚序，Q1 为 {current['status']}。",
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
