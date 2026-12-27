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
from meta_agent.contracts import DomainError, fingerprint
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
from meta_agent.prompts.registry import load_template

logger = logging.getLogger(__name__)

HEALTH_NAMESPACE = "patient-health-v1"

TOOL_INSTRUCTIONS = load_template("memory_preference_tool").text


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
            # 摘要与 LangMem 提交内容保持一致，仅去除首尾空白。
            content = self.args.content.model_copy(update={"statement": self.health_item.statement})
            self.change = await self.repository.apply_with_result(
                self.owner,
                self.args.model_copy(update={"content": content}),
                self.health_item,
                memory_id,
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


class PatientMemoryService:
    def __init__(self, repository: PreferenceRepository, health_repository=None, embedding=None):
        self.repository = repository
        self.health = (
            HealthMemoryService(health_repository, embedding) if health_repository else None
        )

    async def model_context(self, ctx):
        ctx.preference_snapshot = None
        ctx.preference_read_hit = False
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
            if ctx.preference_owner is not None and ctx.preference_owner != owner:
                raise PreferenceError("memory_owner_mismatch")
            ctx.preference_owner = owner
            ctx.preference_snapshot = snapshot
            read = getattr(ctx, "memory_read", None)
            reads = getattr(ctx, "memory_reads", ()) or ([read] if read else [])
            keys = {key for selected in reads for key in selected.preference_keys}
            recalled = tuple(item.content for item in snapshot.items if item.content.key in keys)
            block = render_preferences(snapshot, recalled)
            ctx.preference_read_hit = bool(recalled)
            return block
        except Exception:
            ctx.preference_unavailable = True
            logger.warning("patient preference read unavailable")
            return render_preferences(None)

    async def run_once(self, request, handler):
        """同批各事实独立处理。拒绝后即便模型再发隐藏工具调用，后续批次也不能执行。"""
        ctx = request.runtime.context
        call = request.tool_call
        name, call_id = call["name"], call["id"]
        args = call.get("args")
        content = args.get("content") if isinstance(args, dict) else None
        key = "statement" if name == HEALTH_TOOL else "key"
        fact = content.get(key) if isinstance(content, dict) else None
        if isinstance(fact, str):
            fact = fact.strip().rstrip("。！!；;.")
        attempt = fingerprint([name, fact or args])
        call_key = fingerprint(["memory_call_id", call_id])
        batch = ctx.llm_budget.calls
        if (
            name in ctx.memory_rejections
            and ctx.memory_rejections[name] < batch
            or attempt in ctx.memory_attempts
            or not call_id
            or call_key in ctx.memory_attempts
        ):
            ctx.memory_rejections.setdefault(name, batch)
            return tool_result(request, "memory_retry_blocked")
        # 预占发生在首次 await 前，避免同一批并行工具两次进入 LangMem。
        ctx.memory_attempts.update((attempt, call_key))
        digest = fingerprint(args)
        result = await self.wrap_tool_call(request, handler)
        if result.status == "success":
            ctx.memory_receipts[call_id] = (name, digest, result.content)
        else:
            ctx.memory_rejections.setdefault(name, batch)
        return result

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

    async def _write_health(self, ctx, request, handler):
        if self.health is None or ctx.health_memory_unavailable:
            return tool_result(request, "memory_not_available")
        try:
            args = HealthArgs.model_validate(request.tool_call["args"])
            async with (
                ctx.tool_slot(),
                asyncio.timeout(min(ctx.remaining, ctx.settings.patient_memory_timeout_seconds)),
            ):
                scope, item = await self.health.prepare(ctx, args)
                store = PreferenceToolStore(self.health.repository, scope, args, health_item=item)
                await handler(request.override(tool=build_health_tool(store)))
            result = store.change
            if result is None:
                return tool_result(request, "invalid_memory_arguments")
            # 仍尝试补齐上次失败的索引。backfill 只会编码缺失或版本、摘要失效的向量。
            self.health.saved(ctx, result.record)
            return tool_result(
                request,
                "unchanged" if result.change == "unchanged" else "saved",
                success=True,
                memory_id=result.record.id,
                version=result.record.version,
                change=result.change,
            )
        except ValidationError:
            return tool_result(request, "invalid_memory_arguments")
        except (PreferenceError, DomainError) as exc:
            return tool_result(request, exc.code)
        except Exception:
            ctx.health_memory_unavailable = True
            logger.warning("patient health memory write unavailable")
            return tool_result(request, "memory_unavailable")
