# SpecGuard-EDA 工程变更单（ECO）与重开复验审计报告

## 一、ECO 变更单摘要

- **生成时间**：`2026-12-18 23:36:03`
- **原始工程目录（只读保全）**：`C:\Users\Administrator\AppData\Local\Temp\specguard_showcase_joint_snf1jzxg\Case1_Orig`
- **事务工作副本目录**：`C:\Users\Administrator\AppData\Local\Temp\specguard_showcase_joint_snf1jzxg\sandboxes\Case1_Orig_eco_20261218_233538`
- **事务最终状态**：`SUCCESS`
- **已替换位号**：`U3, C2`
- **保留原件位号**：`U7`

### 替换执行链路明细

| 位号 | 执行策略 | SCH DRC (Err/Warn) | PCB DRC (State / Total / FailedItems) | 飞线数 | PCB 坐标复位 |
| :--- | :--- | :---: | :---: | :---: | :---: |
| `U3` | `geometry_aware_pin_reconnect` | `0/0` → `0/0` | `passed / 0 / 0` | `0 → 0` | `True` |
| `C2` | `geometry_aware_pin_reconnect` | `0/0` → `0/0` | `passed / 0 / 0` | `0 → 0` | `True` |

### 真实客户端重开复验原生快照

- **SCH DRC**：`0 error / 0 warning`
- **PCB DRC**：`state=passed` ｜ `totalCount=0` ｜ `failedItems=0`
- **PCB 飞线（Ratlines）**：`0`

### BOM 变更与同料拆分对比

| 料号 / 器件名 | 改前位号（数量） | 改后位号（数量） | 变更说明 |
| :--- | :--- | :--- | :--- |
| `0603WAF1002T5E (C25804)` | R1, R2 (2) | R1, R2 (2) | 未变更 |
| `0603WAF4700T5E (C23179)` | R3, R4 (2) | R3, R4 (2) | 未变更 |
| `19-213/Y2C-CQ2R2L/3T(CY) (C72038)` | D1, D2 (2) | D1, D2 (2) | 未变更 |
| `2.54-1*3P针 (C49257)` | J1, J3 (2) | J1, J3 (2) | 未变更 |
| `B-2100S02P-A110 (C124375)` | J2, J4 (2) | J2, J4 (2) | 未变更 |
| `CL10A105KB8NNNC (C15849)` | - | C2 (1) | 新增替代料分组（BOM 拆分） |
| `CL10A225KO8NNNC (C23630)` | C1, C2, C3, C4 (4) | C1, C3, C4 (3) | 部分位号替换，其余保留原件 |
| `TLV75533PDBVR (C404027)` | - | U3 (1) | 新增替代料分组（BOM 拆分） |
| `TPS7A2033PDBVR (C2862740)` | U3, U7 (2) | U7 (1) | 部分位号替换，其余保留原件 |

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
| `U7` | 推荐输入电压上限 越限（vin_rec_max - vin_max_v = 5.5 - 5.8 = -0.30 V） | 保留位号 `U7` 原器件 `TPS7A2033PDBVR`（同板其他 PASS 位号可独立替换并自动拆分 BOM），或为 `U7` 另选满足该项边界的候选料（例如高耐压/大电流档位）。 |
| `U7` | 稳态功耗与结温热裕量 (Tj) 越限（Pd = max(0, 5.8 - 3.3) × (220.0 / 1000) = 0.55 W；Ta_max = Tj_max - Pd × RθJA = 125.0 - 0.55 × 231.1 ≈ -2.11 °C；Tj_est = 25.0 °C + 0.55 W × 231.1 °C/W = 152.105 °C；tj_max - Tj_est = 125.0 - 152.105 = -27.105 °C） | 保留位号 `U7` 原器件 `TPS7A2033PDBVR`（同板其他 PASS 位号可独立替换并自动拆分 BOM），或为 `U7` 另选满足该项边界的候选料（例如高耐压/大电流档位）。 |

## 四、逐位号跨手册电气签核依据

# 逐位号签核明细

- **生成时间**：`2026-12-18 23:36:03`
- **关联工程**：`C:\Users\Administrator\AppData\Local\Temp\specguard_showcase_joint_snf1jzxg\Case1_Orig`
- **签核汇总**：PASS `1` (U3) ｜ REJECT `1` (U7) ｜ MANUAL_REVIEW `0` (无)

| 位号 | 原器件 | 候选器件 | 结论 | 摘要 |
| :--- | :--- | :--- | :---: | :--- |
| `U3` | `TPS7A2033PDBVR` | `TLV75533PDBVR` | **PASS** | 电气与结温核验通过 |
| `U7` | `TPS7A2033PDBVR` | `TLV75533PDBVR` | **REJECT** | 越限或不兼容项 vin_rec_max、thermal_tj |

