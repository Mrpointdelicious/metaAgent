"""
创建日期：2026-11-17
文件功能：限定非医疗枚举偏好及普通患者长期记忆的访问范围。
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from meta_agent.domains.routing import is_consultation_position
from meta_agent.roles import ROLE_AGENTS

TOOL_NAME = "manage_patient_preference"
HEALTH_TOOL = "manage_patient_health_memory"
MEMORY_TOOLS = frozenset({TOOL_NAME, HEALTH_TOOL})
NAMESPACE = "patient-preferences-v1"
# 腾讯云 TTS 合法情感枚举（17 档），与 events/dify.py:_EMOTION_INTENSITY 保持一致。
# emotion 作为独立偏好键，让长期音色情感可持久化；方言音色不下发情感（见 _pack_voice）。
EMOTION_VALUES = frozenset(
    {
        "neutral",
        "sad",
        "happy",
        "angry",
        "fear",
        "news",
        "story",
        "radio",
        "poetry",
        "call",
        "sajiao",
        "disgusted",
        "amaze",
        "peaceful",
        "exciting",
        "aojiao",
        "jieshuo",
    }
)

ALLOWED_VALUES = {
    # zh-CN=普通话(101001)，en=英文(101050)，方言走粤语(101019)/川话(404004)音色。
    "language": {"zh-CN", "en", "粤语", "川话", "四川话"},
    "answer_length": {"short", "standard", "detailed"},
    "answer_format": {"paragraphs", "bullets", "steps"},
    "tone": {"neutral", "warm"},
    "emotion": set(EMOTION_VALUES),
}


PreferenceKey = Literal["language", "answer_length", "answer_format", "tone", "emotion"]
LifestyleTopic = Literal["activity", "sleep", "diet", "other"]
ClinicalTopic = Literal["condition", "allergy", "symptom", "medication"]
MemoryCategory = Literal["preference", "routine", "goal", ClinicalTopic]
_LEGACY_PERSONAL = {"preferences": "preference", "habits": "routine", "goals": "goal"}
_CLINICAL = get_args(ClinicalTopic)


class Preference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    key: PreferenceKey
    value: Literal[
        "zh-CN",
        "en",
        "粤语",
        "川话",
        "四川话",
        "short",
        "standard",
        "detailed",
        "paragraphs",
        "bullets",
        "steps",
        "neutral",
        "warm",
        "sad",
        "happy",
        "angry",
        "fear",
        "news",
        "story",
        "radio",
        "poetry",
        "call",
        "sajiao",
        "disgusted",
        "amaze",
        "peaceful",
        "exciting",
        "aojiao",
        "jieshuo",
    ]

    @model_validator(mode="after")
    def valid_pair(self):
        if self.value not in ALLOWED_VALUES[self.key]:
            raise ValueError("invalid_preference_pair")
        return self


class MemoryReadArgs(BaseModel):
    """Agent 指定检索意图。患者及授权边界仅来自本轮可信上下文。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    query: str | None = Field(
        default=None, max_length=240, description="用于语义检索的短摘要，省略身份信息和凭证"
    )
    categories: tuple[MemoryCategory, ...] = Field(
        default=(), description="可多选。相关检索时优先，完整回顾时限定范围。留空查允许的类别"
    )
    mode: Literal["relevant", "complete"] = Field(
        default="relevant", description="通常查相关记忆，明确要求完整回顾时用 complete"
    )
    include_clinical: bool = Field(
        default=False, strict=True, description="本轮需要本人医疗自述时开启"
    )
    topic: Literal[PreferenceKey, "voice", LifestyleTopic, ClinicalTopic] | None = Field(
        default=None, description="按需细分主题。preference 下的 voice 合查语气和音色情感"
    )
    cursor: str | None = Field(
        default=None, min_length=1, description="继续读取时原样使用本轮返回的游标"
    )
    memory_only: bool = Field(
        default=True, strict=True, description="同轮还需要业务操作或建议时为 false"
    )

    @model_validator(mode="before")
    @classmethod
    def legacy_scope(cls, value):
        """旧工具调用只查指定类别。将它们映射为精确范围，不向新模型暴露旧参数。"""
        if not isinstance(value, dict) or "category" not in value:
            return value
        if value.keys() - {"category", "also", "topic", "memory_only"}:
            raise ValueError("invalid_memory_categories")
        data = value.copy()
        category, also, topic = data.pop("category"), data.pop("also", None), data.get("topic")
        if also is not None and (
            not isinstance(also, str)
            or also not in _LEGACY_PERSONAL
            or category == also
            or topic is not None
        ):
            raise ValueError("invalid_memory_categories")
        if category == "health" and also is None:
            if topic is not None and topic not in _CLINICAL:
                raise ValueError("invalid_memory_topic")
            data["include_clinical"] = True
            data["categories"] = (topic,) if topic else _CLINICAL
        elif category == "all" and also is None and topic is None:
            data["categories"] = tuple(_LEGACY_PERSONAL.values())
        elif isinstance(category, str) and category in _LEGACY_PERSONAL:
            data["categories"] = tuple(_LEGACY_PERSONAL[k] for k in (category, also) if k)
        else:
            raise ValueError("invalid_memory_categories")
        return {**data, "mode": "complete"}

    @model_validator(mode="after")
    def validate_scope(self):
        if not self.include_clinical and any(k in _CLINICAL for k in self.categories):
            raise ValueError("clinical_scope_required")
        if self.topic is None:
            return self
        if self.topic in get_args(LifestyleTopic):
            valid = bool(self.categories) and set(self.categories) <= {"routine", "goal"}
        elif self.topic in _CLINICAL:
            valid = self.categories == (self.topic,)
        else:
            valid = self.categories == ("preference",)
        if not valid:
            raise ValueError("invalid_memory_topic")
        return self

    @property
    def preference_keys(self) -> tuple[str, ...]:
        if self.categories and "preference" not in self.categories:
            return ()
        if self.topic == "voice":
            return ("tone", "emotion")
        return (self.topic,) if self.topic else get_args(PreferenceKey)

    @property
    def kinds(self) -> tuple[str, ...]:
        """优先查询的本人自述类别，回复风格单独读取。"""
        if not self.categories:
            return self._permitted
        return tuple(dict.fromkeys(k for k in self.categories if k != "preference"))

    @property
    def _permitted(self) -> tuple[str, ...]:
        return ("routine", "goal", *_CLINICAL) if self.include_clinical else ("routine", "goal")

    @property
    def allowed_kinds(self) -> tuple[str, ...]:
        if self.mode == "complete" or not self.kinds:
            return self.kinds
        return self._permitted


class MemoryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["create", "update"] = "create"
    content: Preference
    id: UUID | None = None

    @model_validator(mode="after")
    def valid_operation(self):
        if self.action == "create" and self.id is not None:
            raise ValueError("create_requires_no_id")
        if self.action != "create" and self.id is None:
            raise ValueError("existing_memory_id_required")
        return self


@dataclass(frozen=True)
class PreferenceRecord:
    id: UUID
    content: Preference
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class PreferenceSnapshot:
    items: tuple[PreferenceRecord, ...]


@dataclass(frozen=True)
class MemoryChange:
    status: str
    id: UUID


class PreferenceError(Exception):
    """Only the fixed code is safe to expose; never include rejected input."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def ordinary_patient_scope(scope) -> bool:
    """仅普通患者会话可使用长期记忆。临床绑定不能通过改写一个分支字段绕过。"""
    return (
        scope.role == "patient"
        and scope.patient_entry
        and scope.agent_kind == "default"
        and scope.client_flow in ("", "default")
        and not scope.consultation_context
        and not scope.consultation_id
        and scope.resource_grant is None
        and not is_consultation_position(scope.position or "")
    )


def health_memory_allowed(scope, settings) -> bool:
    """读写与补索引沿用服务端配置和 AI_WebApi 已绑定的患者本人身份。"""
    if not scope.has_patient or not scope.patient_entry:
        return False
    if scope.identity_context_token:
        return scope.verified_patient_self
    return scope.allow_unsigned_patient_identity and not settings.patient_identity_require_token


def memory_enabled(ctx, tool=TOOL_NAME) -> bool:
    health = tool == HEALTH_TOOL
    capability = "patient.health_memory" if health else "patient.preference"
    client = getattr(ctx, "client", None)
    excluded = getattr(client, "excluded_tools", ())
    allowed = getattr(client, "allowed_tools", None)
    record = getattr(ctx, "record", None)
    return (
        tool in MEMORY_TOOLS
        and ctx.settings.patient_memory_enabled
        and (not health or health_memory_allowed(ctx.scope, ctx.settings))
        and ordinary_patient_scope(ctx.scope)
        and getattr(client, "flow", "") in ("", "default")
        and (record is None or record.metrics.get("branch", "default") == "default")
        and ctx.scope.has_patient
        and ROLE_AGENTS.for_role(ctx.scope.role).memory == "patient_preferences"
        and ctx.scope.role not in ctx.settings.disabled_agent_roles
        and ctx.scope.client_id != "backoffice"
        and (ctx.scope.allowed_tools is None or tool in ctx.scope.allowed_tools)
        and (allowed is None or tool in allowed)
        and tool not in excluded
        and capability not in excluded
    )
