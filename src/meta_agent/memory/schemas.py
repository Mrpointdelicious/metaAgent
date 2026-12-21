"""
创建日期：2026-11-17
文件功能：限定非医疗枚举偏好及普通患者长期记忆的访问范围。
"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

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
    # zh-CN=普通话(101001)，en=英文(101050)，方言走粤语(101019)/四川话(404004)音色。
    "language": {"zh-CN", "en", "粤语", "四川话"},
    "answer_length": {"short", "standard", "detailed"},
    "answer_format": {"paragraphs", "bullets", "steps"},
    "tone": {"neutral", "warm"},
    "emotion": set(EMOTION_VALUES),
}


_TEMPORARY = re.compile(
    r"临时|暂时|(?:只|仅)(?:限|在)?(?:这轮|本轮|这次|本次|今天)|(?:这轮|本轮|这次|本次)(?!开始|起)"
    r"|就这一次|不要(?:保存|记住)|不(?:用|必)记住|just (?:this )?once|this (?:time|turn) only",
    re.I,
)


def temporary_preference(query: str) -> bool:
    return bool(_TEMPORARY.search(query))


class Preference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    key: Literal["language", "answer_length", "answer_format", "tone", "emotion"]
    value: Literal[
        "zh-CN",
        "en",
        "粤语",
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

    @field_validator("value", mode="before")
    @classmethod
    def normalize_language(cls, value):
        # 兼容旧客户端。模型、持久化和对外字段均使用规范名称。
        return "四川话" if value == "川话" else value

    @model_validator(mode="after")
    def valid_pair(self):
        if self.value not in ALLOWED_VALUES[self.key]:
            raise ValueError("invalid_preference_pair")
        return self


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
        and scope.agent_kind == "default"
        and scope.client_flow in ("", "default")
        and not scope.consultation_context
        and not scope.consultation_id
        and scope.resource_grant is None
        and not is_consultation_position(scope.position or "")
    )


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
