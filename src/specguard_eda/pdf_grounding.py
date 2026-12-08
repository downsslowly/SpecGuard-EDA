"""通用中英文 PDF 证据检索、防幻觉原句回查校验器与多厂商 MOSFET 自动抽取器。

核心理念（解决“不能只绑定单一厂商或单一芯片”的通用泛化问题）：
1. `search_pdf_evidence`：面向任意厂商、中英文双语原厂 PDF，按额定值/引脚/电气特性关键词定位高价值页码与原文表格片段；
2. `verify_grounded_spec_sheet`：确定性防幻觉门控——无论规格来自正则抽取还是大模型阅读任意 PDF，每一条参数都必须通过
   真实 PDF 页码校验、原句归一化子串命中校验、数值一致性校验以及“绝对最大值/极限参数不得冒充推荐工作条件”隔离校验；
3. `extract_mosfet_datasheet`：面向 AOS / Vishay / Diodes 等多家厂商及通用 MOSFET PDF 的直接结构化抽取器，
   抽取结果同样经过防幻觉门控校验。
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Optional

import pymupdf as fitz

from specguard_eda.models import (
    DeviceSpecSheet,
    EvidenceRef,
    SpecParameter,
    SpecValueType,
)

_NORM_TRANS = str.maketrans({
    "−": "-", "–": "-", "—": "-", "―": "-",
    "µ": "u", "μ": "u", "℃": "°C", "Ω": "ohm", "Ω": "ohm", "\uf057": "ohm",
    "≤": "<=", "≥": ">=", "±": "+/-", "\u00a0": " ",
})

_DEFAULT_KEYWORDS = (
    "absolute maximum", "recommended operating", "operating conditions", "electrical characteristics",
    "specifications", "pin configuration", "pin description", "pin functions", "ordering information",
    "maximum ratings", "dropout", "rds(on)", "vgs(th)", "drain-source", "gate-source",
    "极限参数", "绝对最大", "推荐工作", "工作条件", "电气特性", "引脚定义", "引脚功能", "订购信息", "压差", "导通电阻",
)

_ABS_MARKER_RE = re.compile(r"absolute\s+maximum|maximum\s+ratings|极限参数|绝对最大", re.I)
_REC_MARKER_RE = re.compile(r"recommended\s+operating|operating\s+conditions|推荐工作|建议工作", re.I)


def _norm_text(s: str) -> str:
    s = s.translate(_NORM_TRANS)
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s


def _norm_compact(s: str) -> str:
    return re.sub(r"[^a-z0-9.\u4e00-\u9fff+-]+", "", _norm_text(s))


def _num_tokens(val: float) -> list[str]:
    """生成同一数值在原厂手册中可能出现的等价书写形式（如 0.057 -> 57, 1.0 -> 1, 5.5 -> 5.5）。"""
    cands = {f"{val:g}", f"{abs(val):g}"}
    if val != 0 and abs(val) < 1:
        cands.add(f"{abs(val) * 1000:g}")  # 0.057 Ω <-> 57 mΩ, 0.238 V <-> 238 mV
    if abs(val) >= 1000:
        cands.add(f"{abs(val) / 1000:g}")
    if float(val).is_integer():
        cands.add(str(int(abs(val))))
    return sorted(cands, key=len, reverse=True)


def search_pdf_evidence(
    pdf_path: str | Path,
    query_terms: Optional[list[str]] = None,
    max_pages: int = 6,
    max_chars_per_page: int = 3200,
) -> dict[str, Any]:
    """在任意中英文原厂 PDF 中定位包含额定值、引脚定义与电气特性表的真实页码与原文片段。"""
    p = Path(pdf_path)
    if not p.is_file():
        return {"ok": False, "error": f"PDF 文件不存在: {p}"}

    terms = [t.strip().lower() for t in (query_terms or list(_DEFAULT_KEYWORDS)) if t.strip()]
    scored_pages: list[tuple[int, int, list[str], str]] = []
    with fitz.open(p) as doc:
        page_count = len(doc)
        for idx in range(page_count):
            raw = doc[idx].get_text("text", sort=True)
            low = _norm_text(raw)
            hits = [t for t in terms if t in low]
            score = len(hits)
            # 首页/次页通常含订货型号、版本与摘要，给予轻度加权
            if idx < 2:
                score += 1
            if score > 0:
                scored_pages.append((score, idx + 1, hits, raw))

    scored_pages.sort(key=lambda item: (-item[0], item[1]))
    top = sorted(scored_pages[:max_pages], key=lambda item: item[1])
    snippets = []
    for score, pnum, hits, raw in top:
        cleaned_lines = [" ".join(ln.split()) for ln in raw.splitlines() if ln.strip()]
        body = "\n".join(cleaned_lines)[:max_chars_per_page]
        snippets.append({
            "page": pnum,
            "matched_keywords": hits[:12],
            "score": score,
            "text": body,
        })

    return {
        "ok": True,
        "pdf_path": str(p.resolve()),
        "page_count": page_count,
        "returned_pages": [s["page"] for s in snippets],
        "pages": snippets,
    }


def verify_grounded_spec_sheet(
    pdf_path: str | Path,
    raw_sheet: DeviceSpecSheet | dict[str, Any],
) -> tuple[DeviceSpecSheet, list[dict[str, Any]]]:
    """确定性防幻觉门控：将任意来源的 `DeviceSpecSheet` 逐条与真实 PDF 原页文本比对核验。

    任何页码越界、原句未出现在对应页、数值未出现在原句中、或将“绝对最大值/极限参数”冒充
    为推荐工作参数（如 `vin_rec_max`）的条目，都会被确定性剔除并写入 `missing_fields`，
    确保后续签核引擎必然进入 `MANUAL_REVIEW` 而绝不放行幻觉参数。
    """
    p = Path(pdf_path)
    sheet = (
        raw_sheet.model_copy(deep=True)
        if isinstance(raw_sheet, DeviceSpecSheet)
        else DeviceSpecSheet.model_validate(raw_sheet)
    )
    sheet.datasheet_file = str(p)
    rejected_claims: list[dict[str, Any]] = []

    if not p.is_file():
        for k in list(sheet.params.keys()):
            rejected_claims.append({"param": k, "reason": f"PDF 文件不存在: {p}"})
            sheet.params.pop(k, None)
            if k not in sheet.missing_fields:
                sheet.missing_fields.append(k)
        if "datasheet_file" not in sheet.missing_fields:
            sheet.missing_fields.append("datasheet_file")
        return sheet, rejected_claims

    with fitz.open(p) as doc:
        page_texts = [doc[i].get_text("text", sort=True) for i in range(len(doc))]

    norm_pages = [_norm_text(t) for t in page_texts]
    compact_pages = [_norm_compact(t) for t in page_texts]
    n_pages = len(page_texts)

    for key in list(sheet.params.keys()):
        param = sheet.params[key]
        ev = param.evidence
        fail_reason: Optional[str] = None

        if ev.page < 1 or ev.page > n_pages:
            fail_reason = f"引文页码 P.{ev.page} 超出 PDF 实际页数（1..{n_pages}）"
        elif not ev.quote.strip():
            fail_reason = "引文 quote 为空，无法溯源"
        else:
            page_norm = norm_pages[ev.page - 1]
            page_compact = compact_pages[ev.page - 1]
            quote_norm = _norm_text(ev.quote)
            quote_compact = _norm_compact(ev.quote)

            # 1. 原句必须在目标页中真实出现（允许跨行/空格差异）
            if quote_norm not in page_norm and (len(quote_compact) < 6 or quote_compact not in page_compact):
                fail_reason = f"引文原句在 PDF 第 {ev.page} 页未找到真实匹配"
            else:
                # 2. 声明数值必须在已核验的原句中出现（分类/封装计数元数据如 channel/pinout/package_pin_count 除外）
                if key not in ("channel", "pinout", "package_pin_count"):
                    nums = [v for v in (param.value, param.min_value, param.max_value) if v is not None]
                    for v in nums:
                        if not math.isfinite(v):
                            fail_reason = f"声明数值非有限实数: {v}"
                            break
                        toks = _num_tokens(v)
                        if not any(tok in quote_norm for tok in toks):
                            fail_reason = f"声明数值 {v:g} 未出现在已核验的 PDF 原句中"
                            break

                # 3. 严禁把“绝对最大值/极限参数”引文冒充推荐工作条件参数
                if fail_reason is None and key in ("vin_rec_max", "vin_rec_min", "iout_max", "tj_min", "tj_max"):
                    loc = f"{ev.section} {ev.table_or_clause or ''} {ev.quote}"
                    if _ABS_MARKER_RE.search(loc) and not _REC_MARKER_RE.search(ev.section):
                        fail_reason = f"参数 {key} 引文来自绝对最大值/极限参数区，禁止充当推荐工作边界"

        if fail_reason is not None:
            rejected_claims.append({"param": key, "page": ev.page, "reason": fail_reason})
            sheet.params.pop(key, None)
            if key not in sheet.missing_fields:
                sheet.missing_fields.append(key)

    return sheet, rejected_claims


# ---------------------------------------------------------------------------
# 多厂商功率 MOSFET 原厂 PDF 自动抽取器（AOS / Vishay / Diodes / 通用英文与中文手册）
# ---------------------------------------------------------------------------

def _detect_mosfet_revision_and_maker(front_text: str, meta: dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    maker = None
    low = front_text.lower()
    if "alpha & omega" in low or "aosmd" in low or "ao34" in low:
        maker = "Alpha & Omega Semiconductor"
    elif "vishay" in low:
        maker = "Vishay Siliconix"
    elif "diodes incorporated" in low or "www.diodes.com" in low:
        maker = "Diodes Incorporated"
    elif "infineon" in low:
        maker = "Infineon"
    elif "onsemi" in low or "on semiconductor" in low:
        maker = "onsemi"
    elif "cj" in low or "jscj" in low or "长电" in front_text or "长晶" in front_text:
        maker = "JSCJ"

    rev_patterns = [
        r"\bDS\d{4,6}\s*Rev\.?\s*[\dA-Z.-]+(?:\s*-\s*\d+)?",
        r"\bS\d{2}-\d{4}-Rev\.?\s*[A-Z0-9]+",
        r"\bRev(?:ision)?\.?\s*[A-Z0-9]+(?:\.\d+)*\b",
        r"\bDocument\s+Number:\s*\d+",
    ]
    rev = None
    for pat in rev_patterns:
        m = re.search(pat, front_text, re.I)
        if m:
            rev = " ".join(m.group(0).split())
            break
    if not rev:
        # 退而采用手册首页文档号/日期标识
        m_dt = re.search(r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4}\b", front_text, re.I)
        if m_dt:
            rev = m_dt.group(0)
        elif meta.get("creationDate"):
            rev = str(meta["creationDate"])[:14]
    return rev, maker


def extract_mosfet_datasheet(
    pdf_path: str | Path,
    part_number: str,
) -> DeviceSpecSheet:
    """从真实原厂 MOSFET PDF 手册（AOS / Vishay / Diodes / 通用）抽取带页码与原句核验的规格表。"""
    p = Path(pdf_path)
    part = part_number.strip().upper()
    sheet = DeviceSpecSheet(part_number=part, category="MOSFET", datasheet_file=str(p))

    if not p.is_file():
        sheet.missing_fields = [
            "datasheet_file", "part_number", "package", "pinout",
            "channel", "vds_max", "vgs_max", "id_max", "vgs_th_max", "rds_on_max", "pd_max",
        ]
        return sheet

    with fitz.open(p) as doc:
        pages = [doc[i].get_text("text", sort=True) for i in range(len(doc))]
        meta = doc.metadata or {}

    front = "\n".join(pages[:2])
    sheet.doc_revision, sheet.manufacturer = _detect_mosfet_revision_and_maker(front, meta)

    # 检测基础型号是否在手册内出现（例如 AO3400A / Si2302CDS / DMG2302U）
    base_part = re.split(r"[-/]", part)[0]
    if base_part.lower() not in _norm_text("\n".join(pages)):
        sheet.missing_fields.append("part_number")

    # 沟道极性（N-Channel / P-Channel）
    channel_val: Optional[str] = None
    for idx, txt in enumerate(pages[:2], 1):
        m_ch = re.search(r"\b(N|P)[-\s]?Channel\b|(N|P)\s*沟道", txt, re.I)
        if m_ch:
            channel_val = (m_ch.group(1) or m_ch.group(2)).upper()
            ev = EvidenceRef(
                part_number=part,
                datasheet_file=str(p),
                doc_revision=sheet.doc_revision,
                section="General Description / Features",
                page=idx,
                quote=" ".join(m_ch.group(0).split()),
            )
            sheet.params["channel"] = SpecParameter(
                name="channel",
                value=1.0 if channel_val == "N" else -1.0,
                unit="channel",
                value_type=SpecValueType.NOMINAL,
                condition=f"{channel_val}-Channel MOSFET",
                evidence=ev,
            )
            break

    # 封装与 SOT-23-3 标准 G-S-D 引脚识别（仅当 PDF 明确标示 SOT-23/SOT23 与 G/S/D 时）
    for idx, txt in enumerate(pages[:2], 1):
        m_pkg = re.search(r"\bSOT[-\s]?23(?:-\s*3)?\b", txt, re.I)
        if m_pkg:
            sheet.package = "SOT-23-3"
            ev_pkg = EvidenceRef(
                part_number=part,
                datasheet_file=str(p),
                doc_revision=sheet.doc_revision,
                section="Package / Pin Configuration",
                page=idx,
                quote=" ".join(m_pkg.group(0).split()),
            )
            sheet.params["package_pin_count"] = SpecParameter(
                name="package_pin_count",
                value=3.0,
                unit="pins",
                value_type=SpecValueType.NOMINAL,
                evidence=ev_pkg,
            )
            # 确认 G / S / D 引脚符号均存在于引脚图页
            if all(re.search(rf"\b{sym}\b", txt) for sym in ("G", "S", "D")):
                sheet.pinout = {"1": "G", "2": "S", "3": "D"}
                sheet.params["pinout"] = SpecParameter(
                    name="pinout",
                    value=3.0,
                    unit="pins",
                    value_type=SpecValueType.NOMINAL,
                    condition="1=G, 2=S, 3=D (SOT-23 Top View)",
                    evidence=ev_pkg,
                )
            break

    # 逐页扫描绝对最大额定值与静态电气特性行
    for idx, txt in enumerate(pages[:4], 1):
        lines = [" ".join(ln.split()) for ln in txt.splitlines() if ln.strip()]
        in_abs = False
        in_elec = False
        for i, ln in enumerate(lines):
            low = _norm_text(ln)
            if _ABS_MARKER_RE.search(low):
                in_abs = True
                in_elec = False
            elif re.search(r"electrical\s+characteristics|specifications\s*\(|电气特性", low):
                in_elec = True
                in_abs = False

            # 1) VDS / VDSS / BVDSS（最大漏源耐压）
            if "vds_max" not in sheet.params:
                m_vds = re.search(
                    r"(?:drain-source\s+(?:breakdown\s+)?voltage|bv_?dss|v_?dss|v_?ds)\b[^0-9\n]{0,40}(\d+(?:\.\d+)?)\b",
                    low,
                )
                if m_vds and ("vds" in low or "bvdss" in low or "drain-source" in low):
                    val = float(m_vds.group(1))
                    if 5.0 <= val <= 1200.0:
                        sec = "Absolute Maximum Ratings" if in_abs else "Electrical Characteristics"
                        sheet.params["vds_max"] = SpecParameter(
                            name="vds_max",
                            value=val,
                            max_value=val,
                            unit="V",
                            value_type=SpecValueType.GUARANTEED_MAX,
                            evidence=EvidenceRef(
                                part_number=part, datasheet_file=str(p), doc_revision=sheet.doc_revision,
                                section=sec, page=idx, quote=ln,
                            ),
                        )

            # 2) VGS / VGSS（栅源最大耐压，如 ±12V 或 ±8V）
            if "vgs_max" not in sheet.params and ("gate-source voltage" in low or "vgss" in low or ("vgs" in low and "+/-" in low)):
                m_vgs = re.search(r"\+/-\s*(\d+(?:\.\d+)?)", low)
                if m_vgs:
                    val = float(m_vgs.group(1))
                    if 4.0 <= val <= 40.0:
                        sheet.params["vgs_max"] = SpecParameter(
                            name="vgs_max",
                            value=val,
                            max_value=val,
                            unit="V",
                            value_type=SpecValueType.GUARANTEED_MAX,
                            condition=f"±{val:g} V",
                            evidence=EvidenceRef(
                                part_number=part, datasheet_file=str(p), doc_revision=sheet.doc_revision,
                                section="Absolute Maximum Ratings", page=idx, quote=ln,
                            ),
                        )

            # 3) ID（连续漏极电流，优先取 TA=25°C 稳态值，支持两行跨行表项如 Vishay / Diodes，不取脉冲电流 IDM）
            prev_ln = lines[i - 1] if i > 0 else ""
            next_ln = lines[i + 1] if i + 1 < len(lines) else ""
            win_prev_low = _norm_text(prev_ln + " " + ln)
            win_next_low = _norm_text(ln + " " + next_ln)

            if "id_max" not in sheet.params and "pulsed" not in low and "idm" not in low:
                cand_quote = None
                cand_low = None
                if ("continuous drain" in low and "25" in low) or ("ta=25" in low.replace(" ", "") and "id" in low and "pd" not in low):
                    cand_quote, cand_low = ln, low
                elif "continuous drain" in low and "25" in _norm_text(prev_ln) and "pulsed" not in _norm_text(prev_ln):
                    cand_quote, cand_low = f"{prev_ln} {ln}", win_prev_low
                elif "continuous drain" in low and "25" in _norm_text(next_ln) and "pulsed" not in _norm_text(next_ln):
                    cand_quote, cand_low = f"{ln} {next_ln}", win_next_low

                if cand_low is not None:
                    cleaned_for_id = re.sub(r"(?:ta|tj)\s*=\s*\+?\d+\s*°?c", "", cand_low)
                    cleaned_for_id = re.sub(r"note\s*\d+", "", cleaned_for_id)
                    nums = [float(x) for x in re.findall(r"(?<![a-z0-9.])(\d+(?:\.\d+)?)(?![a-z0-9.])", cleaned_for_id)]
                    amps = [x for x in nums if 0.2 <= x <= 100.0 and x not in (25.0, 70.0, 150.0)]
                    if amps:
                        val = min(amps)
                        sheet.params["id_max"] = SpecParameter(
                            name="id_max",
                            value=val,
                            max_value=val,
                            unit="A",
                            value_type=SpecValueType.GUARANTEED_MAX,
                            condition="TA = 25°C continuous steady state",
                            evidence=EvidenceRef(
                                part_number=part, datasheet_file=str(p), doc_revision=sheet.doc_revision,
                                section="Absolute Maximum Ratings", page=idx, quote=cand_quote,
                            ),
                        )

            # 4) PD（稳态耗散功率，优先 TA=25°C，支持两行跨行表项）
            if "pd_max" not in sheet.params and ("power dissipation" in low or ("pd" in low and "25" in low and "w" in low)):
                cand_quote, cand_low = ln, low
                if "power dissipation" in low and not re.search(r"\d+\.\d+", low) and re.search(r"\d+\.\d+", prev_ln):
                    cand_quote, cand_low = f"{prev_ln} {ln}", win_prev_low
                cleaned_for_pd = re.sub(r"(?:ta|tj)\s*=\s*\+?\d+\s*°?c", "", cand_low)
                cleaned_for_pd = re.sub(r"note\s*\d+", "", cleaned_for_pd)
                nums = [float(x) for x in re.findall(r"(?<![a-z0-9.])(\d+(?:\.\d+)?)(?![a-z0-9.])", cleaned_for_pd)]
                watts = [x for x in nums if 0.1 <= x <= 20.0]
                if watts:
                    val = min(watts)
                    sheet.params["pd_max"] = SpecParameter(
                        name="pd_max",
                        value=val,
                        max_value=val,
                        unit="W",
                        value_type=SpecValueType.GUARANTEED_MAX,
                        condition="TA = 25°C steady state",
                        evidence=EvidenceRef(
                            part_number=part, datasheet_file=str(p), doc_revision=sheet.doc_revision,
                            section="Absolute Maximum Ratings", page=idx, quote=cand_quote,
                        ),
                    )

            # 5) VGS(th) 保证上限（确保板上最低栅极驱动电压足以充分导通）
            if "vgs_th_max" not in sheet.params and ("threshold voltage" in low or "vgs(th)" in low):
                cleaned_vth = re.sub(r"id\s*=\s*\d+\s*[um]?a", "", low)
                nums = [float(x) for x in re.findall(r"(?<![a-z0-9.])(\d+\.\d+)(?![a-z0-9.])", cleaned_vth)]
                vths = [x for x in nums if 0.2 <= x <= 6.0]
                if len(vths) >= 2:
                    val = max(vths)
                    sheet.params["vgs_th_max"] = SpecParameter(
                        name="vgs_th_max",
                        value=val,
                        max_value=val,
                        unit="V",
                        value_type=SpecValueType.GUARANTEED_MAX,
                        condition="VDS = VGS",
                        evidence=EvidenceRef(
                            part_number=part, datasheet_file=str(p), doc_revision=sheet.doc_revision,
                            section="Electrical Characteristics", page=idx, quote=ln,
                        ),
                    )

            # 6) RDS(on) max @ VGS=4.5V（支持阻值行在 RDS(ON) 上一行或下一行的版式）
            if "rds_on_max" not in sheet.params and "vgs" in low and "4.5" in low:
                if not any(bad in low for bad in ("qg", "charge", "delay", "rise", "fall", "id(on)", "on state", "on-state", "transconductance")):
                    after_cond = re.sub(r"vgs\s*=\s*4\.5\s*v", "", low)
                    after_cond = re.sub(r"id\s*=\s*\d+(?:\.\d+)?\s*a", "", after_cond)
                    nums = [float(x) for x in re.findall(r"(?<![a-z0-9.])(\d+(?:\.\d+)?)(?![a-z0-9.])", after_cond)]
                    ohms = [x for x in nums if 0.005 <= x < 1.0]
                    mohms = [x for x in nums if 5.0 <= x <= 1000.0]
                    ctx_rds = any(
                        "rds" in _norm_text(x) or "resistance" in _norm_text(x) or "mohm" in _norm_text(x) or "mw" in _norm_text(x)
                        for x in (prev_ln, ln, next_ln)
                    )
                    val_mohm: Optional[float] = None
                    if ohms:
                        val_mohm = round(max(ohms) * 1000.0, 3)
                    elif mohms and ctx_rds:
                        val_mohm = max(mohms)
                    if val_mohm is not None:
                        sheet.params["rds_on_max"] = SpecParameter(
                            name="rds_on_max",
                            value=val_mohm,
                            max_value=val_mohm,
                            unit="mOhm",
                            value_type=SpecValueType.GUARANTEED_MAX,
                            condition="VGS = 4.5V",
                            evidence=EvidenceRef(
                                part_number=part, datasheet_file=str(p), doc_revision=sheet.doc_revision,
                                section="Electrical Characteristics", page=idx, quote=ln,
                            ),
                        )

    # 若第 1 页 Product Summary 含明确 ID（如 AO3400A "ID (at VGS=10V) 5.7A"）或 PD 作为兜底，同样仅取原文验证通过项
    required = ("channel", "vds_max", "vgs_max", "id_max", "vgs_th_max", "rds_on_max", "pd_max")
    verified_sheet, _ = verify_grounded_spec_sheet(p, sheet)
    for req in required:
        if req not in verified_sheet.params and req not in verified_sheet.missing_fields:
            verified_sheet.missing_fields.append(req)
    if not verified_sheet.package and "package" not in verified_sheet.missing_fields:
        verified_sheet.missing_fields.append("package")
    if not verified_sheet.pinout and "pinout" not in verified_sheet.missing_fields:
        verified_sheet.missing_fields.append("pinout")
    return verified_sheet
