# 创建日期：2026-12-14
# 文件功能：验证后端调用、缓存、报告探测与患者隔离。
"""Exercise the actual M1 clients with synthetic HTTP transports and no database."""

import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from meta_agent.archive.http import backend_calls, call_ids, request, stream
from meta_agent.archive.trace import RunTrace, span
from meta_agent.contracts import DomainError, TaskResult, fingerprint
from meta_agent.domains.doctors import DoctorAdapter
from meta_agent.domains.irego import IReGoWorkflow
from meta_agent.domains.rehab import RehabAdapter
from meta_agent.flows.ai_prescription.webyun import add_prescriptions
from meta_agent.flows.consultation_room.client import ConsultationClient
from meta_agent.flows.consultation_room.medical_order import run_medical_order
from meta_agent.medical_tools.adapters.platform import doctors
from meta_agent.medical_tools.gateway import MedicalToolGateway
from meta_agent.orchestration.identity import TrustedScope
from meta_agent.orchestration.resources import ResourceGrant
from meta_agent.tools.demo import attach_synthetic_scope, demo_response
from tests.helpers.identity import patient_scope
from tests.helpers.integration import context
from tests.helpers.runtime import report_response, runtime
from tests.helpers.settings import AppTestSettings
from tests.test_consultation_sessions import activate


def events(trace, name):
    assert not trace.gaps
    return [row["data"] for row in trace.records if row["type"] == name]


def gateway(handler):
    return MedicalToolGateway(
        AppTestSettings(
            dry_run=False,
            ai_webapi_base_url="https://webapi.test/api/ai/patients/tools",
            artifact_allowed_hosts=["images.example.test"],
            ai_webapi_bearer_token="private-proof",
        ),
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.parametrize("expired", [False, True])
def test_report_workflow_links_actual_network_calls_to_evidence_and_range_probe(expired):
    seen = []

    def handle(req):
        seen.append(req.method)
        if req.method == "HEAD":
            return httpx.Response(405)
        if req.method == "GET":
            assert req.headers["Range"] == "bytes=0-0"
            return httpx.Response(206, headers={"content-type": "image/png"}, content=b"hidden-png")
        endpoint = req.url.path.rsplit("/", 1)[1]
        payload = json.loads(req.content)
        assert payload["system_context"]["identity_context_token"] == "synthetic-proof-only"
        if endpoint.startswith("generate"):
            assert payload["expected_source_snapshot"]
            body = attach_synthetic_scope(report_response(payload), payload)
            body["data"]["image_url"] += "?secret=hidden-url"
            if expired:
                body["data"]["expires_at"] = "2020-01-01T00:00:00+00:00"
        else:
            body = demo_response(endpoint, payload)
        return httpx.Response(200, json=body)

    async def check():
        trace = RunTrace({"run_id": "r"}, None)
        async with runtime() as (container, _):
            ctx = context(container, scope=patient_scope("tenant", "actor"))
            ctx.backend = gateway(handle)
            try:
                with trace.bind(), span("tool", "irego.execute"):
                    result = await IReGoWorkflow(RehabAdapter())._finish(
                        SimpleNamespace(task_id="t"),
                        SimpleNamespace(need_artifact=True),
                        TaskResult(task_id="t", outputs={"session_ref": "session1"}),
                        ctx,
                    )
            finally:
                await ctx.backend.close()
        assert seen == ["POST", "POST"] + ([] if expired else ["HEAD", "GET"])
        assert trace.summary["http_attempt_count"] == len(seen)
        assert trace.summary["report_count"] == 1
        ids = [r["backend_call_id"] for r in events(trace, "http.request")]
        assert len(set(ids)) == len(ids)
        evidence = events(trace, "evidence.accepted")
        assert [row["backend_call_ids"] for row in evidence] == [[ids[0]], [ids[1]]]
        assert evidence[0]["payload"]["data"]["session"]["session_ref"] == "session1"
        facts = [r["facts"][0] for r in events(trace, "transform") if r["stage"] == "fact"]
        assert any(
            f["source_path"].endswith("/normalized_value") and f["unit"] == "m/s" for f in facts
        )
        stages = {r["stage"]: r for r in events(trace, "report.stage")}
        assert stages["analysis"]["analysis_evidence_id"] == evidence[0]["evidence_id"]
        assert stages["generation"]["generation_evidence_id"] == evidence[1]["evidence_id"]
        assert stages["availability"]["backend_call_ids"] == ids[2:]
        assert stages["availability"]["result"] == ("skipped" if expired else "ok")
        assert result.status == ("partial" if expired else "succeeded")
        if not expired:
            fallback = next(
                r for r in trace.records if r["type"] == "http.request" and r["span_id"] == ids[-1]
            )
            assert fallback["links"] == [{"rel": "fallback_of", "target_id": ids[-2]}]
        for marker in ("synthetic-proof-only", "hidden-url", "private-proof", "hidden-png"):
            assert marker not in json.dumps(trace.records)

    asyncio.run(check())


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("PATIENT_IDENTITY_PROOF_INVALID", "PATIENT_IDENTITY_PROOF_INVALID"),
        ("PATIENT_IDENTITY_MISMATCH", "PATIENT_IDENTITY_MISMATCH"),
        ("IREGO_SOURCE_CHANGED", "IREGO_SOURCE_CHANGED"),
        ("PATIENT_PRIVATE_UNVERIFIED", "http_403"),
        ("arbitrary unverified detail", "http_403"),
    ],
)
def test_unverified_error_body_cannot_become_a_public_error_code(reason, expected, caplog):
    def handler(req):
        return httpx.Response(403, json={"reason_codes": [reason]})

    async def check():
        trace = RunTrace({"run_id": "r"}, None)
        client = gateway(handler)
        try:
            with trace.bind(), pytest.raises(DomainError) as error:
                await client.resolve_patient_identity(patient_scope("tenant", "actor"))
        finally:
            await client.close()
        assert error.value.code == expected
        assert not error.value.retryable
        logged = [r.fields for r in caplog.records if hasattr(r, "fields")]
        if expected != reason:
            assert reason not in json.dumps(logged)
            assert reason not in json.dumps(trace.records)

    asyncio.run(check())


