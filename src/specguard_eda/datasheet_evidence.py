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
    r"(?:\s*\((?:continued|cont\.|note \d+)\))?$", re.I,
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
    "A": ("A", 1), "mA": ("A", 1e-3), "uA": ("A", 1e-6),
    "W": ("W", 1), "mW": ("W", 1e-3),
    "Ω": ("Ω", 1), "mΩ": ("Ω", 1e-3), "kΩ": ("Ω", 1e3), "MΩ": ("Ω", 1e6),
    "F": ("F", 1), "mF": ("F", 1e-3), "uF": ("F", 1e-6), "nF": ("F", 1e-9), "pF": ("F", 1e-12),
    "Hz": ("Hz", 1), "kHz": ("Hz", 1e3), "MHz": ("Hz", 1e6), "GHz": ("Hz", 1e9),
    "°C": ("°C", 1), "°C/W": ("°C/W", 1),
}


def _unit_definition(unit: str):
    symbol = unit.strip().translate(_DASH).replace("Ω", "Ω").replace("Ohm", "Ω").replace("ohm", "Ω")
    return _UNIT_FACTORS.get(symbol)


def base_unit(unit: str) -> str | None:
    definition = _unit_definition(unit)
    return definition[0] if definition else None


def quantity_in(value: float | None, unit: str, target: str) -> float | None:
    """Convert a finite scalar between recognized units of the same dimension."""
    source, dest = _unit_definition(unit), _unit_definition(target)
    if value is None or not math.isfinite(value) or not source or not dest or source[0] != dest[0]:
        return None
    result = float(Decimal(str(value)) * Decimal(str(source[1])) / Decimal(str(dest[1])))
    return result if math.isfinite(result) else None


def rated_load_current(text: str) -> tuple[float, SpecValueType, str] | None:
    """Read a stated continuous load capability or regulator nameplate rating in mA."""
    match = re.search(rf"\bdelivers a guaranteed\s+({_NUM})\s*(mA|A)\s*\(min\.\)\s+continuous load current\.", text)
    kind = MIN
    if not match:
        match = re.fullmatch(rf"({_NUM})\s*(mA|A),\s*[^.\n]+LDO Regulator", text)
        kind = NOM
    if match:
        current = quantity_in(float(match[1]), match[2], "mA")
        if current is not None:
            return current, kind, match[0]
    return None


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
            template = re.search(r"\b([A-Z][A-Z0-9]+)[ \t]*xx(?:\(x\))?(P?)yyyz", text)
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


def _table_headers(table, words):
    return {cell: _words_text(_in_rect(words, cell)) for cell in table.rows[0].cells if cell}


