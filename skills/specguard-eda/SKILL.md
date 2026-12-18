---
name: specguard-eda
description: "面向嘉立创EDA专业版（.eprj3）工程的板级替代料适配审查与事务级 ECO 复验技能。支持固定输出 LDO（9 项电气 + 第 10 项结温热裕量 thermal_tj）、功率 MOSFET（7 项约束）与通用 IC，覆盖 6 家原厂 9 份真实 PDF 零配置离线抽取、防幻觉原句回查门控、同名异厂溯源拦截、零依赖交互式 Web 工作台（specguard ui）以及整目录沙箱选择性 ECO 与重开四项硬断言复验。"
---

# SpecGuard-EDA：板级替代料适配审查与事务级 ECO 复验

## 适用场景与边界

- **适用**：嘉立创EDA专业版 `.eprj3` 整目录工程的板级替代料适配审查（固定输出 LDO / 功率 MOSFET / 通用 IC）、同板同料多位号选择性改版、高温结温热失控拦截（`thermal_tj`），以及基于 `lceda-pro` CLI 的整目录隔离副本事务级 ECO 与重开等价审计。
- **不越权**：本技能**不替代**复杂高速 SI/PI 仿真、整板 3D 热场仿真或无证据猜测；任一硬指标越限优先输出 `REJECT`。其余情况下缺少必要手册条款或板卡工况，输出 `MANUAL_REVIEW` 并明确列出精确缺失证据清单。

## 支持的原厂 PDF 零配置离线抽取与防幻觉门控

- **固定输出 LDO（6 份真实 PDF，含封装热阻 `RθJA` 与文档版本/章节/1-based 页码）**：
  - Texas Instruments：`datasheets/tps7a20.pdf` (`TPS7A2033PDBVR`, `SBVS338H`)、`datasheets/tlv755p.pdf` (`TLV75533PDBVR`, `SBVS320D`)、`datasheets/tps7a02.pdf` (`TPS7A0233PDBVR`, `SBVS277C`)
  - Diodes Incorporated：`datasheets/ap2112.pdf` (`AP2112K-3.3TRG1`, `DS39724 Rev. 2 - 2`)
  - Richtek 立锜：`datasheets/rt9193.pdf` (`RT9193-33GB`, `DS9193-18`)
  - 南京微盟 MICRONE：`datasheets/me6211.pdf` (`ME6211C33M5G-N`, `V14`)，手册缺少 `RθJA`，字段保留 `null`
- **功率 MOSFET（3 份真实 PDF）**：
  - Alpha & Omega：`datasheets/ao3400a.pdf` (`AO3400A`, `Rev 3.1`)
  - Vishay Siliconix：`datasheets/si2302cds.pdf` (`Si2302CDS-T1-GE3`, `S12-2336-Rev. D`)
  - Diodes Incorporated：`datasheets/dmg2302u.pdf` (`DMG2302U`, `DS31838 Rev. 5 - 3`)
- **通用中英文 PDF 检索与防幻觉原句门控**：对任意其他原厂 PDF 使用 `specguard pdf-search` 定位高相关页码，并经 `verify_grounded_spec_sheet` 逐条校验页码与原句匹配，剔除未通过门控的字段，按三态优先级签核。

## 核心工程护栏（不可违背）

1. **严禁原地修改原始工程目录**：所有改版前必须整目录复制至独立事务沙箱副本，任何一步失败/拒换/断连都必须保持原工程逐文件 SHA-256 零改动。
2. **严禁混淆额定值等级**：
   - `Absolute Maximum Ratings`（绝对最大值）**绝不可**当作 `Recommended Operating Conditions`（推荐工作条件）；
   - `Typical`（典型值）**绝不可**当作 `Guaranteed Min/Max`（保证上下限）。
