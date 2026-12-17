# SpecGuard-EDA 验收核对表（G1–G5）

对照过审立项方案 [`docs/PROPOSAL_V3.md`](docs/PROPOSAL_V3.md) 的四层闭环与五项目标（G1–G5），逐项核对当前实测证据与归档报告。

| 编号 | 立项验收目标 | 核心模块与归档证据 | 实测验证结果 | 当前状态 |
| :--- | :--- | :--- | :--- | :---: |
| **G1** | 工程级位号拓扑定位：解析选定 Board 的 `.eprj3`（`.esch2` / `.epcb2` / BOM / `pad→net`），严格区分板上实例与库定义，按位号定位供电、使能、G/S/D 与外围电容 | `eprj3_parser.py` · [`final_verification.json`](reports/showcase/final_verification.json) | 3 套正式 0-DRC 演示工程（Case 1 16 器件/38 焊盘、Case 2 12 器件/28 焊盘、Case 3 6 器件/15 焊盘，合计 **81/81 已连接焊盘**）的 `specguard inspect`、原生 PADS 网表与 PCB 100% 一致；新增**零幻觉拓扑工况草案自动推导**（`--draft-conditions` / `POST /api/draft-conditions`），自动提取轨电压与标称输出电容并严格留空未声明负载/EN/降额电容；兼容真实 24 器件 555 工程与官方 `eprj3-example` | **已完成 & 实测通过** |
| **G2** | 跨手册证据抽取与三态签核：支持立创库实时查料 + 多厂商真实 PDF + 通用防幻觉原句回查门控，严分推荐工况与绝对最大值、典型值与保证值，输出 `PASS`/`REJECT`/`MANUAL_REVIEW`、逐项裕量（含结温热裕量 `thermal_tj`）与缺证清单 | `datasheet_evidence.py`, `pdf_grounding.py`, `signoff_engine.py`, `multi_category_signoff.py` | 实测覆盖 **6 家原厂 9 份真实 PDF** 零配置离线自动抽取（LDO：TI `TPS7A20`/`TLV755P`/`TPS7A02`、Diodes `AP2112`、Richtek `RT9193`、**南京微盟 `ME6211` V14**；MOSFET：AOS `AO3400A`、Vishay `Si2302CDS`、Diodes `DMG2302U`），覆盖 LDO / MOSFET / 通用 IC 三大品类；含第 10 项结温热裕量 `thermal_tj`（高温热失控实测拦截）、同名异厂（AOS `C20917` vs 华朔 `C700953`）溯源拦截与防幻觉原句门控 | **已完成 & 实测通过** |
| **G3** | 整目录副本、用户确认闸门、选择性 CLI ECO 与保存重开四项硬断言（含 SCH 警告、PCB `totalCount`/`state`/`failedItems`、飞线、`.esch2`+`.epcb2` `format validate` 与目标料号/立创编号核对） | `cli_bridge.py`, `eco_transaction.py`, `reporting.py` · [Case 1 ECO](reports/showcase/case1_dual_ldo_eco/eco_audit_report.md) · [Case 2 ECO](reports/showcase/case2_dual_mosfet_eco/eco_audit_report.md) · [Case 3 ECO](reports/showcase/case3_heldout_domestic_ldo/eco_audit_report.md) · [12 张 4800px 原生板图](docs/assets/visual_evidence.json) | **全部 3 套跨品类/跨厂商正式工程均完成真实活体 CLI ECO 与客户端重开复验**：(1) Case 1 `U3` 换 `TLV75533PDBVR (C404027)` 并跨图元保留 `U3.4` NC 标记、`U7` 保留 `TPS7A2033PDBVR (C2862740)`，重开全 0；(2) Case 2 历史真机 ECO 中 `Q1` 换 Vishay `Si2302CDS-T1-GE3 (C10488)`、`Q2` 保留 AOS `AO3400A (C20917)`，重开全 0；(3) Case 3 留出国产微盟 `ME6211C33M5G-N (C82942)` 换 `TLV75533PDBVR (C404027)`，通用事务因 U1 `270°→180°` 安全回滚。预指定旋角专项复验确认 5 个旧接点均落在同编号新铜焊盘内，客户端重开全 0。三板均导出原生 4800px 改前后对比图 | **已完成 & 3/3 活体通过** |
| **G4** | ≥3 个可运行 0-DRC 工程案例 + 异常容错 + 独立留出泛化复测 | `cases/Case1_Industrial_DualLDO_Board`, `cases/Case2_Dual_MOSFET_LoadSwitch_Board`, `cases/Case3_HeldOut_Domestic_LDO_Board` · [Case 3 签核报告](reports/showcase/case3_heldout_domestic_ldo/case3_signoff_report.md) · [多厂商横评](reports/showcase/multi_vendor_compare/case1_ldo_5vendors.md) · [中断故障注入证明](reports/showcase/fault_injection_mid_sync_abort.json) | 3 套正式 0-DRC 板全部可直接在嘉立创EDA专业版打开并均完成改前后重开实测；Case 3 国产微盟 `ME6211C33M5G-N (C82942)` 完成 5.20V `PASS` / 5.75V `REJECT` / 典型值候选 `MANUAL_REVIEW` 留出复测与活体 ECO；新增 4 家厂商 5 款 LDO 候选、2 家厂商 2 款 MOSFET 候选 多候选一键横向比选；脏 PCB 拦截、同名异厂溯源拦截、PCB 同步中途断连逐文件 SHA-256 零改动与 Web UI 路径越权/CSRF/未确认拦截全部归档，全量回归 `.\.venv\Scripts\python.exe -m pytest -q` 实测 **715 项通过，0 失败，0 跳过** | **已完成 & 归档通过** |
| **G5** | 技能、Web 工作台、多模型 Agent、持续提交及中文演示资料 | 见下方 G5 交付清单 | v1.0.0 已归档四矩阵 CI、实测报告和 1080p 演示视频 | **已完成 & 实测通过** |