## 位号 `U3`：`TPS7A2033PDBVR` → `TLV75533PDBVR` —— **PASS**
- **摘要**：电气与结温核验通过
- **工况来源**：`case1_joint_u3_c2_low_eff_cap_demo + branch_solver_joint_peripheral_upgrade`
- **关联网络**：供电 `VIN_5V25_A` ｜ 输出 `VDD_3V3_A` ｜ 使能 `EN_A` ｜ 地 `GND`
- **关联电容**：`C1, C2`

### 联合签核必备外围联动升级清单

| 外围位号 | 角色 | 原器件 / 编号 | 必备目标料号 | 目标立创编号 | 封装 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `C2` | `output_capacitor` | `CL10A225KO8NNNC (C23630)` | `CL10A105KB8NNNC` | `C15849` | `C0603` |

| 核验项 | 结论 | 量化公式 / 裕量 | 说明与原厂手册依据 |
| :--- | :---: | :--- | :--- |
| 封装与逐引脚功能 | **PASS** | `SOT-23-5 (DBV) / SOT-23-5 (DBV)；pin 1: IN → IN；pin 2: GND → GND；pin 3: EN → EN；pin 4: NC → NC；pin 5: OUT → OUT` | 封装及每个引脚的功能一致 — 依据: TPS7A2033PDBVR (SBVS338H) PACKAGE OPTION ADDENDUM P.45; TPS7A2033PDBVR (SBVS338H) 4 Pin Configuration and Functions P.4; TLV75533PDBVR (SBVS320D) PACKAGE OPTION ADDENDUM P.28; TLV75533PDBVR (SBVS320D) 4 Pin Configuration and Functions P.3 |
| 固定输出电压 | **PASS** | `VOUT(candidate) = 3.3 V, VOUT(原器件) = 3.3 V；VOUT(candidate) = 3.3 V, VOUT(位号期望) = 3.3 V` | 候选固定输出与原件及位号期望一致 — 依据: TPS7A2033PDBVR (SBVS338H) 8.1.1 Device Nomenclature P.33; TLV75533PDBVR (SBVS320D) 8.1.1 Device Nomenclature P.23 |
| 推荐输入电压上限 | **PASS** | `vin_rec_max - vin_max_v = 5.5 - 5.25 = +0.25 V` | 位号工况满足推荐工作边界 — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 推荐输入电压下限 | **PASS** | `vin_min_v - vin_rec_min = 4.5 - 1.45 = +3.05 V` | 位号工况满足推荐工作边界 — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 推荐输出电流上限 | **PASS** | `iout_max - iout_max_ma = 500 - 220 = +280.00 mA` | 位号工况满足推荐工作边界 — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 负载及输出电压对应的压差 | **PASS** | `IOUT = 500mA, −40°C ≤ TJ ≤ +125°C 3.3V ≤ VOUT < 5.0V；VIN_min - VOUT_expected = 4.5 - 3.3 = 1.2 V；可用压差 - VDO_max = 1.2 - 0.238 = +0.962 V` | 最低输入时的压差裕量满足相应负载、电压及手册保证值 — 依据: TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 使能高低电平 | **PASS** | `EN_high_min - VIH_min = 1.8 - 1 = +0.80 V；VIL_max - EN_low_max = 0.3 - 0.15 = +0.15 V` | 使能高、低两种驱动电平均满足手册阈值 — 依据: TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6; TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6 |
| 输出电容稳定性下限 | **PASS** | `COUT_effective - COUT_min = 0.76 - 0.47 = +0.29 uF；COUT_nominal - COUT_nominal_min = 1 - 1 = +0.00 uF` | 有效输出电容满足手册稳定性下限 — 依据: TLV75533PDBVR (SBVS320D) 4 Pin Configuration and Functions P.3; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 料号、额定值来源与工况一致性 | **PASS** | `` | 完整料号、手册版本、额定值来源及位号工况已核对 — 依据: TLV75533PDBVR (SBVS320D) 5.1 Absolute Maximum Ratings P.4; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 稳态功耗与结温热裕量 (Tj) | **PASS** | `Pd = max(0, 5.25 - 3.3) × (220.0 / 1000) = 0.429 W；Ta_max = Tj_max - Pd × RθJA = 125.0 - 0.429 × 231.1 ≈ 25.85 °C；Tj_est = 25.0 °C + 0.429 W × 231.1 °C/W = 124.1419 °C；tj_max - Tj_est = 125.0 - 124.1419 = +0.8581 °C` | 稳态估算结温满足手册推荐工作结温上限 — 依据: TLV75533PDBVR (SBVS320D) 5.4 Thermal Information P.5; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |

