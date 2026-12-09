# SpecGuard-EDA 多厂商候选器件横向比选

原器件 TPS7A2033PDBVR · LDO

**SELECTIVE_BOM_SPLIT**　按位号拆分 BOM。U3 替换为 TLV75533PDBVR。U7 保留原件 TPS7A2033PDBVR。按缺证清单复核 U7 的 AP2112K-3.3TRG1。

先按通过数降序、拒绝数升序、待复核数升序，再依次比较 vin_rec_max（V）、thermal_tj（°C）。每项取通过位号中有该项数据的最小裕量，裕量大的优先，缺测项排后。同分按料号字母序。

## 多厂商候选 × 位号矩阵

| 排名 | 厂商 | 候选料号 | U3 | U7 | 通过位号最小裕量 |
| --- | --- | --- | --- | --- | --- |
| 1 | Texas Instruments | TLV75533PDBVR | PASS | REJECT | vin_rec_max +0.25 V |
| 2 | Diodes Incorporated | AP2112K-3.3TRG1 | MANUAL_REVIEW | MANUAL_REVIEW | — |
| 3 | Microne | ME6211C33M5G-N | MANUAL_REVIEW | MANUAL_REVIEW | — |
| 4 | Richtek | RT9193-33GB | REJECT | REJECT | — |
| 5 | Texas Instruments | TPS7A0233PDBVR | REJECT | REJECT | — |

## 逐位号推荐

| 位号 | 动作 | 料号 | 工程依据 | 待补证项 |
| --- | --- | --- | --- | --- |
| U3 | REPLACE | TLV75533PDBVR | 签核通过。关键裕量为 vin_rec_max +0.25 V。 | — |
| U7 | VERIFY_MISSING_EVIDENCE | AP2112K-3.3TRG1 | 保留原件，优先补齐 3 项证据后复核。 | candidate.cout_min_uf、candidate.tj_max、candidate.tj_min |

## 瓶颈项与关键裕量依据

