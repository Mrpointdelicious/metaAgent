# 创建日期：2026-12-14
# 文件功能：观察业务请求及响应消费并关联授权证据。
"""Collect HTTP attempts at call sites without reading ahead or capturing raw responses."""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from functools import wraps
from time import monotonic_ns

import httpx

from meta_agent.archive.trace import active, capture, span

# A task owns its innermost list. Child operations also add to their parent's batch.
_groups: ContextVar[tuple[list[str], ...]] = ContextVar("archive_backend_calls", default=())


def _media_type(response: httpx.Response) -> str | None:
    # An upstream can put arbitrary text in a header. Keep only known media types.
    value = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if not value:
        return None
    if value in {
        "application/json",
        "application/problem+json",
        "application/octet-stream",
        "application/pdf",
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "image/svg+xml",
        "text/plain",
        "text/html",
    }:
        return value
    return "image/other" if value.startswith("image/") else "other"


@contextmanager
def backend_calls() -> Iterator[list[str]]:
    ids: list[str] = []
    if not active():
        yield ids
        return
    token = _groups.set((*_groups.get(), ids))
    try:
        yield ids
    finally:
        _groups.reset(token)


def call_ids() -> list[str]:
    groups = _groups.get()
    return list(groups[-1]) if groups else []


def accepted_evidence(
    evidence, *, cache_hit=False, scoped=False, backend_call_ids=None
) -> int | None:
    """Only invoked by a domain after validating the envelope, scope and record."""
    if not active():
        return
    payload = evidence.payload
    if evidence.tool_name == "get_patient_profile":
        # 原始响应仍归原证据保存，M2 只接收档案白名单中的字段。
        from meta_agent.domains.patient_basic import from_profile_tool

        try:
            projected = from_profile_tool(payload)
        except Exception:
            return capture(
                "evidence.accepted",
                evidence_id=evidence.evidence_id,
                endpoint=evidence.tool_name,
                _state="unavailable",
                _reason="profile_projection_failed",
            )
        payload = {
            "status": payload.get("status"),
            "data": {"profile": projected.facts},
        }
        scoped = True
    return capture(
        "evidence.accepted",
        evidence_id=evidence.evidence_id,
        endpoint=evidence.tool_name,
        source_version=evidence.source_version,
        backend_call_ids=[]
        if cache_hit
        else (call_ids() if backend_call_ids is None else backend_call_ids),
        cache_hit=cache_hit,
        payload=payload,
        business_status=evidence.payload.get("status"),
        _state="scoped" if scoped else "full",
        _reason="authorized_projection" if scoped else None,
    )


def collect_backend_calls(func):
    """Scope one fetch through its verification and save_evidence, including nested I/O."""

    @wraps(func)
    async def wrapper(*args, **kwargs):
        with backend_calls():
            return await func(*args, **kwargs)

    return wrapper


def business_args(payload: dict) -> dict:
    # Identity is added by trusted adapters. Never pass the envelope to the queue.
    return {
        k: v
        for k, v in payload.items()
        if k
        not in {
            "system_context",
            "user",
            "patient_identity",
            "identity_context_token",
            "access_token",
            "token",
            "authorization",
            "password",
            "apikey",
            "apitoken",
        }
    }


class _ObservedBody(httpx.AsyncByteStream):
    """Count wire bytes at iteration time, preserving the original stream's lifecycle."""

    def __init__(self, source: httpx.AsyncByteStream):
        self.source = source
        self.bytes_read = 0
        self.complete = False

    async def __aiter__(self):
        async for chunk in self.source:
            self.bytes_read += len(chunk)
            yield chunk
        self.complete = True

    async def aclose(self):
        await self.source.aclose()


@asynccontextmanager
async def stream(
    client: httpx.AsyncClient,
    route: str,
    method: str,
    url,
    *,
    auth: bool = False,
    projected: dict | None = None,
    fallback_of: str | None = None,
    **kwargs,
) -> AsyncIterator[httpx.Response]:
    """One send on the client's existing connection pool. route is a static logical name.

    Only the explicit projection is eligible for capture. Never log url, headers, raw
    response, exception text or unprojected kwargs. Reuse original timeout and read limits.
    All traced production clients disable redirects.
    """
    if not active():
        async with client.stream(method, url, **kwargs) as response:
            yield response
        return

    with span("http", route, auth=auth) as attempt:
        if fallback_of:
            attempt.link("fallback_of", fallback_of)
        for ids in _groups.get():
            ids.append(attempt.id)
        request = dict(
            backend_call_id=attempt.id, method=method.upper(), route_template=route, auth=auth
        )
        if not auth and projected is not None:
            request["request_payload"] = projected
            capture("http.request", **request, _state="scoped", _reason="business_fields")
        else:
            capture("http.request", **request, _state="metadata_only", _reason="restricted")
        result = dict(
            backend_call_id=attempt.id,
            auth=auth,
            headers_received=False,
            bytes_read=0,
            read_complete=False,
        )
        started = monotonic_ns()
        body = None
        try:
            async with client.stream(method, url, **kwargs) as response:
                result.update(
                    status_code=response.status_code,
                    headers_received=True,
                    headers_us=(monotonic_ns() - started) // 1000,
                    media_type=_media_type(response),
                )
                if response.is_stream_consumed:
                    # MockTransport may hand us a fully buffered response.
                    try:
                        result.update(bytes_read=len(response.content), read_complete=True)
                    except httpx.ResponseNotRead:
                        result.update(bytes_read=None, read_complete=None)
                elif isinstance(response.stream, httpx.AsyncByteStream):
                    body = _ObservedBody(response.stream)
                    response.stream = body
                if response.status_code >= 400:
                    attempt.status = "error"
                yield response
        except BaseException as exc:
            result["error_type"] = type(exc).__name__
            if isinstance(exc, httpx.TimeoutException):
                attempt.status = "timeout"
            raise
        finally:
            if body is not None:
                result.update(
                    bytes_read=body.bytes_read,
                    read_complete=body.complete or method.upper() == "HEAD",
                )
            capture("http.response", **result, _state="metadata_only", _reason="await_validation")


async def request(client, route, method, url, *, auth=False, projected=None, **kwargs):
    """Preserve buffered reads, sharing the same observation point as streaming clients."""
    if not active() or not hasattr(client, "stream"):
        return await getattr(client, method.lower())(url, **kwargs)
    async with stream(
        client, route, method, url, auth=auth, projected=projected, **kwargs
    ) as response:
        await response.aread()
        return response
