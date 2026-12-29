"""
创建日期：2026-10-05
文件功能：定义Agent可见的业务工具参数，患者身份由系统注入。
"""

from datetime import date
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, model_validator

from meta_agent.contracts import ActivityScope, StrictModel


class EmptyArgs(StrictModel):
    pass


class DirectoryArgs(StrictModel):
    name: str | None = Field(default=None, max_length=100)


class PatientNameArgs(StrictModel):
    name: str = Field(min_length=1, max_length=64)


class PatientPageArgs(StrictModel):
    page_number: int = Field(default=1, ge=1, le=100000)
    page_size: int = Field(default=5, ge=1, le=20)


def _calendar_date(value: str) -> str:
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("日期请使用 YYYY-MM-DD")
    return value


WearableDate = Annotated[str, AfterValidator(_calendar_date)]
WearableMetric = Literal[
    "steps", "distance", "calories", "activity", "heart_rate", "sleep", "blood_oxygen", "stress"
]


class WearableStatusArgs(StrictModel):
    provider: Literal["huawei"] = "huawei"


class WearableSummaryArgs(WearableStatusArgs):
    period: Literal["day", "week", "month"] = "day"
    date: WearableDate | None = Field(default=None, description="周期内任一天 YYYY-MM-DD，默认今天")


class WearableMetricsArgs(WearableStatusArgs):
    metrics: list[WearableMetric] = Field(min_length=1, max_length=8)
    start_date: WearableDate | None = None
    end_date: WearableDate | None = None
    granularity: Literal["day"] = "day"

    @model_validator(mode="after")
    def check_range(self):
        if (self.start_date is None) != (self.end_date is None):
            raise ValueError("起止日期应同时提供或同时省略")
        if self.start_date and self.end_date:
            delta = date.fromisoformat(self.end_date) - date.fromisoformat(self.start_date)
            if not 0 <= delta.days < 31:
                raise ValueError("按日查询应为连续 1 至 31 天，含首尾")
        self.metrics = list(dict.fromkeys(self.metrics))
        return self


class HistoryArgs(StrictModel):
    page_number: int = Field(default=1, ge=1, le=100000)
    page_size: int = Field(default=10, ge=1, le=50)
    record_scope: Literal["all", "reports", "plans"] = "all"
    training_state: Literal[
        "all", "completed", "not_started", "not_completed", "execution_unknown", "voided"
    ] = "all"


class TourHistoryArgs(HistoryArgs):
    record_scope: Literal["all", "with_result", "without_result"] = "all"
    activity_scope: Literal["all"] | ActivityScope = "all"
    training_state: Literal[
        "all", "completed", "not_started", "not_completed", "interrupted", "execution_unknown"
    ] = "all"
    result_state: Literal[
        "all", "summary_available", "raw_only", "no_result", "result_conflicting", "result_unusable"
    ] = "all"


class GoHistoryArgs(HistoryArgs):
    project_scope: Literal["all", "walking", "sit_stand", "games", "balance"] = "all"


class SessionArgs(StrictModel):
    selector: Literal["latest_usable", "session_ref"] = "latest_usable"
    session_ref: str | None = Field(default=None, max_length=1000)
    detail_level: Literal["brief", "summary", "standard"] = "standard"
    quality_detail: Literal["summary", "full"] = "summary"

    @model_validator(mode="after")
    def check_ref(self):
        if self.selector == "session_ref" and not self.session_ref:
            raise ValueError("选择 session_ref 时必须提供历史工具返回的记录引用")
        return self


class TrendArgs(StrictModel):
    selection_mode: Literal["latest_count", "date_range", "recent_ordinal_range"] = "latest_count"
    report_count: int = Field(default=4, ge=2, le=20)
    start_date: str | None = Field(default=None, max_length=60)
    end_date: str | None = Field(default=None, max_length=60)
    start_ordinal: int | None = Field(default=None, ge=1)
    end_ordinal: int | None = Field(default=None, ge=1)
    detail_level: Literal["summary", "standard"] = "standard"
    quality_detail: Literal["summary", "full"] = "summary"


class TourTrendArgs(TrendArgs):
    activity_scope: ActivityScope = "straight_primary"


