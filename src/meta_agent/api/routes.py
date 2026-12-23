"""
创建日期：2026-08-29
文件功能：原生与交互聊天阻塞/SSE入口，以及作用域限定的状态与取消接口。
"""

import asyncio
import time
from dataclasses import replace
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from meta_agent.adapters.chat_content import history_save_failure
from meta_agent.adapters.dify import DifyEventAdapter
from meta_agent.api.schemas import (
    ChatRequest,
    DifyChatRequest,
    HealthResponse,
    NativeChatRequest,
    RunAccessRequest,
)
from meta_agent.api.security import require_service_identity
from meta_agent.application.report_history import (
    ReportReadUnavailable,
    historical_images,
    read_history_image,
)
from meta_agent.application.service import ApplicationRequest, ApplicationRun
from meta_agent.archive.transport import frame_origin
from meta_agent.contracts import DomainError, RunRecord
from meta_agent.domains.routing import (
    CLINICAL_BRANCHES,
    is_consultation_position,
    route_from_inputs,
)
from meta_agent.events.dify import DifyEventAdapter as SettledDifyAdapter
from meta_agent.events.dify import dispatched_action_ids, history_text, settled_events
from meta_agent.events.stream import NativeEventAdapter
from meta_agent.orchestration.capabilities import bind_access_scope
from meta_agent.orchestration.identity import trusted_scope_from_inputs
from meta_agent.orchestration.resources import verify_resource

router = APIRouter()


def _access_inputs(payload: RunAccessRequest, request: Request) -> dict[str, Any]:
    inputs = dict(payload.inputs)
    client = request.state.client
    settings = request.app.state.container.settings
    # 兼容现场的免签前端。服务端固定租户和数据范围，角色只认入口 identity。
    # 带凭证、后台和专用临床接入沿用各自的校验流程。
    if (
        client.name in {"primary", "secondary"}
        and not settings.patient_identity_require_token
        and not inputs.get("identity_context_token")
        and not inputs.get("resource_context_token")
    ):
        supplied = inputs.pop("role", None)
        if supplied not in (None, "", "patient") and not inputs.get("identity"):
            raise HTTPException(422, "请使用入口身份字段确认角色。")
        for key in ("tenant_id", "tenantId", "data_scope", "current_business_id"):
            inputs.pop(key, None)
    return inputs


async def scope_for(payload: RunAccessRequest, request: Request):
    try:
        inputs = _access_inputs(payload, request)
        client = request.state.client
        settings = request.app.state.container.settings
        # 与合并前 main 口径一致：不强制 role/identity，由 trusted_scope_from_inputs
        # 按 identity/requesterphone 推断角色与患者身份。历史查询端点只带 user 也属
        # 合法路径（按记录里的角色列会话），因此不能在此处强制显式角色。
        is_clinical = client.flow in CLINICAL_BRANCHES or is_consultation_position(
            inputs.get("pos", "")
        )
        if is_clinical:
            # Existing clinical lookup parameters do not establish patient v2 identity.
            for key in ("patientphone", "patientPhone", "patient_phone"):
                inputs.pop(key, None)
        scope = trusted_scope_from_inputs(
            inputs,
            payload.user,
            settings.default_tenant_id,
            require_identity_token=settings.patient_identity_require_token,
            infer_from_requesterphone=(
                settings.patient_identity_infer_from_requesterphone and not is_clinical
            ),
        )
        route_from_inputs(inputs, forced=client.flow, role=scope.role)
        scope = bind_access_scope(
            replace(
                scope,
                client_id=client.name,
                allowed_tools=client.allowed_tools,
                client_flow=client.flow,
            ),
            settings,
            client.excluded_tools,
        )
        observer = getattr(request.state, "archive_observer", None)
        if scope.patient_identity is not None:
            start = time.monotonic_ns()
            # 与 5080 老版本一致：v2 凭证走强校验；requesterphone/login_name
            # 经免签通道绑定。解析失败不阻断，患者类工具由 has_patient 门控。
            if scope.identity_context_token:
                scope = await request.app.state.container.medical_tools.resolve_patient_identity(
                    scope, excluded=client.excluded_tools
                )
            else:
                try:
                    webapi = request.app.state.container.ai_webapi_client
                    scope = await webapi.resolve_patient_identity(scope)
                except DomainError as exc:
                    scope = replace(scope, identity_note=exc.message or "未找到对应患者。")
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
    interruption = record.interruption
    for event in record.events:
        if interruption and event not in (interruption, record.completed):
            continue
        if reused and event.type in {"action_ready", "artifact_ready"}:
            continue
        row = event.model_dump(mode="json")
        if reused and event.type in {"answer_part", "clarification"}:
            if not record.completed:
                continue
            row["payload"]["text"] = history_text(event, record.metrics.get("branch"))
        events.append(row)
    return {
        "run_id": record.run_id,
        "request_id": record.request_id,
        "conversation_id": record.conversation_id,
        "status": record.confirmed_status,
        "reused": reused,
        "goal_statuses": record.goal_statuses,
        "task_statuses": {tid: r.status for tid, r in record.results.items()},
        "events": events,
        "action_delivery": record.action_delivery,
        "metrics": record.metrics,
    }


