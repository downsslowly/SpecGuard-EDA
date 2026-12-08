"""通过嘉立创EDA专业版 CLI (v4.1.123+) 构建 SpecGuard-EDA 标准双 LDO 实测板卡样例。

前置条件：请先在桌面打开嘉立创EDA专业版（D:\\LCEDA-Pro\\lceda-pro.exe），
确认 `specguard doctor` 显示 CONNECTED 后运行本脚本。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from specguard_eda.cli_bridge import LcedaCliBridge, LcedaCliError


def build_dual_ldo_board(project_name: str, projects_root: Path, export_to: Path | None = None) -> Path:
    bridge = LcedaCliBridge()
    doc = bridge.doctor()
    if not (doc.get("ok") and (doc.get("value") or {}).get("connected")):
        raise LcedaCliError(
            "嘉立创EDA专业版桌面端未连接（doctor.connected=false），请先打开 D:\\LCEDA-Pro\\lceda-pro.exe 后重试。"
        )

    sessions = bridge.session_list()
    if not sessions:
        raise LcedaCliError("未检测到活动会话，请确认嘉立创EDA专业版主窗口已打开。")
    host_sid = sessions[0]["sessionId"]

    ldo_dev = bridge.lookup_lcsc_device(host_sid, "TPS7A2033PDBVR")
    # 0603 2.2uF X5R/X7R 电容 & 10k 0603 电阻
    cap_dev = bridge.lookup_lcsc_device(host_sid, "C23630") or bridge.lookup_lcsc_device(host_sid, "C1589")
    res_dev = bridge.lookup_lcsc_device(host_sid, "C25804") or bridge.lookup_lcsc_device(host_sid, "C25744")
    if not ldo_dev or not cap_dev or not res_dev:
        raise LcedaCliError(f"系统库查料失败: ldo={bool(ldo_dev)}, cap={bool(cap_dev)}, res={bool(res_dev)}")

    print(f"[INFO] 原 LDO: {ldo_dev['name']} ({ldo_dev['supplierId']}, {ldo_dev['footprintName']})")
    print(f"[INFO] 电容  : {cap_dev['name']} ({cap_dev['supplierId']}, {cap_dev['footprintName']})")
    print(f"[INFO] 电阻  : {res_dev['name']} ({res_dev['supplierId']}, {res_dev['footprintName']})")

    js_create = r"""
    const a = __CLI__.args;
    const slug = a.projectName.replace(/[^a-zA-Z0-9-]/g, '-');
    const projUuid = await eda.dmt_Project.createProject(
      a.projectName,
      slug,
      undefined,
      undefined,
      'SpecGuard-EDA Dual-LDO U3/U7 Selective ECO Benchmark Board',
    );
    if (!projUuid) throw new Error('createProject 返回空 UUID');
    await new Promise(r => setTimeout(r, 1500));
    const opened = await eda.dmt_Project.openProject(projUuid);
    await new Promise(r => setTimeout(r, 1500));
    let schs = await eda.dmt_Schematic.getAllSchematicsInfo();
    let schUuid = schs && schs[0] ? schs[0].uuid : null;
    if (!schUuid) {
      schUuid = await eda.dmt_Schematic.createSchematic();
      await new Promise(r => setTimeout(r, 800));
      schs = await eda.dmt_Schematic.getAllSchematicsInfo();
    }
    let pcbs = await eda.dmt_Pcb.getAllPcbsInfo();
    let pcbUuid = pcbs && pcbs[0] ? pcbs[0].uuid : null;
    if (!pcbUuid) {
      pcbUuid = await eda.dmt_Pcb.createPcb();
      await new Promise(r => setTimeout(r, 800));
      pcbs = await eda.dmt_Pcb.getAllPcbsInfo();
    }
    let boards = await eda.dmt_Board.getAllBoardsInfo();
    if (!boards || boards.length === 0) {
      await eda.dmt_Board.createBoard(schUuid, pcbUuid);
      await new Promise(r => setTimeout(r, 800));
    }
    let pages = await eda.dmt_Schematic.getAllSchematicPagesInfo();
    if (!pages || pages.length === 0) {
      await eda.dmt_Schematic.createSchematicPage(schUuid);
      await new Promise(r => setTimeout(r, 800));
      pages = await eda.dmt_Schematic.getAllSchematicPagesInfo();
    }
    const sch = schs[0];
    const page = pages[0];
    const pcb = pcbs[0];
    const projInfo = await eda.dmt_Project.getCurrentProjectInfo();

    await eda.dmt_EditorControl.openDocument(page.uuid);
    await eda.dmt_EditorControl.waitForDocumentReady(page.uuid);

    const placements = [
      { ref: 'U3', dev: a.ldo, x: 400, y: 300 },
      { ref: 'C1', dev: a.cap, x: 220, y: 300 },
      { ref: 'C2', dev: a.cap, x: 580, y: 300 },
      { ref: 'R1', dev: a.res, x: 220, y: 400 },
      { ref: 'U7', dev: a.ldo, x: 400, y: 650 },
      { ref: 'C3', dev: a.cap, x: 220, y: 650 },
      { ref: 'C4', dev: a.cap, x: 580, y: 650 },
      { ref: 'R2', dev: a.res, x: 220, y: 750 },
    ];

    const pidByRef = {};
    const pinsByRef = {};
    for (const p of placements) {
      const addRes = await eda.sch_SourcePrimitiveComponent.add({
        projectId: projUuid,
        schematicName: sch.name,
        pageName: page.name,
        libraryUuid: p.dev.libraryUuid,
        name: p.dev.name,
        x: p.x,
        y: p.y,
        designator: p.ref,
      });
      if (!addRes || !addRes.ok) throw new Error('放置器件失败 ' + p.ref + ': ' + JSON.stringify(addRes));
      const pid = addRes.value.primitiveId;
      pidByRef[p.ref] = pid;
      const gRes = await eda.sch_SourcePin.getGeometry({
        projectId: projUuid,
        schematicName: sch.name,
        pageName: page.name,
        primitiveId: pid,
      });
      pinsByRef[p.ref] = gRes && gRes.ok ? gRes.value : [];
    }

    // 为每条引脚沿外侧方向引出短导线并标注清晰网络名（不交叉、100% 落在端点）
    function stubEnd(pin) {
      const len = 30;
      const x = pin.x;
      const y = pin.y;
      const side = (pin.side || 'left').toLowerCase();
      if (side === 'left') return [x - len, y];
      if (side === 'right') return [x + len, y];
      if (side === 'top') return [x, y + len];
      return [x, y - len];
    }

    async function wirePin(ref, pinNum, netName) {
      const pins = pinsByRef[ref] || [];
      const pin = pins.find(p => String(p.pinNumber ?? p.number) === String(pinNum));
      if (!pin) throw new Error('未找到引脚 ' + ref + '.' + pinNum);
      const [ex, ey] = stubEnd(pin);
      const w = await eda.sch_SourcePrimitiveWire.add({
        projectId: projUuid,
        schematicName: sch.name,
        pageName: page.name,
        line: [[pin.x, pin.y], [ex, ey]],
        net: netName,
      });
      if (!w || !w.ok) throw new Error('连线失败 ' + ref + '.' + pinNum + ': ' + JSON.stringify(w));
    }

    // U3（5.25V 轨）与 C1/C2/R1
    await wirePin('U3', '1', 'VIN_5V25_A');
    await wirePin('U3', '2', 'GND');
    await wirePin('U3', '3', 'EN_A');
    await wirePin('U3', '5', 'VDD_3V3_A');
    await wirePin('C1', '1', 'VIN_5V25_A');
    await wirePin('C1', '2', 'GND');
    await wirePin('C2', '1', 'VDD_3V3_A');
    await wirePin('C2', '2', 'GND');
    await wirePin('R1', '1', 'EN_A');
    await wirePin('R1', '2', 'EN_DRV_1V8');

    // U7（5.80V 轨）与 C3/C4/R2
    await wirePin('U7', '1', 'VIN_5V80_B');
    await wirePin('U7', '2', 'GND');
    await wirePin('U7', '3', 'EN_B');
    await wirePin('U7', '5', 'VDD_3V3_B');
    await wirePin('C3', '1', 'VIN_5V80_B');
    await wirePin('C3', '2', 'GND');
    await wirePin('C4', '1', 'VDD_3V3_B');
    await wirePin('C4', '2', 'GND');
    await wirePin('R2', '1', 'EN_B');
    await wirePin('R2', '2', 'EN_DRV_1V8');

    await eda.sch_Document.waitForAllDocsConsistent();
    if (eda.sch_SourceDocument && eda.sch_SourceDocument.waitForPersistReady) {
      await eda.sch_SourceDocument.waitForPersistReady({ projectId: projUuid });
    }
    await eda.sch_Document.save();
    const drc = await eda.sch_Drc.check(true, false, true);

    // 同步至 PCB，并绘制真实物理走线以供后续零旁改布线指纹校验
    await eda.dmt_EditorControl.openDocument(pcb.uuid);
    await eda.dmt_EditorControl.waitForDocumentReady(pcb.uuid);
    await new Promise(r => setTimeout(r, 1000));
    const pcbImportOk = await eda.pcb_Document.importChanges(sch.uuid, true);
    await new Promise(r => setTimeout(r, 1500));

    // 在顶层布设两条代表性铜皮走线（VDD_3V3_B 与 GND）用于防旁改校验
    await eda.pcb_PrimitiveLine.create('VDD_3V3_B', 1, 100, 100, 500, 100, 12, false);
    await eda.pcb_PrimitiveLine.create('GND', 1, 100, 200, 500, 200, 16, false);
    await eda.pcb_Document.save();
    await new Promise(r => setTimeout(r, 1500));

    return {
      projUuid,
      friendlyName: projInfo && projInfo.friendlyName,
      name: projInfo && projInfo.name,
      schName: sch.name,
      pageName: page.name,
      pcbName: pcb.name,
      pidByRef,
      drcCount: Array.isArray(drc) ? drc.length : -1,
      pcbImportOk,
    };
    """
    res = bridge.invoke(
        host_sid,
        js_create,
        {"projectName": project_name, "ldo": ldo_dev, "cap": cap_dev, "res": res_dev},
        timeout_ms=120000,
    )
    print("[INFO] 建板与 PCB 同步结果:", json.dumps(res, ensure_ascii=False, indent=2))

    # 在 projects_root 下找到刚生成的工程目录
    candidates = sorted(
        [p for p in projects_root.iterdir() if p.is_dir() and project_name.lower().replace("_", "-") in p.name.lower().replace("_", "-")],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    proj_dir = candidates[0] if candidates else (projects_root / project_name)
    if export_to is not None and proj_dir.is_dir():
        if export_to.exists():
            shutil.rmtree(export_to)
        shutil.copytree(proj_dir, export_to)
        print(f"[OK] 已导出样例工程副本至: {export_to}")
    return proj_dir


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 SpecGuard-EDA 双 LDO 实测板卡样例")
    parser.add_argument("--name", default="SpecGuard-DualLDO-Case", help="新建工程名称")
    parser.add_argument(
        "--projects-root",
        default=r"D:\Backup\Documents\LCEDA-Pro\projects",
        help="嘉立创EDA工程根目录",
    )
    parser.add_argument("--export-to", help="可选，将生成的整目录工程复制导出到仓库 cases/ 下")
    args = parser.parse_args()
    try:
        out_dir = build_dual_ldo_board(
            args.name,
            Path(args.projects_root),
            export_to=Path(args.export_to) if args.export_to else None,
        )
        print(f"[OK] 样例工程目录: {out_dir}")
        return 0
    except LcedaCliError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
