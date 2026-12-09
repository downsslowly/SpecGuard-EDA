# 【作品展示】SpecGuard-EDA：给嘉立创EDA专业版装上「AI 换料把关员 + 自动改板代驾」

> 话题标签：`#嘉立创EDA AI生态热身赛` ｜ 赛道：**AI Agent 赛道（自选命题）** ｜ 开源协议：**MIT License**
> 公开 GitHub 仓库：**https://github.com/downsslowly/SpecGuard-EDA** ｜ 正式发布：**[`v1.0.0`](https://github.com/downsslowly/SpecGuard-EDA/releases/tag/v1.0.0)**
> 🎬 **1080p 中文配音演示视频（3分14秒）**：https://github.com/downsslowly/SpecGuard-EDA/releases/download/v1.0.0/SpecGuard-EDA_Demo_1080p.mp4

---

## 一、先讲一个每个硬件人都遇过的真实惊魂场景

画好一块工业电源板正准备打样量产，采购突然通知：**板上的 3.3V 稳压芯片缺货了！** 这块板上用了两颗一模一样的芯片，位号分别是 **`U3`** 和 **`U7`**，在 BOM 表里合并成同一行 `× 2`。

同事找来一颗封装完全一致、便宜一半的替代芯片（TI `TLV75533PDBVR`），瞄了一眼手册封面写着 **“最大耐压 6.0V”**，拍胸脯说：“封装一样、6V 够用了，两颗直接全换！”

**真按同事说的换上去，板子通电就会出大事故。** 这就是 **SpecGuard-EDA** 诞生的原因——它不是陪你聊天的“参数问答机器人”，而是直接对接**嘉立创EDA专业版（`.eprj3`）**的 **AI 换料把关员 + 自动改板代驾**，能当场帮你拦住三个最隐蔽的坑：

1. **同料不同命，不能一刀切**：它直接读取你的 `.eprj3` 原理图与 PCB，发现 BOM 里合在一起的 `U3` 和 `U7`，实际上 **`U3` 接在 5.25V 轨，`U7` 接在 5.80V 轨**！
2. **别把“保命红线”当“正常工作上限”**：它自动翻开原厂 PDF 第 4 页指出——**`6.0V` 是不立刻烧毁的绝对最大值，真正的长期推荐上限只有 `5.5V`！** 因此判定 **🟢 `U3` 可换（`+0.25V`）**、**🔴 `U7` 绝不能换（`-0.30V`）**，自动把采购表拆成 `1 + 1`（换 `U3`、留 `U7`）。
3. **室温没事，夏天进机箱必烧片**：在网页工作台里把环境温度滑块从 `25°C` 拖到工业机箱常见的 **`85°C`**，结合 DBV 封装原厂热阻 `231.1 °C/W`，芯片内部估算结温瞬间从 `115.1°C` 飙到 **`175.1°C`（超 125°C 上限整整 50°C）**，立刻翻红拦截；哪怕你漏填了温度，界面也会自动反推最高允许环温仅 **`25.85°C`** 并挂出醒目黄色预警！

审查通过后，**你亲手勾选确认，它才会在复制出来的独立副本里调用嘉立创EDA专业版改图**：只换绿灯芯片、自动接好连线并保留第 4 脚空脚标记、关掉客户端再全新重开做全套体检——确认 **0 报错、0 飞线、原工程丝毫未动、其他走线一根没碰歪**！

---

## 二、普通人 4 步就能用起来

从仓库根目录运行 `specguard ui --project "D:\MyBoard" --open-browser`，即可载入自己的工程。重复 `--project` 可以授权多个目录。CLI 共 13 个子命令，其中 `specguard scan "D:\MyBoard" --json` 可以在准备手册前扫描全板。

1. **① 看懂板子接线**：选中 `.eprj3` 工程，画布直接标出哪颗芯片接哪根电源线、配了多大的电容，一键从拓扑生成待确认工况草案（未声明电流/使能严格留空拒猜）。
2. **② 一键体检 & 多厂商比选**：把 TI、Diodes、立锜、微盟、威世等几家原厂 PDF 丢进去一键比选，网页顶部直接弹出**「人话结论卡」**告诉你建议换哪颗、哪颗会烧、哪颗缺资料；点击任何数字直接跳到原厂 PDF 对应页码。
3. **③ 副本预演与采购配单。** 在「原件与候选手册」上传本地 PDF，按提取结果回查原文。黄灯项可填写人工依据后复算。Case 2 核实原件脚序后，雷达发现的 12 V 位号 Q1 可换、24 V 位号 Q2 仍须保留。在 ECO 沙箱输入可选目标 C 编号并运行 Dry-Run，点击导出 UTF-8 BOM 配单 CSV 即可取得全部 12 个器件的采购清单。
4. **④ 勾选确认 → 真机自动改板并复检**：勾选确认后在副本中驱动嘉立创EDA专业版完成替换并重开验收，输出可归档的 Markdown / HTML 报告。

---

## 三、嘉立创EDA专业版 v4.1.126 真机改前 / 改后对比实证

