# SpecGuard-EDA 工程变更单（ECO）与重开复验审计报告

## 一、ECO 变更单摘要

- **生成时间**：`2026-12-08 17:59:27`
- **原始工程目录（只读保全）**：`D:\JLC-AI-Competition\SpecGuard-EDA\cases\Case2_Dual_MOSFET_LoadSwitch_Board`
- **事务工作副本目录**：`D:\JLC-AI-Competition\SpecGuard-EDA\reports\tmp\verify_case2\Case2_Dual_MOSFET_LoadSwitch_Board_eco_20261208_175855`
- **事务最终状态**：`SUCCESS`
- **已替换位号**：`Q1`
- **保留原件位号**：`Q2`

### 替换执行链路明细

| 位号 | 执行策略 | SCH DRC (Err/Warn) | PCB DRC (State / Total / FailedItems) | 飞线数 | PCB 坐标复位 |
| :--- | :--- | :---: | :---: | :---: | :---: |
| `Q1` | `native_replace` | `0/0` → `0/0` | `passed / 0 / 0` | `0 → 0` | `False` |

### 真实客户端重开复验原生快照

- **SCH DRC**：`0 error / 0 warning`
- **PCB DRC**：`state=passed` ｜ `totalCount=0` ｜ `failedItems=0`
- **PCB 飞线（Ratlines）**：`0`

### BOM 变更与同料拆分对比

| 料号 / 器件名 | 改前位号（数量） | 改后位号（数量） | 变更说明 |
| :--- | :--- | :--- | :--- |
| `0603WAF1000T5E (C22775)` | R1, R3 (2) | R1, R3 (2) | 未变更 |
| `0603WAF1002T5E (C25804)` | R2, R4 (2) | R2, R4 (2) | 未变更 |
| `2.54-1*3P针 (C49257)` | J1, J3 (2) | J1, J3 (2) | 未变更 |
| `AO3400A (C20917)` | Q1, Q2 (2) | Q2 (1) | 部分位号替换，其余保留原件 |
| `B-2100S02P-A110 (C124375)` | J2, J4 (2) | J2, J4 (2) | 未变更 |
| `CL10B104KB8NNNC (C1591)` | C1, C2 (2) | C1, C2 (2) | 未变更 |
| `Si2302CDS-T1-GE3 (C10488)` | - | Q1 (1) | 新增替代料分组（BOM 拆分） |

## 二、保存重开四项硬断言核验

| 核验项 | 状态 |
| :--- | :---: |
| 预检无脏 PCB 待同步差异 | PASS |
| 断言 1：目标位号 BOM 更新与同料拆分 | PASS |
| 断言 2：全部 PCB 焊盘→网络（pad→net）100% 保持 | PASS |
| 断言 3：非目标布局、走线与铺铜零旁改 | PASS |
| 断言 4：原理图 DRC 零回归 | PASS |
| 原生 `lceda-pro format validate` 校验 | PASS |
| 原始工程字节级 SHA-256 指纹零改动 | PASS |

## 三、拦截项与人工改版指引

| 位号 | 拦截/待复核问题 | 工程处理建议 |
| :--- | :--- | :--- |
| `Q2` | 漏源耐压上限 (VDS) 越限（vds_max - vds_max_v = 20 - 24 = -4.00 V） | 保留位号 `Q2` 原器件 `AO3400A`（同板其他 PASS 位号可独立替换并自动拆分 BOM），或为 `Q2` 另选满足该项边界的候选料（例如高耐压/大电流档位）。 |

## 四、逐位号跨手册电气签核依据

# 逐位号签核明细

- **生成时间**：`2026-12-08 17:59:27`
- **关联工程**：`D:\JLC-AI-Competition\SpecGuard-EDA\cases\Case2_Dual_MOSFET_LoadSwitch_Board`
- **签核汇总**：PASS `1` (Q1) ｜ REJECT `1` (Q2) ｜ MANUAL_REVIEW `0` (无)

| 位号 | 原器件 | 候选器件 | 结论 | 摘要 |
| :--- | :--- | :--- | :---: | :--- |
| `Q1` | `AO3400A` | `SI2302CDS-T1-GE3` | **PASS** | 该 MOSFET 位号的全部核验项通过 |
| `Q2` | `AO3400A` | `SI2302CDS-T1-GE3` | **REJECT** | 越限或不兼容项 vds_max |

## 位号 `Q1`：`AO3400A` → `SI2302CDS-T1-GE3` —— **PASS**
- **摘要**：该 MOSFET 位号的全部核验项通过
- **工况来源**：`heldout_12v_load_switch_q1`
- **关联网络**：供电 `VBUS_12V` ｜ 输出 `LOAD_12V_SW` ｜ 使能 `GATE_DRV_1` ｜ 地 `GND`
- **关联电容**：`C1`

