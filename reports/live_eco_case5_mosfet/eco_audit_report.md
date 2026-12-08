# SpecGuard-EDA 替代料签核与事务级 ECO 审计报告

- **原始工程目录**：`D:\JLC-AI-Competition\SpecGuard-EDA\cases\SpecGuard-MosfetSwitch-Case`
- **事务工作副本**：`D:\JLC-AI-Competition\SpecGuard-EDA\reports\live_eco_case5_mosfet_sandbox\SpecGuard-MosfetSwitch-Case_eco_20261208_171245`
- **最终状态**：`SUCCESS`
- **替换位号**：`Q1`
- **保留位号**：`Q2`

## 一、四项重开硬断言核验

| 核验项 | 状态 |
| :--- | :---: |
| 预检无脏 PCB 差异 | PASS |
| 目标位号 BOM 更新与拆分 | PASS |
| 全部 PCB 焊盘→网络（pad→net）等价 | PASS |
| 非目标布局布线零旁改 | PASS |
| 原理图 DRC 零回归 | PASS |
| 源码 `format validate` 校验 | PASS |
| 原始工程字节指纹零改动 | PASS |

## 二、逐位号跨手册电气签核详情

### 位号 `Q1`：`AO3400A` → `SI2302CDS-T1-GE3` —— **PASS**
- **摘要**：该 MOSFET 位号的全部核验项通过
- **关联网络**：供电 `GATE_DRV_1` | 输出 `None` | 使能 `LOAD_12V_SW` | 地 `GND`
- **工况来源**：`heldout_12v_load_switch_q1`

| 核验项 | 结论 | 量化公式 / 裕量 | 说明与手册依据 |
| :--- | :---: | :--- | :--- |
| 封装与逐引脚功能 | **PASS** | `SOT-23-3 / SOT-23-3；pin 1: G → G；pin 2: S → S；pin 3: D → D` | 封装与逐引脚功能一致 (AO3400A Package / Pin Configuration P.1; SI2302CDS-T1-GE3 Package / Pin Configuration P.1) |
| MOSFET 沟道极性 | **PASS** | `N-Channel → N-Channel` | 沟道极性一致 (AO3400A General Description / Features P.1; SI2302CDS-T1-GE3 General Description / Features P.1) |
| 漏源耐压上限 (VDS) | **PASS** | `vds_max - vds_max_v = 20 - 12 = +8.00 V` | 满足额定上限 (SI2302CDS-T1-GE3 Electrical Characteristics P.1) |
| 栅源驱动耐压上限 (VGS) | **PASS** | `vgs_max - vgs_drive_max_v = 8 - 5 = +3.00 V` | 满足额定上限 (SI2302CDS-T1-GE3 Absolute Maximum Ratings P.1) |
| 连续漏极电流上限 (ID) | **PASS** | `id_max - id_max_a = 2.6 - 1.2 = +1.40 A` | 满足额定上限 (SI2302CDS-T1-GE3 Absolute Maximum Ratings P.1) |
| 栅极开启阈值裕量 (VGS_drive_min vs VGS(th)_max) | **PASS** | `VGS_drive_min - VGS(th)_max = 3.3 - 0.85 = +2.45 V` | 最低栅极驱动高于最大开启阈值 (SI2302CDS-T1-GE3 Electrical Characteristics P.2) |
| 导通电阻与稳态导通功耗 (I²·RDS(on) vs PD) | **PASS** | `PD_limit - I²·RDS(on) = 0.71 - (1.2² × 57mΩ = 0.0821) = +0.6279 W` | 稳态导通功耗满足封装耗散上限 (SI2302CDS-T1-GE3 Electrical Characteristics P.1; SI2302CDS-T1-GE3 Absolute Maximum Ratings P.1) |

### 位号 `Q2`：`AO3400A` → `SI2302CDS-T1-GE3` —— **REJECT**
- **摘要**：越限或不兼容项 vds_max
- **关联网络**：供电 `GATE_DRV_2` | 输出 `None` | 使能 `LOAD_24V_SW` | 地 `GND`
- **工况来源**：`heldout_24v_industrial_switch_q2`

| 核验项 | 结论 | 量化公式 / 裕量 | 说明与手册依据 |
| :--- | :---: | :--- | :--- |
| 封装与逐引脚功能 | **PASS** | `SOT-23-3 / SOT-23-3；pin 1: G → G；pin 2: S → S；pin 3: D → D` | 封装与逐引脚功能一致 (AO3400A Package / Pin Configuration P.1; SI2302CDS-T1-GE3 Package / Pin Configuration P.1) |
| MOSFET 沟道极性 | **PASS** | `N-Channel → N-Channel` | 沟道极性一致 (AO3400A General Description / Features P.1; SI2302CDS-T1-GE3 General Description / Features P.1) |
| 漏源耐压上限 (VDS) | **REJECT** | `vds_max - vds_max_v = 20 - 24 = -4.00 V` | vds_max_v (24 V) 超出候选额定上限 20 V (SI2302CDS-T1-GE3 Electrical Characteristics P.1) |
| 栅源驱动耐压上限 (VGS) | **PASS** | `vgs_max - vgs_drive_max_v = 8 - 5 = +3.00 V` | 满足额定上限 (SI2302CDS-T1-GE3 Absolute Maximum Ratings P.1) |
| 连续漏极电流上限 (ID) | **PASS** | `id_max - id_max_a = 2.6 - 1.2 = +1.40 A` | 满足额定上限 (SI2302CDS-T1-GE3 Absolute Maximum Ratings P.1) |
| 栅极开启阈值裕量 (VGS_drive_min vs VGS(th)_max) | **PASS** | `VGS_drive_min - VGS(th)_max = 3.3 - 0.85 = +2.45 V` | 最低栅极驱动高于最大开启阈值 (SI2302CDS-T1-GE3 Electrical Characteristics P.2) |
| 导通电阻与稳态导通功耗 (I²·RDS(on) vs PD) | **PASS** | `PD_limit - I²·RDS(on) = 0.71 - (1.2² × 57mΩ = 0.0821) = +0.6279 W` | 稳态导通功耗满足封装耗散上限 (SI2302CDS-T1-GE3 Electrical Characteristics P.1; SI2302CDS-T1-GE3 Absolute Maximum Ratings P.1) |
