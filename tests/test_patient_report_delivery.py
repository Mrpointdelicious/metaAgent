"""普通患者报告按需出图和解读，末次模型只接收本次报告正文。"""

import asyncio
from dataclasses import replace

import pytest
from langchain_core.messages import AIMessage

from meta_agent.agent.tools import TOOL_SPECS, invoke_tool
from tests.helpers.integration import context
from tests.helpers.runtime import answers, request, runtime
from tests.test_patient_memory import SCOPE, activate
from tests.test_single_agent import tool_call

IMAGE = "https://images.example.test/report.png?access_grant=fresh"
SHARED_IMAGE = (
    "https://images.example.test/api/ai/shared-reports/artifact-private/content?access_grant=longterm"
)
REPORT_TEXT = "本次训练时长为十五分钟。"
EXPLANATION = "这份报告显示您训练了十五分钟。"
SETTINGS = dict(
    iretour_reports_enabled=True,
    irecog_reports_enabled=True,
    assessment_reports_enabled=True,
    patient_history_restricted=True,
)


def _prepare(backend, domain="irego", trend=False, *, with_text=True):
    assessment = domain == "assessment"
    row = (
        {"assessment_ref": "assessment_a_v1_example"}
        if assessment
        else {"session_ref": f"{domain}_s_v2_example"}
    )
    if trend:
        analysis = f"get_{domain}_longitudinal_analysis"
        report = f"generate_{domain}_longitudinal_report"
    elif assessment:
        analysis, report = "get_assessment_result_analysis", "generate_assessment_single_report"
    else:
        analysis, report = (
            f"get_{domain}_session_analysis",
            f"generate_{domain}_single_session_report",
        )

    details = {"source_snapshot": "snapshot-private", "details": "raw-measurements-private"}
    if assessment:
        details["records"] = [row]
    elif domain == "irecog":
        details["sessions"] = [row]
    else:
        details["session"] = row
    artifact = {
        "artifact_ref": "artifact-private",
        "source_snapshot": "snapshot-private",
        "image_url": IMAGE,
        "expires_at": "2099-01-01T00:00:00+00:00",
        "details": "generation-details-private",
    }
    if with_text:
        artifact["report_text"] = REPORT_TEXT
    for name, status, data in ((analysis, "success", details), (report, "available", artifact)):
        backend.overrides[name] = {
            "tool_name": name,
            "contract_version": "2.0.0",
            "request_id": "synthetic",
            "status": status,
            "meta": {},
            "data": data,
        }
    return analysis, report, {"report_count": 4} if trend else row


@pytest.mark.parametrize("domain", ["irego", "iretour", "irecog", "assessment"])
@pytest.mark.parametrize("trend", [False, True], ids=["single", "trend"])
@pytest.mark.parametrize("interpret", [False, True], ids=["generate", "generate_and_interpret"])
def test_delivery_only_uses_the_verified_report(domain, trend, interpret):
    async def check():
        async with runtime(**SETTINGS) as (c, backend):
            analysis, report, args = _prepare(backend, domain, trend, with_text=interpret)
            assert TOOL_SPECS[report][0].model_validate(args).delivery == "generate"
            if interpret:
                args["delivery"] = "generate_and_interpret"
            elif trend:
                args["delivery"] = "generate"
            model = activate(c, [tool_call(report, args), AIMessage(EXPLANATION)])
            # 同一句承接追问下，两种交付方式只由 Agent 的工具参数决定。
            req = request("那就按刚才说的来吧", scope=SCOPE)
            run = await c.application.execute(req)
            assert run.record.status == "succeeded"
            assert "generate_and_interpret" in model.seen[0][0].content
            calls = [
                (name, payload) for name, payload in backend.calls if name in {analysis, report}
            ]
            assert [name for name, _ in calls] == [analysis, report]
            assert all("delivery" not in payload for _, payload in backend.calls)
            assert "include_report_text" not in calls[0][1]
            generation = calls[1][1]
            assert generation["expected_source_snapshot"] == "snapshot-private"
            answer = answers(run.record)
            assert answer.startswith(f"[Cweb]{SHARED_IMAGE}[Answer:]")
            if interpret:
                assert generation["include_report_text"] is True
                assert len(model.seen) == 2
                prompt = str(model.seen[-1])
                assert REPORT_TEXT in prompt
                assert "images.example.test" not in prompt and "-private" not in prompt
                assert answer.endswith("[Answer:]" + EXPLANATION)
            else:
                assert "include_report_text" not in generation
                assert len(model.seen) == 1
                assert "已生成" in answer and EXPLANATION not in answer
            replay = await c.application.execute(req)
            assert replay.reused and answers(replay.record) == answer
            assert backend.started[report] == 1

    asyncio.run(check())


@pytest.mark.parametrize("with_text", [False, True], ids=["missing_text", "model_error"])
def test_interpretation_failure_preserves_the_picture(with_text):
    async def check():
        async with runtime(**SETTINGS) as (c, backend):
            _, report, args = _prepare(backend, with_text=with_text)

            def replies():
                yield tool_call(report, {**args, "delivery": "generate_and_interpret"})
                raise RuntimeError("private model error")

            model = activate(c, replies())
            run = await c.application.execute(request("生成报告并解读", scope=SCOPE))
            assert run.record.status == "partial"
            assert len(model.seen) == (2 if with_text else 1)
            text = answers(run.record)
            assert text.startswith(f"[Cweb]{SHARED_IMAGE}[Answer:]") and "解读" in text
            assert "private model error" not in text and backend.started[report] == 1

    asyncio.run(check())


def test_generated_report_rejects_second_generation_and_keeps_picture():
    async def check():
        async with runtime(**SETTINGS) as (c, backend):
            _, report, args = _prepare(backend)
            call = {**args, "delivery": "generate_and_interpret"}
            activate(c, [tool_call(report, call, "first"), tool_call(report, call, "second")])
            run = await c.application.execute(request("生成报告并解读", scope=SCOPE))
            assert run.record.status == "partial"
            assert answers(run.record).startswith(f"[Cweb]{SHARED_IMAGE}[Answer:]")
            assert backend.started[report] == 1

    asyncio.run(check())


def test_outside_ordinary_patient_chat_cannot_request_interpretation():
    async def check():
        async with runtime(**SETTINGS) as (c, backend):
            _, report, args = _prepare(backend)
            ctx = context(c, scope=replace(SCOPE, patient_entry=False))
            result = await invoke_tool(ctx, report, {**args, "delivery": "generate_and_interpret"})
            assert all("include_report_text" not in payload for _, payload in backend.calls)
            assert REPORT_TEXT not in str(result)

    asyncio.run(check())


def test_changed_report_snapshot_never_enters_interpretation_or_picture_delivery():
    async def check():
        async with runtime(**SETTINGS) as (c, backend):
            _, report, args = _prepare(backend)
            backend.overrides[report]["data"]["source_snapshot"] = "different-version"
            ctx = context(c, scope=SCOPE)
            body = await invoke_tool(ctx, report, {**args, "delivery": "generate_and_interpret"})
            assert body["code"] == "record_mismatch"
            assert not ctx.artifact_refs and REPORT_TEXT not in str(body)

    asyncio.run(check())
