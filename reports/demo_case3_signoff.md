# SpecGuard-EDA 跨手册板级替代料签核报告

- **生成时间**：`2026-12-08 16:37:39`
- **签核汇总**：PASS `1` (U3) ｜ REJECT `1` (U7) ｜ MANUAL_REVIEW `0` (无)

| 位号 | 原器件 | 候选器件 | 结论 | 摘要 |
| :--- | :--- | :--- | :---: | :--- |
| `U3` | `TPS7A2033PDBVR` | `TLV75533PDBVR` | **PASS** | 该位号的全部核验项通过 |
| `U7` | `TPS7A2033PDBVR` | `TLV75533PDBVR` | **REJECT** | 越限或不兼容项 vin_rec_max |

## 位号 `U3`：`TPS7A2033PDBVR` → `TLV75533PDBVR` —— **PASS**
- **摘要**：该位号的全部核验项通过
- **工况来源**：`board_rail_5v_usb_u3`
- **关联网络**：供电 `None` ｜ 输出 `None` ｜ 使能 `None` ｜ 地 `None`
- **关联电容**：`未识别/未提供工程`

| 核验项 | 结论 | 量化公式 / 裕量 | 说明与原厂手册依据 |
| :--- | :---: | :--- | :--- |
| 封装与逐引脚功能 | **PASS** | `SOT-23-5 (DBV) / SOT-23-5 (DBV)；pin 1: IN → IN；pin 2: GND → GND；pin 3: EN → EN；pin 4: NC → NC；pin 5: OUT → OUT` | 封装及每个引脚的功能一致 — 依据: TPS7A2033PDBVR (SBVS338H) PACKAGE OPTION ADDENDUM P.45; TPS7A2033PDBVR (SBVS338H) 4 Pin Configuration and Functions P.4; TLV75533PDBVR (SBVS320D) PACKAGE OPTION ADDENDUM P.28; TLV75533PDBVR (SBVS320D) 4 Pin Configuration and Functions P.3 |
| 固定输出电压 | **PASS** | `VOUT(candidate) = 3.3 V, VOUT(原器件) = 3.3 V；VOUT(candidate) = 3.3 V, VOUT(位号期望) = 3.3 V` | 候选固定输出与原件及位号期望一致 — 依据: TPS7A2033PDBVR (SBVS338H) 8.1.1 Device Nomenclature P.33; TLV75533PDBVR (SBVS320D) 8.1.1 Device Nomenclature P.23 |
| 推荐输入电压上限 | **PASS** | `vin_rec_max - vin_max_v = 5.5 - 5.25 = +0.25 V` | 位号工况满足推荐工作边界 — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 推荐输入电压下限 | **PASS** | `vin_min_v - vin_rec_min = 4.5 - 1.45 = +3.05 V` | 位号工况满足推荐工作边界 — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 推荐输出电流上限 | **PASS** | `iout_max - iout_max_ma = 500 - 220 = +280.00 mA` | 位号工况满足推荐工作边界 — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 负载及输出电压对应的压差 | **PASS** | `IOUT = 500mA, −40°C ≤ TJ ≤ +125°C 3.3V ≤ VOUT < 5.0V；VIN_min - VOUT_expected = 4.5 - 3.3 = 1.2 V；可用压差 - VDO_max = 1.2 - 0.238 = +0.962 V` | 最低输入时的压差裕量满足相应负载、电压及手册保证值 — 依据: TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 使能高低电平 | **PASS** | `EN_high_min - VIH_min = 1.8 - 1 = +0.80 V；VIL_max - EN_low_max = 0.3 - 0.15 = +0.15 V` | 使能高、低两种驱动电平均满足手册阈值 — 依据: TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6; TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6 |
| 输出电容稳定性下限 | **PASS** | `COUT_effective - COUT_min = 1.4 - 0.47 = +0.93 uF；COUT_nominal - COUT_nominal_min = 2.2 - 1 = +1.20 uF` | 有效输出电容满足手册稳定性下限 — 依据: TLV75533PDBVR (SBVS320D) 4 Pin Configuration and Functions P.3; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 料号、额定值来源与工况一致性 | **PASS** | `` | 完整料号、手册版本、额定值来源及位号工况已核对 — 依据: TLV75533PDBVR (SBVS320D) 5.1 Absolute Maximum Ratings P.4; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |

## 位号 `U7`：`TPS7A2033PDBVR` → `TLV75533PDBVR` —— **REJECT**
- **摘要**：越限或不兼容项 vin_rec_max
- **工况来源**：`board_rail_5v8_aux_u7`
- **关联网络**：供电 `None` ｜ 输出 `None` ｜ 使能 `None` ｜ 地 `None`
- **关联电容**：`未识别/未提供工程`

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