def _ruled_rows(table, words, *, continued_headers=None, literal_quotes=False):
    """TI often draws a single box across MIN/TYP/MAX. Split by the *header* x bounds.
    Use the source cells covering the row centre for vertically merged labels, conditions and units.
    """
    headers = continued_headers or _table_headers(table, words)
    cols = {_col(name): cell for cell, name in headers.items() if _col(name)}
    if "UNIT" not in cols or not ({"MIN", "MAX", "TYP"} & cols.keys()):
        return
    value_start = min(c[0] for c in cols.values())
    condition_start = next((c[0] for c, h in headers.items() if "condition" in h.lower()), value_start)
    bounds = {key: [cell[0], cell[2]] for key, cell in cols.items()}
    if not continued_headers:
        # Some right-aligned headings and their values overhang the drawn column border.
        ordered = sorted(cols, key=lambda key: cols[key][0])
        for left, right in zip(ordered, ordered[1:]):
            ink = _in_rect(words, cols[left])
            edge = max(bounds[right][0], max(w[2] for w in ink))
            bounds[left][1] = bounds[right][0] = edge
    cells = sorted(table.cells)
    contents = {}

    def cell_text(cell):
        if cell not in contents:
            contents[cell] = _words_text(_in_rect(words, cell))
        return contents[cell]

    data_rows = table.rows if continued_headers else table.rows[1:]
    starts = [r.bbox[1] for r in data_rows] + [table.bbox[3]]
    for top, bottom in zip(starts, starts[1:]):
        mid = (top + bottom) / 2
        active = [c for c in cells if c[1] <= mid < c[3]]
        label = " ".join(cell_text(c) for c in active if c[0] < condition_start - 1).strip()
        conditions = [cell_text(c) for c in active if condition_start - 1 <= c[0] < value_start - 1]
        values = {k: _words_text(_in_rect(words, (left, top, right, bottom)))
                  for k, (left, right) in bounds.items() if k != "UNIT"}
        ux = (cols["UNIT"][0] + cols["UNIT"][2]) / 2
        unit = next((_words_text(_in_rect(words, (bounds["UNIT"][0], c[1], c[2], c[3])))
                     for c in active if c[0] <= ux < c[2]), "")
        if literal_quotes:
            printed = _in_rect(words, (table.bbox[0], top, table.bbox[2], bottom))
            quote = "\n".join(_words_text(line) for line in _line_words(printed))
        else:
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
    if complete and all(v.strip() for v in pinout.values()):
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
        pin_columns = [k for k, label in enumerate(labels)
                       if label.split("(")[0] not in ("TYPE", "I/O", "DESCRIPTION")]
        quotes = [" ".join(hwords[k][4] for k in pin_columns)]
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
            quotes.append(" ".join(column(rowwords, k) for k in pin_columns).strip())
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


def _read_row(sheet, n, section, row, drawing, codes, temperature, typical_at, dropouts, ambiguous,
              *, clause="", dropout_notes=None):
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
    columns = " / ".join(row.values) + " / UNIT"
    ev = _citation(sheet, n, section, f"{clause}, {row.label}, {columns}" if clause else columns, row.quote)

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
            if dropout_notes and dropout_current_ma(cond) is None:
                marker = re.search(r"dropout voltage\s*\((\d+)\)", row.label, re.I)
                if marker and marker[1] in dropout_notes:
                    page, note = dropout_notes[marker[1]]
                    if n <= page <= n + 1:
                        cond += f", {note}"
                        ev.table_or_clause += f", P.{page} ({marker[1]})"
            for col in ("MAX", "TYP"):
                test = f"{cond}, {typical_at}" if col == "TYP" and typical_at else cond
                param = _row_parameter(row, col, "dropout_v", "V", ev, test)
                if param:
                    dropouts.append(param)
                    break
        elif re.search(r"\bMAXIMUM OUTPUT CURRENT\b", label):
            take("TYP", "iout_max", "mA")
        elif re.search(r"\b(?:VHI|VIH|VCEH|VEN\(HI\)|HIGH INPUT THRESHOLD|EN(?:ABLE)? (?:PIN )?HIGH)\b", label) or "VEN(HI)" in label:
            take("MIN", "ven_ih_min", "V")
        elif re.search(r"\b(?:VLO|VIL|VCEL|LOW INPUT THRESHOLD|EN(?:ABLE)? (?:PIN )?LOW)\b", label) or "VEN(LOW)" in label:
            take("MAX", "ven_il_max", "V")


