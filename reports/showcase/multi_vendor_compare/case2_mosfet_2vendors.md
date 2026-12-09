# SpecGuard-EDA 多厂商候选器件横向比选

原器件 AO3400A · MOSFET

**MANUAL_REVIEW_REQUIRED**　Q1、Q2 保留原件 AO3400A。按缺证清单复核 Q1 的 Si2302CDS-T1-GE3。

先按通过数降序、拒绝数升序、待复核数升序，再依次比较 vds_max（V）、pd_loss（W）。每项取通过位号中有该项数据的最小裕量，裕量大的优先，缺测项排后。若仍同分，比较待复核位号已通过电气项的最小裕量。待复核位号保留原件。同分按料号字母序。

## 多厂商候选 × 位号矩阵

| 排名 | 厂商 | 候选料号 | Q1 | Q2 | 通过位号最小裕量 | 待复核位号已通过电气项裕量 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | Diodes Incorporated | DMG2302U | MANUAL_REVIEW | REJECT | — | vds_max +8 V、pd_loss +0.6272 W |
| 2 | Vishay Siliconix | Si2302CDS-T1-GE3 | MANUAL_REVIEW | REJECT | — | vds_max +8 V、pd_loss +0.602 W |

## 逐位号推荐

| 位号 | 动作 | 料号 | 工程依据 | 待补证项 |
| --- | --- | --- | --- | --- |
| Q1 | VERIFY_MISSING_EVIDENCE | Si2302CDS-T1-GE3 | 保留原件，优先补齐 1 项证据后复核。 | original.pinout |
| Q2 | KEEP_ORIGINAL | AO3400A | 全部候选均有越限或不兼容项。DMG2302U（vds_max），Si2302CDS-T1-GE3（vds_max）。 | — |

## 瓶颈项与关键裕量依据

