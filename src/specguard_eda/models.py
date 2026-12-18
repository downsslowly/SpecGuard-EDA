"""SpecGuard-EDA 核心数据契约（跨工程解析、跨手册签核、CLI 事务 ECO 与多模型 Agent 共享）。"""
from __future__ import annotations

import re
from datetime import datetime
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, field_validator


class SignOffStatus(str, Enum):
    """三态签核结论：满足已核约束 / 明确不兼容 / 缺证据或仅典型值转人工复核。"""

    PASS = "PASS"
    REJECT = "REJECT"
    MANUAL_REVIEW = "MANUAL_REVIEW"


class SpecValueType(str, Enum):
    """原厂手册数值性质，严禁将典型值或绝对最大值混作推荐保证边界。"""

    GUARANTEED_MIN = "GUARANTEED_MIN"
    GUARANTEED_MAX = "GUARANTEED_MAX"
    TYPICAL = "TYPICAL"
    NOMINAL = "NOMINAL"
    RANGE = "RANGE"


class EvidenceRef(BaseModel):
    """可溯源至原厂 Datasheet 具体版本、章节与页码的条款引用。"""

    part_number: str
    datasheet_file: str
    doc_revision: Optional[str] = None
    section: str
    page: int
    table_or_clause: Optional[str] = None
    quote: str = ""


class EngineerAttestation(EvidenceRef):
    """Request-scoped evidence created after PDF grounding, with no claimed PDF page."""

    section: Literal["Engineer Attestation (人工核对补证)"] = "Engineer Attestation (人工核对补证)"
    table_or_clause: Literal["[MANUAL_OVERRIDE]"] = "[MANUAL_OVERRIDE]"
    page: int = Field(default=0, ge=0)
    datasheet_file: Literal[""] = ""
    reviewer: str = Field(min_length=1)
    verified_at: str = Field(min_length=1)

    @field_validator("verified_at")
    @classmethod
    def check_timestamp(cls, value: str) -> str:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", value):
            raise ValueError("verified_at 必须是含 T 和时区的 ISO-8601 时间戳")
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value


class SpecParameter(BaseModel):
    """单条带单位、数值性质与适用条件的电气规格参数。"""

    name: str
    value: Optional[float] = None
    min_value: Optional[float] = None
    max_value: Optional[float] = None
    unit: str
    value_type: SpecValueType
    condition: Optional[str] = None
    evidence: EngineerAttestation | EvidenceRef


class RdsOnTemperatureLimit(BaseModel):
    """An additional junction-temperature row under the same printed VGS test point."""

    tj_c: float = Field(allow_inf_nan=False)
    rds_on_max_mohm: float = Field(gt=0, allow_inf_nan=False)
    quote: str


class RdsOnTier(EvidenceRef):
    """One explicitly rated gate-voltage test point from the resistance table."""

    vgs_test_v: float = Field(gt=0, allow_inf_nan=False)
    rds_on_max_mohm: float = Field(gt=0, allow_inf_nan=False)
    rating_basis: SpecValueType
    temperature_condition: Optional[str] = None
    temperature_limits: list[RdsOnTemperatureLimit] = Field(default_factory=list)


class AttestedRdsOnTier(RdsOnTier, EngineerAttestation):
    """An engineer-verified resistance at one explicitly declared gate voltage."""


class MosfetAmbientRating(EvidenceRef):
    """An ambient-qualified drain current (A) or dissipation (W) from a ratings table."""

    param_key: Literal["id_max", "pd_max"]
    temp_c: float = Field(allow_inf_nan=False)
    value: float = Field(gt=0, allow_inf_nan=False)
    mounting_note: Optional[EvidenceRef] = None
    steady_state: bool = True


class DeviceSpecSheet(BaseModel):
    """单个完整料号的结构化手册约束集合。"""

    part_number: str
    manufacturer: Optional[str] = None
    package: Optional[str] = None
    category: str = "LDO_FIXED"
    pinout: dict[str, str] = Field(default_factory=dict)
    params: dict[str, SpecParameter] = Field(default_factory=dict)
    rds_on_tiers: list[AttestedRdsOnTier | RdsOnTier] = Field(default_factory=list)
    ambient_ratings: list[MosfetAmbientRating] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    datasheet_file: Optional[str] = None
    doc_revision: Optional[str] = None