def _effective_cap(sheet, n, text, pin_section):
    flat = _clean(text)
    patterns = [
        (rf"Effective output capacitance of\s+({_NUM})\s*([µμun]F)\s+minimum"
         rf"(?:\s+and\s+{_NUM}\s*[µμun]F\s+maximum)?\s+(?:is\s+)?required for stability\.", False),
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


def _cell_grid(table, words):
    """Expand actual merged PDF cells at each row/column intersection. Empty cells stay empty."""
    cells = {c: _words_text(_in_rect(words, c)) for c in table.cells}
    edges = sorted({c[0] for c in cells} | {table.bbox[2]})
    centres = [(a + b) / 2 for a, b in zip(edges, edges[1:])]
    tops = [r.bbox[1] for r in table.rows] + [table.bbox[3]]
    grid = []
    for top, bottom in zip(tops, tops[1:]):
        y = (top + bottom) / 2
        active = [c for c in cells if c[1] <= y < c[3]]
        grid.append([next((cells[c] for c in active if c[0] <= x < c[2]), "") for x in centres])
    return grid


def _thermal_metric(sheet, table, words, n, section, drawing):
    if not drawing:
        return
    grid = _cell_grid(table, words)
    for header in grid:
        if not any("THERMAL METRIC" in s for s in header) or "UNIT" not in header:
            continue
        col = next((i for i, s in enumerate(header) if s.split()[:1] == [drawing]), None)
        if col is None:
            return
        for row in grid:
            if "Junction-to-ambient thermal resistance" not in row or row[header.index("UNIT")] != "°C/W":
                continue
            if "PCB" in header and row[header.index("PCB")] != "JEDEC":
                continue
            if re.fullmatch(_NUM, row[col]):
                basis = "JEDEC" if "PCB" in header else ""
                condition = " ".join(filter(None, (drawing, basis)))
                # Quote the printed metric row in column order. The merged PCB and unit
                # cells can be printed several lines away, so identify them in the clause.
                start = row.index("Junction-to-ambient thermal resistance")
                quote = " ".join(row[start - 1:header.index("UNIT")])
                ev = _citation(sheet, n, section, f"{condition}, {header[col]}, °C/W", quote)
                sheet.params["rtheta_ja"] = _parameter("rtheta_ja", float(row[col]), "°C/W", NOM, ev, condition)
            return


def _read_tables(doc, pages, sheet, style, drawing, codes):
    dropouts = []
    ambiguous = set()
    pinouts = []
    pin_section = ""
    dropout_notes = {}
    for n, page_text in enumerate(pages, 1):
        for m in re.finditer(r"(?m)^[ \t]*\((\d+)\)[ \t]+(Dropout is measured[^\n]+)", page_text, re.I):
            if dropout_current_ma(m[2]) is not None:
                dropout_notes[m[1]] = n, _clean(m[2])
    single_package = (len(codes) == 1 if drawing else
                      len({m[0].upper() for page_text in pages for m in _COMMON_PACKAGE.finditer(page_text)}) == 1)
    for n, text in enumerate(pages, 1):
        lines = [_clean(s) for s in text.splitlines()]
        pin_section = next((s for s in lines if re.fullmatch(
            r"(?:\d+(?:\.\d+)*\.?\s+)?Pin (?:Configuration and Functions|Descriptions?)", s, re.I)), pin_section)
        relevant = any(_SPEC_HEADING.fullmatch(s) for s in lines)
        pin_title = next((s for s in lines if _PIN_TITLE.match(s)), "")
        thermal = next((s for s in lines if re.fullmatch(r"(?:[\d.]+ )?Thermal Information", s, re.I)), "")
        if not relevant and not pin_title and not thermal:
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
                            or (thermal and s == thermal) or re.match(r"^\d+(?:\.\d+)+\s+[A-Z]", s)), "")
            if thermal and heading == thermal:
                _thermal_metric(sheet, table, words, n, thermal, drawing)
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
                          typical[0] if typical else "", dropouts, ambiguous, dropout_notes=dropout_notes)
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
    _choose_dropout(sheet, dropouts)


def _choose_dropout(sheet, dropouts):
    if dropouts:
        low, high = sheet.params.get("tj_min"), sheet.params.get("tj_max")

        def coverage(p):
            limits = dropout_temperature(p.condition or "")
            full_range = limits and low and high and limits[0] <= low.value and limits[1] >= high.value
            return (p.value_type == MAX, bool(full_range), dropout_current_ma(p.condition or "") or 0, p.value)

        sheet.params["dropout_v"] = max(dropouts, key=coverage)


