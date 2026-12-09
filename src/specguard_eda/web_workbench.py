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

import html
import json
import logging
import mimetypes
import os
import shutil
import socket
import stat
import threading
import webbrowser
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PureWindowsPath
from subprocess import TimeoutExpired
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

from .cli_bridge import LcedaCliBridge, LcedaCliError
from .compare_engine import candidate_entry, compare_candidates, default_candidate_catalog, validate_conditions
from .datasheet_evidence import extract_datasheet, quantity_in
from .eco_transaction import execute_transactional_eco
from .eprj3_parser import draft_conditions_from_snapshot, load_board_snapshot, locate_refdes_context
from .models import SignOffStatus
from .multi_category_signoff import evaluate_multi_mosfet
from .pdf_grounding import extract_mosfet_datasheet
from .reporting import build_manual_rework_guidance, render_audit_html
from .signoff_engine import evaluate_multi_refdes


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
_LIBRARY_IDS = {"TLV75533PDBVR": "C404027", "SI2302CDS-T1-GE3": "C10488"}
_IMAGES = {".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif", ".avif"}
_STATIC = {
    "showcase": ("reports/showcase", None),
    "assets": ("docs/assets", None),
    "datasheets": ("datasheets", {".pdf"}),
}
_PDF_LOCK = threading.Lock()  # PyMuPDF documents must not be processed on concurrent threads.
_MAX_BODY = 256 * 1024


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


def _project(root, name):
    path = _safe_path(root, "cases", name)
    if path.suffix.lower() == ".eprj3":
        path = _file(root, "cases", name, {".eprj3"}).parent
    if path == root / "cases" or not path.is_dir():
        raise _RequestError("请选择 cases/ 中的 .eprj3 工程", 404)
    # The engine reads siblings of the index and copies the whole tree for ECO.
    for directory, subdirs, files in os.walk(path):
        if any(_linked(Path(directory) / n) for n in [*subdirs, *files]):
            raise _RequestError("工程内的文件链接不可用于解析或复制", 403)
    indices = list(path.glob("*.eprj3"))
    if not indices:
        raise _RequestError("工程目录内缺少 .eprj3 索引", 404)
    if len(indices) != 1:
        raise _RequestError("底层解析器需要每个工程目录仅含一个 .eprj3 索引")
    return path


def _inventory(root, scope, suffixes, route=None):
    base = _safe_path(root, scope, scope)
    found = []
    for directory, subdirs, files in os.walk(base):
        folder = Path(directory)
        subdirs[:] = [name for name in subdirs if not _linked(folder / name)]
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


def _draft_conditions(root, body):
    project = _project(root, body.get("project"))
    category = body.get("category", "auto")
    if category not in ("auto", "ldo", "mosfet"):
        raise _RequestError("category 需要为 auto、ldo 或 mosfet")
    snapshot = load_board_snapshot(project, board_name=body.get("board", body.get("board_name")))
    refs = body.get("refdes", sorted(r for r in snapshot.components if r.upper().startswith(("U", "Q"))))
    if not isinstance(refs, list) or not all(isinstance(r, str) and r in snapshot.components for r in refs):
        raise _RequestError("refdes 需要为板上位号列表")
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


def _overview(root, check_cli):
    projects = _inventory(root, "cases", {".eprj3"})
    datasheets = _inventory(root, "datasheets", {".pdf"}, "datasheets")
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
    path = _file(root, "datasheets", pdf, {".pdf"})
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


def _signoff(root, args, for_eco=False):
    category = _category(args.get("category", "ldo"))
    conditions = validate_conditions(category, _condition_rows(root, args.get("conditions")))
    refs = [c.refdes for c in conditions]
    snapshot = None
    contexts = {}
    if for_eco or args.get("project") is not None:
        project = _project(root, args.get("project"))
        snapshot = load_board_snapshot(project, board_name=args.get("board", args.get("board_name")))
        for ref in refs:
            if ref not in snapshot.components:
                raise _RequestError(f"工程中没有位号 {ref}")
            contexts[ref] = locate_refdes_context(snapshot, ref)
    original = _sheet(root, category, args.get("orig_pdf"), args.get("orig_part"))
    candidate = _sheet(root, category, args.get("cand_pdf"), args.get("cand_part"))
    if category == "ldo":
        results = evaluate_multi_refdes(original, candidate, conditions, contexts,
                                        require_thermal_check=args.get("require_thermal_check", False))
    else:
        results = evaluate_multi_mosfet(original, candidate, conditions, contexts)
    if for_eco and any(r.status == SignOffStatus.PASS for r in results):
        for sheet in (original, candidate):
            if "part_number" in sheet.missing_fields:
                raise _RequestError(f"原厂 PDF 缺少 {sheet.part_number} 的料号证据，无法执行 ECO")
    return snapshot, results, conditions


