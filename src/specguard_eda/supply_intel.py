"""Offline reference pricing & stock catalog loader (honest snapshot + user JSON/CSV).

Supply-chain metadata NEVER overrides electrical PASS/REJECT/MANUAL_REVIEW ranking.
Missing parts stay explicitly null (never fabricated).
"""
from __future__ import annotations

import csv
import io
import json
import math
import re
from pathlib import Path
from typing import Any


DEFAULT_NOTICE = (
    "离线参考报价快照（非实时立创商城数据；采购下单前请核对商城实时价格与库存）"
)

_FOREIGN_CURRENCY_RE = re.compile(
    r"[$€£₩₹]|(?<![A-Za-z])(?:USD|EUR|GBP|JPY|KRW|HKD|TWD|AUD|CAD|CHF|SGD)(?![A-Za-z])",
    re.I,
)


def _finite_nonneg(value: Any, *, integer: bool = False) -> float | int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if _FOREIGN_CURRENCY_RE.search(raw):
            raise ValueError(f"报价仅支持 CNY/人民币，禁止将外币标识直接按 CNY 处理: {raw!r}")
        text = raw.replace(",", "").lstrip("¥￥").strip()
        if not text:
            return None
        try:
            num = float(text)
        except ValueError:
            return None
    elif isinstance(value, (int, float)):
        num = float(value)
    else:
        return None
    if not math.isfinite(num) or num < 0:
        return None
    return int(round(num)) if integer else round(num, 6)