def test_foreign_patient_is_rejected_before_body_capture():
    def handle(req):
        body = demo_response("get_irego_session_analysis", json.loads(req.content))
        body["data"].update(patient_ref="foreign-patient", notes="unverified-detail")
        return httpx.Response(200, json=body)

    async def check():
        trace = RunTrace({"run_id": "r"}, None)
        async with runtime() as (container, _):
            ctx = context(container, scope=patient_scope("tenant", "actor"))
            ctx.backend = gateway(handle)
            try:
                with trace.bind(), pytest.raises(DomainError) as ex:
                    await RehabAdapter().fetch(ctx, "get_irego_session_analysis", {})
            finally:
                await ctx.backend.close()
        assert ex.value.code == "patient_scope_mismatch"
        assert events(trace, "gateway.rejected")[0]["rejection_code"] == "patient_scope_mismatch"
        assert trace.summary["http_attempt_count"] == 1
        assert events(trace, "http.response")[0]["status_code"] == 200
        assert not events(trace, "evidence.accepted")
        assert "unverified-detail" not in json.dumps(trace.records)
        assert "foreign-patient" not in json.dumps(trace.records)

    asyncio.run(check())


def test_stale_doctor_evidence_is_a_miss_and_auth_is_counted_separately():
    requests = []

    def handler(req):
        requests.append(req.method)
        if req.method == "POST":
            return httpx.Response(200, json={"code": 200, "data": {"token": "private-bearer"}})
        return httpx.Response(
            200,
            json={"code": 200, "data": [{"name": "A", "id": 42, "phone": "private-contact"}]},
        )

    async def check():
        trace = RunTrace({"run_id": "r"}, None)
        doctors.reset_token_cache()
        async with runtime() as (container, _):
            ctx = context(container)
            ctx.backend = MedicalToolGateway(
                AppTestSettings(
                    dry_run=False,
                    webyun_login_phone="13000000000",
                    webyun_login_password="private-password",
                ),
                transport=httpx.MockTransport(handler),
            )
            try:
                await ctx.repository.put(
                    "cache",
                    ctx.scope.scope_hash,
                    fingerprint(["doctors", ctx.scope.space_id]),
                    {"evidence_id": "gone"},
                    60,
                )
                with trace.bind():
                    adapter = DoctorAdapter()
                    first = await adapter.execute(SimpleNamespace(task_id="t1"), {}, ctx)
                    second = await adapter.execute(SimpleNamespace(task_id="t2"), {}, ctx)
            finally:
                await ctx.backend.close()
                doctors.reset_token_cache()
        assert requests == ["POST", "GET"]
        assert not first.outputs["cache_hit"] and second.outputs["cache_hit"]
        assert trace.summary["http_attempt_count"] == 1
        assert [x["auth"] for x in events(trace, "http.request")] == [True, False]
        cache = [e for e in events(trace, "cache.lookup") if e["cache_layer"] == "doctors.evidence"]
        assert cache[0]["stale_reason"] == "missing_evidence"
        assert not cache[0]["hit"] and cache[1]["hit"]
        assert events(trace, "evidence.accepted")[-1]["backend_call_ids"] == []
        assert "private-" not in json.dumps(trace.records)

    asyncio.run(check())


