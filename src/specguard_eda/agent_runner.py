"""SpecGuard-EDA 多模型兼容工具调用 Agent 执行器。

采用标准 OpenAI Chat Completions Tool-Calling 协议（兼容 DeepSeek、通义千问 Qwen、
智谱 GLM、月之暗面 Kimi、字节豆包 Doubao、OpenAI、Gemini OpenAI-Compat、MiniMax 等主流模型厂商）。
所有电气裕量计算、推荐工作边界与绝对最大值隔离、以及事务副本 ECO 均由本地确定性引擎执行，
大模型负责意图编排、工程/手册取证调度、缺证反问与工程化结论汇总。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, NamedTuple, Optional

from openai import OpenAI

from specguard_eda.branch_solver import solve_ldo_branch_substitution
from specguard_eda.cli_bridge import LcedaCliBridge, LcedaCliError
from specguard_eda.compare_engine import DEFAULT_LDO_CANDIDATES, DEFAULT_MOSFET_CANDIDATES, compare_candidates
from specguard_eda.datasheet_evidence import extract_datasheet, load_evidence_json
from specguard_eda.eco_transaction import (
    apply_board_provenance_gate,
    execute_multipart_transactional_eco,
    execute_transactional_eco,
    snapshot_fingerprint,
)
from specguard_eda.envelope_analyzer import analyze_ldo_envelope, analyze_mosfet_envelope
from specguard_eda.eprj3_parser import (
    draft_conditions_from_snapshot,
    load_board_snapshot,
    locate_refdes_context,
    scan_board_substitution_risks,
)
from specguard_eda.kitting_optimizer import (
    build_inventory_from_pricing_catalog,
    build_kitting_placements_from_compare_report,
    ldo_baseline_blocks_original,
    optimize_multi_board_kitting,
    optimize_single_board_kitting,
)
from specguard_eda.manual_evidence import (
    apply_manual_overrides,
    assert_manual_overrides_did_not_clear_reject,
    normalize_manual_overrides,
)
from specguard_eda.models import (
    BoardSnapshot,
    DeviceSpecSheet,
    EcoAuditReport,
    GenericOperatingCondition,
    MosfetOperatingCondition,
    OperatingCondition,
    RefdesContext,
    RefdesSignOffResult,
    SignOffStatus,
)
from specguard_eda.multi_category_signoff import (
    evaluate_generic_substitution,
    evaluate_multi_mosfet,
)
from specguard_eda.part_catalog import resolve_candidate_lcsc
from specguard_eda.pdf_grounding import (
    extract_mosfet_datasheet,
    search_pdf_evidence,
    verify_grounded_spec_sheet,
)
from specguard_eda.question_pruner import prune_and_rank_follow_up_questions
from specguard_eda.reporting import (
    build_manual_rework_guidance,
    render_audit_html,
    render_eco_order_markdown,
    render_lcsc_bom_csv,
    render_signoff_markdown,
)
from specguard_eda.signoff_engine import evaluate_multi_refdes
from specguard_eda.supply_intel import load_pricing_catalog

SYSTEM_PROMPT = """你是 SpecGuard-EDA（板级替代料适配审查与事务级 ECO 复验 Agent），服务于使用嘉立创EDA专业版（.eprj3）的硬件工程师。

你必须严格遵守以下不可违背的工程护栏：
1. **先雷达巡检与工况起草，再按品类取证**：拿到 `.eprj3` 工程后，优先调用 `scan_board_risks` 排查全板同料多位号的供电轨分叉风险，并可用 `draft_operating_conditions` 从原理图网络名与关联电容自动起草工况草案及追问清单。LDO 使用 `extract_datasheet_specs` 抽取原件与候选件原厂 PDF（或证据 JSON），再调用 `run_ldo_signoff`；功率 MOSFET 使用 `extract_mosfet_specs` 抽取两份原厂 PDF，再调用 `run_mosfet_signoff`；多厂商候选横评使用 `compare_candidate_substitutes`（支持传入 `pricing_path` 做离线参考价格对比，但价格绝不覆盖电气安全排序）。规格均须可追溯至手册版本与页码。
2. **绝不凭空假设板卡工况**：每个位号仅传入工程师提供的工况。LDO 的输入范围、输出电压、负载、EN 电平、有效输出电容或 MOSFET 的漏源电压、负载电流、栅极驱动如有缺失，应传 `null`，依据工具列出的缺证项向工程师追问。MOSFET 最高环境温度用于核对 ID 与 PD 的稳态降额档。若给出 LDO 最高环境温度，必须传入 `ambient_temp_max_c`，并依据 `thermal_tj` 核验结温热裕量。
3. **严格隔离额定值等级与人工补证单调护栏**：绝不将 `Absolute Maximum Ratings`（绝对最大值）当作 `Recommended Operating Conditions`（推荐工作条件）；绝不将 `Typical`（典型值）当作 `Guaranteed Min/Max`（保证边界）。所有定量裕量与三态结论必须以对应签核工具返回值为依据。当且仅当工程师明确提供带核对人（`reviewer`）与核对依据（`note`）的原厂核查结果时，才可通过 `apply_manual_attestations` 补齐 `MANUAL_REVIEW` 缺口；严禁尝试用人工补证消除任何已有 `REJECT`。
4. **同料不同位号逐个审查、安全包络反推与电源支路外围联动**：板上多个同料号位号（如 `U3` 与 `U7`、`Q1` 与 `Q2`）可能处于不同供电轨与负载工况，必须逐位号独立传入各自工况并分别给出结论；严禁因为 `U3` 通过而把 `U7` 一并放行。当工程师询问"最高能扛几度 / 85°C 最多带多大电流 / 临界裕量在哪 / 为什么不通过怎么改"时，调用 `analyze_operating_envelope` 给出确定性安全工作包络与降额曲线；当 LDO 直接替换仅因外围输出电容（`cout_stability`）或 EN 分压门限（`en_threshold`）受阻时，调用 `solve_power_branch_eco` 沿真实 `.eprj3` 电源支路求解同封装外围阻容联动升级与多物料 ECO 计划（本征硬越限与缺证绝不强行放行）。
5. **缺料齐套优化与多版本 BOM 协同**：当工程师询问"手头原件只有 X 颗、替代料有 Y 颗，最多能交付多少套板子 / 怎么拆 BOM 版本最省钱"时，调用 `optimize_board_kitting` 执行严格服从电气 PASS 硬约束的整数齐套求解（`REJECT` 与 `MANUAL_REVIEW` 绝不因缺料或低价计入可交付套数，并严格区分物理齐套上界与未解除原设计基线风险的工程放行套数）。
6. **事务级安全 ECO 与一键交付**：取得目标工程的 `board_uuid` 并在签核工具中传入。默认先执行 `execute_sandbox_eco(dry_run=true)` 预检；只有当用户明确要求真实改版且通过宿主带外确认门控（`allow_write_eco` 或终端/客户端带外回调）时，才可执行 `dry_run=false` 沙箱写盘 ECO；对于 `REJECT` 与 `MANUAL_REVIEW` 位号，绝不得改版，必须明确告知保留原件且原工程零改动。需要配单与审计归档时，调用 `export_signoff_deliverables` 导出全板拆分立创 BOM CSV、Markdown/HTML 审计报告与可复现轨迹 JSON；可用 `get_session_audit_state` 查看当前会话取证与待补证进度。