| 候选料号 | 位号 | 核验项 | 状态 | 原因、公式与缺证项 | 手册依据 |
| --- | --- | --- | --- | --- | --- |
| DMG2302U | Q1 | ID / PD 环温降额 | 待核验 | 按 25 °C 额定值核算，未做高温降额核验 | — |
| DMG2302U | Q1 | pinout_package | MANUAL_REVIEW | 缺少封装或引脚定义：original.pinout, candidate.pinout · SOT-23-3 / SOT-23-3 · original.pinout、candidate.pinout | ao3400a.pdf · Rev 3.1 · Package / Pin Configuration P.1 / dmg2302u.pdf · DS31838 Rev. 5 - 3 · Package / Pin Configuration P.1 |
| DMG2302U | Q1 | vds_max | PASS | 满足额定上限 · vds_max - vds_max_v = 20 - 12 = +8.00 V | dmg2302u.pdf · DS31838 Rev. 5 - 3 · Absolute Maximum Ratings P.2 |
| DMG2302U | Q1 | rds_on_power | PASS | 导通损耗在额定上限内。PD_max = 0.8 W @ TA = 25 °C。手册散热测试条件（Device mounted on FR-4 PCB, with minimum recommended pad layout.），板级散热须另核。RDS(on)_max @ VGS=2.5 V 的手册测试温度为 TA = +25°C。 · Pd_est = 1.2² × 120 mΩ (@ VGS=2.5 V) = 0.1728 W；PD_limit - I²·RDS(on) = 0.8 - 0.1728 = +0.6272 W | dmg2302u.pdf · DS31838 Rev. 5 - 3 · Electrical Characteristics / RDS(on) P.2 / dmg2302u.pdf · DS31838 Rev. 5 - 3 · Thermal Characteristics P.2 / dmg2302u.pdf · DS31838 Rev. 5 - 3 · Ratings / mounting conditions P.2 |
| DMG2302U | Q2 | ID / PD 环温降额 | 待核验 | 按 25 °C 额定值核算，未做高温降额核验 | — |
| DMG2302U | Q2 | pinout_package | MANUAL_REVIEW | 缺少封装或引脚定义：original.pinout, candidate.pinout · SOT-23-3 / SOT-23-3 · original.pinout、candidate.pinout | ao3400a.pdf · Rev 3.1 · Package / Pin Configuration P.1 / dmg2302u.pdf · DS31838 Rev. 5 - 3 · Package / Pin Configuration P.1 |
| DMG2302U | Q2 | vds_max | REJECT | vds_max_v (24 V) 超出候选额定上限 20 V · vds_max - vds_max_v = 20 - 24 = -4.00 V | dmg2302u.pdf · DS31838 Rev. 5 - 3 · Absolute Maximum Ratings P.2 |
| DMG2302U | Q2 | rds_on_power | PASS | 导通损耗在额定上限内。PD_max = 0.8 W @ TA = 25 °C。手册散热测试条件（Device mounted on FR-4 PCB, with minimum recommended pad layout.），板级散热须另核。RDS(on)_max @ VGS=2.5 V 的手册测试温度为 TA = +25°C。 · Pd_est = 1.2² × 120 mΩ (@ VGS=2.5 V) = 0.1728 W；PD_limit - I²·RDS(on) = 0.8 - 0.1728 = +0.6272 W | dmg2302u.pdf · DS31838 Rev. 5 - 3 · Electrical Characteristics / RDS(on) P.2 / dmg2302u.pdf · DS31838 Rev. 5 - 3 · Thermal Characteristics P.2 / dmg2302u.pdf · DS31838 Rev. 5 - 3 · Ratings / mounting conditions P.2 |
| Si2302CDS-T1-GE3 | Q1 | ID / PD 环温降额 | 待核验 | 按 25 °C 额定值核算，未做高温降额核验 | — |
| Si2302CDS-T1-GE3 | Q1 | pinout_package | MANUAL_REVIEW | 缺少封装或引脚定义：original.pinout · SOT-23-3 / SOT-23-3 · original.pinout | ao3400a.pdf · Rev 3.1 · Package / Pin Configuration P.1 / si2302cds.pdf · S12-2336-Rev. D · Package / Pin Configuration P.1 / si2302cds.pdf · S12-2336-Rev. D · Package / numbered pin configuration P.1 |
| Si2302CDS-T1-GE3 | Q1 | vds_max | PASS | 满足额定上限 · vds_max - vds_max_v = 20 - 12 = +8.00 V | si2302cds.pdf · S12-2336-Rev. D · Electrical Characteristics P.1 |
| Si2302CDS-T1-GE3 | Q1 | rds_on_power | PASS | 导通损耗在额定上限内。PD_max = 0.71 W @ TA = 25 °C。手册散热测试条件（Surface mounted on 1" x 1" FR4 board），板级散热须另核。RDS(on)_max @ VGS=2.5 V 的手册测试温度为 TA = 25 °C。 · Pd_est = 1.2² × 75 mΩ (@ VGS=2.5 V) = 0.108 W；PD_limit - I²·RDS(on) = 0.71 - 0.108 = +0.602 W | si2302cds.pdf · S12-2336-Rev. D · Electrical Characteristics / RDS(on) P.2 / si2302cds.pdf · S12-2336-Rev. D · Maximum Ratings P.1 / si2302cds.pdf · S12-2336-Rev. D · Ratings / mounting conditions P.1 |
| Si2302CDS-T1-GE3 | Q2 | ID / PD 环温降额 | 待核验 | 按 25 °C 额定值核算，未做高温降额核验 | — |
| Si2302CDS-T1-GE3 | Q2 | pinout_package | MANUAL_REVIEW | 缺少封装或引脚定义：original.pinout · SOT-23-3 / SOT-23-3 · original.pinout | ao3400a.pdf · Rev 3.1 · Package / Pin Configuration P.1 / si2302cds.pdf · S12-2336-Rev. D · Package / Pin Configuration P.1 / si2302cds.pdf · S12-2336-Rev. D · Package / numbered pin configuration P.1 |
| Si2302CDS-T1-GE3 | Q2 | vds_max | REJECT | vds_max_v (24 V) 超出候选额定上限 20 V · vds_max - vds_max_v = 20 - 24 = -4.00 V | si2302cds.pdf · S12-2336-Rev. D · Electrical Characteristics P.1 |
| Si2302CDS-T1-GE3 | Q2 | rds_on_power | PASS | 导通损耗在额定上限内。PD_max = 0.71 W @ TA = 25 °C。手册散热测试条件（Surface mounted on 1" x 1" FR4 board），板级散热须另核。RDS(on)_max @ VGS=2.5 V 的手册测试温度为 TA = 25 °C。 · Pd_est = 1.2² × 75 mΩ (@ VGS=2.5 V) = 0.108 W；PD_limit - I²·RDS(on) = 0.71 - 0.108 = +0.602 W | si2302cds.pdf · S12-2336-Rev. D · Electrical Characteristics / RDS(on) P.2 / si2302cds.pdf · S12-2336-Rev. D · Maximum Ratings P.1 / si2302cds.pdf · S12-2336-Rev. D · Ratings / mounting conditions P.1 |

SpecGuard-EDA · #嘉立创EDA AI生态热身赛
