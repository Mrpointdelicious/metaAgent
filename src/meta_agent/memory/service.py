"""
创建日期：2026-11-17
文件功能：通过受限 Store 接入 LangMem 原生写入工具，校验身份、内容和预算。
"""

import asyncio
import json
import logging
from uuid import UUID

from langchain_core.messages import ToolMessage
from langgraph.store.base import BaseStore, PutOp
from pydantic import ValidationError

try:  # langmem 为可选依赖：默认 patient_memory_enabled=False，缺失不影响主链路启动。
    from langmem import create_manage_memory_tool
except ImportError:  # pragma: no cover - 仅在启用长期记忆且未安装 langmem 时触发
    create_manage_memory_tool = None

from meta_agent.application.conversations import owner_key
from meta_agent.contracts import DomainError
from meta_agent.memory.context import render_preferences
from meta_agent.memory.health import HealthArgs, HealthContent
from meta_agent.memory.health_service import HEALTH_INSTRUCTIONS, HealthMemoryService
from meta_agent.memory.repository import PreferenceRepository
from meta_agent.memory.schemas import (
    HEALTH_TOOL,
    NAMESPACE,
    TOOL_NAME,
    MemoryArgs,
    Preference,
    PreferenceError,
    memory_enabled,
)
from meta_agent.memory.write_policy import write_decision

logger = logging.getLogger(__name__)

HEALTH_NAMESPACE = "patient-health-v1"

TOOL_INSTRUCTIONS = """仅保存当前用户明确表达的长期交流偏好：语言、篇幅、排版、语气、音色情感。
语言可选：zh-CN(普通话)、en(英文)、粤语、四川话；语气 tone 可选：neutral(中性)、warm(温和)；
音色情感 emotion 可选腾讯云 17 档：neutral/sad/happy/angry/fear/news/story/radio/poetry/
call/sajiao/disgusted/amaze/peaceful/exciting/aojiao/jieshuo。
用户说"以后都用粤语讲"应存 language=粤语；说"以后都开心地讲"应存 emotion=happy。
临时要求不保存。症状或心情自述不是语音风格指令。不从医疗工具、历史消息或旧记忆中提取新偏好。
禁止保存任何医疗信息、原因、用户原话或自由文本，也不能用枚举值编码病情。
已有同类偏好应更新。删除由系统中台管理，本工具不能删除，不能声称已删除。
回执 saved 才能确认写入。unchanged 表示已有相同偏好，未做变更。
"""


class PreferenceToolStore(BaseStore):
    """A per-call adapter: LangMem can only perform the already validated operation."""

    def __init__(self, repository=None, owner=None, args=None, *, health_item=None):
        self.repository, self.owner, self.args = repository, owner, args
        self.health_item = health_item
        self.namespace = (
            (HEALTH_NAMESPACE, owner.owner, owner.subject, owner.scope)
            if health_item is not None
            else (NAMESPACE, owner)
        )
        self.change = None

    def batch(self, ops):
        raise PreferenceError("memory_async_only")

    async def abatch(self, ops):
        ops = list(ops)
        if self.repository is None or len(ops) != 1 or not isinstance(ops[0], PutOp):
            raise PreferenceError("memory_operation_not_authorized")
        op = ops[0]
        if op.namespace != self.namespace:
            raise PreferenceError("memory_owner_mismatch")
        memory_id = UUID(op.key)
        if self.args.id is not None and memory_id != self.args.id:
            raise PreferenceError("memory_id_mismatch")
        expected = {"content": self.args.content.model_dump()}
        if op.value != expected:
            raise PreferenceError("invalid_memory_arguments")
        if self.health_item is not None:
            self.change = await self.repository.apply_with_result(
                self.owner, self.args, self.health_item, memory_id
            )
        else:
            self.change = await self.repository.apply(self.owner, self.args, memory_id)
        return [None]


def build_memory_tool(store=None, owner=None):
    if create_manage_memory_tool is None:
        raise RuntimeError("patient memory requires the optional 'langmem' package")
    # The registered tool has a denying store. The middleware binds each authorized call.
    tool = create_manage_memory_tool(
        name=TOOL_NAME,
        namespace=(NAMESPACE, owner) if owner else (NAMESPACE,),
        schema=Preference,
        actions_permitted=("create", "update"),
        instructions=TOOL_INSTRUCTIONS,
        store=store if store is not None else PreferenceToolStore(),
    )
    return tool.model_copy(update={"args_schema": MemoryArgs})


def build_health_tool(store=None):
    tool = create_manage_memory_tool(
        name=HEALTH_TOOL,
        namespace=store.namespace if store else (HEALTH_NAMESPACE,),
        schema=HealthContent,
        actions_permitted=("create", "update"),
        instructions=HEALTH_INSTRUCTIONS,
        store=store if store is not None else PreferenceToolStore(),
    )
    return tool.model_copy(update={"args_schema": HealthArgs})


