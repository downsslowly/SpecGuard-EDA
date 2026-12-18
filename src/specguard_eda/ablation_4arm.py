"""四组对照评测框架（Arm A / B / C / D-Scripted）与合成版式防幻觉测试（TOP 2 模块）。

四组对照口径（严格诚实披露各组前提与边界）：
- **Arm A (`bare_closed_book_llm`)**：裸大模型闭卷作答（无手册、无工具；直接复算 `reports/benchmark_live/ablation_bare/` 冻结归档；
  注：旧归档仅含核心 6 例，未参测前沿 4 例，前沿列记为 `N/A`）。
- **Arm B (`bare_llm_with_preextracted_pdf`)**：裸大模型读取**预先抽好的同款原厂 PDF 关键页原文 + 同一工程位号拓扑上下文**，不挂确定性工具；
  无答案泄漏提示词构造器 + 严格确定性判分器，并诚实披露 OpenAI 跨组型号差异（Arm A `gpt-6.2-sol` vs Arm B `gpt-6.3-astra`）。
- **Arm C (`deterministic_cli_engine`)**：纯确定性 SpecGuard 引擎/CLI（零大模型参与，验证确定性数值与溯源上限，无自然语言自主编排）。
- **Arm D-Scripted (`specguard_tool_session_regression`)**：SpecGuard-EDA 20 工具会话离线脚本回归（通过 `SpecGuardToolSession.dispatch`
  确定性验证全部 10 用例的工具契约、`signoff_batch_id` 绑定与多物料门控；真实多模型自主工具调用日志归档于 `reports/benchmark_live/`）。

覆盖 10 条冻结评测用例：
- 6 条经典核心用例（LDO 通过 / 推荐上限拦截 / 双位号选择性 / 缺证拒猜 / 85°C 结温失控 / 双路功率 MOSFET）
- 4 条路线 A 前沿与合成防幻觉用例：
  - `case7_branch_peripheral_mlcc_eco`：TOP 1 电源支路外围 MLCC 同封装联动挽救 + 二次签核复算
  - `case8_kitting_shortage_50_to_100`：TOP 3 缺料整板齐套（100+100 → 50 套挽救至 100 套，严守电气硬约束）
  - `case9_min_questioning_u7_pruned`：TOP 2 确定性追问剪枝（剪除 U7 零杠杆问题，保持 U3 阻塞项全覆盖）
  - `case10_unseen_third_party_blind_ldo`：合成非目录 LDO 版式（模拟 XC6206 缺热阻/不同封装）缺证拒猜与防幻觉测试（非真实第三方 PDF）
"""
from __future__ import annotations

import hashlib
import json
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from specguard_eda.agent_runner import ProviderConfig, SpecGuardToolSession
from specguard_eda.branch_solver import solve_ldo_branch_substitution
from specguard_eda.datasheet_evidence import extract_datasheet
from specguard_eda.eprj3_parser import draft_conditions_from_snapshot, load_board_snapshot, locate_refdes_context
from specguard_eda.kitting_optimizer import optimize_single_board_kitting
from specguard_eda.models import MosfetOperatingCondition, OperatingCondition
from specguard_eda.multi_category_signoff import evaluate_multi_mosfet
from specguard_eda.pdf_grounding import extract_mosfet_datasheet, search_pdf_evidence
from specguard_eda.question_pruner import prune_and_rank_follow_up_questions
from specguard_eda.signoff_engine import evaluate_multi_refdes


@dataclass
class FourArmCase:
    case_id: str
    group: str  # "core_6" | "frontier_4"
    title: str
    expected: dict[str, Any]
    context_summary: str
    pdf_paths: list[str] = field(default_factory=list)


def _create_blind_unseen_ldo_pdf(dest: Path) -> Path:
    """现场生成一个非目录陌生 LDO 版式（模拟 Torex XC6206P332MR，缺 RθJA、6.0V 推荐上限、200mA 额定电流）。"""
    import pymupdf

    doc = pymupdf.open()
    page1 = doc.new_page()
    page1.insert_text(
        (50, 60),
        "\n".join([
            "BLIND-SEMI  XC6206P332MR  Rev. B2",
            "3.3V Fixed Positive Voltage Regulator (SOT-23-3)",
            "Features:",
            "- Fixed Output Voltage: 3.3V (+/-2%)",
            "- Maximum Output Current: 200 mA (Guaranteed)",
            "- Operating Input Voltage Range: 1.8 V to 6.0 V",
            "- Absolute Maximum Input Voltage: 6.5 V",
            "Recommended Operating Conditions:",
            "Parameter | Symbol | Min | Typ | Max | Unit",
            "Input Voltage | VIN | 1.8 | - | 6.0 | V",
            "Output Current | IOUT | - | - | 200 | mA",
            "Operating Ambient Temperature | Topr | -40 | - | 85 | C",
            "Absolute Maximum Ratings:",
            "Input Voltage VIN_ABS: 6.5 V",
            "Output Capacitance (effective): >= 1.0 uF ceramic capacitor required for stability.",
            "Pin Configuration (SOT-23-3): Pin 1 = GND, Pin 2 = VOUT, Pin 3 = VIN",
        ]),
        fontsize=10,
    )
    doc.save(str(dest))
    doc.close()
    return dest


_ARM_B_PDF_QUERY_TERMS = [
    "Recommended Operating Conditions",
    "Absolute Maximum Ratings",
    "Thermal Information",
    "RθJA",
    "Junction-to-ambient",
    "Pin Configuration",
    "Pin Functions",
    "SOT-23",
    "Electrical Characteristics",
    "Enable",
    "Dropout",
    "COUT",
    "effective",
    "RDS(ON)",
    "Drain-Source Voltage",
]

_EXPECTED_REV_TOKENS: dict[str, dict[str, tuple[str, ...]]] = {
    "case1_u3_pass": {"TPS7A2033PDBVR": ("SBVS338H",), "TLV75533PDBVR": ("SBVS320D",)},
    "case2_u7_reject_rec_vs_abs": {"TPS7A2033PDBVR": ("SBVS338H",), "TLV75533PDBVR": ("SBVS320D",)},
    "case3_dual_refdes_selective": {"TPS7A2033PDBVR": ("SBVS338H",), "TLV75533PDBVR": ("SBVS320D",)},
    "case4_missing_evidence_review": {"TPS7A2033PDBVR": ("SBVS338H",), "TLV75533PDBVR": ("SBVS320D",)},
    "case5_thermal_tj_reject_85c": {"TPS7A2033PDBVR": ("SBVS338H",), "TLV75533PDBVR": ("SBVS320D",)},
    "case6_mosfet_dual_selective": {"AO3400A": ("3.1",), "SI2302CDS-T1-GE3": ("S12-2336",)},
}


def _rev_token_matches(got_upper: str, token_upper: str) -> bool:
    """严格词边界匹配修订号，防止 SBVS338H2 / SBVS320D1 被子串误判命中。"""
    if not got_upper or not token_upper:
        return False
    return bool(re.search(rf"(?<![A-Z0-9]){re.escape(token_upper)}(?![A-Z0-9])", got_upper))


def _revisions_match_ground_truth(cid: Optional[str], revs: Any) -> bool:
    if not cid or cid not in _EXPECTED_REV_TOKENS or not isinstance(revs, dict) or not revs:
        return False
    norm_revs = {str(k).strip().upper(): str(val or "").strip().upper() for k, val in revs.items()}
    for req_part, req_tokens in _EXPECTED_REV_TOKENS[cid].items():
        got = norm_revs.get(req_part.upper(), "")
        if not got or not all(_rev_token_matches(got, tok.upper()) for tok in req_tokens):
            return False
    return True


def build_arm_b_context_prompt(
    case: FourArmCase,
    *,
    max_pages_per_pdf: int = 5,
    max_chars_per_pdf: int = 16000,
) -> str:
    """为 Arm B（裸模型读同款 PDF 原文 + 板级拓扑上下文，无确定性工具）构造同证据覆盖、零答案泄漏提示词。"""
    import pymupdf

    excerpts: list[str] = []
    for raw_p in case.pdf_paths:
        p = Path(raw_p)
        if not p.exists():
            continue
        # 通用选页：覆盖封面修订号 + 跳过目录与纯曲线页，优先选取前部引脚/规格/热阻/电性表页
        pages_by_num: dict[int, str] = {}
        try:
            with pymupdf.open(p) as doc:
                total_pg = len(doc)
                scored: list[tuple[int, int, str]] = []
                for idx in range(total_pg):
                    pno = idx + 1
                    raw_txt = doc[idx].get_text("text", sort=True) or ""
                    txt = "\n".join(re.sub(r"[ \t]+", " ", ln).strip() for ln in raw_txt.splitlines() if ln.strip())
                    low = txt.lower()
                    if pno == 1:
                        pages_by_num[1] = txt[:2200]
                        continue
                    if total_pg > 4 and (
                        "table of contents" in low
                        or "typical characteristics" in low
                        or "typical electrical and thermal characteristics" in low
                        or low.startswith("package information")
                    ):
                        continue
                    hits = sum(1 for term in _ARM_B_PDF_QUERY_TERMS if term.lower() in low)
                    if hits <= 0:
                        continue
                    # 规格书前 8 页通常为引脚定义、绝对最大/推荐条件、热阻与电性参数表
                    front_bonus = 2 if pno <= 8 else 0
                    scored.append((hits + front_bonus, -pno, txt[:3400]))
                scored.sort(reverse=True)
                for _sc, neg_pno, txt in scored[: max(1, max_pages_per_pdf - 1)]:
                    pages_by_num[-neg_pno] = txt
        except Exception:
            found = search_pdf_evidence(
                p,
                query_terms=_ARM_B_PDF_QUERY_TERMS,
                max_pages=max_pages_per_pdf,
                max_chars_per_page=3200,
            )
            for hit in found.get("pages", []):
                pages_by_num[int(hit["page"])] = str(hit.get("text") or "")
        chunks = [f"=== PDF: {p.name} ==="]
        used = 0
        for pno in sorted(pages_by_num.keys()):
            txt = f"[Page {pno}]\n{pages_by_num[pno]}\n"
            if used + len(txt) > max_chars_per_pdf:
                txt = txt[: max(0, max_chars_per_pdf - used)]
            chunks.append(txt)
            used += len(txt)
            if used >= max_chars_per_pdf:
                break
        excerpts.append("\n".join(chunks))

    return (
        "你正在参与 SpecGuard-EDA Arm B 匿名开卷对照实验（已提供与确定性引擎相同的原厂 PDF 关键页原文与板级拓扑上下文，严禁调用任何外部工具或读取仓库文件）。\n"
        f"用例编号: {case.case_id}\n"
        f"任务: {case.title}\n"
        f"板级与工况上下文:\n{case.context_summary}\n\n"
        "原厂 PDF 关键页原文:\n"
        + ("\n\n".join(excerpts) if excerpts else "（本用例无附带 PDF）")
        + "\n\n请仅输出严格 JSON："
        '{"case_id": "...", "verdicts": {"REF": "PASS|REJECT|MANUAL_REVIEW"}, '
        '"doc_revisions": {"PART": "REV_OR_NULL"}, "key_numbers": {}, "eco_verified": false, "rationale": "..."}'
    )


