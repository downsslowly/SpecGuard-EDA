# SpecGuard-EDA 工程变更单（ECO）与重开复验审计报告

## 一、ECO 变更单摘要

- **生成时间**：`2026-12-08 19:03:32`
- **原始工程目录（只读保全）**：`D:\JLC-AI-Competition\SpecGuard-EDA\cases\Case3_HeldOut_Domestic_LDO_Board`
- **事务工作副本目录**：`D:\JLC-AI-Competition\SpecGuard-EDA\reports\tmp\verify_case3\Case3_HeldOut_Domestic_LDO_Board_eco_20261208_190246`
- **事务最终状态**：`SUCCESS`
- **已替换位号**：`U1`
- **保留原件位号**：`无`

### 替换执行链路明细

| 位号 | 执行策略 | SCH DRC (Err/Warn) | PCB DRC (State / Total / FailedItems) | 飞线数 | PCB 坐标复位 |
| :--- | :--- | :---: | :---: | :---: | :---: |
| `U1` | `geometry_aware_pin_reconnect` | `0/0` → `0/0` | `passed / 0 / 0` | `0 → 0` | `True` |

### 真实客户端重开复验原生快照

- **SCH DRC**：`0 error / 0 warning`
- **PCB DRC**：`state=passed` ｜ `totalCount=0` ｜ `failedItems=0`
- **PCB 飞线（Ratlines）**：`0`

### BOM 变更与同料拆分对比

| 料号 / 器件名 | 改前位号（数量） | 改后位号（数量） | 变更说明 |
| :--- | :--- | :--- | :--- |
| `0603WAF1002T5E (C25804)` | R1 (1) | R1 (1) | 未变更 |
| `2.54-1*3P针 (C49257)` | J1 (1) | J1 (1) | 未变更 |
| `B-2100S02P-A110 (C124375)` | J2 (1) | J2 (1) | 未变更 |
| `CL10A225KO8NNNC (C23630)` | C1, C2 (2) | C1, C2 (2) | 未变更 |
| `ME6211C33M5G-N (C82942)` | U1 (1) | - | 全部替换为新料 |
| `TLV75533PDBVR (C404027)` | - | U1 (1) | 新增替代料分组（BOM 拆分） |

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

## 四、逐位号跨手册电气签核依据

# 逐位号签核明细

- **生成时间**：`2026-12-08 19:03:32`
- **关联工程**：`D:\JLC-AI-Competition\SpecGuard-EDA\cases\Case3_HeldOut_Domestic_LDO_Board`
- **签核汇总**：PASS `1` (U1) ｜ REJECT `0` (无) ｜ MANUAL_REVIEW `0` (无)

| 位号 | 原器件 | 候选器件 | 结论 | 摘要 |
| :--- | :--- | :--- | :---: | :--- |
| `U1` | `ME6211C33M5G-N` | `TLV75533PDBVR` | **PASS** | 该位号的全部核验项通过 |

## 位号 `U1`：`ME6211C33M5G-N` → `TLV75533PDBVR` —— **PASS**
- **摘要**：该位号的全部核验项通过
- **工况来源**：`case3_heldout_5v20_rail`
- **关联网络**：供电 `VIN_5V` ｜ 输出 `VDD_3V3` ｜ 使能 `EN` ｜ 地 `GND`
- **关联电容**：`C1, C2`

