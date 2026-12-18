# 【作品展示】SpecGuard-EDA：给嘉立创EDA专业版装上「AI 换料把关员 + 自动改板代驾」

> 话题标签：`#嘉立创EDA AI生态热身赛` ｜ 赛道：**AI Agent 赛道（自选命题）** ｜ 开源协议：**MIT License**
> 公开 GitHub 仓库：**https://github.com/downsslowly/SpecGuard-EDA** ｜ 正式发布：**[`v1.1.0`](https://github.com/downsslowly/SpecGuard-EDA/releases/tag/v1.1.0)**（[历史基线 `v1.0.0`](https://github.com/downsslowly/SpecGuard-EDA/releases/tag/v1.0.0)）
> 🎬 **1080p 中文配音竞赛演示视频 v1.1（3分09秒，含联合改板与 `#frontier` 实拍）**：https://github.com/downsslowly/SpecGuard-EDA/releases/download/v1.1.0/SpecGuard-EDA_Demo_v1.1_1080p.mp4

---

## 一、先讲一个每个硬件人都遇过的真实惊魂场景

画好一块工业电源板正准备打样量产，采购突然通知：**板上的 3.3V 稳压芯片缺货了！** 这块板上用了两颗一模一样的芯片，位号分别是 **`U3`** 和 **`U7`**，在 BOM 表里合并成同一行 `× 2`。

同事找来一颗封装完全一致、便宜一半的替代芯片（TI `TLV75533PDBVR`），瞄了一眼手册绝对最大额定值表标称 **“最大耐压 6.0V”**，拍胸脯说：“封装一样、6V 够用了，两颗直接全换！”

**直接全换会让 `U7` 超出推荐工作上限长期运行，失去原厂规格与可靠性保证。** 这就是 **SpecGuard-EDA** 诞生的原因——它不是陪你聊天的“参数问答机器人”，而是直接对接**嘉立创EDA专业版（`.eprj3`）**的 **AI 换料把关员 + 自动改板代驾**，能当场帮你拦住三个最隐蔽的坑（并同步核查原设计基线风险）：

1. **同料不同命，不能一刀切**：它直接读取你的 `.eprj3` 原理图与 PCB，发现 BOM 里合在一起的 `U3` 和 `U7`，实际上 **`U3` 接在 5.25V 轨，`U7` 接在 5.80V 轨**！
2. **别把“极限红线”当“推荐工作上限”**：它自动翻开原厂 PDF 第 4 页指出——**`6.0V` 是绝对最大额定值，真正的长期推荐工作上限只有 `5.5V`！** 因此判定 **🟢 `U3` 可换（`+0.25V`）**、**🔴 `U7` 拒绝替换（`-0.30V`）**，自动把采购表拆成 `1 + 1`（换 `U3`、留 `U7`），并同步提示按原件参考板热阻估算 `U7` 原设计基线本身已临近热红线（25°C 估算结温 `127.91°C`），须复核实板散热。
3. **温度滑块如何改变结论**。Case 1 U3 默认工况为 `5.25 V → 3.3 V / 220 mA`，`Pd = 0.429 W`。以 DBV 封装 `RθJA = 231.1 °C/W` 估算，环温 `25°C` 时结温为 `124.1°C`，环温 `85°C` 时为 `184.1°C`，超出 `125°C` 推荐上限 `59.1°C`。最高允许环温向下取整到 `25.85°C`。 未填环境温度时显示 **`PASS · 仅电气`**，开启严格热核验后转人工复核。

审查通过后，**你亲手勾选确认，它才会在复制出来的独立副本里调用嘉立创EDA专业版改图**：只换绿灯芯片、自动接好连线并保留第 4 脚空脚标记、关掉客户端再全新重开做全套体检——确认 **0 报错、0 飞线、原工程丝毫未动、其他走线一根没碰歪**！

---

## 二、普通人 4 步就能用起来