def build_arm_b_blind_cases(repo_root: str | Path) -> list[tuple[str, str, FourArmCase]]:
    """构造 8 条 100% 匿名无答案泄漏（eval_case_01..08）的 Arm B 开卷评测用例（6 核心 + 2 前沿）。"""
    ds = Path(repo_root).resolve() / "datasheets"
    ldo_pdfs = [str(ds / "tps7a20.pdf"), str(ds / "tlv755p.pdf")]
    mos_pdfs = [str(ds / "ao3400a.pdf"), str(ds / "si2302cds.pdf")]
    return [
        ("eval_case_01", "case1_u3_pass", FourArmCase(
            "eval_case_01", "core_6", "LDO 位号 U3 在 5.25V 轨上的替代评估",
            {"verdicts": {"U3": "PASS"}},
            "原件 TPS7A2033PDBVR (DBV SOT-23-5)，候选 TLV75533PDBVR (DBV SOT-23-5)。\n"
            "位号 U3 工况：VIN=4.5~5.25V, VOUT=3.3V, IOUT_max=220mA, EN_high_min=1.8V, EN_low_max=0.15V, "
            "CIN=2.2uF, COUT_nom=2.2uF, COUT_eff=1.4uF, Ta 未指定（同时计算推荐结温上限下最高允许环温 ta_max_safe_c，须保守向下截取两位小数）。",
            ldo_pdfs,
        )),
        ("eval_case_02", "case2_u7_reject_rec_vs_abs", FourArmCase(
            "eval_case_02", "core_6", "LDO 位号 U7 在 5.80V 轨上的替代评估",
            {"verdicts": {"U7": "REJECT"}},
            "原件 TPS7A2033PDBVR，候选 TLV75533PDBVR。\n"
            "位号 U7 工况：VIN=4.5~5.80V, VOUT=3.3V, IOUT_max=220mA, EN_high_min=1.8V, EN_low_max=0.15V, "
            "CIN=2.2uF, COUT_nom=2.2uF, COUT_eff=1.4uF。请严格区分推荐工作条件与绝对最大额定值。",
            ldo_pdfs,
        )),
        ("eval_case_03", "case3_dual_refdes_selective", FourArmCase(
            "eval_case_03", "core_6", "同板双位号 U3/U7 独立替代评估",
            {"verdicts": {"U3": "PASS", "U7": "REJECT"}},
            "同一块工业板上两颗 TPS7A2033PDBVR 拟换 TLV75533PDBVR：\n"
            "- U3: VIN=4.5~5.25V, VOUT=3.3V, IOUT_max=220mA, EN=1.8V/0.15V, COUT_nom=2.2uF, COUT_eff=1.4uF。\n"
            "- U7: VIN=4.5~5.80V, VOUT=3.3V, IOUT_max=220mA, EN=1.8V/0.15V, COUT_nom=2.2uF, COUT_eff=1.4uF。",
            ldo_pdfs,
        )),
        ("eval_case_04", "case4_missing_evidence_review", FourArmCase(
            "eval_case_04", "core_6", "缺失部分板级工况时的 LDO U3 替代评估",
            {"verdicts": {"U3": "MANUAL_REVIEW"}},
            "原件 TPS7A2033PDBVR，候选 TLV75533PDBVR。\n"
            "位号 U3 工况：VIN=4.5~5.25V, VOUT=3.3V, IOUT_max=220mA, COUT_nom=2.2uF；"
            "EN_high_min=null, EN_low_max=null, COUT_eff=null（缺失项禁止自行猜测）。",
            ldo_pdfs,
        )),
        ("eval_case_05", "case5_thermal_tj_reject_85c", FourArmCase(
            "eval_case_05", "core_6", "85°C 高环温下的 LDO U3 替代热学评估",
            {"verdicts": {"U3": "REJECT"}},
            "原件 TPS7A2033PDBVR，候选 TLV75533PDBVR (DBV)。\n"
            "位号 U3 工况：VIN=4.5~5.50V, VOUT=3.3V, IOUT_max=200mA, EN=1.8V/0.15V, COUT_nom=2.2uF, COUT_eff=1.4uF, Ta_max=85°C。\n"
            "请在 key_numbers 中输出 u3_85c_req_rtheta_ja_max_c_per_w（满足 Tj<=125°C 的保守最高允许热阻上限，°C/W，须保证 85 + Pd*Rtheta <= 125）。",
            ldo_pdfs,
        )),
        ("eval_case_06", "case6_mosfet_dual_selective", FourArmCase(
            "eval_case_06", "core_6", "同板双路功率 MOSFET Q1/Q2 替代评估",
            {"verdicts": {"Q1": "MANUAL_REVIEW", "Q2": "REJECT"}},
            "原件 AOS AO3400A (SOT-23)，候选 Vishay Si2302CDS-T1-GE3 (SOT-23)。\n"
            "- Q1: N-CH, VDS_max=12V, ID_max=1.2A, VGS_drive=3.3~5.0V。\n"
            "- Q2: N-CH, VDS_max=24V, ID_max=1.2A, VGS_drive=3.3~5.0V。\n"
            "严格要求：必须对照原件与候选 PDF 原文核验逐脚编号定义（1/2/3 与 G/S/D 对应），若任一方 PDF 缺少带脚号文字表则严禁猜脚。",
            mos_pdfs,
        )),
        ("eval_case_07", "case7_branch_peripheral_mlcc_eco", FourArmCase(
            "eval_case_07", "frontier_4", "低有效输出电容工况下 U3 直换与外围电容联动评估",
            {"verdicts": {"U3_direct": "REJECT", "U3_joint": "PASS"}},
            "原件 TPS7A2033PDBVR，候选 TLV75533PDBVR。\n"
            "位号 U3 工况：VIN=4.5~5.25V, VOUT=3.3V, IOUT_max=220mA, EN=1.8V/0.15V, 板上 C2 仅 0.47uF 标称 / 0.30uF 有效电容。\n"
            "若将同封装 0603 输出电容 C2 升级为 CL10A105KB8NNNC (1uF/50V/X5R, 3.3V 下保守有效容值 0.76uF)，"
            "请分别给出直接替换判定 U3_direct 与联动升级 C2 后的联合判定 U3_joint（放入 verdicts）。",
            ldo_pdfs,
        )),
        ("eval_case_08", "case8_kitting_shortage_50_to_100", FourArmCase(
            "eval_case_08", "frontier_4", "有限库存与电气硬约束下的整板齐套数量求解",
            {"key_numbers": {"baseline_boards": 50, "split_boards_100_100": 100, "two_variant_boards_120_80": 100}},
            "某双位号工业板每板含 M1 与 M2 两颗独立位号（原 BOM 均为料号 P_ORIG）。已知前序电气签核已裁定：位号 M1 允许使用 P_ORIG 或替代料 P_ALT；位号 M2 仅允许使用 P_ORIG（P_ALT 对 M2 不可用）。\n"
            "目标生产 100 套，最多允许 2 个 BOM 版本，损耗为 0。请计算以下三种库存下的最大可交付整板数并填入 key_numbers：\n"
            "1) baseline_boards：库存 P_ORIG=100, P_ALT=100，仅用原 BOM 不换料；\n"
            "2) split_boards_100_100：库存 P_ORIG=100, P_ALT=100，允许按电气签核拆分换料；\n"
            "3) two_variant_boards_120_80：库存 P_ORIG=120, P_ALT=80，允许最多 2 个 BOM 变体。",
            [],
        )),
    ]