3. **结温热裕量防烧片（第 10 项 `thermal_tj`）**：给出环境温度上限 `ambient_temp_max_c` 时，强制按 `Tj_est = Ta + (VIN_max - VOUT)·IOUT·RθJA ≤ TJ_max` 复核，越限输出 `REJECT`。缺 Ta 时标明 `electrical_only_thermal_unverified`，报告 `max_safe_ambient_c` 和待补板级环温。使用 `--require-thermal-check` 将缺 Ta 的第十项标为 `MANUAL_REVIEW`。 Case 1 U3 默认工况为 `5.25 V → 3.3 V / 220 mA`，`Pd = 0.429 W`。以 DBV 封装 `RθJA = 231.1 °C/W` 估算，环温 `25°C` 时结温为 `124.1°C`，环温 `85°C` 时为 `184.1°C`，超出 `125°C` 推荐上限 `59.1°C`。最高允许环温向下取整到 `25.85°C`。
4. **同名异厂溯源拦截**：ECO 前校验板上器件制造商/立创编号与原件手册厂商一致性（如拦截用 AOS 手册给华朔 `C700953` 签核，仅放行原厂 AOS `C20917`）。
5. **严禁凭记忆填补参数或猜测工况**：缺失 `VIN_min/max`、`IOUT_max`、`EN_high/low`、`COUT_effective` 或 MOSFET `VDS/ID/VGS` 时必须传 `null`，无硬指标越限时判 `MANUAL_REVIEW`。
6. **同料多位号逐位号独立签核 + 宿主带外人工确认闸门**：仅替换 `PASS` 位号，严格保留 `REJECT`/`MANUAL_REVIEW` 位号并输出人工改版指引；写盘 ECO 前必须经宿主带外人工确认（CLI `--yes` / 交互 `y`，Web UI 严格布尔 `confirmed=true`，Agent / MCP 默认 `allow_write_eco=False`，模型单独传入 `user_confirmed=true` 仍被宿主门控拦截，须由终端 `YES` 回调或显式 `--allow-write-eco` 放行）。
7. **严禁在脏 PCB 上盲目全量导入**：ECO 前必须预检原理图与 PCB 是否存在未同步脏差异；支持 Tier-1 原生 `replace` 与 Tier-2 几何自适应引脚重连（含跨图元 `noConnect` 保留与 PCB 坐标复位）。

8. MOSFET 只用满足 `VGS_test <= VGS_drive_min` 的最近 `GUARANTEED_MAX` 档计算 `I²R`，同时引用 `PD_max` 的散热测试条件。缺少适用档则人工复核。`VGS(th)` 只证明小电流开启。按原厂手册核实逐脚编号，缺证转人工，已证实的脚序冲突拒换。 MOSFET 先按环境温度选择连续电流和耗散功率档，再用适用的高温保证电阻计算 `I²R`。缺少高温电阻时按 `25°C` 档初筛并提示温漂。
9. Generic IC 的 `constraints` 为空时返回 `MANUAL_REVIEW`。多 PCB 工程必须通过 `--board` 唯一选中板名、标题或 UUID，事务绑定同一 PCB UUID 直至重开核验。 `capability_ge` 用器件保证下限减去板上最低要求。模拟器件标记为 `synthetic_demo`，仅用于教学。

## 标准工作流、18 个 CLI 子命令与 20 项 Agent / MCP 工具

### 方式 0：标准 MCP Server 直连任意 AI IDE / CLI（免额外 MCP SDK 依赖）
```json
{
  "mcpServers": {
    "specguard-eda": {
      "command": "specguard",
      "args": ["mcp", "--allowed-dir", "D:/Projects/MyBoard"]
    }
  }
}
```
`specguard mcp` 使用 Stdio JSON-RPC 2.0，兼容 NDJSON 和 `Content-Length` 帧。Claude Code、Cursor、Codex、T3 Code、Cline 等宿主可调用全部 **20 项确定性工具**。

- **定位与补证**　先用 `scan_board_risks` 和 `draft_operating_conditions` 定位板级风险。按约束和字段依赖筛选追问，优先确认会改变结论的工况。通过 `apply_manual_attestations` 记录人工核对依据。
- **比选与包络**　用 `compare_candidate_substitutes` 横向比选，再用 `analyze_operating_envelope` 核对原设计基线风险和经签核引擎重验的联合可行域。
- **支路与换料**　`solve_power_branch_eco` 核实同地网回流，联动求解同封装输入、输出 MLCC 和 EN 分压电阻。物料目录可对照 `jlcpcb.com/partdetail` 核验，多物料计划由 `required_peripheral_plan` 绑定。
- **焊盘核验**　逐脚比对 SCH 和 PCB 网络并核对实体焊盘。几何验证仅支持新旧焊盘均为 0°、90°、180° 或 270° 的情形，检查旧中心是否落在同编号、同网络的新焊盘内。
- **库存与交付**　`optimize_board_kitting` 在电气签核、板级身份和外围焊位约束下复算多版本 BOM 与多板共享库存，分别报告齐套上界与工程放行套数。用 `get_session_audit_state` 检查批次，使用 `export_signoff_deliverables` 导出。

**写盘与批次控制**

- 签核、确认、单料或多料 ECO、导出共用 `signoff_batch_id`，绑定完整手册参数和板级布局。
- 默认 `allow_write_eco=False`。`dry_run=true` 只创建隔离副本和预检计划，不调用编辑器写盘。
- 需要写入时，宿主可显式启用 `--allow-write-eco`。也可用 `specguard agent --interactive` 在终端核对批次号、料号及未核热学风险后输入 `YES`，授权写入隔离副本。

