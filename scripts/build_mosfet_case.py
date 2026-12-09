"""通过嘉立创EDA专业版 CLI 构建跨品类泛化测试板卡（双 N-MOSFET 开关板 Q1 / Q2 AO3400A）。

用于验证 SpecGuard-EDA 并非绑定单一 LDO 芯片，而是可泛化至不同半导体品类与不同原厂器件
（Alpha & Omega AO3400A -> Vishay Si2302CDS-T1-GE3）的端到端选择性 ECO 与重开四项硬断言。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from specguard_eda.cli_bridge import LcedaCliBridge, LcedaCliError


def build_mosfet_board(project_name: str, projects_root: Path, export_to: Path | None = None,
                       board_name: str | None = None) -> Path:
    bridge = LcedaCliBridge()
    doc = bridge.doctor()
    if not (doc.get("ok") and (doc.get("value") or {}).get("connected")):
        raise LcedaCliError("嘉立创EDA专业版桌面端未连接，请先打开 D:\\LCEDA-Pro\\lceda-pro.exe。")

    sessions = bridge.session_list()
    if not sessions:
        raise LcedaCliError("未检测到活动会话。")
    host_sid = sessions[0]["sessionId"]

    mos_dev = bridge.lookup_lcsc_device(host_sid, "C20917")  # AOS 原厂 AO3400A SOT-23-3 30V 5.7A
    res_dev = bridge.lookup_lcsc_device(host_sid, "C25804")   # 10k 0603
    if not mos_dev or not res_dev:
        raise LcedaCliError(f"系统库查料失败: mos={bool(mos_dev)}, res={bool(res_dev)}")

    print(f"[INFO] 原 MOSFET: {mos_dev['name']} ({mos_dev['supplierId']}, {mos_dev['footprintName']})")
    print(f"[INFO] 电阻    : {res_dev['name']} ({res_dev['supplierId']}, {res_dev['footprintName']})")

    js = r"""
    const a = __CLI__.args;
    const slug = a.projectName.replace(/[^a-zA-Z0-9-]/g, '-');
    const projUuid = await eda.dmt_Project.createProject(
      a.projectName, slug, undefined, undefined,
      'SpecGuard-EDA Held-Out Dual N-MOSFET Q1/Q2 Selective ECO Benchmark Board',
    );
    if (!projUuid) throw new Error('createProject 返回空 UUID');
    await new Promise(r => setTimeout(r, 1500));
    await eda.dmt_Project.openProject(projUuid);
    await new Promise(r => setTimeout(r, 1500));

    const pcbs = await eda.dmt_Pcb.getAllPcbsInfo() || [];
    const matches = pcbs.filter(p => !a.boardName ||
      [p.parentBoardName, p.boardUuid, p.name, p.title, p.uuid].includes(a.boardName));
    if (matches.length > 1 || (a.boardName && matches.length !== 1)) {
      throw new Error('无法唯一选定目标 PCB，请核对 --board');
    }
    const [pcb] = matches;
    const pcbUuid = pcb ? pcb.uuid : await eda.dmt_Pcb.createPcb();
    if (!pcbUuid || (pcbs.length > 1 && !pcb.parentBoardName)) throw new Error('缺少目标 PCB 身份');

    const schs = await eda.dmt_Schematic.getAllSchematicsInfo() || [];
    const scoped = pcbs.length > 1 ? schs.filter(s => s.parentBoardName === pcb.parentBoardName) : schs;
    if (scoped.length > 1 || (pcbs.length > 1 && scoped.length !== 1)) throw new Error('目标原理图存在歧义');
    const schUuid = scoped.length ? scoped[0].uuid : await eda.dmt_Schematic.createSchematic();
    await new Promise(r => setTimeout(r, 800));
    const sch = (await eda.dmt_Schematic.getAllSchematicsInfo()).find(s => s.uuid === schUuid);
    if (!sch) throw new Error('未找到目标原理图');

    let boards = await eda.dmt_Board.getAllBoardsInfo();
    if (!boards || boards.length === 0) {
      await eda.dmt_Board.createBoard(schUuid, pcbUuid);
      await new Promise(r => setTimeout(r, 800));
    }
    const targetPages = async () => (await eda.dmt_Schematic.getAllSchematicPagesInfo())
      .filter(p => p.parentSchematicUuid === schUuid);
    let pages = await targetPages();
    if (!pages.length) {
      await eda.dmt_Schematic.createSchematicPage(schUuid);
      await new Promise(r => setTimeout(r, 800));
      pages = await targetPages();
    }
    if (pages.length !== 1) throw new Error('无法唯一选定目标图页');
    const [page] = pages;

    await eda.dmt_EditorControl.openDocument(page.uuid);
    await eda.dmt_EditorControl.waitForDocumentReady(page.uuid);

    const placements = [
      { ref: 'Q1', dev: a.mos, x: 400, y: 300 },
      { ref: 'R1', dev: a.res, x: 240, y: 300 },
      { ref: 'R2', dev: a.res, x: 540, y: 300 },
      { ref: 'Q2', dev: a.mos, x: 400, y: 600 },
      { ref: 'R3', dev: a.res, x: 240, y: 600 },
      { ref: 'R4', dev: a.res, x: 540, y: 600 },
    ];
    const pinsByRef = {};
    for (const p of placements) {
      const addRes = await eda.sch_SourcePrimitiveComponent.add({
        projectId: projUuid, schematicName: sch.name, pageName: page.name,
        libraryUuid: p.dev.libraryUuid, name: p.dev.name,
        x: p.x, y: p.y, designator: p.ref,
      });
      if (!addRes || !addRes.ok) throw new Error('放置器件失败 ' + p.ref + ': ' + JSON.stringify(addRes));
      const gRes = await eda.sch_SourcePin.getGeometry({
        projectId: projUuid, schematicName: sch.name, pageName: page.name,
        primitiveId: addRes.value.primitiveId,
      });
      pinsByRef[p.ref] = gRes && gRes.ok ? gRes.value : [];
    }

    function stubEnd(pin) {
      const len = 30;
      const side = (pin.side || 'left').toLowerCase();
      if (side === 'left') return [pin.x - len, pin.y];
      if (side === 'right') return [pin.x + len, pin.y];
      if (side === 'top') return [pin.x, pin.y + len];
      return [pin.x, pin.y - len];
    }

    async function wirePin(ref, pinNum, netName) {
      const pin = (pinsByRef[ref] || []).find(p => String(p.pinNumber ?? p.number) === String(pinNum));
      if (!pin) throw new Error('未找到引脚 ' + ref + '.' + pinNum + ' in ' + JSON.stringify(pinsByRef[ref]));
      const [ex, ey] = stubEnd(pin);
      const w = await eda.sch_SourcePrimitiveWire.add({
        projectId: projUuid, schematicName: sch.name, pageName: page.name,
        line: [[pin.x, pin.y], [ex, ey]], net: netName,
      });
      if (!w || !w.ok) throw new Error('连线失败 ' + ref + '.' + pinNum + ': ' + JSON.stringify(w));
    }

    // Q1（12V 开关）：1=G, 2=S, 3=D
    await wirePin('Q1', '1', 'GATE_DRV_1');
    await wirePin('Q1', '2', 'GND');
    await wirePin('Q1', '3', 'LOAD_12V_SW');
    await wirePin('R1', '1', 'GATE_DRV_1');
    await wirePin('R1', '2', 'MCU_PWM_3V3');
    await wirePin('R2', '1', 'LOAD_12V_SW');
    await wirePin('R2', '2', 'VBUS_12V');

    // Q2（24V 开关）：1=G, 2=S, 3=D
    await wirePin('Q2', '1', 'GATE_DRV_2');
    await wirePin('Q2', '2', 'GND');
    await wirePin('Q2', '3', 'LOAD_24V_SW');
    await wirePin('R3', '1', 'GATE_DRV_2');
    await wirePin('R3', '2', 'MCU_PWM_3V3');
    await wirePin('R4', '1', 'LOAD_24V_SW');
    await wirePin('R4', '2', 'VBUS_24V');

    await eda.sch_Document.waitForAllDocsConsistent();
    if (eda.sch_SourceDocument && eda.sch_SourceDocument.waitForPersistReady) {
      await eda.sch_SourceDocument.waitForPersistReady({ projectId: projUuid });
    }
    await eda.sch_Document.save();
    const drc = await eda.sch_Drc.check(true, false, true);

    await eda.dmt_EditorControl.openDocument(pcbUuid);
    await eda.dmt_EditorControl.waitForDocumentReady(pcbUuid);
    await new Promise(r => setTimeout(r, 1200));
    const pcbImportOk = await eda.pcb_Document.importChanges(sch.uuid, true);
    await new Promise(r => setTimeout(r, 1500));
    await eda.pcb_PrimitiveLine.create('LOAD_24V_SW', 1, 100, 120, 480, 120, 16, false);
    await eda.pcb_PrimitiveLine.create('GND', 1, 100, 220, 480, 220, 18, false);
    await eda.pcb_Document.save();
    await new Promise(r => setTimeout(r, 1500));

    return { projUuid, drcCount: Array.isArray(drc) ? drc.length : -1, pcbImportOk };
    """
    res = bridge.invoke(host_sid, js, {"projectName": project_name, "boardName": board_name,
                                       "mos": mos_dev, "res": res_dev}, timeout_ms=120000)
    print("[INFO] MOSFET 板卡建板结果:", json.dumps(res, ensure_ascii=False, indent=2))

    proj_dir = projects_root / project_name
    if export_to is not None and proj_dir.is_dir():
        if export_to.exists():
            shutil.rmtree(export_to)
        shutil.copytree(proj_dir, export_to)
        print(f"[OK] 已导出样例工程至: {export_to}")
    return proj_dir


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", default="SpecGuard-MosfetSwitch-Case")
    parser.add_argument("--board", help="唯一的目标板名、PCB 名或 UUID")
    parser.add_argument("--projects-root", default=r"D:\Backup\Documents\LCEDA-Pro\projects")
    parser.add_argument("--export-to", default="cases/SpecGuard-MosfetSwitch-Case")
    args = parser.parse_args()
    build_mosfet_board(args.name, Path(args.projects_root), export_to=Path(args.export_to), board_name=args.board)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