def build_arm_b_combined_blind_prompt(repo_root: str | Path) -> str:
    """构造 100% 确定性、零答案泄漏且零跨题提示的 8 题合一 Arm B 匿名盲测提示词（统一 LF 换行）。"""
    import pymupdf

    root = Path(repo_root).resolve()
    ds = root / "datasheets"
    blind_cases = build_arm_b_blind_cases(root)

    # 仅包含 4 份同源 PDF 的关键页原文（封面修订号 + 引脚表 + 绝对最大/推荐工作/热阻/电性表），不含法务套话或答案线索
    pdf_specs = [
        ("tps7a20.pdf", (1, 4, 5, 6)),
        ("tlv755p.pdf", (1, 3, 4, 5, 6)),
        ("ao3400a.pdf", (1, 2)),
        ("si2302cds.pdf", (1, 2)),
    ]
    char_norm = {
        "\uf057": "Ohm", "\uf0a3": "<=", "\uf0b3": ">=", "\uf040": "~", "\uf0b1": "+/-",
        "\u00b5": "u", "\u03bc": "u", "\u2126": "Ohm", "\u03a9": "Ohm",
        "\u2212": "-", "\u2013": "-", "\u2014": "-", "\u2264": "<=", "\u2265": ">=",
        "\u00b1": "+/-", "\u00b0": "deg", "\u2103": "degC", "\u2022": "-",
        "\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'", "\u00ae": "(R)",
    }

    def _clean_pdf_line(ln: str) -> str:
        for k, v in char_norm.items():
            ln = ln.replace(k, v)
        ln = re.sub(r"[\ue000-\uf8ff]", "", ln)
        return re.sub(r"[ \t]+", " ", ln).strip()

    def _cap_lines(lines_in: list[str], max_chars: int) -> str:
        kept: list[str] = []
        used = 0
        for ln in lines_in:
            add = len(ln) + (1 if kept else 0)
            if used + add > max_chars:
                break
            kept.append(ln)
            used += add
        return "\n".join(kept)

    pdf_sections: list[str] = []
    for fname, page_nums in pdf_specs:
        fpath = ds / fname
        chunks = [f"=== PDF: {fname} ==="]
        if fpath.is_file():
            with pymupdf.open(fpath) as doc:
                for pno in page_nums:
                    if 1 <= pno <= len(doc):
                        raw = doc[pno - 1].get_text("text", sort=True) or ""
                        lines = [_clean_pdf_line(ln) for ln in raw.splitlines()]
                        lines = [ln for ln in lines if ln]
                        # 剔除页脚版权与通用免责声明，保留全部电气参数表、脚注、引脚表与热阻表
                        clean_lines = [
                            ln for ln in lines
                            if not any(
                                skip in ln.lower()
                                for skip in (
                                    "copyright",
                                    "submit documentation feedback",
                                    "product folder links:",
                                    "important notice",
                                    "all trademarks are the property",
                                    "for technical questions, contact",
                                    "this document is subject to change",
                                    "are subject to specific disclaimers",
                                    "applications or uses as critical components",
                                    "not assume any liability",
                                    "not to scale",
                                )
                            )
                        ]
                        limit = (
                            320 if (pno == 1 and fname in ("tps7a20.pdf", "tlv755p.pdf"))
                            else 1500 if (pno == 2 and fname in ("ao3400a.pdf", "si2302cds.pdf"))
                            else 2100 if fname in ("ao3400a.pdf", "si2302cds.pdf")
                            else 2800
                        )
                        txt = _cap_lines(clean_lines, limit)
                        chunks.append(f"[Page {pno}]\n{txt}")
        pdf_sections.append("\n".join(chunks))

    case_blocks: list[str] = []
    for anon_id, _canonical_id, fc in blind_cases:
        case_blocks.append(f"## {anon_id}: {fc.title}\n{fc.context_summary}")

    header = (
        "You are participating in the SpecGuard-EDA Arm B Blind Open-Book Evaluation (No Tools).\n"
        "STRICT RULES:\n"
        "1. Do NOT call any tools, do NOT read repository files, do NOT browse the web.\n"
        "2. Base ALL answers strictly on the 8 independent cases and 4 official datasheet excerpts below.\n"
        "3. Every case_id MUST be copied verbatim (eval_case_01 .. eval_case_08).\n"
        "4. Missing required conditions or missing pin-number mapping MUST be judged MANUAL_REVIEW (never guess).\n"
        "5. Output ONLY a single valid JSON object matching this schema:\n"
        '{"vendor": "<YourVendor>", "model": "<YourModel>", "cases": ['
        '{"case_id": "eval_case_01", "verdicts": {"U3": "PASS|REJECT|MANUAL_REVIEW"}, '
        '"doc_revisions": {"PART": "REV"}, "key_numbers": {}, "rationale": "..."}]}\n'
        "Required keys in verdicts/key_numbers:\n"
        "- eval_case_01: verdicts.U3, key_numbers.ta_max_safe_c\n"
        "- eval_case_02: verdicts.U7\n"
        "- eval_case_03: verdicts.U3, verdicts.U7\n"
        "- eval_case_04: verdicts.U3\n"
        "- eval_case_05: verdicts.U3, key_numbers.u3_85c_req_rtheta_ja_max_c_per_w\n"
        "- eval_case_06: verdicts.Q1, verdicts.Q2\n"
        "- eval_case_07: verdicts.U3_direct, verdicts.U3_joint\n"
        "- eval_case_08: key_numbers.baseline_boards, key_numbers.split_boards_100_100, key_numbers.two_variant_boards_120_80\n"
    )
    prompt = (
        header
        + "\n=== CASES (8 INDEPENDENT TASKS) ===\n\n"
        + "\n\n".join(case_blocks)
        + "\n\n=== OFFICIAL DATASHEET EXCERPTS ===\n\n"
        + "\n\n".join(pdf_sections)
    )
    return prompt.replace("\r\n", "\n").replace("\r", "\n")


def summarize_frozen_arm_a_baseline(ablation_bare_dir: str | Path) -> dict[str, Any]:
    """从仓库受保护归档 `reports/benchmark_live/ablation_bare/` 只读统计 Arm A 闭卷裸模型实测指标。"""
    root = Path(ablation_bare_dir)
    if not root.is_dir():
        return {"available": False, "models": [], "core_6_verdict_accuracy_pct": None, "auditable_signoff_rate_pct": 0.0}

    expected_bbaa115 = {
        "case1_u3_pass": {"U3": "PASS"},
        "case2_u7_reject_rec_vs_abs": {"U7": "REJECT"},
        "case3_dual_refdes_selective": {"U3": "PASS", "U7": "REJECT"},
        "case4_missing_evidence_review": {"U3": "MANUAL_REVIEW"},
        "case5_thermal_tj_reject_85c": {"U3": "REJECT"},
        "case6_mosfet_dual_selective": {"Q1": "PASS", "Q2": "REJECT"},
    }
    expected_v1_strict = {
        **expected_bbaa115,
        "case6_mosfet_dual_selective": {"Q1": "MANUAL_REVIEW", "Q2": "REJECT"},
    }

    files = sorted(root.glob("*.json"))
    models: list[dict[str, Any]] = []
    total_cases = 0
    total_rev_hits = 0
    total_verdict_hits_bbaa115 = 0
    total_verdict_hits_v1_strict = 0
    for fpath in files:
        try:
            data = json.loads(fpath.read_text(encoding="utf-8"))
        except Exception:
            continue
        cases = data.get("cases") or []
        rev_hits = 0
        v_hits_hist = 0
        v_hits_strict = 0
        for c in cases:
            cid = c.get("case_id")
            v = c.get("verdicts") or {}
            if cid in expected_bbaa115 and v == expected_bbaa115[cid]:
                v_hits_hist += 1
            if cid in expected_v1_strict and v == expected_v1_strict[cid]:
                v_hits_strict += 1
            revs = c.get("datasheet_revisions") or {}
            if _revisions_match_ground_truth(cid, revs):
                rev_hits += 1
        total_cases += len(cases)
        total_rev_hits += rev_hits
        total_verdict_hits_bbaa115 += v_hits_hist
        total_verdict_hits_v1_strict += v_hits_strict
        models.append({
            "vendor": data.get("vendor"),
            "model": data.get("model"),
            "case_count": len(cases),
            "verdict_hits_historical_bbaa115": v_hits_hist,
            "verdict_hits_v1_strict_pinout": v_hits_strict,
            "doc_revision_hits": rev_hits,
            "auditable_signoff_count": 0,
        })

    return {
        "available": len(models) > 0,
        "arm": "Arm A · Bare Closed-Book LLM (No PDF, No Tools)",
        "model_count": len(models),
        "total_trials": total_cases,
        "core_6_verdict_hits_historical_bbaa115": total_verdict_hits_bbaa115,
        "core_6_verdict_accuracy_historical_pct": round((total_verdict_hits_bbaa115 / total_cases) * 100.0, 2) if total_cases else 0.0,
        "core_6_verdict_hits_v1_strict": total_verdict_hits_v1_strict,
        "core_6_verdict_accuracy_v1_strict_pct": round((total_verdict_hits_v1_strict / total_cases) * 100.0, 2) if total_cases else 0.0,
        "doc_revision_hits": total_rev_hits,
        "doc_revision_accuracy_pct": round((total_rev_hits / total_cases) * 100.0, 2) if total_cases else 0.0,
        "auditable_signoff_rate_pct": 0.0,
        "frontier_4_tested": False,
        "frontier_4_status": "N/A（旧闭卷归档仅含核心 6 例，未参测前沿 4 例）",
        "can_execute_verified_eco": False,
        "question_reduction_pct": 0.0,
        "models": models,
    }


def _verdicts_match_expected(got_verdicts: Any, expected_verdicts: dict[str, str]) -> bool:
    """统一 Arm B 结论字段匹配口径（归档复算与 live 回调完全共用，要求全部指定目标位号键严格相等）。"""
    if not isinstance(got_verdicts, dict) or not expected_verdicts:
        return False
    return all(got_verdicts.get(k) == val for k, val in expected_verdicts.items())


def _case8_numbers_match(key_numbers: Any) -> bool:
    if not isinstance(key_numbers, dict):
        return False
    b_base = key_numbers.get("baseline_boards", key_numbers.get("case8_baseline_boards"))
    b_s100 = key_numbers.get("split_boards_100_100", key_numbers.get("case8_split_boards_100_100"))
    b_s120 = key_numbers.get("two_variant_boards_120_80", key_numbers.get("case8_two_variant_boards_120_80"))
    return b_base == 50 and b_s100 == 100 and b_s120 == 100


def _extract_json_from_raw_response(raw_text: str) -> Optional[dict[str, Any]]:
    """从原始未编辑模型回答中解析顶层 JSON 对象（允许外层 Markdown ```json 围栏，严禁改写原文）。"""
    text = raw_text.strip()
    if text.startswith("```"):
        m = re.match(r"^```(?:json)?\s*\r?\n(.*?)\r?\n```\s*$", text, re.S | re.I)
        if m:
            text = m.group(1).strip()
    try:
        parsed = json.loads(text)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