### G5 交付清单

- **仓库和复验**　[公开仓库](https://github.com/downsslowly/SpecGuard-EDA) 有 24+ 次里程碑提交。[v1.0.0](https://github.com/downsslowly/SpecGuard-EDA/releases/tag/v1.0.0) 的 GitHub Actions 矩阵覆盖 Ubuntu、Windows 与 Python 3.11、3.12 四种组合，归档结果为 **4/4 GREEN**。配置见 [.github/workflows/ci.yml](.github/workflows/ci.yml)，离线验收入口为 [verify_submission.py](scripts/verify_submission.py)。
- **操作入口**　[中文 README](README.md) 和 [SKILL.md](skills/specguard-eda/SKILL.md) 说明 CLI、Web 与 OpenAI 兼容 Agent 的用法。工作台支持拓扑工况草案、实时环境温度滑块和跨厂商比选，相关实现为 `web_workbench.py`、`compare_engine.py`、`agent_runner.py`。
- **横评与消融**　[多厂商实测矩阵](reports/benchmark_live/benchmark_matrix.md) 覆盖 8 家厂商、11 款模型，每款均完成 6/6 用例。[三厂商 A/B 消融](reports/benchmark_live/ablation_matrix.md) 的可审计签核率从 0/18 升至 18/18。复核入口为 `benchmark_models.py`、`scripts/grade_live_benchmark.py` 和 `scripts/grade_ablation.py`。
- **演示与投稿**　[3 分钟分镜脚本](docs/DEMO_SCRIPT.md)、[中文配音字幕视频](https://github.com/downsslowly/SpecGuard-EDA/releases/download/v1.0.0/SpecGuard-EDA_Demo_1080p.mp4)、12 张 4800px 原生图和[投稿文案](docs/SUBMISSION_POST.md) 已发布。赛事标签为 #嘉立创EDA AI生态热身赛。

### 验收口径

本地 CLI 提供 18 个子命令。Agent 和 MCP Server 共用 20 项确定性工具。下列验收使用当前工作树和临时工程副本。

- **审查与求解**　通过 `generic-signoff`、`envelope` 和 `branch-solve` 核对原设计风险、联合可行域和外围联动。`kit-optimize` 复算多版本 BOM 和多板共享库存下的齐套上界。
- **写入边界**　`mcp` 使用目录白名单和宿主带外确认。签核批次绑定完整参数与板级布局，多物料 ECO 按签核的 `required_peripheral_plan` 整体执行。换库仅验证正交旋角下同编号、同网络的旧焊盘中心是否落在新焊盘内。
- **评测边界**　运行 `scripts/run_4arm_eval.py` 可复验四组对照的 10 个用例。Arm D-Scripted 是离线脚本回归，不执行沙箱 ECO。真实多模型结果保存在 `reports/benchmark_live/`。
- **电气与身份**　逐脚核对 SCH 和 PCB 的独立网络证据，检查实装并联输出电容总量、料号、立创编号、封装及容值。Case 1 双位号追问从 24 问减至 13 问，剪枝率 `11/24 = 45.83%`。
- **事务交付**　单料与联合 ECO 均校验可信的目标编号。重开审计固定逐文件 SHA-256，交付前复读副本，复核入 BOM、网络、实装电容与焊盘几何。长锁回退复制时在同级临时目录完成校验，失败时逐项清理并列出仍被锁定的残留目录。
- **匿名盲测**　正式脚本固定使用 3 家厂商 × 8 题的 24 项分母，逐字节比对重建的提示词，核对协议声明、线程元数据及代码中冻结的原文哈希。缺少匿名归档或完整性校验失败时退出码为 1。

| 入口 | 核对结果 |
| --- | --- |
| `specguard ui --project "D:\MyBoard"` | 可重复授权工程目录。HTTP 使用 `external/…` 令牌。未授权绝对路径、越界路径和工程内链接返回 403。Web UI 含 5 大面板（工程拓扑、交互签核含 LDO/MOSFET/通用 IC 与 `POST /api/pdf-search`/`PASS · 仅电气`/`localStorage` 补证持久化、ECO 沙箱、`#frontier` 前沿联合求解含支路联动/缺料齐套/追问剪枝、归档与视觉证据）。 |
| `POST /api/upload-pdf` + 通用 LDO | 接受二进制 PDF 或文件名加 Base64 的 JSON（上限 12 MiB）。非目录 LDO 分别核对系列、电压档和完整订货码。系列参考参数无法证明可订购性。峰值、典型电流和无法定位到封装或测试板列的热阻保留缺证。四类非目录测试手册现场合成，参考元数据见 `tests/fixtures/ldo_fallback/external_sources.json`。 |
| `specguard scan`、工程拓扑雷达 | 有源/无源自动降噪：Case 1 仅报 1 个跨轨高危组（`U3/U7`），Case 2 仅报 1 个（`Q1/Q2`），Case 3 报 0 个；`R/C/J/L/D` 等无源件归入折叠区，支持 `+3.3V`/`VCC3V3`/`P5V0` 等常见供电网名。 |
| 人工核对补证、跨板绑定与 ECO | 补证须提供 `reviewer` 与 ≥6 字符说明，支持浏览器持久化与 CLI `--manual-evidence` 复用；单调防滥用门控严格禁止覆盖或消除已有 `REJECT`（含新增其他栅压档位绕过功耗拒换）。ECO 底层强校验 `board_uuid` 与 `project_fingerprint`，拦截跨板复用与板上原件错配。 |
| `--pricing`、`--out-bom-csv`、`POST /api/export-bom-csv` | 支持离线参考报价快照与自定义 CNY JSON/CSV 对照（CSV 同步支持 JSON 编码 `price_breaks`，电气安全排序严格高于价格）；`signoff`、`eco`、`mosfet-signoff`、`mosfet-eco` 四个命令及 Web ECO 沙箱支持导出标准单物料替换全板立创配单 CSV，联合外围升级拆出必备外围位号的配单 CSV 由 Agent `solve_power_branch_eco` → `export_signoff_deliverables` 与 Python API `render_lcsc_bom_csv` 导出（均自动排除非目标 `Add into BOM = no` 器件、拒绝替换目标为 DNP、拦截冲突 SKU `C6186`、标记 `UNVERIFIED_USER_SKU` 与结温未核提示）。 |

- Case 1 U3 默认工况为 `5.25 V → 3.3 V / 220 mA`，`Pd = 0.429 W`。以 DBV 封装 `RθJA = 231.1 °C/W` 估算，环温 `25°C` 时结温为 `124.1°C`，环温 `85°C` 时为 `184.1°C`，超出 `125°C` 推荐上限 `59.1°C`。最高允许环温向下取整到 `25.85°C`。未填 Ta 时仅完成 9 项电气初筛。启用 `--require-thermal-check` 后，第十项 `thermal_tj` 报缺 `condition.ambient_temp_max_c`。
- U7 换 `AP2112K-3.3TRG1` 的推荐输入裕量为 `+0.20 V`。缺少 `candidate.cout_min_uf`、`candidate.tj_min`、`candidate.tj_max`，结论为 `MANUAL_REVIEW`，保留 U7 原件待补证。
- 当前 v1.0.0 在 Q1 的 `3.3 V / 1.2 A` 工况下匹配 `2.5 V` 保证档。Vishay `Si2302CDS` 为 `75 mΩ / 0.108 W / +0.602 W`，Diodes `DMG2302U` 为 `120 mΩ / 0.1728 W / +0.6272 W`。两者均缺原件 AO3400A 的编号脚序，Q1 为 `MANUAL_REVIEW`。历史 `bbaa115` 同引擎模型日志按 Vishay `57 mΩ @ VGS=4.5 V` 计 `0.0821 W / +0.6279 W`。Q2 两款候选的 VDS 裕量均为 `−4 V`，保留原件。[当前双厂比选](reports/showcase/multi_vendor_compare/case2_mosfet_2vendors.md) MOSFET 先按环境温度选择连续电流和耗散功率档，再用适用的高温保证电阻计算 `I²R`。缺少高温电阻时按 `25°C` 档初筛并提示温漂。
- 通用 IC 必须至少有一项电气约束才能签发 `PASS`。多 PCB 工程按名称、标题或 UUID 唯一选板，缺失或歧义会在修改前中止。重新打开客户端时按选定的 PCB UUID 复核。 通用 IC 提供两个独立预设。按 MPS 与 TI 引脚表转录的 `MP1584EN → TPS54331DR` 因脚序冲突被拒绝。虚构的 `DEMO-BUCK-3A → DEMO-BUCK-3A-ALT` 标记为 `synthetic_demo`，用 `capability_ge` 比较保证下限与板上要求。要求从 `2.5 A` 调至 `3.2 A` 时，`3000 mA` 的裕量由 `+0.5 A` 变为 `−0.2 A`，另有 `500 kHz = 0.5 MHz` 的定值示例。
- 10 款记录于 `bbaa115`，智谱 `glm-5.4` 记录于 `46e0304`。两提交的 `src/`、`skills/`、`datasheets/`、`cases/` 零差异。11 款模型横评 66 条。消融限于其中 3 款配对模型，闭卷组与工具组各 18 条，可审计签核分别为 0/18 和 18/18。闭卷组 Q1 功耗裕量最高估值（1.15 W）约为最低估值（0.59 W）的 1.95 倍。
- ECO 工作台展示 7/7 核验项（含 4 项重开硬断言）。离线验收解析三套工程和九份原厂 PDF，核对三板已归档的客户端重开结果、Case 3 双态、故障注入前后哈希及 12 张原生图的预期文件名、PNG 头宽度（4800px）和 SHA-256，并从原始日志复算横评与配对消融摘要，检查赛事标签、Skill 与 Git 提交数。
- 4 项作者本机 555 工程 + 1 项官方 `eprj3-example` 工程，共 5 项本地路径扩展测试在全新克隆环境自动跳过。
