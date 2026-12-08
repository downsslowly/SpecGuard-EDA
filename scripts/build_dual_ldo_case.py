"""通过嘉立创EDA专业版 CLI (v4.1.123+) 构建 SpecGuard-EDA 标准双 LDO 实测板卡样例。

前置条件：请先在桌面打开嘉立创EDA专业版（D:\\LCEDA-Pro\\lceda-pro.exe），
确认 `specguard doctor` 显示 CONNECTED 后运行本脚本。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from specguard_eda.cli_bridge import LcedaCliBridge, LcedaCliError


def build_dual_ldo_board(project_name: str, projects_root: Path) -> Path:
    bridge = LcedaCliBridge()
    doc = bridge.doctor()
    if not (doc.get("ok") and (doc.get("value") or {}).get("connected")):
        raise LcedaCliError(
            "嘉立创EDA专业版桌面端未连接（doctor.connected=false），请先打开 D:\\LCEDA-Pro\\lceda-pro.exe 后重试。"
        )

    sessions = bridge.session_list()
    if not sessions:
        raise LcedaCliError("未检测到活动会话，请确认嘉立创EDA专业版主窗口已打开。")
    # 仅借用活动会话调用 createProject，绝不关闭用户会话
    host_sid = sessions[0]["sessionId"]

    ldo_dev = bridge.lookup_lcsc_device(host_sid, "TPS7A2033PDBVR")
    cand_dev = bridge.lookup_lcsc_device(host_sid, "TLV75533PDBVR")
    cap_dev = bridge.lookup_lcsc_device(host_sid, "C1589")
    if not ldo_dev:
        raise LcedaCliError("系统库未检索到原器件 TPS7A2033PDBVR")
    if not cap_dev:
        raise LcedaCliError("系统库未检索到 0603 去耦电容 C1589")

    print(f"[INFO] 原器件 TPS7A2033PDBVR: {ldo_dev}")
    print(f"[INFO] 候选器件 TLV75533PDBVR: {cand_dev}")
    print(f"[INFO] 周边电容 C1589: {cap_dev}")

    js = r"""
    const a = __CLI__.args;
    const projUuid = await eda.dmt_Project.createProject({
      projectName: a.projectName,
      projectDescription: 'SpecGuard-EDA Dual-LDO U3/U7 Selective ECO Benchmark Board',
    });
    if (!projUuid) throw new Error('createProject 返回空 UUID');
    await new Promise(r => setTimeout(r, 1500));

    const schs = await eda.dmt_Schematic.getAllSchematicsInfo();
    const sch = schs[0];
    const pages = await eda.dmt_Schematic.getAllSchematicPagesInfo();
    const page = pages[0];
    await eda.dmt_EditorControl.openDocument(page.uuid);
    await eda.dmt_EditorControl.waitForDocumentReady(page.uuid);

    const placements = [
      { ref: 'U3', dev: a.ldo, x: 300, y: 260 },
      { ref: 'U7', dev: a.ldo, x: 300, y: 560 },
      { ref: 'C1', dev: a.cap, x: 160, y: 260 },
      { ref: 'C2', dev: a.cap, x: 460, y: 260 },
      { ref: 'C3', dev: a.cap, x: 160, y: 560 },
      { ref: 'C4', dev: a.cap, x: 460, y: 560 },
    ];
    const placed = [];
    for (const p of placements) {
      const res = await eda.sch_SourcePrimitiveComponent.add({
        projectId: projUuid,
        schematicName: sch.name,
        pageName: page.name,
        libraryUuid: p.dev.libraryUuid,
        name: p.dev.name,
        x: p.x,
        y: p.y,
        designator: p.ref,
      });
      placed.push({ ref: p.ref, res });
    }
    await eda.sch_Document.waitForAllDocsConsistent();
    await eda.sch_Document.save();

    const pcbs = await eda.dmt_Pcb.getAllPcbsInfo();
    let pcbSync = null;
    if (pcbs && pcbs.length > 0) {
      await eda.dmt_EditorControl.openDocument(pcbs[0].uuid);
      await eda.dmt_EditorControl.waitForDocumentReady(pcbs[0].uuid);
      await new Promise(r => setTimeout(r, 1000));
      pcbSync = await eda.pcb_Document.importChanges(sch.uuid, true);
      await new Promise(r => setTimeout(r, 1500));
      await eda.pcb_Document.save();
    }
    return { projUuid, schName: sch.name, pageName: page.name, placed, pcbSync };
    """
    res = bridge.invoke(
        host_sid,
        js,
        {"projectName": project_name, "ldo": ldo_dev, "cap": cap_dev},
        timeout_ms=120000,
    )
    print("[INFO] 建板与 PCB 同步结果:", json.dumps(res, ensure_ascii=False, indent=2))
    return projects_root / project_name


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 SpecGuard-EDA 双 LDO 实测板卡样例")
    parser.add_argument("--name", default="SpecGuard_DualLDO_Case", help="新建工程名称")
    parser.add_argument(
        "--projects-root",
        default=r"D:\Backup\Documents\LCEDA-Pro\projects",
        help="嘉立创EDA工程根目录",
    )
    args = parser.parse_args()
    try:
        out_dir = build_dual_ldo_board(args.name, Path(args.projects_root))
        print(f"[OK] 样例工程目录: {out_dir}")
        return 0
    except LcedaCliError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