### 方式 A：零额外依赖本地交互式 Web 工作台（推荐）
```powershell
specguard ui --repo-root . --host 127.0.0.1 --port 8765 --open-browser
specguard ui --project "D:\MyBoard" --project "D:\OtherBoard" --open-browser
```
提供 **5 大面板**（工程拓扑画布与有源/无源降噪雷达、5 预设交互签核含 `Ta` 实时温度滑块与 PDF `#page=N` 直跳、确认门控沙箱 ECO、`#frontier` 前沿联合求解工作台含电源支路外围阻容联动/缺料齐套优化/确定性追问剪枝、归档报告与 12 张 4800px 改前后对比画廊）。

工程路径由启动者逐一授权。HTTP 请求使用 `/api/overview` 返回的工程令牌和手册路径。自有 PDF 可在「原件与候选手册」上传，或将 `application/pdf` 正文发送到 `POST /api/upload-pdf?filename=manual.pdf`。也可发送含 `filename`、`content_base64` 的 JSON。每次上传正文上限 12 MiB。

从「人工核对补证」记录证据来源。调用 `/api/signoff`、`/api/compare`、`/api/eco` 或 `/api/export-bom-csv` 时，在同一请求传入 `manual_overrides` 数组（或在 CLI 传入 `--manual-evidence <json>`）。每项含 `target`（original 或 candidate）、`field`、`value`、必填核对人 `reviewer`、可选页码 `page` 和至少 6 个字符的 `note`。单调防滥用门控严格禁止补证覆盖已有原厂参数或消除已有 `REJECT` 结论。Web 工作台会自动持久化至 `localStorage` 并支持 JSON 导入/导出。 `verified_at` 需要包含 T 与时区的 ISO-8601 时间戳。缺省时采用服务端生成并在 `applied_manual_overrides` 返回的时间。

通用 IC 可通过 `specguard generic-signoff` 或 `POST /api/generic-signoff` 导入两份结构化规格。用 `--orig-pdf` 和 `--cand-pdf` 回查原句，按 `evidence_origin` 区分用户声明与手册回查。报价仅支持 CNY，使用 `--pricing <json|csv>`。非目录 LDO 分别核对系列、电压档和完整订货码。系列参考参数无法证明可订购性。峰值、典型电流和无法定位到封装或测试板列的热阻保留缺证。

### 方式 B：命令行五步闭环

#### Step 1：环境自检、工程解析与零幻觉工况草案提取（只读）
```powershell
specguard doctor
specguard scan "D:\MyBoard" --json
specguard inspect cases/Case1_Industrial_DualLDO_Board --refdes U3 U7 --draft-conditions
specguard inspect cases/Case2_Dual_MOSFET_LoadSwitch_Board --refdes Q1 Q2 --draft-conditions
```

#### Step 2：原厂 PDF 证据抽取与通用检索
```powershell
specguard extract-pdf datasheets/tps7a20.pdf TPS7A2033PDBVR
specguard extract-pdf datasheets/tlv755p.pdf TLV75533PDBVR
specguard extract-pdf datasheets/si2302cds.pdf Si2302CDS-T1-GE3
specguard pdf-search datasheets/ap2112.pdf --max-pages 5
```

#### Step 3：逐位号确定性三态签核（LDO / MOSFET）
```powershell
# 固定输出 LDO（含同板双位号或 85°C 热失控用例）
specguard signoff `
  --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR `
  --cand-pdf datasheets/tlv755p.pdf --cand-part TLV75533PDBVR `
  --conditions cases/conditions/case3_dual_u3_u7.json `
  --project cases/Case1_Industrial_DualLDO_Board `
  --out-bom-csv reports/case1-bom.csv `
  --out-md reports/signoff.md `
  --out-html reports/signoff.html

# 功率 MOSFET 同板双位号签核
specguard mosfet-signoff `
  --orig-pdf datasheets/ao3400a.pdf --orig-part AO3400A `
  --cand-pdf datasheets/si2302cds.pdf --cand-part Si2302CDS-T1-GE3 `
  --conditions cases/conditions/case5_dual_mosfet_q1_q2.json `
  --project cases/Case2_Dual_MOSFET_LoadSwitch_Board `
  --out-md reports/mosfet_signoff.md `
  --out-html reports/mosfet_signoff.html
```

#### Step 4：整目录沙箱事务级 ECO 与重开四项硬断言审计
先 `--dry-run` 预演，确认无脏 PCB 差异后再在桌面客户端打开状态下使用 `--yes` 执行隔离副本写盘：
```powershell
# LDO 选择性 ECO（仅替换 U3，保留 U7 且保留 U3.4 NC）
specguard eco `
  --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR `
  --cand-pdf datasheets/tlv755p.pdf --cand-part TLV75533PDBVR `
  --conditions cases/conditions/case3_dual_u3_u7.json `
  --project cases/Case1_Industrial_DualLDO_Board `
  --candidate-lcsc C404027 `
  --sandbox-root reports/sandboxes `
  --out-dir reports/eco_audit `
  --yes

