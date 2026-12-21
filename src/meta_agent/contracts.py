"""
创建日期：2026-09-08
文件功能：实现初版意图、计划、事实、事件及原生运行状态契约。
"""

import json
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator


def utcnow() -> datetime:
    return datetime.now(UTC)


def identifier(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def fingerprint(value: Any) -> str:
    return sha256(
        json.dumps(
            value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
        ).encode()
    ).hexdigest()


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


Domain = Literal[
    "conversation",
    "irego",
    "iremo",
    "iretour",
    "irecog",
    "assessment",
    "scene",
    "doctors",
    "health",
    "product",
    "help",
    "hospital",
]
GoalKind = Literal[
    "chat",
    "iretour",
    "irecog",
    "assessment",
    "hospital_query",
    "irego",
    "rehab_overview",
    "rehab_history",
    "rehab_session",
    "rehab_trend",
    "report",
    "scene_action",
    "doctor_query",
    "knowledge_query",
    "unsupported",
]
OutcomeStatus = Literal[
    "succeeded",
    "partial",
    "unavailable",
    "failed",
    "cancelled",
    "clarification",
    "unsupported",
    "blocked_dependency",
    "skipped_condition",
]
RunStatus = Literal[
    "running",
    "succeeded",
    "partial",
    "unavailable",
    "failed",
    "cancelled",
    "clarification",
    "unsupported",
    "blocked_dependency",
    "skipped_condition",
]
ActionDeliveryStatus = Literal[
    "ready",
    "dispatched",
    "delivery_unknown",
]
Effect = Literal["read", "prepare_artifact", "emit_frontend_action"]
Capability = Literal[
    "iretour.execute",
    "irecog.execute",
    "assessment.execute",
    "hospital.query",
    "hospital.directory",
    "irego.execute",
    "rehab.overview",
    "rehab.history",
    "rehab.resolve_session",
    "rehab.session",
    "rehab.trend",
    "rehab.single_report",
    "rehab.trend_report",
    "scene.resolve",
    "scene.dispatch",
    "scene.instruction",
    "doctors.search",
    "knowledge.search",
    "knowledge.company",
    "chat.history",
    "answer.compose",
]


class Selector(StrictModel):
    mode: Literal[
        "none",
        "current_ref",
        "latest_record",
        "latest_usable",
        "previous_record",
        "ordinal",
        "date_range",
        "latest_count",
        "recent_ordinal_range",
    ] = "none"
    count: int | None = Field(default=None, ge=1, le=100)
    start: str | None = None
    end: str | None = None
    candidate_ref: str | None = None
    start_ordinal: int | None = Field(default=None, ge=1, le=10000)
    end_ordinal: int | None = Field(default=None, ge=1, le=10000)


class Condition(StrictModel):
    text: str = Field(min_length=1, max_length=500)
    source_goal_ids: list[str] = Field(min_length=1, max_length=6)


class IReGoRequest(StrictModel):
    """Planner 对 IReGo 的唯一高层业务请求；内部工具链由固定 Workflow 决定。"""

    operation: Literal["overview", "history", "session", "trend"]
    selector: Selector = Field(default_factory=Selector)
    topics: list[str] = Field(default_factory=list, max_length=10)
    need_artifact: bool = False
    force_refresh: bool = False


ActivityScope = Literal[
    "straight_primary",
    "straight_secondary",
    "reaction_primary",
    "reaction_secondary",
    "balance_bridge",
    "vibration",
    "transverse",
    "stride",
    "sideway",
    "gait_assessment",
]


class IReTourRequest(IReGoRequest):
    activity_scope: ActivityScope = "straight_primary"


class IReCogRequest(IReGoRequest):
    """IReCog 认知测评的唯一高层业务请求；内部工具链由固定 Workflow 决定。"""


class AssessmentRequest(IReGoRequest):
    """线上量表测评的唯一高层业务请求；内部工具链由固定 Workflow 决定。"""

    scale_type: int | None = Field(default=None, ge=1, le=99)


class HospitalRequest(StrictModel):
    scope: Literal["institution", "comparison", "platform"] = "institution"
    hospital_id: int | None = Field(default=None, gt=0)
    hospital_name: str | None = Field(default=None, max_length=200)
    hospital_ids: list[int] = Field(default_factory=list, max_length=2)
    section: Literal[
        "all", "overview", "consultation", "rooms", "assessment_training", "records", "analysis"
    ] = "all"
    # 相对日期窗口由代码按 Asia/Shanghai 计算；date_mode="range" 时才使用 start_date/end_date。
    date_mode: (
        Literal[
            "this_month", "last_month", "last_7_days", "last_30_days", "today", "yesterday", "range"
        ]
        | None
    ) = None
    start_date: str | None = None
    end_date: str | None = None
    output_mode: Literal["analysis", "report", "analysis_and_report"] = Field(
        default="analysis",
        description=("用户要求报表图片时用 analysis_and_report；否则用 analysis。"),
    )
    analysis_depth: Literal["summary", "standard"] = "standard"


class Goal(StrictModel):
    goal_id: str = Field(min_length=1, max_length=160)
    kind: GoalKind
    domain: Domain
    query_span: str
    selector: Selector = Field(default_factory=Selector)
    topics: list[str] = Field(default_factory=list, max_length=10)
    output: Literal["answer", "list", "artifact", "action", "answer_and_artifact"] = "answer"
    excluded_outputs: list[Literal["artifact", "action"]] = Field(
        default_factory=list, max_length=2
    )
    after_goal_ids: list[str] = Field(default_factory=list, max_length=6)
    missing_slots: list[str] = Field(default_factory=list, max_length=8)
    clarification: str | None = None
    condition: Condition | None = None
    irego: IReGoRequest | None = None
    iretour: IReTourRequest | None = None
    irecog: IReCogRequest | None = None
    assessment: AssessmentRequest | None = None
    hospital: HospitalRequest | None = None


class IntentDecision(StrictModel):
    contract_type: Literal["IntentDecision"] = "IntentDecision"
    schema_version: Literal["1.0"] = "1.0"
    decision: Literal["execute", "respond", "clarify", "unsupported"]
    goals: list[Goal] = Field(default_factory=list, max_length=6)
    decision_summary: str = Field(default="", max_length=500)


class Binding(StrictModel):
    argument: str
    source_kind: Literal["task_output", "evidence_index"]
    source_id: str
    field: Literal["session_ref", "window", "artifact_ref", "evidence_id", "space_id", "action_ref"]
    item_key: str | None = None


class Guard(StrictModel):
    source_task_id: str
    predicate: Literal[
        "has_results",
        "no_results",
        "record_completed",
        "report_available",
        "scene_context_confirmed",
    ]
    on_false: Literal["skip", "clarify"] = "skip"


class TaskSpec(StrictModel):
    task_id: str
    goal_ids: list[str] = Field(min_length=1, max_length=6)
    capability: Capability
    arguments: dict[str, Any] = Field(default_factory=dict)
    bindings: list[Binding] = Field(default_factory=list, max_length=8)
    depends_on: list[str] = Field(default_factory=list, max_length=8)
    guards: list[Guard] = Field(default_factory=list, max_length=6)
    effect: Effect = "read"
    priority_class: Literal["action", "interactive", "artifact"] = "interactive"
    timeout_ms: int = Field(default=15000, gt=0, le=40000)
    retry_limit: int = Field(default=1, ge=0, le=1)
    idempotency_key: str


class ValidatedPlan(StrictModel):
    contract_type: Literal["ValidatedPlan"] = "ValidatedPlan"
    schema_version: Literal["1.0"] = "1.0"
    request_id: str
    plan_revision: int = Field(default=1, ge=1, le=2)
    goal_ids: list[str] = Field(default_factory=list, max_length=6)
    tasks: list[TaskSpec] = Field(default_factory=list, max_length=8)
    outcome_hint: Literal["execute", "respond", "clarify", "partial", "unsupported"] = "execute"
    deadline_ms: int = Field(default=60000, gt=0, le=60000)


class Fact(StrictModel):
    record_tenant: dict[str, Any] | None = None
    scope_fingerprint: str | None = None
    contract_type: Literal["Fact"] = "Fact"
    schema_version: Literal["1.0"] = "1.0"
    fact_id: str
    evidence_id: str
    path: str = Field(pattern=r"^/")
    semantic_key: str
    value: str | int | float | bool | None
    unit: str | None = None
    value_status: Literal["valid", "missing", "invalid", "unknown", "not_comparable"] = "valid"
    observed_at: datetime | None = None
    record_ref: str | None = None
    source_version: str
    source_type: Literal["tool", "user_statement", "document", "derived"] = "tool"
    allowed_uses: list[Literal["display", "single_session", "trend", "knowledge_explanation"]] = (
        Field(default_factory=lambda: ["display"])
    )
    audience: Literal["patient", "clinician", "both"] = "both"


class FactView(StrictModel):
    """显示信息来自适配器，既不改写事实值也不成为新的事实来源。"""

    fact: Fact
    label: str
    topic: str = "general"
    required: bool = False


EventType = Literal[
    "accepted",
    "progress",
    "action_ready",
    "answer_part",
    "artifact_ready",
    "clarification",
    "task_failed",
    "completed",
]


class OutboundEvent(StrictModel):
    contract_type: Literal["OutboundEvent"] = "OutboundEvent"
    schema_version: Literal["1.0"] = "1.0"
    event_id: str = Field(default_factory=lambda: identifier("event"))
    request_id: str
    run_id: str
    conversation_id: str
    seq: int = Field(ge=1)
    task_id: str | None = None
    goal_id: str | None = None
    type: EventType
    payload: dict[str, Any]
    created_at: datetime = Field(default_factory=utcnow)

    @model_validator(mode="after")
    def validate_payload(self) -> "OutboundEvent":
        payload_types[self.type].model_validate(self.payload)
        if self.type == "completed" and self.payload["event_range"]["last_seq"] != self.seq:
            raise ValueError("completed event_range must include its own sequence")
        return self


class TextPayload(StrictModel):
    text: str


class ProgressPayload(TextPayload):
    stage: str


class AnswerPayload(TextPayload):
    fact_ids: list[str] = Field(default_factory=list, max_length=100)
    doc_refs: list[str] = Field(default_factory=list, max_length=20)
    revision: int = Field(default=1, ge=1)
    replaces: str | None = None


class ActionPayload(StrictModel):
    action_id: str
    command_code: str
    profile: Literal["native", "dify-tagged", "legacy-direct"] = "native"
    delivery_status: Literal["ready", "dispatched", "delivery_unknown"] = "ready"
    source_evidence_id: str
    source_space_id: str
    scene_version: int = Field(ge=0)
    command_order: int = Field(ge=1)


class ArtifactPayload(StrictModel):
    artifact_ref: str
    url: str
    expires_at: datetime | None = None
    evidence_id: str


class ClarificationPayload(TextPayload):
    missing_slots: list[str] = Field(default_factory=list)


class FailurePayload(TextPayload):
    code: str
    retryable: bool = False


class EventRange(StrictModel):
    first_seq: int = Field(ge=1)
    last_seq: int = Field(ge=1)


class CompletionPayload(StrictModel):
    outcome: OutcomeStatus
    goal_statuses: dict[str, OutcomeStatus]
    task_statuses: dict[str, OutcomeStatus]
    event_range: EventRange


payload_types: dict[str, type[StrictModel]] = {
    "accepted": TextPayload,
    "progress": ProgressPayload,
    "answer_part": AnswerPayload,
    "action_ready": ActionPayload,
    "artifact_ready": ArtifactPayload,
    "clarification": ClarificationPayload,
    "task_failed": FailurePayload,
    "completed": CompletionPayload,
}


class TaskResult(StrictModel):
    task_id: str
    status: OutcomeStatus = "succeeded"
    message: str = ""
    code: str = ""
    retryable: bool = False
    evidence_ids: list[str] = Field(default_factory=list)
    facts: list[FactView] = Field(default_factory=list)
    outputs: dict[str, Any] = Field(default_factory=dict)
    attempts: int = 1
    elapsed_ms: float = 0


class RecordAnchor(StrictModel):
    record_tenant: dict[str, Any] | None = None
    scope_fingerprint: str | None = None
    domain: Literal["irego", "iretour", "irecog", "assessment"] = "irego"
    session_ref: str
    evidence_id: str
    observed_at: datetime = Field(default_factory=utcnow)
    session_time: str | None = None
    source_version: str = "unknown"


class ConversationState(StrictModel):
    # 每条 turn 存 {"user","assistant","created_at"}；created_at 为 unix 秒（int），
    # 仅作上下文滑窗。历史分页由聊天仓储维护，版本标记放在存储外层。
    turns: list[dict[str, Any]] = Field(default_factory=list)
    agent_messages: list[dict[str, Any]] = Field(default_factory=list)
    current_record: RecordAnchor | None = None
    history_page: int = 1
    history_seen: bool = False
    history_domain: Literal["irego", "iretour", "irecog", "assessment"] = "irego"
    # 上一轮任务分类（consultation_room 分支的 LLM 分类器写入，供下一轮多轮延续判断）。
    previous_category: str = ""
    # Dify 风格的会话变量：键值对，跨轮次持久化，供各分支 / 子流程读写。
    # 值须为 JSON 可序列化类型（字符串 / 数字 / 布尔 / 列表 / 字典 / null）。
    variables: dict[str, Any] = Field(default_factory=dict)
    pending_goals: list[Goal] = Field(default_factory=list)
    updated_at: datetime = Field(default_factory=utcnow)

    # --- 会话变量读写（对齐 Dify 的 conversation variables） ---
    def set_variable(self, key: str, value: Any) -> None:
        """写入一个会话变量。"""
        self.variables[key] = value

    def get_variable(self, key: str, default: Any = None) -> Any:
        """读取一个会话变量，不存在时返回 default。"""
        return self.variables.get(key, default)

    def remove_variable(self, key: str) -> None:
        """删除一个会话变量。"""
        self.variables.pop(key, None)


class ReportLinks(StrictModel):
    display_url: str | None = None
    page_url: str | None = None


class AnswerView(StrictModel):
    text: str
    input_timestamp: str | None = None
    report_links: dict[str, ReportLinks] = Field(default_factory=dict)
    table_markdown: str | None = None
    open_history_task_id: str | None = None
    open_history_action_id: str | None = None
    open_history_command_order: int | None = None
    clinical_event_name: str | None = None


class TurnArtifactRef(StrictModel):
    """在线展示历史中的安全报告引用：不存签名 URL，读取时从当前有效 evidence 恢复。"""

    artifact_ref: str
    evidence_id: str
    expires_at: str | None = None
    page_url: str | None = None


class TurnDisplaySummary(StrictModel):
    text: str = ""
    input_timestamp: str | None = None
    table_markdown: str | None = None
    artifacts: list[TurnArtifactRef] = Field(default_factory=list)
    # M1 历史投影字段：稳定的报告引用标识（不含签名 URL），读取时按轮次授权回源。
    report_artifacts: list[str] = Field(default_factory=list)


class HistoryTurn(StrictModel):
    turn_id: str  # 新轮用 run_id；迁移旧轮由来源+线程+原序号稳定派生
    seq: int = 0  # 从 0 单调递增，兼容外部游标；三表 append 时按进度赋值
    user: str
    assistant: str
    created_at: int
    display: TurnDisplaySummary | None = None


class ConversationProgress(StrictModel):
    source: Literal["bound_v2", "pre_v2", "new", "unavailable"] = "new"
    source_count: int = 0
    next_seq: int = 0
    last_turn_id: str | None = None  # 空会话为 None，已有轮次时指向最新已提交轮次


class RunRecord(StrictModel):
    run_id: str
    request_id: str
    request_hash: str
    scope_key: str
    conversation_id: str
    status: RunStatus = "running"
    created_at: datetime = Field(default_factory=utcnow)
    events: list[OutboundEvent] = Field(default_factory=list)
    decision: IntentDecision | None = None
    plan: ValidatedPlan | None = None
    results: dict[str, TaskResult] = Field(default_factory=dict)
    goal_statuses: dict[str, OutcomeStatus] = Field(default_factory=dict)
    action_delivery: dict[str, ActionDeliveryStatus] = Field(default_factory=dict)
    metrics: dict[str, Any] = Field(default_factory=dict)
    # 可信网关传入的原始 inputs（患者身份之外的透传字段，如 doctorId/tenantId/deviceId 等），
    # 供后续业务判断或取数消费；不参与作用域或幂等计算。
    raw_inputs: dict[str, Any] = Field(default_factory=dict)
    # M1/M2 归档对账绑定，只在内部流转，不进入模型上下文或患者响应。
    archive_meta: dict[str, Any] | None = None

    @property
    def completed(self) -> OutboundEvent | None:
        """工作流可提前设置 status，只有完成事件才能确认运行终态。"""
        return next((e for e in reversed(self.events) if e.type == "completed"), None)

    @property
    def confirmed_status(self) -> RunStatus:
        event = self.completed
        return event.payload["outcome"] if event else "running"

    @property
    def interruption(self) -> OutboundEvent | None:
        if self.confirmed_status not in {"cancelled", "failed"}:
            return None
        return next(
            (
                e
                for e in reversed(self.events)
                if e.type == "task_failed"
                and e.payload.get("code") in {"process_interrupted", "chat_history_save_failed"}
            ),
            None,
        )


class DomainError(RuntimeError):
    """领域错误：携带稳定错误码、用户可展示信息和终态分类。"""

    code: str
    message: str
    retryable: bool
    outcome: OutcomeStatus

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        outcome: OutcomeStatus = "failed",
    ) -> None:
        super().__init__(message)

        self.code = code
        self.message = message
        self.retryable = retryable
        self.outcome = outcome
