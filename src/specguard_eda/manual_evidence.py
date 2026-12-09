"""Apply engineer-declared evidence to private copies of the two grounded sheets."""
from __future__ import annotations

import math
import re

from .datasheet_evidence import quantity_in
from .models import DeviceSpecSheet, EngineerAttestation, RdsOnTier, SpecParameter, SpecValueType


class AttestedRdsOnTier(RdsOnTier, EngineerAttestation):
    """An engineer-verified resistance at one explicitly declared gate voltage."""


_MIN, _MAX, _NOM = SpecValueType.GUARANTEED_MIN, SpecValueType.GUARANTEED_MAX, SpecValueType.NOMINAL
_NUMERIC = {
    "ldo": {"cout_min_uf": ("uF", _MIN), "cout_nominal_min_uf": ("uF", _MIN),
            "tj_min": ("°C", _MIN), "tj_max": ("°C", _MAX), "rtheta_ja": ("°C/W", _MAX),
            "vin_rec_min": ("V", _MIN), "vin_rec_max": ("V", _MAX), "vin_abs_max": ("V", _MAX),
            "vout_nom": ("V", _NOM), "iout_max": ("mA", _MAX),
            "ven_ih_min": ("V", _MIN), "ven_il_max": ("V", _MAX)},
    "mosfet": {"vds_max": ("V", _MAX), "vgs_max": ("V", _MAX), "vgs_th_max": ("V", _MAX)},
}


def _number(value, field):
    if type(value) not in (int, float) or not (-math.inf < value < math.inf):
        raise ValueError(f"{field} 需要有限数值")
    try:
        return float(value)
    except OverflowError as exc:
        raise ValueError(f"{field} 数值过大") from exc


def _pinout(sheet, value, ev):
    if not isinstance(value, dict) or not value or not all(
        isinstance(k, str) and re.fullmatch(r"[1-9][0-9]*", k) and isinstance(v, str) and v.strip()
        for k, v in value.items()
    ):
        raise ValueError("pinout 需要逐脚编号与非空引脚功能")
    pins = {k: v.strip().upper() for k, v in value.items()}
    if any(pins.get(k) != v.strip().upper() for k, v in sheet.pinout.items()):
        raise ValueError("补录的脚序与已抽取的引脚定义冲突")
    count = sheet.params.get("package_pin_count")
    if count and count.value is not None and len(pins) != count.value:
        raise ValueError("补录的脚序数量与封装脚数不符")
    sheet.pinout = pins
    sheet.params["pinout"] = SpecParameter(name="pinout", value=len(pins), unit="pins", value_type=_NOM,
                                           condition=", ".join(f"{k}={v}" for k, v in pins.items()), evidence=ev)


def _rds_tier(sheet, value, gate, ev):
    if isinstance(value, dict):
        gate = value.get("vgs_test_v")
        value = value.get("rds_on_max_mohm")
    gate = _number(gate, "vgs_test_v")
    value = _number(value, "rds_on_max_mohm")
    if gate <= 0 or value <= 0:
        raise ValueError("保证档的栅压与导通电阻必须为正")
    same_gate = [t for t in sheet.rds_on_tiers if t.vgs_test_v == gate and t.rating_basis == _MAX]
    if any(t.rds_on_max_mohm != value for t in same_gate):
        raise ValueError("补录的导通电阻与已知栅压保证档冲突")
    tier = AttestedRdsOnTier(**ev.model_dump(), vgs_test_v=gate, rds_on_max_mohm=value, rating_basis=_MAX)
    sheet.rds_on_tiers.append(tier)
    sheet.params["rds_on_max_mohm"] = SpecParameter(name="rds_on_max_mohm", max_value=value, unit="mΩ",
                                                    value_type=_MAX, condition=f"VGS={gate:g} V", evidence=ev)
    sheet.missing_fields = [key for key in sheet.missing_fields if key not in ("rds_on_tiers", "rds_on_max")]


def _numeric(sheet, field, raw, unit, kind, ev):
    value = _number(raw, field)
    if field not in ("tj_min", "tj_max") and (value < 0 or field == "rtheta_ja" and value == 0):
        raise ValueError(f"{field} 的数值超出物理范围")
    previous = sheet.params.get(field)
    if previous and field not in sheet.missing_fields and previous.value_type != SpecValueType.TYPICAL:
        bound = previous.min_value if kind == _MIN else previous.max_value
        known = quantity_in(previous.value if bound is None else bound, previous.unit, unit)
        if known is not None and known != value:
            raise ValueError(f"{field} 与已知手册额定值冲突")
    condition = ev.quote
    if field == "cout_min_uf":
        condition = f"effective capacitance · {ev.quote}"
        if previous and previous.condition:
            condition += f" · {previous.condition}"
    sheet.params[field] = SpecParameter(name=field, unit=unit, value=value, value_type=kind,
                                        min_value=value if kind == _MIN else None,
                                        max_value=value if kind == _MAX else None, condition=condition, evidence=ev)


def apply_manual_overrides(original: DeviceSpecSheet, candidate: DeviceSpecSheet, category: str, overrides):
    if not isinstance(overrides, list):
        raise ValueError("manual_overrides 需要数组")
    if not overrides:
        return original, candidate, []
    sheets = {"original": original.model_copy(deep=True), "candidate": candidate.model_copy(deep=True)}
    warnings = []
    seen = set()
    for item in overrides:
        if not isinstance(item, dict):
            raise ValueError("每条补证需要 target、field、value 和核对说明 note")
        target, field, note = (item.get(k) for k in ("target", "field", "note"))
        if not isinstance(note, str) or not note.strip():
            raise ValueError("人工核对说明 note 必须是非空字符串")
        if not isinstance(target, str) or target not in sheets or not isinstance(field, str):
            raise ValueError("请选择 original 或 candidate 及对应的手册字段")
        if (target, field) in seen:
            raise ValueError(f"补证字段重复 {target}.{field}")
        seen.add((target, field))
        sheet = sheets[target]
        ev = EngineerAttestation(part_number=sheet.part_number, doc_revision=sheet.doc_revision, quote=note)
        value = item.get("value")
        if field == "pinout":
            _pinout(sheet, value, ev)
        elif category == "mosfet" and field == "rds_on_max_mohm":
            _rds_tier(sheet, value, item.get("vgs_test_v"), ev)
        elif field in _NUMERIC[category]:
            _numeric(sheet, field, value, *_NUMERIC[category][field], ev)
        else:
            raise ValueError(f"该品类不支持补录字段 {field}")
        sheet.missing_fields = [key for key in sheet.missing_fields if key != field]
        warnings.append(f"已采纳工程师人工核对补证：{target}.{field}（依据：{ev.quote}）")
    return sheets["original"], sheets["candidate"], warnings