def _document_identity(front, meta):
    if re.search(r"\bDiodes Incorporated\b", front, re.I):
        maker = "Diodes Incorporated"
        revision = re.search(r"\bDS\d+\s+Rev\.\s*[\w.]+\s*-\s*[\w.]+", front, re.I)
    elif re.search(r"\bRichtek Technology Corporation\b", front, re.I):
        maker = "Richtek"
        revision = re.search(r"\bDS\d+-\d+\b", front)
    elif re.search(r"\bmicrone\.com\.cn\b", front, re.I):
        maker = "Microne"
        revision = re.search(r"\bV\d+(?:\.\d+)*\b(?=[ \t]+www\.microne\.com\.cn)", front, re.I)
    else:
        if re.search(r"Texas Instruments", front + str(meta.get("author", "")), re.I):
            maker = "Texas Instruments"
        else:
            m = re.search(r"^[ \t]*(?:Manufacturer:|Manufactured by)\s*([^\n]+)", front, re.I | re.M)
            maker = _clean(m[1]) if m else None
        revision = re.search(r"\bS[A-Z]{3}\d{3,}[A-Z]*\b", front + "\n" + str(meta.get("keywords", "")))
        if not revision:
            revision = re.search(r"\bRev(?:ision)?\.?\s+[A-Z0-9]+(?:\.\d+)*\b", front, re.I)
    return maker, _clean(revision[0]) if revision else None


def _ordered_package(sheet, package, ev):
    # SOT25 is the Diodes name for SOT-23-5. All other supported names print the pin count.
    count = (re.fullmatch(r"SOT2(\d)", package) or
             re.fullmatch(r"(?:T?SOT-?\d+|SC-\d+|MSOP|SO)-(\d+)", package))
    if not count:
        return False
    sheet.package = package
    sheet.params["package_pin_count"] = _parameter("package_pin_count", int(count[1]), "pins", NOM, ev)
    return True


def _catalog_order(doc, pages, sheet):
    """Diodes orderable table and Microne Selection Guide, including vertically merged package cells."""
    micro = sheet.manufacturer == "Microne"
    heading, part_col, volt_col = (("Selection Guide", "product series", "output voltage") if micro else
                                   ("Ordering Information", "part number", "condition"))
    # The Selection Guide diagram labels the optional final "-N" as Product Category.
    # The adjacent voltage/package table lists the exact base MPN including the environment mark.
    part = sheet.part_number.removesuffix("-N") if micro else sheet.part_number
    for n, page_text in enumerate(pages, 1):
        if not any(s.strip() == heading for s in page_text.splitlines()):
            continue
        page = doc[n - 1]
        words = page.get_text("words")
        for table in page.find_tables().tables:
            grid = _cell_grid(table, words)
            header = [s.lower() for s in grid[0]]
            if not {part_col, volt_col, "package"} <= set(header):
                continue
            for row in grid[1:]:
                if row[header.index(part_col)].upper() != part:
                    continue
                volts = re.fullmatch(rf"({_NUM})\s*V(?:\(\w+\))?", row[header.index(volt_col)])
                package = row[header.index("package")]
                clause = " / ".join(grid[0])
                if micro and sheet.part_number != part:
                    clause += ", Product Category -N"
                quote = (" ".join(row) if micro else
                         " ".join(row[header.index(volt_col):header.index(part_col) + 1]))
                ev = _citation(sheet, n, heading, f"{clause}, {package}", quote)
                package_ev = ev
                if not micro:
                    # The vertical Package cell covers multiple MPN rows. The order-code
                    # legend independently prints the exact code and package together.
                    for option in re.finditer(rf"\b(\w+)\s*:\s*{re.escape(package)}\b", page_text):
                        if part.partition("-")[0].endswith(option[1]):
                            package_ev = _citation(sheet, n, heading, f"Package / {part}", _clean(option[0]))
                            break
                if not volts or not _ordered_package(sheet, package, package_ev):
                    return None
                sheet.params["vout_nom"] = _parameter("vout_nom", float(volts[1]), "V", NOM, ev)
                if micro:
                    grade = re.match(r"[A-Z]+\d+[A-Z]\d+", part)
                    return grade[0] if grade else None
                family = re.match(r"[A-Z]+\d+", part)
                return f"{family[0]}-{volts[1]}" if family else None
    return None


