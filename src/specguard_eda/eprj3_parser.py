"""嘉立创 EDA 专业版 .eprj3 整目录解析器与改前/改后等价审计器。

核心特性：
1. 严格遵循 EasyEDA V3 日志文档最终一致性语义（按 ticket 取最新、识别 "" 删除墓碑与 DELETE_DOC）。
2. 严格区分 SCH_PAGE / PCB 板上真实实例与嵌入的 DEVICE / SYMBOL / FOOTPRINT 库定义。
3. 合并 DEVICE 元数据与实例 ATTR 覆写，还原真实料号（Manufacturer Part / Supplier Part / DeviceName）、封装与 BOM 分组。
4. 既解析 .esch2 原理图引脚与导线/网络标签连通图，也解析 .epcb2 权威 PAD_NET 焊盘→网络映射与非目标布局布线指纹。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any, Optional, TypeVar

from specguard_eda.part_catalog import (
    _parse_cap_nominal_uf, resolve_candidate_lcsc, unresolved_cap_values, validate_mlcc_identity,
)
from specguard_eda.models import (
    BoardSnapshot,
    ComponentInstance,
    MosfetOperatingCondition,
    OperatingCondition,
    PcbComponentSnapshot,
    RefdesContext,
)

# PCB 物理布线、过孔与铺铜记录类型（用于零旁改指纹比对）
PCB_ROUTING_TYPES = frozenset({
    "LINE", "ARC", "VIA", "POLY", "POUR", "POURED",
    "REGION", "FILL", "TRACK", "COPPER", "HOLE", "PAD",
})

# 电源/地网络符号或图框识别关键词
NON_BOM_TAGS = frozenset({"特殊器件", "Drawing", "NetFlag", "NetPort"})


class V3Documents(dict[tuple[str, str], dict[tuple[str, str], tuple[int, Any, Any]]]):
    """保留原有文档索引，另列最高 ticket 无法唯一裁决的记录。"""

    def __init__(self) -> None:
        super().__init__()
        self.ticket_conflicts: list[dict[str, Any]] = []


def parse_v3_log_file(path: Path) -> V3Documents:
    """解析 V3 `.esch2` / `.epcb2` / `.epan2` 日志文件，按最终一致性归并每个内嵌文档的最新记录。

    返回: {(docType, docUuid): {(recordType, serializedId): (ticket, rawId, body_or_None)}}
    """
    docs = V3Documents()
    deleted_docs: set[tuple[str, str]] = set()
    ties: dict[tuple[tuple[str, str], tuple[str, str]], dict[str, Any]] = {}
    cur_doc: Optional[tuple[str, str]] = None

    with path.open("r", encoding="utf-8", errors="replace") as f:
        for raw_line in f:
            line = raw_line.strip()
            if "||" not in line:
                continue
            head_s, body_s = line.split("||", 1)
            body_s = body_s.rstrip("|")
            try:
                head = json.loads(head_s)
            except json.JSONDecodeError:
                continue
            rec_type = head.get("type")
            ticket = int(head.get("ticket") or 0)
            rec_id = head.get("id")

            if body_s == "" or body_s == '""':
                body = None
            else:
                try:
                    body = json.loads(body_s)
                except json.JSONDecodeError:
                    body = body_s

            if rec_type == "DOCHEAD" and isinstance(body, dict):
                cur_doc = (str(body.get("docType") or ""), str(body.get("uuid") or ""))
                docs.setdefault(cur_doc, {})
                continue
            if rec_type == "DELETE_DOC" and cur_doc is not None:
                deleted_docs.add(cur_doc)
                continue
            if cur_doc is None:
                continue

            id_key = json.dumps(rec_id, sort_keys=True, ensure_ascii=False)
            rec_key = (str(rec_type), id_key)
            bucket = docs[cur_doc]
            previous = bucket.get(rec_key)
            if previous is None or ticket > previous[0]:
                ties.pop((cur_doc, rec_key), None)
                bucket[rec_key] = (ticket, rec_id, body)
            elif ticket == previous[0]:
                variants = ties.setdefault((cur_doc, rec_key), {})
                for variant in (previous[2], body):
                    variants[_canonical_json(variant)] = variant

    for dd in deleted_docs:
        docs.pop(dd, None)
    for (doc, key), variants in sorted(ties.items()):
        if doc not in docs or len(variants) == 1:
            continue
        ticket, rid, _ = docs[doc][key]
        bodies = [variants[k] for k in sorted(variants)]
        docs.ticket_conflicts.append({
            "kind": "TICKET_CONFLICT", "doc_type": doc[0], "doc_uuid": doc[1],
            "record_type": key[0], "id": rid, "ticket": ticket,
            "has_tombstone": None in bodies, "variants": [_geometry_digest(b) for b in bodies],
        })
        # 保留可定位的实体供诊断。歧义焊盘与网络不提供连接证据，交由绑定校验报缺失。
        representative = next((b for b in bodies if isinstance(b, dict)), None)
        docs[doc][key] = (ticket, rid, None if key[0] in ("PAD", "PAD_NET") else representative)
    return docs


def _parse_json_name(raw_val: Any) -> Optional[str]:
    if not raw_val:
        return None
    if isinstance(raw_val, dict):
        return raw_val.get("name") or raw_val.get("title")
    if isinstance(raw_val, str):
        s = raw_val.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    return obj.get("name") or obj.get("title")
            except json.JSONDecodeError:
                pass
        return s or None
    return str(raw_val)


def _identity_texts(meta: dict, *layers: dict) -> list[str]:
    """保留每层物料名称证据，排除 DeviceName JSON 中随机生成的库 UUID。"""
    texts = [meta.get("title")]
    for layer in layers:
        texts.extend(_parse_json_name(layer.get(k)) for k in ("DeviceName", "Manufacturer Part"))
    return sorted({str(s).strip() for s in texts if s})


def _component_attrs(body: dict, attrs: dict) -> dict:
    inline = body.get("attrs") if isinstance(body.get("attrs"), dict) else {}
    return {**inline, **{k: v for k, v in attrs.items() if v is not None and v != ""}}


def _instance_attrs(recs: dict) -> tuple[dict, dict]:
    """保留各个独立 ATTR 的显式值，即使同一键另有更靠后的实例属性。"""
    attrs: dict[str, dict[str, Any]] = {}
    evidence: dict[str, dict[str, set[str]]] = {}
    for (rt, _), (_, _, body) in recs.items():
        if rt != "ATTR" or not isinstance(body, dict) or body.get("parentId") is None:
            continue
        pid = str(body["parentId"])
        key, value = str(body.get("key") or ""), body.get("value")
        if key in ("Value", "Voltage Rating"):
            if value is None or not str(value).strip():
                continue
            evidence.setdefault(pid, {}).setdefault(key, set()).add(str(value).strip())
            # 合并字段也固定取值，禁止多条不同 ID 的同名 ATTR 因行序改变快照。
            value = min(evidence[pid][key])
        attrs.setdefault(pid, {})[key] = value
    return attrs, evidence


def _value_evidence(inline: dict, attrs: dict, device: dict, evidence: dict) -> dict[str, Any]:
    def texts(key: str, *layers: dict) -> list[str]:
        raw = [layer.get(key) for layer in layers]
        return sorted({str(v).strip() for v in raw if v is not None and str(v).strip()}
                      | evidence.get(key, set()))

    # Value 只记录实例层的原始证据，PCB 不能用库默认值替代缺失的实例标注。
    rating = attrs.get("Voltage Rating")
    if rating is None or not str(rating).strip():
        rating = device.get("Voltage Rating")
    return {
        "raw_values": texts("Value", inline),
        "voltage_rating": str(rating).strip() if rating is not None else None,
        "raw_voltage_ratings": texts("Voltage Rating", inline, device),
    }


def _transform_pin(
    cx: float, cy: float, rot_deg: float, is_mirror: bool, px: float, py: float
) -> tuple[float, float]:
    """将 SYMBOL 局部引脚坐标变换到 SCH_PAGE 世界坐标（EasyEDA 逆时针角度制）。"""
    lx = -px if is_mirror else px
    ly = py
    rad = math.radians(rot_deg)
    cos_r = math.cos(rad)
    sin_r = math.sin(rad)
    wx = cx + lx * cos_r - ly * sin_r
    wy = cy + lx * sin_r + ly * cos_r
    return (round(wx, 2), round(wy, 2))


def _coord_key(x: float, y: float) -> tuple[int, int]:
    """按 0.5 栅格（5mil 容差内取整）量化原理图坐标，消除浮点误差。"""
    return (int(round(x * 2)), int(round(y * 2)))


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[Any, Any] = {}

    def find(self, x: Any) -> Any:
        if x not in self.parent:
            self.parent[x] = x
            return x
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: Any, b: Any) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb


def _extract_schematic_page(
    docs: V3Documents,
    schematic_name: str,
    page_name: str,
) -> tuple[list[ComponentInstance], dict[str, list[str]]]:
    """保留图页上的全部器件实例，合并所有目标图页后统一核对位号。"""
    # 1. 索引内嵌 DEVICE、FOOTPRINT、SYMBOL 定义（仅用于继承元数据与引脚几何，绝不计作板上实例）
    device_meta: dict[str, dict[str, Any]] = {}
    symbol_pins: dict[str, list[dict[str, Any]]] = {}
    footprint_titles: dict[str, str] = {}

    for (doc_type, doc_uuid), recs in docs.items():
        if doc_type == "DEVICE":
            for (rt, _), (_, _, body) in recs.items():
                if rt == "META" and isinstance(body, dict):
                    device_meta[doc_uuid] = body
        elif doc_type == "FOOTPRINT":
            for (rt, _), (_, _, body) in recs.items():
                if rt == "META" and isinstance(body, dict):
                    title = body.get("title") or body.get("name")
                    if title:
                        footprint_titles[doc_uuid] = str(title)
        elif doc_type == "SYMBOL":
            pin_attrs: dict[str, dict[str, Any]] = {}
            raw_pins: list[tuple[str, dict[str, Any]]] = []
            for (rt, _), (_, rid, body) in recs.items():
                if body is None:
                    continue
                if rt == "ATTR" and isinstance(body, dict):
                    pid = body.get("parentId")
                    if pid is not None:
                        pin_attrs.setdefault(str(pid), {})[str(body.get("key") or "")] = body.get("value")
                elif rt == "PIN" and isinstance(body, dict):
                    raw_pins.append((str(rid), body))
            parsed_pins = []
            for pid, pbody in raw_pins:
                am = pin_attrs.get(pid, {})
                parsed_pins.append({
                    "id": pid,
                    "x": float(pbody.get("x") or 0),
                    "y": float(pbody.get("y") or 0),
                    "number": str(am.get("Pin Number") or am.get("number") or pid),
                    "name": str(am.get("Pin Name") or am.get("name") or ""),
                    "partId": str(pbody.get("partId") or ""),
                })
            symbol_pins[doc_uuid] = parsed_pins

    components: list[ComponentInstance] = []
    nets: dict[str, list[str]] = {}

    # 2. 仅扫描 SCH_PAGE 文档内的板上实例与连线
    for (doc_type, _), recs in docs.items():
        if doc_type != "SCH_PAGE":
            continue

        attrs_by_parent, evidence = _instance_attrs(recs)
        raw_comps: dict[str, dict[str, Any]] = {}
        raw_lines: list[dict[str, Any]] = []

        for (rt, _), (_, rid, body) in recs.items():
            if body is None:
                continue
            if rt == "COMPONENT" and isinstance(body, dict):
                raw_comps[str(rid)] = body
            elif rt == "LINE" and isinstance(body, dict):
                raw_lines.append(body)

        # 构建坐标连通图（Union-Find）：合并导线端点、同 WIRE 组及网络标签
        uf = _UnionFind()
        coord_net_names: dict[tuple[int, int], set[str]] = {}

        for ln in raw_lines:
            sx, sy = float(ln.get("startX") or 0), float(ln.get("startY") or 0)
            ex, ey = float(ln.get("endX") or 0), float(ln.get("endY") or 0)
            p1, p2 = _coord_key(sx, sy), _coord_key(ex, ey)
            uf.union(p1, p2)
            lg = ln.get("lineGroup")
            if lg:
                wire_attrs = attrs_by_parent.get(str(lg), {})
                wnet = wire_attrs.get("NET") or wire_attrs.get("Net") or wire_attrs.get("Name")
                if wnet:
                    coord_net_names.setdefault(p1, set()).add(str(wnet))
                    coord_net_names.setdefault(p2, set()).add(str(wnet))

        # 收集网络符号（GND / Power NetFlag）对端点的网络命名
        netflag_comp_ids: set[str] = set()
        for cid, cbody in raw_comps.items():
            inst_attrs = _component_attrs(cbody, attrs_by_parent.get(cid, {}))
            dev_uuid = str(inst_attrs.get("Device") or "")
            dmeta = device_meta.get(dev_uuid, {})
            dtags = set(dmeta.get("tags") or [])
            des = inst_attrs.get("Designator")

            # 网络符号通常无 Designator 且含 Net/Name 属性或位于符号原点
            net_val = inst_attrs.get("Net") or inst_attrs.get("NET") or inst_attrs.get("Name")
            if not des and (net_val or "特殊器件" in dtags):
                netflag_comp_ids.add(cid)
                if net_val and "Drawing" not in str(dmeta.get("title") or ""):
                    cx, cy = float(cbody.get("x") or 0), float(cbody.get("y") or 0)
                    rot = float(cbody.get("rotation") or 0)
                    mir = bool(cbody.get("isMirror") or False)
                    sym_uuid = str(inst_attrs.get("Symbol") or dmeta.get("attributes", {}).get("Symbol") or "")
                    coord_net_names.setdefault(_coord_key(cx, cy), set()).add(str(net_val))
                    for sp in symbol_pins.get(sym_uuid, []):
                        wx, wy = _transform_pin(cx, cy, rot, mir, sp["x"], sp["y"])
                        coord_net_names.setdefault(_coord_key(wx, wy), set()).add(str(net_val))

        # 把同连通分量上的网络名聚合到代表根
        root_nets: dict[Any, set[str]] = {}
        for ck, nset in coord_net_names.items():
            root = uf.find(ck)
            root_nets.setdefault(root, set()).update(nset)

        # 解析每个真实器件实例
        for cid, cbody in raw_comps.items():
            if cid in netflag_comp_ids:
                continue
            inst_attrs = _component_attrs(cbody, attrs_by_parent.get(cid, {}))
            dev_uuid = str(inst_attrs.get("Device") or "")
            dmeta = device_meta.get(dev_uuid, {})
            d_attrs = dmeta.get("attributes") if isinstance(dmeta.get("attributes"), dict) else {}
            dtags = set(dmeta.get("tags") or [])

            # 合并 DEVICE 属性 + 实例非空覆写
            merged: dict[str, Any] = dict(d_attrs)
            for k, v in inst_attrs.items():
                if v is not None and v != "":
                    merged[k] = v

            des = str(merged.get("Designator") or "").strip()
            if not des or des.endswith("?") and "Drawing" in str(dmeta.get("title") or ""):
                continue
            if "特殊器件" in dtags and str(merged.get("Add into BOM") or "").lower() == "no":
                continue
            dev_name = (
                _parse_json_name(merged.get("DeviceName"))
                or str(dmeta.get("title") or "")
                or str(cbody.get("partId") or "").split(".")[0]
            )
            fp_uuid = str(merged.get("Footprint") or "")
            fp_name = (
                _parse_json_name(merged.get("FootprintName"))
                or footprint_titles.get(fp_uuid)
                or (str(merged.get("Supplier Footprint")) if merged.get("Supplier Footprint") else None)
            )
            lcsc = str(merged.get("Supplier Part") or "").strip() or None
            mpn = str(merged.get("Manufacturer Part") or "").strip() or None
            val = str(merged.get("Value") or "").strip() or None

            cx, cy = float(cbody.get("x") or 0), float(cbody.get("y") or 0)
            rot = float(cbody.get("rotation") or 0)
            mir = bool(cbody.get("isMirror") or False)
            sym_uuid = str(merged.get("Symbol") or "")
            part_id = str(cbody.get("partId") or "")
            # 同符号换料后实例可能改用新 MPN 前缀。只有唯一、同单元编号的符号可沿用其 SCH 几何。
            pins = symbol_pins.get(sym_uuid, [])
            units = {sp["partId"] for sp in pins if sp["partId"]}
            if part_id and part_id not in units and len(units) == 1:
                unit = next(iter(units))
                if "." in part_id and part_id.rpartition(".")[2] == unit.rpartition(".")[2]:
                    part_id = unit
            pins = [sp for sp in pins if not part_id or not sp["partId"] or sp["partId"] == part_id]

            pin_nets: dict[str, str] = {}
            pin_names: dict[str, str] = {}
            for sp in pins:
                pnum = sp["number"]
                pin_names[pnum] = sp["name"]
                wx, wy = _transform_pin(cx, cy, rot, mir, sp["x"], sp["y"])
                ck = _coord_key(wx, wy)
                nset = root_nets.get(uf.find(ck))
                if nset:
                    # 优先选确定性排序后的网络名
                    net_name = sorted(nset)[0]
                    pin_nets[pnum] = net_name
                    nets.setdefault(net_name, []).append(f"{des}.{pnum}")

            # 提取该器件实例上显式标注的 NO_CONNECT 引脚映射（pin_number -> pin_name）
            no_connect_pins: dict[str, str] = {}
            for sp in pins:
                p_elem_id = f"{cid}-{sp['id']}"
                pin_inst_attrs = attrs_by_parent.get(p_elem_id, {})
                nc_val = str(pin_inst_attrs.get("NO_CONNECT") or "").strip().lower()
                if nc_val in ("yes", "true", "1"):
                    no_connect_pins[sp["number"]] = sp["name"]

            merged_props = {k: v for k, v in merged.items() if v is not None}
            inline = cbody.get("attrs") if isinstance(cbody.get("attrs"), dict) else {}
            merged_props["_raw_identity_texts"] = _identity_texts(dmeta, d_attrs, inline, attrs_by_parent.get(cid, {}))
            bom_flag = str(merged.get("Add into BOM", "yes")).strip().casefold()
            add_into_bom = bom_flag not in ("no", "false", "0")
            if no_connect_pins:
                merged_props["_explicit_no_connect_pins"] = no_connect_pins

            components.append(ComponentInstance(
                primitive_id=cid,
                refdes=des,
                device_name=dev_name,
                lcsc_part=lcsc,
                manufacturer_part=mpn,
                footprint=fp_name,
                value=val,
                **_value_evidence(inline, inst_attrs, d_attrs, evidence.get(cid, {})),
                schematic_name=schematic_name,
                page_name=page_name,
                x=cx,
                y=cy,
                rotation=rot,
                properties=merged_props,
                add_into_bom=add_into_bom,
                pin_nets=pin_nets,
                pin_names=pin_names,
            ))

    return components, nets


def _geometry(value: Any) -> Any:
    """去除编辑器锁定状态和无意义的数字写法差异，不舍入几何坐标。"""
    if isinstance(value, dict):
        return {key: _geometry(v) for key, v in value.items() if key != "locked"}
    if isinstance(value, list):
        return [_geometry(v) for v in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _geometry_digest(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _record_id(rid: Any) -> Any:
    if isinstance(rid, str) and rid.startswith("["):
        try:
            return json.loads(rid)
        except json.JSONDecodeError:
            pass
    return rid


def _bind_pad_nets(
    pads: list[tuple[str, dict[str, Any]]], records: dict[str, list[tuple[str, Optional[str]]]],
) -> tuple[dict[str, str], list[tuple[str, str, str]], list[dict[str, Any]]]:
    """按器件内外键连接物理铜区和网络。只对唯一且一致的绑定提供网络证据。"""
    by_id: dict[str, list[tuple[str, str]]] = {}
    numbers: dict[str, int] = {}
    issues = []
    bindings = []
    nets = {}
    for elem_id, pad in pads:
        num = str(pad.get("num", ""))
        by_id.setdefault(elem_id, []).append((num, _geometry_digest(pad)))
        numbers[num] = numbers.get(num, 0) + 1
    if not pads:
        issues.append({"reason": "MISSING_FOOTPRINT_PADS"})
    for num in sorted(numbers.keys() | records.keys()):
        rows = records.get(num, [])
        if not num.strip() or numbers.get(num, 0) > 1:
            issues.append({"pin": num, "reason": "INVALID_PAD_NUMBER"})
        if len(rows) != 1:
            issues.append({"pin": num, "reason": "DUPLICATE_PAD_NET" if rows else "MISSING_PAD_NET"})
        for elem_id, net in rows:
            physical = by_id.get(elem_id, [])
            actual_num, digest = physical[0] if len(physical) == 1 else ("", "")
            bindings.append((num, net or "", digest))
            if not elem_id or len(physical) != 1:
                issues.append({"pin": num, "reason": "INVALID_PAD_ELEMENT"})
            elif actual_num != num:
                issues.append({"pin": num, "reason": "PAD_NUMBER_MISMATCH", "physical_num": actual_num})
            elif net is None:
                issues.append({"pin": num, "reason": "INVALID_PAD_NET"})
            elif len(rows) == numbers[num] == 1 and net:
                nets[num] = net
    return nets, sorted(bindings), sorted(issues, key=_canonical_json)


def _extract_pcb_file(
    docs: V3Documents,
) -> tuple[list[PcbComponentSnapshot], int, int, int, str]:
    """解析单个 `.epcb2` 文件，提取所有器件的坐标、封装、权威 `pad→net` 映射及布线几何指纹。"""
    device_meta: dict[str, dict[str, Any]] = {}
    footprint_pads: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    footprint_titles: dict[str, str] = {}
    for (doc_type, doc_uuid), recs in docs.items():
        if doc_type == "DEVICE":
            for (rt, _), (_, _, body) in recs.items():
                if rt == "META" and isinstance(body, dict):
                    device_meta[doc_uuid] = body
        elif doc_type == "FOOTPRINT":
            footprint_pads[doc_uuid] = [
                (str(rid), _geometry(body)) for (rt, _), (_, rid, body) in recs.items()
                if rt == "PAD" and isinstance(body, dict)
            ]
            for (rt, _), (_, _, body) in recs.items():
                if rt == "META" and isinstance(body, dict):
                    title = body.get("title") or body.get("name")
                    if title:
                        footprint_titles[doc_uuid] = str(title)

    pcb_comps: list[PcbComponentSnapshot] = []
    track_count = 0
    via_count = 0
    copper_count = 0
    routing_canonical: list[tuple[str, str, str]] = []

    for (doc_type, _), recs in docs.items():
        if doc_type != "PCB":
            continue

        attrs_by_parent, evidence = _instance_attrs(recs)
        raw_comps: dict[str, dict[str, Any]] = {}
        pad_nets_by_comp: dict[str, dict[str, list[tuple[str, Optional[str]]]]] = {}
        # 先按几何与电气属性签名，再绑定填充结果。图元 ID 仅用作本文件内的外键。
        pours = {
            str(rid): _geometry_digest(_geometry(body))
            for (rt, _), (_, rid, body) in recs.items() if rt == "POUR" and isinstance(body, dict)
        }

        for (rt, id_key), (_, rid, body) in recs.items():
            if body is None:
                continue
            if rt == "COMPONENT" and isinstance(body, dict):
                raw_comps[str(rid)] = body
            elif rt == "PAD_NET":
                parts = _record_id(rid)
                if isinstance(parts, list) and len(parts) >= 2:
                    cid = str(parts[1])
                    num = str(parts[2]) if len(parts) >= 3 else ""
                    elem_id = str(parts[3]) if len(parts) == 4 and parts[0] == "PAD_NET" else ""
                    net = body.get("padNet") if isinstance(body, dict) else None
                    rows = pad_nets_by_comp.setdefault(cid, {}).setdefault(num, [])
                    rows.append((elem_id, net.strip() if isinstance(net, str) else None))
            elif rt in PCB_ROUTING_TYPES and isinstance(body, dict):
                if rt in ("LINE", "ARC", "TRACK"):
                    track_count += 1
                elif rt == "VIA":
                    via_count += 1
                elif rt in ("POUR", "POURED", "POLY", "COPPER", "REGION", "FILL"):
                    copper_count += 1
                # 仅哈希物理铜皮几何、层、宽与网络；忽略编辑器 importChanges 对未动走线重生成的随机图元 UUID 及无向直线端点互换
                canon_body = _geometry(body)
                parent = ""
                if rt == "POURED":
                    parts = _record_id(rid)
                    parent_id = str(parts[1]) if isinstance(parts, list) and len(parts) >= 2 else str(rid)
                    parent = pours.get(parent_id, f"ORPHAN_POUR:{parent_id}")
                if (
                    rt in ("LINE", "TRACK")
                    and all(k in canon_body for k in ("startX", "startY", "endX", "endY"))
                    and all(isinstance(canon_body[k], (int, float)) for k in ("startX", "startY", "endX", "endY"))
                ):
                    p1 = (canon_body["startX"], canon_body["startY"])
                    p2 = (canon_body["endX"], canon_body["endY"])
                    if p2 < p1:
                        canon_body["startX"], canon_body["startY"] = p2
                        canon_body["endX"], canon_body["endY"] = p1
                routing_canonical.append((rt, parent, _canonical_json(canon_body)))

        for cid, cbody in raw_comps.items():
            inst_attrs = attrs_by_parent.get(cid, {})
            inline_attrs = cbody.get("attrs") if isinstance(cbody.get("attrs"), dict) else {}
            merged = _component_attrs(cbody, inst_attrs)

            des = str(merged.get("Designator") or "").strip()
            if not des:
                continue
            dev_uuid = str(merged.get("Device") or "")
            dmeta = device_meta.get(dev_uuid, {})
            d_attrs = dmeta.get("attributes") if isinstance(dmeta.get("attributes"), dict) else {}

            fp_uuid = str(merged.get("Footprint") or d_attrs.get("Footprint") or "")
            fp_name = (
                _parse_json_name(merged.get("FootprintName"))
                or footprint_titles.get(fp_uuid)
                or _parse_json_name(d_attrs.get("FootprintName"))
            )
            dev_name = (
                _parse_json_name(merged.get("DeviceName"))
                or str(dmeta.get("title") or "")
                or None
            )
            pcb_mpn = (
                str(merged.get("Manufacturer Part") or d_attrs.get("Manufacturer Part") or "").strip()
                or None
            )
            lcsc = str(merged.get("Supplier Part") or d_attrs.get("Supplier Part") or "").strip() or None

            physical = footprint_pads.get(fp_uuid, [])
            pads = sorted((pad for _, pad in physical), key=_canonical_json)
            nets, bindings, pad_issues = _bind_pad_nets(physical, pad_nets_by_comp.get(cid, {}))
            pcb_comps.append(PcbComponentSnapshot(
                primitive_id=cid,
                refdes=des,
                footprint=fp_name,
                device_name=dev_name,
                manufacturer_part=pcb_mpn,
                lcsc_part=lcsc,
                x=round(float(cbody.get("x") or 0), 4),
                y=round(float(cbody.get("y") or 0), 4),
                rotation=round(float(cbody.get("angle") or 0), 4),
                layer=str(cbody.get("layerId") or ""),
                # PCB 的 Value 只取该实例显式证据，禁止以共享 DEVICE 库默认值冒充板上标注。
                value=str(merged["Value"]).strip() if merged.get("Value") is not None else None,
                **_value_evidence(inline_attrs, merged, d_attrs, evidence.get(cid, {})),
                raw_identity_texts=_identity_texts(dmeta, d_attrs, inline_attrs, inst_attrs),
                pad_nets=nets,
                pad_net_bindings=bindings,
                pad_net_integrity_issues=pad_issues,
                pad_geometries=pads,
                footprint_pad_digest=_geometry_digest(pads),
            ))

    return pcb_comps, track_count, via_count, copper_count, _geometry_digest(sorted(routing_canonical))


_Instance = TypeVar("_Instance", ComponentInstance, PcbComponentSnapshot)


def _index_instances(instances: list[_Instance], side: str, issues: list[dict]) -> dict[str, _Instance]:
    groups: dict[str, list[_Instance]] = {}
    for instance in instances:
        groups.setdefault(instance.refdes, []).append(instance)
    index = {}
    for ref, group in groups.items():
        if len(group) > 1:
            # 索引仅用于定位与展示。所有实例都参与歧义诊断及快照绑定。
            group.sort(key=lambda c: (c.primitive_id, _canonical_json(c.model_dump())))
            issues.append({
                "kind": "DUPLICATE_REFDES", "side": side, "refdes": ref,
                "instances": [{"primitive_id": c.primitive_id, "page": getattr(c, "page_name", None),
                               "mpn": c.manufacturer_part, "lcsc": c.lcsc_part,
                               "sha256": _geometry_digest(c.model_dump())} for c in group],
            })
        index[ref] = group[0]
    return index


def select_pcb(pcbs: list[dict[str, Any]], board_name: Optional[str] = None) -> dict[str, Any]:
    """Resolve one PCB by exact PCB/owner identity in the index or editor inventory."""
    if board_name is not None and not board_name.strip():
        raise ValueError("目标 PCB 名称或 UUID 不能为空")
    matches = []
    for pcb in pcbs:
        identifiers = [pcb.get(k) for k in ("uuid", "name", "title", "parentBoardName", "boardName", "boardUuid")]
        board = pcb.get("board")
        if isinstance(board, dict):
            identifiers.extend(board.get(k) for k in ("uuid", "name", "title"))
        else:
            identifiers.append(board)
        if board_name is None or board_name in identifiers:
            matches.append(pcb)
    if not matches:
        raise ValueError(f"未找到目标 PCB（board_name={board_name!r}）")
    if len(matches) != 1 or not matches[0].get("uuid"):
        raise ValueError(f"PCB 选择存在歧义或缺少 UUID，请指定唯一名称或 UUID（board_name={board_name!r}）")
    return matches[0]


def load_board_snapshot(project_dir: str | Path, board_name: Optional[str] = None) -> BoardSnapshot:
    """加载整个 `.eprj3` 目录中选定 Board 的原理图、PCB、BOM 与焊盘网络快照。"""
    pdir = Path(project_dir)
    if not pdir.is_dir():
        raise FileNotFoundError(f"工程目录不存在: {pdir}")

    eprj3_files = list(pdir.glob("*.eprj3"))
    if not eprj3_files:
        raise FileNotFoundError(f"目录下未找到 .eprj3 索引文件: {pdir}")
    if len(eprj3_files) != 1:
        raise ValueError(f"工程目录含多个 .eprj3 索引，无法唯一定位目标 PCB: {pdir}")

    index_data = json.loads(eprj3_files[0].read_text(encoding="utf-8"))
    project_name = str(index_data.get("name") or pdir.name)
    profile = index_data.get("profile") if isinstance(index_data.get("profile"), dict) else {}

    boards_map = profile.get("boards") or {}
    pcb_files = sorted((pdir / "pcb").glob("*.epcb2"))
    if not board_name and len(pcb_files) > 1:
        raise ValueError("多 PCB 工程必须指定唯一 board_name 或 PCB UUID")
    pcb_index = []
    for uuid, info in (profile.get("pcbs") or {}).items():
        owner = info.get("board")
        board = boards_map.get(owner, {})
        pcb_index.append({**info, "uuid": info.get("uuid") or uuid,
                          "board": {**board, "uuid": owner}})
    if not pcb_index:
        if len(pcb_files) > 1:
            raise ValueError("多 PCB 工程缺少 PCB 与 Board 的索引关系")
        # A legacy single-file project can still bind its real document UUID.
        for file in pcb_files:
            pcb_index.extend({"uuid": uid, "title": file.stem} for kind, uid in parse_v3_log_file(file) if kind == "PCB")
    pcb = select_pcb(pcb_index, board_name) if pcb_index or board_name is not None else {}
    pcb_uuid = pcb.get("uuid")
    board = pcb.get("board") or {}
    selected_board_uuid = board.get("uuid")
    selected_board_title = board.get("title") or board.get("name") or pcb.get("title") or "Board1"

    target_schematics = {
        info.get("uuid") or uid: info["name"] for uid, info in (profile.get("schematics") or {}).items()
        if info.get("name") and (selected_board_uuid is None or info.get("board") == selected_board_uuid)
    }
    multi_pcb = len(pcb_files) > 1 or len(pcb_index) > 1
    target_pages = {
        info.get("uuid") or uid: (target_schematics[info["schematic_uuid"]], info.get("title") or info.get("name"))
        for uid, info in (profile.get("sheets") or {}).items() if info.get("schematic_uuid") in target_schematics
    }
    if multi_pcb and (not selected_board_uuid or not target_pages):
        raise ValueError("多 PCB 工程缺少目标 Board 的原理图或图页 UUID 绑定")

    sch_instances: list[ComponentInstance] = []
    duplicate_issues: list[dict[str, Any]] = []
    ticket_conflicts: list[dict[str, Any]] = []
    all_nets: dict[str, list[str]] = {}
    sch_files_rel: list[str] = []
    seen_pages: set[str] = set()

    sch_root = pdir / "sch"
    if sch_root.is_dir():
        for esch in sorted(sch_root.rglob("*.esch2")):
            sch_folder = esch.parent.name
            page_name = esch.stem
            if not multi_pcb and target_schematics and sch_folder not in target_schematics.values():
                continue
            docs = parse_v3_log_file(esch)
            if multi_pcb:
                page_ids = {uid for kind, uid in docs if kind == "SCH_PAGE"}
                if not page_ids.intersection(target_pages):
                    continue
                if len(page_ids) != 1 or seen_pages.intersection(page_ids):
                    raise ValueError("目标 PCB 的原理图页 UUID 在源文件中存在歧义")
                page_id = next(iter(page_ids))
                seen_pages.add(page_id)
                sch_folder, title = target_pages[page_id]
                page_name = title or page_name
            sch_files_rel.append(str(esch.relative_to(pdir)))
            comps, page_nets = _extract_schematic_page(docs, sch_folder, page_name)
            sch_instances.extend(comps)
            ticket_conflicts.extend(docs.ticket_conflicts)
            for net_name, endpoints in page_nets.items():
                all_nets.setdefault(net_name, []).extend(endpoints)
    if multi_pcb and seen_pages != set(target_pages):
        raise ValueError("未找到目标 PCB 绑定的全部原理图页源文件")

    pcb_instances: list[PcbComponentSnapshot] = []
    pcb_files_rel: list[str] = []
    total_tracks = total_vias = total_copper = 0
    copper_digest = ""

    for epcb in pcb_files:
        docs = parse_v3_log_file(epcb)
        if ("PCB", pcb_uuid) not in docs:
            continue
        if pcb_files_rel or sum(kind == "PCB" for kind, _ in docs) != 1:
            raise ValueError(f"PCB 源文件中的文档 UUID 绑定存在歧义（{pcb_uuid}）")
        pcb_files_rel.append(str(epcb.relative_to(pdir)))
        pcb_instances, total_tracks, total_vias, total_copper, copper_digest = _extract_pcb_file(docs)
        ticket_conflicts.extend(docs.ticket_conflicts)
    if pcb_uuid and not pcb_files_rel:
        raise ValueError(f"未找到索引指定的 PCB 源文件（{pcb_uuid}）")

    all_components = _index_instances(sch_instances, "SCH", duplicate_issues)
    all_pcb_comps = _index_instances(pcb_instances, "PCB", duplicate_issues)
    # 去重并排序网络端点
    all_nets = {k: sorted(set(v)) for k, v in sorted(all_nets.items())}

    # 构建 BOM 分组（按 料号|立创编号|封装 分组，便于验证同板双位号拆分 BOM）
    bom_groups: dict[str, list[str]] = {}
    for refdes, comp in sorted(all_components.items()):
        part_key = comp.manufacturer_part or comp.device_name
        if comp.lcsc_part:
            part_key = f"{part_key} ({comp.lcsc_part})"
        bom_groups.setdefault(part_key, []).append(refdes)

    pad_digests = [
        (ref, pc.footprint_pad_digest, pc.pad_net_bindings, pc.pad_net_integrity_issues)
        for ref, pc in sorted(all_pcb_comps.items())
    ]
    combined_digest = _geometry_digest([copper_digest, pad_digests]) if copper_digest else ""

    return BoardSnapshot(
        project_dir=str(pdir),
        project_name=project_name,
        board_name=selected_board_title,
        board_uuid=selected_board_uuid,
        pcb_uuid=pcb_uuid,
        schematic_files=sch_files_rel,
        pcb_files=pcb_files_rel,
        components=all_components,
        pcb_components=all_pcb_comps,
        duplicate_refdes_issues=sorted(duplicate_issues, key=_canonical_json),
        ticket_conflicts=sorted(ticket_conflicts, key=_canonical_json),
        bom_groups=bom_groups,
        nets=all_nets,
        pcb_track_count=total_tracks,
        pcb_via_count=total_vias,
        pcb_copper_count=total_copper,
        pcb_copper_digest=copper_digest,
        pcb_routing_digest=combined_digest,
    )


def analyze_component_net_integrity(
    comp: ComponentInstance, pcomp: Optional[PcbComponentSnapshot],
) -> list[dict[str, Any]]:
    """只比较两侧独立的非空网络证据。两侧均未连线的 NC 引脚不构成失步。"""
    if pcomp is None:
        return []
    sch, pcb = comp.pin_nets, pcomp.pad_nets
    issues = []
    for pin in sorted(sch.keys() | pcb.keys()):
        snet, pnet = (sch.get(pin) or "").strip(), (pcb.get(pin) or "").strip()
        if snet != pnet:
            reason = "MISSING_SCH_NET" if not snet else "MISSING_PCB_NET" if not pnet else "NET_CONFLICT"
            issues.append({"pin": pin, "sch_net": snet or None, "pcb_net": pnet or None, "reason": reason})
    return issues


def component_identity(comp: ComponentInstance, pcb: Optional[PcbComponentSnapshot]) -> dict[str, Any]:
    """SCH 字段沿用原接口，PCB 字段独立保存，不跨侧补齐。"""
    fields = ("lcsc_part", "manufacturer_part", "device_name", "footprint", "value",
              "raw_values", "voltage_rating", "raw_voltage_ratings")
    identity = {
        **{key: getattr(comp, key) for key in fields},
        **{f"pcb_{key}": getattr(pcb, key, None) for key in fields},
        "pcb_component_present": pcb is not None,
    }
    rating = comp.properties.get("Voltage Rating")
    if rating is not None and str(rating).strip():
        identity["raw_voltage_ratings"] = sorted({*comp.raw_voltage_ratings, str(rating).strip()})
    return identity


def primary_lcsc_errors(
    comp: ComponentInstance, pcb: Optional[PcbComponentSnapshot], original_part: str,
) -> list[str]:
    """任一侧声明的立创编号都必须与本次核验的主料相容。"""
    errors = []
    for side, instance in (("SCH", comp), ("PCB", pcb)):
        if not instance or not instance.lcsc_part:
            continue
        for part in dict.fromkeys((original_part, instance.manufacturer_part or original_part)):
            try:
                resolve_candidate_lcsc(part, instance.lcsc_part)
            except ValueError as exc:
                errors.append(f"{comp.refdes} {side} 原件 {part}/{instance.lcsc_part} 目录冲突，{exc}")
    return errors


def embedded_lcsc_errors(
    comp: ComponentInstance, pcb: Optional[PcbComponentSnapshot], expected: Optional[str] = None,
) -> list[str]:
    errors = []
    for side, instance, texts in (
        ("SCH", comp, comp.properties.get("_raw_identity_texts", [])),
        ("PCB", pcb, pcb.raw_identity_texts if pcb else []),
    ):
        if instance is None:
            continue
        code = (expected or instance.lcsc_part or "").strip().upper()
        embedded = {
            token.upper() for field in (instance.device_name, instance.manufacturer_part, *texts)
            for token in re.findall(r"(?<![A-Z0-9])C[1-9][0-9]{3,}(?![A-Z0-9])", field or "", re.I)
        }
        if code and embedded - {code}:
            errors.append(f"{side} 名称内嵌立创编号 {sorted(embedded)} 与 {code} 冲突")
    return errors


def installed_rail_caps(ctx: RefdesContext) -> list[dict[str, Any]]:
    rails = {n for n in (ctx.supply_net, ctx.output_net) if n}
    return [
        cap for cap in ctx.associated_caps if cap.get("add_into_bom", True)
        and any(rails.intersection(cap.get(field) or []) for field in ("shared_nets", "sch_nets", "pcb_nets"))
    ]


def cap_rail_voltage(cap: dict, ctx: RefdesContext, condition: OperatingCondition) -> Optional[float]:
    nets = {n for field in ("shared_nets", "sch_nets", "pcb_nets") for n in cap.get(field) or []}
    vin = condition.vin_max_v if condition.vin_max_v is not None else condition.vin_min_v
    rails = ((ctx.supply_net, vin), (ctx.output_net, condition.vout_expected_v))
    return max((v for net, v in rails if v is not None and net in nets), default=None)


_LDO_PINS = {"IN", "VIN", "VDD", "VCC", "OUT", "VOUT", "GND", "VSS", "GROUND", "EN", "ENABLE", "CE", "SHDN"}
_MOS_PINS = {"G", "GATE", "S", "SOURCE", "D", "DRAIN"}
_NC_PINS = {"NC", "N/C", "DNC"}


def _ldo_net_errors(ctx: RefdesContext) -> list[str]:
    errors = []
    vin, vout, gnd, en = ctx.supply_net, ctx.output_net, ctx.gnd_net, ctx.en_net
    if vin and vin == vout:
        errors.append(f"{ctx.refdes} VIN/VOUT 短接至同网 {vin}")
    for pin, net in (("VIN", vin), ("VOUT", vout)):
        if net and net == gnd:
            errors.append(f"{ctx.refdes} {pin} 短接地网 {gnd}")
    # 现有 LDO 工况均要求核验开启时的输出和使能高电平，缺值不代表要求关断。
    if en and en == gnd:
        errors.append(f"{ctx.refdes} EN 直接接地 {gnd}，无法开启")
    elif en and en != vin:
        peers = [n for n in ctx.associated_neighbors if en in n.get("shared_nets", [])]
        if peers and not any(
            n.get("add_into_bom", True) and not n.get("net_conflict")
            and (not ctx.board_has_pcb or n.get("pcb_component_present"))
            and (not n["refdes"].upper().startswith("R") or set(n.get("sch_nets", [])) - {en, gnd})
            for n in peers
        ):
            errors.append(f"{ctx.refdes} EN 网络 {en} 无有效实装上拉或驱动，关联位号 "
                          f"{sorted(n['refdes'] for n in peers)} 可能为 DNP、缺失 PCB 组件或断路")
    return errors


def primary_topology_errors(
    ctx: RefdesContext, category: str, *pinouts: dict[str, str],
    original_part: Optional[str] = None, condition: Optional[OperatingCondition] = None,
) -> list[str]:
    """逐脚核实符号和手册所声明的必连端子。双侧同为空不能证明已连接。"""
    comp, pcb = ctx.schematic_component, ctx.pcb_component
    errors = primary_lcsc_errors(comp, pcb, original_part or comp.manufacturer_part or comp.device_name)
    for issue in ctx.duplicate_refdes_issues:
        errors.append(f"{issue['side']} 重复位号 {issue['refdes']}，无法唯一定位器件")
    for issue in ctx.ticket_conflicts:
        errors.append(f"{issue['record_type']} {issue['id']} 最高 ticket {issue['ticket']} 存在冲突")
    if not comp.add_into_bom:
        errors.append(f"板上主位号 {ctx.refdes} 已设为不入 BOM (Add into BOM=no / DNP)，禁止替换签核与放行")
    if not ctx.has_board_topology:
        return errors
    if ctx.board_has_pcb and pcb is None:
        errors.append(f"主位号 {ctx.refdes} 缺失 PCB 组件")
    if pcb is not None:
        for key in ("lcsc_part", "manufacturer_part", "device_name"):
            sch_text = (getattr(comp, key) or "").strip().casefold()
            pcb_text = (getattr(pcb, key) or "").strip().casefold()
            if sch_text and pcb_text and sch_text != pcb_text:
                errors.append(f"主位号 {ctx.refdes} SCH/PCB {key} 冲突")
    errors.extend(embedded_lcsc_errors(comp, pcb))
    issues = analyze_component_net_integrity(comp, pcb) or ctx.net_integrity_issues
    if issues or ctx.net_conflict:
        errors.append(f"主位号 {ctx.refdes} 原理图与 PCB 引脚网络缺失或冲突：{issues}")
    pad_issues = (pcb.pad_net_integrity_issues if pcb else []) or ctx.pad_net_integrity_issues
    if pad_issues:
        errors.append(f"主位号 {ctx.refdes} 焊盘绑定异常：{pad_issues}")

    definitions = [(pin.strip(), name.strip().upper()) for pins in (comp.pin_names, *pinouts)
                   for pin, name in pins.items()]
    names = {name for _, name in definitions}
    if category == "ldo":
        errors.extend(_ldo_net_errors(ctx))
        required = _LDO_PINS
        missing = [name for name in ("supply_net", "output_net", "gnd_net") if not getattr(ctx, name)]
    elif category == "mosfet":
        required = _MOS_PINS
        missing = [name for name in ("gate_net", "source_net", "drain_net") if not getattr(ctx, name)]
    else:
        required = {"VIN", "VCC", "VDD", "GND", "VSS", "AGND", "PGND", "VOUT"}
        if names & {"IN", "VIN"} and names & {"OUT", "VOUT"}:
            required.update(_LDO_PINS)
        if names & {"G", "GATE"} and names & {"D", "DRAIN"}:
            required.update(_MOS_PINS)
        missing = []
    # 实例 NO_CONNECT 不能把 EN、地脚等功能端子改成真正的 NC。
    explicit_nc = comp.properties.get("_explicit_no_connect_pins") or {}
    for pin, name in sorted(set(definitions)):
        if name in _NC_PINS:
            if (comp.pin_nets.get(pin) or "").strip() or (pcb and (pcb.pad_nets.get(pin) or "").strip()):
                errors.append(f"{ctx.refdes}.{pin} {name} 不应接网")
        elif name in required and (
            pin in explicit_nc or not (comp.pin_nets.get(pin) or "").strip()
            or (pcb is not None and not (pcb.pad_nets.get(pin) or "").strip())
        ):
            missing.append(f"{pin}({name})")
    if missing:
        errors.append(f"主位号 {ctx.refdes} 缺失关键网络 {', '.join(missing)}，无法确认有效连接与回流")
    for cap in ctx.associated_caps:
        if not cap.get("add_into_bom", True):
            continue
        ref = cap["refdes"]
        if (ctx.board_has_pcb or cap.get("board_has_pcb")) and not cap.get("pcb_component_present"):
            errors.append(f"支路电容 {ref} 缺失 PCB 组件")
        if cap.get("net_conflict"):
            errors.append(f"支路电容 {ref} 原理图与 PCB 网络缺失或冲突：{cap.get('net_integrity_issues')}")
        if cap.get("pad_net_integrity_issues"):
            errors.append(f"支路电容 {ref} 焊盘绑定异常：{cap['pad_net_integrity_issues']}")
        rail_v = cap_rail_voltage(cap, ctx, condition) if category == "ldo" and condition else None
        for issue in [*validate_mlcc_identity(cap, rail_v=rail_v), *cap.get("embedded_lcsc_errors", [])]:
            errors.append(f"支路电容 {ref} 物料身份冲突：{issue}")
    return errors


def locate_refdes_context(snapshot: BoardSnapshot, refdes: str, *,
                          net_members: Optional[dict[str, set[str]]] = None,
                          include_neighbors: bool = True) -> RefdesContext:
    """定位指定位号及其上游供电、输出、EN 使能网络与关联输出电容等外围器件。"""
    refdes = refdes.strip()
    if refdes not in snapshot.components:
        raise KeyError(f"工程 {snapshot.project_name} ({snapshot.board_name}) 中未找到位号: {refdes}")

    comp = snapshot.components[refdes]
    pcomp = snapshot.pcb_components.get(refdes)

    board_has_pcb = bool(snapshot.pcb_files or snapshot.pcb_components)
    issues = analyze_component_net_integrity(comp, pcomp)
    pad_issues = pcomp.pad_net_integrity_issues if pcomp else []
    # 派生拓扑以原理图为准，PCB 证据只参与独立核验，不能修补断线。
    pin_nets = dict(comp.pin_nets)

    supply_net = output_net = en_net = gnd_net = None
    gate_net = source_net = drain_net = None

    # 识别是否为功率 MOSFET（存在 G/GATE、S/SOURCE、D/DRAIN 三端引脚定义）
    pin_fn_by_num = {pnum: (comp.pin_names.get(pnum) or "").strip().upper() for pnum in comp.pin_names}
    mos_g = next((p for p, fn in pin_fn_by_num.items() if fn in ("G", "GATE")), None)
    mos_s = next((p for p, fn in pin_fn_by_num.items() if fn in ("S", "SOURCE")), None)
    mos_d = next((p for p, fn in pin_fn_by_num.items() if fn in ("D", "DRAIN")), None)
    is_mosfet = bool(mos_g and mos_s and mos_d)

    if is_mosfet:
        gate_net = pin_nets.get(mos_g)
        source_net = pin_nets.get(mos_s)
        drain_net = pin_nets.get(mos_d)
        en_net = gate_net
        output_net = drain_net
        if source_net and any(g in source_net.upper() for g in ("GND", "VSS")):
            gnd_net = source_net
        elif drain_net and any(g in drain_net.upper() for g in ("GND", "VSS")):
            gnd_net = drain_net

        # 沿漏极/源极所接的 2 针负载接口或负载电阻，追踪另一端对应的上游供电轨（如 VBUS_12V / VBUS_24V）
        switched_node = drain_net if drain_net and drain_net != gnd_net else source_net
        if switched_node:
            peers = snapshot.components if net_members is None else net_members.get(switched_node, ())
            for other_ref in sorted(peers):
                if other_ref == refdes:
                    continue
                other_comp = snapshot.components[other_ref]
                if analyze_component_net_integrity(other_comp, snapshot.pcb_components.get(other_ref)):
                    continue
                o_net_vals = list(dict.fromkeys(other_comp.pin_nets.values()))
                if len(o_net_vals) == 2 and switched_node in o_net_vals:
                    peer_net = next(n for n in o_net_vals if n != switched_node)
                    peer_up = peer_net.upper()
                    if peer_net != gnd_net and peer_net != gate_net and not any(g in peer_up for g in ("GND", "VSS")):
                        if any(k in peer_up for k in ("VBUS", "VIN", "VDD", "VCC", "VBAT", "PWR", "+12", "+24", "+5", "12V", "24V")):
                            supply_net = peer_net
                            break
                        if supply_net is None:
                            supply_net = peer_net
    else:
        for pnum, net_name in pin_nets.items():
            pname = (comp.pin_names.get(pnum) or "").upper()
            n_up = net_name.upper()
            if any(k in pname for k in ("VIN", "IN", "VCC", "VDD")) and "OUT" not in pname:
                supply_net = supply_net or net_name
            elif any(k in pname for k in ("VOUT", "OUT")):
                output_net = output_net or net_name
            elif any(k in pname for k in ("EN", "CE", "SHDN")):
                en_net = en_net or net_name
            elif pname == "VSS" or "GND" in pname or n_up in ("GND", "AGND", "PGND", "DGND"):
                gnd_net = gnd_net or net_name

        # 若符号引脚名未标清，按引脚编号常见约定回退（针对 5 脚 LDO DBV）
        if not supply_net and "1" in pin_nets and pin_nets["1"].upper() != "GND":
            supply_net = pin_nets["1"]
        if not gnd_net and "2" in pin_nets and "GND" in pin_nets["2"].upper():
            gnd_net = pin_nets["2"]
        if not en_net and "3" in pin_nets:
            en_net = pin_nets["3"]
        if not output_net and "5" in pin_nets:
            output_net = pin_nets["5"]

    # 查找挂载在供电/输出/控制/开关网络上的关联电容与其他邻居器件
    associated_caps: list[dict[str, Any]] = []
    associated_neighbors: list[dict[str, Any]] = []
    watched_nets = {n for n in (supply_net, output_net, en_net, gate_net, drain_net) if n and n != gnd_net}

    neighbor_refs = sorted(snapshot.components) if include_neighbors else ()
    for other_ref in neighbor_refs:
        if other_ref == refdes:
            continue
        other_comp = snapshot.components[other_ref]
        sch_map = dict(other_comp.pin_nets)
        pcb_comp_o = snapshot.pcb_components.get(other_ref)
        pcb_map = dict(pcb_comp_o.pad_nets) if pcb_comp_o else {}
        sch_nets = sorted(set(sch_map.values()))
        pcb_nets = sorted(set(pcb_map.values()))
        other_nets = set(sch_nets) | set(pcb_nets)
        shared = sorted(watched_nets & other_nets)
        if not shared:
            continue
        other_issues = analyze_component_net_integrity(other_comp, pcb_comp_o)
        entry = {
            "refdes": other_ref,
            **component_identity(other_comp, pcb_comp_o),
            "board_has_pcb": board_has_pcb,
            "embedded_lcsc_errors": embedded_lcsc_errors(other_comp, pcb_comp_o),
            "pad_net_integrity_issues": pcb_comp_o.pad_net_integrity_issues if pcb_comp_o else [],
            "add_into_bom": other_comp.add_into_bom,
            "shared_nets": shared,
            "other_nets": sorted(other_nets),
            "sch_nets": sch_nets,
            "pcb_nets": pcb_nets,
            "sch_pin_nets": sch_map,
            "pcb_pad_nets": pcb_map,
            "net_integrity_issues": other_issues,
            "net_conflict": bool(other_issues or (board_has_pcb and pcb_comp_o is None)
                                 or (pcb_comp_o and pcb_comp_o.pad_net_integrity_issues)),
        }
        if other_ref.upper().startswith("C"):
            associated_caps.append(entry)
        else:
            associated_neighbors.append(entry)

    return RefdesContext(
        refdes=refdes,
        schematic_component=comp,
        pcb_component=pcomp,
        board_has_pcb=board_has_pcb,
        duplicate_refdes_issues=snapshot.duplicate_refdes_issues,
        ticket_conflicts=snapshot.ticket_conflicts,
        pad_net_integrity_issues=pad_issues,
        sch_pin_nets=comp.pin_nets,
        pcb_pad_nets=pcomp.pad_nets if pcomp else {},
        net_integrity_issues=issues,
        net_conflict=bool(issues or pad_issues or (board_has_pcb and pcomp is None)),
        pin_nets=pin_nets,
        supply_net=supply_net,
        output_net=output_net,
        en_net=en_net,
        gnd_net=gnd_net,
        gate_net=gate_net,
        source_net=source_net,
        drain_net=drain_net,
        associated_caps=associated_caps,
        associated_neighbors=associated_neighbors,
    )


_PASSIVE_REFDES_RE = re.compile(
    r"^(?:LED|FB|TP|SW|KEY|CN|CON|MH|FID|NT|R|C|J|L|D|H|P)\d+", re.I
)


def _parse_voltage_from_net(net_name: Optional[str]) -> Optional[float]:
    if not net_name:
        return None
    upper = net_name.upper().strip()
    if (any(re.fullmatch(r"[A-Z0-9]*(?:GND|GROUND|VSS)[A-Z0-9]*", tok) for tok in re.split(r"[^A-Z0-9]+", upper))
            or re.search(r"[-−]\s*(?:\d|V\d)", upper)):
        return None
    values = []
    for raw_token in re.split(r"[_\s/]+", upper):
        if not raw_token or raw_token.startswith("-"):
            continue
        token = re.sub(r"^(?:VCC|VDD|VBUS|VIN|VOUT|PWR|RAIL)", "", raw_token)
        if re.fullmatch(r"P[0-9]+V[0-9]*", token):
            token = token[1:]
        match = (re.fullmatch(r"\+?([0-9]{1,3})\.([0-9]{1,3})V", token)
                 or re.fullmatch(r"\+?([0-9]{1,3})V([0-9]{0,3})", token)
                 or re.fullmatch(r"V([0-9]{1,3})P([0-9]{1,3})", token))
        if match:
            whole, fraction = match.groups()
            values.append(float(f"{whole}.{fraction or '0'}"))
    distinct = set(values)
    return next(iter(distinct)) if len(distinct) == 1 else None


def _is_passive(component):
    if not _PASSIVE_REFDES_RE.match(component.refdes.strip()):
        return False
    pins = {str(name).strip().upper() for name in component.pin_names.values()}
    label = f"{component.device_name} {component.value or ''} {component.manufacturer_part or ''}"
    if re.search(r"\b(?:driver|regulator|MOSFET|LDO|controller|protection IC)\b|驱动芯片|保护芯片", label, re.I):
        return False
    supply = pins & {"VIN", "IN", "VCC", "VDD", "VDDIO", "VBAT", "PVIN", "V+"}
    control = any(re.fullmatch(r"(?:V?OUT|EN|ENABLE|SW|FB|GATE|DRV|PWM|DIM|CTRL|SHDN|LED)\d*", p) for p in pins)
    return not (supply and control or {"G", "D", "S"} <= pins)


def scan_board_substitution_risks(snapshot: BoardSnapshot) -> dict[str, Any]:
    """Compare the rail indicated by each placement. Net labels are the only voltage source."""
    members: dict[str, set[str]] = {}
    for ref, component in snapshot.components.items():
        for net in component.pin_nets.values():
            members.setdefault(net, set()).add(ref)

    groups = []
    priority = {"SPLIT_RAIL_HIGH_RISK": 0, "MULTI_INSTANCE_CHECK_RAIL": 1,
                "SAME_VOLTAGE_MULTI_RAIL": 2, "SINGLE_INSTANCE_LOW_RISK": 3, "PASSIVE_REVIEW": 4}
    for part, refs in snapshot.bom_groups.items():
        placements = []
        voltages = set()
        for ref in refs:
            ctx = locate_refdes_context(snapshot, ref, net_members=members, include_neighbors=False)
            rail = ctx.supply_net
            voltage = _parse_voltage_from_net(rail)
            if voltage is None and _parse_voltage_from_net(ctx.drain_net) is not None:
                rail = ctx.drain_net
                voltage = _parse_voltage_from_net(rail)
            if voltage is not None:
                voltages.add(round(voltage, 9))
            action = (f"核对 {rail} 的实际电压范围后签核 {ref}。" if voltage is not None
                      else f"确认 {ref} 的供电轨及最高工作电压。")
            placements.append({"refdes": ref, "supply_net": ctx.supply_net, "output_net": ctx.output_net,
                               "drain_net": ctx.drain_net, "voltage_net": rail, "inferred_voltage_v": voltage,
                               "action": action})
        passive = all(_is_passive(snapshot.components[ref]) for ref in refs)
        if passive:
            risk = "PASSIVE_REVIEW"
            action = "无源/接插件 · 仅核额定耐压/容值。"
        elif len(voltages) >= 2:
            risk = "SPLIT_RAIL_HIGH_RISK"
            has_unknown = any(p["inferred_voltage_v"] is None for p in placements)
            action = (
                "已识别多档不同供电轨（且含未标电压轨），必须逐位号核对实际电压范围并分别签核。"
                if has_unknown else
                "供电轨不同，逐位号核对实际电压范围并分别签核。"
            )
        elif len(refs) > 1 and any(p["inferred_voltage_v"] is None for p in placements):
            risk = "MULTI_INSTANCE_CHECK_RAIL"
            action = "电压标识不完整，逐位号核对实际轨压、极性与负载。"
        elif len(refs) > 1 and len(voltages) == 1:
            risk = "SAME_VOLTAGE_MULTI_RAIL"
            action = "各位号推断为同一电压，核对负载与手册额定值。"
        elif len(refs) > 1:
            risk = "MULTI_INSTANCE_CHECK_RAIL"
            action = "核对各位号的实际轨压、负载与工况。"
        else:
            risk = "SINGLE_INSTANCE_LOW_RISK"
            action = "按单个位号工况签核。"
        groups.append({"part": part, "risk": risk, "placements": placements, "action": action})
    # Within each risk class, show active devices with identified outputs before passives.
    groups.sort(key=lambda group: (priority[group["risk"]], not any(p["output_net"] for p in group["placements"]),
                                   group["part"].casefold()))
    passive_count = sum(group["risk"] == "PASSIVE_REVIEW" for group in groups)
    return {"project_name": snapshot.project_name, "board_name": snapshot.board_name,
            "total_components": len(snapshot.components), "total_bom_groups": len(groups),
            "active_groups": len(groups) - passive_count, "passive_groups": passive_count,
            "high_risk_groups": sum(group["risk"] == "SPLIT_RAIL_HIGH_RISK" for group in groups),
            "groups": groups}


def draft_conditions_from_snapshot(snapshot: BoardSnapshot, refdes_list: list[str], category: str = "auto") -> list[dict[str, Any]]:
    if category not in ("auto", "ldo", "mosfet"):
        raise ValueError("未知工况类别")
    drafts = []
    for raw_ref in refdes_list:
        ref = raw_ref.strip()
        ctx = locate_refdes_context(snapshot, ref)
        mos = ctx.gate_net or ctx.drain_net or ctx.source_net or ref.upper().startswith("Q")
        kind = ("mosfet" if mos else "ldo") if category == "auto" else category
        model = MosfetOperatingCondition if kind == "mosfet" else OperatingCondition
        cond = model(refdes=ref, source_note="auto_draft_from_topology_needs_confirm").model_dump()
        inferred = {}
        rails = [("vds_max_v" if kind == "mosfet" else "vin_max_v", ctx.supply_net, "供电")]
        if kind == "ldo":
            rails.append(("vout_expected_v", ctx.output_net, "输出"))
            gnd_cf = ctx.gnd_net.strip().casefold() if ctx.gnd_net else None

            def _active_output_cap_ok(c: dict[str, Any]) -> bool:
                if not gnd_cf or ctx.output_net not in (c.get("shared_nets") or []):
                    return False
                if (not c.get("add_into_bom", True) or c.get("net_conflict")
                        or validate_mlcc_identity(c) or unresolved_cap_values(c)):
                    return False
                return any(n.strip().casefold() == gnd_cf for n in c["sch_nets"])

            caps = [c for c in ctx.associated_caps if _active_output_cap_ok(c)]
            values = [_parse_cap_nominal_uf(c) for c in caps]
            if values and all(v is not None for v in values):
                cond["cout_nominal_uf"] = math.fsum(values)
                sources = "、".join(f"{c['refdes']} ({c['device_name']}, {v:g} uF)" for c, v in zip(caps, values))
                inferred["cout_nominal_uf"] = f"由输出侧有效入 BOM 电容 {sources} 得标称合计 {cond['cout_nominal_uf']:g} uF"
        else:
            part = ctx.schematic_component.manufacturer_part or ctx.schematic_component.device_name or ""
            if re.fullmatch(r"(?:AO3400A?|SI2302(?:CDS)?|DMG2302(?:U|UK)?)(?:_C\d+)?", part, re.I):
                cond["channel"] = "N"
                inferred["channel"] = f"由器件料号 {part} 识别为 N 沟道"
        for field, net, label in rails:
            voltage = _parse_voltage_from_net(net)
            if voltage is not None:
                cond[field] = voltage
                inferred[field] = f"由{label}网络名 {net} 解析得 {voltage:g} V（需工程师复核实际电压范围）"
        drafts.append({"refdes": ref, "category": kind, "condition": cond, "inferred_fields": inferred,
                       "unconfirmed_fields": [k for k in cond if k not in ("refdes", "source_note")],
                       "supply_net": ctx.supply_net, "output_net": ctx.output_net})
    return drafts


def verify_orthogonal_pad_equivalence(
    before_pads: dict[str, dict[str, Any]],
    after_pads: dict[str, dict[str, Any]],
    *,
    orig_rotation_deg: float = 0.0,
    new_rotation_deg: float = 0.0,
) -> dict[str, Any]:
    """受限正交旋角下的同编号同网络旧焊盘中心点包含性验证：
    核验同脚序器件在 0°/90°/180°/270° 正交旋角变化后，所有旧焊盘中心点均落在同编号、
    同有效网络的新铜焊盘有效区域内（支持 RECT / ROUND / OVAL / ELLIPSE；注：这是旧焊盘中心点
    包含性验证，不等价于完整旧铜箔轮廓面积全覆盖）。超出正交角、缺失网络或受支持形状范围一律 fail-closed。
    """
    errors: list[str] = []
    pin_checks: list[dict[str, Any]] = []

    def _is_orthogonal(angle: float) -> bool:
        rem = abs(angle) % 90.0
        return rem <= 1e-6 or abs(rem - 90.0) <= 1e-6

    if not _is_orthogonal(orig_rotation_deg) or not _is_orthogonal(new_rotation_deg):
        errors.append(
            f"仅支持 0°/90°/180°/270° 正交旋角验证，实测原旋角={orig_rotation_deg}°，新旋角={new_rotation_deg}°"
        )
    if not before_pads or set(before_pads.keys()) != set(after_pads.keys()):
        errors.append(
            f"改前后焊盘编号集合不一致（改前 {sorted(before_pads.keys())}，改后 {sorted(after_pads.keys())}）"
        )

    min_clearance: Optional[float] = None
    connected_net_count = 0
    if not errors:
        for pin in sorted(before_pads.keys(), key=lambda s: (len(s), s)):
            bp = before_pads[pin]
            ap = after_pads[pin]
            b_has_key = "net" in bp and isinstance(bp.get("net"), str)
            a_has_key = "net" in ap and isinstance(ap.get("net"), str)
            b_net = bp["net"].strip() if b_has_key else None
            a_net = ap["net"].strip() if a_has_key else None
            # 严禁缺失/None 网络通过；允许明确标注为空串 "" 的 NC 空脚在改前后保持一致（但全器件至少须有一个有效非空网络）
            net_present = b_net is not None and a_net is not None
            net_ok = bool(net_present and b_net == a_net)
            if b_net:
                connected_net_count += 1
            shape = ap.get("shape")
            if not isinstance(shape, (list, tuple)) or len(shape) < 2:
                errors.append(f"引脚 {pin} 缺少合法新焊盘形状定义: {shape!r}")
                pin_checks.append({"pin": pin, "ok": False, "reason": "missing_shape"})
                continue
            kind = str(shape[0]).upper()
            if kind not in ("RECT", "ROUND", "OVAL", "ELLIPSE"):
                errors.append(f"引脚 {pin} 焊盘形状 {kind!r} 不在受支持几何验证范围内（仅 RECT/ROUND/OVAL/ELLIPSE）")
                pin_checks.append({"pin": pin, "ok": False, "reason": f"unsupported_shape:{kind}"})
                continue
            w = float(shape[1])
            h = float(shape[2]) if len(shape) >= 3 else w
            if not (math.isfinite(w) and math.isfinite(h) and w > 0 and h > 0):
                errors.append(f"引脚 {pin} 新焊盘尺寸无效: w={w}, h={h}")
                pin_checks.append({"pin": pin, "ok": False, "reason": "invalid_dimensions"})
                continue

            old_pad_rot = float(bp.get("rotation", 0.0) or 0.0)
            if not _is_orthogonal(old_pad_rot):
                errors.append(f"引脚 {pin} 旧焊盘非正交旋转 {old_pad_rot}°，超出受限正交验证范围，转人工复核")
                pin_checks.append({"pin": pin, "ok": False, "reason": "non_orthogonal_old_pad_rotation"})
                continue

            pad_rot = float(ap.get("rotation", 0.0) or 0.0)
            if not _is_orthogonal(pad_rot):
                errors.append(f"引脚 {pin} {kind} 焊盘非正交旋转 {pad_rot}°，超出受限正交验证范围，转人工复核")
                pin_checks.append({"pin": pin, "ok": False, "reason": "non_orthogonal_pad_rotation"})
                continue

            dx = float(bp["x"]) - float(ap["x"])
            dy = float(bp["y"]) - float(ap["y"])
            rad = math.radians(-pad_rot)
            lx = dx * math.cos(rad) - dy * math.sin(rad)
            ly = dx * math.sin(rad) + dy * math.cos(rad)
            hw, hh = w / 2.0, h / 2.0

            if kind == "RECT":
                radius = min(abs(float(ap.get("radius") or 0)), hw, hh)
                clearance = min(hw - abs(lx), hh - abs(ly))
                if radius:
                    edge = math.hypot(max(0, abs(lx) - hw + radius), max(0, abs(ly) - hh + radius))
                    clearance = min(clearance, radius - edge)
                inside = clearance >= -1e-6
            else:
                norm2 = (lx / hw) ** 2 + (ly / hh) ** 2
                inside = norm2 <= 1.0 + 1e-6
                clearance = min(hw, hh) * (1.0 - math.sqrt(max(0.0, norm2)))

            row_ok = bool(net_ok and inside)
            if not net_present:
                errors.append(
                    f"引脚 {pin} 缺少有效网络标注（改前 {bp.get('net')!r}，改后 {ap.get('net')!r}），拒绝通过几何验证"
                )
            elif not net_ok:
                errors.append(f"引脚 {pin} 网络漂移：改前 {bp.get('net')!r} → 改后 {ap.get('net')!r}")
            elif not inside:
                errors.append(
                    f"引脚 {pin} 旧焊盘中心点 ({bp['x']}, {bp['y']}) 落在新焊盘 {kind}({w}×{h}) 铜区外（偏移 lx={lx:.3f}, ly={ly:.3f}）"
                )
            if min_clearance is None or clearance < min_clearance:
                min_clearance = clearance
            pin_checks.append({
                "pin": pin,
                "net": b_net,
                "shape": kind,
                "local_offset": [round(lx, 4), round(ly, 4)],
                "clearance_mil": round(clearance, 4),
                "net_ok": net_ok,
                "inside_copper": inside,
                "ok": row_ok,
            })

        if connected_net_count == 0:
            errors.append("器件全部焊盘均无有效非空网络连接，拒绝通过几何等价验证")

    verified = len(errors) == 0 and len(pin_checks) == len(before_pads) and all(c["ok"] for c in pin_checks)
    return {
        "verified": verified,
        "proof_scope": "old_pad_center_containment_under_orthogonal_rotation",
        "orig_rotation_deg": orig_rotation_deg,
        "new_rotation_deg": new_rotation_deg,
        "delta_rotation_deg": round((new_rotation_deg - orig_rotation_deg) % 360.0, 4),
        "pin_count": len(before_pads),
        "min_clearance_mil": round(min_clearance, 4) if min_clearance is not None else None,
        "pin_checks": pin_checks,
        "errors": errors,
    }


def _world_pads(comp: PcbComponentSnapshot) -> dict[str, dict[str, Any]]:
    """将局部焊盘变换到板坐标。仅为已知单层、无孔的同编号焊盘签发包含性证明。"""
    if comp.x is None or comp.y is None or comp.rotation is None or comp.layer not in ("1", "2"):
        return {}
    angle = math.radians(comp.rotation)
    cos, sin = math.cos(angle), math.sin(angle)
    pads = {}
    for pad in comp.pad_geometries:
        pin = str(pad.get("num") or "")
        shape = pad.get("defaultPad") or {}
        if (not pin or pin in pads or pad.get("hole") or pad.get("specialPad")
                or pad.get("layerId") != 1 or not isinstance(shape, dict)):
            return {}
        x, y = float(pad["centerX"]), float(pad["centerY"])
        rot = float(pad.get("padAngle") or 0)
        if comp.layer == "2":
            x, rot = -x, -rot
        pads[pin] = {
            "x": comp.x + x * cos - y * sin, "y": comp.y + x * sin + y * cos,
            "rotation": comp.rotation + rot, "net": comp.pad_nets.get(pin, ""),
            "shape": [shape.get("padType"), shape.get("width"), shape.get("height")],
            "radius": shape.get("radius") or 0,
        }
    return pads if comp.pad_nets.keys() <= pads.keys() else {}


def _target_pads_equivalent(before: PcbComponentSnapshot, after: PcbComponentSnapshot) -> bool:
    try:
        proof = verify_orthogonal_pad_equivalence(
            _world_pads(before), _world_pads(after),
            orig_rotation_deg=before.rotation or 0, new_rotation_deg=after.rotation or 0,
        )
        return proof["verified"]
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def diff_board_snapshots(
    before: BoardSnapshot,
    after: BoardSnapshot,
    replaced_refdes: list[str],
    preserved_refdes: list[str],
    expected_after_parts: Optional[dict[str, dict[str, Optional[str]]]] = None,
) -> dict[str, Any]:
    """执行改前/改后三向等价审计：BOM 变更与目标料号/立创编号核对、全部 pad→net、非目标布局布线零旁改。"""
    replaced_set = set(replaced_refdes)
    exp_map = expected_after_parts or {}

    def _norm_id(s: Optional[str]) -> str:
        return "".join(ch for ch in (s or "").upper() if ch.isalnum())

    def _strip_lcsc_suffix(s: Optional[str]) -> str:
        text = (s or "").strip()
        # 仅允许立创系统库器件名末尾附加的 _C12345 / -C12345 / (C12345) 编号后缀，禁止吞掉真实料号后缀（如 X/18）
        text = re.sub(r"(?:[_\-\s]+C[1-9][0-9]{3,}|\(\s*C[1-9][0-9]{3,}\s*\))$", "", text, flags=re.I)
        return _norm_id(text)

    bom_checks: list[dict[str, Any]] = []
    ambiguities = [
        {"scope": side, "reason": issue["kind"], **issue}
        for side, board in (("BEFORE", before), ("AFTER", after))
        for issue in (*board.duplicate_refdes_issues, *board.ticket_conflicts)
    ]
    bom_ok = not ambiguities
    bom_checks.extend({"ok": False, "expected": "UNAMBIGUOUS", **issue} for issue in ambiguities)
    for r in replaced_refdes:
        b_c = before.components.get(r)
        a_c = after.components.get(r)
        changed = bool(
            b_c and a_c and (
                b_c.device_name != a_c.device_name
                or b_c.lcsc_part != a_c.lcsc_part
                or b_c.manufacturer_part != a_c.manufacturer_part
            )
        )
        target_match = True
        target_mismatch_reason = None
        exp = exp_map.get(r)
        if exp and a_c:
            exp_lcsc = (exp.get("lcsc") or "").strip().upper()
            exp_part = _norm_id(exp.get("part"))
            act_lcsc = (a_c.lcsc_part or "").strip().upper()
            act_mpn = _norm_id(a_c.manufacturer_part)
            act_dev_clean = _strip_lcsc_suffix(a_c.device_name)
            if exp_lcsc and not act_lcsc:
                target_match = False
                target_mismatch_reason = f"改后立创编号缺失：期望 {exp_lcsc}，实际为空"
            elif exp_lcsc and exp_lcsc != act_lcsc:
                target_match = False
                target_mismatch_reason = f"改后立创编号不符：期望 {exp_lcsc}，实际 {act_lcsc}"
            elif exp_part:
                # 严格精确匹配：存在明确 manufacturer_part 时必须完全一致；
                # 仅以 device_name 核对时仅剥离立创编号后缀（_Cxxxxx），严禁子串/后缀放行（如 TLV75533PDBVRX）。
                if act_mpn:
                    part_ok = act_mpn == exp_part
                elif act_dev_clean:
                    part_ok = act_dev_clean == exp_part
                else:
                    part_ok = False
                if not part_ok:
                    target_match = False
                    target_mismatch_reason = (
                        f"改后料号不符：期望 {exp.get('part')}，实际 {a_c.manufacturer_part or a_c.device_name}"
                    )
        if target_match and a_c and a_c.add_into_bom is False:
            target_match = False
            target_mismatch_reason = "改后目标位号未入 BOM (add_into_bom=False / DNP)"

        # 若工程包含 PCB，改后 PCB 目标位号必须真实同步更新且与期望立创编号/显式 MPN/器件名严格一致
        if target_match and r in before.pcb_components:
            bp = before.pcb_components[r]
            ap = after.pcb_components.get(r)
            if ap is None:
                target_match = False
                target_mismatch_reason = "改后 PCB 缺失目标位号"
            else:
                pcb_changed = (
                    (bp.device_name != ap.device_name)
                    or (bp.lcsc_part != ap.lcsc_part)
                    or (bp.manufacturer_part != ap.manufacturer_part)
                )
                if not pcb_changed:
                    target_match = False
                    target_mismatch_reason = (
                        f"改后仅原理图更新，PCB 位号 {r} 仍保留旧器件 {ap.device_name} ({ap.lcsc_part}) 未同步"
                    )
                elif exp:
                    exp_lcsc = (exp.get("lcsc") or "").strip().upper()
                    exp_part = _norm_id(exp.get("part"))
                    act_pcb_lcsc = (ap.lcsc_part or "").strip().upper()
                    act_pcb_mpn = _norm_id(ap.manufacturer_part)
                    act_pcb_dev_clean = _strip_lcsc_suffix(ap.device_name)
                    if exp_lcsc and not act_pcb_lcsc:
                        target_match = False
                        target_mismatch_reason = f"改后 PCB 立创编号缺失：期望 {exp_lcsc}，实际为空"
                    elif exp_lcsc and exp_lcsc != act_pcb_lcsc:
                        target_match = False
                        target_mismatch_reason = f"改后 PCB 立创编号不符：期望 {exp_lcsc}，实际 {act_pcb_lcsc}"
                    elif exp_part and not (act_pcb_mpn or act_pcb_dev_clean):
                        target_match = False
                        target_mismatch_reason = "改后 PCB 制造商料号与器件名均缺失"
                    elif exp_part and act_pcb_mpn and act_pcb_mpn != exp_part:
                        target_match = False
                        target_mismatch_reason = (
                            f"改后 PCB 制造商料号不符：期望 {exp.get('part')}，实际 {ap.manufacturer_part}"
                        )
                    elif exp_part and act_pcb_dev_clean and act_pcb_dev_clean != exp_part:
                        target_match = False
                        target_mismatch_reason = f"改后 PCB 器件名不符：期望 {exp.get('part')}，实际 {ap.device_name}"

        if target_match and a_c:
            ap = after.pcb_components.get(r)
            issues = embedded_lcsc_errors(a_c, ap, exp.get("lcsc") if exp else None)
            if (after.pcb_files or after.pcb_components) and ap is None:
                issues.append("改后 PCB 缺失目标位号")
            if r.upper().startswith("C"):
                cap = component_identity(a_c, ap)
                issues.extend(validate_mlcc_identity(cap))
                issues.extend(f"改后电容 {key} 无法确认" for key in unresolved_cap_values(cap))
            if issues:
                target_match = False
                target_mismatch_reason = f"改后 {r} 身份核验失败，{'，'.join(issues)}"

        row_ok = changed and target_match
        bom_checks.append({
            "refdes": r,
            "expected": "REPLACED",
            "expected_target": exp,
            "before": f"{b_c.device_name} ({b_c.lcsc_part})" if b_c else None,
            "after": f"{a_c.device_name} ({a_c.lcsc_part})" if a_c else None,
            "target_match": target_match,
            "mismatch_reason": target_mismatch_reason,
            "ok": row_ok,
        })
        if not row_ok:
            bom_ok = False

    # 即使错误在改前就存在，外围电容的双侧矛盾也不能由「未变化」豁免。
    for r in sorted(after.components.keys() - replaced_set):
        ac, ap = after.components[r], after.pcb_components.get(r)
        issues = embedded_lcsc_errors(ac, ap)
        if r.upper().startswith("C") and ac.add_into_bom:
            issues.extend(validate_mlcc_identity(component_identity(ac, ap)))
        if issues:
            bom_ok = False
            bom_checks.append({"refdes": r, "expected": "CONSISTENT", "ok": False,
                               "mismatch_reason": "，".join(issues)})

    for r in preserved_refdes:
        b_c = before.components.get(r)
        a_c = after.components.get(r)
        same = bool(
            b_c and a_c
            and b_c.device_name == a_c.device_name
            and b_c.lcsc_part == a_c.lcsc_part
            and b_c.manufacturer_part == a_c.manufacturer_part
        )
        bom_checks.append({
            "refdes": r,
            "expected": "PRESERVED",
            "before": f"{b_c.device_name} ({b_c.lcsc_part})" if b_c else None,
            "after": f"{a_c.device_name} ({a_c.lcsc_part})" if a_c else None,
            "ok": same,
        })
        if not same:
            bom_ok = False

    # 2. 焊盘/引脚→网络等价审计（覆盖全部 PCB 焊盘与目标位号原理图引脚，严防改后 SCH 改网/缺脚或 SCH/PCB 失步）
    pad_net_mismatches = list(ambiguities)
    for side, board in (("BEFORE", before), ("AFTER", after)):
        if board.pcb_files or board.pcb_components:
            for ref in sorted(board.components.keys() - board.pcb_components.keys()):
                pad_net_mismatches.append({"refdes": ref, "scope": side, "reason": "MISSING_IN_PCB"})
        for ref, pc in sorted(board.pcb_components.items()):
            for issue in pc.pad_net_integrity_issues:
                pad_net_mismatches.append({"refdes": ref, "scope": f"{side}_PAD_NET_BINDING", **issue})
    all_pcb_refs = sorted(set(before.pcb_components.keys()) | set(after.pcb_components.keys()))
    for r in all_pcb_refs:
        bp = before.pcb_components.get(r)
        ap = after.pcb_components.get(r)
        if bp is None or ap is None:
            pad_net_mismatches.append({"refdes": r, "scope": "PCB", "reason": "PCB 位号缺失或意外新增"})
            continue
        if bp.pad_nets != ap.pad_nets:
            pad_net_mismatches.append({
                "refdes": r,
                "scope": "PCB_PAD_NETS",
                "before_pad_nets": bp.pad_nets,
                "after_pad_nets": ap.pad_nets,
            })
    for r in replaced_refdes:
        bc = before.components.get(r)
        ac = after.components.get(r)
        if bc is None or ac is None:
            pad_net_mismatches.append({"refdes": r, "scope": "SCH", "reason": "目标原理图位号缺失"})
        elif bc.pin_nets != ac.pin_nets:
            pad_net_mismatches.append({
                "refdes": r,
                "scope": "SCH_PIN_NETS",
                "before_pin_nets": bc.pin_nets,
                "after_pin_nets": ac.pin_nets,
            })
    for r in sorted(after.components.keys() & after.pcb_components.keys()):
        for issue in analyze_component_net_integrity(after.components[r], after.pcb_components[r]):
            pad_net_mismatches.append({"refdes": r, "scope": "AFTER_SCH_PCB_NET_MISMATCH", **issue})
    pad_net_ok = len(pad_net_mismatches) == 0

    # 3. 非目标器件布局与布线零旁改审计
    collateral_drifts = list(ambiguities)
    # 原始实例标注和耐压也属于实装物料证据，不能被相同的合并值掩盖。
    def material(c):
        return (c.device_name, c.manufacturer_part, c.lcsc_part, c.footprint,
                c.value, c.raw_values, c.voltage_rating, c.raw_voltage_ratings)

    def sch_state(c):
        return (*material(c), c.add_into_bom, c.x, c.y, c.rotation, c.pin_nets)

    def pcb_state(c):
        return (c.x, c.y, c.rotation, c.layer, *material(c))

    for r in sorted((before.components.keys() | after.components.keys()) - replaced_set):
        bc, ac = before.components.get(r), after.components.get(r)
        if bc is None or ac is None:
            collateral_drifts.append({"scope": "SCH", "refdes": r, "reason": "非目标位号意外增删"})
        elif sch_state(bc) != sch_state(ac):
            collateral_drifts.append({"scope": "SCH", "refdes": r, "before": sch_state(bc), "after": sch_state(ac)})

    for r in all_pcb_refs:
        if r in replaced_set:
            continue
        bp, ap = before.pcb_components.get(r), after.pcb_components.get(r)
        if bp and ap and pcb_state(bp) != pcb_state(ap):
            collateral_drifts.append({"scope": "PCB_COMPONENT", "refdes": r,
                                      "before": pcb_state(bp), "after": pcb_state(ap)})

    # 目标位号在 PCB 上的坐标与层也不应漂移（同封装原地替换）
    for r in replaced_set:
        bp = before.pcb_components.get(r)
        ap = after.pcb_components.get(r)
        if bp and ap and (bp.x, bp.y, bp.rotation, bp.layer) != (ap.x, ap.y, ap.rotation, ap.layer):
            collateral_drifts.append({
                "scope": "PCB_TARGET_PLACEMENT",
                "refdes": r,
                "before": (bp.x, bp.y, bp.rotation, bp.layer),
                "after": (ap.x, ap.y, ap.rotation, ap.layer),
            })

    for r in all_pcb_refs:
        bp, ap = before.pcb_components.get(r), after.pcb_components.get(r)
        if not bp or not ap:
            continue
        if bp.pad_net_integrity_issues or ap.pad_net_integrity_issues:
            equivalent = False
        elif r in replaced_set and bp.footprint != ap.footprint:
            equivalent = bool(bp.footprint and ap.footprint and _target_pads_equivalent(bp, ap))
        else:
            equivalent = (bp.footprint_pad_digest == ap.footprint_pad_digest and bp.pad_geometries == ap.pad_geometries
                          and bp.pad_net_bindings == ap.pad_net_bindings)
        if not equivalent:
            collateral_drifts.append({
                "scope": "PCB_FOOTPRINT_PADS", "refdes": r, "reason": "封装焊盘几何漂移或无法证明同脚铜区包含性",
                "before_digest": bp.footprint_pad_digest, "after_digest": ap.footprint_pad_digest,
            })

    # 走线必须独立保持不变。换用不同库封装时只豁免上面已逐脚验证的目标焊盘差异。
    before_copper = before.pcb_copper_digest or before.pcb_routing_digest
    after_copper = after.pcb_copper_digest or after.pcb_routing_digest
    if before_copper != after_copper:
        collateral_drifts.append({
            "scope": "PCB_ROUTING",
            "reason": "PCB 走线/过孔/铺铜几何指纹发生变化",
            "before_digest": before_copper,
            "after_digest": after_copper,
            "before_counts": (before.pcb_track_count, before.pcb_via_count, before.pcb_copper_count),
            "after_counts": (after.pcb_track_count, after.pcb_via_count, after.pcb_copper_count),
        })

    zero_collateral = len(collateral_drifts) == 0

    return {
        "bom_ok": bom_ok,
        "bom_checks": bom_checks,
        "before_bom_groups": before.bom_groups,
        "after_bom_groups": after.bom_groups,
        "pad_net_ok": pad_net_ok,
        "pad_net_mismatches": pad_net_mismatches,
        "zero_collateral_drift": zero_collateral,
        "collateral_drifts": collateral_drifts,
    }