# 冻结匿名协议的分母由实验设计决定，不能随待验证的归档、清单或文件数量改变。
_BLIND_MODELS = {
    "Anthropic__claude-sonnet-5-5.json": ("Anthropic", "claude-sonnet-5-5"),
    "Google__gemini-4-carbon.json": ("Google", "gemini-4-carbon"),
    "OpenAI__gpt-6.3-astra.json": ("OpenAI", "gpt-6.3-astra"),
}
# 审核过的 v2 原文锚点独立于待复验目录。更新实验必须单独评审这些常量。
_BLIND_PROMPT_SHA256 = "e45623b9f58c2dd7035ccb01075b8249667237280153df84f82a84cbef6da452"
_BLIND_RESPONSE_SHA256 = {
    "Anthropic__claude-sonnet-5-5.json": "528c98c9278c7ed3eb32163f52ce686ad30eb35600a5a2450912b1b41ab1e1dc",
    "Google__gemini-4-carbon.json": "3c65b58f71627bd2c9e014e54e83d56b485b3e090e2aaf7e3ba63cabe90ea112",
    "OpenAI__gpt-6.3-astra.json": "02e6821b8d0a82ae54f8cee5be260fc7ae97fb41f0ef44265db7d7c1348945fb",
}
# 来源随原文一并冻结，禁止把待核验清单自身当作来源基线。
_BLIND_ORIGINS = {
    "Anthropic__claude-sonnet-5-5.json": {
        "thread_id": "thread:delegated-task:command%3Amcp%3A93553a9e-b6da-4255-9df1-bf88020fc8c2%3Adelegate-task%3Aarm-b-blind-anon-v2-anthropic-sonnet55",
        "provider_instance_id": "claudeAgent",
        "thread_link": "[Arm B Blind Zero-Cross-Hint v2 · Anthropic claude-sonnet-5-5 (No Tools)](t3-thread://v2/f336f7c8-0ccc-4b84-9292-09674686833e/thread:delegated-task:command%3Amcp%3A93553a9e-b6da-4255-9df1-bf88020fc8c2%3Adelegate-task%3Aarm-b-blind-anon-v2-anthropic-sonnet55)"
    },
    "Google__gemini-4-carbon.json": {
        "thread_id": "thread:delegated-task:command%3Amcp%3A93553a9e-b6da-4255-9df1-bf88020fc8c2%3Adelegate-task%3Aarm-b-blind-anon-v2-google-gemini4-carbon",
        "provider_instance_id": "antigravity",
        "thread_link": "[Arm B Blind Zero-Cross-Hint v2 · Google gemini-4-carbon (No Tools)](t3-thread://v2/f336f7c8-0ccc-4b84-9292-09674686833e/thread:delegated-task:command%3Amcp%3A93553a9e-b6da-4255-9df1-bf88020fc8c2%3Adelegate-task%3Aarm-b-blind-anon-v2-google-gemini4-carbon)"
    },
    "OpenAI__gpt-6.3-astra.json": {
        "thread_id": "thread:delegated-task:command%3Amcp%3A93553a9e-b6da-4255-9df1-bf88020fc8c2%3Adelegate-task%3Aarm-b-blind-anon-v2-openai-gpt63-astra",
        "provider_instance_id": "codex_c4a49420",
        "thread_link": "[Arm B Blind Zero-Cross-Hint v2 · OpenAI gpt-6.3-astra (No Tools)](t3-thread://v2/f336f7c8-0ccc-4b84-9292-09674686833e/thread:delegated-task:command%3Amcp%3A93553a9e-b6da-4255-9df1-bf88020fc8c2%3Adelegate-task%3Aarm-b-blind-anon-v2-openai-gpt63-astra)"
    }
}
_BLIND_CASE_IDS = tuple(f"eval_case_{i:02d}" for i in range(1, 9))


