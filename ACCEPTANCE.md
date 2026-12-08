# SpecGuard-EDA 验收核对表（G1–G5）

对照过审立项方案 [`docs/PROPOSAL_V3.md`](docs/PROPOSAL_V3.md) 的五项目标（G1–G5），逐项记录当前实现状态、验证命令与实测证据。

| 编号 | 立项验收目标 | 核心模块 | 验证方式 | 当前状态 |
| :--- | :--- | :--- | :--- | :---: |
| **G1** | `.eprj3` 整目录解析（严格隔离内嵌库定义与板上实例）+ 逐位号供电/输出/EN/GND/周边电容定位 | `eprj3_parser.py` | `pytest tests/test_eprj3_and_eco.py -v`（已在真实 24 器件 `锂电TypeC-555呼吸灯板` 与官方 `eprj3-example` 上通过，83 条 `PAD_NET` 全部准确还原） | **已完成 & 通过** |
| **G2** | 原厂 PDF 跨手册证据抽取（料号/版本/章节/页码/保证值 vs 典型值）+ 确定性三态签核（严格隔离 `5.1 Abs Max` 与 `5.3 Rec Operating`） | `datasheet_evidence.py`, `signoff_engine.py` | `pytest tests/test_signoff_engine.py -v`（47 项测试全部通过，覆盖真实 `tps7a20.pdf` SBVS338H 与 `tlv755p.pdf` SBVS320D、删除单元格抗幻觉测试、无边框通用手册泛化测试） | **已完成 & 通过** |
| **G3** | 整目录事务副本选择性 ECO + 脏 PCB 预检拦截 + `format validate` + 保存重开四项硬断言（BOM/pad→net/零旁改/DRC）+ 失败字节级回滚保全 | `cli_bridge.py`, `eco_transaction.py`, `reporting.py` | 离线事务与原工程字节指纹保护已通过单元验证；待开启嘉立创EDA专业版桌面端执行真实 `.eprj3` 双位号活体 CLI ECO Spike 并落盘报告 | **代码就绪 / 待活体 Spike 实测** |
| **G4** | ≥3 个可运行 `.eprj3` 工程样例 + 独立容错用例（安全替换 PASS、5.80V 越限拦截 REJECT、同板 `U3/U7` 选择性替换与 BOM 拆分、缺证/脏PCB/断连容错） | `cases/` | 4 套标准工况 JSON 已就绪；待使用 `lceda-pro` CLI 生成真实带 `U3/U7` `TPS7A2033PDBVR` 的 `.eprj3` 双位号板卡工程样例并跑通端到端实测 | **工况就绪 / 待构建样例板卡** |
| **G5** | 标准 `SKILL.md` + OpenAI 兼容多模型 Agent 与横评套件 + 持续 Git 提交 + 中文 `README.md` + 演示视频（含 `#嘉立创EDA AI生态热身赛`） | `skills/specguard-eda/SKILL.md`, `agent_runner.py`, `benchmark_models.py`, `cli.py`, `README.md` | Agent/CLI/Benchmark 集成测试已通过；持续 Git 提交与实测多家全球模型厂商 API 日志、演示视频录制推进中 | **框架与文档就绪 / 待多厂商实测与录屏** |