从仓库根目录运行 `specguard ui --project "D:\MyBoard" --open-browser`，即可载入自己的工程并体验 **5 大交互面板**（工程拓扑画布与有源/无源雷达、交互签核、ECO 沙箱、`#frontier` 前沿联合求解工作台、归档报告与视觉证据）；也可运行 `specguard mcp --allowed-dir "D:\MyBoard"` 直接接入 Claude Code / Cursor / Codex 等主流 AI IDE，或用 `specguard agent --interactive` 启动多轮审查会话。CLI 共 **18 个子命令**（含 `branch-solve`、`kit-optimize`、`envelope`、`mcp`、`generic-signoff` 与 `scan`），统一提供 **20 项确定性 Agent / MCP 工具**（绑定全参数与板级布局敏感的 `signoff_batch_id` 与**宿主带外写盘 ECO 门控**）。其中 `specguard scan "D:\MyBoard" --json` 可以在准备手册前扫描全板并自动折叠电阻/电容/排针等无源件。

1. **① 看懂板子接线 & 有源/无源降噪雷达**：选中 `.eprj3` 工程，风险雷达自动把无源器件折叠，主表直指跨轨高危有源组（如 Case 1 仅 1 行 `U3/U7`）；画布标出每颗芯片的供电网与外围电容，一键生成零幻觉工况草案。
2. **一键体检、通用 IC 与报价对照**。内置 6 家原厂 9 份 PDF。另用 PyMuPDF 现场生成四类非目录 LDO 版式做回归。通用 IC 提供两个独立预设。按 MPS 与 TI 引脚表转录的 `MP1584EN → TPS54331DR` 因脚序冲突被拒绝。虚构的 `DEMO-BUCK-3A → DEMO-BUCK-3A-ALT` 标记为 `synthetic_demo`，用 `capability_ge` 比较保证下限与板上要求。要求从 `2.5 A` 调至 `3.2 A` 时，`3000 mA` 的裕量由 `+0.5 A` 变为 `−0.2 A`，另有 `500 kHz = 0.5 MHz` 的定值示例。也可导入自己的两份结构化规格，选择手册核对引文。离线 CNY 参考报价独立展示，排序按电气安全性决定。
3. **③ 人工留痕补证 & 立创配单导出**：黄灯项可填写核对人 `reviewer`、页码与说明（≥6 字符）复算，自动存入浏览器 `localStorage` 并支持 JSON 导出给 CLI `--manual-evidence` 复用（单调门控严禁补证覆盖或消除已有 `REJECT`）。在 Web ECO 沙箱运行 Dry-Run，或在 CLI 的 `signoff` / `eco` / `mosfet-signoff` / `mosfet-eco` 四个命令中使用 `--out-bom-csv`，均可一键导出标准单物料替换的 UTF-8-SIG 立创配单 CSV；联合外围升级拆出必备外围位号的配单 CSV 由 Agent `solve_power_branch_eco` → `export_signoff_deliverables` 与 Python API `render_lcsc_bom_csv` 导出（自动排除非目标 `Add into BOM = no` 器件、拒绝替换目标为 DNP、拦冲突 SKU 并标注结温未核提示）。
4. **④ 勾选确认 → 真机自动改板并复检**：勾选确认后在副本中驱动嘉立创EDA专业版完成替换并重开验收，输出可归档的 Markdown / HTML 报告。

---

## 三、嘉立创EDA专业版 v4.1.126 改前 / 改后原生编辑器导出对比实证

