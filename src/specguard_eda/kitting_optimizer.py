"""缺料条件下的整板可交付数量（齐套率）联合优化与多版本 BOM 协同求解器（TOP 3 核心模块）。

工程定位与不可违背护栏（100% 确定性、零外部求解器依赖）：
1. **电气硬约束绝对优先**：
   - 仅允许签核结论为 `PASS`（含 TOP 1 二次签核通过的 `JOINT_PASS_WITH_PERIPHERAL_ECO`）的料号进入位号候选集；
   - 任何 `REJECT` 料号在求解前硬剔除并记录于 `excluded_reject_candidates`，缺货或低价绝不可将其翻白；
   - 任何 `MANUAL_REVIEW` 料号严格禁止计入可交付/已放行数量，记录于 `blocked_manual_review_candidates`，
     仅作为单独的「补证潜在增益提示」输出，绝不混入可交付齐套数量。
2. **齐套上界与工程放行上界严格分离**：
   - 若保留原件的位号本身存在未解决的原设计基线风险（如 Case 1 U7 25°C 下 JEDEC 估算结温超限），
     分别输出 `kitting_upper_bound_boards`（库存+替代放行物理齐套上界）与 `engineering_cleared_boards`
     （未经工程签核确认基线散热风险前严格为 0，并显式列出 `baseline_risk_blockers`）。
3. **真实制造与采购约束**：
   - 支持有限库存（缺库存字段 fail-closed 视为 0 可交付，绝不虚构无限库存）、贴片损耗率 `attrition_pct`、
     飞达抛料余量 `feeder_loss_qty`、最小起订量 `moq`、最小包装倍数 `order_multiple`、阶梯价 `price_breaks`、
     最大允许 BOM 变体数 `max_bom_variants`，以及多块板卡共享同一库存池的联合配额求解。
4. **输出三套确定性方案**：
   - `baseline_original`：不换料原 BOM 齐套基线；
   - `max_buildable_kitting`：最大化整板可交付齐套数量（次目标最少 BOM 变体、再次低采购总价）；
   - `lowest_cost_full_order`：在达成最大齐套/目标齐套前提下按阶梯价+MOQ 选采购总成本最低方案。
"""
from __future__ import annotations

from decimal import Decimal, ROUND_CEILING
import itertools
import math
from typing import Any, Optional

from specguard_eda.supply_intel import lookup_quote

_PASS_VERDICTS = frozenset({"PASS", "DIRECT_PASS", "JOINT_PASS_WITH_PERIPHERAL_ECO"})