## 位号 `U7`：`TPS7A2033PDBVR` → `TLV75533PDBVR` —— **REJECT**
- **摘要**：越限或不兼容项 vin_rec_max、thermal_tj
- **工况来源**：`case1_u7_5v80_rail`
- **关联网络**：供电 `VIN_5V80_B` ｜ 输出 `VDD_3V3_B` ｜ 使能 `EN_B` ｜ 地 `GND`
- **关联电容**：`C3, C4`

| 核验项 | 结论 | 量化公式 / 裕量 | 说明与原厂手册依据 |
| :--- | :---: | :--- | :--- |
| 封装与逐引脚功能 | **PASS** | `SOT-23-5 (DBV) / SOT-23-5 (DBV)；pin 1: IN → IN；pin 2: GND → GND；pin 3: EN → EN；pin 4: NC → NC；pin 5: OUT → OUT` | 封装及每个引脚的功能一致 — 依据: TPS7A2033PDBVR (SBVS338H) PACKAGE OPTION ADDENDUM P.45; TPS7A2033PDBVR (SBVS338H) 4 Pin Configuration and Functions P.4; TLV75533PDBVR (SBVS320D) PACKAGE OPTION ADDENDUM P.28; TLV75533PDBVR (SBVS320D) 4 Pin Configuration and Functions P.3 |
| 固定输出电压 | **PASS** | `VOUT(candidate) = 3.3 V, VOUT(原器件) = 3.3 V；VOUT(candidate) = 3.3 V, VOUT(位号期望) = 3.3 V` | 候选固定输出与原件及位号期望一致 — 依据: TPS7A2033PDBVR (SBVS338H) 8.1.1 Device Nomenclature P.33; TLV75533PDBVR (SBVS320D) 8.1.1 Device Nomenclature P.23 |
| 推荐输入电压上限 | **REJECT** | `vin_rec_max - vin_max_v = 5.5 - 5.8 = -0.30 V` | vin_max_v 超出推荐工作上限。虽未超绝对最大值，但已违反推荐工作上限（绝对最大值 6.0 V，推荐上限 5.5 V） — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4; TLV75533PDBVR (SBVS320D) 5.1 Absolute Maximum Ratings P.4 |
| 推荐输入电压下限 | **PASS** | `vin_min_v - vin_rec_min = 4.5 - 1.45 = +3.05 V` | 位号工况满足推荐工作边界 — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 推荐输出电流上限 | **PASS** | `iout_max - iout_max_ma = 500 - 220 = +280.00 mA` | 位号工况满足推荐工作边界 — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 负载及输出电压对应的压差 | **PASS** | `IOUT = 500mA, −40°C ≤ TJ ≤ +125°C 3.3V ≤ VOUT < 5.0V；VIN_min - VOUT_expected = 4.5 - 3.3 = 1.2 V；可用压差 - VDO_max = 1.2 - 0.238 = +0.962 V` | 最低输入时的压差裕量满足相应负载、电压及手册保证值 — 依据: TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 使能高低电平 | **PASS** | `EN_high_min - VIH_min = 1.8 - 1 = +0.80 V；VIL_max - EN_low_max = 0.3 - 0.15 = +0.15 V` | 使能高、低两种驱动电平均满足手册阈值 — 依据: TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6; TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6 |
| 输出电容稳定性下限 | **PASS** | `COUT_effective - COUT_min = 1.4 - 0.47 = +0.93 uF；COUT_nominal - COUT_nominal_min = 2.2 - 1 = +1.20 uF` | 有效输出电容满足手册稳定性下限 — 依据: TLV75533PDBVR (SBVS320D) 4 Pin Configuration and Functions P.3; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 料号、额定值来源与工况一致性 | **PASS** | `` | 完整料号、手册版本、额定值来源及位号工况已核对 — 依据: TLV75533PDBVR (SBVS320D) 5.1 Absolute Maximum Ratings P.4; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 稳态功耗与结温热裕量 (Tj) | **REJECT** | `Pd = max(0, 5.8 - 3.3) × (220.0 / 1000) = 0.55 W；Ta_max = Tj_max - Pd × RθJA = 125.0 - 0.55 × 231.1 ≈ -2.11 °C；Tj_est = 25.0 °C + 0.55 W × 231.1 °C/W = 152.105 °C；tj_max - Tj_est = 125.0 - 152.105 = -27.105 °C` | 稳态估算结温超过手册推荐工作结温上限 — 依据: TLV75533PDBVR (SBVS320D) 5.4 Thermal Information P.5; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |

