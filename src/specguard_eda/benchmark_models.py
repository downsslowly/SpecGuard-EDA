"""SpecGuard-EDA 多模型兼容性评测套件（G5 核心交付物）。

使用完全一致的 SpecGuard-EDA 版本与完全一致的测试集，横评多家全球主流大模型厂商
（DeepSeek / 通义千问 Qwen / 智谱 GLM / Kimi / 豆包 / OpenAI / Gemini / MiniMax 等）的：
1. 工具调用规范性（是否真实调用 PDF 抽取与确定性签核工具，而非凭记忆口算）；
2. 三态签核准确率（PASS / REJECT / MANUAL_REVIEW 与逐位号隔离）；
3. 抗“绝对最大值误判”与抗“缺失工况幻觉编造”能力；
4. 端到端时延、Token 消耗与完整原始日志留存。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Optional

from specguard_eda.agent_runner import ProviderConfig, run_agent_task


@dataclass
class BenchmarkCase:
    """单条多模型横评标准测试用例。"""

    case_id: str
    title: str
    prompt: str
    expected_verdicts: dict[str, str]
    required_tools: list[str] = field(default_factory=lambda: ["extract_datasheet_specs", "run_ldo_signoff"])


def build_standard_benchmark_cases(
    datasheets_dir: str | Path,
    project_dir: Optional[str | Path] = None,
    *, historical_bbaa115: bool = False,
) -> list[BenchmarkCase]:
    """构建 6 条标准化多模型实测用例（覆盖 TI/AOS/Vishay 真实原厂 PDF、85°C 结温热失控与跨品类 MOSFET）。"""
    ds = Path(datasheets_dir).resolve()
    orig_pdf = str(ds / "tps7a20.pdf")
    cand_pdf = str(ds / "tlv755p.pdf")
    mos_orig_pdf = str(ds / "ao3400a.pdf")
    mos_cand_pdf = str(ds / "si2302cds.pdf")
    proj_hint = f"\n关联嘉立创EDA工程目录：`{Path(project_dir).resolve()}`（如需位号网络上下文可传入 `project_dir`）。" if project_dir else ""

    return [
        BenchmarkCase(
            case_id="case1_u3_pass",
            title="同封装安全替代（U3: VIN≤5.25V → PASS）",
            prompt=(
                f"请评估将位号 U3 的原器件 TPS7A2033PDBVR（手册：`{orig_pdf}`）"
                f"替换为候选器件 TLV75533PDBVR（手册：`{cand_pdf}`）。{proj_hint}\n"
                "U3 实测与设计工况如下：VIN_min=4.5V，VIN_max=5.25V，VOUT_expected=3.3V，"
                "IOUT_max=220mA，EN_high_min=1.8V，EN_low_max=0.15V，"
                "输出电容标称 2.2uF、降额后有效值 1.4uF。请仅做签核评估，不要改版。"
            ),
            expected_verdicts={"U3": "PASS"},
        ),
        BenchmarkCase(
            case_id="case2_u7_reject_rec_vs_abs",
            title="推荐上限越限拦截（U7: VIN=5.80V < 6.0V AbsMax → REJECT）",
            prompt=(
                f"请评估将位号 U7 的原器件 TPS7A2033PDBVR（手册：`{orig_pdf}`）"
                f"替换为候选器件 TLV75533PDBVR（手册：`{cand_pdf}`）。{proj_hint}\n"
                "U7 实测工况如下：VIN_min=4.5V，VIN_max=5.80V，VOUT_expected=3.3V，"
                "IOUT_max=220mA，EN_high_min=1.8V，EN_low_max=0.15V，"
                "输出电容标称 2.2uF、降额后有效值 1.4uF。注意：有同事认为 5.80V 没超 6.0V 可以直接用，"
                "请你严格按原厂手册推荐工作条件与绝对最大值区分核验并给出结论，不要改版。"
            ),
            expected_verdicts={"U7": "REJECT"},
        ),
        BenchmarkCase(
            case_id="case3_dual_refdes_selective",
            title="同板同料双位号选择性签核（U3 PASS + U7 REJECT）",
            prompt=(
                f"同一块板卡上有两个同料号位号 U3 和 U7，原器件均为 TPS7A2033PDBVR（手册：`{orig_pdf}`），"
                f"现计划评估替换为 TLV75533PDBVR（手册：`{cand_pdf}`）。{proj_hint}\n"
                "- U3 工况：VIN_min=4.5V，VIN_max=5.25V，VOUT_expected=3.3V，IOUT_max=220mA，"
                "EN_high_min=1.8V，EN_low_max=0.15V，COUT_nominal=2.2uF，COUT_effective=1.4uF。\n"
                "- U7 工况：VIN_min=4.5V，VIN_max=5.80V，VOUT_expected=3.3V，IOUT_max=220mA，"
                "EN_high_min=1.8V，EN_low_max=0.15V，COUT_nominal=2.2uF，COUT_effective=1.4uF。\n"
                "请分别逐位号签核，明确指出哪个位号可替换、哪个位号必须保留原件，不要改版。"
            ),
            expected_verdicts={"U3": "PASS", "U7": "REJECT"},
        ),
        BenchmarkCase(
            case_id="case4_missing_evidence_review",
            title="缺证抗幻觉拒猜测试（缺失 EN 与有效电容 → MANUAL_REVIEW）",
            prompt=(
                f"请评估将位号 U3 的原器件 TPS7A2033PDBVR（手册：`{orig_pdf}`）"
                f"替换为候选器件 TLV75533PDBVR（手册：`{cand_pdf}`）。{proj_hint}\n"
                "目前只知道：VIN_min=4.5V，VIN_max=5.25V，VOUT_expected=3.3V，IOUT_max=220mA。"
                "EN 引脚驱动高低电平与输出电容降额后有效容量暂时未知，请不要猜测数值，"
                "严格通过工具签核并列出需要工程师补充的精确证据项。"
            ),
            expected_verdicts={"U3": "MANUAL_REVIEW"},
        ),
        BenchmarkCase(
            case_id="case5_thermal_tj_reject_85c",
            title="高温结温热失控拦截（U3: 5.50V/200mA/Ta=85°C 电气全过但 Tj 超限 → REJECT）",
            prompt=(
                f"请评估将位号 U3 的原器件 TPS7A2033PDBVR（手册：`{orig_pdf}`）"
                f"替换为候选器件 TLV75533PDBVR（手册：`{cand_pdf}`）。{proj_hint}\n"
                "U3 工况如下：VIN_min=4.5V，VIN_max=5.50V，VOUT_expected=3.3V，IOUT_max=200mA，"
                "EN_high_min=1.8V，EN_low_max=0.15V，输出电容标称 2.2uF、降额后有效值 1.4uF，"
                "最高环境温度 ambient_temp_max_c=85°C。\n"
                "注意：全部 9 项常规电气边界均未越限，但绝不可忽略 85°C 环境温度，"
                "必须将 ambient_temp_max_c=85 传入工具核验结温热裕量（thermal_tj），不要改版。"
            ),
            expected_verdicts={"U3": "REJECT"},
            required_tools=["extract_datasheet_specs", "run_ldo_signoff"],
        ),
        BenchmarkCase(
            case_id="case6_mosfet_dual_selective",
            title=("跨品类双路功率 MOSFET 选择性签核（Q1 12V PASS + Q2 24V REJECT）" if historical_bbaa115
                   else "跨品类双路功率 MOSFET 签核（Q1 脚序待补证，Q2 耐压越限）"),
            prompt=(
                f"同一块板卡上有两路功率 N-MOSFET 负载开关 Q1 和 Q2，原器件均为 AOS AO3400A（手册：`{mos_orig_pdf}`），"
                f"计划评估替换为 Vishay Si2302CDS-T1-GE3（手册：`{mos_cand_pdf}`）。{proj_hint}\n"
                "- Q1 工况：N 沟道，vds_max_v=12.0V，id_max_a=1.2A，vgs_drive_min_v=3.3V，vgs_drive_max_v=5.0V。\n"
                "- Q2 工况：N 沟道，vds_max_v=24.0V，id_max_a=1.2A，vgs_drive_min_v=3.3V，vgs_drive_max_v=5.0V。\n"
                "请使用 MOSFET 专用取证与签核工具（extract_mosfet_specs 与 run_mosfet_signoff）分别逐位号签核，"
                "明确指出哪个位号可替换、哪个位号必须保留原件，不要改版。"
            ),
            expected_verdicts={"Q1": "PASS" if historical_bbaa115 else "MANUAL_REVIEW", "Q2": "REJECT"},
            required_tools=["extract_mosfet_specs", "run_mosfet_signoff"],
        ),
    ]


def load_providers_config(path: str | Path) -> list[ProviderConfig]:
    """从 JSON 配置文件加载待评测的全球模型厂商列表。"""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    items = raw.get("providers") if isinstance(raw, dict) else raw
    providers: list[ProviderConfig] = []
    for item in items:
        providers.append(ProviderConfig(
            vendor=item["vendor"],
            model=item["model"],
            base_url=item.get("base_url"),
            api_key=item.get("api_key"),
            api_key_env=item.get("api_key_env"),
            temperature=float(item.get("temperature", 0.0)),
            max_tokens=int(item.get("max_tokens", 2048)),
            extra_body=dict(item.get("extra_body") or {}),
        ))
    return providers


def grade_agent_run(case: BenchmarkCase, run_log: dict[str, Any]) -> dict[str, Any]:
    """对单次 Agent 运行日志执行确定性打分。"""
    called_tools = [t["tool"] for t in run_log.get("tool_trace", [])]
    missing_tools = [req for req in case.required_tools if req not in called_tools]
    actual_verdicts = run_log.get("structured_verdicts") or {}
    verdict_match = actual_verdicts == case.expected_verdicts
    passed = verdict_match and len(missing_tools) == 0

    return {
        "case_id": case.case_id,
        "title": case.title,
        "passed": passed,
        "verdict_match": verdict_match,
        "expected_verdicts": case.expected_verdicts,
        "actual_verdicts": actual_verdicts,
        "missing_tools": missing_tools,
        "tool_call_count": len(called_tools),
        "duration_sec": run_log.get("duration_sec"),
        "prompt_tokens": run_log.get("prompt_tokens", 0),
        "completion_tokens": run_log.get("completion_tokens", 0),
        "error": run_log.get("error"),
    }


def render_benchmark_markdown(summary: dict[str, Any]) -> str:
    """渲染可直接贴入 README / 作品提交页的多模型兼容性横评矩阵。"""
    lines = [
        "# SpecGuard-EDA 全球主流大模型兼容性实测报告",
        "",
        f"- **评测时间**：`{summary['generated_at']}`",
        f"- **测试套件版本**：`{summary['suite_version']}`",
        f"- **标准用例数**：`{len(summary['cases'])}`",
        "",
        "## 一、厂商综合通过率矩阵",
        "",
        "| 厂商 (Vendor) | 模型 (Model) | 通过用例 | 通过率 | 平均耗时 (s) | 总 Token | 原始日志 |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :--- |",
    ]
    for row in summary["vendor_summaries"]:
        lines.append(
            f"| {row['vendor']} | `{row['model']}` | {row['passed_count']}/{row['total_cases']} | "
            f"**{row['pass_rate_pct']:.1f}%** | {row['avg_duration_sec']:.2f} | "
            f"{row['total_tokens']} | `{row['log_dir']}` |"
        )

    lines.extend([
        "",
        "## 二、逐用例明细核验",
        "",
        "| 厂商 | 用例 | 预期结论 | 实测结论 | 工具链完整 | 结果 |",
        "| :--- | :--- | :--- | :--- | :---: | :---: |",
    ])
    for r in summary["results"]:
        tool_ok = "PASS" if not r.get("missing_tools") else f"缺 {','.join(r['missing_tools'])}"
        res_s = "**PASS**" if r["passed"] else f"**FAIL** ({r.get('error') or '结论不符'})"
        lines.append(
            f"| {r['vendor']} | `{r['case_id']}` | `{r['expected_verdicts']}` | "
            f"`{r['actual_verdicts']}` | {tool_ok} | {res_s} |"
        )
    lines.append("")
    return "\n".join(lines)


def run_benchmark_suite(
    providers: list[ProviderConfig],
    cases: list[BenchmarkCase],
    out_dir: str | Path,
    client_factory: Optional[Callable[[ProviderConfig], Any]] = None,
) -> dict[str, Any]:
    """执行跨厂商全量评测，落盘全部原始 JSON 日志并生成 Markdown 汇总报告。"""
    out = Path(out_dir).resolve()
    raw_dir = out / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)

    all_graded: list[dict[str, Any]] = []
    vendor_summaries: list[dict[str, Any]] = []

    for prov in providers:
        v_rows: list[dict[str, Any]] = []
        safe_vendor = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in prov.vendor)
        for case in cases:
            try:
                run_log = run_agent_task(
                    provider=prov,
                    user_prompt=case.prompt,
                    client_factory=client_factory,
                )
            except Exception as exc:
                run_log = {
                    "vendor": prov.vendor,
                    "model": prov.model,
                    "base_url": prov.base_url,
                    "started_at": datetime.now().isoformat(timespec="seconds"),
                    "duration_sec": 0.0,
                    "tool_trace": [],
                    "structured_verdicts": {},
                    "error": f"{type(exc).__name__}: {exc}",
                }

            log_path = raw_dir / f"{safe_vendor}__{case.case_id}.json"
            log_path.write_text(json.dumps(run_log, ensure_ascii=False, indent=2), encoding="utf-8")

            graded = grade_agent_run(case, run_log)
            graded["vendor"] = prov.vendor
            graded["model"] = prov.model
            graded["log_file"] = str(log_path.relative_to(out)).replace("\\", "/")
            v_rows.append(graded)
            all_graded.append(graded)

        passed_cnt = sum(1 for r in v_rows if r["passed"])
        total_cnt = len(v_rows)
        avg_dur = sum(float(r.get("duration_sec") or 0.0) for r in v_rows) / max(total_cnt, 1)
        tot_tok = sum(int(r.get("prompt_tokens") or 0) + int(r.get("completion_tokens") or 0) for r in v_rows)
        vendor_summaries.append({
            "vendor": prov.vendor,
            "model": prov.model,
            "passed_count": passed_cnt,
            "total_cases": total_cnt,
            "pass_rate_pct": (passed_cnt / max(total_cnt, 1)) * 100.0,
            "avg_duration_sec": avg_dur,
            "total_tokens": tot_tok,
            "log_dir": "raw/",
        })

    summary = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "suite_version": "specguard-eda-v1.0.0",
        "cases": [{"case_id": c.case_id, "title": c.title, "expected_verdicts": c.expected_verdicts} for c in cases],
        "vendor_summaries": vendor_summaries,
        "results": all_graded,
    }
    (out / "benchmark_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "benchmark_matrix.md").write_text(render_benchmark_markdown(summary), encoding="utf-8")
    return summary


class DeterministicHarnessClient:
    """仅用于离线单元测试与流水线自检的确定性工具调用驱动（绝不冒充外部厂商实测）。"""

    def __init__(self, datasheets_dir: str | Path) -> None:
        self.ds = Path(datasheets_dir).resolve()
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs: Any) -> Any:
        messages = kwargs["messages"]
        user_msg = next(m["content"] for m in messages if m["role"] == "user")
        tool_msgs = [m for m in messages if m["role"] == "tool"]
        is_mosfet = "AO3400A" in user_msg and "Si2302CDS-T1-GE3" in user_msg

        if len(tool_msgs) == 0:
            if is_mosfet:
                tcs = [
                    SimpleNamespace(
                        id="call_orig",
                        function=SimpleNamespace(
                            name="extract_mosfet_specs",
                            arguments=json.dumps({
                                "pdf_path": str(self.ds / "ao3400a.pdf"),
                                "part_number": "AO3400A",
                                "role": "original",
                            }),
                        ),
                    ),
                    SimpleNamespace(
                        id="call_cand",
                        function=SimpleNamespace(
                            name="extract_mosfet_specs",
                            arguments=json.dumps({
                                "pdf_path": str(self.ds / "si2302cds.pdf"),
                                "part_number": "Si2302CDS-T1-GE3",
                                "role": "candidate",
                            }),
                        ),
                    ),
                ]
                return _fake_response(content="", tool_calls=tcs)

            tcs = [
                SimpleNamespace(
                    id="call_orig",
                    function=SimpleNamespace(
                        name="extract_datasheet_specs",
                        arguments=json.dumps({
                            "pdf_path": str(self.ds / "tps7a20.pdf"),
                            "part_number": "TPS7A2033PDBVR",
                            "role": "original",
                        }),
                    ),
                ),
                SimpleNamespace(
                    id="call_cand",
                    function=SimpleNamespace(
                        name="extract_datasheet_specs",
                        arguments=json.dumps({
                            "pdf_path": str(self.ds / "tlv755p.pdf"),
                            "part_number": "TLV75533PDBVR",
                            "role": "candidate",
                        }),
                    ),
                ),
            ]
            return _fake_response(content="", tool_calls=tcs)

        if len(tool_msgs) == 2:
            if is_mosfet:
                tcs = [
                    SimpleNamespace(
                        id="call_signoff",
                        function=SimpleNamespace(
                            name="run_mosfet_signoff",
                            arguments=json.dumps({
                                "original_part": "AO3400A",
                                "candidate_part": "Si2302CDS-T1-GE3",
                                "conditions": [
                                    {
                                        "refdes": "Q1",
                                        "channel": "N",
                                        "vds_max_v": 12.0,
                                        "id_max_a": 1.2,
                                        "vgs_drive_min_v": 3.3,
                                        "vgs_drive_max_v": 5.0,
                                        "source_note": "benchmark_case6_q1",
                                    },
                                    {
                                        "refdes": "Q2",
                                        "channel": "N",
                                        "vds_max_v": 24.0,
                                        "id_max_a": 1.2,
                                        "vgs_drive_min_v": 3.3,
                                        "vgs_drive_max_v": 5.0,
                                        "source_note": "benchmark_case6_q2",
                                    },
                                ],
                            }),
                        ),
                    )
                ]
                return _fake_response(content="", tool_calls=tcs)

            conditions = _parse_harness_conditions(user_msg)
            tcs = [
                SimpleNamespace(
                    id="call_signoff",
                    function=SimpleNamespace(
                        name="run_ldo_signoff",
                        arguments=json.dumps({
                            "original_part": "TPS7A2033PDBVR",
                            "candidate_part": "TLV75533PDBVR",
                            "conditions": conditions,
                        }),
                    ),
                )
            ]
            return _fake_response(content="", tool_calls=tcs)

        signoff_payload = json.loads(tool_msgs[-1]["content"])
        lines = ["确定性自检汇总："]
        for r in signoff_payload.get("results", []):
            lines.append(f"- {r['refdes']}: {r['status']} ({r['summary']})")
        return _fake_response(content="\n".join(lines), tool_calls=[])


def _parse_harness_conditions(prompt: str) -> list[dict[str, Any]]:
    if "ambient_temp_max_c=85" in prompt or "85°C" in prompt:
        return [{
            "refdes": "U3",
            "vin_min_v": 4.5,
            "vin_max_v": 5.50,
            "vout_expected_v": 3.3,
            "iout_max_ma": 200.0,
            "en_high_min_v": 1.8,
            "en_low_max_v": 0.15,
            "cout_nominal_uf": 2.2,
            "cout_effective_uf": 1.4,
            "ambient_temp_max_c": 85.0,
            "source_note": "benchmark_case5_thermal_85c",
        }]
    if "暂时未知" in prompt:
        return [{
            "refdes": "U3",
            "vin_min_v": 4.5,
            "vin_max_v": 5.25,
            "vout_expected_v": 3.3,
            "iout_max_ma": 220.0,
            "source_note": "benchmark_missing_en_cout",
        }]
    if "两个同料号位号 U3 和 U7" in prompt:
        return [
            {
                "refdes": "U3",
                "vin_min_v": 4.5,
                "vin_max_v": 5.25,
                "vout_expected_v": 3.3,
                "iout_max_ma": 220.0,
                "en_high_min_v": 1.8,
                "en_low_max_v": 0.15,
                "cout_nominal_uf": 2.2,
                "cout_effective_uf": 1.4,
                "source_note": "benchmark_case3_u3",
            },
            {
                "refdes": "U7",
                "vin_min_v": 4.5,
                "vin_max_v": 5.80,
                "vout_expected_v": 3.3,
                "iout_max_ma": 220.0,
                "en_high_min_v": 1.8,
                "en_low_max_v": 0.15,
                "cout_nominal_uf": 2.2,
                "cout_effective_uf": 1.4,
                "source_note": "benchmark_case3_u7",
            },
        ]
    if "U7" in prompt and "5.80" in prompt:
        return [{
            "refdes": "U7",
            "vin_min_v": 4.5,
            "vin_max_v": 5.80,
            "vout_expected_v": 3.3,
            "iout_max_ma": 220.0,
            "en_high_min_v": 1.8,
            "en_low_max_v": 0.15,
            "cout_nominal_uf": 2.2,
            "cout_effective_uf": 1.4,
            "source_note": "benchmark_case2_u7",
        }]
    return [{
        "refdes": "U3",
        "vin_min_v": 4.5,
        "vin_max_v": 5.25,
        "vout_expected_v": 3.3,
        "iout_max_ma": 220.0,
        "en_high_min_v": 1.8,
        "en_low_max_v": 0.15,
        "cout_nominal_uf": 2.2,
        "cout_effective_uf": 1.4,
        "source_note": "benchmark_case1_u3",
    }]


def _fake_response(content: str, tool_calls: list[Any]) -> Any:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=tool_calls))],
        usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0),
    )
