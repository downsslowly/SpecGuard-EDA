"""SpecGuard-EDA 一键离线提交验收脚本（G1–G5 全链路确定性核查）。

无需联网、无需打开嘉立创EDA桌面客户端，数秒内逐项核验：
- G1：3 套 0-DRC .eprj3 正式工程解析（器件数 / 81 已接网焊盘 / 关键位号拓扑）
- G2：6 家原厂 9 份真实 PDF 零配置离线抽取（版本号 / 页码 / TLV755P DBV 热阻 RθJA）
- G3：3 套板活体 ECO 重开审计报告全 0 快照 + 12 张 4800px 原生 PNG 实时 SHA-256 一致性
- G4：PCB 同步中断故障注入逐文件 SHA-256 零改动归档 + Case 3 留出签核报告
- G5：标准 SKILL.md frontmatter、强制赛事标签 #嘉立创EDA AI生态热身赛、文档与 Git 历史
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

# 允许直接以 `python scripts/verify_submission.py` 运行
DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(DEFAULT_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(DEFAULT_REPO_ROOT / "src"))

from grade_ablation import score_ablation
from grade_live_benchmark import score_live_benchmark
from specguard_eda.compare_engine import compare_candidates, render_compare_html, render_compare_markdown
from specguard_eda.datasheet_evidence import extract_datasheet  # noqa: E402
from specguard_eda.eprj3_parser import load_board_snapshot, locate_refdes_context  # noqa: E402
from specguard_eda.pdf_grounding import extract_mosfet_datasheet  # noqa: E402
from specguard_eda.models import OperatingCondition
from specguard_eda.signoff_engine import evaluate_ldo_substitution

REQUIRED_TAG = "#嘉立创EDA AI生态热身赛"

EXPECTED_BOARDS = [
    ("cases/Case1_Industrial_DualLDO_Board", 16, 38, ["U3", "U7"]),
    ("cases/Case2_Dual_MOSFET_LoadSwitch_Board", 12, 28, ["Q1", "Q2"]),
    ("cases/Case3_HeldOut_Domestic_LDO_Board", 6, 15, ["U1"]),
]

EXPECTED_LDO_PDFS = [
    ("datasheets/tps7a20.pdf", "TPS7A2033PDBVR"),
    ("datasheets/tlv755p.pdf", "TLV75533PDBVR"),
    ("datasheets/tps7a02.pdf", "TPS7A0233PDBVR"),
    ("datasheets/ap2112.pdf", "AP2112K-3.3TRG1"),
    ("datasheets/rt9193.pdf", "RT9193-33GB"),
    ("datasheets/me6211.pdf", "ME6211C33M5G-N"),
]

EXPECTED_MOSFET_PDFS = [
    ("datasheets/ao3400a.pdf", "AO3400A"),
    ("datasheets/si2302cds.pdf", "Si2302CDS-T1-GE3"),
    ("datasheets/dmg2302u.pdf", "DMG2302U"),
]

EXPECTED_ECO_CASES = [
    ("case1", "reports/showcase/case1_dual_ldo_eco"),
    ("case2", "reports/showcase/case2_dual_mosfet_eco"),
    ("case3", "reports/showcase/case3_heldout_domestic_ldo"),
]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _check_g1(repo: Path) -> dict[str, Any]:
    details: list[dict[str, Any]] = []
    errors: list[str] = []
    total_connected_pads = 0

    for rel, exp_parts, exp_pads, refs in EXPECTED_BOARDS:
        proj = repo / rel
        if not proj.is_dir():
            errors.append(f"缺少工程目录: {rel}")
            continue
        snap = load_board_snapshot(proj)
        part_cnt = len(snap.components)
        pad_cnt = sum(len(pc.pad_nets) for pc in snap.pcb_components.values())
        total_connected_pads += pad_cnt
        ref_ok = True
        for ref in refs:
            ctx = locate_refdes_context(snap, ref)
            if not ctx.supply_net:
                ref_ok = False
                errors.append(f"{rel} 位号 {ref} 缺少 supply_net")
        if part_cnt != exp_parts or pad_cnt != exp_pads:
            errors.append(f"{rel} 器件/焊盘数不符: 实测 {part_cnt}/{pad_cnt}，预期 {exp_parts}/{exp_pads}")
        details.append({
            "project": rel,
            "components": part_cnt,
            "connected_pads": pad_cnt,
            "routing_digest": snap.pcb_routing_digest[:12],
            "refs_checked": refs,
            "refs_ok": ref_ok,
        })

    if total_connected_pads != 81:
        errors.append(f"3 套工程合计已接网焊盘应为 81，实测 {total_connected_pads}")

    return {
        "goal": "G1",
        "title": "3 套 0-DRC .eprj3 工程静态解析与位号拓扑定位",
        "ok": len(errors) == 0,
        "total_connected_pads": total_connected_pads,
        "boards": details,
        "errors": errors,
    }


def _check_compare_archive(repo, category, name, original, part, condition_file, project):
    conditions = json.loads((repo / "cases/conditions" / condition_file).read_text("utf-8"))["conditions"]
    current = compare_candidates(category, repo / "datasheets" / original, part, conditions,
                                 datasheets_dir=repo / "datasheets", project_dir=repo / project)
    # Compare portable repository-relative paths, including all nested evidence and selected tiers.
    def relative(obj):
        if isinstance(obj, list):
            return [relative(value) for value in obj]
        if isinstance(obj, dict):
            return {k: (Path(v).relative_to(repo).as_posix() if k in
                        {"project_dir", "orig_pdf", "pdf_path", "datasheet_file"} else relative(v))
                    for k, v in obj.items()}
        return obj

    current = relative(current)
    path = repo / "reports/showcase/multi_vendor_compare" / name
    saved = json.loads(path.with_suffix(".json").read_text("utf-8"))
    if (saved != current or path.with_suffix(".md").read_text("utf-8") != render_compare_markdown(current)
            or path.with_suffix(".html").read_text("utf-8") != render_compare_html(current)):
        raise ValueError(f"最新比选归档与原厂 PDF 复算不一致 {name}")
    return current


def _check_g2(repo: Path) -> dict[str, Any]:
    details: list[dict[str, Any]] = []
    errors: list[str] = []

    for rel, part in EXPECTED_LDO_PDFS:
        pdf = repo / rel
        if not pdf.is_file():
            errors.append(f"缺少 LDO 手册: {rel}")
            continue
        sheet = extract_datasheet(pdf, part)
        cited = [k for k, p in sheet.params.items() if p.evidence and p.evidence.page > 0]
        if not sheet.doc_revision:
            errors.append(f"{part} 缺少 doc_revision")
        if not cited:
            errors.append(f"{part} 未抽取到带页码引用的参数")
        rtheta_val = None
        if "rtheta_ja" in sheet.params:
            p = sheet.params["rtheta_ja"]
            rtheta_val = p.value if p.value is not None else p.max_value
        if part == "TLV75533PDBVR" and (rtheta_val is None or abs(rtheta_val - 231.1) > 0.2):
            errors.append(f"TLV75533PDBVR DBV 热阻 rtheta_ja 异常: {rtheta_val}")
        details.append({
            "category": "ldo",
            "pdf": rel,
            "part_number": sheet.part_number,
            "doc_revision": sheet.doc_revision,
            "cited_param_count": len(cited),
            "rtheta_ja": rtheta_val,
        })

    for rel, part in EXPECTED_MOSFET_PDFS:
        pdf = repo / rel
        if not pdf.is_file():
            errors.append(f"缺少 MOSFET 手册: {rel}")
            continue
        sheet = extract_mosfet_datasheet(pdf, part)
        cited = [k for k, p in sheet.params.items() if p.evidence and p.evidence.page > 0]
        if not sheet.doc_revision:
            errors.append(f"{part} 缺少 doc_revision")
        if not cited:
            errors.append(f"{part} 未抽取到带页码引用的参数")
        details.append({
            "category": "mosfet",
            "rds_on_tiers": [(t.vgs_test_v, t.rds_on_max_mohm, t.page) for t in sheet.rds_on_tiers],
            "numbered_pinout": sheet.pinout,
            "pdf": rel,
            "part_number": sheet.part_number,
            "doc_revision": sheet.doc_revision,
            "cited_param_count": len(cited),
        })

    ldo = _check_compare_archive(repo, "ldo", "case1_ldo_5vendors", "tps7a20.pdf", "TPS7A2033PDBVR",
                                 "case3_dual_u3_u7.json", EXPECTED_BOARDS[0][0])
    mos = _check_compare_archive(repo, "mosfet", "case2_mosfet_2vendors", "ao3400a.pdf", "AO3400A",
                                 "case5_dual_mosfet_q1_q2.json", EXPECTED_BOARDS[1][0])
    u3 = ldo["ranking"][0]["per_refdes"]["U3"]
    if not (u3["thermal_evaluated"] is False and u3["signoff_scope"] == "electrical_only_thermal_unverified"
            and u3["max_safe_ambient_c"] == 25.85 and len(u3["checks"]) == 9 and u3["warnings"]):
        errors.append("U3 缺 Ta 电气初筛或允许环温异常")
    strict = evaluate_ldo_substitution(
        extract_datasheet(repo / "datasheets/tps7a20.pdf", "TPS7A2033PDBVR"),
        extract_datasheet(repo / "datasheets/tlv755p.pdf", "TLV75533PDBVR"), OperatingCondition(**ldo["conditions"][0]),
        require_thermal_check=True)
    if strict.status.value != "MANUAL_REVIEW" or "condition.ambient_temp_max_c" not in strict.checks[-1].missing_evidence:
        errors.append("U3 严格热核验未识别缺证")
    power = {}
    for entry in mos["ranking"]:
        q1, q2 = (entry["per_refdes"][ref] for ref in ("Q1", "Q2"))
        c = q1["checks"]["rds_on_power"]
        t = c.get("selected_rds_on_tier")
        if not (q1["status"] == "MANUAL_REVIEW" and "original.pinout" in q1["missing_evidence"]
                and q2["status"] == "REJECT" and q2["key_margins"]["vds_max"] == -4 and t):
            errors.append(f"{entry['part_number']} 编号脚序、测试档或耐压判定异常")
            continue
        power[entry["part_number"]] = (t["vgs_test_v"], t["rds_on_max_mohm"], c["margin"])
    if list(power.items()) != [("DMG2302U", (2.5, 120, 0.6272)), ("Si2302CDS-T1-GE3", (2.5, 75, 0.602))]:
        errors.append("Q1 候选顺序或导通损耗裕量与手册不符")
    return {
        "goal": "G2",
        "title": "6 家原厂 9 份真实 PDF 零配置离线抽取（含热阻 RθJA）",
        "ok": len(errors) == 0,
        "datasheet_count": len(details),
        "datasheets": details,
        "case1_max_safe_ambient_c": u3["max_safe_ambient_c"],
        "current_case2_q1": power,
        "errors": errors,
    }


def _check_g3(repo: Path) -> dict[str, Any]:
    errors: list[str] = []
    eco_summary: list[dict[str, Any]] = []

    for label, rel_dir in EXPECTED_ECO_CASES:
        d = repo / rel_dir
        for ext in ("json", "md", "html"):
            if not (d / f"eco_audit_report.{ext}").is_file():
                errors.append(f"缺少 {rel_dir}/eco_audit_report.{ext}")
        jp = d / "eco_audit_report.json"
        if jp.is_file():
            data = json.loads(jp.read_text(encoding="utf-8"))
            reopen = (data.get("diffs") or {}).get("reopen_native_audit") or {}
            reopen_ok = (
                data.get("success") is True
                and reopen.get("schDrcErrors") == 0
                and reopen.get("schDrcWarnings") == 0
                and reopen.get("schDrcTotal") == 0
                and reopen.get("pcbViolationsCount") == 0
                and reopen.get("pcbState") == "passed"
                and reopen.get("pcbTotalCount") == 0
                and reopen.get("pcbFailedItems") == 0
                and reopen.get("ratlinesTotal") == 0
            )
            if not reopen_ok:
                errors.append(f"{label} 重开复验快照未全 0 通过: success={data.get('success')}, reopen={reopen}")
            eco_summary.append({
                "case": label,
                "success": data.get("success"),
                "replaced": data.get("target_refdes_replaced"),
                "preserved": data.get("target_refdes_preserved"),
                "reopen_zero_drc": reopen_ok,
            })

    manifest_path = repo / "docs/assets/visual_evidence.json"
    png_verified = 0
    png_expected = 0
    if not manifest_path.is_file():
        errors.append("缺少视觉证据清单 docs/assets/visual_evidence.json")
    else:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        images = manifest.get("images") or {}
        expected_images = {
            f"{label}_{view}_{state}.png": f"{directory}/eco_audit_report.json"
            for label, directory in EXPECTED_ECO_CASES
            for view in ("sch", "pcb") for state in ("before", "after_eco")
        }
        png_expected = len(expected_images)
        if images.keys() != expected_images.keys():
            errors.append(f"PNG 清单文件名不符: {sorted(images.keys() ^ expected_images.keys())}")
        for filename, report in expected_images.items():
            meta = images.get(filename, {})
            if meta.get("audit_report") != report or not (repo / report).is_file():
                errors.append(f"{filename} 对应的受控审计报告无效: {report}")
            img = repo / "docs/assets" / filename
            if not img.is_file():
                errors.append(f"缺少视觉证据 PNG: docs/assets/{filename}")
                continue
            actual_sha = _sha256_file(img)
            with img.open("rb") as image_file:
                header = image_file.read(24)
            valid_header = header[:16] == b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
            width = int.from_bytes(header[16:20], "big") if valid_header else None
            if width != 4800 or meta.get("width") != width:
                errors.append(f"{filename}: PNG 头实测宽度 {width}，预期 4800px")
            elif actual_sha != meta.get("sha256"):
                errors.append(f"{filename}: PNG SHA-256 与归档清单不符")
            else:
                png_verified += 1

    return {
        "goal": "G3",
        "title": "3 套板历史真机 ECO 重开归档与 12 张 4800px 原生图 SHA-256 校验",
        "ok": len(errors) == 0,
        "eco_cases": eco_summary,
        "png_verified": png_verified,
        "png_expected": png_expected,
        "errors": errors,
    }


def _case3_contacts_ok(diffs):
    # Case 3 的新铜焊盘为旋转 180° 的矩形，与原生导出坐标轴平行。
    steps = diffs.get("cli_steps") or []
    if len(steps) != 1 or steps[0].get("refdes") != "U1":
        return False
    result = steps[0]["result"]
    old = result["native_pads_before"]["U1"]["pads"]
    new = diffs["case3_evidence"]["reopened_native_pads"]["U1"]["pads"]
    if set(old) != set(new) or set(old) != set("12345"):
        return False
    for pin, pad in new.items():
        shape = pad["shape"]
        if shape[0] != "RECT" or pad["rotation"] != 180 or pad["net"] != old[pin]["net"]:
            return False
        if abs(pad["x"] - old[pin]["x"]) > shape[1] / 2 or abs(pad["y"] - old[pin]["y"]) > shape[2] / 2:
            return False
    return True


def _check_g4(repo: Path) -> dict[str, Any]:
    errors: list[str] = []
    fault_path = repo / "reports/showcase/fault_injection_mid_sync_abort.json"
    fault_ok = False
    if not fault_path.is_file():
        errors.append("缺少故障注入归档 reports/showcase/fault_injection_mid_sync_abort.json")
    else:
        fdata = json.loads(fault_path.read_text(encoding="utf-8"))
        before = fdata.get("per_file_sha256_before") or {}
        after = fdata.get("per_file_sha256_after") or {}
        fault_ok = (
            fdata.get("success") is False
            and fdata.get("rolled_back") is True
            and fdata.get("all_files_byte_identical") is True
            and len(before) >= 5
            and before == after
        )
        if not fault_ok:
            errors.append("故障注入归档未满足回滚与逐文件 SHA-256 一致要求")

    for rel in (
        "reports/showcase/case3_heldout_domestic_ldo/case3_signoff_report.md",
        "reports/showcase/case3_heldout_domestic_ldo/case3_signoff_report.html",
        "reports/showcase/final_verification.json",
    ):
        if not (repo / rel).is_file():
            errors.append(f"缺少 G4 归档文件: {rel}")

    index_path = repo / "reports/showcase/final_verification.json"
    if index_path.is_file():
        entries = json.loads(index_path.read_text(encoding="utf-8"))["eco"]
        expected = {i: f"{directory}/eco_audit_report.json"
                    for i, (_, directory) in enumerate(EXPECTED_ECO_CASES, 1)}
        if len(entries) != len(expected) or {e["case"]: e["report"] for e in entries} != expected:
            errors.append("final_verification.json 的三板 ECO 报告索引不符")

    case3_dir = repo / "reports/showcase/case3_heldout_domestic_ldo"
    signoff_path = case3_dir / "case3_signoff_report.json"
    eco_path = case3_dir / "eco_audit_report.json"
    case3_ok = False
    if signoff_path.is_file() and eco_path.is_file():
        signoffs = json.loads(signoff_path.read_text(encoding="utf-8"))
        statuses = [entry.get("status") for entry in signoffs if isinstance(entry, dict)]
        eco = json.loads(eco_path.read_text(encoding="utf-8"))
        diffs = eco.get("diffs") or {}
        stock = diffs.get("stock_transaction") or {}
        reopen = diffs.get("reopen_native_audit") or {}
        case3_ok = (
            "PASS" in statuses and "REJECT" in statuses and "MANUAL_REVIEW" in statuses
            and diffs.get("acceptance_basis") == "case3_predeclared_U1_placement_order"
            and (diffs.get("placement_order") or {}).get("original_angle") == 270
            and (diffs.get("placement_order") or {}).get("candidate_angle") == 180
            and stock.get("success") is False and stock.get("rolled_back") is True
            and eco.get("success") is True and eco.get("rolled_back") is False
            and _case3_contacts_ok(diffs)
            and (diffs.get("case3_evidence") or {}).get("all_files_byte_identical") is True
            and reopen.get("schDrcErrors") == 0 and reopen.get("schDrcWarnings") == 0
            and reopen.get("pcbState") == "passed" and reopen.get("pcbTotalCount") == 0
            and reopen.get("pcbFailedItems") == 0 and reopen.get("ratlinesTotal") == 0
        )
    if not case3_ok:
        errors.append("Case 3 dual-state report did not verify the transaction rollback, predeclared 270-to-180 degree rerun, and zero-count native reopen")

    return {
        "goal": "G4",
        "title": "异常故障注入原工程零改动与 Case 3 留出签核归档",
        "ok": len(errors) == 0,
        "fault_injection_verified": fault_ok,
        "case3_dual_state_verified": case3_ok,
        "errors": errors,
    }


def _find_git() -> str | None:
    found = shutil.which("git")
    if found:
        return found
    versions_dir = Path(r"D:\workbuddy\versions")
    if versions_dir.is_dir():
        candidates = sorted(versions_dir.glob(r"*\resources\vendor\PortableGit\cmd\git.exe"))
        if candidates:
            return str(candidates[-1])
    return None


def _check_g5(repo: Path) -> dict[str, Any]:
    errors: list[str] = []

    skill_path = repo / "skills/specguard-eda/SKILL.md"
    skill_name = None
    if not skill_path.is_file():
        errors.append("缺少 skills/specguard-eda/SKILL.md")
    else:
        text = skill_path.read_text(encoding="utf-8")
        m = re.match(r"^---\r?\n(.*?)\r?\n---", text, flags=re.DOTALL)
        if not m:
            errors.append("SKILL.md 缺少合法 YAML frontmatter")
        else:
            fm = m.group(1)
            nm = re.search(r"^name:\s*(\S+)", fm, flags=re.MULTILINE)
            dm = re.search(r"^description:\s*(.+)", fm, flags=re.MULTILINE)
            skill_name = nm.group(1) if nm else None
            if not nm or not dm:
                errors.append("SKILL.md YAML frontmatter 缺少 name 或 description")

    for rel in ("README.md", "ACCEPTANCE.md", "docs/DEMO_SCRIPT.md", "docs/SUBMISSION_POST.md"):
        p = repo / rel
        if not p.is_file():
            errors.append(f"缺少文档: {rel}")
        elif REQUIRED_TAG not in p.read_text(encoding="utf-8"):
            errors.append(f"{rel} 缺少赛事强制标签 {REQUIRED_TAG}")

    for rel in ("ACCEPTANCE.md", "providers.example.json", "docs/PROPOSAL_V3.md"):
        if not (repo / rel).is_file():
            errors.append(f"缺少提交材料: {rel}")

    commit_count: int | None = None
    git_error: str | None = None
    git_bin = _find_git()
    if git_bin and (repo / ".git").exists():
        try:
            proc = subprocess.run(
                [git_bin, "-C", str(repo), "rev-list", "--count", "HEAD"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode == 0 and proc.stdout.strip().isdigit():
                commit_count = int(proc.stdout.strip())
            else:
                git_error = proc.stderr.strip() or f"git rev-list exited {proc.returncode}"
        except (OSError, subprocess.SubprocessError) as exc:
            git_error = str(exc)
    else:
        git_error = "git executable or repository metadata unavailable"
    if commit_count is None:
        errors.append(f"Git commit count unavailable: {git_error}")

    archive = repo / "reports/benchmark_live"
    benchmark_ok = ablation_ok = False
    try:
        saved = json.loads((archive / "benchmark_summary.json").read_text(encoding="utf-8"))
        scored = score_live_benchmark(repo)
        # Shallow checkouts may not contain the two historical commit objects.
        score_fields = ("cases", "model_count", "vendor_count", "vendor_summaries",
                        "results", "repo_commit_counts", "suite_version")
        benchmark_ok = (all(saved.get(k) == scored[k] for k in score_fields)
                        and len({(r["vendor"], r["model"]) for r in scored["vendor_summaries"]}) == 11
                        and len(scored["results"]) == 66 and all(r["passed"] for r in scored["results"]))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        errors.append(str(exc))
    if not benchmark_ok:
        errors.append("横评摘要与 11 款模型、66/66 条逐题原始记录不符")
    try:
        saved = json.loads((archive / "ablation_summary.json").read_text(encoding="utf-8"))
        scored = score_ablation(repo)
        ablation_ok = (all(saved.get(k) == v for k, v in scored.items() if k != "generated_at")
                       and len(scored["models"]) == 3 and scored["benchmark_context"]["paired_rows"] == 18
                       and all(r["specguard_auditable_hits"] == r["total_cases"] for r in scored["models"]))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        errors.append(str(exc))
    if not ablation_ok:
        errors.append("配对消融摘要与三组配对原始记录不符")

    return {
        "goal": "G5",
        "title": "标准 SKILL.md、赛事标签、开源文档与 Git 历史核验",
        "ok": len(errors) == 0,
        "skill_name": skill_name,
        "required_tag": REQUIRED_TAG,
        "git_commits": commit_count,
        "git_error": git_error,
        "benchmark_11_models_66_rows_verified": benchmark_ok,
        "ablation_3_paired_models_18_rows_verified": ablation_ok,
        "errors": errors,
    }


def verify_submission(repo_root: str | Path = DEFAULT_REPO_ROOT) -> dict[str, Any]:
    repo = Path(repo_root).resolve()
    checks = []
    for index, check in enumerate((_check_g1, _check_g2, _check_g3, _check_g4, _check_g5), 1):
        try:
            checks.append(check(repo))
        except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
            checks.append({"goal": f"G{index}", "title": "归档数据无效", "ok": False, "errors": [str(exc)]})
    all_ok = all(c["ok"] for c in checks)
    return {
        "repo_root": str(repo),
        "all_ok": all_ok,
        "checks": checks,
    }


def _print_human_report(result: dict[str, Any]) -> None:
    print("=" * 72)
    print(f"SpecGuard-EDA 竞赛提交一键离线验收仪表盘 ({REQUIRED_TAG})")
    print(f"仓库目录: {result['repo_root']}")
    print("=" * 72)
    for c in result["checks"]:
        badge = "[PASS]" if c["ok"] else "[FAIL]"
        print(f"{badge} {c['goal']} · {c['title']}")
        if not c["ok"]:
            for err in c["errors"]:
                print(f"       ! {err}")
            continue
        if c["goal"] == "G1":
            print(f"       已验证 3 套 .eprj3 工程，合计已接网焊盘 = {c['total_connected_pads']}")
        elif c["goal"] == "G2":
            print(f"       已零配置抽取 {c['datasheet_count']} 份真实原厂 PDF（6 LDO + 3 MOSFET）")
            print(f"       当前 v1.0.0 比选归档与复算一致。U3 允许环温 {c['case1_max_safe_ambient_c']} °C，"
                  f"Q1 缺脚序待复核，2.5 V 档电阻 / 裕量 {c['current_case2_q1']}")
        elif c["goal"] == "G3":
            print(
                f"       活体 ECO 重开全 0 = {sum(1 for x in c['eco_cases'] if x['reopen_zero_drc'])}/{len(c['eco_cases'])}，"
                f"原生 4800px PNG SHA-256 = {c['png_verified']}/{c['png_expected']}"
            )
        elif c["goal"] == "G4":
            print(f"       同步中断故障注入原工程逐文件零改动 = {c['fault_injection_verified']}")
        elif c["goal"] == "G5":
            print(f"       Skill = {c['skill_name']} | 强制标签齐全 | Git 提交数 = {c['git_commits']} | 历史 bbaa115 同引擎横评 66/66，消融每组 18 条")

    print("-" * 72)
    print("总体结论:", "ALL PASS (G1-G5 全部离线核验通过)" if result["all_ok"] else "FAILED (存在未通过项)")
    print("=" * 72)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
        sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(description="SpecGuard-EDA G1-G5 一键离线验收脚本")
    parser.add_argument("--repo-root", default=str(DEFAULT_REPO_ROOT), help="SpecGuard-EDA 仓库根目录")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出核验结果")
    args = parser.parse_args(argv)

    result = verify_submission(args.repo_root)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        _print_human_report(result)
    return 0 if result["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
