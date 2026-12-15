"""
创建日期：2026-08-29
文件功能：原生与交互聊天阻塞/SSE入口，以及作用域限定的状态与取消接口。
"""

import asyncio
import logging
import time
from dataclasses import replace
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from meta_agent.adapters.chat_content import (
    filter_legacy_action_delivery,
    history_save_failure,
    project_history_row,
    select_settled_events,
)
from meta_agent.adapters.dify import DifyEventAdapter
from meta_agent.api.schemas import (
    ChatRequest,
    DifyChatRequest,
    HealthResponse,
    NativeChatRequest,
    RunAccessRequest,
)
from meta_agent.api.security import require_service_identity
from meta_agent.application.service import ApplicationRequest, ApplicationRun
from meta_agent.archive.transport import frame_origin
from meta_agent.contracts import DomainError, RunRecord
from meta_agent.domains.routing import is_consultation_position
from meta_agent.events.dify import DifyEventAdapter as SettledDifyAdapter
from meta_agent.events.dify import dispatched_action_ids, history_text
from meta_agent.events.stream import NativeEventAdapter
from meta_agent.orchestration.capabilities import bind_access_scope
from meta_agent.orchestration.identity import trusted_scope_from_inputs
from meta_agent.orchestration.resources import verify_resource

logger = logging.getLogger(__name__)
router = APIRouter()


async def scope_for(payload: RunAccessRequest, request: Request):
    try:
        inputs = dict(payload.inputs)
        client = request.state.client
        settings = request.app.state.container.settings
        if client.name in settings.explicit_role_clients and not {"role", "identity"}.intersection(
            inputs
        ):
            raise ValueError("请提供本次活动角色")
        is_clinical = is_consultation_position(inputs.get("pos", ""))
        if is_clinical:
            # Existing clinical lookup parameters do not establish patient v2 identity.
            for key in ("patientphone", "patientPhone", "patient_phone"):
                inputs.pop(key, None)
        explicit_patient = inputs.get("patient_identity") is not None
        scope = trusted_scope_from_inputs(
            inputs,
            payload.user,
            settings.default_tenant_id,
            require_identity_token=settings.patient_identity_require_token,
            infer_from_requesterphone=(
                settings.patient_identity_infer_from_requesterphone and not is_clinical
            ),
        )
        scope = bind_access_scope(
            replace(scope, client_id=client.name), settings, client.excluded_tools
        )
        observer = getattr(request.state, "archive_observer", None)
        if scope.patient_identity is not None:
            start = time.monotonic_ns()
            try:
                scope = await request.app.state.container.medical_tools.resolve_patient_identity(
                    scope, excluded=client.excluded_tools
                )
            except DomainError as exc:
                if explicit_patient:
                    raise
                logger.warning(
                    "inferred patient_identity resolve skipped: code=%s user=%s",
                    exc.code,
                    payload.user,
                )
                scope = replace(
                    scope,
                    patient_identity=None,
                    patient_ref=None,
                    scope_fingerprint=None,
                )
            if observer:
                observer.waits["identity"] = (start, time.monotonic_ns())
        if "resource_context_token" in inputs:
            start = time.monotonic_ns()
            scope = await verify_resource(scope, inputs["resource_context_token"], settings)
            if observer:
                observer.waits["resource_check"] = (start, time.monotonic_ns())
        return scope
    except DomainError as exc:
        status = (
            403
            if exc.code in {"role_access_denied", "resource_denied"}
            else (503 if exc.code == "resource_verifier_unavailable" else 422)
        )
        raise HTTPException(status, {"code": exc.code, "message": exc.message}) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def snapshot(record: RunRecord, reused: bool = True) -> dict[str, Any]:
    # Snapshots expose previous progress as data, never as replayable action events.
    events = []
    hide_answers = (reused and not record.completed) or bool(history_save_failure(record))
    interruption = record.interruption
    for event in record.events:
        if (
            interruption
            and event is not interruption
            and event.type not in {"accepted", "completed"}
        ):
            continue
        if event.type == "action_ready":
            continue
        if hide_answers and event.type in {"answer_part", "clarification", "artifact_ready"}:
            continue
        row = event.model_dump(mode="json")
        if event.type in {"answer_part", "clarification"}:
            row["payload"]["text"] = history_text(event)
        events.append(row)
    return {
        "run_id": record.run_id,
        "request_id": record.request_id,
        "conversation_id": record.conversation_id,
        "status": record.status,
        "reused": reused,
        "goal_statuses": record.goal_statuses,
        "task_statuses": {tid: r.status for tid, r in record.results.items()},
        "events": events,
        "action_delivery": filter_legacy_action_delivery(record),
        "metrics": record.metrics,
    }


