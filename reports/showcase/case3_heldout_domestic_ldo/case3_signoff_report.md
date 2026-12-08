# Case 3 留出国产 LDO 板（微盟 ME6211C33M5G-N）独立泛化复测报告

- **生成时间**：`2026-12-08 18:10:17`
- **关联工程**：`D:\JLC-AI-Competition\SpecGuard-EDA\cases\Case3_HeldOut_Domestic_LDO_Board`
- **签核汇总**：PASS `1` (U1) ｜ REJECT `1` (U1) ｜ MANUAL_REVIEW `1` (U1)

| 位号 | 原器件 | 候选器件 | 结论 | 摘要 |
| :--- | :--- | :--- | :---: | :--- |
| `U1` | `ME6211C33M5G-N` | `TLV75533PDBVR` | **PASS** | 该位号的全部核验项通过 |
| `U1` | `ME6211C33M5G-N` | `TLV75533PDBVR` | **REJECT** | 越限或不兼容项 vin_rec_max |
| `U1` | `TLV75533PDBVR` | `ME6211C33M5G-N` | **MANUAL_REVIEW** | 待补证项 vin_rec_min、iout_max、dropout、en_threshold、cout_stability、datasheet_evidence |

## 位号 `U1`：`ME6211C33M5G-N` → `TLV75533PDBVR` —— **PASS**
- **摘要**：该位号的全部核验项通过
- **工况来源**：`case3_heldout_5v20_rail`
- **关联网络**：供电 `VIN_5V` ｜ 输出 `VDD_3V3` ｜ 使能 `EN` ｜ 地 `GND`
- **关联电容**：`C1, C2`

| 核验项 | 结论 | 量化公式 / 裕量 | 说明与原厂手册依据 |
| :--- | :---: | :--- | :--- |
| 封装与逐引脚功能 | **PASS** | `SOT-23-5 / SOT-23-5 (DBV)；pin 1: IN → IN；pin 2: GND → GND；pin 3: EN → EN；pin 4: NC → NC；pin 5: OUT → OUT` | 封装及每个引脚的功能一致 — 依据: ME6211C33M5G-N (V14) Pin Configuration P.4; ME6211C33M5G-N (V14) Pin Configuration P.4; TLV75533PDBVR (SBVS320D) PACKAGE OPTION ADDENDUM P.28; TLV75533PDBVR (SBVS320D) 4 Pin Configuration and Functions P.3 |
| 固定输出电压 | **PASS** | `VOUT(candidate) = 3.3 V, VOUT(原器件) = 3.3 V；VOUT(candidate) = 3.3 V, VOUT(位号期望) = 3.3 V` | 候选固定输出与原件及位号期望一致 — 依据: ME6211C33M5G-N (V14) Selection Guide P.3; TLV75533PDBVR (SBVS320D) 8.1.1 Device Nomenclature P.23 |
| 推荐输入电压上限 | **PASS** | `vin_rec_max - vin_max_v = 5.5 - 5.2 = +0.30 V` | 位号工况满足推荐工作边界 — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 推荐输入电压下限 | **PASS** | `vin_min_v - vin_rec_min = 4.6 - 1.45 = +3.15 V` | 位号工况满足推荐工作边界 — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 推荐输出电流上限 | **PASS** | `iout_max - iout_max_ma = 500 - 200 = +300.00 mA` | 位号工况满足推荐工作边界 — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 负载及输出电压对应的压差 | **PASS** | `IOUT = 500mA, −40°C ≤ TJ ≤ +125°C 3.3V ≤ VOUT < 5.0V；VIN_min - VOUT_expected = 4.6 - 3.3 = 1.3 V；可用压差 - VDO_max = 1.3 - 0.238 = +1.062 V` | 最低输入时的压差裕量满足相应负载、电压及手册保证值 — 依据: TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 使能高低电平 | **PASS** | `EN_high_min - VIH_min = 1.8 - 1 = +0.80 V；VIL_max - EN_low_max = 0.3 - 0.15 = +0.15 V` | 使能高、低两种驱动电平均满足手册阈值 — 依据: TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6; TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6 |
| 输出电容稳定性下限 | **PASS** | `COUT_effective - COUT_min = 1.4 - 0.47 = +0.93 uF；COUT_nominal - COUT_nominal_min = 2.2 - 1 = +1.20 uF` | 有效输出电容满足手册稳定性下限 — 依据: TLV75533PDBVR (SBVS320D) 4 Pin Configuration and Functions P.3; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 料号、额定值来源与工况一致性 | **PASS** | `` | 完整料号、手册版本、额定值来源及位号工况已核对 — 依据: TLV75533PDBVR (SBVS320D) 5.1 Absolute Maximum Ratings P.4; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |

## 位号 `U1`：`ME6211C33M5G-N` → `TLV75533PDBVR` —— **REJECT**
- **摘要**：越限或不兼容项 vin_rec_max
- **工况来源**：`case3_heldout_5v75_surge`
- **关联网络**：供电 `VIN_5V` ｜ 输出 `VDD_3V3` ｜ 使能 `EN` ｜ 地 `GND`
- **关联电容**：`C1, C2`

| 核验项 | 结论 | 量化公式 / 裕量 | 说明与原厂手册依据 |
| :--- | :---: | :--- | :--- |
| 封装与逐引脚功能 | **PASS** | `SOT-23-5 / SOT-23-5 (DBV)；pin 1: IN → IN；pin 2: GND → GND；pin 3: EN → EN；pin 4: NC → NC；pin 5: OUT → OUT` | 封装及每个引脚的功能一致 — 依据: ME6211C33M5G-N (V14) Pin Configuration P.4; ME6211C33M5G-N (V14) Pin Configuration P.4; TLV75533PDBVR (SBVS320D) PACKAGE OPTION ADDENDUM P.28; TLV75533PDBVR (SBVS320D) 4 Pin Configuration and Functions P.3 |
| 固定输出电压 | **PASS** | `VOUT(candidate) = 3.3 V, VOUT(原器件) = 3.3 V；VOUT(candidate) = 3.3 V, VOUT(位号期望) = 3.3 V` | 候选固定输出与原件及位号期望一致 — 依据: ME6211C33M5G-N (V14) Selection Guide P.3; TLV75533PDBVR (SBVS320D) 8.1.1 Device Nomenclature P.23 |
| 推荐输入电压上限 | **REJECT** | `vin_rec_max - vin_max_v = 5.5 - 5.75 = -0.25 V` | vin_max_v 超出推荐工作上限。虽未超绝对最大值，但已违反推荐工作上限（绝对最大值 6.0 V，推荐上限 5.5 V） — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4; TLV75533PDBVR (SBVS320D) 5.1 Absolute Maximum Ratings P.4 |
| 推荐输入电压下限 | **PASS** | `vin_min_v - vin_rec_min = 4.6 - 1.45 = +3.15 V` | 位号工况满足推荐工作边界 — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 推荐输出电流上限 | **PASS** | `iout_max - iout_max_ma = 500 - 200 = +300.00 mA` | 位号工况满足推荐工作边界 — 依据: TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 负载及输出电压对应的压差 | **PASS** | `IOUT = 500mA, −40°C ≤ TJ ≤ +125°C 3.3V ≤ VOUT < 5.0V；VIN_min - VOUT_expected = 4.6 - 3.3 = 1.3 V；可用压差 - VDO_max = 1.3 - 0.238 = +1.062 V` | 最低输入时的压差裕量满足相应负载、电压及手册保证值 — 依据: TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 使能高低电平 | **PASS** | `EN_high_min - VIH_min = 1.8 - 1 = +0.80 V；VIL_max - EN_low_max = 0.3 - 0.15 = +0.15 V` | 使能高、低两种驱动电平均满足手册阈值 — 依据: TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6; TLV75533PDBVR (SBVS320D) 5.5 Electrical Characteristics (continued) P.6 |
| 输出电容稳定性下限 | **PASS** | `COUT_effective - COUT_min = 1.4 - 0.47 = +0.93 uF；COUT_nominal - COUT_nominal_min = 2.2 - 1 = +1.20 uF` | 有效输出电容满足手册稳定性下限 — 依据: TLV75533PDBVR (SBVS320D) 4 Pin Configuration and Functions P.3; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |
| 料号、额定值来源与工况一致性 | **PASS** | `` | 完整料号、手册版本、额定值来源及位号工况已核对 — 依据: TLV75533PDBVR (SBVS320D) 5.1 Absolute Maximum Ratings P.4; TLV75533PDBVR (SBVS320D) 5.3 Recommended Operating Conditions P.4 |