def compute_required_and_purchase_qty(
    raw_qty: int,
    *,
    attrition_pct: float = 0.0,
    feeder_loss_qty: int = 0,
    moq: int = 1,
    order_multiple: int = 1,
) -> tuple[int, int]:
    """根据净需求量计算含贴片损耗/抛料的实际领料量，以及计入 MOQ 与最小包装倍数后的采购量。"""
    if raw_qty <= 0:
        return 0, 0
    if attrition_pct < 0 or feeder_loss_qty < 0:
        raise ValueError("损耗率与飞达抛料余量不能为负数")
    moq_eff = max(1, int(moq or 1))
    mult_eff = max(1, int(order_multiple or 1))
    # 使用十进制 Decimal 精确向上取整，彻底杜绝大批量下浮点误差（如 20000*1.11 误进位成 22201）
    d_attr = Decimal(str(attrition_pct))
    scaled = Decimal(int(raw_qty)) * (Decimal(100) + d_attr) / Decimal(100)
    req_qty = int(scaled.to_integral_value(rounding=ROUND_CEILING)) + int(feeder_loss_qty)
    # 采购量必须同时满足 >= req_qty、>= moq，且严格为 order_multiple 的整数倍
    base_qty = max(req_qty, moq_eff)
    order_qty = ((base_qty + mult_eff - 1) // mult_eff) * mult_eff
    return req_qty, order_qty


def resolve_tiered_unit_price(sku_info: dict[str, Any], purchase_qty: int) -> Optional[float]:
    """按采购量匹配阶梯单价（CNY）；未达到任何阶梯门槛时回退基准单价（绝不虚构低档折扣）。"""
    if purchase_qty <= 0:
        return 0.0
    base_raw = sku_info.get("unit_price_cny")
    base_price = round(float(base_raw), 6) if base_raw is not None else None
    breaks = sku_info.get("price_breaks")
    if isinstance(breaks, list) and breaks:
        valid: list[tuple[int, float]] = []
        for row in breaks:
            if not isinstance(row, dict):
                continue
            mq = row.get("min_qty", row.get("qty"))
            up = row.get("unit_price_cny", row.get("unit_price"))
            if mq is None or up is None:
                continue
            valid.append((int(mq), float(up)))
        if valid:
            valid.sort(key=lambda x: x[0])
            matched = [up for mq, up in valid if purchase_qty >= mq]
            if matched:
                return round(matched[-1], 6)
            return base_price
    return base_price


def _normalize_inventory(
    inventory: dict[str, dict[str, Any]],
    *,
    default_attrition_pct: float = 0.0,
    default_feeder_loss_qty: int = 0,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """标准化库存字典，缺失库存量一律 fail-closed 记为 0 并记录缺失清单。"""
    norm: dict[str, dict[str, Any]] = {}
    missing_stock: list[str] = []
    for raw_key, info in (inventory or {}).items():
        if not isinstance(info, dict):
            continue
        part = str(info.get("part_number") or raw_key).strip()
        if not part:
            continue
        raw_stock = info.get("available_qty", info.get("stock_qty"))
        if raw_stock is None or isinstance(raw_stock, bool):
            avail = 0
            missing_stock.append(part)
        else:
            avail = max(0, int(raw_stock))
        norm[part] = {
            "part_number": part,
            "lcsc": info.get("lcsc"),
            "available_qty": avail,
            "stock_missing": raw_stock is None,
            "unit_price_cny": (
                float(info["unit_price_cny"]) if info.get("unit_price_cny") is not None else None
            ),
            "price_breaks": info.get("price_breaks") or [],
            "moq": max(1, int(info.get("moq") or 1)),
            "order_multiple": max(1, int(info.get("order_multiple") or 1)),
            "attrition_pct": float(
                info["attrition_pct"] if info.get("attrition_pct") is not None else default_attrition_pct
            ),
            "feeder_loss_qty": int(
                info["feeder_loss_qty"] if info.get("feeder_loss_qty") is not None else default_feeder_loss_qty
            ),
        }
    return norm, sorted(set(missing_stock))


def _max_raw_qty_for_sku(sku_info: dict[str, Any]) -> int:
    """精确反算在库存、损耗、抛料、MOQ 与包装倍数约束下，单 SKU 可支撑的最大净需求颗数。"""
    avail = int(sku_info["available_qty"])
    if avail <= 0:
        return 0
    lo, hi = 0, avail
    while lo < hi:
        mid = (lo + hi + 1) // 2
        req_q, pur_q = compute_required_and_purchase_qty(
            mid,
            attrition_pct=sku_info["attrition_pct"],
            feeder_loss_qty=sku_info["feeder_loss_qty"],
            moq=sku_info["moq"],
            order_multiple=sku_info["order_multiple"],
        )
        if req_q <= avail and pur_q <= avail:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _evaluate_usage_against_inventory(
    raw_usage: dict[str, int],
    inv: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """核验总净用量是否严格不超库存，并计算精确采购量与阶梯总价。"""
    feasible = True
    sku_breakdown: dict[str, dict[str, Any]] = {}
    total_cost: Optional[float] = 0.0
    missing_price_skus: list[str] = []
    shortage_skus: list[dict[str, Any]] = []

    for sku in sorted(raw_usage.keys()):
        raw_q = int(raw_usage[sku])
        if raw_q <= 0:
            continue
        info = inv.get(sku)
        if info is None:
            feasible = False
            shortage_skus.append({
                "part_number": sku,
                "raw_qty": raw_q,
                "required_qty": raw_q,
                "purchase_qty": raw_q,
                "available_qty": 0,
                "deficit_qty": raw_q,
                "reason": "库存目录缺失该料号（fail-closed 按 0 库存处理）",
            })
            sku_breakdown[sku] = {
                "part_number": sku,
                "lcsc": None,
                "raw_qty": raw_q,
                "required_qty_with_attrition": raw_q,
                "purchase_qty": raw_q,
                "available_qty": 0,
                "unit_price_cny": None,
                "subtotal_cny": None,
                "fits_stock": False,
            }
            total_cost = None
            continue

        req_q, pur_q = compute_required_and_purchase_qty(
            raw_q,
            attrition_pct=info["attrition_pct"],
            feeder_loss_qty=info["feeder_loss_qty"],
            moq=info["moq"],
            order_multiple=info["order_multiple"],
        )
        avail = int(info["available_qty"])
        fits = req_q <= avail and pur_q <= avail
        if not fits:
            feasible = False
            shortage_skus.append({
                "part_number": sku,
                "lcsc": info.get("lcsc"),
                "raw_qty": raw_q,
                "required_qty": req_q,
                "purchase_qty": pur_q,
                "available_qty": avail,
                "deficit_qty": max(req_q, pur_q) - avail,
                "reason": (
                    f"MOQ/包装倍数要求采购 {pur_q} 颗超出库存 {avail} 颗"
                    if req_q <= avail < pur_q
                    else f"含损耗需领料 {req_q} 颗（采购 {pur_q} 颗）超出可用库存 {avail} 颗"
                ),
            })

        unit_price = resolve_tiered_unit_price(info, pur_q)
        subtotal = round(unit_price * pur_q, 4) if unit_price is not None else None
        if subtotal is None:
            missing_price_skus.append(sku)
            total_cost = None
        elif total_cost is not None:
            total_cost = round(total_cost + subtotal, 4)

        sku_breakdown[sku] = {
            "part_number": sku,
            "lcsc": info.get("lcsc"),
            "raw_qty": raw_q,
            "required_qty_with_attrition": req_q,
            "purchase_qty": pur_q,
            "available_qty": avail,
            "remaining_after_build": max(0, avail - max(req_q, pur_q)) if fits else 0,
            "unit_price_cny": unit_price,
            "subtotal_cny": subtotal,
            "fits_stock": fits,
        }

    return {
        "feasible": feasible,
        "total_procurement_cost_cny": round(total_cost, 4) if total_cost is not None else None,
        "missing_price_skus": missing_price_skus,
        "shortage_skus": shortage_skus,
        "sku_breakdown": sku_breakdown,
    }


def _require_strict_bool(value: Any, field_name: str) -> bool:
    """严格布尔校验：仅允许真实 bool，严禁 None/字符串 'false'/整数蒙混。"""
    if type(value) is not bool:
        raise ValueError(f"{field_name} 必须为严格布尔类型（true/false），禁止传入 {value!r}")
    return value


def _require_strict_bool_field(container: dict[str, Any], key: str, field_name: str, *, default: bool) -> bool:
    """字典字段严格布尔校验：键缺省时取 default；键显式存在时必须为真实 bool（禁止显式 null/None 或字符串）。"""
    if key not in container:
        return default
    return _require_strict_bool(container[key], field_name)


def _extract_admissible_options(
    placements: list[dict[str, Any]],
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """对每个位号执行电气硬约束门控：校验物理主位号唯一性，剔除 REJECT 与 MANUAL_REVIEW，仅保留已 PASS 选项。"""
    cleaned: list[dict[str, Any]] = []
    excluded_reject: list[dict[str, Any]] = []
    blocked_manual: list[dict[str, Any]] = []
    baseline_risk_placements: list[dict[str, Any]] = []
    seen_primary_refs: set[str] = set()

    for pl in placements:
        ref = str(pl.get("refdes") or "").strip()
        ref_key = ref.upper()
        if not ref_key or ref_key in seen_primary_refs:
            raise ValueError(f"placements 包含空位号或重复物理主位号（忽略大小写）: {pl.get('refdes')!r}")
        seen_primary_refs.add(ref_key)
        orig_part = str(pl["original_part"]).strip()
        orig_allowed = _require_strict_bool_field(
            pl, "original_allowed", f"placements[{ref}].original_allowed", default=True,
        )
        has_baseline_risk = _require_strict_bool_field(
            pl, "original_baseline_risk", f"placements[{ref}].original_baseline_risk", default=False,
        )
        baseline_notes = list(pl.get("original_baseline_notes") or [])
        if has_baseline_risk:
            baseline_risk_placements.append({
                "refdes": ref,
                "original_part": orig_part,
                "notes": baseline_notes or [f"{ref} 原件 {orig_part} 存在未解除的原设计基线风险"],
            })

        admissible: list[dict[str, Any]] = []
        seen_options: set[tuple[str, tuple[tuple[str, str], ...]]] = set()
        if orig_allowed:
            admissible.append({
                "part_number": orig_part,
                "is_original": True,
                "verdict": "ORIGINAL",
                "peripheral_parts": [],
                "peripheral_assignments": [],
            })
            seen_options.add((orig_part.casefold(), ()))

        for cand in (pl.get("candidates") or []):
            cpart = str(cand.get("part_number") or "").strip()
            if not cpart:
                continue
            verdict = str(cand.get("verdict") or "").strip().upper()
            if verdict in _PASS_VERDICTS:
                raw_periph = cand.get("peripheral_changes") or []
                periph_assignments: list[tuple[str, str]] = []
                invalid_periph_reason: Optional[str] = None
                local_periph_by_ref: dict[str, str] = {}
                for ch in raw_periph:
                    if not isinstance(ch, dict):
                        invalid_periph_reason = f"peripheral_changes 包含非对象条目: {ch!r}"
                        break
                    to_part = str(ch.get("to_part") or "").strip()
                    p_ref = str(ch.get("refdes") or "").strip()
                    if not to_part:
                        invalid_periph_reason = (
                            f"peripheral_changes 条目（位号 {p_ref or '未指定'}）缺少有效目标料号 to_part，严禁静默忽略"
                        )
                        break
                    if p_ref:
                        pu = p_ref.upper()
                        if pu in local_periph_by_ref and local_periph_by_ref[pu].casefold() != to_part.casefold():
                            invalid_periph_reason = (
                                f"单候选外围位号 {p_ref} 存在冲突物料要求: {local_periph_by_ref[pu]} vs {to_part}"
                            )
                            break
                        local_periph_by_ref[pu] = to_part
                    periph_assignments.append((p_ref, to_part))

                if invalid_periph_reason:
                    excluded_reject.append({
                        "refdes": ref,
                        "part_number": cpart,
                        "verdict": "REJECT",
                        "reason": invalid_periph_reason,
                    })
                    continue

                periph_parts = [pp for _, pp in periph_assignments]
                # 若是 JOINT_PASS_WITH_PERIPHERAL_ECO，必须显式携带 joint_verdict='PASS' 且给出完整配套外围件清单
                if verdict == "JOINT_PASS_WITH_PERIPHERAL_ECO":
                    jv = str(cand.get("joint_verdict") or "").strip().upper()
                    if jv != "PASS" or not periph_parts:
                        excluded_reject.append({
                            "refdes": ref,
                            "part_number": cpart,
                            "verdict": "REJECT",
                            "reason": (
                                "JOINT_PASS_WITH_PERIPHERAL_ECO 缺少显式 joint_verdict='PASS' 二次签核结论"
                                "或缺少配套外围器件清单（peripheral_changes），严禁进入齐套方案"
                            ),
                        })
                        continue
                opt_sig = (
                    cpart.casefold(),
                    tuple(sorted((r.upper(), p.casefold()) for r, p in periph_assignments)),
                )
                if opt_sig not in seen_options:
                    admissible.append({
                        "part_number": cpart,
                        "is_original": False,
                        "verdict": verdict,
                        "peripheral_parts": periph_parts,
                        "peripheral_assignments": periph_assignments,
                    })
                    seen_options.add(opt_sig)
            elif verdict == "MANUAL_REVIEW":
                blocked_manual.append({
                    "refdes": ref,
                    "part_number": cpart,
                    "verdict": "MANUAL_REVIEW",
                    "missing_evidence": list(cand.get("missing_evidence") or []),
                    "reason": "存在未补齐证据缺口，严禁计入可交付齐套方案（补证通过后可重算解锁）",
                })
            else:
                # 任何 REJECT 或未知状态一律硬剔除
                excluded_reject.append({
                    "refdes": ref,
                    "part_number": cpart,
                    "verdict": verdict or "REJECT",
                    "reason": str(cand.get("reason") or "电气签核 REJECT，严禁因缺货或低价放行"),
                })

        cleaned.append({
            "refdes": ref,
            "original_part": orig_part,
            "original_baseline_risk": has_baseline_risk,
            "original_baseline_notes": baseline_notes,
            "options": admissible,
        })

    return cleaned, excluded_reject, blocked_manual, baseline_risk_placements


def _resolve_variant_demand_and_peripherals(
    assignment: tuple[dict[str, Any], ...] | list[dict[str, Any]],
    placement_refs: list[str],
) -> Optional[tuple[dict[str, int], dict[str, str]]]:
    """核算单板变体的真实物料需求并执行物理焊位冲突检查：
    若同一外围位号（如 C2）在同一单板 BOM 变体中被要求安装两种不同物料（如 X 与 Y），
    或外围位号与主位号被指定不同物料，则该变体物理不可装配，返回 None。
    """
    demand: dict[str, int] = {}
    primary_by_ref: dict[str, str] = {}
    periph_by_ref: dict[str, str] = {}

    for pref_main, opt in zip(placement_refs, assignment):
        p = opt["part_number"]
        primary_by_ref[pref_main.upper()] = p
        demand[p] = demand.get(p, 0) + 1

    for opt in assignment:
        assignments = opt.get("peripheral_assignments")
        if assignments is None:
            assignments = [("", pp) for pp in (opt.get("peripheral_parts") or [])]
        for pref, ppart in assignments:
            if pref:
                pu = pref.upper()
                if pu in primary_by_ref and primary_by_ref[pu].casefold() != ppart.casefold():
                    return None
                if pu in periph_by_ref:
                    if periph_by_ref[pu].casefold() != ppart.casefold():
                        return None
                    # 同一物理焊位要求同一目标料号，只装 1 颗，不重复计重
                    continue
                periph_by_ref[pu] = ppart
                if pu not in primary_by_ref:
                    demand[ppart] = demand.get(ppart, 0) + 1
            else:
                demand[ppart] = demand.get(ppart, 0) + 1
    return demand, periph_by_ref


def _build_unique_variant_profiles(
    cleaned_placements: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """构造去重后的可行单板 BOM 变体轮廓；剔除物理焊位冲突变体，对相同库存需求保留改动位号最少者。"""
    if not cleaned_placements or any(not pl["options"] for pl in cleaned_placements):
        return []

    total_combos = 1
    for pl in cleaned_placements:
        total_combos *= len(pl["options"])

    best_by_sig: dict[tuple[tuple[str, int], ...], dict[str, Any]] = {}
    placement_refs = [pl["refdes"] for pl in cleaned_placements]

    if total_combos <= 4096:
        option_lists = [pl["options"] for pl in cleaned_placements]
        for combo in itertools.product(*option_lists):
            resolved = _resolve_variant_demand_and_peripherals(combo, placement_refs)
            if resolved is None:
                continue
            demand, periph_by_ref = resolved
            sig = tuple(sorted(demand.items()))
            sub_count = sum(0 if opt["is_original"] else 1 for opt in combo)
            mapping = {
                cleaned_placements[i]["refdes"]: {
                    "part_number": combo[i]["part_number"],
                    "is_original": combo[i]["is_original"],
                    "verdict": combo[i]["verdict"],
                    "peripheral_parts": list(combo[i].get("peripheral_parts") or []),
                    "peripheral_assignments": [
                        {"refdes": r, "to_part": p}
                        for r, p in (combo[i].get("peripheral_assignments") or [])
                    ],
                }
                for i in range(len(cleaned_placements))
            }
            uses_baseline_risk_orig = [
                cleaned_placements[i]["refdes"]
                for i in range(len(cleaned_placements))
                if combo[i]["is_original"] and cleaned_placements[i]["original_baseline_risk"]
            ]
            cand_entry = {
                "demand": demand,
                "sig": sig,
                "substitution_count": sub_count,
                "refdes_assignment": mapping,
                "peripheral_refdes_map": periph_by_ref,
                "uses_baseline_risk_orig_refdes": uses_baseline_risk_orig,
            }
            prev = best_by_sig.get(sig)
            if prev is None or (sub_count, len(uses_baseline_risk_orig)) < (
                prev["substitution_count"], len(prev["uses_baseline_risk_orig_refdes"])
            ):
                best_by_sig[sig] = cand_entry
    else:
        # 按完整选项签名分组，且任何被其他位号作为外围引用的物理位号单独保留身份绝不合并，避免顺序依赖与伪无解
        referenced_periph_refs = {
            r.upper()
            for pl in cleaned_placements
            for opt in pl["options"]
            for r, _ in (opt.get("peripheral_assignments") or [])
            if r
        }
        groups: dict[Any, list[dict[str, Any]]] = {}
        for pl in cleaned_placements:
            ref_u = pl["refdes"].upper()
            gkey = (
                ref_u if ref_u in referenced_periph_refs else None,
                bool(pl["original_baseline_risk"]),
                tuple(
                    (
                        opt["part_number"],
                        bool(opt["is_original"]),
                        str(opt["verdict"]),
                        tuple(
                            sorted(
                                (r.upper(), p.casefold())
                                for r, p in (opt.get("peripheral_assignments") or [])
                            )
                        ),
                    )
                    for opt in pl["options"]
                ),
            )
            groups.setdefault(gkey, []).append(pl)

        def _compositions(n: int, k: int):
            if k == 1:
                yield (n,)
                return
            for i in range(n + 1):
                for rest in _compositions(n - i, k - 1):
                    yield (i, *rest)

        group_items = list(groups.values())
        group_choices = [
            list(_compositions(len(g), len(g[0]["options"]))) for g in group_items
        ]
        for chosen_counts in itertools.product(*group_choices):
            mapping: dict[str, dict[str, Any]] = {}
            chosen_refs: list[str] = []
            chosen_opts: list[dict[str, Any]] = []
            sub_count = 0
            uses_baseline_risk_orig: list[str] = []
            for g, counts in zip(group_items, chosen_counts):
                idx = 0
                for opt_i, cnt in enumerate(counts):
                    opt = g[0]["options"][opt_i]
                    for _ in range(cnt):
                        pl = g[idx]
                        idx += 1
                        chosen_refs.append(pl["refdes"])
                        chosen_opts.append(opt)
                        mapping[pl["refdes"]] = {
                            "part_number": opt["part_number"],
                            "is_original": opt["is_original"],
                            "verdict": opt["verdict"],
                            "peripheral_parts": list(opt.get("peripheral_parts") or []),
                            "peripheral_assignments": [
                                {"refdes": r, "to_part": p}
                                for r, p in (opt.get("peripheral_assignments") or [])
                            ],
                        }
                        if not opt["is_original"]:
                            sub_count += 1
                        elif pl["original_baseline_risk"]:
                            uses_baseline_risk_orig.append(pl["refdes"])
            resolved = _resolve_variant_demand_and_peripherals(chosen_opts, chosen_refs)
            if resolved is None:
                continue
            demand, periph_by_ref = resolved
            sig = tuple(sorted(demand.items()))
            cand_entry = {
                "demand": demand,
                "sig": sig,
                "substitution_count": sub_count,
                "refdes_assignment": mapping,
                "peripheral_refdes_map": periph_by_ref,
                "uses_baseline_risk_orig_refdes": uses_baseline_risk_orig,
            }
            prev = best_by_sig.get(sig)
            if prev is None or (sub_count, len(uses_baseline_risk_orig)) < (
                prev["substitution_count"], len(prev["uses_baseline_risk_orig_refdes"])
            ):
                best_by_sig[sig] = cand_entry

    return sorted(best_by_sig.values(), key=lambda x: (x["substitution_count"], x["sig"]))


def _max_boards_for_profile(
    profile: dict[str, Any],
    max_raw: dict[str, int],
    target_qty: int,
    inv: dict[str, dict[str, Any]],
) -> int:
    demand = profile["demand"]
    if not demand or target_qty <= 0:
        return 0
    ub = target_qty
    for sku, per_board in demand.items():
        if per_board <= 0:
            continue
        cap = max_raw.get(sku, 0)
        ub = min(ub, cap // per_board)
        if ub <= 0:
            return 0
    # 精确校验（兜底 MOQ/包装倍数边界）
    while ub > 0:
        usage = {sku: cnt * ub for sku, cnt in demand.items()}
        if _evaluate_usage_against_inventory(usage, inv)["feasible"]:
            return ub
        ub -= 1
    return 0


def _score_plan(
    variants: list[tuple[dict[str, Any], int]],
    inv: dict[str, dict[str, Any]],
    *,
    prefer_lowest_cost: bool = False,
) -> Optional[dict[str, Any]]:
    active = [(p, q) for p, q in variants if q > 0]
    total_boards = sum(q for _, q in active)
    usage: dict[str, int] = {}
    for prof, qty in active:
        for sku, per_b in prof["demand"].items():
            usage[sku] = usage.get(sku, 0) + per_b * qty
    ev = _evaluate_usage_against_inventory(usage, inv)
    if not ev["feasible"]:
        return None
    total_subs = sum(prof["substitution_count"] * qty for prof, qty in active)
    cost = ev["total_procurement_cost_cny"]
    cost_key = cost if cost is not None else float("inf")
    if prefer_lowest_cost:
        rank_key = (-total_boards, cost_key, len(active), total_subs)
    else:
        rank_key = (-total_boards, len(active), cost_key, total_subs)
    return {
        "rank_key": rank_key,
        "total_boards": total_boards,
        "variant_count": len(active),
        "total_substitutions": total_subs,
        "variants": active,
        "raw_usage": usage,
        "eval": ev,
    }


def _min_raw_for_purchase_threshold(sku_info: dict[str, Any], target_pur_qty: int) -> int:
    """反求触发指定采购门槛（阶梯价 min_qty 或 MOQ）所需的最小净需求量 raw_qty。"""
    if target_pur_qty <= 0:
        return 0
    hi = max(1, int(target_pur_qty))
    lo = 1
    while lo < hi:
        mid = (lo + hi) // 2
        _, pur_q = compute_required_and_purchase_qty(
            mid,
            attrition_pct=sku_info["attrition_pct"],
            feeder_loss_qty=sku_info["feeder_loss_qty"],
            moq=sku_info["moq"],
            order_multiple=sku_info["order_multiple"],
        )
        if pur_q >= target_pur_qty:
            hi = mid
        else:
            lo = mid + 1
    return lo


def _max_raw_for_purchase_cap(sku_info: dict[str, Any], pur_cap: int) -> int:
    """反求在采购量不超过 pur_cap（如 MOQ=100 或整包台阶）前提下可吃满的最大净需求量 raw_qty。"""
    if pur_cap <= 0:
        return 0
    lo, hi = 0, int(pur_cap)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        _, pur_q = compute_required_and_purchase_qty(
            mid,
            attrition_pct=sku_info["attrition_pct"],
            feeder_loss_qty=sku_info["feeder_loss_qty"],
            moq=sku_info["moq"],
            order_multiple=sku_info["order_multiple"],
        )
        if pur_q <= pur_cap:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _solve_pair_exact(
    p1: dict[str, Any],
    p2: dict[str, Any],
    max_raw: dict[str, int],
    target_qty: int,
    inv: dict[str, dict[str, Any]],
    *,
    prefer_lowest_cost: bool,
    allow_full_scan: bool = True,
) -> tuple[Optional[dict[str, Any]], bool]:
    """在二维整数可行多边形上对双 BOM 变体 (p1, p2) 执行精确顶点与阶梯价/MOQ/包装倍数临界点搜索。

    返回 `(best_scored, is_proven_exact)`；仅当全区间整数扫描或全部单系数/离散台阶均被精确覆盖时才声明精确最优。
    """
    b1_max = _max_boards_for_profile(p1, max_raw, target_qty, inv)
    b2_max = _max_boards_for_profile(p2, max_raw, target_qty, inv)
    if b2_max < b1_max:
        p1, p2 = p2, p1
        b1_max, b2_max = b2_max, b1_max

    skus = sorted(set(p1["demand"].keys()) | set(p2["demand"].keys()))
    candidate_b1: set[int] = {0, 1, b1_max - 1, b1_max, target_qty - 1, target_qty}

    full_scanned = bool(allow_full_scan and b1_max <= 4000)
    all_steps_covered = True
    has_non_unit_coeff = any(
        p1["demand"].get(sku, 0) > 1 or p2["demand"].get(sku, 0) > 1
        for sku in skus
    )

    def _b2_ub_for(b1_val: int) -> int:
        if b1_val < 0 or b1_val > b1_max:
            return -1
        ub = target_qty - b1_val
        for sku in skus:
            a1 = p1["demand"].get(sku, 0)
            a2 = p2["demand"].get(sku, 0)
            rem = max_raw.get(sku, 0) - a1 * b1_val
            if rem < 0:
                return -1
            if a2 > 0:
                ub = min(ub, rem // a2)
        return ub

    if full_scanned:
        candidate_b1.update(range(0, b1_max + 1))
    else:
        if has_non_unit_coeff:
            # 非单位系数二维整数规划的最优解可能落在连续 LP 交点之外的整数格点，未全扫时禁止伪报 EXACT_OPTIMAL
            all_steps_covered = False
        lines: list[tuple[int, int, int]] = [(1, 1, target_qty)]
        for sku in skus:
            a1 = p1["demand"].get(sku, 0)
            a2 = p2["demand"].get(sku, 0)
            cap = max_raw.get(sku, 0)
            if a1 > 0 or a2 > 0:
                lines.append((a1, a2, cap))
                if a1 > 0:
                    q_cap = cap // a1
                    candidate_b1.update({q_cap - 1, q_cap, q_cap + 1})
                info = inv.get(sku)
                if info:
                    if float(info.get("attrition_pct") or 0.0) > 0.0:
                        all_steps_covered = False
                    thresholds: set[int] = set()
                    moq_v = int(info.get("moq") or 1)
                    if moq_v > 1:
                        thresholds.add(moq_v)
                    for br in (info.get("price_breaks") or []):
                        if isinstance(br, dict):
                            mq = br.get("min_qty", br.get("qty"))
                            if mq is not None and int(mq) > 0:
                                thresholds.add(int(mq))
                    mult = int(info.get("order_multiple") or 1)
                    if mult > 1:
                        max_needed = min(cap, max(a1, a2) * target_qty)
                        k_max = max_needed // mult + 1
                        if k_max <= 200:
                            for k in range(1, k_max + 1):
                                thresholds.add(k * mult)
                                thresholds.add(k * mult + 1)
                        else:
                            all_steps_covered = False
                            for base_q in (max_needed, a1 * target_qty, a2 * target_qty, cap):
                                k0 = base_q // mult
                                for dk in (-2, -1, 0, 1, 2):
                                    if k0 + dk >= 1:
                                        thresholds.add((k0 + dk) * mult)
                                        thresholds.add((k0 + dk) * mult + 1)
                    for thr in sorted(thresholds):
                        r_min = _min_raw_for_purchase_threshold(info, thr)
                        r_max = _max_raw_for_purchase_cap(info, thr)
                        for r_val in {r_min - 1, r_min, r_max, r_max + 1}:
                            if 0 < r_val <= cap + max(a1, a2):
                                lines.append((a1, a2, r_val))
                                if a1 > 0:
                                    q_thr = r_val // a1
                                    candidate_b1.update({q_thr - 1, q_thr, q_thr + 1})

        def _add_line_intersections(line_list: list[tuple[int, int, int]]) -> None:
            for i in range(len(line_list)):
                a1, a2, c1 = line_list[i]
                for j in range(i + 1, len(line_list)):
                    b1_c, b2_c, c2 = line_list[j]
                    det = a1 * b2_c - a2 * b1_c
                    if det != 0:
                        x = (c1 * b2_c - c2 * a2) / det
                        if -2 <= x <= b1_max + 2:
                            xf = int(math.floor(x))
                            candidate_b1.update({xf - 2, xf - 1, xf, xf + 1, xf + 2})

        _add_line_intersections(lines)
        # 补充真实最大可交付等值线 b1 + b2 = K_max，覆盖 target_qty 不可达时的最优整数边界点（如 3a+4b<=6002, K_max=2000）
        k_max_est = 0
        for b1_probe in list(candidate_b1):
            ub_probe = _b2_ub_for(b1_probe)
            if ub_probe >= 0 and b1_probe + ub_probe > k_max_est:
                k_max_est = b1_probe + ub_probe
        if 0 < k_max_est < target_qty:
            k_lines = [(1, 1, k_max_est)]
            if k_max_est > 1:
                k_lines.append((1, 1, k_max_est - 1))
            for a1, a2, c1 in lines:
                for b1_c, b2_c, c2 in k_lines:
                    det = a1 * b2_c - a2 * b1_c
                    if det != 0:
                        x = (c1 * b2_c - c2 * a2) / det
                        if -2 <= x <= b1_max + 2:
                            xf = int(math.floor(x))
                            candidate_b1.update({xf - 2, xf - 1, xf, xf + 1, xf + 2})

    best: Optional[dict[str, Any]] = None
    for b1 in sorted(candidate_b1):
        b2_ub = _b2_ub_for(b1)
        if b2_ub < 0:
            continue
        for b2 in (b2_ub, max(0, b2_ub - 1)):
            scored = _score_plan([(p1, b1), (p2, b2)], inv, prefer_lowest_cost=prefer_lowest_cost)
            if scored is not None:
                if best is None or scored["rank_key"] < best["rank_key"]:
                    best = scored
                break
    return best, bool(full_scanned or all_steps_covered)


def _format_plan_output(
    plan_name: str,
    scored: dict[str, Any],
    *,
    target_qty: int,
    acknowledge_baseline_risks: bool,
    baseline_risk_placements: list[dict[str, Any]],
) -> dict[str, Any]:
    kitting_boards = int(scored["total_boards"])
    used_baseline_risk_refs: set[str] = set()
    variant_rows: list[dict[str, Any]] = []
    for idx, (prof, qty) in enumerate(scored["variants"], 1):
        used_baseline_risk_refs.update(prof["uses_baseline_risk_orig_refdes"])
        variant_rows.append({
            "variant_id": f"BOM-V{idx}",
            "build_qty": qty,
            "substitution_count_per_board": prof["substitution_count"],
            "per_board_sku_demand": prof["demand"],
            "refdes_assignment": prof["refdes_assignment"],
        })

    # 若方案中任意变体保留了带未解除基线风险的原件，且未获工程师显式签核确认，则工程放行上界严格为 0
    baseline_blockers = [
        b for b in baseline_risk_placements if b["refdes"] in used_baseline_risk_refs
    ]
    engineering_cleared = (
        kitting_boards if (acknowledge_baseline_risks or not baseline_blockers) else 0
    )
    ev = scored["eval"]
    unit_cost = (
        round(ev["total_procurement_cost_cny"] / kitting_boards, 4)
        if (kitting_boards > 0 and ev["total_procurement_cost_cny"] is not None)
        else None
    )
    return {
        "plan_name": plan_name,
        "target_qty": target_qty,
        "kitting_upper_bound_boards": kitting_boards,
        "engineering_cleared_boards": engineering_cleared,
        "shortfall_boards": max(0, target_qty - kitting_boards),
        "fulfillment_rate_pct": round((kitting_boards / target_qty) * 100.0, 2) if target_qty > 0 else 100.0,
        "bom_variant_count": len(variant_rows),
        "bom_variants": variant_rows,
        "total_procurement_cost_cny": ev["total_procurement_cost_cny"],
        "unit_ic_cost_per_board_cny": unit_cost,
        "sku_breakdown": ev["sku_breakdown"],
        "missing_price_skus": ev["missing_price_skus"],
        "baseline_risk_blockers": baseline_blockers,
        "baseline_risks_acknowledged": bool(acknowledge_baseline_risks),
    }


def _solve_board_core(
    profiles: list[dict[str, Any]],
    inv: dict[str, dict[str, Any]],
    target_qty: int,
    max_bom_variants: int,
    *,
    prefer_lowest_cost: bool,
) -> dict[str, Any]:
    max_raw = {sku: _max_raw_qty_for_sku(info) for sku, info in inv.items()}
    best = _score_plan([], inv, prefer_lowest_cost=prefer_lowest_cost)
    assert best is not None

    if not profiles or target_qty <= 0:
        return best, True

    # 1. 单 BOM 变体全量精确求解
    for prof in profiles:
        b = _max_boards_for_profile(prof, max_raw, target_qty, inv)
        scored = _score_plan([(prof, b)], inv, prefer_lowest_cost=prefer_lowest_cost)
        if scored is not None and scored["rank_key"] < best["rank_key"]:
            best = scored

    # 2. 双 BOM 变体二维凸多边形精确求解
    is_exact = True
    if max_bom_variants >= 2 and len(profiles) >= 2:
        prof_bmax = [_max_boards_for_profile(p, max_raw, target_qty, inv) for p in profiles]
        total_pair_scan_cost = sum(
            min(prof_bmax[i], prof_bmax[j]) + 1
            for i in range(len(profiles))
            for j in range(i + 1, len(profiles))
        )
        allow_scan = total_pair_scan_cost <= 250000
        for i in range(len(profiles)):
            for j in range(i + 1, len(profiles)):
                pair_res, pair_exact = _solve_pair_exact(
                    profiles[i], profiles[j], max_raw, target_qty, inv,
                    prefer_lowest_cost=prefer_lowest_cost,
                    allow_full_scan=allow_scan,
                )
                if not pair_exact:
                    is_exact = False
                if pair_res is not None and pair_res["rank_key"] < best["rank_key"]:
                    best = pair_res

    # 3. 若允许 >=3 变体且存在 >=3 种可选轮廓，在剩余库存上增量贪心补齐（严格单调不降，标记启发式）
    if max_bom_variants >= 3 and len(profiles) >= 3:
        is_exact = False
    if max_bom_variants >= 3 and best["total_boards"] < target_qty:
        cur_variants = list(best["variants"])
        used_sigs = {p["sig"] for p, _ in cur_variants}
        while len(cur_variants) < max_bom_variants and sum(q for _, q in cur_variants) < target_qty:
            rem_target = target_qty - sum(q for _, q in cur_variants)
            cur_usage: dict[str, int] = {}
            for p, q in cur_variants:
                for sku, c in p["demand"].items():
                    cur_usage[sku] = cur_usage.get(sku, 0) + c * q
            best_add: Optional[tuple[dict[str, Any], int, dict[str, Any]]] = None
            for prof in profiles:
                if prof["sig"] in used_sigs:
                    continue
                add_ub = rem_target
                for sku, c in prof["demand"].items():
                    rem_raw = max(0, max_raw.get(sku, 0) - cur_usage.get(sku, 0))
                    add_ub = min(add_ub, rem_raw // c)
                while add_ub > 0:
                    trial = _score_plan(
                        [*cur_variants, (prof, add_ub)], inv, prefer_lowest_cost=prefer_lowest_cost,
                    )
                    if trial is not None:
                        if best_add is None or trial["rank_key"] < best_add[2]["rank_key"]:
                            best_add = (prof, add_ub, trial)
                        break
                    add_ub -= 1
            if best_add is None or best_add[2]["rank_key"] >= best["rank_key"]:
                break
            cur_variants.append((best_add[0], best_add[1]))
            used_sigs.add(best_add[0]["sig"])
            best = best_add[2]

    return best, is_exact


def _independent_verify_plan_soundness(
    plan: dict[str, Any],
    cleaned_placements: list[dict[str, Any]],
    inv: dict[str, dict[str, Any]],
) -> bool:
    """独立后验校验器：从最终输出的逐位号 refdes_assignment 重新核算每个位号的真实准入资格、
    物理外围焊位无冲突性与库存硬约束，确保求解器输出 100% 可装配且零超卖。
    """
    by_ref = {pl["refdes"]: pl for pl in cleaned_placements}
    recomputed_usage: dict[str, int] = {}
    total_qty = 0
    for var in plan.get("bom_variants") or []:
        qty = int(var.get("build_qty") or 0)
        if qty <= 0:
            continue
        total_qty += qty
        assign = var.get("refdes_assignment") or {}
        if set(assign.keys()) != set(by_ref.keys()):
            return False
        matched_opts: list[dict[str, Any]] = []
        matched_refs: list[str] = []
        for ref, chosen in assign.items():
            pl = by_ref[ref]
            c_part = chosen.get("part_number")
            c_assigns = chosen.get("peripheral_assignments")
            if isinstance(c_assigns, list):
                c_sig = sorted(
                    (str(it.get("refdes") or "").strip().upper(), str(it.get("to_part") or "").strip().casefold())
                    for it in c_assigns
                    if isinstance(it, dict)
                )
                matched_opt = next(
                    (
                        opt for opt in pl["options"]
                        if opt["part_number"] == c_part
                        and sorted(
                            (r.upper(), p.casefold())
                            for r, p in (opt.get("peripheral_assignments") or [])
                        ) == c_sig
                    ),
                    None,
                )
            else:
                c_periph = sorted(chosen.get("peripheral_parts") or [])
                matched_opt = next(
                    (
                        opt for opt in pl["options"]
                        if opt["part_number"] == c_part
                        and sorted(opt.get("peripheral_parts") or []) == c_periph
                    ),
                    None,
                )
            if matched_opt is None:
                return False
            matched_refs.append(ref)
            matched_opts.append(matched_opt)
        resolved = _resolve_variant_demand_and_peripherals(matched_opts, matched_refs)
        if resolved is None:
            return False
        var_demand, _ = resolved
        for sku, cnt in var_demand.items():
            recomputed_usage[sku] = recomputed_usage.get(sku, 0) + cnt * qty
    if total_qty != int(plan.get("kitting_upper_bound_boards") or 0):
        return False
    ev = _evaluate_usage_against_inventory(recomputed_usage, inv)
    return bool(ev["feasible"])


def optimize_single_board_kitting(
    placements: list[dict[str, Any]],
    inventory: dict[str, dict[str, Any]],
    *,
    target_qty: int,
    max_bom_variants: int = 2,
    board_name: str = "Board1",
    default_attrition_pct: float = 0.0,
    default_feeder_loss_qty: int = 0,
    acknowledge_baseline_risks: bool = False,
) -> dict[str, Any]:
    """求解单块板卡在有限库存与电气硬约束下的齐套最大可交付数量与最低成本多版本 BOM 方案。"""
    acknowledge_baseline_risks = _require_strict_bool(
        acknowledge_baseline_risks, "acknowledge_baseline_risks",
    )
    if target_qty < 0:
        raise ValueError("target_qty 必须为非负整数")
    if max_bom_variants < 1:
        raise ValueError("max_bom_variants 必须 >= 1")

    inv, missing_stock_skus = _normalize_inventory(
        inventory,
        default_attrition_pct=default_attrition_pct,
        default_feeder_loss_qty=default_feeder_loss_qty,
    )
    cleaned, excluded_reject, blocked_manual, baseline_risk_placements = _extract_admissible_options(placements)
    profiles = _build_unique_variant_profiles(cleaned)

    # 1. 基线方案：仅使用原件 BOM
    orig_only_profiles = [p for p in profiles if p["substitution_count"] == 0]
    baseline_scored, _ = _solve_board_core(
        orig_only_profiles, inv, target_qty, max_bom_variants=1, prefer_lowest_cost=False,
    )
    baseline_plan = _format_plan_output(
        "baseline_original",
        baseline_scored,
        target_qty=target_qty,
        acknowledge_baseline_risks=acknowledge_baseline_risks,
        baseline_risk_placements=baseline_risk_placements,
    )

    # 2. 最大可交付齐套方案（主目标最大整板可交付，次目标最少 BOM 变体，再次低采购总价）
    max_kit_scored, max_kit_exact = _solve_board_core(
        profiles, inv, target_qty, max_bom_variants=max_bom_variants, prefer_lowest_cost=False,
    )
    max_kit_plan = _format_plan_output(
        "max_buildable_kitting",
        max_kit_scored,
        target_qty=target_qty,
        acknowledge_baseline_risks=acknowledge_baseline_risks,
        baseline_risk_placements=baseline_risk_placements,
    )

    # 3. 满足最大可交付数前提下的最低采购总价方案
    low_cost_scored, low_cost_exact = _solve_board_core(
        profiles, inv, target_qty, max_bom_variants=max_bom_variants, prefer_lowest_cost=True,
    )
    low_cost_plan = _format_plan_output(
        "lowest_cost_full_order",
        low_cost_scored,
        target_qty=target_qty,
        acknowledge_baseline_risks=acknowledge_baseline_risks,
        baseline_risk_placements=baseline_risk_placements,
    )

    # 独立后验校验（防任何分组/启发式偏差导致超卖、漏算外围件或物理焊位冲突）
    post_verified = all(
        _independent_verify_plan_soundness(p, cleaned, inv)
        for p in (baseline_plan, max_kit_plan, low_cost_plan)
    )
    if not post_verified:
        raise RuntimeError("齐套求解器内部独立后验校验失败：逐位号分配与物理焊位/库存约束不一致")

    rescued_boards = max_kit_plan["kitting_upper_bound_boards"] - baseline_plan["kitting_upper_bound_boards"]
    if max_kit_plan["kitting_upper_bound_boards"] == 0 and target_qty > 0:
        optimality_status = "INFEASIBLE"
    elif max_kit_exact and low_cost_exact:
        optimality_status = "EXACT_OPTIMAL"
    else:
        optimality_status = "HEURISTIC_FEASIBLE"

    # 4. 缺口根因与 MANUAL_REVIEW 潜在补证提示（严格不计入已放行可交付数）
    shortage_root_causes: list[dict[str, Any]] = []
    if max_kit_plan["shortfall_boards"] > 0:
        max_raw = {sku: _max_raw_qty_for_sku(info) for sku, info in inv.items()}
        # 找出在当前最佳方案或原件方案上最先卡死的瓶颈 SKU
        checked_skus: set[str] = set()
        for pl in cleaned:
            for opt in pl["options"]:
                checked_skus.add(opt["part_number"])
                for pp in opt.get("peripheral_parts") or []:
                    checked_skus.add(pp)
        for sku in sorted(checked_skus):
            info = inv.get(sku)
            avail = info["available_qty"] if info else 0
            cap_raw = max_raw.get(sku, 0)
            used_raw = max_kit_scored["raw_usage"].get(sku, 0)
            if used_raw >= cap_raw and (used_raw > 0 or avail == 0):
                shortage_root_causes.append({
                    "part_number": sku,
                    "available_qty": avail,
                    "max_raw_supportable": cap_raw,
                    "used_raw_in_best_plan": used_raw,
                    "reason": (
                        f"{sku} 库存仅 {avail} 颗（扣损耗/MOQ 后最多供 {cap_raw} 颗），已达物理耗尽上限。"
                    ),
                })

    manual_review_upside_hint: Optional[dict[str, Any]] = None
    if blocked_manual and max_kit_plan["shortfall_boards"] > 0:
        # 仅试算：如果工程师人工补证并使全部 MANUAL_REVIEW 候选通过，理论最多能多释放多少套（严禁混入正式结果）
        hypothetical_placements = []
        for pl in placements:
            new_cands = []
            for c in (pl.get("candidates") or []):
                nc = dict(c)
                if str(nc.get("verdict") or "").upper() == "MANUAL_REVIEW":
                    nc["verdict"] = "PASS"
                new_cands.append(nc)
            hypothetical_placements.append({**pl, "candidates": new_cands})
        hyp_cleaned, _, _, _ = _extract_admissible_options(hypothetical_placements)
        hyp_profiles = _build_unique_variant_profiles(hyp_cleaned)
        hyp_scored, _ = _solve_board_core(
            hyp_profiles, inv, target_qty, max_bom_variants=max_bom_variants, prefer_lowest_cost=False,
        )
        delta_potential = hyp_scored["total_boards"] - max_kit_plan["kitting_upper_bound_boards"]
        if delta_potential > 0:
            manual_review_upside_hint = {
                "unverified_potential_extra_boards": delta_potential,
                "counted_in_cleared_kitting": False,
                "blocked_candidates": blocked_manual,
                "note": (
                    f"若工程师按原厂资料补齐上述 MANUAL_REVIEW 证据且复算 PASS，理论可再释放最多 +{delta_potential} 套齐套产能；"
                    "未补证前严格不计入当前可交付数量。"
                ),
            }

    return {
        "ok": True,
        "board_name": board_name,
        "target_qty": target_qty,
        "max_bom_variants": max_bom_variants,
        "optimality_status": optimality_status,
        "scope_note": "条件齐套上界：仅覆盖本次评估指定的目标位号与库存字典，假设板卡其余未列 BOM 物料已齐套。",
        "kitting_rescued_boards": rescued_boards,
        "plans": {
            "baseline_original": baseline_plan,
            "max_buildable_kitting": max_kit_plan,
            "lowest_cost_full_order": low_cost_plan,
        },
        "excluded_reject_candidates": excluded_reject,
        "blocked_manual_review_candidates": blocked_manual,
        "manual_review_upside_hint": manual_review_upside_hint,
        "baseline_risk_placements": baseline_risk_placements,
        "missing_stock_skus": missing_stock_skus,
        "shortage_root_causes": shortage_root_causes,
        "invariants": {
            "electrical_pass_strictly_enforced": True,
            "reject_never_flipped_for_stock_or_price": True,
            "manual_review_excluded_from_cleared_kitting": True,
            "inventory_never_exceeded": True,
            "post_solve_independent_verified": post_verified,
        },
        "summary": (
            f"目标 {target_qty} 套（条件齐套上界，仅计指定评估位号）：原 BOM 仅可齐套 {baseline_plan['kitting_upper_bound_boards']} 套；"
            f"在严格遵守逐位号电气 PASS 约束下，按位号拆分替代后最高可齐套 {max_kit_plan['kitting_upper_bound_boards']} 套"
            f"（多挽救 {rescued_boards:+d} 套，使用 {max_kit_plan['bom_variant_count']} 个 BOM 变体）；"
            f"当前工程放行套数 = {max_kit_plan['engineering_cleared_boards']} 套。"
        ),
    }


def _solve_board_pooled_incremental(
    profiles: list[dict[str, Any]],
    prior_agg_usage: dict[str, int],
    inv_init: dict[str, dict[str, Any]],
    target_qty: int,
    max_bom_variants: int,
) -> list[tuple[dict[str, Any], int]]:
    """在共享库存池（含跨板合单 MOQ/包装倍数）下为单块板卡增量求解最佳变体分配。"""
    max_raw = {sku: _max_raw_qty_for_sku(info) for sku, info in inv_init.items()}

    def _pooled_feasible(board_variants: list[tuple[dict[str, Any], int]]) -> Optional[dict[str, Any]]:
        usage = dict(prior_agg_usage)
        for p, q in board_variants:
            if q <= 0:
                continue
            for sku, per_b in p["demand"].items():
                usage[sku] = usage.get(sku, 0) + per_b * q
        ev = _evaluate_usage_against_inventory(usage, inv_init)
        return ev if ev["feasible"] else None

    def _max_single(prof: dict[str, Any]) -> int:
        ub = target_qty
        for sku, c in prof["demand"].items():
            rem = max(0, max_raw.get(sku, 0) - prior_agg_usage.get(sku, 0))
            ub = min(ub, rem // c)
        while ub > 0:
            if _pooled_feasible([(prof, ub)]) is not None:
                return ub
            ub -= 1
        return 0

    best_vars: list[tuple[dict[str, Any], int]] = []
    best_key: tuple[Any, ...] = (0, 0, float("inf"), 0)

    def _consider(cand_vars: list[tuple[dict[str, Any], int]]) -> None:
        nonlocal best_vars, best_key
        active = [(p, q) for p, q in cand_vars if q > 0]
        ev = _pooled_feasible(active)
        if ev is None:
            return
        tb = sum(q for _, q in active)
        cost = ev["total_procurement_cost_cny"]
        cost_k = cost if cost is not None else float("inf")
        subs = sum(p["substitution_count"] * q for p, q in active)
        rk = (-tb, len(active), cost_k, subs)
        if rk < best_key:
            best_key = rk
            best_vars = active

    for prof in profiles:
        b = _max_single(prof)
        if b > 0:
            _consider([(prof, b)])

    if max_bom_variants >= 2 and len(profiles) >= 2:
        for i in range(len(profiles)):
            p1 = profiles[i]
            b1_max = _max_single(p1)
            for j in range(i + 1, len(profiles)):
                p2 = profiles[j]
                skus = sorted(set(p1["demand"]) | set(p2["demand"]))
                cand_b1: set[int] = {0, b1_max, target_qty}
                lines: list[tuple[int, int, int]] = [(1, 1, target_qty)]
                for sku in skus:
                    a1 = p1["demand"].get(sku, 0)
                    a2 = p2["demand"].get(sku, 0)
                    rem_cap = max(0, max_raw.get(sku, 0) - prior_agg_usage.get(sku, 0))
                    if a1 > 0 or a2 > 0:
                        lines.append((a1, a2, rem_cap))
                        if a1 > 0:
                            q_c = rem_cap // a1
                            cand_b1.update({q_c - 1, q_c, q_c + 1})
                for u in range(len(lines)):
                    a1, a2, c1 = lines[u]
                    for v in range(u + 1, len(lines)):
                        b1_c, b2_c, c2 = lines[v]
                        det = a1 * b2_c - a2 * b1_c
                        if det != 0:
                            x = (c1 * b2_c - c2 * a2) / det
                            if -1 <= x <= target_qty + 1:
                                xf = int(math.floor(x))
                                cand_b1.update({xf - 1, xf, xf + 1, xf + 2})
                if target_qty <= 250:
                    cand_b1.update(range(0, b1_max + 1))
                for b1 in sorted(cand_b1):
                    if b1 < 0 or b1 > b1_max:
                        continue
                    b2_ub = target_qty - b1
                    for sku in skus:
                        a1 = p1["demand"].get(sku, 0)
                        a2 = p2["demand"].get(sku, 0)
                        rem = max_raw.get(sku, 0) - prior_agg_usage.get(sku, 0) - a1 * b1
                        if rem < 0:
                            b2_ub = -1
                            break
                        if a2 > 0:
                            b2_ub = min(b2_ub, rem // a2)
                    if b2_ub < 0:
                        continue
                    for b2 in (b2_ub, max(0, b2_ub - 1)):
                        if _pooled_feasible([(p1, b1), (p2, b2)]) is not None:
                            _consider([(p1, b1), (p2, b2)])
                            break
    return best_vars


def optimize_multi_board_kitting(
    boards: list[dict[str, Any]],
    inventory: dict[str, dict[str, Any]],
    *,
    default_attrition_pct: float = 0.0,
    default_feeder_loss_qty: int = 0,
    acknowledge_baseline_risks: bool = False,
) -> dict[str, Any]:
    """多块板卡共享同一库存池的齐套配额联合优化（跨板合单 MOQ/包装倍数、严格库存守恒，零超卖）。

    同时比较：
    1. 联合枚举最优解（小规模共享池时直接求全局最优，解决如 Board1(A/B)+Board2(A-only) 互不抢占）；
    2. 优先级顺序与稀缺度优先顺序（约束最紧板卡先配额，再由高优板卡按合单库存补齐）。
    在确保全局库存严格守恒前提下，以最大总齐套套数为首要目标、按优先级分配为次目标择优。
    """
    acknowledge_baseline_risks = _require_strict_bool(
        acknowledge_baseline_risks, "acknowledge_baseline_risks",
    )
    if not boards:
        raise ValueError("boards 不能为空")
    inv_init, missing_stock_skus = _normalize_inventory(
        inventory,
        default_attrition_pct=default_attrition_pct,
        default_feeder_loss_qty=default_feeder_loss_qty,
    )
    max_raw_global = {sku: _max_raw_qty_for_sku(info) for sku, info in inv_init.items()}
    ordered = sorted(
        enumerate(boards),
        key=lambda item: (int(item[1].get("priority", 1)), item[0]),
    )

    prepared: list[dict[str, Any]] = []
    for orig_idx, b in ordered:
        b_name = str(b.get("board_name") or b.get("board_id") or "Board")
        t_qty = int(b.get("target_qty", 0))
        max_v = int(b.get("max_bom_variants", 2))
        b_ack = _require_strict_bool_field(
            b,
            "acknowledge_baseline_risks",
            f"boards[{orig_idx}].acknowledge_baseline_risks",
            default=acknowledge_baseline_risks,
        )
        cleaned, ex_rej, blk_mr, br_pl = _extract_admissible_options(b["placements"])
        profiles = _build_unique_variant_profiles(cleaned)
        orig_only = [p for p in profiles if p["substitution_count"] == 0]
        base_scored, _ = _solve_board_core(orig_only, inv_init, t_qty, max_bom_variants=1, prefer_lowest_cost=False)
        prepared.append({
            "board_name": b_name,
            "priority": int(b.get("priority", 1)),
            "target_qty": t_qty,
            "max_bom_variants": max_v,
            "ack": b_ack,
            "cleaned": cleaned,
            "profiles": profiles,
            "baseline_boards": int(base_scored["total_boards"]),
            "excluded_reject": ex_rej,
            "blocked_manual": blk_mr,
            "baseline_risk_placements": br_pl,
        })

    def _score_multi(alloc_by_board: list[list[tuple[dict[str, Any], int]]]) -> Optional[dict[str, Any]]:
        agg_raw: dict[str, int] = {}
        board_qtys: list[int] = []
        total_variants = 0
        total_subs = 0
        for b_info, b_vars in zip(prepared, alloc_by_board):
            active = [(p, q) for p, q in b_vars if q > 0]
            if len(active) > b_info["max_bom_variants"]:
                return None
            bq = sum(q for _, q in active)
            if bq > b_info["target_qty"]:
                return None
            board_qtys.append(bq)
            total_variants += len(active)
            for p, q in active:
                total_subs += p["substitution_count"] * q
                for sku, c in p["demand"].items():
                    agg_raw[sku] = agg_raw.get(sku, 0) + c * q
        ev = _evaluate_usage_against_inventory(agg_raw, inv_init)
        if not ev["feasible"]:
            return None
        total_kitting = sum(board_qtys)
        cost = ev["total_procurement_cost_cny"]
        cost_key = cost if cost is not None else float("inf")
        # 首要目标：最大化总齐套套数；次目标：按优先级依次最大化高优板交付；再次最少变体、最低采购总价、最少换料
        rank_key = (-total_kitting, tuple(-q for q in board_qtys), total_variants, cost_key, total_subs)
        return {
            "rank_key": rank_key,
            "alloc_by_board": [[(p, q) for p, q in bv if q > 0] for bv in alloc_by_board],
            "agg_raw": agg_raw,
            "global_eval": ev,
        }

    best_multi: Optional[dict[str, Any]] = _score_multi([[] for _ in prepared])
    optimality_status = "HEURISTIC_FEASIBLE"

    def _try_order(order_indices: list[int]) -> None:
        nonlocal best_multi
        agg: dict[str, int] = {}
        allocs: list[list[tuple[dict[str, Any], int]]] = [[] for _ in prepared]
        for idx in order_indices:
            bi = prepared[idx]
            chosen_vars = _solve_board_pooled_incremental(
                bi["profiles"], agg, inv_init, bi["target_qty"], bi["max_bom_variants"],
            )
            allocs[idx] = chosen_vars
            for p, q in chosen_vars:
                for sku, c in p["demand"].items():
                    agg[sku] = agg.get(sku, 0) + c * q
        cand = _score_multi(allocs)
        if cand is not None and (best_multi is None or cand["rank_key"] < best_multi["rank_key"]):
            best_multi = cand

    n_boards = len(prepared)
    # 候选顺序 1：严格按优先级；候选顺序 2：按可选变体稀缺度升序（最受限板卡先保供，避免灵活板卡误抢稀缺原件）
    _try_order(list(range(n_boards)))
    scarcity_order = sorted(
        range(n_boards),
        key=lambda i: (len(prepared[i]["profiles"]), prepared[i]["priority"], i),
    )
    if scarcity_order != list(range(n_boards)):
        _try_order(scarcity_order)
    if n_boards <= 4:
        for perm in itertools.permutations(range(n_boards)):
            _try_order(list(perm))

    # 联合精确分支定界搜索（当板卡数 <= 4、每板完整生成全部合法单/双变体分配且搜索树未截断时声明 EXACT_OPTIMAL；
    # 一旦任何板卡跳过双变体枚举、允许 >=3 变体且轮廓>=3、或搜索超限时严格降级为 HEURISTIC_FEASIBLE）
    if n_boards <= 4:
        per_board_cands: list[list[tuple[list[tuple[dict[str, Any], int]], dict[str, int], int]]] = []
        exact_feasible = True
        for bi in prepared:
            cands: list[tuple[list[tuple[dict[str, Any], int]], dict[str, int], int]] = [([], {}, 0)]
            t_qty = bi["target_qty"]
            profs = bi["profiles"]
            can_enum_all = (
                t_qty <= 30
                and len(profs) <= 8
                and not (bi["max_bom_variants"] >= 3 and len(profs) >= 3)
            )
            if can_enum_all:
                for p in profs:
                    ub = _max_boards_for_profile(p, max_raw_global, t_qty, inv_init)
                    for q in range(1, ub + 1):
                        usage = {sku: c * q for sku, c in p["demand"].items()}
                        cands.append(([(p, q)], usage, q))
                if bi["max_bom_variants"] >= 2 and len(profs) >= 2:
                    overflow = False
                    for i in range(len(profs)):
                        if overflow:
                            break
                        p1 = profs[i]
                        ub1 = _max_boards_for_profile(p1, max_raw_global, t_qty, inv_init)
                        for j in range(i + 1, len(profs)):
                            if overflow:
                                break
                            p2 = profs[j]
                            ub2 = _max_boards_for_profile(p2, max_raw_global, t_qty, inv_init)
                            shared_skus = set(p1["demand"].keys()) | set(p2["demand"].keys())
                            for q1 in range(1, ub1 + 1):
                                q2_cap = min(ub2, t_qty - q1)
                                for sku in shared_skus:
                                    a1 = p1["demand"].get(sku, 0)
                                    a2 = p2["demand"].get(sku, 0)
                                    rem = max_raw_global.get(sku, 0) - a1 * q1
                                    if rem < 0:
                                        q2_cap = 0
                                        break
                                    if a2 > 0:
                                        q2_cap = min(q2_cap, rem // a2)
                                for q2 in range(1, q2_cap + 1):
                                    usage = {
                                        sku: p1["demand"].get(sku, 0) * q1 + p2["demand"].get(sku, 0) * q2
                                        for sku in shared_skus
                                    }
                                    cands.append(([(p1, q1), (p2, q2)], usage, q1 + q2))
                                    if len(cands) > 2500:
                                        overflow = True
                                        exact_feasible = False
                                        break
                                if overflow:
                                    break
            else:
                exact_feasible = False
            cands.sort(key=lambda item: -item[2])
            per_board_cands.append(cands)

        if exact_feasible:
            board_max_q = [cands[0][2] if cands else 0 for cands in per_board_cands]
            suffix_max_q = [0] * (n_boards + 1)
            for idx in range(n_boards - 1, -1, -1):
                suffix_max_q[idx] = suffix_max_q[idx + 1] + board_max_q[idx]

            node_limit = 100_000
            nodes_visited = 0
            search_complete = True
            cur_alloc: list[list[tuple[dict[str, Any], int]]] = [[] for _ in range(n_boards)]

            def _dfs(idx: int, cur_usage: dict[str, int], cur_boards: int) -> None:
                nonlocal best_multi, nodes_visited, search_complete
                if not search_complete:
                    return
                best_boards = -best_multi["rank_key"][0] if best_multi is not None else 0
                if cur_boards + suffix_max_q[idx] < best_boards:
                    return
                if idx == n_boards:
                    nodes_visited += 1
                    if nodes_visited > node_limit:
                        search_complete = False
                        return
                    cand = _score_multi(cur_alloc)
                    if cand is not None and (best_multi is None or cand["rank_key"] < best_multi["rank_key"]):
                        best_multi = cand
                    return
                for alloc_vars, usage, bq in per_board_cands[idx]:
                    if not search_complete:
                        return
                    if cur_boards + bq + suffix_max_q[idx + 1] < (
                        -best_multi["rank_key"][0] if best_multi is not None else 0
                    ):
                        break
                    ok_raw = True
                    for sku, cnt in usage.items():
                        if cur_usage.get(sku, 0) + cnt > max_raw_global.get(sku, 0):
                            ok_raw = False
                            break
                    if not ok_raw:
                        continue
                    next_usage = dict(cur_usage)
                    for sku, cnt in usage.items():
                        next_usage[sku] = next_usage.get(sku, 0) + cnt
                    cur_alloc[idx] = alloc_vars
                    _dfs(idx + 1, next_usage, cur_boards + bq)

            _dfs(0, {}, 0)
            if search_complete:
                optimality_status = "EXACT_OPTIMAL"

    assert best_multi is not None
    global_eval = best_multi["global_eval"]
    per_board_results: list[dict[str, Any]] = []
    total_target = 0
    total_kitting = 0
    total_cleared = 0

    for bi, b_vars in zip(prepared, best_multi["alloc_by_board"]):
        b_qty = sum(q for _, q in b_vars)
        used_br_refs: set[str] = set()
        variant_rows: list[dict[str, Any]] = []
        for v_idx, (prof, q) in enumerate(b_vars, 1):
            used_br_refs.update(prof["uses_baseline_risk_orig_refdes"])
            variant_rows.append({
                "variant_id": f"BOM-V{v_idx}",
                "build_qty": q,
                "substitution_count_per_board": prof["substitution_count"],
                "per_board_sku_demand": prof["demand"],
                "refdes_assignment": prof["refdes_assignment"],
            })
        br_blockers = [
            b for b in bi["baseline_risk_placements"] if b["refdes"] in used_br_refs
        ]
        b_cleared = b_qty if (bi["ack"] or not br_blockers) else 0
        total_target += bi["target_qty"]
        total_kitting += b_qty
        total_cleared += b_cleared
        per_board_results.append({
            "board_name": bi["board_name"],
            "priority": bi["priority"],
            "target_qty": bi["target_qty"],
            "baseline_kitting_boards": bi["baseline_boards"],
            "allocated_kitting_boards": b_qty,
            "engineering_cleared_boards": b_cleared,
            "bom_variant_count": len(variant_rows),
            "bom_variants": variant_rows,
            "shortfall_boards": max(0, bi["target_qty"] - b_qty),
            "baseline_risk_blockers": br_blockers,
            "excluded_reject_candidates": bi["excluded_reject"],
            "blocked_manual_review_candidates": bi["blocked_manual"],
        })

    if total_kitting == 0 and total_target > 0:
        optimality_status = "INFEASIBLE"

    remaining_after: dict[str, int] = {}
    for sku, info in sorted(inv_init.items()):
        bd = global_eval["sku_breakdown"].get(sku)
        if bd is None:
            remaining_after[sku] = int(info["available_qty"])
        else:
            remaining_after[sku] = int(bd.get("remaining_after_build", 0))

    return {
        "ok": True,
        "board_count": len(boards),
        "optimality_status": optimality_status,
        "scope_note": "条件齐套上界（多板共享库存池）：仅覆盖各板指定评估位号与共享库存字典，假设其余 BOM 物料齐套，同 SKU 跨板合单计 MOQ 与包装倍数。",
        "total_target_boards": total_target,
        "total_kitting_upper_bound_boards": total_kitting,
        "total_engineering_cleared_boards": total_cleared,
        "total_shortfall_boards": max(0, total_target - total_kitting),
        "per_board_allocations": per_board_results,
        "shared_inventory_summary": global_eval["sku_breakdown"],
        "global_inventory_conserved": bool(global_eval["feasible"]),
        "total_shared_procurement_cost_cny": global_eval["total_procurement_cost_cny"],
        "remaining_inventory_after_all_boards": remaining_after,
        "missing_stock_skus": missing_stock_skus,
        "summary": (
            f"多板共享库存联合齐套（共 {len(boards)} 块板、目标合计 {total_target} 套）："
            f"累计可齐套 {total_kitting} 套（工程放行 {total_cleared} 套），"
            f"全局库存守恒={global_eval['feasible']}。"
        ),
    }


def ldo_baseline_blocks_original(baseline: dict[str, Any]) -> bool:
    """保留原件也必须满足板级身份、网络和电容硬约束，确认基线风险不能豁免这些拒绝项。"""
    blocked = {"board_provenance", "cout_stability"}
    return any(not blocked.isdisjoint(baseline.get(key) or ()) for key in ("failed_checks", "review_checks"))


def build_kitting_placements_from_compare_report(
    compare_report: dict[str, Any],
    *,
    baseline_risk_by_refdes: Optional[dict[str, tuple[bool, list[str]]]] = None,
    provenance_blocked_refdes: Optional[set[str]] = None,
) -> list[dict[str, Any]]:
    """将 `compare_candidates` 确定性多候选比选报告直接转换为齐套求解器输入 placements。

    板级身份、网络或实装电容硬约束失效的位号（`provenance_blocked_refdes`）直接置 `original_allowed=False`，
    即使显式传 `acknowledge_baseline_risks=True` 也严禁放行。
    """
    orig_part = str(compare_report["orig_part"])
    refdes_list = [str(r).strip() for r in list(compare_report["refdes"])]
    ranking = list(compare_report.get("ranking") or [])
    br_map = {str(k).strip().upper(): v for k, v in (baseline_risk_by_refdes or {}).items()}
    prov_blocked = {str(k).strip().upper() for k in (provenance_blocked_refdes or set())}

    placements: list[dict[str, Any]] = []
    for ref in refdes_list:
        cands: list[dict[str, Any]] = []
        for row in ranking:
            per_ref = {str(k).strip().upper(): v for k, v in (row.get("per_refdes") or {}).items()}
            cell = per_ref.get(ref.upper())
            if not cell:
                continue
            status = str(cell.get("status") or "REJECT").upper()
            cands.append({
                "part_number": row.get("part_number") or row.get("part"),
                "verdict": status,
                "missing_evidence": list(cell.get("missing_evidence") or []),
                "reason": cell.get("summary") or "",
            })
        has_br, br_notes = br_map.get(ref.upper(), (False, []))
        is_prov_bad = ref.upper() in prov_blocked
        placements.append({
            "refdes": ref,
            "original_part": orig_part,
            "original_allowed": not is_prov_bad,
            "original_baseline_risk": bool(has_br or is_prov_bad),
            "original_baseline_notes": list(br_notes),
            "candidates": cands,
        })
    return placements


def build_inventory_from_pricing_catalog(
    pricing_catalog: dict[str, Any],
    *,
    stock_overrides: Optional[dict[str, int]] = None,
) -> dict[str, dict[str, Any]]:
    """将 SpecGuard 离线参考报价目录（`supply_intel.load_pricing_catalog`）转换为齐套库存结构。"""
    inv: dict[str, dict[str, Any]] = {}
    overrides = stock_overrides or {}
    for entry in (pricing_catalog.get("by_part") or {}).values():
        part = entry.get("part_number")
        if not part:
            continue
        avail = overrides.get(part, entry.get("stock_qty"))
        inv[part] = {
            "part_number": part,
            "lcsc": entry.get("lcsc"),
            "available_qty": avail,
            "unit_price_cny": entry.get("unit_price_cny"),
            "moq": entry.get("moq") or 1,
            "order_multiple": entry.get("order_multiple") or 1,
            "price_breaks": entry.get("price_breaks") or [],
        }
    for part, qty in overrides.items():
        if part not in inv:
            q = lookup_quote(pricing_catalog, part_number=part)
            inv[part] = {
                "part_number": part,
                "lcsc": q.get("lcsc") if q else None,
                "available_qty": qty,
                "unit_price_cny": q.get("unit_price_cny") if q else None,
                "moq": (q.get("moq") if q else None) or 1,
                "order_multiple": (q.get("order_multiple") if q else None) or 1,
                "price_breaks": (q.get("price_breaks") if q else None) or [],
            }
    return inv