def _richtek_voltage(code, block):
    options = {k: Decimal(v) for k, v in re.findall(rf"(?m)^\s*(\w+)\s*:\s*({_NUM})V\s*$", block)}
    if code in options:
        return options[code], next(_clean(s) for s in block.splitlines() if re.match(rf"^\s*{code}\s*:", s))
    span = re.search(rf"\(({_NUM})V to ({_NUM})V with ({_NUM})V step is available\)", block)
    if not span or not code.isdigit():
        return None
    low, high, step = map(Decimal, span.groups())
    anchors = {int(k): v for k, v in options.items() if k.isdigit()}
    if step <= 0 or low not in anchors.values() or high not in anchors.values():
        return None
    first = min(anchors)
    if any(value != low + (i - first) * step for i, value in anchors.items()):
        return None
    value = low + (int(code) - first) * step
    if low <= value <= high:
        return value, _clean(block)
    return None


def _richtek_order(doc, pages, sheet):
    for n, text in enumerate(pages, 1):
        if "Ordering Information" not in text:
            continue
        blocks = [b[4].strip() for b in doc[n - 1].get_text("blocks")]
        prefix = next((b for b in blocks if re.fullmatch(r"[A-Z]+\d+-", b)), None)
        if not prefix:
            continue
        part = re.fullmatch(re.escape(prefix) + r"(\d[A-Z\d])([A-Z])([A-Z]\w*)", sheet.part_number)
        if not part:
            continue
        pkg = next((b for b in blocks if b.startswith("Package Type\n")), "")
        lead = next((b for b in blocks if b.startswith("Lead Plating System\n")), "")
        voltage = next((b for b in blocks if b.startswith("Output Voltage\n")), "")
        package = re.search(rf"(?m)^\s*{part[3]}\s*:[ \t]*(\S+)", pkg)
        finish = re.search(rf"(?m)^\s*{part[2]}\s*:[ \t]*(.+)", lead)
        output = _richtek_voltage(part[1], voltage)
        if not (package and finish and output):
            continue
        ev = _citation(sheet, n, "Ordering Information", f"Package Type / {_clean(finish[0])}", _clean(package[0]))
        if _ordered_package(sheet, package[1], ev):
            value, quote = output
            ev = _citation(sheet, n, "Ordering Information", f"Output Voltage / {part[1]}", quote)
            sheet.params["vout_nom"] = _parameter("vout_nom", float(value), "V", NOM, ev)
            return prefix[:-1]
    return None


def _microne_pins(sheet, table, words, n, before):
    family = next((s for s in reversed(before) if re.match(r"^\w+XX\w*", s)), "")
    if not any(sheet.part_number.startswith(s.split("XX")[0]) for s in family.split() if "XX" in s):
        return
    grid = _cell_grid(table, words)
    if len(grid) < 3 or "Pin Name" not in grid[0]:
        return
    columns = [i for i, v in enumerate(grid[1]) if sheet.package in v.split("/")]
    if len(columns) != 1:
        return
    col, = columns
    names = grid[0].index("Pin Name")
    pins = {r[col]: r[names] for r in grid[2:] if r[col].isdigit()}
    quotes = [" ".join(r) for r in grid[2:]]
    result = _pin_evidence(sheet, pins, quotes, n, "Pin Assignment", f"{family}, {grid[1][col]}")
    if result:
        sheet.pinout, sheet.params["pinout"] = result