def _compare(root, body):
    args = _arguments(body)
    category = _category(args.get("category", "ldo"))
    orig_part = _string(args.get("orig_part"), "原件完整料号")
    original = _file(root, "datasheets", args.get("orig_pdf"), {".pdf"})
    rows = _condition_rows(root, args.get("conditions"))
    project_name = body.get("project", body.get("project_dir", args.get("project")))
    project = _project(root, project_name) if project_name is not None else None
    directory = _safe_path(root, "datasheets", args.get("datasheets_dir", "datasheets"))
    entries = args.get("candidates")
    use_catalog = entries is None
    if use_catalog:
        entries = [((directory / name).relative_to(root).as_posix(), part, lcsc)
                   for name, part, lcsc in default_candidate_catalog(category, orig_part)]
    if not isinstance(entries, list):
        raise _RequestError("candidates 需要候选 PDF 与料号数组")
    candidates = []
    for entry in entries:
        pdf, part, lcsc = candidate_entry(entry)
        try:
            path = _file(root, "datasheets", pdf, {".pdf"})
        except _RequestError as exc:
            if use_catalog and exc.status == 404:
                continue
            raise
        candidates.append((path, part, lcsc))
    with _PDF_LOCK:
        report = compare_candidates(category, original, orig_part, rows, candidates=candidates,
                                    project_dir=project, board_name=args.get("board", args.get("board_name")),
                                    require_thermal_check=args.get("require_thermal_check", False))
    report["orig_pdf"] = original.relative_to(root).as_posix()
    report["project_dir"] = project.relative_to(root).as_posix() if project else None
    for row in report["ranking"]:
        row["pdf_path"] = Path(row["pdf_path"]).relative_to(root).as_posix()
    return report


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


def _eco(root, body, lock):
    dry = body.get("dry_run", True)
    if type(dry) is not bool:
        raise _RequestError("dry_run 必须是 JSON 布尔值")
    if not dry and body.get("confirmed") is not True:
        raise _RequestError("沙箱写盘需要显式勾选确认", confirmation_required=True)
    args = _arguments(body)
    sandbox = _safe_path(root, "reports/workbench", args.get("sandbox_root", "reports/workbench"))
    with lock:
        snapshot, results, _ = _signoff(root, args, for_eco=True)
        replace = [r.refdes for r in results if r.status == SignOffStatus.PASS]
        preserve = [r.refdes for r in results if r.status != SignOffStatus.PASS]
        for result in results:
            if result.refdes in replace:
                component = snapshot.components[result.refdes]
                placed = component.manufacturer_part or component.device_name
                if placed.strip().upper() != result.original_part.upper():
                    raise _RequestError(f"{result.refdes} 的板上料号 {placed} 与原件手册 {result.original_part} 不符")
        candidate = results[0].candidate_part
        library_id = _LIBRARY_IDS.get(candidate.upper())
        target = args.get("candidate_lcsc", args.get("candidate_lcsc_or_name", library_id or candidate))
        target = _string(target, "候选料号或立创编号")
        if target.upper() not in {candidate.upper(), library_id}:
            raise _RequestError("ECO 库目标须与本次签核的候选料号一致")
        report = execute_transactional_eco(
            original_project_dir=snapshot.project_dir, signoff_results=results,
            candidate_lcsc_or_name=target, sandbox_root=sandbox, dry_run=dry,
            board_name=args.get("board", args.get("board_name")),
        )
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
    return {"dry_run": dry, "report": report.model_dump(mode="json"), "html": document,
            "plan": {"replace": replace, "preserve": preserve}, "assertions": assertions,
            "bom_before": report.diffs.get("bom_before", snapshot.bom_groups),
            "bom_planned": {p: sorted(refs) for p, refs in planned.items() if refs},
            "bom_after": report.diffs.get("bom_after")}


