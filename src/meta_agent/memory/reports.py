"""
创建日期：2026-12-03
文件功能：从中台归档读取当前获准的报告版本和页块观测值。
"""

import json
from datetime import date
from typing import Annotated, Literal, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, ValidationError, model_validator

from meta_agent.archive.http import call_ids, collect_backend_calls, stream
from meta_agent.archive.trace import capture
from meta_agent.contracts import fingerprint, utcnow
from meta_agent.memory.health import HealthItem, Topic
from meta_agent.memory.schemas import PreferenceError

ReportRef = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_:.\-]{1,191}$")]
BlockRef = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_:.\-]{1,128}$")]


class ReportLocator(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    report_ref: ReportRef
    page_no: int | None = Field(default=None, ge=1, strict=True)
    block_ref: BlockRef | None = None

    @model_validator(mode="after")
    def complete_block(self) -> Self:
        if (self.page_no is None) != (self.block_ref is None):
            raise ValueError("incomplete_report_locator")
        return self


class ChartPoint(BaseModel):
    page_no: int = Field(ge=1, strict=True)
    block_ref: BlockRef
    observed_on: date | None
    value: Annotated[FiniteFloat, Field(strict=True)] | None
    unit: str | None = Field(max_length=24)
    quality: Literal["readable", "unreadable", "missing"]

    @model_validator(mode="after")
    def available_value(self) -> Self:
        if (self.quality == "readable") != (self.value is not None):
            raise ValueError("inconsistent_report_value")
        return self


class AuthorizedReport(BaseModel):
    authorized: Literal[True]
    state: Literal["active"]
    patient_ref: str
    scope_fingerprint: str
    report_ref: ReportRef
    revision: int = Field(ge=1, strict=True)
    source_snapshot: str = Field(pattern=r"^[a-f0-9]{64}$")
    topic: Topic
    points: list[ChartPoint] = Field(max_length=128)

    def handle(self, ctx, locator):
        return fingerprint(
            [
                ctx.record.run_id,
                ctx.scope.scope_hash,
                locator.model_dump(),
                self.revision,
                self.source_snapshot,
            ]
        )

    def reference(self, locator, ctx):
        return HealthItem(
            "report_link",
            self.topic,
            fingerprint([locator.model_dump(), self.revision, self.source_snapshot]),
            self.report_ref,
            report_revision=self.revision,
            source_snapshot=self.source_snapshot,
            page_no=locator.page_no,
            block_ref=locator.block_ref,
            confirmed_at=utcnow(),
            confirmation_ref=ctx.record.run_id,
        )


class PlatformReportReader:
    def __init__(self, client: httpx.AsyncClient, url):
        endpoint = httpx.URL(str(url))
        if (
            endpoint.scheme != "https"
            and not (
                endpoint.scheme == "http" and endpoint.host in {"127.0.0.1", "::1", "localhost"}
            )
            or endpoint.userinfo
            or endpoint.fragment
        ):
            raise ValueError("报告回源地址需要 HTTPS 或本机回环 HTTP")
        self.client, self.url = client, endpoint

    @collect_backend_calls
    async def read(self, ctx, locator):
        try:
            report = await self._read(ctx, locator)
        except PreferenceError:
            capture(
                "memory.report_lookup",
                result="unavailable",
                backend_call_ids=call_ids(),
                _state="metadata_only",
                _reason="restricted_memory",
            )
            raise
        capture(
            "memory.report_lookup",
            authorized=True,
            report_ref=report.report_ref,
            revision=report.revision,
            backend_call_ids=call_ids(),
            _state="metadata_only",
            _reason="restricted_memory",
        )
        return report

    async def _read(self, ctx, locator):
        scope = ctx.scope
        if not (scope.has_patient and scope.identity_context_token and scope.health_memory_consent):
            raise PreferenceError("report_unavailable")
        payload = scope.patient_payload(
            locator.model_dump(exclude_none=True), ctx.record.conversation_id
        )
        payload.update(
            tenant_id=scope.tenant_id,
            client_id=scope.client_id,
            scope_fingerprint=scope.scope_fingerprint,
        )
        try:
            async with stream(
                self.client,
                "memory.report_lookup",
                "POST",
                self.url,
                json=payload,
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise PreferenceError("report_unavailable")
                raw = bytearray()
                async for part in response.aiter_bytes():
                    raw.extend(part)
                    if len(raw) > 65536:
                        raise PreferenceError("report_unavailable")
                body = json.loads(raw)
                if not isinstance(body, dict) or body.get("authorized") is not True:
                    raise PreferenceError("report_unavailable")
                report = AuthorizedReport.model_validate(body)
        except (httpx.HTTPError, ValueError, ValidationError):
            raise PreferenceError("report_unavailable") from None
        if (
            report.patient_ref != scope.patient_ref
            or report.scope_fingerprint != scope.scope_fingerprint
            or report.report_ref != locator.report_ref
        ):
            raise PreferenceError("report_unavailable")
        if locator.page_no is not None:
            points = [
                p
                for p in report.points
                if (p.page_no, p.block_ref) == (locator.page_no, locator.block_ref)
            ]
            if not points:
                raise PreferenceError("report_unavailable")
            report = report.model_copy(update={"points": points})
        return report