# 当前 v1.0.0 预检：Q1 缺原件编号脚序，Q2 耐压超限，均保留 AOS C20917
specguard mosfet-eco `
  --orig-pdf datasheets/ao3400a.pdf --orig-part AO3400A `
  --cand-pdf datasheets/si2302cds.pdf --cand-part Si2302CDS-T1-GE3 `
  --conditions cases/conditions/case5_dual_mosfet_q1_q2.json `
  --project cases/Case2_Dual_MOSFET_LoadSwitch_Board `
  --candidate-lcsc C10488 `
  --sandbox-root reports/sandboxes `
  --out-dir reports/mosfet_eco_audit `
  --dry-run
```

Case 2 的历史真机 ECO 记录了 Q1 换 C10488。历史 `bbaa115` 模型日志按 `4.5 V` 档判分。当前 `3.3 V` 驱动按 `2.5 V` 档复算，Vishay 为 `75 mΩ / +0.602 W`，Diodes 为 `120 mΩ / +0.6272 W`。工程师核实 AO3400A 的编号脚序后，可补录 `original.pinout` 与核对说明。Vishay 候选随即得到 Q1 PASS、Q2 REJECT（−4 V），预检拆分 Q1/Q2。

CLI 中 `signoff`、`eco`、`mosfet-signoff`、`mosfet-eco` 四个命令（`--project` + `--out-bom-csv <path>`）与 Web ECO 沙箱（`POST /api/export-bom-csv`）支持导出标准单物料替换全板立创配单 CSV；联合外围升级自动拆出结构化 `required_peripheral_plan` 必备外围位号的配单 CSV 由 Agent `solve_power_branch_eco` → `export_signoff_deliverables` 与 Python API `render_lcsc_bom_csv` 导出（均禁止替换目标位号为 DNP/`Add into BOM = no`）。已知候选的 C 编号须匹配目录记录，其他候选可填 `C[1-9][0-9]{3,}`。配单逐组保留原件、拆出通过位号，回滚时保留原清单。以 Quantity 合计核对板上器件数。

#### Step 5：安全工作包络反推、多厂商横向比选、多模型 6 用例横评与一键离线提交验收
```powershell
# 确定性安全工作包络与边界敏感度反推（最高安全环温 Ta_max、25/45/65/85°C 降额曲线）
specguard envelope `
  --category ldo `
  --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR `
  --cand-pdf datasheets/tlv755p.pdf --cand-part TLV75533PDBVR `
  --conditions cases/conditions/case3_dual_u3_u7.json `
  --project cases/Case1_Industrial_DualLDO_Board
specguard compare `
  --category ldo `
  --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR `
  --conditions cases/conditions/case3_dual_u3_u7.json `
  --project cases/Case1_Industrial_DualLDO_Board `
  --datasheets-dir datasheets
specguard benchmark --datasheets-dir datasheets --out-dir reports/benchmark_selftest --offline-selftest
.\.venv\Scripts\python.exe scripts/verify_submission.py
```

本地 `python -m pytest -q` 实测 762 项通过，0 失败，0 跳过。4 项作者本机 555 工程 + 1 项官方 `eprj3-example` 工程，共 5 项本地路径扩展测试在全新克隆环境自动跳过。

单料和联合 ECO 均需独立核对可信目录中的 MPN 与立创编号。以重开审计时的逐文件 SHA-256 清单校验最终副本，复读交付工程并检查实装电容身份、并联总量与回流。重新签核后需重新执行本轮 ECO，导出仅保留本轮选择的交付文件。

保存重开后的四项硬断言均须通过。
1. 目标位号 BOM 正确拆分且目标料号/立创编号完全匹配；
2. 逐脚核对 SCH 与 PCB 网络并集，单侧缺网或异网冲突均拦截，全部 `pad→net` 保持一致。
3. 非目标器件坐标、封装焊盘、走线、过孔与铺铜父子关联零旁改。换库封装需逐脚检查旧接点是否落入同编号新焊盘。
4. 全新客户端重开 `schDrcErrors=0, schDrcWarnings=0, pcbState=passed, pcbTotalCount=0, pcbFailedItems=0, ratlinesTotal=0` + 全部 `.esch2`/`.epcb2` `lceda-pro format validate` 通过 + 原始工程逐文件 SHA-256 零改动。

#嘉立创EDA AI生态热身赛