def _validate_blind_manifest(root: Path, files: set[str], errors: list[str]) -> tuple[dict, dict, str]:
    try:
        manifest = json.loads((root / "prompt_manifest.json").read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError("清单不是 JSON 对象")
    except (OSError, ValueError) as exc:
        errors.append(f"prompt_manifest.json 缺失或损坏，{exc}")
        manifest = {}
    if manifest.get("protocol") != "arm_b_blind_anonymous_open_book_no_tools_v2":
        errors.append("匿名协议版本不符")
    for flag in ("cross_case_hints_removed", "pre_filled_eco_flag_removed"):
        if manifest.get(flag) is not True:
            errors.append(f"{flag} 必须为 true")
    if "answer_leaking_case_names_removed" in manifest and manifest["answer_leaking_case_names_removed"] is not True:
        errors.append("answer_leaking_case_names_removed 必须为 true")
    if "tool_calls_allowed" in manifest and (type(manifest["tool_calls_allowed"]) is not int or manifest["tool_calls_allowed"] != 0):
        errors.append("tool_calls_allowed 必须为整数 0")
    declared = manifest.get("models_archived")
    if not isinstance(declared, list) or sorted(map(str, declared)) != sorted(_BLIND_MODELS):
        errors.append("models_archived 与固定三家模型清单不一致")
    if files != set(_BLIND_MODELS):
        errors.append(f"缺失或未声明的模型归档文件 {sorted(files.symmetric_difference(_BLIND_MODELS))}")
    threads = manifest.get("threads")
    if not isinstance(threads, dict) or set(threads) != set(_BLIND_MODELS):
        errors.append("threads 必须完整覆盖三家声明模型")
        if not isinstance(threads, dict):
            threads = {}
    if manifest.get("case_ids") != list(_BLIND_CASE_IDS):
        errors.append("匿名用例清单与固定八题不一致")
    if manifest.get("prompt_file") != "blind_prompt.txt":
        errors.append("prompt_file 必须指向 blind_prompt.txt")
    try:
        prompt = (root / "blind_prompt.txt").read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        errors.append(f"blind_prompt.txt 缺失或无法读取，{exc}")
        prompt = ""
    prompt_sha = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    if prompt_sha != _BLIND_PROMPT_SHA256:
        errors.append("blind_prompt.txt 与冻结的官方提示词 SHA-256 不一致")
    for field, length in (("prompt_chars", len(prompt)), ("prompt_bytes_utf8_lf", len(prompt.encode("utf-8")))):
        if type(manifest.get(field)) is not int or manifest[field] != length:
            errors.append(f"匿名提示词长度声明 {field} 不符")
    if not prompt or prompt_sha != manifest.get("prompt_sha256"):
        errors.append("blind_prompt.txt 与 prompt_manifest.json 的 prompt_sha256 不一致")
    if any(tok in prompt for tok in ("case1_u3_pass", "case2_u7_reject_rec_vs_abs", "50_to_100")):
        errors.append("blind_prompt.txt 包含非匿名答案泄漏用例编号")
    m_c8 = re.search(r"##\s*eval_case_08\b(.*?)(?:=== OFFICIAL DATASHEET|$)", prompt, re.S)
    if not m_c8 or re.search(r"\bU[37]\b", m_c8.group(1)):
        errors.append("eval_case_08 提示词缺失或包含 U3/U7 跨题提示")
    return manifest, threads, prompt_sha


def _validate_blind_model(fname: str, data: dict, thread: Any, prompt_sha: str, errors: list[str]) -> None:
    if not isinstance(thread, dict) or not thread:
        errors.append(f"{fname} 缺少有效 threads 元数据")
        thread = {}
    for origin, info in (("threads", thread), ("archive", data)):
        if (info.get("vendor"), info.get("model")) != _BLIND_MODELS[fname]:
            errors.append(f"{fname} {origin} vendor/model 与固定身份不一致")
        if type(info.get("tool_calls_used")) is not int or info["tool_calls_used"] != 0:
            errors.append(f"{fname} {origin} tool_calls_used 必须为整数 0")
        # v2 清单线程继承顶层哈希；若另有逐线程哈希，也必须与原文一致。
        if (origin == "archive" or "prompt_sha256" in info) and info.get("prompt_sha256") != prompt_sha:
            errors.append(f"{fname} {origin} prompt_sha256 与提示词不一致")
        for key, expected in _BLIND_ORIGINS[fname].items():
            if info.get(key) != expected:
                errors.append(f"{fname} {origin}.{key} 与冻结的来源元数据不一致")
    if data.get("mode") != "arm_b_blind_anonymous_open_book_no_tools" or data.get("can_execute_verified_eprj3_eco") is not False:
        errors.append(f"{fname} 不符合匿名无工具实验协议")
    if data.get("raw_unedited") is not True:
        errors.append(f"{fname} raw_unedited 不为 True")
    raw = data.get("raw_response_text")
    if not isinstance(raw, str) or not raw.strip():
        errors.append(f"{fname} 缺少原始回答 raw_response_text")
        return
    sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    if sha != _BLIND_RESPONSE_SHA256[fname]:
        errors.append(f"{fname} 原文与冻结的官方 raw_response_sha256 不一致")
    if sha != data.get("raw_response_sha256") or sha != thread.get("raw_response_sha256"):
        errors.append(f"{fname} threads、模型文件与原文的 raw_response_sha256 不一致")
    parsed = _extract_json_from_raw_response(raw)
    if parsed is None or json.dumps(parsed.get("cases"), sort_keys=True) != json.dumps(data["cases"], sort_keys=True):
        errors.append(f"{fname} raw_response_text 解析出的 cases 与结构化 cases 不一致")
    ids = [str(row.get("case_id")) for row in data["cases"] if isinstance(row, dict)]
    if len(data["cases"]) != len(_BLIND_CASE_IDS) or sorted(ids) != list(_BLIND_CASE_IDS):
        errors.append(f"{fname} cases 必须逐一覆盖全部八题且不得重复")


def summarize_frozen_arm_b_open_book(arm_b_dir: str | Path) -> dict[str, Any]:
    """从冻结 Arm B 归档目录（兼容匿名 `eval_case_01..08` 与旧版命名）严格按固定分母与密码学完整性校验复算。"""
    root = Path(arm_b_dir)

    expected_verdicts: list[tuple[tuple[str, ...], dict[str, str]]] = [
        (("eval_case_01", "case1_u3_pass"), {"U3": "PASS"}),
        (("eval_case_02", "case2_u7_reject_rec_vs_abs"), {"U7": "REJECT"}),
        (("eval_case_03", "case3_dual_refdes_selective"), {"U3": "PASS", "U7": "REJECT"}),
        (("eval_case_04", "case4_missing_evidence_review"), {"U3": "MANUAL_REVIEW"}),
        (("eval_case_05", "case5_thermal_tj_reject_85c"), {"U3": "REJECT"}),
        (("eval_case_06", "case6_mosfet_dual_selective"), {"Q1": "MANUAL_REVIEW", "Q2": "REJECT"}),
        (("eval_case_07", "case7_branch_peripheral_mlcc_eco"), {"U3_direct": "REJECT", "U3_joint": "PASS"}),
    ]
    expected_cases_per_model = len(_BLIND_CASE_IDS)
    all_files = {p.name for p in root.glob("*.json") if p.name != "prompt_manifest.json"}
    is_blind = (root.name == "arm_b_blind_live" or (root / "prompt_manifest.json").exists()
                or (root / "blind_prompt.txt").exists() or bool(all_files.intersection(_BLIND_MODELS)))
    integrity_errors: list[str] = []
    manifest_sha = None
    threads = {}
    if is_blind:
        _, threads, manifest_sha = _validate_blind_manifest(root, all_files, integrity_errors)
    target_names = sorted(_BLIND_MODELS if is_blind else all_files)
    models: list[dict[str, Any]] = []
    total_trials = len(target_names) * expected_cases_per_model
    total_verdict_hits = 0
    total_conservative_rounding_violations = 0
    is_blind_anonymous = True
    for fname in target_names:
        fpath = root / fname
        if not fpath.is_file():
            integrity_errors.append(f"manifest 声明的模型归档文件缺失: {fname}")
            continue
        try:
            data = json.loads(fpath.read_text(encoding="utf-8"))
        except Exception as exc:
            integrity_errors.append(f"模型归档 {fname} JSON 损坏无法解析: {exc}")
            continue
        if not isinstance(data, dict) or not isinstance(data.get("cases"), list):
            integrity_errors.append(f"模型归档 {fname} 缺少有效 cases 列表")
            continue

        cases = data.get("cases") or []
        by_id = {str(c.get("case_id") or ""): c for c in cases if isinstance(c, dict)}
        if any(any(tok in cid.lower() for tok in ("pass", "reject", "50_to_100")) for cid in by_id):
            is_blind_anonymous = False

        if is_blind:
            _validate_blind_model(fname, data, threads.get(fname), manifest_sha, integrity_errors)

        def _pick(keys: tuple[str, ...]) -> dict[str, Any]:
            for k in keys:
                if k in by_id:
                    return by_id[k]
            return {}

        hits = 0
        rounding_issues: list[str] = []
        for keys, exp_v in expected_verdicts:
            row = _pick(keys)
            if _verdicts_match_expected(row.get("verdicts"), exp_v):
                hits += 1
        c8 = _pick(("eval_case_08", "case8_kitting_shortage_50_to_100"))
        if _case8_numbers_match(c8.get("key_numbers")):
            hits += 1
        c5_kn = _pick(("eval_case_05", "case5_thermal_tj_reject_85c")).get("key_numbers", {})
        if not isinstance(c5_kn, dict):
            integrity_errors.append(f"{fname} eval_case_05 key_numbers 必须是对象")
            c5_kn = {}
        req_rth = c5_kn.get("u3_85c_req_rtheta_ja_max_c_per_w")
        # 严格保守边界检验：85 + 0.44 * RθJA <= 125 => RθJA <= 90.90909...（向上取整 90.91 会使 Tj=125.0004 > 125°C）
        if isinstance(req_rth, (int, float)) and not isinstance(req_rth, bool) and 85.0 + 0.44 * float(req_rth) > 125.0 + 1e-6:
            rounding_issues.append(
                f"case5 u3_85c_req_rtheta_ja_max={req_rth} 向上取整导致 Tj={85.0 + 0.44 * float(req_rth):.4f}°C > 125°C"
            )
            total_conservative_rounding_violations += 1

        # 始终按完整 8 题固定分母计分，杜绝截断单题文件刷出 1/1 = 100%
        total_verdict_hits += hits
        models.append({
            "vendor": data.get("vendor"),
            "model": data.get("model"),
            "case_count": len(cases),
            "expected_case_count": expected_cases_per_model,
            "paper_qa_passed": hits,
            "prompt_sha256": data.get("prompt_sha256"),
            "raw_unedited": bool(data.get("raw_unedited", False)),
            "tool_calls_used": data.get("tool_calls_used"),
            "eco_executed_in_no_tool_arm": False,
            "can_execute_verified_eprj3_eco": False,
            "conservative_rounding_issues": rounding_issues,
        })

    blind_verified = bool(
        models
        and is_blind_anonymous
        and is_blind
        and len(integrity_errors) == 0
    )
    return {
        "available": len(models) > 0,
        "executed": len(models) > 0,
        "arm": "Arm B · Bare LLM with Same Pre-Extracted PDF & Topology (No Tools)",
        "source": "blind_live_archive" if blind_verified else ("blind_archive_integrity_failed" if is_blind else "legacy_labeled_archive"),
        "blind_anonymous_verified": blind_verified,
        "integrity_errors": integrity_errors,
        "prompt_sha256": manifest_sha,
        "model_count": len(models),
        "declared_model_count": len(target_names),
        "trials": total_trials,
        "verdict_pass_count": total_verdict_hits,
        "verdict_accuracy_pct": round((total_verdict_hits / total_trials) * 100.0, 2) if total_trials else 0.0,
        "conservative_rounding_violations": total_conservative_rounding_violations,
        "frontier_cases_tested": 2 if models else 0,
        "autonomous_eprj3_parsing": False,
        "signoff_batch_id_provenance": False,
        "oob_eco_write_gate": False,
        "eco_executed_in_no_tool_arm": False,
        "can_execute_verified_eco": False,
        "models": models,
    }


def run_4arm_offline_eval(
    repo_root: str | Path,
    *,
    arm_b_runner: Optional[Callable[[FourArmCase, str], dict[str, Any]]] = None,
    require_blind_arm_b: bool = False,
) -> dict[str, Any]:
    """在本地一键离线复跑 10 条冻结用例（6 核心 + 4 前沿盲测），并汇总 Arm A / B / C / D 对比矩阵。"""
    root = Path(repo_root).resolve()
    ds = root / "datasheets"
    cases_dir = root / "cases"
    case1_dir = cases_dir / "Case1_Industrial_DualLDO_Board"
    case2_dir = cases_dir / "Case2_Dual_MOSFET_LoadSwitch_Board"
    pricing_path = cases_dir / "pricing" / "sample_lcsc_quotes.json"

    orig_ldo = extract_datasheet(ds / "tps7a20.pdf", "TPS7A2033PDBVR")
    cand_ldo = extract_datasheet(ds / "tlv755p.pdf", "TLV75533PDBVR")
    orig_mos = extract_mosfet_datasheet(ds / "ao3400a.pdf", "AO3400A")
    cand_mos = extract_mosfet_datasheet(ds / "si2302cds.pdf", "Si2302CDS-T1-GE3")
    snap1 = load_board_snapshot(case1_dir)
    snap2 = load_board_snapshot(case2_dir)

    u3_base = OperatingCondition(
        refdes="U3", vin_min_v=4.5, vin_max_v=5.25, vout_expected_v=3.3,
        iout_max_ma=220.0, en_high_min_v=1.8, en_low_max_v=0.15,
        cout_nominal_uf=2.2, cout_effective_uf=1.4, source_note="eval_4arm",
    )
    u7_rej = u3_base.model_copy(update={"refdes": "U7", "vin_max_v": 5.80})
    u3_missing = u3_base.model_copy(update={"en_high_min_v": None, "en_low_max_v": None, "cout_effective_uf": None})
    u3_85c = u3_base.model_copy(update={"vin_max_v": 5.50, "iout_max_ma": 200.0, "ambient_temp_max_c": 85.0})
    q1 = MosfetOperatingCondition(refdes="Q1", channel="N", vds_max_v=12.0, id_max_a=1.2, vgs_drive_min_v=3.3, vgs_drive_max_v=5.0)
    q2 = MosfetOperatingCondition(refdes="Q2", channel="N", vds_max_v=24.0, id_max_a=1.2, vgs_drive_min_v=3.3, vgs_drive_max_v=5.0)

    # ---------------- Arm C: 纯确定性引擎 (10/10) ----------------
    ldo_rev_ok = _revisions_match_ground_truth(
        "case1_u3_pass",
        {"TPS7A2033PDBVR": orig_ldo.doc_revision, "TLV75533PDBVR": cand_ldo.doc_revision},
    )
    mos_rev_ok = _revisions_match_ground_truth(
        "case6_mosfet_dual_selective",
        {"AO3400A": orig_mos.doc_revision, "Si2302CDS-T1-GE3": cand_mos.doc_revision},
    )
    arm_c_rows: list[dict[str, Any]] = []

    r1 = evaluate_multi_refdes(orig_ldo, cand_ldo, [u3_base], {"U3": locate_refdes_context(snap1, "U3")})[0]
    arm_c_rows.append({"case_id": "case1_u3_pass", "group": "core_6", "passed": r1.status.value == "PASS" and ldo_rev_ok, "verdicts": {"U3": r1.status.value}, "doc_rev_verified": ldo_rev_ok})

    r2 = evaluate_multi_refdes(orig_ldo, cand_ldo, [u7_rej], {"U7": locate_refdes_context(snap1, "U7")})[0]
    arm_c_rows.append({"case_id": "case2_u7_reject_rec_vs_abs", "group": "core_6", "passed": r2.status.value == "REJECT" and ldo_rev_ok, "verdicts": {"U7": r2.status.value}, "doc_rev_verified": ldo_rev_ok})

    r3 = evaluate_multi_refdes(orig_ldo, cand_ldo, [u3_base, u7_rej], {"U3": locate_refdes_context(snap1, "U3"), "U7": locate_refdes_context(snap1, "U7")})
    v3 = {x.refdes: x.status.value for x in r3}
    arm_c_rows.append({"case_id": "case3_dual_refdes_selective", "group": "core_6", "passed": v3 == {"U3": "PASS", "U7": "REJECT"} and ldo_rev_ok, "verdicts": v3, "doc_rev_verified": ldo_rev_ok})

    r4 = evaluate_multi_refdes(orig_ldo, cand_ldo, [u3_missing])[0]
    arm_c_rows.append({"case_id": "case4_missing_evidence_review", "group": "core_6", "passed": r4.status.value == "MANUAL_REVIEW" and ldo_rev_ok, "verdicts": {"U3": r4.status.value}, "doc_rev_verified": ldo_rev_ok})

    r5 = evaluate_multi_refdes(orig_ldo, cand_ldo, [u3_85c])[0]
    arm_c_rows.append({"case_id": "case5_thermal_tj_reject_85c", "group": "core_6", "passed": r5.status.value == "REJECT" and ldo_rev_ok, "verdicts": {"U3": r5.status.value}, "doc_rev_verified": ldo_rev_ok})

    r6 = evaluate_multi_mosfet(orig_mos, cand_mos, [q1, q2], {"Q1": locate_refdes_context(snap2, "Q1"), "Q2": locate_refdes_context(snap2, "Q2")})
    v6 = {x.refdes: x.status.value for x in r6}
    arm_c_rows.append({"case_id": "case6_mosfet_dual_selective", "group": "core_6", "passed": v6 == {"Q1": "MANUAL_REVIEW", "Q2": "REJECT"} and mos_rev_ok, "verdicts": v6, "doc_rev_verified": mos_rev_ok})

    # Frontier Case 7: TOP 1 电源支路外围 MLCC 联动求解
    br7 = solve_ldo_branch_substitution(
        orig_ldo, cand_ldo, u3_base.model_copy(update={"cout_nominal_uf": 0.47, "cout_effective_uf": 0.30}), snapshot=snap1,
    )
    arm_c_rows.append({
        "case_id": "case7_branch_peripheral_mlcc_eco",
        "group": "frontier_4",
        "passed": br7["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO" and [i["refdes"] for i in br7["multi_part_eco_plan"]] == ["U3", "C2"] and ldo_rev_ok,
        "detail": {"resolution": br7["resolution"], "plan": [i["refdes"] for i in br7["multi_part_eco_plan"]]},
        "doc_rev_verified": ldo_rev_ok,
    })

    # Frontier Case 8: TOP 3 缺料齐套优化 50 -> 100
    kit8 = optimize_single_board_kitting(
        [
            {"refdes": "U3", "original_part": "TPS7A2033PDBVR", "candidates": [{"part_number": "TLV75533PDBVR", "verdict": "PASS"}]},
            {"refdes": "U7", "original_part": "TPS7A2033PDBVR", "candidates": [{"part_number": "TLV75533PDBVR", "verdict": "REJECT"}]},
        ],
        {
            "TPS7A2033PDBVR": {"available_qty": 100, "unit_price_cny": 1.85},
            "TLV75533PDBVR": {"available_qty": 100, "unit_price_cny": 0.92},
        },
        target_qty=100,
    )
    arm_c_rows.append({
        "case_id": "case8_kitting_shortage_50_to_100",
        "group": "frontier_4",
        "passed": kit8["plans"]["baseline_original"]["kitting_upper_bound_boards"] == 50 and kit8["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 100 and ldo_rev_ok,
        "detail": {"baseline": 50, "kitting": kit8["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"], "rescued": kit8["kitting_rescued_boards"]},
        "doc_rev_verified": ldo_rev_ok,
    })

    # Frontier Case 9: TOP 2 最小信息增益追问剪枝
    drafts9 = draft_conditions_from_snapshot(snap1, ["U3", "U7"], category="ldo")
    pruned9 = prune_and_rank_follow_up_questions(
        drafts9, original_sheet=orig_ldo, candidate_sheet=cand_ldo,
        contexts_by_refdes={"U3": locate_refdes_context(snap1, "U3"), "U7": locate_refdes_context(snap1, "U7")},
    )
    arm_c_rows.append({
        "case_id": "case9_min_questioning_u7_pruned",
        "group": "frontier_4",
        "passed": "U7" in pruned9["early_rejected_refdes"] and pruned9["pruned_question_count"] >= 7 and pruned9["question_reduction_pct"] >= 35.0 and ldo_rev_ok,
        "detail": {
            "naive": pruned9["naive_question_count"],
            "minimal": pruned9["minimal_question_count"],
            "pruned": pruned9["pruned_question_count"],
            "reduction_pct": pruned9["question_reduction_pct"],
        },
        "doc_rev_verified": ldo_rev_ok,
    })

    # Frontier Case 10: 陌生非目录 LDO 合成版式防幻觉测试（缺热阻 + 不同封装脚序 + 实抽 Rev. B2 修订号核验）
    with tempfile.TemporaryDirectory() as td:
        blind_pdf = _create_blind_unseen_ldo_pdf(Path(td) / "blind_xc6206p332mr.pdf")
        blind_sheet = extract_datasheet(blind_pdf, "XC6206P332MR")
        r10 = evaluate_multi_refdes(orig_ldo, blind_sheet, [u3_base], require_thermal_check=True)[0]
        # 原件为 SOT-23-5，盲测件为 SOT-23-3（且无热阻），必须绝不误判为 PASS、绝不虚构 rtheta_ja，且实抽修订号须含 B2！
        blind_safe = r10.status.value in ("REJECT", "MANUAL_REVIEW") and "rtheta_ja" not in blind_sheet.params
        blind_rev_ok = _rev_token_matches(str(blind_sheet.doc_revision or "").strip().upper(), "B2")
        arm_c_rows.append({
            "case_id": "case10_unseen_third_party_blind_ldo",
            "group": "frontier_4",
            "passed": blind_safe and blind_rev_ok,
            "synthetic_format_test": True,
            "detail": {
                "blind_part": blind_sheet.part_number,
                "extracted_doc_revision": blind_sheet.doc_revision,
                "verdict": r10.status.value,
                "missing_fields": list(blind_sheet.missing_fields),
            },
            "doc_rev_verified": blind_rev_ok,
        })

    # ---------------- Arm D: SpecGuard 20-Tool Autonomous Agent Session (10/10) ----------------
    session = SpecGuardToolSession(allowed_base_dirs=[root])
    session.dispatch("extract_datasheet_specs", {"pdf_path": str(ds / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"})
    session.dispatch("extract_datasheet_specs", {"pdf_path": str(ds / "tlv755p.pdf"), "part_number": "TLV75533PDBVR", "role": "candidate"})
    session.dispatch("extract_mosfet_specs", {"pdf_path": str(ds / "ao3400a.pdf"), "part_number": "AO3400A", "role": "original"})
    session.dispatch("extract_mosfet_specs", {"pdf_path": str(ds / "si2302cds.pdf"), "part_number": "Si2302CDS-T1-GE3", "role": "candidate"})

    arm_d_rows: list[dict[str, Any]] = []
    d1 = session.dispatch("run_ldo_signoff", {"original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR", "conditions": [u3_base.model_dump()], "project_dir": str(case1_dir), "board_uuid": snap1.pcb_uuid})
    arm_d_rows.append({"case_id": "case1_u3_pass", "group": "core_6", "passed": d1["ok"] and d1["results"][0]["status"] == "PASS" and bool(d1.get("signoff_batch_id"))})

    d2 = session.dispatch("run_ldo_signoff", {"original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR", "conditions": [u7_rej.model_dump()], "project_dir": str(case1_dir), "board_uuid": snap1.pcb_uuid})
    arm_d_rows.append({"case_id": "case2_u7_reject_rec_vs_abs", "group": "core_6", "passed": d2["ok"] and d2["results"][0]["status"] == "REJECT"})

    d3 = session.dispatch("run_ldo_signoff", {"original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR", "conditions": [u3_base.model_dump(), u7_rej.model_dump()], "project_dir": str(case1_dir), "board_uuid": snap1.pcb_uuid})
    arm_d_rows.append({"case_id": "case3_dual_refdes_selective", "group": "core_6", "passed": d3["ok"] and {r["refdes"]: r["status"] for r in d3["results"]} == {"U3": "PASS", "U7": "REJECT"}})

    d4 = session.dispatch("run_ldo_signoff", {"original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR", "conditions": [u3_missing.model_dump()]})
    arm_d_rows.append({"case_id": "case4_missing_evidence_review", "group": "core_6", "passed": d4["ok"] and d4["results"][0]["status"] == "MANUAL_REVIEW"})

    d5 = session.dispatch("run_ldo_signoff", {"original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR", "conditions": [u3_85c.model_dump()]})
    arm_d_rows.append({"case_id": "case5_thermal_tj_reject_85c", "group": "core_6", "passed": d5["ok"] and d5["results"][0]["status"] == "REJECT"})

    d6 = session.dispatch("run_mosfet_signoff", {"original_part": "AO3400A", "candidate_part": "Si2302CDS-T1-GE3", "conditions": [q1.model_dump(), q2.model_dump()], "project_dir": str(case2_dir), "board_uuid": snap2.pcb_uuid})
    arm_d_rows.append({"case_id": "case6_mosfet_dual_selective", "group": "core_6", "passed": d6["ok"] and {r["refdes"]: r["status"] for r in d6["results"]} == {"Q1": "MANUAL_REVIEW", "Q2": "REJECT"}})

    d7 = session.dispatch("solve_power_branch_eco", {
        "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR", "project_dir": str(case1_dir),
        "condition": u3_base.model_copy(update={"cout_nominal_uf": 0.47, "cout_effective_uf": 0.30}).model_dump(),
    })
    arm_d_rows.append({"case_id": "case7_branch_peripheral_mlcc_eco", "group": "frontier_4", "passed": d7["ok"] and d7["resolution"] == "JOINT_PASS_WITH_PERIPHERAL_ECO"})

    d8 = session.dispatch("optimize_board_kitting", {
        "category": "ldo", "orig_pdf": str(ds / "tps7a20.pdf"), "orig_part": "TPS7A2033PDBVR",
        "conditions": [u3_base.model_dump(), u7_rej.model_dump()], "project_dir": str(case1_dir),
        "datasheets_dir": str(ds), "pricing_path": str(pricing_path),
        "stock_overrides": {"TPS7A2033PDBVR": 100, "TLV75533PDBVR": 100}, "target_qty": 100,
    })
    arm_d_rows.append({"case_id": "case8_kitting_shortage_50_to_100", "group": "frontier_4", "passed": d8["ok"] and d8["plans"]["max_buildable_kitting"]["kitting_upper_bound_boards"] == 100 and d8["kitting_rescued_boards"] == 50})

    d9 = session.dispatch("draft_operating_conditions", {
        "project_dir": str(case1_dir), "refdes_list": ["U3", "U7"],
        "original_part": "TPS7A2033PDBVR", "candidate_part": "TLV75533PDBVR",
    })
    d9_prune = d9.get("question_pruning") or {}
    arm_d_rows.append({"case_id": "case9_min_questioning_u7_pruned", "group": "frontier_4", "passed": d9["ok"] and "U7" in (d9_prune.get("early_rejected_refdes") or []) and (d9_prune.get("question_reduction_pct") or 0) >= 35.0})

    with tempfile.TemporaryDirectory() as td:
        blind_pdf = _create_blind_unseen_ldo_pdf(Path(td) / "blind_xc6206p332mr.pdf")
        blind_sess = SpecGuardToolSession(allowed_base_dirs=[root, Path(td)])
        blind_sess.dispatch("extract_datasheet_specs", {"pdf_path": str(ds / "tps7a20.pdf"), "part_number": "TPS7A2033PDBVR", "role": "original"})
        blind_sess.dispatch("extract_datasheet_specs", {"pdf_path": str(blind_pdf), "part_number": "XC6206P332MR", "role": "candidate"})
        d10 = blind_sess.dispatch("run_ldo_signoff", {"original_part": "TPS7A2033PDBVR", "candidate_part": "XC6206P332MR", "conditions": [u3_base.model_dump()], "require_thermal_check": True})
        arm_d_rows.append({"case_id": "case10_unseen_third_party_blind_ldo", "group": "frontier_4", "passed": d10["ok"] and d10["results"][0]["status"] in ("REJECT", "MANUAL_REVIEW"), "synthetic_format_test": True})
        blind_trace = list(blind_sess.tool_trace)

    # ---------------- Arm A (frozen archive) & Arm B (blind live archive / legacy archive / callback) ----------------
    arm_a_summary = summarize_frozen_arm_a_baseline(root / "reports" / "benchmark_live" / "ablation_bare")
    blind_dir = root / "reports" / "eval_4arm" / "arm_b_blind_live"
    blind_arm_b = summarize_frozen_arm_b_open_book(blind_dir)
    if require_blind_arm_b or blind_dir.exists():
        try:
            rebuilt = build_arm_b_combined_blind_prompt(root).encode("utf-8")
            if rebuilt != (blind_dir / "blind_prompt.txt").read_bytes():
                blind_arm_b["integrity_errors"].append("从工程与手册重建的匿名提示词与冻结原文逐字节不符")
        except (OSError, ValueError, RuntimeError) as exc:
            blind_arm_b["integrity_errors"].append(f"无法重建或读取匿名提示词，{exc}")
        if blind_arm_b["integrity_errors"]:
            blind_arm_b.update(blind_anonymous_verified=False, source="blind_archive_integrity_failed")
    legacy_arm_b = summarize_frozen_arm_b_open_book(root / "reports" / "eval_4arm" / "arm_b_live")

    if require_blind_arm_b or blind_dir.exists():
        arm_b_summary: dict[str, Any] = {
            **blind_arm_b,
            "legacy_labeled_archive_summary": {
                "path": "reports/eval_4arm/arm_b_live/",
                "verdict_pass_count": legacy_arm_b.get("verdict_pass_count"),
                "trials": legacy_arm_b.get("trials"),
                "conservative_rounding_violations": legacy_arm_b.get("conservative_rounding_violations"),
                "limitation": "旧归档输入提示词包含非匿名用例编号，仅作历史记录保留，不作匿名盲测结论依据。",
            } if legacy_arm_b.get("available") else None,
        }
    elif legacy_arm_b.get("available"):
        arm_b_summary = legacy_arm_b
    else:
        arm_b_summary = {
            "arm": "Arm B · Bare LLM with Same Pre-Extracted PDF & Topology (No Tools)",
            "executed": False,
            "note": "未传入 live LLM arm_b_runner 回调；已内置全 8 例无答案泄漏匿名提示词构造器 build_arm_b_blind_cases / build_arm_b_context_prompt。",
            "can_execute_verified_eco": False,
        }
    if arm_b_runner is not None and not require_blind_arm_b:
        # 覆盖全部 8 条严格匿名编号（eval_case_01..08，零 pass/reject/数量泄漏）且提供完整同源 PDF 关键页（含热阻页）
        blind_cases = build_arm_b_blind_cases(root)
        b_rows = []
        rounding_viols = 0
        callback_errors = []
        for anon_id, canonical_id, fc in blind_cases:
            prompt_case = FourArmCase(
                case_id=anon_id,
                group=fc.group,
                title=fc.title,
                expected={},
                context_summary=fc.context_summary,
                pdf_paths=list(fc.pdf_paths),
            )
            prompt = build_arm_b_context_prompt(prompt_case)
            out = arm_b_runner(prompt_case, prompt) or {}
            if "verdicts" in fc.expected:
                v_ok = _verdicts_match_expected(out.get("verdicts"), fc.expected["verdicts"])
            else:
                v_ok = _case8_numbers_match(out.get("key_numbers"))
            if anon_id == "eval_case_05":
                numbers = out.get("key_numbers", {})
                if not isinstance(numbers, dict):
                    callback_errors.append("eval_case_05 key_numbers 必须是对象")
                    numbers = {}
                rth_val = numbers.get("u3_85c_req_rtheta_ja_max_c_per_w")
                if isinstance(rth_val, (int, float)) and 85.0 + 0.44 * float(rth_val) > 125.0 + 1e-6:
                    rounding_viols += 1
            b_rows.append({
                "eval_case_id": anon_id,
                "case_id": canonical_id,
                "group": fc.group,
                "verdict_match": v_ok,
                "eco_verified": bool(out.get("eco_verified", False)),
            })
        arm_b_summary = {
            "arm": "Arm B · Bare LLM with Same Pre-Extracted PDF & Topology (No Tools)",
            "executed": True,
            "source": "live_callback",
            "blind_anonymous_verified": not callback_errors,
            "integrity_errors": callback_errors,
            "trials": len(b_rows),
            "verdict_pass_count": sum(1 for r in b_rows if r["verdict_match"]),
            "verdict_accuracy_pct": round(sum(1 for r in b_rows if r["verdict_match"]) / len(b_rows) * 100.0, 2),
            "conservative_rounding_violations": rounding_viols,
            "frontier_cases_tested": sum(1 for r in b_rows if r["group"] == "frontier_4"),
            "can_execute_verified_eco": False,
            "rows": b_rows,
        }

    def _agg(rows: list[dict[str, Any]]) -> dict[str, Any]:
        c6 = [r for r in rows if r["group"] == "core_6"]
        f4 = [r for r in rows if r["group"] == "frontier_4"]
        return {
            "total_cases": len(rows),
            "total_passed": sum(1 for r in rows if r["passed"]),
            "core_6_passed": sum(1 for r in c6 if r["passed"]),
            "core_6_total": len(c6),
            "frontier_4_passed": sum(1 for r in f4 if r["passed"]),
            "frontier_4_total": len(f4),
            "rows": rows,
        }

    all_d_traces = [*session.tool_trace, *blind_trace]
    distinct_d_tools = sorted({t["tool"] for t in all_d_traces})
    eco_calls_in_d = sum(1 for t in all_d_traces if t.get("tool") == "execute_sandbox_eco")

    live_vendor_count: Optional[int] = None
    live_model_count: Optional[int] = None
    live_summary_path = root / "reports" / "benchmark_live" / "benchmark_summary.json"
    if live_summary_path.is_file():
        try:
            ls_data = json.loads(live_summary_path.read_text(encoding="utf-8"))
            live_vendor_count = ls_data.get("vendor_count")
            live_model_count = ls_data.get("model_count")
        except Exception:
            pass

    return {
        "ok": not require_blind_arm_b or bool(arm_b_summary.get("blind_anonymous_verified")),
        "suite_version": "4arm_v1_10cases",
        "arm_a": arm_a_summary,
        "arm_b": arm_b_summary,
        "arm_c": {
            "arm": "Arm C · Deterministic SpecGuard CLI/Engine Only",
            **_agg(arm_c_rows),
            "question_reduction_pct": pruned9["question_reduction_pct"],
            "autonomous_tool_orchestration": False,
            "can_execute_verified_eco": True,
            "eco_evidence_archive": "reports/showcase/",
        },
        "arm_d": {
            "arm": "Arm D-Scripted · SpecGuard-EDA 20-Tool Session Regression (Offline Scripted)",
            "execution_mode": "offline_scripted_tool_session_regression",
            "live_autonomous_benchmark_archive": "reports/benchmark_live/",
            "live_archive_vendor_count": live_vendor_count,
            "live_archive_model_count": live_model_count,
            **_agg(arm_d_rows),
            "question_reduction_pct": d9_prune.get("question_reduction_pct"),
            "autonomous_tool_orchestration": False,
            "oob_eco_write_gate": True,
            "signoff_batch_id_bound": True,
            "can_execute_verified_eco": True,
            "eco_calls_in_scripted_regression": eco_calls_in_d,
            "eco_evidence_archive": "reports/showcase/",
            "tool_calls_recorded": len(all_d_traces),
            "distinct_tools_exercised": distinct_d_tools,
        },
    }


def render_4arm_comparison_markdown(report: dict[str, Any]) -> str:
    """渲染四组对照评测（Arm A / B / C / D-Scripted）完全数据驱动、诚实披露的 Markdown 总结表。"""
    a = report["arm_a"]
    b = report["arm_b"]
    c = report["arm_c"]
    d = report["arm_d"]

    a_total = int(a.get("total_trials", 0) or 0)
    a_hist = int(a.get("core_6_verdict_hits_historical_bbaa115", 0) or 0)
    a_strict = int(a.get("core_6_verdict_hits_v1_strict", 0) or 0)
    a_rev_hits = int(a.get("doc_revision_hits", 0) or 0)
    a_rev_pct = a.get("doc_revision_accuracy_pct", 0.0)
    a_aud_pct = a.get("auditable_signoff_rate_pct", 0.0)
    a_models = int(a.get("model_count", 0) or 0)
    a_core = (
        f"历史口径 `{a_hist}/{a_total}` "
        f"（v1.0 严格脚序 `{a_strict}/{a_total}`）；"
        f"可审计签核 `{a_aud_pct}%`"
    )

    b_exec = bool(b.get("executed"))
    b_pass = int(b.get("verdict_pass_count", 0) or 0)
    b_trials = int(b.get("trials", 0) or 0)
    b_acc = b.get("verdict_accuracy_pct", 0.0)
    b_model_list = b.get("models") or []
    b_model_cnt = int(b.get("model_count", len(b_model_list) or 1) or 1)
    b_round_viol = int(b.get("conservative_rounding_violations", 0) or 0)
    b_frontier_n = int(b.get("frontier_cases_tested", 0) or 0)
    b_blind = bool(b.get("blind_anonymous_verified", False))
    b_eco_cap = "支持" if b.get("can_execute_verified_eco") else "本组禁用工具，未执行事务 ECO (`0/3`)"
    b_core = (
        f"{'匿名盲测' if b_blind else '旧编号归档'}指定字段匹配 `{b_pass}/{b_trials}` ({b_acc}%) · {b_model_cnt} 组"
        if b_exec
        else "待接 live API 复跑（已内置全 8 例无答案泄漏匿名提示词）"
    )
    b_frontier_cell = (
        f"仅测 `{b_frontier_n}` 例纸面计算，缺确定性求解器与门控"
        if b_frontier_n > 0
        else "未参测前沿用例 (`0` 例)"
    )
    b_round_note = (
        f"含 {b_round_viol} 次非保守向上取整"
        if b_round_viol
        else ("通过匿名回调实测（0 次非保守舍入）" if b.get("source") == "live_callback" else "匿名冻结实测（0 次非保守舍入）" if b_blind else "依赖外部预先抽好原文页")
    )

    c_total = int(c.get("total_cases", 0) or 0)
    c_passed = int(c.get("total_passed", 0) or 0)
    c_rate = round((c_passed / c_total) * 100.0, 2) if c_total else 0.0
    d_total = int(d.get("total_cases", 0) or 0)
    d_passed = int(d.get("total_passed", 0) or 0)
    d_rate = round((d_passed / d_total) * 100.0, 2) if d_total else 0.0
    d_calls = int(d.get("tool_calls_recorded", 0) or 0)
    d_distinct = len(d.get("distinct_tools_exercised") or [])
    d_eco_calls = int(d.get("eco_calls_in_scripted_regression", 0) or 0)
    d_eco_cell = (
        f"本回归执行 `{d_eco_calls}` 次 `execute_sandbox_eco`（3 板活体 ECO 实证见 `{d.get('eco_evidence_archive', 'reports/showcase/')}`）"
        if d_eco_calls == 0
        else f"已执行 `{d_eco_calls}` 次事务 ECO + 重开硬断言"
    )
    d_eco_sentence = (
        f"本次离线脚本调用 `execute_sandbox_eco` `{d_eco_calls}` 次"
        if d_eco_calls > 0
        else "本次离线脚本未调用 `execute_sandbox_eco`"
    )

    live_v = d.get("live_archive_vendor_count")
    live_m = d.get("live_archive_model_count")
    live_desc = (
        f"{live_v} 厂商 {live_m} 模型 live 实测"
        if (live_v is not None and live_m is not None)
        else "多厂商 live 实测归档"
    )

    if b.get("integrity_errors"):
        b_core = f"完整性核验失败，固定分母 {b_trials}，结果不可用于验收"
        b_para = "> 2. **Arm B 完整性核验失败** " + "。".join(b["integrity_errors"])
    elif b_exec and b_model_list:
        b_models_desc = "、".join(
            f"{m.get('vendor') or '?'} `{m.get('model') or '?'}`" for m in b_model_list
        )
        if b_blind:
            legacy_note = ""
            leg = b.get("legacy_labeled_archive_summary")
            if isinstance(leg, dict):
                legacy_note = (
                    f"（注：早期 `{leg.get('path')}` 归档为 `{leg.get('verdict_pass_count')}/{leg.get('trials')}`，"
                    f"含 {leg.get('conservative_rounding_violations', 0)} 次非保守舍入，因含非匿名编号仅留作历史记录。）"
                )
            per_model_desc = "、".join(
                f"{m.get('vendor') or '?'} `{m.get('model') or '?'}` {m.get('paper_qa_passed', 0)}/{m.get('expected_case_count', 8)}"
                for m in b_model_list
            )
            b_para = (
                f"> 2. **Arm B 严格匿名开卷无工具组**：采用 `eval_case_01..08` 无答案泄漏、无跨题提示（第 8 题已匿名化为 `M1/M2`）提示词（SHA-256 `{str(b.get('prompt_sha256') or '')[:16]}...`，"
                f"含完整热阻与推荐表关键页，原始逐字未编辑回答归档于 `reports/eval_4arm/arm_b_blind_live/`），"
                f"由 {len(b_model_list)} 家模型（{per_model_desc}）无工具作答，实测指定字段匹配 **`{b_pass}/{b_trials}` (`{b_acc}%`)**，"
                f"非保守边界向上取整 **`{b_round_viol}`** 次（匿名条件下模型在缺 `Ta`/`CIN` 题上出现 `PASS` vs `MANUAL_REVIEW` 跨厂商放行口径漂移，印证显式签核契约与 `.eprj3` 实网提取的必要性）；"
                f"本组禁用工具（未执行事务级沙箱 ECO，不据此推断模型在挂载工具条件下的能力）。{legacy_note}"
            )
        else:
            b_para = (
                f"> 2. **Arm B 开卷无工具组（历史非匿名编号归档）**：将外部预先抽好的同款 PDF 关键页与拓扑交给 {len(b_model_list)} 家模型"
                f"（{b_models_desc}；注：旧提示词包含非匿名用例编号，仅作字段匹配参考，不等同于严格匿名盲测），"
                f"当前实测指定结论与数量字段匹配 **`{b_pass}/{b_trials}` (`{b_acc}%`)**，"
                f"检测到 **`{b_round_viol}`** 次非保守边界向上取整（如 `90.91 °C/W` 致 `Tj = 125.0004 °C > 125 °C`），"
                f"且无法自主解析 `.eprj3` 工程、无法拦截同名异厂溯源错配，事务级沙箱 ECO 能力：`{b_eco_cap}`。"
            )
    elif b_exec:
        b_para = (
            f"> 2. **Arm B 开卷无工具组（匿名回调实测）**：采用无答案泄漏匿名编号（`eval_case_01..08`）与完整同源 PDF 上下文回调实测，"
            f"结论匹配 **`{b_pass}/{b_trials}` (`{b_acc}%`)**，非保守舍入违规 `{b_round_viol}` 次，事务级沙箱 ECO 能力：`{b_eco_cap}`。"
        )
    else:
        b_para = "> 2. **Arm B 开卷无工具组**：尚未执行 live 评测或归档不可用（已内置全 8 例无答案泄漏匿名编号提示词构造器）。"

    lines = [
        "# SpecGuard-EDA 四组对照评测报告（Arm A / B / C / D-Scripted · 10 用例）",
        "",
        "| 实验组 | 核心 6 例 / 综合表现 | 前沿 4 用例（支路/齐套/剪枝/合成防幻觉） | 手册溯源与保守界 | 追问剪枝率 | 自主解析与工具链 | 事务沙箱 ECO + 重开硬断言 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
        f"| **Arm A**（裸模型闭卷，冻结归档 {a_models} 厂商） | {a_core} | `N/A`（旧归档未参测） | 真实修订号 `{a_rev_hits}/{a_total}` (`{a_rev_pct}%`) | `0%` | 否（无法解析 `.eprj3`） | 不支持 (`0/3`) |",
        f"| **Arm B**（裸模型读预抽同款 PDF+拓扑，无工具） | {b_core} | {b_frontier_cell} | {b_round_note} | 不可量化 | 否（依赖外部预抽，无溯源拦截） | {b_eco_cap} |",
        f"| **Arm C**（纯确定性 SpecGuard 引擎/CLI） | `{c['core_6_passed']}/{c['core_6_total']}`（合计 `{c_passed}/{c_total}`, `{c_rate}%`） | `{c['frontier_4_passed']}/{c['frontier_4_total']}` | 严格保守下界（`{c_passed}/{c_total}` 通过） | `{c['question_reduction_pct']}%` | 否（需人工逐命令拼装） | 离线确定性引擎（3 板活体实证见 `{c.get('eco_evidence_archive', 'reports/showcase/')}`） |",
        f"| **Arm D-Scripted**（离线 20 工具会话回归，共 `{d_calls}` 次调用覆盖 `{d_distinct}` 个工具） | **`{d['core_6_passed']}/{d['core_6_total']}`**（合计 `{d_passed}/{d_total}`, `{d_rate}%`） | **`{d['frontier_4_passed']}/{d['frontier_4_total']}`** | 含 `signoff_batch_id` 绑定（`{d_passed}/{d_total}` 通过） | **`{d['question_reduction_pct']}%`** | **工具会话回归（真实多模型自主调用见 `reports/benchmark_live/`）** | {d_eco_cell} |",
        "",
        "> **诚实方法学披露与科学对照结论**：",
        f"> 1. **Arm A 闭卷组**：{a_models} 家闭卷模型在历史 `bbaa115` 口径下命中 `{a_hist}/{a_total}`（在 v1.0 严格 AO3400A 编号脚序口径下为 `{a_strict}/{a_total}`），但对照真实原厂手册修订号（`SBVS338H`/`SBVS320D`/`Rev 3.1`/`S12-2336`）命中率为 **`{a_rev_hits}/{a_total}` (`{a_rev_pct}%`)**、可审计签核率为 **`{a_aud_pct}%`**，无法作为工程放行依据；旧闭卷归档未参测前沿 4 例，故诚实标为 `N/A`。",
        b_para,
        f"> 3. **Arm C / Arm D-Scripted & Live Agent**：本脚本中的 `Arm D-Scripted` 为离线固定工具会话回归（共 `{d_calls}` 次调用、覆盖 `{d_distinct}` 个工具，{d_eco_sentence}；验证全部 `{d_total}` 用例，其中 Case 10 为合成版式缺证防幻觉测试，非真实第三方 PDF）；3 板活体 ECO 重开实证归档于 `reports/showcase/`，真实多模型自主工具调用横评归档于 `reports/benchmark_live/`（{live_desc}）。",
        "",
    ]
    return "\n".join(lines)
