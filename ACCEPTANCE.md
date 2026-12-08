# SpecGuard-EDA 验收核对表（G1–G5）

对照过审的 1800 字立项方案 [`docs/PROPOSAL_V3.md`](docs/PROPOSAL_V3.md) 的四层闭环与五项目标（G1–G5），逐项核对当前实测证据。

| 编号 | 立项验收目标 | 核心模块 | 实测验证结果 | 当前状态 |
| :--- | :--- | :--- | :--- | :---: |
| **G1** | 工程级位号拓扑定位：解析选定 Board 的 `.eprj3`（`.esch2` / `.epcb2` / BOM / `pad→net`），严格区分板上实例与库定义，按位号定位供电、使能与外围电容 | `eprj3_parser.py` | 已在真实 24 器件 `锂电TypeC-555呼吸灯板`（83 条 `PAD_NET`）、官方 `eprj3-example`、`SpecGuard-DualLDO-Case`、`SpecGuard-MosfetSwitch-Case` 全部实测通过 | **已完成 & 实测通过** |
| **G2** | 跨手册证据抽取与三态签核：支持立创库实时查料 + 真实原厂 PDF（含跨厂商多品类与通用 PDF 防幻觉原句回查门控），严分推荐工况与绝对最大值、典型值与保证值，输出 `PASS`/`REJECT`/`MANUAL_REVIEW`、逐项裕量与缺证清单 | `datasheet_evidence.py`, `pdf_grounding.py`, `signoff_engine.py`, `multi_category_signoff.py` | 覆盖 **5 家真实半导体原厂 PDF**（TI `TPS7A20`/`TLV755P`/`TPS7A02`、Diodes `AP2112`/`DMG2302U`、Richtek `RT9193`、Alpha & Omega `AO3400A`、Vishay `Si2302CDS`）及 LDO / MOSFET / 通用 IC 三类确定性签核；含防幻觉原句回查门控与删除单元格回归测试 | **已完成 & 实测通过** |
| **G3** | 整目录副本、用户确认闸门、选择性 CLI ECO 与保存重开四项硬断言 + ECO 变更单 + 人工改版指引 | `cli_bridge.py`, `eco_transaction.py`, `reporting.py`, `cli.py` | **已通过两套不同品类的真实活体 CLI 选择性 ECO**：(1) `TPS7A2033PDBVR → TLV75533PDBVR`（`U3` 替换 / `U7` 保留，BOM 拆分为 1+1，布线指纹 `74d9d9558a8e` 零旁改，7/7 断言 PASS）；(2) `AO3400A → Si2302CDS-T1-GE3`（`Q1` 替换 / `Q2` 保留，BOM 拆分为 1+1，布线指纹 `377774ddd305` 零旁改，7/7 断言 PASS）。且实测攻克立创库跨器件符号引脚 5% 偏移导致的 `REPLACE_REJECTED`（Tier 1 原生替换 + Tier 2 几何自适应引脚重连与 PCB 精确复位） | **已完成 & 活体通过** |
| **G4** | ≥3 个可运行工程案例 + 异常容错（合规换型、同候选 5.80V 越限拒换、同板 `U3/U7` 拆分 BOM、缺证复核、脏 PCB 拦截、中断保全原件 + 留出工程/候选料独立泛化复测） | `cases/`, `tests/` | 已有真实双 LDO 板、留出跨品类双 MOSFET 板（`Q1 PASS / Q2 REJECT`）、留出非 TI 手册验证（Diodes `AP2112` 在 `U7` 5.80V 通过；Richtek `RT9193` Pin4=BP 拦截）、真实脏 PCB 预检拦截；GPT Astra 6.2 Max 正在升级绘制 3 套 0-DRC 工业级高颜值演示板卡 | **核心闭环已通 / 演示板升级中** |
| **G5** | 标准 `SKILL.md` + OpenAI 兼容多模型 Agent 与横评套件 + 连续 Git Commit + 中文 README + 演示视频（`#嘉立创EDA AI生态热身赛`） | `skills/specguard-eda/SKILL.md`, `agent_runner.py`, `benchmark_models.py`, `README.md` | 自动化测试全部通过；本地 Git 已保留连续结构化 Commit；待填入真实多模型厂商 API Key 跑横评日志、推送 GitHub 公开仓并录制演示视频 | **框架完备 / 待实测厂商与录屏** |