class OperatingCondition(BaseModel):
    """目标位号在具体板卡上的真实运行工况（须标明来源，缺失项不得静默假设）。"""

    model_config = ConfigDict(extra="forbid")

    refdes: str
    vin_min_v: Optional[float] = None
    vin_max_v: Optional[float] = None
    vout_expected_v: Optional[float] = None
    iout_max_ma: Optional[float] = None
    en_high_min_v: Optional[float] = None
    en_high_max_v: Optional[float] = None
    en_low_min_v: Optional[float] = None
    en_low_max_v: Optional[float] = None
    cout_nominal_uf: Optional[float] = None
    cout_effective_uf: Optional[float] = None
    cout_esr_mohm: Optional[float] = None
    ambient_temp_max_c: Optional[float] = None
    source_note: str = "user_declared"

    @field_validator("refdes")
    @classmethod
    def _strip_refdes(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("refdes 不能为空")
        return s


class MosfetOperatingCondition(BaseModel):
    """功率 MOSFET 位号在具体板卡上的真实运行工况（缺失项须留 None 触发人工复核）。"""

    model_config = ConfigDict(extra="forbid")

    refdes: str
    channel: Optional[str] = None  # "N" 或 "P"
    vds_max_v: Optional[float] = None
    vgs_drive_max_v: Optional[float] = None
    vgs_drive_min_v: Optional[float] = None
    id_max_a: Optional[float] = None
    id_rms_a: Optional[float] = None
    pd_budget_w: Optional[float] = None
    ambient_temp_max_c: Optional[float] = None
    source_note: str = "user_declared"

    @field_validator("refdes")
    @classmethod
    def _strip_refdes(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("refdes 不能为空")
        return s


class GenericConstraint(BaseModel):
    """通用器件任意推荐工作边界约束（供 DC-DC / 运放 / 电平转换 / TVS / 比较器等全品类复用）。"""

    param_key: str
    title: str
    operator: Literal["max_le", "min_ge", "capability_ge", "eq"]  # capability_ge means guaranteed min >= board
    board_value: Optional[float] = None
    unit: str
    abs_max_param_key: Optional[str] = None
    allow_abs_max_only: bool = False


class GenericOperatingCondition(BaseModel):
    """通用 IC 位号的逐项板卡工况集合。"""

    refdes: str
    constraints: list[GenericConstraint] = Field(default_factory=list)
    source_note: str = "user_declared"

    @field_validator("refdes")
    @classmethod
    def _strip_refdes(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("refdes 不能为空")
        return s


class CheckItemResult(BaseModel):
    """单条电气/封装适配核验项的定量判定结果。"""

    check_id: str
    title: str
    status: SignOffStatus
    margin: Optional[float] = None
    unit: Optional[str] = None
    formula: str = ""
    reason: str
    evidence: list[AttestedRdsOnTier | EngineerAttestation | EvidenceRef] = Field(default_factory=list)
    missing_evidence: list[str] = Field(default_factory=list)
    selected_rds_on_tier: Optional[AttestedRdsOnTier | RdsOnTier] = None
    pd_est_w: Optional[float] = None


class RefdesSignOffResult(BaseModel):
    """单个位号的完整替代料签核结论。"""

    refdes: str
    original_part: str
    candidate_part: str
    original_manufacturer: Optional[str] = None
    candidate_manufacturer: Optional[str] = None
    status: SignOffStatus
    summary: str
    checks: list[CheckItemResult] = Field(default_factory=list)
    supply_net: Optional[str] = None
    output_net: Optional[str] = None
    en_net: Optional[str] = None
    gnd_net: Optional[str] = None
    associated_caps: list[str] = Field(default_factory=list)
    condition: OperatingCondition
    thermal_evaluated: Optional[bool] = None
    signoff_scope: Optional[str] = None
    max_safe_ambient_c: Optional[float] = None
    warnings: list[str] = Field(default_factory=list)
    evidence_origin: Optional[Literal["demo_preset", "synthetic_demo", "user_json", "pdf_grounded"]] = None
    project_fingerprint: Optional[str] = None
    board_uuid: Optional[str] = None
    required_peripheral_plan: list[dict[str, Any]] = Field(default_factory=list)
    # 仅保留交付复核所需的原签核电容边界，避免重读已变化的手册或丢失人工核验证据。
    board_cap_limits: dict[str, SpecParameter] = Field(default_factory=dict)
    board_pinout: dict[str, str] = Field(default_factory=dict)


class ComponentInstance(BaseModel):
    """原理图板上真实放置的器件实例（已与库定义文档严格隔离）。"""

    primitive_id: str
    refdes: str
    device_name: str
    lcsc_part: Optional[str] = None
    manufacturer_part: Optional[str] = None
    footprint: Optional[str] = None
    value: Optional[str] = None
    raw_values: list[str] = Field(default_factory=list)
    voltage_rating: Optional[str] = None
    raw_voltage_ratings: list[str] = Field(default_factory=list)
    schematic_name: Optional[str] = None
    page_name: Optional[str] = None
    x: Optional[float] = None
    y: Optional[float] = None
    rotation: Optional[float] = None
    properties: dict[str, Any] = Field(default_factory=dict)
    add_into_bom: bool = True
    pin_nets: dict[str, str] = Field(default_factory=dict)
    pin_names: dict[str, str] = Field(default_factory=dict)


class PcbComponentSnapshot(BaseModel):
    """PCB 上单个器件位号的封装、坐标、朝向及全部焊盘→网络映射快照。"""

    primitive_id: str
    refdes: str
    footprint: Optional[str] = None
    device_name: Optional[str] = None
    manufacturer_part: Optional[str] = None
    lcsc_part: Optional[str] = None
    value: Optional[str] = None
    raw_values: list[str] = Field(default_factory=list)
    voltage_rating: Optional[str] = None
    raw_voltage_ratings: list[str] = Field(default_factory=list)
    raw_identity_texts: list[str] = Field(default_factory=list)
    x: Optional[float] = None
    y: Optional[float] = None
    rotation: Optional[float] = None
    layer: Optional[str] = None
    pad_nets: dict[str, str] = Field(default_factory=dict)
    pad_geometries: list[dict[str, Any]] = Field(default_factory=list)
    footprint_pad_digest: str = ""
    # 仅保存编号、网络与实际绑定的物理焊盘摘要。编辑器可重新生成图元 ID。
    pad_net_bindings: list[tuple[str, str, str]] = Field(default_factory=list)
    pad_net_integrity_issues: list[dict[str, Any]] = Field(default_factory=list)


class BoardSnapshot(BaseModel):
    """选定 Board 的全工程结构化快照（用于位号定位与改前/改后防旁改 Diff）。"""

    project_dir: str
    project_name: str
    board_name: str
    board_uuid: Optional[str] = None
    pcb_uuid: Optional[str] = None
    schematic_files: list[str] = Field(default_factory=list)
    pcb_files: list[str] = Field(default_factory=list)
    components: dict[str, ComponentInstance] = Field(default_factory=dict)
    pcb_components: dict[str, PcbComponentSnapshot] = Field(default_factory=dict)
    duplicate_refdes_issues: list[dict[str, Any]] = Field(default_factory=list)
    ticket_conflicts: list[dict[str, Any]] = Field(default_factory=list)
    bom_groups: dict[str, list[str]] = Field(default_factory=dict)
    nets: dict[str, list[str]] = Field(default_factory=dict)
    pcb_track_count: int = 0
    pcb_via_count: int = 0
    pcb_copper_count: int = 0
    pcb_copper_digest: str = ""
    pcb_routing_digest: str = ""


class RefdesContext(BaseModel):
    """定位到的目标位号及其在原理图/PCB/BOM 中的关联上下文。"""

    refdes: str
    schematic_component: ComponentInstance
    pcb_component: Optional[PcbComponentSnapshot] = None
    board_has_pcb: bool = False
    duplicate_refdes_issues: list[dict[str, Any]] = Field(default_factory=list)
    ticket_conflicts: list[dict[str, Any]] = Field(default_factory=list)
    pad_net_integrity_issues: list[dict[str, Any]] = Field(default_factory=list)
    sch_pin_nets: dict[str, str] = Field(default_factory=dict)
    pcb_pad_nets: dict[str, str] = Field(default_factory=dict)
    net_integrity_issues: list[dict[str, Any]] = Field(default_factory=list)
    net_conflict: bool = False
    pin_nets: dict[str, str] = Field(default_factory=dict)
    supply_net: Optional[str] = None
    output_net: Optional[str] = None
    en_net: Optional[str] = None
    gnd_net: Optional[str] = None
    gate_net: Optional[str] = None
    source_net: Optional[str] = None
    drain_net: Optional[str] = None
    associated_caps: list[dict[str, Any]] = Field(default_factory=list)
    associated_neighbors: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def has_board_topology(self) -> bool:
        comp = self.schematic_component
        return bool(self.board_has_pcb or comp.pin_names or comp.pin_nets or self.pcb_component is not None)


def normalize_refdes_contexts(contexts: Optional[dict[str, RefdesContext]]) -> dict[str, RefdesContext]:
    """允许只提供部分位号。校验整个映射，防止空键、覆盖或绑定到其他位号。"""
    normalized = {}
    for key, ctx in (contexts or {}).items():
        ref = key.strip() if isinstance(key, str) else ""
        if not ref or ref in normalized:
            raise ValueError(f"上下文位号为空或重复，{key!r}")
        if not isinstance(ctx, RefdesContext) or ref != ctx.refdes.strip():
            raise ValueError(f"上下文键与位号不匹配，{key!r}")
        normalized[ref] = ctx
    return normalized


class EcoAuditReport(BaseModel):
    """整目录事务副本 ECO 执行与保存重开四项硬断言审计报告。"""

    success: bool
    rolled_back: bool
    original_project_dir: str
    sandbox_project_dir: Optional[str] = None
    target_refdes_replaced: list[str] = Field(default_factory=list)
    target_refdes_preserved: list[str] = Field(default_factory=list)
    precheck_clean: bool = False
    bom_verified: bool = False
    pad_net_verified: bool = False
    zero_collateral_drift: bool = False
    drc_no_regression: bool = False
    format_validate_ok: bool = False
    diffs: dict[str, Any] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    signoff_results: list[RefdesSignOffResult] = Field(default_factory=list)
