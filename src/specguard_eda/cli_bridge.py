"""嘉立创 EDA 专业版 CLI (v4.1.70+) 稳健桥接层。

遵循官方 easyeda-cli Skill 规范：
- 所有路径统一规范化为正斜杠；
- 每次调用严格检查顶层 `ok` 与 `invoke` 内部 `value`；
- CLI 新建会话必须用 `session close --destroy` 清理，绝不关闭 `origin == "user"` 的用户窗口；
- 封装 `format validate`、`SCH_SourcePrimitiveComponent.replace`、`PCB_Document.importChanges` 与 DRC 校验。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Optional

from .eprj3_parser import select_pcb


DEFAULT_CLI_CANDIDATES = (
    r"D:\LCEDA-Pro\lceda-pro.exe",
    r"C:\Program Files\lceda-pro\lceda-pro.exe",
    r"C:\Program Files (x86)\lceda-pro\lceda-pro.exe",
)

_OPEN_TARGET_JS = """
async function openTarget(uuid) {
  const tab = await eda.dmt_EditorControl.openDocument(uuid);
  if (!tab || !(await eda.dmt_EditorControl.waitForDocumentReady(tab))) {
    throw new Error('目标文档未就绪 ' + uuid);
  }
}
"""


def find_lceda_cli(explicit_path: Optional[str] = None) -> Optional[str]:
    """自动探测本机 `lceda-pro.exe` 可执行路径。"""
    candidates = []
    if explicit_path:
        candidates.append(explicit_path)
    env_p = os.environ.get("LCEDA_PRO_CLI")
    if env_p:
        candidates.append(env_p)
    on_path = shutil.which("lceda-pro") or shutil.which("easyeda-pro")
    if on_path:
        candidates.append(on_path)
    candidates.extend(DEFAULT_CLI_CANDIDATES)

    for cand in candidates:
        p = Path(cand)
        if p.is_file():
            return str(p)
    return None


class LcedaCliError(RuntimeError):
    """嘉立创 EDA CLI 执行失败异常。"""


class LcedaCliBridge:
    """面向 `lceda-pro.exe` 的高可靠命令行封装。"""

    def __init__(self, executable: Optional[str] = None, default_timeout: int = 60) -> None:
        resolved = find_lceda_cli(executable)
        if not resolved:
            raise LcedaCliError("未检测到嘉立创 EDA 专业版桌面客户端（需要 v4.1.70+）")
        self.executable = resolved
        self.default_timeout = default_timeout

    def _run_json(self, args: list[str], timeout: Optional[int] = None) -> dict[str, Any]:
        proc = subprocess.run(
            [self.executable, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout or self.default_timeout,
        )
        raw = (proc.stdout or "").strip()
        if not raw:
            raise LcedaCliError(
                f"CLI 无标准输出 (rc={proc.returncode}, args={args[:3]}): {(proc.stderr or '').strip()[:300]}"
            )
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LcedaCliError(f"CLI 输出非合法 JSON: {raw[:400]}") from exc

    def doctor(self) -> dict[str, Any]:
        return self._run_json(["doctor"], timeout=20)

    def mode_query(self) -> dict[str, Any]:
        return self._run_json(["mode", "query"], timeout=20)

    def session_list(self) -> list[dict[str, Any]]:
        res = self._run_json(["session", "list"], timeout=20)
        if not res.get("ok"):
            raise LcedaCliError(f"session list 失败: {res.get('error')}")
        return list(res.get("value") or [])

    def open_project(self, eprj3_file: str | Path, headless: bool = False, wait_ready_s: float = 20.0) -> dict[str, Any]:
        import time

        posix_path = str(Path(eprj3_file).resolve()).replace("\\", "/")
        args = ["open", "--path", posix_path]
        if headless:
            args.extend(["--headless", "true"])
        res = self._run_json(args, timeout=60)
        if not res.get("ok"):
            raise LcedaCliError(f"打开工程失败 ({posix_path}): {res.get('error')}")
        val = dict(res.get("value") or {})
        sid = val.get("sessionId")
        if sid and wait_ready_s > 0:
            deadline = time.monotonic() + wait_ready_s
            while time.monotonic() < deadline:
                try:
                    info = self.invoke(sid, "return await eda.dmt_Project.getCurrentProjectInfo();", timeout_ms=10000)
                    if isinstance(info, dict) and info.get("uuid"):
                        val["projectInfo"] = info
                        break
                except LcedaCliError:
                    pass
                time.sleep(0.8)
        return val

    def close_session(self, session_id: str, destroy: bool = True) -> dict[str, Any]:
        args = ["session", "close", "--session", session_id]
        if destroy:
            args.append("--destroy")
        return self._run_json(args, timeout=30)

    def format_validate(self, source_file: str | Path) -> dict[str, Any]:
        """调用客户端内置 `format validate` 校验 `.esch2` / `.epcb2` / `.epan2` 源码完整性。"""
        fpath = str(Path(source_file).resolve())
        res = self._run_json(["format", "validate", "--file", fpath], timeout=40)
        return res

    def invoke(
        self,
        session_id: str,
        code: str,
        args_obj: Optional[dict[str, Any]] = None,
        timeout_ms: int = 60000,
    ) -> Any:
        cmd = [
            "invoke",
            "--session", session_id,
            "--ext-uuid", "eda",
            "--timeout", str(timeout_ms),
        ]
        if args_obj is not None:
            cmd.extend(["--args", json.dumps(args_obj, ensure_ascii=False)])
        cmd.extend(["--code", code])
        res = self._run_json(cmd, timeout=max(30, timeout_ms // 1000 + 15))
        if not res.get("ok"):
            raise LcedaCliError(f"invoke 执行失败: {res.get('error')}")
        return res.get("value")

    def lookup_lcsc_device(self, session_id: str, lcsc_or_keyword: str) -> Optional[dict[str, Any]]:
        """在系统立创库中精确查料（C 编号优先走 `getByLcscIds`，否则按完整型号搜索）。"""
        js = r"""
        const q = __CLI__.args.query;
        const sysLib = await eda.lib_LibrariesList.getSystemLibraryUuid();
        let hit = null;
        if (/^C\d+$/i.test(q)) {
          const arr = await eda.lib_Device.getByLcscIds([q.toUpperCase()], sysLib, false);
          hit = arr && arr[0];
        }
        if (!hit) {
          const arr = await eda.lib_Device.search(q, sysLib, undefined, undefined, 10, 1);
          if (arr && arr.length) {
            hit = arr.find(d => (d.name || '').toUpperCase() === q.toUpperCase()
              || (d.otherProperty && (d.otherProperty['Manufacturer Part'] || '').toUpperCase() === q.toUpperCase()))
              || arr[0];
          }
        }
        if (!hit) return null;
        return {
          uuid: hit.uuid,
          libraryUuid: hit.libraryUuid || sysLib,
          name: hit.name,
          supplierId: hit.supplierId || (hit.otherProperty && hit.otherProperty['Supplier Part']) || null,
          manufacturerPart: hit.otherProperty && hit.otherProperty['Manufacturer Part'] || null,
          footprintName: hit.footprintName || (hit.otherProperty && hit.otherProperty['Supplier Footprint']) || null,
          datasheet: hit.otherProperty && hit.otherProperty['Datasheet'] || null,
          description: hit.description || '',
        };
        """
        return self.invoke(session_id, js, {"query": lcsc_or_keyword})

    def _resolve_documents(self, session_id: str, schematic_name: str, page_name: str,
                           board_name: Optional[str], require_pcb: bool) -> dict[str, Any]:
        inventory = self.invoke(session_id, """
            if (eda.dmt_Project.waitForReady) await eda.dmt_Project.waitForReady();
            let pcbs = await eda.dmt_Pcb.getAllPcbsInfo();
            for (let retry = 0; __CLI__.args.requirePcb && !pcbs?.length && retry < 15; retry++) {
              await new Promise(resolve => setTimeout(resolve, 500));
              pcbs = await eda.dmt_Pcb.getAllPcbsInfo();
            }
            return {pcbs, schematics: await eda.dmt_Schematic.getAllSchematicsInfo(),
                    pages: await eda.dmt_Schematic.getAllSchematicPagesInfo()};
        """, {"requirePcb": require_pcb})
        if not isinstance(inventory, dict) or any(not isinstance(inventory.get(k), list)
                                                  for k in ("pcbs", "schematics", "pages")):
            raise LcedaCliError("目标 PCB、原理图或图页的文档清单不可用")
        pcbs = inventory["pcbs"]
        try:
            pcb = select_pcb(pcbs, board_name) if require_pcb or board_name is not None or pcbs else {}
        except ValueError as exc:
            raise LcedaCliError(str(exc)) from exc
        owner = pcb.get("parentBoardName")
        if len(pcbs) > 1 and not owner:
            raise LcedaCliError("多 PCB 工程缺少目标 PCB 所属板名称，无法绑定原理图")
        schs = [s for s in inventory["schematics"] if s.get("uuid") and s.get("name") == schematic_name
                and (not owner or s.get("parentBoardName") == owner)]
        if len(schs) != 1:
            raise LcedaCliError(f"无法唯一定位目标原理图 {schematic_name!r}")
        pages = [p for p in inventory["pages"] if p.get("uuid") and p.get("name") == page_name
                 and p.get("parentSchematicUuid") == schs[0]["uuid"]]
        if len(pages) != 1:
            raise LcedaCliError(f"无法唯一定位原理图 {schematic_name!r} 的图页 {page_name!r}")
        return {"pcbUuid": pcb.get("uuid"), "schObj": schs[0], "pageObj": pages[0]}

    def replace_component_and_sync(
        self,
        session_id: str,
        schematic_name: str,
        page_name: str,
        primitive_id: str,
        target_library_uuid: str,
        target_device_name: str,
        sync_pcb: bool = True,
        refdes: Optional[str] = None,
        connected_pin_nets: Optional[dict[str, str]] = None,
        explicit_no_connect_pins: Optional[dict[str, str]] = None,
        allow_symbol_reconnect: bool = True,
        board_name: Optional[str] = None,
    ) -> dict[str, Any]:
        """在当前会话的工程上按位号图元 ID 执行选择性器件替换并同步 PCB。

        两级事务替换策略：
        - Tier 1（原生快路径）：优先调用 `SCH_SourcePrimitiveComponent.replace`（符号引脚容差 ≤5% 时原位换型、保留 Unique ID）；
        - Tier 2（几何自适应重连回退）：当跨厂商/跨系列器件已通过封装与逐引脚电气签核，仅因立创库符号引脚绘制偏移触发
          `REPLACE_REJECTED` 时，自动执行 `remove + add` 保持原坐标与位号、按引脚精确补齐正交连线，并在 PCB 同步后
          将目标位号精准复位回原 `(x, y, rotation, layer)`，最后由重开四项硬断言严格核验。
        """
        documents = self._resolve_documents(session_id, schematic_name, page_name, board_name, sync_pcb)
        js = r"""
        const a = __CLI__.args;
        const cur = await eda.dmt_Project.getCurrentProjectInfo();
        if (!cur || !cur.uuid) throw new Error('当前会话未打开有效工程');

        const {schObj, pageObj, pcbUuid} = a;

        // 0. 若需同步 PCB，先采集目标位号在改前的精确 PCB 坐标/层/角度及改前 PCB DRC / 飞线基线
        let prePcbPose = null;
        let pcbDrcBeforeState = 'skipped';
        let pcbDrcBeforeViolations = 0;
        let pcbDrcBeforeFailedItems = 0;
        let ratlinesBefore = 0;
        if (a.syncPcb) {
          await openTarget(pcbUuid);
          await new Promise(r => setTimeout(r, 600));
          if (a.refdes) {
            const allPcbComps = await eda.pcb_PrimitiveComponent.getAll();
            const targetPcb = (allPcbComps || []).find(c => c.getState_Designator() === a.refdes);
            if (targetPcb) {
              prePcbPose = {
                x: targetPcb.getState_X(),
                y: targetPcb.getState_Y(),
                rotation: targetPcb.getState_Rotation(),
                layer: targetPcb.getState_Layer(),
              };
            }
          }
          if (eda.pcb_Drc && eda.pcb_Drc.checkDetailed) {
            const pd0 = await eda.pcb_Drc.checkDetailed({ includeGroups: true });
            pcbDrcBeforeState = (pd0 && pd0.state) || 'unknown';
            pcbDrcBeforeViolations = (pd0 && typeof pd0.totalCount === 'number')
              ? pd0.totalCount
              : ((pd0 && Array.isArray(pd0.violations)) ? pd0.violations.length : 0);
            pcbDrcBeforeFailedItems = (pd0 && typeof pd0.failedItems === 'number') ? pd0.failedItems : 0;
          }
          if (eda.pcb_Document && eda.pcb_Document.getRatlines) {
            const rl0 = await eda.pcb_Document.getRatlines({ limit: 100 });
            ratlinesBefore = (rl0 && typeof rl0.total === 'number') ? rl0.total : 0;
          }
        }

        // 1. 激活目标原理图页并记录改前基线（DRC + 器件几何 + 引脚坐标 + 显式 noConnect 引脚）
        await openTarget(pageObj.uuid);
        await eda.sch_Document.waitForAllDocsConsistent();
        const drcBefore = await eda.sch_Drc.check(true, false, true);

        const oldPinsRes = await eda.sch_SourcePin.getGeometry({
          projectId: cur.uuid,
          schematicName: schObj.name,
          pageName: pageObj.name,
          primitiveId: a.primitiveId,
        });
        const oldPins = (oldPinsRes && oldPinsRes.ok && Array.isArray(oldPinsRes.value)) ? oldPinsRes.value : [];

        // 读取旧器件实例上显式设置的 noConnect 引脚（同时兼容 Source.get、画布 getAllPins 与静态 .esch2 提取）
        const normPinFn = (s) => {
          const u = String(s || '').trim().toUpperCase();
          if (u === 'N/C' || u === 'N.C.' || u === 'NC' || u === 'DNC') return 'NC';
          return u;
        };
        const oldNoConnectByNum = {};
        try {
          const srcGet = await eda.sch_SourcePrimitiveComponent.get({
            projectId: cur.uuid,
            schematicName: schObj.name,
            pageName: pageObj.name,
            primitiveId: a.primitiveId,
          });
          const srcPins = (srcGet && srcGet.ok && srcGet.value && Array.isArray(srcGet.value.pins)) ? srcGet.value.pins : [];
          for (const sp of srcPins) {
            if (sp && (sp.noConnect === true || sp.noConnected === true)) {
              const pnum = String(sp.pinNumber ?? sp.number ?? '');
              if (pnum) oldNoConnectByNum[pnum] = normPinFn(sp.pinName ?? sp.name ?? '');
            }
          }
        } catch (_e) {}

        const allSchComps = await eda.sch_PrimitiveComponent.getAll();
        const oldComp = (allSchComps || []).find(c => c.getState_PrimitiveId() === a.primitiveId);
        if (oldComp && oldComp.getAllPins) {
          try {
            const cPins = await oldComp.getAllPins();
            for (const cp of (cPins || [])) {
              const isNc = cp && cp.getState_NoConnected && Boolean(cp.getState_NoConnected());
              if (isNc) {
                const pnum = String((cp.getState_PinNumber && cp.getState_PinNumber()) ?? '');
                const pname = (cp.getState_PinName && cp.getState_PinName()) ?? '';
                if (pnum) oldNoConnectByNum[pnum] = normPinFn(pname);
              }
            }
          } catch (_e) {}
        }
        if (a.explicitNoConnectPins && typeof a.explicitNoConnectPins === 'object') {
          for (const [k, v] of Object.entries(a.explicitNoConnectPins)) {
            if (!oldNoConnectByNum[String(k)]) oldNoConnectByNum[String(k)] = normPinFn(v);
          }
        }
        const oldPose = oldComp ? {
          x: oldComp.getState_X(),
          y: oldComp.getState_Y(),
          rotation: oldComp.getState_Rotation() || 0,
          mirror: Boolean(oldComp.getState_Mirror()),
          designator: oldComp.getState_Designator() || a.refdes,
        } : null;

        // 2. Tier 1：尝试原生 SCH_SourcePrimitiveComponent.replace
        let swapStrategy = 'native_replace';
        let reconnectWires = [];
        let restoredNoConnects = [];
        let repRes = await eda.sch_SourcePrimitiveComponent.replace({
          projectId: cur.uuid,
          schematicName: schObj.name,
          pageName: pageObj.name,
          primitiveId: a.primitiveId,
          libraryUuid: a.targetLibraryUuid,
          name: a.targetDeviceName,
        });

        // 3. Tier 2：仅当原生 replace 因立创库符号引脚绘制偏移触发 REPLACE_REJECTED 且允许重连时启动
        const isPinOffsetReject = repRes && repRes.ok === false
          && repRes.error && repRes.error.code === 'REPLACE_REJECTED'
          && a.allowSymbolReconnect && oldPose && oldPins.length > 0;

        if (isPinOffsetReject) {
          swapStrategy = 'geometry_aware_pin_reconnect';
          const rmRes = await eda.sch_SourcePrimitiveComponent.remove({
            projectId: cur.uuid,
            schematicName: schObj.name,
            pageName: pageObj.name,
            primitiveId: a.primitiveId,
          });
          if (!rmRes || rmRes.ok === false) {
            return { replaced: false, swapStrategy, replaceResult: rmRes };
          }
          const addRes = await eda.sch_SourcePrimitiveComponent.add({
            projectId: cur.uuid,
            schematicName: schObj.name,
            pageName: pageObj.name,
            libraryUuid: a.targetLibraryUuid,
            name: a.targetDeviceName,
            x: oldPose.x,
            y: oldPose.y,
            rotation: oldPose.rotation,
            mirror: oldPose.mirror,
            designator: oldPose.designator,
          });
          if (!addRes || addRes.ok === false) {
            return { replaced: false, swapStrategy, replaceResult: addRes };
          }
          const newPid = addRes.value.primitiveId;
          const newPinsRes = await eda.sch_SourcePin.getGeometry({
            projectId: cur.uuid,
            schematicName: schObj.name,
            pageName: pageObj.name,
            primitiveId: newPid,
          });
          const newPins = (newPinsRes && newPinsRes.ok && Array.isArray(newPinsRes.value)) ? newPinsRes.value : [];
          const oldPinMap = {};
          for (const p of oldPins) oldPinMap[String(p.pinNumber ?? p.number)] = p;
          const connMap = a.connectedPinNets || {};

          for (const np of newPins) {
            const pnum = String(np.pinNumber ?? np.number);
            const op = oldPinMap[pnum];
            if (!op) continue;
            const netName = connMap[pnum];

            // 若旧器件该脚显式标记了 noConnect，且新脚未接网络且引脚身份一致（如均为 NC），跨图元保留 noConnect 属性
            if (!netName && Object.prototype.hasOwnProperty.call(oldNoConnectByNum, pnum)) {
              const oldFn = oldNoConnectByNum[pnum] || normPinFn(op.pinName ?? op.name ?? '');
              const newFn = normPinFn(np.pinName ?? np.name ?? '');
              if ((!oldFn && !newFn) || oldFn === newFn || (oldFn === 'NC' && newFn === 'NC')) {
                const ncRes = await eda.sch_SourcePin.setNoConnect({
                  projectId: cur.uuid,
                  schematicName: schObj.name,
                  pageName: pageObj.name,
                  primitiveId: newPid,
                  pinId: np.pinId,
                  noConnect: true,
                });
                restoredNoConnects.push({
                  pin: pnum,
                  pinId: np.pinId,
                  oldFn,
                  newFn,
                  ok: Boolean(ncRes && ncRes.ok),
                });
              }
              continue;
            }

            if (!netName) continue;
            if (np.x === op.x && np.y === op.y) continue;

            // 判断直线是否会撞到其他引脚；无冲突则直连，否则沿引脚外侧绕 10 单位正交连接
            const otherPins = newPins.filter(q => String(q.pinNumber ?? q.number) !== pnum);
            const hitsOtherOnVert = (np.x === op.x) && otherPins.some(q =>
              q.x === np.x && q.y >= Math.min(np.y, op.y) && q.y <= Math.max(np.y, op.y)
            );
            const hitsOtherOnHoriz = (np.y === op.y) && otherPins.some(q =>
              q.y === np.y && q.x >= Math.min(np.x, op.x) && q.x <= Math.max(np.x, op.x)
            );
            let poly;
            if ((np.x === op.x && !hitsOtherOnVert) || (np.y === op.y && !hitsOtherOnHoriz)) {
              poly = [[np.x, np.y], [op.x, op.y]];
            } else {
              const side = (np.side || 'right').toLowerCase();
              const dx = side === 'left' ? -10 : (side === 'right' ? 10 : 0);
              const dy = side === 'top' ? 10 : (side === 'bottom' ? -10 : 0);
              if (dx !== 0) {
                poly = [[np.x, np.y], [np.x + dx, np.y], [np.x + dx, op.y], [op.x, op.y]];
              } else {
                poly = [[np.x, np.y], [np.x, np.y + dy], [op.x, np.y + dy], [op.x, op.y]];
              }
            }
            const wRes = await eda.sch_SourcePrimitiveWire.add({
              projectId: cur.uuid,
              schematicName: schObj.name,
              pageName: pageObj.name,
              line: poly,
              net: netName,
            });
            reconnectWires.push({ pin: pnum, net: netName, poly, ok: Boolean(wRes && wRes.ok) });
          }
          repRes = { ok: true, value: addRes.value, fallbackFrom: repRes.error };
        }

        if (!repRes || repRes.ok === false) {
          return {
            replaced: false,
            swapStrategy,
            replaceResult: repRes,
            drcBeforeCount: Array.isArray(drcBefore) ? drcBefore.length : -1,
          };
        }

        // 4. 等待原理图异步一致性落稳、等待源数据落盘、保存并复查 DRC（含 error 与 warning）
        await eda.sch_Document.waitForAllDocsConsistent();
        if (eda.sch_SourceDocument && eda.sch_SourceDocument.waitForPersistReady) {
          await eda.sch_SourceDocument.waitForPersistReady({ projectId: cur.uuid });
        }
        await new Promise(r => setTimeout(r, 1000));
        await eda.sch_Document.save();
        if (eda.sch_SourceDocument && eda.sch_SourceDocument.waitForPersistReady) {
          await eda.sch_SourceDocument.waitForPersistReady({ projectId: cur.uuid });
        }
        const drcAfter = await eda.sch_Drc.check(true, false, true);

        // 5. 同步导入 PCB；若走 Tier 2，将新封装精确复位至改前 (x, y, rotation, layer) 后保存并复查 PCB DRC / 飞线
        let pcbImportOk = null;
        let pcbPoseRestored = false;
        let pcbDrcAfterState = 'skipped';
        let pcbDrcAfterViolations = 0;
        let pcbDrcAfterFailedItems = 0;
        let ratlinesAfter = 0;
        if (a.syncPcb) {
          await openTarget(pcbUuid);
          await new Promise(r => setTimeout(r, 1000));
          pcbImportOk = await eda.pcb_Document.importChanges(schObj.uuid, true);
          if (!pcbImportOk) throw new Error('目标 PCB 导入失败 ' + pcbUuid);
          await new Promise(r => setTimeout(r, 1500));

          if (swapStrategy === 'geometry_aware_pin_reconnect' && prePcbPose && a.refdes) {
            const afterPcbComps = await eda.pcb_PrimitiveComponent.getAll();
            const movedPcb = (afterPcbComps || []).find(c => c.getState_Designator() === a.refdes);
            if (movedPcb) {
              await eda.pcb_PrimitiveComponent.modify(movedPcb.getState_PrimitiveId(), {
                x: prePcbPose.x,
                y: prePcbPose.y,
                rotation: prePcbPose.rotation,
                layer: prePcbPose.layer,
              });
              pcbPoseRestored = true;
            }
          }
          await eda.pcb_Document.save();
          await new Promise(r => setTimeout(r, 1000));
          if (eda.pcb_Drc && eda.pcb_Drc.checkDetailed) {
            const pd1 = await eda.pcb_Drc.checkDetailed({ includeGroups: true });
            pcbDrcAfterState = (pd1 && pd1.state) || 'unknown';
            pcbDrcAfterViolations = (pd1 && typeof pd1.totalCount === 'number')
              ? pd1.totalCount
              : ((pd1 && Array.isArray(pd1.violations)) ? pd1.violations.length : 0);
            pcbDrcAfterFailedItems = (pd1 && typeof pd1.failedItems === 'number') ? pd1.failedItems : 0;
          }
          if (eda.pcb_Document && eda.pcb_Document.getRatlines) {
            const rl1 = await eda.pcb_Document.getRatlines({ limit: 100 });
            ratlinesAfter = (rl1 && typeof rl1.total === 'number') ? rl1.total : 0;
          }
        }

        const errOnly = (arr) => Array.isArray(arr)
          ? arr.filter(x => x && (x.type === 'error' || x.type === 'fatalError'))
          : [];
        const warnOnly = (arr) => Array.isArray(arr)
          ? arr.filter(x => x && (x.type === 'warn' || x.type === 'warning'))
          : [];

        return {
          replaced: true,
          pcbUuid,
          swapStrategy,
          reconnectWires,
          restoredNoConnects,
          pcbPoseRestored,
          replaceResult: repRes,
          drcBeforeErrors: errOnly(drcBefore).length,
          drcAfterErrors: errOnly(drcAfter).length,
          drcBeforeWarnings: warnOnly(drcBefore).length,
          drcAfterWarnings: warnOnly(drcAfter).length,
          drcBeforeTotal: Array.isArray(drcBefore) ? drcBefore.length : 0,
          drcAfterTotal: Array.isArray(drcAfter) ? drcAfter.length : 0,
          pcbDrcBeforeState,
          pcbDrcAfterState,
          pcbDrcBeforeViolations,
          pcbDrcAfterViolations,
          pcbDrcBeforeFailedItems,
          pcbDrcAfterFailedItems,
          ratlinesBefore,
          ratlinesAfter,
          pcbImportOk,
        };
        """
        return self.invoke(
            session_id,
            _OPEN_TARGET_JS + js,
            {
                **documents,
                "primitiveId": primitive_id,
                "targetLibraryUuid": target_library_uuid,
                "targetDeviceName": target_device_name,
                "syncPcb": sync_pcb,
                "refdes": refdes,
                "connectedPinNets": connected_pin_nets or {},
                "explicitNoConnectPins": explicit_no_connect_pins or {},
                "allowSymbolReconnect": allow_symbol_reconnect,
            },
            timeout_ms=120000,
        )

    def audit_reopened_project(
        self,
        eprj3_file: str | Path,
        schematic_name: str = "Schematic1",
        page_name: str = "P1",
        check_pcb: bool = True,
        board_name: Optional[str] = None,
    ) -> dict[str, Any]:
        """在全新 CLI 会话中真实重开保存后的 `.eprj3`，复核 SCH 错误/警告、PCB DRC 与飞线。"""
        opened = self.open_project(eprj3_file, headless=False)
        sid = opened.get("sessionId")
        if not sid:
            raise LcedaCliError(f"重开复验会话失败: {opened}")
        try:
            documents = self._resolve_documents(sid, schematic_name, page_name, board_name, check_pcb)
            js = r"""
            const a = __CLI__.args;
            await openTarget(a.pageObj.uuid);
            await eda.sch_Document.waitForAllDocsConsistent();
            const schDrc = (await eda.sch_Drc.check(true, false, true)) || [];

            let pcbTotalCount = 0;
            let pcbFailedItems = 0;
            let pcbState = 'skipped';
            let pcbViolations = [];
            let ratlinesTotal = 0;
            if (a.checkPcb) {
                await openTarget(a.pcbUuid);
                await new Promise(r => setTimeout(r, 1000));
                if (eda.pcb_Drc && eda.pcb_Drc.checkDetailed) {
                  const pd = await eda.pcb_Drc.checkDetailed({ includeGroups: true });
                  pcbState = (pd && pd.state) || 'unknown';
                  pcbViolations = (pd && Array.isArray(pd.violations)) ? pd.violations : [];
                  pcbTotalCount = (pd && typeof pd.totalCount === 'number') ? pd.totalCount : pcbViolations.length;
                  pcbFailedItems = (pd && typeof pd.failedItems === 'number') ? pd.failedItems : 0;
                } else {
                  pcbState = 'unknown';
                }
                if (eda.pcb_Document && eda.pcb_Document.getRatlines) {
                  const rl = await eda.pcb_Document.getRatlines({ limit: 100 });
                  ratlinesTotal = (rl && typeof rl.total === 'number') ? rl.total : 0;
                }
            }
            const errOnly = (arr) => Array.isArray(arr)
              ? arr.filter(x => x && (x.type === 'error' || x.type === 'fatalError'))
              : [];
            const warnOnly = (arr) => Array.isArray(arr)
              ? arr.filter(x => x && (x.type === 'warn' || x.type === 'warning'))
              : [];
            return {
              pcbUuid: a.pcbUuid,
              schDrcErrors: errOnly(schDrc).length,
              schDrcWarnings: warnOnly(schDrc).length,
              schDrcTotal: Array.isArray(schDrc) ? schDrc.length : 0,
              schDrcItems: schDrc,
              pcbState,
              pcbTotalCount,
              pcbFailedItems,
              pcbViolationsCount: pcbViolations.length,
              ratlinesTotal,
            };
            """
            return self.invoke(
                sid,
                _OPEN_TARGET_JS + js,
                {**documents, "checkPcb": check_pcb},
                timeout_ms=90000,
            )
        finally:
            try:
                self.close_session(sid, destroy=True)
            except Exception:
                pass