| 核验项 | 结论 | 量化公式 / 裕量 | 说明与原厂手册依据 |
| :--- | :---: | :--- | :--- |
| 封装与逐引脚功能 | **PASS** | `SOT-23-3 / SOT-23-3；pin 1: G → G；pin 2: S → S；pin 3: D → D` | 封装与逐引脚功能一致 — 依据: AO3400A (Rev 3.1) Package / Pin Configuration P.1; SI2302CDS-T1-GE3 (S12-2336-Rev. D) Package / Pin Configuration P.1 |
| MOSFET 沟道极性 | **PASS** | `N-Channel → N-Channel` | 沟道极性一致 — 依据: AO3400A (Rev 3.1) General Description / Features P.1; SI2302CDS-T1-GE3 (S12-2336-Rev. D) General Description / Features P.1 |
| 漏源耐压上限 (VDS) | **PASS** | `vds_max - vds_max_v = 20 - 12 = +8.00 V` | 满足额定上限 — 依据: SI2302CDS-T1-GE3 (S12-2336-Rev. D) Electrical Characteristics P.1 |
| 栅源驱动耐压上限 (VGS) | **PASS** | `vgs_max - vgs_drive_max_v = 8 - 5 = +3.00 V` | 满足额定上限 — 依据: SI2302CDS-T1-GE3 (S12-2336-Rev. D) Absolute Maximum Ratings P.1 |
| 连续漏极电流上限 (ID) | **PASS** | `id_max - id_max_a = 2.6 - 1.2 = +1.40 A` | 满足额定上限 — 依据: SI2302CDS-T1-GE3 (S12-2336-Rev. D) Absolute Maximum Ratings P.1 |
| 栅极开启阈值裕量 (VGS_drive_min vs VGS(th)_max) | **PASS** | `VGS_drive_min - VGS(th)_max = 3.3 - 0.85 = +2.45 V` | 最低栅极驱动高于最大开启阈值 — 依据: SI2302CDS-T1-GE3 (S12-2336-Rev. D) Electrical Characteristics P.2 |
| 导通电阻与稳态导通功耗 (I²·RDS(on) vs PD) | **PASS** | `PD_limit - I²·RDS(on) = 0.71 - (1.2² × 57mΩ = 0.0821) = +0.6279 W` | 稳态导通功耗满足封装耗散上限 — 依据: SI2302CDS-T1-GE3 (S12-2336-Rev. D) Electrical Characteristics P.1; SI2302CDS-T1-GE3 (S12-2336-Rev. D) Absolute Maximum Ratings P.1 |

## 位号 `Q2`：`AO3400A` → `SI2302CDS-T1-GE3` —— **REJECT**
- **摘要**：越限或不兼容项 vds_max
- **工况来源**：`heldout_24v_industrial_switch_q2`
- **关联网络**：供电 `VBUS_24V` ｜ 输出 `LOAD_24V_SW` ｜ 使能 `GATE_DRV_2` ｜ 地 `GND`
- **关联电容**：`C2`

| 核验项 | 结论 | 量化公式 / 裕量 | 说明与原厂手册依据 |
| :--- | :---: | :--- | :--- |
| 封装与逐引脚功能 | **PASS** | `SOT-23-3 / SOT-23-3；pin 1: G → G；pin 2: S → S；pin 3: D → D` | 封装与逐引脚功能一致 — 依据: AO3400A (Rev 3.1) Package / Pin Configuration P.1; SI2302CDS-T1-GE3 (S12-2336-Rev. D) Package / Pin Configuration P.1 |
| MOSFET 沟道极性 | **PASS** | `N-Channel → N-Channel` | 沟道极性一致 — 依据: AO3400A (Rev 3.1) General Description / Features P.1; SI2302CDS-T1-GE3 (S12-2336-Rev. D) General Description / Features P.1 |
| 漏源耐压上限 (VDS) | **REJECT** | `vds_max - vds_max_v = 20 - 24 = -4.00 V` | vds_max_v (24 V) 超出候选额定上限 20 V — 依据: SI2302CDS-T1-GE3 (S12-2336-Rev. D) Electrical Characteristics P.1 |
| 栅源驱动耐压上限 (VGS) | **PASS** | `vgs_max - vgs_drive_max_v = 8 - 5 = +3.00 V` | 满足额定上限 — 依据: SI2302CDS-T1-GE3 (S12-2336-Rev. D) Absolute Maximum Ratings P.1 |
| 连续漏极电流上限 (ID) | **PASS** | `id_max - id_max_a = 2.6 - 1.2 = +1.40 A` | 满足额定上限 — 依据: SI2302CDS-T1-GE3 (S12-2336-Rev. D) Absolute Maximum Ratings P.1 |
| 栅极开启阈值裕量 (VGS_drive_min vs VGS(th)_max) | **PASS** | `VGS_drive_min - VGS(th)_max = 3.3 - 0.85 = +2.45 V` | 最低栅极驱动高于最大开启阈值 — 依据: SI2302CDS-T1-GE3 (S12-2336-Rev. D) Electrical Characteristics P.2 |
| 导通电阻与稳态导通功耗 (I²·RDS(on) vs PD) | **PASS** | `PD_limit - I²·RDS(on) = 0.71 - (1.2² × 57mΩ = 0.0821) = +0.6279 W` | 稳态导通功耗满足封装耗散上限 — 依据: SI2302CDS-T1-GE3 (S12-2336-Rev. D) Electrical Characteristics P.1; SI2302CDS-T1-GE3 (S12-2336-Rev. D) Absolute Maximum Ratings P.1 |