async def start_chat(payload: NativeChatRequest, request: Request, *, structured: bool = False):
    container = request.app.state.container
    if len(payload.query) > container.settings.max_query_length:
        raise HTTPException(422, "query 超过本轮长度限制")
    scope = await scope_for(payload, request)
    observer = getattr(getattr(request, "state", None), "archive_observer", None)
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
                raw_inputs=_access_inputs(payload, request),
                client=getattr(getattr(request, "state", None), "client", None),
                protocol="dify" if isinstance(payload, DifyChatRequest) else "native",
                observer=observer,
                response_mode=payload.response_mode if observer else "none",
                response_format=(
                    "structured"
                    if structured
                    else "legacy"
                    if isinstance(payload, DifyChatRequest)
                    else "native"
                ),
            )
        )
    except DomainError as exc:
        raise HTTPException(
            409
            if exc.code == "idempotency_conflict"
            else 404
            if exc.code == "conversation_not_found"
            else 403
            if exc.code in {"role_access_denied", "resource_denied"}
            else 503
            if exc.code
            in {
                "agent_unavailable",
                "chat_history_unavailable",
                "chat_history_inconsistent",
                "run_save_unconfirmed",
                "instance_lease_lost",
            }
            else 422,
            {"code": exc.code, "message": exc.message},
        ) from exc
    return run, scope