仓库 `docs/assets/` 内置全部 **12 张 4800px 高清原生导出图**（改前/改后原理图与 PCB + SHA-256 校验清单）：
- **Case 1 双轨 LDO（16 器件 / 38 焊盘）**：仅把 `U3` 换为 `TLV75533PDBVR (C404027)` 并保留 `U3.4 NC` 标记，`U7` 保留 `TPS7A2033PDBVR (C2862740)`，布线指纹 `5ecc07febdf9` 零旁改，客户端重开 SCH `0/0`、PCB `passed / 0 违规 / 0 飞线`（`docs/assets/case1_sch_before.png` ↔ `case1_sch_after_eco.png`）。
- **Case 2 双路功率 MOSFET（12 器件 / 28 焊盘）**：历史真机 ECO 仅把 `Q1` (12V) 换为威世 `Si2302CDS (C10488)`，`Q2` (24V) 保留万代原厂 `AO3400A (C20917)`（同时实测拦截华朔同名异厂 `C700953`），布线指纹 `08ab2631ffe3` 零旁改，重开全 0（`docs/assets/case2_pcb_before.png` ↔ `case2_pcb_after_eco.png`）。
- **Case 3 留出国产微盟 LDO 板（6 器件 / 15 焊盘）**：国产微盟 `ME6211C33M5G-N (C82942)` → `TLV75533PDBVR (C404027)`。因立创库 `-BL`/`-BR` 封装参考轴相差 `90°`（`270°→180°`），通用事务主动安全回滚；预指定旋角专项复验确认 5 个旧接点均落在同编号新铜焊盘内，客户端重开全 0；同步中断故障注入也实证原工程 **5/5 文件 SHA-256 逐字节零改动**（`docs/assets/case3_pcb_before.png` ↔ `case3_pcb_after_eco.png`）。

---

## 四、给硬核评委看的工程深度与实测铁证

### 1. 为什么不能只靠“直接问大模型”？（8 厂 11 模型横评 + 3 厂 A/B 消融）
- **3 厂商 A/B 消融实测（每组 18 条）**：直接闭卷问 Anthropic `claude-sonnet-5-5`、OpenAI `gpt-6.2-sol`、Google `gemini-4-carbon`，三家模型的**原厂手册版本号溯源全为 `0/18`**、热阻低估达 `-17.8%`、MOSFET Q1 功耗裕量估值最高（`1.15 W`）竟是最低（`0.59 W`）的 **1.95 倍**；挂载 SpecGuard-EDA 后，可审计签核率从 **`0/18 (0%)` 跃升至 `18/18 (100%)`**（详见 `reports/benchmark_live/ablation_matrix.md`）。
- **8 家全球厂商 × 11 款模型同例 6 用例实测**：覆盖 **DeepSeek (`deepseek-v4.1-flash`)、智谱 (`glm-5.4`)、MiniMax (`minimax-m4`)、腾讯混元 (`hy4std`)、Kimi (`kimi-k3.1-pro`)、Anthropic (`claude-sonnet-5-5` / `claude-opus-5-5`)、Google (`gemini-4-neon` / `gemini-4-carbon`)、OpenAI (`gpt-6.2-astra` / `gpt-6.2-sol`)**，全部 **6/6 (100%)** 通过工具链与原厂版本核验（合计 **66/66**，10 款记录于 `bbaa115`，智谱记录于同源码 `46e0304`，原始日志全归档于 `reports/benchmark_live/`）。

### 2. 经过两轮严苛对抗审计的物理安全防呆（`v1.0.0`）
- **6 家原厂 9 份真实 PDF 零配置离线抽取**（6 LDO + 3 MOSFET），支持 **4 家厂商 5 款 LDO 候选、2 家厂商 2 款 MOSFET 候选**一键比选（`U7 → AP2112` 推荐输入 `+0.20V` 通过但因缺 `cout_min_uf`/`tj_min`/`tj_max` 转 `MANUAL_REVIEW`）。
- **MOSFET 严格物理选档与高温降额**：在 `Q1` 的 `3.3V / 1.2A` 下强制按 `VGS_test ≤ VGS_drive_min` 匹配 **`2.5V` 保证档**（`DMG2302U 120 mΩ / +0.6272 W`、`Si2302CDS 75 mΩ / +0.602 W`；历史 `bbaa115` 同引擎日志按 `4.5V` 档计 `+0.6279 W`），并在 `70°C` 工况下强制匹配高温降额档（`Si2302CDS 70°C → 2.1A / 0.46W`）；彻底禁止盲猜 `1=G, 2=S, 3=D`（原件 AO3400A 本地 PDF 缺编号脚序，当前引擎诚实转 `MANUAL_REVIEW`）并隔离同页多封装编号串扰。
- **Generic IC 物理单位归一化 & 多 PCB 跨板防复用**：统一 `mA`/`A`、`mV`/`V` 等物理量纲，禁止空约束或纯机械字段冒充电气约束放行 `PASS`；多 PCB 按板名/标题/UUID 唯一绑定，Agent 签核缓存强绑定 `(project_path, board_uuid, refdes, original_mpn, candidate_mpn)` 杜绝跨板误放行。
- **质量与可复验性**：本地全量回归 **`287 / 287` 通过（0 跳过）**，v1.0.0 归档的 GitHub Actions 四矩阵 CI（Ubuntu/Windows × Python 3.11/3.12）**4/4 GREEN**，`python scripts/verify_submission.py` 一键离线核验 3 套工程、9 份 PDF、12 张 4800px 原生图 SHA-256、Case 3 双态、故障注入哈希、66/66 横评与 18/18 消融摘要、Skill 及赛事标签，全部 `ALL PASS`。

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

- **正式发布与 1080p 演示视频（3分14秒，含中文配音与字幕）**：[GitHub Release `v1.0.0`](https://github.com/downsslowly/SpecGuard-EDA/releases/tag/v1.0.0) ｜ 视频直链：[SpecGuard-EDA_Demo_1080p.mp4](https://github.com/downsslowly/SpecGuard-EDA/releases/download/v1.0.0/SpecGuard-EDA_Demo_1080p.mp4)

欢迎各位硬件工程师与评委体验、提 Issue 和 Star！`#嘉立创EDA AI生态热身赛`
