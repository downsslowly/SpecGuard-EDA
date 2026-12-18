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
import math
import re
import shutil
import time
from uuid import uuid4
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from specguard_eda.cli_bridge import LcedaCliBridge, LcedaCliError
from specguard_eda.eprj3_parser import (
    _canonical_json, analyze_component_net_integrity, component_identity, diff_board_snapshots, embedded_lcsc_errors,
    load_board_snapshot, locate_refdes_context,
    primary_lcsc_errors, primary_topology_errors, verify_orthogonal_pad_equivalence,
)
from specguard_eda.models import (
    BoardSnapshot,
    CheckItemResult,
    DeviceSpecSheet,
    EcoAuditReport,
    RefdesContext,
    RefdesSignOffResult,
    SignOffStatus,
)
from specguard_eda.part_catalog import resolve_candidate_lcsc, trusted_catalog_lcsc, validate_mlcc_identity
from specguard_eda.signoff_engine import _capacitor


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
    """Compute a deterministic fingerprint binding sign-off results to one specific board snapshot
    (including schematic component values/MPNs/pins AND PCB placement/rotation/layer/pad_nets)."""
    payload = {
        "project_name": snapshot.project_name,
        "board_name": snapshot.board_name,
        "pcb_uuid": snapshot.pcb_uuid,
        "pcb_routing_digest": snapshot.pcb_routing_digest,
        "duplicate_refdes_issues": sorted(snapshot.duplicate_refdes_issues, key=_canonical_json),
        "ticket_conflicts": sorted(snapshot.ticket_conflicts, key=_canonical_json),
        "components": [
            (ref, comp.manufacturer_part, comp.device_name, comp.lcsc_part, comp.footprint, comp.value,
             comp.raw_values, comp.voltage_rating, comp.raw_voltage_ratings, comp.properties.get("Voltage Rating"),
             comp.add_into_bom, comp.pin_names, comp.pin_nets, comp.properties.get("Manufacturer"),
             comp.properties.get("_raw_identity_texts"), comp.properties.get("_explicit_no_connect_pins"))
            for ref, comp in sorted(snapshot.components.items())
        ],
        "pcb_components": [
            (ref, pc.device_name, pc.manufacturer_part, pc.lcsc_part, pc.footprint, pc.layer, pc.x, pc.y, pc.rotation,
             pc.value, pc.raw_values, pc.voltage_rating, pc.raw_voltage_ratings,
             pc.raw_identity_texts, pc.pad_nets, pc.footprint_pad_digest, pc.pad_geometries,
             pc.pad_net_bindings, pc.pad_net_integrity_issues)
            for ref, pc in sorted(snapshot.pcb_components.items())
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
        if comp.add_into_bom is False:
            mismatches.append({
                "refdes": sr.refdes,
                "kind": "PRIMARY_COMPONENT_DNP",
                "board_mpn": comp.manufacturer_part or comp.device_name,
                "board_lcsc": comp.lcsc_part,
                "add_into_bom": False,
            })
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
        conflicts = primary_lcsc_errors(comp, snapshot.pcb_components.get(sr.refdes), sr.original_part)
        if conflicts:
            mismatches.append({"refdes": sr.refdes, "kind": "ORIGINAL_LCSC_MISMATCH",
                               "board_mpn": placed, "datasheet_part": sr.original_part, "issues": conflicts})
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
            board_check = next((c for c in result.checks if c.check_id == "board_provenance"), None)
            if board_check is not None:
                result.checks.remove(board_check)
                result.checks.insert(0, board_check)
            else:
                result.checks.insert(0, CheckItemResult(
                    check_id="board_provenance", title="板上原件与所选手册溯源一致",
                    status=SignOffStatus.REJECT, reason=reason,
                ))
            result.status = SignOffStatus.REJECT
            result.summary = reason
    return bind_results_to_snapshot(results, snapshot)


def check_pending_sch_pcb_sync_drift(snapshot: BoardSnapshot) -> list[dict[str, Any]]:
    """预检原理图与 PCB 之间是否已存在未同步的脏差异（防止 `importChanges(force=true)` 误带无关改动）。"""
    drifts = [*snapshot.duplicate_refdes_issues, *snapshot.ticket_conflicts]
    if not snapshot.pcb_components and not snapshot.pcb_files:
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
        if (
            sc.manufacturer_part
            and pc.manufacturer_part
            and "".join(ch for ch in sc.manufacturer_part.upper() if ch.isalnum())
            != "".join(ch for ch in pc.manufacturer_part.upper() if ch.isalnum())
        ):
            drifts.append({
                "kind": "MPN_MISMATCH_BEFORE_ECO",
                "refdes": ref,
                "sch_mpn": sc.manufacturer_part,
                "pcb_mpn": pc.manufacturer_part,
            })
        if (
            sc.lcsc_part
            and pc.lcsc_part
            and sc.lcsc_part.strip().upper() != pc.lcsc_part.strip().upper()
        ):
            drifts.append({
                "kind": "LCSC_MISMATCH_BEFORE_ECO",
                "refdes": ref,
                "sch_lcsc": sc.lcsc_part,
                "pcb_lcsc": pc.lcsc_part,
            })
        identity_errors = embedded_lcsc_errors(sc, pc)
        if ref.upper().startswith("C") and sc.add_into_bom:
            identity_errors.extend(validate_mlcc_identity(component_identity(sc, pc)))
        if identity_errors:
            drifts.append({"kind": "IDENTITY_MISMATCH_BEFORE_ECO", "refdes": ref, "issues": identity_errors})
        for issue in pc.pad_net_integrity_issues:
            drifts.append({"kind": "PAD_NET_BINDING_BEFORE_ECO", "refdes": ref, **issue})
        for issue in analyze_component_net_integrity(sc, pc):
            drifts.append({"kind": "NET_MISMATCH_BEFORE_ECO", "refdes": ref, **issue})
    return drifts


def _extract_required_peripheral_plan(sr: RefdesSignOffResult) -> list[dict[str, Any]]:
    """读取联合签核（JOINT_PASS_WITH_PERIPHERAL_ECO）结构化绑定的必备外围升级计划。

    严禁从用户可控的 `condition.source_note` 自由文本正则解析安全约束，
    所有外围位号、角色、目标 MPN 与立创编号必须来自结构化字段 `required_peripheral_plan`。
    """
    plan: list[dict[str, Any]] = []
    for raw in sr.required_peripheral_plan or []:
        if not isinstance(raw, dict):
            continue
        ref = str(raw.get("refdes") or "").strip()
        if not ref:
            continue
        plan.append({
            "refdes": ref,
            "role": str(raw.get("role") or "").strip(),
            "from_part": str(raw.get("from_part") or "").strip(),
            "from_lcsc": str(raw.get("from_lcsc") or "").strip(),
            "to_part": str(raw.get("to_part") or "").strip(),
            "to_lcsc": str(raw.get("to_lcsc") or "").strip().upper(),
            "footprint": str(raw.get("footprint") or "").strip(),
        })
    return plan


def _extract_required_peripherals(sr: RefdesSignOffResult) -> list[str]:
    """返回联合签核结构化绑定的必备外围位号列表。"""
    return list(dict.fromkeys(it["refdes"] for it in _extract_required_peripheral_plan(sr)))


def _evaluate_reopen_native_audit(
    reopen_native_audit: Any,
    baseline_step: dict[str, Any],
    *,
    has_pcb: bool,
    expected_pcb_uuid: Optional[str] = None,
) -> tuple[bool, list[str]]:
    """对客户端重开复验回执执行严格 fail-closed 检查：缺失任一关键计数字段、板级 UUID 错配或任一指标回归均判失败。"""
    issues: list[str] = []
    if not isinstance(reopen_native_audit, dict):
        return False, ["reopen_native_audit 缺失或非对象结构"]

    def _req_int(key: str) -> Optional[int]:
        if key not in reopen_native_audit:
            issues.append(f"reopen_native_audit 缺少必填字段 {key}")
            return None
        val = reopen_native_audit[key]
        if type(val) is not int or val < 0:
            issues.append(f"reopen_native_audit.{key} 非法值: {val!r}")
            return None
        return val

    sch_err = _req_int("schDrcErrors")
    sch_warn = _req_int("schDrcWarnings")
    sch_total = _req_int("schDrcTotal")
    base_err = int(baseline_step.get("drcBeforeErrors", 0) or 0)
    base_warn = int(baseline_step.get("drcBeforeWarnings", 0) or 0)
    if sch_err is not None and sch_err > base_err:
        issues.append(f"SCH DRC 错误回归: {base_err} -> {sch_err}")
    if sch_warn is not None and sch_warn > base_warn:
        issues.append(f"SCH DRC 警告回归: {base_warn} -> {sch_warn}")
    if sch_total is not None and sch_total > base_err + base_warn:
        issues.append(f"SCH DRC 总数回归: baseline={base_err + base_warn}, after={sch_total}")

    if has_pcb:
        reopen_pcb_state = reopen_native_audit.get("pcbState")
        if reopen_pcb_state in (None, "", "skipped", "unknown", "incomplete", "missing_pcb"):
            issues.append(f"PCB 重开状态无效: {reopen_pcb_state!r}")
        elif baseline_step.get("pcbDrcBeforeState") == "passed" and reopen_pcb_state != "passed":
            issues.append(f"PCB 重开状态回归: passed -> {reopen_pcb_state!r}")

        if expected_pcb_uuid:
            got_uuid = str(reopen_native_audit.get("pcbUuid") or "").strip()
            if got_uuid != str(expected_pcb_uuid).strip():
                issues.append(f"PCB 重开回执板 UUID 不符: 期望 {expected_pcb_uuid!r}, 实际 {got_uuid!r}")

        pcb_total = _req_int("pcbTotalCount")
        pcb_failed = _req_int("pcbFailedItems")
        pcb_viol = _req_int("pcbViolationsCount")
        ratlines = _req_int("ratlinesTotal")
        base_pcb_v = int(baseline_step.get("pcbDrcBeforeViolations", 0) or 0)
        base_rat = int(baseline_step.get("ratlinesBefore", 0) or 0)
        if pcb_total is not None and pcb_total > base_pcb_v:
            issues.append(f"PCB DRC 违例数回归: {base_pcb_v} -> {pcb_total}")
        if pcb_failed is not None and pcb_failed > 0:
            issues.append(f"PCB 重开存在失败检查项: {pcb_failed}")
        if pcb_viol is not None and pcb_viol > base_pcb_v:
            issues.append(f"PCB 违例计数回归: baseline={base_pcb_v}, after={pcb_viol}")
        if ratlines is not None and ratlines > base_rat:
            issues.append(f"PCB 重开飞线数回归: {base_rat} -> {ratlines}")

    return len(issues) == 0, issues


class _CleanupFailure(OSError):
    def __init__(self, cause: Exception, residual: list[Path]):
        super().__init__(f"{cause}，未能清理 {', '.join(map(str, residual))}")
        self.residual = residual


def _cleanup_paths(paths: list[Path]) -> list[Path]:
    """只处理本次事务创建的目录，逐项重试并按实际残留路径报告结果。"""
    residual = []
    for path in dict.fromkeys(paths):
        formal = "_eco_" in path.name and not path.name.startswith(("_staging_", "_promote_tmp_"))
        for attempt in range(3):
            if not path.exists():
                break
            if formal:
                # 先撤离正式命名空间。若锁也禁止改名，按原路径删除并重试。
                try:
                    path = path.rename(path.with_name(f"_abrt_{uuid4().hex[:8]}"))
                    formal = False
                except OSError:
                    pass
            try:
                shutil.rmtree(path, ignore_errors=True)
            except OSError:
                pass
            if not path.exists():
                break
            if attempt < 2:
                time.sleep(0.1 * (attempt + 1))
        if path.exists():
            residual.append(path)
    return residual


def _report_cleanup(report: EcoAuditReport, paths: list[Path], *, retained: Optional[Path] = None) -> None:
    residual = _cleanup_paths(paths)
    report.diffs["aborted_staging_cleaned"] = not residual and not (retained and retained.exists())
    if residual:
        report.diffs["residual_locked_paths"] = [str(p) for p in residual]
        report.errors.append("文件被锁或访问受限，以下回滚残留不可交付，请解除占用后清理：" + "、".join(map(str, residual)))
    if retained and retained.exists():
        report.warnings.append(f"按调用方要求保留失败暂存目录，禁止交付：{retained}")


def create_sandbox_copy(
    original_dir: str | Path,
    sandbox_parent: str | Path,
    *,
    prefix: str = "",
) -> Path:
    """对整个 `.eprj3` 工程目录创建隔离工作副本；若复制中途发生磁盘异常则清理半成品目录。"""
    orig = Path(original_dir).resolve()
    if not orig.is_dir():
        raise FileNotFoundError(f"原始工程目录不存在: {orig}")
    parent = Path(sandbox_parent).resolve()
    parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    sandbox = parent / f"{prefix}{orig.name}_eco_{ts}"
    idx = 1
    while sandbox.exists():
        sandbox = parent / f"{prefix}{orig.name}_eco_{ts}_{idx}"
        idx += 1
    try:
        shutil.copytree(orig, sandbox)
    except Exception as exc:
        residual = _cleanup_paths([sandbox])
        if residual:
            raise _CleanupFailure(exc, residual) from exc
        raise
    return sandbox


def _verify_manifest(root: Path, expected: dict[str, str]) -> None:
    if not expected or _per_file_sha256(root) != expected:
        raise RuntimeError(f"目录内容与审计时逐文件 SHA-256 清单不符：{root.name}")


def _promote_staging_dir(
    staging_dir: Path, original_name: str, sandbox_parent: Path,
    audited_manifest: Optional[dict[str, str]] = None,
) -> Path:
    """始终以重开审计时的清单为准，重试或复制期间禁止重新取基线。"""
    if staging_dir.resolve().parent != sandbox_parent.resolve() or Path(original_name).name != original_name:
        raise ValueError("暂存副本与交付副本必须位于同一沙箱父目录")
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    target = sandbox_parent / f"{original_name}_eco_{ts}"
    idx = 1
    while target.exists():
        target = sandbox_parent / f"{original_name}_eco_{ts}_{idx}"
        idx += 1
    tmp_target = sandbox_parent / f"_promote_tmp_{uuid4().hex}"
    promoted = False
    try:
        if audited_manifest is None:
            audited_manifest = _per_file_sha256(staging_dir)
        for attempt in range(10):
            try:
                staging_dir.rename(target)
                promoted = True
                break
            except PermissionError:
                time.sleep(0.2 * (attempt + 1))
        else:
            # 长锁下先复制到同级临时目录。正式名称只通过原子重命名出现。
            shutil.copytree(staging_dir, tmp_target)
            _verify_manifest(tmp_target, audited_manifest)
            _verify_manifest(staging_dir, audited_manifest)
            tmp_target.rename(target)
            promoted = True
        _verify_manifest(target, audited_manifest)
        if _cleanup_paths([staging_dir]):
            raise OSError("复制提升后暂存目录仍被锁定")
        return target
    except Exception as exc:
        residual = _cleanup_paths(([target] if promoted else []) + [tmp_target, staging_dir])
        if residual:
            raise _CleanupFailure(exc, residual) from exc
        raise


def _result_category(sr: RefdesSignOffResult, ctx: RefdesContext) -> str:
    if sr.board_cap_limits or any(c.check_id == "cout_stability" for c in sr.checks):
        return "ldo"
    if ctx.gate_net or ctx.source_net or ctx.drain_net:
        return "mosfet"
    return "generic"


def delivered_parts(board: BoardSnapshot, refs: list[str]) -> dict[str, dict[str, Optional[str]]]:
    """用重开后的实际器件为采购与审计提供同一份交付数据。"""
    parts = {}
    for ref in refs:
        sch = board.components[ref]
        pcb = board.pcb_components.get(ref)
        if (board.pcb_files or board.pcb_components) and pcb is None:
            raise ValueError(f"交付 PCB 缺失位号 {ref}")
        parts[ref] = {
            "part": sch.manufacturer_part or sch.device_name,
            "lcsc": sch.lcsc_part,
            "footprint": (pcb.footprint if pcb else None) or sch.footprint,
            "value": sch.value or (pcb.value if pcb else None),
        }
    return parts


def _verify_delivery(
    target: Path, audited_manifest: dict[str, str], before: BoardSnapshot,
    expected: dict[str, dict[str, str]], report: EcoAuditReport,
) -> None:
    """重读最终交付目录，重复结构审计并按原签核的电气边界复核实装电容。"""
    _verify_manifest(target, audited_manifest)
    final = load_board_snapshot(target, board_name=before.pcb_uuid)
    diff = diff_board_snapshots(before, final, list(expected), report.target_refdes_preserved, expected)
    if not (diff["bom_ok"] and diff["pad_net_ok"] and diff["zero_collateral_drift"]) or check_pending_sch_pcb_sync_drift(final):
        raise RuntimeError("交付副本重开后 BOM、网络或布局布线与已审计工程不一致")
    for sr in report.signoff_results:
        if sr.refdes not in expected:
            continue
        if sr.status != SignOffStatus.PASS or sr.refdes != sr.condition.refdes:
            raise RuntimeError(f"交付副本 {sr.refdes} 缺少匹配位号的 PASS 签核")
        ctx = locate_refdes_context(final, sr.refdes)
        category = _result_category(sr, ctx)
        errors = primary_topology_errors(ctx, category, sr.board_pinout,
                                         original_part=sr.candidate_part, condition=sr.condition)
        # 原工程指纹已在预检绑定。此处复核新板的候选器件及厂商，不能沿用原件的身份。
        delivered = sr.model_copy(update={
            "original_part": sr.candidate_part, "original_manufacturer": sr.candidate_manufacturer,
            "project_fingerprint": None,
        })
        errors.extend(str(m) for m in check_signoff_board_provenance(final, [delivered]))
        for check in sr.checks:
            if check.status != SignOffStatus.PASS:
                errors.append(f"{check.check_id} {check.status.value}，{check.reason}")
        if category == "ldo":
            sheet = DeviceSpecSheet(part_number=sr.candidate_part, params=sr.board_cap_limits)
            check = _capacitor(sheet, sr.condition, ctx)
            if check.status != SignOffStatus.PASS:
                errors.append(f"{check.status.value}，{check.reason}")
        if errors:
            raise RuntimeError(f"交付副本 {sr.refdes} 电气复核失败，{'，'.join(errors)}")
    report.diffs["delivered_parts"] = delivered_parts(final, list(expected))
    _verify_manifest(target, audited_manifest)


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

    # 1.25 若 PASS 签核绑定了必备外围器件（JOINT_PASS_WITH_PERIPHERAL_ECO），严禁通过单器件 ECO 绕过外围联动
    joint_bound_refs = {
        r.refdes: req_p
        for r in signoff_results
        if r.status == SignOffStatus.PASS
        for req_p in [_extract_required_peripherals(r)]
        if req_p
    }
    if joint_bound_refs:
        report.rolled_back = True
        report.errors.append(
            f"预检拦截：位号 {joint_bound_refs} 的签核以联动升级外围器件为前提，"
            "严禁通过单物料 execute_transactional_eco 省略外围器件单独替换主芯片；请使用 execute_multipart_transactional_eco。"
        )
        report.diffs = {
            "missing_required_peripherals": joint_bound_refs,
            "original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before,
        }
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

    token = candidate_lcsc_or_name.strip().upper()
    plan = [{"refdes": r.refdes, "role": "primary_ic", "to_part": r.candidate_part,
             "to_lcsc": token if token != r.candidate_part.strip().upper() else None}
            for r in signoff_results if r.status == SignOffStatus.PASS]
    return _execute_staged_eco(
        report, before_snapshot, orig_digest_before, plan, sandbox_root,
        cli_bridge=cli_bridge, dry_run=dry_run, single_query=token,
    )


def solve_orthogonal_rotation_alignment(
    before_pads: dict[str, dict[str, Any]],
    imported_pads: dict[str, dict[str, Any]],
    *,
    center_x: float,
    center_y: float,
    orig_rotation_deg: float,
    imported_rotation_deg: float,
) -> dict[str, Any]:
    """受限正交旋角对齐求解器：在 {0°, 90°, 180°, 270°} 四个刚体正交角度中搜索唯一满足
    全引脚同网络铜区覆盖证明的目标封装旋角；无解或存在多解歧义时一律 fail-closed。
    """
    evaluations: list[dict[str, Any]] = []
    passing: list[dict[str, Any]] = []

    for candidate_rot in (0.0, 90.0, 180.0, 270.0):
        delta_deg = (candidate_rot - imported_rotation_deg) % 360.0
        rad = math.radians(delta_deg)
        c, s = math.cos(rad), math.sin(rad)
        rotated_pads: dict[str, dict[str, Any]] = {}
        for pin, pad in imported_pads.items():
            dx = float(pad["x"]) - center_x
            dy = float(pad["y"]) - center_y
            nx = center_x + dx * c - dy * s
            ny = center_y + dx * s + dy * c
            nrot = (float(pad.get("rotation", imported_rotation_deg) or 0.0) + delta_deg) % 360.0
            rotated_pads[pin] = {
                **pad,
                "x": round(nx, 4),
                "y": round(ny, 4),
                "rotation": round(nrot, 4),
            }
        proof = verify_orthogonal_pad_equivalence(
            before_pads,
            rotated_pads,
            orig_rotation_deg=orig_rotation_deg,
            new_rotation_deg=candidate_rot,
        )
        entry = {
            "candidate_rotation_deg": candidate_rot,
            "verified": proof["verified"],
            "min_clearance_mil": proof["min_clearance_mil"],
            "error_count": len(proof["errors"]),
            "proof": proof,
        }
        evaluations.append(entry)
        if proof["verified"]:
            passing.append(entry)

    if len(passing) == 1:
        chosen = passing[0]
        return {
            "solved": True,
            "unique_solution": True,
            "recommended_rotation_deg": chosen["candidate_rotation_deg"],
            "min_clearance_mil": chosen["min_clearance_mil"],
            "proof": chosen["proof"],
            "evaluations": evaluations,
        }
    return {
        "solved": False,
        "unique_solution": False,
        "recommended_rotation_deg": None,
        "min_clearance_mil": None,
        "reason": (
            "四个正交旋角（0°/90°/180°/270°）中无满足全焊盘铜区覆盖的解，请转人工核对封装。"
            if not passing
            else f"存在 {len(passing)} 个正交旋角均满足覆盖（歧义），拒绝自动猜角，请人工确认极性/一脚标识。"
        ),
        "evaluations": evaluations,
    }


def execute_multipart_transactional_eco(
    original_project_dir: str | Path,
    signoff_results: list[RefdesSignOffResult],
    eco_plan_items: list[dict[str, Any]],
    sandbox_root: str | Path,
    *,
    board_name: Optional[str] = None,
    allow_dirty_pcb: bool = False,
    dry_run: bool = False,
    cli_bridge: Optional[LcedaCliBridge] = None,
    require_bound_snapshot: bool = False,
    required_peripheral_refdes: Optional[list[str]] = None,
    keep_aborted_staging: bool = False,
    strict_peripheral_plan: bool = True,
    expected_primary_lcsc: Optional[str] = None,
) -> EcoAuditReport:
    """全有或全无（All-or-Nothing）多物料事务级工作副本 ECO（主器件 + 同封装外围阻容联动）。

    关键原子护栏：
    - 若主器件签核附带必备外围位号（`[required_peripherals=...]` 或 `required_peripheral_refdes`），
      但 `eco_plan_items` 缺少任一外围器件，立即在动手前 fail-closed 拦截；
    - 写盘模式先在临时暂存目录 `_staging_*` 执行全部替换与四项重开硬断言，仅在 100% 通过后
      原子提升为最终工作副本目录；任一步骤或断言失败立即清理半成品暂存目录、置
      `sandbox_project_dir=None`、`rolled_back=True`，并以目录 SHA-256 证明原工程逐字节零改动。
    """
    orig_dir = Path(original_project_dir).resolve()
    orig_digest_before = directory_digest(orig_dir)
    before_snapshot = load_board_snapshot(orig_dir, board_name=board_name)

    if not eco_plan_items:
        return EcoAuditReport(
            success=False,
            rolled_back=True,
            original_project_dir=str(orig_dir),
            errors=["多物料 ECO 计划为空，已中止改版。"],
            signoff_results=signoff_results,
            diffs={"original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before},
        )

    plan_refs = [str(it.get("refdes") or "").strip() for it in eco_plan_items]
    if any(not r for r in plan_refs) or len(set(plan_refs)) != len(plan_refs):
        return EcoAuditReport(
            success=False,
            rolled_back=True,
            original_project_dir=str(orig_dir),
            errors=["多物料 ECO 计划包含空位号或重复位号，已拒绝执行。"],
            signoff_results=signoff_results,
            diffs={"original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before},
        )

    eco_plan_items = [{**item, "refdes": ref, "role": str(item.get("role") or "").strip()}
                      for item, ref in zip(eco_plan_items, plan_refs)]
    missing_on_board = [r for r in plan_refs if r not in before_snapshot.components]
    if missing_on_board:
        return EcoAuditReport(
            success=False,
            rolled_back=True,
            original_project_dir=str(orig_dir),
            errors=[f"多物料 ECO 计划中的位号在工程中不存在: {missing_on_board}"],
            signoff_results=signoff_results,
            diffs={"original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before},
        )
    dnp_plan_refs = [r for r in plan_refs if before_snapshot.components[r].add_into_bom is False]
    if dnp_plan_refs:
        return EcoAuditReport(
            success=False,
            rolled_back=True,
            original_project_dir=str(orig_dir),
            errors=[f"多物料 ECO 计划包含板上不入 BOM (Add into BOM=no / DNP) 位号 {dnp_plan_refs}，已拒绝执行。"],
            signoff_results=signoff_results,
            diffs={"original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before},
        )

    sr_by_ref = {r.refdes: r for r in signoff_results}
    primary_refs = [it["refdes"] for it in eco_plan_items if it.get("role") == "primary_ic"]
    if not primary_refs:
        return EcoAuditReport(
            success=False,
            rolled_back=True,
            original_project_dir=str(orig_dir),
            errors=["多物料 ECO 计划缺少 primary_ic 主器件项，已拒绝执行。"],
            signoff_results=signoff_results,
            diffs={"original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before},
        )
    non_pass_primaries = [r for r in primary_refs if r not in sr_by_ref or sr_by_ref[r].status != SignOffStatus.PASS]
    preserved_refs = [r.refdes for r in signoff_results if r.status != SignOffStatus.PASS]

    report = EcoAuditReport(
        success=False,
        rolled_back=False,
        original_project_dir=str(orig_dir),
        target_refdes_replaced=[],
        target_refdes_preserved=preserved_refs,
        signoff_results=signoff_results,
    )
    if non_pass_primaries:
        report.rolled_back = True
        report.errors.append(f"主器件位号未全部通过签核（{non_pass_primaries}），严禁执行多物料 ECO。")
        report.diffs = {"original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before}
        return report

    # 结构化联合签核计划绑定校验：严格逐项核对主器件与必备外围位号/角色/目标料号/立创编号，
    # 拒绝缺失、篡改料号、额外塞入未签核位号或物理位号冲突。
    signed_periph_by_ref: dict[str, dict[str, Any]] = {}
    plan_binding_errors: list[str] = []
    for r in primary_refs:
        for pitem in _extract_required_peripheral_plan(sr_by_ref[r]):
            pref = pitem["refdes"]
            prev = signed_periph_by_ref.get(pref)
            if prev is not None and (
                prev["to_part"].casefold() != pitem["to_part"].casefold()
                or prev["to_lcsc"].upper() != pitem["to_lcsc"].upper()
                or (prev["role"] and pitem["role"] and prev["role"] != pitem["role"])
            ):
                plan_binding_errors.append(
                    f"联合签核外围位号 {pref} 存在目标冲突: {prev} vs {pitem}"
                )
            else:
                signed_periph_by_ref[pref] = pitem

    exp_prim_lcsc_norm = (
        expected_primary_lcsc.strip().upper()
        if expected_primary_lcsc and re.fullmatch(r"C[1-9][0-9]{3,}", expected_primary_lcsc.strip(), re.I)
        else ""
    )
    for it in eco_plan_items:
        pref = it["refdes"]
        sub_role = str(it.get("role") or "").strip()
        sub_part = str(it.get("to_part") or "").strip()
        sub_lcsc = str(it.get("to_lcsc") or "").strip().upper()
        if not sub_role:
            plan_binding_errors.append(f"位号 {pref} 缺少必填 role 字段，已拒绝执行")
        if not sub_part:
            plan_binding_errors.append(f"位号 {pref} 缺少必填目标料号 to_part 字段，已拒绝执行")
        if sub_role == "primary_ic":
            exp_part = sr_by_ref[pref].candidate_part.strip()
            if sub_part and sub_part.casefold() != exp_part.casefold():
                plan_binding_errors.append(
                    f"主器件 {pref} 计划目标料号 {sub_part} 与签核候选 {exp_part} 不符"
                )
            if exp_prim_lcsc_norm and sub_lcsc and sub_lcsc != exp_prim_lcsc_norm:
                plan_binding_errors.append(
                    f"主器件 {pref} 计划立创编号 {sub_lcsc} 与请求目标编号 {exp_prim_lcsc_norm} 不符"
                )
            if sub_lcsc:
                try:
                    resolve_candidate_lcsc(exp_part, sub_lcsc)
                except ValueError as exc:
                    plan_binding_errors.append(f"主器件 {pref} 计划立创编号与目录不符: {exc}")

    plan_peripherals = [it for it in eco_plan_items if it.get("role") != "primary_ic"]
    plan_peripheral_by_ref = {it["refdes"]: it for it in plan_peripherals}
    signed_periph_keys = list(signed_periph_by_ref.keys())
    enforce_exact_set = bool(signed_periph_by_ref) or strict_peripheral_plan

    # 绝不允许调用方传入的 required_peripheral_refdes 扩充已签核授权集合；仅可用于补充必选核对或被越权拦截
    caller_extra_req: list[str] = []
    required_peripherals = list(signed_periph_keys)
    if required_peripheral_refdes:
        for rr in required_peripheral_refdes:
            tok = str(rr).strip()
            if not tok:
                continue
            if enforce_exact_set and tok not in signed_periph_by_ref:
                caller_extra_req.append(tok)
            elif tok not in required_peripherals:
                required_peripherals.append(tok)

    missing_req_peripherals = [p for p in required_peripherals if p not in plan_peripheral_by_ref]
    allowed_periph_refs = set(signed_periph_keys) if enforce_exact_set else set(required_peripherals)
    extra_peripherals = (
        list(dict.fromkeys([
            *[p for p in plan_peripheral_by_ref if p not in allowed_periph_refs],
            *caller_extra_req,
        ]))
        if enforce_exact_set
        else []
    )
    periph_mismatches: list[dict[str, Any]] = []
    for pref, signed in signed_periph_by_ref.items():
        submitted = plan_peripheral_by_ref.get(pref)
        if not submitted:
            continue
        sub_part = str(submitted.get("to_part") or "").strip()
        sub_lcsc = str(submitted.get("to_lcsc") or "").strip().upper()
        sub_role = str(submitted.get("role") or "").strip()
        if signed["to_part"] and sub_part.casefold() != signed["to_part"].casefold():
            periph_mismatches.append({
                "refdes": pref,
                "field": "to_part",
                "expected": signed["to_part"],
                "actual": sub_part,
            })
        if signed["to_lcsc"] and sub_lcsc != signed["to_lcsc"]:
            periph_mismatches.append({
                "refdes": pref,
                "field": "to_lcsc",
                "expected": signed["to_lcsc"],
                "actual": sub_lcsc,
            })
        if signed["role"] and sub_role != signed["role"]:
            periph_mismatches.append({
                "refdes": pref,
                "field": "role",
                "expected": signed["role"],
                "actual": sub_role,
            })

    if missing_req_peripherals or extra_peripherals or periph_mismatches or plan_binding_errors:
        report.rolled_back = True
        if missing_req_peripherals:
            report.errors.append(
                f"多物料 ECO 缺少联合签核绑定的必备外围器件 {missing_req_peripherals}，"
                "严禁省略外围升级单独替换主芯片，已中止并保全原件。"
            )
        if extra_peripherals:
            report.errors.append(
                f"多物料 ECO 包含未经签核批准的额外外围位号 {extra_peripherals}，已拒绝执行并保全原件。"
            )
        if periph_mismatches:
            report.errors.append(
                f"多物料 ECO 外围目标料号/立创编号与联合签核绑定计划不符: {periph_mismatches}，已中止并保全原件。"
            )
        report.errors.extend(plan_binding_errors)
        report.diffs = {
            "missing_required_peripherals": missing_req_peripherals,
            "unapproved_extra_peripherals": extra_peripherals,
            "peripheral_plan_mismatches": periph_mismatches,
            "original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before,
        }
        return report

    provenance_mismatches = check_signoff_board_provenance(
        before_snapshot, [sr_by_ref[r] for r in primary_refs],
    )
    unbound = [r for r in primary_refs if not sr_by_ref[r].board_uuid or not sr_by_ref[r].project_fingerprint]
    if unbound and require_bound_snapshot:
        provenance_mismatches.extend({"kind": "UNBOUND_SNAPSHOT", "refdes": r} for r in unbound)
    if provenance_mismatches:
        report.rolled_back = True
        report.errors.append(f"多物料 ECO 溯源预检拦截: {provenance_mismatches[0]}")
        report.diffs = {
            "provenance_mismatches": provenance_mismatches,
            "original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before,
        }
        return report

    pending_drifts = check_pending_sch_pcb_sync_drift(before_snapshot)
    report.precheck_clean = len(pending_drifts) == 0
    if pending_drifts and not allow_dirty_pcb:
        report.rolled_back = True
        report.errors.append(f"预检拦截：工程存在 {len(pending_drifts)} 处未同步原理图/PCB 差异，已中止多物料 ECO。")
        report.diffs = {
            "pending_sync_drifts": pending_drifts,
            "original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before,
        }
        return report

    return _execute_staged_eco(
        report, before_snapshot, orig_digest_before, eco_plan_items, sandbox_root,
        cli_bridge=cli_bridge, dry_run=dry_run, keep_aborted_staging=keep_aborted_staging,
        required_peripherals=required_peripherals, expected_primary_lcsc=exp_prim_lcsc_norm,
    )


def _execute_staged_eco(
    report: EcoAuditReport, before_snapshot: BoardSnapshot, orig_digest_before: str,
    eco_plan_items: list[dict[str, Any]], sandbox_root: str | Path, *,
    cli_bridge: Optional[LcedaCliBridge], dry_run: bool, keep_aborted_staging: bool = False,
    required_peripherals: Optional[list[str]] = None, expected_primary_lcsc: str = "",
    single_query: Optional[str] = None,
) -> EcoAuditReport:
    """单料、多料使用同一份可信目标清单与同一条暂存、审计、提升、复核路径。"""
    orig_dir = Path(report.original_project_dir)
    sandbox_parent = Path(sandbox_root).resolve()
    preserved_refs = report.target_refdes_preserved
    sr_by_ref = {sr.refdes: sr for sr in report.signoff_results}
    expected_after_parts: dict[str, dict[str, str]] = {}
    try:
        for item in eco_plan_items:
            ref = item["refdes"]
            primary = item["role"] == "primary_ic"
            part = (sr_by_ref[ref].candidate_part if primary else item["to_part"]).strip()
            supplied = str(item.get("to_lcsc") or (expected_primary_lcsc if primary else "")).strip().upper()
            code = trusted_catalog_lcsc(part)
            if not code or (supplied and code != supplied):
                raise ValueError(f"{ref} 目标 {part} 缺少可信立创编号绑定或与目录冲突（请求 {supplied or '空'}）")
            if ref in expected_after_parts:
                raise ValueError(f"重复的 ECO 目标位号 {ref}")
            if primary:
                ctx = locate_refdes_context(before_snapshot, ref)
                sr = sr_by_ref[ref]
                errors = primary_topology_errors(ctx, _result_category(sr, ctx), sr.board_pinout,
                                                 original_part=sr.original_part, condition=sr.condition)
                if errors:
                    raise ValueError("，".join(errors))
            expected_after_parts[ref] = {"part": part, "lcsc": code}
        if dry_run:
            sandbox_dir = create_sandbox_copy(orig_dir, sandbox_parent)
            report.sandbox_project_dir = str(sandbox_dir)
            report.warnings.append("Dry-Run 模式：已完成整目录副本创建与全计划前置校验，未调用编辑器写入。")
            report.diffs = {
                "dry_run": True,
                "planned_replace_refdes": list(expected_after_parts),
                "planned_preserve_refdes": preserved_refs,
                "expected_after_parts": expected_after_parts,
                "original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before,
            }
            if single_query is None:
                report.diffs.update(planned_multipart_items=eco_plan_items, required_peripheral_refdes=required_peripherals)
            return report
        bridge = cli_bridge if cli_bridge is not None else LcedaCliBridge()
        doc_status = bridge.doctor()
        if not (doc_status.get("ok") and (doc_status.get("value") or {}).get("connected")):
            raise LcedaCliError("嘉立创 EDA 专业版桌面客户端未连接（doctor.connected=false），ECO 已中止，原工程零改动。")
        staging_dir = create_sandbox_copy(orig_dir, sandbox_parent, prefix="_staging_")
    except Exception as exc:
        report.rolled_back = True
        report.errors.append(f"ECO 预检中止：{exc}")
        report.diffs = {"original_digest_unchanged": directory_digest(orig_dir) == orig_digest_before}
        if isinstance(exc, _CleanupFailure):
            _report_cleanup(report, exc.residual)
        return report

    final_sandbox_dir: Optional[Path] = None
    eprj3_files = list(staging_dir.glob("*.eprj3"))
    created_sid: Optional[str] = None
    replaced_actual: list[str] = []
    cli_steps: list[dict[str, Any]] = []
    try:
        if not eprj3_files:
            raise RuntimeError(f"沙箱暂存副本缺少 .eprj3 索引文件: {staging_dir}")
        opened = bridge.open_project(eprj3_files[0], headless=False)
        created_sid = opened.get("sessionId")
        if not created_sid:
            raise LcedaCliError(f"打开工作副本未返回 sessionId: {opened}")

        # 原子前置解析：先全部查齐每个目标位号的立创库器件，任一缺失在动手改第 1 颗前即全量中止！
        resolved_devices: dict[str, dict[str, Any]] = {}
        for ref, expected in expected_after_parts.items():
            sku = single_query or expected["lcsc"]
            dev = bridge.lookup_lcsc_device(created_sid, sku)
            if not dev:
                raise LcedaCliError(f"系统立创库未检索到位号 {ref} 的目标物料: {sku}")
            resolved_mpn = (dev.get("manufacturerPart") or dev.get("name") or "").strip().upper()
            if resolved_mpn != expected["part"].upper():
                raise LcedaCliError(f"{ref} 库目标料号 {resolved_mpn} 与签核计划 {expected['part']} 不一致")
            resolved_lcsc = str(dev.get("supplierId") or "").strip().upper()
            if resolved_lcsc != expected["lcsc"]:
                raise LcedaCliError(f"{ref} 库立创编号 {resolved_lcsc or '空'} 与预期可信编号 {expected['lcsc']} 不一致")
            resolved_devices[ref] = dev

        drc_ok_all = True
        for step_idx, item in enumerate(eco_plan_items, 1):
            ref = item["refdes"]
            comp = before_snapshot.components[ref]
            pcb_comp = before_snapshot.pcb_components.get(ref)
            conn_pins = dict(pcb_comp.pad_nets) if (pcb_comp and pcb_comp.pad_nets) else dict(comp.pin_nets)
            explicit_nc = dict(comp.properties.get("_explicit_no_connect_pins") or {})
            dev = resolved_devices[ref]
            step_res = bridge.replace_component_and_sync(
                session_id=created_sid,
                schematic_name=comp.schematic_name or "Schematic1",
                page_name=comp.page_name or "P1",
                primitive_id=comp.primitive_id,
                target_library_uuid=dev["libraryUuid"],
                target_device_name=dev["name"],
                sync_pcb=bool(before_snapshot.pcb_files),
                board_name=before_snapshot.pcb_uuid,
                refdes=ref,
                connected_pin_nets=conn_pins,
                explicit_no_connect_pins=explicit_nc,
            )
            cli_steps.append({"step": step_idx, "refdes": ref, "role": item.get("role"), "result": step_res})
            if not step_res.get("replaced"):
                raise LcedaCliError(
                    f"ECO 事务在第 {step_idx}/{len(eco_plan_items)} 步（位号 {ref}）被编辑器拒绝，已触发全事务回滚: {step_res.get('replaceResult')}"
                )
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

        bridge.close_session(created_sid, destroy=True)
        created_sid = None

        validate_results: list[dict[str, Any]] = []
        all_fmt_ok = True
        for fpath in list(staging_dir.rglob("*.esch2")) + list(staging_dir.rglob("*.epcb2")):
            vres = bridge.format_validate(fpath)
            v_ok = bool(vres.get("ok") and (vres.get("value") or {}).get("ok"))
            validate_results.append({"file": str(fpath.relative_to(staging_dir)), "ok": v_ok})
            if not v_ok:
                all_fmt_ok = False

        first_comp = before_snapshot.components[replaced_actual[0]]
        reopen_native_audit = bridge.audit_reopened_project(
            eprj3_files[0],
            schematic_name=first_comp.schematic_name or "Schematic1",
            page_name=first_comp.page_name or "P1",
            check_pcb=bool(before_snapshot.pcb_files),
            board_name=before_snapshot.pcb_uuid,
        )
        baseline_step = cli_steps[0]["result"] if cli_steps else {}
        reopen_ok, _reopen_issues = _evaluate_reopen_native_audit(
            reopen_native_audit,
            baseline_step,
            has_pcb=bool(before_snapshot.pcb_files),
            expected_pcb_uuid=before_snapshot.pcb_uuid,
        )
        if not reopen_ok:
            drc_ok_all = False

        # 解析与断言前后均取清单，排除审计读取期间发生延迟落盘。
        read_manifest = _per_file_sha256(staging_dir)
        after_snapshot = load_board_snapshot(staging_dir, board_name=before_snapshot.pcb_uuid)
        diff_res = diff_board_snapshots(
            before=before_snapshot,
            after=after_snapshot,
            replaced_refdes=replaced_actual,
            preserved_refdes=preserved_refs,
            expected_after_parts=expected_after_parts,
        )
        post_sync_drifts = check_pending_sch_pcb_sync_drift(after_snapshot)
        post_sync_ok = len(post_sync_drifts) == 0

        report.bom_verified = bool(diff_res["bom_ok"]) and not any(
            d.get("kind") in ("DEVICE_MISMATCH_BEFORE_ECO", "MPN_MISMATCH_BEFORE_ECO",
                              "LCSC_MISMATCH_BEFORE_ECO", "IDENTITY_MISMATCH_BEFORE_ECO")
            for d in post_sync_drifts
        )
        report.pad_net_verified = bool(diff_res["pad_net_ok"]) and not any(
            d.get("kind") in ("NET_MISMATCH_BEFORE_ECO", "PAD_NET_BINDING_BEFORE_ECO", "MISSING_IN_PCB", "EXTRA_IN_PCB")
            for d in post_sync_drifts
        )
        report.zero_collateral_drift = bool(diff_res["zero_collateral_drift"])
        report.drc_no_regression = drc_ok_all
        report.format_validate_ok = all_fmt_ok
        report.diffs = {
            **diff_res,
            "post_eco_sync_drifts": post_sync_drifts,
            **({"multipart_plan": eco_plan_items, "required_peripheral_refdes": required_peripherals}
               if single_query is None else {}),
            "cli_steps": cli_steps,
            "reopen_native_audit": reopen_native_audit,
            "format_validate": validate_results,
        }
        if not (report.bom_verified and report.pad_net_verified and report.zero_collateral_drift
                and report.drc_no_regression and report.format_validate_ok and post_sync_ok):
            raise RuntimeError("ECO 重开四项硬断言未全部通过")
        audited_manifest = _per_file_sha256(staging_dir)
        if audited_manifest != read_manifest:
            raise RuntimeError("重开审计期间文件发生变化，已中止提升")
        final_sandbox_dir = _promote_staging_dir(staging_dir, orig_dir.name, sandbox_parent, audited_manifest)
        orig_unchanged = directory_digest(orig_dir) == orig_digest_before
        if not orig_unchanged:
            raise RuntimeError("提升过程中原始工程发生变化")
        report.sandbox_project_dir = str(final_sandbox_dir)
        report.target_refdes_replaced = replaced_actual
        report.diffs.update(
            audited_manifest=audited_manifest, expected_after_parts=expected_after_parts,
            bom_before=before_snapshot.bom_groups, bom_after=after_snapshot.bom_groups,
            original_digest_unchanged=orig_unchanged,
        )
        _verify_delivery(final_sandbox_dir, audited_manifest, before_snapshot, expected_after_parts, report)
        # 交付重读可能与编辑器延迟落盘重叠。成功前同时封闭源工程及交付清单的复核窗口。
        report.diffs["original_digest_unchanged"] = False
        if directory_digest(orig_dir) != orig_digest_before:
            raise RuntimeError("交付终检期间原始工程 SHA-256 摘要发生变化")
        _verify_manifest(final_sandbox_dir, audited_manifest)
        report.diffs["original_digest_unchanged"] = True
        report.success = True
        return report
    except Exception as exc:
        if created_sid:
            try:
                bridge.close_session(created_sid, destroy=True)
            except Exception as close_error:
                report.warnings.append(f"关闭编辑器会话失败，{close_error}")
        report.success = False
        report.rolled_back = True
        report.sandbox_project_dir = None
        report.target_refdes_replaced = []
        report.errors.append(f"ECO 事务中断并回滚，{exc}")
        report.diffs.update(partial_failure_aborted=True, completed_before_abort=replaced_actual, cli_steps=cli_steps)
        paths = [final_sandbox_dir] if final_sandbox_dir else []
        if isinstance(exc, _CleanupFailure):
            paths.extend(exc.residual)
        if not keep_aborted_staging:
            paths.append(staging_dir)
        _report_cleanup(report, paths, retained=staging_dir if keep_aborted_staging else None)
        report.diffs.pop("delivered_parts", None)
        try:
            unchanged = directory_digest(orig_dir) == orig_digest_before
            if report.diffs.get("original_digest_unchanged") is False:
                # 终检未通过时保留失败状态，同时单独记录清理后源工程的实测结果。
                report.diffs["source_digest_matches_after_rollback"] = unchanged
            else:
                report.diffs["original_digest_unchanged"] = unchanged
        except OSError as digest_error:
            report.diffs["original_digest_unchanged"] = False
            report.errors.append(f"无法复核原始工程摘要，{digest_error}")
        return report


def render_eco_markdown(report: EcoAuditReport) -> str:
    """生成清晰可追溯的 Markdown 签核与 ECO 审计报告。"""
    diffs = report.diffs or {}
    is_dry_run = bool(
        not report.success
        and not report.rolled_back
        and not report.errors
        and (
            diffs.get("dry_run")
            or "planned_replace_refdes" in diffs
            or any("dry-run" in str(w).lower() for w in (report.warnings or []))
        )
    )
    if is_dry_run:
        status_label = "DRY_RUN_PREVIEW"
        sandbox_label = (
            f"{report.sandbox_project_dir}（Dry-Run 隔离副本，未调用编辑器写入）"
            if report.sandbox_project_dir
            else "Dry-Run 预览（未写入磁盘，原工程零改动）"
        )
        replaced_display = ", ".join(diffs.get("planned_replace_refdes") or report.target_refdes_replaced) or "无"
        preserved_display = ", ".join(diffs.get("planned_preserve_refdes") or report.target_refdes_preserved) or "无"
    else:
        status_label = "SUCCESS" if report.success else "ROLLED_BACK / PRESERVED"
        sandbox_label = report.sandbox_project_dir or "未写入（已拦截保全原件）"
        replaced_display = ", ".join(report.target_refdes_replaced) or "无"
        preserved_display = ", ".join(report.target_refdes_preserved) or "无"

    lines = [
        "# SpecGuard-EDA 替代料签核与事务级 ECO 审计报告",
        "",
        f"- **原始工程目录**：`{report.original_project_dir}`",
        f"- **事务工作副本**：`{sandbox_label}`",
        f"- **最终状态**：`{status_label}`",
        f"- **{'计划替换位号' if is_dry_run else '替换位号'}**：`{replaced_display}`",
        f"- **{'计划保留位号' if is_dry_run else '保留位号'}**：`{preserved_display}`",
        "",
        "## 一、四项重开硬断言核验",
        "",
        "| 核验项 | 状态 |",
        "| :--- | :---: |",
        f"| 预检无脏 PCB 差异 | {'PASS' if report.precheck_clean else 'FAIL/SKIP'} |",
        f"| 目标位号 BOM 更新与拆分 | {'DRY_RUN_PREVIEW' if is_dry_run else ('PASS' if report.bom_verified else 'FAIL/SKIP')} |",
        f"| 全部 PCB 焊盘→网络（pad→net）等价 | {'DRY_RUN_PREVIEW' if is_dry_run else ('PASS' if report.pad_net_verified else 'FAIL/SKIP')} |",
        f"| 非目标布局布线零旁改 | {'DRY_RUN_PREVIEW' if is_dry_run else ('PASS' if report.zero_collateral_drift else 'FAIL/SKIP')} |",
        f"| 原理图 DRC 零回归 | {'DRY_RUN_PREVIEW' if is_dry_run else ('PASS' if report.drc_no_regression else 'FAIL/SKIP')} |",
        f"| 源码 `format validate` 校验 | {'DRY_RUN_PREVIEW' if is_dry_run else ('PASS' if report.format_validate_ok else 'FAIL/SKIP')} |",
        f"| 原始工程字节指纹零改动 | {'PASS' if diffs.get('original_digest_unchanged', True) else 'FAIL'} |",
        "",
    ]

    planned_items = diffs.get("planned_multipart_items") or diffs.get("multipart_plan") or []
    if planned_items:
        lines.extend([
            "## 一（附）、多物料联动 ECO 清单",
            "",
            "| 位号 | 角色 | 目标料号 | 目标立创编号 |",
            "| :--- | :--- | :--- | :--- |",
        ])
        for it in planned_items:
            lines.append(
                f"| `{it.get('refdes', '-')}` | `{it.get('role', '-')}` | "
                f"`{it.get('to_part') or '-'}` | `{it.get('to_lcsc') or '-'}` |"
            )
        lines.append("")

    lines.extend([
        "## 二、逐位号跨手册电气签核详情",
        "",
    ])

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
