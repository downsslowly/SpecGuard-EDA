"""SpecGuard-EDA 审计报告渲染器（Markdown + 独立可视化 HTML）。

确保所有签核结论、量化公式、原厂手册条款/页码引用与重开四项硬断言均可一键导出并离线审阅。
"""
from __future__ import annotations

import html
from datetime import datetime
from typing import Optional

from specguard_eda.models import (
    EcoAuditReport,
    RefdesSignOffResult,
    SignOffStatus,
)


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
            f"- **工况来源**：`{r.condition.source_note}`",
            f"- **关联网络**：供电 `{r.supply_net}` ｜ 输出 `{r.output_net}` ｜ 使能 `{r.en_net}` ｜ 地 `{r.gnd_net}`",
            f"- **关联电容**：`{', '.join(r.associated_caps) or '未识别/未提供工程'}`",
            "",
            "| 核验项 | 结论 | 量化公式 / 裕量 | 说明与原厂手册依据 |",
            "| :--- | :---: | :--- | :--- |",
        ])
        for ck in r.checks:
            ev_text = "; ".join(
                f"{e.part_number} ({e.doc_revision or 'N/A'}) {e.section} P.{e.page}"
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
        eco_status_html = _bool_badge_html(
            eco_report.success,
            label_ok="ECO SUCCESS",
            label_fail="ROLLED BACK / PRESERVED",
        )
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
                f'<div class="ev">{html.escape(e.part_number)} '
                f'({html.escape(e.doc_revision or "N/A")}) · '
                f'{html.escape(e.section)} · P.{e.page}</div>'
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
        cards_html.append(f"""
        <section class="card">
          <div class="card-head">
            <h2>位号 <code>{html.escape(r.refdes)}</code>：{html.escape(r.original_part)} &rarr; {html.escape(r.candidate_part)}</h2>
            {_status_badge_html(r.status)}
          </div>
          <p class="summary">{html.escape(r.summary)}</p>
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
  {''.join(cards_html)}
  <footer>SpecGuard-EDA · #嘉立创EDA AI生态热身赛</footer>
</div>
</body>
</html>
"""
