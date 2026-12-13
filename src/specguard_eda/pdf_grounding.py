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
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

import pymupdf as fitz

from specguard_eda.datasheet_evidence import _CURRENT_EXCLUSIONS, base_unit, quantity_in
from specguard_eda.models import (
    DeviceSpecSheet,
    EvidenceRef,
    MosfetAmbientRating,
    RdsOnTemperatureLimit,
    RdsOnTier,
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


def _norm_text_case(s: str) -> str:
    s = s.translate(_NORM_TRANS)
    return re.sub(r"\s+", " ", s).strip()


def _norm_compact_with_map(text_case: str) -> tuple[str, list[int]]:
    """Compact text for space-tolerant PDF matching while preserving exact index mapping back to text_case."""
    chars: list[str] = []
    idx_map: list[int] = []
    for i, ch in enumerate(text_case):
        if ("A" <= ch <= "Z" or "a" <= ch <= "z" or "0" <= ch <= "9"
                or ch in ".+-" or "\u4e00" <= ch <= "\u9fff"):
            chars.append(ch)
            idx_map.append(i)
    return "".join(chars), idx_map


def _norm_compact(s: str) -> str:
    return re.sub(r"[^a-z0-9.\u4e00-\u9fff+-]+", "", _norm_text(s))


def _verify_match_boundaries(haystack_case: str, start: int, end: int, target_unit: str) -> bool:
    """Validate match span in space-preserved page text against left/right token, sign, and unit truncation."""
    if start >= end:
        return False
    first, last = haystack_case[start], haystack_case[end - 1]
    if first.isascii() and (first.isalnum() or first == "."):
        if start > 0:
            prev_ch = haystack_case[start - 1]
            if prev_ch.isascii() and (prev_ch.isalnum() or prev_ch == "."):
                return False
    if last.isascii() and (last.isalnum() or last == "."):
        if end < len(haystack_case):
            next_ch = haystack_case[end]
            if next_ch.isascii() and (next_ch.isalnum() or next_ch == "."):
                return False
    # Prevent unary-minus sign truncation (e.g. quoting "3 A" from "-3 A"), while allowing range hyphens ("1.8-5.5V").
    if first.isdigit() and start > 0:
        prev = haystack_case[:start].rstrip()
        if prev.endswith("-") and (len(prev) == 1 or not prev[-2].isdigit()):
            return False
    # Prevent right-side unit truncation (e.g. quoting "IOUT 0 500" before " mA CIN..." to claim 500 A).
    if last.isdigit() and target_unit and base_unit(target_unit) is not None:
        after = haystack_case[end:]
        um = re.match(rf"\s*({_QUOTE_UNIT_RE})(?![A-Za-z/])", after)
        if um:
            cu = _canonical_quote_unit(um.group(1))
            if base_unit(cu) is not None:
                factor = quantity_in(1.0, cu, target_unit)
                if factor is None or not math.isclose(factor, 1.0, rel_tol=1e-6, abs_tol=1e-9):
                    return False
    return True


def _quote_matches_page(
    quote_case: str,
    quote_compact: str,
    page_case: str,
    page_compact: str,
    page_map: list[int],
    target_unit: str,
) -> Optional[str]:
    """Match quote in page text and return the verbatim matched PDF substring (never caller-mangled text)."""
    if not quote_case:
        return None
    literal_hits = list(re.finditer(re.escape(quote_case), page_case, re.I))
    if literal_hits:
        for m in literal_hits:
            if _verify_match_boundaries(page_case, m.start(), m.end(), target_unit):
                return page_case[m.start():m.end()]
        return None
    if len(quote_compact) < 6:
        return None
    for m in re.finditer(re.escape(quote_compact), page_compact, re.I):
        orig_start = page_map[m.start()]
        orig_end = page_map[m.end() - 1] + 1
        if _verify_match_boundaries(page_case, orig_start, orig_end, target_unit):
            return page_case[orig_start:orig_end]
    return None


# Strict case-sensitive SI units: prevents lowercase English words like "a" ("with a standard")
# from ever matching Amperes ("A").
_QUOTE_UNIT_RE = (
    r"°\s*C\s*/\s*W|℃\s*/\s*W|°\s*C|℃|"
    r"(?:m|u|μ|µ|n|p|k|M|G)(?:[Oo]hm|OHM|Ω|Ω|Hz|HZ|V|A|W|F)|"
    r"(?:[Oo]hm|OHM|Ω|Ω|Hz|HZ|V|A|W|F)|%"
)
_QUOTE_QTY_RE = re.compile(
    rf"(?<![0-9A-Za-z.])([+-]?(?:\d+(?:\.\d+)?|\.\d+))(?![0-9.])"
    rf"(?:(?:\s*({_QUOTE_UNIT_RE})(?![A-Za-z/]))|(?![A-Za-z]))"
)
_TRAILING_LOCAL_UNIT_RE = re.compile(
    rf"^(?:[\s,~～/≤≥<>=\-–—+±]+|(?:to|\b\d+(?:\.\d+)?\b))*({_QUOTE_UNIT_RE})(?![A-Za-z/])"
)
_PRECEDING_LOCAL_UNIT_RE = re.compile(
    rf"\(\s*({_QUOTE_UNIT_RE})\s*\)(?:[\s,~～/≤≥<>=\-–—+±]+|\b\d+(?:\.\d+)?\b)*$"
)
_IOUT_SEMANTIC_FORBIDDEN_RE = re.compile(
    r"\b(?:i_?cl|i_?lim|i_?sc|esd|hbm|cdm|electrostatic|dropout|v_?do|quiescent|ground\s+pin\s+current|ignd|ishdn)\b",
    re.I,
)


def _canonical_quote_unit(raw: str) -> str:
    """Preserve SI prefix case (m vs M) while normalizing symbols like Ω/µ/°C."""
    u = raw.strip().replace(" ", "").replace("℃", "°C").replace("Ω", "Ω").replace("μ", "u").replace("µ", "u")
    low = u.lower()
    if low == "°c/w":
        return "°C/W"
    if low == "°c":
        return "°C"
    if low == "%":
        return "%"
    for suffix_low, suffix_canon in (("ohm", "Ω"), ("ω", "Ω"), ("hz", "Hz"), ("v", "V"), ("a", "A"), ("w", "W"), ("f", "F")):
        if low.endswith(suffix_low):
            prefix = u[: len(u) - len(suffix_low)]
            if prefix in ("", "m", "u", "n", "p", "k", "M", "G"):
                return prefix + suffix_canon
            if prefix in ("K",):
                return "k" + suffix_canon
    return u


def _quote_supports_value(
    quote: str,
    target_val: float,
    target_unit: str,
    *,
    require_explicit_unit: bool = False,
) -> bool:
    """Strictly verify target_val appears in quote with numeric boundaries and local SI physical unit binding."""
    raw = re.sub(r"\s+", " ", quote.translate(_NORM_TRANS)).strip()
    target_dim = base_unit(target_unit) if target_unit else None

    for m in _QUOTE_QTY_RE.finditer(raw):
        num_str = m.group(1)
        start = m.start(1)
        end = m.end(1)
        is_pm = False
        # Handle "+/- 12" or "+/-12" where "-" sits immediately before digits.
        prefix_ctx = raw[max(0, start - 4):start + 1]
        if "+/-" in prefix_ctx:
            is_pm = True
            if num_str.startswith(("-", "+")):
                num_str = num_str[1:]
        elif num_str.startswith("-") and start > 0 and raw[start - 1].isdigit():
            # Range hyphen like "1.8-5.5V": the second number is +5.5, not -5.5.
            num_str = num_str[1:]
        try:
            num = float(num_str)
        except ValueError:
            continue

        unit_raw = m.group(2)
        candidates = (abs(num), -abs(num)) if is_pm else (num,)
        if unit_raw:
            cu = _canonical_quote_unit(unit_raw)
            if target_dim is not None:
                if base_unit(cu) != target_dim:
                    continue
                for cand in candidates:
                    conv = quantity_in(cand, cu, target_unit)
                    if conv is not None and math.isclose(conv, target_val, rel_tol=1e-6, abs_tol=1e-9):
                        return True
            else:
                if any(math.isclose(cand, target_val, rel_tol=1e-6, abs_tol=1e-9) for cand in candidates):
                    return True
        else:
            # Bare number with no immediately attached unit:
            # ONLY bind to a local tabular/range unit (no prose words between the number and the unit,
            # or an immediately preceding parenthesized column unit like "(V) 20").
            # NEVER borrow a unit across sentences/paragraphs or match lowercase English articles like "a".
            local_units: list[str] = []
            if target_dim is not None:
                m_trail = _TRAILING_LOCAL_UNIT_RE.match(raw[end:])
                if m_trail:
                    cu = _canonical_quote_unit(m_trail.group(1))
                    if base_unit(cu) == target_dim:
                        local_units.append(cu)
                m_prev = _PRECEDING_LOCAL_UNIT_RE.search(raw[:start])
                if m_prev:
                    cu = _canonical_quote_unit(m_prev.group(1))
                    if base_unit(cu) == target_dim and cu not in local_units:
                        local_units.append(cu)

            if target_dim is not None and local_units:
                for lu in local_units:
                    for cand in candidates:
                        conv = quantity_in(cand, lu, target_unit)
                        if conv is not None and math.isclose(conv, target_val, rel_tol=1e-6, abs_tol=1e-9):
                            return True
            elif target_dim is None or not require_explicit_unit:
                if any(math.isclose(cand, target_val, rel_tol=1e-6, abs_tol=1e-9) for cand in candidates):
                    return True
    return False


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
            if hits and idx < 2:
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
        "no_matches": not snippets,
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
        if sheet.category.upper() == "MOSFET":
            sheet.rds_on_tiers.clear()
            sheet.ambient_ratings.clear()
            sheet.pinout.clear()
            if "part_number" not in sheet.missing_fields:
                sheet.missing_fields.append("part_number")
        return sheet, rejected_claims

    pin_proof = None
    with fitz.open(p) as doc:
        page_texts = [doc[i].get_text("text", sort=True) for i in range(len(doc))]
        if sheet.category.upper() == "MOSFET":
            part = _norm_text(sheet.part_number)
            if not part or not any(re.search(rf"(?<![\w/-]){re.escape(part)}(?![\w/-])", _norm_text(t)) for t in page_texts):
                if "part_number" not in sheet.missing_fields:
                    sheet.missing_fields.append("part_number")
            pin_proof, printed_tiers, printed_ratings, hot_unparsed = _mosfet_table_evidence(doc, page_texts, sheet)
            if hot_unparsed and "rds_on_hot_unparsed" not in sheet.missing_fields:
                sheet.missing_fields.append("rds_on_hot_unparsed")
            if "ambient_ratings" not in sheet.model_fields_set:
                # Older registered sheets can recover missing temperature rows from the supplied PDF.
                sheet.ambient_ratings = printed_ratings
            for rating in sheet.ambient_ratings[:]:
                if rating not in printed_ratings:
                    rejected_claims.append({"param": rating.param_key, "page": rating.page,
                                            "reason": "环境温度、稳态列或额定值与手册不符"})
                    sheet.ambient_ratings.remove(rating)
            for tier in sheet.rds_on_tiers[:]:
                if tier not in printed_tiers:
                    rejected_claims.append({"param": "rds_on_tiers", "page": tier.page,
                                            "reason": "测试栅压、Max 栏或原文与手册不符"})
                    sheet.rds_on_tiers.remove(tier)
            if not sheet.rds_on_tiers and "rds_on_tiers" not in sheet.missing_fields:
                sheet.missing_fields.append("rds_on_tiers")
            param = sheet.params.get("pinout")
            if not (pin_proof and param and (sheet.pinout, param.evidence) == pin_proof):
                if sheet.pinout or param:
                    rejected_claims.append({"param": "pinout", "reason": "缺少与脚号逐一对应的手册引文"})
                sheet.pinout.clear()
                sheet.params.pop("pinout", None)
                if "pinout" not in sheet.missing_fields:
                    sheet.missing_fields.append("pinout")

    norm_pages = [_norm_text_case(t) for t in page_texts]
    compact_maps = [_norm_compact_with_map(p_case) for p_case in norm_pages]
    n_pages = len(page_texts)

    for key in list(sheet.params.keys()):
        param = sheet.params[key]
        ev = param.evidence
        fail_reason: Optional[str] = None
        if key == "pinout" and pin_proof:
            # A drawing is two-dimensional. Its numbered labels were checked above in PDF coordinates.
            continue

        if ev.page < 1 or ev.page > n_pages:
            fail_reason = f"引文页码 P.{ev.page} 超出 PDF 实际页数（1..{n_pages}）"
        elif not ev.quote.strip():
            fail_reason = "引文 quote 为空，无法溯源"
        else:
            page_norm = norm_pages[ev.page - 1]
            page_compact, page_map = compact_maps[ev.page - 1]
            quote_norm = _norm_text_case(ev.quote)
            quote_compact, _ = _norm_compact_with_map(quote_norm)

            verified_mos_rds = (
                sheet.category.upper() == "MOSFET"
                and key == "rds_on_max"
                and any(
                    t.page == ev.page
                    and t.quote == ev.quote
                    and param.value is not None
                    and math.isclose(t.rds_on_max_mohm, param.value, rel_tol=1e-6, abs_tol=1e-9)
                    for t in sheet.rds_on_tiers
                )
            )
            # 1. 原句必须在目标页中真实出现；后续数值与物理单位必须基于 PDF 实际匹配片段解析，严禁受调用方拆分单位空格欺骗（如 "500 m A"）
            unit_check = (
                "" if (key in ("channel", "pinout", "package_pin_count") or verified_mos_rds)
                else (param.unit or "")
            )
            matched_pdf_span = _quote_matches_page(quote_norm, quote_compact, page_norm, page_compact, page_map, unit_check)
            if matched_pdf_span is None:
                fail_reason = f"引文原句在 PDF 第 {ev.page} 页未找到真实匹配"
            else:
                # 2. 声明数值必须在 PDF 实际匹配片段中以一致量级与物理单位出现（分类/封装计数元数据及已表格核验的 MOSFET rds_on_max 除外）
                if key not in ("channel", "pinout", "package_pin_count") and not verified_mos_rds:
                    require_unit = not (
                        sheet.category.upper() == "MOSFET"
                        and key in ("vds_max", "vgs_max", "vgs_th_max", "id_max", "pd_max", "rds_on_max")
                    )
                    nums = [v for v in (param.value, param.min_value, param.max_value) if v is not None]
                    for v in nums:
                        if not math.isfinite(v):
                            fail_reason = f"声明数值非有限实数: {v}"
                            break
                        if not _quote_supports_value(matched_pdf_span, v, param.unit, require_explicit_unit=require_unit):
                            fail_reason = f"声明数值 {v:g} {param.unit or ''} 未在已核验的 PDF 原句中以一致量级与单位出现".strip()
                            break

                # 3. 严禁把“绝对最大值/极限参数”引文冒充推荐工作条件参数
                if fail_reason is None and key in ("vin_rec_max", "vin_rec_min", "iout_max", "tj_min", "tj_max"):
                    loc = f"{ev.section} {ev.table_or_clause or ''} {matched_pdf_span}"
                    if _ABS_MARKER_RE.search(loc) and not _REC_MARKER_RE.search(ev.section):
                        fail_reason = f"参数 {key} 引文来自绝对最大值/极限参数区，禁止充当推荐工作边界"

                # 4. 关键参数语义隔离：iout_max 严禁引用限流保护 (ICL/ILIM/current limit)、ESD (HBM/CDM) 或峰值/脉冲/典型值原句
                if fail_reason is None and key == "iout_max":
                    sem_loc = f"{ev.section} {ev.table_or_clause or ''} {matched_pdf_span} {param.condition or ''}"
                    if _CURRENT_EXCLUSIONS.search(sem_loc) or _IOUT_SEMANTIC_FORBIDDEN_RE.search(sem_loc):
                        fail_reason = "参数 iout_max 引文属于限流保护/ESD/瞬态/非持续负载语义，禁止冒充持续输出电流能力"

        if fail_reason is not None:
            rejected_claims.append({"param": key, "page": ev.page, "reason": fail_reason})
            sheet.params.pop(key, None)
            if key not in sheet.missing_fields:
                sheet.missing_fields.append(key)

    return sheet, rejected_claims


# ---------------------------------------------------------------------------
# 多厂商功率 MOSFET 原厂 PDF 自动抽取器（AOS / Vishay / Diodes / 通用英文与中文手册）
# ---------------------------------------------------------------------------

_PIN_FUNCTION = r"(?:Gate|Source|Drain|G|S|D)"
_PIN_PAIR = re.compile(rf"\b(?:Pin\s*)?([123])\s*(?:[=:–-]\s*|\s+)({_PIN_FUNCTION})\b", re.I)
_PIN_PAIR_REVERSED = re.compile(rf"\b({_PIN_FUNCTION})\s*(?:[=:–-]\s*|\s+)(?:Pin\s*)?([123])\b", re.I)
_VGS = re.compile(r"\bVGS\s*=\s*(\d+(?:\.\d+)?)\s*V\b", re.I)
_PACKAGE_MARKER = re.compile(
    r"\b(?:(?:(?:SuperSOT|SOT|SC)[- ]?\d+|TO-?\d+|TO (?:92|220|252|263))(?:[-/]\d+)?[A-Z]*|"
    r"(?:SuperSOT|S[SO]OP|TSSOP|MSOP|SOIC|SO|[UTW]?DFN|[TVW]?QFN|QFP|DIP|BGA|DPAK|D2PAK)"
    r"(?:[- ]?\d+(?:-\d+)?)?)\b", re.I)
_SOT23 = re.compile(r"SOT[- ]?23(?:-3)?", re.I)


def _numbered_mosfet_pins(page, text):
    """Read numbered rows or adjacent stacked labels in a package drawing. Reject conflicts."""
    groups = []
    pairs = None
    for raw in text.splitlines():
        line = raw.strip()
        packages = list(_PACKAGE_MARKER.finditer(line))
        if packages:
            pairs = None
            if len(packages) == 1 and _SOT23.fullmatch(packages[0][0]):
                pairs = []
                groups.append(pairs)
                line = line[packages[0].end():].lstrip(" :;,")
        if pairs is None:
            continue
        if _ABS_MARKER_RE.search(line) or re.search(r"electrical characteristics|ordering information", line, re.I):
            pairs = None
            continue
        for pattern in (_PIN_PAIR, _PIN_PAIR_REVERSED):
            matches = list(pattern.finditer(line))
            if matches and not pattern.sub("", line).strip(" \t,;/|"):
                for m in matches:
                    number, name = m.groups() if pattern is _PIN_PAIR else m.groups()[::-1]
                    pairs.append((number, name[0].upper(), m.group()))
                break
        else:
            # Wrap only within a pin legend, not through unrelated paragraphs or figures.
            if line and not packages and not re.fullmatch(
                    r"(?:top|bottom) view|pin (?:configuration|assignment|description|functions?)|"
                    r"(?:[GSD]\s*)+|pin\s+(?:name|function)", line, re.I):
                pairs = None

    # Vishay prints a number and a function directly above/below each other on the top view.
    packages = [fitz.Rect(w[:4]) for w in page.get_text("words") if _SOT23.fullmatch(w[4])]
    views = page.search_for("Top View") + page.search_for("Bottom View")
    for view in views:
        aligned = [p for p in packages if p.y1 < view.y0
                   and abs((p.x0 + p.x1 - view.x0 - view.x1) / 2) <= max(p.width, view.width)
                   and view.y0 - p.y1 <= 20 * max(p.height, view.height)]
        if len(aligned) != 1:
            continue
        package = aligned[0]
        half_width = (view.y0 - package.y1) * 0.75
        center = (view.x0 + view.x1) / 2
        region = fitz.Rect(center - half_width, package.y1, center + half_width, view.y0)
        if _PACKAGE_MARKER.search(page.get_text("text", clip=region)):
            continue
        pairs = []
        groups.append(pairs)
        labels = page.get_text("words", clip=region)
        for x0, y0, x1, y1, number, *_ in labels:
            if number not in {"1", "2", "3"}:
                continue
            for sx0, sy0, sx1, sy1, name, *_ in labels:
                if name not in {"G", "S", "D"}:
                    continue
                height = min(y1 - y0, sy1 - sy0)
                gap = max(y0, sy0) - min(y1, sy1)
                if abs((sx0 + sx1 - x0 - x1) / 2) < height / 3 and 0 <= gap < height / 2:
                    quote = number + "\n" + name if y0 < sy0 else name + "\n" + number
                    pairs.append((number, name, quote))
    # Require a complete legend or drawing locally. Partial maps cannot be spliced together.
    for group in groups:
        mapping = {num: fn for num, fn, _ in group}
        if (set(mapping) == {"1", "2", "3"} and set(mapping.values()) == {"G", "S", "D"}
                and all(mapping[num] == fn for entries in groups for num, fn, _ in entries)):
            return mapping, " / ".join(dict.fromkeys(q for _, _, q in group))
    return None


def _rds_table_rows(page, text, source, *, hot_unparsed_out: Optional[list[bool]] = None):
    """Bind the gate voltage, Max/Maximum column and temperature subrows inside one RDS(on) cell."""
    heading = re.search(r"(?:Electrical Characteristics|SPECIFICATIONS\s*\()[^\n]*", text, re.I)
    if not heading:
        return
    temp_pattern = r"T[AJ]\s*[:=]\s*[+-]?\d+(?:\.\d+)?\s*°C"
    default_temp = re.search(temp_pattern, heading[0], re.I)
    words = page.get_text("words")
    rds_symbols = [w for w in words if w[4].upper() == "RDS(ON)"]
    if not rds_symbols:
        return
    page_tables = page.find_tables().tables
    for symbol in rds_symbols:
        cx, y = (symbol[0] + symbol[2]) / 2, (symbol[1] + symbol[3]) / 2
        enclosing = next(
            (t for t in page_tables if t.bbox[0] <= cx <= t.bbox[2] and t.bbox[1] <= y <= t.bbox[3]),
            None,
        )
        headers = [w for w in words if w[3] < y and w[4].lower().rstrip(".") in {"max", "maximum"}]
        if not headers:
            if hot_unparsed_out is not None:
                clip_rect = fitz.Rect(*enclosing.bbox) if enclosing else fitz.Rect(0, max(0, y - 30), page.rect.width, min(page.rect.height, y + 120))
                region_txt = page.get_text("text", clip=clip_rect, sort=True)
                if any(float(m[1]) > 25.0 for m in re.finditer(r"\bTJ\s*[:=]\s*([+-]?\d+(?:\.\d+)?)\s*°C", region_txt, re.I)):
                    hot_unparsed_out.append(True)
            continue
        maximum = max(headers, key=lambda w: w[1])
        units = [w for w in words if w[4].lower().rstrip(".") in {"unit", "units"}
                 and abs(w[1] - maximum[1]) < maximum[3] - maximum[1]]
        if len(units) != 1:
            if hot_unparsed_out is not None:
                clip_rect = fitz.Rect(*enclosing.bbox) if enclosing else fitz.Rect(0, max(0, y - 30), page.rect.width, min(page.rect.height, y + 120))
                region_txt = page.get_text("text", clip=clip_rect, sort=True)
                if any(float(m[1]) > 25.0 for m in re.finditer(r"\bTJ\s*[:=]\s*([+-]?\d+(?:\.\d+)?)\s*°C", region_txt, re.I)):
                    hot_unparsed_out.append(True)
            continue
        # Bound vertically by neighbouring symbols inside the same table, falling back to real table bounds
        # (never collapsing bottom/top to `y` when RDS(on) is the first or last row of a table).
        neighbours = [
            w for w in words
            if w[0] < symbol[2] and w[2] > symbol[0] and w != symbol
            and (enclosing is None or (enclosing.bbox[1] <= (w[1] + w[3]) / 2 <= enclosing.bbox[3]))
        ]
        default_top = max(maximum[3], enclosing.bbox[1]) if enclosing else maximum[3]
        default_bottom = enclosing.bbox[3] if enclosing else page.rect.y1
        top = max((w[3] for w in neighbours if w[3] < y), default=default_top)
        bottom = min((w[1] for w in neighbours if w[1] > y), default=default_bottom)
        if enclosing is not None:
            top = max(top, enclosing.bbox[1])
            bottom = min(bottom, enclosing.bbox[3])
        group = [w for w in words if top < (w[1] + w[3]) / 2 < bottom]
        # Track every distinct hot TJ > 25 °C printed in this RDS(on) block so ANY unparsed hot row fails closed.
        group_txt = " ".join(w[4] for w in sorted(group, key=lambda w: (w[1], w[0])))
        printed_hot_tjs = {
            float(m[1]) for m in re.finditer(r"\bTJ\s*[:=]\s*([+-]?\d+(?:\.\d+)?)\s*°C", group_txt, re.I)
            if float(m[1]) > 25.0
        }
        # Use actual column cell x-bounds when the header cell belongs exclusively to Max / Unit
        # (handles centered headers with right-aligned numbers inside bordered tables).
        max_lo, max_hi = maximum[0] - 1, maximum[2] + 1
        unit_lo, unit_hi = units[0][0] - 1, units[0][2] + 1
        if enclosing is not None:
            mx, my = (maximum[0] + maximum[2]) / 2, (maximum[1] + maximum[3]) / 2
            max_cell = next((c for c in enclosing.cells if c and c[0] <= mx <= c[2] and c[1] <= my <= c[3]), None)
            if max_cell:
                cell_hdrs = {
                    w[4].lower().rstrip(".")
                    for w in words
                    if max_cell[0] <= (w[0] + w[2]) / 2 <= max_cell[2]
                    and max_cell[1] <= (w[1] + w[3]) / 2 <= max_cell[3]
                }
                if not (cell_hdrs & {"min", "minimum", "typ", "typical", "unit", "units"}):
                    max_lo, max_hi = max_cell[0] - 1, max_cell[2] + 1
            ux, uy = (units[0][0] + units[0][2]) / 2, (units[0][1] + units[0][3]) / 2
            unit_cell = next((c for c in enclosing.cells if c and c[0] <= ux <= c[2] and c[1] <= uy <= c[3]), None)
            if unit_cell:
                cell_hdrs = {
                    w[4].lower().rstrip(".")
                    for w in words
                    if unit_cell[0] <= (w[0] + w[2]) / 2 <= unit_cell[2]
                    and unit_cell[1] <= (w[1] + w[3]) / 2 <= unit_cell[3]
                }
                if not (cell_hdrs & {"min", "minimum", "typ", "typical", "max", "maximum"}):
                    unit_lo, unit_hi = unit_cell[0] - 1, unit_cell[2] + 1
        unit_words = {w[4] for w in group if unit_lo <= (w[0] + w[2]) / 2 <= unit_hi}
        # AOS prints Ω as 'W' in Adobe Symbol. Accept that glyph only in its actual font.
        if "mW" in unit_words:
            clip = fitz.Rect(unit_lo - 3, top, unit_hi + 3, bottom)
            if any("Symbol" in s["font"] and s["text"].strip() == "W"
                   for b in page.get_text("dict", clip=clip)["blocks"]
                   for line in b.get("lines", []) for s in line["spans"]):
                unit_words = (unit_words - {"mW"}) | {"mΩ"}
        unit = {_norm_text(w) for w in unit_words}
        if unit not in ({"mohm"}, {"ohm"}):
            continue
        tiers = []
        previous = None
        scale = 1000 if unit == {"ohm"} else 1
        for value in sorted(group, key=lambda w: w[1]):
            if not (max_lo <= (value[0] + value[2]) / 2 <= max_hi
                    and re.fullmatch(r"\d+(?:\.\d+)?", value[4])):
                continue
            row_y = (value[1] + value[3]) / 2
            row = sorted((w for w in group if w != symbol
                          and abs((w[1] + w[3]) / 2 - row_y) < (value[3] - value[1]) / 2),
                         key=lambda w: w[0])
            quote = " ".join(w[4] for w in row)
            gate = _VGS.search(quote)
            merged_gate = None
            if not gate and enclosing is not None:
                # Recover VGS from a vertically-merged test-conditions cell spanning this row.
                for c in enclosing.cells:
                    if not c or not (c[1] <= row_y <= c[3]) or c[2] > max_lo + 1:
                        continue
                    c_words = sorted(
                        (w for w in group if w != symbol
                         and c[0] <= (w[0] + w[2]) / 2 <= c[2]
                         and c[1] <= (w[1] + w[3]) / 2 <= c[3]),
                        key=lambda w: (w[1], w[0]),
                    )
                    m_g = _VGS.search(" ".join(w[4] for w in c_words))
                    if m_g:
                        merged_gate = m_g
                        break
            resistance = float(Decimal(value[4]) * scale)
            temp = re.search(temp_pattern, quote, re.I)
            effective_gate = gate or merged_gate
            if (not gate and previous and merged_gate
                    and math.isclose(previous.vgs_test_v, float(merged_gate[1]))
                    and temp and temp[0].upper().startswith("TJ") and resistance > 0):
                tj = re.search(r"[+-]?\d+(?:\.\d+)?", temp[0])
                previous.temperature_limits.append(RdsOnTemperatureLimit(tj_c=float(tj[0]),
                                                   rds_on_max_mohm=resistance, quote=quote))
            elif effective_gate and float(effective_gate[1]) > 0 and resistance > 0:
                condition = temp or default_temp
                temp_limits: list[RdsOnTemperatureLimit] = []
                if temp and temp[0].upper().startswith("TJ"):
                    tj_m = re.search(r"[+-]?\d+(?:\.\d+)?", temp[0])
                    if tj_m and float(tj_m[0]) > 25.0:
                        temp_limits.append(RdsOnTemperatureLimit(
                            tj_c=float(tj_m[0]), rds_on_max_mohm=resistance, quote=quote,
                        ))
                previous = RdsOnTier(
                    **source, section="Electrical Characteristics / RDS(on)", table_or_clause="RDS(on), Max",
                    quote=quote, vgs_test_v=float(effective_gate[1]), rds_on_max_mohm=resistance,
                    rating_basis=SpecValueType.GUARANTEED_MAX,
                    temperature_condition=condition[0] if condition else None,
                    temperature_limits=temp_limits,
                )
                tiers.append(previous)
            elif previous and temp and temp[0].upper().startswith("TJ") and resistance > 0:
                # The AO table continues the preceding VGS cell with a separate TJ-qualified maximum.
                tj = re.search(r"[+-]?\d+(?:\.\d+)?", temp[0])
                previous.temperature_limits.append(RdsOnTemperatureLimit(tj_c=float(tj[0]),
                                                   rds_on_max_mohm=resistance, quote=quote))
            else:
                previous = None
        if printed_hot_tjs and hot_unparsed_out is not None:
            parsed_hot_tjs = {lim.tj_c for t in tiers for lim in t.temperature_limits if lim.tj_c > 25.0}
            if not (printed_hot_tjs <= parsed_hot_tjs):
                hot_unparsed_out.append(True)
        yield from tiers


_AMBIENT_TEMP = re.compile(r"\bTA\s*=\s*([+-]?\d+(?:\.\d+)?)\s*°C\b", re.I)
_SHORT_DURATION = re.compile(r"(?:≤|<=|t\s*=)\s*\d+(?:\.\d+)?\s*(?:ms|s)\b", re.I)


def _mounting_note(caption, texts, source):
    label = re.search(r"\bNote\s+(\d+)\)|\s([a-z])$", caption, re.I)
    if not label:
        return None
    marker = label[1] or label[2]
    pattern = rf"(?im)^\s*(?:Notes:\s*)?{marker}\.\s+([^\n]*(?:mounted|thermal resistance)[^\n]*)"
    for idx, text in enumerate(texts, 1):
        match = re.search(pattern, text)
        if match:
            return EvidenceRef(**{**source, "page": idx}, section="Ratings / mounting conditions",
                               quote=" ".join(match[1].split()))
    return None


def _ambient_rating_rows(page, text, texts, source):
    """Match TA and magnitude on the same subrow of the ID or PD symbol cell."""
    if not _ABS_MARKER_RE.search(text):
        return
    words = page.get_text("words")
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    default = next((_AMBIENT_TEMP.search(line) for line in lines
                    if _ABS_MARKER_RE.search(line) and _AMBIENT_TEMP.search(line)), None)
    sections = [(r.y0, title) for title in ("Maximum Ratings", "Thermal Characteristics",
                                             "Thermal Resistance Ratings", "Electrical Characteristics")
                for r in page.search_for(title)]

    def y(w):
        return (w[1] + w[3]) / 2

    def in_column(w, header):
        return header[0] - 1 <= (w[0] + w[2]) / 2 <= header[2] + 1

    for header in (w for w in words if w[4].lower() == "symbol"):
        section = max((entry for entry in sections if entry[0] < header[1]), default=(0, ""))[1]
        if section not in {"Maximum Ratings", "Thermal Characteristics"}:
            continue
        headings = [w for w in words if abs(y(w) - y(header)) < header[3] - header[1] and w[0] > header[2]]
        steady = [w for w in headings if w[4].lower() == "steady"
                  and any(s[4].lower() == "state" and in_column(s, w) for s in headings)]
        columns = steady or [w for w in headings if w[4].lower() in {"maximum", "value"}]
        units = [w for w in headings if w[4].lower() in {"unit", "units"}]
        if len(columns) != 1 or len(units) != 1:
            continue
        end = min((top for top, _ in sections if top > header[3]), default=page.rect.y1)
        symbols = sorted((w for w in words if header[3] < y(w) < end and in_column(w, header)), key=y)
        for i, symbol in enumerate(symbols):
            if symbol[4] not in {"ID", "PD"}:
                continue
            key, unit = ("id_max", "A") if symbol[4] == "ID" else ("pd_max", "W")
            if not any(w[4] == unit and in_column(w, units[0]) and abs(y(w) - y(symbol)) < 2 * (symbol[3] - symbol[1])
                       for w in words):
                continue
            top = (y(symbols[i-1]) + y(symbol)) / 2 if i else header[3]
            bottom = (y(symbol) + y(symbols[i+1])) / 2 if i+1 < len(symbols) else min(end, symbol[3]+12)
            group = [w for w in words if top < y(w) < bottom]
            left = sorted((w for w in group if w[2] < header[0]), key=lambda w: w[0])
            # Footnotes qualify the parameter caption, before its TA / Steady State column.
            stop = min((w[0] for w in left if w[4].startswith("TA") or w[4].lower() == "steady"), default=header[0])
            caption = " ".join(w[4] for w in left if w[0] < stop)
            name = "continuous drain current" if key == "id_max" else "power dissipation"
            if not all(word in caption.lower().split() for word in name.split()):
                continue
            mounting = _mounting_note(caption, texts, source)
            values = [w for w in group if in_column(w, columns[0]) and re.fullmatch(r"\d+(?:\.\d+)?", w[4])]
            for value in values:
                row = " ".join(w[4] for w in left if abs(y(w) - y(value)) < (value[3] - value[1]) / 2)
                temp = _AMBIENT_TEMP.search(row)
                if not temp and section == "Thermal Characteristics" and len(values) == 1 and key == "pd_max":
                    temp = default
                if not temp or float(value[4]) <= 0:
                    continue
                token = re.compile(rf"(?<![\w.]){re.escape(value[4])}(?![\w.])")
                quote = next((line for line in lines if token.search(line) and
                              (temp[0] in line if temp is not default else caption.lower() in line.lower())), None)
                if quote:
                    q_mpns = _extract_part_tokens(quote)
                    if q_mpns and not any(_part_token_matches(m, source["part_number"]) for m in q_mpns):
                        continue
                    yield MosfetAmbientRating(
                        **source, section=section, table_or_clause=f"{symbol[4]}, {'STEADY STATE' if steady else columns[0][4]} ({unit})",
                        quote=quote, param_key=key, temp_c=float(temp[1]), value=float(value[4]), mounting_note=mounting,
                        steady_state=not (mounting and _SHORT_DURATION.search(mounting.quote)),
                    )


def _mosfet_table_evidence(doc, texts, sheet):
    pins, tiers, ratings = [], [], []
    hot_unparsed_flags: list[bool] = []
    for idx, text in enumerate(texts):
        page = doc[idx]
        source = dict(part_number=sheet.part_number, datasheet_file=sheet.datasheet_file,
                      doc_revision=sheet.doc_revision, page=idx + 1)
        if re.search(r"SOT[- ]?23\b|Pin (?:Assignment|Configuration|Description|Function)", text, re.I):
            parsed = _numbered_mosfet_pins(page, text)
            if parsed:
                mapping, quote = parsed
                pins.append((mapping, EvidenceRef(**source, section="Package / numbered pin configuration", quote=quote)))
        tiers.extend(_rds_table_rows(page, text, source, hot_unparsed_out=hot_unparsed_flags))
        ratings.extend(_ambient_rating_rows(page, text, texts, source))
    proof = pins[0] if pins and all(mapping == pins[0][0] for mapping, _ in pins) else None
    return proof, sorted(tiers, key=lambda t: t.vgs_test_v), ratings, bool(hot_unparsed_flags)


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


_THRESHOLD_COLUMNS = re.compile(r"\b(MIN(?:IMUM)?|TYP(?:ICAL)?|MAX(?:IMUM)?)\b\.?", re.I)
_MODEL_TOKEN = re.compile(r"\b(?:\d+[A-Z]+[0-9]+|[A-Z]+\d{3,})[A-Z0-9-]*\b", re.I)
_NON_PART_TOKEN = re.compile(
    r"^(?:DS\d+|S\d{2}-\d{4}|SOT\d+[A-Z0-9-]*|TO\d+[A-Z0-9-]*|SC\d+[A-Z0-9-]*|"
    r"DFN\d+[A-Z0-9-]*|QFN\d+[A-Z0-9-]*|SOIC\d+[A-Z0-9-]*|MSOP\d+[A-Z0-9-]*|TSSOP\d+[A-Z0-9-]*|"
    r"BGA\d+[A-Z0-9-]*|JEDEC\d*|AEC-?Q\d+|ISO\d+|IEC\d+|UL\d+|IPC\d+|FR\d+|REV\d+)$",
    re.I,
)
_VDS_EXCLUDE_RE = re.compile(
    r"\b(?:igss|idss|vgs\(th\)|rds\(on\)|gfs|qgs|qgd|qg|ciss|coss|crss|"
    r"leakage|threshold|capacitance|charge|transconductance)\b",
    re.I,
)
_VGS_EXCLUDE_RE = re.compile(r"\b(?:igss|leakage|current)\b", re.I)


def _extract_part_tokens(text: str) -> list[str]:
    return [tok for tok in _MODEL_TOKEN.findall(text) if not _NON_PART_TOKEN.match(tok)]


def _part_token_matches(token: str, part: str) -> bool:
    t, p = token.upper(), part.upper()
    return t == p or p.startswith(t + "-")


def _classify_rating_scope(line: str, section_mpns: list[str], part: str, distinct_vals: list[float]) -> Optional[str]:
    """Return 'exact', 'shared', 'unscoped', 'conflict', or None (belongs strictly to another part)."""
    mpns = _extract_part_tokens(line) or section_mpns
    if mpns:
        matched = [t for t in mpns if _part_token_matches(t, part)]
        others = [t for t in mpns if not _part_token_matches(t, part)]
        if others and not matched:
            return None
        if len(distinct_vals) > 1:
            return "conflict"
        return "exact" if matched and not others else "shared"
    if len(distinct_vals) > 1:
        return "conflict"
    return "unscoped"


def _select_unambiguous_rating(candidates: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Order-independent rating selection: exact part match wins if unique; any conflict stays missing."""
    if not candidates:
        return None
    if any(c["scope"] == "conflict" for c in candidates):
        return None
    exact = [c for c in candidates if c["scope"] == "exact"]
    if exact:
        exact_abs = [c for c in exact if c["in_abs"]] or exact
        vals = {c["val"] for c in exact_abs}
        if len(vals) != 1:
            return None
        # Reject if an unscoped Absolute Maximum Ratings row contradicts the exact-part rating.
        abs_all = [c for c in candidates if c["in_abs"]]
        if abs_all and len({c["val"] for c in abs_all}) > 1 and any(c["scope"] == "unscoped" for c in abs_all):
            return None
        return exact_abs[0]
    pool = [c for c in candidates if c["in_abs"]] or candidates
    vals = {c["val"] for c in pool}
    return pool[0] if len(vals) == 1 else None


def _threshold_max(lines, index, part):
    line = lines[index]
    models = _MODEL_TOKEN.findall(line)
    if models and (len(models) != 1 or models[0].casefold() != part.casefold()):
        return None
    context = re.sub(r"\bUSE\s+\w+", "", " ".join(lines[:index]), flags=re.I)
    mentioned = {mpn.upper() for mpn in _MODEL_TOKEN.findall(context)}
    if not models and (len(mentioned) > 1 or any(part != name and not part.startswith(name + "-") for name in mentioned)):
        return None
    for header in reversed(lines[max(0, index - 20):index + 1]):
        cols = [name.upper()[:3] for name in _THRESHOLD_COLUMNS.findall(header)]
        if "MAX" in cols and ("MIN" in cols or "TYP" in cols):
            break
    else:
        return None
    if len(cols) != len(set(cols)) or cols != sorted(cols, key=("MIN", "TYP", "MAX").index):
        return None
    clean = _MODEL_TOKEN.sub(" ", line)
    clean = re.sub(r"\bID\s*=\s*[\d.]+\s*[μµum]?A\b", "", clean, flags=re.I)
    cells = re.findall(r"(?<![\w.])(?:\d+(?:\.\d+)?|[-—–])(?![\w.])", clean)
    if len(cells) != len(cols):
        return None
    value = cells[cols.index("MAX")]
    if value[0].isdigit() and 0.2 <= float(value) <= 6.0:
        return float(value)
    return None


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
            "channel", "vds_max", "vgs_max", "id_max", "vgs_th_max", "rds_on_max", "rds_on_tiers", "pd_max",
        ]
        return sheet

    with fitz.open(p) as doc:
        pages = [doc[i].get_text("text", sort=True) for i in range(len(doc))]
        front = "\n".join(pages[:2])
        sheet.doc_revision, sheet.manufacturer = _detect_mosfet_revision_and_maker(front, doc.metadata or {})
        pins, sheet.rds_on_tiers, sheet.ambient_ratings, hot_unparsed = _mosfet_table_evidence(doc, pages, sheet)
        if hot_unparsed and "rds_on_hot_unparsed" not in sheet.missing_fields:
            sheet.missing_fields.append("rds_on_hot_unparsed")
        threshold_conditions = {}
        for idx, txt in enumerate(pages):
            if "threshold voltage" not in txt.lower():
                continue
            for block in doc[idx].get_text("dict")["blocks"]:
                for line in block.get("lines", []):
                    decoded = "".join(s["text"].replace("m", "µ") if "Symbol" in s["font"]
                                      else s["text"] for s in line["spans"])
                    match = re.search(r"VDS\s*=\s*VGS[,\s]+ID\s*=\s*\d+(?:\.\d+)?\s*[µμmn]?A\b", decoded, re.I)
                    if match:
                        threshold_conditions[idx + 1] = match[0]
    if pins:
        sheet.pinout, pin_ev = pins
        sheet.params["pinout"] = SpecParameter(
            name="pinout", value=len(sheet.pinout), unit="pins", value_type=SpecValueType.NOMINAL,
            condition=", ".join(f"{k}={v}" for k, v in sorted(sheet.pinout.items())), evidence=pin_ev,
        )
    # Keep the published 4.5 V room-temp scalar for older readers. Sign-off consumes the full table.
    legacy = next(
        (tier for tier in sheet.rds_on_tiers if tier.vgs_test_v == 4.5 and not tier.temperature_limits),
        next((tier for tier in sheet.rds_on_tiers if tier.vgs_test_v == 4.5), None),
    )
    if legacy:
        sheet.params["rds_on_max"] = SpecParameter(
            name="rds_on_max", value=legacy.rds_on_max_mohm, max_value=legacy.rds_on_max_mohm,
            unit="mOhm", value_type=legacy.rating_basis, condition=f"VGS = {legacy.vgs_test_v:g}V",
            evidence=EvidenceRef.model_validate(legacy.model_dump()),
        )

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

    # 封装名称与编号脚序分别取证；若同页并列多个封装族，必须由订货/丝印行精确绑定料号才认定 SOT-23-3。
    markers = _PACKAGE_MARKER.findall(re.sub(r"\bSOT-23\s*\(TO-236\)", "SOT-23", front, flags=re.I))
    multiple = any(not _SOT23.fullmatch(m) for m in markers)
    exact_part = re.compile(rf"(?<![A-Z0-9-]){re.escape(part)}(?![A-Z0-9-])", re.I)
    for idx, txt in enumerate(pages[:2], 1):
        lines = []
        for line in txt.splitlines():
            pkgs = _PACKAGE_MARKER.findall(line)
            if not pkgs or not all(_SOT23.fullmatch(pkg) for pkg in pkgs):
                continue
            if multiple and (not exact_part.search(line) or len(pkgs) != 1):
                continue
            lines.append(" ".join(line.split()) if multiple else pkgs[0])
        if not lines:
            continue
        quote_pkg = lines[0]
        sheet.package = "SOT-23-3"
        ev_pkg = EvidenceRef(
            part_number=part,
            datasheet_file=str(p),
            doc_revision=sheet.doc_revision,
            section="Package / Pin Configuration",
            page=idx,
            quote=quote_pkg,
        )
        sheet.params["package_pin_count"] = SpecParameter(
            name="package_pin_count",
            value=3.0,
            unit="pins",
            value_type=SpecValueType.NOMINAL,
            evidence=ev_pkg,
        )
        break

    thresholds = []
    vds_candidates: list[dict[str, Any]] = []
    vgs_candidates: list[dict[str, Any]] = []
    # 逐页扫描绝对最大额定值与静态电气特性行（全量收集后按料号归属与唯一性裁决，消除行序依赖）
    for idx, txt in enumerate(pages[:4], 1):
        lines = [" ".join(ln.split()) for ln in txt.splitlines() if ln.strip()]
        in_abs = False
        in_elec = False
        section_mpns: list[str] = []
        for i, ln in enumerate(lines):
            low = _norm_text(ln)
            if _ABS_MARKER_RE.search(low):
                in_abs = True
                in_elec = False
                section_mpns = _extract_part_tokens(ln)
            elif re.search(r"electrical\s+characteristics|specifications\s*\(|电气特性", low):
                in_elec = True
                in_abs = False
                section_mpns = _extract_part_tokens(ln)
            else:
                # 独立小节头若仅标明单个料号（不含参数数值），更新当前子表料号作用域
                ln_mpns = _extract_part_tokens(ln)
                if ln_mpns and len(ln.split()) <= 4 and not re.search(r"drain-source|gate-source|vds|vgs|bvdss|vgss", low):
                    section_mpns = ln_mpns

            # 1) VDS / VDSS / BVDSS（最大漏源耐压）
            vds_anchor = re.search(
                r"(?:drain-source\s+(?:breakdown\s+)?voltage|bv_?dss|v\(?br\)?dss|v_?dss|v_?ds(?:\s*\(\s*v\s*\))?)\b",
                low,
            )
            if (vds_anchor and not _VDS_EXCLUDE_RE.search(low)
                    and (in_abs or (not re.search(r"\bv_?ds\s*=", low)
                                    and re.search(r"drain-source\s+(?:breakdown\s+)?voltage|\bbv_?dss\b|\bv\(?br\)?dss\b|\bv_?dss\b|\bv_?ds\s*\(\s*v\s*\)", low)))):
                tail = low[vds_anchor.end():]
                # Remove test-condition qualifiers and non-voltage quantities before reading voltage rating columns.
                tail_clean = re.sub(r"\b(?:v_?gs|i_?d|t_[ja])\s*=\s*[+-]?\d+(?:\.\d+)?\s*(?:v|mv|a|ma|ua|°c|c)?", " ", tail, flags=re.I)
                tail_clean = re.sub(r"(?<![a-z0-9.])\d+(?:\.\d+)?\s*(?:[munp]?a|mw|w|pf|nf|uf|nc|ns|ms|us|mhz|khz|°c)\b", " ", tail_clean, flags=re.I)
                raw_nums = [
                    float(x)
                    for x in re.findall(r"(?<![a-z0-9.])(\d+(?:\.\d+)?)(?![0-9.])(?:\s*v\b|(?![a-z]))", tail_clean)
                    if 5.0 <= float(x) <= 1200.0
                ]
                distinct_vals = list(dict.fromkeys(raw_nums))
                if distinct_vals:
                    scope = _classify_rating_scope(ln, section_mpns, part, distinct_vals)
                    if scope is not None:
                        vds_candidates.append({
                            "val": distinct_vals[0],
                            "page": idx,
                            "quote": ln,
                            "section": "Absolute Maximum Ratings" if in_abs else "Electrical Characteristics",
                            "in_abs": in_abs,
                            "scope": scope,
                        })

            # 2) VGS / VGSS（栅源最大耐压，如 ±12V 或 ±8V）
            if (("gate-source voltage" in low or "vgss" in low or (in_abs and "vgs" in low and "+/-" in low))
                    and not _VGS_EXCLUDE_RE.search(low)):
                vgs_nums = [float(x) for x in re.findall(r"\+/-\s*(\d+(?:\.\d+)?)", low)
                            if 4.0 <= float(x) <= 40.0]
                distinct_vgs = list(dict.fromkeys(vgs_nums))
                if distinct_vgs:
                    scope = _classify_rating_scope(ln, section_mpns, part, distinct_vgs)
                    if scope is not None:
                        vgs_candidates.append({
                            "val": distinct_vgs[0],
                            "page": idx,
                            "quote": ln,
                            "section": "Absolute Maximum Ratings",
                            "in_abs": in_abs,
                            "scope": scope,
                        })

            # Use the printed MAX column only, never the largest number left on the row.
            if "threshold voltage" in low or "vgs(th)" in low:
                val = _threshold_max(lines, i, part)
                if val is not None:
                    thresholds.append((idx, ln, val))

    chosen_vds = _select_unambiguous_rating(vds_candidates)
    if chosen_vds:
        sheet.params["vds_max"] = SpecParameter(
            name="vds_max",
            value=chosen_vds["val"],
            max_value=chosen_vds["val"],
            unit="V",
            value_type=SpecValueType.GUARANTEED_MAX,
            evidence=EvidenceRef(
                part_number=part, datasheet_file=str(p), doc_revision=sheet.doc_revision,
                section=chosen_vds["section"], page=chosen_vds["page"], quote=chosen_vds["quote"],
            ),
        )

    chosen_vgs = _select_unambiguous_rating(vgs_candidates)
    if chosen_vgs:
        sheet.params["vgs_max"] = SpecParameter(
            name="vgs_max",
            value=chosen_vgs["val"],
            max_value=chosen_vgs["val"],
            unit="V",
            value_type=SpecValueType.GUARANTEED_MAX,
            condition=f"±{chosen_vgs['val']:g} V",
            evidence=EvidenceRef(
                part_number=part, datasheet_file=str(p), doc_revision=sheet.doc_revision,
                section=chosen_vgs["section"], page=chosen_vgs["page"], quote=chosen_vgs["quote"],
            ),
        )

    if len(thresholds) == 1:
        idx, ln, val = thresholds[0]
        sheet.params["vgs_th_max"] = SpecParameter(
            name="vgs_th_max", value=val, max_value=val, unit="V",
            value_type=SpecValueType.GUARANTEED_MAX, condition=threshold_conditions.get(idx),
            evidence=EvidenceRef(part_number=part, datasheet_file=str(p), doc_revision=sheet.doc_revision,
                                 section="Electrical Characteristics", page=idx, quote=ln),
        )

    # Preserve the 25 °C scalar API. Retain the mounting note of the selected row.
    for key, unit in (("id_max", "A"), ("pd_max", "W")):
        rated = min((r for r in sheet.ambient_ratings if r.param_key == key and r.temp_c == 25),
                    key=lambda r: (not r.steady_state, r.value), default=None)
        if rated:
            note = rated.mounting_note
            sheet.params[key] = SpecParameter(
                name=key, value=rated.value, max_value=rated.value, unit=unit, value_type=SpecValueType.GUARANTEED_MAX,
                condition="TA = 25°C" + (f" · {note.quote}" if note else ""),
                evidence=EvidenceRef.model_validate(rated.model_dump()),
            )
            if key == "pd_max" and note:
                sheet.params["pd_test_conditions"] = SpecParameter(
                    name="pd_test_conditions", unit="text", value_type=SpecValueType.NOMINAL, evidence=note)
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