| 候选料号 | 位号 | 核验项 | 状态 | 原因、公式与缺证项 | 手册依据 |
| --- | --- | --- | --- | --- | --- |
| TLV75533PDBVR | U3 | thermal_tj | 待核验 | 未填环境温度上限，仅完成 9 项电气初筛。按手册热阻反推最高允许环温仅 25.86 °C，量产前必须补齐板级最高环温。 | — |
| TLV75533PDBVR | U3 | vin_rec_max | PASS | 位号工况满足推荐工作边界 · vin_rec_max - vin_max_v = 5.5 - 5.25 = +0.25 V | tlv755p.pdf · SBVS320D · 5.3 Recommended Operating Conditions P.4 |
| TLV75533PDBVR | U7 | thermal_tj | 待核验 | 未填环境温度上限，仅完成 9 项电气初筛。按手册热阻反推最高允许环温仅 -2.10 °C，量产前必须补齐板级最高环温。 | — |
| TLV75533PDBVR | U7 | vin_rec_max | REJECT | vin_max_v 超出推荐工作上限。虽未超绝对最大值，但已违反推荐工作上限（绝对最大值 6.0 V，推荐上限 5.5 V） · vin_rec_max - vin_max_v = 5.5 - 5.8 = -0.30 V | tlv755p.pdf · SBVS320D · 5.3 Recommended Operating Conditions P.4 / tlv755p.pdf · SBVS320D · 5.1 Absolute Maximum Ratings P.4 |
| AP2112K-3.3TRG1 | U3 | thermal_tj | 待核验 | 未填环境温度上限，仅完成 9 项电气初筛。缺少反推允许环温所需的工况或手册参数，量产前必须补齐板级最高环温。 | — |
| AP2112K-3.3TRG1 | U3 | vin_rec_max | PASS | 位号工况满足推荐工作边界 · vin_rec_max - vin_max_v = 6 - 5.25 = +0.75 V | ap2112.pdf · DS39724 Rev. 2 - 2 · Recommended Operating Conditions P.3 |
| AP2112K-3.3TRG1 | U3 | cout_stability | MANUAL_REVIEW | 缺少 AP2112K-3.3TRG1 的 cout_min_uf · candidate.cout_min_uf | 待补 |
| AP2112K-3.3TRG1 | U3 | datasheet_evidence | MANUAL_REVIEW | 缺少 AP2112K-3.3TRG1 的 tj_min。缺少 AP2112K-3.3TRG1 的 tj_max · candidate.tj_min、candidate.tj_max | ap2112.pdf · DS39724 Rev. 2 - 2 · Absolute Maximum Ratings (Note 5) P.3 |
| AP2112K-3.3TRG1 | U7 | thermal_tj | 待核验 | 未填环境温度上限，仅完成 9 项电气初筛。缺少反推允许环温所需的工况或手册参数，量产前必须补齐板级最高环温。 | — |
| AP2112K-3.3TRG1 | U7 | vin_rec_max | PASS | 位号工况满足推荐工作边界 · vin_rec_max - vin_max_v = 6 - 5.8 = +0.20 V | ap2112.pdf · DS39724 Rev. 2 - 2 · Recommended Operating Conditions P.3 |
| AP2112K-3.3TRG1 | U7 | cout_stability | MANUAL_REVIEW | 缺少 AP2112K-3.3TRG1 的 cout_min_uf · candidate.cout_min_uf | 待补 |
| AP2112K-3.3TRG1 | U7 | datasheet_evidence | MANUAL_REVIEW | 缺少 AP2112K-3.3TRG1 的 tj_min。缺少 AP2112K-3.3TRG1 的 tj_max · candidate.tj_min、candidate.tj_max | ap2112.pdf · DS39724 Rev. 2 - 2 · Absolute Maximum Ratings (Note 5) P.3 |
| ME6211C33M5G-N | U3 | thermal_tj | 待核验 | 未填环境温度上限，仅完成 9 项电气初筛。缺少反推允许环温所需的工况或手册参数，量产前必须补齐板级最高环温。 | — |
| ME6211C33M5G-N | U3 | vin_rec_max | PASS | 位号工况满足推荐工作边界 · vin_rec_max - vin_max_v = 6 - 5.25 = +0.75 V | me6211.pdf · V14 · Features P.1 |
| ME6211C33M5G-N | U3 | iout_max | MANUAL_REVIEW | iout_max 的引文未来自对应额定值表（Electrical Characteristics） · candidate.iout_max | me6211.pdf · V14 · Electrical Characteristics P.8 |
| ME6211C33M5G-N | U3 | dropout | MANUAL_REVIEW | 手册仅给出典型压差，缺少保证最大值。手册测试电流 200 mA 低于板上 220 mA。缺少 ME6211C33M5G-N 的 tj_min。缺少 ME6211C33M5G-N 的 tj_max。压差温度条件未覆盖推荐结温范围，需补充板上结温证据 · IOUT =200mA, Ta=25OC；VIN_min - VOUT_expected = 4.5 - 3.3 = 1.2 V · candidate.dropout_v.guaranteed_max、candidate.dropout_v.test_current、candidate.tj_min、candidate.tj_max、candidate.dropout_v.test_temperature | me6211.pdf · V14 · Electrical Characteristics P.8 |
| ME6211C33M5G-N | U3 | cout_stability | MANUAL_REVIEW | 缺少 ME6211C33M5G-N 的 cout_min_uf · candidate.cout_min_uf | 待补 |
| ME6211C33M5G-N | U3 | datasheet_evidence | MANUAL_REVIEW | 缺少 ME6211C33M5G-N 的 tj_min。缺少 ME6211C33M5G-N 的 tj_max · candidate.tj_min、candidate.tj_max | me6211.pdf · V14 · Absolute Maximum Ratings P.5 |
| ME6211C33M5G-N | U7 | thermal_tj | 待核验 | 未填环境温度上限，仅完成 9 项电气初筛。缺少反推允许环温所需的工况或手册参数，量产前必须补齐板级最高环温。 | — |
| ME6211C33M5G-N | U7 | vin_rec_max | PASS | 位号工况满足推荐工作边界 · vin_rec_max - vin_max_v = 6 - 5.8 = +0.20 V | me6211.pdf · V14 · Features P.1 |
| ME6211C33M5G-N | U7 | iout_max | MANUAL_REVIEW | iout_max 的引文未来自对应额定值表（Electrical Characteristics） · candidate.iout_max | me6211.pdf · V14 · Electrical Characteristics P.8 |
| ME6211C33M5G-N | U7 | dropout | MANUAL_REVIEW | 手册仅给出典型压差，缺少保证最大值。手册测试电流 200 mA 低于板上 220 mA。缺少 ME6211C33M5G-N 的 tj_min。缺少 ME6211C33M5G-N 的 tj_max。压差温度条件未覆盖推荐结温范围，需补充板上结温证据 · IOUT =200mA, Ta=25OC；VIN_min - VOUT_expected = 4.5 - 3.3 = 1.2 V · candidate.dropout_v.guaranteed_max、candidate.dropout_v.test_current、candidate.tj_min、candidate.tj_max、candidate.dropout_v.test_temperature | me6211.pdf · V14 · Electrical Characteristics P.8 |
| ME6211C33M5G-N | U7 | cout_stability | MANUAL_REVIEW | 缺少 ME6211C33M5G-N 的 cout_min_uf · candidate.cout_min_uf | 待补 |
| ME6211C33M5G-N | U7 | datasheet_evidence | MANUAL_REVIEW | 缺少 ME6211C33M5G-N 的 tj_min。缺少 ME6211C33M5G-N 的 tj_max · candidate.tj_min、candidate.tj_max | me6211.pdf · V14 · Absolute Maximum Ratings P.5 |
| RT9193-33GB | U3 | thermal_tj | 待核验 | 未填环境温度上限，仅完成 9 项电气初筛。按手册热阻反推最高允许环温仅 17.75 °C，量产前必须补齐板级最高环温。 | — |
| RT9193-33GB | U3 | pinout_package | REJECT | 引脚 4 功能不兼容（NC → BP） · SOT-23-5 (DBV) / SOT-23-5；pin 1: IN → IN；pin 2: GND → GND；pin 3: EN → EN；pin 4: NC → BP；pin 5: OUT → OUT | tps7a20.pdf · SBVS338H · PACKAGE OPTION ADDENDUM P.45 / tps7a20.pdf · SBVS338H · 4 Pin Configuration and Functions P.4 / rt9193.pdf · DS9193-18 · Ordering Information P.1 / rt9193.pdf · DS9193-18 · Pin Configuration P.2 |
| RT9193-33GB | U3 | vin_rec_max | PASS | 位号工况满足推荐工作边界 · vin_rec_max - vin_max_v = 5.5 - 5.25 = +0.25 V | rt9193.pdf · DS9193-18 · Recommended Operating Conditions (Note 4) P.3 |
| RT9193-33GB | U3 | dropout | MANUAL_REVIEW | 压差温度条件未覆盖推荐结温范围，需补充板上结温证据 · IOUT = 300mA, VOUT &gt; 2.8V, TA = 25°C；VIN_min - VOUT_expected = 4.5 - 3.3 = 1.2 V · candidate.dropout_v.test_temperature | rt9193.pdf · DS9193-18 · Electrical Characteristics P.3 / rt9193.pdf · DS9193-18 · Recommended Operating Conditions (Note 4) P.3 |
| RT9193-33GB | U3 | cout_stability | MANUAL_REVIEW | 缺少 RT9193-33GB 的 cout_min_uf · COUT_nominal - COUT_nominal_min = 2.2 - 1 = +1.20 uF · candidate.cout_min_uf | rt9193.pdf · DS9193-18 · Features P.1 |
| RT9193-33GB | U7 | thermal_tj | 待核验 | 未填环境温度上限，仅完成 9 项电气初筛。按手册热阻反推最高允许环温仅 -12.50 °C，量产前必须补齐板级最高环温。 | — |
| RT9193-33GB | U7 | pinout_package | REJECT | 引脚 4 功能不兼容（NC → BP） · SOT-23-5 (DBV) / SOT-23-5；pin 1: IN → IN；pin 2: GND → GND；pin 3: EN → EN；pin 4: NC → BP；pin 5: OUT → OUT | tps7a20.pdf · SBVS338H · PACKAGE OPTION ADDENDUM P.45 / tps7a20.pdf · SBVS338H · 4 Pin Configuration and Functions P.4 / rt9193.pdf · DS9193-18 · Ordering Information P.1 / rt9193.pdf · DS9193-18 · Pin Configuration P.2 |
| RT9193-33GB | U7 | vin_rec_max | REJECT | vin_max_v 超出推荐工作上限。虽未超绝对最大值，但已违反推荐工作上限（绝对最大值 6.0 V，推荐上限 5.5 V） · vin_rec_max - vin_max_v = 5.5 - 5.8 = -0.30 V | rt9193.pdf · DS9193-18 · Recommended Operating Conditions (Note 4) P.3 / rt9193.pdf · DS9193-18 · Absolute Maximum Ratings (Note 1) P.3 |
| RT9193-33GB | U7 | dropout | MANUAL_REVIEW | 压差温度条件未覆盖推荐结温范围，需补充板上结温证据 · IOUT = 300mA, VOUT &gt; 2.8V, TA = 25°C；VIN_min - VOUT_expected = 4.5 - 3.3 = 1.2 V · candidate.dropout_v.test_temperature | rt9193.pdf · DS9193-18 · Electrical Characteristics P.3 / rt9193.pdf · DS9193-18 · Recommended Operating Conditions (Note 4) P.3 |
| RT9193-33GB | U7 | cout_stability | MANUAL_REVIEW | 缺少 RT9193-33GB 的 cout_min_uf · COUT_nominal - COUT_nominal_min = 2.2 - 1 = +1.20 uF · candidate.cout_min_uf | rt9193.pdf · DS9193-18 · Features P.1 |
| TPS7A0233PDBVR | U3 | thermal_tj | 待核验 | 未填环境温度上限，仅完成 9 项电气初筛。按手册热阻反推最高允许环温仅 46.96 °C，量产前必须补齐板级最高环温。 | — |
| TPS7A0233PDBVR | U3 | vin_rec_max | PASS | 位号工况满足推荐工作边界 · vin_rec_max - vin_max_v = 6 - 5.25 = +0.75 V | tps7a02.pdf · SBVS277C · 6.3 Recommended Operating Conditions P.5 |
| TPS7A0233PDBVR | U3 | iout_max | REJECT | iout_max_ma 超出推荐工作上限 · iout_max - iout_max_ma = 200 - 220 = -20.00 mA | tps7a02.pdf · SBVS277C · 6.3 Recommended Operating Conditions P.5 |
| TPS7A0233PDBVR | U3 | dropout | MANUAL_REVIEW | 手册测试电流 200 mA 低于板上 220 mA · TJ = –40°C to +125°C 3.3 V ≤ VOUT ≤ 5.0 V, Dropout is measured by ramping VIN down until VOUT = VOUT (nom) x 95%, with IOUT = 200 mA.；VIN_min - VOUT_expected = 4.5 - 3.3 = 1.2 V · candidate.dropout_v.test_current | tps7a02.pdf · SBVS277C · 6.5 Electrical Characteristics P.6 / tps7a02.pdf · SBVS277C · 6.3 Recommended Operating Conditions P.5 |
| TPS7A0233PDBVR | U7 | thermal_tj | 待核验 | 未填环境温度上限，仅完成 9 项电气初筛。按手册热阻反推最高允许环温仅 24.96 °C，量产前必须补齐板级最高环温。 | — |
| TPS7A0233PDBVR | U7 | vin_rec_max | PASS | 位号工况满足推荐工作边界 · vin_rec_max - vin_max_v = 6 - 5.8 = +0.20 V | tps7a02.pdf · SBVS277C · 6.3 Recommended Operating Conditions P.5 |
| TPS7A0233PDBVR | U7 | iout_max | REJECT | iout_max_ma 超出推荐工作上限 · iout_max - iout_max_ma = 200 - 220 = -20.00 mA | tps7a02.pdf · SBVS277C · 6.3 Recommended Operating Conditions P.5 |
| TPS7A0233PDBVR | U7 | dropout | MANUAL_REVIEW | 手册测试电流 200 mA 低于板上 220 mA · TJ = –40°C to +125°C 3.3 V ≤ VOUT ≤ 5.0 V, Dropout is measured by ramping VIN down until VOUT = VOUT (nom) x 95%, with IOUT = 200 mA.；VIN_min - VOUT_expected = 4.5 - 3.3 = 1.2 V · candidate.dropout_v.test_current | tps7a02.pdf · SBVS277C · 6.5 Electrical Characteristics P.6 / tps7a02.pdf · SBVS277C · 6.3 Recommended Operating Conditions P.5 |

SpecGuard-EDA · #嘉立创EDA AI生态热身赛
