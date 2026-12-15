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
from typing import Any, Optional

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


V3Documents = dict[tuple[str, str], dict[tuple[str, str], tuple[int, Any, Any]]]


def parse_v3_log_file(path: Path) -> V3Documents:
    """解析 V3 `.esch2` / `.epcb2` / `.epan2` 日志文件，按最终一致性归并每个内嵌文档的最新记录。

    返回: {(docType, docUuid): {(recordType, serializedId): (ticket, rawId, body_or_None)}}
    """
    docs: V3Documents = {}
    deleted_docs: set[tuple[str, str]] = set()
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
            if rec_key not in bucket or ticket >= bucket[rec_key][0]:
                bucket[rec_key] = (ticket, rec_id, body)

    for dd in deleted_docs:
        docs.pop(dd, None)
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
) -> tuple[dict[str, ComponentInstance], dict[str, list[str]]]:
    """解析单个 `.esch2` 图页，返回真实器件实例（按 Refdes）与页面级网络表。"""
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

    components: dict[str, ComponentInstance] = {}
    nets: dict[str, list[str]] = {}

    # 2. 仅扫描 SCH_PAGE 文档内的板上实例与连线
    for (doc_type, _), recs in docs.items():
        if doc_type != "SCH_PAGE":
            continue

        attrs_by_parent: dict[str, dict[str, Any]] = {}
        raw_comps: dict[str, dict[str, Any]] = {}
        raw_lines: list[dict[str, Any]] = []

        for (rt, _), (_, rid, body) in recs.items():
            if body is None:
                continue
            if rt == "ATTR" and isinstance(body, dict):
                pid = body.get("parentId")
                if pid is not None:
                    attrs_by_parent.setdefault(str(pid), {})[str(body.get("key") or "")] = body.get("value")
            elif rt == "COMPONENT" and isinstance(body, dict):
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
            inst_attrs = attrs_by_parent.get(cid, {})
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
            inst_attrs = attrs_by_parent.get(cid, {})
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

            pin_nets: dict[str, str] = {}
            pin_names: dict[str, str] = {}
            for sp in symbol_pins.get(sym_uuid, []):
                if part_id and sp.get("partId") and sp["partId"] != part_id:
                    continue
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
            for sp in symbol_pins.get(sym_uuid, []):
                if part_id and sp.get("partId") and sp["partId"] != part_id:
                    continue
                p_elem_id = f"{cid}-{sp['id']}"
                pin_inst_attrs = attrs_by_parent.get(p_elem_id, {})
                nc_val = str(pin_inst_attrs.get("NO_CONNECT") or "").strip().lower()
                if nc_val in ("yes", "true", "1"):
                    no_connect_pins[sp["number"]] = sp["name"]

            merged_props = {k: v for k, v in merged.items() if v is not None}
            bom_flag = str(merged.get("Add into BOM", "yes")).strip().casefold()
            add_into_bom = bom_flag not in ("no", "false", "0")
            if no_connect_pins:
                merged_props["_explicit_no_connect_pins"] = no_connect_pins

            components[des] = ComponentInstance(
                primitive_id=cid,
                refdes=des,
                device_name=dev_name,
                lcsc_part=lcsc,
                manufacturer_part=mpn,
                footprint=fp_name,
                value=val,
                schematic_name=schematic_name,
                page_name=page_name,
                x=cx,
                y=cy,
                rotation=rot,
                properties=merged_props,
                add_into_bom=add_into_bom,
                pin_nets=pin_nets,
                pin_names=pin_names,
            )

    return components, nets