| 核验项 | 结论 | 量化公式 / 裕量 | 说明与原厂手册依据 |
| :--- | :---: | :--- | :--- |
| 封装与逐引脚功能 | **PASS** | `SOT-23-5 / SOT-23-5 (DBV)；pin 1: IN → IN；pin 2: GND → GND；pin 3: EN → EN；pin 4: NC → NC；pin 5: OUT → OUT` | 封装及每个引脚的功能一致 — 依据: ME6211C33M5G-N (V14) Pin Assignment P.4; ME6211C33M5G-N (V14) Pin Assignment, ME6211CXXG / ME6211HXXG P.4; TLV75533PDBVR (SBVS320D) PACKAGE OPTION ADDENDUM P.28; TLV75533PDBVR (SBVS320D) 4 Pin Configuration and Functions P.3 |
| 固定输出电压 | **PASS** | `VOUT(candidate) = 3.3 V, VOUT(原器件) = 3.3 V；VOUT(candidate) = 3.3 V, VOUT(位号期望) = 3.3 V` | 候选固定输出与原件及位号期望一致 — 依据: ME6211C33M5G-N (V14) Selection Guide P.3; TLV75533PDBVR (SBVS320D) 8.1.1 Device Nomenclature P.23 |
| 推荐输入电压上限 | **PASS** | `vin_rec_max - vin_max_v = 5.5 - 5.2 = +0.30 V` | 位号工况满足推荐工作边界 — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 推荐输入电压下限 | **PASS** | `vin_min_v - vin_rec_min = 4.6 - 1.45 = +3.15 V` | 位号工况满足推荐工作边界 — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 推荐输出电流上限 | **PASS** | `iout_max - iout_max_ma = 500 - 200 = +300.00 mA` | 位号工况满足推荐工作边界 — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 负载及输出电压对应的压差 | **PASS** | `IOUT = 500mA, −40°C ≤ TJ ≤ +125°C 3.3V ≤ VOUT < 5.0V；VIN_min - VOUT_expected = 4.6 - 3.3 = 1.3 V；可用压差 - VDO_max = 1.3 - 0.238 = +1.062 V` | 最低输入时的压差裕量满足相应负载、电压及手册保证值 — 依据: TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 使能高低电平 | **PASS** | `EN_high_min - VIH_min = 1.8 - 1 = +0.80 V；VIL_max - EN_low_max = 0.3 - 0.15 = +0.15 V` | 使能高、低两种驱动电平均满足手册阈值 — 依据: TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6; TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6 |
| 输出电容稳定性下限 | **PASS** | `COUT_effective - COUT_min = 1.4 - 0.47 = +0.93 uF；COUT_nominal - COUT_nominal_min = 2.2 - 1 = +1.20 uF` | 有效输出电容满足手册稳定性下限 — 依据: TLV75533PDBVR (SBVS320D) 4 Pin Configuration and Functions P.3; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 料号、额定值来源与工况一致性 | **PASS** | `` | 完整料号、手册版本、额定值来源及位号工况已核对 — 依据: TLV75533PDBVR (SBVS320D) 5.1 Absolute Maximum Ratings P.4; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |

## 六、提示信息
- 通用事务返回 ROLLED_BACK。其同旋角检查报告了 U1 的目标旋角变更。本变更单独立核验预先指定的 270° → 180°、编号焊盘与旧接点的重合以及真实客户端重开结果。


## 原工程与布线指纹实测

全板 15 个已接网焊盘逐一相符，走线 24 段，过孔 2 个。原件 5 个文件逐一通过 SHA-256 比对。

改前、改后布线 SHA-256 均为 `a2f2266d5ba055efddbd631f5abe523483d8923486f55383e4c76902ff307954`。

| 原工程文件 | 改前与改后相同的 SHA-256 |
| --- | --- |
| `Case3_HeldOut_Domestic_LDO_Board.eprj3` | `b07eb500de37242a0ea4eb47dc37fdc61030d48a826fd5620d364c3a6ee6d008` |
| `panel/Panel1.epan2` | `9512703ddafe1fdaf3f9503e2cad22739173a93afff0f7c90e762c51de7d4cf3` |
| `pcb/PCB1.epcb2` | `74387286054a8242314a8ab9a8dc3d177c5454483215119a9cf6fd8aeabe34dc` |
| `sch/Schematic1/P1.esch2` | `cd69929a1594321b33b9faeea4491bf459cfbd69e43f73c0b2ede42845265c58` |
| `sch/Schematic1/Schematic1.ecfg` | `1e7e8f4e88de7b9789b7e36607210040360b777585d67b34b231a0cbe3982012` |
