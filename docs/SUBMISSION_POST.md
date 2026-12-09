# 【作品展示】SpecGuard-EDA：面向嘉立创EDA专业版（`.eprj3`）的板级替代料适配审查与事务级 ECO 复验 Agent

> 话题标签：`#嘉立创EDA AI生态热身赛` ｜ 赛道：**AI Agent 赛道（自选命题）** ｜ 开源协议：**MIT License** ｜ 公开 GitHub 仓库：**https://github.com/downsslowly/SpecGuard-EDA**

---

## 一、我们解决什么工程痛点？

当供应链发出缺料/停产通知、硬件工程师手握已经画好原理图和 PCB 布线的 **嘉立创EDA专业版（`.eprj3`）** 工程时，最容易踩中三个真实雷区：

1. **只看封装一致或把“绝对最大值”当成“推荐工作上限”**：例如 TI `TLV75533PDBVR` 手册第 4 页写着 `Absolute Maximum VIN = 6.0 V`，但紧邻的 `Recommended Operating VIN_max = 5.5 V`；在 5.80 V 供电轨上草率替换会埋下量产隐性失效；再比如常规 9 项电气边界全过，但在 `85°C` 环境温度下因 SOT-23-5 封装 `RθJA = 231.1 °C/W` 导致估算结温高达 `175.1°C > 125°C` 直接热失控！
2. **同板同料多位号“一刀切”替换**：同一块板上 `U3`（5.25 V 轨）和 `U7`（5.80 V 轨）在 BOM 里合并为同一行 `TPS7A2033PDBVR (C2862740)`，`U3` 通过 9 项电气初筛，`U7` 超出推荐输入上限。20 V 威世管用于 12 V 轨的 `Q1` 有 `+8 V` 耐压裕量，仍须补原件编号脚序。24 V 轨上的 `Q2` 超限 `4 V`。
3. **改完原理图同步到 PCB 风险不可控**：原工程怕被改坏、库符号引脚坐标略有偏差导致原生 `replace` 失败、`noConnect` 标记丢失引发浮空警告、脏 PCB 状态下全量 `importChanges` 污染走线，或者同名异厂料号（如华朔 `C700953` vs 万代原厂 `C20917`）混用。

**SpecGuard-EDA** 通过 **`.eprj3` 整目录静态解析 + 跨厂商原厂 PDF 零配置取证与防幻觉门控 + 确定性三态签核引擎 + 嘉立创EDA CLI 整目录隔离沙箱 ECO 与重开四项硬断言**，将替代料审查与安全改版打通为可审计、可回滚、零猜测的工程闭环。

---

## 二、核心亮点与硬核工程实证（全部基于真实 JLCEDA Pro v4.1.126 实测）

### 1. 工程级 `.eprj3` 整目录解析（G1）
- 严格遵循 EasyEDA V3 事件日志最终一致性语义，**彻底隔离内嵌 `DEVICE`/`SYMBOL`/`FOOTPRINT` 库定义与板上真实实例**；
- 多 PCB 工程按板名、标题或 UUID 唯一选板。预检、写入和重开复核都使用同一 PCB UUID，选板缺失或歧义会中止事务。
- 3 套 0-DRC 正式演示工程（Case 1 `16 器件 / 38 焊盘`、Case 2 `12 器件 / 28 焊盘`、Case 3 `6 器件 / 15 焊盘`，合计 **81/81 已接网焊盘**）与原生导出 PADS 网表 100% 零差异一致。

### 2. 6 家原厂 9 份真实 PDF 零配置抽取 + 结温热裕量 `thermal_tj` + 防幻觉门控（G2）
- 不绑定单一厂商，离线零配置覆盖 **6 家真实原厂 9 份 PDF**（TI `TPS7A20`/`TLV755P`/`TPS7A02`、Diodes `AP2112`/`DMG2302U`、Richtek `RT9193`、Alpha & Omega `AO3400A`、Vishay `Si2302CDS`、**南京微盟 `ME6211` V14**），全部绑定文档版本、章节、1-based 页码与原句引文；
- 覆盖 **固定输出 LDO（9 项电气 + 第 10 项结温热裕量 `thermal_tj`）**、**功率 MOSFET（7 项约束）** 与 **通用 IC**，采用高精度 `Decimal` 确定性计算，固定输出 `PASS` / `REJECT` / `MANUAL_REVIEW` 与人工改版指引；
- Case 1 U3 的实际工况是 `5.25 V / 220 mA`，耗散 `0.429 W`，反推最高允许环温仅 `25.85 °C`。未填 Ta 时位号卡顶部显示黄色警示。开启严格热核验后，U3 因缺 `condition.ambient_temp_max_c` 转人工复核。通用 IC 未提供任何电气约束也转人工复核。
- 另取 200 mA 的热演示工况：`TLV75533PDBVR` DBV 封装（`RθJA = 231.1 °C/W`）在 `5.25 V / 200 mA` 下 `Pd = 0.39 W`、`ΔT = 90.129 °C`：
  - `Ta = 25°C` → `Tj = 115.129°C ≤ 125°C` → **`PASS` (`+9.871 °C`)**
  - `Ta = 85°C` → `Tj = 175.129°C > 125°C` → **`REJECT` (`-50.129 °C`)**（即使 9 项电气指标全部通过！）