class GoTrendArgs(TrendArgs):
    report_count: int = Field(default=4, ge=2, le=10)


class ReportDelivery(StrictModel):
    delivery: Literal["generate", "generate_and_interpret"] = Field(
        default="generate",
        description="只生成图片选 generate。患者同时要求解释新图时选 generate_and_interpret。",
    )


class TourReportTrendArgs(TourTrendArgs, ReportDelivery):
    report_count: int = Field(default=4, ge=3, le=20)


class GoReportTrendArgs(GoTrendArgs, ReportDelivery):
    report_count: int = Field(default=4, ge=3, le=10)


class IReCogHistoryArgs(StrictModel):
    page_number: int = Field(default=1, ge=1, le=100000)
    page_size: int = Field(default=10, ge=1, le=50)


class IReCogSessionArgs(StrictModel):
    selector: Literal["latest_usable", "session_ref"] = "latest_usable"
    session_ref: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def check_ref(self):
        if self.selector == "session_ref" and not self.session_ref:
            raise ValueError("选择 session_ref 时必须提供历史工具返回的记录引用")
        return self


class IReCogTrendArgs(StrictModel):
    selection_mode: Literal["latest_count", "date_range"] = "latest_count"
    report_count: int = Field(default=4, ge=2, le=20)
    start_date: str | None = Field(default=None, max_length=60)
    end_date: str | None = Field(default=None, max_length=60)


class IReCogReportArgs(ReportDelivery):
    selector: Literal["session_ref"] = "session_ref"
    session_ref: str = Field(min_length=1, max_length=1000)


class IReCogReportTrendArgs(IReCogTrendArgs, ReportDelivery):
    report_count: int = Field(default=4, ge=2, le=20)


class AssessmentHistoryArgs(StrictModel):
    page_number: int = Field(default=1, ge=1, le=100000)
    page_size: int = Field(default=10, ge=1, le=50)
    scale_type: int | None = Field(default=None, ge=1, le=99)


class AssessmentSessionArgs(StrictModel):
    selector: Literal["latest_usable", "assessment_ref"] = "latest_usable"
    assessment_ref: str | None = Field(default=None, max_length=1000)

    @model_validator(mode="after")
    def check_ref(self):
        if self.selector == "assessment_ref" and not self.assessment_ref:
            raise ValueError("选择 assessment_ref 时必须提供历史工具返回的记录引用")
        return self


class AssessmentTrendArgs(StrictModel):
    selection_mode: Literal["latest_count", "date_range"] = "latest_count"
    report_count: int = Field(default=4, ge=2, le=20)
    start_date: str | None = Field(default=None, max_length=60)
    end_date: str | None = Field(default=None, max_length=60)
    scale_type: int | None = Field(default=None, ge=1, le=99)


class AssessmentReportTrendArgs(AssessmentTrendArgs, ReportDelivery):
    pass


class AssessmentReportArgs(ReportDelivery):
    selector: Literal["assessment_ref"] = "assessment_ref"
    assessment_ref: str = Field(min_length=1, max_length=1000)


class ReportArgs(ReportDelivery):
    session_ref: str = Field(min_length=1, max_length=1000)


class SceneArgs(StrictModel):
    target: str = Field(min_length=1, max_length=4000)


class KnowledgeArgs(StrictModel):
    query: str = Field(min_length=1, max_length=4000)
    domain: Literal["health", "product", "help"] = "health"
    source: str | None = Field(default=None, max_length=100)
    subqueries: list[str] = Field(
        default_factory=list,
        max_length=4,
        description="同领域组合问题可拆为最多4个独立检索问题；非空时替代query执行。每轮总计最多4个问题，每领域最多2次检索。",
    )


class HealthKnowledgeArgs(KnowledgeArgs):
    """The portfolio deployment currently publishes health literature only."""

    query: str = Field(min_length=1, max_length=2000)
    domain: Literal["health"] = "health"


class SpaceKnowledgeArgs(KnowledgeArgs):
    """Hospital knowledge is selected from the trusted current space."""

    query: str = Field(min_length=1, max_length=2000)
