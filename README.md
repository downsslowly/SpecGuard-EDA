# SpecGuard-EDA：嘉立创EDA专业版的「AI 换料把关员 + 自动改板代驾」

[![SpecGuard-EDA CI](https://github.com/downsslowly/SpecGuard-EDA/actions/workflows/ci.yml/badge.svg)](https://github.com/downsslowly/SpecGuard-EDA/actions/workflows/ci.yml)

> `#嘉立创EDA AI生态热身赛` ｜ 嘉立创EDA《AI驱动硬件开发工具生态热身赛》AI Agent 赛道参赛作品 ｜ [公开仓库](https://github.com/downsslowly/SpecGuard-EDA) ｜ [正式发布 `v1.1.0`](https://github.com/downsslowly/SpecGuard-EDA/releases/tag/v1.1.0)（[历史基线 `v1.0.0`](https://github.com/downsslowly/SpecGuard-EDA/releases/tag/v1.0.0)）｜ 🎬 **[1080p 中文配音竞赛演示视频 v1.1（3分09秒）](https://github.com/downsslowly/SpecGuard-EDA/releases/download/v1.1.0/SpecGuard-EDA_Demo_v1.1_1080p.mp4)**

---

## 30 秒看懂：它到底解决什么痛点？

画好电路板正准备量产，突然遇到 **“芯片缺货 / 停产 / 需要换便宜替代料”**，你敢直接按封装一样换上去吗？

来看一个每个硬件工程师都遇过的**真实换料风险场景**：
一块工业电源板上用了**两颗一模一样的 3.3V 稳压芯片（位号 `U3` 和 `U7`）**，在采购表（BOM）里合写成同一行 `× 2`。同事找来一颗封装完全相同、更便宜的替代芯片（TI `TLV75533PDBVR`），看到手册绝对最大额定值表标称 **“最大电压 6.0V”**，拍胸脯说：“封装一样、6V 耐压，两颗一起全换了吧！”

**如果直接全换，`U7` 将超出推荐工作上限长期运行，失去原厂规格与可靠性保证。SpecGuard-EDA 会直接读你的嘉立创工程和原厂 PDF，瞬间拦住三个隐形坑（并同步核查原设计基线风险）：**

| 隐形坑 | 普通人工 / 直接问 AI 容易怎么踩坑 | SpecGuard-EDA 怎么替你把关 |
| :--- | :--- | :--- |
| **1. 同料不同命** | 看到 BOM 里合并成一行，把 `U3`、`U7` 一刀切全换了 | 直接解析你的 `.eprj3` 图纸：发现 **`U3` 接 5.25V 轨，`U7` 接 5.80V 轨**，按位号分开算账 |
| **2. 错把极限红线当推荐工作上限** | 看到 `Absolute Maximum Ratings` 里的 `6.0V` 就放行 `5.80V` | 翻开原厂 PDF 第 4 页指出：**`5.5V` 才是长期推荐上限**！判定 **🟢 `U3` 可换（`+0.25V`）**、**🔴 `U7` 拒绝替换（`-0.30V`）**，自动把采购表拆成 `1 + 1`，并额外提示按 JEDEC 参考板 `RθJA` 估算 `U7` 原件亦存在基线热风险（25°C 估算结温 `127.91°C`），提醒复核实板散热 |
| **3. 常温下的结温裕量与联合可行域** | 只看电压、电流会漏掉热风险 | Case 1 U3 默认工况为 `5.25 V → 3.3 V / 220 mA`，`Pd = 0.429 W`。以 DBV 封装参考板 `RθJA = 231.1 °C/W` 估算，环温 `25°C` 时结温为 `124.1°C`，环温 `85°C` 时为 `184.1°C`，超出 `125°C` 推荐上限 `59.1°C`。最高允许环温向下取整到 `25.85°C`；`specguard envelope` 同步检验联合可行域并反推所需最低热阻封装（85°C 须 `RθJA ≤ 93.24 °C/W`）。未填环温时显示 **`PASS · 仅电气`**。 |

**审查通过后，它还当你的「自动改板代驾」**：绝不碰你的原工程文件，而是先复制整套副本，调用**嘉立创EDA专业版**只把绿灯芯片换掉、接好连线并保留空脚标记，再**关掉重开做全套体检**——确认 0 报错、0 飞线、其他走线一根没碰歪，才交出一份能直接归档的《换料体检与改板报告》。

---

## 怎么用？4 步傻瓜流程（一条命令即刻体验）

从仓库根目录运行 `specguard ui --project "D:\MyBoard" --open-browser` 即可审查自己的工程，并在 **5 大交互面板**（工程拓扑画布与有源/无源雷达、交互签核含 LDO/MOSFET/通用 IC、ECO 沙箱、`#frontier` 前沿联合求解工作台、归档报告与视觉证据）中一站式完成审查与改板。`--project` 可以重复，每个目录应含一个 `.eprj3` 索引。多 PCB 工程在工作台填写板名或 UUID。省略 `--project` 可体验内置工程。

1. **定位跨轨高危器件（有源/无源自动降噪）。** 工程拓扑顶部的全板风险雷达会按网名解析电压（支持 `+3.3V`/`VCC3V3`/`P5V0`/`VIN_5V25_A` 等），自动把电阻/电容/排针归入折叠区，**主表只突出显示跨轨高危的有源器件组**（如 Case 1 仅 1 行 `U3/U7`、Case 2 仅 1 行 `Q1/Q2`），点击即可带入交互签核。
2. **上传 PDF 与导入结构化规格。** 工作台接收不超过 12 MiB 的 PDF。非目录 LDO 分别核对系列、电压档和完整订货码。系列参考参数无法证明可订购性。峰值、典型电流和无法定位到封装或测试板列的热阻保留缺证。 在「通用 IC」可分别导入原件与候选 JSON、选择 PDF 回查原句，并修改约束自动重算。人工补证需填写核对人和至少 6 个字符的说明。后端核验通过后，浏览器按工程、板、品类、两份手册和料号保存补证，可导出给 CLI `--manual-evidence` 复用。
3. **多厂商比选（含离线参考报价快照）并导出立创配单 CSV。** 一键横评多厂商候选料，可选附带离线参考单价/库存快照或自传 JSON/CSV 报价表（**严格不覆盖电气安全排序**）。在 ECO 沙箱运行 Dry-Run 后，点击导出 UTF-8-SIG 立创配单 CSV（自动过滤 `Add into BOM = no` 器件、拦冲突 C 编号、标注未验证自定义料号与结温未核提示）。
4. **勾选确认 → 真机自动改板并复检**：只有等你亲手勾选确认，它才在副本里驱动嘉立创EDA专业版改图、同步 PCB、全新客户端重开验 0 报错 / 0 飞线，并在底层 ECO 引擎强校验 `board_uuid` 与 `project_fingerprint` 防止跨板复用。

---

## 眼见为实：嘉立创EDA专业版 v4.1.126 改前 / 改后原生编辑器导出对比

全部 12 张 4800px 改前后原生编辑器导出图与 SHA-256 校验清单均收录于 [`docs/assets/visual_evidence.json`](docs/assets/visual_evidence.json)（客户端重开四项硬断言全 0 核验；不替代实体 PCB 通电温升实测）。

| 改前原理图（Case 1 双轨 LDO · U3/U7 同料 C2862740） | 改后原理图（仅把 U3 换为 C404027 并保留 U3.4 空脚，U7 纹丝不动） |
| :---: | :---: |
| ![Case 1 改前原理图](docs/assets/case1_sch_before.png) | ![Case 1 改后原理图](docs/assets/case1_sch_after_eco.png) |

| 历史真机 ECO 改前 PCB（Case 2 双路功率 MOSFET） | 当时的改后 PCB（仅把 Q1 换为威世 C10488，Q2 保留万代原厂，走线零旁改） |
| :---: | :---: |
| ![Case 2 改前 PCB](docs/assets/case2_pcb_before.png) | ![Case 2 改后 PCB](docs/assets/case2_pcb_after_eco.png) |

### v1.1.0 新增实拍：联合多物料真机 ECO（`U3 + C2`）与 Web `#frontier` 前沿联合求解

针对“主芯片本征全过、仅外围输出电容偏压降额不足”的典型量产难题，我们在真实嘉立创EDA专业版 `v4.1.126.e878aa07` 上完成了 **`U3 (TLV75533PDBVR / C404027)` + `C2 (CL10A105KB8NNNC / C15849, 1uF/50V 0603)` 同事务联合改板与全新重开验收**（SCH `0/0`、PCB `passed / 0 违规 / 0 飞线`、原工程逐字节零改动，`U7` 保持原件不动）。完整审计与立创配单 CSV 见 [`reports/showcase_joint_eco/`](reports/showcase_joint_eco/)（[Markdown](reports/showcase_joint_eco/eco_audit_report.md) · [HTML](reports/showcase_joint_eco/eco_audit_report.html) · [拆分 BOM CSV](reports/showcase_joint_eco/split_bom_lcsc.csv) · [4800px 校验清单](docs/assets_v2/joint_visual_evidence.json)）。

| 真机联合 ECO 改后原理图（`U3=TLV75533` + `C2=1uF` + NC 保留，`U7` 不动） | 真机联合 ECO 改后 4800px PCB（`U3+C2` 同步零违规零飞线） |
| :---: | :---: |
| ![Case 1 联合 ECO 改后原理图](docs/assets_v2/case1_joint_sch_after_eco.png) | ![Case 1 联合 ECO 改后 PCB](docs/assets_v2/case1_joint_pcb_after_eco.png) |

| Web `#frontier` · 电源支路外围阻容联动求解（`U3+C2` 二次签核 PASS） | Web `#frontier` · 缺料条件齐套优化（`50 → 100` 套，单板 IC 降本 `25%`） |
| :---: | :---: |
| ![Web Frontier 支路联动求解](docs/assets_v2/ui_frontier_branch_solve.png) | ![Web Frontier 缺料齐套优化](docs/assets_v2/ui_frontier_kitting.png) |

> 更多真实 1080p 工作台截屏（跨轨高危雷达、85°C 结温热失控拦截、4 厂 5 料比选、45.83% 确定性追问剪枝）均已收录于 [`docs/assets_v2/`](docs/assets_v2/)。

---

## 为什么不能直接把问题发给 ChatGPT / DeepSeek？

我们做了两组硬核实测：
1. **3 厂商 A/B 消融对照（直接闭卷问裸大模型 vs 挂载 SpecGuard-EDA）**：不接工具的裸大模型在 18 次作答里**原厂手册版本号命中 `0/18`（全靠猜）**、热阻低估达 `-17.8%`、MOSFET 功耗裕量最高估值（`1.15 W`）竟是最低估值（`0.59 W`）的 **1.95 倍**，更不可能操作嘉立创EDA改板；挂载 SpecGuard-EDA 后，可审计签核率从 **`0/18 (0%)` 跃升至 `18/18 (100%)`**！
2. **8 大全球厂商 × 11 款主流大模型同例实测**：无论你用 **DeepSeek、智谱 GLM、MiniMax、腾讯混元、Kimi、Claude、Gemini 还是 GPT**，装上 SpecGuard-EDA 工具链后全部达到 **6/6 (100%)**（共 66 条记录留存完整日志）。

| 厂商 / 模型（A/B 配对消融） | 裸模型版本号溯源 | 裸模型 `RθJA` 估算误差（真值 `231.1 °C/W`） | 裸模型 MOSFET `Pd` 裕量估算（历史 4.5 V 判分基线 `+0.6279 W`） | **可审计签核率（裸模型 → SpecGuard）** |
| :--- | :---: | :---: | :---: | :---: |
| **Anthropic** · `claude-sonnet-5-5` | `0/6` | `190 °C/W` (`-17.8%`, `Tj` 偏低 `18.1°C`) | `1.15 W` (`+83.2%`) | **`0/6 (0%) → 6/6 (100%)`** |
| **OpenAI** · `gpt-6.2-sol` | `0/6` | `200 °C/W` (`-13.5%`, `Tj` 偏低 `13.7°C`) | `0.692 W` (`+10.2%`) | **`0/6 (0%) → 6/6 (100%)`** |
| **Google** · `gemini-4-carbon` | `0/6` | `230 °C/W` (`-0.5%`, 记忆猜测) | `0.59 W` (`-6.0%`) | **`0/6 (0%) → 6/6 (100%)`** |

> 说明：11 款模型横评共 66 条（10 款记录于 `bbaa115`，智谱 `glm-5.4` 记录于 `46e0304`，两提交 `src/`、`skills/`、`datasheets/`、`cases/` 零差异）；A/B 消融限于其中 3 款配对模型，闭卷组与工具组各 18 条，可审计签核分别为 `0/18` 和 `18/18`。完整报告见 [`benchmark_matrix.md`](reports/benchmark_live/benchmark_matrix.md) 与 [`ablation_matrix.md`](reports/benchmark_live/ablation_matrix.md)。

---

## 60 秒本地复现与评委一键验收（无需 API Key、无需打开编辑器）

```powershell
# 1. 克隆并安装（Python >= 3.11）
git clone https://github.com/downsslowly/SpecGuard-EDA.git
cd SpecGuard-EDA
uv venv .venv --python 3.11
uv pip install --python .\.venv\Scripts\python.exe -e ".[dev]"

# 2. 启动中文交互式 Web 工作台（强烈推荐：直接看人话结论卡、拖 85°C 温度滑块、一键比选！）
.\.venv\Scripts\specguard.exe ui --open-browser

# 3. 跑全量自动化测试 + G1~G5 一键离线提交验收 + 4-Arm 10 用例离线复验
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe scripts/verify_submission.py
.\.venv\Scripts\python.exe scripts/run_4arm_eval.py
```

<details>
<summary>展开 CLI 与 MCP 使用指南（18 个子命令，20 项 Agent / MCP 工具）</summary>

### 从工程巡检到交付

| 要做的事 | CLI 或工具 | 核验内容 |
| --- | --- | --- |
| 找到高风险位号 | `scan`、`scan_board_risks` | 离线遍历全板 BOM，折叠无源件，找出同料不同供电轨的位号。 |
| 起草工况，减少追问 | `draft_operating_conditions` | 传入 `original_part` 和 `candidate_part` 后，按约束和字段依赖剪除无法改变结论的问题。Case 1 双位号从 24 问减至 13 问，剪枝率为 **`11/24 = 45.83%`**。脚序已确定冲突时，测量问题可全部剪除（`100%`）。 |
| 复核原设计与候选 | `envelope`、`analyze_operating_envelope` | 反推安全工作包络和联合可行域，单列原设计的基线风险。 |
| 判断能否联动换料 | `branch-solve`、`solve_power_branch_eco` | 分别读取原理图引脚和 PCB 焊盘网络，检查输入去耦、实装输出电容总量、同地网回流及 EN 分压。 |
| 计算缺料时能交付几套 | `kit-optimize`、`optimize_board_kitting` | 分开报告条件齐套上界和工程放行套数。支持单板多版本 BOM 与多板合单共享库存。 |
| 核对批次并导出 | `get_session_audit_state`、`export_signoff_deliverables` | 签核、确认、ECO 与交付包使用同一 `signoff_batch_id`，绑定完整手册参数和板级布局。重新签核后只关联本轮工单。 |

### 支路求解的四种结论

- **`DIRECT_PASS`** 单独替换主器件即可通过。
- **`JOINT_PASS_WITH_PERIPHERAL_ECO`** 主器件本征指标通过，仅外围电容或 EN 分压受阻。求解器在同封装、走线拓扑不变的条件下选料，二次签核通过后生成联合计划。
- **`INFEASIBLE`** 已确认越限、网络或身份矛盾，或给定约束下找不到可行的联动方案。
- **`MANUAL_REVIEW`** 证据不足，需要工程师补证。

内置 25 条对照 `jlcpcb.com/partdetail` 核验的阻容记录，含 9 款 MLCC 与 16 款 1% 贴片电阻。可用 `--peripheral-catalog` 覆盖求解目录。求解器禁止同料号自替换，检查 `CIN` 下限和 `COUT` 上限，并交叉核对料号、立创编号、封装与容值。

### 写盘和齐套的放行条件

1. **授权范围**　`mcp` 提供免额外 SDK 的 Stdio MCP Server，支持多轮审查和 `--allowed-dir` 目录白名单。默认 `allow_write_eco=False`，模型单独传入 `user_confirmed=true` 无法授权写盘。`dry_run=true` 仅复制隔离副本并生成预检计划。
2. **目标身份**　自动执行 ECO 要求可信的 MPN 与立创编号绑定。联合计划的 `required_peripheral_plan` 逐项列出位号、角色、目标 MPN 和立创编号，执行与拆分 BOM 导出共用这些约束。DNP（`Add into BOM = no`）位号不得替换。
3. **交付核验**　单料和多料事务先在暂存目录重开核验，按逐文件 SHA-256 清单原子提升，再复读最终副本。失败时清理半成品。换用不同库封装时，检查旧焊盘中心是否落在同编号、同网络的新焊盘铜区内，器件与焊盘旋角限于 `0°/90°/180°/270°`。
4. **齐套范围**　只统计指定评估位号，假设其余 BOM 物料齐套。候选须逐位号 `PASS` 且外围焊位无冲突。`REJECT` 和 `MANUAL_REVIEW` 均不计入可交付套数。采购计算考虑贴片损耗、MOQ、包装倍数与阶梯价断点。保留原件还要核对 LDO / MOSFET 板级身份及未解除的基线风险。

### 补证、报价和配单

| 用途 | 支持的入口 |
| --- | --- |
| 人工留痕补证 | Agent 工具 `apply_manual_attestations`。CLI 的 `signoff`、`mosfet-signoff`、`compare`、`eco`、`mosfet-eco`、`envelope`、`branch-solve`、`kit-optimize` 可复用 `--manual-evidence <json>`。 |
| 离线参考报价与库存 | `signoff`、`eco`、`mosfet-signoff`、`mosfet-eco`、`compare`、`kit-optimize` 支持 `--pricing`，可读 JSON 或 CSV。CSV 的 `price_breaks` 使用 JSON 编码。 |
| 单料替换的全板立创配单 CSV | `signoff`、`eco`、`mosfet-signoff`、`mosfet-eco` 或 Web ECO 沙箱的 `POST /api/export-bom-csv`。 |
| 联合升级的全板立创配单 CSV | Agent 依次调用 `solve_power_branch_eco` 和 `export_signoff_deliverables`，或使用 Python API `render_lcsc_bom_csv`。必备外围位号单独拆出。 |

### 四组对照如何复验

运行 `scripts/run_4arm_eval.py` 可复算[四组对照矩阵](reports/eval_4arm/4arm_eval_matrix.md)。共 10 个用例，含 6 个核心用例、3 个前沿用例和 1 个合成非目录版式防幻觉测试。各组覆盖范围见下表。

| 组别 | 输入与证据边界 |
| --- | --- |
| Arm A | 闭卷归档，按词边界核对真实手册修订号。 |
| Arm B | 3 家厂商各答 8 道匿名开卷题（`eval_case_01..08`），无跨题提示、无工具调用。指定字段匹配 **`20/24 = 83.33%`**，非保守舍入 0 次。缺少 `Ta` 或 `CIN` 时，不同模型的放行判断有分歧。正式复验要求[匿名原始归档](reports/eval_4arm/arm_b_blind_live/)，早期 `arm_b_live/` 仅作历史记录。本组未执行事务 ECO。 |
| Arm C | 纯确定性引擎离线复算。 |
| Arm D-Scripted | 在提供 20 项工具的会话中执行固定脚本，未调用 `execute_sandbox_eco`。另见 [8 家厂商 11 款模型自主调用记录](reports/benchmark_live/)和[三块板的真机 ECO 证据](reports/showcase/)。 |

### 可复制的命令示例

```powershell
# 作为标准 MCP Server 接入 Claude Code / Cursor / Codex / T3 Code（零额外依赖，默认只读+Dry-Run）
.\.venv\Scripts\specguard.exe mcp --allowed-dir .

# 启动多轮交互式 Agent 审查会话（支持 /state、/export 与终端带外 YES 确认写盘 ECO）
.\.venv\Scripts\specguard.exe agent --model deepseek-chat --base-url https://api.deepseek.com/v1 --interactive

# 确定性安全工作包络与边界敏感度反推（反推最高允许环温 Ta_max 与 25/45/65/85°C 降额极限）
.\.venv\Scripts\specguard.exe envelope `
  --category ldo `
  --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR `
  --cand-pdf datasheets/tlv755p.pdf --cand-part TLV75533PDBVR `
  --conditions cases/conditions/case3_dual_u3_u7.json `
  --project cases/Case1_Industrial_DualLDO_Board

# 电源支路联合约束求解与同封装外围阻容联动多物料 ECO 规划
.\.venv\Scripts\specguard.exe branch-solve `
  --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR `
  --cand-pdf datasheets/tlv755p.pdf --cand-part TLV75533PDBVR `
  --conditions cases/conditions/case3_dual_u3_u7.json `
  --project cases/Case1_Industrial_DualLDO_Board

# 缺料条件下的整板可交付数量（齐套率）与多版本 BOM 协同优化（例：原件 100 + 替代料 100 → 50 套挽救至 100 套）
.\.venv\Scripts\specguard.exe kit-optimize `
  --category ldo `
  --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR `
  --conditions cases/conditions/case3_dual_u3_u7.json `
  --project cases/Case1_Industrial_DualLDO_Board `
  --pricing cases/pricing/sample_lcsc_quotes.json `
  --stock-override TPS7A2033PDBVR=100 --stock-override TLV75533PDBVR=100 `
  --target-qty 100

# 环境与嘉立创EDA CLI 自检
.\.venv\Scripts\specguard.exe doctor

.\.venv\Scripts\specguard.exe scan "D:\MyBoard" --json

# 解析 .eprj3 整目录工程并生成零幻觉工况草案
.\.venv\Scripts\specguard.exe inspect cases/Case1_Industrial_DualLDO_Board --refdes U3 --draft-conditions

# 离线零配置抽取 6 家原厂真实 PDF（带版本、热阻与页码引文）
.\.venv\Scripts\specguard.exe extract-pdf datasheets/tlv755p.pdf TLV75533PDBVR
.\.venv\Scripts\python.exe -m specguard_eda.cli extract-pdf datasheets/si2302cds.pdf Si2302CDS-T1-GE3

# 同板双位号（U3 PASS / U7 REJECT）确定性签核并导出 Markdown + HTML 报告
.\.venv\Scripts\specguard.exe signoff `
  --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR `
  --cand-pdf datasheets/tlv755p.pdf --cand-part TLV75533PDBVR `
  --conditions cases/conditions/case3_dual_u3_u7.json `
  --project cases/Case1_Industrial_DualLDO_Board --out-bom-csv reports/case1-bom.csv `
  --out-md reports/demo_signoff.md `
  --out-html reports/demo_signoff.html

# 多厂商一键横向比选（4 家原厂 5 款真实 LDO 自动对阵 U3/U7 并输出 BOM 拆分策略）
.\.venv\Scripts\specguard.exe compare `
  --category ldo `
  --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR `
  --conditions cases/conditions/case3_dual_u3_u7.json `
  --project cases/Case1_Industrial_DualLDO_Board `
  --datasheets-dir datasheets

# 多模型评测流水线离线自检（零费用验证 6 用例工具调用与打分闭环）
.\.venv\Scripts\specguard.exe benchmark `
  --datasheets-dir datasheets `
  --out-dir reports/benchmark_selftest `
  --offline-selftest

# 使用多家真实大模型 API 跑同版本横评（复制 providers.example.json 为 providers.json）
.\.venv\Scripts\specguard.exe benchmark `
  --datasheets-dir datasheets `
  --providers providers.json `
  --out-dir reports/tmp/benchmark_live
```

</details>

---

## 硬核工程底盘（给专业硬件架构师与技术评委的完整证据链）

### 系统五层架构

```mermaid
flowchart LR
    A[".eprj3 整目录工程\n(.esch2 / .epcb2)"] --> B["工程解析与工况草案\neprj3_parser.py"]
    C["6 家原厂 9 份真实 PDF\n(LDO / MOSFET / 通用 IC)"] --> D["版本/页码/原句抽取与防幻觉门控\ndatasheet_evidence.py + pdf_grounding.py"]
    E["逐位号板卡工况\n(无猜测 / 缺证显式标明)"] --> F["确定性三态签核与多厂比选\nsignoff_engine.py + multi_category_signoff.py + compare_engine.py"]
    B --> F
    D --> F
    F -->|"REJECT / MANUAL_REVIEW"| G["安全拦截 · 原工程零改动\n输出越限公式 / 缺证清单 / 改版指引"]
    F -->|"仅对 PASS 位号"| H["整目录隔离沙箱 ECO\neco_transaction.py + cli_bridge.py"]
    H --> I["format validate + 真机重开四项硬断言\nBOM / pad→net / 零旁改 / DRC"]
    I --> J["人话决策卡 + Markdown / HTML 审计报告"]
```

### 核心安全防呆特性

通用 IC 提供两个独立预设。按 MPS 与 TI 引脚表转录的 `MP1584EN → TPS54331DR` 因脚序冲突被拒绝。虚构的 `DEMO-BUCK-3A → DEMO-BUCK-3A-ALT` 标记为 `synthetic_demo`，用 `capability_ge` 比较保证下限与板上要求。要求从 `2.5 A` 调至 `3.2 A` 时，`3000 mA` 的裕量由 `+0.5 A` 变为 `−0.2 A`，另有 `500 kHz = 0.5 MHz` 的定值示例。

Case 5 是单独的 200 mA 热核验工况，耗散功率为 0.390 W，85°C 环温下估算结温为 175.1°C，最高允许环温为 34.87°C。

用户规格通过 `generic-signoff --orig-json orig.json --cand-json cand.json --conditions conditions.json` 核验。可加 `--orig-pdf` 和 `--cand-pdf` 回查原句。结果的 `evidence_origin` 区分预设转录、模拟数据、用户声明和 PDF 回查。

1. **`.eprj3` 整目录离线解析 + 多 PCB 唯一 UUID 绑定**：遵循 EasyEDA V3 事件日志语义（按 `ticket` 取最新、隔离库定义与板上实例）；多 PCB 工程按名称/标题/UUID 唯一选板，缺省或歧义在写前中止；Agent 签核缓存强绑定 `(project_path, board_uuid, refdes, original_mpn, candidate_mpn)`，彻底杜绝跨板误放行。
2. **6 家原厂 9 份真实 PDF 离线抽取 + 防幻觉门控**：覆盖 TI `TPS7A20`/`TLV755P`/`TPS7A02`、Diodes `AP2112`/`DMG2302U`、Richtek `RT9193`、AOS `AO3400A`、Vishay `Si2302CDS`、南京微盟 `ME6211` V14；内置防幻觉原句回查与同名异厂溯源预检（实测拦截华朔 `C700953` 冒充 AOS `C20917`）。
3. **LDO 10 项签核（含 `VEN` 推荐/绝对上限、`COUT` 上限、`CIN` 支路下限与第 10 项结温热裕量 `thermal_tj`）**：严禁 EN 高电平超推荐/绝对最大额定值或输出电容超上限误放行；未填 `ambient_temp_max_c` 时仅做 9 项电气初筛，并按原厂热阻保守向下取整反推最高允许环温（如 Case 1 U3 为 **`25.85 °C`**）在报告与 Web UI 顶部挂黄牌警示；开启 `--require-thermal-check` 强制因缺 `Ta` 转 `MANUAL_REVIEW`。
4. **MOSFET 7 项严苛物理边界 + Generic IC 单位归一化**：
   - 满载导通强制选用不超过最低驱动栅压的保证档（`VGS_test ≤ VGS_drive_min`），`3.3V` 驱动自动匹配 `2.5V` 保证档；
   - MOSFET 先按环境温度选择连续电流和耗散功率档，再用适用的高温保证电阻计算 `I²R`。缺少高温电阻时按 `25°C` 档初筛并提示温漂。 例如 `Si2302CDS` 在 `70°C` 下的电流与功率上限为 `2.1 A / 0.46 W`。
   - 彻底禁止盲猜 `1=G, 2=S, 3=D`，且同页多封装脚序严格按局部封装窗口隔离；单料签核与多料比选共享 PDF 料号归属校验；
   - 通用 IC 强制物理单位归一化（杜绝 `mA`/`A` 跨量纲误算），禁止空数组或纯机械字段（如仅填脚数）冒充电气约束放行 `PASS`。

### 三套 0-DRC 正式工程、多厂商比选与 11 模型全表

#### 1) LDO 双位号签核与 4 厂 5 款候选比选（[完整报告](reports/showcase/multi_vendor_compare/case1_ldo_5vendors.md)）

| 位号 / 场景 | 候选器件（厂商） | 核心判定依据与量化裕量 | 签核结论 | 板级动作 |
| :--- | :--- | :--- | :---: | :--- |
| **U3 (`VIN≤5.25V`)** | `TLV75533PDBVR` (TI, `SBVS320D`) | 推荐输入裕量 `+0.25 V`；`220 mA` 下 `Pd=0.429 W`，反推最高允许环温 `25.85 °C` | **PASS（仅 9 项电气）** | 沙箱副本精准替换 `U3`，BOM 拆分为 `1+1`，`v1.0.0` 归档布线指纹 `5ecc07febdf9`，零旁改，7/7 核验项（含 4 项重开硬断言） |
| **U7 (`VIN≤5.80V`)** | `TLV75533PDBVR` (TI, `SBVS320D`) | 虽 `< 6.0V` 绝对最大值，但违反推荐上限 `5.50 - 5.80 = -0.30 V` | **REJECT** | 拦截并保留 `U7` 原件 `TPS7A2033PDBVR`，原工程字节零改动 |
| **U7 (`VIN≤5.80V`)** | `AP2112K-3.3TRG1` (Diodes, `DS39724`) | 推荐输入上限 `+0.20 V` 通过，但缺 `candidate.cout_min_uf`、`tj_min`、`tj_max` | **MANUAL_REVIEW** | 保留 `U7` 原件，待补齐 3 项原厂证据后复核 |
| **U7 (`VIN≤5.80V`)** | `RT9193-33GB` (Richtek, `DS9193-18`) | Pin 4 为 `BP`（噪声旁路）非 `NC` + 推荐上限 `5.50V` 越限 | **REJECT** | 双重拦截，自动输出 Pin 4 人工改版指引 |
| **U3（缺 EN/有效电容）** | `TLV75533PDBVR` (TI) | 拒绝静默猜测，显式报告 `en_high_min_v`、`cout_effective_uf` 缺证 | **MANUAL_REVIEW** | 禁止改版，反问工程师补证 |

**如何核对 Case 1 指纹**

[历史 showcase](reports/showcase/final_verification.json) 的 `routeSHA256` 前 12 位为 `5ecc07febdf9`，采用 `v1.0.0` 的布线摘要算法。当前版本对数字写法和锁定状态做规范化，保留铺铜与填充的父子关系，并把封装焊盘几何纳入综合摘要。以下为当前算法对仓库内 **改前原板** 的实测值。

| SHA-256 前 12 位 | 覆盖范围 |
| --- | --- |
| `e1eb5e1b278c` | `pcb_copper_digest`，走线、过孔与铺铜。 |
| `bad348f247b8` | `pcb_routing_digest`，在铜区摘要上加入各位号的焊盘几何、编号与网络绑定。 |
| `6309775fda6d` | `snapshot_fingerprint`，再绑定原理图、引脚网络、PCB 布局及两侧的料号、封装、各层容值和额定耐压，并纳入重复位号及同一最高 ticket 的冲突记录。 |

改前改后应使用同一算法复核。不同库封装可能改变综合摘要，需分别验证铜区、非目标器件及同名封装焊盘无漂移，并核对换库目标的同脚铜区包含性。

#### 2) 功率 MOSFET 双路签核与 2 厂比选（[完整报告](reports/showcase/multi_vendor_compare/case2_mosfet_2vendors.md)）

| 位号 | 板卡工况 | 候选器件 | 按原厂 PDF 2.5 V 保证档复算 | 当前 v1.0.0 结论 | 板级动作 |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **Q1** | `12 V / 1.2 A`，驱动下限 `3.3 V` | Diodes `DMG2302U` | `120 mΩ @ 2.5 V`，`0.8 − 1.2² × 0.120 = +0.6272 W`（25 °C 测试板条件） | **MANUAL_REVIEW** | 保留原件（原件与候选手册均缺编号脚序） |
| **Q1** | 同上 | Vishay `Si2302CDS-T1-GE3` | `75 mΩ @ 2.5 V`，`0.71 − 1.2² × 0.075 = +0.602 W`（25 °C 测试板条件） | **MANUAL_REVIEW**，原件脚序核实后 **PASS** | Vishay 第 1 页明示 `1=G,2=S,3=D`。工程师独立核实 AO3400A 并补录 `original.pinout` 后，预检只换 Q1，Q2 仍因 −4 V 裕量保留。 |
| **Q2** | `24 V / 1.2 A`，驱动下限 `3.3 V` | 两款候选 | VDS `20 − 24 = −4.00 V` | **REJECT** | 保留 `AO3400A` |

> 说明：原件 AO3400A 的 25 °C 保证档为 `48 / 32 / 26.5 mΩ`（`2.5 / 4.5 / 10 V`），10 V 档另有 `TJ=125 °C` 时 `38 mΩ` 附行；历史 `bbaa115` 同引擎模型判分与早期 Case 2 真机 ECO 归档按 Vishay `57 mΩ @ 4.5 V` 计 `0.0821 W / +0.6279 W`。原厂手册：[AO3400A](datasheets/ao3400a.pdf) · [Si2302CDS](datasheets/si2302cds.pdf) · [DMG2302U](datasheets/dmg2302u.pdf)。

#### 3) 3 套 0-DRC 正式演示工程与真机重开归档（JLCEDA Pro v4.1.126）

| 工程目录 | 器件 / 焊盘 | 原理图 / PCB 基线 | 活体 ECO 与复验归档 |
| :--- | :---: | :--- | :--- |
| [`cases/Case1_Industrial_DualLDO_Board`](cases/Case1_Industrial_DualLDO_Board) | 16 / 38 | SCH `0/0`，PCB `passed / 0 违规 / 0 飞线`（63 走线、4 过孔、1 铺铜） | `U3` 换 `C404027` 并保留 `U3.4 NC`、`U7` 保留 `C2862740`，重开全 0：[Markdown](reports/showcase/case1_dual_ldo_eco/eco_audit_report.md) · [HTML](reports/showcase/case1_dual_ldo_eco/eco_audit_report.html) |
| [`cases/Case2_Dual_MOSFET_LoadSwitch_Board`](cases/Case2_Dual_MOSFET_LoadSwitch_Board) | 12 / 28 | SCH `0/0`，PCB `passed / 0 违规 / 0 飞线`（45 走线、2 过孔、1 铺铜） | 历史真机 ECO 归档：`Q1` 换 Vishay `C10488`、`Q2` 保留 AOS `C20917`，重开全 0：[Markdown](reports/showcase/case2_dual_mosfet_eco/eco_audit_report.md) · [HTML](reports/showcase/case2_dual_mosfet_eco/eco_audit_report.html) |
| [`cases/Case3_HeldOut_Domestic_LDO_Board`](cases/Case3_HeldOut_Domestic_LDO_Board) | 6 / 15 | SCH `0/0`，PCB `passed / 0 违规 / 0 飞线`（24 走线、2 过孔） | 留出国产微盟 `C82942` → `C404027`；通用事务因 U1 `270°→180°` 安全回滚，预指定旋角专项复验 5 旧接点均落同编号新焊盘内且重开全 0：[ECO MD](reports/showcase/case3_heldout_domestic_ldo/eco_audit_report.md) · [ECO HTML](reports/showcase/case3_heldout_domestic_ldo/eco_audit_report.html) · [独立签核](reports/showcase/case3_heldout_domestic_ldo/case3_signoff_report.html) |
| 故障注入与全量汇总 | 81 焊盘全对齐 | 原生 PADS 网表 0 差异、同步中断 5/5 文件 SHA-256 零改动 | [`final_verification.json`](reports/showcase/final_verification.json) · [`fault_injection_mid_sync_abort.json`](reports/showcase/fault_injection_mid_sync_abort.json) · [`DEMO_SCRIPT.md`](docs/DEMO_SCRIPT.md) |

#### 4) 8 家全球厂商 × 11 款模型同例实测明细（[`benchmark_matrix.md`](reports/benchmark_live/benchmark_matrix.md)）

<details>
<summary>点击展开 11 款模型完整实测成绩表（全部 6/6 = 100%，含每份原始 JSON 日志链接）</summary>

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

</details>

---

### 支持范围、已知边界与迭代路线图

| 维度 | 当前已实现能力（可 100% 离线复现） | 已知边界（诚实声明，绝不越权） | 下一阶段路线图 |
| :--- | :--- | :--- | :--- |
| **器件品类与手册抽取** | LDO（6 份内置精调 + 非目录版式合成回归，覆盖 AP2210、XC6206、LM1117、AMS1117 四类布局）、功率 MOSFET（3 份精调 + 多封装隔离）、通用 IC（DC-DC/运放等 SI 单位自动换算 + Web UI 第三标签页 + `specguard generic-signoff` + `POST /api/pdf-search`） | 扫描图片版 PDF（无文字层 OCR）及非标准复杂跨页合并表可能留有缺证字段，引擎会诚实判 `MANUAL_REVIEW` 并交给工程师人工留痕补证 | 接入本地 OCR 与视觉表格结构解析，扩展 Buck/Boost、LDO 可调输出与隔离器专用模板 |
| **热学与高频物理边界** | LDO 第 10 项结温热裕量 `thermal_tj` + 未填 `Ta` 时显示 **`PASS · 仅电气`** 与保守允许环温；MOSFET 高温 `ID`/`PD` 降额档匹配 + 高温 `25°C RDS(on)` 正温度系数温漂预警 | 稳态结温基于手册 JEDEC `RθJA` 估算，不替代整板 3D 热场仿真、瞬态热阻抗或高速 SI/PI/环路相位裕度仿真 | 引入自定义 PCB 铜皮面积修正 `RθJA` 与 MOSFET 开关损耗模型 |
| **供应链报价与库存** | 内置快照和自备 JSON/CSV 仅支持 CNY，报价与器件身份分开。BOM 排除 `Add into BOM = no` 器件 | 价格、库存为离线参考。可信目录覆盖 5 个主器件和 25 个外围器件的 MPN 与立创编号映射。`C6186` 只拦截与 `AMS1117-3.3` 冲突的绑定，导出仍带 `UNVERIFIED_USER_SKU` | 可另行接入授权报价服务 |
| **测试环境与真机复现** | 本机离线回归见下文 | 4 项作者本机 555 工程 + 1 项官方 `eprj3-example` 工程，共 5 项本地路径扩展测试在全新克隆环境自动跳过。 | 真机 ECO 需连接嘉立创 EDA 专业版桌面端 |

本地 `python -m pytest -q` 实测 **762 项通过，0 失败，0 跳过**。

---

## 目录结构

```text
SpecGuard-EDA/
├── .github/workflows/ci.yml       # Ubuntu + Windows 双平台自动化 CI（pytest + verify_submission）
├── datasheets/                    # 6 家原厂 9 份真实 PDF（TI/Diodes/Richtek/AOS/Vishay/南京微盟）
├── cases/                         # 3 套 0-DRC 工业级 .eprj3 演示板、标准工况与离线参考报价快照
├── docs/                          # 立项方案、演示分镜、参赛发布贴、12 张 v1.0 4800px 图（assets/）与 v1.1 联合 ECO / Web 截屏（assets_v2/）
├── reports/showcase/              # 3 套板真机 ECO 报告、多厂商横评报告、留出复测与故障注入归档
├── reports/showcase_joint_eco/    # Case 1 真实 JLCEDA Pro v4.1.126 U3+C2 联合多物料 ECO 审计报告与立创拆分 BOM CSV
├── reports/benchmark_live/        # 8 厂 11 模型实测日志与 3 厂配对 A/B 消融报告
├── reports/eval_4arm/             # 四组对照评测报告（Arm A/B/C/D-Scripted）与 3 厂商严格匿名盲测 Arm B 日志
├── scripts/                       # 一键离线验收脚本（verify_submission.py）、评委打分器与导出脚本
├── skills/specguard-eda/SKILL.md  # 开放规范 Agent Skill 定义
├── src/specguard_eda/             # 解析、PDF 取证、三态签核、多厂比选、供应链参考、沙箱 ECO、Web 工作台、CLI
├── tests/                         # 离线回归，四类非目录 LDO 版式由 PyMuPDF 现场生成
├── ACCEPTANCE.md                  # G1~G5 立项目标逐项验收核对表
└── pyproject.toml
```

---

## 验收与开源协议

- 详细逐项验收核对见 [`ACCEPTANCE.md`](ACCEPTANCE.md)。
- 遵循 **MIT License** 开源发布。
- 欢迎在立创开源硬件平台与 GitHub 交流反馈，话题标签：`#嘉立创EDA AI生态热身赛`。
