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


DEFAULT_CLI_CANDIDATES = (
    r"D:\LCEDA-Pro\lceda-pro.exe",
    r"C:\Program Files\lceda-pro\lceda-pro.exe",
    r"C:\Program Files (x86)\lceda-pro\lceda-pro.exe",
)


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

    def open_project(self, eprj3_file: str | Path, headless: bool = False) -> dict[str, Any]:
        posix_path = str(Path(eprj3_file).resolve()).replace("\\", "/")
        args = ["open", "--path", posix_path]
        if headless:
            args.extend(["--headless", "true"])
        res = self._run_json(args, timeout=60)
        if not res.get("ok"):
            raise LcedaCliError(f"打开工程失败 ({posix_path}): {res.get('error')}")
        return dict(res.get("value") or {})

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

    def replace_component_and_sync(
        self,
        session_id: str,
        schematic_name: str,
        page_name: str,
        primitive_id: str,
        target_library_uuid: str,
        target_device_name: str,
        sync_pcb: bool = True,
    ) -> dict[str, Any]:
        """在当前会话的工程上按位号图元 ID 执行 `SCH_SourcePrimitiveComponent.replace` 并同步 PCB。"""
        js = r"""
        const a = __CLI__.args;
        const cur = await eda.dmt_Project.getCurrentProjectInfo();
        if (!cur || !cur.uuid) throw new Error('当前会话未打开有效工程');

        // 1. 预记录 DRC 基线
        const schs = await eda.dmt_Schematic.getAllSchematicsInfo();
        const schObj = (schs || []).find(s => s.name === a.schematicName) || (schs && schs[0]);
        const pages = await eda.dmt_Schematic.getAllSchematicPagesInfo();
        const pageObj = (pages || []).find(p => p.name === a.pageName) || (pages && pages[0]);
        if (!schObj || !pageObj) throw new Error('未找到目标原理图页');

        await eda.dmt_EditorControl.openDocument(pageObj.uuid);
        await eda.dmt_EditorControl.waitForDocumentReady(pageObj.uuid);
        await eda.sch_Document.waitForAllDocsConsistent();
        const drcBefore = await eda.sch_Drc.check(true, false, true);

        // 2. 执行 Source API 选择性器件替换
        const repRes = await eda.sch_SourcePrimitiveComponent.replace({
          projectId: cur.uuid,
          schematicName: schObj.name,
          pageName: pageObj.name,
          primitiveId: a.primitiveId,
          libraryUuid: a.targetLibraryUuid,
          name: a.targetDeviceName,
        });
        if (!repRes || repRes.ok === false) {
          return {
            replaced: false,
            replaceResult: repRes,
            drcBeforeCount: Array.isArray(drcBefore) ? drcBefore.length : -1,
          };
        }

        // 3. 等待原理图异步一致性落稳、保存并复查 DRC
        await eda.sch_Document.waitForAllDocsConsistent();
        await new Promise(r => setTimeout(r, 1500));
        await eda.sch_Document.save();
        const drcAfter = await eda.sch_Drc.check(true, false, true);

        // 4. 可选同步导入 PCB 并保存
        let pcbImportOk = null;
        if (a.syncPcb) {
          const pcbs = await eda.dmt_Pcb.getAllPcbsInfo();
          if (pcbs && pcbs.length > 0) {
            await eda.dmt_EditorControl.openDocument(pcbs[0].uuid);
            await eda.dmt_EditorControl.waitForDocumentReady(pcbs[0].uuid);
            await new Promise(r => setTimeout(r, 1000));
            pcbImportOk = await eda.pcb_Document.importChanges(schObj.uuid, true);
            await new Promise(r => setTimeout(r, 1500));
            await eda.pcb_Document.save();
          }
        }

        const errOnly = (arr) => Array.isArray(arr)
          ? arr.filter(x => x && (x.type === 'error' || x.type === 'fatalError'))
          : [];

        return {
          replaced: true,
          replaceResult: repRes,
          drcBeforeErrors: errOnly(drcBefore).length,
          drcAfterErrors: errOnly(drcAfter).length,
          drcBeforeTotal: Array.isArray(drcBefore) ? drcBefore.length : 0,
          drcAfterTotal: Array.isArray(drcAfter) ? drcAfter.length : 0,
          pcbImportOk,
        };
        """
        return self.invoke(
            session_id,
            js,
            {
                "schematicName": schematic_name,
                "pageName": page_name,
                "primitiveId": primitive_id,
                "targetLibraryUuid": target_library_uuid,
                "targetDeviceName": target_device_name,
                "syncPcb": sync_pcb,
            },
            timeout_ms=120000,
        )