class _Handler(BaseHTTPRequestHandler):
    server_version = "SpecGuard-EDA"
    timeout = 30

    def _headers(self, status, mime, size, policy=None):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if policy:
            self.send_header("Content-Security-Policy", policy)
        self.end_headers()

    def _json(self, payload, status=200):
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
        self._headers(status, "application/json; charset=utf-8", len(data))
        self.wfile.write(data)

    def _static(self, route, name):
        scope, suffixes = _STATIC[route]
        path = _file(self.server.root, scope, f"{scope}/{name}", suffixes)
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if mime.startswith("text/"):
            mime += "; charset=utf-8"
        policy = None
        if route != "datasheets" and path.suffix.lower() != ".pdf":
            policy = ("sandbox; default-src 'none'; style-src 'self' 'unsafe-inline'; "
                      "img-src 'self' data:; frame-ancestors 'self'; base-uri 'none'")
        size = path.stat().st_size
        if size <= 16 * 1024 * 1024:
            data = path.read_bytes()
            self._headers(200, mime, len(data), policy)
            self.wfile.write(data)
        else:
            with path.open("rb") as stream:
                self._headers(200, mime, size, policy)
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
            self._json(_overview(root, params.get("check_cli") == ["1"]))
        elif path == "/api/inspect":
            project = _project(root, params.get("project", [None])[0])
            snapshot = load_board_snapshot(project, board_name=params.get("board", params.get("board_name", [None]))[0])
            contexts = {}
            for refs in params.get("refdes", []):
                for ref in (r.strip() for r in refs.split(",")):
                    if ref:
                        if ref not in snapshot.components:
                            raise _RequestError(f"工程中没有位号 {ref}", 404)
                        contexts[ref] = locate_refdes_context(snapshot, ref).model_dump(mode="json")
            self._json({"snapshot": snapshot.model_dump(mode="json"), "contexts": contexts})
        else:
            route, _, name = path[1:].partition("/")
            if route not in _STATIC or not name:
                raise _RequestError("未找到该资源", 404)
            self._static(route, name)

    def _post(self, path):
        root = self.server.root
        if path not in ("/api/extract", "/api/signoff", "/api/eco", "/api/compare", "/api/draft-conditions"):
            raise _RequestError("未找到该接口", 404)
        if self.headers.get_content_type() != "application/json":
            raise _RequestError("请求需要 application/json", 415)
        length = int(self.headers.get("Content-Length", 0))
        if not 0 < length <= _MAX_BODY:
            raise _RequestError("请求正文为空或过大", 413)
        self._body_consumed = True
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(body, dict):
            raise _RequestError("请求正文需要 JSON 对象")
        if path == "/api/extract":
            self._json(_extract(root, body))
        elif path == "/api/draft-conditions":
            self._json(_draft_conditions(root, body))
        elif path == "/api/compare":
            self._json(_compare(root, body))
        elif path == "/api/signoff":
            _, results, conditions = _signoff(root, _arguments(body))
            self._json({"results": [r.model_dump(mode="json") for r in results],
                        "conditions": [c.model_dump(mode="json") for c in conditions],
                        "manual_rework_guidance": build_manual_rework_guidance(results)})
        else:
            self._json(_eco(root, body, self.server.eco_lock))

    def _drain_small_post_body(self):
        if self.command != "POST" or getattr(self, "_body_consumed", False):
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if 0 < length <= _MAX_BODY:
                self.rfile.read(length)
                self._body_consumed = True
        except Exception:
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
                self._post(path)
        except _RequestError as exc:
            self._drain_small_post_body()
            self._json({"error": str(exc), **exc.extra}, exc.status)
        except ValueError as exc:
            self._drain_small_post_body()
            self._json({"error": str(exc)}, 400)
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

    def __init__(self, root, host, port):
        self.root = root
        self.eco_lock = threading.Lock()
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        super().__init__((host, port), _Handler)
        names = {host.lower(), self.server_address[0], "localhost", "127.0.0.1", "::1"}
        self.authorities = {_authority(name, self.server_port) for name in names}
        if self.server_port == 80:
            self.authorities.update(value.removesuffix(":80") for value in tuple(self.authorities))


def create_workbench_server(repo_root: str | Path, host: str = "127.0.0.1",
                            port: int = 8765) -> ThreadingHTTPServer:
    root = Path(repo_root).resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(root)
    return _WorkbenchServer(root, host, port)


