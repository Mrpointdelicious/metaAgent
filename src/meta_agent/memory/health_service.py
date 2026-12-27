"""
创建日期：2026-12-17
文件功能：核对本轮患者自述的来源，合并主题与语义候选并按授权注入上下文。
"""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from time import monotonic
from uuid import UUID, uuid4

from meta_agent.archive.trace import capture, protect
from meta_agent.context.budget import estimate_tokens
from meta_agent.contracts import fingerprint
from meta_agent.memory.health import (
    HealthRecord,
    HealthScope,
    embedding_allowed,
    patient_statement,
)
from meta_agent.memory.schemas import HEALTH_TOOL, MemoryReadArgs, PreferenceError, memory_enabled
from meta_agent.orchestration.identity import TrustedScope, owner_key
from meta_agent.prompts.registry import load_template

logger = logging.getLogger(__name__)
HEALTH_INSTRUCTIONS = load_template("memory_health_tool").text


@dataclass
class HealthSession:
    """一次主 Agent 运行内复用查询和游标，换会话、写入或授权失效后不复用结果。"""

    scope: HealthScope
    legacy_checked: bool = False
    visible: dict[UUID, int] = field(default_factory=dict)
    saved: dict[UUID, HealthRecord] = field(default_factory=dict, repr=False)
    vectors: dict[str, list[float]] = field(default_factory=dict, repr=False)
    cache: dict[MemoryReadArgs, list[HealthRecord]] = field(default_factory=dict, repr=False)
    pages: dict[str, tuple[MemoryReadArgs, int]] = field(default_factory=dict, repr=False)
    read_summary: dict | None = None
    task: asyncio.Task | None = field(default=None, repr=False)
    dirty: bool = False

    async def close(self):
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.visible.clear()
        self.saved.clear()
        self.vectors.clear()
        self.cache.clear()
        self.pages.clear()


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


def _rank(structured, semantic, recent):
    """按三路名次合并，语义结果优先补足主题之外的相关记录。"""
    rows, scores = {}, {}
    for candidates in (structured, semantic, recent):
        for rank, row in enumerate(candidates, 1):
            rows[row.id] = row
            scores[row.id] = scores.get(row.id, 0) + 1 / (60 + rank)
    return sorted(
        rows.values(), key=lambda row: (-scores[row.id], -row.updated_at.timestamp(), row.id)
    )


def _context_item(row: HealthRecord) -> dict:
    protect(row.item.statement)
    return {
        "kind": row.item.kind,
        "topic": row.item.topic,
        "source": "本人自述",
        "recorded_at": row.updated_at.isoformat(),
        "statement": row.item.statement,
    }


def _trace(event, **fields):
    capture(event, **fields, _state="metadata_only", _reason="patient_health_memory")


def _render(items, status, complete, cursor):
    payload = {
        "status": status,
        "coverage": "complete" if complete else "partial",
        "has_more": bool(cursor) or status == "budget_exceeded",
        "next_cursor": cursor,
        "items": items,
    }
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return (
        "\n<patient_health_memory>\n"
        + load_template("memory_health_context").text
        + data
        + "\n</patient_health_memory>"
    )


