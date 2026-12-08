# SpecGuard-EDA：板级替代料适配审查与事务级 ECO 复验 Agent

> `#嘉立创EDA AI生态热身赛` ｜ 嘉立创EDA《AI驱动硬件开发工具生态热身赛》AI Agent 赛道自选参赛作品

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
    C["原厂 PDF 手册\n(TI / 通用 LDO)"] --> D["跨手册条款与页码抽取\ndatasheet_evidence.py"]
    E["逐位号板卡工况\n(无猜测/缺证显式标明)"] --> F["确定性三态签核引擎\nsignoff_engine.py"]
    B --> F
    D --> F
    F -->|"REJECT / MANUAL_REVIEW"| G["安全拦截 · 原工程字节零改动\n输出缺证清单与越限公式"]
    F -->|"仅对 PASS 位号"| H["整目录隔离沙箱 ECO\neco_transaction.py + cli_bridge.py"]
    H --> I["format validate + 重开四项硬断言\nBOM / pad→net / 零旁改 / DRC"]
    I --> J["Markdown + HTML 审计报告"]
```

1. **`.eprj3` 整目录解析器（`eprj3_parser.py`）**：严格遵循 EasyEDA V3 日志最终一致性语义（按 `ticket` 取最新、处理删除墓碑与 `DELETE_DOC`），**彻底隔离内嵌 `DEVICE`/`SYMBOL`/`FOOTPRINT` 库定义与 `SCH_PAGE`/`PCB` 板上真实实例**，提取完整 BOM、原理图网络与 `.epcb2` 权威 `PAD_NET` 映射及物理布线指纹。
2. **原厂 PDF 证据抽取器（`datasheet_evidence.py`）**：基于 PyMuPDF 直接解析真实原厂 PDF（无需联网、不依赖模型记忆），绑定完整订货料号、文档修订版（如 `SBVS338H`、`SBVS320D`）、章节与 1-based PDF 页码，严格区分 `Absolute Maximum Ratings`、`Recommended Operating Conditions` 与 `Electrical Characteristics`，并识别特定封装/输出档位压差与典型值/保证值差异。
3. **确定性三态签核引擎（`signoff_engine.py`）**：使用高精度 `Decimal` 计算全部裕量，固定输出 `PASS` / `REJECT` / `MANUAL_REVIEW` 三态结论。`REJECT` 优先于缺证；缺失手册条款或缺失板卡工况一律进入 `MANUAL_REVIEW` 并精确报告 `missing_evidence`，杜绝大模型静默假设或把绝对最大值当推荐工作上限。
4. **整目录事务级工作副本 ECO 与四项硬断言（`eco_transaction.py` + `cli_bridge.py`）**：
   - 永不原地改用户原始 `.eprj3` 目录；
   - ECO 前预检原理图与 PCB 是否存在未同步“脏差异”，默认拦截以防 `importChanges` 误带无关改动；
   - 仅对 `PASS` 位号调用 `lceda-pro` CLI 执行选择性替换；
   - 关闭会话落盘后执行原生 `lceda-pro format validate` 并重新解析快照，验证四项硬断言：**目标 BOM 更新与拆分**、**100% `pad→net` 保持**、**非目标布局布线零旁改**、**DRC 零回归**。
5. **标准 Skill 与多模型兼容横评套件（`agent_runner.py` + `benchmark_models.py` + `skills/specguard-eda/SKILL.md`）**：支持 DeepSeek、通义千问 Qwen、智谱 GLM、Kimi、豆包、OpenAI、Gemini、MiniMax 等所有 OpenAI Tool-Calling 兼容厂商，提供同版本同用例自动化横评并留存完整原始轨迹日志。

---

## 核心实测案例（真实 TI 原厂手册）

以 **TI `TPS7A2033PDBVR`（SBVS338H，SOT-23-5 DBV）→ `TLV75533PDBVR`（SBVS320D，SOT-23-5 DBV）** 同封装固定 3.3 V LDO 替代为例：

| 位号 | 工况最高输入 `VIN_max` | 候选推荐上限（§5.3 P.4） | 候选绝对最大值（§5.1 P.4） | 定量裕量 | 签核结论 | ECO 动作 |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **U3** | `5.25 V` | `5.50 V` | `6.00 V` | `5.50 - 5.25 = +0.25 V` | **PASS** | 仅在沙箱副本中替换 `U3` 并拆分 BOM |
| **U7** | `5.80 V` | `5.50 V` | `6.00 V` | `5.50 - 5.80 = -0.30 V` | **REJECT** | 拦截！虽 `< 6.0 V` 绝对最大值但违反推荐上限，保留原件 |
| **U3（缺 EN/有效电容）** | `5.25 V` | `5.50 V` | `6.00 V` | 待补证 | **MANUAL_REVIEW** | 拒绝盲猜与盲改，列出缺证项并反问工程师 |

---

## 快速上手（本地复现指南）

### 1. 环境准备
- Python `>= 3.11`（推荐 `uv`）
- 离线解析、PDF 抽取、签核与单元测试**无需打开嘉立创EDA桌面客户端**；
- 仅执行真实写盘 ECO 时需安装并打开 **嘉立创EDA专业版（`lceda-pro` ≥ 4.1.x）**。

```powershell
# 克隆仓库并安装依赖
cd SpecGuard-EDA
uv venv .venv --python 3.11
uv pip install --python .\.venv\Scripts\python.exe -e ".[dev]"
```

### 2. 运行全部自动化单元测试（无需 API Key / 无需编辑器）
```powershell
.\.venv\Scripts\pytest.exe -v
```

### 3. 一键复现典型命令
```powershell
# 1) 环境与 CLI 自检
.\.venv\Scripts\specguard.exe doctor