def serve_workbench(repo_root: str | Path, host: str = "127.0.0.1", port: int = 8765,
                    open_browser: bool = False) -> None:
    with create_workbench_server(repo_root, host, port) as server:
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
.badge.pass{color:#126645;background:#e0f5e7;border-color:#abd7ba}.badge.reject,.badge.fail{color:#9a2f21;background:#fff0eb;border-color:#efc2b5}
.thermal-warning{padding:8px 12px;background:#fff2c3;border-left:4px solid #b07800;color:#684100;font-weight:650;border-radius:4px}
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
<header class="mast"><div class="wrap"><div class="brand-group"><a class="brand" href="#inspect"><span class="chip" aria-hidden="true"></span>SpecGuard-EDA</a><span class="brand-sub">工程工作台</span></div>
<div class="mast-meta"><span class="led">本地服务</span><span>#嘉立创EDA AI生态热身赛</span></div></div></header>
<nav class="nav-wrap" aria-label="工作区"><div class="wrap tabs"><a href="#inspect" aria-current="page">工程拓扑</a><a href="#lab">交互签核</a><a href="#eco">ECO 沙箱</a><a href="#archive">归档与证据</a></div></nav>
<div class="guide-bar" aria-label="四步上手指引"><div class="wrap guide-steps">
<a class="guide-step" href="#inspect"><b>1</b><span><strong>看懂板子接线</strong> · 哪颗芯片接几伏一目了然</span></a>
<a class="guide-step" href="#lab"><b>2</b><span><strong>一键体检/防烧板</strong> · 拖温度滑块看何时过热</span></a>
<a class="guide-step" href="#eco"><b>3</b><span><strong>副本预演拆清单</strong> · 原工程绝不动一根线</span></a>
<a class="guide-step" href="#archive"><b>4</b><span><strong>真机改后对比图</strong> · 0 报错 0 飞线有据可查</span></a>
</div></div>
<main class="wrap" id="main" tabindex="-1"><div id="global-error" role="alert" hidden></div>
<section id="inspect"><div class="section-head"><div><h1>工程拓扑透视</h1><p>沿位号追踪供电网络、关联器件与 PCB 焊盘连接。</p></div>
<label class="field">工程索引 · .eprj3<select id="project"></select></label></div>
<p class="notice" id="inspect-status" role="status"></p><div id="stats" class="stats" hidden></div>
<div class="inspect-grid"><article class="card board"><div class="card-head split"><div><small class="meta" id="board-name">PCB</small><h2>器件分布与同网连接</h2></div><span class="legend"><i class="trace"></i>选定位号同网</span></div>
<canvas id="board-map" aria-label="依据 PCB 器件坐标绘制的位置图，位号也可从下方清单选择"></canvas>
<div class="board-foot"><div id="geometry"></div>PCB 布线 SHA-256<code id="digest">—</code></div></article>
<article class="card"><div class="card-head"><h2>位号定位</h2><form id="locate" class="row small-gap"><label class="field" style="flex:1">目标位号（逗号分隔）<input id="refdes" class="ref-input" placeholder="U3,U7"></label><button class="button" style="align-self:end">定位</button></form></div>
<div class="padded"><div class="compact" id="context-tabs"></div><div id="context-details"><p class="empty">请选择工程与位号。</p></div></div></article></div>
<article class="card"><div class="card-head split"><div class="seg" aria-label="清单视图"><button id="tab-bom" aria-pressed="true">BOM 分组</button><button id="tab-components" aria-pressed="false">器件清单</button></div><span id="list-count" class="count"></span></div><div id="inventory-table"></div></article></section>

<section id="lab" hidden><div class="section-head"><div><h1>跨手册交互签核实验室</h1><p>调整每个位号的工况，查看确定性裕量公式与原厂 PDF 引文。</p></div><div class="seg" aria-label="器件类别"><button id="mode-ldo" aria-pressed="true">LDO 模式</button><button id="mode-mosfet" aria-pressed="false">MOSFET 模式</button></div></div>
<article class="card compare-panel"><div class="card-head split"><div><h2>多厂商横向比选</h2><p class="sub" id="compare-state" role="status"></p></div>
<button type="button" class="button primary" id="run-compare" aria-controls="compare-results">跨厂商候选一键比选</button></div>
<div id="compare-results" class="padded stack" hidden></div></article>
<div class="lab-layout"><div class="stack"><article class="card"><div class="padded stack"><div class="row"><label class="field" style="flex:1">预设场景<select id="preset"></select></label><button class="button" style="align-self:end" id="restore-preset">还原预设</button></div><label class="field">签核工程<select id="lab-project"></select></label></div>
<details class="settings" id="sheet-settings"><summary>原件与候选手册</summary><div id="sheet-inputs" class="stack"></div></details><p id="part-pair" class="settings meta"></p></article>
<article class="card"><div class="card-head split"><h2>位号工况</h2><div class="row"><label id="thermal-policy"><input type="checkbox" id="strict-thermal"> 要求结温签核</label><button id="draft-from-topology" class="button">从拓扑生成工况草案</button><button id="add-ref" class="button">添加位号</button></div></div><div id="draft-sources" aria-live="polite"></div><div id="conditions"></div></article></div>
<div class="stack"><div class="split"><h2>逐位号签核结果</h2><span class="count" id="lab-state" role="status"></span></div><div id="plain-summary-card" class="plain-summary" hidden aria-live="polite"></div><div id="verdicts" class="verdict-strip" aria-label="跳至位号核验详情"></div><div id="lab-results" class="stack"></div><div id="guidance"></div></div></div></section>

<section id="eco" hidden><div class="section-head"><div><h1>事务级 ECO 沙箱</h1><p>核对本次签核的替换范围，预检后在独立工程副本执行。</p></div><a class="link-button" href="#lab">编辑签核工况 ↗</a></div>
<div class="eco-layout"><div class="stack"><article class="card padded stack"><h2>当前替换计划</h2><div id="eco-plan"></div>
<button class="button primary" id="dry-run" disabled>运行 Dry-Run 预检</button><p class="sub">预检会创建工程副本并校验原件指纹。</p>
<label class="confirm"><input type="checkbox" id="confirm" disabled>我已核对替换计划，确认在沙箱副本中执行 ECO。</label><button id="commit" class="button" disabled>确认后执行沙箱 ECO</button></article>
<div id="eco-status" class="notice" role="status"></div></div><div class="stack"><article class="card"><div class="card-head"><h2>事务硬断言</h2></div><div id="assertions" class="padded sub">运行预检后显示各项验证状态。</div></article>
<article class="card"><div class="card-head"><h2>BOM 拆分对比</h2></div><div id="bom-diff" class="padded sub">预检显示计划拆分，写盘后显示重开的实测 BOM。</div></article></div></div>
<details class="card gap" id="eco-report" hidden><summary class="padded">查看本次事务完整报告</summary><iframe class="result-frame" id="eco-frame" sandbox title="本次 ECO 报告"></iframe></details></section>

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
let manifest = {projects:[],datasheets:[],reports:[],assets:[],presets:[]};
let snapshot = null, contexts = {}, selected = "", listView = "bom", inspectVersion = 0, mapPoints = [];
let draft = null, live = null, revision = 0, timer = null, transaction = null, ecoBusy = false;
let comparison = null, compareVersion = 0;
let archiveSelection = "";
const panels = ["inspect","lab","eco","archive"];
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
    if (refs === null) { snapshot = null; contexts = {}; selected = ""; $("refdes").value = ""; renderInspect(); }
    if (!project) { notice("inspect-status","cases/ 中暂无可用的 .eprj3 工程。"); return; }
    notice("inspect-status","正在解析工程…");
    try {
        const query = new URLSearchParams({project,refdes:refs || ""});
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
        snapshot = data.snapshot; contexts = data.contexts;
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
$("project").onchange=()=>inspect();
$("locate").onsubmit=e=>{e.preventDefault();inspect($("refdes").value);};
$("context-tabs").onclick=e=>{if (e.target.dataset.context) {selected=e.target.dataset.context; renderContext(); drawMap();}};
$("inventory-table").onclick=e=>{if (e.target.dataset.ref) pickRef(e.target.dataset.ref);};
$("tab-bom").onclick=()=>{listView="bom";renderList();};
$("tab-components").onclick=()=>{listView="components";renderList();};
const parameters = {
    ldo:[["vin_min_v","VIN_min (V)"],["vout_expected_v","VOUT 期望 (V)"],["iout_max_ma","IOUT_max (mA)"],
        ["en_high_min_v","EN 高电平下限 (V)"],["en_low_max_v","EN 低电平上限 (V)"],
        ["cout_nominal_uf","标称输出电容 (µF)"],["cout_effective_uf","有效输出电容 (µF)"],["cout_esr_mohm","输出电容 ESR (mΩ)"]],
    mosfet:[["channel","沟道极性 (N/P)"],["vgs_drive_min_v","栅极驱动下限 (V)"],["vgs_drive_max_v","栅极驱动上限 (V)"],
        ["id_max_a","ID_max (A)"],["id_rms_a","ID_rms (A)"],["pd_budget_w","耗散预算 (W)"]]
};
function projectOptions() {
    return options(manifest.projects.map(p=>({...p,name:p.name.replace(/\.eprj3$/i,"")})));
}
function selectMode(mode, key) {
    $("draft-sources").replaceChildren();
    $("thermal-policy").hidden=mode!=="ldo";
    $("strict-thermal").checked=false;
    const presets = manifest.presets.filter(p=>p.category===mode);
    const preset = presets.find(p=>p.id===key) || presets[0];
    draft = preset ? JSON.parse(JSON.stringify(preset)) : {
        id:"",category:mode,project:$("project").value,conditions:[{refdes:""}],
        orig_part:"",cand_part:"",orig_pdf:manifest.datasheets[0]?.path || "",cand_pdf:manifest.datasheets[0]?.path || ""
    };
    pressed($("mode-ldo"),mode==="ldo"); pressed($("mode-mosfet"),mode==="mosfet");
    $("preset").innerHTML = presets.length ? presets.map(p=>`<option value="${esc(p.id)}">${esc(p.label)}</option>`).join("")
                                          : '<option value="">自定义工况</option>';
    $("preset").value = draft.id;
    $("restore-preset").disabled = !preset;
    $("lab-project").innerHTML=projectOptions(); $("lab-project").value=draft.project;
    $("lab-results").replaceChildren(); $("guidance").replaceChildren();
    renderSheetInputs(); renderConditions(); scheduleSignoff();
}
function sourceEvidence(e) {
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
        <div class="grid2 small-gap"><label class="field">PDF 文件<select data-setting="${role}_pdf">${options(manifest.datasheets)}</select></label>
        <label class="field">完整料号<input data-setting="${role}_part" value="${esc(draft[role+"_part"])}"></label></div>
        <button class="button small-gap" data-extract="${role}">提取手册参数</button><div id="sheet-${role}" aria-live="polite"></div></div>`).join("");
    $("sheet-inputs").querySelectorAll("select").forEach(s=>{s.value=draft[s.dataset.setting];});
}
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
    const fields=[...parameters[draft.category],...(ldo?[]:[["ambient_temp_max_c","环境温度上限 (°C)"]]),["source_note","工况来源"]];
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
    return {category,project,orig_pdf,orig_part,cand_pdf,cand_part,conditions,
            require_thermal_check:category==="ldo" && $("strict-thermal").checked};
}
function renderComparison() {
    const {ranking,refdes,per_refdes_recommendations:recommendations}=comparison;
    const actions={REPLACE:"替换",VERIFY_MISSING_EVIDENCE:"保留原件并补证",KEEP_ORIGINAL:"保留原件"};
    const columns=["排名","厂商","候选料号",...refdes,"通过位号最小裕量"];
    if (comparison.category==="mosfet") columns.push("待复核位号已通过电气项裕量");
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
            return badge(cell.status)+(limits.length?`<span class="sub">${esc(limits.join("、"))}</span>`:"");
        });
        const values=[mono(row.rank),esc(row.manufacturer || "待核实"),select,...cells,mono(row.pass_margin_summary)];
        if (comparison.category==="mosfet") values.push(mono(row.review_margin_summary));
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
    target.innerHTML=`<p><strong>全板 BOM 策略</strong>　${esc(comparison.strategy_summary)}</p>
        <p class="sub">${esc(comparison.ranking_rule)} 点击候选行可切换签核料号。</p>
        <div id="compare-matrix">${table(columns,rows)}</div>
        <h3>逐位号推荐</h3>${table(["位号","动作","料号","依据","待补证项"],decisions)}
        ${details.length?`<details><summary>瓶颈原因与缺证明细</summary>${table(["候选料号","位号","核验项","状态","工程依据"],details)}</details>`:""}`;
    target.hidden=false;
}
function clearComparison() {
    ++compareVersion;
    comparison=null;
    $("compare-results").hidden=true;
    $("compare-results").replaceChildren();
    $("run-compare").disabled=false;
    notice("compare-state");
}
$("run-compare").onclick=async()=>{
    if (!draft || ecoBusy) return;
    clearComparison();
    const version=compareVersion;
    const {project}=draft;
    $("run-compare").disabled=true;
    notice("compare-state","正在读取候选手册并逐位号签核…");
    try {
        const response=await api("/api/compare",{...signPayload(),project:project || undefined});
        if (version!==compareVersion) return;
        comparison=response;
        renderComparison();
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
    draft.cand_part=row.part_number;
    draft.cand_pdf=row.pdf_path;
    $("compare-matrix").querySelectorAll("[data-candidate]").forEach(b=>pressed(b,b===button));
    renderSheetInputs();
    scheduleSignoff(true);
};
function scheduleSignoff(keepComparison=false) {
    if (!keepComparison) clearComparison();
    const version=++revision;
    clearTimeout(timer); live=null; transaction=null;
    $("confirm").checked=false; $("lab-state").textContent="计算中…";
    $("plain-summary-card").hidden=true; $("plain-summary-card").replaceChildren();
    $("verdicts").replaceChildren();
    $("lab-results").setAttribute("aria-busy","true"); $("guidance").hidden=true;
    $("part-pair").textContent=`${draft.orig_part || "原件"} → ${draft.cand_part || "候选料"}`;
    clearTransaction(); renderPlan();
    timer=setTimeout(async()=>{
        try {
            const response=await api("/api/signoff",signPayload());
            if (version!==revision) return;
            live=response; $("lab-results").setAttribute("aria-busy","false"); $("guidance").hidden=false;
            $("lab-state").textContent=`已核验 ${live.results.length} 个位号`;
            renderResults(); renderPlan();
        } catch(e) {
            if (version!==revision) return;
            $("lab-state").textContent="待核对输入";
            $("lab-results").setAttribute("aria-busy","false");
            $("lab-results").innerHTML=`<p class="error">${esc(e.message)}</p>`; renderPlan();
        }
    },150);
}
function renderPlainSummary() {
    const card=$("plain-summary-card");
    if (!live || !live.results || !live.results.length) { card.hidden=true; return; }
    const passRefs=live.results.filter(r=>r.status==="PASS").map(r=>r.refdes);
    const rejectRefs=live.results.filter(r=>r.status==="REJECT").map(r=>r.refdes);
    const reviewRefs=live.results.filter(r=>r.status==="MANUAL_REVIEW").map(r=>r.refdes);
    const cand=draft.cand_part || "候选料";
    let headline="", tone="pass";
    if (passRefs.length && !rejectRefs.length && !reviewRefs.length) {
        headline=`人话结论：${passRefs.join("、")} 可以替换为 ${cand}，可进入「ECO 沙箱」在副本中安全改板。`;
        tone="pass";
    } else if (passRefs.length) {
        const parts=[`建议只替换 ${passRefs.join("、")}`];
        if (rejectRefs.length) parts.push(`严禁替换 ${rejectRefs.join("、")}（保留原件）`);
        if (reviewRefs.length) parts.push(`${reviewRefs.join("、")} 需补资料后再定`);
        headline=`人话结论：${parts.join("；")}。`;
        tone="manual_review";
    } else if (rejectRefs.length && !reviewRefs.length) {
        headline=`高危拦截：${rejectRefs.join("、")} 绝对不能换成 ${cand}，必须保留原器件！`;
        tone="reject";
    } else {
        const parts=[];
        if (rejectRefs.length) parts.push(`严禁替换 ${rejectRefs.join("、")}（超限必出风险）`);
        if (reviewRefs.length) parts.push(`${reviewRefs.join("、")} 缺关键证据暂不放行，请先人工核对`);
        headline=`人话结论：${parts.join("；")}，当前全部暂留原件。`;
        tone=rejectRefs.length?"reject":"manual_review";
    }
    const bullets=live.results.map(r=>{
        const rej=r.checks.find(c=>c.status==="REJECT");
        const rev=r.checks.find(c=>c.status==="MANUAL_REVIEW");
        if (r.status==="REJECT" && rej) {
            if (rej.check_id==="vin_rec_max") return `<strong>${esc(r.refdes)}（红灯拦截）</strong>：板上输入电压超出候选芯片推荐工作上限（裕量 ${esc(rej.margin)} ${esc(rej.unit)}），切勿把绝对最大值当长期耐压，强行换料会留烧板隐患。`;
            if (rej.check_id==="thermal_tj") return `<strong>${esc(r.refdes)}（高温拦截）</strong>：高温下估算结温超标（裕量 ${esc(rej.margin)} ${esc(rej.unit)}），机箱升温后上电必烧，必须拦截！`;
            if (rej.check_id==="vds_max") return `<strong>${esc(r.refdes)}（耐压拦截）</strong>：总线电压超出候选管最高耐压（裕量 ${esc(rej.margin)} ${esc(rej.unit)}），换上去会击穿，必须保留原件。`;
            return `<strong>${esc(r.refdes)}（红灯拦截）</strong>：${esc(rej.title)} 不达标（${esc(rej.reason)}），保留原器件。`;
        }
        if (r.status==="MANUAL_REVIEW" && rev) {
            const miss=rev.missing_evidence.length?`（缺 ${esc(rev.missing_evidence.join("、"))}）`:"";
            return `<strong>${esc(r.refdes)}（黄灯待核）</strong>：${esc(rev.title)} 缺少可靠原厂/板级依据${miss}，工具拒绝瞎猜，补齐后可自动复算。`;
        }
        if (r.thermal_evaluated===false && r.max_safe_ambient_c!=null) {
            return `<strong>${esc(r.refdes)}（电气初筛绿灯）</strong>：当前 9 项电气边界全过；但未填环境温度上限，按原厂热阻反推最高允许环温仅 <strong>${esc(r.max_safe_ambient_c)} °C</strong>，建议拖动左侧 Ta 温度滑块确认散热。`;
        }
        return `<strong>${esc(r.refdes)}（绿灯放行）</strong>：电气与工况指标全部达标，可点击顶部「ECO 沙箱」先做副本预演。`;
    });
    card.className=`plain-summary ${tone}`;
    card.innerHTML=`<p class="plain-title">${esc(headline)}</p><ul>${bullets.map(b=>`<li>${b}</li>`).join("")}</ul>`;
    card.hidden=false;
}
function renderResults() {
    renderPlainSummary();
    $("verdicts").innerHTML=live.results.map((r,index)=>{
        const failed=r.checks.find(c=>c.status==="REJECT" && c.margin!=null);
        const limit=failed || r.checks.find(c=>c.check_id===(draft.category==="ldo"?"vin_rec_max":"vds_max"));
        const margin=limit?.margin;
        const text=margin==null ? "" : `${margin>0?"+":""}${margin} ${limit.unit}`;
        return `<button class="button" data-result="${index}" aria-label="${esc(r.refdes)} 核验详情">
            ${mono(r.refdes)} ${badge(r.status)} ${mono(text)}</button>`;
    }).join("");
    $("lab-results").innerHTML=live.results.map((r,index)=>{
        const checks=r.checks.map(c=>{
            const open=c.status!=="PASS" || ["vin_rec_max","vds_max","thermal_tj","rds_on_power"].includes(c.check_id);
            return `<details class="check" ${open?"open":""}><summary>${esc(c.title)} ${badge(c.status)}</summary>
                ${c.formula?`<code class="formula">${esc(c.formula)}</code>`:""}<p class="sub">${esc(c.reason)}</p>
                ${c.missing_evidence.length?`<p class="sub">待补证 ${esc(c.missing_evidence.join("、"))}</p>`:""}
                ${c.evidence.map(sourceEvidence).join("")}</details>`;
        }).join("");
        return `<article id="result-${index}" tabindex="-1" class="card result ${statuses.includes(r.status)?r.status.toLowerCase():""}"><div class="card-head">
            <div class="split"><h3>${esc(r.refdes)}</h3>${badge(r.status)}</div>
            ${r.thermal_evaluated===false ? r.warnings.map(w=>`<p class="thermal-warning" role="note">${esc(w)}</p>`).join("") : ""}
            <p class="sub">${esc([r.supply_net,r.output_net].filter(Boolean).join(" → "))}</p><p>${esc(r.summary)}</p></div>${checks}</article>`;
    }).join("");
    const guidance=live.manual_rework_guidance;
    $("guidance").innerHTML=guidance.length?`<article class="card padded"><h2>人工改版指引</h2>${guidance.map(g=>
        `<div class="guidance"><strong>${esc(g.refdes)} · ${esc(g.issue)}</strong><p>${esc(g.action)}</p></div>`).join("")}</article>`:"";
}
$("strict-thermal").onchange=()=>scheduleSignoff();
$("mode-ldo").onclick=()=>selectMode("ldo"); $("mode-mosfet").onclick=()=>selectMode("mosfet");
$("preset").onchange=e=>selectMode(draft.category,e.target.value);
$("restore-preset").onclick=()=>selectMode(draft.category,$("preset").value);
$("verdicts").onclick=e=>{
    const button=e.target.closest("[data-result]");
    if (button) {
        const result=$("result-"+button.dataset.result);
        result.focus({preventScroll:true}); result.scrollIntoView({block:"start"});
    }
};
$("lab-project").onchange=e=>{draft.project=e.target.value; $("draft-sources").replaceChildren(); scheduleSignoff();};
$("draft-from-topology").onclick=async()=>{
    const button=$("draft-from-topology"), sources=$("draft-sources"), version=revision;
    const refdes=draft.conditions.map(c=>c.refdes.trim()).filter(Boolean);
    button.disabled=true;
    try {
        const data=await api("/api/draft-conditions",{project:draft.project,category:draft.category,refdes:refdes.length?refdes:undefined});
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
        const data=await api("/api/eco",{...signPayload(),dry_run:dry,confirmed});
        if (version!==revision) return;
        transaction=data; renderTransaction(data);
    } catch(e) {
        if (version===revision) notice("eco-status",e.message,true);
    } finally {
        ecoBusy=false; $("lab").inert=false; ecoActions();
    }
}
$("dry-run").onclick=()=>runEco(true); $("confirm").onchange=ecoActions; $("commit").onclick=()=>runEco(false);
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
function globalError(e) {
    $("global-error").hidden=false; notice("global-error",e.message,true);
}
async function start() {
    navigate();
    try {
        manifest=await api("/api/overview");
        $("project").innerHTML=projectOptions();
        const first=manifest.presets.find(p=>p.id==="case1") || manifest.presets[0];
        if (first) $("project").value=first.project;
        await inspect();
        selectMode(first?.category || "ldo",first?.id);
        if (!$("archive").hidden) renderArchive();
    } catch(e) {globalError(e);}
}
start();
</script></body></html>"""