def _diodes_pin_diagram(words, caption, views):
    """The SOT25 numeric pin table omits NC. Read the numbered top view itself."""
    cx = (caption[0] + caption[2]) / 2
    above = [v for v in views if v.y1 <= caption[1] and v.x0 <= cx <= v.x1]
    if not above:
        return
    view = max(above, key=lambda r: r.y1)
    centre = (view.x0 + view.x1) / 2
    neighbours = [abs((v.x0 + v.x1) / 2 - centre) for v in views if v != view and abs(v.y0 - view.y0) < 2]
    if not neighbours:
        return
    radius = min(neighbours) / 2
    lines = _line_words(_in_rect(words, (centre - radius, view.y1, centre + radius, caption[1])))
    quotes = [_words_text(line) for line in lines]
    pairs = []
    for line in quotes:
        for m in re.finditer(r"\b([A-Z][A-Z0-9/]*) (\d+)\b|\b(\d+) ([A-Z][A-Z0-9/]*)\b", line):
            pairs.append((m[2] or m[3], m[1] or m[4]))
    return pairs, quotes, "(Top View)"


def _richtek_pin_diagram(page, words, caption, views):
    above = [v.y1 for v in views if v.y1 < caption[1]]
    if not above:
        return
    rect = fitz.Rect(caption[0], max(above), caption[2], caption[1])
    lines = _line_words(_in_rect(words, rect))
    if len(lines) != 4:
        return
    # In the SOT drawing pin 1 is a filled triangular orientation mark, not a numeral.
    marks = []
    for d in page.get_drawings():
        if d["fill"] is None or not rect.contains(d["rect"]):
            continue
        edges = d["items"]
        if len(edges) == 3 and all(e[0] == "l" for e in edges):
            vertices = {tuple(point) for _, a, b in edges for point in (a, b)}
            if len(vertices) == 3:
                marks.append(d["rect"])
    pairs = []
    for labels, numbers in ((lines[0], lines[1]), (lines[3], lines[2])):
        for w in labels:
            if not re.fullmatch(r"[A-Z][A-Z0-9/]*", w[4]):
                return
            aligned = [v[4] for v in numbers if v[4].isdigit() and w[0] <= (v[0] + v[2]) / 2 <= w[2]]
            aligned.extend("1" for mark in marks if w[0] <= mark.x1 <= w[2]
                           and numbers[0][1] <= mark.y1 <= numbers[0][3])
            if len(aligned) != 1:
                return
            pairs.append((aligned[0], w[4]))
    return pairs, [_words_text(line) for line in lines], "(TOP VIEW), pin 1 orientation mark"


def _diagram_pins(sheet, page, n, section):
    words = page.get_text("words")
    views = page.search_for("(Top View)")
    for caption in words:
        if sheet.package not in caption[4].split("/"):
            continue
        parsed = (_diodes_pin_diagram(words, caption, views) if section == "Pin Assignments"
                  else _richtek_pin_diagram(page, words, caption, views))
        if parsed:
            pairs, quotes, view = parsed
            pins = dict(pairs)
            if len(pins) == len(pairs) == sheet.params["package_pin_count"].value:
                result = _pin_evidence(sheet, pins, quotes, n, section, f"{caption[4]}, {view}")
                if result:
                    sheet.pinout, sheet.params["pinout"] = result
                    return


def _single_ratings(sheet, table, words, n, section):
    grid = _cell_grid(table, words)
    header = [v.lower().rstrip("s") for v in grid[0]]
    if not {"parameter", "rating", "unit"} <= set(header):
        return
    ic, iu = header.index("rating"), header.index("unit")
    for row in grid[1:]:
        label, unit = row[header.index("parameter")], row[iu]
        if label in ("Power Supply Voltage", "Input Voltage") and unit == "V" and re.fullmatch(_NUM, row[ic]):
            quote = " ".join(dict.fromkeys(v for v in row if v))
            ev = _citation(sheet, n, section, label, quote)
            sheet.params["vin_abs_max"] = _parameter("vin_abs_max", float(row[ic]), unit, MAX, ev)
        if ("Junction to Ambient" in label and unit == "°C/W" and row[ic] == sheet.package
                and ic + 1 < iu and re.fullmatch(_NUM, row[ic + 1])):
            ev = _citation(sheet, n, section, f"{label}, {unit}", " ".join(row[ic:ic + 2]))
            sheet.params["rtheta_ja"] = _parameter("rtheta_ja", float(row[ic + 1]), unit, NOM, ev,
                                                  f"{sheet.package}, {label}")


