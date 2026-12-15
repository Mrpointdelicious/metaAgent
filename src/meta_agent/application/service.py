"""
创建日期：2026-09-11
文件功能：统一原生运行入口、去重、截止时间、渐进事件、会话与终态管理。
"""

import asyncio
import logging
import time
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from typing import Any

from pydantic import ValidationError

from meta_agent.adapters.chat_content import (
    build_turn_display_summary,
    sanitize_history_text,
    strip_signed_report_urls,
)
from meta_agent.application.composer import ResponseComposer, safe_text
from meta_agent.application.context import RunContext
from meta_agent.application.conversations import (
    ConversationSelector,
    consultation_inputs,
    public_inputs,
)
from meta_agent.archive.http import accepted_evidence, backend_calls
from meta_agent.archive.trace import admission, capture, span
from meta_agent.config import Settings
from meta_agent.context.budget import LLMBudget
from meta_agent.contracts import (
    ConversationState,
    DomainError,
    HistoryTurn,
    OutcomeStatus,
    RecordAnchor,
    RunRecord,
    TaskResult,
    fingerprint,
    identifier,
)
from meta_agent.domains.patient_identity import brief_from_context_response
from meta_agent.events.dify import history_text
from meta_agent.events.stream import EventEmitter
from meta_agent.execution.scheduler import TaskScheduler
from meta_agent.infrastructure.locks import ThreadLockRegistry
from meta_agent.infrastructure.repository import Repository
from meta_agent.memory.reports import ReportLocator
from meta_agent.orchestration.capabilities import bind_access_scope
from meta_agent.orchestration.identity import TrustedScope
from meta_agent.planning.compiler import PlanCompiler
from meta_agent.planning.parser import IntentPlanner, operator_decision
from meta_agent.roles import ROLE_AGENTS

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ApplicationRequest:
    query: str
    scope: TrustedScope
    conversation_id: str
    request_id: str
    raw_inputs: dict[str, Any] = field(default_factory=dict)
    client: Any = None
    protocol: str = "native"
    response_mode: str = "none"
    response_format: str = "native"
    observer: Any = None


@dataclass(slots=True)
class ApplicationRun:
    record: RunRecord
    emitter: EventEmitter
    task: asyncio.Task | None = None
    reused: bool = False
    context: RunContext | None = None
    finishing: bool = False


def aggregate_status(statuses: list[OutcomeStatus]) -> OutcomeStatus:
    if not statuses:
        return "succeeded"
    if len(set(statuses)) == 1:
        return statuses[0]
    if any(s in {"succeeded", "partial"} for s in statuses):
        return "partial"
    for value in (
        "failed",
        "cancelled",
        "clarification",
        "unavailable",
        "unsupported",
        "blocked_dependency",
        "skipped_condition",
    ):
        if value in statuses:
            return value
    return "failed"


