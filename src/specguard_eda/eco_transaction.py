"""整目录事务级工作副本 ECO 引擎与保存重开四项硬断言审计器。

核心安全护栏（遵循双模型评审共识）：
1. 绝不原地修改用户原始 `.eprj3` 工程目录，所有变更先复制整目录到独立事务沙箱副本中执行；
2. 预检 PCB 与原理图一致性，发现“无关待导入变更（脏 PCB）”时默认拒绝盲目 `importChanges(force=true)`；
3. 仅对签核结论为 `PASS` 的目标位号执行选择性替换；`REJECT` 或 `MANUAL_REVIEW` 位号严格保留原件；
4. 写盘后执行 `format validate` + 保存重开 + 四项硬断言（目标 BOM 变更与拆分、全部 pad→net 100% 保持、非目标布局布线零旁改、DRC 零回归）；
5. 任意断言失败、CLI 拒换或中途异常，立即标记回滚并字节级保全原始工程目录，同时输出完整 Markdown + HTML ECO 审计报告。
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from specguard_eda.cli_bridge import LcedaCliBridge, LcedaCliError
from specguard_eda.eprj3_parser import diff_board_snapshots, load_board_snapshot
from specguard_eda.models import (
    BoardSnapshot,
    CheckItemResult,
    EcoAuditReport,
    RefdesSignOffResult,
    SignOffStatus,
)


def directory_digest(root: Path) -> str:
    """计算整个 `.eprj3` 目录的字节级 SHA-256 指纹，用于证明失败/拒换时原始工程零改动。"""
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file():
            rel = str(p.relative_to(root)).replace("\\", "/")
            h.update(rel.encode("utf-8"))
            h.update(b"\x00")
            h.update(p.read_bytes())
            h.update(b"\x00")
    return h.hexdigest()


def _per_file_sha256(root: Path) -> dict[str, str]:
    """返回目录下每个文件的相对路径与 SHA-256，用于故障注入后的逐文件完整性证明。"""
    digests: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            rel = str(p.relative_to(root)).replace("\\", "/")
            digests[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return digests


_MANUFACTURER_ALIASES: dict[str, tuple[str, ...]] = {
    "texas instruments": ("texas instruments", "ti", "德州仪器"),
    "alpha & omega semiconductor": ("alpha & omega", "aos", "aosmd", "万代"),
    "vishay siliconix": ("vishay", "siliconix", "威世"),
    "diodes incorporated": ("diodes", "美台"),
    "richtek": ("richtek", "立锜"),
    "microne": ("microne", "南京微盟", "微盟"),
}


_NEGATED_CLAUSE_RE = re.compile(
    r"(?:\b(?:non|not|never|neither|without|except|other\s+than)\b|\b[a-z]+n['’]t\b|\bno\s+|"
    r"(?:非|不是|不为|并非|绝非|不由|不属|非由|未由|未生产|未制造|未代工|未|不生产|不制造|无|除))",
    re.I,
)
_CLAUSE_BREAK_RE = re.compile(r"[,;]")


def _enclosing_clause(text: str, start: int, end: int) -> str:
    """Return the full active clause containing [start:end] so both pre- and post-alias negations are caught."""
    lo = 0
    for m in _CLAUSE_BREAK_RE.finditer(text[:start]):
        lo = m.end()
    hi = len(text)
    m_after = _CLAUSE_BREAK_RE.search(text[end:])
    if m_after:
        hi = end + m_after.start()
    return text[lo:hi]


def _alias_negated(alias: str, text: str) -> bool:
    pat = (
        re.compile(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])")
        if alias.isascii()
        else re.compile(re.escape(alias))
    )
    for m in pat.finditer(text):
        clause = _enclosing_clause(text, m.start(), m.end())
        if _NEGATED_CLAUSE_RE.search(clause):
            return True
    return False


def _alias_matches(alias: str, text: str) -> bool:
    pat = (
        re.compile(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])")
        if alias.isascii()
        else re.compile(re.escape(alias))
    )
    for m in pat.finditer(text):
        clause = _enclosing_clause(text, m.start(), m.end())
        if not _NEGATED_CLAUSE_RE.search(clause):
            return True
    return False


def _canonical_manufacturer(name: Optional[str]) -> Optional[str]:
    if not name:
        return None
    low = " ".join(str(name).strip().lower().split())
    if not low:
        return None
    for canon, aliases in _MANUFACTURER_ALIASES.items():
        if any(_alias_negated(a, low) for a in aliases):
            continue
        if any(_alias_matches(a, low) for a in aliases):
            return canon
    return low


def snapshot_fingerprint(snapshot: BoardSnapshot) -> str:
    """Compute a deterministic fingerprint binding sign-off results to one specific board snapshot."""
    payload = {
        "project_name": snapshot.project_name,
        "board_name": snapshot.board_name,
        "pcb_uuid": snapshot.pcb_uuid,
        "pcb_routing_digest": snapshot.pcb_routing_digest,
        "components": [
            (ref, comp.manufacturer_part, comp.device_name, comp.lcsc_part, comp.footprint, comp.value,
             comp.add_into_bom, comp.pin_names, comp.pin_nets, comp.properties.get("Manufacturer"))
            for ref, comp in sorted(snapshot.components.items())
        ],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def bind_results_to_snapshot(results: list[RefdesSignOffResult], snapshot: BoardSnapshot) -> list[RefdesSignOffResult]:
    """Stamp board_uuid and project_fingerprint onto sign-off results so they cannot be replayed on another board."""
    fp = snapshot_fingerprint(snapshot)
    buuid = snapshot.pcb_uuid or snapshot.board_name
    for r in results:
        r.board_uuid = buuid
        r.project_fingerprint = fp
    return results


def check_signoff_board_provenance(
    snapshot: BoardSnapshot,
    signoff_results: list[RefdesSignOffResult],
    *,
    include_non_pass: bool = False,
) -> list[dict[str, Any]]:
    """预检签核原器件的厂商与料号是否与板上实际放置器件一致（杜绝如用 AOS 手册给华朔 C700953 签核）。"""
    mismatches: list[dict[str, Any]] = []
    expected_buuid = snapshot.pcb_uuid or snapshot.board_name
    expected_fp = snapshot_fingerprint(snapshot)
    for sr in signoff_results:
        if not include_non_pass and sr.status != SignOffStatus.PASS:
            continue
        if sr.board_uuid and expected_buuid and sr.board_uuid != expected_buuid:
            mismatches.append({
                "refdes": sr.refdes,
                "kind": "BOARD_UUID_MISMATCH",
                "signoff_board_uuid": sr.board_uuid,
                "actual_board_uuid": expected_buuid,
            })
        if sr.project_fingerprint and sr.project_fingerprint != expected_fp:
            mismatches.append({
                "refdes": sr.refdes,
                "kind": "PROJECT_FINGERPRINT_MISMATCH",
                "signoff_fingerprint": sr.project_fingerprint[:16],
                "actual_fingerprint": expected_fp[:16],
            })
        comp = snapshot.components.get(sr.refdes)
        if not comp:
            mismatches.append({"refdes": sr.refdes, "kind": "REFDES_MISSING_IN_BOARD"})
            continue
        board_mfr = comp.properties.get("Manufacturer")
        c_board = _canonical_manufacturer(str(board_mfr) if board_mfr else None)
        c_sheet = _canonical_manufacturer(sr.original_manufacturer)
        if c_board and c_sheet and c_board != c_sheet:
            mismatches.append({
                "refdes": sr.refdes,
                "kind": "MANUFACTURER_MISMATCH",
                "board_manufacturer": str(board_mfr),
                "board_lcsc": comp.lcsc_part,
                "board_mpn": comp.manufacturer_part or comp.device_name,
                "datasheet_manufacturer": sr.original_manufacturer,
                "datasheet_part": sr.original_part,
            })
        placed = comp.manufacturer_part or comp.device_name
        if placed.strip().casefold() != sr.original_part.strip().casefold():
            mismatches.append({"refdes": sr.refdes, "kind": "ORIGINAL_MPN_MISMATCH",
                               "board_mpn": placed, "datasheet_part": sr.original_part})
    return mismatches


def apply_board_provenance_gate(snapshot: BoardSnapshot, results: list[RefdesSignOffResult]):
    """A shared original sheet cannot authorize any replacements if a placement disagrees."""
    mismatches = check_signoff_board_provenance(snapshot, results, include_non_pass=True)
    if mismatches:
        reason = "板上原件与所选手册溯源不符。" + "。".join(
            f"{m['refdes']} {m['kind']} 板上 {m.get('board_mpn', '?')} {m.get('board_manufacturer', '')}"
            f" / 手册 {m.get('datasheet_part', '?')} {m.get('datasheet_manufacturer', '')}" for m in mismatches
        )
        for result in results:
            if not any(c.check_id == "board_provenance" for c in result.checks):
                result.checks.insert(0, CheckItemResult(
                    check_id="board_provenance", title="板上原件与所选手册溯源一致",
                    status=SignOffStatus.REJECT, reason=reason,
                ))
            result.status = SignOffStatus.REJECT
            result.summary = reason
    return bind_results_to_snapshot(results, snapshot)


def check_pending_sch_pcb_sync_drift(snapshot: BoardSnapshot) -> list[dict[str, Any]]:
    """预检原理图与 PCB 之间是否已存在未同步的脏差异（防止 `importChanges(force=true)` 误带无关改动）。"""
    drifts: list[dict[str, Any]] = []
    if not snapshot.pcb_components:
        return drifts

    sch_refs = set(snapshot.components.keys())
    pcb_refs = set(snapshot.pcb_components.keys())

    only_sch = sorted(sch_refs - pcb_refs)
    only_pcb = sorted(pcb_refs - sch_refs)
    if only_sch:
        drifts.append({"kind": "MISSING_IN_PCB", "refdes": only_sch})
    if only_pcb:
        drifts.append({"kind": "EXTRA_IN_PCB", "refdes": only_pcb})

    for ref in sorted(sch_refs & pcb_refs):
        sc = snapshot.components[ref]
        pc = snapshot.pcb_components[ref]
        if sc.device_name and pc.device_name and sc.device_name != pc.device_name:
            drifts.append({
                "kind": "DEVICE_MISMATCH_BEFORE_ECO",
                "refdes": ref,
                "sch_device": sc.device_name,
                "pcb_device": pc.device_name,
            })
        # 校核原理图已有明确网络与 PCB 焊盘网络是否已提前失配
        for pin_num, sch_net in sc.pin_nets.items():
            pcb_net = pc.pad_nets.get(pin_num)
            if pcb_net is not None and pcb_net != sch_net:
                drifts.append({
                    "kind": "NET_MISMATCH_BEFORE_ECO",
                    "refdes": ref,
                    "pin": pin_num,
                    "sch_net": sch_net,
                    "pcb_net": pcb_net,
                })
    return drifts


def create_sandbox_copy(original_dir: str | Path, sandbox_parent: str | Path) -> Path:
    """对整个 `.eprj3` 工程目录创建隔离工作副本。"""
    orig = Path(original_dir).resolve()
    if not orig.is_dir():
        raise FileNotFoundError(f"原始工程目录不存在: {orig}")
    parent = Path(sandbox_parent).resolve()
    parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    sandbox = parent / f"{orig.name}_eco_{ts}"
    idx = 1
    while sandbox.exists():
        sandbox = parent / f"{orig.name}_eco_{ts}_{idx}"
        idx += 1
    shutil.copytree(orig, sandbox)
    return sandbox


def execute_transactional_eco(
    original_project_dir: str | Path,
    signoff_results: list[RefdesSignOffResult],
    candidate_lcsc_or_name: str,
    sandbox_root: str | Path,
    board_name: Optional[str] = None,
    cli_bridge: Optional[LcedaCliBridge] = None,
    allow_dirty_pcb: bool = False,
    dry_run: bool = False,
    require_bound_snapshot: bool = False,
) -> EcoAuditReport:
    """执行事务级选择性 ECO 与重开四项硬断言审计。

    - 若所有位号均未 `PASS`，直接保全原件不触碰工程；
    - 若预检发现脏 PCB（未同步变更）且未显式允许，拒绝盲目全量导入并保全原件；
    - 若 CLI 执行或任一重开审计断言失败，自动标记 `rolled_back=True` 并校验原始工程字节指纹未变。
    """
    orig_dir = Path(original_project_dir).resolve()
    orig_digest_before = directory_digest(orig_dir)
    before_snapshot = load_board_snapshot(orig_dir, board_name=board_name)

    pass_refs = [r.refdes for r in signoff_results if r.status == SignOffStatus.PASS]
    preserved_refs = [r.refdes for r in signoff_results if r.status != SignOffStatus.PASS]

    report = EcoAuditReport(
        success=False,
        rolled_back=False,
        original_project_dir=str(orig_dir),
        target_refdes_replaced=[],
        target_refdes_preserved=preserved_refs,
        signoff_results=signoff_results,
    )

    # 1. 无通过位号 → 直接拦截，原始工程零修改
    if not pass_refs:
        report.rolled_back = True
        report.warnings.append("无签核通过（PASS）的目标位号，未执行任何工程写入，原工程完整保留。")
        report.diffs = {"original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before}
        return report

    # 1.5 预检签核原厂手册与板上实际器件的厂商溯源一致性（杜绝同名异厂错配，如 AOS C20917 vs 华朔 C700953）
    provenance_mismatches = check_signoff_board_provenance(before_snapshot, signoff_results)
    unbound = [r.refdes for r in signoff_results if not r.board_uuid or not r.project_fingerprint]
    if unbound:
        report.warnings.append("签核缺少 board_uuid 或 project_fingerprint，无法确认快照绑定。" + "、".join(unbound))
        if require_bound_snapshot:
            provenance_mismatches.extend({"kind": "UNBOUND_SNAPSHOT", "refdes": ref} for ref in unbound)
    if provenance_mismatches:
        report.rolled_back = True
        report.errors.append(
            f"预检拦截（溯源拦截）：签核原件与板上实际器件不一致（{provenance_mismatches[0]}）"
        )
        report.diffs = {
            "provenance_mismatches": provenance_mismatches,
            "original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before,
        }
        return report

    # 2. 预检 PCB 与原理图是否已存在无关待导入变更
    pending_drifts = check_pending_sch_pcb_sync_drift(before_snapshot)
    report.precheck_clean = len(pending_drifts) == 0
    if pending_drifts and not allow_dirty_pcb:
        report.rolled_back = True
        report.errors.append(
            f"预检拦截：工程在 ECO 前已存在 {len(pending_drifts)} 处未同步的原理图/PCB 差异，"
            "为防止 importChanges(force=true) 混入无关改动，已中止改版并保全原件。"
        )
        report.diffs = {
            "pending_sync_drifts": pending_drifts,
            "original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before,
        }
        return report

    # 3. 整目录复制建立事务工作副本（永不原地改原件）
    sandbox_dir = create_sandbox_copy(orig_dir, sandbox_root)
    report.sandbox_project_dir = str(sandbox_dir)

    if dry_run:
        report.warnings.append("Dry-Run 模式：已完成整目录副本创建与前置校验，未调用编辑器写入。")
        report.diffs = {
            "planned_replace_refdes": pass_refs,
            "planned_preserve_refdes": preserved_refs,
            "original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before,
        }
        return report

    # 4. 真实调用嘉立创 EDA CLI 在工作副本上执行选择性替换
    bridge = cli_bridge
    if bridge is None:
        try:
            bridge = LcedaCliBridge()
        except LcedaCliError as exc:
            report.rolled_back = True
            report.errors.append(str(exc))
            report.diffs = {"original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before}
            return report

    doc_status = bridge.doctor()
    if not (doc_status.get("ok") and (doc_status.get("value") or {}).get("connected")):
        report.rolled_back = True
        report.errors.append(
            "嘉立创 EDA 专业版桌面客户端当前未连接（doctor.connected=false），"
            "已安全降级中止写盘，原工程零改动。"
        )
        report.diffs = {"original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before}
        return report

    eprj3_files = list(sandbox_dir.glob("*.eprj3"))
    if not eprj3_files:
        report.rolled_back = True
        report.errors.append(f"沙箱副本中缺少 .eprj3 索引文件: {sandbox_dir}")
        return report

    created_sid: Optional[str] = None
    try:
        opened = bridge.open_project(eprj3_files[0], headless=False)
        created_sid = opened.get("sessionId")
        if not created_sid:
            raise LcedaCliError(f"打开工作副本未返回 sessionId: {opened}")

        cand_dev = bridge.lookup_lcsc_device(created_sid, candidate_lcsc_or_name)
        if not cand_dev:
            raise LcedaCliError(f"在系统立创库中未检索到候选器件: {candidate_lcsc_or_name}")
        resolved_mpn = (cand_dev.get("manufacturerPart") or cand_dev.get("name") or "").strip().upper()
        signed_mpns = {r.candidate_part.strip().upper() for r in signoff_results if r.status == SignOffStatus.PASS}
        if not resolved_mpn or signed_mpns != {resolved_mpn}:
            raise LcedaCliError(f"ECO 库目标料号 {resolved_mpn} 与签核候选料号 {sorted(signed_mpns)} 不一致")

        drc_ok_all = True
        replaced_actual: list[str] = []
        cli_steps: list[dict[str, Any]] = []

        for ref in pass_refs:
            comp = before_snapshot.components.get(ref)
            if not comp:
                raise LcedaCliError(f"待替换位号在原理图快照中不存在: {ref}")
            pcb_comp = before_snapshot.pcb_components.get(ref)
            conn_pins = dict(pcb_comp.pad_nets) if (pcb_comp and pcb_comp.pad_nets) else dict(comp.pin_nets)
            explicit_nc = dict(comp.properties.get("_explicit_no_connect_pins") or {})
            step_res = bridge.replace_component_and_sync(
                session_id=created_sid,
                schematic_name=comp.schematic_name or "Schematic1",
                page_name=comp.page_name or "P1",
                primitive_id=comp.primitive_id,
                target_library_uuid=cand_dev["libraryUuid"],
                target_device_name=cand_dev["name"],
                sync_pcb=bool(before_snapshot.pcb_files),
                board_name=before_snapshot.pcb_uuid,
                refdes=ref,
                connected_pin_nets=conn_pins,
                explicit_no_connect_pins=explicit_nc,
            )
            cli_steps.append({"refdes": ref, "result": step_res})
            if not step_res.get("replaced"):
                raise LcedaCliError(f"位号 {ref} 替换被编辑器拒绝: {step_res.get('replaceResult')}")
            if (
                step_res.get("drcAfterErrors", 0) > step_res.get("drcBeforeErrors", 0)
                or step_res.get("drcAfterWarnings", 0) > step_res.get("drcBeforeWarnings", 0)
                or step_res.get("pcbDrcAfterViolations", 0) > step_res.get("pcbDrcBeforeViolations", 0)
                or step_res.get("pcbDrcAfterFailedItems", 0) > 0
                or step_res.get("pcbDrcAfterState") == "incomplete"
                or (step_res.get("pcbDrcBeforeState") == "passed" and step_res.get("pcbDrcAfterState") not in ("passed", "skipped"))
                or step_res.get("ratlinesAfter", 0) > step_res.get("ratlinesBefore", 0)
            ):
                drc_ok_all = False
            replaced_actual.append(ref)

        # 关闭本次 CLI 会话，确保磁盘完全落盘后再做“重开级”源码校验与真实客户端重开复验
        bridge.close_session(created_sid, destroy=True)
        created_sid = None

        # 5. 对工作副本全部 .esch2 与 .epcb2 执行原生 `lceda-pro format validate`（二者均计入硬门控）
        validate_results: list[dict[str, Any]] = []
        all_fmt_ok = True
        for fpath in list(sandbox_dir.rglob("*.esch2")) + list(sandbox_dir.rglob("*.epcb2")):
            vres = bridge.format_validate(fpath)
            v_ok = bool(vres.get("ok") and (vres.get("value") or {}).get("ok"))
            validate_results.append({"file": str(fpath.relative_to(sandbox_dir)), "ok": v_ok})
            if not v_ok:
                all_fmt_ok = False

        # 5.5 真实在全新客户端会话中重开落盘后的 .eprj3，复核 SCH 错误/警告、PCB totalCount/state/failedItems 与飞线零回归
        first_comp = before_snapshot.components.get(replaced_actual[0]) if replaced_actual else None
        reopen_native_audit = bridge.audit_reopened_project(
            eprj3_files[0],
            schematic_name=(first_comp.schematic_name if first_comp and first_comp.schematic_name else "Schematic1"),
            page_name=(first_comp.page_name if first_comp and first_comp.page_name else "P1"),
            check_pcb=bool(before_snapshot.pcb_files),
            board_name=before_snapshot.pcb_uuid,
        )
        baseline_step = cli_steps[0]["result"] if cli_steps else {}
        reopen_pcb_state = reopen_native_audit.get("pcbState")
        has_pcb = bool(before_snapshot.pcb_files)
        pcb_reopen_invalid = has_pcb and (
            reopen_pcb_state in (None, "", "skipped", "unknown", "incomplete", "missing_pcb")
            or (baseline_step.get("pcbDrcBeforeState") == "passed" and reopen_pcb_state != "passed")
        )
        if (
            reopen_native_audit.get("schDrcErrors", 0) > baseline_step.get("drcBeforeErrors", 0)
            or reopen_native_audit.get("schDrcWarnings", 0) > baseline_step.get("drcBeforeWarnings", 0)
            or reopen_native_audit.get("pcbTotalCount", 0) > baseline_step.get("pcbDrcBeforeViolations", 0)
            or reopen_native_audit.get("pcbFailedItems", 0) > 0
            or pcb_reopen_invalid
            or reopen_native_audit.get("ratlinesTotal", 0) > baseline_step.get("ratlinesBefore", 0)
        ):
            drc_ok_all = False

        # 6. 重开并加载修改后的完整快照，执行四项硬断言审计（含改后目标料号与立创编号精确核对）
        after_snapshot = load_board_snapshot(sandbox_dir, board_name=before_snapshot.pcb_uuid or board_name)
        sr_by_ref = {r.refdes: r for r in signoff_results}
        cand_lcsc_exp = (
            cand_dev.get("supplierId")
            or (candidate_lcsc_or_name.upper() if candidate_lcsc_or_name.upper().startswith("C") else None)
        )
        expected_after_parts = {
            ref: {
                "part": sr_by_ref[ref].candidate_part if ref in sr_by_ref else cand_dev.get("name"),
                "lcsc": cand_lcsc_exp,
            }
            for ref in replaced_actual
        }
        diff_res = diff_board_snapshots(
            before=before_snapshot,
            after=after_snapshot,
            replaced_refdes=replaced_actual,
            preserved_refdes=preserved_refs,
            expected_after_parts=expected_after_parts,
        )

        report.target_refdes_replaced = replaced_actual
        report.bom_verified = bool(diff_res["bom_ok"])
        report.pad_net_verified = bool(diff_res["pad_net_ok"])
        report.zero_collateral_drift = bool(diff_res["zero_collateral_drift"])
        report.drc_no_regression = drc_ok_all
        report.format_validate_ok = all_fmt_ok
        report.diffs = {
            **diff_res,
            "bom_before": before_snapshot.bom_groups,
            "bom_after": after_snapshot.bom_groups,
            "cli_steps": cli_steps,
            "reopen_native_audit": reopen_native_audit,
            "format_validate": validate_results,
            "original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before,
        }

        all_passed = (
            report.bom_verified
            and report.pad_net_verified
            and report.zero_collateral_drift
            and report.drc_no_regression
            and report.format_validate_ok
            and report.diffs["original_digest_unchanged"]
        )
        report.success = all_passed
        report.rolled_back = not all_passed
        if not all_passed:
            report.errors.append("重开四项硬断言未全部通过，已标记事务失败并保留原始工程完好无损。")

    except Exception as exc:
        report.success = False
        report.rolled_back = True
        report.errors.append(f"ECO 执行中断: {exc}")
        report.diffs["original_digest_unchanged"] = directory_digest(orig_dir) == orig_digest_before
    finally:
        if created_sid:
            try:
                bridge.close_session(created_sid, destroy=True)
            except Exception:
                pass

    return report


def render_eco_markdown(report: EcoAuditReport) -> str:
    """生成清晰可追溯的 Markdown 签核与 ECO 审计报告。"""
    lines = [
        "# SpecGuard-EDA 替代料签核与事务级 ECO 审计报告",
        "",
        f"- **原始工程目录**：`{report.original_project_dir}`",
        f"- **事务工作副本**：`{report.sandbox_project_dir or '未写入（已拦截保全原件）'}`",
        f"- **最终状态**：`{'SUCCESS' if report.success else 'ROLLED_BACK / PRESERVED'}`",
        f"- **替换位号**：`{', '.join(report.target_refdes_replaced) or '无'}`",
        f"- **保留位号**：`{', '.join(report.target_refdes_preserved) or '无'}`",
        "",
        "## 一、四项重开硬断言核验",
        "",
        "| 核验项 | 状态 |",
        "| :--- | :---: |",
        f"| 预检无脏 PCB 差异 | {'PASS' if report.precheck_clean else 'FAIL/SKIP'} |",
        f"| 目标位号 BOM 更新与拆分 | {'PASS' if report.bom_verified else 'FAIL/SKIP'} |",
        f"| 全部 PCB 焊盘→网络（pad→net）等价 | {'PASS' if report.pad_net_verified else 'FAIL/SKIP'} |",
        f"| 非目标布局布线零旁改 | {'PASS' if report.zero_collateral_drift else 'FAIL/SKIP'} |",
        f"| 原理图 DRC 零回归 | {'PASS' if report.drc_no_regression else 'FAIL/SKIP'} |",
        f"| 源码 `format validate` 校验 | {'PASS' if report.format_validate_ok else 'FAIL/SKIP'} |",
        f"| 原始工程字节指纹零改动 | {'PASS' if report.diffs.get('original_digest_unchanged', True) else 'FAIL'} |",
        "",
        "## 二、逐位号跨手册电气签核详情",
        "",
    ]

    for sr in report.signoff_results:
        lines.append(f"### 位号 `{sr.refdes}`：`{sr.original_part}` → `{sr.candidate_part}` —— **{sr.status.value}**")
        lines.append(f"- **摘要**：{sr.summary}")
        lines.append(
            f"- **关联网络**：供电 `{sr.supply_net}` | 输出 `{sr.output_net}` | 使能 `{sr.en_net}` | 地 `{sr.gnd_net}`"
        )
        lines.append(f"- **工况来源**：`{sr.condition.source_note}`")
        lines.append("")
        lines.append("| 核验项 | 结论 | 量化公式 / 裕量 | 说明与手册依据 |")
        lines.append("| :--- | :---: | :--- | :--- |")
        for ck in sr.checks:
            ev_s = "; ".join(f"{e.part_number} {e.section} P.{e.page}" for e in ck.evidence)
            note = ck.reason + (f" ({ev_s})" if ev_s else "")
            lines.append(f"| {ck.title} | **{ck.status.value}** | `{ck.formula}` | {note} |")
        lines.append("")

    if report.errors:
        lines.append("## 三、错误与拦截记录")
        for err in report.errors:
            lines.append(f"- {err}")
        lines.append("")

    if report.warnings:
        lines.append("## 四、提示信息")
        for w in report.warnings:
            lines.append(f"- {w}")
        lines.append("")

    return "\n".join(lines)