def _listed_ratings(sheet, n, text):
    """Richtek prints separate dotted-leader lists for stress and operating limits."""
    section = ""
    thermal = ""
    for raw in text.splitlines():
        line = _clean(raw).lstrip("\uf06c")
        heading = _SPEC_HEADING.fullmatch(line)
        if heading:
            section = line
        if line.startswith("Package Thermal Resistance"):
            thermal = line
        pair = re.fullmatch(r"(.+?)\s*-{3,}\s*(.+)", line)
        if not section or not pair:
            continue
        label, tail = pair[1].strip(), pair[2].translate(_DASH)
        value = re.fullmatch(rf"({_NUM})\s*(V|°C/W|°C)(?:\s+to\s+({_NUM})\s*\2)?", tail)
        if not value:
            continue
        ev = _citation(sheet, n, section, label, line)
        low, unit, high = value.groups()
        if _ABS in section.lower():
            if label == "Supply Input Voltage" and unit == "V" and not high:
                sheet.params["vin_abs_max"] = _parameter("vin_abs_max", float(low), unit, MAX, ev)
            packages, _, metric = label.partition(",")
            if thermal and sheet.package in packages.split("/") and metric.strip() == "θJA" and unit == "°C/W" and not high:
                ev.table_or_clause = thermal
                sheet.params["rtheta_ja"] = _parameter("rtheta_ja", float(low), unit, NOM, ev, label)
        elif _REC in section.lower() and high:
            bounds = {("Supply Input Voltage", "V"): ("vin_rec_min", "vin_rec_max"),
                      ("Junction Temperature Range", "°C"): ("tj_min", "tj_max")}.get((label, unit))
            if bounds:
                sheet.params[bounds[0]] = _parameter(bounds[0], float(low), unit, MIN, ev)
                sheet.params[bounds[1]] = _parameter(bounds[1], float(high), unit, MAX, ev)


def _catalog_features(sheet, page, n):
    for block in page.get_text("blocks"):
        text = _clean(block[4])
        rating = rated_load_current(text)
        if rating:
            current, kind, quote = rating
            title, clause = ("Description", "continuous load current") if kind == MIN else (quote, "LDO Regulator")
            ev = _citation(sheet, n, title, clause, quote)
            sheet.params["iout_max"] = _parameter("iout_max", current, "mA", kind, ev)
        if sheet.manufacturer == "Microne":
            span = re.search(rf"(Operating Voltage Range)\s*:\s*({_NUM})V\s*[～~]\s*({_NUM})V", text)
            if span:
                ev = _citation(sheet, n, "Features", span[1], span[0])
                for key, val, kind in (("vin_rec_min", span[2], MIN), ("vin_rec_max", span[3], MAX)):
                    sheet.params[key] = _parameter(key, float(val), "V", kind, ev)
        elif sheet.manufacturer == "Richtek":
            cap = re.search(rf"Only\s+({_NUM})\s*([µμu]F) Output Capacitor Required for Stability", text)
            if cap:
                ev = _citation(sheet, n, "Features", "Output Capacitor", cap[0])
                sheet.params["cout_nominal_min_uf"] = _parameter("cout_nominal_min_uf", float(cap[1]), "uF", MIN,
                                                               ev, "recommended output capacitor (nameplate)")