def _pack(ctx, session, rows, read, fits, info):
    """以完整条目为界。续查时保留前页，始终以模型实际可用空间为上限。"""
    settings = ctx.settings
    complete = read is not None and read.mode == "complete"
    page_budget = settings.patient_memory_context_tokens
    if complete:
        page_budget = settings.patient_memory_review_tokens
    elif info["phase"] == "report" or (read and read.memory_only):
        page_budget = settings.patient_memory_recall_tokens
    base = read.model_copy(update={"cursor": None}) if read else None
    page = session.pages.get(read.cursor) if read and read.cursor else None
    page_number = page[1] if page else 1
    budget = page_budget * page_number
    # 已经展示并允许更正的记录才带版本和标识；解读及回问不暴露内部编号。
    editable = bool(read and not read.memory_only and info["phase"] != "report")
    items = []
    used = estimate_tokens(_render([], "success", False, None))
    for row in rows:
        item = _context_item(row)
        if editable:
            item.update(id=str(row.id), version=row.version)
        cost = estimate_tokens(item)
        if used + cost > budget:
            break
        items.append(item)
        used += cost

    token = uuid4().hex
    context_full = False
    while True:
        more = len(items) < len(rows)
        status = (
            "success" if items and not context_full else ("budget_exceeded" if rows else "empty")
        )
        cursor = token if more and items and read and not context_full else None
        block = _render(items, status, complete and not more, cursor)
        over_page = estimate_tokens(block) > budget
        if not over_page and (fits is None or fits(block)):
            break
        if not items:
            block = ""
            status = "budget_exceeded"
            break
        # 仅超出本页预算时仍可续读。模型剩余空间耗尽时才停止翻页。
        if not over_page:
            context_full = True
        items.pop()
    if cursor:
        session.pages[cursor] = (base, page_number + 1)
    if editable:
        session.visible = {row.id: row.version for row in rows[: len(items)]}
    counts = dict(
        recalled_count=len(rows),
        injected_count=len(items),
        budget_excluded_count=len(rows) - len(items),
        included=bool(items),
        estimated_tokens=estimate_tokens(block) if block else 0,
    )
    _trace("memory.context", **info, **counts, page=page_number, token_budget=budget)
    _trace("context.memory", **info, **counts, read_status=status, reason=None)
    if block:
        protect(block)
        session.read_summary = {
            "status": status,
            "item_count": len(items),
            "coverage": "complete" if complete and not more else "partial",
            "result_location": "patient_health_memory.items",
        }
    return block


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

    def saved(self, ctx, record: HealthRecord):
        session = ctx.health_session
        session.visible.pop(record.id, None)
        session.saved[record.id] = record
        session.cache.clear()
        session.pages.clear()
        self._schedule(ctx, session)

    async def _semantic(self, ctx, session, read, budget):
        """只编码主 Agent 生成的主题摘要。向量不可用时继续使用结构化结果。"""
        if not self.embedding or self.embedding.paused:
            return [], "unavailable"
        query = read.query or ""
        if not embedding_allowed(query) or query == ctx.query.strip():
            return [], "skipped"
        try:
            async with asyncio.timeout(
                min(budget / 2, ctx.settings.patient_embedding_timeout_seconds)
            ):
                available = await self.repository.has_vectors(
                    session.scope,
                    self.embedding.model_key,
                    self.embedding.dim,
                    kinds=read.allowed_kinds,
                )
                if _scope(ctx) != session.scope:
                    raise PreferenceError("memory_owner_mismatch")
                self._schedule(ctx, session)
                if not available:
                    return [], "unindexed"
                if query not in session.vectors:
                    session.vectors[query] = await self.embedding.query(query)
                rows = await self.repository.search(
                    session.scope,
                    self.embedding.model_key,
                    session.vectors[query],
                    kinds=read.allowed_kinds,
                )
                return rows, "success"
        except TimeoutError:
            return [], "timeout"
        except Exception:
            return [], "unavailable"

    async def _retrieve(self, ctx, session, read, budget):
        if read in session.cache:
            return session.cache[read]
        started = monotonic()
        fields = dict(
            mode=read.mode, categories=read.categories, include_clinical=read.include_clinical
        )
        _trace("memory.request", **fields)
        if read.mode == "complete":
            structured = await self.repository.by_kind(session.scope, read.kinds, topic=read.topic)
            rows, semantic, recent, status = structured, [], [], "skipped"
        else:
            # 一次有序查询同时提供首选类别和近期补充，不漏掉未生成向量的自述。
            async with asyncio.TaskGroup() as group:
                vector = group.create_task(self._semantic(ctx, session, read, budget))
                recent = await self.repository.by_kind(session.scope, read.allowed_kinds)
            semantic, status = vector.result()
            structured = [
                r
                for r in recent
                if r.item.kind in read.kinds and (not read.topic or r.item.topic == read.topic)
            ]
            rows = _rank(structured, semantic, recent)
        _trace("memory.structured", count=len(structured), recent_count=len(recent))
        _trace("memory.semantic", count=len(semantic), status=status)
        if status in {"timeout", "unavailable"}:
            _trace("memory.degraded", reason=status, fallback="structured")
        _trace(
            "memory.merge",
            **fields,
            merged_count=len(rows),
            structured_count=len(structured),
            semantic_count=len(semantic),
            recent_count=len(recent),
            elapsed_ms=round(1000 * (monotonic() - started), 2),
        )
        session.cache[read] = rows
        return rows

    async def _candidates(self, ctx, session, reads, budget):
        await self._adopt_legacy(ctx, session)
        # 补查的结果优先，保留本轮已要求的不同范围，不重复注入同一记录。
        selected = {}
        cached = any(r in session.cache for r in reads)
        for read in reads:
            if read.kinds:
                for row in await self._retrieve(ctx, session, read, budget):
                    selected.setdefault(row.id, row)
        if not reads:
            selected.update(session.saved)
        if _scope(ctx) != session.scope:
            raise PreferenceError("memory_owner_mismatch")
        rows = list(selected.values())
        # 候选可能来自向量索引或同轮缓存。注入前必须仍是当前患者的有效版本。
        if rows and (self.embedding or not reads or len(reads) > 1 or cached):
            rows = await self.repository.current(session.scope, rows)
        if _scope(ctx) != session.scope:
            raise PreferenceError("memory_owner_mismatch")
        return rows

    async def model_context(self, ctx, *, fits=None, report_mode=None):
        """普通对话、直接解读、出图后解读共用同一读取及装载路径。"""
        if not memory_enabled(ctx, HEALTH_TOOL):
            return ""
        read = ctx.memory_read
        reads = list(
            dict.fromkeys(
                r.model_copy(update={"cursor": None}) if r.cursor else r
                for r in reversed(ctx.memory_reads or ([read] if read else []))
            )
        )
        if not any(r.kinds for r in reads) and not (
            not reads and ctx.health_session and ctx.health_session.saved
        ):
            return ""
        phase = "report" if report_mode else "agent"
        info = dict(
            phase=phase,
            mode=report_mode or (read.mode if read else "saved"),
            source=ctx.settings.persistence_backend,
        )
        try:
            session = self._session(ctx)
            session.visible.clear()
            budget = min(ctx.remaining, ctx.settings.patient_memory_timeout_seconds)
            async with asyncio.timeout(budget):
                rows = await self._candidates(ctx, session, reads, budget)
            return _pack(ctx, session, rows, read, fits, info)
        except Exception as exc:
            ctx.health_memory_unavailable = True
            reason = "read_timeout" if isinstance(exc, TimeoutError) else "read_failed"
            if isinstance(exc, TypeError):
                reason = "type_error"
            _trace(
                "context.memory",
                **info,
                read_status="timeout" if isinstance(exc, TimeoutError) else "error",
                included=False,
                recalled_count=0,
                injected_count=0,
                reason=reason,
            )
            _trace("memory.degraded", reason=reason)
            logger.warning("patient health memory read unavailable: %s", reason)
            if isinstance(exc, PreferenceError) or not ctx.scope.has_patient:
                return ""
            block = _render([], "unavailable", False, None)
            return block if fits is None or fits(block) else ""