- 内置**同名异厂溯源预检**（实测拦截用 AOS 手册给华朔 `C700953` 签核，仅放行 AOS 原厂 `C20917`）与**通用防幻觉原句回查门控**。

候选矩阵覆盖 **4 家厂商 5 款 LDO 候选、2 家厂商 2 款 MOSFET 候选**。U7 换 `AP2112K-3.3TRG1` 的推荐输入裕量为 `+0.20 V`。缺少 `candidate.cout_min_uf`、`candidate.tj_min`、`candidate.tj_max`，结论为 `MANUAL_REVIEW`，保留 U7 原件待补证。

当前 v1.0.0 在 Q1 的 `3.3 V / 1.2 A` 工况下匹配 `2.5 V` 保证档。Vishay `Si2302CDS` 为 `75 mΩ / 0.108 W / +0.602 W`，Diodes `DMG2302U` 为 `120 mΩ / 0.1728 W / +0.6272 W`。两者均缺原件 AO3400A 的编号脚序，Q1 为 `MANUAL_REVIEW`。历史 `bbaa115` 同引擎模型日志按 Vishay `57 mΩ @ VGS=4.5 V` 计 `0.0821 W / +0.6279 W`。Q2 两款候选均超限 4 V。[当前两厂比选](../reports/showcase/multi_vendor_compare/case2_mosfet_2vendors.md)

### 3. 整目录隔离沙箱 ECO + Tier-2 几何自适应重连 + 真实客户端重开四项硬断言（G3 & G4）
- 永不原地改用户原始 `.eprj3` 目录；写盘前强制显式确认门控；ECO 前预检脏 PCB 待同步差异；
- 原生 `replace` 因跨库符号引脚偏移被拒时，自动降级至 **Tier-2 几何自适应引脚重连**，完整保留跨图元 `noConnect` 标记并精准复位 PCB 坐标；
- 关闭会话后对全部 `.esch2`/`.epcb2` 运行原生 `lceda-pro format validate`，并在**全新桌面客户端重开**核验四项硬断言（目标 BOM 拆分与料号/立创编号核对、100% `pad→net`、非目标布局走线铺铜零旁改、SCH Error/Warn + PCB `totalCount`/`state`/`failedItems` + 飞线全 0）。

| 历史真机 ECO 归档 | 当时替换位号（PASS） | 保留位号（REJECT） | 执行策略 | 全新重开原生快照 | 布线指纹零旁改 |
| :--- | :--- | :--- | :--- | :--- | :---: |
| **Case 1 双轨 LDO** (`16/38`) | `U3` → `TLV75533PDBVR (C404027)` + 保留 `U3.4 NC` | `U7` 保留 `TPS7A2033PDBVR (C2862740)` | `geometry_aware_pin_reconnect` | SCH `0/0` · PCB `passed / 0 / 0` · 飞线 `0` | `5ecc07febdf9` |
| **Case 2 双路 MOSFET** (`12/28`) | `Q1` → `Si2302CDS-T1-GE3 (C10488)` | `Q2` 保留 `AO3400A (C20917)` | `native_replace` | SCH `0/0` · PCB `passed / 0 / 0` · 飞线 `0` | `08ab2631ffe3` |
| **Case 3 国产微盟留出板** (`6/15`) | `U1` (`ME6211 C82942`) → `TLV75533PDBVR (C404027)` | 无（独立报告含 5.75V `REJECT` & 典型值 `MANUAL_REVIEW`） | `geometry_aware_pin_reconnect` | SCH `0/0` · PCB `passed / 0 / 0` · 飞线 `0` | `a2f2266d5ba0` |

> **工程诚实度披露**：在 Case 3 中，立创库微盟 `-BL` 与 TI `-BR` 的 SOT-23-5 封装参考轴相差 `90°`（`270° → 180°`），通用事务因 U1 `270°→180°` 安全回滚。预指定旋角专项复验确认 5 个旧接点均落在同编号新铜焊盘内，客户端重开全 0；同步中断故障注入测试也实证了 PCB 同步中途断连时原工程 5 个文件逐一 SHA-256 零改动。

工作台展示 7/7 核验项（含 4 项重开硬断言）。