def run_http_error(exc: DomainError) -> HTTPException:
    if exc.code == "idempotency_conflict":
        status = 409
    elif exc.code == "conversation_not_found":
        status = 404
    elif exc.code in {"role_access_denied", "resource_denied"}:
        status = 403
    elif exc.code in {
        "agent_unavailable",
        "chat_history_unavailable",
        "chat_history_inconsistent",
        "run_save_unconfirmed",
        "instance_lease_lost",
    }:
        status = 503
    else:
        status = 422
    return HTTPException(status, {"code": exc.code, "message": exc.message})


async def start_chat(payload: NativeChatRequest, request: Request):
    container = request.app.state.container
    if len(payload.query) > container.settings.max_query_length:
        raise HTTPException(422, "query 超过本轮长度限制")
    scope = await scope_for(payload, request)
    observer = getattr(request.state, "archive_observer", None)
    if observer:
        observer.waits["auth"] = (observer.started, time.monotonic_ns())
    conversation = payload.conversation_id
    try:
        run = await container.application.start(
            ApplicationRequest(
                payload.query,
                scope,
                conversation,
                payload.request_id,
                raw_inputs=dict(payload.inputs),
                client=getattr(getattr(request, "state", None), "client", None),
                protocol="dify" if isinstance(payload, DifyChatRequest) else "native",
                observer=observer,
                response_mode=payload.response_mode if observer else "none",
                response_format=(
                    "structured"
                    if container.settings.chat_structured_response_enabled
                    else "legacy"
                )
                if isinstance(payload, DifyChatRequest)
                else "native",
            )
        )
    except DomainError as exc:
        raise run_http_error(exc) from exc
    return run, scope


async def wait_for_result(run: ApplicationRun, scope, request: Request):
    try:
        await asyncio.shield(run.task)
    except asyncio.CancelledError:
        await request.app.state.container.application.cancel(scope.scope_hash, run.record.run_id)
        raise
    if error := run.emitter.terminal_error:
        raise HTTPException(503, {"code": error.payload["code"], "message": error.payload["text"]})


async def disconnect_run(run: ApplicationRun, request: Request):
    run.emitter.stop_delivery()
    try:
        await request.app.state.container.application.cancel(
            run.record.scope_key, run.record.run_id
        )
    finally:
        await run.emitter.disconnect()


@router.post("/v1/chat", dependencies=[Depends(require_service_identity)])
async def chat(payload: ChatRequest, request: Request):
    if isinstance(payload, DifyChatRequest):
        return await dify_chat(payload, request)
    run, scope = await start_chat(payload, request)
    if run.reused:
        return JSONResponse(
            snapshot(run.record), status_code=202 if run.record.status == "running" else 200
        )
    if payload.response_mode == "streaming":
        return StreamingResponse(
            stream(run, request),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Run-ID": run.record.run_id,
            },
        )
    await wait_for_result(run, scope, request)
    body = snapshot(run.record, False)
    if not history_save_failure(run.record):
        body["events"] = [e.model_dump(mode="json") for e in run.record.events]
    # Blocking delivery has no transport acknowledgement; keep delivery_unknown.
    return JSONResponse(body)


@router.post("/v1/chat-messages", dependencies=[Depends(require_service_identity)])
@router.post("/compat/dify/v1/chat-messages", dependencies=[Depends(require_service_identity)])
async def dify_chat(payload: DifyChatRequest, request: Request):
    settings = request.app.state.container.settings
    structured = settings.chat_structured_response_enabled
    headers = _format_headers(structured)
    run, scope = await start_chat(payload, request)
    adapter = SettledDifyAdapter(
        structured=structured, views=run.emitter.answer_views, settings=settings
    )
    if run.reused:
        return JSONResponse(
            adapter.message(run.record, reused=True),
            headers=headers,
            status_code=202 if run.record.status == "running" else 200,
        )
    if payload.response_mode == "streaming":
        return StreamingResponse(
            stream_dify(run, request, structured=structured),
            media_type="text/event-stream",
            headers={
                **headers,
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Run-ID": run.record.run_id,
            },
        )
    await wait_for_result(run, scope, request)
    body = adapter.message(run.record)
    commands = [e.payload["command_code"] for e in run.record.events if e.type == "action_ready"]
    if commands and not structured and not history_save_failure(run.record):
        body["answer"] = "".join(commands) + body["answer"]
    return JSONResponse(body, headers=headers)