def parse_pricing_payload(data: dict[str, Any] | list[dict[str, Any]] | str) -> dict[str, Any]:
    """Parse JSON object/list or CSV text into a normalized reference quote catalog."""
    snapshot_date = None
    currency = "CNY"
    source = "user_supplied_quotes"
    notice = DEFAULT_NOTICE
    rows: list[dict[str, Any]] = []

    if isinstance(data, str):
        stripped = data.lstrip("\ufeff").strip()
        if not stripped:
            raise ValueError("报价文件内容为空")
        if stripped.startswith(("{", "[")):
            return parse_pricing_payload(json.loads(stripped))
        reader = csv.DictReader(io.StringIO(stripped))
        for raw in reader:
            norm = {str(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
            part = (
                norm.get("part_number")
                or norm.get("manufacturer part")
                or norm.get("mpn")
                or norm.get("part")
                or norm.get("料号")
                or ""
            )
            lcsc = (
                norm.get("lcsc")
                or norm.get("lcsc part")
                or norm.get("supplier part")
                or norm.get("立创编号")
                or ""
            )
            price = (
                norm.get("unit_price_cny")
                or norm.get("unit_price")
                or norm.get("price")
                or norm.get("单价")
            )
            stock = norm.get("stock_qty") or norm.get("stock") or norm.get("库存")
            moq = norm.get("moq") or norm.get("起订量")
            order_mult = (
                norm.get("order_multiple")
                or norm.get("pack_multiple")
                or norm.get("包装倍数")
            )
            raw_breaks_s = norm.get("price_breaks") or norm.get("阶梯价") or ""
            parsed_csv_breaks = None
            if raw_breaks_s:
                try:
                    decoded_breaks = json.loads(raw_breaks_s)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"CSV price_breaks 列不是合法 JSON 数组: {raw_breaks_s!r}") from exc
                if not isinstance(decoded_breaks, list):
                    raise ValueError(f"CSV price_breaks 列必须为 JSON 数组: {raw_breaks_s!r}")
                parsed_csv_breaks = decoded_breaks
            if not part and not lcsc:
                continue
            rows.append({
                "part_number": part,
                "lcsc": lcsc or None,
                "currency": norm.get("currency") or norm.get("币种") or "CNY",
                "unit_price_cny": _finite_nonneg(price),
                "stock_qty": _finite_nonneg(stock, integer=True),
                "moq": _finite_nonneg(moq, integer=True),
                "order_multiple": _finite_nonneg(order_mult, integer=True),
                "price_breaks": parsed_csv_breaks,
                "note": norm.get("note") or norm.get("备注") or "",
            })
        source = "user_csv_quotes"
    elif isinstance(data, dict):
        snapshot_date = data.get("snapshot_date")
        currency = str(data.get("currency") or "CNY")
        source = str(data.get("source") or "reference_snapshot")
        notice = str(data.get("snapshot_notice") or DEFAULT_NOTICE)
        raw_rows = data.get("quotes")
        if not isinstance(raw_rows, list):
            raise ValueError("报价 JSON 需包含 quotes 数组")
        rows = [r for r in raw_rows if isinstance(r, dict)]
    elif isinstance(data, list):
        rows = [r for r in data if isinstance(r, dict)]
    else:
        raise ValueError("报价数据需要 JSON 对象、数组或 CSV 文本")

    currency = currency.strip().upper()
    if currency != "CNY" or any(str(r.get("currency", currency)).strip().upper() != "CNY" for r in rows):
        raise ValueError("报价仅支持 CNY，禁止将其他币种写入人民币单价列")
    by_part: dict[str, dict[str, Any]] = {}
    by_lcsc: dict[str, dict[str, Any]] = {}
    for row in rows:
        part = str(row.get("part_number") or row.get("mpn") or "").strip()
        lcsc = str(row.get("lcsc") or "").strip() or None
        price = _finite_nonneg(row.get("unit_price_cny", row.get("unit_price")))
        stock = _finite_nonneg(row.get("stock_qty", row.get("stock")), integer=True)
        moq = _finite_nonneg(row.get("moq"), integer=True)
        order_multiple = _finite_nonneg(row.get("order_multiple"), integer=True)
        tier_qty = _finite_nonneg(row.get("tier_qty"), integer=True)
        parsed_breaks: list[dict[str, Any]] = []
        raw_breaks = row.get("price_breaks")
        if isinstance(raw_breaks, list):
            for br in raw_breaks:
                if not isinstance(br, dict):
                    continue
                b_cur = str(br.get("currency", currency)).strip().upper()
                if b_cur != "CNY":
                    raise ValueError("阶梯报价仅支持 CNY，禁止将其他币种写入人民币阶梯价")
                mq = _finite_nonneg(br.get("min_qty", br.get("qty")), integer=True)
                up = _finite_nonneg(br.get("unit_price_cny", br.get("unit_price")))
                if mq is not None and mq >= 1 and up is not None:
                    parsed_breaks.append({"min_qty": int(mq), "unit_price_cny": float(up)})
            parsed_breaks.sort(key=lambda item: item["min_qty"])
        if not part and not lcsc:
            continue
        entry = {
            "part_number": part or None,
            "lcsc": lcsc,
            "unit_price_cny": price,
            "stock_qty": stock,
            "moq": moq,
            "order_multiple": order_multiple,
            "tier_qty": tier_qty,
            "price_breaks": parsed_breaks,
            "currency": currency,
            "snapshot_date": snapshot_date,
            "source": source,
            "note": str(row.get("note") or "").strip(),
        }
        if part:
            by_part[part.casefold()] = entry
        if lcsc:
            by_lcsc[lcsc.upper()] = entry

    return {
        "snapshot_date": snapshot_date,
        "currency": currency,
        "source": source,
        "snapshot_notice": notice,
        "by_part": by_part,
        "by_lcsc": by_lcsc,
        "count": len(by_part) or len(by_lcsc),
    }


def load_pricing_catalog(path: str | Path) -> dict[str, Any]:
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f"未找到参考报价文件: {file_path}")
    return parse_pricing_payload(file_path.read_text(encoding="utf-8-sig"))


def lookup_quote(
    catalog: dict[str, Any] | None,
    part_number: str | None = None,
    lcsc: str | None = None,
) -> dict[str, Any] | None:
    if not catalog:
        return None
    part = (part_number or "").strip().casefold()
    code = (lcsc or "").strip().upper()
    by_part = (catalog.get("by_part") or {}).get(part) if part else None
    by_code = (catalog.get("by_lcsc") or {}).get(code) if code else None
    for hit in (by_part, by_code):
        if not hit:
            continue
        if (str(catalog.get("currency", "CNY")).upper() != "CNY"
                or str(hit.get("currency", "CNY")).upper() != "CNY"):
            raise ValueError("报价仅支持 CNY")
        if part and hit.get("part_number") and hit["part_number"].strip().casefold() != part:
            return None
        if code and hit.get("lcsc") and hit["lcsc"].strip().upper() != code:
            return None
    return dict(by_part or by_code) if by_part or by_code else None