def _read_catalog(doc, pages, sheet, grade):
    micro = sheet.manufacturer == "Microne"
    richtek = sheet.manufacturer == "Richtek"
    dropouts, ambiguous = [], set()
    continuation = None
    for n, text in enumerate(pages, 1):
        page = doc[n - 1]
        if "Features" in text:
            _catalog_features(sheet, page, n)
        pin_heading = "Pin Configuration" if richtek else "Pin Assignments"
        if not micro and pin_heading in text:
            _diagram_pins(sheet, page, n, pin_heading)
        headings = [_clean(s) for s in text.splitlines()]
        has_ratings = any(_SPEC_HEADING.fullmatch(s) for s in headings)
        if richtek and has_ratings:
            _listed_ratings(sheet, n, text)
        prior, continuation = continuation, None
        if not (has_ratings or prior or micro and ("Pin Assignment" in text or grade in text)):
            continue
        words = page.get_text("words")
        previous_bottom = 0
        for i, table in enumerate(page.find_tables().tables):
            continuation = None  # only the last table on the page can continue
            before = page.get_text(clip=(0, previous_bottom, page.rect.width, table.bbox[1]), sort=True)
            previous_bottom = table.bbox[3]
            lines = [_clean(s) for s in before.splitlines() if s.strip()]
            heading = next((s for s in reversed(lines) if _SPEC_HEADING.fullmatch(s)), "")
            if micro and "Pin Assignment" in text:
                _microne_pins(sheet, table, words, n, lines)
                continue
            if heading.lower().startswith(_ABS):
                _single_ratings(sheet, table, words, n, heading)
                continue
            if heading.lower() == _REC:
                for row in _ruled_rows(table, words, literal_quotes=True):
                    _read_row(sheet, n, heading, row, "", set(), "", "", dropouts, ambiguous)
                continue
            # Bind each electrical table to its printed grade. A repeated layout or another
            # grade on the same page is insufficient. A page break can split a single table.
            variant = next((s for s in reversed(lines) if re.match(r"^[\w.-]+\s+\(VIN\s*=", s, re.I)), "")
            ap_title = grade + " Electrical Characteristics"
            fresh = ((micro and variant.split()[:1] == [grade]) or
                     (richtek and heading == "Electrical Characteristics") or
                     (not micro and not richtek and any(s.startswith(ap_title + " ") for s in lines)))
            continued = i == 0 and prior and not (variant or heading)
            if not (fresh or continued):
                continue
            headers = _table_headers(table, words)
            use_previous = None
            if fresh:
                if not {"MIN", "TYP", "MAX", "UNIT"} <= {_col(v) for v in headers.values()}:
                    continue
                section = heading or "Electrical Characteristics"
                temp = re.search(r"\bTa\s*=\s*[+-]?\d+\s*(?:°C|OC)", before, re.I)
                typical = re.search(r"Typical\s+TA\s*=\s*[+-]?\d+\s*°C", before, re.I)
                temperature = temp[0] if temp and not typical else ""
                typical_at = typical[0] if typical else ""
                if micro or richtek:
                    continuation = section, temperature, typical_at, headers
            else:
                section, temperature, typical_at, last_headers = prior
                if "UNIT" not in {_col(v) for v in headers.values()}:
                    # Only inherit columns whose physical borders continue on this page.
                    borders = {round(c[0]) for c in table.cells}
                    if any(round(c[0]) not in borders for c, h in last_headers.items() if _col(h)):
                        continue
                    use_previous = last_headers
            for row in _ruled_rows(table, words, continued_headers=use_previous, literal_quotes=True):
                _read_row(sheet, n, section, row, "", set(), temperature, typical_at, dropouts, ambiguous,
                          clause=grade)
    _choose_dropout(sheet, dropouts)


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
                sheet.manufacturer, sheet.doc_revision = _document_identity(front, doc.metadata or {})
                if sheet.manufacturer in ("Diodes Incorporated", "Richtek", "Microne"):
                    grade = (_richtek_order(doc, pages, sheet) if sheet.manufacturer == "Richtek"
                             else _catalog_order(doc, pages, sheet))
                    if grade:
                        _read_catalog(doc, pages, sheet, grade)
                    else:
                        gaps.append("part_number")
                else:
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