def _format_headers(structured: bool) -> dict[str, str]:
    return {"X-Chat-Response-Format": "structured"} if structured else {}


async def stream_dify(run: ApplicationRun, request: Request, *, structured: bool = False):
    settings = request.app.state.container.settings
    adapter = DifyEventAdapter(
        run.record, structured=structured, views=run.emitter.answer_views, settings=settings
    )
    application = request.app.state.container.application
    incremental = (
        bool(application.agent_runtime) or run.record.metrics.get("branch") == "consultation_room"
    )
    exhausted = False
    try:
        while True:
            try:
                event = await asyncio.wait_for(run.emitter.queue.get(), timeout=15)
            except TimeoutError:
                yield "event: ping\n\n"
                continue
            if event is None:
                exhausted = True
                break
            # Planned answers can replace earlier revisions. Publish their settled
            # projection once; consultation/agent answers are final event payloads.
            if incremental or event is run.emitter.terminal_error:
                frame = adapter.encode(event)
                if frame:
                    frame_origin(request, event)
                    yield frame
                    if structured:
                        await run.emitter.mark_dispatched(
                            event, dispatched_action_ids=adapter.dispatched_action_ids
                        )
                    else:
                        await run.emitter.mark_dispatched(event)
        if not incremental and not run.emitter.terminal_error:
            # 定稿分支延迟生成收尾帧，以便读取发送后的最新动作状态。
            exhausted = False
            settled = SettledDifyAdapter(
                structured=structured, views=run.emitter.answer_views, settings=settings
            )
            for frame in settled.iter_frames(run.record):
                if run.emitter.trace:
                    frame_origin(request, *select_settled_events(run.record))
                yield settled.encode(frame)
                if structured:
                    await run.emitter.mark_dispatched(
                        dispatched_action_ids=dispatched_action_ids(frame)
                    )
            exhausted = True
    finally:
        if not exhausted:
            await asyncio.shield(disconnect_run(run, request))


dify_stream = stream_dify


async def stream(run: ApplicationRun, request: Request):
    adapter = NativeEventAdapter()
    exhausted = False
    try:
        while True:
            event = await run.emitter.queue.get()
            if event is None:
                exhausted = True
                break
            if event.type in {
                "action_ready",
                "answer_part",
                "clarification",
                "artifact_ready",
            } and history_save_failure(run.record):
                continue
            frame_origin(request, event)
            yield adapter.encode(event)
            await run.emitter.mark_dispatched(event)
    finally:
        if not exhausted:
            await asyncio.shield(disconnect_run(run, request))


def status_snapshot(record, scope, request):
    if scope.role == "patient" and request.app.state.container.settings.patient_history_restricted:
        return {
            "run_id": record.run_id,
            "request_id": record.request_id,
            "conversation_id": record.conversation_id,
            "status": record.confirmed_status,
            "reused": True,
            "events": [],
        }
    return snapshot(record)


@router.post("/v1/runs/{run_id}/status", dependencies=[Depends(require_service_identity)])
async def run_status(run_id: str, payload: RunAccessRequest, request: Request):
    scope = await scope_for(payload, request)
    try:
        record = await request.app.state.container.application.accessible_run(
            scope.scope_hash, run_id
        )
    except DomainError as exc:
        raise run_http_error(exc) from exc
    if record is None:
        raise HTTPException(404, "运行不存在或不属于当前作用域")
    return status_snapshot(record, scope, request)


@router.post("/v1/runs/{run_id}/cancel", dependencies=[Depends(require_service_identity)])
async def cancel(run_id: str, payload: RunAccessRequest, request: Request):
    scope = await scope_for(payload, request)
    try:
        record = await request.app.state.container.application.cancel(scope.scope_hash, run_id)
    except DomainError as exc:
        raise run_http_error(exc) from exc
    if record is None:
        raise HTTPException(404, "运行不存在或不属于当前作用域")
    return status_snapshot(record, scope, request)


