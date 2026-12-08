# SpecGuard-EDA 多厂商候选器件横向比选

原器件 AO3400A · MOSFET

**SELECTIVE_BOM_SPLIT**　按位号拆分 BOM。Q1 替换为 DMG2302U。Q2 保留原件 AO3400A。

先按通过数降序、拒绝数升序、待复核数升序，再依次比较 vds_max（V）、pd_loss（W）。每项取通过位号中有该项数据的最小裕量，裕量大的优先，缺测项排后。同分按料号字母序。

## 多厂商候选 × 位号矩阵

| 排名 | 厂商 | 候选料号 | Q1 | Q2 | 通过位号最小裕量 |
| --- | --- | --- | --- | --- | --- |
| 1 | Diodes Incorporated | DMG2302U | PASS | REJECT | vds_max +8 V、pd_loss +0.6704 W |
| 2 | Vishay Siliconix | Si2302CDS-T1-GE3 | PASS | REJECT | vds_max +8 V、pd_loss +0.6279 W |

## 逐位号推荐

| 位号 | 动作 | 料号 | 工程依据 | 待补证项 |
| --- | --- | --- | --- | --- |
| Q1 | REPLACE | DMG2302U | 签核通过。关键裕量为 vds_max +8 V、pd_loss +0.6704 W。 | — |
| Q2 | KEEP_ORIGINAL | AO3400A | 全部候选均有越限或不兼容项。DMG2302U（vds_max），Si2302CDS-T1-GE3（vds_max）。 | — |

## 瓶颈项与关键裕量依据

| 候选料号 | 位号 | 核验项 | 状态 | 原因、公式与缺证项 | 手册依据 |
| --- | --- | --- | --- | --- | --- |
| DMG2302U | Q1 | vds_max | PASS | 满足额定上限 · vds_max - vds_max_v = 20 - 12 = +8.00 V | dmg2302u.pdf · DS31838 Rev. 5 - 3 · Absolute Maximum Ratings P.2 |
| DMG2302U | Q1 | rds_on_power | PASS | 稳态导通功耗满足封装耗散上限 · PD_limit - I²·RDS(on) = 0.8 - (1.2² × 90mΩ = 0.1296) = +0.6704 W | dmg2302u.pdf · DS31838 Rev. 5 - 3 · Electrical Characteristics P.2 / dmg2302u.pdf · DS31838 Rev. 5 - 3 · Absolute Maximum Ratings P.2 |
| DMG2302U | Q2 | vds_max | REJECT | vds_max_v (24 V) 超出候选额定上限 20 V · vds_max - vds_max_v = 20 - 24 = -4.00 V | dmg2302u.pdf · DS31838 Rev. 5 - 3 · Absolute Maximum Ratings P.2 |
| DMG2302U | Q2 | rds_on_power | PASS | 稳态导通功耗满足封装耗散上限 · PD_limit - I²·RDS(on) = 0.8 - (1.2² × 90mΩ = 0.1296) = +0.6704 W | dmg2302u.pdf · DS31838 Rev. 5 - 3 · Electrical Characteristics P.2 / dmg2302u.pdf · DS31838 Rev. 5 - 3 · Absolute Maximum Ratings P.2 |
| Si2302CDS-T1-GE3 | Q1 | vds_max | PASS | 满足额定上限 · vds_max - vds_max_v = 20 - 12 = +8.00 V | si2302cds.pdf · S12-2336-Rev. D · Electrical Characteristics P.1 |
| Si2302CDS-T1-GE3 | Q1 | rds_on_power | PASS | 稳态导通功耗满足封装耗散上限 · PD_limit - I²·RDS(on) = 0.71 - (1.2² × 57mΩ = 0.0821) = +0.6279 W | si2302cds.pdf · S12-2336-Rev. D · Electrical Characteristics P.1 / si2302cds.pdf · S12-2336-Rev. D · Absolute Maximum Ratings P.1 |
| Si2302CDS-T1-GE3 | Q2 | vds_max | REJECT | vds_max_v (24 V) 超出候选额定上限 20 V · vds_max - vds_max_v = 20 - 24 = -4.00 V | si2302cds.pdf · S12-2336-Rev. D · Electrical Characteristics P.1 |
| Si2302CDS-T1-GE3 | Q2 | rds_on_power | PASS | 稳态导通功耗满足封装耗散上限 · PD_limit - I²·RDS(on) = 0.71 - (1.2² × 57mΩ = 0.0821) = +0.6279 W | si2302cds.pdf · S12-2336-Rev. D · Electrical Characteristics P.1 / si2302cds.pdf · S12-2336-Rev. D · Absolute Maximum Ratings P.1 |

SpecGuard-EDA · #嘉立创EDA AI生态热身赛
