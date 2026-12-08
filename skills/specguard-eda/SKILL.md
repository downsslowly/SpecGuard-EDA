---
name: specguard-eda
description: "面向嘉立创EDA专业版（.eprj3）工程的板级替代料适配审查与事务级 ECO 复验技能。用于：当硬件工程师拿到缺料/停产通知并手握已有原理图与 PCB 工程时，定位指定位号及其供电/输出/EN/电容拓扑，基于真实原厂 PDF 手册执行严格隔离推荐工作条件与绝对最大值的定量三态签核（PASS/REJECT/MANUAL_REVIEW），并在整目录事务工作副本上仅对 PASS 位号执行选择性替代料替换与保存重开四项硬断言复验。"
---

# SpecGuard-EDA：板级替代料适配审查与事务级 ECO 复验

## 适用场景与边界

- **适用**：嘉立创EDA专业版 `.eprj3` 整目录工程的板级固定输出 LDO 替代料适配审查、同板同料多位号选择性改版、以及基于 `lceda-pro` CLI 的事务级 ECO 与重开等价审计。
- **不越权**：本技能**不替代**复杂高速 SI/PI、板级热仿真或无证据猜测；缺失手册条款或缺失板卡工况时，一律输出 `MANUAL_REVIEW` 并明确列出缺失证据清单。

## 核心工程护栏（不可违背）

1. **严禁原地修改原始工程目录**：所有改版前必须整目录复制至独立事务沙箱副本，任何一步失败/拒换/断连都必须保持原工程字节级 SHA-256 零改动。
2. **严禁混淆额定值等级**：
   - `5.1 Absolute Maximum Ratings`（绝对最大值）**绝不可**当作 `5.3 Recommended Operating Conditions`（推荐工作条件）；
   - `Typical`（典型值）**绝不可**当作 `Guaranteed Min/Max`（保证上下限）。
3. **严禁凭记忆填补参数或猜测工况**：原件与候选件规格必须来自真实原厂 PDF（带完整订货料号、文档版本、章节与页码）；板上 `VIN_min/max`、`IOUT_max`、`EN_high/low`、`COUT_effective` 缺失时必须传入 `null` 触发 `MANUAL_REVIEW`。
4. **同料多位号逐位号独立签核**：如同一块板上 `U3`（`VIN≤5.25V`）与 `U7`（`VIN≤5.80V`）使用同料号，必须分别独立签核；只替换 `PASS` 位号，严格保留 `REJECT`/`MANUAL_REVIEW` 位号。
5. **严禁在脏 PCB 上盲目全量导入**：`PCB_Document.importChanges` 为全量导入，ECO 前必须先校验原理图与 PCB 是否已存在未同步脏差异；发现脏差异默认拦截。

## 标准工作流（4 步闭环）

### Step 1：自检环境与解析工程（只读）
```bash
specguard doctor
specguard inspect <project_dir> --refdes U3 U7
```
确认：
- 已严格隔离 `.esch2`/`.epcb2` 内嵌库定义（`DEVICE`/`SYMBOL`/`FOOTPRINT`）与板上真实实例；
- 提取出每个目标位号的 `supply_net`、`output_net`、`en_net`、`gnd_net` 与周边关联电容。

### Step 2：原厂 PDF 证据抽取（可溯源）
```bash
specguard extract-pdf datasheets/tps7a20.pdf TPS7A2033PDBVR
specguard extract-pdf datasheets/tlv755p.pdf TLV75533PDBVR
```
核对文档版本（如 `SBVS338H`、`SBVS320D`）、完整订货料号、封装引脚映射及是否包含 `missing_fields`。

### Step 3：逐位号确定性三态签核
准备逐位号工况 JSON（见 `cases/conditions/case3_dual_u3_u7.json`），执行：
```bash
specguard signoff \
  --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR \
  --cand-pdf datasheets/tlv755p.pdf --cand-part TLV75533PDBVR \
  --conditions cases/conditions/case3_dual_u3_u7.json \
  --project <project_dir> \
  --out-md reports/signoff.md \
  --out-html reports/signoff.html
```
检查：
- 每个位号的 `PASS` / `REJECT` / `MANUAL_REVIEW` 结论；
- 关键定量裕量公式（如 `5.5 - 5.25 = +0.25 V` vs `5.5 - 5.8 = -0.30 V`）；
- 若存在 `MANUAL_REVIEW`，先向工程师补充缺失证据，绝不盲改。

### Step 4：事务级工作副本 ECO 与重开四项硬断言审计
先 `--dry-run` 预演，确认无脏 PCB 差异后再在桌面客户端打开状态下执行真实写入：
```bash
specguard eco \
  --orig-pdf datasheets/tps7a20.pdf --orig-part TPS7A2033PDBVR \
  --cand-pdf datasheets/tlv755p.pdf --cand-part TLV75533PDBVR \
  --conditions cases/conditions/case3_dual_u3_u7.json \
  --project <project_dir> \
  --candidate-lcsc <CANDIDATE_LCSC_ID> \
  --sandbox-root reports/sandboxes \
  --out-dir reports/eco_audit
```
最终必须核验保存重开后的四项硬断言全部为 `PASS`：
1. 目标位号 BOM 更新且同料按位号正确拆分；
2. 全部 PCB 焊盘→网络（`pad→net`）100% 保持一致；
3. 非目标器件坐标与物理走线/过孔/铺铜零旁改；
4. 原理图 DRC 零回归 + `lceda-pro format validate` 通过 + 原始工程字节指纹零改动。