## 位号 `U1`：`TLV75533PDBVR` → `ME6211C33M5G-N` —— **MANUAL_REVIEW**
- **摘要**：待补证项 vin_rec_min、iout_max、dropout、en_threshold、cout_stability、datasheet_evidence
- **工况来源**：`case3_heldout_5v20_rail`
- **关联网络**：供电 `VIN_5V` ｜ 输出 `VDD_3V3` ｜ 使能 `EN` ｜ 地 `GND`
- **关联电容**：`C1, C2`

| 核验项 | 结论 | 量化公式 / 裕量 | 说明与原厂手册依据 |
| :--- | :---: | :--- | :--- |
| 封装与逐引脚功能 | **PASS** | `SOT-23-5 (DBV) / SOT-23-5；pin 1: IN → IN；pin 2: GND → GND；pin 3: EN → EN；pin 4: NC → NC；pin 5: OUT → OUT` | 封装及每个引脚的功能一致 — 依据: TLV75533PDBVR (SBVS320D) PACKAGE OPTION ADDENDUM P.28; TLV75533PDBVR (SBVS320D) 4 Pin Configuration and Functions P.3; ME6211C33M5G-N (V14) Pin Configuration P.4; ME6211C33M5G-N (V14) Pin Configuration P.4 |
| 固定输出电压 | **PASS** | `VOUT(candidate) = 3.3 V, VOUT(原器件) = 3.3 V；VOUT(candidate) = 3.3 V, VOUT(位号期望) = 3.3 V` | 候选固定输出与原件及位号期望一致 — 依据: TLV75533PDBVR (SBVS320D) 8.1.1 Device Nomenclature P.23; ME6211C33M5G-N (V14) Selection Guide P.3 |
| 推荐输入电压上限 | **PASS** | `vin_rec_max - vin_max_v = 6 - 5.2 = +0.80 V` | 位号工况满足推荐工作边界 — 依据: ME6211C33M5G-N (V14) Recommended Operating Conditions P.1 |
| 推荐输入电压下限 | **MANUAL_REVIEW** | `` | 缺少 ME6211C33M5G-N 的 vin_rec_min [缺证: candidate.vin_rec_min] |
| 推荐输出电流上限 | **MANUAL_REVIEW** | `` | 缺少 ME6211C33M5G-N 的 iout_max [缺证: candidate.iout_max] |
| 负载及输出电压对应的压差 | **MANUAL_REVIEW** | `IOUT = 100mA；VIN_min - VOUT_expected = 4.6 - 3.3 = 1.3 V` | 手册仅给出典型压差，缺少保证最大值。手册测试电流 100 mA 低于板上 200 mA [缺证: candidate.dropout_v.guaranteed_max, candidate.dropout_v.test_current] — 依据: ME6211C33M5G-N (V14) Features P.1 |
| 使能高低电平 | **MANUAL_REVIEW** | `` | 缺少 ME6211C33M5G-N 的 ven_ih_min。缺少 ME6211C33M5G-N 的 ven_il_max [缺证: candidate.ven_ih_min, candidate.ven_il_max] |
| 输出电容稳定性下限 | **MANUAL_REVIEW** | `` | 缺少 ME6211C33M5G-N 的 cout_min_uf [缺证: candidate.cout_min_uf] |
| 料号、额定值来源与工况一致性 | **MANUAL_REVIEW** | `` | 缺少 ME6211C33M5G-N 的 tj_min。缺少 ME6211C33M5G-N 的 tj_max [缺证: candidate.tj_min, candidate.tj_max] — 依据: ME6211C33M5G-N (V14) Absolute Maximum Ratings P.5 |
