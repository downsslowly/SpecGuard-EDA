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
    # 避免浮点精度导致 100 * 1.00 = 100.00000000000001 误进位
    scaled = raw_qty * (1.0 + float(attrition_pct) / 100.0)
    req_qty = int(math.ceil(scaled - 1e-12)) + int(feeder_loss_qty)
    # 采购量必须同时满足 >= req_qty、>= moq，且严格为 order_multiple 的整数倍
    base_qty = max(req_qty, moq_eff)
    order_qty = int(math.ceil(base_qty / mult_eff)) * mult_eff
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


def _extract_admissible_options(
    placements: list[dict[str, Any]],
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    """对每个位号执行电气硬约束门控：剔除 REJECT 与 MANUAL_REVIEW，仅保留已 PASS 选项。"""
    cleaned: list[dict[str, Any]] = []
    excluded_reject: list[dict[str, Any]] = []
    blocked_manual: list[dict[str, Any]] = []
    baseline_risk_placements: list[dict[str, Any]] = []

    for pl in placements:
        ref = str(pl["refdes"]).strip()
        orig_part = str(pl["original_part"]).strip()
        orig_allowed = bool(pl.get("original_allowed", True))
        has_baseline_risk = bool(pl.get("original_baseline_risk", False))
        baseline_notes = list(pl.get("original_baseline_notes") or [])
        if has_baseline_risk:
            baseline_risk_placements.append({
                "refdes": ref,
                "original_part": orig_part,
                "notes": baseline_notes or [f"{ref} 原件 {orig_part} 存在未解除的原设计基线风险"],
            })

        admissible: list[dict[str, Any]] = []
        seen_parts: set[str] = set()
        if orig_allowed:
            admissible.append({
                "part_number": orig_part,
                "is_original": True,
                "verdict": "ORIGINAL",
                "peripheral_parts": [],
            })
            seen_parts.add(orig_part.casefold())

        for cand in (pl.get("candidates") or []):
            cpart = str(cand.get("part_number") or "").strip()
            if not cpart:
                continue
            verdict = str(cand.get("verdict") or "").strip().upper()
            if verdict in _PASS_VERDICTS:
                periph_parts = [
                    str(ch["to_part"]).strip()
                    for ch in (cand.get("peripheral_changes") or [])
                    if isinstance(ch, dict) and ch.get("to_part")
                ]
                # 若是 JOINT_PASS_WITH_PERIPHERAL_ECO，必须显式携带 joint_verdict='PASS' 且给出配套外围件清单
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
                if cpart.casefold() not in seen_parts:
                    admissible.append({
                        "part_number": cpart,
                        "is_original": False,
                        "verdict": verdict,
                        "peripheral_parts": periph_parts,
                    })
                    seen_parts.add(cpart.casefold())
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


def _profile_demand(assignment: tuple[dict[str, Any], ...]) -> dict[str, int]:
    demand: dict[str, int] = {}
    for opt in assignment:
        p = opt["part_number"]
        demand[p] = demand.get(p, 0) + 1
        for pp in opt.get("peripheral_parts") or []:
            demand[pp] = demand.get(pp, 0) + 1
    return demand


def _build_unique_variant_profiles(
    cleaned_placements: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """构造去重后的可行单板 BOM 变体轮廓；对相同库存需求的变体保留改动位号最少者。"""
    if not cleaned_placements or any(not pl["options"] for pl in cleaned_placements):
        return []

    # 限制笛卡尔积规模：超过 4096 时按相同候选集合合并槽位，保证大板依然确定性毫秒级收敛
    total_combos = 1
    for pl in cleaned_placements:
        total_combos *= len(pl["options"])

    best_by_sig: dict[tuple[tuple[str, int], ...], dict[str, Any]] = {}

    if total_combos <= 4096:
        option_lists = [pl["options"] for pl in cleaned_placements]
        for combo in itertools.product(*option_lists):
            demand = _profile_demand(combo)
            sig = tuple(sorted(demand.items()))
            sub_count = sum(0 if opt["is_original"] else 1 for opt in combo)
            mapping = {
                cleaned_placements[i]["refdes"]: {
                    "part_number": combo[i]["part_number"],
                    "is_original": combo[i]["is_original"],
                    "verdict": combo[i]["verdict"],
                    "peripheral_parts": list(combo[i].get("peripheral_parts") or []),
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
                "uses_baseline_risk_orig_refdes": uses_baseline_risk_orig,
            }
            prev = best_by_sig.get(sig)
            if prev is None or (sub_count, len(uses_baseline_risk_orig)) < (
                prev["substitution_count"], len(prev["uses_baseline_risk_orig_refdes"])
            ):
                best_by_sig[sig] = cand_entry
    else:
        # 按完整选项签名（含原件标志、结论、配套外围器件集合及位号原件基线风险）分组，绝不合并不同外围需求的位号
        groups: dict[Any, list[dict[str, Any]]] = {}
        for pl in cleaned_placements:
            gkey = (
                bool(pl["original_baseline_risk"]),
                tuple(
                    (
                        opt["part_number"],
                        bool(opt["is_original"]),
                        str(opt["verdict"]),
                        tuple(sorted(opt.get("peripheral_parts") or [])),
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
            demand: dict[str, int] = {}
            sub_count = 0
            uses_baseline_risk_orig: list[str] = []
            for g, counts in zip(group_items, chosen_counts):
                idx = 0
                for opt_i, cnt in enumerate(counts):
                    opt = g[0]["options"][opt_i]
                    for _ in range(cnt):
                        pl = g[idx]
                        idx += 1
                        mapping[pl["refdes"]] = {
                            "part_number": opt["part_number"],
                            "is_original": opt["is_original"],
                            "verdict": opt["verdict"],
                            "peripheral_parts": list(opt.get("peripheral_parts") or []),
                        }
                        p = opt["part_number"]
                        demand[p] = demand.get(p, 0) + 1
                        for pp in opt.get("peripheral_parts") or []:
                            demand[pp] = demand.get(pp, 0) + 1
                        if not opt["is_original"]:
                            sub_count += 1
                        elif pl["original_baseline_risk"]:
                            uses_baseline_risk_orig.append(pl["refdes"])
            sig = tuple(sorted(demand.items()))
            cand_entry = {
                "demand": demand,
                "sig": sig,
                "substitution_count": sub_count,
                "refdes_assignment": mapping,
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


def _solve_pair_exact(
    p1: dict[str, Any],
    p2: dict[str, Any],
    max_raw: dict[str, int],
    target_qty: int,
    inv: dict[str, dict[str, Any]],
    *,
    prefer_lowest_cost: bool,
) -> Optional[dict[str, Any]]:
    """在二维整数可行多边形上对双 BOM 变体 (p1, p2) 执行精确顶点与阶梯价/MOQ 临界点搜索。"""
    b1_max = _max_boards_for_profile(p1, max_raw, target_qty, inv)
    skus = sorted(set(p1["demand"].keys()) | set(p2["demand"].keys()))
    candidate_b1: set[int] = {0, b1_max, target_qty}

    # 收集所有库存上限线、目标总数线以及阶梯价/MOQ 临界线（解决 target_qty > 250 时大订单阶梯价跳变最优解）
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
                thresholds: set[int] = set()
                if int(info.get("moq") or 1) > 1:
                    thresholds.add(int(info["moq"]))
                for br in (info.get("price_breaks") or []):
                    if isinstance(br, dict):
                        mq = br.get("min_qty", br.get("qty"))
                        if mq is not None and int(mq) > 0:
                            thresholds.add(int(mq))
                for thr in sorted(thresholds):
                    raw_thr = _min_raw_for_purchase_threshold(info, thr)
                    if 0 < raw_thr <= cap + max(a1, a2):
                        lines.append((a1, a2, raw_thr))
                        if a1 > 0:
                            q_thr = raw_thr // a1
                            candidate_b1.update({q_thr - 1, q_thr, q_thr + 1})

    for i in range(len(lines)):
        a1, a2, c1 = lines[i]
        for j in range(i + 1, len(lines)):
            b1_c, b2_c, c2 = lines[j]
            det = a1 * b2_c - a2 * b1_c
            if det != 0:
                x = (c1 * b2_c - c2 * a2) / det
                if -1 <= x <= target_qty + 1:
                    xf = int(math.floor(x))
                    candidate_b1.update({xf - 1, xf, xf + 1, xf + 2})

    # 若 target_qty <= 500，附加全区间整数扫描，确保任何离散包装/损耗边界零遗漏
    if target_qty <= 500:
        candidate_b1.update(range(0, b1_max + 1))

    best: Optional[dict[str, Any]] = None
    for b1 in sorted(candidate_b1):
        if b1 < 0 or b1 > b1_max:
            continue
        b2_ub = target_qty - b1
        for sku in skus:
            a1 = p1["demand"].get(sku, 0)
            a2 = p2["demand"].get(sku, 0)
            rem = max_raw.get(sku, 0) - a1 * b1
            if rem < 0:
                b2_ub = -1
                break
            if a2 > 0:
                b2_ub = min(b2_ub, rem // a2)
        if b2_ub < 0:
            continue
        # 检验 b2 = b2_ub 及其向下微调（应对 MOQ/包装倍数）
        for b2 in (b2_ub, max(0, b2_ub - 1)):
            scored = _score_plan([(p1, b1), (p2, b2)], inv, prefer_lowest_cost=prefer_lowest_cost)
            if scored is not None:
                if best is None or scored["rank_key"] < best["rank_key"]:
                    best = scored
                break
    return best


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
        return best

    # 1. 单 BOM 变体全量精确求解
    for prof in profiles:
        b = _max_boards_for_profile(prof, max_raw, target_qty, inv)
        scored = _score_plan([(prof, b)], inv, prefer_lowest_cost=prefer_lowest_cost)
        if scored is not None and scored["rank_key"] < best["rank_key"]:
            best = scored

    # 2. 双 BOM 变体二维凸多边形精确求解
    if max_bom_variants >= 2 and len(profiles) >= 2:
        for i in range(len(profiles)):
            for j in range(i + 1, len(profiles)):
                pair_res = _solve_pair_exact(
                    profiles[i], profiles[j], max_raw, target_qty, inv,
                    prefer_lowest_cost=prefer_lowest_cost,
                )
                if pair_res is not None and pair_res["rank_key"] < best["rank_key"]:
                    best = pair_res

    # 3. 若允许 >=3 变体且尚未满单，在剩余库存上增量贪心补齐（严格单调不降）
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

    return best


def _independent_verify_plan_soundness(
    plan: dict[str, Any],
    cleaned_placements: list[dict[str, Any]],
    inv: dict[str, dict[str, Any]],
) -> bool:
    """独立后验校验器：从最终输出的逐位号 refdes_assignment 重新核算每个位号的真实准入资格与外围器件用量，
    确保求解器输出与库存硬约束 100% 一致（杜绝大板分组压缩等任何潜在偏差）。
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
        for ref, chosen in assign.items():
            pl = by_ref[ref]
            c_part = chosen.get("part_number")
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
            recomputed_usage[c_part] = recomputed_usage.get(c_part, 0) + qty
            for pp in matched_opt.get("peripheral_parts") or []:
                recomputed_usage[pp] = recomputed_usage.get(pp, 0) + qty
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
    baseline_scored = _solve_board_core(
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
    max_kit_scored = _solve_board_core(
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
    low_cost_scored = _solve_board_core(
        profiles, inv, target_qty, max_bom_variants=max_bom_variants, prefer_lowest_cost=True,
    )
    low_cost_plan = _format_plan_output(
        "lowest_cost_full_order",
        low_cost_scored,
        target_qty=target_qty,
        acknowledge_baseline_risks=acknowledge_baseline_risks,
        baseline_risk_placements=baseline_risk_placements,
    )

    # 独立后验校验（防任何分组/启发式偏差导致超卖或漏算外围件）
    post_verified = all(
        _independent_verify_plan_soundness(p, cleaned, inv)
        for p in (baseline_plan, max_kit_plan, low_cost_plan)
    )
    if not post_verified:
        raise RuntimeError("齐套求解器内部独立后验校验失败：逐位号分配与库存约束不一致")

    rescued_boards = max_kit_plan["kitting_upper_bound_boards"] - baseline_plan["kitting_upper_bound_boards"]
    if max_kit_plan["kitting_upper_bound_boards"] == 0 and target_qty > 0:
        optimality_status = "INFEASIBLE"
    elif max_bom_variants <= 2:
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
        hyp_scored = _solve_board_core(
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
    for _, b in ordered:
        b_name = str(b.get("board_name") or b.get("board_id") or "Board")
        t_qty = int(b.get("target_qty", 0))
        max_v = int(b.get("max_bom_variants", 2))
        b_ack = bool(b.get("acknowledge_baseline_risks", acknowledge_baseline_risks))
        cleaned, ex_rej, blk_mr, br_pl = _extract_admissible_options(b["placements"])
        profiles = _build_unique_variant_profiles(cleaned)
        orig_only = [p for p in profiles if p["substitution_count"] == 0]
        base_scored = _solve_board_core(orig_only, inv_init, t_qty, max_bom_variants=1, prefer_lowest_cost=False)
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

    # 联合精确枚举（当板卡数 <= 4 且每块板单/双变体候选分配总数 <= 20000 时直接求全局精确最优）
    if n_boards <= 4:
        per_board_cands: list[list[list[tuple[dict[str, Any], int]]]] = []
        exact_feasible = True
        for bi in prepared:
            cands: list[list[tuple[dict[str, Any], int]]] = [[]]
            t_qty = bi["target_qty"]
            profs = bi["profiles"]
            if t_qty <= 20 and len(profs) <= 8:
                for p in profs:
                    ub = _max_boards_for_profile(p, max_raw_global, t_qty, inv_init)
                    for q in range(1, ub + 1):
                        cands.append([(p, q)])
                if bi["max_bom_variants"] >= 2 and len(profs) >= 2 and t_qty <= 10:
                    for i in range(len(profs)):
                        p1 = profs[i]
                        ub1 = _max_boards_for_profile(p1, max_raw_global, t_qty, inv_init)
                        for j in range(i + 1, len(profs)):
                            p2 = profs[j]
                            ub2 = _max_boards_for_profile(p2, max_raw_global, t_qty, inv_init)
                            for q1 in range(1, ub1 + 1):
                                for q2 in range(1, min(ub2, t_qty - q1) + 1):
                                    cands.append([(p1, q1), (p2, q2)])
            else:
                exact_feasible = False
                for p in profs:
                    ub = _max_boards_for_profile(p, max_raw_global, t_qty, inv_init)
                    if ub > 0:
                        cands.append([(p, ub)])
            per_board_cands.append(cands)
        prod_size = 1
        for c in per_board_cands:
            prod_size *= len(c)
        if prod_size <= 20000:
            for combo in itertools.product(*per_board_cands):
                cand = _score_multi(list(combo))
                if cand is not None and (best_multi is None or cand["rank_key"] < best_multi["rank_key"]):
                    best_multi = cand
            if exact_feasible and all(bi["max_bom_variants"] <= 2 for bi in prepared):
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


def build_kitting_placements_from_compare_report(
    compare_report: dict[str, Any],
    *,
    baseline_risk_by_refdes: Optional[dict[str, tuple[bool, list[str]]]] = None,
) -> list[dict[str, Any]]:
    """将 `compare_candidates` 确定性多候选比选报告直接转换为齐套求解器输入 placements。"""
    orig_part = str(compare_report["orig_part"])
    refdes_list = list(compare_report["refdes"])
    ranking = list(compare_report.get("ranking") or [])
    br_map = baseline_risk_by_refdes or {}

    placements: list[dict[str, Any]] = []
    for ref in refdes_list:
        cands: list[dict[str, Any]] = []
        for row in ranking:
            cell = (row.get("per_refdes") or {}).get(ref)
            if not cell:
                continue
            status = str(cell.get("status") or "REJECT").upper()
            cands.append({
                "part_number": row.get("part_number") or row.get("part"),
                "verdict": status,
                "missing_evidence": list(cell.get("missing_evidence") or []),
                "reason": cell.get("summary") or "",
            })
        has_br, br_notes = br_map.get(ref, (False, []))
        placements.append({
            "refdes": ref,
            "original_part": orig_part,
            "original_baseline_risk": bool(has_br),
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
