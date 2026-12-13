"""SpecGuard-EDA 多模型兼容工具调用 Agent 执行器。

采用标准 OpenAI Chat Completions Tool-Calling 协议（兼容 DeepSeek、通义千问 Qwen、
智谱 GLM、月之暗面 Kimi、字节豆包 Doubao、OpenAI、Gemini OpenAI-Compat、MiniMax 等主流模型厂商）。
所有电气裕量计算、推荐工作边界与绝对最大值隔离、以及事务副本 ECO 均由本地确定性引擎执行，
大模型负责意图编排、工程/手册取证调度、缺证反问与工程化结论汇总。
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, NamedTuple, Optional

from openai import OpenAI

from specguard_eda.cli_bridge import LcedaCliBridge, LcedaCliError
from specguard_eda.compare_engine import DEFAULT_LDO_CANDIDATES, DEFAULT_MOSFET_CANDIDATES, compare_candidates
from specguard_eda.datasheet_evidence import extract_datasheet, load_evidence_json
from specguard_eda.eco_transaction import apply_board_provenance_gate, execute_transactional_eco
from specguard_eda.eprj3_parser import load_board_snapshot, locate_refdes_context
from specguard_eda.models import (
    BoardSnapshot,
    DeviceSpecSheet,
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
from specguard_eda.pdf_grounding import (
    extract_mosfet_datasheet,
    search_pdf_evidence,
    verify_grounded_spec_sheet,
)
from specguard_eda.reporting import (
    build_manual_rework_guidance,
    render_audit_html,
    render_eco_order_markdown,
    render_signoff_markdown,
)
from specguard_eda.signoff_engine import evaluate_multi_refdes

SYSTEM_PROMPT = """你是 SpecGuard-EDA（板级替代料适配审查与事务级 ECO 复验 Agent），服务于使用嘉立创EDA专业版（.eprj3）的硬件工程师。

你必须严格遵守以下不可违背的工程护栏：
1. **按器件品类取证与签核**：LDO 使用 `extract_datasheet_specs` 抽取原件与候选件的原厂 PDF（或指定证据 JSON），再调用 `run_ldo_signoff`。功率 MOSFET 使用 `extract_mosfet_specs` 分别抽取两份原厂 PDF，再调用 `run_mosfet_signoff`。规格均须可追溯至手册版本与页码。
2. **绝不凭空假设板卡工况**：每个位号仅传入工程师提供的工况。LDO 的输入范围、输出电压、负载、EN 电平、有效输出电容或 MOSFET 的漏源电压、负载电流、栅极驱动如有缺失，应传 `null`，依据工具列出的缺证项向工程师追问。MOSFET 最高环境温度用于核对 ID 与 PD 的稳态降额档。若给出 LDO 最高环境温度，必须传入 `ambient_temp_max_c`，并依据 `thermal_tj` 核验结温热裕量。
3. **严格隔离额定值等级**：绝不将 `Absolute Maximum Ratings`（绝对最大值）当作 `Recommended Operating Conditions`（推荐工作条件）；绝不将 `Typical`（典型值）当作 `Guaranteed Min/Max`（保证边界）。所有定量裕量与三态结论必须以对应签核工具返回值为依据。
4. **同料不同位号逐个审查**：板上多个同料号位号（如 `U3` 与 `U7`）可能处于不同供电轨与负载工况，必须逐位号独立传入各自工况并分别给出结论；严禁因为 `U3` 通过而把 `U7` 一并放行。
5. **事务级安全 ECO**：取得目标工程的 board_uuid 并在签核工具中传入。只有当用户明确要求改版，且存在 `PASS` 位号时，才可调用 `execute_sandbox_eco`；对于 `REJECT` 与 `MANUAL_REVIEW` 位号，绝不得改版，必须明确告知保留原件且原工程零改动。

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
                },
                "required": ["original_part", "candidate_part", "conditions"],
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
                    "dry_run": {"type": "boolean", "description": "true 表示仅做预检与沙箱副本规划，false 表示调用嘉立创EDA CLI真实写入并重开复验"},
                    "user_confirmed": {"type": "boolean", "description": "仅当用户明确确认执行改版时设为 true；当 dry_run=false 且 user_confirmed=false 时将拦截写盘并返回待确认计划"},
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


