"""
创建日期：2026-12-17
文件功能：核对本轮患者自述的来源，合并主题与语义候选并按授权注入上下文。
"""

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from meta_agent.archive.trace import capture, protect
from meta_agent.contracts import fingerprint
from meta_agent.memory.health import (
    HealthRecord,
    HealthScope,
    excluded_from_recall,
    patient_statement,
    recall_allowed,
    topics_for,
)
from meta_agent.memory.schemas import HEALTH_TOOL, MemoryReadArgs, PreferenceError, memory_enabled
from meta_agent.orchestration.identity import TrustedScope, owner_key
from meta_agent.prompts.registry import load_template

logger = logging.getLogger(__name__)
HEALTH_INSTRUCTIONS = load_template("memory_health_tool").text

# 含链接或凭证的混合输入不能发送到向量服务。
_PRIVATE = re.compile(
    r"https?://|www\.|bearer\s|token|access[_-]?grant|api[_-]?key|password|"
    r"验证码|密码|身份证|手机号|\d{11,}|[\w.-]+@[\w.-]+",
    re.I,
)


@dataclass(frozen=True, slots=True)
class ReportRecall:
    """自述只进入私有上下文。Trace 只记录来源、状态和数量。"""

    status: Literal["success", "reused", "empty", "skipped", "timeout", "error"]
    source: str = "none"
    items: list[dict] = field(default_factory=list, repr=False)
    reason: str | None = None


def _read_failure(exc: Exception, source: str) -> ReportRecall:
    # 不记录异常原文，异常可能含 SQL 参数或患者自述。
    if isinstance(exc, PreferenceError):
        return ReportRecall("skipped", reason="scope_denied")
    if isinstance(exc, TimeoutError):
        return ReportRecall("timeout", source, reason="read_timeout")
    reason = "type_error" if isinstance(exc, TypeError) else "read_failed"
    return ReportRecall("error", source, reason=reason)


@dataclass
class HealthSession:
    """仅存活于一次 Agent 运行。工具循环复用查询向量，每次注入仍重新读取源表。"""

    scope: HealthScope
    legacy_checked: bool = False
    queried: bool = False
    vector: list[float] | None = field(default=None, repr=False)
    visible: dict[UUID, int] = field(default_factory=dict)
    task: asyncio.Task | None = field(default=None, repr=False)
    dirty: bool = False
    report_items: list[dict] = field(default_factory=list, repr=False)
    report_read: MemoryReadArgs | None = field(default=None, repr=False)
    read_failure: ReportRecall | None = field(default=None, repr=False)

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.vector = None
        self.visible.clear()
        self.report_items.clear()
        self.report_read = None
        self.read_failure = None


def legacy_health_scope(scope: TrustedScope) -> HealthScope:
    """旧版身份接口及已核实来源的存量数据使用的三键。"""
    return HealthScope(
        owner_key(scope),
        fingerprint([scope.tenant_id, scope.patient_ref]),
        scope.patient_data_scope,
    )


def health_scope(scope: TrustedScope) -> HealthScope:
    """普通患者本人自述跨聊天入口共享，平台租户之间仍隔离。"""
    if not scope.patient_memory_ref:
        return legacy_health_scope(scope)
    key = [scope.tenant_id, scope.patient_memory_ref]
    return HealthScope(
        fingerprint(["health-owner-v1", *key]),
        fingerprint(["health-subject-v1", *key]),
        fingerprint(["health-self-v1", *key]),
    )


def _scope(ctx):
    if ctx.health_memory_unavailable or not memory_enabled(ctx, HEALTH_TOOL):
        raise PreferenceError("health_memory_not_authorized")
    return health_scope(ctx.scope)


def _rank(structured, semantic):
    """按两路名次合并，语义结果优先补足主题之外的相关记录。"""
    rows, scores = {}, {}
    for candidates in (structured, semantic):
        for rank, row in enumerate(candidates, 1):
            rows[row.id] = row
            scores[row.id] = scores.get(row.id, 0) + 1 / (60 + rank)
    return sorted(
        rows.values(), key=lambda row: (-scores[row.id], -row.updated_at.timestamp(), row.id)
    )[:3]