仓库 `docs/assets/` 内置全部 **12 张 4800px 高清原生编辑器导出图**（改前/改后原理图与 PCB + SHA-256 校验清单，客户端重开全 0 核验；不替代实体 PCB 通电温升实测）：
- **Case 1 双轨 LDO（16 器件 / 38 焊盘）**：仅把 `U3` 换为 `TLV75533PDBVR (C404027)` 并保留 `U3.4 NC` 标记，`U7` 保留 `TPS7A2033PDBVR (C2862740)`，`v1.0.0` showcase 旧版布线指纹 `5ecc07febdf9`，零旁改，客户端重开 SCH `0/0`、PCB `passed / 0 违规 / 0 飞线`（`docs/assets/case1_sch_before.png` ↔ `case1_sch_after_eco.png`）。
- **Case 2 双路功率 MOSFET（12 器件 / 28 焊盘）**：历史真机 ECO 仅把 `Q1` (12V) 换为威世 `Si2302CDS (C10488)`，`Q2` (24V) 保留万代原厂 `AO3400A (C20917)`（同时实测拦截华朔同名异厂 `C700953`），布线指纹 `08ab2631ffe3` 零旁改，重开全 0（`docs/assets/case2_pcb_before.png` ↔ `case2_pcb_after_eco.png`）。
- **Case 3 留出国产微盟 LDO 板（6 器件 / 15 焊盘）**：国产微盟 `ME6211C33M5G-N (C82942)` → `TLV75533PDBVR (C404027)`。因立创库 `-BL`/`-BR` 封装参考轴相差 `90°`（`270°→180°`），通用事务主动安全回滚；预指定旋角专项复验确认 5 个旧接点均落在同编号新铜焊盘内，客户端重开全 0；同步中断故障注入也实证原工程 **5/5 文件 SHA-256 逐字节零改动**（`docs/assets/case3_pcb_before.png` ↔ `case3_pcb_after_eco.png`）。
- **v1.1.0 新增：Case 1 联合多物料真机 ECO（`U3 + C2` 同事务替换，`U7` 保留）与 Web `#frontier` 实拍**：针对输出电容偏压降额不足的真实场景，支路求解器在 0603 同封装不改走线前提下联算出 `U3→TLV75533PDBVR (C404027)` + `C2→CL10A105KB8NNNC (C15849, 1uF/50V)` 联合方案并二次签核全项 `PASS`；真实 JLCEDA Pro `v4.1.126` 事务一次性替换两颗器件并全新重开验收全 0（SCH `0/0`、PCB `passed / 0 违规 / 0 飞线`、原工程逐字节零改动），完整审计单、拆分立创配单 CSV 与 4800px 改后原理图/PCB 及 7 张 1080p Web 工作台实拍图均归档于 `reports/showcase_joint_eco/` 与 `docs/assets_v2/`。

---

**Case 1 指纹的复算口径**　当前算法统一数字写法，忽略编辑器锁定状态，保留铺铜与填充的父子关系，并逐一绑定焊盘编号、网络和实体几何。签核快照还保留 SCH 与 PCB 各自的物料身份、各层容值和额定耐压，并记录重复位号及同一最高 ticket 的冲突。仓库改前原板的铜区摘要为 `e1eb5e1b278c`，综合布线摘要为 `bad348f247b8`，签核快照指纹为 `6309775fda6d`（均取 SHA-256 前 12 位）。核验时请使用相同版本的算法。换用不同库封装可能改变综合摘要，需逐项核对铜区和非目标器件无漂移，并确认旧接点落在同编号新焊盘内。

## 四、给硬核评委看的工程深度与实测铁证