def _extract_pcb_file(
    docs: V3Documents,
) -> tuple[dict[str, PcbComponentSnapshot], int, int, int, str]:
    """解析单个 `.epcb2` 文件，提取所有器件的坐标、封装、权威 `pad→net` 映射及布线几何指纹。"""
    device_meta: dict[str, dict[str, Any]] = {}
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

    pcb_comps: dict[str, PcbComponentSnapshot] = {}
    track_count = 0
    via_count = 0
    copper_count = 0
    routing_canonical: list[tuple[str, str, str]] = []

    for (doc_type, _), recs in docs.items():
        if doc_type != "PCB":
            continue

        attrs_by_parent: dict[str, dict[str, Any]] = {}
        raw_comps: dict[str, dict[str, Any]] = {}
        pad_nets_by_comp: dict[str, dict[str, str]] = {}

        for (rt, id_key), (_, rid, body) in recs.items():
            if body is None:
                continue
            if rt == "ATTR" and isinstance(body, dict):
                pid = body.get("parentId")
                if pid is not None:
                    attrs_by_parent.setdefault(str(pid), {})[str(body.get("key") or "")] = body.get("value")
            elif rt == "COMPONENT" and isinstance(body, dict):
                raw_comps[str(rid)] = body
            elif rt == "PAD_NET" and isinstance(body, dict):
                # id 格式: ["PAD_NET", comp_primitive_id, pad_number, pad_elem_id]（V3 中通常以 JSON 字符串存储）
                rid_parsed = rid
                if isinstance(rid, str) and rid.startswith("["):
                    try:
                        rid_parsed = json.loads(rid)
                    except json.JSONDecodeError:
                        rid_parsed = rid
                if isinstance(rid_parsed, list) and len(rid_parsed) >= 3:
                    comp_pid = str(rid_parsed[1])
                    pad_num = str(rid_parsed[2])
                    pnet = str(body.get("padNet") or "")
                    if pnet:
                        pad_nets_by_comp.setdefault(comp_pid, {})[pad_num] = pnet
            elif rt in PCB_ROUTING_TYPES and isinstance(body, dict):
                if rt in ("LINE", "ARC", "TRACK"):
                    track_count += 1
                elif rt == "VIA":
                    via_count += 1
                elif rt in ("POUR", "POURED", "POLY", "COPPER", "REGION", "FILL"):
                    copper_count += 1
                # 仅哈希物理铜皮几何、层、宽与网络；忽略编辑器 importChanges 对未动走线重生成的随机图元 UUID 及无向直线端点互换
                canon_body = dict(body)
                if (
                    rt in ("LINE", "TRACK")
                    and all(k in canon_body for k in ("startX", "startY", "endX", "endY"))
                    and all(isinstance(canon_body[k], (int, float)) for k in ("startX", "startY", "endX", "endY"))
                ):
                    p1 = (float(canon_body["startX"]), float(canon_body["startY"]))
                    p2 = (float(canon_body["endX"]), float(canon_body["endY"]))
                    if p2 < p1:
                        canon_body["startX"], canon_body["startY"] = body["endX"], body["endY"]
                        canon_body["endX"], canon_body["endY"] = body["startX"], body["startY"]
                routing_canonical.append((rt, "", json.dumps(canon_body, sort_keys=True, ensure_ascii=False)))

        for cid, cbody in raw_comps.items():
            inst_attrs = attrs_by_parent.get(cid, {})
            inline_attrs = cbody.get("attrs") if isinstance(cbody.get("attrs"), dict) else {}
            merged = dict(inline_attrs)
            merged.update({k: v for k, v in inst_attrs.items() if v is not None})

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

            pcb_comps[des] = PcbComponentSnapshot(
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
                pad_nets=dict(sorted(pad_nets_by_comp.get(cid, {}).items())),
            )

    routing_canonical.sort()
    h = hashlib.sha256()
    for item in routing_canonical:
        h.update("|".join(item).encode("utf-8"))
        h.update(b"\n")
    digest = h.hexdigest()

    return pcb_comps, track_count, via_count, copper_count, digest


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

    all_components: dict[str, ComponentInstance] = {}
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
            all_components.update(comps)
            for net_name, endpoints in page_nets.items():
                all_nets.setdefault(net_name, []).extend(endpoints)
    if multi_pcb and seen_pages != set(target_pages):
        raise ValueError("未找到目标 PCB 绑定的全部原理图页源文件")

    all_pcb_comps: dict[str, PcbComponentSnapshot] = {}
    pcb_files_rel: list[str] = []
    total_tracks = total_vias = total_copper = 0
    pcb_digests: list[str] = []

    for epcb in pcb_files:
        docs = parse_v3_log_file(epcb)
        if ("PCB", pcb_uuid) not in docs:
            continue
        if pcb_files_rel or sum(kind == "PCB" for kind, _ in docs) != 1:
            raise ValueError(f"PCB 源文件中的文档 UUID 绑定存在歧义（{pcb_uuid}）")
        pcb_files_rel.append(str(epcb.relative_to(pdir)))
        all_pcb_comps, total_tracks, total_vias, total_copper, dg = _extract_pcb_file(docs)
        pcb_digests.append(f"{epcb.name}:{dg}")
    if pcb_uuid and not pcb_files_rel:
        raise ValueError(f"未找到索引指定的 PCB 源文件（{pcb_uuid}）")

    # 若原理图某器件 pin_nets 缺失而 PCB PAD_NET 有权威网络，回填补齐
    for refdes, comp in all_components.items():
        pcomp = all_pcb_comps.get(refdes)
        if pcomp and pcomp.pad_nets:
            for pad_num, net_name in pcomp.pad_nets.items():
                if pad_num not in comp.pin_nets:
                    comp.pin_nets[pad_num] = net_name
                    all_nets.setdefault(net_name, []).append(f"{refdes}.{pad_num}")

    # 去重并排序网络端点
    all_nets = {k: sorted(set(v)) for k, v in sorted(all_nets.items())}

    # 构建 BOM 分组（按 料号|立创编号|封装 分组，便于验证同板双位号拆分 BOM）
    bom_groups: dict[str, list[str]] = {}
    for refdes, comp in sorted(all_components.items()):
        part_key = comp.manufacturer_part or comp.device_name
        if comp.lcsc_part:
            part_key = f"{part_key} ({comp.lcsc_part})"
        bom_groups.setdefault(part_key, []).append(refdes)

    combined_digest = hashlib.sha256("\n".join(pcb_digests).encode("utf-8")).hexdigest() if pcb_digests else ""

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
        bom_groups=bom_groups,
        nets=all_nets,
        pcb_track_count=total_tracks,
        pcb_via_count=total_vias,
        pcb_copper_count=total_copper,
        pcb_routing_digest=combined_digest,
    )