@router.post("/v1/chat", dependencies=[Depends(require_service_identity)])
async def chat(payload: ChatRequest, request: Request):
    if isinstance(payload, DifyChatRequest):
        return await dify_chat(payload, request)
    run, scope = await start_chat(payload, request)
    if run.reused:
        return JSONResponse(
            snapshot(run.record),
            status_code=202 if run.record.confirmed_status == "running" else 200,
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
    try:
        await asyncio.shield(run.task)
        if error := run.emitter.terminal_error:
            raise HTTPException(
                503, {"code": error.payload["code"], "message": error.payload["text"]}
            )
    except asyncio.CancelledError:
        await request.app.state.container.application.cancel(scope.scope_hash, run.record.run_id)
        raise
    body = snapshot(run.record, False)
    # Blocking delivery has no transport acknowledgement; keep delivery_unknown.
    return JSONResponse(body)


@router.post("/v1/chat-messages", dependencies=[Depends(require_service_identity)])
@router.post("/compat/dify/v1/chat-messages", dependencies=[Depends(require_service_identity)])
async def dify_chat(payload: DifyChatRequest, request: Request):
    settings = request.app.state.container.settings
    # 只有 primary / secondary 且不在诊室内时切新输出；5 个 app 级独立令牌
    # 与问诊房间内链路一律沿用旧格式，不受总闸影响。
    client = request.state.client
    structured = (
        settings.chat_structured_response_enabled
        and client.name in {"primary", "secondary"}
        and client.flow not in CLINICAL_BRANCHES
        and not is_consultation_position(payload.inputs.get("pos", ""))
    )
    headers = _format_headers(structured)
    run, scope = await start_chat(payload, request, structured=structured)
    adapter = SettledDifyAdapter(
        structured=structured, views=run.emitter.answer_views, settings=settings
    )
    if run.reused:
        return JSONResponse(
            adapter.message(run.record, reused=True),
            headers=headers,
            status_code=202 if run.record.confirmed_status == "running" else 200,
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
    try:
        await asyncio.shield(run.task)
        if error := run.emitter.terminal_error:
            raise HTTPException(
                503, {"code": error.payload["code"], "message": error.payload["text"]}
            )
    except asyncio.CancelledError:
        await request.app.state.container.application.cancel(scope.scope_hash, run.record.run_id)
        raise
    body = adapter.message(run.record)
    commands = [e.payload["command_code"] for e in run.record.events if e.type == "action_ready"]
    if (
        commands
        and not structured
        and not run.record.interruption
        and not history_save_failure(run.record)
    ):
        body["answer"] = "".join(commands) + body["answer"]
    if run.emitter.trace:
        frame_origin(request, *settled_events(run.record)[0].values())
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
            if event is run.emitter.terminal_error:
                yield SettledDifyAdapter().encode(
                    {
                        "event": "error",
                        "status": 503,
                        "task_id": run.record.run_id,
                        "code": event.payload["code"],
                        "message": event.payload["text"],
                    }
                )
                exhausted = True
                return
            # Planned answers can replace earlier revisions. Publish their settled
            # projection once; consultation/agent answers are final event payloads.
            if incremental:
                frame = adapter.encode(event)
                if frame:
                    if structured and event.type == "completed":
                        frame_origin(request, event, *settled_events(run.record)[0].values())
                    else:
                        frame_origin(request, event)
                    yield frame
                    await run.emitter.mark_dispatched(
                        event, dispatched_action_ids=adapter.dispatched_action_ids
                    )
        if not incremental:
            settled = SettledDifyAdapter(
                structured=structured, views=run.emitter.answer_views, settings=settings
            )
            for frame in settled.iter_frames(run.record):
                if run.emitter.trace:
                    frame_origin(request, *settled_events(run.record)[0].values())
                yield settled.encode(frame)
                if structured:
                    await run.emitter.mark_dispatched(
                        dispatched_action_ids=dispatched_action_ids(frame)
                    )
    finally:
        if not exhausted:

            async def terminate():
                run.emitter.stop_delivery()
                try:
                    await request.app.state.container.application.cancel(
                        run.record.scope_key, run.record.run_id
                    )
                finally:
                    await run.emitter.disconnect()

            await asyncio.shield(terminate())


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
            frame_origin(request, event)
            yield adapter.encode(event)
            await run.emitter.mark_dispatched(event)
    finally:
        if not exhausted:
            # A generator disconnect cancels the same application run, including child tools.
            async def terminate():
                run.emitter.stop_delivery()
                try:
                    await request.app.state.container.application.cancel(
                        run.record.scope_key, run.record.run_id
                    )
                finally:
                    await run.emitter.disconnect()

            await asyncio.shield(terminate())


async def _run_snapshot(run_id, payload, request, operation):
    scope = await scope_for(payload, request)
    try:
        record = await operation(scope.scope_hash, run_id)
    except DomainError as exc:
        raise HTTPException(503, {"code": exc.code, "message": exc.message}) from exc
    if record is None:
        raise HTTPException(404, "运行不存在或不属于当前作用域")
    if scope.role == "patient" and request.app.state.container.settings.patient_history_restricted:
        return {
            "run_id": record.run_id,
            "request_id": record.request_id,
            "conversation_id": record.conversation_id,
            "status": record.confirmed_status,
            "reused": True,
            "events": [],
            "action_delivery": {},
        }
    return snapshot(record)


@router.post("/v1/runs/{run_id}/status", dependencies=[Depends(require_service_identity)])
async def run_status(run_id: str, payload: RunAccessRequest, request: Request):
    return await _run_snapshot(
        run_id, payload, request, request.app.state.container.application.accessible_run
    )


@router.post("/v1/runs/{run_id}/cancel", dependencies=[Depends(require_service_identity)])
async def cancel(run_id: str, payload: RunAccessRequest, request: Request):
    return await _run_snapshot(
        run_id, payload, request, request.app.state.container.application.cancel
    )


async def conversation_history(
    payload, request, conversation_id=None, limit=20, cursor="", *, infer_role=False
):
    scope = await scope_for(payload, request)
    container = request.app.state.container
    selector = container.application.conversations
    limit = max(1, min(limit, 100))
    ref = request.query_params.get("artifact_ref")
    try:
        if infer_role:
            scope = await selector.history_scope(scope, conversation_id)
        if scope.role == "patient" and container.settings.patient_history_restricted:
            raise HTTPException(403, "当前角色未获得历史回看权限")
        if conversation_id is None:
            return JSONResponse(
                await selector.list_page(scope, limit, cursor),
                headers={"Cache-Control": "private, no-store"},
            )
        if not conversation_id.strip():
            raise HTTPException(422, "消息查询需要 conversation_id")
        binding, turns, more = await selector.message_page(
            scope, conversation_id, limit, cursor, image=ref is not None
        )
    except DomainError as exc:
        if exc.code == "history_identity_required":
            raise HTTPException(422, {"code": exc.code, "message": exc.message}) from exc
        if exc.code in {"conversation_not_found", "conversation_binding_changed"}:
            raise HTTPException(404, "会话不存在或不属于当前作用域") from exc
        raise HTTPException(503, "会话历史暂不可用") from exc

    client = container.ai_webapi_client
    page = []
    message_id = request.query_params.get("message_id")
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
        display = turn.display or {}
        refs = display.get("report_artifacts", [])
        if refs:
            row["report_artifacts"] = refs
            # Never use the authorizations from another turn, page, or owner.
            if row["id"] == message_id and ref in refs:
                grants = (
                    await container.repository.get("chat_reports", binding.thread, turn.turn_id)
                    or {}
                )
                if ref in grants:
                    link = grants[ref]["base"]
                    if link not in row["answer"]:
                        row["answer"] += "\n" + link
                    row["report_bindings"] = {ref: grants[ref]["grant"]}
        page.append(row)
    if ref is not None:
        scope = replace(
            scope, agent_kind=binding.agent_kind, consultation_context=binding.consultation_context
        )
        try:
            image = await read_history_image(
                [row for row in page if row.get("report_bindings")],
                ref,
                message_id,
                scope,
                client,
                conversation_id,
            )
        except ReportReadUnavailable as exc:
            raise HTTPException(503, "报告图片服务暂不可用") from exc
        if image is None:
            raise HTTPException(404, "报告图片不可用")
        return Response(
            image,
            media_type="image/png",
            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        )
    historical_images(page, client.report_url)
    return JSONResponse(
        {"limit": limit, "has_more": more, "data": page},
        headers={"Cache-Control": "private, no-store"},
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
        infer_role=role is None and identity is None,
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
        infer_role=role is None and identity is None,
    )


@router.post("/v1/conversations/query", dependencies=[Depends(require_service_identity)])
async def query_conversations(payload: RunAccessRequest, request: Request, limit: int = 20):
    return await conversation_history(payload, request, limit=limit)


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