### 4. 零额外依赖本地 Web Workbench + 多厂商横向比选 + 多模型兼容（G5）
- 一条命令 `specguard ui --open-browser` 即可在浏览器体验交互式 PCB 画布、5 预设工况签核（含 `Ta` 实时温度滑块直击 85°C 热失控拦截）、原厂 PDF `#page=N` 引文直跳、安全确认沙箱 ECO 与 **12 张 4800px 改前后高清板图画廊**；
- 内置标准开放规范 `skills/specguard-eda/SKILL.md`、OpenAI 兼容多模型工具调用执行器与 **6 用例标准化横评套件**，已完成 **DeepSeek (`deepseek-v4.1-flash`)、智谱 (`glm-5.4`)、MiniMax (`minimax-m4`)、腾讯混元 (`hy4std`)、月之暗面 Kimi (`kimi-k3.1-pro`)、Anthropic (`claude-sonnet-5-5` / `claude-opus-5-5`)、Google (`gemini-4-neon` / `gemini-4-carbon`)、OpenAI (`gpt-6.2-astra` / `gpt-6.2-sol`) 8 家全球主流厂商 × 11 款模型**同例实测（全部 **6/6** 通过 + 必选工具链与原厂手册版本引证 100% 核验，完整原始日志见 `reports/benchmark_live/benchmark_matrix.md`），并同步完成 **3 厂商裸模型闭卷 vs 挂载 SpecGuard-EDA 的 A/B 消融实测**（可审计签核率从 **`0/18 (0%)`** 跃升至 **`18/18 (100%)`**，详见 `reports/benchmark_live/ablation_matrix.md`）；
- 支持从 `.eprj3` 拓扑网络名与外围电容一键自动提取**零幻觉待确认工况草案**（`specguard inspect --draft-conditions` / Web 工作台「从拓扑生成工况草案」），未声明的负载电流与降额电容严格留 `null` 拒猜；
- 10 款记录于 `bbaa115`，智谱 `glm-5.4` 记录于 `46e0304`。两提交的 `src/`、`skills/`、`datasheets/`、`cases/` 零差异。11 款模型横评 66 条。消融限于其中 3 款配对模型，闭卷组与工具组各 18 条，可审计签核分别为 0/18 和 18/18。闭卷组 Q1 功耗裕量最高估值（1.15 W）约为最低估值（0.59 W）的 1.95 倍。
- 提供一键评委离线验收脚本 `python scripts/verify_submission.py`，无需 API Key、无需打开编辑器，离线验收解析三套工程和九份原厂 PDF，核对三板已归档的客户端重开结果、Case 3 双态、故障注入前后哈希及 12 张原生图的预期文件名、PNG 头宽度（4800px）和 SHA-256，并从原始日志复算横评与配对消融摘要，检查赛事标签、Skill 与 Git 提交数。

---

## 三、真实改前 / 改后板图实证（节选，仓库内置全部 12 张 4800px 原生图）

- **Case 1 原理图（改前 vs 改后仅替换 `U3` 并保留 `U3.4 NC`，`U7` 原封不动）**：`docs/assets/case1_sch_before.png` ↔ `docs/assets/case1_sch_after_eco.png`
- **Case 2 历史真机 ECO 板图（改前 vs 改后仅替换 `Q1` 为 Vishay，`Q2` 保留 AOS，零旁改）**：`docs/assets/case2_pcb_before.png` ↔ `docs/assets/case2_pcb_after_eco.png`
- **Case 3 国产微盟留出板（改前 vs 改后 `U1` 替换为 `TLV75533PDBVR`，重开全 0）**：`docs/assets/case3_pcb_before.png` ↔ `docs/assets/case3_pcb_after_eco.png`

---

## 四、评委 60 秒本地复现指南

```powershell
# 1. 安装（Python >= 3.11）
uv venv .venv --python 3.11
uv pip install --python .\.venv\Scripts\python.exe -e ".[dev]"

# 2. 运行全量自动化回归测试 + 一键 G1-G5 离线提交验收
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe scripts/verify_submission.py

# 3. 启动交互式 Web Workbench（推荐：试试拖动 U3 的 Ta 滑块从 25°C 到 85°C！）
.\.venv\Scripts\specguard.exe ui --open-browser

# 4. 多厂商候选器件一键横向比选（4 家厂商的 5 款 LDO 候选 对阵双位号板）
.\.venv\Scripts\specguard.exe compare `
  --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR `
  --conditions cases/conditions/case3_dual_u3_u7.json `
  --project cases/Case1_Industrial_DualLDO_Board `
  --datasheets-dir datasheets
```

- **正式发布与 1080p 演示视频（3分25秒，含中文配音与字幕）**：[GitHub Release `v1.0.0`](https://github.com/downsslowly/SpecGuard-EDA/releases/tag/v1.0.0) ｜ 视频直链：[SpecGuard-EDA_Demo_1080p.mp4](https://github.com/downsslowly/SpecGuard-EDA/releases/download/v1.0.0/SpecGuard-EDA_Demo_1080p.mp4)

欢迎各位硬件工程师与评委体验、提 Issue 和 Star！`#嘉立创EDA AI生态热身赛`