class ApplicationService:
    def __init__(
        self,
        *,
        settings: Settings,
        planner: IntentPlanner,
        compiler: PlanCompiler,
        scheduler: TaskScheduler,
        repository: Repository,
        chat_history: Any,
        backend: Any,
        tool_limiter: asyncio.Semaphore,
        composer: ResponseComposer | None = None,
        agent_runtime: Any = None,
        archive=None,
    ) -> None:
        self.settings, self.planner, self.compiler = settings, planner, compiler
        self.scheduler, self.repository, self.backend = scheduler, repository, backend
        self.tool_limiter = tool_limiter
        self.composer = composer or ResponseComposer()
        self.agent_runtime = agent_runtime
        self.archive = archive
        self.request_limiter = asyncio.Semaphore(settings.max_concurrent_requests)
        self.locks = ThreadLockRegistry()
        self.active: dict[str, ApplicationRun] = {}
        # 分支名 -> Flow 的注册表；容器装配时由 flows.register_flows 填充。
        self.flows: dict[str, Any] = {}
        self.conversations = ConversationSelector(repository, chat_history, self.locks)
        self.graph: Any = None
        self.runtime_guard: Any = None

    async def start(self, request: ApplicationRequest) -> ApplicationRun:
        started = time.monotonic()
        origin = request.observer.started if request.observer else time.monotonic_ns()
        waits = request.observer.waits if request.observer else {}
        if self.runtime_guard:
            await self.runtime_guard()
        if request.client:
            request = replace(request, scope=replace(request.scope, client_id=request.client.name))
        request = replace(
            request,
            scope=bind_access_scope(
                request.scope,
                self.settings,
                request.client.excluded_tools if request.client else (),
            ),
        )
        profile = ROLE_AGENTS.for_role(request.scope.role)
        if profile.role in self.settings.disabled_agent_roles:
            raise DomainError("agent_unavailable", profile.unavailable, outcome="unavailable")
        scope = request.scope.scope_hash
        report = None
        if (
            self.settings.patient_memory_enabled
            and request.scope.has_patient
            and request.scope.health_memory_consent
            and request.raw_inputs.get("memory_report") is not None
        ):
            try:
                report = ReportLocator.model_validate(request.raw_inputs["memory_report"])
            except ValidationError:
                raise DomainError("invalid_report_locator", "报告或页块标识无效。") from None
        digest = fingerprint(
            {
                **({"memory_report": report.model_dump()} if report else {}),
                "query": request.query,
                "scope": scope,
                "conversation_id": request.conversation_id,
                "space": request.scope.space_id,
                "scene_version": request.scope.scene_version,
                "business_context": fingerprint(consultation_inputs(request.raw_inputs)),
                "routing": {
                    k: request.raw_inputs.get(k)
                    for k in ("pos", "consultation_id", "source_app", "caller_conversation_id")
                },
            }
        )
        before_lock = time.monotonic_ns()
        async with self.locks.hold("request:" + fingerprint([scope, request.request_id])):
            waits["request_lock_wait"] = (before_lock, time.monotonic_ns())
            existing = await self.repository.request_run(scope, request.request_id)
            if existing:
                if not self._readable_run(existing):
                    raise DomainError("conversation_not_found", "旧问诊运行缺少可核验的授权。")
                if existing.request_hash != digest:
                    raise DomainError("idempotency_conflict", "同一请求编号已用于不同内容。")
                await self._recover_if_inactive(existing, request.scope)
                emitter = EventEmitter(existing, self.repository)
                if request.protocol == "dify" and existing.completed and not existing.interruption:
                    emitter.answer_views = await self.repository.run_views(scope, existing.run_id)
                return ApplicationRun(existing, emitter, reused=True)
            before_select = time.monotonic_ns()
            binding, selected_scope = await self.conversations.select(request)
            waits["session_select"] = (before_select, time.monotonic_ns())
            request = replace(
                request, scope=selected_scope, conversation_id=binding.conversation_id
            )
            record = RunRecord(
                run_id=identifier("run"),
                request_id=request.request_id,
                request_hash=digest,
                scope_key=scope,
                conversation_id=request.conversation_id,
                raw_inputs=public_inputs(request.raw_inputs),
                metrics={
                    "agent_id": profile.agent_id,
                    "profile_version": profile.version,
                    "agent_role": profile.role,
                    "branch": selected_scope.agent_kind,
                },
            )
            if self.archive:
                try:
                    record.archive_meta = self.archive.metadata(request, record, binding)
                except Exception as exc:
                    logger.error(
                        "archive binding failed run_id=%s error_type=%s",
                        record.run_id,
                        type(exc).__name__,
                    )
            await self.repository.save_run(record)
            await self.repository.map_request(record)
            emitter = EventEmitter(record, self.repository)
            await emitter.emit("accepted", {"text": "收到，我来处理。"})
            if self.archive and record.archive_meta:
                try:
                    emitter.trace = self.archive.accept(request, record, origin, waits)
                    if emitter.trace:
                        emitter.trace.capture("event.emitted", event=record.events[0])
                except Exception as exc:
                    logger.error(
                        "archive observer unavailable run_id=%s error_type=%s",
                        record.run_id,
                        type(exc).__name__,
                    )
            ctx = RunContext(
                query=request.query,
                scope=request.scope,
                record=record,
                memory=ConversationState(),
                settings=self.settings,
                repository=self.repository,
                emitter=emitter,
                backend=self.backend,
                llm_budget=LLMBudget(
                    self.settings.agent_max_model_calls
                    if self.agent_runtime
                    else self.settings.max_llm_calls
                ),
                tool_limiter=self.tool_limiter,
                started=started,
                on_result=self._on_result,
                runtime_guard=self.runtime_guard,
                client=request.client,
                memory_report=report,
            )
            run = ApplicationRun(record, emitter, context=ctx)
            self.active[record.run_id] = run
            run.task = asyncio.create_task(self._run(ctx), name="metaagent:" + record.run_id)
            return run

    async def execute(self, request: ApplicationRequest) -> ApplicationRun:
        run = await self.start(request)
        if run.task:
            await run.task
        if error := run.emitter.terminal_error:
            raise DomainError(error.payload["code"], error.payload["text"])
        return run

    async def _recover_if_inactive(
        self, record: RunRecord, scope: TrustedScope | None = None
    ) -> None:
        """调用方持有请求锁或正在独占启动。只有持久化的完成事件能证明运行结束。"""
        if record.completed or record.run_id in self.active:
            return
        if self.runtime_guard:
            await self.runtime_guard()
        restricted = self.settings.patient_history_restricted and (
            record.metrics.get("agent_role", "patient") == "patient"
            or scope
            and scope.role == "patient"
        )
        text = (
            "本轮处理中断，请先核实操作结果，避免重复提交。"
            if restricted
            else "本轮处理中断，请先查看聊天历史并核实操作结果。"
        )
        if scope is not None and not restricted:
            try:
                async with asyncio.timeout(1):
                    saved = await self.conversations.has_committed_turn(
                        scope, record.conversation_id, record.run_id
                    )
                if saved:
                    text = "本轮处理中断，已保存的回答可在聊天历史中查看。"
            except Exception as exc:
                logger.warning(
                    "interrupted turn lookup unavailable run_id=%s error_type=%s",
                    record.run_id,
                    type(exc).__name__,
                )
        record.status = "cancelled"
        for action_id in record.action_delivery:
            record.action_delivery[action_id] = "delivery_unknown"
        if record.plan:
            for task in record.plan.tasks:
                record.results.setdefault(
                    task.task_id,
                    TaskResult(
                        task_id=task.task_id,
                        status="cancelled",
                        code="process_interrupted",
                        message=text,
                        attempts=0,
                    ),
                )
            for goal_id in record.plan.goal_ids:
                record.goal_statuses.setdefault(goal_id, "cancelled")
        emitter = EventEmitter(record, self.repository)
        await emitter.finalize_once(self.completion(record), interruption=text)

    async def recover_interrupted_runs(self) -> None:
        """实例租约取得后、开放请求前执行。历史回看仍由原会话授权决定。"""
        for scope, run_id in await self.repository.unfinished_runs():
            record = await self.repository.run(scope, run_id)
            if not record or not self._readable_run(record):
                continue
            try:
                await self._recover_if_inactive(record)
            except DomainError as exc:
                if exc.code != "conversation_not_found":
                    raise

    async def _run(self, ctx: RunContext) -> None:
        trace = ctx.emitter.trace
        with trace.bind() if trace else nullcontext():
            try:
                await self._run_inner(ctx)
            finally:
                if trace:
                    trace.close_run()

    async def _run_inner(self, ctx: RunContext) -> None:
        thread = ctx.scope.thread_id(ctx.record.conversation_id)
        saving = False
        try:
            async with asyncio.timeout(ctx.remaining):
                async with (
                    admission(self.request_limiter, "request_queue"),
                    admission(self.locks.hold("conversation:" + thread), "conversation_lock_wait"),
                ):
                    if ctx.scope.resource_grant and not ctx.scope.resource_grant.valid_for(
                        ctx.scope
                    ):
                        raise DomainError(
                            "resource_denied", "本轮业务授权已失效。", outcome="unsupported"
                        )
                    with span("context", "load_context"):
                        ctx.memory, expected = await self.conversations.load_context(
                            ctx.scope, ctx.record.conversation_id
                        )
                    with span("workflow", ctx.scope.agent_kind):
                        await self._dispatch(ctx)
                    saving = True
                    with span("history", "save_turn"):
                        await self._save_memory(ctx, expected)
                    saving = False
        except asyncio.CancelledError:
            ctx.interrupted = True
            self._settle(ctx, "cancelled", "request_cancelled", "本次请求已取消。")
        except TimeoutError:
            if saving:
                await self._history_save_failed(ctx)
                return
            self._settle(ctx, "failed", "request_timeout", "本次请求已达到执行时限。")
            await ctx.emitter.emit(
                "task_failed",
                {"code": "request_timeout", "text": "本次请求已达到执行时限。", "retryable": False},
            )
        except DomainError as exc:
            if saving:
                await self._history_save_failed(ctx)
                return
            self._settle(ctx, exc.outcome, exc.code, exc.message)
            kind = "clarification" if exc.outcome == "clarification" else "task_failed"
            payload = (
                {"text": safe_text(exc.message), "missing_slots": []}
                if kind == "clarification"
                else {"text": safe_text(exc.message), "code": exc.code, "retryable": exc.retryable}
            )
            await ctx.emitter.emit(kind, payload)
        except Exception as exc:
            if saving:
                await self._history_save_failed(ctx)
                return
            import traceback as _tb

            logger.error(
                "Application failure run_id=%s error_type=%s\n%s",
                ctx.record.run_id,
                type(exc).__name__,
                "".join(_tb.format_exception(exc)),
            )
            self._settle(
                ctx, "failed", "application_internal_error", "当前请求处理失败，请稍后重试。"
            )
            await ctx.emitter.emit(
                "task_failed",
                {
                    "code": "application_internal_error",
                    "text": "当前请求处理失败，请稍后重试。",
                    "retryable": False,
                },
            )
        finally:
            await self._finish(ctx)

    async def _finish(self, ctx: RunContext) -> None:
        run = self.active[ctx.record.run_id]
        run.finishing = True
        try:
            await self._complete(ctx)
        except DomainError as exc:
            if exc.code != "run_save_unconfirmed":
                raise
            logger.error("completion unconfirmed run_id=%s", ctx.record.run_id)
            await ctx.emitter.unconfirmed(exc.message)
        finally:
            self.active.pop(ctx.record.run_id, None)
            await ctx.emitter.finish()

    async def _history_save_failed(self, ctx: RunContext) -> None:
        capture("history.commit", history_state="unknown", turn_id=ctx.record.run_id)
        # 业务目标可能已成功，不能用目标聚合结果覆盖持久化故障，也不能重跑业务。
        ctx.record.status = "failed"
        logger.error(
            "chat history save not confirmed",
            extra={"run_id": ctx.record.run_id, "event_type": "chat_history_save_failed"},
        )
        await ctx.emitter.emit(
            "task_failed",
            {
                "code": "chat_history_save_failed",
                "text": "本轮记录未能确认保存，请先查看历史记录并核实操作结果。",
                "retryable": False,
            },
        )

    async def _dispatch(self, ctx: RunContext) -> None:
        """执行会话选择阶段已按身份和位置绑定的分支，不从脱敏后的输入重新选路。"""
        branch = ctx.scope.agent_kind
        capture(
            "decision",
            origin="rule",
            decision_kind="workflow",
            rule_id="bound_scope",
            candidates=list(ctx.profile.flows),
            selected=[branch],
            orchestration_mode=ctx.settings.orchestration_mode,
        )
        if branch not in ctx.profile.flows:
            raise DomainError("flow_denied", "当前角色不允许使用该场景。", outcome="unsupported")
        flow = self.flows.get(branch)
        if flow is None:  # 装配缺失时的最后保护，正常不会发生。
            raise DomainError(
                "no_flow_registered",
                f"分支 {branch} 未注册流程。",
                outcome="unavailable",
            )
        await flow.execute(ctx)

    async def _enrich_patient_brief(self, ctx: RunContext) -> None:
        if ctx.scope.has_patient and ctx.settings.multisource_patient_context_enabled:
            with backend_calls(), span("prefetch", "patient_brief"):
                capture(
                    "decision",
                    origin="prefetch",
                    decision_kind="patient_brief",
                    selected=["get_multisource_patient_context"],
                )
                await self._load_patient_brief(ctx)

    async def _load_patient_brief(self, ctx: RunContext) -> None:
        """链首身份识别：患者场景装填基本档案到上下文，失败仅降级不阻断。

        只有可信注入的 patient_id 存在时才发起；后端接口不可用或预算耗尽
        时保持 patient_brief=None，会话继续走无档案路径。装填响应落证据库，
        供概况类任务以事实投影引用。
        """
        if not ctx.scope.has_patient or not ctx.settings.multisource_patient_context_enabled:
            return
        try:
            body = await ctx.call(
                "get_multisource_patient_context",
                {
                    # purpose 标记链首装填调用，与领域工作流同端点调用区分
                    # （计量与测试隔离用）；后端忽略未知请求字段。
                    "purpose": "enrichment",
                    "projection_level": "compact",
                    "force_refresh": False,
                },
            )
        except DomainError as exc:
            logger.warning(
                "patient brief enrichment failed code=%s run_id=%s",
                exc.code,
                ctx.record.run_id,
            )
            return
        brief = brief_from_context_response(
            body, include_name=ctx.settings.patient_brief_include_name
        )
        if brief.is_patient:
            try:
                evidence = await ctx.repository.save_evidence(
                    ctx.scope.scope_hash,
                    "get_multisource_patient_context",
                    ctx.record.request_id,
                    body,
                    body["contract_version"],
                )
                accepted_evidence(evidence)
                brief = replace(
                    brief,
                    evidence_id=evidence.evidence_id,
                    source_version=evidence.source_version,
                )
            except Exception:
                logger.warning(
                    "patient brief evidence save failed run_id=%s",
                    ctx.record.run_id,
                    exc_info=True,
                )
        ctx.patient_brief = brief

    async def plan(self, ctx: RunContext) -> None:
        await ctx.emitter.emit("progress", {"stage": "planning", "text": "正在确认本轮目标。"})
        brief = ctx.patient_brief
        decision = (
            operator_decision(ctx.query)
            if ctx.profile.fallback == "institution_query"
            else await self.planner.parse(
                ctx.query,
                ctx.memory,
                ctx.llm_budget,
                patient_brief=brief.display_text if brief and brief.is_patient else None,
            )
        )
        ctx.record.decision = decision
        capture(
            "decision",
            origin="rule" if ctx.profile.fallback == "institution_query" else "planner",
            decision_kind="intent",
            selected=[decision.decision],
            goals=decision.goals,
        )
        ctx.goals = {goal.goal_id: goal for goal in decision.goals}
        if decision.decision != "execute":
            ctx.record.status = {
                "respond": "succeeded",
                "clarify": "clarification",
                "unsupported": "unsupported",
            }[decision.decision]
            ctx.record.goal_statuses = {gid: ctx.record.status for gid in ctx.goals}
            if decision.decision == "clarify":
                await ctx.emitter.emit(
                    "clarification",
                    {
                        "text": safe_text(decision.decision_summary or "请进一步明确您的请求。"),
                        "missing_slots": list(
                            dict.fromkeys(slot for g in decision.goals for slot in g.missing_slots)
                        ),
                    },
                )
            else:
                # No tool evidence: only bounded conversational/capability language is allowed.
                text = (
                    (
                        "你好，我可以协助查询本机构获授权的运营指标。"
                        if ctx.profile.role == "operator"
                        else "你好，我可以协助查询训练、医生和场景信息。"
                    )
                    if decision.decision == "respond"
                    else "该领域或操作暂未支持。"
                )
                await ctx.emitter.emit(
                    "answer_part",
                    {"text": text, "fact_ids": [], "doc_refs": [], "revision": 1, "replaces": None},
                )
            return
        anchor = ctx.memory.current_record
        evidence = (
            await ctx.repository.evidence(ctx.scope.scope_hash, anchor.evidence_id)
            if anchor
            else None
        )
        fresh = evidence is not None and evidence.source_version == anchor.source_version
        ctx.compilation = self.compiler.compile(
            decision,
            ctx.query,
            ctx.scope,
            ctx.memory,
            ctx.record.request_id,
            anchor_fresh=fresh,
            excluded=ctx.client.excluded_tools if ctx.client else (),
        )
        ctx.record.plan = ctx.compilation.plan
        capture("plan.compiled", plan=ctx.record.plan, dispositions=ctx.compilation.dispositions)
        for gid, (outcome, message) in ctx.compilation.dispositions.items():
            ctx.record.goal_statuses[gid] = outcome
            if outcome == "clarification":
                await ctx.emitter.emit(
                    "clarification",
                    {"text": safe_text(message), "missing_slots": ctx.goals[gid].missing_slots},
                    goal_id=gid,
                )
            else:
                await self.composer.emit_answer(gid, safe_text(message), [], [], ctx)
        await self.repository.save_run(ctx.record)

    async def execute_plan(self, ctx: RunContext) -> None:
        if ctx.record.plan:
            await self.scheduler.execute(ctx.record.plan.tasks, ctx)
            self._update_goal_statuses(ctx)

    async def _on_result(self, task, result, ctx) -> None:
        try:
            await self.composer.on_result(task, result, ctx)
        except DomainError as exc:
            for gid in task.goal_ids:
                ctx.record.goal_statuses[gid] = exc.outcome
            if exc.outcome == "clarification":
                await ctx.emitter.emit(
                    "clarification",
                    {"text": exc.message, "missing_slots": []},
                    task_id=task.task_id,
                )
            else:
                await ctx.emitter.emit(
                    "task_failed",
                    {"text": exc.message, "code": exc.code, "retryable": False},
                    task_id=task.task_id,
                )

    def _update_goal_statuses(self, ctx: RunContext) -> None:
        for gid in ctx.record.plan.goal_ids:
            if gid in ctx.record.goal_statuses:
                continue
            tasks = [t for t in ctx.record.plan.tasks if gid in t.goal_ids]
            internal = {dep for t in tasks for dep in t.depends_on}
            leaves = [t for t in tasks if t.task_id not in internal]
            statuses = [
                ctx.record.results[t.task_id].status
                for t in leaves
                if t.task_id in ctx.record.results
            ]
            outcome = aggregate_status(statuses) if statuses else "unsupported"
            if (
                outcome not in {"succeeded", "partial"}
                and gid in ctx.answer_events
                and any(
                    ctx.record.results[t.task_id].facts
                    for t in tasks
                    if t.task_id in ctx.record.results
                )
            ):
                outcome = "partial"
            ctx.record.goal_statuses[gid] = outcome
        ctx.record.status = aggregate_status(list(ctx.record.goal_statuses.values()))

    def _settle(self, ctx: RunContext, outcome: OutcomeStatus, code: str, message: str) -> None:
        if ctx.record.plan:
            for task in ctx.record.plan.tasks:
                ctx.record.results.setdefault(
                    task.task_id,
                    TaskResult(
                        task_id=task.task_id, status=outcome, code=code, message=message, attempts=0
                    ),
                )
            self._update_goal_statuses(ctx)
        if not ctx.record.goal_statuses or outcome == "cancelled":
            ctx.record.status = outcome

    async def _save_memory(self, ctx: RunContext, expected: str | None) -> None:
        anchors = {}
        for result in ctx.record.results.values():
            ref = result.outputs.get("session_ref")
            if ref and result.evidence_ids and result.status in {"succeeded", "partial"}:
                anchors[ref] = RecordAnchor(
                    session_ref=ref,
                    evidence_id=result.evidence_ids[0],
                    session_time=result.outputs.get("session_time"),
                    source_version=result.outputs.get("source_version", "unknown"),
                    scope_fingerprint=ctx.scope.scope_fingerprint,
                    record_tenant=next(
                        (
                            view.fact.record_tenant
                            for view in result.facts
                            if view.fact.record_ref == ref and view.fact.record_tenant
                        ),
                        None,
                    ),
                    domain=result.outputs.get("record_domain", "irego"),
                )
            if "history_page" in result.outputs:
                ctx.memory.history_page = result.outputs["history_page"]
                ctx.memory.history_seen = True
                ctx.memory.history_domain = result.outputs.get("record_domain", "irego")
        if anchors:
            ctx.memory.current_record = next(iter(anchors.values())) if len(anchors) == 1 else None
        ctx.memory.pending_goals = [
            g
            for gid, g in ctx.goals.items()
            if ctx.record.goal_statuses.get(gid) == "clarification"
        ]
        answers = "\n".join(e.payload["text"] for e in ctx.answer_events.values())
        if not answers:
            answers = "\n".join(
                history_text(e)
                for e in ctx.record.events
                if e.type in {"answer_part", "clarification"}
            )
        # 每条 turn 记 unix 秒时间戳，供 /v1/messages 排序与游标分页。
        # 不去重：用户真的连续问相同内容也忠实记录；回放导致的重复由数据侧一次性清理。
        now = int(time.time())
        user = strip_signed_report_urls(ctx.query)
        ctx.memory.turns.append(
            {"user": user, "assistant": strip_signed_report_urls(answers), "created_at": now}
        )
        display = build_turn_display_summary(
            ctx.record, ctx.emitter.answer_views, settings=self.settings
        )
        turn = HistoryTurn(
            turn_id=ctx.record.run_id,
            seq=0,  # 真实序号由持有主表行锁的仓储分配。
            user=sanitize_history_text(user)[:2000],
            assistant=display.text[:2000],
            created_at=now,
            display=display,
        )
        capture(
            "answer.version",
            stage="history",
            projection_kind="observed",
            text=answers,
            structured=display,
            history_text=turn.assistant,
            turn_id=turn.turn_id,
        )
        await self.conversations.save_turn(
            ctx.scope, ctx.record.conversation_id, turn, ctx.record.raw_inputs, ctx.memory, expected
        )

    @staticmethod
    def completion(record: RunRecord) -> dict:
        return {
            "outcome": record.status,
            "goal_statuses": record.goal_statuses,
            "task_statuses": {tid: result.status for tid, result in record.results.items()},
        }

    async def _complete(self, ctx: RunContext) -> None:
        if ctx.record.status == "running":
            ctx.record.status = aggregate_status(list(ctx.record.goal_statuses.values()))
        ctx.record.metrics.update(
            elapsed_ms=(time.monotonic() - ctx.started) * 1000,
            tool_calls=ctx.tool_calls,
            llm_calls=ctx.llm_budget.calls,
            provider_usage=ctx.llm_budget.usage,
            token_count_method="estimated_unless_provider_usage_present",
        )
        await ctx.emitter.finalize_once(self.completion(ctx.record))
        try:
            await self._save_audit(ctx)
        except Exception as exc:
            # completed 已持久化并可能已发给流式调用方，审计失败不能改变本轮结论。
            logger.error(
                "runtime audit save failed run_id=%s error_type=%s",
                ctx.record.run_id,
                type(exc).__name__,
            )

    async def _save_audit(self, ctx: RunContext) -> None:
        await self.repository.put(
            "audit",
            "runtime",
            ctx.record.run_id,
            {
                "run_id": ctx.record.run_id,
                "status": ctx.record.status,
                "role": ctx.profile.role,
                "agent_id": ctx.profile.agent_id,
                "profile_version": ctx.profile.version,
                "flow": ctx.scope.agent_kind,
                "tool_calls": ctx.tool_calls,
                "llm_calls": ctx.llm_budget.calls,
                "elapsed_ms": ctx.record.metrics["elapsed_ms"],
                "capabilities": [t.capability for t in ctx.record.plan.tasks]
                if ctx.record.plan
                else [
                    r.outputs["tool_name"]
                    for r in ctx.record.results.values()
                    if "tool_name" in r.outputs
                ],
            },
            self.settings.audit_ttl_seconds,
        )

    @staticmethod
    def _readable_run(record: RunRecord) -> bool:
        pos = str(record.raw_inputs.get("pos", ""))
        return bool(record.metrics.get("profile_version")) or (
            record.metrics.get("branch") != "consultation_room"
            and not ("问诊" in pos and "房间" in pos)
        )

    async def accessible_run(self, scope: str, run_id: str) -> RunRecord | None:
        record = await self.repository.run(scope, run_id)
        if not record or not self._readable_run(record):
            return None
        if not record.completed and run_id not in self.active:
            async with self.locks.hold("request:" + fingerprint([scope, record.request_id])):
                await self._recover_if_inactive(record)
        return record

    async def cancel(self, scope: str, run_id: str) -> RunRecord | None:
        async with self.locks.hold("cancel:" + run_id):
            run = self.active.get(run_id)
            if not run or not run.task:
                return await self.accessible_run(scope, run_id)
            # 断线时即使 PG 暂不可用，也必须先停止当前授权范围内的在途业务。
            if run.record.scope_key != scope or not self._readable_run(run.record):
                return None
            if run.record.completed:
                return run.record
            if not run.finishing:
                run.task.cancel()
            await asyncio.shield(asyncio.gather(run.task, return_exceptions=True))
            if not run.finishing and run.context:
                # 启动前取消时协程没有进入 try/finally。
                self._settle(run.context, "cancelled", "request_cancelled", "本次请求已取消。")
                try:
                    await self._finish(run.context)
                finally:
                    if run.emitter.trace:
                        run.emitter.trace.close_run()
            if error := run.emitter.terminal_error:
                raise DomainError(error.payload["code"], error.payload["text"])
            return run.record

    async def close(self) -> None:
        runs = list(self.active.values())
        await asyncio.gather(
            *(self.cancel(run.record.scope_key, run.record.run_id) for run in runs),
            return_exceptions=True,
        )
