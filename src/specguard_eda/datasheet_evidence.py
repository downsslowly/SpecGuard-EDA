"""Extract cited, part-specific LDO specifications from searchable PDF datasheets.

extract_datasheet(pdf_path, part_number, *, evidence_json=None) reads the PDF.
load_evidence_json(path, base=None) loads a DeviceSpecSheet-shaped JSON object.
With a base, each supplied parameter replaces one entire cited parameter. The
package and pin map have citations in params["package_pin_count"] and
params["pinout"]. PDF page numbers are one-based, including addenda.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import pymupdf as fitz

from .models import DeviceSpecSheet, EvidenceRef, SpecParameter, SpecValueType

REQUIRED_PARAMS = (
    "vout_nom", "vin_abs_max", "vin_rec_min", "vin_rec_max", "iout_max",
    "tj_min", "tj_max", "dropout_v", "ven_ih_min", "ven_il_max", "cout_min_uf", "cout_nominal_min_uf",
)
MIN = SpecValueType.GUARANTEED_MIN
MAX = SpecValueType.GUARANTEED_MAX
TYP = SpecValueType.TYPICAL
NOM = SpecValueType.NOMINAL

_NUM = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)"
_DASH = str.maketrans({"−": "-", "–": "-", "µ": "u", "μ": "u", "℃": "°C"})
_ABS = "absolute maximum ratings"
_REC = "recommended operating conditions"
_SPEC_HEADING = re.compile(
    r"^(?:section\s+)?(?:\d+(?:\.\d+)*\.?\s+)?"
    r"(Absolute Maximum Ratings|(?:Recommended )?Operating (?:Conditions|Ratings)|"
    r"(?:Electrical|DC) (?:Characteristics|Specifications))"
    r"(?:\s*\(continued\))?$", re.I,
)
_PIN_TITLE = re.compile(r"^(?:(?:Table\s+)?[\d.-]+\.?\s+)?Pin (?:Functions|Descriptions?)\b", re.I)
_PACKAGE = re.compile(r"\b([\w-]+)\s+\(([A-Z]{3})\)\s*\|\s*(\d+)\b")
_COMMON_PACKAGE = re.compile(r"\b((?:SOT[- ]?\d+|DFN|WSON|QFN|SOIC|MSOP))[- ](\d+)\b", re.I)
_COL_NAMES = {
    "min": "MIN", "minimum": "MIN", "max": "MAX", "maximum": "MAX",
    "typ": "TYP", "typical": "TYP", "nom": "NOM", "nominal": "NOM",
    "unit": "UNIT", "units": "UNIT",
}
_UNIT_FACTORS = {
    "V": ("V", 1), "mV": ("V", 1e-3),
    "A": ("mA", 1000), "mA": ("mA", 1), "uA": ("mA", 1e-3),
    "F": ("uF", 1e6), "mF": ("uF", 1000), "uF": ("uF", 1), "nF": ("uF", 1e-3),
    "°C": ("°C", 1),
}


def quantity_in(value: float | None, unit: str, target: str) -> float | None:
    """Convert a finite scalar to the canonical unit used by the signoff rules."""
    source = _UNIT_FACTORS.get(unit.strip().translate(_DASH))
    if value is None or not math.isfinite(value) or not source or source[0] != target:
        return None
    result = float(Decimal(str(value)) * Decimal(str(source[1])))
    return result if math.isfinite(result) else None


def dropout_current_ma(condition: str) -> float | None:
    """Read the load of the actual VDO test, preserving an unknown condition."""
    text = condition.translate(_DASH)
    match = re.search(rf"\bI_?(?:OUT|LOAD|O|L)\s*(?:=|≤|<=)\s*({_NUM})\s*(mA|uA|A)\b", text, re.I)
    if not match:
        match = re.search(rf"\bat\s+({_NUM})\s*(mA|uA|A)\b", text, re.I)
    if not match:
        return None
    unit = {"ma": "mA", "ua": "uA", "a": "A"}[match[2].lower()]
    return quantity_in(float(match[1]), unit, "mA")


def dropout_voltage_applies(condition: str, voltage: float) -> bool | None:
    """Check printed VOUT inequalities. Return None for an unreadable restriction."""
    text = condition.translate(_DASH).replace("<=", "≤").replace(">=", "≥")
    var = r"\bV_?(?:OUT|O)(?:\(NOM\))?"
    comparisons = {
        "≤": lambda a, b: a <= b, "<": lambda a, b: a < b,
        "≥": lambda a, b: a >= b, ">": lambda a, b: a > b, "=": lambda a, b: a == b,
    }
    found = False
    for m in re.finditer(rf"({_NUM})\s*V\s*([≤<≥>])\s*{var}", text, re.I):
        found = True
        if not comparisons[m[2]](float(m[1]), voltage):
            return False
    for m in re.finditer(rf"{var}\s*([≤<≥>=])\s*({_NUM})\s*V\b", text, re.I):
        found = True
        if not comparisons[m[1]](voltage, float(m[2])):
            return False
    if found:
        return True
    # A percentage of nominal output defines the measurement rather than a voltage option.
    text = re.sub(rf"{var}\s*=\s*{_NUM}\s*%\s*[x×*]\s*{var}", "", text, flags=re.I)
    if re.search(rf"{var}\s*[=<>≤≥]|[<>≤≥]\s*{var}", text, re.I):
        return None
    return True


def dropout_temperature(condition: str) -> tuple[float, float] | None:
    text = condition.translate(_DASH).replace("<=", "≤")
    m = re.search(rf"({_NUM})\s*°C\s*≤\s*T_?J\s*≤\s*({_NUM})\s*°C", text, re.I)
    if not m:
        m = re.search(rf"T_?J\s*=\s*({_NUM})\s*°C\s+to\s*({_NUM})\s*°C", text, re.I)
    if m:
        return float(m[1]), float(m[2])
    point = re.search(rf"T_?J\s*=\s*({_NUM})\s*°C", text, re.I)
    return (float(point[1]), float(point[1])) if point else None


def _clean(s: str) -> str:
    return " ".join(s.split())


def _citation(sheet, page, section, clause, quote):
    return EvidenceRef(part_number=sheet.part_number, datasheet_file=sheet.datasheet_file,
                       doc_revision=sheet.doc_revision, page=page, section=section,
                       table_or_clause=clause, quote=quote.strip())


def _parameter(name, value, unit, kind, evidence, condition=None):
    return SpecParameter(name=name, value=value, min_value=value if kind == MIN else None,
                         max_value=value if kind == MAX else None, unit=unit,
                         value_type=kind, evidence=evidence, condition=condition)


def _finish(sheet: DeviceSpecSheet, gaps=()) -> DeviceSpecSheet:
    missing = list(gaps)
    for field in ("manufacturer", "doc_revision", "datasheet_file", "package", "pinout"):
        if not getattr(sheet, field):
            missing.append(field)
    missing.extend(name for name in REQUIRED_PARAMS if name not in sheet.params)
    sheet.missing_fields = list(dict.fromkeys(missing))
    return sheet


def _order_information(sheet, pages):
    """Bind an exact orderable to its package. Decode voltage only from a printed rule or value."""
    part = re.escape(sheet.part_number)
    token = re.compile(rf"(?<![\w.-]){part}(?![\w.-])", re.I)
    orderable = False
    single_part = False
    nomenclature = False
    family = False
    drawing = ""
    style = ""
    codes = set()
    for n, text in enumerate(pages, 1):
        lines = [_clean(s) for s in text.splitlines()]
        if "PACKAGE OPTION ADDENDUM" in text:
            for line in lines:
                pkg = _PACKAGE.search(line)
                if pkg:
                    codes.add(pkg[2])
                if not pkg or not re.match(rf"^{part}\s", line, re.I) or orderable:
                    continue
                style, drawing, pins = pkg.groups()
                sheet.package = f"{style}-{pins} ({drawing})"
                ev = _citation(sheet, n, "PACKAGE OPTION ADDENDUM", "Orderable part number / Package | Pins", line)
                sheet.params["package_pin_count"] = _parameter("package_pin_count", int(pins), "pins", NOM, ev)
                orderable = True
        if "Device Nomenclature" in text:
            template = re.search(r"\b([A-Z][A-Z0-9]+)xx(?:\(x\))?(P?)yyyz", text)
            rule = re.search(r"xx(?:\(x\))? is the nominal output voltage\..*?three digits are used[^;\n]*?example.*?\)\.", _clean(text), re.I)
            if template and rule:
                nomenclature = True
                variant = re.fullmatch(re.escape(template[1]) + r"(\d{2,3})" + template[2]
                                       + r"[A-Z]{3}[RT](?:[A-Z0-9]+)?(?:\.[A-Z0-9]+)?", sheet.part_number)
                if variant:
                    family = True
                    digits = variant[1]
                    heading = next((s for s in lines if re.fullmatch(r"[\d.]+ Device Nomenclature", s)), "Device Nomenclature")
                    title = next((s for s in lines if s.startswith("Table ") and "Nomenclature" in s), heading)
                    ev = _citation(sheet, n, heading, title, rule[0])
                    sheet.params["vout_nom"] = _parameter("vout_nom", int(digits) / 10 ** (len(digits) - 1),
                                                         "V", NOM, ev, f"{sheet.part_number} / {template[0]} / xx(x) = {digits}")
        # A conventional single-part title or an explicit ordering table can bind other vendors' parts.
        for i, line in enumerate(lines):
            if not token.search(line):
                continue
            title_part = n == 1 and i < 8 and token.match(line)
            order_heading = next((s for s in lines[:i] if re.fullmatch(
                r"(?:[\d.]+\s+)?(?:Ordering (?:Information|Guide)|Device Options|Orderable Devices)", s, re.I)), "")
            if not title_part and not (order_heading and token.match(line)):
                continue
            single_part = True
            if not order_heading or not token.match(line):
                continue
            orderable = True
            caption = next((s for s in reversed(lines[:i]) if re.search(r"(?:output voltage|VOUT)\b", s, re.I)), "")
            volts = re.findall(rf"(?<![\w.])({_NUM})\s*V\b", line[token.match(line).end():], re.I)
            ev = _citation(sheet, n, order_heading, caption or order_heading, line)
            if caption and len(volts) == 1:
                sheet.params["vout_nom"] = _parameter("vout_nom", float(volts[0]), "V", NOM, ev)
            pkg = _COMMON_PACKAGE.search(line)
            if pkg and "package" in " ".join(lines[:i]).lower():
                style, pins = pkg.groups()
                sheet.package = pkg[0].upper()
                sheet.params["package_pin_count"] = _parameter("package_pin_count", int(pins), "pins", NOM, ev)
    return orderable or (single_part and not nomenclature), family, style, drawing, codes


def _in_rect(words, rect):
    x0, y0, x1, y1 = rect
    return [w for w in words if x0 <= (w[0] + w[2]) / 2 < x1 and y0 <= (w[1] + w[3]) / 2 < y1]


def _words_text(words):
    return " ".join(w[4] for w in words).strip()


def _col(label):
    return _COL_NAMES.get(label.lower().strip().rstrip("."))


@dataclass
class _Row:
    label: str
    conditions: list[str]
    values: dict[str, str]
    unit: str
    quote: str


def _ruled_rows(table, words):
    """TI often draws a single box across MIN/TYP/MAX. Split by the *header* x bounds.
    Use the source cells covering the row centre for vertically merged labels, conditions and units.
    """
    headers = {cell: _words_text(_in_rect(words, cell)) for cell in table.rows[0].cells if cell}
    cols = {_col(name): cell for cell, name in headers.items() if _col(name)}
    if "UNIT" not in cols or not ({"MIN", "MAX", "TYP"} & cols.keys()):
        return
    value_start = min(c[0] for c in cols.values())
    condition_start = next((c[0] for c, h in headers.items() if "condition" in h.lower()), value_start)
    cells = sorted(table.cells)
    contents = {}

    def cell_text(cell):
        if cell not in contents:
            contents[cell] = _words_text(_in_rect(words, cell))
        return contents[cell]

    starts = [r.bbox[1] for r in table.rows[1:]] + [table.bbox[3]]
    for top, bottom in zip(starts, starts[1:]):
        mid = (top + bottom) / 2
        active = [c for c in cells if c[1] <= mid < c[3]]
        label = " ".join(cell_text(c) for c in active if c[0] < condition_start - 1).strip()
        conditions = [cell_text(c) for c in active if condition_start - 1 <= c[0] < value_start - 1]
        values = {k: _words_text(_in_rect(words, (c[0], top, c[2], bottom)))
                  for k, c in cols.items() if k != "UNIT"}
        ux = (cols["UNIT"][0] + cols["UNIT"][2]) / 2
        unit = next((cell_text(c) for c in active if c[0] <= ux < c[2]), "")
        quote = " ".join(x for x in (label, *conditions, *values.values(), unit) if x)
        yield _Row(label, conditions, values, unit, quote)


def _line_words(words):
    lines = []
    for word in sorted(words, key=lambda w: (w[1] + w[3]) / 2):
        if not lines or abs((word[1] + word[3] - lines[-1][0][1] - lines[-1][0][3]) / 2) > 2.5:
            lines.append([])
        lines[-1].append(word)
    return [sorted(line, key=lambda w: w[0]) for line in lines]


def _plain_rows(words):
    """Simple borderless, column-aligned tables with explicit headers. No carry across headings."""
    section = ""
    columns = []
    for line in _line_words(words):
        text = _words_text(line)
        if _SPEC_HEADING.fullmatch(text):
            section, columns = text, []
            continue
        if re.match(r"^(?:\d+(?:\.\d+)+\s+\w|Typical Characteristics|Thermal Information|ESD Ratings)\b", text, re.I):
            section, columns = "", []
        if not section:
            continue
        heads = [(_col(w[4]), (w[0] + w[2]) / 2) for w in line if _col(w[4])]
        if {"MIN", "MAX", "TYP"} & {k for k, _ in heads} and any(k == "UNIT" for k, _ in heads):
            first = next(i for i, w in enumerate(line) if _col(w[4]))
            if first:
                previous = line[first - 1][2]
                value_start = (previous + line[first][0]) / 2
                condition_x = next((w[0] - 2 for w in line[:first] if w[4].lower() in ("test", "conditions", "condition")), value_start)
                columns = heads
            continue
        if not columns:
            continue
        label = _words_text([w for w in line if (w[0] + w[2]) / 2 < condition_x])
        condition = _words_text([w for w in line if condition_x <= (w[0] + w[2]) / 2 < value_start])
        cells = {key: [] for key, _ in columns}
        for w in line:
            x = (w[0] + w[2]) / 2
            if x >= value_start:
                key, _ = min(columns, key=lambda c: abs(x - c[1]))
                cells[key].append(w)
        unit = _words_text(cells.pop("UNIT"))
        if unit in _UNIT_FACTORS or unit.translate(_DASH) in _UNIT_FACTORS:
            yield section, _Row(label, [condition], {k: _words_text(v) for k, v in cells.items()}, unit, text)


def _pin_evidence(sheet, pinout, quotes, n, title, clause):
    count = int(sheet.params["package_pin_count"].value)
    numbered = {k for k in pinout if re.fullmatch(r"[A-Z]?\d+", k)}
    complete = ({str(i) for i in range(1, count + 1)} <= numbered if all(k.isdigit() for k in numbered)
                else len(numbered) == count)
    if complete:
        ev = _citation(sheet, n, title, clause, "\n".join(quotes))
        return pinout, _parameter("pinout", None, "pin", NOM, ev, sheet.package)
    return None


def _pin_table(sheet, table, words, n, title, style, drawing, single_package):
    if not style:
        return
    for i, header in enumerate(table.rows[:3]):
        hwords = _in_rect(words, (table.bbox[0], header.bbox[1], table.bbox[2],
                                   table.rows[i + 1].bbox[1] if i + 1 < table.row_count else header.bbox[3]))
        hwords.sort(key=lambda w: w[0])
        labels = [w[4].upper().rstrip(".") for w in hwords]
        if "NAME" not in labels:
            continue
        candidates = [drawing, style, sheet.package]
        if single_package or any(pkg and pkg in title for pkg in (drawing, style)):
            candidates.extend(("NO", "NUMBER"))
        package_column = next((c for c in candidates
                               if c and c.upper() in labels), None)
        if not package_column:
            continue
        centres = [(w[0] + w[2]) / 2 for w in hwords]
        # The following TYPE/DESCRIPTION header is sometimes in the preceding row.
        def column(rowwords, index):
            left = (centres[index - 1] + centres[index]) / 2 if index else table.bbox[0]
            right = ((centres[index] + centres[index + 1]) / 2 if index + 1 < len(centres)
                     else centres[index] + (centres[index] - centres[index - 1]) / 2)
            return _words_text([w for w in rowwords if left <= (w[0] + w[2]) / 2 < right])

        pinout = {}
        quotes = [_words_text(hwords)]
        for row in table.rows[i + 1:]:
            rowwords = _in_rect(words, row.bbox)
            name = column(rowwords, labels.index("NAME"))
            num = column(rowwords, labels.index(package_column.upper()))
            if not re.fullmatch(r"(?:[A-Z]?\d+(?:,\s*\d+)*|Pad)", num, re.I):
                continue
            for pin in re.split(r",\s*", num):
                if not name or pin.upper() in pinout:
                    return
                pinout[pin.upper()] = "NC" if name.upper() == "N/C" else name.upper()
            # Keep only the printed pin columns, omitting the multi-line descriptions.
            quotes.append(" ".join(column(rowwords, k) for k in range(len(labels))
                                   if labels[k] not in ("TYPE", "I/O", "DESCRIPTION")).strip())
        return _pin_evidence(sheet, pinout, quotes, n, title, package_column)


def _plain_pin_table(sheet, words, n):
    """Read simple pin number/name tables on single-package datasheets."""
    title = ""
    for line in _line_words(words):
        text = _words_text(line)
        if _PIN_TITLE.match(text):
            title, pinout, quotes = text, {}, []
            continue
        if not title:
            continue
        labels = [w[4].upper().rstrip(".") for w in line]
        if not quotes:
            if "NAME" in labels and any(k in labels for k in ("PIN", "NUMBER", "NO", "#")):
                index = next(labels.index(k) for k in ("NUMBER", "NO", "#", "PIN") if k in labels)
                pin_x, name_x = line[index][0], line[labels.index("NAME")][0]
                quotes.append(text)
            continue
        pin = min(line, key=lambda w: abs(w[0] - pin_x))
        name = min(line, key=lambda w: abs(w[0] - name_x))
        if (pin == name or not re.fullmatch(r"[A-Z]?\d+|PAD|EP", pin[4], re.I)
                or not re.fullmatch(r"[A-Z][A-Z0-9_/#-]*", name[4], re.I)):
            break
        if pin[4] in pinout:
            return None
        pinout[pin[4]] = "NC" if name[4].upper() == "N/C" else name[4].upper()
        quotes.append(text)
    if title and quotes:
        return _pin_evidence(sheet, pinout, quotes, n, title, quotes[0])
    return None


def _row_parameter(row, col, name, unit, ev, condition=None):
    raw = row.values.get(col, "").translate(_DASH)
    if re.fullmatch(_NUM, raw):
        value = quantity_in(float(raw), row.unit, unit)
        if value is not None:
            return _parameter(name, value, unit, {"MIN": MIN, "MAX": MAX, "TYP": TYP, "NOM": NOM}[col], ev, condition)
    return None


def _read_row(sheet, n, section, row, drawing, codes, temperature, typical_at, dropouts, ambiguous):
    group = _SPEC_HEADING.fullmatch(section)[1].lower()
    label = row.label.upper().replace("_", "")
    cond = " ".join(s for s in row.conditions if s)
    voltage = sheet.params.get("vout_nom")
    if voltage and dropout_voltage_applies(cond, voltage.value) is not True:
        return
    if not voltage and re.search(r"\bV_?OUT\b", cond, re.I):
        return
    # A local package cell overrides a vertically merged "unless otherwise noted" cell.
    for fragment in reversed(row.conditions):
        tags = set(re.findall(r"\b[A-Z]{3}\b", fragment)) & codes
        if tags:
            if drawing not in tags:
                return
            break
    ev = _citation(sheet, n, section, " / ".join(row.values) + " / UNIT", row.quote)

    def take(col, name, unit, condition=cond):
        param = _row_parameter(row, col, name, unit, ev, condition or None)
        if not param or name in ambiguous:
            return
        previous = sheet.params.get(name)
        if previous and (previous.value != param.value or previous.condition != param.condition):
            # A different voltage grade/test condition cannot overwrite an earlier row.
            ambiguous.add(name)
            del sheet.params[name]
        else:
            sheet.params[name] = param

    vin = re.search(r"\bVIN\b|\b(?:INPUT(?: SUPPLY)?|SUPPLY) VOLTAGE\b", label)
    if group == _ABS:
        if vin and not re.search(r"\b(?:ENABLE|OUTPUT|VEN|VOUT)\b", label):
            take("MAX", "vin_abs_max", "V")
    elif "operating" in group:
        if re.search(r"\b(?:VEN|ENABLE)\b", label):
            return
        if vin:
            take("MIN", "vin_rec_min", "V")
            take("MAX", "vin_rec_max", "V")
        elif re.search(r"\bIOUT\b|\bOUTPUT CURRENT\b", label):
            take("MAX", "iout_max", "mA")
        elif re.search(r"\bTJ\b|\bJUNCTION TEMPERATURE\b", label):
            take("MIN", "tj_min", "°C")
            take("MAX", "tj_max", "°C")
        elif re.search(r"\bCOUT\b|OUTPUT CAPACIT(?:OR|ANCE)\b", label) and "ESR" not in label:
            if "EFFECTIVE" in label:
                take("MIN", "cout_min_uf", "uF", "effective minimum (inclusive)")
            else:
                take("MIN", "cout_nominal_min_uf", "uF", "recommended output capacitor value (nameplate)")
    else:
        if re.search(r"\b(?:VDO|DROPOUT VOLTAGE|DROP-OUT VOLTAGE)\b", label):
            if not voltage:
                return
            if temperature and not re.search(r"\bT_?J\b", cond, re.I):
                cond = (cond + ", " + temperature).strip(", ")
            for col in ("MAX", "TYP"):
                test = f"{cond}, {typical_at}" if col == "TYP" and typical_at else cond
                param = _row_parameter(row, col, "dropout_v", "V", ev, test)
                if param:
                    dropouts.append(param)
                    break
        elif re.search(r"\b(?:VHI|VIH|VEN\(HI\)|HIGH INPUT THRESHOLD|EN(?:ABLE)? (?:PIN )?HIGH)\b", label) or "VEN(HI)" in label:
            take("MIN", "ven_ih_min", "V")
        elif re.search(r"\b(?:VLO|VIL|LOW INPUT THRESHOLD|EN(?:ABLE)? (?:PIN )?LOW)\b", label) or "VEN(LOW)" in label:
            take("MAX", "ven_il_max", "V")


def _effective_cap(sheet, n, text, pin_section):
    flat = _clean(text)
    patterns = [
        (rf"Effective output capacitance of\s+({_NUM})\s*([µμun]F)\s+minimum[^.]*?\bis required for stability\.", False),
        (rf"Make sure the effective capacitance at the pin is greater than\s+({_NUM})\s*([µμun]F)\.", True),
    ]
    for pattern, strict in patterns:
        m = re.search(pattern, flat, re.I)
        if not m:
            continue
        # The TLV footnote covers input AND output. An input-only footnote cannot qualify COUT.
        if strict and not re.search(r"input and output capacitance", flat[max(0, m.start() - 250):m.start()], re.I):
            continue
        title = next((_clean(s) for s in text.splitlines() if _PIN_TITLE.match(_clean(s))), "")
        heading = next((_clean(s) for s in text.splitlines() if _SPEC_HEADING.fullmatch(_clean(s))
                        and _REC in _clean(s).lower()), title)
        if not heading:
            continue
        marks = re.findall(r"(?:^|\s)\((\d+)\)\s", flat[:m.start()] + " ")
        clause = "footnote" + (f" ({marks[-1]})" if marks else "")
        if title and heading == title:
            clause = f"{title}, {clause}"
            heading = pin_section or title
        start = flat.rfind("Make sure the nominal input and output capacitance", 0, m.start()) if strict else -1
        quote = flat[start:m.end()] if start >= 0 else m[0]
        ev = _citation(sheet, n, heading, clause, quote)
        val = quantity_in(float(m[1]), m[2], "uF")
        if val is not None:
            sheet.params["cout_min_uf"] = _parameter("cout_min_uf", val, "uF", MIN, ev,
                                                     "effective > minimum" if strict else "effective >= minimum")


def _read_tables(doc, pages, sheet, style, drawing, codes):
    dropouts = []
    ambiguous = set()
    pinouts = []
    pin_section = ""
    single_package = (len(codes) == 1 if drawing else
                      len({m[0].upper() for page_text in pages for m in _COMMON_PACKAGE.finditer(page_text)}) == 1)
    for n, text in enumerate(pages, 1):
        lines = [_clean(s) for s in text.splitlines()]
        pin_section = next((s for s in lines if re.fullmatch(
            r"(?:\d+(?:\.\d+)*\.?\s+)?Pin (?:Configuration and Functions|Descriptions?)", s, re.I)), pin_section)
        relevant = any(_SPEC_HEADING.fullmatch(s) for s in lines)
        pin_title = next((s for s in lines if _PIN_TITLE.match(s)), "")
        if not relevant and not pin_title:
            continue
        _effective_cap(sheet, n, text, pin_section)
        page = doc[n - 1]
        words = page.get_text("words")
        tables = page.find_tables().tables
        parsed = []
        for table in tables:
            before = page.get_text("text", clip=(0, 0, page.rect.width, table.bbox[1]), sort=True)
            previous = [_clean(s) for s in before.splitlines() if s.strip()]
            caption = next((s for s in reversed(previous) if _PIN_TITLE.match(s)), "")
            if caption:
                pins = _pin_table(sheet, table, words, n, caption, style, drawing, single_package)
                if pins:
                    if pin_section:
                        ev = pins[1].evidence
                        ev.section = pin_section
                        ev.table_or_clause = f"{caption}, {ev.table_or_clause}"
                    pinouts.append(pins)
            heading = next((s for s in reversed(previous) if _SPEC_HEADING.fullmatch(s)
                            or re.match(r"^\d+(?:\.\d+)+\s+[A-Z]", s)), "")
            if not _SPEC_HEADING.fullmatch(heading):
                continue
            heading_index = max(i for i, line in enumerate(previous) if line == heading)
            intro = " ".join(previous[heading_index + 1:])
            temp = re.search(r"TJ\s*=\s*[−–+-]?\d+\s*(?:℃|°C)\s+to\s*[+]?\d+\s*(?:℃|°C)", intro, re.I)
            typical = re.search(r"(?:all )?typical values (?:are )?at TJ\s*=\s*[+−–-]?\d+\s*(?:℃|°C)", intro, re.I)
            rows = list(_ruled_rows(table, words))
            if rows:
                parsed.append(table.bbox)
            for row in rows:
                _read_row(sheet, n, heading, row, drawing, codes, temp[0] if temp else "",
                          typical[0] if typical else "", dropouts, ambiguous)
        if relevant:
            outside = [w for w in words if not any(x0 <= (w[0] + w[2]) / 2 < x1
                       and y0 <= (w[1] + w[3]) / 2 < y1 for x0, y0, x1, y1 in parsed)]
            for section, row in _plain_rows(outside):
                _read_row(sheet, n, section, row, drawing, codes, "", "", dropouts, ambiguous)
        if single_package and pin_title and style:
            pins = _plain_pin_table(sheet, words, n)
            if pins:
                pinouts.append(pins)
    if pinouts and all(pins == pinouts[0][0] for pins, _ in pinouts):
        sheet.pinout, sheet.params["pinout"] = pinouts[0]
    if dropouts:
        low, high = sheet.params.get("tj_min"), sheet.params.get("tj_max")

        def coverage(p):
            limits = dropout_temperature(p.condition or "")
            full_range = limits and low and high and limits[0] <= low.value and limits[1] >= high.value
            return (p.value_type == MAX, bool(full_range), dropout_current_ma(p.condition or "") or 0, p.value)

        sheet.params["dropout_v"] = max(dropouts, key=coverage)


def extract_datasheet(pdf_path: str | Path, part_number: str, *,
                      evidence_json: str | Path | None = None) -> DeviceSpecSheet:
    """Read the supplied PDF for one MPN. Unlisted suffixes never prove orderability or a pin map."""
    path = Path(pdf_path)
    part = part_number.strip().upper()
    if not part:
        raise ValueError("part_number is empty")
    sheet = DeviceSpecSheet(part_number=part, datasheet_file=str(path))
    gaps = []
    if not path.is_file():
        gaps.extend(("datasheet_file", "part_number"))
    else:
        try:
            with fitz.open(path) as doc:
                pages = [] if doc.needs_pass else [p.get_text("text", sort=True) for p in doc]
                if not pages:
                    gaps.append("datasheet_file")
                front = "\n".join(pages[:2])
                meta = doc.metadata or {}
                revision = re.search(r"\bS[A-Z]{3}\d{3,}[A-Z]*\b", front + "\n" + str(meta.get("keywords", "")))
                if not revision:
                    revision = re.search(r"\bRev(?:ision)?\.?\s+[A-Z0-9]+(?:\.\d+)*\b", front, re.I)
                sheet.doc_revision = revision[0] if revision else None
                if re.search(r"Texas Instruments", front + str(meta.get("author", "")), re.I):
                    sheet.manufacturer = "Texas Instruments"
                else:
                    maker = re.search(r"^[ \t]*(?:Manufacturer:|Manufactured by)\s*([^\n]+)", front, re.I | re.M)
                    sheet.manufacturer = _clean(maker[1]) if maker else None
                verified, family, style, drawing, codes = _order_information(sheet, pages)
                if not verified:
                    gaps.append("part_number")
                if verified or family:
                    _read_tables(doc, pages, sheet, style, drawing, codes)
        except (fitz.FileDataError, OSError):
            gaps.extend(("datasheet_file", "part_number"))
    _finish(sheet, gaps)
    return load_evidence_json(evidence_json, base=sheet) if evidence_json is not None else sheet


def load_evidence_json(path: str | Path, base: DeviceSpecSheet | None = None) -> DeviceSpecSheet:
    """Load curated evidence or overlay full cited entries for the same part and revision.

    The JSON uses DeviceSpecSheet field names. A pinout/package override supplies
    its matching pinout/package_pin_count citation. The caller owns the source
    transcription. A changed or newly supplied entry records its overlay filename
    in table_or_clause. Numeric-only edits cannot inherit old quotes.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("part_number"), str):
        raise ValueError("JSON evidence requires part_number")
    part = data["part_number"].strip().upper()
    if not part or base and base.part_number.upper() != part:
        raise ValueError("JSON evidence part_number mismatch")
    if base and base.doc_revision and data.get("doc_revision", base.doc_revision) != base.doc_revision:
        raise ValueError("JSON evidence doc_revision mismatch")
    incoming = data.get("params", {})
    for field, key in (("package", "package_pin_count"), ("pinout", "pinout")):
        if data.get(field) and (not base or data[field] != getattr(base, field)) and key not in incoming:
            raise ValueError(f"JSON {field} requires params.{key} with a citation")
    merged = base.model_dump() if base else {}
    merged.update(data)
    merged["part_number"] = part
    merged["params"] = {**(base.params if base else {}), **incoming}
    sheet = DeviceSpecSheet.model_validate(merged)
    for key in incoming:
        p = sheet.params[key]
        ev = p.evidence
        if (p.name != key or ev.part_number.upper() != part or ev.page < 1 or not ev.section.strip()
                or not ev.quote.strip() or not ev.datasheet_file.strip()
                or sheet.doc_revision and ev.doc_revision != sheet.doc_revision):
            raise ValueError(f"Invalid JSON evidence for {key}: check part, revision, page, section and quote")
        values = [v for v in (p.value, p.min_value, p.max_value) if v is not None]
        if (key != "pinout" and not values) or not all(math.isfinite(v) for v in values):
            raise ValueError(f"JSON evidence for {key} requires a finite value")
        if base is not None and p != base.params.get(key):
            marker = f"[JSON: {Path(path).name}]"
            if marker not in (ev.table_or_clause or ""):
                ev.table_or_clause = f"{ev.table_or_clause or ''} {marker}".strip()
    # A missing file/ordering entry can be supplied by a curated, cited orderable entry.
    gaps = set(base.missing_fields if base else ()) - set(incoming)
    gaps.difference_update(k for k in data if data[k] and k != "part_number")
    if "package_pin_count" in incoming:
        gaps.discard("part_number")
    gaps.update(data.get("missing_fields", ()))
    return _finish(sheet, sorted(gaps))

