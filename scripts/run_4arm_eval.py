"""一键运行 SpecGuard-EDA 四组对照实验（Arm A / B / C / D · 10 用例离线复验脚本）。

用法：
  python scripts/run_4arm_eval.py
  python scripts/run_4arm_eval.py --out-dir reports/eval_4arm
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from specguard_eda.ablation_4arm import render_4arm_comparison_markdown, run_4arm_offline_eval


def main() -> int:
    parser = argparse.ArgumentParser(description="SpecGuard-EDA 四组对照评测（Arm A / B / C / D · 10 用例）")
    parser.add_argument("--repo-root", default=".", help="仓库根目录路径")
    parser.add_argument("--out-dir", help="可选，保存 4arm_eval_report.json 与 4arm_eval_matrix.md 的目录")
    args = parser.parse_args()

    report = run_4arm_offline_eval(args.repo_root, require_blind_arm_b=True)
    md = render_4arm_comparison_markdown(report)
    print(md)

    if args.out_dir:
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "4arm_eval_report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        (out_dir / "4arm_eval_matrix.md").write_text(
            md if md.endswith("\n") else (md + "\n"),
            encoding="utf-8",
            newline="\n",
        )
        print(f"已保存报告至: {out_dir.resolve()}")

    c_ok = report["arm_c"]["total_passed"] == report["arm_c"]["total_cases"]
    d_ok = report["arm_d"]["total_passed"] == report["arm_d"]["total_cases"]
    b_ok = report["arm_b"].get("blind_anonymous_verified") is True
    if not b_ok:
        for reason in report["arm_b"].get("integrity_errors", []):
            print(f"Arm B 匿名归档核验失败，{reason}")
    return 0 if (report["ok"] and c_ok and d_ok and b_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