async def conversation_history(payload, request, conversation_id=None, limit=20, cursor=""):
    container = request.app.state.container
    structured = container.settings.chat_structured_response_enabled
    scope = await scope_for(payload, request)
    selector = container.application.conversations
    if scope.role == "patient" and container.settings.patient_history_restricted:
        raise HTTPException(403, "当前角色未获得历史回看权限")
    selector.check_space(scope)
    limit = max(1, min(limit, 100))
    try:
        if conversation_id is None:
            return await selector.list_page(scope, limit, cursor)
        if not conversation_id.strip():
            raise HTTPException(422, "消息查询需要 conversation_id")
        binding, turns, has_more = await selector.message_page(
            scope, conversation_id, limit, cursor
        )
    except DomainError as exc:
        if exc.code in {"conversation_not_found", "conversation_binding_changed"}:
            raise HTTPException(404, "会话不存在或不属于当前作用域") from exc
        raise HTTPException(503, "会话历史暂不可用") from exc
    rows = []
    for turn in turns:
        row = {
            "id": f"{conversation_id}:{turn.seq}",
            "conversation_id": conversation_id,
            "query": turn.user,
            "answer": turn.assistant,
            "inputs": {},
            "created_at": turn.created_at,
            "feedback": None,
            "retriever_resources": [],
            "message_files": [],
        }
        rows.append(
            await project_history_row(
                row,
                turn,
                repository=container.repository,
                scope=scope,
                binding=binding,
                settings=container.settings,
                structured=structured,
            )
        )
    return JSONResponse(
        {"limit": limit, "has_more": has_more, "data": rows}, headers=_format_headers(structured)
    )


@router.get("/v1/conversations", dependencies=[Depends(require_service_identity)])
async def list_conversations(
    user: str,
    request: Request,
    last_id: str = "",
    limit: int = 20,
    tenant_id: str = "",
    role: str | None = None,
    identity: str | None = None,
    space_id: str = "",
):
    inputs = {}
    if space_id:
        inputs["space_id"] = space_id
    if role is not None:
        inputs["role"] = role
    if identity is not None:
        inputs["identity"] = identity
    if tenant_id:
        inputs["tenant_id"] = tenant_id
    return await conversation_history(
        RunAccessRequest(user=user, inputs=inputs),
        request,
        limit=limit,
        cursor=last_id,
    )


@router.get("/v1/messages", dependencies=[Depends(require_service_identity)])
async def list_messages(
    user: str,
    conversation_id: str,
    request: Request,
    limit: int = 20,
    first_id: str = "",
    last_id: str = "",
    tenant_id: str = "",
    role: str | None = None,
    identity: str | None = None,
    space_id: str = "",
):
    inputs = {}
    if space_id:
        inputs["space_id"] = space_id
    if role is not None:
        inputs["role"] = role
    if identity is not None:
        inputs["identity"] = identity
    if tenant_id:
        inputs["tenant_id"] = tenant_id
    return await conversation_history(
        RunAccessRequest(user=user, inputs=inputs),
        request,
        conversation_id,
        limit,
        first_id or last_id,
    )


@router.post("/v1/conversations/query", dependencies=[Depends(require_service_identity)])
async def query_conversations(
    payload: RunAccessRequest, request: Request, limit: int = 20, last_id: str = ""
):
    return await conversation_history(payload, request, limit=limit, cursor=last_id)


@router.post("/v1/messages/query", dependencies=[Depends(require_service_identity)])
async def query_messages(
    payload: RunAccessRequest,
    request: Request,
    conversation_id: str,
    limit: int = 20,
    first_id: str = "",
):
    return await conversation_history(payload, request, conversation_id, limit, first_id)


@router.post("/compat/dify/v1/workflows/run", dependencies=[Depends(require_service_identity)])
async def dify_workflow_placeholder():
    raise HTTPException(
        501,
        {"code": "adapter_not_enabled", "message": "Dify Workflow适配尚未启用，请使用聊天接口。"},
    )


@router.get("/health/live", response_model=HealthResponse)
async def live(request: Request):
    settings = request.app.state.container.settings
    return HealthResponse(
        status="ok",
        service=settings.service_name,
        version=settings.service_version,
        checks={"process": "alive"},
    )


@router.get("/health/ready", response_model=HealthResponse)
async def ready(request: Request):
    container = request.app.state.container
    try:
        await container.ready()
    except Exception as exc:
        raise HTTPException(503, "持久化或实例租约暂不可用") from exc
    return HealthResponse(
        status="ok",
        service=container.settings.service_name,
        version=container.settings.service_version,
        checks={
            "graph": "compiled",
            "persistence": container.persistence_status,
            "configuration": "valid",
        },
    )


@router.get("/health/dependencies", response_model=HealthResponse)
async def dependencies(request: Request):
    container = request.app.state.container
    reachable, description = await container.ai_webapi_client.ping()
    return HealthResponse(
        status="ok" if reachable else "degraded",
        service=container.settings.service_name,
        version=container.settings.service_version,
        checks={"ai_webapi": description},
    )