### 1. 为什么不能只靠“直接问大模型”？（8 厂 11 模型横评 + 3 厂 A/B 消融 + 4-Arm 对照评测）
- **3 厂商 A/B 消融实测（每组 18 条）**：直接闭卷问 Anthropic `claude-sonnet-5-5`、OpenAI `gpt-6.2-sol`、Google `gemini-4-carbon`，三家模型的**原厂手册版本号溯源全为 `0/18`**、热阻低估达 `-17.8%`、MOSFET Q1 功耗裕量估值最高（`1.15 W`）竟是最低（`0.59 W`）的 **1.95 倍**；挂载 SpecGuard-EDA 后，可审计签核率从 **`0/18 (0%)` 跃升至 `18/18 (100%)`**（详见 `reports/benchmark_live/ablation_matrix.md`）。
- **4-Arm 严格匿名开卷对照实验（`reports/eval_4arm/4arm_eval_matrix.md`）**：即使由外部预先抽好同款 PDF 关键页与工况、以 100% 匿名零跨题提示编号 `eval_case_01..08`（第 8 题匿名化为 `M1/M2`，SHA-256 `e45623b9f58c2dd7...`，原始未编辑回答归档于 `reports/eval_4arm/arm_b_blind_live/`）交给 3 家旗舰模型无工具作答（Arm B：Anthropic `claude-sonnet-5-5` 8/8、Google `gemini-4-carbon` 8/8、OpenAI `gpt-6.3-astra` 4/8），合计匹配 **`20/24` (`83.33%`)**、0 次非保守舍入，但在缺少 `Ta`/`CIN` 的匿名题上即出现 `PASS` vs `MANUAL_REVIEW` 跨厂商放行口径漂移，且全部依赖外部预抽、无法拦截同名异厂错配；本组禁用工具，未执行事务级沙箱 ECO（`0/3`）（早期含非匿名编号的 `arm_b_live/` 仅作历史记录保留，不作盲测结论依据）。
- **8 家全球厂商 × 11 款模型同例 6 用例实测**：覆盖 **DeepSeek (`deepseek-v4.1-flash`)、智谱 (`glm-5.4`)、MiniMax (`minimax-m4`)、腾讯混元 (`hy4std`)、Kimi (`kimi-k3.1-pro`)、Anthropic (`claude-sonnet-5-5` / `claude-opus-5-5`)、Google (`gemini-4-neon` / `gemini-4-carbon`)、OpenAI (`gpt-6.2-astra` / `gpt-6.2-sol`)**，全部 **6/6 (100%)** 通过工具链与原厂版本核验（合计 **66/66**，10 款记录于 `bbaa115`，智谱记录于同源码 `46e0304`，原始日志全归档于 `reports/benchmark_live/`）。

### 2. 超越“单点问答”的三大前沿联合求解能力（Web `#frontier` + CLI + MCP 全面打通）
- **电源支路外围阻容联动与多物料原子事务 ECO（`branch-solve` / `solve_power_branch_eco`）**：沿真实 `.eprj3` 电源支路自动识别输入/输出电容（严格校验同地网回流、`CIN` 下限与 `COUT` 上限，拒绝 `EN` 超推荐/绝对上限）与 EN 分压拓扑，仅在器件本征硬指标全过且仅因外围阻容受阻时，基于 25 条对照 `jlcpcb.com/partdetail` 逐条核验的同封装阻容目录联算外围升级（禁止同料号自替换）并经确定性引擎二次签核复算；多物料 ECO 通过结构化 `required_peripheral_plan` 强制绑定必备外围位号/目标料号/立创编号（严禁省略、篡改或额外塞入未签核位号），并在暂存目录 100% 重开断言通过后原子提升，失败自动清理半成品；配套受限正交旋角（`0°/90°/180°/270°`，旧/新焊盘均须正交）下的同编号同网络旧焊盘中心点包含性验证。
- **缺料条件齐套与多版本 BOM / 多板共享库存联合优化（`kit-optimize` / `optimize_board_kitting`）**：严格服从逐位号电气 `PASS` 硬约束（绝不因缺货或低价翻白 `REJECT` 或计入 `MANUAL_REVIEW`），联合求解单板多 BOM 变体与多板合单共享库存池的条件齐套上界（如原件 100 + 替代料 100 时将原 BOM 的 50 套挽救至 100 套）与贴片损耗 / `MOQ × order_multiple` / 阶梯价断点最优采购方案，并诚实分离条件齐套上界与未解除原设计基线风险的工程放行套数。
- **基于约束支配与字段依赖的确定性追问剪枝（`question-prune` / `draft_operating_conditions`）**：自动剪除已被硬越限或本征脚序冲突支配的零杠杆测量提问（Case 1 双位号从 24 问减至 13 问，剪枝率 `11/24 = 45.83%`，脚序本征冲突 `100%` 剪枝），并将关键阻塞项与高热风险项置顶。