class SpecGuardToolSession:
    """持有单次 Agent 对话期间的确定性工具状态（已抽取的手册、工程快照、签核结论与审计日志）。"""

    def __init__(self, allowed_base_dirs: Optional[list[str | Path]] = None) -> None:
        self.sheets: dict[str, DeviceSpecSheet] = {}
        self.signoff_by_key: dict[SignoffKey, RefdesSignOffResult] = {}
        self._last_signoff_keys: list[SignoffKey] = []
        self._library_mpns = {lcsc: part.upper() for _, part, lcsc in (*DEFAULT_LDO_CANDIDATES, *DEFAULT_MOSFET_CANDIDATES)
                              if lcsc}
        self.last_eco_report: Optional[dict[str, Any]] = None
        self.tool_trace: list[dict[str, Any]] = []
        self.allowed_base_dirs = [Path(d).resolve() for d in (allowed_base_dirs or [])]

    def dispatch(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            handler_map: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
                "inspect_eprj3_board": self._tool_inspect_board,
                "locate_refdes": self._tool_locate_refdes,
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
                if tool_name in {"run_ldo_signoff", "run_mosfet_signoff", "run_generic_signoff"}:
                    self._last_signoff_keys = []
                result = handler_map[tool_name](arguments)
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
        snap = load_board_snapshot(args["project_dir"], board_name=args.get("board_name"))
        located: dict[str, Any] = {}
        missing: list[str] = []
        for ref in args.get("refdes_list", []):
            try:
                ctx = locate_refdes_context(snap, ref)
                located[ref] = {
                    "refdes": ctx.refdes,
                    "device_name": ctx.schematic_component.device_name,
                    "manufacturer_part": ctx.schematic_component.manufacturer_part,
                    "lcsc_part": ctx.schematic_component.lcsc_part,
                    "footprint": ctx.schematic_component.footprint,
                    "pin_nets": ctx.pin_nets,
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

    def _tool_extract_datasheet(self, args: dict[str, Any]) -> dict[str, Any]:
        pdf_path = args["pdf_path"]
        part_number = args["part_number"].strip()
        ev_json = args.get("evidence_json")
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

        contexts: dict[str, RefdesContext] = {}
        snap = _agent_board(args)
        if snap:
            for cond_d in args["conditions"]:
                ref = cond_d["refdes"]
                if ref in snap.components:
                    contexts[ref] = locate_refdes_context(snap, ref)

        conditions = [OperatingCondition(**cd) for cd in args["conditions"]]
        results = evaluate_multi_refdes(
            original=self.sheets[orig_key],
            candidate=self.sheets[cand_key],
            conditions=conditions,
            contexts=contexts or None,
            require_thermal_check=args.get("require_thermal_check", False),
        )
        return self._record_signoff_results(results, snap, args.get("board_uuid"))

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
        return search_pdf_evidence(
            args["pdf_path"],
            query_terms=args.get("query_terms"),
            max_pages=int(args.get("max_pages", 6)),
        )

    def _tool_verify_and_register_spec_sheet(self, args: dict[str, Any]) -> dict[str, Any]:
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
        contexts: dict[str, RefdesContext] = {}
        snap = _agent_board(args)
        if snap:
            for cd in args["conditions"]:
                if cd["refdes"] in snap.components:
                    contexts[cd["refdes"]] = locate_refdes_context(snap, cd["refdes"])
        conditions = [MosfetOperatingCondition(**cd) for cd in args["conditions"]]
        results = evaluate_multi_mosfet(
            original=self.sheets[orig_key],
            candidate=self.sheets[cand_key],
            conditions=conditions,
            contexts=contexts or None,
        )
        return self._record_signoff_results(results, snap, args.get("board_uuid"))

    def _tool_run_generic_signoff(self, args: dict[str, Any]) -> dict[str, Any]:
        orig_key = args["original_part"].strip().upper()
        cand_key = args["candidate_part"].strip().upper()
        if orig_key not in self.sheets or cand_key not in self.sheets:
            return {"ok": False, "error": "请先通过 verify_and_register_spec_sheet 注册已核验的原件与候选件规格"}
        cond = GenericOperatingCondition(**args["condition"])
        ctx = None
        snap = _agent_board(args)
        if snap:
            if cond.refdes not in snap.components:
                raise ValueError(f"工程中没有位号 {cond.refdes}")
            ctx = locate_refdes_context(snap, cond.refdes)
        res = evaluate_generic_substitution(self.sheets[orig_key], self.sheets[cand_key], cond, ctx)
        return self._record_signoff_results([res], snap, args.get("board_uuid"))

    def _tool_compare_candidate_substitutes(self, args: dict[str, Any]) -> dict[str, Any]:
        report = compare_candidates(
            args["category"], args["orig_pdf"], args["orig_part"], args["conditions"],
            candidates=args.get("candidates"), datasheets_dir=args.get("datasheets_dir", "datasheets"),
            project_dir=args.get("project_dir"), board_name=args.get("board_name"),
            require_thermal_check=args.get("require_thermal_check", False),
        )
        # Keep the ranking evidence small enough for a tool message. A comparison does
        # not register a single-candidate sign-off for the session's ECO transaction.
        for row in report["ranking"]:
            for cell in row["per_refdes"].values():
                del cell["checks"]
        return {"ok": True, "category": report["category"], "orig_part": report["orig_part"],
                "refdes": report["refdes"], "ranking": report["ranking"], "ranking_rule": report["ranking_rule"],
                "per_refdes_recommendations": report["per_refdes_recommendations"],
                "board_strategy": report["board_strategy"], "bom_plan": report["bom_plan"],
                "strategy_summary": report["strategy_summary"]}

    def _record_signoff_results(self, results: list[RefdesSignOffResult], snap: BoardSnapshot | None,
                                board_uuid: str | None) -> dict[str, Any]:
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
        return {"ok": True, "board_uuid": board_uuid, "pcb_uuid": pcb_uuid,
                "results": [r.model_dump(mode="json") for r in results]}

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
        snap = _agent_board(args)
        if not snap or any((k.project_path, k.board_uuid) != (Path(snap.project_dir).resolve(), snap.pcb_uuid)
                           for k in self._last_signoff_keys):
            return {"ok": False, "error": "ECO 目标工程或 board_uuid 与最近签核不一致"}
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

        dry_run = bool(args.get("dry_run", True))
        user_confirmed = bool(args.get("user_confirmed", False))
        if not dry_run and not user_confirmed:
            pass_refs = [r.refdes for r in self.last_signoff_results if r.status.value == "PASS"]
            keep_refs = [r.refdes for r in self.last_signoff_results if r.status.value != "PASS"]
            return {
                "ok": False,
                "confirmation_required": True,
                "error": (
                    f"需要用户显式确认后才允许写盘 ECO（计划在隔离副本替换: {pass_refs}，保留原件: {keep_refs}）。"
                    "请先向工程师展示签核结果与改版范围，获确认后再传 user_confirmed=true。"
                ),
                "manual_rework_guidance": build_manual_rework_guidance(self.last_signoff_results),
            }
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
    return {"keys": list(result.keys())}


def run_agent_task(
    provider: ProviderConfig,
    user_prompt: str,
    max_rounds: int = 12,
    client_factory: Optional[Callable[[ProviderConfig], Any]] = None,
) -> dict[str, Any]:
    """在指定模型厂商上运行一次完整的 SpecGuard-EDA 工具调用任务，返回结构化全链路日志。"""
    t_start = time.perf_counter()
    started_at = datetime.now().isoformat(timespec="seconds")

    if client_factory is not None:
        client = client_factory(provider)
    else:
        api_key = provider.resolve_api_key()
        if not api_key:
            raise ValueError(
                f"厂商 {provider.vendor} 未配置 API Key（请设置 {provider.api_key_env or 'SPECGUARD_API_KEY'}）"
            )
        client = OpenAI(api_key=api_key, base_url=provider.base_url)

    session = SpecGuardToolSession()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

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
        "tool_trace": session.tool_trace,
        "structured_verdicts": session.structured_verdicts,
        "signoff_results": [r.model_dump(mode="json") for r in session.signoff_by_key.values()],
        "eco_report": session.last_eco_report,
        "final_answer": final_answer,
    }
