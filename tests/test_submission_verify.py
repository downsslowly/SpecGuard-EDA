"""一键评委离线验收脚本 scripts/verify_submission.py 自动化测试。"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "verify_submission.py"


def test_verify_submission_passes_on_real_repo():
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--repo-root", str(REPO_ROOT), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = json.loads(proc.stdout)
    assert data["all_ok"] is True
    by_goal = {c["goal"]: c for c in data["checks"]}
    assert by_goal["G1"]["total_connected_pads"] == 81
    assert by_goal["G2"]["datasheet_count"] == 9
    assert by_goal["G3"]["png_verified"] == 12
    assert by_goal["G3"]["png_expected"] == 12
    assert len(by_goal["G3"]["eco_cases"]) == 3
    assert all(x["reopen_zero_drc"] for x in by_goal["G3"]["eco_cases"])
    assert by_goal["G4"]["fault_injection_verified"] is True
    assert by_goal["G5"]["skill_name"] == "specguard-eda"


def test_verify_submission_detects_corrupted_png_and_missing_tag(tmp_path: Path):
    # 复制最小必需结构到临时目录，篡改一张 PNG 并移除标签，验证脚本准确报 FAIL 且退出码非 0
    for rel in (
        "cases/Case1_Industrial_DualLDO_Board",
        "cases/Case2_Dual_MOSFET_LoadSwitch_Board",
        "cases/Case3_HeldOut_Domestic_LDO_Board",
        "datasheets",
        "docs/assets",
        "reports/showcase",
        "skills/specguard-eda",
    ):
        shutil.copytree(REPO_ROOT / rel, tmp_path / rel)
    for rel in ("README.md", "ACCEPTANCE.md", "providers.example.json", "docs/DEMO_SCRIPT.md", "docs/PROPOSAL_V3.md"):
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, dst)

    # 故意篡改一张视觉证据 PNG + 删去 README 标签
    (tmp_path / "docs/assets/case1_sch_before.png").write_bytes(b"corrupted-png-bytes")
    (tmp_path / "README.md").write_text("# 无赛事标签测试文档\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--repo-root", str(tmp_path), "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert data["all_ok"] is False
    by_goal = {c["goal"]: c for c in data["checks"]}
    assert by_goal["G3"]["ok"] is False
    assert any("case1_sch_before.png" in e for e in by_goal["G3"]["errors"])
    assert by_goal["G5"]["ok"] is False
    assert any("#嘉立创EDA AI生态热身赛" in e for e in by_goal["G5"]["errors"])
