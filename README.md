# SpecGuard-EDA：板级替代料适配审查与事务级 ECO 复验 Agent

[![SpecGuard-EDA CI](https://github.com/downsslowly/SpecGuard-EDA/actions/workflows/ci.yml/badge.svg)](https://github.com/downsslowly/SpecGuard-EDA/actions/workflows/ci.yml)

> `#嘉立创EDA AI生态热身赛` ｜ 嘉立创EDA《AI驱动硬件开发工具生态热身赛》AI Agent 赛道自选参赛作品 ｜ 公开仓库：[downsslowly/SpecGuard-EDA](https://github.com/downsslowly/SpecGuard-EDA) ｜ 正式发布：[`v1.0.0`](https://github.com/downsslowly/SpecGuard-EDA/releases/tag/v1.0.0) ｜ 1080p 演示视频（3分25秒）：[SpecGuard-EDA_Demo_1080p.mp4](https://github.com/downsslowly/SpecGuard-EDA/releases/download/v1.0.0/SpecGuard-EDA_Demo_1080p.mp4)

**SpecGuard-EDA** 是面向使用 **嘉立创EDA专业版（`.eprj3`）** 的硬件工程师打造的**板级替代料适配审查与事务级 ECO 复验 Agent**。

当采购或供应链发出缺料/停产通知、工程师手握已有原理图与 PCB 布线工程时，传统做法往往面临三大痛点：
1. **光看封装一致或“绝对最大值”就草率替换**，忽略推荐工作上限、特定封装/输出档位压差、EN 阈值或有效输出电容降额，导致量产隐性失效；
2. **同板同料多位号“一刀切”替换**，同一料号在板上 `U3`（5.25 V 轨）安全，在 `U7`（5.80 V 轨）却越限；
3. **改完原理图同步到 PCB 风险不可控**，担心焊盘网络错乱、非目标走线/铺铜被旁改，或在脏 PCB 状态下全量导入污染原工程。

SpecGuard-EDA 将**整目录 `.eprj3` 静态解析**、**原厂 PDF Datasheet 证据抽取**、**确定性三态签核引擎**与**嘉立创EDA CLI 事务级工作副本 ECO** 闭环打通，并开放标准 OpenAI Tool-Calling 接口兼容多家全球主流大模型厂商。

---

## 核心架构与五层能力

```mermaid
flowchart LR
    A[".eprj3 整目录工程\n(.esch2 / .epcb2)"] --> B["工程解析与位号定位\neprj3_parser.py"]
    C["原厂 PDF 手册\n(6家原厂 LDO/MOSFET/IC)"] --> D["跨手册条款与页码抽取\ndatasheet_evidence.py + pdf_grounding.py"]
    E["逐位号板卡工况\n(无猜测/缺证显式标明)"] --> F["确定性三态签核引擎\nsignoff_engine.py"]
    B --> F
    D --> F
    F -->|"REJECT / MANUAL_REVIEW"| G["安全拦截 · 原工程字节零改动\n输出缺证清单与越限公式"]
    F -->|"仅对 PASS 位号"| H["整目录隔离沙箱 ECO\neco_transaction.py + cli_bridge.py"]
    H --> I["format validate + 重开四项硬断言\nBOM / pad→net / 零旁改 / DRC"]
    I --> J["Markdown + HTML 审计报告"]
```

1. **`.eprj3` 整目录解析器与零幻觉工况草案推导（`eprj3_parser.py`）**：严格遵循 EasyEDA V3 日志最终一致性语义（按 `ticket` 取最新、处理删除墓碑与 `DELETE_DOC`），**彻底隔离内嵌 `DEVICE`/`SYMBOL`/`FOOTPRINT` 库定义与 `SCH_PAGE`/`PCB` 板上真实实例**，提取完整 BOM、原理图网络与 `.epcb2` 权威 `PAD_NET` 映射及物理布线指纹；支持从网络名与输出电容型号**一键提取待确认工况草案（`--draft-conditions` / `POST /api/draft-conditions`）**，未声明的负载电流/EN/降额电容严格留 `null` 拒猜，可秒级拦截 `U7 5.80V`、`Q2 24V` 等越限位号。
2. **跨厂商原厂 PDF 零配置自动抽取 + 防幻觉原句回查门控（`datasheet_evidence.py` + `pdf_grounding.py`）**：
   - 不绑定单一厂商或单一芯片，已实现 **6 份真实 LDO PDF（TI `TPS7A20`/`TLV755P`/`TPS7A02`、Diodes `AP2112`、Richtek `RT9193`、南京微盟 `ME6211` V14）+ 3 份真实 MOSFET PDF（Alpha & Omega `AO3400A`、Vishay `Si2302CDS`、Diodes `DMG2302U`）** 零配置离线自动抽取，全部绑定文档版本、章节、1-based 页码与原句；
   - 提供通用中英文 PDF 检索（`search_pdf_evidence`）、**确定性防幻觉原句门控（`verify_grounded_spec_sheet`）**与**同名异厂溯源预检**（拦截如用 AOS 手册给华朔 `C700953` 签核），未通过核验一律剔除并转人工复核。
3. **多品类确定性三态签核引擎 + 结温热裕量防烧片（`signoff_engine.py` + `multi_category_signoff.py`）**：
   - 覆盖 **固定输出 LDO（9 项电气 + 第 10 项结温热裕量 `thermal_tj`：`Tj_est = Ta + (VIN_max - VOUT)·IOUT·RθJA ≤ TJ_max`，实测可抓出电压电流全过但高温下 `Tj = 186.7°C > 125°C` 的热失控！）**、**功率 MOSFET（7 项约束）** 与 **通用 IC 推荐边界核验**；
   - MOSFET 满载导通取不超过最低驱动栅压的最近 `RDS(on)_max` 保证档。缺少该档或手册未明确标注脚号与功能时进入人工复核，已证实的脚序冲突直接拒绝。通用 IC 的电气约束为空时也须人工复核。
   - 使用高精度 `Decimal` 计算全部裕量，固定输出 `PASS` / `REJECT` / `MANUAL_REVIEW`，并为非同焊盘/脚位冲突/越限位号自动生成**人工改版指引**。
4. **整目录事务级工作副本 ECO、用户确认闸门与四项硬断言（`eco_transaction.py` + `cli_bridge.py`）**：
   - 永不原地改用户原始 `.eprj3` 目录；写盘前强制要求用户显式确认（CLI 交互确认 / `--yes`，Agent 须 `user_confirmed=true`，Web UI 须严格布尔 `confirmed=true`）；
   - 多 PCB 工程须用 `--board` 唯一匹配板名、标题或 UUID。预检、替换和重开都绑定同一 PCB UUID。ECO 前预检原理图与 PCB 脏差异及厂商溯源一致性；支持 **Tier 1 原生 `replace` + Tier 2 几何自适应引脚重连（含跨图元 `noConnect` 保留）与 PCB 坐标精准复位**；
   - 关闭会话落盘后对全部 `.esch2` 与 `.epcb2` 执行原生 `lceda-pro format validate`，并在**全新客户端会话真实重开**核验四项硬断言（目标 BOM 拆分与料号/立创编号核对、100% `pad→net`、非目标布局布线零旁改、SCH Error/Warn + PCB `totalCount`/`state`/`failedItems` + 飞线全 0），输出标准化 **ECO 变更单（Markdown + HTML）**。
5. **零额外依赖交互式 Web Workbench + 多厂商一键横向比选 + 标准 Skill + 多模型横评套件（`web_workbench.py` + `compare_engine.py` + `agent_runner.py` + `benchmark_models.py`）**：
   - 执行 `specguard ui --open-browser` 即可在本地启动零依赖浏览器控制台（交互式 PCB 画布透视、5 预设实时 `VIN/VDS/Ta` 滑块签核与 PDF `#page=N` 直跳、一键跨厂商候选矩阵比选 `/api/compare`、安全确认 ECO 沙箱、改前后板图并排对比画廊）；
   - 执行 `specguard compare` 可在数秒内将多厂商真实 PDF（**4 家厂商 5 款 LDO 候选、2 家厂商 2 款 MOSFET 候选**）对阵全板位号自动排序并输出单料通换 / 按位号拆 BOM 决策报告（[Case 1 四厂五款 LDO 横评](reports/showcase/multi_vendor_compare/case1_ldo_5vendors.md) · [Case 2 两厂 MOSFET 横评](reports/showcase/multi_vendor_compare/case2_mosfet_2vendors.md)）；
   - 开放标准 OpenAI Tool-Calling 接口兼容多家全球主流大模型厂商，提供 6 用例同版本自动化横评并留存完整原始日志。

---

## 核心实测案例矩阵（跨厂商 · 跨品类 · 真实活体 CLI ECO 验证）

### 案例 A：固定输出 LDO 同板双位号选择性替代（TI `TPS7A2033PDBVR` → `TLV75533PDBVR` / Diodes `AP2112K-3.3` / Richtek `RT9193-33GB`）

| 位号 / 场景 | 候选器件（厂商） | 核心判定依据与量化裕量 | 签核结论 | 活体 ECO 结果 |
| :--- | :--- | :--- | :---: | :--- |
| **U3 (`VIN≤5.25V`)** | `TLV75533PDBVR` (TI, `SBVS320D`) | 推荐输入裕量 `+0.25 V`。220 mA 下 `Pd=0.429 W`，反推最高允许环温 `25.85 °C` | **PASS（仅 9 项电气）** | 沙箱副本精准替换 `U3`，BOM 拆分为 `1+1`，布线指纹 `5ecc07febdf9` 零旁改，7/7 核验项（含 4 项重开硬断言） |
| **U7 (`VIN≤5.80V`)** | `TLV75533PDBVR` (TI, `SBVS320D`) | 虽 `< 6.0V` 绝对最大值，但违反推荐上限 `5.50 - 5.80 = -0.30 V` | **REJECT** | 拦截并保留 `U7` 原件 `TPS7A2033PDBVR`，原工程字节零改动 |
| **U7 (`VIN≤5.80V`)** | `AP2112K-3.3TRG1` (Diodes, `DS39724`) | 经 PDF 原句门控核验推荐上限 `6.00 - 5.80 = +0.20 V`，SOT-23-5 脚位一致 | **MANUAL_REVIEW** | 缺少 `candidate.cout_min_uf`、`candidate.tj_min`、`candidate.tj_max`，保留 U7 原件待补证复核 |
| **U7 (`VIN≤5.80V`)** | `RT9193-33GB` (Richtek, `DS9193-18`) | Pin 4 为 `BP`（噪声旁路）非 `NC` + 推荐上限 `5.50V` 越限 | **REJECT** | 双重拦截，自动输出 Pin 4 外围改版人工指引 |
| **U3（缺 EN/有效电容）** | `TLV75533PDBVR` (TI) | 拒绝静默猜测，显式报告 `condition.en_high_min_v`、`cout_effective_uf` 缺证 | **MANUAL_REVIEW** | 禁止改版，反问工程师补证 |

Case 1 未填 `ambient_temp_max_c`，位号卡顶部以黄色显示热风险。此时 `thermal_evaluated=false`、`signoff_scope=electrical_only_thermal_unverified`。使用 `--require-thermal-check` 会增加第十项 `thermal_tj` 并将 U3 转为 `MANUAL_REVIEW`。填入板级最高环温后，结温按该工况验算。[Case 1 最新比选](reports/showcase/multi_vendor_compare/case1_ldo_5vendors.md)

### 正式 0-DRC 工业级演示工程与归档报告（嘉立创EDA专业版 4.1.126 实测）

| 工程目录 | 器件 / 焊盘 | 原理图 / PCB 基线 | 活体 ECO 与复验归档 |
| :--- | :---: | :--- | :--- |
| [`cases/Case1_Industrial_DualLDO_Board`](cases/Case1_Industrial_DualLDO_Board) | 16 / 38 | SCH `0 error / 0 warning`，PCB `passed / 0 violation / 0 ratline`（63 走线、4 过孔、1 铺铜） | `U3` 换 `TLV75533PDBVR (C404027)` 且保留第 4 脚 NC、`U7` 保留 `TPS7A2033PDBVR (C2862740)`，重开全 0：[Markdown](reports/showcase/case1_dual_ldo_eco/eco_audit_report.md) · [HTML](reports/showcase/case1_dual_ldo_eco/eco_audit_report.html) |
| [`cases/Case2_Dual_MOSFET_LoadSwitch_Board`](cases/Case2_Dual_MOSFET_LoadSwitch_Board) | 12 / 28 | SCH `0 error / 0 warning`，PCB `passed / 0 violation / 0 ratline`（45 走线、2 过孔、1 铺铜） | 历史真机 ECO 归档，原板 AOS `C20917`。`Q1` (12V) 换 Vishay `Si2302CDS-T1-GE3 (C10488)`、`Q2` (24V) 保留 `C20917`，重开全 0：[Markdown](reports/showcase/case2_dual_mosfet_eco/eco_audit_report.md) · [HTML](reports/showcase/case2_dual_mosfet_eco/eco_audit_report.html) |
| [`cases/Case3_HeldOut_Domestic_LDO_Board`](cases/Case3_HeldOut_Domestic_LDO_Board) | 6 / 15 | SCH `0 error / 0 warning`，PCB `passed / 0 violation / 0 ratline`（24 走线、2 过孔） | 留出国产微盟 `ME6211C33M5G-N (C82942)` → `TLV75533PDBVR (C404027)` 。通用事务因 U1 `270°→180°` 安全回滚。预指定旋角专项复验确认 5 个旧接点均落在同编号新铜焊盘内，客户端重开全 0。 [ECO MD](reports/showcase/case3_heldout_domestic_ldo/eco_audit_report.md) · [ECO HTML](reports/showcase/case3_heldout_domestic_ldo/eco_audit_report.html) · [独立签核](reports/showcase/case3_heldout_domestic_ldo/case3_signoff_report.html) |
| 故障注入与全量验证汇总 | 81 焊盘全对齐 | 原生 PADS 网表 0 差异、逐文件 SHA-256 零改动 | [`final_verification.json`](reports/showcase/final_verification.json) · [`fault_injection_mid_sync_abort.json`](reports/showcase/fault_injection_mid_sync_abort.json) · [`DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md) |

### 真实嘉立创EDA 4.1.126 原生改前 / 改后板图实证（节选，全部 12 张 4800px 高清图见 [`docs/assets/`](docs/assets/visual_evidence.json)）

| 改前原理图（Case 1 双轨 LDO） | 改后原理图（仅替换 U3 + 保留 U3.4 NC，U7 原封不动） |
| :---: | :---: |
| ![Case 1 改前原理图](docs/assets/case1_sch_before.png) | ![Case 1 改后原理图](docs/assets/case1_sch_after_eco.png) |

| 历史真机 ECO 改前 PCB（Case 2） | 当时的改后 PCB（仅替换 Q1 为 Vishay，Q2 保留 AOS，零旁改） |
| :---: | :---: |
| ![Case 2 改前 PCB](docs/assets/case2_pcb_before.png) | ![Case 2 改后 PCB](docs/assets/case2_pcb_after_eco.png) |

### 案例 B · 当前 v1.0.0 双路 MOSFET 签核

| 位号 | 板卡工况 | 候选器件 | 按手册复算 | 当前结论 | 板级动作 |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **Q1** | `12 V / 1.2 A`，驱动下限 `3.3 V` | Diodes `DMG2302U` | `120 mΩ @ 2.5 V`，`0.8 − 1.2² × 0.120 = +0.6272 W` | **MANUAL_REVIEW** | 保留原件。原件与候选手册均缺编号脚序 |
| **Q1** | 同上 | Vishay `Si2302CDS-T1-GE3` | `75 mΩ @ 2.5 V`，`0.71 − 1.2² × 0.075 = +0.602 W` | **MANUAL_REVIEW** | 保留原件。Vishay 第 1 页有编号，待补原件脚序 |
| **Q2** | `24 V / 1.2 A`，驱动下限 `3.3 V` | 两款候选 | VDS `20 − 24 = −4.00 V` | **REJECT** | 保留 `AO3400A` |

两款的导通电阻来自各手册第 2 页，满载功耗分别为 `0.1728 W` 和 `0.108 W`。`PD_max` 对应手册的 25 °C 测试板条件。DMG 在已核功率裕量上居首，Vishay 待补的脚序证据较少。原件 AO3400A 的 25 °C 保证档为 `48 / 32 / 26.5 mΩ`（`2.5 / 4.5 / 10 V`），10 V 档另有 `TJ=125 °C` 时 `38 mΩ` 的附行。历史 `bbaa115` 模型判分时 Vishay 使用 `57 mΩ @ 4.5 V`，记录为 `0.0821 W / +0.6279 W`。旧版两厂比选中，Diodes 的 `90 mΩ @ 4.5 V` 对应 `0.1296 W / +0.6704 W`。[AO3400A 原件手册](datasheets/ao3400a.pdf) · [Vishay 手册](datasheets/si2302cds.pdf) · [Diodes 手册](datasheets/dmg2302u.pdf) · [当前完整比选](reports/showcase/multi_vendor_compare/case2_mosfet_2vendors.md)

### 案例 C：全球多厂商大模型同例实测横评（6 道标准用例，完整报告见 [`benchmark_matrix.md`](reports/benchmark_live/benchmark_matrix.md)）

10 款记录于 `bbaa115`，智谱 `glm-5.4` 记录于 `46e0304`。两提交的 `src/`、`skills/`、`datasheets/`、`cases/` 零差异。全部模型使用同一套 6 道用例（LDO PASS / 6.0V 绝对最大值陷阱拦截 / 双位号拆 BOM / 缺证拒猜 / 85°C 结温热失控 / 双路 MOSFET）上真实调用 `SpecGuardToolSession` 抽取原厂 PDF 并由 [`scripts/grade_live_benchmark.py`](scripts/grade_live_benchmark.py) 确定性核验（结论 + 必选工具链 + 原厂手册版本引证）：

| 厂商 (Vendor) | 模型 (Model) | 运行宿主 | 通过率 | 工具链 / 手册版本核验 | 端到端耗时 | 原始日志 |
| :--- | :--- | :--- | :---: | :---: | :---: | :--- |
| **DeepSeek** | `deepseek-v4.1-flash` | WorkBuddy ACP (local) | **6/6 (100%)** | 6/6 · 6/6 | `17.5 s` | [`JSON`](reports/benchmark_live/raw/DeepSeek__deepseek-v4.1-flash.json) |
| **Zhipu（智谱）** | `glm-5.4` | WorkBuddy ACP (local) | **6/6 (100%)** | 6/6 · 6/6 | `18.0 s` | [`JSON`](reports/benchmark_live/raw/Zhipu__glm-5.4.json) |
| **MiniMax** | `minimax-m4` | WorkBuddy ACP (local) | **6/6 (100%)** | 6/6 · 6/6 | `20.7 s` | [`JSON`](reports/benchmark_live/raw/MiniMax__minimax-m4.json) |
| **Tencent（腾讯混元）** | `hy4std` | WorkBuddy ACP (local) | **6/6 (100%)** | 6/6 · 6/6 | `21.4 s` | [`JSON`](reports/benchmark_live/raw/Tencent__hy4std.json) |
| **Anthropic** | `claude-sonnet-5-5` | Antigravity | **6/6 (100%)** | 6/6 · 6/6 | `73.5 s` | [`JSON`](reports/benchmark_live/raw/Anthropic__claude-sonnet-5-5.json) |
| **Anthropic** | `claude-opus-5-5` | Antigravity | **6/6 (100%)** | 6/6 · 6/6 | `127.0 s` | [`JSON`](reports/benchmark_live/raw/Anthropic__claude-opus-5-5.json) |
| **Google** | `gemini-4-neon` | Antigravity | **6/6 (100%)** | 6/6 · 6/6 | `162.0 s` | [`JSON`](reports/benchmark_live/raw/Google__gemini-4-neon.json) |
| **OpenAI** | `gpt-6.2-astra` | Codex · orange | **6/6 (100%)** | 6/6 · 6/6 | `163.9 s` | [`JSON`](reports/benchmark_live/raw/OpenAI__gpt-6.2-astra.json) |
| **OpenAI** | `gpt-6.2-sol` | Codex · orange | **6/6 (100%)** | 6/6 · 6/6 | `207.7 s` | [`JSON`](reports/benchmark_live/raw/OpenAI__gpt-6.2-sol.json) |
| **Moonshot（月之暗面 Kimi）** | `kimi-k3.1-pro` | WorkBuddy ACP (local) | **6/6 (100%)** | 6/6 · 6/6 | `227.0 s` | [`JSON`](reports/benchmark_live/raw/Moonshot__kimi-k3.1-pro.json) |
| **Google** | `gemini-4-carbon` | Antigravity | **6/6 (100%)** | 6/6 · 6/6 | `265.0 s` | [`JSON`](reports/benchmark_live/raw/Google__gemini-4-carbon.json) |

#### A/B 消融对照实测：裸模型闭卷（无工具） vs 挂载 SpecGuard-EDA（完整报告见 [`ablation_matrix.md`](reports/benchmark_live/ablation_matrix.md)）

| 厂商 / 模型 | 裸模型版本号溯源 | 裸模型 `RθJA` 估值误差（真值 `231.1 °C/W`） | 裸模型 MOSFET `Pd` 裕量误差（历史 4.5 V 判分基线 `+0.6279 W`） | **可审计签核率（裸模型 → SpecGuard）** |
| :--- | :---: | :---: | :---: | :---: |
| **Anthropic** · `claude-sonnet-5-5` | `0/6` | `190 °C/W` (`-17.8%`, `Tj` 偏低 `18.1°C`) | `1.15 W` (`+83.2%`) | **`0/6 (0%) → 6/6 (100%)`** |
| **OpenAI** · `gpt-6.2-sol` | `0/6` | `200 °C/W` (`-13.5%`, `Tj` 偏低 `13.7°C`) | `0.692 W` (`+10.2%`) | **`0/6 (0%) → 6/6 (100%)`** |
| **Google** · `gemini-4-carbon` | `0/6` | `230 °C/W` (`-0.5%`, 记忆猜测) | `0.59 W` (`-6.0%`) | **`0/6 (0%) → 6/6 (100%)`** |

> 11 款模型横评 66 条。消融限于其中 3 款配对模型，闭卷组与工具组各 18 条，可审计签核分别为 0/18 和 18/18。闭卷组 Q1 功耗裕量最高估值（1.15 W）约为最低估值（0.59 W）的 1.95 倍。

---

## 快速上手（本地复现指南）

### 1. 环境准备
- Python `>= 3.11`（推荐 `uv`）
- 离线解析、PDF 抽取、签核与单元测试**无需打开嘉立创EDA桌面客户端**；
- 仅执行真实写盘 ECO 时需安装并打开 **嘉立创EDA专业版（`lceda-pro` ≥ 4.1.x）**。

```powershell
# 克隆仓库并安装依赖
git clone https://github.com/downsslowly/SpecGuard-EDA.git
cd SpecGuard-EDA
uv venv .venv --python 3.11
uv pip install --python .\.venv\Scripts\python.exe -e ".[dev]"
```

### 2. 运行全部自动化单元测试与一键离线提交验收（无需 API Key / 无需编辑器）

离线验收解析三套工程和九份原厂 PDF，核对三板已归档的客户端重开结果、Case 3 双态、故障注入前后哈希及 12 张原生图的预期文件名、PNG 头宽度（4800px）和 SHA-256，并从原始日志复算横评与配对消融摘要，检查赛事标签、Skill 与 Git 提交数。
```powershell
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe scripts/verify_submission.py
```

### 3. 一键复现典型命令
```powershell
# 1) 启动零依赖本地交互式 Web Workbench 工作台（推荐评委一键体验）
.\.venv\Scripts\specguard.exe ui --open-browser

# 2) 环境与 CLI 自检
.\.venv\Scripts\specguard.exe doctor

# 3) 解析真实 .eprj3 整目录工程并定位目标位号拓扑
.\.venv\Scripts\specguard.exe inspect cases/Case1_Industrial_DualLDO_Board --refdes U3

# 4) 从真实原厂 PDF 抽取带文档版本、热阻与页码引用的规格表（支持 6 家原厂 9 份 PDF）
.\.venv\Scripts\specguard.exe extract-pdf datasheets/tlv755p.pdf TLV75533PDBVR
.\.venv\Scripts\python.exe -m specguard_eda.cli extract-pdf datasheets/si2302cds.pdf Si2302CDS-T1-GE3

# 5) 执行同板双位号（U3 PASS / U7 REJECT）确定性签核并导出 Markdown + HTML 报告
.\.venv\Scripts\specguard.exe signoff `
  --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR `
  --cand-pdf datasheets/tlv755p.pdf --cand-part TLV75533PDBVR `
  --conditions cases/conditions/case3_dual_u3_u7.json `
  --out-md reports/demo_signoff.md `
  --out-html reports/demo_signoff.html

# 6) 多厂商候选器件一键横向比选（5 份真实 LDO PDF 自动对阵 U3/U7 并输出 BOM 拆分策略）
.\.venv\Scripts\specguard.exe compare `
  --category ldo `
  --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR `
  --conditions cases/conditions/case3_dual_u3_u7.json `
  --project cases/Case1_Industrial_DualLDO_Board `
  --datasheets-dir datasheets

# 7) 多模型评测流水线离线自检（零费用验证 6 用例工具调用与打分闭环）
.\.venv\Scripts\specguard.exe benchmark `
  --datasheets-dir datasheets `
  --out-dir reports/benchmark_selftest `
  --offline-selftest

# 8) 使用真实多家模型厂商 API 执行同版本同用例兼容性横评
# 复制 providers.example.json 为 providers.json 并设置对应 API Key 环境变量
.\.venv\Scripts\specguard.exe benchmark `
  --datasheets-dir datasheets `
  --providers providers.json `
  --out-dir reports/tmp/benchmark_live
```

---

## 目录结构

```text
SpecGuard-EDA/
├── .github/workflows/ci.yml       # Ubuntu + Windows 双平台自动化 CI（pytest + verify_submission）
├── datasheets/                    # 6 家原厂 9 份真实 PDF（TI/Diodes/Richtek/AOS/Vishay/南京微盟）
├── cases/                         # 3 套 0-DRC 工业级 .eprj3 演示板与标准测试工况 JSON
│   ├── Case1_Industrial_DualLDO_Board/
│   ├── Case2_Dual_MOSFET_LoadSwitch_Board/
│   ├── Case3_HeldOut_Domestic_LDO_Board/
│   └── conditions/                # 标准工况 JSON（含双 LDO / 双 MOSFET / 国产留出 / 85°C 热失控）
├── docs/
│   ├── PROPOSAL_V3.md             # 过审立项方案文档
│   ├── DEMO_SCRIPT.md             # 3 分钟高清演示分镜与口播脚本
│   ├── SUBMISSION_POST.md         # 立创开源广场参赛发布贴全文（可直接复制发布）
│   └── assets/                    # 12 张 4800px 真实嘉立创EDA改前后原生板图与清单
├── reports/showcase/              # 3 套板活体 ECO 报告、多厂商横评报告、留出复测与故障注入归档
├── scripts/                       # 演示板构建、原生板图导出与一键离线验收脚本（verify_submission.py）
├── skills/
│   └── specguard-eda/SKILL.md     # 符合开放规范的 Agent Skill 定义
├── src/specguard_eda/
│   ├── models.py                  # 共享 Pydantic 数据契约
│   ├── eprj3_parser.py            # .eprj3 整目录解析、拓扑定位与改前/改后 Diff 审计
│   ├── datasheet_evidence.py      # 6 份真实 LDO PDF 零配置离线抽取器（含 RθJA 与页码引用）
│   ├── pdf_grounding.py           # 通用中英文 PDF 检索、防幻觉原句门控与 3 份 MOSFET 抽取
│   ├── signoff_engine.py          # 固定输出 LDO 10 项确定性三态签核引擎（含 thermal_tj）
│   ├── multi_category_signoff.py  # 功率 MOSFET（7 项）与通用 IC 签核引擎 + 人工改版指引
│   ├── compare_engine.py          # 多厂商候选一键横向比选、透明排序与 BOM 策略决策引擎
│   ├── cli_bridge.py              # 嘉立创EDA专业版 lceda-pro CLI 安全封装（Tier-1/Tier-2）
│   ├── eco_transaction.py         # 整目录工作副本事务 ECO、溯源预检与重开四项硬断言
│   ├── reporting.py               # ECO 变更单与签核报告（Markdown + 独立离线 HTML）
│   ├── web_workbench.py           # 零额外依赖交互式本地 Web Workbench（5 预设 + Ta 滑块 + 比选矩阵）
│   ├── agent_runner.py            # OpenAI 兼容多模型工具调用 Agent 执行器（LDO + MOSFET + 比选）
│   ├── benchmark_models.py        # 跨厂商多模型 6 用例同版本横评套件（含 85°C 热失控与 MOSFET）
│   └── cli.py                     # specguard 命令行统一入口（12 个子命令）
├── tests/                         # 229 项全链路自动化测试（解析、工况草案、PDF、签核、比选、ECO、Web UI、验收）
├── providers.example.json         # 全球主流模型厂商 OpenAI-Compat 配置模板
├── ACCEPTANCE.md                  # G1~G5 立项目标逐项验收核对表
└── pyproject.toml
```

---

## 验收与开源协议

- 详细逐项验收核对见 [`ACCEPTANCE.md`](ACCEPTANCE.md)。
- 遵循 **MIT License** 开源发布。
- 欢迎在立创开源硬件平台与 GitHub 交流反馈，话题标签：`#嘉立创EDA AI生态热身赛`。