# 2) 解析真实 .eprj3 整目录工程并定位目标位号拓扑
.\.venv\Scripts\specguard.exe inspect <path-to-eprj3-project> --refdes U1

# 3) 从真实原厂 PDF 抽取带文档版本与页码引用的规格表
.\.venv\Scripts\specguard.exe extract-pdf datasheets/tlv755p.pdf TLV75533PDBVR

# 4) 执行同板双位号（U3 PASS / U7 REJECT）确定性签核并导出 Markdown + HTML 报告
.\.venv\Scripts\specguard.exe signoff `
  --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR `
  --cand-pdf datasheets/tlv755p.pdf --cand-part TLV75533PDBVR `
  --conditions cases/conditions/case3_dual_u3_u7.json `
  --out-md reports/demo_signoff.md `
  --out-html reports/demo_signoff.html

# 5) 多模型评测流水线离线自检（零费用验证工具调用与打分闭环）
.\.venv\Scripts\specguard.exe benchmark `
  --datasheets-dir datasheets `
  --out-dir reports/benchmark_selftest `
  --offline-selftest

# 6) 使用真实多家模型厂商 API 执行同版本同用例兼容性横评
# 复制 providers.example.json 为 providers.json 并设置对应 API Key 环境变量
.\.venv\Scripts\specguard.exe benchmark `
  --datasheets-dir datasheets `
  --providers providers.json `
  --out-dir reports/benchmark_live
```

---

## 目录结构

```text
SpecGuard-EDA/
├── datasheets/                    # 真实 TI 原厂 PDF 手册（tps7a20.pdf, tlv755p.pdf）
├── cases/                         # 标准测试工况与可复现 .eprj3 工程样例
│   └── conditions/                # Case 1~4 标准工况 JSON
├── docs/
│   └── PROPOSAL_V3.md             # 过审立项方案文档
├── skills/
│   └── specguard-eda/SKILL.md     # 符合开放规范的 Agent Skill 定义
├── src/specguard_eda/
│   ├── models.py                  # 共享 Pydantic 数据契约
│   ├── eprj3_parser.py            # .eprj3 整目录解析、拓扑定位与改前/改后 Diff 审计
│   ├── datasheet_evidence.py      # 原厂 PDF 跨表证据抽取器（带版本号与页码引用）
│   ├── signoff_engine.py          # 确定性三态签核引擎（PASS / REJECT / MANUAL_REVIEW）
│   ├── cli_bridge.py              # 嘉立创EDA专业版 lceda-pro CLI 安全封装
│   ├── eco_transaction.py         # 整目录工作副本事务 ECO 与重开四项硬断言
│   ├── reporting.py               # Markdown + 独立离线 HTML 审计报告渲染
│   ├── agent_runner.py            # OpenAI 兼容多模型工具调用 Agent 执行器
│   ├── benchmark_models.py        # 跨厂商多模型同用例横评套件
│   └── cli.py                     # specguard 命令行统一入口
├── tests/                         # 全链路自动化测试（解析、PDF抽取、签核、ECO、Agent/CLI）
├── providers.example.json         # 全球主流模型厂商 OpenAI-Compat 配置模板
├── ACCEPTANCE.md                  # G1~G5 立项目标逐项验收核对表
└── pyproject.toml
```

---

## 验收与开源协议

- 详细逐项验收核对见 [`ACCEPTANCE.md`](ACCEPTANCE.md)。
- 遵循 **MIT License** 开源发布。
- 欢迎在立创开源硬件平台与 GitHub 交流反馈，话题标签：`#嘉立创EDA AI生态热身赛`。