def locate_refdes_context(snapshot: BoardSnapshot, refdes: str, *,
                          net_members: Optional[dict[str, set[str]]] = None,
                          include_neighbors: bool = True) -> RefdesContext:
    """定位指定位号及其上游供电、输出、EN 使能网络与关联输出电容等外围器件。"""
    refdes = refdes.strip()
    if refdes not in snapshot.components:
        raise KeyError(f"工程 {snapshot.project_name} ({snapshot.board_name}) 中未找到位号: {refdes}")

    comp = snapshot.components[refdes]
    pcomp = snapshot.pcb_components.get(refdes)

    # 优先用 PCB 权威 pad_nets 与原理图 pin_nets 合并
    pin_nets = dict(comp.pin_nets)
    if pcomp:
        pin_nets.update(pcomp.pad_nets)

    supply_net = output_net = en_net = gnd_net = None
    gate_net = source_net = drain_net = None

    # 识别是否为功率 MOSFET（存在 G/GATE、S/SOURCE、D/DRAIN 三端引脚定义）
    pin_fn_by_num = {pnum: (comp.pin_names.get(pnum) or "").strip().upper() for pnum in pin_nets}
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
                o_nets_map = dict(other_comp.pin_nets)
                if other_ref in snapshot.pcb_components:
                    o_nets_map.update(snapshot.pcb_components[other_ref].pad_nets)
                o_net_vals = list(dict.fromkeys(o_nets_map.values()))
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
            elif "GND" in pname or n_up in ("GND", "AGND", "PGND", "DGND"):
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
        pin_conflicts = [
            p for p in (set(sch_map) & set(pcb_map))
            if sch_map[p].strip().casefold() != pcb_map[p].strip().casefold()
        ]
        set_conflict = bool(
            pcb_comp_o is not None
            and sch_nets
            and pcb_nets
            and {n.strip().casefold() for n in sch_nets} != {n.strip().casefold() for n in pcb_nets}
        )
        net_conflict = bool(pin_conflicts or set_conflict)
        entry = {
            "refdes": other_ref,
            "device_name": other_comp.device_name,
            "manufacturer_part": other_comp.manufacturer_part,
            "lcsc_part": other_comp.lcsc_part,
            "value": other_comp.value,
            "footprint": other_comp.footprint,
            "add_into_bom": other_comp.add_into_bom,
            "shared_nets": shared,
            "other_nets": sorted(other_nets),
            "sch_nets": sch_nets,
            "pcb_nets": pcb_nets,
            "net_conflict": net_conflict,
        }
        if other_ref.upper().startswith("C"):
            associated_caps.append(entry)
        else:
            associated_neighbors.append(entry)

    return RefdesContext(
        refdes=refdes,
        schematic_component=comp,
        pcb_component=pcomp,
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
        nets = dict(component.pin_nets)
        pcb = snapshot.pcb_components.get(ref)
        if pcb:
            nets.update(pcb.pad_nets)
        for net in nets.values():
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


def _parse_cap_nominal_uf(cap_info: Any) -> Optional[float]:
    """统一电容标称值解码器：支持 uF/µF/μF/nF/pF/mF、EIA 3 位数字码（如 104=0.1uF、105=1uF、225=2.2uF）及空值时的三星 CL 料号解码。"""
    if isinstance(cap_info, str):
        value = cap_info.strip()
        dev_name = ""
        mpn = ""
    elif isinstance(cap_info, dict):
        value = str(cap_info.get("value") or "").strip()
        dev_name = str(cap_info.get("device_name") or "").strip()
        mpn = str(cap_info.get("manufacturer_part") or "").strip()
    else:
        return None

    if value:
        match = re.search(r"(?<![0-9.])([0-9]+(?:\.[0-9]+)?)\s*([uµμnpm])F(?![A-Za-z])", value, re.I)
        if match:
            unit_ch = match.group(2).lower()
            scale = {"m": 1e3, "n": 1e-3, "p": 1e-6}.get(unit_ch, 1.0)
            return round(float(match.group(1)) * scale, 9)
        # EIA 3-digit capacitance code (e.g. 104 -> 0.1uF, 105 -> 1uF, 225 -> 2.2uF, 474 -> 0.47uF)
        eia = re.match(r"^([1-9][0-9])([0-7])(?:\s|[/,_(\[]|$)", value)
        if eia:
            return round(int(eia.group(1)) * (10 ** int(eia.group(2))) / 1e6, 9)
        return None

    # Only decode a known capacitance slot when value is empty, never package sizes or stock numbers.
    for candidate_name in (mpn, dev_name):
        code = re.fullmatch(r"CL[0-9]{2}[A-Z]([1-9][0-9])([0-7])[A-Z][A-Z0-9]+", candidate_name, re.I)
        if code:
            return round(int(code.group(1)) * (10 ** int(code.group(2))) / 1e6, 9)
    return None


def draft_conditions_from_snapshot(snapshot: BoardSnapshot, refdes_list: list[str], category: str = "auto") -> list[dict[str, Any]]:
    if category not in ("auto", "ldo", "mosfet"):
        raise ValueError("未知工况类别")
    drafts = []
    for ref in refdes_list:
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
                if ctx.output_net not in (c.get("shared_nets") or []):
                    return False
                if c.get("add_into_bom", True) is False or c.get("net_conflict", False):
                    return False
                if gnd_cf:
                    sch_n = c.get("sch_nets") if "sch_nets" in c else (c.get("other_nets") or [])
                    pcb_n = c.get("pcb_nets") or []
                    if sch_n and not any(str(n).strip().casefold() == gnd_cf for n in sch_n):
                        return False
                    if pcb_n and not any(str(n).strip().casefold() == gnd_cf for n in pcb_n):
                        return False
                return True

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


def diff_board_snapshots(
    before: BoardSnapshot,
    after: BoardSnapshot,
    replaced_refdes: list[str],
    preserved_refdes: list[str],
    expected_after_parts: Optional[dict[str, dict[str, Optional[str]]]] = None,
) -> dict[str, Any]:
    """执行改前/改后三向等价审计：BOM 变更与目标料号/立创编号核对、全部 pad→net、非目标布局布线零旁改。"""
    replaced_set = set(replaced_refdes)
    preserved_set = set(preserved_refdes)
    exp_map = expected_after_parts or {}

    def _norm_id(s: Optional[str]) -> str:
        return "".join(ch for ch in (s or "").upper() if ch.isalnum())

    def _strip_lcsc_suffix(s: Optional[str]) -> str:
        text = (s or "").strip()
        # 仅允许立创系统库器件名末尾附加的 _C12345 / -C12345 / (C12345) 编号后缀，禁止吞掉真实料号后缀（如 X/18）
        text = re.sub(r"(?:[_\-\s]+C[1-9][0-9]{3,}|\(\s*C[1-9][0-9]{3,}\s*\))$", "", text, flags=re.I)
        return _norm_id(text)

    bom_checks: list[dict[str, Any]] = []
    bom_ok = True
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
                    elif exp_part and act_pcb_mpn and act_pcb_mpn != exp_part:
                        target_match = False
                        target_mismatch_reason = (
                            f"改后 PCB 制造商料号不符：期望 {exp.get('part')}，实际 {ap.manufacturer_part}"
                        )
                    elif exp_part and act_pcb_dev_clean and act_pcb_dev_clean != exp_part:
                        target_match = False
                        target_mismatch_reason = f"改后 PCB 器件名不符：期望 {exp.get('part')}，实际 {ap.device_name}"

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
    pad_net_mismatches: list[dict[str, Any]] = []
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
        ap = after.pcb_components.get(r)
        if ac is not None and ap is not None:
            for pnum, snet in ac.pin_nets.items():
                pnet = ap.pad_nets.get(pnum)
                if pnet is not None and pnet != snet:
                    pad_net_mismatches.append({
                        "refdes": r,
                        "scope": "AFTER_SCH_PCB_NET_MISMATCH",
                        "pin": pnum,
                        "sch_net": snet,
                        "pcb_net": pnet,
                    })
    pad_net_ok = len(pad_net_mismatches) == 0

    # 3. 非目标器件布局与布线零旁改审计
    collateral_drifts: list[dict[str, Any]] = []
    # 检查非目标原理图器件与 PCB 器件的坐标、角度、层、封装、料号
    for r in sorted(set(before.components.keys()) | set(after.components.keys())):
        if r in replaced_set:
            continue
        bc = before.components.get(r)
        ac = after.components.get(r)
        if bc is None or ac is None:
            collateral_drifts.append({"scope": "SCH", "refdes": r, "reason": "非目标位号意外增删"})
        elif (
            bc.device_name,
            bc.manufacturer_part,
            bc.lcsc_part,
            bc.footprint,
            bc.value,
            bc.add_into_bom,
            bc.x,
            bc.y,
            bc.rotation,
            bc.pin_nets,
        ) != (
            ac.device_name,
            ac.manufacturer_part,
            ac.lcsc_part,
            ac.footprint,
            ac.value,
            ac.add_into_bom,
            ac.x,
            ac.y,
            ac.rotation,
            ac.pin_nets,
        ):
            collateral_drifts.append({
                "scope": "SCH",
                "refdes": r,
                "before": (
                    bc.device_name, bc.manufacturer_part, bc.lcsc_part,
                    bc.footprint, bc.value, bc.add_into_bom,
                    bc.x, bc.y, bc.rotation, bc.pin_nets,
                ),
                "after": (
                    ac.device_name, ac.manufacturer_part, ac.lcsc_part,
                    ac.footprint, ac.value, ac.add_into_bom,
                    ac.x, ac.y, ac.rotation, ac.pin_nets,
                ),
            })

    for r in all_pcb_refs:
        if r in replaced_set:
            continue
        bp = before.pcb_components.get(r)
        ap = after.pcb_components.get(r)
        if bp and ap:
            if (bp.x, bp.y, bp.rotation, bp.layer, bp.footprint, bp.device_name, bp.manufacturer_part, bp.lcsc_part) != (
                ap.x, ap.y, ap.rotation, ap.layer, ap.footprint, ap.device_name, ap.manufacturer_part, ap.lcsc_part
            ):
                collateral_drifts.append({
                    "scope": "PCB_COMPONENT",
                    "refdes": r,
                    "before": (bp.x, bp.y, bp.rotation, bp.layer, bp.footprint, bp.device_name, bp.manufacturer_part, bp.lcsc_part),
                    "after": (ap.x, ap.y, ap.rotation, ap.layer, ap.footprint, ap.device_name, ap.manufacturer_part, ap.lcsc_part),
                })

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

    if before.pcb_routing_digest != after.pcb_routing_digest:
        collateral_drifts.append({
            "scope": "PCB_ROUTING",
            "reason": "PCB 走线/过孔/铺铜几何指纹发生变化",
            "before_digest": before.pcb_routing_digest,
            "after_digest": after.pcb_routing_digest,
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
