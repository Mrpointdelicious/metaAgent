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
from langmem import create_manage_memory_tool
from pydantic import ValidationError

from meta_agent.application.conversations import owner_key
from meta_agent.archive.trace import active, capture
from meta_agent.contracts import DomainError
from meta_agent.memory.context import render_preferences
from meta_agent.memory.health import (
    HEALTH_NAMESPACE,
    HEALTH_TOOL,
    HealthArgs,
    HealthContent,
    health_enabled,
)
from meta_agent.memory.health_service import HEALTH_INSTRUCTIONS, HealthMemoryService
from meta_agent.memory.repository import PreferenceRepository
from meta_agent.memory.schemas import (
    NAMESPACE,
    TOOL_NAME,
    MemoryArgs,
    Preference,
    PreferenceError,
    memory_enabled,
)

logger = logging.getLogger(__name__)

TOOL_INSTRUCTIONS = """仅保存当前用户明确表达的长期交流偏好：语言、篇幅、排版、语气。
临时要求不保存。不从医疗工具、历史消息或旧记忆中提取新偏好。
禁止保存任何医疗信息、原因、用户原话或自由文本，也不能用枚举值编码病情。
已有同类偏好应更新。删除由系统中台管理，本工具不能删除，不能声称已删除。
只在工具成功后确认已保存。
"""


class PreferenceToolStore(BaseStore):
    """A per-call adapter: LangMem can only perform the already validated operation."""

    def __init__(self, repository=None, owner=None, args=None, *, health_item=None):
        self.repository, self.owner, self.args = repository, owner, args
        self.health_item = health_item
        self.namespace = owner.namespace if health_item is not None else (NAMESPACE, owner)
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
            self.change = await self.repository.apply_health(
                self.owner, self.args, self.health_item, memory_id
            )
        else:
            self.change = await self.repository.apply(self.owner, self.args, memory_id)
        return [None]


def build_memory_tool(store=None, owner=None):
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


def tool_result(request, code, *, success=False, memory_id=None, version=None):
    body = {"status": "success" if success else "error", "code": code}
    if memory_id is not None:
        body["memory_id"] = str(memory_id)
    if version is not None:
        body["version"] = version
    return ToolMessage(
        content=json.dumps(body, ensure_ascii=False),
        name=request.tool_call["name"],
        tool_call_id=request.tool_call["id"],
        status="success" if success else "error",
    )


class PatientMemoryService:
    def __init__(self, repository: PreferenceRepository, reports=None):
        self.repository = repository
        self.health = HealthMemoryService(repository, reports)

    async def model_context(self, ctx, memory_tools=frozenset({TOOL_NAME, HEALTH_TOOL})):
        style = await self.style_context(ctx) if TOOL_NAME in memory_tools else ""
        if HEALTH_TOOL not in memory_tools or not health_enabled(ctx):
            return style
        try:
            async with asyncio.timeout(
                min(ctx.remaining, ctx.settings.patient_memory_timeout_seconds)
            ):
                return style + await self.health.model_context(ctx)
        except Exception:
            ctx.health_memory_unavailable = True
            logger.warning("patient health memory read unavailable")
            return style

    async def style_context(self, ctx):
        if not memory_enabled(ctx):
            return ""
        if ctx.preference_unavailable:
            return render_preferences(None)
        try:
            async with asyncio.timeout(
                min(ctx.remaining, ctx.settings.patient_memory_timeout_seconds)
            ):
                owner = owner_key(ctx.scope)
                snapshot = await self.repository.snapshot(owner)
            if ctx.preference_owner is not None and ctx.preference_owner != owner:
                raise PreferenceError("memory_owner_mismatch")
            ctx.preference_owner = owner
            if active():
                capture(
                    "context.memory",
                    kind="preference",
                    reason="response_style",
                    entries=[
                        {"id": str(i.id), "version": i.updated_at.isoformat()}
                        for i in snapshot.items
                    ],
                    _state="metadata_only",
                    _reason="preference",
                )
            return render_preferences(snapshot)
        except Exception:
            ctx.preference_unavailable = True
            logger.warning("patient preference read unavailable")
            return render_preferences(None)

    async def wrap_tool_call(self, request, handler):
        ctx = request.runtime.context
        if request.tool_call["name"] == HEALTH_TOOL:
            return await self.wrap_health_call(ctx, request, handler)
        client = getattr(ctx, "client", None)
        if (
            not memory_enabled(ctx)
            or ctx.preference_unavailable
            or (client and TOOL_NAME in client.excluded_tools)
            or ctx.preference_owner != owner_key(ctx.scope)
        ):
            return tool_result(request, "memory_not_available")
        try:
            args = MemoryArgs.model_validate(request.tool_call["args"])
        except ValidationError:
            return tool_result(request, "invalid_memory_arguments")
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
            return tool_result(request, change.status, success=True, memory_id=change.id)
        except PreferenceError as exc:
            return tool_result(request, exc.code)
        except DomainError as exc:
            return tool_result(request, exc.code)
        except Exception:
            ctx.preference_unavailable = True
            logger.warning("patient preference write unavailable")
            return tool_result(request, "memory_unavailable")

    async def wrap_health_call(self, ctx, request, handler):
        if not health_enabled(ctx) or ctx.health_memory_unavailable:
            return tool_result(request, "memory_not_available")
        try:
            args = HealthArgs.model_validate(request.tool_call["args"])
        except ValidationError:
            return tool_result(request, "invalid_memory_arguments")
        try:
            async with (
                ctx.tool_slot(),
                asyncio.timeout(min(ctx.remaining, ctx.settings.patient_memory_timeout_seconds)),
            ):
                scope, item = await self.health.authorize_write(ctx, args)
                store = PreferenceToolStore(self.repository, scope, args, health_item=item)
                await handler(request.override(tool=build_health_tool(store)))
                if store.change is None:
                    return tool_result(request, "invalid_memory_arguments")
                if (
                    ctx.memory.variables.get("health_memory_confirmation", {}).get("turn")
                    == item.source_ref
                ):
                    ctx.memory.variables.pop("health_memory_confirmation", None)
                return tool_result(
                    request,
                    "saved",
                    success=True,
                    memory_id=store.change.id,
                    version=store.change.version,
                )
        except (PreferenceError, DomainError) as exc:
            return tool_result(request, exc.code)
        except Exception:
            ctx.health_memory_unavailable = True
            logger.warning("patient health memory write unavailable")
            return tool_result(request, "memory_unavailable")