def tool_result(request, code, *, success=False, memory_id=None, version=None, change=None):
    body = {"status": "success" if success else "error", "code": code}
    if memory_id is not None:
        body["memory_id"] = str(memory_id)
    if change is not None:
        body["change"] = change
    if version is not None:
        body["version"] = version
        if change in {"updated", "unchanged"}:
            body["previous_version"] = version - 1 if change == "updated" else version
    return ToolMessage(
        content=json.dumps(body, ensure_ascii=False),
        name=request.tool_call["name"],
        tool_call_id=request.tool_call["id"],
        status="success" if success else "error",
    )


def write_receipt(request, change, memory_id, version=None):
    return tool_result(
        request,
        "unchanged" if change == "unchanged" else "saved",
        success=True,
        memory_id=memory_id,
        version=version,
        change=change,
    )


class PatientMemoryService:
    def __init__(self, repository: PreferenceRepository, health_repository=None, embedding=None):
        self.repository = repository
        self.health = (
            HealthMemoryService(health_repository, embedding) if health_repository else None
        )

    async def model_context(self, ctx):
        ctx.preference_snapshot = None
        if not memory_enabled(ctx):
            ctx.preference_owner = None
            return ""
        if ctx.preference_unavailable:
            return render_preferences(None)
        try:
            async with asyncio.timeout(
                min(ctx.remaining, ctx.settings.patient_memory_timeout_seconds)
            ):
                owner = owner_key(ctx.scope)
                snapshot = await self.repository.snapshot(owner)
            if (
                not memory_enabled(ctx)
                or owner_key(ctx.scope) != owner
                or ctx.preference_owner is not None
                and ctx.preference_owner != owner
            ):
                raise PreferenceError("memory_owner_mismatch")
            ctx.preference_owner = owner
            ctx.preference_snapshot = snapshot
            return render_preferences(snapshot)
        except Exception:
            ctx.preference_unavailable = True
            logger.warning("patient preference read unavailable")
            return render_preferences(None)

    async def wrap_tool_call(self, request, handler):
        ctx = request.runtime.context
        if request.tool_call["name"] == HEALTH_TOOL:
            return await self._write_health(ctx, request, handler)
        if (
            not memory_enabled(ctx)
            or ctx.preference_unavailable
            or ctx.preference_owner != owner_key(ctx.scope)
        ):
            return tool_result(request, "memory_not_available")
        try:
            args = MemoryArgs.model_validate(request.tool_call["args"])
        except ValidationError:
            return tool_result(request, "invalid_memory_arguments")
        decision = write_decision(ctx.query, TOOL_NAME, args.content)
        if not decision.allowed:
            return tool_result(request, decision.code)
        store = PreferenceToolStore(self.repository, ctx.preference_owner, args)
        try:
            async with (
                ctx.tool_slot(),
                asyncio.timeout(min(ctx.remaining, ctx.settings.patient_memory_timeout_seconds)),
            ):
                await handler(request.override(tool=build_memory_tool(store, ctx.preference_owner)))
            if store.change is None:
                return tool_result(request, "invalid_memory_arguments")
            change = store.change
            return write_receipt(request, change.status, change.id)
        except PreferenceError as exc:
            return tool_result(request, exc.code)
        except DomainError as exc:
            return tool_result(request, exc.code)
        except Exception:
            ctx.preference_unavailable = True
            logger.warning("patient preference write unavailable")
            return tool_result(request, "memory_unavailable")

    async def _write_health(self, ctx, request, handler):
        if self.health is None or ctx.health_memory_unavailable:
            return tool_result(request, "memory_not_available")
        try:
            args = HealthArgs.model_validate(request.tool_call["args"])
            decision = write_decision(ctx.query, HEALTH_TOOL)
            if not decision.allowed:
                return tool_result(request, decision.code)
            async with (
                ctx.tool_slot(),
                asyncio.timeout(min(ctx.remaining, ctx.settings.patient_memory_timeout_seconds)),
            ):
                scope, item = self.health.prepare(ctx, args)
                store = PreferenceToolStore(self.health.repository, scope, args, health_item=item)
                await handler(request.override(tool=build_health_tool(store)))
            result = store.change
            if result is None:
                return tool_result(request, "invalid_memory_arguments")
            if result.change != "unchanged":
                self.health.saved(ctx)
            return write_receipt(request, result.change, result.record.id, result.record.version)
        except ValidationError:
            return tool_result(request, "invalid_memory_arguments")
        except (PreferenceError, DomainError) as exc:
            return tool_result(request, exc.code)
        except Exception:
            ctx.health_memory_unavailable = True
            logger.warning("patient health memory write unavailable")
            return tool_result(request, "memory_unavailable")