def test_clinical_http_separates_login_read_and_prescription_creation():
    def handler(req):
        if req.method == "GET":
            assert req.url.params["Phone"] == "13000000002"
            return httpx.Response(
                200,
                json={
                    "data": {"PatientDetails": {"MedicalHistory": "合成病史"}},
                    "unused": "excluded-raw-body",
                },
            )
        if req.headers.get("X-Phone-Number"):
            return httpx.Response(200, json={"result": "excluded-creation-body"})
        return httpx.Response(200, json={"token": "excluded-login-token"})

    async def check():
        async with runtime() as (c, backend):
            grant = ResourceGrant(
                tenant_id="tenant",
                role="clinician",
                user="doctor",
                client_id="primary",
                consultation_id="visit",
                patient_ref="subject",
                patient_phone="13000000002",
                requester_phone="13000000001",
                capabilities={
                    "clinical.order",
                    "clinical.prescription",
                    "clinical.prescription.create",
                },
                expires_at=int(time.time()) + 300,
            )
            scope = TrustedScope(
                "tenant",
                "doctor",
                role="clinician",
                agent_kind="consultation_room",
                consultation_id="visit",
                resource_grant=grant,
            )
            ctx = context(c, "合成医嘱", scope=scope)
            model = activate(c, ["【主诉】示例【诊断】示例【处理】示例"])
            trace = RunTrace({"run_id": ctx.record.run_id}, None)
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
                backend.client = http
                with trace.bind():
                    await run_medical_order(ctx, ctx.query, model)
                    await add_prescriptions(
                        ctx,
                        ConsultationClient(ctx, "clinical.prescription"),
                        "excluded-login-token",
                        "13000000001",
                        [{"Type": 2}],
                    )
            requests = events(trace, "http.request")
            assert [(r["route_template"], r["auth"]) for r in requests] == [
                ("consultation.login", True),
                ("clinical.order.medical_order_medical", False),
                ("clinical.prescription.create", False),
            ]
            evidence = next(
                e for e in events(trace, "transform") if e["stage"] == "clinical_evidence"
            )
            assert evidence["backend_call_ids"] == [requests[1]["backend_call_id"]]
            saved = await c.repository.evidence(ctx.scope.scope_hash, evidence["evidence_id"])
            assert "excluded-raw-body" in saved.payload["body"]
            assert "合成病史" in events(trace, "model.input")[0]["messages"][0]["content"]
            stored = json.dumps(trace.records)
            assert all(s not in stored for s in ("excluded-", "13000000001", "13000000002"))

    asyncio.run(check())


def test_partial_stream_keeps_read_boundary_and_closes_once():
    class Body(httpx.AsyncByteStream):
        reads = 0
        closes = 0

        async def __aiter__(self):
            self.reads += 1
            yield b"first"
            self.reads += 1
            yield b"second"

        async def aclose(self):
            self.closes += 1

    async def check():
        trace = RunTrace({"run_id": "r"}, None)
        body = Body()
        transport = httpx.MockTransport(lambda _: httpx.Response(200, stream=body))
        async with httpx.AsyncClient(transport=transport) as client:
            with trace.bind(), pytest.raises(asyncio.CancelledError):
                async with stream(client, "kb.search", "GET", "https://kb.test") as resp:
                    async for _ in resp.aiter_bytes():
                        raise asyncio.CancelledError
        assert body.reads == body.closes == 1
        result = events(trace, "http.response")[0]
        assert not result["read_complete"] and result["bytes_read"] == 5
        assert events(trace, "span.end")[0]["status"] == "cancelled"
        assert "first" not in json.dumps(trace.records)

    asyncio.run(check())


def test_login_and_concurrent_groups_are_not_mixed():
    async def check():
        trace = RunTrace({"run_id": "r"}, None)

        async def handler(req):
            await asyncio.sleep(0)
            return httpx.Response(200, json={"anything": "sensitive-return"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:

            async def query(i):
                with backend_calls() as ids:
                    response = await request(
                        client,
                        "login" if not i else "detail",
                        "post",
                        "https://kb.test",
                        json={"phone": "sensitive-request"},
                        auth=not i,
                    )
                    assert response.json()["anything"] == "sensitive-return"
                    assert call_ids() == ids
                return ids

            with trace.bind(), backend_calls() as all_ids:
                groups = await asyncio.gather(query(0), query(1), query(2))
                assert len(all_ids) == 3
                assert all(len(ids) == 1 for ids in groups)
                assert len({ids[0] for ids in groups}) == 3
        assert not call_ids()
        assert trace.summary["http_attempt_count"] == 2
        assert "sensitive-" not in json.dumps(trace.records)

    asyncio.run(check())