### 3. 经过多轮严苛对抗审计的物理安全防呆
- **6 家原厂 9 份真实 PDF 零配置离线抽取**（6 LDO + 3 MOSFET），支持 **4 家厂商 5 款 LDO 候选、2 家厂商 2 款 MOSFET 候选**一键比选（`U7 → AP2112` 推荐输入 `+0.20V` 通过但因缺 `cout_min_uf`/`tj_min`/`tj_max` 转 `MANUAL_REVIEW`）。
- **MOSFET 严格物理选档与高温降额**：在 `Q1` 的 `3.3V / 1.2A` 下强制按 `VGS_test ≤ VGS_drive_min` 匹配 **`2.5V` 保证档**（`DMG2302U 120 mΩ / +0.6272 W`、`Si2302CDS 75 mΩ / +0.602 W`；历史 `bbaa115` 同引擎日志按 `4.5V` 档计 `+0.6279 W`），并在 `70°C` 工况下强制匹配高温降额档（`Si2302CDS 70°C → 2.1A / 0.46W`）；彻底禁止盲猜 `1=G, 2=S, 3=D`（原件 AO3400A 本地 PDF 缺编号脚序，当前引擎诚实转 `MANUAL_REVIEW`）并隔离同页多封装编号串扰。 MOSFET 先按环境温度选择连续电流和耗散功率档，再用适用的高温保证电阻计算 `I²R`。缺少高温电阻时按 `25°C` 档初筛并提示温漂。
- **Generic IC 物理单位归一化 & 多 PCB 跨板防复用**：统一 `mA`/`A`、`mV`/`V` 等物理量纲，禁止空约束或纯机械字段冒充电气约束放行 `PASS`；多 PCB 按板名/标题/UUID 唯一绑定，Agent 签核缓存强绑定 `(project_path, board_uuid, refdes, original_mpn, candidate_mpn)` 杜绝跨板误放行。
- **质量与可复验性**：本地全量回归 **762 项通过，0 失败，0 跳过**，v1.0.0 归档的 GitHub Actions 四矩阵 CI（Ubuntu/Windows × Python 3.11/3.12）**4/4 GREEN**，`python scripts/verify_submission.py` 一键离线核验 3 套工程、9 份 PDF、12 张 4800px 原生图 SHA-256、Case 3 双态、故障注入哈希、66/66 横评与 18/18 消融摘要、Skill 及赛事标签，全部 `ALL PASS`。 4 项作者本机 555 工程 + 1 项官方 `eprj3-example` 工程，共 5 项本地路径扩展测试在全新克隆环境自动跳过。

---

## 五、评委 60 秒本地复现指南

```powershell
# 1. 克隆并安装（Python >= 3.11）
git clone https://github.com/downsslowly/SpecGuard-EDA.git
cd SpecGuard-EDA
uv venv .venv --python 3.11
uv pip install --python .\.venv\Scripts\python.exe -e ".[dev]"

# 2. 启动中文交互式 Web Workbench（推荐：直接看人话结论卡 + 拖动 U3 的 Ta 温度滑块到 85°C！）
.\.venv\Scripts\specguard.exe ui --open-browser

# 3. 运行全量自动化测试 + 一键 G1-G5 离线验收
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe scripts/verify_submission.py

# 4. 多厂商一键横向比选（4 家厂商 5 款 LDO 对阵双位号板）
.\.venv\Scripts\specguard.exe compare `
  --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR `
  --conditions cases/conditions/case3_dual_u3_u7.json `
  --project cases/Case1_Industrial_DualLDO_Board `
  --datasheets-dir datasheets
```

- **正式发布与 1080p 竞赛演示视频 v1.1（3分09秒，含中文配音与字幕）**：[GitHub Release `v1.1.0`](https://github.com/downsslowly/SpecGuard-EDA/releases/tag/v1.1.0) ｜ 视频直链：[SpecGuard-EDA_Demo_v1.1_1080p.mp4](https://github.com/downsslowly/SpecGuard-EDA/releases/download/v1.1.0/SpecGuard-EDA_Demo_v1.1_1080p.mp4)（历史基线 [`v1.0.0`](https://github.com/downsslowly/SpecGuard-EDA/releases/tag/v1.0.0) 同步保留）

欢迎各位硬件工程师与评委体验、提 Issue 和 Star！`#嘉立创EDA AI生态热身赛`
