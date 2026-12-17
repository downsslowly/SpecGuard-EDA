"""Offline HTTP workbench for board inspection, evidence, sign-off and sandbox ECO.

GET /api/overview lists repository-relative inputs and runnable presets. POST
/api/extract accepts category, pdf and part_number. For LDOs, rtheta_ja_c_per_w
and tj_max_c summarize the cited params (null when unavailable). Sign-off and ECO accept a
preset ID or category, project, orig_pdf, orig_part, cand_pdf, cand_part and
conditions (an array or a cases/ JSON path). Inline fields override a preset.
POST /api/compare accepts the same original and conditions, with optional
candidates [{pdf_path, part_number, lcsc}] or the category's local PDF catalog.
ECO defaults to a dry run. A write requires the JSON boolean confirmed=true.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import html
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import socket
import stat
import tempfile
import threading
import time
import webbrowser
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PureWindowsPath
from subprocess import TimeoutExpired
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

from pymupdf import FileDataError

from .branch_solver import solve_ldo_branch_substitution
from .cli_bridge import LcedaCliBridge, LcedaCliError
from .compare_engine import candidate_entry, compare_candidates, default_candidate_catalog, validate_conditions
from .datasheet_evidence import extract_datasheet, quantity_in
from .eco_transaction import apply_board_provenance_gate, execute_transactional_eco
from .envelope_analyzer import analyze_ldo_envelope
from .eprj3_parser import draft_conditions_from_snapshot, load_board_snapshot, locate_refdes_context, scan_board_substitution_risks
from .kitting_optimizer import (
    build_inventory_from_pricing_catalog,
    build_kitting_placements_from_compare_report,
    ldo_baseline_blocks_original,
    optimize_single_board_kitting,
)
from .manual_evidence import apply_manual_overrides, assert_manual_overrides_did_not_clear_reject, normalize_manual_overrides
from .models import DeviceSpecSheet, MosfetOperatingCondition, OperatingCondition, SignOffStatus
from .multi_category_signoff import evaluate_generic_substitution, evaluate_multi_mosfet, validate_generic_conditions
from .pdf_grounding import extract_mosfet_datasheet, search_pdf_evidence, verify_grounded_spec_sheet
from .part_catalog import LIBRARY_IDS as _LIBRARY_IDS, resolve_candidate_lcsc
from .question_pruner import prune_and_rank_follow_up_questions
from .reporting import build_manual_rework_guidance, render_audit_html, render_lcsc_bom_csv
from .signoff_engine import evaluate_multi_refdes
from .supply_intel import load_pricing_catalog, parse_pricing_payload


_LDO = {
    "category": "ldo",
    "project": "cases/Case1_Industrial_DualLDO_Board",
    "orig_pdf": "datasheets/tps7a20.pdf", "orig_part": "TPS7A2033PDBVR",
    "cand_pdf": "datasheets/tlv755p.pdf", "cand_part": "TLV75533PDBVR",
}
_PRESETS = {
    "case1": {**_LDO, "label": "Case 1 · 双 LDO",
              "conditions": "cases/conditions/case3_dual_u3_u7.json"},
    "case2": {"category": "mosfet", "label": "Case 2 · 双 MOSFET",
              "project": "cases/Case2_Dual_MOSFET_LoadSwitch_Board",
              "orig_pdf": "datasheets/ao3400a.pdf", "orig_part": "AO3400A",
              "cand_pdf": "datasheets/si2302cds.pdf", "cand_part": "Si2302CDS-T1-GE3",
              "conditions": "cases/conditions/case5_dual_mosfet_q1_q2.json"},
    "case3": {**_LDO, "label": "Case 3 · 国产微盟留出",
              "project": "cases/Case3_HeldOut_Domestic_LDO_Board",
              "orig_pdf": "datasheets/me6211.pdf", "orig_part": "ME6211C33M5G-N",
              "conditions": "cases/conditions/case3_heldout_me6211_u1.json"},
    "case4": {**_LDO, "label": "Case 4 · 缺证复核",
              "conditions": "cases/conditions/case4_missing_evidence.json"},
    "case5_thermal": {**_LDO, "label": "Case 5 · 85°C 热失控拦截",
                      "conditions": "cases/conditions/case6_thermal_runaway_85c.json"},
}


def _generic_presets():
    """The pin maps are transcriptions. Page 1 refers to the local example record, not a vendor PDF."""
    def device(part, maker, package, pins, source, synthetic=False):
        revision = "synthetic v1" if synthetic else "pin transcription v1"
        sheet = {"part_number": part, "manufacturer": maker, "category": "DC_DC_BUCK",
                 "package": package, "pinout": {str(i): pin for i, pin in enumerate(pins, 1)},
                 "datasheet_file": source, "doc_revision": revision, "params": {}}

        def parameter(key, value, unit, quote, kind="NOMINAL", section="Pin configuration"):
            ev = {"part_number": part, "datasheet_file": source, "doc_revision": revision,
                  "section": section, "page": 1, "quote": quote, "table_or_clause": source}
            param = {"name": key, "value": value, "unit": unit, "value_type": kind, "evidence": ev}
            if kind == "GUARANTEED_MIN":
                param["min_value"] = value
            if kind == "GUARANTEED_MAX":
                param["max_value"] = value
            sheet["params"][key] = param

        parameter("package_pin_count", len(pins), "pins", f"{package} · {len(pins)} numbered pins")
        parameter("pinout", len(pins), "pins", " ".join(f"{i}={name}" for i, name in sheet["pinout"].items()))
        if synthetic:
            parameter("vin_rec_max", 24, "V", "Recommended input limit 24 V", "GUARANTEED_MAX", "Demo operating limits")
            parameter("iout_max", 3000, "mA", "Guaranteed continuous output capability 3000 mA",
                      "GUARANTEED_MIN", "Demo operating limits")
            parameter("fsw", 500, "kHz", "Nominal switching frequency 500 kHz", section="Demo nominal values")
        return sheet

    mps = device("MP1584EN", "MPS", "SOIC-8E", "SW EN COMP FB GND FREQ VIN BST".split(),
                 "MPS MP1584 · Package Reference / Pin Functions（示例转录）")
    ti = device("TPS54331DR", "Texas Instruments", "SOIC-8", "BOOT VIN EN SS VSENSE COMP GND PH".split(),
                "TI TPS54331 · Pin Configuration and Functions · D (SOIC)（示例转录）")
    demo = [device(part, "教学模拟", "DEMO-8", "VIN EN OUT FB GND NC NC NC".split(),
                   "模拟演示数据，非真实原厂手册", True) for part in ("DEMO-BUCK-3A", "DEMO-BUCK-3A-ALT")]
    return [
        {"id": "dcdc_pin_conflict", "label": "脚序冲突 · MP1584EN → TPS54331DR", "evidence_origin": "demo_preset",
         "note": "参考 MPS MP1584 Pin Functions 与 TI TPS54331 Pin Configuration and Functions。"
                 "仅对照 8 个编号引脚，另需核对裸露焊盘和封装。页码与版本标识示例转录记录，未执行 PDF 回查。",
         "original_sheet": mps, "candidate_sheet": ti,
         "condition": {"refdes": "U10", "source_note": "pin comparison only", "constraints": []}},
        {"id": "dcdc_buck_si", "label": "模拟演示 · 3 A 能力与 SI 换算", "evidence_origin": "synthetic_demo",
         "note": "模拟演示数据，非真实原厂手册。将最低输出能力要求从 2.5 A 调到 3.2 A，对比裕量。",
         "original_sheet": demo[0], "candidate_sheet": demo[1],
         "condition": {"refdes": "U10", "source_note": "synthetic_demo", "constraints": [
             {"param_key": "vin_rec_max", "title": "输入上限", "operator": "max_le", "board_value": 12, "unit": "V"},
             {"param_key": "iout_max", "title": "最低连续输出能力", "operator": "capability_ge", "board_value": 2.5, "unit": "A"},
             {"param_key": "fsw", "title": "标称开关频率", "operator": "eq", "board_value": 0.5, "unit": "MHz"},
         ]}},
    ]


_UPLOADS = "reports/workbench/uploads"
_IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".avif"}
_STATIC = {
    "showcase": ("reports/showcase", None),
    "assets": ("docs/assets", None),
    "datasheets": ("datasheets", {".pdf"}),
    "uploads": (_UPLOADS, {".pdf"}),
}
_PDF_LOCK = threading.Lock()  # PyMuPDF documents must not be processed on concurrent threads.
_MAX_BODY = 256 * 1024
_MAX_UPLOAD = 12 * 1024 * 1024


class _RequestError(ValueError):
    def __init__(self, message, status=400, **extra):
        super().__init__(message)
        self.status = status
        self.extra = extra


def _string(value, name):
    if not isinstance(value, str) or not value.strip():
        raise _RequestError(f"请提供 {name}")
    return value.strip()


def _linked(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _safe_path(root: Path, scope: str, value: Any) -> Path:
    """Check lexical boundaries and every existing link, including Windows junctions."""
    name = _string(value, "仓库相对路径").replace("\\", "/")
    parts = [part for part in name.rstrip("/").split("/") if part != "."]
    if (PureWindowsPath(name).anchor or any(c in name for c in ':*?"<>|')
            or any(ord(c) < 32 for c in name)
            or any(p in ("", "..") or p.endswith((" ", ".")) or PureWindowsPath(p).is_reserved()
                   for p in parts)):
        raise _RequestError("路径必须位于指定的仓库子目录内", 403)
    path = root.joinpath(*parts)
    if not path.is_relative_to(root / scope):
        raise _RequestError(f"路径超出 {scope}/", 403)
    current = root
    for part in parts:
        current = current / part
        if _linked(current):
            raise _RequestError("该路径包含指向其他位置的文件链接", 403)
    if not path.resolve().is_relative_to(root / scope):
        raise _RequestError(f"路径超出 {scope}/", 403)
    return path


def _file(root, scope, name, suffixes):
    path = _safe_path(root, scope, name)
    if suffixes is not None and path.suffix.lower() not in suffixes:
        raise _RequestError("文件类型不适用于此操作")
    if not path.is_file():
        raise _RequestError(f"未找到文件 {path.relative_to(root).as_posix()}", 404)
    return path


def _project_index(path):
    if any(_linked(part) for part in (path, *path.parents)):
        raise _RequestError("工程路径包含文件链接", 403)
    if not path.is_dir():
        raise _RequestError("请选择含 .eprj3 索引的工程目录", 404)
    # The engine reads siblings of the index and copies the whole tree for ECO.
    for directory, subdirs, files in os.walk(path):
        if any(_linked(Path(directory) / n) for n in [*subdirs, *files]):
            raise _RequestError("工程内的文件链接不可用于解析或复制", 403)
    indices = [p for p in path.glob("*.eprj3") if p.is_file()]
    if not indices:
        raise _RequestError("工程目录内缺少 .eprj3 索引", 404)
    if len(indices) != 1:
        raise _RequestError("底层解析器需要每个工程目录仅含一个 .eprj3 索引")
    return indices[0]


def _external_registry(projects):
    registry = {}
    for entry in projects:
        path = Path(entry).expanduser().absolute()
        index = _project_index(path)
        slug = re.sub(r"[^\w-]+", "-", path.name).strip("-") or "board"
        key = hashlib.sha256(os.fsencode(os.path.normcase(path))).hexdigest()[:12]
        registry[f"external/{slug}-{key}/{index.name}"] = index
    return registry


def _project(root, name, external=None):
    name = _string(name, "工程路径")
    if external and name in external:
        index = external[name]
        if _project_index(index.parent) != index:
            raise _RequestError("已授权的工程索引已变更，请重新授权", 403)
        return index.parent
    path = _safe_path(root, "cases", name)
    if path.suffix.lower() == ".eprj3":
        path = _file(root, "cases", name, {".eprj3"}).parent
    if path == root / "cases":
        raise _RequestError("请选择 cases/ 中的 .eprj3 工程", 404)
    return _project_index(path).parent


def _upload_path(root, filename):
    if not filename or "/" in filename or "\\" in filename:
        raise _RequestError("上传目录仅接受单个 PDF 文件名", 403)
    return _safe_path(root, _UPLOADS, f"{_UPLOADS}/{filename}")


def _guard_source_directories(destination, external):
    if any(destination.is_relative_to(index.parent) for index in external.values()):
        raise _RequestError("工作台输出目录必须位于已授权的原工程之外，请核对 --repo-root", 403)


def _pdf_file(root, name):
    name = _string(name, "PDF 路径").replace("\\", "/")
    for prefix in (_UPLOADS + "/", "uploads/"):
        if name.startswith(prefix):
            path = _upload_path(root, name[len(prefix):])
            return _file(root, _UPLOADS, path.relative_to(root).as_posix(), {".pdf"})
    return _file(root, "datasheets", name, {".pdf"})


def _save_upload(root, filename, data, external):
    filename = _string(filename, "PDF 文件名")
    if (PureWindowsPath(filename).anchor or "/" in filename or "\\" in filename or ":" in filename
            or filename.startswith(".") or PureWindowsPath(filename).is_reserved()):
        raise _RequestError("非法 PDF 文件路径", 403)
    if not filename.lower().endswith(".pdf") or not data.startswith(b"%PDF-"):
        raise _RequestError("需要 .pdf 文件名及有效的 %PDF- 文件头")
    stem = re.sub(r'[^\w.() -]', "_", filename[:-4]).strip(" .")[:100]
    if not stem:
        raise _RequestError("请提供有效的 PDF 文件名")
    dest = _upload_path(root, stem + ".pdf")
    _guard_source_directories(dest, external)
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Publish a complete file atomically. A second upload must keep the first citation stable.
    stream = tempfile.NamedTemporaryFile(dir=dest.parent, suffix=".tmp", delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(data)
        index = 1
        while True:
            try:
                if os.name == "nt":
                    tmp.rename(dest)  # Windows rename refuses to overwrite an existing name.
                else:
                    os.link(tmp, dest)
                break
            except FileExistsError:
                index += 1
                dest = _upload_path(root, f"{stem}-{index}.pdf")
        return {"name": dest.name, "path": dest.relative_to(root).as_posix(), "url": f"/uploads/{quote(dest.name)}"}
    finally:
        tmp.unlink(missing_ok=True)


def _inventory(root, scope, suffixes, route=None):
    base = _safe_path(root, scope, scope)
    found = []
    for directory, subdirs, files in os.walk(base):
        folder = Path(directory)
        subdirs[:] = [] if scope == _UPLOADS else [name for name in subdirs if not _linked(folder / name)]
        for name in files:
            path = folder / name
            if path.suffix.lower() not in suffixes or _linked(path) or not path.is_file():
                continue
            relative = path.relative_to(root).as_posix()
            item = {"name": name, "path": relative}
            if route:
                item["url"] = f"/{route}/{quote(path.relative_to(base).as_posix())}"
            found.append(item)
    return sorted(found, key=lambda item: item["path"].casefold())


def _draft_conditions(root, body, external=None):
    project = _project(root, body.get("project"), external)
    category = body.get("category", "auto")
    if category not in ("auto", "ldo", "mosfet"):
        raise _RequestError("category 需要为 auto、ldo 或 mosfet")
    snapshot = load_board_snapshot(project, board_name=body.get("board", body.get("board_name")))
    refs = body.get("refdes", sorted(r for r in snapshot.components if r.upper().startswith(("U", "Q"))))
    if not isinstance(refs, list) or not all(isinstance(r, str) and r.strip() in snapshot.components for r in refs):
        raise _RequestError("refdes 需要为板上位号列表")
    refs = [r.strip() for r in refs]
    if len(set(refs)) != len(refs):
        raise _RequestError("refdes 含重复位号")
    drafts = draft_conditions_from_snapshot(snapshot, refs, category)
    return {"drafts": drafts, "conditions": [d["condition"] for d in drafts]}


def _condition_rows(root, value):
    if isinstance(value, str):
        value = json.loads(_file(root, "cases", value, {".json"}).read_text(encoding="utf-8-sig"))
    if isinstance(value, dict):
        value = value.get("conditions")
    if not isinstance(value, list) or not value or not all(isinstance(row, dict) for row in value):
        raise _RequestError("conditions 需要含位号工况的非空数组或 cases/ 下的工况文件")
    return value


def _overview(root, check_cli, external=None):
    projects = _inventory(root, "cases", {".eprj3"})
    datasheets = _inventory(root, "datasheets", {".pdf"}, "datasheets")
    projects.extend({"name": index.name, "directory": index.parent.name, "path": token} for token, index in (external or {}).items())
    datasheets += _inventory(root, _UPLOADS, {".pdf"}, "uploads")
    indices = {Path(p["path"]).parent.as_posix(): p["path"] for p in projects}
    pdfs = {item["path"] for item in datasheets}
    presets = []
    for key, spec in _PRESETS.items():
        if spec["project"] not in indices or not {spec["orig_pdf"], spec["cand_pdf"]} <= pdfs:
            continue
        try:
            rows = _condition_rows(root, spec["conditions"])
        except (OSError, ValueError):
            continue
        presets.append({**spec, "id": key, "project": indices[spec["project"]],
                        "conditions_path": spec["conditions"], "conditions": rows})
    cli = None
    if check_cli:
        try:
            cli = LcedaCliBridge().doctor()
        except (LcedaCliError, OSError, TimeoutExpired) as exc:
            cli = {"ok": False, "error": str(exc)}
    return {"projects": projects, "datasheets": datasheets, "presets": presets,
            "generic_presets": _generic_presets(),
            "pricing_available": (root / "cases/pricing/sample_lcsc_quotes.json").is_file(),
            "reports": _inventory(root, "reports/showcase", {".html", ".htm"}, "showcase"),
            "assets": _inventory(root, "docs/assets", _IMAGES, "assets"), "cli": cli}


def _category(value):
    category = _string(value, "category").lower()
    if category not in ("ldo", "mosfet"):
        raise _RequestError("category 可选 ldo 或 mosfet")
    return category


@lru_cache(maxsize=32)
def _read_pdf(category, path, part, version):
    """The file timestamp and size invalidate extracted sheets after a local edit."""
    extractor = extract_datasheet if category == "ldo" else extract_mosfet_datasheet
    return extractor(path, part)


def _sheet(root, category, pdf, part):
    path = _pdf_file(root, pdf)
    part = _string(part, "完整料号")
    info = path.stat()
    with _PDF_LOCK:
        return _read_pdf(category, path, part.upper(), (info.st_mtime_ns, info.st_size))


def _extract(root, body):
    category = _category(body.get("category", "ldo"))
    sheet = _sheet(root, category, body.get("pdf", body.get("pdf_path")), body.get("part_number"))
    data = sheet.model_dump(mode="json")
    if category == "ldo":
        for key, field, unit in (("rtheta_ja", "rtheta_ja_c_per_w", "°C/W"), ("tj_max", "tj_max_c", "°C")):
            param = sheet.params.get(key)
            value = None
            if param is not None and key not in sheet.missing_fields:
                bound = param.max_value if param.max_value is not None else param.value
                value = quantity_in(bound, param.unit, unit)
            data[field] = value
    return data


def _arguments(body):
    preset = {}
    if "preset" in body:
        key = _string(body["preset"], "preset")
        if key not in _PRESETS:
            raise _RequestError("没有该预设场景")
        preset = _PRESETS[key]
    # The compact field names match the repository CLI.
    aliases = {"original_pdf": "orig_pdf", "candidate_pdf": "cand_pdf",
               "original_part": "orig_part", "candidate_part": "cand_part",
               "conditions_path": "conditions", "conditions_file": "conditions"}
    args = {**preset, **body}
    for alias, key in aliases.items():
        if key not in body and alias in body:
            args[key] = body[alias]
    if not isinstance(args.get("require_thermal_check", False), bool):
        raise _RequestError("require_thermal_check 必须是 JSON 布尔值")
    return args


def _pricing_catalog(root, args):
    mode = args.get("pricing_mode", "none")
    if not mode or mode == "none":
        return None
    if mode == "snapshot":
        sample = _file(root, "cases", "cases/pricing/sample_lcsc_quotes.json", {".json"})
        return load_pricing_catalog(sample)
    if mode == "custom":
        payload = args.get("pricing_payload")
        if payload is None:
            raise _RequestError("pricing_mode=custom 需要提供 pricing_payload (JSON 或 CSV 文本)")
        return parse_pricing_payload(payload)
    raise _RequestError("pricing_mode 可选 none、snapshot 或 custom")


def _signoff(root, args, for_eco=False, external=None):
    category = _category(args.get("category", "ldo"))
    conditions = validate_conditions(category, _condition_rows(root, args.get("conditions")))
    refs = [c.refdes for c in conditions]
    snapshot = None
    contexts = {}
    if for_eco or args.get("project") is not None:
        project = _project(root, args.get("project"), external)
        snapshot = load_board_snapshot(project, board_name=args.get("board", args.get("board_name")))
        for ref in refs:
            if ref not in snapshot.components:
                raise _RequestError(f"工程中没有位号 {ref}")
            contexts[ref] = locate_refdes_context(snapshot, ref)
    original = _sheet(root, category, args.get("orig_pdf"), args.get("orig_part"))
    candidate = _sheet(root, category, args.get("cand_pdf"), args.get("cand_part"))
    overrides = normalize_manual_overrides(args.get("manual_overrides", []))
    args["manual_overrides"] = overrides
    if category == "ldo":
        base_results = evaluate_multi_refdes(original, candidate, conditions, contexts,
                                             require_thermal_check=args.get("require_thermal_check", False))
    else:
        base_results = evaluate_multi_mosfet(original, candidate, conditions, contexts)
    if overrides:
        orig_u, cand_u, audit = apply_manual_overrides(original, candidate, category, overrides)
        if category == "ldo":
            results = evaluate_multi_refdes(orig_u, cand_u, conditions, contexts,
                                            require_thermal_check=args.get("require_thermal_check", False))
        else:
            results = evaluate_multi_mosfet(orig_u, cand_u, conditions, contexts)
        assert_manual_overrides_did_not_clear_reject(base_results, results)
        for result in results:
            result.warnings.extend(audit)
        original, candidate = orig_u, cand_u
    else:
        results = base_results
    if snapshot is not None:
        apply_board_provenance_gate(snapshot, results)
    if for_eco and any(r.status == SignOffStatus.PASS for r in results):
        for sheet in (original, candidate):
            if "part_number" in sheet.missing_fields:
                raise _RequestError(f"原厂 PDF 缺少 {sheet.part_number} 的料号证据，无法执行 ECO")
    return snapshot, results, conditions


def _pdf_search(root, body):
    pdf = _pdf_file(root, body.get("pdf", body.get("pdf_path")))
    terms = body.get("query_terms")
    if terms is not None:
        if isinstance(terms, str):
            terms = [t.strip() for t in re.split(r"[,，\s]+", terms) if t.strip()]
        elif not isinstance(terms, list) or not all(isinstance(t, str) for t in terms):
            raise _RequestError("query_terms 需要字符串列表或空格分隔关键词")
    max_pages = body.get("max_pages", 5)
    if type(max_pages) is not int or not 1 <= max_pages <= 15:
        raise _RequestError("max_pages 需要 1~15 的整数")
    with _PDF_LOCK:
        res = search_pdf_evidence(pdf, query_terms=terms or None, max_pages=max_pages)
    if res.get("ok"):
        res["pdf_path"] = pdf.relative_to(root).as_posix()
    return res


def _generic_signoff(root, body, external=None):
    presets = {p["id"]: p for p in _generic_presets()}
    base = presets[body["preset"]] if "preset" in body and body["preset"] in presets else {}
    if "preset" in body and body["preset"] not in presets:
        raise _RequestError("未找到该通用 IC 预设")
    orig_raw = body.get("original_sheet", base.get("original_sheet"))
    cand_raw = body.get("candidate_sheet", base.get("candidate_sheet"))
    cond_raw = body.get("conditions", body.get("condition", base.get("condition")))
    if not isinstance(orig_raw, dict) or not isinstance(cand_raw, dict) or cond_raw is None:
        raise _RequestError("请提供 original_sheet、candidate_sheet 与 condition(s)")
    original = DeviceSpecSheet.model_validate(orig_raw)
    candidate = DeviceSpecSheet.model_validate(cand_raw)
    cond_list = cond_raw if isinstance(cond_raw, list) else [cond_raw]
    conditions = validate_generic_conditions(cond_list)
    supplied = "original_sheet" in body or "candidate_sheet" in body
    origin = "user_json" if supplied else base["evidence_origin"]
    rejected = {}
    for key, sheet in (("orig_pdf", original), ("cand_pdf", candidate)):
        if body.get(key) is None:
            continue
        path = _pdf_file(root, body[key])
        with _PDF_LOCK:
            checked, rejected[key] = verify_grounded_spec_sheet(path, sheet)
        if key == "orig_pdf":
            original = checked
        else:
            candidate = checked
    if len(rejected) == 2:
        origin = "pdf_grounded"
    if any(s.part_number.startswith("DEMO-BUCK-") for s in (original, candidate)):
        origin = "synthetic_demo"
    snapshot = None
    contexts = {}
    if body.get("project") is not None:
        project = _project(root, body.get("project"), external)
        snapshot = load_board_snapshot(project, board_name=body.get("board", body.get("board_name")))
        for cond in conditions:
            if cond.refdes not in snapshot.components:
                raise _RequestError(f"工程中没有位号 {cond.refdes}")
            contexts[cond.refdes] = locate_refdes_context(snapshot, cond.refdes)
    results = [evaluate_generic_substitution(original, candidate, c, contexts.get(c.refdes)) for c in conditions]
    if snapshot is not None:
        apply_board_provenance_gate(snapshot, results)
    for result in results:
        result.evidence_origin = origin
    return {
        "evidence_origin": origin, "rejected_claims": rejected,
        "results": [r.model_dump(mode="json") for r in results],
        "manual_rework_guidance": build_manual_rework_guidance(results),
    }


def _compare(root, body, external=None):
    args = _arguments(body)
    category = _category(args.get("category", "ldo"))
    orig_part = _string(args.get("orig_part"), "原件完整料号")
    original = _pdf_file(root, args.get("orig_pdf"))
    rows = _condition_rows(root, args.get("conditions"))
    project_name = body.get("project", body.get("project_dir", args.get("project")))
    project = _project(root, project_name, external) if project_name is not None else None
    directory = _safe_path(root, "datasheets", args.get("datasheets_dir", "datasheets"))
    pricing_catalog = _pricing_catalog(root, args)
    entries = args.get("candidates")
    use_catalog = entries is None
    if use_catalog:
        entries = [((directory / name).relative_to(root).as_posix(), part, lcsc)
                   for name, part, lcsc in default_candidate_catalog(category, orig_part)]
        if ("cand_pdf" in body or "candidate_pdf" in body) and args.get("cand_pdf") and args.get("cand_part"):
            selected = _pdf_file(root, args["cand_pdf"])
            part = _string(args["cand_part"], "候选料号")
            entries = [e for e in entries if e[1].casefold() != part.casefold()]
            entries.append((selected.relative_to(root).as_posix(), part, _LIBRARY_IDS.get(part.upper())))
    if not isinstance(entries, list):
        raise _RequestError("candidates 需要候选 PDF 与料号数组")
    candidates = []
    for entry in entries:
        pdf, part, lcsc = candidate_entry(entry)
        try:
            path = _pdf_file(root, pdf)
        except _RequestError as exc:
            if use_catalog and exc.status == 404:
                continue
            raise
        candidates.append((path, part, lcsc))
    with _PDF_LOCK:
        report = compare_candidates(category, original, orig_part, rows, candidates=candidates,
                                    project_dir=project, board_name=args.get("board", args.get("board_name")),
                                    require_thermal_check=args.get("require_thermal_check", False),
                                    manual_overrides=args.get("manual_overrides"),
                                    pricing_catalog=pricing_catalog)
    report.setdefault("unapplied_manual_overrides", [])
    report.setdefault("applied_manual_overrides", [])
    report["orig_pdf"] = original.relative_to(root).as_posix()
    if project:
        report["project_dir"] = project_name if project_name in (external or {}) else project.relative_to(root).as_posix()
    for row in report["ranking"]:
        row["pdf_path"] = Path(row["pdf_path"]).relative_to(root).as_posix()
    return report


def _branch_solve(root, body, external=None):
    args = _arguments(body)
    if _category(args.get("category", "ldo")) != "ldo":
        raise _RequestError("电源支路外围联动求解当前面向固定输出 LDO 支路")
    project_name = body.get("project", body.get("project_dir", args.get("project")))
    if not project_name:
        raise _RequestError("branch-solve 必须指定 project 以解析真实电源支路拓扑")
    project = _project(root, project_name, external)
    snapshot = load_board_snapshot(project, board_name=args.get("board", args.get("board_name")))
    orig_pdf = _pdf_file(root, args.get("orig_pdf"))
    cand_pdf = _pdf_file(root, args.get("cand_pdf"))
    orig_part = _string(args.get("orig_part"), "原件完整料号")
    cand_part = _string(args.get("cand_part"), "候选完整料号")
    conditions = validate_conditions("ldo", _condition_rows(root, args.get("conditions")))
    req_thermal = bool(args.get("require_thermal_check", False))
    cand_lcsc = args.get("candidate_lcsc")

    with _PDF_LOCK:
        orig_sheet = extract_datasheet(orig_pdf, orig_part)
        cand_sheet = extract_datasheet(cand_pdf, cand_part)

    contexts = {}
    for cond in conditions:
        if cond.refdes not in snapshot.components:
            raise _RequestError(f"工程中没有位号 {cond.refdes}", 404)
        contexts[cond.refdes] = locate_refdes_context(snapshot, cond.refdes)

    overrides = args.get("manual_overrides") or []
    audit_warnings = []
    if overrides:
        base_res = evaluate_multi_refdes(orig_sheet, cand_sheet, conditions, contexts=contexts, require_thermal_check=req_thermal)
        orig_sheet, cand_sheet, audit_warnings = apply_manual_overrides(orig_sheet, cand_sheet, "ldo", overrides)
        upd_res = evaluate_multi_refdes(orig_sheet, cand_sheet, conditions, contexts=contexts, require_thermal_check=req_thermal)
        assert_manual_overrides_did_not_clear_reject(base_res, upd_res)

    solutions = []
    for cond in conditions:
        sol = solve_ldo_branch_substitution(
            orig_sheet,
            cand_sheet,
            cond,
            snapshot=snapshot,
            candidate_lcsc=cand_lcsc,
            require_thermal_check=req_thermal,
        )
        if audit_warnings:
            sol["warnings"] = [*sol.get("warnings", []), *audit_warnings]
        solutions.append(sol)
    return {
        "ok": True,
        "project_name": snapshot.project_name,
        "board_name": snapshot.board_name,
        "original_part": orig_sheet.part_number,
        "candidate_part": cand_sheet.part_number,
        "solutions": solutions,
    }


def _kit_optimize(root, body, external=None):
    target_qty = body.get("target_qty", 100)
    if type(target_qty) is not int or target_qty < 0 or target_qty > 1_000_000:
        raise _RequestError("target_qty 需要 0~1000000 的整数")
    max_variants = body.get("max_bom_variants", 2)
    if type(max_variants) is not int or not 1 <= max_variants <= 4:
        raise _RequestError("max_bom_variants 需要 1~4 的整数")
    attr_pct = float(body.get("default_attrition_pct", 0.0) or 0.0)
    feeder_loss = int(body.get("default_feeder_loss_qty", 0) or 0)
    if "acknowledge_baseline_risks" in body and type(body["acknowledge_baseline_risks"]) is not bool:
        raise _RequestError("acknowledge_baseline_risks 必须为 JSON 布尔值（true/false）")
    ack_br = bool(body.get("acknowledge_baseline_risks", False))

    if isinstance(body.get("placements"), list) and isinstance(body.get("inventory"), dict):
        return optimize_single_board_kitting(
            body["placements"],
            body["inventory"],
            target_qty=target_qty,
            max_bom_variants=max_variants,
            board_name=str(body.get("board_name") or "CustomBoard"),
            default_attrition_pct=attr_pct,
            default_feeder_loss_qty=feeder_loss,
            acknowledge_baseline_risks=ack_br,
        )

    cmp_report = _compare(root, body, external=external)
    args = _arguments(body)
    category = _category(args.get("category", "ldo"))
    rows = _condition_rows(root, args.get("conditions"))
    br_map = {}
    prov_blocked = set()
    project_name = body.get("project", body.get("project_dir", args.get("project")))
    snap = load_board_snapshot(_project(root, project_name, external), board_name=args.get("board", args.get("board_name"))) if project_name else None
    orig_pdf = _pdf_file(root, args.get("orig_pdf"))
    orig_part = _string(args.get("orig_part"), "原件完整料号")
    orig_ovs = [o for o in (args.get("manual_overrides") or []) if o.get("target") == "original"]
    if category == "ldo":
        with _PDF_LOCK:
            orig_sheet = extract_datasheet(orig_pdf, orig_part)
        orig_eval = orig_sheet
        if orig_ovs:
            orig_eval, _, _ = apply_manual_overrides(orig_sheet, orig_sheet, "ldo", orig_ovs)
        for row in rows:
            cond_obj = OperatingCondition(**row)
            ref_s = cond_obj.refdes.strip()
            if snap is not None and ref_s not in snap.components:
                br_map[ref_s] = (True, [f"位号 {ref_s} 未出现在板上"])
                prov_blocked.add(ref_s)
                continue
            ctx = locate_refdes_context(snap, ref_s) if (snap and ref_s in snap.components) else None
            env = analyze_ldo_envelope(orig_eval, orig_eval, cond_obj, ctx, require_thermal_check=bool(args.get("require_thermal_check", False)))
            ob = env.get("original_baseline") or {}
            if ldo_baseline_blocks_original(ob):
                prov_blocked.add(ref_s)
            if ob.get("has_baseline_risk"):
                br_map[ref_s] = (True, list(ob.get("baseline_risk_notes") or []))
    elif category == "mosfet":
        with _PDF_LOCK:
            orig_sheet = extract_mosfet_datasheet(orig_pdf, orig_part)
        orig_eval = orig_sheet
        if orig_ovs:
            orig_eval, _, _ = apply_manual_overrides(orig_sheet, orig_sheet, "mosfet", orig_ovs)
        for row in rows:
            cond_obj = MosfetOperatingCondition(**row)
            ref_s = cond_obj.refdes.strip()
            if snap is not None and ref_s not in snap.components:
                br_map[ref_s] = (True, [f"位号 {ref_s} 未出现在板上"])
                prov_blocked.add(ref_s)
                continue
            ctx = locate_refdes_context(snap, ref_s) if (snap and ref_s in snap.components) else None
            self_res = evaluate_multi_mosfet(
                orig_eval, orig_eval, [cond_obj], {ref_s: ctx} if ctx else None,
            )[0]
            if snap is not None:
                apply_board_provenance_gate(snap, [self_res])
            if any(ck.check_id == "board_provenance" and ck.status == SignOffStatus.REJECT for ck in self_res.checks):
                prov_blocked.add(ref_s)
            if self_res.status != SignOffStatus.PASS:
                notes = [
                    f"原件 {orig_eval.part_number} 自检 {ck.check_id} ({ck.status.value}): {ck.reason}"
                    for ck in self_res.checks
                    if ck.status != SignOffStatus.PASS
                ]
                br_map[ref_s] = (True, notes or [self_res.summary])

    placements = build_kitting_placements_from_compare_report(
        cmp_report,
        baseline_risk_by_refdes=br_map,
        provenance_blocked_refdes=prov_blocked,
    )
    pricing_mode_raw = str(body.get("pricing_mode", args.get("pricing_mode", "")) or "").strip().lower()
    explicit_no_pricing = pricing_mode_raw == "none" or ("pricing" in body and body["pricing"] is None)
    pricing_catalog = None if explicit_no_pricing else _pricing_catalog(root, args)
    if pricing_catalog is None and not explicit_no_pricing and not isinstance(body.get("inventory"), dict):
        default_pricing = root / "cases" / "pricing" / "sample_lcsc_quotes.json"
        if default_pricing.is_file():
            pricing_catalog = load_pricing_catalog(default_pricing)
    raw_ov = body.get("stock_overrides") or {}
    if not isinstance(raw_ov, dict):
        raise _RequestError("stock_overrides 需要 {料号: 库存整数} 对象")
    stock_ov = {str(k).strip(): int(v) for k, v in raw_ov.items() if str(k).strip() and v is not None}
    if isinstance(body.get("inventory"), dict):
        inv = dict(body["inventory"])
    elif pricing_catalog is not None:
        inv = build_inventory_from_pricing_catalog(pricing_catalog, stock_overrides=stock_ov)
    elif stock_ov:
        inv = {p: {"part_number": p, "available_qty": q} for p, q in stock_ov.items()}
    else:
        raise _RequestError("请提供 pricing、inventory 或 stock_overrides 库存来源")

    result = optimize_single_board_kitting(
        placements,
        inv,
        target_qty=target_qty,
        max_bom_variants=max_variants,
        board_name=str(body.get("board_name") or args.get("board") or cmp_report.get("project_dir") or "Board1"),
        default_attrition_pct=attr_pct,
        default_feeder_loss_qty=feeder_loss,
        acknowledge_baseline_risks=ack_br,
    )
    result["compare_strategy_summary"] = cmp_report.get("strategy_summary")
    return result


def _question_prune(root, body, external=None):
    args = _arguments(body)
    project_name = body.get("project", body.get("project_dir", args.get("project")))
    if not project_name:
        raise _RequestError("question-prune 必须指定 project")
    project = _project(root, project_name, external)
    snapshot = load_board_snapshot(project, board_name=args.get("board", args.get("board_name")))
    refs = body.get("refdes_list", body.get("refdes"))
    if isinstance(refs, str):
        refs = [r.strip() for r in refs.split(",") if r.strip()]
    elif isinstance(refs, list):
        refs = [str(r).strip() for r in refs if str(r).strip()]
    if not isinstance(refs, list) or not refs:
        raise _RequestError("refdes_list 不能为空")
    for ref in refs:
        if ref not in snapshot.components:
            raise _RequestError(f"工程中没有位号 {ref}", 404)
    category = str(body.get("category", args.get("category", "auto")))
    drafts = draft_conditions_from_snapshot(snapshot, refs, category=category)
    ctxs = {ref: locate_refdes_context(snapshot, ref) for ref in refs}

    orig_sheet = cand_sheet = None
    if args.get("orig_pdf") and args.get("orig_part") and args.get("cand_pdf") and args.get("cand_part"):
        cat_eff = drafts[0]["category"] if drafts else "ldo"
        orig_pdf = _pdf_file(root, args["orig_pdf"])
        cand_pdf = _pdf_file(root, args["cand_pdf"])
        with _PDF_LOCK:
            if cat_eff == "mosfet":
                orig_sheet = extract_mosfet_datasheet(orig_pdf, _string(args["orig_part"], "原件料号"))
                cand_sheet = extract_mosfet_datasheet(cand_pdf, _string(args["cand_part"], "候选料号"))
            else:
                orig_sheet = extract_datasheet(orig_pdf, _string(args["orig_part"], "原件料号"))
                cand_sheet = extract_datasheet(cand_pdf, _string(args["cand_part"], "候选料号"))

    known = body.get("known_conditions") if isinstance(body.get("known_conditions"), dict) else None
    report = prune_and_rank_follow_up_questions(
        drafts,
        original_sheet=orig_sheet,
        candidate_sheet=cand_sheet,
        known_conditions=known,
        contexts_by_refdes=ctxs,
        require_thermal_check=bool(args.get("require_thermal_check", False)),
    )
    return {
        "ok": True,
        "board_name": snapshot.board_name,
        "drafts": drafts,
        "effective_conditions": [row.get("effective_condition") for row in report.get("per_refdes", [])],
        **report,
    }


def _assertions(report):
    diffs = report.diffs
    checks = [
        ("precheck_clean", "原理图与 PCB 同步预检", report.precheck_clean or "pending_sync_drifts" in diffs),
        ("bom_verified", "目标 BOM 替换与拆分", "bom_ok" in diffs),
        ("pad_net_verified", "全部焊盘网络等价", "pad_net_ok" in diffs),
        ("zero_collateral_drift", "非目标布局与布线零旁改", "collateral_drifts" in diffs),
        ("drc_no_regression", "保存重开 DRC 与飞线零回归", "reopen_native_audit" in diffs),
        ("format_validate_ok", "原理图与 PCB 格式校验", "format_validate" in diffs),
        ("original_digest_unchanged", "原工程 SHA-256 字节指纹一致", "original_digest_unchanged" in diffs),
    ]
    rows = []
    for key, label, measured in checks:
        value = diffs.get(key) if key == "original_digest_unchanged" else getattr(report, key)
        status = ("PASS" if value else "FAIL") if measured else "PENDING"
        rows.append({"key": key, "label": label, "status": status})
    return rows


def _bom_context(snapshot, results, code):
    digest = hashlib.sha256(snapshot.model_dump_json().encode())
    digest.update(json.dumps(code).encode())
    for result in results:
        # The warning repeats the attestation including its default display timestamp.
        # Keep reviewer, note, page, values and all identity/decision data in the receipt.
        record = result.model_dump(mode="json", exclude={"warnings"})
        for check in record["checks"]:
            for ev in [*check["evidence"], check.get("selected_rds_on_tier")]:
                if ev and ev.get("table_or_clause") == "[MANUAL_OVERRIDE]":
                    ev.pop("verified_at", None)
        digest.update(json.dumps(record, sort_keys=True, ensure_ascii=False).encode())
    return digest.digest()


def _eco(server, body):
    root = server.root
    dry = body.get("dry_run", True)
    if type(dry) is not bool:
        raise _RequestError("dry_run 必须是 JSON 布尔值")
    if not dry and body.get("confirmed") is not True:
        raise _RequestError("沙箱写盘需要显式勾选确认", confirmation_required=True)
    args = _arguments(body)
    sandbox = _safe_path(root, "reports/workbench", args.get("sandbox_root", "reports/workbench"))
    _guard_source_directories(sandbox, server.external_projects)
    if sandbox.is_relative_to(root / _UPLOADS):
        raise _RequestError("上传目录不可作为 ECO 沙箱", 403)
    with server.eco_lock:
        snapshot, results, _ = _signoff(root, args, for_eco=True, external=server.external_projects)
        if sandbox.is_relative_to(snapshot.project_dir):
            raise _RequestError("ECO 沙箱必须位于原工程之外", 403)
        for result in results:
            prov_fail = next((c for c in result.checks if c.check_id == "board_provenance" and c.status == SignOffStatus.REJECT), None)
            if prov_fail is not None:
                raise _RequestError(prov_fail.reason)
        replace = [r.refdes for r in results if r.status == SignOffStatus.PASS]
        preserve = [r.refdes for r in results if r.status != SignOffStatus.PASS]
        for result in results:
            if result.refdes in replace:
                component = snapshot.components[result.refdes]
                placed = component.manufacturer_part or component.device_name
                if placed.strip().upper() != result.original_part.upper():
                    raise _RequestError(f"{result.refdes} 的板上料号 {placed} 与原件手册 {result.original_part} 不符")
        candidate = results[0].candidate_part
        supplied = args.get("candidate_lcsc", args.get("candidate_lcsc_or_name"))
        library_id = resolve_candidate_lcsc(candidate, supplied)
        target = supplied.strip() if supplied else library_id or candidate
        report = execute_transactional_eco(
            original_project_dir=snapshot.project_dir, signoff_results=results,
            candidate_lcsc_or_name=target, sandbox_root=sandbox, dry_run=dry, require_bound_snapshot=True,
            board_name=args.get("board", args.get("board_name")),
        )
        receipt = secrets.token_urlsafe(18)
        server.eco_reports[receipt] = (_bom_context(snapshot, results, library_id), report)
        if len(server.eco_reports) > 8:
            del server.eco_reports[next(iter(server.eco_reports))]
    planned = {part: [r for r in refs if r not in replace] for part, refs in snapshot.bom_groups.items()}
    if replace:
        key = f"{candidate} ({library_id})" if library_id else candidate
        planned.setdefault(key, []).extend(replace)
    assertions = _assertions(report)
    if dry:
        # The generic executed-ECO renderer labels every unexecuted assertion FAIL/SKIP.
        # Render only measured results in the preview and preserve the real sign-off report.
        title = "Dry-Run 沙箱预检"
        rows = "".join(f"<tr><td>{a['label']}</td><td>{a['status']}</td></tr>" for a in assertions)
        notes = "".join(f"<li>{html.escape(m)}</li>" for m in [*report.errors, *report.warnings])
        summary = (f'<section class="card"><h2>{title}</h2>'
                   f'<p>计划替换 {html.escape(", ".join(replace)) or "无"} · '
                   f'保留 {html.escape(", ".join(preserve)) or "无"}</p>'
                   f'<table><tr><th>硬断言</th><th>实测状态</th></tr>{rows}</table><ul>{notes}</ul></section>')
        document = render_audit_html(results, title=title).replace("</header>", "</header>" + summary, 1)
    else:
        document = render_audit_html(results, eco_report=report)
    return {"dry_run": dry, "applied_manual_overrides": args["manual_overrides"], "eco_receipt": receipt, "report": report.model_dump(mode="json"), "html": document,
            "plan": {"replace": replace, "preserve": preserve}, "assertions": assertions,
            "bom_before": report.diffs.get("bom_before", snapshot.bom_groups),
            "bom_planned": {p: sorted(refs) for p, refs in planned.items() if refs},
            "bom_after": report.diffs.get("bom_after")}


class _Handler(BaseHTTPRequestHandler):
    server_version = "SpecGuard-EDA"
    timeout = 30

    def _headers(self, status, mime, size, policy=None, disposition=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if policy:
            self.send_header("Content-Security-Policy", policy)
        if disposition:
            self.send_header("Content-Disposition", disposition)
        self.end_headers()

    def _json(self, payload, status=200):
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        self._headers(status, "application/json; charset=utf-8", len(data))
        self.wfile.write(data)

    def _static(self, route, name):
        scope, suffixes = _STATIC[route]
        if route == "uploads":
            _upload_path(self.server.root, name)
        path = _file(self.server.root, scope, f"{scope}/{name}", suffixes)
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if mime.startswith("text/"):
            mime += "; charset=utf-8"
        policy = None
        disposition = "inline" if route == "uploads" else None
        if route == "uploads":
            policy = "default-src 'none'; object-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
        elif route != "datasheets" and path.suffix.lower() != ".pdf":
            policy = ("sandbox; default-src 'none'; style-src 'self' 'unsafe-inline'; "
                      "img-src 'self' data:; frame-ancestors 'self'; base-uri 'none'")
        size = path.stat().st_size
        if size <= 16 * 1024 * 1024:
            data = path.read_bytes()
            self._headers(200, mime, len(data), policy, disposition)
            self.wfile.write(data)
        else:
            with path.open("rb") as stream:
                self._headers(200, mime, size, policy, disposition)
                shutil.copyfileobj(stream, self.wfile)

    def _get(self, path, params):
        root = self.server.root
        if path == "/":
            data = _PAGE.encode()
            self._headers(200, "text/html; charset=utf-8", len(data),
                          "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                          "img-src 'self' data:; frame-src 'self' about:; object-src 'none'; "
                          "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
            self.wfile.write(data)
        elif path == "/api/overview":
            self._json(_overview(root, params.get("check_cli") == ["1"], self.server.external_projects))
        elif path == "/api/inspect":
            self._inspect({"project": params.get("project", [None])[0],
                           "board": params.get("board", params.get("board_name", [None]))[0],
                           "refdes": ",".join(params.get("refdes", []))})
        else:
            route, _, name = path[1:].partition("/")
            if route not in _STATIC or not name:
                raise _RequestError("未找到该资源", 404)
            self._static(route, name)

    def _inspect(self, body):
        token = body.get("project")
        project = _project(self.server.root, token, self.server.external_projects)
        snapshot = load_board_snapshot(project, board_name=body.get("board", body.get("board_name")))
        refs = body.get("refdes", [])
        if isinstance(refs, str):
            refs = [r.strip() for r in refs.split(",") if r.strip()]
        if not isinstance(refs, list) or not all(isinstance(r, str) for r in refs):
            raise _RequestError("refdes 需要位号列表")
        contexts = {}
        for raw_ref in refs:
            ref = raw_ref.strip()
            if ref not in snapshot.components:
                raise _RequestError(f"工程中没有位号 {ref}", 404)
            contexts[ref] = locate_refdes_context(snapshot, ref).model_dump(mode="json")
        data = snapshot.model_dump(mode="json")
        if token in self.server.external_projects:
            data["project_dir"] = token
        self._json({"snapshot": data, "contexts": contexts, "risk_radar": scan_board_substitution_risks(snapshot)})

    def _post(self, path, params):
        root = self.server.root
        external = self.server.external_projects
        upload = path == "/api/upload-pdf"
        if not upload and path not in ("/api/extract", "/api/signoff", "/api/eco", "/api/compare",
                                       "/api/inspect", "/api/export-bom-csv", "/api/draft-conditions",
                                       "/api/pdf-search", "/api/generic-signoff",
                                       "/api/branch-solve", "/api/kit-optimize", "/api/question-prune"):
            raise _RequestError("未找到该接口", 404)
        raw_pdf = upload and self.headers.get_content_type() == "application/pdf"
        if not raw_pdf and self.headers.get_content_type() != "application/json":
            raise _RequestError("请求需要 application/json", 415)
        length = int(self.headers.get("Content-Length", 0))
        if not 0 < length <= (_MAX_UPLOAD if upload else _MAX_BODY):
            raise _RequestError("请求正文为空或过大", 413)
        self._body_consumed = True
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise _RequestError("请求正文不完整")
        if raw_pdf:
            filename = params.get("filename", [self.headers.get("X-Filename") or self.headers.get_filename() or "datasheet.pdf"])[0]
            self._json(_save_upload(root, filename, raw, external))
            return
        body = json.loads(raw.decode("utf-8"))
        if not isinstance(body, dict):
            raise _RequestError("请求正文需要 JSON 对象")
        if upload:
            encoded = _string(body.get("content_base64"), "content_base64")
            try:
                data = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error) as exc:
                raise _RequestError("content_base64 编码无效") from exc
            self._json(_save_upload(root, body.get("filename"), data, external))
        elif path == "/api/inspect":
            self._inspect(body)
        elif path == "/api/extract":
            self._json(_extract(root, body))
        elif path == "/api/draft-conditions":
            self._json(_draft_conditions(root, body, external))
        elif path == "/api/compare":
            self._json(_compare(root, body, external))
        elif path == "/api/pdf-search":
            self._json(_pdf_search(root, body))
        elif path == "/api/generic-signoff":
            self._json(_generic_signoff(root, body, external))
        elif path == "/api/branch-solve":
            self._json(_branch_solve(root, body, external))
        elif path == "/api/kit-optimize":
            self._json(_kit_optimize(root, body, external))
        elif path == "/api/question-prune":
            self._json(_question_prune(root, body, external))
        elif path == "/api/signoff":
            args = _arguments(body)
            _, results, conditions = _signoff(root, args, external=external)
            self._json({"results": [r.model_dump(mode="json") for r in results],
                        "applied_manual_overrides": args["manual_overrides"],
                        "conditions": [c.model_dump(mode="json") for c in conditions],
                        "manual_rework_guidance": build_manual_rework_guidance(results)})
        elif path == "/api/export-bom-csv":
            args = _arguments(body)
            snapshot, results, _ = _signoff(root, args, for_eco=True, external=external)
            pricing_catalog = _pricing_catalog(root, args)
            code = resolve_candidate_lcsc(results[0].candidate_part, args.get("candidate_lcsc", args.get("candidate_lcsc_or_name")))
            report = None
            if "eco_receipt" in args:
                receipt = _string(args["eco_receipt"], "ECO 事务编号")
                with self.server.eco_lock:
                    previous = self.server.eco_reports.get(receipt)
                if not previous or previous[0] != _bom_context(snapshot, results, code):
                    raise _RequestError("工程、签核或目标编号已变化，或事务已过期，请重新预检", 409)
                report = previous[1]
            data = render_lcsc_bom_csv(snapshot, results, code, eco_report=report, pricing_catalog=pricing_catalog).encode("utf-8")
            self._headers(200, "text/csv; charset=utf-8", len(data), disposition='attachment; filename="lcsc-bom.csv"')
            self.wfile.write(data)
        else:
            self._json(_eco(self.server, body))

    def _drain_rejected_body(self):
        if self.command != "POST" or getattr(self, "_body_consumed", False):
            return
        try:
            # Deliver the error even to clients that finish sending before reading it.
            # Closing a Windows socket with unread input can discard the response.
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_WR)
            remaining = int(self.headers.get("Content-Length", 0))
            deadline = time.monotonic() + 2
            while remaining > 0 and (timeout := deadline - time.monotonic()) > 0:
                self.connection.settimeout(timeout)
                chunk = self.rfile.read1(min(remaining, 64 * 1024))
                if not chunk:
                    break
                remaining -= len(chunk)
        except (OSError, ValueError):
            pass

    def _dispatch(self):
        self._body_consumed = False
        try:
            # Local browser access, including writes, is bound to this server's origin.
            host = self.headers.get("Host", "").lower()
            local = _authority(self.connection.getsockname()[0], self.server.server_port)
            if host not in self.server.authorities and host != local:
                raise _RequestError("请求主机与工作台地址不符", 403)
            url = urlsplit(self.path)
            path = unquote(url.path, errors="strict")
            params = parse_qs(url.query, keep_blank_values=True, max_num_fields=64)
            if self.command == "POST" or (path == "/api/overview" and params.get("check_cli") == ["1"]):
                origin = self.headers.get("Origin")
                expected = host.removesuffix(":80") if self.server.server_port == 80 else host
                if (origin and origin.lower() != f"http://{expected}") or self.headers.get("Sec-Fetch-Site") == "cross-site":
                    raise _RequestError("请从本工作台提交请求", 403)
            if self.command == "GET":
                self._get(path, params)
            else:
                self._post(path, params)
        except _RequestError as exc:
            self._json({"error": str(exc), **exc.extra}, exc.status)
            self._drain_rejected_body()
        except ValueError as exc:
            self._json({"error": str(exc)}, 400)
            self._drain_rejected_body()
        except FileDataError:
            self._json({"error": "无法读取此 PDF，请核对手册文件是否完整"}, 400)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception:
            logging.exception("Workbench request failed")
            self._json({"error": "本地引擎执行失败，详情见工作台终端"}, 500)

    do_GET = do_POST = _dispatch


def _authority(host, port):
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


class _WorkbenchServer(ThreadingHTTPServer):
    # On shutdown, let an already confirmed transaction close its editor session.
    daemon_threads = False

    def __init__(self, root, host, port, extra_projects=()):
        self.root = root
        self.external_projects = _external_registry(extra_projects)
        self.eco_lock = threading.Lock()
        self.eco_reports = {}
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        super().__init__((host, port), _Handler)
        names = {host.lower(), self.server_address[0], "localhost", "127.0.0.1", "::1"}
        self.authorities = {_authority(name, self.server_port) for name in names}
        if self.server_port == 80:
            self.authorities.update(value.removesuffix(":80") for value in tuple(self.authorities))


def create_workbench_server(repo_root: str | Path, host: str = "127.0.0.1",
                            port: int = 8765, extra_projects=()) -> ThreadingHTTPServer:
    root = Path(repo_root).resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(root)
    return _WorkbenchServer(root, host, port, extra_projects)


def serve_workbench(repo_root: str | Path, host: str = "127.0.0.1", port: int = 8765,
                    open_browser: bool = False, extra_projects=()) -> None:
    options = {"extra_projects": extra_projects} if extra_projects else {}
    with create_workbench_server(repo_root, host, port, **options) as server:
        address = {"": "127.0.0.1", "0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
        url = f"http://{_authority(address, server.server_port)}/"
        print(f"SpecGuard-EDA  {url}  (Ctrl+C)", flush=True)
        if open_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


_PAGE = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light"><title>SpecGuard-EDA · 本地工程工作台</title>
<style>
:root{--ink:#132e36;--muted:#526970;--line:#d2deda;--paper:#f3f6f3;--card:#fff;--teal:#006b5c;--mint:#76efc4;
  --sans:Inter,"Segoe UI","Microsoft YaHei",system-ui,sans-serif;--mono:"IBM Plex Mono",Consolas,"Microsoft YaHei",monospace}
*{box-sizing:border-box}body{margin:0;background:var(--paper);color:var(--ink);font:15px/1.58 var(--sans)}
button,select,input{font:inherit;color:inherit}button,a,summary,input,select{touch-action:manipulation}button{cursor:pointer}
button:disabled,input:disabled{cursor:not-allowed;opacity:.52}a{color:var(--teal)}[hidden]{display:none!important}
:focus-visible{outline:3px solid #ef9a3d;outline-offset:3px}h1,h2,h3,p,figure{margin:0}
h1{font-size:clamp(29px,3.4vw,48px);line-height:1.15;letter-spacing:-.045em}h2{font-size:19px;letter-spacing:-.025em}h3{font-size:15px}
code,.mono,.count,.badge,.brand,.meta{font-family:var(--mono)}code{overflow-wrap:anywhere}
.wrap{width:min(1480px,calc(100% - clamp(32px,7vw,120px)));margin-inline:auto}
.mast{background:#102f33;color:#edf8f1;border-bottom:1px solid #325250}
.mast .wrap,.brand,.brand-group,.mast-meta,.row,.toolbar,.tabs,.section-head,.split,.legend,.actions,.compact{display:flex;align-items:center}
.mast .wrap{min-height:68px;justify-content:space-between;gap:16px}.brand-group{gap:18px}.brand{font-weight:700;font-size:21px;letter-spacing:-.065em;gap:11px;color:inherit;text-decoration:none}
.chip{position:relative;display:inline-grid;place-items:center;width:28px;height:28px;border:2px solid var(--mint);border-radius:4px;transform:rotate(-.01deg)}
.chip:before{content:"";width:11px;height:11px;border:1px solid var(--mint);box-shadow:0 0 0 2px #214942}
.chip:after{content:"";position:absolute;inset:-5px 4px;background:repeating-linear-gradient(90deg,var(--mint) 0 2px,transparent 2px 7px);mask:linear-gradient(#000 0 3px,transparent 3px calc(100% - 3px),#000 0)}
.brand-sub{font-size:13px;color:#bdd4cb;border-left:1px solid #52716a;padding-left:17px;letter-spacing:.08em}
.mast-meta{gap:18px;font-size:12px;color:#c8dbd3}.led:before{content:"";width:7px;height:7px;background:#86efac;display:inline-block;border-radius:50%;margin-right:8px}
.nav-wrap{background:white;border-bottom:1px solid var(--line)}.tabs{gap:clamp(18px,4vw,65px);overflow-x:auto;scrollbar-width:thin}
.tabs a{padding:15px 1px 12px;border-bottom:3px solid transparent;white-space:nowrap;color:var(--muted);font-weight:650;text-decoration:none;font-size:14px}
.tabs a[aria-current=page]{border-color:var(--teal);color:var(--teal)}main{padding:31px 0 54px}
.section-head{justify-content:space-between;align-items:end;gap:20px;margin-bottom:23px}.section-head p,.sub,.notice,.empty{color:var(--muted)}
.section-head p{margin-top:9px}.section-head label{width:min(100%,395px)}.sub,.notice,.meta{font-size:13px}
label.field,.field{display:grid;gap:5px;font-size:13px;font-weight:600;color:var(--muted);min-width:0}
input:not([type=checkbox]):not([type=range]),select{width:100%;min-width:0;height:39px;border:1px solid #b5c7bf;border-radius:6px;padding:0 10px;background:#fff;color:var(--ink)}
input[type=number],.ref-input{font-family:var(--mono);font-variant-numeric:tabular-nums}
input[type=range]{width:100%;accent-color:var(--teal);cursor:pointer}input[type=checkbox]{width:18px;height:18px;accent-color:var(--teal)}
.button,.link-button{border-radius:6px;padding:8px 14px;border:1px solid #a8bfb5;background:white;font-weight:650;font-size:13px;color:var(--ink);text-decoration:none;display:inline-block}
.button:hover:enabled,.link-button:hover,.ref:hover{border-color:var(--teal);color:var(--teal)}
.button.primary{background:var(--teal);color:white;border-color:var(--teal)}.button.primary:hover:enabled{background:#00584c;color:white}
.toolbar,.actions,.row,.compact{gap:10px;flex-wrap:wrap}.compact{gap:5px}.split{justify-content:space-between;gap:12px;flex-wrap:wrap}
.card{min-width:0;background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden}
.padded,.card-head{padding:19px 22px}.card-head{border-bottom:1px solid var(--line)}.stack{display:grid;gap:17px;align-content:start;min-width:0}
.inspect-grid{display:grid;grid-template-columns:minmax(0,1.55fr) minmax(300px,1fr);gap:17px;margin-bottom:17px}
.stats{display:grid;grid-template-columns:repeat(4,1fr);border:1px solid var(--line);border-radius:10px;background:#fff;margin-bottom:17px}
.stat{padding:12px 20px;display:flex;justify-content:space-between;align-items:baseline;gap:8px}.stat+.stat{border-left:1px solid var(--line)}
.stat span{font-size:13px;color:var(--muted)}.stat strong{font:600 25px var(--mono);color:#075a50}
.board{background:#113634;color:#e6f6ed;border-color:#204741;display:flex;flex-direction:column}
.board .card-head{border-color:#375954;padding:16px 21px}.board small{color:#afe1cc}.board canvas{display:block;width:100%;height:clamp(235px,22vw,350px);cursor:crosshair;flex:1;min-height:235px}
.board-foot{padding:12px 20px;background:#102d2b;border-top:1px solid #3c5c55;font:12px/1.55 var(--mono);color:#bdcfc9}
.board-foot code{display:block;color:#a1eac9;letter-spacing:.03em}.legend{gap:8px;color:#b4d4c7;font-size:12px}.trace{width:21px;height:2px;background:#80edbc;display:inline-block}
.seg{display:inline-flex;flex-wrap:wrap;gap:4px;background:#eaf1ec;padding:4px;border-radius:7px}
.seg button{border:0;color:var(--muted);background:transparent;border-radius:5px;padding:5px 12px;font-weight:650;font-size:13px}
.seg button[aria-pressed=true]{background:white;color:var(--teal);box-shadow:0 1px 4px #12362722}
.ref{font:600 12px var(--mono);border:1px solid #c3d4cb;border-radius:4px;background:#f3f8f4;color:#145d4c;padding:4px 7px}
.ref[aria-pressed=true]{background:#0d6758;color:white}.context-name{font:650 18px var(--mono);margin:12px 0 2px}
.kv{margin:12px 0 0}.kv div{display:grid;grid-template-columns:minmax(74px,.52fr) minmax(0,1.48fr);border-top:1px solid #e4ebe5;gap:8px;padding:5px 0}
.kv dt{font-size:13px;color:var(--muted)}.kv dd{margin:0;font:13px/1.6 var(--mono);overflow-wrap:anywhere}
.table-wrap{overflow-x:auto}table{width:100%;border-collapse:collapse;text-align:left;font-size:13px}
th,td{padding:9px 13px;vertical-align:top;border-bottom:1px solid #e0e8e2}th{font-size:12px;font-weight:650;background:#f1f5f1;color:var(--muted)}
tbody tr:last-child td{border-bottom:0}.table-wrap td:first-child,.table-wrap th:first-child{padding-left:21px}
tbody tr:hover{background:#f7faf7}.empty{padding:16px 0;font-size:14px}.error{color:#8f2f1f;background:#fff3ed;border:1px solid #e6c1ad;padding:11px 14px;border-radius:6px;overflow-wrap:anywhere}
.notice{margin:7px 0}.notice:empty{display:none}.grid2,.grid3,.grid-fields,.lab-layout,.eco-layout{display:grid;gap:16px}
.grid2{grid-template-columns:repeat(2,minmax(0,1fr))}.grid3{grid-template-columns:repeat(3,minmax(0,1fr))}
.lab-layout{grid-template-columns:minmax(310px,.78fr) minmax(0,1.3fr);align-items:start}.eco-layout{grid-template-columns:minmax(285px,.65fr) minmax(0,1.35fr);align-items:start}
.grid-fields{grid-template-columns:repeat(auto-fit,minmax(132px,1fr));gap:10px}.gap{margin-top:14px}.small-gap{margin-top:7px}
.settings{padding:14px 21px;border-top:1px solid var(--line)}summary{cursor:pointer;font-weight:650;color:#205a4d;font-size:13px}
.condition{padding:17px 20px;border-top:1px solid var(--line)}.condition:first-child{border:0}
.condition .ref-input{max-width:76px;font-weight:700}.slider-line{display:grid;grid-template-columns:1fr 88px;gap:13px;align-items:center}
.condition details{margin-top:11px}.condition details[open] summary,.settings[open]>summary{margin-bottom:11px}
.badge{border-radius:4px;font-size:11px;font-weight:700;white-space:nowrap;padding:3px 7px;border:1px solid #c4d1cb;background:#eef3ef;color:#475e55}
.badge.pass{color:#126645;background:#e0f5e7;border-color:#abd7ba}.badge.pass_elec{color:#145a32;background:#eef8e6;border-color:#d49e1c}.badge.reject,.badge.fail{color:#9a2f21;background:#fff0eb;border-color:#efc2b5}
.pricing-tag{font-size:11px;padding:3px 7px;border-radius:4px;background:#eef4f1;color:#35564c;border:1px solid #c3d5cd}
.thermal-warning{padding:8px 12px;background:#fff2c3;border-left:4px solid #b07800;color:#684100;font-weight:650;border-radius:4px}
.radar{margin:14px 0}.radar .high-risk{color:#9a2f21;background:#fff0eb;padding:3px 6px;font-weight:700}
.radar tr:has(.high-risk){background:#fff6f2}
#manual-form{border-left:4px solid #b07800}#manual-form textarea{min-height:4em;width:100%}
.badge.manual_review{color:#855214;background:#fff4d9;border-color:#edd597}.count{font-size:12px;color:var(--muted);white-space:nowrap}
#lab-results[aria-busy=true]{opacity:.65}
.compare-panel{margin-bottom:17px}.compare-panel .card-head h2{margin-bottom:3px}
#compare-matrix tbody tr{cursor:pointer}#compare-matrix tbody tr:focus-within{background:#eef7f0}
#compare-matrix td .sub{display:block;margin-top:5px;max-width:24em}
.verdict-strip{display:flex;flex-wrap:wrap;gap:8px}.verdict-strip:empty{display:none}.verdict-strip button{display:inline-flex;gap:8px;align-items:center}
.result{border-left:3px solid #a5b7aa}.result.pass{border-left-color:#469d70}.result.reject{border-left-color:#c45a46}.result.manual_review{border-left-color:#bf8d35}
.result .card-head{padding:14px 17px}.result h3{font:700 22px var(--mono)}.check{padding:11px 16px;border-top:1px solid #e2e9e2}
.check:first-child{border:0}.check summary{color:var(--ink)}.check summary .badge{margin-left:7px}.formula{font:13px/1.6 var(--mono);background:#eef5f0;padding:5px 8px;border-radius:4px;display:block;overflow-wrap:anywhere;margin:5px 0;color:#234d3d}
.evidence{border-left:2px solid #77a994;background:#f4f7f2;padding:8px 12px;margin:7px 0 0;font-size:12px}.evidence blockquote{margin:4px 0 0;color:#344c49;white-space:pre-wrap;overflow-wrap:anywhere}
.guidance{border-top:1px solid var(--line);padding:10px 0;font-size:13px}.guidance:first-of-type{margin-top:10px}.guidance p{margin-top:3px}
.plan{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap}.plan code{color:#075848}.confirm{display:flex;align-items:flex-start;gap:6px;font-size:13px}
.confirm input{flex:none;margin:3px 5px 0 0}.result-frame,.archive-frame{display:block;width:100%;height:580px;border:0;background:#fff}
.archive-grid{display:grid;grid-template-columns:minmax(220px,.48fr) minmax(0,1.52fr);gap:16px;align-items:start}
.archive-list{display:grid;gap:8px}.archive-item{border:1px solid var(--line);border-radius:7px;padding:12px;text-align:left;background:white;color:var(--ink);overflow-wrap:anywhere}
.archive-item span{display:block;font-size:12px;font-family:var(--mono);color:var(--muted)}.archive-item[aria-pressed=true]{background:#e7f2ea;border-color:#70a78e}
.gallery{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,250px),1fr));gap:13px}.gallery figure{border:1px solid var(--line);border-radius:7px;overflow:hidden}.gallery img{display:block;width:100%;height:200px;object-fit:contain;background:#eef3ed}.gallery figcaption{padding:8px;font-size:12px;overflow-wrap:anywhere}
.paired-gallery{display:grid;gap:16px;grid-template-columns:repeat(auto-fit,minmax(min(100%,450px),1fr))}.paired-gallery h3{margin-bottom:7px}
.comparison{padding:13px;background:#f6f9f5;border:1px solid var(--line);border-radius:8px}.comparison .grid2{gap:8px}.comparison figcaption{background:white}
.skip{position:absolute;left:-10000px}.skip:focus{left:10px;top:8px;background:white;padding:10px;z-index:4}
.guide-bar{background:#f7fbf8;border-bottom:1px solid var(--line)}
.guide-steps{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;padding:10px 0}
.guide-step{display:flex;align-items:center;gap:8px;padding:7px 10px;border:1px solid var(--line);border-radius:var(--r-sm);background:#fff;color:var(--ink);text-decoration:none;font-size:12px}
.guide-step:hover{border-color:var(--accent);background:#f2faf5}
.guide-step b{display:inline-flex;align-items:center;justify-content:center;width:20px;height:20px;border-radius:999px;background:var(--accent);color:#fff;font-size:11px;flex-shrink:0}
.guide-step span{line-height:1.35}
.plain-summary{border-left:4px solid var(--accent);background:#f4fbf6;padding:14px 16px;border-radius:var(--r-sm);border-top:1px solid var(--line);border-right:1px solid var(--line);border-bottom:1px solid var(--line)}
.plain-summary.reject{border-left-color:#c9372c;background:#fff5f4}
.plain-summary.manual_review{border-left-color:#c98a00;background:#fffbf0}
.plain-summary .plain-title{font-size:15px;font-weight:700;margin:0 0 6px;color:var(--ink)}
.plain-summary ul{margin:0;padding-left:18px;font-size:13px;line-height:1.6;color:var(--ink-2)}
.plain-summary li+li{margin-top:3px}
@media(max-width:1000px){.stats .stat{padding:10px 13px}.lab-layout,.eco-layout{grid-template-columns:1fr}.archive-grid{grid-template-columns:230px minmax(0,1fr)}.guide-steps{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:760px){.mast .wrap{min-height:55px}.brand-sub,.mast-meta .led{display:none}.mast-meta{font-size:10px}.tabs{gap:22px}.tabs a{font-size:13px}
main{padding-top:20px}.section-head{display:grid;gap:12px}.section-head label{width:100%}.inspect-grid,.archive-grid,.grid2,.grid3{grid-template-columns:1fr}
.stats{grid-template-columns:repeat(2,1fr)}.stat:nth-child(3){border-left:0}.stat:nth-child(n+3){border-top:1px solid var(--line)}
.padded,.card-head,.condition,.settings{padding:15px}.archive-frame,.result-frame{height:460px}.board canvas{height:245px}.board .card-head{padding:13px 16px}.brand{font-size:18px}}
@media(prefers-reduced-motion:no-preference){button,a,input,select{transition:background-color .13s,border-color .13s}}
</style></head><body>
<a class="skip" href="#main">跳至工作区</a>
<header class="mast"><div class="wrap"><div class="brand-group"><a class="brand" href="#inspect"><span class="chip" aria-hidden="true"></span>SpecGuard-EDA</a><span class="brand-sub">嘉立创EDA 替代料把关与安全改板工作台</span></div>
<div class="mast-meta"><span class="led">本地服务</span><span>#嘉立创EDA AI生态热身赛</span></div></div></header>
<nav class="nav-wrap" aria-label="工作区"><div class="wrap tabs"><a href="#inspect" aria-current="page">工程拓扑</a><a href="#lab">交互签核</a><a href="#eco">ECO 沙箱</a><a href="#frontier">前沿求解</a><a href="#archive">归档与证据</a></div></nav>
<div class="guide-bar" aria-label="四步上手指引"><div class="wrap guide-steps">
<a class="guide-step" href="#inspect"><b>1</b><span><strong>看懂板子接线</strong> · 哪颗芯片接几伏一目了然</span></a>
<a class="guide-step" href="#lab"><b>2</b><span><strong>一键体检/防烧板</strong> · 拖温度滑块看何时过热</span></a>
<a class="guide-step" href="#eco"><b>3</b><span><strong>副本预演拆清单</strong> · 原工程绝不动一根线</span></a>
<a class="guide-step" href="#archive"><b>4</b><span><strong>真机改后对比图</strong> · 0 报错 0 飞线有据可查</span></a>
</div></div>
<main class="wrap" id="main" tabindex="-1"><div id="global-error" role="alert" hidden></div>
<section id="inspect"><div class="section-head"><div><h1>工程拓扑透视</h1><p>沿位号追踪供电网络、关联器件与 PCB 焊盘连接。</p></div>
<div class="row"><label class="field">工程索引 · .eprj3<select id="project"></select></label><label class="field">多板工程板名或 UUID<input id="inspect-board" placeholder="单板可留空"></label></div></div>
<p class="notice" id="inspect-status" role="status"></p><div id="stats" class="stats" hidden></div>
<article id="risk-card" class="card radar" hidden><div class="card-head split"><h2>全板换料风险雷达（同料不同命自动侦测）</h2><strong id="risk-count"></strong></div><div id="risk-groups"></div></article>
<div class="inspect-grid"><article class="card board"><div class="card-head split"><div><small class="meta" id="board-name">PCB</small><h2>器件分布与同网连接</h2></div><span class="legend"><i class="trace"></i>选定位号同网</span></div>
<canvas id="board-map" aria-label="依据 PCB 器件坐标绘制的位置图，位号也可从下方清单选择"></canvas>
<div class="board-foot"><div id="geometry"></div>PCB 布线 SHA-256<code id="digest">—</code></div></article>
<article class="card"><div class="card-head"><h2>位号定位</h2><form id="locate" class="row small-gap"><label class="field" style="flex:1">目标位号（逗号分隔）<input id="refdes" class="ref-input" placeholder="U3,U7"></label><button class="button" style="align-self:end">定位</button></form></div>
<div class="padded"><div class="compact" id="context-tabs"></div><div id="context-details"><p class="empty">请选择工程与位号。</p></div></div></article></div>
<article class="card"><div class="card-head split"><div class="seg" aria-label="清单视图"><button id="tab-bom" aria-pressed="true">BOM 分组</button><button id="tab-components" aria-pressed="false">器件清单</button></div><span id="list-count" class="count"></span></div><div id="inventory-table"></div></article></section>

<section id="lab" hidden><div class="section-head"><div><h1>跨手册交互签核实验室</h1><p>调整每个位号的工况，查看确定性裕量公式与原厂 PDF 引文。</p></div><div class="seg" aria-label="器件类别"><button id="mode-ldo" aria-pressed="true">LDO 模式</button><button id="mode-mosfet" aria-pressed="false">MOSFET 模式</button><button id="mode-generic" aria-pressed="false">通用 IC 模式</button></div></div>
<div id="ldo-mosfet-workspace">
<article class="card compare-panel"><div class="card-head split"><div><h2>多厂商横向比选</h2><p class="sub" id="compare-state" role="status"></p></div>
<div class="row"><select id="pricing-mode" aria-label="参考报价来源" style="width:auto"><option value="snapshot">离线参考报价快照</option><option value="none">不附带报价</option><option value="custom">上传 JSON/CSV 报价</option></select>
<input id="pricing-file" type="file" accept=".json,.csv,application/json,text/csv" hidden>
<span class="pricing-tag" id="pricing-badge">离线快照 · 非实时 · 不覆盖安全排序</span>
<button type="button" class="button primary" id="run-compare" aria-controls="compare-results">跨厂商候选一键比选</button></div></div>
<div id="compare-results" class="padded stack" hidden></div></article>
<div class="lab-layout"><div class="stack"><article class="card"><div class="padded stack"><div class="row"><label class="field" style="flex:1">预设场景<select id="preset"></select></label><button class="button" style="align-self:end" id="restore-preset">还原预设</button></div><label class="field">签核工程<select id="lab-project"></select></label></div>
<label class="field settings">多板工程板名或 UUID<input id="lab-board" placeholder="单板可留空"></label>
<details class="settings" id="sheet-settings"><summary>原件与候选手册</summary><div id="sheet-inputs" class="stack"></div>
<div class="stack gap"><label class="field">本地 PDF（最大 12 MiB）<input id="pdf-file" type="file" accept="application/pdf,.pdf"></label>
<div class="row"><label class="field">用于<select id="upload-role"><option value="cand">候选器件</option><option value="orig">原器件</option></select></label><button class="button" id="upload-pdf">上传本地原厂 PDF</button></div>
<span id="upload-status" class="sub" role="status"></span></div></details><p id="part-pair" class="settings meta"></p></article>
<article class="card"><div class="card-head split"><h2>位号工况</h2><div class="row"><label id="thermal-policy"><input type="checkbox" id="strict-thermal"> 要求结温签核</label><button id="draft-from-topology" class="button">从拓扑生成工况草案</button><button id="add-ref" class="button">添加位号</button></div></div><div id="draft-sources" aria-live="polite"></div><div id="conditions"></div></article></div>
<div class="stack"><div class="split"><h2>逐位号签核结果</h2><span class="count" id="lab-state" role="status"></span></div><div id="plain-summary-card" class="plain-summary" hidden aria-live="polite"></div>
<form id="manual-form" class="card padded stack" hidden><h2>人工核对补证（留痕复算 · 本地持久化）</h2><p id="manual-gaps" class="sub"></p><div id="manual-applied"></div>
<div class="grid2"><label class="field">补证对象<select id="manual-target"><option value="original">原件</option><option value="candidate">候选</option></select></label><label class="field">补证字段<select id="manual-field"></select></label></div>
<div class="grid2"><label class="field">核对人 reviewer（必填）<input id="manual-reviewer" required placeholder="例如 张工 / EE-QA"></label><label class="field">原厂页码 page（选填）<input id="manual-page" type="number" min="1" step="1" placeholder="例如 4"></label></div>
<label class="field">核对值<input id="manual-value" required></label><button type="button" class="button" id="pin-example">填入脚序示例 1=G,2=S,3=D</button>
<label id="manual-gate-label" class="field" hidden>该保证档的测试 VGS（V）<input id="manual-gate" type="number" min="0" step="any"></label>
<label class="field">核对说明与依据（必填，至少 6 个字符）<textarea id="manual-note" required placeholder="记录原厂手册版本、章节/页码及核对依据"></textarea></label>
<div class="row"><button class="button primary" type="submit">应用补证并重算</button><button class="button" type="button" id="export-manual">导出补证 JSON</button><button class="button" type="button" id="import-manual">导入补证 JSON</button><input id="import-manual-file" type="file" accept=".json,application/json" hidden></div><span id="manual-status" role="status"></span></form>
<div id="verdicts" class="verdict-strip" aria-label="跳至位号核验详情"></div><div id="lab-results" class="stack"></div><div id="guidance"></div></div></div>
</div>
<div id="generic-workspace" class="stack" hidden>
<div class="lab-layout"><div class="stack">
<article class="card padded stack"><div class="split"><h2>通用 IC 跨品类签核（DC-DC / 运放 / 比较器等）</h2><span class="pricing-tag">SI 单位自动换算</span></div>
<label class="field">内置演示场景<select id="generic-preset"></select></label>
<strong id="generic-note" role="status"></strong>
<details class="card padded"><summary>导入自己的结构化规格 JSON</summary>
<div class="stack">
<label class="field">原件 DeviceSpecSheet<input id="generic-orig-json" type="file" accept=".json,application/json"></label>
<label class="field">候选 DeviceSpecSheet<input id="generic-cand-json" type="file" accept=".json,application/json"></label>
<label class="field">原件 PDF 回查（可选）<select id="generic-orig-pdf"></select></label>
<label class="field">候选 PDF 回查（可选）<select id="generic-cand-pdf"></select></label>
<button type="button" class="button" id="generic-import">导入两份 JSON 并重算</button>
<p class="sub">导入后请为自己的器件添加约束。未提供 PDF 的规格仅按用户声明核对。</p>
</div></details>
<div class="split"><label class="field" style="flex:1">位号<input id="generic-refdes" class="ref-input" value="U10"></label><button type="button" class="button" id="generic-add-con">+ 添加约束</button><button type="button" class="button primary" id="generic-run">执行通用 IC 签核</button></div>
<div id="generic-constraints" class="stack"></div></article>
<article class="card padded stack"><h2>任意 PDF 关键词取证检索</h2><p class="sub">上传任意品类原厂 PDF 后，快速定位极限参数、推荐工作条件与引脚定义页码。</p>
<div class="grid2"><label class="field">目标 PDF<select id="pdf-search-select"></select></label><label class="field">关键词（空格分隔，留空默认额定值/引脚）<input id="pdf-search-terms" placeholder="例如 VIN Recommended Pin"></label></div>
<button type="button" class="button" id="run-pdf-search">检索原厂 PDF 证据</button><div id="pdf-search-results" class="stack"></div></article>
</div><div class="stack"><div class="split"><h2>通用 IC 签核结果</h2><span class="count" id="generic-state" role="status"></span></div><div id="generic-results" class="stack"></div></div></div>
</div></section>

<section id="eco" hidden><div class="section-head"><div><h1>事务级 ECO 沙箱</h1><p>核对本次签核的替换范围，预检后在独立工程副本执行。</p></div><a class="link-button" href="#lab">编辑签核工况 ↗</a></div>
<div class="eco-layout"><div class="stack"><article class="card padded stack"><h2>当前替换计划</h2><div id="eco-plan"></div>
<label class="field">目标立创编号 (Cxxxx)<input id="candidate-lcsc" placeholder="选填，例如 C404027" pattern="C[1-9][0-9]{3,}"></label>
<button class="button primary" id="export-bom" disabled>导出立创配单 BOM (.csv)</button>
<button class="button primary" id="dry-run" disabled>运行 Dry-Run 预检</button><p class="sub">预检会创建工程副本并校验原件指纹。</p>
<label class="confirm"><input type="checkbox" id="confirm" disabled>我已核对替换计划，确认在沙箱副本中执行 ECO。</label><button id="commit" class="button" disabled>确认后执行沙箱 ECO</button></article>
<div id="eco-status" class="notice" role="status"></div></div><div class="stack"><article class="card"><div class="card-head"><h2>事务硬断言</h2></div><div id="assertions" class="padded sub">运行预检后显示各项验证状态。</div></article>
<article class="card"><div class="card-head"><h2>BOM 拆分对比</h2></div><div id="bom-diff" class="padded sub">预检显示计划拆分，写盘后显示重开的实测 BOM。</div></article></div></div>
<details class="card gap" id="eco-report" hidden><summary class="padded">查看本次事务完整报告</summary><iframe class="result-frame" id="eco-frame" sandbox title="本次 ECO 报告"></iframe></details></section>

<section id="frontier" hidden><div class="section-head"><div><h1>前沿联合求解工作台（支路联动 · 缺料齐套 · 最小追问）</h1><p>一键体验路线 A 三大核心算法：电源支路外围阻容联动 ECO、缺料条件下的整板齐套挽救与最小信息增益追问剪枝。</p></div><span class="pricing-tag">100% 本地确定性求解 · 电气硬约束优先</span></div>
<div class="stack">
<article class="card padded stack"><div class="split"><div><h2>1. TOP 1 · 电源支路外围阻容联动求解（branch-solve）</h2><p class="sub">沿真实 <code>.eprj3</code> 电源支路自动定位输入/输出电容与 EN 分压网络；仅当本征硬指标全过且仅因外围电容/EN 分压受阻时，在同封装不改走线前提下联算外围升级并二次签核复算。</p></div>
<div class="row"><button type="button" class="button primary" id="fr-branch-cap">演示：假设 U3 输出电容降额至 0.30 µF（演示工况）→ 同封装升级 U3+C2</button><button type="button" class="button" id="fr-branch-dual">演示：Case 1 双位号（U3 PASS / U7 硬拦截）</button></div></div>
<div id="fr-branch-status" class="notice" role="status"></div><div id="fr-branch-out" class="stack"></div></article>

<article class="card padded stack"><div class="split"><div><h2>2. TOP 3 · 缺料整板齐套与多版本 BOM 协同优化（kit-optimize）</h2><p class="sub">严格服从逐位号电气 <code>PASS</code> 硬约束（<code>REJECT</code> 绝不翻白、<code>MANUAL_REVIEW</code> 绝不计入可交付套数），分离物理齐套上界与未解除原设计基线风险的工程放行套数。</p></div>
<div class="row"><button type="button" class="button primary" id="fr-kit-100">预设：100+100 缺料挽救（50→100套）</button><button type="button" class="button" id="fr-kit-split">预设：120+80 双变体拆单（80+20=100套）</button><button type="button" class="button" id="fr-kit-zero">预设：原件 0 库存抗翻白压力测试</button></div></div>
<div class="grid-fields">
<label class="field">目标订单套数<input id="fr-kit-target" type="number" min="1" max="100000" value="100"></label>
<label class="field">原件 TPS7A20 库存<input id="fr-kit-orig" type="number" min="0" max="1000000" value="100"></label>
<label class="field">替代料 TLV755P 库存<input id="fr-kit-alt" type="number" min="0" max="1000000" value="100"></label>
<label class="field">最大 BOM 变体数<select id="fr-kit-variants"><option value="1">1 个统一 BOM</option><option value="2" selected>最多 2 个 BOM 变体</option><option value="3">最多 3 个 BOM 变体</option></select></label>
<label class="field">贴片损耗率 (%)<input id="fr-kit-attr" type="number" min="0" max="50" step="0.5" value="0"></label>
<label class="field" style="align-self:end"><button type="button" class="button primary" id="fr-kit-run">立即求解齐套方案</button></label>
</div>
<label class="confirm"><input type="checkbox" id="fr-kit-ack">我已核查并签核处置保留原件的基线热风险（未勾选时，存在基线热风险的工程放行套数保持 0）</label>
<div id="fr-kit-status" class="notice" role="status"></div><div id="fr-kit-out" class="stack"></div></article>

<article class="card padded stack"><div class="split"><div><h2>3. TOP 2 · 基于约束支配的确定性追问剪枝（question-prune）</h2><p class="sub">自动剪除受硬越限或本征脚序冲突支配的零杠杆测量提问，按决策杠杆分级排序剩余阻塞项。</p></div>
<div class="row"><button type="button" class="button primary" id="fr-prune-case1">演示：Case 1 双轨 LDO（剪除 U7 零增益问题）</button><button type="button" class="button" id="fr-prune-pin">演示：RT9193 脚序冲突（100% 剪枝）</button><button type="button" class="button" id="fr-prune-mos">演示：Case 2 双 MOSFET（剪除 Q2）</button></div></div>
<div id="fr-prune-status" class="notice" role="status"></div><div id="fr-prune-out" class="stack"></div></article>
</div></section>

<section id="archive" hidden><div class="section-head"><div><h1>正式归档与视觉证据</h1><p>审阅已归档的 ECO 与独立签核报告，对照工程截图。</p></div><button id="refresh-archive" class="button">刷新归档</button></div>
<div class="archive-grid"><article class="card padded"><div class="split"><h2>归档报告</h2><span id="archive-count" class="count"></span></div><div id="archive-list" class="archive-list gap"></div></article>
<article class="card"><div class="card-head split"><h2 id="archive-title">报告预览</h2><a id="archive-open" class="link-button" target="_blank" rel="noopener" hidden>独立打开 ↗</a></div><iframe id="archive-frame" class="archive-frame" sandbox title="正式归档报告预览" hidden></iframe></article></div>
<article class="card padded gap"><div class="split"><h2>原理图与 PCB 证据画廊</h2><span id="asset-count" class="count"></span></div><div id="gallery" class="gap"></div></article></section></main>
<script>
"use strict";
const $ = id => document.getElementById(id);
const escapeMap = {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"};
const esc = value => String(value ?? "").replace(/[&<>"']/g, c => escapeMap[c]);
const mono = value => `<code>${esc(value ?? "—")}</code>`;
const empty = message => `<p class="empty">${esc(message)}</p>`;
const options = items => items.map(item => `<option value="${esc(item.path)}">${esc(item.name)}</option>`).join("");
const pressed = (node, value) => node.setAttribute("aria-pressed", String(value));
const statuses = ["PASS","REJECT","MANUAL_REVIEW","FAIL","PENDING"];
function badge(value) {
    const state = statuses.includes(value) ? value : "PENDING";
    return `<span class="badge ${state.toLowerCase()}">${state === "PENDING" ? "待验证" : state}</span>`;
}
function thermalUnverified(r) {
    return r.thermal_evaluated === false || (r.warnings || []).some(w => /未做高温降额|正温度系数|结温/.test(w))
        || ["ambient_25c_only_unverified_high_temp","ambient_derated_25c_rdson_unverified"].includes(r.signoff_scope);
}
function resultBadge(r) {
    if (r?.status === "PASS" && r.thermal_evaluated == null && thermalUnverified(r)) {
        return '<span class="badge pass_elec" title="按 25°C 导通电阻初筛，高温损耗待核验">PASS · 25°C初筛</span>';
    }
    if (r && r.status === "PASS" && r.thermal_evaluated === false) {
        return '<span class="badge pass_elec" title="已完成9项电气初筛，未填环境温度 Ta，结温尚未验证">PASS · 仅电气</span>';
    }
    return badge(r?.status);
}
function table(headers, rows) {
    const head = headers.map(h => `<th scope="col">${esc(h)}</th>`).join("");
    const body = rows.map(cells => `<tr>${cells.map(c => `<td>${c}</td>`).join("")}</tr>`).join("");
    return `<div class="table-wrap"><table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
}
function notice(id, message="", error=false) {
    const element = $(id);
    element.textContent = message;
    element.classList.toggle("error", error);
}
async function api(path, body) {
    const init = body === undefined ? {} : {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)};
    const response = await fetch(path, init);
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
    return data;
}
let manifest = {projects:[],datasheets:[],reports:[],assets:[],presets:[],generic_presets:[]};
let snapshot = null, radar = null, contexts = {}, selected = "", listView = "bom", inspectVersion = 0, mapPoints = [];
let draft = null, live = null, revision = 0, timer = null, transaction = null, ecoBusy = false;
let comparison = null, compareVersion = 0, customPricingPayload = null, genericDraft = null;
let archiveSelection = "";
const panels = ["inspect","lab","eco","frontier","archive"];
function navigate() {
    const hash = location.hash.slice(1);
    const panel = panels.includes(hash) ? hash : "inspect";
    panels.forEach(id => { $(id).hidden = panel !== id; });
    document.querySelectorAll(".tabs a").forEach(link => {
        if (link.hash === `#${panel}`) link.setAttribute("aria-current","page");
        else link.removeAttribute("aria-current");
    });
    if (panel === "inspect") requestAnimationFrame(drawMap);
    if (panel === "archive") renderArchive();
}
window.addEventListener("hashchange", navigate);
function refButton(ref) {
    return `<button class="ref" data-ref="${esc(ref)}">${esc(ref)}</button>`;
}
function renderList() {
    pressed($("tab-bom"),listView === "bom");
    pressed($("tab-components"),listView === "components");
    if (!snapshot) { $("inventory-table").replaceChildren(); $("list-count").textContent = ""; return; }
    if (listView === "bom") {
        const groups = Object.entries(snapshot.bom_groups);
        $("list-count").textContent = `${groups.length} 个分组`;
        $("inventory-table").innerHTML = table(["料号 / 器件","数量","位号"], groups.map(([key,refs]) =>
            [mono(key),mono(refs.length),`<div class="compact">${refs.map(refButton).join("")}</div>`]));
    } else {
        const parts = Object.values(snapshot.components).sort((a,b) => a.refdes.localeCompare(b.refdes, "en", {numeric:true}));
        $("list-count").textContent = `${parts.length} 个原理图器件`;
        $("inventory-table").innerHTML = table(["位号","器件 / 制造商料号","立创编号","封装","图页"], parts.map(c =>
            [refButton(c.refdes),mono(c.manufacturer_part || c.device_name),mono(c.lcsc_part),mono(c.footprint),
             esc([c.schematic_name,c.page_name].filter(Boolean).join(" / "))]));
    }
}
function renderContext() {
    $("context-tabs").innerHTML = Object.keys(contexts).map(ref =>
        `<button class="ref" data-context="${esc(ref)}" aria-pressed="${ref === selected}">${esc(ref)}</button>`).join("");
    const ctx = contexts[selected];
    if (!ctx) { $("context-details").innerHTML = empty("点击图中器件或清单中的位号查看网络。"); return; }
    const c = ctx.schematic_component;
    const fields = [["供电",ctx.supply_net],["输出",ctx.output_net],["EN",ctx.en_net],["GND",ctx.gnd_net]];
    if (ctx.gate_net || ctx.source_net || ctx.drain_net) fields.push(["G / S / D",[ctx.gate_net,ctx.source_net,ctx.drain_net].map(v=>v || "—").join(" / ")]);
    fields.push(["关联电容",ctx.associated_caps.map(v => `${v.refdes} (${v.value || v.device_name})`).join("、")],
        ["焊盘网络",Object.entries(ctx.pin_nets).map(([pin,net])=>`${pin} → ${net}`).join(" · ")]);
    $("context-details").innerHTML = `<p class="context-name">${esc(c.manufacturer_part || c.device_name)}</p>
        <p class="sub">${esc([c.lcsc_part,c.footprint].filter(Boolean).join(" · "))}</p><dl class="kv">${
        fields.map(([k,v])=>`<div><dt>${esc(k)}</dt><dd>${esc(v || "—")}</dd></div>`).join("")}</dl>`;
}
function renderInspect() {
    $("risk-card").hidden=!radar;
    if (radar) {
        const labels={SPLIT_RAIL_HIGH_RISK:"跨轨高危",MULTI_INSTANCE_CHECK_RAIL:"多位号待核",
                      SAME_VOLTAGE_MULTI_RAIL:"同压多位号",SINGLE_INSTANCE_LOW_RISK:"单个位号",PASSIVE_REVIEW:"无源/接插件"};
        const activeRows=[], passiveRows=[];
        radar.groups.forEach((g,index)=>{
            const ports=g.placements.map(p=>`<div title="${esc(p.action)}">${refButton(p.refdes)} ${mono(p.supply_net)} / ${mono(p.output_net)} · ${p.inferred_voltage_v==null?"电压待核":mono(p.inferred_voltage_v+" V")}</div>`).join("");
            const sign=g.placements.every(p=>/^[UQ]/i.test(p.refdes)) ? `<button class="button small-gap" data-sign-group="${index}">带入交互签核</button>` : "";
            const row=[`<span class="${g.risk==="SPLIT_RAIL_HIGH_RISK"?"high-risk":""}">${esc(labels[g.risk] || g.risk)}</span>`,mono(g.part),ports,esc(g.action)+sign];
            if (g.risk==="PASSIVE_REVIEW") passiveRows.push(row); else activeRows.push(row);
        });
        $("risk-count").textContent=`${radar.high_risk_groups} 个跨轨高危 / ${activeRows.length} 个有源组（${passiveRows.length} 组无源已折叠）`;
        const activeHtml=activeRows.length ? table(["风险","料号","位号 · 供电 / 输出 · 网名推断","建议动作"],activeRows) : empty("当前板上无有源器件组。");
        const passiveHtml=passiveRows.length ? `<details class="settings"><summary>无源器件 / 接插件（${passiveRows.length} 组 · 仅核额定耐压/容值，已降噪折叠）</summary>${table(["风险","料号","位号 · 供电 / 输出 · 网名推断","建议动作"],passiveRows)}</details>` : "";
        $("risk-groups").innerHTML=activeHtml+passiveHtml;
    }
    $("stats").hidden = !snapshot;
    if (snapshot) {
        const stats = [["原理图器件",Object.keys(snapshot.components).length],["PCB 器件",Object.keys(snapshot.pcb_components).length],
            ["BOM 分组",Object.keys(snapshot.bom_groups).length],["网络",Object.keys(snapshot.nets).length]];
        $("stats").innerHTML = stats.map(([label,n])=>`<div class="stat"><span>${esc(label)}</span><strong>${n}</strong></div>`).join("");
    }
    $("board-name").textContent = snapshot?.board_name || "PCB";
    $("digest").textContent = snapshot?.pcb_routing_digest || "—";
    $("geometry").textContent = snapshot ? `${snapshot.pcb_track_count} 段走线 · ${snapshot.pcb_via_count} 个过孔 · ${snapshot.pcb_copper_count} 处铺铜` : "";
    renderList(); renderContext(); requestAnimationFrame(drawMap);
}
async function inspect(refs=null) {
    const version = ++inspectVersion, project = $("project").value;
    if (refs === null) { snapshot = null; radar = null; contexts = {}; selected = ""; $("refdes").value = ""; renderInspect(); }
    if (!project) { notice("inspect-status","cases/ 中暂无可用的 .eprj3 工程。"); return; }
    notice("inspect-status","正在解析工程…");
    try {
        const query = new URLSearchParams({project,refdes:refs || ""});
        if ($("inspect-board").value.trim()) query.set("board",$("inspect-board").value.trim());
        let data = await api(`/api/inspect?${query}`);
        if (version !== inspectVersion) return;
        if (refs === null) {
            const preset = manifest.presets.find(p => p.project === project);
            const available = Object.keys(data.snapshot.components);
            const defaults = preset ? preset.conditions.map(c => c.refdes).filter(r => available.includes(r))
                                    : available.filter(r => /^[UQ]\d+$/i.test(r)).slice(0,2);
            if (!defaults.length && available.length) defaults.push(available[0]);
            $("refdes").value = defaults.join(",");
            if (defaults.length) {
                query.set("refdes",defaults.join(","));
                data = await api(`/api/inspect?${query}`);
                if (version !== inspectVersion) return;
            }
        }
        snapshot = data.snapshot; contexts = data.contexts; radar=data.risk_radar;
        selected = Object.keys(contexts)[0] || "";
        notice("inspect-status"); renderInspect();
    } catch (e) { if (version === inspectVersion) notice("inspect-status",e.message,true); }
}
function pickRef(ref) {
    $("refdes").value = ref;
    inspect(ref);
}
function drawMap() {
    const canvas = $("board-map"), box = canvas.getBoundingClientRect();
    if (!box.width || !box.height) return;
    const dpr = window.devicePixelRatio || 1, w = box.width, h = box.height;
    canvas.width = Math.round(w*dpr); canvas.height = Math.round(h*dpr);
    const g = canvas.getContext("2d");
    g.setTransform(dpr,0,0,dpr,0,0);
    g.fillStyle = "#163e38"; g.fillRect(0,0,w,h); g.fillStyle = "#487164";
    for (let x=10;x<w;x+=17) for (let y=10;y<h;y+=17) g.fillRect(x,y,1,1);
    mapPoints = [];
    if (!snapshot) return;
    const parts = Object.values(snapshot.pcb_components).filter(p => Number.isFinite(p.x) && Number.isFinite(p.y));
    if (!parts.length) { g.fillStyle="#c5d8cb"; g.fillText("当前工程没有 PCB 器件坐标",20,40); return; }
    const xs=parts.map(p=>p.x), ys=parts.map(p=>p.y);
    const xmin=Math.min(...xs), xmax=Math.max(...xs), ymin=Math.min(...ys), ymax=Math.max(...ys);
    const scale=Math.min((w-85)/Math.max(1,xmax-xmin),(h-57)/Math.max(1,ymax-ymin));
    mapPoints=parts.map(p=>({part:p,x:w/2+(p.x-(xmin+xmax)/2)*scale,y:h/2-(p.y-(ymin+ymax)/2)*scale}));
    const focus=mapPoints.find(p=>p.part.refdes===selected);
    const related = new Set();
    if (focus) {
        const nets=new Set(Object.values(focus.part.pad_nets).filter(n=>n && !/^(?:PGND|AGND|DGND|GND|VSS)$/i.test(n)));
        g.lineWidth=1.5; g.strokeStyle="#6ac49d";
        for (const node of mapPoints) {
            if (node === focus || !Object.values(node.part.pad_nets).some(n=>nets.has(n))) continue;
            related.add(node.part.refdes);
            g.beginPath(); g.moveTo(focus.x,focus.y); g.lineTo(node.x,node.y); g.stroke();
        }
    }
    g.textBaseline="middle"; g.font="600 11px Consolas, monospace";
    for (const node of mapPoints) {
        const {part,x,y}=node, active=part.refdes===selected;
        const pins=Object.keys(part.pad_nets).length, wide=pins>2 ? 13 : 8, tall=pins>2 ? 8 : 5;
        g.fillStyle=active ? "#9df7c9" : related.has(part.refdes) ? "#7ebba3" : "#9ba9a1";
        g.fillRect(x-wide-3,y-3,3,6); g.fillRect(x+wide,y-3,3,6);
        g.fillStyle=active ? "#b2ffd7" : "#163a33"; g.strokeStyle=active ? "#fff6c7" : "#9ac4af";
        g.fillRect(x-wide,y-tall,wide*2,tall*2); g.strokeRect(x-wide,y-tall,wide*2,tall*2);
        g.fillStyle="#e8faf0"; g.strokeStyle="#153e35"; g.lineWidth=3;
        g.textAlign="center"; g.strokeText(part.refdes,x,y+tall+10); g.fillText(part.refdes,x,y+tall+10);
        g.lineWidth=1;
    }
}
$("board-map").addEventListener("click",e=>{
    const box=$("board-map").getBoundingClientRect(), x=e.clientX-box.left,y=e.clientY-box.top;
    const hit=mapPoints.map(n=>({ref:n.part.refdes,d:Math.hypot(n.x-x,n.y-y)})).sort((a,b)=>a.d-b.d)[0];
    if(hit && hit.d<22) pickRef(hit.ref);
});
if (window.ResizeObserver) new ResizeObserver(drawMap).observe($("board-map")); else window.addEventListener("resize",drawMap);
$("project").onchange=()=>{$("inspect-board").value="";inspect();};
$("inspect-board").onchange=()=>inspect();
$("locate").onsubmit=e=>{e.preventDefault();inspect($("refdes").value);};
$("context-tabs").onclick=e=>{if (e.target.dataset.context) {selected=e.target.dataset.context; renderContext(); drawMap();}};
$("inventory-table").onclick=e=>{if (e.target.dataset.ref) pickRef(e.target.dataset.ref);};
$("risk-groups").onclick=e=>{
    if(e.target.dataset.ref) {
        pickRef(e.target.dataset.ref);
        $("locate").scrollIntoView({block:"center"});
    }
    if(e.target.dataset.signGroup!==undefined && !ecoBusy) {
        const group=radar.groups[Number(e.target.dataset.signGroup)];
        const refs=group.placements.map(p=>p.refdes);
        const project=$("project").value, board=$("inspect-board").value.trim();
        const preset=manifest.presets.find(p=>p.project===project && refs.every(r=>p.conditions.some(c=>c.refdes===r)));
        const mode=preset?.category || (group.placements.some(p=>p.drain_net) || /^Q/i.test(refs[0])?"mosfet":"ldo");
        selectMode(mode,preset?.id || "custom");
        draft.project=project; draft.board=board; $("lab-project").value=project; $("lab-board").value=board;
        if(!preset) {
            const component=snapshot.components[refs[0]];
            draft.orig_part=component.manufacturer_part || component.device_name;
            draft.conditions=refs.map(refdes=>({refdes,source_note:"user_declared"}));
        } else draft.conditions=draft.conditions.filter(c=>refs.includes(c.refdes));
        renderSheetInputs(); renderConditions(); scheduleSignoff(); location.hash="lab";
        if(!preset) $("draft-from-topology").click();
    }
};
$("tab-bom").onclick=()=>{listView="bom";renderList();};
$("tab-components").onclick=()=>{listView="components";renderList();};
const parameters = {
    ldo:[["vin_min_v","VIN_min (V)"],["vout_expected_v","VOUT 期望 (V)"],["iout_max_ma","IOUT_max (mA)"],
        ["en_high_min_v","EN 高电平下限 (V)"],["en_high_max_v","EN 高电平上限 (V)"],
        ["en_low_min_v","EN 低电平下限 (V)"],["en_low_max_v","EN 低电平上限 (V)"],
        ["cout_nominal_uf","标称输出电容 (µF)"],["cout_effective_uf","有效输出电容 (µF)"],["cout_esr_mohm","输出电容 ESR (mΩ)"]],
    mosfet:[["channel","沟道极性 (N/P)"],["vgs_drive_min_v","栅极驱动下限 (V)"],["vgs_drive_max_v","栅极驱动上限 (V)"],
        ["id_max_a","ID_max (A)"],["id_rms_a","ID_rms (A)"],["pd_budget_w","耗散预算 (W)"],
        ["ambient_temp_max_c","最高环境温度 Ta (°C)"]]
};
function projectOptions() {
    return options(manifest.projects.map(p=>({...p,name:(p.directory?p.directory+" / ":"")+p.name.replace(/\.eprj3$/i,"")})));
}
function manualStorageKey() {
    if (!draft) return "";
    return "specguard_manual_v2::"+JSON.stringify([draft.category,draft.project,draft.orig_pdf,
        (draft.orig_part || "").toUpperCase(),draft.cand_pdf,(draft.cand_part || "").toUpperCase(),draft.board || ""]);
}
function loadStoredOverrides() {
    try {
        const key=manualStorageKey(); if (!key) return [];
        const saved=localStorage.getItem(key);
        const parsed=saved ? JSON.parse(saved) : [];
        return Array.isArray(parsed) ? parsed : [];
    } catch { return []; }
}
function saveStoredOverrides() {
    try {
        const key=manualStorageKey(); if (!key) return;
        const list=draft.manual_overrides || [];
        if (list.length) localStorage.setItem(key, JSON.stringify(list));
        else localStorage.removeItem(key);
    } catch {}
}
function selectMode(mode, key) {
    const isGen=mode==="generic";
    $("ldo-mosfet-workspace").hidden=isGen; $("generic-workspace").hidden=!isGen;
    pressed($("mode-ldo"),mode==="ldo"); pressed($("mode-mosfet"),mode==="mosfet"); pressed($("mode-generic"),isGen);
    if (isGen) { renderGenericPanel(); return; }
    $("candidate-lcsc").value=""; $("manual-form").reset(); $("manual-form").hidden=true;
    notice("manual-status"); notice("upload-status"); $("lab-board").value="";
    $("draft-sources").replaceChildren();
    $("thermal-policy").hidden=mode!=="ldo";
    $("strict-thermal").checked=false;
    const presets = manifest.presets.filter(p=>p.category===mode);
    const preset = key==="custom" ? null : presets.find(p=>p.id===key) || presets[0];
    draft = preset ? JSON.parse(JSON.stringify(preset)) : {
        id:"custom",category:mode,project:$("project").value,conditions:[{refdes:""}],
        orig_part:"",cand_part:"",orig_pdf:"",cand_pdf:""
    };
    draft.overrideScope=manualStorageKey();
    draft.manual_overrides = loadStoredOverrides();
    $("preset").innerHTML = presets.map(p=>`<option value="${esc(p.id)}">${esc(p.label)}</option>`).join("")
                          + '<option value="custom">自定义工况</option>';
    $("preset").value = draft.id;
    $("restore-preset").disabled = !preset;
    $("lab-project").innerHTML=projectOptions(); $("lab-project").value=draft.project;
    $("lab-results").replaceChildren(); $("guidance").replaceChildren();
    renderSheetInputs(); renderConditions(); scheduleSignoff();
}
function sourceEvidence(e) {
    if(e.table_or_clause==="[MANUAL_OVERRIDE]") {
        const meta=[e.reviewer?`核对人 ${e.reviewer}`:"",e.verified_at || "",e.page>0?`P.${Number(e.page)}`:""].filter(Boolean).join(" · ");
        return `<div class="evidence"><strong>${esc(e.section)}</strong> · ${mono(e.part_number)}${meta?` · ${esc(meta)}`:""}
        <div>[MANUAL_OVERRIDE]</div><blockquote>${esc(e.quote)}</blockquote></div>`;
    }
    const filename = (e.datasheet_file || "").replaceAll("\\","/").toLowerCase();
    const file = manifest.datasheets.find(p=>filename === p.path.toLowerCase() || filename.endsWith("/"+p.path.toLowerCase()));
    const page = file && e.page > 0
        ? `<a href="${esc(file.url)}#page=${Number(e.page)}" target="_blank" rel="noopener">原厂 PDF · P.${Number(e.page)} ↗</a>`
        : `P.${esc(e.page)}`;
    return `<div class="evidence"><strong>${esc(e.part_number)}</strong> · ${esc(e.doc_revision || "版本待补")} · ${esc(e.section)} · ${page}
        ${e.table_or_clause ? `<div>${esc(e.table_or_clause)}</div>` : ""}
        <blockquote>${esc(e.quote || "此条目缺少原句引文")}</blockquote></div>`;
}
function renderSheetInputs() {
    $("sheet-inputs").innerHTML = ["orig","cand"].map(role=>`<div>
        <h3>${role==="orig"?"原器件":"候选器件"}</h3>
        <div class="grid2 small-gap"><label class="field">PDF 文件<select data-setting="${role}_pdf"><option value="">选择手册</option>${options(manifest.datasheets)}</select></label>
        <label class="field">完整料号<input data-setting="${role}_part" value="${esc(draft[role+"_part"])}"></label></div>
        <button class="button small-gap" data-extract="${role}">提取手册参数</button><div id="sheet-${role}" aria-live="polite"></div></div>`).join("");
    $("sheet-inputs").querySelectorAll("select").forEach(s=>{s.value=draft[s.dataset.setting];});
}
function clearSheetEvidence(role) {
    draft.manual_overrides=[];
    if(role==="cand") $("candidate-lcsc").value="";
}
$("upload-pdf").onclick=async()=>{
    const file=$("pdf-file").files[0], role=$("upload-role").value, current=draft;
    if(!file || file.size>12*1024*1024) {notice("upload-status","请选择 12 MiB 以内的 PDF 文件。",true);return;}
    $("upload-pdf").disabled=true; notice("upload-status","正在保存手册…");
    try {
        const response=await fetch("/api/upload-pdf?"+new URLSearchParams({filename:file.name}),
            {method:"POST",headers:{"Content-Type":"application/pdf"},body:file});
        const item=await response.json();
        if(!response.ok) throw new Error(item.error || "上传失败");
        manifest.datasheets.push(item);
        if(current===draft) {
            clearSheetEvidence(role); draft[role+"_pdf"]=item.path;
            renderSheetInputs(); scheduleSignoff();
        } else renderSheetInputs();
        notice("upload-status",`已保存 ${item.name}，可在手册列表中选择。`); $("pdf-file").value="";
    } catch(e) {notice("upload-status",e.message,true);}
    finally {$("upload-pdf").disabled=false;}
};
async function extractSheet(role) {
    const {category}=draft, pdf=draft[role+"_pdf"], part=draft[role+"_part"];
    const target=$("sheet-"+role);
    target.textContent="正在从 PDF 提取参数…";
    const current=()=>target.isConnected && pdf===draft[role+"_pdf"] && part===draft[role+"_part"];
    try {
        const sheet=await api("/api/extract",{category,pdf,part_number:part});
        if (!current()) return;
        const rows=Object.entries(sheet.params).map(([name,p])=>{
            const value=p.value ?? [p.min_value,p.max_value].map(v=>v ?? "—").join(" ~ ");
            return [mono(name),`${mono(`${value} ${p.unit}`)}<div class="sub">${esc(p.value_type)}</div>
                <details><summary>条件与引文</summary>${esc(p.condition || "")}${sourceEvidence(p.evidence)}</details>`];
        });
        for (const tier of sheet.rds_on_tiers || []) {
            rows.push([mono(`RDS(on)_max @ VGS=${tier.vgs_test_v} V`),`${mono(`${tier.rds_on_max_mohm} mΩ`)}${sourceEvidence(tier)}`]);
        }
        const pins=Object.entries(sheet.pinout).map(([n,key])=>`${n}=${key}`).join(" · ");
        const thermal=[];
        if (sheet.rtheta_ja_c_per_w!=null) thermal.push(`RθJA ${sheet.rtheta_ja_c_per_w} °C/W`);
        if (sheet.tj_max_c!=null) thermal.push(`TJ_max ${sheet.tj_max_c} °C`);
        const thermalLine=thermal.length ? `<p class="sub">${esc(thermal.join(" · "))}</p>` : "";
        target.innerHTML=`<p class="sub gap">${esc([sheet.manufacturer,sheet.doc_revision,sheet.package,pins].filter(Boolean).join(" · "))}</p>${thermalLine}
            ${table(["手册参数","取值与原厂依据"],rows)}
            ${sheet.missing_fields.length ? `<p class="sub">待补证 ${esc(sheet.missing_fields.join("、"))}</p>` : ""}`;
    } catch (e) { if(current()) target.innerHTML=`<p class="error">${esc(e.message)}</p>`; }
}
function renderConditions() {
    const ldo=draft.category==="ldo", main=ldo?"vin_max_v":"vds_max_v", title=ldo?"VIN_max":"VDS_max";
    const fields=[...parameters[draft.category],["source_note","工况来源"]];
    $("conditions").innerHTML=draft.conditions.map((c,i)=>{
        const extra=fields.map(([key,label])=>{
            const text=key==="channel" || key==="source_note";
            return `<label class="field">${esc(label)}<input data-field="${key}" type="${text?"text":"number"}"
                ${text?"":'step="any"'} placeholder="未声明" value="${esc(c[key])}"></label>`;
        }).join("");
        const max=Math.max(ldo?8:40,Number(c[main]) || 0);
        const taMax=Math.max(105,Number(c.ambient_temp_max_c) || 0);
        const taControl=ldo ? `<div class="field gap">Ta 环境温度上限 · °C（留空时结温待核验）<div class="slider-line">
            <input data-range="ambient_temp_max_c" type="range" min="0" max="${taMax}" step="5" value="${esc(c.ambient_temp_max_c ?? 25)}" aria-label="${esc(c.refdes)} 环境温度 Ta 滑块">
            <input data-field="ambient_temp_max_c" type="number" step="any" placeholder="未启用" value="${esc(c.ambient_temp_max_c)}" aria-label="${esc(c.refdes)} 环境温度 Ta 精确值"></div></div>` : "";
        return `<div class="condition" data-index="${i}"><div class="split">
            <label class="row field" style="display:flex">位号 <input class="ref-input" data-field="refdes" value="${esc(c.refdes)}"></label>
            <button class="button" data-remove="${i}" ${draft.conditions.length===1?"disabled":""}>移除</button></div>
            <div class="field gap">${title} · V<div class="slider-line">
            <input data-range="${main}" type="range" min="0" max="${max}" step="${ldo ? 0.01 : 0.1}" value="${esc(c[main] ?? 0)}" aria-label="${esc(c.refdes)} ${title} 滑块">
            <input data-field="${main}" type="number" step="any" value="${esc(c[main])}" aria-label="${esc(c.refdes)} ${title} 精确值"></div></div>${taControl}
            <details><summary>编辑其他工况与来源</summary><div class="grid-fields">${extra}</div></details></div>`;
    }).join("");
}
function signPayload() {
    const {category,project,orig_pdf,orig_part,cand_pdf,cand_part,conditions}=draft;
    return {category,project,board:draft.board || undefined,orig_pdf,orig_part,cand_pdf,cand_part,conditions,
            manual_overrides:draft.manual_overrides || [],
            require_thermal_check:category==="ldo" && $("strict-thermal").checked};
}
function renderComparison() {
    const {ranking,refdes,per_refdes_recommendations:recommendations}=comparison;
    const actions={REPLACE:"替换",VERIFY_MISSING_EVIDENCE:"保留原件并补证",KEEP_ORIGINAL:"保留原件"};
    const hasPricing=Boolean(comparison.pricing_meta);
    const columns=["排名","厂商","候选料号",...refdes,"通过位号最小裕量"];
    if (comparison.category==="mosfet") columns.push("待复核位号已通过电气项裕量");
    if (hasPricing) columns.push("参考单价(快照)","参考库存(快照)");
    const rows=ranking.map((row,index)=>{
        const active=draft.cand_part.toUpperCase()===row.part_number.toUpperCase() && draft.cand_pdf===row.pdf_path;
        const select=`<button type="button" class="ref" data-candidate="${index}" aria-pressed="${active}"
            aria-label="切换签核候选料为 ${esc(row.part_number)}">${esc(row.part_number)}</button>`;
        const cells=refdes.map(ref=>{
            const cell=row.per_refdes[ref];
            const limits=cell.bottlenecks.map(id=>cell.checks[id].title);
            const power=cell.checks.rds_on_power;
            if (power?.selected_rds_on_tier) limits.push(`RDS(on) @ VGS=${power.selected_rds_on_tier.vgs_test_v} V · ${power.margin ?? "—"} W 裕量`);
            for (const warning of cell.warnings || []) limits.push(warning);
            return resultBadge(cell)+(limits.length?`<span class="sub">${esc(limits.join("、"))}</span>`:"");
        });
        const values=[mono(row.rank),esc(row.manufacturer || "待核实"),select,...cells,mono(row.pass_margin_summary)];
        if (comparison.category==="mosfet") values.push(mono(row.review_margin_summary));
        if (hasPricing) {
            const q=row.quote || {};
            const pText=q.unit_price_cny!=null ? `¥${q.unit_price_cny}`+(row.unit_price_delta_cny!=null?` (${row.unit_price_delta_cny>0?"+":""}${row.unit_price_delta_cny})`:"") : "报价待查";
            const sText=q.stock_qty!=null ? Number(q.stock_qty).toLocaleString() : "—";
            values.push(mono(pText),mono(sText));
        }
        return values;
    });
    const decisions=refdes.map(ref=>{
        const rec=recommendations[ref];
        return [mono(ref),esc(actions[rec.action]),mono(rec.part_number),esc(rec.reason),esc(rec.missing_evidence.join("、") || "—")];
    });
    const details=[];
    for (const row of ranking) for (const ref of refdes) {
        const cell=row.per_refdes[ref];
        for (const id of cell.bottlenecks) {
            const c=cell.checks[id];
            details.push([mono(row.part_number),mono(ref),esc(c.title),badge(c.status),
                [c.reason,c.formula,c.missing_evidence.join("、")].filter(Boolean).map(esc).join("<br>")]);
        }
    }
    const target=$("compare-results");
    const pricingNote=hasPricing ? `<p class="sub">${esc(comparison.pricing_meta.snapshot_notice || "")}</p>` : "";
    target.innerHTML=`<p><strong>全板 BOM 策略</strong>　${esc(comparison.strategy_summary)}</p>
        <p class="sub">${esc(comparison.ranking_rule)} 点击候选行可切换签核料号。</p>${pricingNote}
        <div id="compare-matrix">${table(columns,rows)}</div>
        <h3>逐位号推荐</h3>${table(["位号","动作","料号","依据","待补证项"],decisions)}
        ${details.length?`<details><summary>瓶颈原因与缺证明细</summary>${table(["候选料号","位号","核验项","状态","工程依据"],details)}</details>`:""}`;
    target.hidden=false;
}
$("pricing-mode").onchange=()=>{
    if ($("pricing-mode").value==="custom") { $("pricing-file").click(); }
    $("pricing-badge").textContent=$("pricing-mode").value==="none" ? "未附加报价" :
        $("pricing-mode").value==="custom" ? "已选自定义报价 · 不覆盖安全排序" : "离线快照 · 非实时 · 不覆盖安全排序";
};
$("pricing-file").onchange=async()=>{
    const file=$("pricing-file").files[0];
    if (!file) { $("pricing-mode").value="snapshot"; return; }
    customPricingPayload=await file.text();
    $("pricing-badge").textContent=`自定义报价 ${file.name} · 不覆盖安全排序`;
};
function clearComparison() {
    ++compareVersion;
    comparison=null;
    $("compare-results").hidden=true;
    $("compare-results").replaceChildren();
    $("run-compare").disabled=false;
    notice("compare-state");
}
function pricingPayload() {
    const pricing_mode=$("pricing-mode").value;
    return {pricing_mode,pricing_payload:pricing_mode==="custom" ? customPricingPayload : undefined};
}
$("run-compare").onclick=async()=>{
    if (!draft || ecoBusy) return;
    clearComparison();
    const version=compareVersion;
    const {project}=draft;
    $("run-compare").disabled=true;
    notice("compare-state","正在读取候选手册并逐位号签核…");
    try {
        const payload={...signPayload(),project:project || undefined,...pricingPayload()};
        const response=await api("/api/compare",payload);
        if (version!==compareVersion) return;
        comparison=response;
        renderComparison();
        if (response.unapplied_manual_overrides?.length) {
            notice("manual-status","未应用补证 · "+response.unapplied_manual_overrides.map(x=>x.reason).join("、"),true);
        }
        notice("compare-state",`已比选 ${response.ranking.length} 个候选料，覆盖 ${response.refdes.length} 个位号`);
    } catch(e) {
        if (version===compareVersion) notice("compare-state",e.message,true);
    } finally {
        if (version===compareVersion) $("run-compare").disabled=false;
    }
};
$("compare-results").onclick=e=>{
    const button=e.target.closest("#compare-matrix tbody tr")?.querySelector("[data-candidate]");
    if (!button || !comparison || ecoBusy) return;
    const row=comparison.ranking[Number(button.dataset.candidate)];
    clearSheetEvidence("cand");
    draft.cand_part=row.part_number;
    draft.cand_pdf=row.pdf_path;
    $("compare-matrix").querySelectorAll("[data-candidate]").forEach(b=>pressed(b,b===button));
    renderSheetInputs();
    scheduleSignoff(true);
};
function scheduleSignoff(keepComparison=false) {
    if (draft.overrideScope!==manualStorageKey()) {
        draft.overrideScope=manualStorageKey();
        draft.manual_overrides=loadStoredOverrides();
    }
    if (!keepComparison) clearComparison();
    const version=++revision;
    clearTimeout(timer); live=null; transaction=null;
    $("confirm").checked=false; $("lab-state").textContent="计算中…";
    $("plain-summary-card").hidden=true; $("plain-summary-card").replaceChildren();
    $("verdicts").replaceChildren();
    $("manual-form").hidden=!(draft.manual_overrides || []).length;
    renderApplied();
    $("lab-results").setAttribute("aria-busy","true"); $("guidance").hidden=true;
    $("part-pair").textContent=`${draft.orig_part || "原件"} → ${draft.cand_part || "候选料"}`;
    clearTransaction(); renderPlan();
    if (!draft.orig_pdf || !draft.cand_pdf || !draft.orig_part.trim() || !draft.cand_part.trim() ||
        !draft.conditions.every(c=>c.refdes.trim())) {
        $("lab-state").textContent="待选择手册、完整料号和位号";
        $("lab-results").replaceChildren(); $("lab-results").setAttribute("aria-busy","false"); return;
    }
    timer=setTimeout(async()=>{
        try {
            const response=await api("/api/signoff",signPayload());
            if (version!==revision) return;
            draft.manual_overrides=response.applied_manual_overrides;
            live=response; $("lab-results").setAttribute("aria-busy","false"); $("guidance").hidden=false;
            $("lab-state").textContent=`已核验 ${live.results.length} 个位号`;
            renderResults(); renderPlan();
        } catch(e) {
            if (version!==revision) return;
            $("lab-state").textContent="待核对输入";
            if((draft.manual_overrides || []).length) notice("manual-status",e.message,true);
            $("lab-results").setAttribute("aria-busy","false");
            $("lab-results").innerHTML=`<p class="error">${esc(e.message)}</p>`; renderPlan();
        }
    },150);
}
function renderPlainSummary() {
    const card=$("plain-summary-card");
    if (!live || !live.results || !live.results.length) { card.hidden=true; return; }
    const passItems=live.results.filter(r=>r.status==="PASS");
    const passRefs=passItems.map(r=>r.refdes);
    const hasThermalUnverified=passItems.some(thermalUnverified);
    const rejectRefs=live.results.filter(r=>r.status==="REJECT").map(r=>r.refdes);
    const reviewRefs=live.results.filter(r=>r.status==="MANUAL_REVIEW").map(r=>r.refdes);
    const cand=draft.cand_part || "候选料";
    let headline="", tone="pass";
    if (passRefs.length && !rejectRefs.length && !reviewRefs.length) {
        headline=hasThermalUnverified
            ? `人话结论：${passRefs.join("、")} 9 项电气初筛通过（结温未核验），进入「ECO 沙箱」前建议补充最高环境温度 Ta。`
            : `人话结论：${passRefs.join("、")} 全部电气与热学核验通过，可进入「ECO 沙箱」在隔离副本中预演改板。`;
        if (draft.category==="mosfet") {
            headline=hasThermalUnverified
                ? `${passRefs.join("、")} 通过 25°C 导通电阻初筛，高温降额或高温损耗仍待核验。`
                : `${passRefs.join("、")} 通过所选环境温度下的额定值与导通损耗核验，板级散热仍需复核。`;
        }
        tone=hasThermalUnverified ? "manual_review" : "pass";
    } else if (passRefs.length) {
        const parts=[hasThermalUnverified ? `仅 ${passRefs.join("、")} 电气初筛通过（结温待核）` : `建议仅替换 ${passRefs.join("、")}`];
        if (rejectRefs.length) parts.push(`严禁替换 ${rejectRefs.join("、")}（保留原件）`);
        if (reviewRefs.length) parts.push(`${reviewRefs.join("、")} 需补资料后再定`);
        headline=`人话结论：${parts.join("；")}。`;
        tone="manual_review";
    } else if (rejectRefs.length && !reviewRefs.length) {
        headline=`高危拦截：${rejectRefs.join("、")} 不满足推荐工作边界，必须保留原器件！`;
        tone="reject";
    } else {
        const parts=[];
        if (rejectRefs.length) parts.push(`严禁替换 ${rejectRefs.join("、")}（参数越限/不兼容）`);
        if (reviewRefs.length) parts.push(`${reviewRefs.join("、")} 缺关键证据暂不放行，请先人工核对`);
        headline=`人话结论：${parts.join("；")}，当前全部暂留原件。`;
        tone=rejectRefs.length?"reject":"manual_review";
    }
    const bullets=live.results.map(r=>{
        const rej=r.checks.find(c=>c.status==="REJECT");
        const rev=r.checks.find(c=>c.status==="MANUAL_REVIEW");
        if (r.status==="REJECT" && rej) {
            if (rej.check_id==="board_provenance") return `<strong>${esc(r.refdes)}（原件溯源拦截）</strong>：${esc(rej.reason)}`;
            if (rej.check_id==="vin_rec_max") return `<strong>${esc(r.refdes)}（红灯拦截）</strong>：板上输入电压超出候选芯片推荐工作上限（裕量 ${esc(rej.margin)} ${esc(rej.unit)}），切勿把绝对最大值当长期耐压，强行换料存在超规格失效风险。`;
            if (rej.check_id==="thermal_tj") return `<strong>${esc(r.refdes)}（高温拦截）</strong>：按原厂热阻与当前环境温度估算，稳态结温将超过推荐工作上限（裕量 ${esc(rej.margin)} ${esc(rej.unit)}），存在过热失效或热关断风险，必须拦截！`;
            if (rej.check_id==="vds_max") return `<strong>${esc(r.refdes)}（耐压拦截）</strong>：总线电压超出候选管最高耐压（裕量 ${esc(rej.margin)} ${esc(rej.unit)}），换上去存在击穿风险，必须保留原件。`;
            return `<strong>${esc(r.refdes)}（红灯拦截）</strong>：${esc(rej.title)} 不达标（${esc(rej.reason)}），保留原器件。`;
        }
        if (r.status==="MANUAL_REVIEW" && rev) {
            const miss=rev.missing_evidence.length?`（缺 ${esc(rev.missing_evidence.join("、"))}）`:"";
            return `<strong>${esc(r.refdes)}（黄灯待核）</strong>：${esc(rev.title)} 缺少可靠原厂/板级依据${miss}，工具拒绝猜测，补齐后可自动复算。`;
        }
        if (draft.category==="mosfet") {
            const scope=thermalUnverified(r) ? "25°C初筛通过，仍需核对高温降额与导通损耗。" : "额定值与导通损耗核验通过，仍需核对板级散热。";
            return `<strong>${esc(r.refdes)}</strong> · ${scope}`;
        }
        if (r.thermal_evaluated===false && r.max_safe_ambient_c!=null) {
            return `<strong>${esc(r.refdes)}（PASS · 仅电气）</strong>：9 项电气边界全过；但未填环境温度上限，按原厂热阻反推最高允许环温仅 <strong>${esc(r.max_safe_ambient_c)} °C</strong>，建议拖动左侧 Ta 温度滑块确认散热。`;
        }
        return `<strong>${esc(r.refdes)}（绿灯放行）</strong>：电气与工况指标全部达标，可点击顶部「ECO 沙箱」先做副本预演。`;
    });
    card.className=`plain-summary ${tone}`;
    card.innerHTML=`<p class="plain-title">${esc(headline)}</p><ul>${bullets.map(b=>`<li>${b}</li>`).join("")}</ul>`;
    card.hidden=false;
}
function renderResults() {
    renderPlainSummary();
    renderManualForm();
    $("verdicts").innerHTML=live.results.map((r,index)=>{
        const failed=r.checks.find(c=>c.status==="REJECT" && c.margin!=null);
        const limit=failed || r.checks.find(c=>c.check_id===(draft.category==="ldo"?"vin_rec_max":"vds_max"));
        const margin=limit?.margin;
        const text=margin==null ? "" : `${margin>0?"+":""}${margin} ${limit.unit}`;
        return `<button class="button" data-result="${index}" aria-label="${esc(r.refdes)} 核验详情">
            ${mono(r.refdes)} ${resultBadge(r)} ${mono(text)}</button>`;
    }).join("");
    $("lab-results").innerHTML=live.results.map((r,index)=>{
        const checks=r.checks.map(c=>{
            const open=c.status!=="PASS" || ["vin_rec_max","vds_max","thermal_tj","rds_on_power","board_provenance"].includes(c.check_id);
            return `<details class="check" ${open?"open":""}><summary>${esc(c.title)} ${badge(c.status)}</summary>
                ${c.formula?`<code class="formula">${esc(c.formula)}</code>`:""}<p class="sub">${esc(c.reason)}</p>
                ${c.missing_evidence.length?`<p class="sub">待补证 ${esc(c.missing_evidence.join("、"))}</p>`:""}
                ${c.evidence.map(sourceEvidence).join("")}</details>`;
        }).join("");
        return `<article id="result-${index}" tabindex="-1" class="card result ${statuses.includes(r.status)?r.status.toLowerCase():""}"><div class="card-head">
            <div class="split"><h3>${esc(r.refdes)}</h3>${resultBadge(r)}</div>
            ${r.warnings.map(w=>`<p class="thermal-warning" role="note">${esc(w)}</p>`).join("")}
            <p class="sub">${esc([r.supply_net,r.output_net].filter(Boolean).join(" → "))}</p><p>${esc(r.summary)}</p></div>${checks}</article>`;
    }).join("");
    const guidance=live.manual_rework_guidance;
    $("guidance").innerHTML=guidance.length?`<article class="card padded"><h2>人工改版指引</h2>${guidance.map(g=>
        `<div class="guidance"><strong>${esc(g.refdes)} · ${esc(g.issue)}</strong><p>${esc(g.action)}</p></div>`).join("")}</article>`:"";
}
const manualFields={
    ldo:{pinout:"逐脚编号与功能",cout_min_uf:"有效输出电容下限 (µF)",cout_nominal_min_uf:"标称电容下限 (µF)",
         tj_min:"推荐结温下限 (°C)",tj_max:"推荐结温上限 (°C)",rtheta_ja:"封装热阻上限 (°C/W)",
         vin_rec_min:"推荐输入下限 (V)",vin_rec_max:"推荐输入上限 (V)",vin_abs_max:"绝对最大输入 (V)",
         vout_nom:"额定输出 (V)",iout_max:"推荐输出电流上限 (mA)",ven_ih_min:"EN 高电平下限 (V)",ven_il_max:"EN 低电平上限 (V)"},
    mosfet:{pinout:"逐脚编号与功能",rds_on_max_mohm:"指定栅压的保证电阻上限 (mΩ)",
            vds_max:"漏源耐压上限 (V)",vgs_max:"栅源耐压上限 (V)",vgs_th_max:"开启阈值上限 (V)"}
};
function manualFieldChanged() {
    const field=$("manual-field").value;
    $("pin-example").hidden=field!=="pinout" || draft.category!=="mosfet";
    $("manual-gate-label").hidden=field!=="rds_on_max_mohm";
    $("manual-gate").required=field==="rds_on_max_mohm";
    $("manual-value").type=field==="pinout"?"text":"number"; $("manual-value").step="any";
    $("manual-value").placeholder=field==="pinout"?"1=功能,2=功能,…":"输入已核对的数值";
}
function renderApplied() {
    $("manual-applied").innerHTML=(draft.manual_overrides || []).map((item,i)=>
        `<div class="row">${mono(item.target+"."+item.field)} ${esc(item.reviewer || "")} · ${esc(item.note)} <button class="button" type="button" data-undo="${i}">撤回</button></div>`).join("");
}
function renderManualForm() {
    const gaps=[...new Set(live.results.flatMap(r=>r.checks.filter(c=>c.status==="MANUAL_REVIEW").flatMap(c=>c.missing_evidence)))];
    const fields=manualFields[draft.category];
    $("manual-form").hidden=!gaps.length && !(draft.manual_overrides || []).length;
    $("manual-gaps").textContent=gaps.length?"待核字段 "+gaps.join("、")+"。condition 字段请在位号工况中填写。":"本次补证已计入签核并持久化至本地浏览器，可导出给 CLI --manual-evidence 复用。";
    $("manual-field").innerHTML=Object.entries(fields).map(([key,label])=>`<option value="${esc(key)}">${esc(key)} · ${esc(label)}</option>`).join("");
    for(const gap of gaps) {
        const [role,raw]=gap.split(/[.\s]/);
        const field=raw==="rds_on_tiers"?"rds_on_max_mohm":raw;
        if(["original","candidate"].includes(role) && Object.hasOwn(fields,field)) {
            $("manual-target").value=role; $("manual-field").value=field; break;
        }
    }
    notice("manual-status"); manualFieldChanged(); renderApplied();
}
$("manual-field").onchange=()=>{$("manual-value").value="";manualFieldChanged();};
$("pin-example").onclick=()=>{$("manual-value").value="1=G,2=S,3=D";$("manual-note").focus();};
$("manual-applied").onclick=e=>{
    if(e.target.dataset.undo===undefined) return;
    draft.manual_overrides.splice(Number(e.target.dataset.undo),1); saveStoredOverrides(); scheduleSignoff();
};
$("export-manual").onclick=()=>{
    const data=JSON.stringify({manual_overrides:draft.manual_overrides || []},null,2);
    const url=URL.createObjectURL(new Blob([data],{type:"application/json"}));
    const link=document.createElement("a"); link.href=url; link.download="manual-evidence.json"; link.click();
    setTimeout(()=>URL.revokeObjectURL(url),1000);
    notice("manual-status","已导出人工补证 JSON，可用于 CLI --manual-evidence。");
};
let manualImportVersion=0;
async function validateAndStoreOverrides(items,request) {
    const scope=manualStorageKey(), version=revision;
    const checked=await api("/api/signoff",{...signPayload(),manual_overrides:items});
    if (request!==manualImportVersion || scope!==manualStorageKey() || version!==revision) {
        throw new Error("工况或补证已变化，本次导入已取消。");
    }
    draft.manual_overrides=checked.applied_manual_overrides;
    saveStoredOverrides();
    scheduleSignoff();
}
$("import-manual").onclick=()=>$("import-manual-file").click();
$("import-manual-file").onchange=async()=>{
    const file=$("import-manual-file").files[0]; if (!file) return;
    const scope=manualStorageKey(), version=revision, request=++manualImportVersion;
    try {
        const parsed=JSON.parse(await file.text());
        const items=Array.isArray(parsed)?parsed:parsed.manual_overrides;
        if (!Array.isArray(items)) throw new Error("JSON 须为数组或含 manual_overrides 数组");
        if (version!==revision || scope!==manualStorageKey() || request!==manualImportVersion) return;
        await validateAndStoreOverrides(items,request);
        if (request!==manualImportVersion || scope!==manualStorageKey()) return;
        notice("manual-status",`已导入 ${items.length} 条补证记录并重新签核。`);
    } catch(err) { notice("manual-status",err.message,true); }
    finally { $("import-manual-file").value=""; }
};
$("manual-form").onsubmit=async e=>{
    e.preventDefault();
    const target=$("manual-target").value, field=$("manual-field").value, note=$("manual-note").value.trim();
    const reviewer=$("manual-reviewer").value.trim(), pageRaw=$("manual-page").value.trim();
    const raw=$("manual-value").value.trim();
    try {
        if(!reviewer) throw new Error("请填写核对人 reviewer。");
        if(note.length<6 || !raw) throw new Error("请填写核对值及至少 6 个字符的核对说明。");
        let value=Number(raw);
        if(field==="pinout") {
            value={};
            for(const term of raw.split(/[,，]/)) {
                const match=term.trim().match(/^([1-9]\d*)\s*=\s*([^=,，]+)$/);
                if(!match || Object.hasOwn(value,match[1])) throw new Error("请按 1=功能,2=功能 填写，每个脚号仅出现一次。");
                value[match[1]]=match[2].trim();
            }
        } else if(!Number.isFinite(value)) throw new Error("请输入有限数值。");
        const item={target,field,value,note,reviewer,verified_at:new Date().toISOString().replace(/\.\d+Z$/,"Z"),
                    part_number:target==="original"?draft.orig_part:draft.cand_part};
        if(pageRaw) {
            const pNum=Number(pageRaw);
            if(!Number.isInteger(pNum) || pNum<1) throw new Error("原厂页码需为大于等于 1 的整数。");
            item.page=pNum;
        }
        if(field==="rds_on_max_mohm") item.vgs_test_v=Number($("manual-gate").value);
        const items=[...(draft.manual_overrides || []).filter(x=>x.target!==target || x.field!==field),item];
        await validateAndStoreOverrides(items,++manualImportVersion);
        $("manual-note").value=""; $("manual-value").value=""; $("manual-page").value="";
    } catch(err) {notice("manual-status",err.message,true);}
};
$("strict-thermal").onchange=()=>scheduleSignoff();
function switchCategory(mode) {
    if(mode==="generic") { selectMode("generic"); return; }
    if(!draft || draft.id!=="custom") {selectMode(mode);return;}
    const {project,board}=draft;
    selectMode(mode,"custom");
    draft.project=project; draft.board=board; $("lab-project").value=project; $("lab-board").value=board || "";
    scheduleSignoff();
}
$("mode-ldo").onclick=()=>switchCategory("ldo"); $("mode-mosfet").onclick=()=>switchCategory("mosfet"); $("mode-generic").onclick=()=>switchCategory("generic");
function renderGenericPanel() {
    const presets=manifest.generic_presets || [];
    $("pdf-search-select").innerHTML='<option value="">选择原厂 PDF</option>'+options(manifest.datasheets);
    for (const id of ["generic-orig-pdf","generic-cand-pdf"]) {
        const old=$(id).value;
        $(id).innerHTML='<option value="">仅结构化声明</option>'+options(manifest.datasheets);
        $(id).value=old;
    }
    if (!presets.length) return;
    if (!$("generic-preset").options.length) {
        $("generic-preset").innerHTML=presets.map(p=>`<option value="${esc(p.id)}">${esc(p.label)}</option>`).join("");
    }
    if (!genericDraft) loadGenericPreset(presets[0].id);
}
function loadGenericPreset(id) {
    const p=(manifest.generic_presets || []).find(x=>x.id===id) || manifest.generic_presets?.[0];
    if (!p) return;
    genericDraft=JSON.parse(JSON.stringify(p));
    for (const id of ["generic-orig-json","generic-cand-json","generic-orig-pdf","generic-cand-pdf"]) $(id).value="";
    $("generic-preset").value=p.id;
    $("generic-note").textContent=`${p.original_sheet.part_number} → ${p.candidate_sheet.part_number} · ${p.note || ""}`;
    $("generic-refdes").value=genericDraft.condition.refdes || "U10";
    renderGenericConstraints();
    runGenericSignoff();
}
function renderGenericConstraints() {
    if (!genericDraft) return;
    $("generic-constraints").innerHTML=genericDraft.condition.constraints.map((c,i)=>`<div class="card padded stack">
        <div class="grid3">
            <label class="field">参数键<input data-gidx="${i}" data-gfield="param_key" value="${esc(c.param_key)}"></label>
            <label class="field">中文标题<input data-gidx="${i}" data-gfield="title" value="${esc(c.title)}"></label>
            <label class="field">约束方向<select data-gidx="${i}" data-gfield="operator">
                <option value="max_le" ${c.operator==="max_le"?"selected":""}>板上 ≤ 手册上限 (max_le)</option>
                <option value="min_ge" ${c.operator==="min_ge"?"selected":""}>板上 ≥ 手册下限 (min_ge)</option>
                <option value="capability_ge" ${c.operator==="capability_ge"?"selected":""}>保证能力 ≥ 板上要求 (capability_ge)</option>
                <option value="eq" ${c.operator==="eq"?"selected":""}>精确相等 (eq)</option>
            </select></label>
        </div>
        <div class="grid3">
            <label class="field">板上工况值<input data-gidx="${i}" data-gfield="board_value" type="number" step="any" value="${esc(c.board_value)}"></label>
            <label class="field">物理单位 (SI 自动换算)<input data-gidx="${i}" data-gfield="unit" value="${esc(c.unit)}" placeholder="V / mV / A / mA / MHz / kHz"></label>
            <label class="field">绝对上限参数键（可选）<input data-gidx="${i}" data-gfield="abs_max_param_key" value="${esc(c.abs_max_param_key || "")}"></label>
            <div style="align-self:end"><button type="button" class="button" data-gremove="${i}">移除约束</button></div>
        </div></div>`).join("");
}
let genericVersion=0, genericTimer;
function invalidateGeneric() {
    clearTimeout(genericTimer);
    $("generic-state").textContent="旧结果已过期，等待重新核验";
    $("generic-results").replaceChildren();
    return ++genericVersion;
}
function scheduleGeneric() {
    const version=invalidateGeneric();
    genericTimer=setTimeout(()=>runGenericSignoff(version),160);
}
$("generic-refdes").oninput=scheduleGeneric;
for (const id of ["generic-orig-pdf","generic-cand-pdf"]) $(id).onchange=scheduleGeneric;
for (const id of ["generic-orig-json","generic-cand-json"]) $(id).onchange=invalidateGeneric;
$("generic-import").onclick=async()=>{
    const version=invalidateGeneric();
    try {
        const files=[$("generic-orig-json").files[0],$("generic-cand-json").files[0]];
        if (!files.every(Boolean)) throw new Error("请分别选择原件和候选的 JSON 文件。");
        const [original_sheet,candidate_sheet]=await Promise.all(files.map(async file=>JSON.parse(await file.text())));
        if (version!==genericVersion) return;
        if (!original_sheet?.part_number || !candidate_sheet?.part_number) throw new Error("两份规格都需包含 part_number。");
        genericDraft={original_sheet,candidate_sheet,condition:{refdes:$("generic-refdes").value,constraints:[]}};
        $("generic-preset").selectedIndex=-1;
        $("generic-orig-json").value=""; $("generic-cand-json").value="";
        $("generic-note").textContent=[original_sheet.part_number,candidate_sheet.part_number].join(" → ")+" · 用户 JSON，请添加板上约束。";
        renderGenericConstraints();
        runGenericSignoff();
    } catch(e) {
        if (version===genericVersion) $("generic-state").textContent=e.message;
    }
};
async function runGenericSignoff(version=invalidateGeneric()) {
    if (!genericDraft || version!==genericVersion) return;
    if ($("generic-orig-json").files.length || $("generic-cand-json").files.length) {
        $("generic-state").textContent="新文件尚未导入，请选择两份规格并点击导入";
        return;
    }
    genericDraft.condition.refdes=$("generic-refdes").value.trim();
    $("generic-state").textContent="计算中…";
    try {
        const sources=genericDraft.id ? {preset:genericDraft.id} :
            {original_sheet:genericDraft.original_sheet,candidate_sheet:genericDraft.candidate_sheet};
        const res=await api("/api/generic-signoff",{...sources,condition:genericDraft.condition,
            orig_pdf:$("generic-orig-pdf").value || undefined,cand_pdf:$("generic-cand-pdf").value || undefined});
        if (version!==genericVersion) return;
        $("generic-state").textContent=(res.evidence_origin==="synthetic_demo" ? "模拟演示数据，非真实原厂手册" :
            res.evidence_origin==="pdf_grounded" ? "已按两份 PDF 回查引文" :
            res.evidence_origin==="demo_preset" ? "预设脚序转录" : "用户 JSON，证据未全部回查");
        $("generic-results").innerHTML=res.results.map(r=>{
            const checks=r.checks.map(c=>`<details class="check" open><summary>${esc(c.title)} ${badge(c.status)}</summary>
                ${c.formula?`<code class="formula">${esc(c.formula)}</code>`:""}<p class="sub">${esc(c.reason)}</p>
                ${c.missing_evidence.length?`<p class="sub">待补证 ${esc(c.missing_evidence.join("、"))}</p>`:""}
                ${c.evidence.map(sourceEvidence).join("")}</details>`).join("");
            return `<article class="card result ${statuses.includes(r.status)?r.status.toLowerCase():""}"><div class="card-head">
                <div class="split"><h3>${esc(r.refdes)} · ${esc(r.original_part)} → ${esc(r.candidate_part)}</h3>${badge(r.status)}</div>
                <p>${esc(r.summary)}</p></div>${checks}</article>`;
        }).join("");
    } catch(e) {
        if (version!==genericVersion) return;
        $("generic-state").textContent="核验失败";
        $("generic-results").innerHTML=`<p class="error">${esc(e.message)}</p>`;
    }
}
$("generic-preset").onchange=e=>loadGenericPreset(e.target.value);
$("generic-add-con").onclick=()=>{
    if (!genericDraft) return;
    genericDraft.condition.constraints.push({param_key:"vin_rec_max",title:"新增电气约束",operator:"max_le",board_value:5.0,unit:"V"});
    renderGenericConstraints(); scheduleGeneric();
};
$("generic-constraints").addEventListener("input",e=>{
    const idx=e.target.dataset.gidx, f=e.target.dataset.gfield;
    if (idx===undefined || !f || !genericDraft) return;
    const item=genericDraft.condition.constraints[Number(idx)];
    item[f]=f==="board_value" ? (e.target.value===""?null:Number(e.target.value)) : e.target.value;
    scheduleGeneric();
});
$("generic-constraints").onclick=e=>{
    if (e.target.dataset.gremove===undefined || !genericDraft) return;
    genericDraft.condition.constraints.splice(Number(e.target.dataset.gremove),1);
    renderGenericConstraints(); scheduleGeneric();
};
$("generic-run").onclick=()=>runGenericSignoff();
$("run-pdf-search").onclick=async()=>{
    const pdf=$("pdf-search-select").value, terms=$("pdf-search-terms").value.trim();
    if (!pdf) { $("pdf-search-results").innerHTML='<p class="error">请先选择一个原厂 PDF。</p>'; return; }
    $("pdf-search-results").textContent="正在检索原厂 PDF 证据…";
    try {
        const res=await api("/api/pdf-search",{pdf,query_terms:terms || undefined,max_pages:4});
        if (!res.ok) throw new Error(res.error || "检索失败");
        if (!res.returned_pages.length) { $("pdf-search-results").textContent="未命中关键词"; return; }
        $("pdf-search-results").innerHTML=`<p class="sub">共 ${res.page_count} 页，命中页码：${esc(res.returned_pages.join(", "))}</p>`
            + res.pages.map(pg=>`<details class="check" open><summary>第 ${pg.page} 页 · 关键词：${esc((pg.matched_keywords || []).slice(0,6).join("、"))}</summary>
                <pre style="white-space:pre-wrap;font-size:12px;margin:8px 0 0;max-height:220px;overflow:auto">${esc(pg.text.slice(0,900))}</pre></details>`).join("");
    } catch(e) { $("pdf-search-results").innerHTML=`<p class="error">${esc(e.message)}</p>`; }
};
$("preset").onchange=e=>selectMode(draft.category,e.target.value);
$("restore-preset").onclick=()=>selectMode(draft.category,$("preset").value);
$("verdicts").onclick=e=>{
    const button=e.target.closest("[data-result]");
    if (button) {
        const result=$("result-"+button.dataset.result);
        result.focus({preventScroll:true}); result.scrollIntoView({block:"start"});
    }
};
$("lab-project").onchange=e=>{
    const project=e.target.value; selectMode(draft.category,"custom");
    draft.project=project; $("lab-project").value=project; scheduleSignoff();
};
$("lab-board").onchange=e=>{draft.board=e.target.value.trim(); $("draft-sources").replaceChildren(); scheduleSignoff();};
$("draft-from-topology").onclick=async()=>{
    const button=$("draft-from-topology"), sources=$("draft-sources"), version=revision;
    const refdes=draft.conditions.map(c=>c.refdes.trim()).filter(Boolean);
    button.disabled=true;
    try {
        const data=await api("/api/draft-conditions",{project:draft.project,board:draft.board || undefined,category:draft.category,refdes:refdes.length?refdes:undefined});
        if(version!==revision) return;
        if(!data.drafts.length) throw new Error("工程内没有可生成工况草案的位号");
        draft.conditions=data.conditions;
        sources.innerHTML=data.drafts.map(d=>`<div class="padded"><strong>${esc(d.refdes)} 草案来源</strong>
            ${Object.values(d.inferred_fields).map(s=>`<div>${esc(s)}</div>`).join("")}
            <div class="sub">待确认：${esc(d.unconfirmed_fields.join("、"))}</div></div>`).join("");
        renderConditions(); scheduleSignoff();
    } catch(e) {if(version===revision) sources.textContent=e.message;}
    finally {button.disabled=false;}
};
$("sheet-inputs").addEventListener("input",e=>{
    const key=e.target.dataset.setting; if (!key) return;
    clearSheetEvidence(key.split("_")[0]);
    draft[key]=e.target.value; $("sheet-"+key.split("_")[0]).replaceChildren();
    if (comparison && key.startsWith("cand_")) renderComparison();
    scheduleSignoff(key.startsWith("cand_"));
});
$("sheet-inputs").onclick=e=>{if(e.target.dataset.extract) extractSheet(e.target.dataset.extract);};
$("conditions").addEventListener("input",e=>{
    const input=e.target, field=input.dataset.range || input.dataset.field;
    if (!field) return;
    const group=input.closest("[data-index]"), condition=draft.conditions[Number(group.dataset.index)];
    const numeric=input.type==="range" || input.type==="number";
    condition[field]=numeric ? (input.value===""?null:Number(input.value)) : input.value;
    const preset=manifest.presets.find(p=>p.id===draft.id);
    if (field!=="source_note" && preset?.conditions.some(c=>c.source_note===condition.source_note)) {
        condition.source_note="工作台手动声明";
        group.querySelector('[data-field="source_note"]').value=condition.source_note;
    }
    if (input.dataset.range) group.querySelector(`[data-field="${field}"]`).value=input.value;
    else if (numeric) {
        const range=group.querySelector(`[data-range="${field}"]`);
        if (range) {if(condition[field]>Number(range.max)) range.max=input.value; range.value=input.value || 0;}
    }
    scheduleSignoff();
});
$("add-ref").onclick=()=>{
    draft.conditions.push({refdes:"",source_note:"user_declared"}); renderConditions();
    $("conditions").lastElementChild.querySelector("[data-field=refdes]").focus(); scheduleSignoff();
};
$("conditions").onclick=e=>{
    if (!e.target.hasAttribute("data-remove")) return;
    draft.conditions.splice(Number(e.target.dataset.remove),1); renderConditions(); scheduleSignoff();
};
function ecoActions() {
    const checked = transaction?.dry_run && transaction.report.precheck_clean && !transaction.report.rolled_back &&
        transaction.plan.replace.length>0 && transaction.report.diffs.original_digest_unchanged===true;
    $("dry-run").disabled=ecoBusy || !live;
    $("candidate-lcsc").disabled=ecoBusy;
    $("export-bom").disabled=ecoBusy || !live;
    $("confirm").disabled=ecoBusy || !checked;
    $("commit").disabled=ecoBusy || !checked || !$("confirm").checked;
}
function clearTransaction() {
    $("assertions").textContent="运行预检后显示各项验证状态。";
    $("bom-diff").textContent="预检显示计划拆分，写盘后显示重开的实测 BOM。";
    $("eco-report").hidden=true; $("eco-report").open=false;
    $("eco-frame").removeAttribute("srcdoc"); notice("eco-status");
}
function renderPlan() {
    if (!draft) return;
    const project=draft.project.split("/").pop() || "请选择签核工程";
    let content=`<p>${mono(project)}</p><p class="sub">${esc(draft.orig_part)} → ${esc(draft.cand_part)}</p>`;
    if (live) {
        const replace=live.results.filter(r=>r.status==="PASS").map(r=>r.refdes);
        const preserve=live.results.filter(r=>r.status!=="PASS").map(r=>r.refdes);
        content+=`<dl class="kv"><div><dt>计划替换</dt><dd>${esc(replace.join("、") || "无")}</dd></div>
            <div><dt>保留原件</dt><dd>${esc(preserve.join("、") || "无")}</dd></div></dl>`;
    } else content+='<p class="notice">等待当前工况完成签核。</p>';
    $("eco-plan").innerHTML=content; ecoActions();
}
function renderTransaction(data) {
    const {report}=data;
    const measured=data.bom_after!==null, after=data.bom_after || data.bom_planned;
    const parts=Array.from(new Set([...Object.keys(data.bom_before),...Object.keys(after)]));
    const bomRows=parts.map(part=>{
        const beforeRefs=(data.bom_before[part] || []).join(", "), afterRefs=(after[part] || []).join(", ");
        return {changed:beforeRefs!==afterRefs,cells:[mono(part),mono(beforeRefs || "—"),mono(afterRefs || "—")]};
    }).sort((a,b)=>Number(b.changed)-Number(a.changed));
    $("assertions").innerHTML=table(["核验项","状态"],data.assertions.map(a=>[esc(a.label),badge(a.status)]));
    $("bom-diff").innerHTML=table(["BOM 分组","改前位号",measured?"改后位号 · 重开实测":"计划位号 · 待验证"],bomRows.map(r=>r.cells));
    const outcome=data.dry_run ? (report.rolled_back ? "预检已拦截" : "Dry-Run 预检完成") :
        (report.success ? "沙箱写盘与重开验证完成" : "事务已中止");
    $("eco-status").innerHTML=`<strong>${esc(outcome)}</strong>${[...report.errors,...report.warnings].map(m=>`<p>${esc(m)}</p>`).join("")}
        ${report.sandbox_project_dir?`<p>工作副本 ${mono(report.sandbox_project_dir)}</p>`:""}`;
    $("eco-frame").srcdoc=data.html; $("eco-report").hidden=false;
}
async function runEco(dry) {
    if (ecoBusy || !live || (!dry && $("commit").disabled)) return;
    const version=revision, confirmed=!dry && $("confirm").checked;
    ecoBusy=true; transaction=null; $("confirm").checked=false; $("lab").inert=true;
    clearTransaction(); ecoActions();
    notice("eco-status",dry?"正在复制工程并执行预检…":"正在沙箱内执行 ECO 与重开审计…");
    try {
        const data=await api("/api/eco",{...signPayload(),candidate_lcsc:$("candidate-lcsc").value.trim() || undefined,dry_run:dry,confirmed});
        if (version!==revision) return;
        transaction=data; renderTransaction(data);
    } catch(e) {
        if (version===revision) notice("eco-status",e.message,true);
    } finally {
        ecoBusy=false; $("lab").inert=false; ecoActions();
    }
}
$("dry-run").onclick=()=>runEco(true); $("confirm").onchange=ecoActions; $("commit").onclick=()=>runEco(false);
$("candidate-lcsc").oninput=()=>{transaction=null;$("confirm").checked=false;clearTransaction();ecoActions();};
$("export-bom").onclick=async()=>{
    const button=$("export-bom"); button.disabled=true;
    try {
        const response=await fetch("/api/export-bom-csv",{method:"POST",headers:{"Content-Type":"application/json"},
            body:JSON.stringify({...signPayload(),...pricingPayload(),candidate_lcsc:$("candidate-lcsc").value.trim() || undefined,
                                 eco_receipt:transaction?.eco_receipt})});
        if(!response.ok) throw new Error((await response.json()).error);
        const url=URL.createObjectURL(await response.blob()), link=document.createElement("a");
        link.href=url; link.download="lcsc-bom.csv"; link.click(); setTimeout(()=>URL.revokeObjectURL(url),1000);
        notice("eco-status",transaction?"已按本次 ECO 结果导出全板配单 CSV。":"已导出当前签核计划的全板配单 CSV。");
    } catch(e) {notice("eco-status",e.message,true);}
    finally {ecoActions();}
};
const archiveNames = {
    case1_dual_ldo_eco:"Case 1 · 双 LDO",
    case2_dual_mosfet_eco:"Case 2 · 双 MOSFET · 历史真机",
    case3_heldout_domestic_ldo:"Case 3 · 国产 LDO"
};
function archiveTitle(report) {
    const name=archiveNames[report.path.split("/").at(-2)];
    if (!name) return report.name;
    if (/eco_audit/i.test(report.name)) return name+" 沙箱 ECO";
    if (/signoff/i.test(report.name)) return name+" 留出签核";
    return name+" · "+report.name;
}
function showReport(url) {
    const report=manifest.reports.find(r=>r.url===url);
    archiveSelection=report?.url || "";
    const frame=$("archive-frame"), open=$("archive-open");
    frame.hidden=open.hidden=!report;
    if (report) {
        if (frame.getAttribute("src")!==url) frame.src=url;
        open.href=url; $("archive-title").textContent=archiveTitle(report);
    } else {
        frame.removeAttribute("src"); open.removeAttribute("href"); $("archive-title").textContent="报告预览";
    }
    $("archive-list").querySelectorAll("button").forEach(b=>pressed(b,b.dataset.report===archiveSelection));
}
function renderGallery() {
    const pairs=new Map(), other=[];
    for (const asset of manifest.assets) {
        const match=asset.name.match(/^case(\d+)_(sch|pcb)_(before|after(?:_eco)?)\.[^.]+$/i);
        if (!match) { other.push(asset); continue; }
        const [,index,view,stage]=match;
        const key=asset.path.slice(0,-asset.name.length)+index+"/"+view.toLowerCase();
        if (!pairs.has(key)) pairs.set(key,{index:Number(index),view:view.toLowerCase(),images:[]});
        pairs.get(key).images.push({asset,before:stage.toLowerCase()==="before"});
    }
    function figure(asset,label) {
        return `<figure><a href="${esc(asset.url)}" target="_blank" rel="noopener"><img loading="lazy" decoding="async"
            src="${esc(asset.url)}" alt="${esc(asset.name)}"></a><figcaption>${esc(label)}</figcaption></figure>`;
    }
    const groups=Array.from(pairs.values()).sort((a,b)=>a.index-b.index || b.view.localeCompare(a.view));
    const paired=groups.map(group=>{
        const title="Case "+group.index+" · "+(group.view==="sch"?"原理图":"PCB");
        const images=group.images.sort((a,b)=>Number(b.before)-Number(a.before));
        return `<section class="comparison"><h3>${esc(title)}</h3><div class="grid2">${images.map(({asset,before})=>
            figure(asset,before?"改前 · 原工程":"改后 · ECO 副本")).join("")}</div></section>`;
    }).join("");
    const single=other.map(a=>figure(a,a.path.slice("docs/assets/".length))).join("");
    $("gallery").innerHTML=paired || single ? `<div class="gallery paired-gallery">${paired}${single}</div>` : empty("docs/assets/ 中暂无归档图片。");
}
function renderArchive() {
    const reports=manifest.reports.slice().sort((a,b)=>Number(/^eco_audit/i.test(b.name))-Number(/^eco_audit/i.test(a.name)));
    $("archive-count").textContent=`${manifest.reports.length} 份`;
    $("asset-count").textContent=`${manifest.assets.length} 张`;
    $("archive-list").innerHTML=reports.length ? reports.map(r=>
        `<button class="archive-item" data-report="${esc(r.url)}"><strong>${esc(archiveTitle(r))}</strong>
        <span>${esc(r.path.slice("reports/showcase/".length))}</span></button>`).join("") : empty("reports/showcase/ 中暂无 HTML 报告。");
    renderGallery();
    const selectedReport=reports.find(r=>r.url===archiveSelection) || reports[0];
    showReport(selectedReport?.url);
}
$("archive-list").onclick=e=>{
    const button=e.target.closest("[data-report]"); if (button) showReport(button.dataset.report);
};
$("refresh-archive").onclick=async()=>{
    const button=$("refresh-archive"); button.disabled=true;
    try {
        const data=await api("/api/overview");
        manifest.reports=data.reports; manifest.assets=data.assets; $("archive-frame").removeAttribute("src");
        renderArchive(); $("global-error").hidden=true;
    } catch (e) { globalError(e); } finally { button.disabled=false; }
};
async function runFrontierBranch(mode) {
    notice("fr-branch-status","正在沿真实 .eprj3 电源支路执行联合约束求解…");
    try {
        const conds = mode === "cap"
            ? [{refdes:"U3",vin_min_v:4.5,vin_max_v:5.25,vout_expected_v:3.3,iout_max_ma:220,en_high_min_v:1.8,en_low_max_v:0.15,cout_nominal_uf:0.47,cout_effective_uf:0.30,source_note:"workbench_undersized_cout_demo"}]
            : [{refdes:"U3",vin_min_v:4.5,vin_max_v:5.25,vout_expected_v:3.3,iout_max_ma:220,en_high_min_v:1.8,en_low_max_v:0.15,cout_nominal_uf:2.2,cout_effective_uf:1.4,source_note:"case1_u3"},
               {refdes:"U7",vin_min_v:4.5,vin_max_v:5.80,vout_expected_v:3.3,iout_max_ma:220,en_high_min_v:1.8,en_low_max_v:0.15,cout_nominal_uf:2.2,cout_effective_uf:1.4,ambient_temp_max_c:25,source_note:"case1_u7"}];
        const data = await api("/api/branch-solve",{preset:"case1",conditions:conds});
        notice("fr-branch-status",`求解完成：工程 ${data.project_name}（${data.original_part} → ${data.candidate_part}）`);
        $("fr-branch-out").innerHTML = data.solutions.map(s => {
            const periph = (s.peripheral_changes || []).length
                ? table(["外围位号","角色","原规格","同封装升级后","依据说明"],
                    s.peripheral_changes.map(c => [mono(c.refdes),esc(c.role),mono(c.from_value||c.from_part),mono(`${c.to_part} (${c.to_lcsc||"—"}) ${c.to_value||""}`),esc(c.reason)]))
                : `<p class="sub">外围阻容改动：无</p>`;
            const plan = (s.multi_part_eco_plan || []).length
                ? `<p class="small-gap"><strong>多物料原子 ECO 计划</strong>：${s.multi_part_eco_plan.map(i=>`${mono(i.refdes)} → ${mono(i.to_part)} (${mono(i.to_lcsc||"—")})`).join(" + ")}</p>`
                : `<p class="small-gap"><strong>ECO 计划</strong>：保留原件（严禁改板）</p>`;
            const risks = (s.residual_risks || []).length ? `<div class="thermal-warning small-gap">${s.residual_risks.map(esc).join("；")}</div>` : "";
            const badgeCls = s.resolution === "INFEASIBLE" ? "reject" : (s.resolution === "MANUAL_REVIEW" ? "manual_review" : "pass");
            return `<div class="card padded result ${badgeCls}"><div class="split"><h3>${esc(s.refdes)} · ${esc(s.resolution)}</h3><span class="badge ${badgeCls}">${esc(s.direct_verdict)} → ${esc(s.joint_verdict)}</span></div><p class="small-gap">${esc(s.summary)}</p>${plan}${periph}${risks}</div>`;
        }).join("");
    } catch(e) { notice("fr-branch-status",e.message,true); }
}
async function runFrontierKit() {
    notice("fr-kit-status","正在执行电气硬约束优先的整数齐套与多版本 BOM 求解…");
    try {
        const target_qty = Math.max(0, parseInt($("fr-kit-target").value || "100", 10));
        const orig_qty = Math.max(0, parseInt($("fr-kit-orig").value || "0", 10));
        const alt_qty = Math.max(0, parseInt($("fr-kit-alt").value || "0", 10));
        const max_bom_variants = parseInt($("fr-kit-variants").value || "2", 10);
        const default_attrition_pct = Math.max(0, parseFloat($("fr-kit-attr").value || "0"));
        const acknowledge_baseline_risks = $("fr-kit-ack").checked;
        const data = await api("/api/kit-optimize",{
            preset:"case1",
            target_qty,
            max_bom_variants,
            default_attrition_pct,
            acknowledge_baseline_risks,
            stock_overrides:{TPS7A2033PDBVR:orig_qty, TLV75533PDBVR:alt_qty}
        });
        notice("fr-kit-status",data.summary);
        const plans = ["baseline_original","max_buildable_kitting","lowest_cost_full_order"].map(k => data.plans[k]);
        const labels = {baseline_original:"原 BOM 不换料基线",max_buildable_kitting:"最大齐套拆分方案",lowest_cost_full_order:"满齐套最低成本方案"};
        const cards = `<div class="grid3">${plans.map(p => {
            const brHtml = (p.baseline_risk_blockers || []).length
                ? `<div class="thermal-warning small-gap">${p.baseline_risk_blockers.map(b => `${esc(b.refdes)} (${esc(b.original_part)}): ${esc((b.notes || []).join("；"))}`).join("<br>")}</div>`
                : "";
            return `<div class="card padded"><h3>${esc(labels[p.plan_name]||p.plan_name)}</h3>
            <p class="small-gap">条件齐套上界：<strong>${p.kitting_upper_bound_boards} / ${p.target_qty} 套</strong>（${p.fulfillment_rate_pct}%）</p>
            <p class="sub">工程放行套数：<strong>${p.engineering_cleared_boards} 套</strong> · BOM 变体：${p.bom_variant_count} 个</p>
            <p class="sub">IC 采购总价：${p.total_procurement_cost_cny!=null ? "¥"+p.total_procurement_cost_cny.toFixed(2) : "—"}（单板 ${p.unit_ic_cost_per_board_cny!=null ? "¥"+p.unit_ic_cost_per_board_cny.toFixed(2) : "—"}）</p>
            ${brHtml}
            <div class="small-gap">${p.bom_variants.map(v=>`<div class="meta">${esc(v.variant_id)} × ${v.build_qty}套：${Object.entries(v.refdes_assignment).map(([r,a])=>`${r}=${a.part_number}`).join(", ")}</div>`).join("") || '<span class="sub">无法齐套</span>'}</div></div>`;
        }).join("")}</div>`;
        const guard = `<div class="plain-summary ${data.kitting_rescued_boards>0?"":"manual_review"}"><p class="plain-title">齐套挽救净增量：+${data.kitting_rescued_boards} 套 · 求解状态：${esc(data.optimality_status||"—")} · 已拦截 ${data.excluded_reject_candidates.length} 项 REJECT 与 ${data.blocked_manual_review_candidates.length} 项 MANUAL_REVIEW</p>`
            + (data.scope_note ? `<p class="sub">${esc(data.scope_note)}</p>` : "")
            + (data.manual_review_upside_hint ? `<p class="sub">${esc(data.manual_review_upside_hint.note)}</p>` : "") + `</div>`;
        $("fr-kit-out").innerHTML = guard + cards;
    } catch(e) { notice("fr-kit-status",e.message,true); }
}
async function runFrontierPrune(mode) {
    notice("fr-prune-status","正在计算逐字段信息增益并剪枝零增益提问…");
    try {
        const req = mode === "pin"
            ? {project:"cases/Case1_Industrial_DualLDO_Board",refdes_list:["U3","U7"],category:"ldo",orig_pdf:"datasheets/tps7a20.pdf",orig_part:"TPS7A2033PDBVR",cand_pdf:"datasheets/rt9193.pdf",cand_part:"RT9193-33GB"}
            : mode === "mos"
            ? {project:"cases/Case2_Dual_MOSFET_LoadSwitch_Board",refdes_list:["Q1","Q2"],category:"mosfet",orig_pdf:"datasheets/ao3400a.pdf",orig_part:"AO3400A",cand_pdf:"datasheets/si2302cds.pdf",cand_part:"Si2302CDS-T1-GE3"}
            : {project:"cases/Case1_Industrial_DualLDO_Board",refdes_list:["U3","U7"],category:"ldo",orig_pdf:"datasheets/tps7a20.pdf",orig_part:"TPS7A2033PDBVR",cand_pdf:"datasheets/tlv755p.pdf",cand_part:"TLV75533PDBVR"};
        const data = await api("/api/question-prune",req);
        notice("fr-prune-status",`剪枝完成：原始需问 ${data.naive_question_count} 项 → 剪枝后仅需 ${data.minimal_question_count} 项（已剪除 ${data.pruned_question_count} 项零增益问题，剪枝率 ${data.question_reduction_pct}%）`);
        const zeroLabels = {
            intrinsic_reject: "剩余必问题：0 项（本征硬冲突已拒绝，无需测量板级工况）",
            confirmed_hard_reject: "剩余必问题：0 项（已确认硬越限触发项，提前终结）",
            all_fields_confirmed: "剩余必问题：0 项（全部工况字段已由工程师确认）",
            no_pending_questions: "剩余必问题：0 项",
        };
        $("fr-prune-out").innerHTML = data.per_refdes.map(r => {
            const zeroMsg = zeroLabels[r.zero_question_reason] || "剩余必问题：0 项";
            const act = r.questions.length ? table(["优先级","分级","字段","精简后提问"], r.questions.map(q=>[mono("P"+q.priority),esc(q.tier),mono(q.field),esc(q.question)])) : `<p class="sub">${esc(zeroMsg)}</p>`;
            const prn = r.pruned_questions.length ? `<details class="small-gap"><summary>已自动剪除 ${r.pruned_questions.length} 项零增益问题（点击展开剪枝依据）</summary>${table(["剪除字段","信息增益","剪枝依据"], r.pruned_questions.map(p=>[mono(p.field),mono(p.information_gain),esc(p.prune_reason)]))}</details>` : "";
            return `<div class="card padded"><div class="split"><h3>${esc(r.refdes)} · 预检 ${esc(r.decision_status_preview||"—")}</h3><span class="count">原 ${r.naive_question_count} → 现 ${r.minimal_question_count}（剪 ${r.pruned_question_count}）</span></div>${act}${prn}</div>`;
        }).join("");
    } catch(e) { notice("fr-prune-status",e.message,true); }
}
$("fr-branch-cap").onclick=()=>runFrontierBranch("cap");
$("fr-branch-dual").onclick=()=>runFrontierBranch("dual");
$("fr-kit-run").onclick=()=>runFrontierKit();
$("fr-kit-100").onclick=()=>{$("fr-kit-target").value=100;$("fr-kit-orig").value=100;$("fr-kit-alt").value=100;$("fr-kit-variants").value="2";$("fr-kit-attr").value=0;runFrontierKit();};
$("fr-kit-split").onclick=()=>{$("fr-kit-target").value=100;$("fr-kit-orig").value=120;$("fr-kit-alt").value=80;$("fr-kit-variants").value="2";$("fr-kit-attr").value=0;runFrontierKit();};
$("fr-kit-zero").onclick=()=>{$("fr-kit-target").value=100;$("fr-kit-orig").value=0;$("fr-kit-alt").value=500;$("fr-kit-variants").value="2";$("fr-kit-attr").value=0;runFrontierKit();};
$("fr-prune-case1").onclick=()=>runFrontierPrune("case1");
$("fr-prune-pin").onclick=()=>runFrontierPrune("pin");
$("fr-prune-mos").onclick=()=>runFrontierPrune("mos");
function globalError(e) {
    $("global-error").hidden=false; notice("global-error",e.message,true);
}
async function start() {
    navigate();
    try {
        manifest=await api("/api/overview");
        $("project").innerHTML=projectOptions();
        const first=manifest.presets.find(p=>p.id==="case1") || manifest.presets[0];
        const external=manifest.projects.find(p=>p.path.startsWith("external/"));
        if (external || first) $("project").value=external?.path || first.project;
        await inspect();
        selectMode(first?.category || "ldo",external?"custom":first?.id);
        if (!$("archive").hidden) renderArchive();
    } catch(e) {globalError(e);}
}
start();
</script></body></html>"""