回答风格要求：使用简洁、专业、结构化的中文硬件工程表述，清晰列出每个位号的结论（`PASS` / `REJECT` / `MANUAL_REVIEW`）、量化裕量公式、原厂手册章节与页码引用、缺证清单及下一步建议。"""


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "inspect_eprj3_board",
            "description": "解析嘉立创EDA专业版 .eprj3 整目录工程（严格隔离内嵌库定义与板上实例），返回板卡器件列表、BOM 分组与 PCB 统计。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_dir": {"type": "string", "description": ".eprj3 工程目录路径"},
                    "board_name": {"type": "string", "description": "可选，指定 Board 名称"},
                },
                "required": ["project_dir"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "locate_refdes",
            "description": "在已解析的 .eprj3 工程中定位指定位号（如 U3、U7），提取供电网络、输出网络、EN 网络、GND 网络及周边关联电容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_dir": {"type": "string", "description": ".eprj3 工程目录路径"},
                    "refdes_list": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "待定位的位号列表，例如 ['U3', 'U7']",
                    },
                    "board_name": {"type": "string", "description": "可选，指定 Board 名称"},
                },
                "required": ["project_dir", "refdes_list"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "extract_datasheet_specs",
            "description": "从真实原厂 PDF 手册（或外部证据 JSON）抽取带文档版本、章节与页码引用的完整料号电气规格。",
            "parameters": {
                "type": "object",
                "properties": {
                    "pdf_path": {"type": "string", "description": "原厂 Datasheet PDF 路径"},
                    "part_number": {"type": "string", "description": "完整订货料号，例如 TPS7A2033PDBVR 或 TLV75533PDBVR"},
                    "role": {
                        "type": "string",
                        "enum": ["original", "candidate"],
                        "description": "该器件在本次替代评估中的角色（original 或 candidate）",
                    },
                    "evidence_json": {"type": "string", "description": "可选，补充/覆盖证据 JSON 文件路径"},
                },
                "required": ["pdf_path", "part_number", "role"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_ldo_signoff",
            "description": "调用确定性三态签核引擎对一个或多个位号执行跨手册定量适配核验，返回 PASS / REJECT / MANUAL_REVIEW、量化公式与手册依据。缺失工况字段必须传 null 或省略，严禁编造。",
            "parameters": {
                "type": "object",
                "properties": {
                    "original_part": {"type": "string", "description": "已通过 extract_datasheet_specs 抽取的原器件完整料号"},
                    "require_thermal_check": {"type": "boolean", "description": "要求结温签核，缺 Ta 时转人工复核"},
                    "candidate_part": {"type": "string", "description": "已通过 extract_datasheet_specs 抽取的候选器件完整料号"},
                    "conditions": {
                        "type": "array",
                        "description": "每个位号独立的板卡运行工况列表",
                        "items": {
                            "type": "object",
                            "properties": {
                                "refdes": {"type": "string"},
                                "vin_min_v": {"type": ["number", "null"]},
                                "vin_max_v": {"type": ["number", "null"]},
                                "vout_expected_v": {"type": ["number", "null"]},
                                "iout_max_ma": {"type": ["number", "null"]},
                                "en_high_min_v": {"type": ["number", "null"]},
                                "en_high_max_v": {"type": ["number", "null"], "description": "可选，使能驱动高电平上限（V），用于核验 EN 耐压上限"},
                                "en_low_min_v": {"type": ["number", "null"], "description": "可选，使能驱动低电平下限（V），用于拦截负压越限"},
                                "en_low_max_v": {"type": ["number", "null"]},
                                "cout_nominal_uf": {"type": ["number", "null"]},
                                "cout_effective_uf": {"type": ["number", "null"]},
                                "ambient_temp_max_c": {"type": ["number", "null"], "description": "可选，最高环境温度（°C）；提供时自动启用结温热裕量核验 thermal_tj"},
                                "source_note": {"type": "string"},
                            },
                            "required": ["refdes"],
                        },
                    },
                    "project_dir": {"type": "string", "description": "可选，关联 .eprj3 工程目录以绑定真实网络与周边电容上下文"},
                    "board_name": {"type": "string"},
                    "board_uuid": {"type": "string", "description": "目标 Board 或 PCB 的真实 UUID。用于 ECO 的签核须显式传入，可由 inspect_eprj3_board 取得。"},
                    "manual_overrides": {
                        "type": "array",
                        "description": "可选，本次签核附带的工程师人工核对补证列表（每项须含 target/field/value/reviewer/note），会与会话中已登记补证合并并受单调防滥用护栏约束。",
                        "items": {"type": "object"},
                    },
                },
                "required": ["original_part", "candidate_part", "conditions"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scan_board_risks",
            "description": "离线巡检整块 .eprj3 电路板的全部 BOM 分组，识别同一料号挂载在多档不同供电轨上的高风险分叉位号（SPLIT_RAIL_HIGH_RISK），自动过滤无源阻容与接插件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_dir": {"type": "string", "description": ".eprj3 工程目录路径"},
                    "board_name": {"type": "string", "description": "可选，多 PCB 工程时指定 Board 名称或 UUID"},
                },
                "required": ["project_dir"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "draft_operating_conditions",
            "description": "基于 .eprj3 原理图与 PCB 焊盘网络自动起草目标位号的工况草案（从网络名解析标称电压、从输出侧电容汇总标称容值），并返回逐字段工程师追问清单（follow_up_questions），绝不编造缺失工况。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_dir": {"type": "string", "description": ".eprj3 工程目录路径"},
                    "refdes_list": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "待起草工况的位号列表，例如 ['U3', 'U7'] 或 ['Q1', 'Q2']",
                    },
                    "category": {
                        "type": "string",
                        "enum": ["auto", "ldo", "mosfet"],
                        "description": "器件品类（默认 auto 按拓扑与位号自动识别）",
                    },
                    "board_name": {"type": "string", "description": "可选，指定 Board 名称或 UUID"},
                    "original_part": {"type": "string", "description": "可选，会话中已抽取的原器件料号（与 candidate_part 同时传入时启用最小信息增益追问剪枝）"},
                    "candidate_part": {"type": "string", "description": "可选，会话中已抽取的候选器件料号（启用后自动剪除已被硬越限/本征冲突支配的零增益提问并按决策杠杆排序）"},
                    "known_conditions": {"type": "object", "description": "可选，按位号索引的工程师已确认部分工况（如 {'U7': {'vin_max_v': 5.80}}）"},
                    "require_thermal_check": {"type": "boolean", "description": "可选，LDO 剪枝预检时是否强制要求结温核验"},
                },
                "required": ["project_dir", "refdes_list"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "apply_manual_attestations",
            "description": "登记带审签人（reviewer）、依据说明（note>=6字符）与 ISO-8601 时间戳的工程师人工核对补证，用于补齐原厂 PDF 缺失条款导致的 MANUAL_REVIEW 缺口（如无编号封装脚序或更低栅压 RDS(on) 档）。受单调防滥用护栏约束，严禁覆盖已知条款或翻转任何 REJECT。",
            "parameters": {
                "type": "object",
                "properties": {
                    "overrides": {
                        "type": "array",
                        "description": "人工补证条目列表",
                        "items": {
                            "type": "object",
                            "properties": {
                                "target": {"type": "string", "enum": ["original", "candidate"]},
                                "field": {"type": "string", "description": "待补齐字段名，如 pinout、cout_min_uf、rtheta_ja、rds_on_max_mohm"},
                                "value": {"description": "核对后的保证值或编号脚序字典（如 {'1':'G','2':'S','3':'D'}）"},
                                "reviewer": {"type": "string", "description": "核对工程师姓名或工号"},
                                "note": {"type": "string", "description": "不少于 6 个字符的原厂手册/实测核对依据说明"},
                                "part_number": {"type": "string", "description": "可选，绑定具体完整料号（多候选横评时建议填写）"},
                                "page": {"type": "integer", "description": "可选，原厂 PDF 1-based 页码"},
                                "verified_at": {"type": "string", "description": "可选，ISO-8601 时间戳（省略时自动填充当前 UTC 时间）"},
                                "vgs_test_v": {"type": "number", "description": "可选，仅 MOSFET 补录 rds_on_max_mohm 时指定测试栅压 V"},
                            },
                            "required": ["target", "field", "value", "reviewer", "note"],
                        },
                    },
                    "replace_existing": {
                        "type": "boolean",
                        "description": "true 表示清空此前会话补证并替换为本次列表；false（默认）表示按 (target, field, part_number) 增量合并",
                    },
                },
                "required": ["overrides"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_operating_envelope",
            "description": "确定性安全工作包络与边界敏感度反推引擎：对 LDO 反推最高允许环温 Ta_max（向下取整至 0.01°C）、25/45/65/85°C 各档热学最大负载电流与输入电压上限；对 MOSFET 反推稳态功耗极限下的最大有效电流 Id_rms 与最大允许 RDS(on) 预算，并指出最紧瓶颈与可执行的硬件改进建议。",
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {"type": "string", "enum": ["ldo", "mosfet"]},
                    "original_part": {"type": "string", "description": "会话中已抽取的原器件完整料号"},
                    "candidate_part": {"type": "string", "description": "会话中已抽取的候选器件完整料号"},
                    "condition": {"type": "object", "description": "单个位号的运行工况对象（结构同 run_ldo_signoff / run_mosfet_signoff 单条工况）"},
                    "project_dir": {"type": "string", "description": "可选，关联 .eprj3 工程目录"},
                    "board_name": {"type": "string"},
                    "require_thermal_check": {"type": "boolean", "description": "仅 LDO：是否强制要求提供环境温度"},
                    "ambient_corners_c": {
                        "type": "array",
                        "items": {"type": "number"},
                        "description": "仅 LDO：可选自定义环温降额评估点数组，默认 [25, 45, 65, 85]",
                    },
                    "manual_overrides": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "可选，附加人工补证条目",
                    },
                },
                "required": ["category", "original_part", "candidate_part", "condition"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "solve_power_branch_eco",
            "description": "电源支路联合约束求解与多物料外围联动 ECO 规划器：沿真实 .eprj3 原理图与 PCB 焊盘网络提取 LDO 输入/输出电容与 EN 分压拓扑，输出四态结论（DIRECT_PASS / JOINT_PASS_WITH_PERIPHERAL_ECO / INFEASIBLE / MANUAL_REVIEW）。仅当本征硬指标全过且仅因外围输出电容或 EN 分压受阻时，在同焊盘封装（不改 PCB 走线拓扑）约束下求解外围阻容升级并经确定性引擎二次签核复算后生成多物料 ECO 计划。",
            "parameters": {
                "type": "object",
                "properties": {
                    "original_part": {"type": "string", "description": "会话中已抽取的原 LDO 完整料号"},
                    "candidate_part": {"type": "string", "description": "会话中已抽取的候选 LDO 完整料号"},
                    "condition": {"type": "object", "description": "目标位号的运行工况对象（结构同 run_ldo_signoff 单条工况）"},
                    "project_dir": {"type": "string", "description": "关联 .eprj3 工程目录路径（用于解析真实电源支路输入/输出电容与 EN 网络）"},
                    "board_name": {"type": "string", "description": "可选，多 PCB 工程时指定 Board 名称或 UUID"},
                    "board_uuid": {"type": "string", "description": "可选，目标 Board/PCB 真实 UUID；传入时若求解为 JOINT_PASS_WITH_PERIPHERAL_ECO 将自动登记带外围绑定的联合签核批次 signoff_batch_id"},
                    "register_signoff": {"type": "boolean", "description": "可选，true 时将 JOINT_PASS_WITH_PERIPHERAL_ECO 的二次签核登记为当前签核批次，供 execute_sandbox_eco(eco_plan_items=...) 联用"},
                    "candidate_lcsc": {"type": "string", "description": "可选，指定候选器件立创编号（如 C404027）"},
                    "require_thermal_check": {"type": "boolean", "description": "是否强制要求结温热裕量核验（默认 false）"},
                    "peripheral_catalog_path": {"type": "string", "description": "可选，工程师自定义原厂 MLCC/电阻目录 JSON 路径（覆盖保守参考目录）"},
                    "manual_overrides": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "可选，附加人工核对补证条目（受单调防滥用护栏约束）",
                    },
                },
                "required": ["original_part", "candidate_part", "condition", "project_dir"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "optimize_board_kitting",
            "description": "缺料条件下的整板可交付数量（齐套率）联合优化与多版本 BOM 协同求解器：严格服从逐位号电气 PASS 硬约束（绝不因缺货或低价放行 REJECT 或计入 MANUAL_REVIEW），支持单板多变体与多板共享库存池、MOQ、包装倍数、贴片损耗与阶梯价，输出原 BOM 基线、最大齐套方案与最低成本方案，并分离物理齐套上界与未解除原设计基线风险的工程放行套数。",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_qty": {"type": "integer", "description": "单板模式目标生产套数（多板模式在 boards 每项中提供）"},
                    "max_bom_variants": {"type": "integer", "description": "允许的最大 BOM 变体数（默认 2）"},
                    "board_name": {"type": "string", "description": "可选，板名或 UUID"},
                    "default_attrition_pct": {"type": "number", "description": "可选，默认贴片损耗百分比（如 5 表示 5%）"},
                    "default_feeder_loss_qty": {"type": "integer", "description": "可选，默认飞达抛料余量颗数"},
                    "acknowledge_baseline_risks": {"type": "boolean", "description": "是否已获工程师签核确认保留原件的基线热风险（默认 false，未确认时工程放行套数严格为 0）"},
                    "placements": {"type": "array", "items": {"type": "object"}, "description": "直接模式：单板逐位号电气准入选项列表"},
                    "boards": {"type": "array", "items": {"type": "object"}, "description": "多板共享库存模式：多块板卡配置列表"},
                    "inventory": {"type": "object", "description": "直接/多板模式：按料号索引的库存与阶梯价字典"},
                    "category": {"type": "string", "enum": ["ldo", "mosfet"], "description": "联算模式：自动调用多候选比选的器件品类"},
                    "orig_pdf": {"type": "string", "description": "联算模式：原件 PDF 路径"},
                    "orig_part": {"type": "string", "description": "联算模式：原件完整料号"},
                    "conditions": {"type": "array", "items": {"type": "object"}, "description": "联算模式：逐位号工况列表"},
                    "candidates": {"type": "array", "items": {"type": "object"}, "description": "联算模式：可选候选列表"},
                    "datasheets_dir": {"type": "string", "description": "联算模式：默认候选手册目录（默认 datasheets）"},
                    "project_dir": {"type": "string", "description": "联算模式：可选 .eprj3 工程目录"},
                    "require_thermal_check": {"type": "boolean", "description": "联算模式：是否强制要求 LDO 结温核验"},
                    "pricing_path": {"type": "string", "description": "联算模式：离线参考报价/库存 JSON 或 CSV 路径"},
                    "stock_overrides": {"type": "object", "description": "联算模式：按料号覆盖真实可用库存颗数（如 {'TPS7A2033PDBVR': 100, 'TLV75533PDBVR': 100}）"},
                    "manual_overrides": {"type": "array", "items": {"type": "object"}, "description": "可选，人工核对补证列表"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "export_signoff_deliverables",
            "description": "一键导出当前会话签核与 ECO 审计交付包：包含立创商城可直接下单的全板拆分 BOM CSV（split_bom_lcsc.csv）、Markdown 工程签核单、离线可视化 HTML 审计报告，以及可复现工具调用轨迹 agent_trace.json。",
            "parameters": {
                "type": "object",
                "properties": {
                    "out_dir": {"type": "string", "description": "交付文件输出目录路径"},
                    "project_dir": {"type": "string", "description": "可选，.eprj3 工程目录（导出 BOM CSV 时需要；若最近签核已绑定工程可自动沿用）"},
                    "board_name": {"type": "string", "description": "可选，Board 名称或 UUID"},
                    "candidate_lcsc": {"type": "string", "description": "可选，覆盖候选器件立创编号（默认按目录解析）"},
                    "pricing_path": {"type": "string", "description": "可选，离线参考报价/库存 JSON 或 CSV 文件路径（附加到 BOM CSV 参考列）"},
                    "include_bom_csv": {"type": "boolean", "description": "是否导出全板拆分立创 BOM CSV（有工程上下文时默认 true）"},
                    "include_markdown": {"type": "boolean", "description": "是否导出 Markdown 签核报告（默认 true）"},
                    "include_html": {"type": "boolean", "description": "是否导出独立离线 HTML 审计报告（默认 true）"},
                    "include_trace": {"type": "boolean", "description": "是否导出可复现工具轨迹 agent_trace.json（默认 true）"},
                },
                "required": ["out_dir"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_session_audit_state",
            "description": "读取当前 Agent 会话的实时审计状态：已加载手册清单、已登记人工补证、最新逐位号三态签核结论、待补证缺口清单、宿主写盘 ECO 门控状态与工具调用次数。",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_lcsc_device",
            "description": "实时查询嘉立创EDA系统立创库（需桌面端已打开），按型号或 C 编号返回完整料号、立创编号、封装名、原厂手册 URL 与关键参数摘要，适用于任意厂商任意品类器件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "料号或立创商城 C 编号，例如 ME6211C33M5G-N、AP2112K-3.3TRG1、AO3400A、C10488"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_pdf_evidence",
            "description": "面向任意厂商（中英文双语、任意品类 IC）的通用 PDF 检索工具，返回包含极限参数/推荐工作条件/电气特性/引脚定义的 1-based 页码与原文文本片段，供后续带原句校验的结构化注册。",
            "parameters": {
                "type": "object",
                "properties": {
                    "pdf_path": {"type": "string", "description": "本地原厂 PDF 文件路径"},
                    "query_terms": {"type": "array", "items": {"type": "string"}, "description": "可选，自定义检索关键词列表"},
                    "max_pages": {"type": "integer", "description": "最多返回的高相关页数，默认 6"},
                },
                "required": ["pdf_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "verify_and_register_spec_sheet",
            "description": "防幻觉原句回查门控：针对任意非 TI / 中文手册 / 通用 IC（LDO、MOSFET、DC-DC、运放等），提交从 search_pdf_evidence 读取到的结构化 DeviceSpecSheet；工具会逐条比对真实 PDF 对应页原句与数值，剔除任何未命中原文或混用绝对最大值的条款后注册到会话中。",
            "parameters": {
                "type": "object",
                "properties": {
                    "pdf_path": {"type": "string", "description": "原厂 PDF 路径"},
                    "spec_sheet": {"type": "object", "description": "符合 DeviceSpecSheet 结构的 JSON 对象，每条参数必须含真实 page 与 verbatim quote"},
                },
                "required": ["pdf_path", "spec_sheet"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "extract_mosfet_specs",
            "description": "从真实原厂 MOSFET PDF 手册（AOS / Vishay / Diodes / 通用）自动抽取并经原文回查校验沟道极性、SOT-23-3 引脚、VDS/VGS/ID/PD/VGS(th)/RDS(on) 参数。",
            "parameters": {
                "type": "object",
                "properties": {
                    "pdf_path": {"type": "string"},
                    "part_number": {"type": "string"},
                    "role": {"type": "string", "enum": ["original", "candidate"]},
                },
                "required": ["pdf_path", "part_number", "role"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_mosfet_signoff",
            "description": "对一个或多个 MOSFET 位号（如 Q1、Q2）执行确定性三态签核（封装/G-S-D引脚、N/P沟道、VDS、VGS、ID、VGS(th)开启裕量、I²·RDS(on) 功耗）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "original_part": {"type": "string", "description": "会话中已取证的原功率 MOSFET 完整料号"},
                    "candidate_part": {"type": "string", "description": "会话中已取证的候选功率 MOSFET 完整料号"},
                    "conditions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "refdes": {"type": "string"},
                                "channel": {"type": ["string", "null"]},
                                "vds_max_v": {"type": ["number", "null"]},
                                "vgs_drive_max_v": {"type": ["number", "null"]},
                                "vgs_drive_min_v": {"type": ["number", "null"]},
                                "id_max_a": {"type": ["number", "null"]},
                                "id_rms_a": {"type": ["number", "null"]},
                                "pd_budget_w": {"type": ["number", "null"]},
                                "ambient_temp_max_c": {"type": ["number", "null"], "description": "最高环境温度，用于匹配连续 ID 与稳态 PD 降额档"},
                                "source_note": {"type": "string"},
                            },
                            "required": ["refdes"],
                        },
                    },
                    "project_dir": {"type": ["string", "null"], "description": "可选，关联 .eprj3 工程以核对每个位号的网络上下文"},
                    "board_name": {"type": "string"},
                    "board_uuid": {"type": "string", "description": "目标 Board 或 PCB 的真实 UUID。用于 ECO 的签核须显式传入，可由 inspect_eprj3_board 取得。"},
                    "manual_overrides": {
                        "type": "array",
                        "description": "可选，本次签核附带的工程师人工核对补证列表（受单调防滥用护栏约束）",
                        "items": {"type": "object"},
                    },
                },
                "required": ["original_part", "candidate_part", "conditions"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_generic_signoff",
            "description": "面向任意品类芯片（DC-DC、运放、电平转换、比较器、TVS 等）的通用确定性三态签核，逐项核验封装、引脚功能映射与任意推荐工作上下限约束。",
            "parameters": {
                "type": "object",
                "properties": {
                    "original_part": {"type": "string"},
                    "candidate_part": {"type": "string"},
                    "condition": {"type": "object", "description": "符合 GenericOperatingCondition 结构的工况对象"},
                    "project_dir": {"type": "string"},
                    "board_name": {"type": "string"},
                    "board_uuid": {"type": "string", "description": "目标 Board 或 PCB 的真实 UUID。用于 ECO 的签核须显式传入，可由 inspect_eprj3_board 取得。"},
                },
                "required": ["original_part", "candidate_part", "condition"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "compare_candidate_substitutes",
            "description": "一次读取多厂商原厂 PDF，按位号返回候选排序、三态矩阵、关键裕量、待补证项与 BOM 策略。选择料号后可单独签核并规划 ECO。",
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {"type": "string", "enum": ["ldo", "mosfet"]},
                    "orig_pdf": {"type": "string", "description": "原件 PDF 路径"},
                    "orig_part": {"type": "string", "description": "原件完整订货料号"},
                    "conditions": {
                        "type": "array",
                        "description": "逐位号工况，字段同 run_ldo_signoff 或 run_mosfet_signoff。给定 LDO 最高环境温度时传 ambient_temp_max_c。",
                        "items": {"type": "object", "properties": {"refdes": {"type": "string"}},
                                  "required": ["refdes"]},
                    },
                    "candidates": {
                        "type": "array", "description": "可选，省略时从默认多厂商候选目录选取",
                        "items": {"type": "object", "properties": {
                            "pdf_path": {"type": "string"}, "part_number": {"type": "string"},
                            "lcsc": {"type": ["string", "null"]}}, "required": ["pdf_path", "part_number"]},
                    },
                    "datasheets_dir": {"type": "string", "description": "默认候选 PDF 所在目录，默认为 datasheets"},
                    "board_name": {"type": "string"},
                    "require_thermal_check": {"type": "boolean"},
                    "project_dir": {"type": "string", "description": "可选，关联 .eprj3 工程目录"},
                    "pricing_path": {"type": "string", "description": "可选，离线参考报价/库存 JSON 或 CSV 文件路径（仅作供应链参考，绝不覆盖电气安全排序）"},
                    "manual_overrides": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "可选，本次横评附带的工程师人工补证列表（会与会话中已登记补证合并）",
                    },
                },
                "required": ["category", "orig_pdf", "orig_part", "conditions"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "execute_sandbox_eco",
            "description": "基于同一工程与 PCB 的最近一批签核结果，在整目录隔离沙箱副本中仅对 PASS 位号执行选择性 ECO（默认 dry_run=true，仅显式要求真实改版时传 dry_run=false），并输出重开四项硬断言审计报告。",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_dir": {"type": "string", "description": "原始 .eprj3 工程目录（绝不原地改动）"},
                    "candidate_lcsc_or_name": {"type": "string", "description": "候选器件立创商城编号（如 C2845238）或器件名"},
                    "sandbox_root": {"type": "string", "description": "事务工作副本输出父目录"},
                    "board_name": {"type": "string"},
                    "board_uuid": {"type": "string", "description": "目标 Board 或 PCB 的真实 UUID。用于 ECO 的签核须显式传入，可由 inspect_eprj3_board 取得。"},
                    "dry_run": {"type": "boolean", "description": "true 表示在 sandbox_root 下复制整目录工作副本并执行预检与改版规划（不调用编辑器修改文件，原工程绝不改动）；false 表示调用嘉立创EDA CLI 真实写入工作副本并重开复验"},
                    "user_confirmed": {"type": "boolean", "description": "仅当用户明确确认执行改版时设为 true；当 dry_run=false 且 user_confirmed=false 时将拦截写盘并返回待确认计划"},
                    "signoff_batch_id": {"type": "string", "description": "可选，传入最近签核返回的 signoff_batch_id（如 sgb_...），用于防跨轮次误操作校验"},
                    "eco_plan_items": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "可选，传入 solve_power_branch_eco 生成的 multi_part_eco_plan（主器件 + 同封装外围阻容联动），自动走全有或全无多物料事务 ECO 与暂存目录原子提升",
                    },
                    "report_dir": {"type": "string", "description": "可选，输出 Markdown 和 HTML 报告的目录"},
                },
                "required": ["project_dir", "candidate_lcsc_or_name", "sandbox_root"],
            },
        },
    },
]

# 兼容使用旧名称的工具调用客户端。
TOOL_SCHEMAS = TOOL_DEFINITIONS


@dataclass
class ProviderConfig:
    """单个 OpenAI 兼容模型厂商的接入配置。"""

    vendor: str
    model: str
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    api_key_env: Optional[str] = None
    temperature: float = 0.0
    max_tokens: int = 2048
    extra_body: dict[str, Any] = field(default_factory=dict)

    def resolve_api_key(self) -> str:
        if self.api_key:
            return self.api_key
        if self.api_key_env and os.environ.get(self.api_key_env):
            return os.environ[self.api_key_env]
        return os.environ.get("SPECGUARD_API_KEY") or os.environ.get("OPENAI_API_KEY") or ""


class SignoffKey(NamedTuple):
    project_path: Path | None
    board_uuid: str | None  # Canonical PCB document UUID, also used for the editor transaction.
    refdes: str
    original_mpn: str
    candidate_mpn: str


def _agent_board(args: dict[str, Any]) -> BoardSnapshot | None:
    uuid = args.get("board_uuid")
    if not args.get("project_dir"):
        if uuid is not None:
            raise ValueError("board_uuid 需要对应的工程目录 project_dir")
        return None
    selector = args.get("board_name") if args.get("board_name") is not None else uuid
    snap = load_board_snapshot(args["project_dir"], board_name=selector)
    if uuid is not None and (not uuid or uuid not in (snap.pcb_uuid, snap.board_uuid)):
        raise ValueError("board_uuid 与工程中选定的 PCB 不一致")
    return snap


_LDO_FIELD_PROMPTS: dict[str, str] = {
    "vin_min_v": "输入最小工作电压（V，含前级跌落与容差下限）",
    "vin_max_v": "输入最高工作电压（V，含容差上限与纹波峰值）",
    "vout_expected_v": "期望输出稳压值（V）",
    "iout_max_ma": "最严苛稳态/峰值负载电流（mA）",
    "en_high_min_v": "使能脚 EN 高电平下限（V）",
    "en_high_max_v": "使能脚 EN 高电平上限（V，可选，核验 EN 耐压上限）",
    "en_low_min_v": "使能脚 EN 低电平下限（V，可选，拦截负压越限）",
    "en_low_max_v": "使能脚 EN 低电平上限（V）",
    "cout_nominal_uf": "输出电容标称容值合计（uF）",
    "cout_effective_uf": "输出电容经直流偏压/温漂折减后的有效容值（uF）",
    "ambient_temp_max_c": "机壳内最严苛最高环境温度 Ta（°C，用于结温热裕量核验）",
}

_MOSFET_FIELD_PROMPTS: dict[str, str] = {
    "channel": "器件沟道极性（N / P）",
    "vds_max_v": "漏源承受最高电压（V，含开关感性尖峰）",
    "vgs_drive_min_v": "栅极最小开启驱动电压（V）",
    "vgs_drive_max_v": "栅极最大驱动峰值电压（V）",
    "id_max_a": "最大连续漏极电流（A）",
    "id_rms_a": "稳态有效漏极电流 RMS（A）",
    "pd_budget_w": "板级允许稳态导通功耗预算（W）",
    "ambient_temp_max_c": "最高环境温度 Ta（°C，用于核对 ID/PD 高温降额档）",
}


class SpecGuardToolSession:
    """持有单次 Agent 对话期间的确定性工具状态（已抽取的手册、工程快照、签核结论与审计日志）。"""

    def __init__(
        self,
        allowed_base_dirs: Optional[list[str | Path]] = None,
        *,
        allow_write_eco: bool = False,
        confirm_eco_callback: Optional[Callable[[dict[str, Any]], bool]] = None,
    ) -> None:
        self.sheets: dict[str, DeviceSpecSheet] = {}
        self.signoff_by_key: dict[SignoffKey, RefdesSignOffResult] = {}
        self._last_signoff_keys: list[SignoffKey] = []
        self._last_signoff_failed: bool = False
        self.last_signoff_batch_id: Optional[str] = None
        self._last_signoff_meta: dict[str, Any] = {}
        self._library_mpns = {lcsc: part.upper() for _, part, lcsc in (*DEFAULT_LDO_CANDIDATES, *DEFAULT_MOSFET_CANDIDATES)
                              if lcsc}
        self.manual_overrides: list[dict[str, Any]] = []
        self.last_eco_report: Optional[dict[str, Any]] = None
        self._last_eco_report_obj: Optional[EcoAuditReport] = None
        self._last_eco_signoff_keys: list[SignoffKey] = []
        self._last_eco_batch_id: Optional[str] = None
        self._signoff_run_seq = 0
        self._last_eco_signoff_run_seq: Optional[int] = None
        self._last_signoff_trace_start_idx: int = 0
        self.tool_trace: list[dict[str, Any]] = []
        self.allowed_base_dirs = [Path(d).resolve() for d in (allowed_base_dirs or [])]
        self.allow_write_eco = bool(allow_write_eco)
        self.confirm_eco_callback = confirm_eco_callback

    def _check_path_allowed(self, raw_path: Optional[str | Path]) -> Optional[Path]:
        if raw_path is None or str(raw_path).strip() == "":
            return None
        resolved = Path(raw_path).resolve()
        if self.allowed_base_dirs:
            if not any(resolved == base or base in resolved.parents for base in self.allowed_base_dirs):
                raise PermissionError(f"路径 {raw_path} 超出当前会话允许访问的目录白名单范围")
        return resolved

    def _load_board(self, args: dict[str, Any]) -> BoardSnapshot | None:
        if args.get("project_dir"):
            self._check_path_allowed(args["project_dir"])
        return _agent_board(args)

    def _collect_overrides_for_pair(
        self,
        orig_sheet: DeviceSpecSheet,
        cand_sheet: DeviceSpecSheet,
        call_overrides: Optional[list[dict[str, Any]]] = None,
    ) -> list[dict[str, Any]]:
        """合并会话级人工补证（仅匹配当前原件/候选料号或未限定料号的条目）与单次调用显式补证。"""
        merged: list[dict[str, Any]] = []
        idx_map: dict[tuple[str, str], int] = {}

        def _upsert(item: dict[str, Any]) -> None:
            key = (str(item.get("target") or ""), str(item.get("field") or ""))
            if key in idx_map:
                merged[idx_map[key]] = dict(item)
            else:
                idx_map[key] = len(merged)
                merged.append(dict(item))

        for item in self.manual_overrides:
            target = item.get("target")
            pn = item.get("part_number")
            if target == "original":
                if pn is not None and str(pn).strip().casefold() != orig_sheet.part_number.casefold():
                    continue
                _upsert(item)
            elif target == "candidate":
                if pn is not None and str(pn).strip().casefold() != cand_sheet.part_number.casefold():
                    continue
                _upsert(item)

        if call_overrides:
            for item in normalize_manual_overrides(list(call_overrides)):
                _upsert(item)

        return merged

    def dispatch(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            handler_map: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
                "inspect_eprj3_board": self._tool_inspect_board,
                "locate_refdes": self._tool_locate_refdes,
                "scan_board_risks": self._tool_scan_board_risks,
                "draft_operating_conditions": self._tool_draft_operating_conditions,
                "apply_manual_attestations": self._tool_apply_manual_attestations,
                "analyze_operating_envelope": self._tool_analyze_operating_envelope,
                "solve_power_branch_eco": self._tool_solve_power_branch_eco,
                "optimize_board_kitting": self._tool_optimize_board_kitting,
                "export_signoff_deliverables": self._tool_export_signoff_deliverables,
                "get_session_audit_state": self._tool_get_session_audit_state,
                "search_lcsc_device": self._tool_search_lcsc_device,
                "search_pdf_evidence": self._tool_search_pdf_evidence,
                "verify_and_register_spec_sheet": self._tool_verify_and_register_spec_sheet,
                "extract_datasheet_specs": self._tool_extract_datasheet,
                "extract_mosfet_specs": self._tool_extract_mosfet,
                "run_ldo_signoff": self._tool_run_signoff,
                "run_mosfet_signoff": self._tool_run_mosfet_signoff,
                "run_generic_signoff": self._tool_run_generic_signoff,
                "compare_candidate_substitutes": self._tool_compare_candidate_substitutes,
                "execute_sandbox_eco": self._tool_execute_eco,
            }
            if tool_name not in handler_map:
                result: dict[str, Any] = {"ok": False, "error": f"未知工具: {tool_name}"}
            else:
                _raw_args = arguments or {}
                _reg_flag = _raw_args.get("register_signoff", False)
                _is_signoff_entry = tool_name in {"run_ldo_signoff", "run_mosfet_signoff", "run_generic_signoff"} or (
                    tool_name == "solve_power_branch_eco"
                    and (bool(_raw_args.get("board_uuid")) or _reg_flag is True)
                )
                if _is_signoff_entry:
                    self._last_signoff_keys = []
                    self._last_signoff_failed = True
                    self.last_signoff_batch_id = None
                    self.last_eco_report = None
                    self._last_eco_report_obj = None
                    self._last_eco_signoff_keys = []
                    self._last_eco_batch_id = None
                    self._last_eco_signoff_run_seq = None
                    self._last_signoff_meta = {}
                    self._last_signoff_trace_start_idx = len(self.tool_trace)
                result = handler_map[tool_name](_raw_args)
        except Exception as exc:
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        self.tool_trace.append({
            "tool": tool_name,
            "arguments": arguments,
            "elapsed_ms": elapsed_ms,
            "ok": bool(result.get("ok", True)),
            "result_summary": _summarize_tool_result(tool_name, result),
        })
        return result

    def _tool_inspect_board(self, args: dict[str, Any]) -> dict[str, Any]:
        self._check_path_allowed(args["project_dir"])
        snap = load_board_snapshot(args["project_dir"], board_name=args.get("board_name"))
        comps_summary = [
            {
                "refdes": c.refdes,
                "device_name": c.device_name,
                "manufacturer_part": c.manufacturer_part,
                "lcsc_part": c.lcsc_part,
                "footprint": c.footprint,
                "value": c.value,
            }
            for c in sorted(snap.components.values(), key=lambda x: x.refdes)
        ]
        return {
            "ok": True,
            "project_name": snap.project_name,
            "board_name": snap.board_name,
            "board_uuid": snap.board_uuid or snap.pcb_uuid,
            "pcb_uuid": snap.pcb_uuid,
            "component_count": len(snap.components),
            "pcb_component_count": len(snap.pcb_components),
            "pcb_track_count": snap.pcb_track_count,
            "pcb_via_count": snap.pcb_via_count,
            "bom_groups": snap.bom_groups,
            "components": comps_summary,
        }

    def _tool_locate_refdes(self, args: dict[str, Any]) -> dict[str, Any]:
        self._check_path_allowed(args["project_dir"])
        snap = load_board_snapshot(args["project_dir"], board_name=args.get("board_name"))
        located: dict[str, Any] = {}
        missing: list[str] = []
        for raw_ref in args.get("refdes_list", []):
            ref = str(raw_ref).strip()
            try:
                ctx = locate_refdes_context(snap, ref)
                located[ref] = {
                    "refdes": ctx.refdes,
                    "device_name": ctx.schematic_component.device_name,
                    "manufacturer_part": ctx.schematic_component.manufacturer_part,
                    "lcsc_part": ctx.schematic_component.lcsc_part,
                    "footprint": ctx.schematic_component.footprint,
                    "pin_nets": ctx.pin_nets,
                    "sch_pin_nets": ctx.sch_pin_nets,
                    "pcb_pad_nets": ctx.pcb_pad_nets,
                    "net_conflict": ctx.net_conflict,
                    "net_integrity_issues": ctx.net_integrity_issues,
                    "supply_net": ctx.supply_net,
                    "output_net": ctx.output_net,
                    "en_net": ctx.en_net,
                    "gnd_net": ctx.gnd_net,
                    "associated_caps": ctx.associated_caps,
                    "has_pcb_component": ctx.pcb_component is not None,
                }
            except KeyError:
                missing.append(ref)
        return {"ok": len(missing) == 0, "located": located, "missing_refdes": missing,
                "board_uuid": snap.board_uuid or snap.pcb_uuid, "pcb_uuid": snap.pcb_uuid}

    def _tool_scan_board_risks(self, args: dict[str, Any]) -> dict[str, Any]:
        self._check_path_allowed(args["project_dir"])
        snap = load_board_snapshot(args["project_dir"], board_name=args.get("board_name"))
        scan = scan_board_substitution_risks(snap)
        return {
            "ok": True,
            "board_uuid": snap.board_uuid or snap.pcb_uuid,
            "pcb_uuid": snap.pcb_uuid,
            **scan,
        }

    def _tool_draft_operating_conditions(self, args: dict[str, Any]) -> dict[str, Any]:
        self._check_path_allowed(args["project_dir"])
        snap = load_board_snapshot(args["project_dir"], board_name=args.get("board_name"))
        refdes_list = [str(r).strip() for r in (args.get("refdes_list") or []) if str(r).strip()]
        if not refdes_list:
            return {"ok": False, "error": "refdes_list 不能为空，请指定待起草工况的位号列表"}
        category = str(args.get("category") or "auto")
        drafts = draft_conditions_from_snapshot(snap, refdes_list, category=category)

        follow_up_questions: list[dict[str, Any]] = []
        for draft in drafts:
            ref = draft["refdes"]
            kind = draft["category"]
            prompts = _MOSFET_FIELD_PROMPTS if kind == "mosfet" else _LDO_FIELD_PROMPTS
            inferred = draft.get("inferred_fields") or {}
            cond = draft["condition"]
            q_items: list[dict[str, Any]] = []
            for field_name in draft.get("unconfirmed_fields", []):
                desc = prompts.get(field_name, f"确认 {field_name}")
                if field_name in inferred:
                    q_items.append({
                        "field": field_name,
                        "status": "inferred_needs_confirm",
                        "draft_value": cond.get(field_name),
                        "basis": inferred[field_name],
                        "question": f"请复核 {ref} 的 {desc}（草案由网络/器件初推为 {cond.get(field_name)}）",
                    })
                else:
                    q_items.append({
                        "field": field_name,
                        "status": "missing_required_or_optional",
                        "draft_value": None,
                        "basis": None,
                        "question": f"请提供 {ref} 的 {desc}",
                    })
            follow_up_questions.append({
                "refdes": ref,
                "category": kind,
                "supply_net": draft.get("supply_net"),
                "output_net": draft.get("output_net"),
                "questions": q_items,
            })

        orig_part_arg = str(args.get("original_part") or "").strip()
        cand_part_arg = str(args.get("candidate_part") or "").strip()
        orig_sheet = (
            self.sheets.get(orig_part_arg)
            or self.sheets.get(orig_part_arg.upper())
            or self.sheets.get("original")
        ) if orig_part_arg else None
        cand_sheet = (
            self.sheets.get(cand_part_arg)
            or self.sheets.get(cand_part_arg.upper())
            or self.sheets.get("candidate")
        ) if cand_part_arg else None

        contexts_by_ref = {
            ref: locate_refdes_context(snap, ref)
            for ref in refdes_list
            if ref in snap.components
        }
        pruning_report = prune_and_rank_follow_up_questions(
            drafts,
            original_sheet=orig_sheet,
            candidate_sheet=cand_sheet,
            known_conditions=args.get("known_conditions") if isinstance(args.get("known_conditions"), dict) else None,
            contexts_by_refdes=contexts_by_ref,
            field_prompts={**_LDO_FIELD_PROMPTS, **_MOSFET_FIELD_PROMPTS},
            require_thermal_check=bool(args.get("require_thermal_check", False)),
        )

        # 若启用了候选感知剪枝，将最小化高优追问视图同步体现在 follow_up_questions，同时保留完整剪枝明细
        if pruning_report["pruning_enabled"]:
            follow_up_questions = [
                {
                    "refdes": row["refdes"],
                    "category": row["category"],
                    "supply_net": row["supply_net"],
                    "output_net": row["output_net"],
                    "decision_status_preview": row["decision_status_preview"],
                    "early_rejected_checks": row["early_rejected_checks"],
                    "questions": row["questions"],
                    "pruned_questions": row["pruned_questions"],
                }
                for row in pruning_report["per_refdes"]
            ]

        return {
            "ok": True,
            "board_name": snap.board_name,
            "board_uuid": snap.board_uuid or snap.pcb_uuid,
            "pcb_uuid": snap.pcb_uuid,
            "drafts": drafts,
            "conditions": [d["condition"] for d in drafts],
            "follow_up_questions": follow_up_questions,
            "question_pruning": pruning_report,
            "notice": "草案中的电压/电容仅基于原理图网络名与标称容值初推，严禁未经工程师确认直接视作实测最严苛工况。",
        }

    def _tool_apply_manual_attestations(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_overrides = args.get("overrides")
        normalized = normalize_manual_overrides(raw_overrides)
        if not normalized:
            return {"ok": False, "error": "overrides 不能为空数组"}
        for item in normalized:
            target = item.get("target")
            field_name = item.get("field")
            reviewer = item.get("reviewer")
            note = item.get("note")
            if target not in ("original", "candidate"):
                raise ValueError("每条人工补证的 target 必须是 original 或 candidate")
            if not isinstance(field_name, str) or not field_name.strip():
                raise ValueError("每条人工补证必须指定非空 field 字段名")
            if not isinstance(reviewer, str) or not reviewer.strip():
                raise ValueError("人工补证必须提供核对人 reviewer")
            if not isinstance(note, str) or len(note.strip()) < 6:
                raise ValueError("人工核对说明 note 至少需要 6 个字符")
            if "value" not in item or item["value"] is None:
                raise ValueError(f"人工补证 {target}.{field_name} 缺少 value")

        if bool(args.get("replace_existing", False)):
            self.manual_overrides = list(normalized)
        else:
            existing_map: dict[tuple[str, str, str], int] = {
                (
                    str(it.get("target") or ""),
                    str(it.get("field") or ""),
                    str(it.get("part_number") or "").strip().casefold(),
                ): i
                for i, it in enumerate(self.manual_overrides)
            }
            for item in normalized:
                k = (
                    str(item.get("target") or ""),
                    str(item.get("field") or ""),
                    str(item.get("part_number") or "").strip().casefold(),
                )
                if k in existing_map:
                    self.manual_overrides[existing_map[k]] = item
                else:
                    existing_map[k] = len(self.manual_overrides)
                    self.manual_overrides.append(item)

        return {
            "ok": True,
            "stored_count": len(self.manual_overrides),
            "active_attestations": self.manual_overrides,
            "notice": "已登记工程师人工核对补证；将在后续签核、横评与安全包络反推中自动生效（受单调防滥用护栏约束，仅可补齐 MANUAL_REVIEW 缺口，严禁翻转任何已有 REJECT）。",
        }

    def _tool_extract_datasheet(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path = args["pdf_path"]
        self._check_path_allowed(pdf_path)
        part_number = args["part_number"].strip()
        ev_json = args.get("evidence_json")
        if ev_json:
            self._check_path_allowed(ev_json)
        if Path(pdf_path).suffix.lower() == ".json":
            sheet = load_evidence_json(pdf_path)
        else:
            sheet = extract_datasheet(pdf_path, part_number, evidence_json=ev_json)
        self.sheets[sheet.part_number.upper()] = sheet
        self.sheets[part_number.upper()] = sheet

        compact_params = {}
        for k, p in sheet.params.items():
            compact_params[k] = {
                "value": p.value,
                "min_value": p.min_value,
                "max_value": p.max_value,
                "unit": p.unit,
                "value_type": p.value_type.value,
                "condition": p.condition,
                "section": p.evidence.section,
                "page": p.evidence.page,
                "doc_revision": p.evidence.doc_revision,
            }
        return {
            "ok": True,
            "role": args.get("role"),
            "part_number": sheet.part_number,
            "doc_revision": sheet.doc_revision,
            "package": sheet.package,
            "pinout": sheet.pinout,
            "missing_fields": sheet.missing_fields,
            "params": compact_params,
        }

    def _tool_run_signoff(self, args: dict[str, Any]) -> dict[str, Any]:
        orig_key = args["original_part"].strip().upper()
        cand_key = args["candidate_part"].strip().upper()
        if orig_key not in self.sheets:
            return {"ok": False, "error": f"原器件 {args['original_part']} 尚未调用 extract_datasheet_specs 抽取规格"}
        if cand_key not in self.sheets:
            return {"ok": False, "error": f"候选器件 {args['candidate_part']} 尚未调用 extract_datasheet_specs 抽取规格"}

        conditions = [OperatingCondition(**cd) for cd in args["conditions"]]
        contexts: dict[str, RefdesContext] = {}
        snap = self._load_board(args)
        if snap:
            for cond in conditions:
                ref = cond.refdes
                if ref in snap.components:
                    contexts[ref] = locate_refdes_context(snap, ref)
        orig_sheet, cand_sheet = self.sheets[orig_key], self.sheets[cand_key]
        req_thermal = bool(args.get("require_thermal_check", False))
        base_results = evaluate_multi_refdes(
            original=orig_sheet,
            candidate=cand_sheet,
            conditions=conditions,
            contexts=contexts or None,
            require_thermal_check=req_thermal,
        )
        overrides = self._collect_overrides_for_pair(orig_sheet, cand_sheet, args.get("manual_overrides"))
        if overrides:
            orig_u, cand_u, audit = apply_manual_overrides(orig_sheet, cand_sheet, "ldo", overrides)
            results = evaluate_multi_refdes(
                original=orig_u,
                candidate=cand_u,
                conditions=conditions,
                contexts=contexts or None,
                require_thermal_check=req_thermal,
            )
            assert_manual_overrides_did_not_clear_reject(base_results, results)
            for r in results:
                r.warnings.extend(audit)
        else:
            results = base_results
        return self._record_signoff_results(
            results, snap, args.get("board_uuid"),
            category="ldo",
            conditions_payload=[c.model_dump(mode="json") for c in conditions],
            orig_sheet=orig_sheet,
            cand_sheet=cand_sheet,
            applied_overrides=overrides,
            policy={"require_thermal_check": req_thermal},
        )

    def _tool_search_lcsc_device(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            bridge = LcedaCliBridge()
            doc = bridge.doctor()
            if not (doc.get("ok") and (doc.get("value") or {}).get("connected")):
                return {"ok": False, "error": "嘉立创EDA桌面客户端当前未连接，无法在线查询立创库"}
            sessions = bridge.session_list()
            if not sessions:
                return {"ok": False, "error": "未找到活动嘉立创EDA会话"}
            hit = bridge.lookup_lcsc_device(sessions[0]["sessionId"], args["query"])
            if not hit:
                return {"ok": False, "error": f"立创系统库未检索到: {args['query']}"}
            mpn = hit.get("manufacturerPart") or hit.get("name")
            if hit.get("supplierId") and mpn:
                self._library_mpns[hit["supplierId"].strip().upper()] = mpn.strip().upper()
            return {"ok": True, "device": hit}
        except LcedaCliError as exc:
            return {"ok": False, "error": str(exc)}

    def _tool_search_pdf_evidence(self, args: dict[str, Any]) -> dict[str, Any]:
        self._check_path_allowed(args["pdf_path"])
        return search_pdf_evidence(
            args["pdf_path"],
            query_terms=args.get("query_terms"),
            max_pages=int(args.get("max_pages", 6)),
        )

    def _tool_verify_and_register_spec_sheet(self, args: dict[str, Any]) -> dict[str, Any]:
        self._check_path_allowed(args["pdf_path"])
        sheet, rejected = verify_grounded_spec_sheet(args["pdf_path"], args["spec_sheet"])
        self.sheets[sheet.part_number.upper()] = sheet
        return {
            "ok": True,
            "part_number": sheet.part_number,
            "category": sheet.category,
            "verified_params": sorted(sheet.params.keys()),
            "missing_fields": sheet.missing_fields,
            "rejected_unverified_claims": rejected,
        }

    def _tool_extract_mosfet(self, args: dict[str, Any]) -> dict[str, Any]:
        self._check_path_allowed(args["pdf_path"])
        sheet = extract_mosfet_datasheet(args["pdf_path"], args["part_number"])
        self.sheets[sheet.part_number.upper()] = sheet
        self.sheets[args["part_number"].strip().upper()] = sheet
        compact_params = {
            k: {
                "value": p.value,
                "unit": p.unit,
                "value_type": p.value_type.value,
                "condition": p.condition,
                "section": p.evidence.section,
                "page": p.evidence.page,
            }
            for k, p in sheet.params.items()
        }
        return {
            "ok": True,
            "role": args.get("role"),
            "part_number": sheet.part_number,
            "doc_revision": sheet.doc_revision,
            "document_revision": sheet.doc_revision,
            "manufacturer": sheet.manufacturer,
            "package": sheet.package,
            "pinout": sheet.pinout,
            "vds_max_v": compact_params.get("vds_max", {}).get("value"),
            "id_cont_max_a": compact_params.get("id_max", {}).get("value"),
            "vgs_th_max_v": compact_params.get("vgs_th_max", {}).get("value"),
            "rds_on_max_mohm": compact_params.get("rds_on_max", {}).get("value"),
            "rds_on_tiers": [t.model_dump(mode="json") for t in sheet.rds_on_tiers],
            "ambient_ratings": [r.model_dump(mode="json") for r in sheet.ambient_ratings],
            "pd_max_w": compact_params.get("pd_max", {}).get("value"),
            "missing_fields": sheet.missing_fields,
            "params": compact_params,
        }

    def _tool_run_mosfet_signoff(self, args: dict[str, Any]) -> dict[str, Any]:
        orig_key = args["original_part"].strip().upper()
        cand_key = args["candidate_part"].strip().upper()
        if orig_key not in self.sheets or cand_key not in self.sheets:
            return {"ok": False, "error": "请先调用 extract_mosfet_specs 或 verify_and_register_spec_sheet 抽取原件与候选件规格"}
        conditions = [MosfetOperatingCondition(**cd) for cd in args["conditions"]]
        contexts: dict[str, RefdesContext] = {}
        snap = self._load_board(args)
        if snap:
            for cond in conditions:
                if cond.refdes in snap.components:
                    contexts[cond.refdes] = locate_refdes_context(snap, cond.refdes)
        orig_sheet, cand_sheet = self.sheets[orig_key], self.sheets[cand_key]
        base_results = evaluate_multi_mosfet(
            original=orig_sheet,
            candidate=cand_sheet,
            conditions=conditions,
            contexts=contexts or None,
        )
        overrides = self._collect_overrides_for_pair(orig_sheet, cand_sheet, args.get("manual_overrides"))
        if overrides:
            orig_u, cand_u, audit = apply_manual_overrides(orig_sheet, cand_sheet, "mosfet", overrides)
            results = evaluate_multi_mosfet(
                original=orig_u,
                candidate=cand_u,
                conditions=conditions,
                contexts=contexts or None,
            )
            assert_manual_overrides_did_not_clear_reject(base_results, results)
            for r in results:
                r.warnings.extend(audit)
        else:
            results = base_results
        return self._record_signoff_results(
            results, snap, args.get("board_uuid"),
            category="mosfet",
            conditions_payload=[c.model_dump(mode="json") for c in conditions],
            orig_sheet=orig_sheet,
            cand_sheet=cand_sheet,
            applied_overrides=overrides,
            policy={},
        )

    def _tool_run_generic_signoff(self, args: dict[str, Any]) -> dict[str, Any]:
        orig_key = args["original_part"].strip().upper()
        cand_key = args["candidate_part"].strip().upper()
        if orig_key not in self.sheets or cand_key not in self.sheets:
            return {"ok": False, "error": "请先通过 verify_and_register_spec_sheet 注册已核验的原件与候选件规格"}
        cond = GenericOperatingCondition(**args["condition"])
        ctx = None
        snap = self._load_board(args)
        if snap:
            if cond.refdes not in snap.components:
                raise ValueError(f"工程中没有位号 {cond.refdes}")
            ctx = locate_refdes_context(snap, cond.refdes)
        res = evaluate_generic_substitution(self.sheets[orig_key], self.sheets[cand_key], cond, ctx)
        return self._record_signoff_results(
            [res], snap, args.get("board_uuid"),
            category="generic",
            conditions_payload=[cond.model_dump(mode="json")],
            orig_sheet=self.sheets[orig_key],
            cand_sheet=self.sheets[cand_key],
            applied_overrides=[],
            policy={},
        )

    def _tool_analyze_operating_envelope(self, args: dict[str, Any]) -> dict[str, Any]:
        category = str(args.get("category") or "").strip().lower()
        if category not in ("ldo", "mosfet"):
            return {"ok": False, "error": "category 仅支持 ldo 或 mosfet"}
        orig_key = args["original_part"].strip().upper()
        cand_key = args["candidate_part"].strip().upper()
        if orig_key not in self.sheets or cand_key not in self.sheets:
            return {"ok": False, "error": "请先抽取原器件与候选器件的原厂 PDF 规格后再运行安全包络反推"}

        orig_sheet, cand_sheet = self.sheets[orig_key], self.sheets[cand_key]
        snap = self._load_board(args)
        ctx = None
        cond_raw = args["condition"]
        if not isinstance(cond_raw, dict) or not str(cond_raw.get("refdes") or "").strip():
            return {"ok": False, "error": "condition 必须是包含 refdes 的工况对象"}
        norm_ref = str(cond_raw["refdes"]).strip()
        if snap and norm_ref in snap.components:
            ctx = locate_refdes_context(snap, norm_ref)

        overrides = self._collect_overrides_for_pair(orig_sheet, cand_sheet, args.get("manual_overrides"))
        if category == "ldo":
            cond = OperatingCondition(**cond_raw)
            req_thermal = bool(args.get("require_thermal_check", False))
            corners_raw = args.get("ambient_corners_c")
            corners = tuple(float(x) for x in corners_raw) if corners_raw else (25.0, 45.0, 65.0, 85.0)
            if overrides:
                base_res = evaluate_multi_refdes(orig_sheet, cand_sheet, [cond], {cond.refdes: ctx} if ctx else None,
                                                 require_thermal_check=req_thermal)
                orig_u, cand_u, audit = apply_manual_overrides(orig_sheet, cand_sheet, "ldo", overrides)
                upd_res = evaluate_multi_refdes(orig_u, cand_u, [cond], {cond.refdes: ctx} if ctx else None,
                                                require_thermal_check=req_thermal)
                assert_manual_overrides_did_not_clear_reject(base_res, upd_res)
                out = analyze_ldo_envelope(orig_u, cand_u, cond, ctx,
                                           require_thermal_check=req_thermal, ambient_corners_c=corners)
                out["warnings"] = [*out.get("warnings", []), *audit]
                return out
            return analyze_ldo_envelope(orig_sheet, cand_sheet, cond, ctx,
                                        require_thermal_check=req_thermal, ambient_corners_c=corners)

        cond_m = MosfetOperatingCondition(**cond_raw)
        if overrides:
            base_res = evaluate_multi_mosfet(orig_sheet, cand_sheet, [cond_m], {cond_m.refdes: ctx} if ctx else None)
            orig_u, cand_u, audit = apply_manual_overrides(orig_sheet, cand_sheet, "mosfet", overrides)
            upd_res = evaluate_multi_mosfet(orig_u, cand_u, [cond_m], {cond_m.refdes: ctx} if ctx else None)
            assert_manual_overrides_did_not_clear_reject(base_res, upd_res)
            out = analyze_mosfet_envelope(orig_u, cand_u, cond_m, ctx)
            out["warnings"] = [*out.get("warnings", []), *audit]
            return out
        return analyze_mosfet_envelope(orig_sheet, cand_sheet, cond_m, ctx)

    def _tool_solve_power_branch_eco(self, args: dict[str, Any]) -> dict[str, Any]:
        orig_arg = str(args.get("original_part") or "").strip()
        cand_arg = str(args.get("candidate_part") or "").strip()
        orig_sheet = (
            self.sheets.get(orig_arg)
            or self.sheets.get(orig_arg.upper())
            or self.sheets.get("original")
        )
        cand_sheet = (
            self.sheets.get(cand_arg)
            or self.sheets.get(cand_arg.upper())
            or self.sheets.get("candidate")
        )
        if not orig_sheet or not cand_sheet:
            return {"ok": False, "error": "请先调用 extract_datasheet_specs 抽取原件和候选件手册规格"}

        snap = self._load_board(args)
        if snap is None:
            return {"ok": False, "error": "solve_power_branch_eco 需要提供有效的 project_dir 以解析真实电源支路拓扑"}

        cond_raw = args.get("condition")
        if not isinstance(cond_raw, dict) or not cond_raw.get("refdes"):
            return {"ok": False, "error": "condition 必须为包含 refdes 的单个工况对象"}
        cond = OperatingCondition(**cond_raw)
        if cond.refdes not in snap.components:
            return {"ok": False, "error": f"工程 {snap.board_name} 中不存在位号 {cond.refdes}"}

        peripheral_catalog: Optional[dict[str, Any]] = None
        if args.get("peripheral_catalog_path"):
            cat_path = self._check_path_allowed(args["peripheral_catalog_path"])
            peripheral_catalog = json.loads(Path(cat_path).read_text(encoding="utf-8-sig"))

        req_thermal = bool(args.get("require_thermal_check", False))
        overrides = self._collect_overrides_for_pair(orig_sheet, cand_sheet, args.get("manual_overrides"))
        orig_u, cand_u = orig_sheet, cand_sheet
        audit_warnings: list[str] = []
        if overrides:
            ctx = locate_refdes_context(snap, cond.refdes)
            base_res = evaluate_multi_refdes(
                orig_sheet, cand_sheet, [cond], {cond.refdes: ctx}, require_thermal_check=req_thermal,
            )
            orig_u, cand_u, audit_warnings = apply_manual_overrides(orig_sheet, cand_sheet, "ldo", overrides)
            upd_res = evaluate_multi_refdes(
                orig_u, cand_u, [cond], {cond.refdes: ctx}, require_thermal_check=req_thermal,
            )
            assert_manual_overrides_did_not_clear_reject(base_res, upd_res)

        out = solve_ldo_branch_substitution(
            orig_u,
            cand_u,
            cond,
            snapshot=snap,
            candidate_lcsc=args.get("candidate_lcsc"),
            require_thermal_check=req_thermal,
            peripheral_catalog=peripheral_catalog,
        )
        if audit_warnings:
            out["warnings"] = [*out.get("warnings", []), *audit_warnings]

        if "register_signoff" in args and type(args["register_signoff"]) is not bool:
            return {
                "ok": False,
                "error": f"register_signoff 必须为严格布尔类型（true/false），禁止传入 {args['register_signoff']!r}",
            }
        # 若带 board_uuid 或显式 register_signoff=True 且联合求解通过，登记为正式签核批次供多物料 ECO 复用
        want_register = (args.get("register_signoff") is True) or bool(args.get("board_uuid"))
        if want_register and out.get("resolution") == "JOINT_PASS_WITH_PERIPHERAL_ECO" and out.get("post_eco_signoff"):
            post_sr = RefdesSignOffResult(**out["post_eco_signoff"])
            reg = self._record_signoff_results(
                [post_sr],
                snap,
                args.get("board_uuid") or snap.pcb_uuid,
                category="ldo_branch_joint",
                conditions_payload=[post_sr.condition.model_dump(mode="json")],
                orig_sheet=orig_u,
                cand_sheet=cand_u,
                applied_overrides=overrides,
                policy={
                    "require_thermal_check": req_thermal,
                    "pre_eco_condition": cond.model_dump(mode="json"),
                    "original_baseline": out.get("original_baseline"),
                    "joint_plan_digest": out.get("joint_plan_digest"),
                    "required_peripheral_refdes": out.get("required_peripheral_refdes") or [],
                },
            )
            out["signoff_batch_id"] = reg["signoff_batch_id"]
        return out

    def _tool_optimize_board_kitting(self, args: dict[str, Any]) -> dict[str, Any]:
        attr_pct = float(args.get("default_attrition_pct", 0.0) or 0.0)
        feeder_loss = int(args.get("default_feeder_loss_qty", 0) or 0)
        if "acknowledge_baseline_risks" in args and type(args["acknowledge_baseline_risks"]) is not bool:
            return {
                "ok": False,
                "error": f"acknowledge_baseline_risks 必须为严格布尔类型（true/false），禁止传入 {args['acknowledge_baseline_risks']!r}",
            }
        ack_br = bool(args.get("acknowledge_baseline_risks", False))

        # 模式 1：多板共享库存池联合优化
        if args.get("boards"):
            inv = args.get("inventory")
            if not isinstance(inv, dict):
                return {"ok": False, "error": "多板共享库存模式必须提供 inventory 字典"}
            return optimize_multi_board_kitting(
                args["boards"],
                inv,
                default_attrition_pct=attr_pct,
                default_feeder_loss_qty=feeder_loss,
                acknowledge_baseline_risks=ack_br,
            )

        # 模式 2：单板直接传入 placements + inventory
        if args.get("placements"):
            inv = args.get("inventory")
            if not isinstance(inv, dict):
                return {"ok": False, "error": "placements 模式必须提供 inventory 字典"}
            if args.get("target_qty") is None:
                return {"ok": False, "error": "请提供 target_qty（目标生产套数）"}
            return optimize_single_board_kitting(
                args["placements"],
                inv,
                target_qty=int(args["target_qty"]),
                max_bom_variants=int(args.get("max_bom_variants", 2)),
                board_name=str(args.get("board_name") or "Board1"),
                default_attrition_pct=attr_pct,
                default_feeder_loss_qty=feeder_loss,
                acknowledge_baseline_risks=ack_br,
            )

        # 模式 3：端到端联算模式（先跑确定性 compare_candidates + 原设计基线风险核验，再做齐套求解）
        required_keys = ("category", "orig_pdf", "orig_part", "conditions", "target_qty")
        missing = [k for k in required_keys if args.get(k) is None]
        if missing:
            return {
                "ok": False,
                "error": f"optimize_board_kitting 需提供 placements/boards+inventory，或提供完整联算参数（缺少 {missing}）",
            }
        self._check_path_allowed(args["orig_pdf"])
        if args.get("project_dir"):
            self._check_path_allowed(args["project_dir"])
        if args.get("pricing_path"):
            self._check_path_allowed(args["pricing_path"])
        if args.get("candidates"):
            for entry in args["candidates"]:
                if isinstance(entry, dict) and (entry.get("pdf_path") or entry.get("pdf")):
                    self._check_path_allowed(entry.get("pdf_path") or entry.get("pdf"))
        else:
            self._check_path_allowed(args.get("datasheets_dir", "datasheets"))

        combined_overrides = list(self.manual_overrides)
        if args.get("manual_overrides"):
            combined_overrides.extend(normalize_manual_overrides(list(args["manual_overrides"])))

        cmp_report = compare_candidates(
            args["category"],
            args["orig_pdf"],
            args["orig_part"],
            args["conditions"],
            candidates=args.get("candidates"),
            datasheets_dir=args.get("datasheets_dir", "datasheets"),
            project_dir=args.get("project_dir"),
            board_name=args.get("board_name"),
            require_thermal_check=bool(args.get("require_thermal_check", False)),
            manual_overrides=combined_overrides or None,
            pricing_path=args.get("pricing_path"),
        )

        # 对 LDO / MOSFET 均核验原设计基线风险与板级身份溯源（物理身份错配直接禁用原件，绝不可通过确认基线风险绕过）
        baseline_risk_map: dict[str, tuple[bool, list[str]]] = {}
        prov_blocked: set[str] = set()
        snap = load_board_snapshot(args["project_dir"], board_name=args.get("board_name")) if args.get("project_dir") else None
        if args["category"] == "ldo":
            orig_sheet = extract_datasheet(args["orig_pdf"], args["orig_part"])
            orig_only_ov = self._collect_overrides_for_pair(orig_sheet, orig_sheet, combined_overrides)
            orig_eval_sheet = orig_sheet
            if orig_only_ov:
                orig_eval_sheet, _, _ = apply_manual_overrides(
                    orig_sheet, orig_sheet, "ldo", [o for o in orig_only_ov if o.get("target") == "original"],
                )
            for cond_raw in args["conditions"]:
                cond_obj = OperatingCondition(**cond_raw)
                ref_s = cond_obj.refdes.strip()
                if snap is not None and ref_s not in snap.components:
                    baseline_risk_map[ref_s] = (True, [f"位号 {ref_s} 未出现在板上"])
                    prov_blocked.add(ref_s)
                    continue
                ctx = locate_refdes_context(snap, ref_s) if (snap and ref_s in snap.components) else None
                env = analyze_ldo_envelope(
                    orig_eval_sheet, orig_eval_sheet, cond_obj, ctx,
                    require_thermal_check=bool(args.get("require_thermal_check", False)),
                )
                ob = env.get("original_baseline") or {}
                if ldo_baseline_blocks_original(ob):
                    prov_blocked.add(ref_s)
                if ob.get("has_baseline_risk"):
                    baseline_risk_map[ref_s] = (True, list(ob.get("baseline_risk_notes") or []))
        elif args["category"] == "mosfet":
            orig_sheet = extract_mosfet_datasheet(args["orig_pdf"], args["orig_part"])
            orig_only_ov = self._collect_overrides_for_pair(orig_sheet, orig_sheet, combined_overrides)
            orig_eval_sheet = orig_sheet
            if orig_only_ov:
                orig_eval_sheet, _, _ = apply_manual_overrides(
                    orig_sheet, orig_sheet, "mosfet", [o for o in orig_only_ov if o.get("target") == "original"],
                )
            for cond_raw in args["conditions"]:
                cond_obj = MosfetOperatingCondition(**cond_raw)
                ref_s = cond_obj.refdes.strip()
                if snap is not None and ref_s not in snap.components:
                    baseline_risk_map[ref_s] = (True, [f"位号 {ref_s} 未出现在板上"])
                    prov_blocked.add(ref_s)
                    continue
                ctx = locate_refdes_context(snap, ref_s) if (snap and ref_s in snap.components) else None
                self_res = evaluate_multi_mosfet(
                    orig_eval_sheet, orig_eval_sheet, [cond_obj], {ref_s: ctx} if ctx else None,
                )[0]
                if snap is not None:
                    apply_board_provenance_gate(snap, [self_res])
                if any(ck.check_id == "board_provenance" and ck.status == SignOffStatus.REJECT for ck in self_res.checks):
                    prov_blocked.add(ref_s)
                if self_res.status != SignOffStatus.PASS:
                    notes = [
                        f"原件 {orig_eval_sheet.part_number} 自检 {ck.check_id} ({ck.status.value}): {ck.reason}"
                        for ck in self_res.checks
                        if ck.status != SignOffStatus.PASS
                    ]
                    baseline_risk_map[ref_s] = (True, notes or [self_res.summary])

        placements = build_kitting_placements_from_compare_report(
            cmp_report,
            baseline_risk_by_refdes=baseline_risk_map,
            provenance_blocked_refdes=prov_blocked,
        )
        inv_dict: dict[str, dict[str, Any]] = {}
        if isinstance(args.get("inventory"), dict):
            inv_dict = dict(args["inventory"])
        elif args.get("pricing_path"):
            pricing_cat = load_pricing_catalog(args["pricing_path"])
            stock_ov = {
                str(k): int(v) for k, v in (args.get("stock_overrides") or {}).items()
            }
            inv_dict = build_inventory_from_pricing_catalog(pricing_cat, stock_overrides=stock_ov)
        elif args.get("stock_overrides"):
            inv_dict = {
                str(k): {"part_number": str(k), "available_qty": int(v)}
                for k, v in args["stock_overrides"].items()
            }
        else:
            return {"ok": False, "error": "联算模式需提供 inventory、pricing_path 或 stock_overrides 中的至少一项库存来源"}

        result = optimize_single_board_kitting(
            placements,
            inv_dict,
            target_qty=int(args["target_qty"]),
            max_bom_variants=int(args.get("max_bom_variants", 2)),
            board_name=str(args.get("board_name") or cmp_report.get("orig_part") or "Board1"),
            default_attrition_pct=attr_pct,
            default_feeder_loss_qty=feeder_loss,
            acknowledge_baseline_risks=ack_br,
        )
        result["compare_strategy_summary"] = cmp_report.get("strategy_summary")
        return result

    def _tool_compare_candidate_substitutes(self, args: dict[str, Any]) -> dict[str, Any]:
        self._check_path_allowed(args["orig_pdf"])
        if args.get("project_dir"):
            self._check_path_allowed(args["project_dir"])
        if args.get("pricing_path"):
            self._check_path_allowed(args["pricing_path"])
        if args.get("candidates"):
            for entry in args["candidates"]:
                if isinstance(entry, dict) and (entry.get("pdf_path") or entry.get("pdf")):
                    self._check_path_allowed(entry.get("pdf_path") or entry.get("pdf"))
        else:
            self._check_path_allowed(args.get("datasheets_dir", "datasheets"))

        combined_overrides = list(self.manual_overrides)
        if args.get("manual_overrides"):
            combined_overrides.extend(normalize_manual_overrides(list(args["manual_overrides"])))

        report = compare_candidates(
            args["category"], args["orig_pdf"], args["orig_part"], args["conditions"],
            candidates=args.get("candidates"), datasheets_dir=args.get("datasheets_dir", "datasheets"),
            project_dir=args.get("project_dir"), board_name=args.get("board_name"),
            require_thermal_check=args.get("require_thermal_check", False),
            manual_overrides=combined_overrides or None,
            pricing_path=args.get("pricing_path"),
        )
        # Keep the ranking evidence small enough for a tool message. A comparison does
        # not register a single-candidate sign-off for the session's ECO transaction.
        for row in report["ranking"]:
            for cell in row["per_refdes"].values():
                del cell["checks"]
        payload = {
            "ok": True,
            "category": report["category"],
            "orig_part": report["orig_part"],
            "refdes": report["refdes"],
            "ranking": report["ranking"],
            "ranking_rule": report["ranking_rule"],
            "per_refdes_recommendations": report["per_refdes_recommendations"],
            "board_strategy": report["board_strategy"],
            "bom_plan": report["bom_plan"],
            "strategy_summary": report["strategy_summary"],
        }
        if "pricing_meta" in report:
            payload["pricing_meta"] = report["pricing_meta"]
        if "applied_manual_overrides" in report:
            payload["applied_manual_overrides"] = report["applied_manual_overrides"]
            payload["unapplied_manual_overrides"] = report.get("unapplied_manual_overrides", [])
        return payload

    def _tool_export_signoff_deliverables(self, args: dict[str, Any]) -> dict[str, Any]:
        out_dir = self._check_path_allowed(args["out_dir"])
        if out_dir is None:
            raise ValueError("导出目录不能为空")
        for key in ("include_markdown", "include_html", "include_bom_csv", "include_trace"):
            if key in args and type(args[key]) is not bool:
                raise ValueError(f"{key} 必须为布尔值")
        for key in ("board_name", "candidate_lcsc"):
            if key in args and (not isinstance(args[key], str) or not args[key].strip()):
                raise ValueError(f"{key} 必须为非空字符串")
        if "project_dir" in args and not self._check_path_allowed(args["project_dir"]):
            raise ValueError("工程目录不能为空")
        pricing = None
        if args.get("pricing_path") is not None:
            pricing_path = self._check_path_allowed(args["pricing_path"])
            if pricing_path is None:
                raise ValueError("报价文件路径不能为空")
            pricing = load_pricing_catalog(pricing_path)

        filenames = {
            "signoff_markdown": "signoff_report.md", "eco_markdown": "eco_order.md",
            "audit_html": "signoff_audit.html", "split_bom_csv": "split_bom_lcsc.csv",
            "agent_trace_json": "agent_trace.json",
        }

        def clear_managed_files() -> dict[str, Any] | None:
            locked_files = []
            for name in filenames.values():
                path = out_dir / name
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    locked_files.append(str(path))
            if locked_files:
                return {
                    "ok": False, "locked_stale_files": locked_files,
                    "error": "旧批次文件被占用或无权删除，已停止导出，请解除占用后重试。" + "、".join(locked_files),
                }
            return None

        if self._last_signoff_failed:
            # 失效批次必须撤销旧交付，不能退回到上一次 PASS。
            return clear_managed_files() or {
                "ok": False,
                "error": "最近一次签核失败或未完成，已拒绝回退导出陈旧历史签核结果；请修复参数并重新签核后再导出。",
            }
        results = self.last_signoff_results
        if not results or not self.last_signoff_batch_id:
            return {"ok": False, "error": "当前会话尚无有效签核批次，请先完成签核再导出交付包"}

        inferred_project = (
            str(self._last_signoff_keys[0].project_path)
            if self._last_signoff_keys and self._last_signoff_keys[0].project_path is not None
            else None
        )
        inferred_board = (
            self._last_signoff_keys[0].board_uuid
            if self._last_signoff_keys and self._last_signoff_keys[0].board_uuid
            else None
        )
        project_dir = args.get("project_dir") or inferred_project
        board_selector = args.get("board_name") or inferred_board

        eco_obj = (
            self._last_eco_report_obj
            if (
                self._last_eco_report_obj is not None
                and self._last_eco_batch_id is not None
                and self._last_eco_batch_id == self.last_signoff_batch_id
                and self._last_eco_signoff_run_seq == self._signoff_run_seq
            )
            else None
        )

        pending: dict[str, str] = {}
        bom_stats: Optional[dict[str, Any]] = None
        cand_parts = {r.candidate_part for r in results}
        cand_part = next(iter(cand_parts)) if len(cand_parts) == 1 else None
        cand_lcsc = args.get("candidate_lcsc")
        if cand_part:
            cand_lcsc = resolve_candidate_lcsc(cand_part, cand_lcsc)
        elif cand_lcsc:
            raise ValueError("含多个候选料号的批次无法共用单个立创编号")
        want_bom = args.get("include_bom_csv", bool(project_dir))
        if want_bom or "project_dir" in args or "board_name" in args:
            if not project_dir:
                return {"ok": False, "error": "导出立创全板拆分 BOM CSV 需要提供 project_dir（或在签核时绑定工程）"}
            self._check_path_allowed(project_dir)
            snap = load_board_snapshot(project_dir, board_name=board_selector)
        if want_bom:
            if eco_obj and eco_obj.success and eco_obj.sandbox_project_dir:
                self._check_path_allowed(eco_obj.sandbox_project_dir)
            pending["split_bom_csv"] = render_lcsc_bom_csv(
                snap, results, candidate_lcsc=cand_lcsc, candidate_part=cand_part,
                eco_report=eco_obj, pricing_catalog=pricing,
            )
            bom_stats = {
                "board_name": snap.board_name,
                "delivered_parts": eco_obj.diffs.get("delivered_parts", {}) if eco_obj and eco_obj.success else {},
                "total_components": len(snap.components),
                "pass_refdes": [r.refdes for r in results if r.status == SignOffStatus.PASS],
                "kept_original_refdes": [r.refdes for r in results if r.status != SignOffStatus.PASS],
                "candidate_lcsc": cand_lcsc,
            }

        if args.get("include_markdown", True):
            pending["signoff_markdown"] = render_signoff_markdown(results, project_dir=project_dir)
            if eco_obj is not None:
                pending["eco_markdown"] = render_eco_order_markdown(eco_obj)
        if args.get("include_html", True):
            pending["audit_html"] = render_audit_html(results, eco_report=eco_obj)
        if args.get("include_trace", True):
            _prior_batch_tools = {
                "run_ldo_signoff",
                "run_mosfet_signoff",
                "run_generic_signoff",
                "solve_power_branch_eco",
                "analyze_operating_envelope",
                "optimize_board_kitting",
                "execute_sandbox_eco",
                "export_signoff_deliverables",
            }
            split_idx = max(0, min(self._last_signoff_trace_start_idx, len(self.tool_trace)))
            scoped_trace = [
                *[t for t in self.tool_trace[:split_idx] if t.get("tool") not in _prior_batch_tools],
                *self.tool_trace[split_idx:],
            ]
            bundle = {
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "signoff_batch_id": self.last_signoff_batch_id,
                "eco_batch_id": self._last_eco_batch_id if eco_obj is not None else None,
                "signoff_batch_meta": self._last_signoff_meta,
                "loaded_sheets": sorted({s.part_number for s in self.sheets.values()}),
                "manual_attestations": self.manual_overrides,
                "structured_verdicts": {r.refdes: r.status.value for r in results},
                "signoff_results": [r.model_dump(mode="json") for r in results],
                "last_eco_report": eco_obj.model_dump(mode="json") if eco_obj is not None else None,
                "session_tool_call_count": len(self.tool_trace),
                "batch_tool_trace": list(self.tool_trace[split_idx:]),
                "tool_trace": scoped_trace,
            }
            pending["agent_trace_json"] = json.dumps(bundle, ensure_ascii=False, indent=2)

        # 先把完整批次写入同一文件系统的临时目录。参数、渲染或暂存失败均不触碰旧包。
        out_dir.mkdir(parents=True, exist_ok=True)
        written = {}
        with TemporaryDirectory(dir=out_dir, prefix=".sg-") as tmp:
            for key, content in pending.items():
                (Path(tmp) / filenames[key]).write_bytes(content.encode("utf-8"))
            locked = clear_managed_files()
            if locked:
                return locked
            try:
                for key in pending:
                    dest = out_dir / filenames[key]
                    (Path(tmp) / filenames[key]).replace(dest)
                    written[key] = str(dest)
            except OSError:
                locked = clear_managed_files()
                if locked:
                    return locked
                raise

        return {
            "ok": True,
            "signoff_batch_id": self.last_signoff_batch_id,
            "out_dir": str(out_dir),
            "written_files": written,
            "bom_stats": bom_stats,
        }

    def _tool_get_session_audit_state(self, _args: dict[str, Any]) -> dict[str, Any]:
        seen_sheets: dict[str, dict[str, Any]] = {}
        for sheet in self.sheets.values():
            if sheet.part_number in seen_sheets:
                continue
            seen_sheets[sheet.part_number] = {
                "part_number": sheet.part_number,
                "category": sheet.category,
                "manufacturer": sheet.manufacturer,
                "doc_revision": sheet.doc_revision,
                "package": sheet.package,
                "missing_fields": list(sheet.missing_fields),
                "param_count": len(sheet.params),
            }

        missing_checklist: list[dict[str, Any]] = []
        last_summary: list[dict[str, Any]] = []
        for r in self.last_signoff_results:
            gaps = sorted({g for ck in r.checks for g in ck.missing_evidence})
            last_summary.append({
                "refdes": r.refdes,
                "original_part": r.original_part,
                "candidate_part": r.candidate_part,
                "status": r.status.value,
                "signoff_scope": r.signoff_scope,
                "max_safe_ambient_c": r.max_safe_ambient_c,
                "missing_evidence": gaps,
            })
            for ck in r.checks:
                if ck.missing_evidence:
                    missing_checklist.append({
                        "refdes": r.refdes,
                        "check_id": ck.check_id,
                        "missing_evidence": list(ck.missing_evidence),
                    })

        return {
            "ok": True,
            "last_signoff_batch_id": self.last_signoff_batch_id,
            "last_eco_batch_id": self._last_eco_batch_id,
            "loaded_sheets": seen_sheets,
            "active_manual_attestations_count": len(self.manual_overrides),
            "active_manual_attestations": self.manual_overrides,
            "last_signoff": last_summary,
            "all_verdicts": self.structured_verdicts,
            "missing_evidence_checklist": missing_checklist,
            "eco_policy": {
                "allow_write_eco": self.allow_write_eco,
                "has_confirm_callback": self.confirm_eco_callback is not None,
                "write_eco_authorized_oob": bool(self.allow_write_eco or self.confirm_eco_callback is not None),
                "last_eco_executed": self.last_eco_report is not None,
            },
            "allowed_base_dirs": [str(p) for p in self.allowed_base_dirs],
            "tool_call_count": len(self.tool_trace),
        }

    def _record_signoff_results(
        self,
        results: list[RefdesSignOffResult],
        snap: BoardSnapshot | None,
        board_uuid: str | None,
        *,
        category: str = "unknown",
        conditions_payload: Optional[list[dict[str, Any]]] = None,
        orig_sheet: Optional[DeviceSpecSheet] = None,
        cand_sheet: Optional[DeviceSpecSheet] = None,
        applied_overrides: Optional[list[dict[str, Any]]] = None,
        policy: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        self._signoff_run_seq += 1
        if snap is not None:
            apply_board_provenance_gate(snap, results)
        project = Path(snap.project_dir).resolve() if snap else None
        pcb_uuid = snap.pcb_uuid if snap and board_uuid else None
        self._last_signoff_keys = []
        if len({r.refdes for r in results}) != len(results):
            raise ValueError("同一批签核包含重复位号")
        for result in results:
            key = SignoffKey(project, pcb_uuid, result.refdes, result.original_part.strip().upper(),
                             result.candidate_part.strip().upper())
            self.signoff_by_key.pop(key, None)
            self.signoff_by_key[key] = result
            self._last_signoff_keys.append(key)

        def _sheet_fp(sheet: Optional[DeviceSpecSheet]) -> Optional[dict[str, Any]]:
            if sheet is None:
                return None
            return sheet.model_dump(mode="json")

        batch_material = {
            "category": category,
            "project_path": str(project) if project is not None else None,
            "pcb_uuid": pcb_uuid,
            "board_snapshot_fingerprint": snapshot_fingerprint(snap) if snap is not None else None,
            "conditions": conditions_payload or [],
            "original_sheet": _sheet_fp(orig_sheet),
            "candidate_sheet": _sheet_fp(cand_sheet),
            "applied_overrides": applied_overrides or [],
            "policy": policy or {},
            "verdicts": [
                {
                    "refdes": r.refdes,
                    "original_part": r.original_part,
                    "candidate_part": r.candidate_part,
                    "status": r.status.value,
                    "signoff_scope": r.signoff_scope,
                    "condition": r.condition.model_dump(mode="json") if r.condition else None,
                }
                for r in results
            ],
        }
        digest = hashlib.sha256(
            json.dumps(batch_material, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
        self._last_signoff_failed = False
        self.last_signoff_batch_id = f"sgb_{digest}"
        self._last_signoff_meta = {
            "signoff_batch_id": self.last_signoff_batch_id,
            "category": category,
            "project_path": str(project) if project is not None else None,
            "pcb_uuid": pcb_uuid,
            "policy": policy or {},
            "applied_overrides_count": len(applied_overrides or []),
        }
        return {
            "ok": True,
            "signoff_batch_id": self.last_signoff_batch_id,
            "board_uuid": board_uuid,
            "pcb_uuid": pcb_uuid,
            "results": [r.model_dump(mode="json") for r in results],
        }

    @property
    def last_signoff_results(self) -> list[RefdesSignOffResult]:
        return [self.signoff_by_key[k] for k in self._last_signoff_keys]

    @property
    def structured_verdicts(self) -> dict[str, str]:
        return {k.refdes: result.status.value for k, result in self.signoff_by_key.items()}

    def _tool_execute_eco(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self._last_signoff_keys:
            return {"ok": False, "error": "尚未执行签核，严禁跳过签核直接改版"}

        if any(not k.board_uuid for k in self._last_signoff_keys):
            return {"ok": False, "error": "签核缺少 board_uuid，须带目标工程与 UUID 重新签核"}
        snap = self._load_board(args)
        if not snap or any((k.project_path, k.board_uuid) != (Path(snap.project_dir).resolve(), snap.pcb_uuid)
                           for k in self._last_signoff_keys):
            return {"ok": False, "error": "ECO 目标工程或 board_uuid 与最近签核不一致"}
        self._check_path_allowed(args["sandbox_root"])
        if args.get("report_dir"):
            self._check_path_allowed(args["report_dir"])

        target = args["candidate_lcsc_or_name"].strip().upper()
        if target.startswith("C") and target[1:].isdigit() and target not in self._library_mpns:
            self._tool_search_lcsc_device({"query": target})
            if target not in self._library_mpns:
                return {"ok": False, "error": f"缺少立创编号 {target} 对应的候选料号证据"}
        target_mpn = self._library_mpns.get(target, target)
        for key in self._last_signoff_keys:
            if self.signoff_by_key[key].status != SignOffStatus.PASS:
                continue
            comp = snap.components.get(key.refdes)
            placed = (comp.manufacturer_part or comp.device_name).strip().upper() if comp else None
            if placed != key.original_mpn or target_mpn != key.candidate_mpn:
                return {"ok": False, "error": f"{key.refdes} 板上原件或 ECO 库目标与签核料号不一致"}

        req_batch_id = args.get("signoff_batch_id")
        if req_batch_id is not None and str(req_batch_id).strip() != self.last_signoff_batch_id:
            return {
                "ok": False,
                "error": f"signoff_batch_id 不匹配（传入 {req_batch_id!r}，当前签核批次 {self.last_signoff_batch_id!r}），已拒绝跨批次 ECO",
            }

        raw_dry_run = args.get("dry_run", True)
        if type(raw_dry_run) is not bool:
            return {
                "ok": False,
                "error": f"dry_run 必须为严格布尔类型（true/false），禁止传入 {raw_dry_run!r}",
            }
        raw_user_confirmed = args.get("user_confirmed", False)
        if type(raw_user_confirmed) is not bool:
            return {
                "ok": False,
                "error": f"user_confirmed 必须为严格布尔类型（true/false），禁止传入 {raw_user_confirmed!r}",
            }
        dry_run = raw_dry_run
        user_confirmed = raw_user_confirmed
        eco_plan_items = args.get("eco_plan_items")
        is_multipart = isinstance(eco_plan_items, list) and len(eco_plan_items) > 0
        pass_results = [r for r in self.last_signoff_results if r.status.value == "PASS"]
        pass_refs = [r.refdes for r in pass_results]
        keep_refs = [r.refdes for r in self.last_signoff_results if r.status.value != "PASS"]
        if not is_multipart:
            req_p_map = {
                r.refdes: [it.get("refdes") for it in r.required_peripheral_plan if isinstance(it, dict) and it.get("refdes")]
                for r in pass_results
                if r.required_peripheral_plan
            }
            if req_p_map:
                return {
                    "ok": False,
                    "error": (
                        f"联合签核位号 {req_p_map} 绑定了必备外围器件升级，"
                        "严禁通过单物料 execute_sandbox_eco 省略外围器件单独替换主芯片；请传入完整的 eco_plan_items。"
                    ),
                }
        orig_parts = sorted({r.original_part for r in self.last_signoff_results})
        cand_parts = sorted({r.candidate_part for r in self.last_signoff_results})
        thermal_unverified = [
            r.refdes for r in pass_results
            if r.thermal_evaluated is False
            or r.signoff_scope in {
                "electrical_only_thermal_unverified",
                "ambient_25c_only_unverified_high_temp",
                "ambient_derated_25c_rdson_unverified",
            }
        ]
        if is_multipart:
            execution_mode = "multipart_sandbox_preview_dry_run" if dry_run else "multipart_live_editor_write_sandbox_eco"
        else:
            execution_mode = "sandbox_copy_preview_dry_run" if dry_run else "live_editor_write_sandbox_eco"
        plan_summary = {
            "signoff_batch_id": self.last_signoff_batch_id,
            "execution_mode": execution_mode,
            "project_dir": str(snap.project_dir),
            "board_name": snap.board_name,
            "pcb_uuid": snap.pcb_uuid,
            "original_parts": orig_parts,
            "candidate_parts": cand_parts,
            "candidate_lcsc_or_name": args["candidate_lcsc_or_name"],
            "sandbox_root": str(args["sandbox_root"]),
            "pass_refdes": pass_refs,
            "preserve_refdes": keep_refs,
            "eco_plan_items": eco_plan_items if is_multipart else None,
            "signoff_scopes": {r.refdes: r.signoff_scope for r in self.last_signoff_results},
            "thermal_unverified_refdes": thermal_unverified,
        }
        if not dry_run and not user_confirmed:
            return {
                "ok": False,
                "confirmation_required": True,
                "plan": plan_summary,
                "error": (
                    f"需要用户显式确认后才允许写盘 ECO（计划在隔离副本替换: {pass_refs}，保留原件: {keep_refs}）。"
                    "请先向工程师展示签核结果与改版范围，获确认后再传 user_confirmed=true。"
                ),
                "manual_rework_guidance": build_manual_rework_guidance(self.last_signoff_results),
            }
        if not dry_run:
            if self.confirm_eco_callback is not None:
                approved = bool(self.confirm_eco_callback(plan_summary))
                if not approved:
                    return {
                        "ok": False,
                        "confirmation_required": True,
                        "oob_confirmation_denied": True,
                        "plan": plan_summary,
                        "error": "宿主带外人工确认已拒绝本次写盘 ECO，原工程与工作副本零改动。",
                        "manual_rework_guidance": build_manual_rework_guidance(self.last_signoff_results),
                    }
            elif not self.allow_write_eco:
                return {
                    "ok": False,
                    "confirmation_required": True,
                    "host_write_gate_blocked": True,
                    "plan": plan_summary,
                    "error": (
                        "安全护栏已拦截写盘 ECO：模型单独传入 user_confirmed=true 不足以授权改板写盘；"
                        "请由宿主终端/MCP 客户端显式开启 --allow-write-eco 或配置带外 confirm_eco_callback 人工确认。"
                    ),
                    "manual_rework_guidance": build_manual_rework_guidance(self.last_signoff_results),
                }

        if is_multipart:
            report = execute_multipart_transactional_eco(
                original_project_dir=snap.project_dir,
                signoff_results=self.last_signoff_results,
                eco_plan_items=eco_plan_items,
                sandbox_root=args["sandbox_root"],
                board_name=snap.pcb_uuid,
                dry_run=dry_run,
                require_bound_snapshot=True,
                strict_peripheral_plan=True,
                expected_primary_lcsc=args.get("candidate_lcsc_or_name"),
            )
        else:
            report = execute_transactional_eco(
                original_project_dir=snap.project_dir,
                signoff_results=self.last_signoff_results,
                candidate_lcsc_or_name=args["candidate_lcsc_or_name"],
                sandbox_root=args["sandbox_root"],
                board_name=snap.pcb_uuid,
                dry_run=dry_run, require_bound_snapshot=True,
            )
        dump = report.model_dump(mode="json")
        self.last_eco_report = dump
        self._last_eco_report_obj = report
        self._last_eco_signoff_keys = list(self._last_signoff_keys)
        self._last_eco_batch_id = self.last_signoff_batch_id
        self._last_eco_signoff_run_seq = self._signoff_run_seq

        written_reports: dict[str, str] = {}
        if args.get("report_dir"):
            rdir = Path(args["report_dir"])
            rdir.mkdir(parents=True, exist_ok=True)
            md_path = rdir / "eco_audit_report.md"
            html_path = rdir / "eco_audit_report.html"
            md_path.write_text(render_eco_order_markdown(report), encoding="utf-8")
            html_path.write_text(
                render_audit_html(self.last_signoff_results, eco_report=report),
                encoding="utf-8",
            )
            written_reports = {"markdown": str(md_path), "html": str(html_path)}

        return {
            "ok": report.success or (dry_run and not report.errors),
            "dry_run": dry_run,
            "execution_mode": execution_mode,
            "signoff_batch_id": self.last_signoff_batch_id,
            "written_reports": written_reports,
            "manual_rework_guidance": build_manual_rework_guidance(self.last_signoff_results),
            "report": dump,
        }


def _summarize_tool_result(tool_name: str, result: dict[str, Any]) -> dict[str, Any]:
    if not result.get("ok", True):
        return {"error": result.get("error")}
    if tool_name in ("run_ldo_signoff", "run_mosfet_signoff", "run_generic_signoff"):
        return {
            "verdicts": {
                r["refdes"]: r["status"] for r in result.get("results", [])
            }
        }
    if tool_name in ("extract_datasheet_specs", "extract_mosfet_specs"):
        return {
            "part_number": result.get("part_number"),
            "doc_revision": result.get("doc_revision"),
            "missing_fields": result.get("missing_fields"),
            "param_count": len(result.get("params") or {}),
        }
    if tool_name == "inspect_eprj3_board":
        return {
            "board_name": result.get("board_name"),
            "component_count": result.get("component_count"),
            "pcb_component_count": result.get("pcb_component_count"),
        }
    if tool_name == "scan_board_risks":
        return {
            "board_name": result.get("board_name"),
            "active_groups": result.get("active_groups"),
            "high_risk_groups": result.get("high_risk_groups"),
        }
    if tool_name == "draft_operating_conditions":
        qp = result.get("question_pruning") or {}
        return {
            "board_name": result.get("board_name"),
            "draft_count": len(result.get("drafts") or []),
            "pruning_enabled": qp.get("pruning_enabled"),
            "minimal_question_count": qp.get("minimal_question_count"),
            "pruned_question_count": qp.get("pruned_question_count"),
            "question_reduction_pct": qp.get("question_reduction_pct"),
        }
    if tool_name == "analyze_operating_envelope":
        env = result.get("envelope") or {}
        return {
            "refdes": result.get("refdes"),
            "verdict": result.get("verdict"),
            "ta_max_safe_c": env.get("ta_max_safe_c"),
            "id_rms_max_by_pd_a": env.get("id_rms_max_by_pd_a"),
        }
    if tool_name == "solve_power_branch_eco":
        return {
            "refdes": result.get("refdes"),
            "resolution": result.get("resolution"),
            "direct_verdict": result.get("direct_verdict"),
            "joint_verdict": result.get("joint_verdict"),
            "peripheral_change_count": len(result.get("peripheral_changes") or []),
            "eco_item_count": len(result.get("multi_part_eco_plan") or []),
        }
    if tool_name == "optimize_board_kitting":
        if "plans" in result:
            mk = (result.get("plans") or {}).get("max_buildable_kitting") or {}
            base = (result.get("plans") or {}).get("baseline_original") or {}
            return {
                "target_qty": result.get("target_qty"),
                "baseline_boards": base.get("kitting_upper_bound_boards"),
                "max_kitting_boards": mk.get("kitting_upper_bound_boards"),
                "engineering_cleared_boards": mk.get("engineering_cleared_boards"),
                "rescued_boards": result.get("kitting_rescued_boards"),
            }
        return {
            "board_count": result.get("board_count"),
            "total_target_boards": result.get("total_target_boards"),
            "total_kitting_upper_bound_boards": result.get("total_kitting_upper_bound_boards"),
            "global_inventory_conserved": result.get("global_inventory_conserved"),
        }
    if tool_name == "apply_manual_attestations":
        return {"stored_count": result.get("stored_count")}
    if tool_name == "export_signoff_deliverables":
        return {"written_files": list((result.get("written_files") or {}).keys())}
    return {"keys": list(result.keys())}


def _run_tool_loop(
    client: Any,
    provider: ProviderConfig,
    session: SpecGuardToolSession,
    messages: list[dict[str, Any]],
    max_rounds: int,
) -> tuple[str, int, int, int]:
    total_prompt_tokens = 0
    total_completion_tokens = 0
    final_answer = ""
    rounds_used = 0

    for round_idx in range(1, max_rounds + 1):
        rounds_used = round_idx
        req_kwargs: dict[str, Any] = {
            "model": provider.model,
            "messages": messages,
            "tools": TOOL_SCHEMAS,
            "tool_choice": "auto",
            "temperature": provider.temperature,
            "max_tokens": provider.max_tokens,
        }
        if provider.extra_body:
            req_kwargs["extra_body"] = provider.extra_body

        resp = client.chat.completions.create(**req_kwargs)
        usage = getattr(resp, "usage", None)
        if usage is not None:
            total_prompt_tokens += int(getattr(usage, "prompt_tokens", 0) or 0)
            total_completion_tokens += int(getattr(usage, "completion_tokens", 0) or 0)

        msg = resp.choices[0].message
        tool_calls = getattr(msg, "tool_calls", None) or []

        assistant_entry: dict[str, Any] = {
            "role": "assistant",
            "content": msg.content or "",
        }
        if tool_calls:
            assistant_entry["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in tool_calls
            ]
        messages.append(assistant_entry)

        if not tool_calls:
            final_answer = msg.content or ""
            break

        for tc in tool_calls:
            fn_name = tc.function.name
            raw_args = tc.function.arguments or "{}"
            try:
                parsed_args = json.loads(raw_args)
            except json.JSONDecodeError as exc:
                parsed_args = {}
                tool_output = {"ok": False, "error": f"工具参数 JSON 解析失败: {exc}", "raw": raw_args}
            else:
                tool_output = session.dispatch(fn_name, parsed_args)

            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "name": fn_name,
                "content": json.dumps(tool_output, ensure_ascii=False),
            })
    else:
        final_answer = "达到最大工具调用轮次限制，任务中止。"

    return final_answer, rounds_used, total_prompt_tokens, total_completion_tokens


def _resolve_openai_client(
    provider: ProviderConfig,
    client_factory: Optional[Callable[[ProviderConfig], Any]] = None,
) -> Any:
    if client_factory is not None:
        return client_factory(provider)
    api_key = provider.resolve_api_key()
    if not api_key:
        raise ValueError(
            f"厂商 {provider.vendor} 未配置 API Key（请设置 {provider.api_key_env or 'SPECGUARD_API_KEY'}）"
        )
    return OpenAI(api_key=api_key, base_url=provider.base_url)


def run_agent_task(
    provider: ProviderConfig,
    user_prompt: str,
    max_rounds: int = 12,
    client_factory: Optional[Callable[[ProviderConfig], Any]] = None,
    *,
    allow_write_eco: bool = False,
    confirm_eco_callback: Optional[Callable[[dict[str, Any]], bool]] = None,
    allowed_base_dirs: Optional[list[str | Path]] = None,
    session: Optional[SpecGuardToolSession] = None,
) -> dict[str, Any]:
    """在指定模型厂商上运行一次完整的 SpecGuard-EDA 工具调用任务，返回结构化全链路日志。"""
    t_start = time.perf_counter()
    started_at = datetime.now().isoformat(timespec="seconds")

    client = _resolve_openai_client(provider, client_factory=client_factory)
    tool_session = session or SpecGuardToolSession(
        allowed_base_dirs=allowed_base_dirs,
        allow_write_eco=allow_write_eco,
        confirm_eco_callback=confirm_eco_callback,
    )
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    final_answer, rounds_used, total_prompt_tokens, total_completion_tokens = _run_tool_loop(
        client, provider, tool_session, messages, max_rounds=max_rounds,
    )
    duration_sec = round(time.perf_counter() - t_start, 3)

    return {
        "vendor": provider.vendor,
        "model": provider.model,
        "base_url": provider.base_url,
        "started_at": started_at,
        "duration_sec": duration_sec,
        "rounds_used": rounds_used,
        "prompt_tokens": total_prompt_tokens,
        "completion_tokens": total_completion_tokens,
        "tool_trace": tool_session.tool_trace,
        "structured_verdicts": tool_session.structured_verdicts,
        "signoff_results": [r.model_dump(mode="json") for r in tool_session.signoff_by_key.values()],
        "manual_attestations": tool_session.manual_overrides,
        "eco_report": tool_session.last_eco_report,
        "final_answer": final_answer,
    }


def run_interactive_agent_session(
    provider: ProviderConfig,
    *,
    max_rounds: int = 12,
    initial_prompt: Optional[str] = None,
    allow_write_eco: bool = False,
    confirm_eco_callback: Optional[Callable[[dict[str, Any]], bool]] = None,
    allowed_base_dirs: Optional[list[str | Path]] = None,
    client_factory: Optional[Callable[[ProviderConfig], Any]] = None,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
) -> dict[str, Any]:
    """启动多轮交互式 SpecGuard-EDA 硬件审查会话（支持缺证追问、人工补证、安全包络与宿主带外确认 ECO）。"""
    t_start = time.perf_counter()
    started_at = datetime.now().isoformat(timespec="seconds")

    client = _resolve_openai_client(provider, client_factory=client_factory)
    session = SpecGuardToolSession(
        allowed_base_dirs=allowed_base_dirs,
        allow_write_eco=allow_write_eco,
        confirm_eco_callback=confirm_eco_callback,
    )
    messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
    total_prompt_tokens = 0
    total_completion_tokens = 0
    total_rounds = 0
    turns: list[dict[str, Any]] = []

    output_fn("SpecGuard-EDA 交互式硬件替代审查会话已启动（命令: /state 查看进度, /export <目录> 导出交付包, /exit 退出）。")

    pending_input = initial_prompt
    while True:
        if pending_input is not None:
            user_text = pending_input.strip()
            pending_input = None
        else:
            try:
                user_text = input_fn("\n工程师> ").strip()
            except EOFError:
                break
        if not user_text:
            continue
        low = user_text.lower()
        if low in ("/exit", "/quit", "exit", "quit"):
            break
        if low == "/state":
            state = session.dispatch("get_session_audit_state", {})
            output_fn(json.dumps(state, ensure_ascii=False, indent=2))
            continue
        if low.startswith("/export"):
            parts = user_text.split(maxsplit=1)
            out_dir = parts[1].strip() if len(parts) > 1 else "reports/agent_deliverables"
            res = session.dispatch("export_signoff_deliverables", {"out_dir": out_dir})
            output_fn(json.dumps(res, ensure_ascii=False, indent=2))
            continue

        messages.append({"role": "user", "content": user_text})
        ans, r_used, p_tok, c_tok = _run_tool_loop(client, provider, session, messages, max_rounds=max_rounds)
        total_rounds += r_used
        total_prompt_tokens += p_tok
        total_completion_tokens += c_tok
        turns.append({"user": user_text, "assistant": ans, "rounds_used": r_used})
        output_fn(f"\nSpecGuard-EDA>\n{ans}")

    duration_sec = round(time.perf_counter() - t_start, 3)
    return {
        "vendor": provider.vendor,
        "model": provider.model,
        "base_url": provider.base_url,
        "started_at": started_at,
        "duration_sec": duration_sec,
        "turns": turns,
        "rounds_used": total_rounds,
        "prompt_tokens": total_prompt_tokens,
        "completion_tokens": total_completion_tokens,
        "tool_trace": session.tool_trace,
        "structured_verdicts": session.structured_verdicts,
        "signoff_results": [r.model_dump(mode="json") for r in session.signoff_by_key.values()],
        "manual_attestations": session.manual_overrides,
        "eco_report": session.last_eco_report,
        "final_answer": turns[-1]["assistant"] if turns else "",
    }
