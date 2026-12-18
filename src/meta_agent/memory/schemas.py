"""
创建日期：2026-11-17
文件功能：限定非医疗枚举偏好及普通患者长期记忆的访问范围。
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, model_validator

from meta_agent.domains.routing import is_consultation_position
from meta_agent.roles import ROLE_AGENTS

TOOL_NAME = "manage_patient_preference"
HEALTH_TOOL = "manage_patient_health_memory"
MEMORY_TOOLS = frozenset({TOOL_NAME, HEALTH_TOOL})
NAMESPACE = "patient-preferences-v1"
ALLOWED_VALUES = {
    "language": {"zh-CN", "en"},
    "answer_length": {"short", "standard", "detailed"},
    "answer_format": {"paragraphs", "bullets", "steps"},
    "tone": {"neutral", "warm"},
}


class Preference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    key: Literal["language", "answer_length", "answer_format", "tone"]
    value: Literal[
        "zh-CN",
        "en",
        "short",
        "standard",
        "detailed",
        "paragraphs",
        "bullets",
        "steps",
        "neutral",
        "warm",
    ]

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


def health_memory_allowed(scope, settings) -> bool:
    """读、写与补索引共用同一绑定结果，免签只允许服务端明确列出的测试范围。"""
    if not scope.has_patient or not scope.patient_entry:
        return False
    if scope.identity_context_token:
        return scope.verified_patient_self
    return (
        scope.allow_unsigned_patient_identity
        and not settings.patient_identity_require_token
        and scope.scope_hash in settings.patient_memory_unsigned_test_scopes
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