def _report_item(row: HealthRecord) -> dict:
    protect(row.item.statement)
    return {
        "kind": row.item.kind,
        "source": "本人自述",
        "recorded_at": row.updated_at.isoformat(),
        "statement": row.item.statement,
    }


class HealthMemoryService:
    def __init__(self, repository, embedding=None):
        self.repository = repository
        self.embedding = embedding

    def _session(self, ctx):
        scope = _scope(ctx)
        if ctx.health_session is None:
            ctx.health_session = HealthSession(scope)
        if ctx.health_session.scope != scope:
            raise PreferenceError("memory_owner_mismatch")
        return ctx.health_session

    async def _adopt_legacy(self, ctx, session):
        # 旧表未保存明文患者 ID。只迁移本次本人绑定能完整复现的旧三键。
        if not session.legacy_checked and ctx.scope.patient_memory_ref:
            await self.repository.adopt_legacy(legacy_health_scope(ctx.scope), session.scope)
            if _scope(ctx) != session.scope:
                raise PreferenceError("memory_owner_mismatch")
            session.legacy_checked = True

    def _schedule(self, ctx, session):
        if not self.embedding or self.embedding.paused:
            return
        session.dirty = True
        if session.task and not session.task.done():
            return

        async def authorize():
            # 复核本次请求绑定的患者和访问策略。任务不能越过本次运行。
            return _scope(ctx)

        async def fill():
            try:
                while session.dirty:
                    session.dirty = False
                    await self.embedding.backfill(session.scope, authorize)
            except Exception:
                logger.warning("patient embedding backfill unavailable")

        session.task = asyncio.create_task(fill(), name="patient-memory-index")

    async def prepare(self, ctx, args):
        session = self._session(ctx)
        if args.id is not None and session.visible.get(args.id) != args.content.expected_version:
            raise PreferenceError("memory_version_conflict")
        item = patient_statement(ctx, args)
        await self._adopt_legacy(ctx, session)
        return session.scope, item

    def saved(self, ctx, memory_id):
        session = ctx.health_session
        # 同批可能还要更正另一条已展示的记录，不能使其版本失效。
        session.visible.pop(memory_id, None)
        session.report_items.clear()
        self._schedule(ctx, session)

    async def _semantic(self, ctx, session):
        if not self.embedding or self.embedding.paused or _PRIVATE.search(ctx.query):
            return []
        if not session.queried:
            session.queried = True
            # 当前患者尚无可检索向量时只补索引，避免向外部服务发送本轮问题。
            available = await self.repository.has_vectors(
                session.scope, self.embedding.model_key, self.embedding.dim
            )
            if _scope(ctx) != session.scope:
                raise PreferenceError("memory_owner_mismatch")
            self._schedule(ctx, session)
            if available:
                session.vector = await self.embedding.query(ctx.query)
        if session.vector is None:
            return []
        return await self.repository.search(
            session.scope,
            self.embedding.model_key,
            session.vector,
            ctx.settings.patient_embedding_min_similarity,
        )

    async def report_items(self, ctx) -> ReportRecall:
        """仅供本轮报告解读使用，不更新更正权限，不发起向量查询或补索引。"""
        source = ctx.settings.persistence_backend
        try:
            if excluded_from_recall(ctx.query, report=True):
                return ReportRecall("skipped", reason="excluded")
            if ctx.health_memory_unavailable:
                if ctx.health_session and ctx.health_session.read_failure:
                    return ctx.health_session.read_failure
                return ReportRecall("skipped", reason="unavailable")
            session = self._session(ctx)
            read = getattr(ctx, "memory_read", None)
            if session.report_items and session.report_read == read:
                return ReportRecall("reused", "session", session.report_items)
            # 未指定回忆范围时只补充普通目标和习惯，健康自述按主轮已有召回或主动读取范围使用。
            kinds = read.kinds if read is not None else ("goal", "routine")
            if not kinds:
                return ReportRecall("skipped", reason="no_health_categories")
            budget = min(ctx.remaining, ctx.settings.patient_memory_timeout_seconds)
            async with asyncio.timeout(budget):
                await self._adopt_legacy(ctx, session)
                rows = await self.repository.by_kind(
                    session.scope, kinds, topic=read.topic if read is not None else None
                )
                if _scope(ctx) != session.scope:
                    raise PreferenceError("memory_owner_mismatch")
            session.report_read = read
            session.report_items = [_report_item(row) for row in rows]
            return ReportRecall("success" if rows else "empty", source, session.report_items)
        except Exception as exc:
            failure = _read_failure(exc, source)
            if failure.status != "skipped":
                logger.warning("patient report memory read unavailable: %s", failure.reason)
            return failure

    async def model_context(self, ctx):
        if not memory_enabled(ctx, HEALTH_TOOL) or ctx.health_memory_unavailable:
            return ""
        try:
            session = self._session(ctx)
            session.visible.clear()
            session.report_items.clear()
            # 主动回问按 Agent 指定的类别本地读取。交流风格已从独立快照注入。
            read = getattr(ctx, "memory_read", None)
            session.report_read = read
            if read is not None and not read.kinds:
                return ""
            if read is None and not recall_allowed(ctx.query):
                return ""
            budget = min(ctx.remaining, ctx.settings.patient_memory_timeout_seconds)
            async with asyncio.timeout(budget):
                await self._adopt_legacy(ctx, session)
                if read is not None:
                    structured = await self.repository.by_kind(
                        session.scope, read.kinds, topic=read.topic
                    )
                    semantic = []
                else:
                    topics = topics_for(ctx.query)
                    structured = (
                        await self.repository.relevant(session.scope, topics) if topics else []
                    )
                    try:
                        # P2 不得耗尽 P1 的剩余预算。
                        async with asyncio.timeout(
                            min(budget / 2, ctx.settings.patient_embedding_timeout_seconds)
                        ):
                            semantic = await self._semantic(ctx, session)
                    except Exception:
                        logger.warning("patient semantic recall unavailable")
                        semantic = []
                if _scope(ctx) != session.scope:
                    raise PreferenceError("memory_owner_mismatch")
                rows = _rank(structured, semantic)
                if rows and self.embedding:
                    rows = await self.repository.current(session.scope, rows)
        except Exception as exc:
            ctx.health_memory_unavailable = True
            failure = _read_failure(exc, ctx.settings.persistence_backend)
            if ctx.health_session:
                ctx.health_session.read_failure = failure
            capture(
                "context.memory",
                phase="agent",
                source=failure.source,
                read_status=failure.status,
                reason=failure.reason,
                included=False,
                recalled_count=0,
                _state="metadata_only",
                _reason="patient_health_memory",
            )
            logger.warning("patient health memory read unavailable: %s", failure.reason)
            return ""
        if not rows:
            if read is not None:
                capture(
                    "context.memory",
                    phase="agent",
                    source=ctx.settings.persistence_backend,
                    read_status="empty",
                    included=False,
                    recalled_count=0,
                    _state="metadata_only",
                    _reason="patient_health_memory",
                )
            return ""
        # 单纯回问无需更正记录，不向模型暴露可用于更新的标识。
        allow_correction = read is None or not read.memory_only
        if allow_correction:
            session.visible = {row.id: row.version for row in rows}
        items = []
        for row in rows:
            item = _report_item(row)
            session.report_items.append(item.copy())
            if allow_correction:
                item.update(id=str(row.id), version=row.version)
            items.append(item)
        capture(
            "context.memory",
            phase="agent",
            source=ctx.settings.persistence_backend,
            read_status="success",
            recalled_count=len(items),
            included=True,
            count=len(items),
            _state="metadata_only",
            _reason="patient_health_memory",
        )
        data = json.dumps(items, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
        return (
            "\n<patient_health_memory>\n"
            + load_template("memory_health_context").text
            + data
            + "\n</patient_health_memory>"
        )
