"""
创建日期：2026-12-25
文件功能：用合成工具响应验证共享报告、原始授权、设备承接和解读交付。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from meta_agent.agent.tools import invoke_tool
from meta_agent.contracts import TaskResult
from meta_agent.domains.irego import IReGoWorkflow
from meta_agent.domains.rehab import RehabAdapter, is_shared_report_url, long_lived_report_url
from tests.helpers.integration import context
from tests.helpers.runtime import answers, report_response, request, runtime
from tests.helpers.settings import AppTestSettings
from tests.test_patient_memory import SCOPE, activate
from tests.test_patient_report_delivery import EXPLANATION, SETTINGS, _prepare
from tests.test_single_agent import tool_call

REF = "irego_scope_v2_" + "a" * 64
GRANT = "patient_artifact_v2.synthetic." + "b" * 43
HOST = "images.example.test"
BASE = f"https://{HOST}/api/ai/"
SIGNED = f"{BASE}patients/report-artifacts/{REF}/content?access_grant={GRANT}"
SHARED = f"{BASE}shared-reports/{REF}/content"
MARKED = SHARED + "?access_grant=longterm"
FUTURE = "2099-01-01T00:00:00+00:00"
EXPIRED = "2020-01-01T00:00:00+00:00"


@pytest.mark.parametrize("prefix", ["api", "aiwebapi"])
def test_shared_url_preserves_origin_prefix_and_reference(prefix):
    settings = AppTestSettings(ai_webapi_base_url=BASE + "patients/tools")
    for url in (SIGNED, SHARED, MARKED):
        original = url.replace("/api/", f"/{prefix}/")
        result = long_lived_report_url(original, REF, settings=settings)
        assert result == MARKED.replace("/api/", f"/{prefix}/")
        assert is_shared_report_url(result, REF, settings=settings)
        assert GRANT not in result
    assert is_shared_report_url(SHARED, REF)
    assert not is_shared_report_url(SIGNED, REF)


@pytest.mark.parametrize(
    "url",
    [
        SIGNED.replace(REF, "irego_scope_v2_" + "c" * 64),
        SIGNED.replace(REF, "invalid"),
        SIGNED.replace(HOST, "other.example.test"),
        SIGNED.replace(HOST, "user@" + HOST),
        SIGNED.replace(HOST, HOST + ":65536"),
        SIGNED.replace("/api/", "/anything/api/"),
        SIGNED.replace("https:", "file:"),
        SIGNED.replace("/content", "/other"),
        SIGNED.split("?")[0],
        SIGNED.replace(GRANT, "longterm"),
        SIGNED + "&access_grant=again",
        SIGNED + "#fragment",
        MARKED + "&access_token=other",
        SHARED.replace(HOST, "other.example.test"),
        SHARED.replace(REF, "irego_scope_v2_" + "d" * 64),
        SHARED + "?access_grant=" + GRANT,
        SHARED + "\n",
    ],
)
def test_unrelated_or_ambiguous_urls_are_not_promoted(url):
    settings = AppTestSettings(artifact_allowed_hosts=[HOST])
    assert not is_shared_report_url(url, REF, settings=settings)
    assert long_lived_report_url(url, REF, settings=settings) == url


@pytest.mark.parametrize(
    ("url", "expiry", "availability", "expected", "expires_at"),
    [
        (SIGNED, EXPIRED, [], None, None),
        (SHARED, EXPIRED, [], None, None),
        (SIGNED, FUTURE, [False], None, None),
        (SIGNED, FUTURE, [True, False], SIGNED, FUTURE),
        (SIGNED, FUTURE, [True, True], MARKED, None),
        (SHARED, None, [True], MARKED, None),
        (MARKED, None, [True], MARKED, None),
        (BASE + "report.png", FUTURE, [True], BASE + "report.png", FUTURE),
    ],
)
def test_agent_verifies_original_authorization_before_sharing(
    url, expiry, availability, expected, expires_at
):
    async def check():
        async with runtime(**SETTINGS, artifact_allowed_hosts=[HOST]) as (c, backend):
            _, report, args = _prepare(backend)
            backend.overrides[report]["data"].update(
                artifact_ref=REF, image_url=url, expires_at=expiry
            )
            backend.artifact_available = AsyncMock(side_effect=availability)
            ctx = context(c, scope=SCOPE)
            body = await invoke_tool(ctx, report, args)
            assert GRANT not in str(body)
            probes = [call.args[0] for call in backend.artifact_available.await_args_list]
            assert probes == [url, MARKED][: len(availability)]
            result = next(iter(ctx.record.results.values()))
            if expected is None:
                assert result.code == "artifact_unavailable"
                assert not ctx.artifact_refs and not result.outputs.get("artifact")
            else:
                assert ctx.artifact_refs == {(REF, expected)}
                assert result.outputs["artifact"]["expires_at"] == expires_at

    asyncio.run(check())


@pytest.mark.parametrize("workflow", ["irego", "rehab"])
def test_fixed_workflows_use_the_same_checked_artifact(workflow):
    async def check():
        async with runtime(artifact_allowed_hosts=[HOST]) as (c, backend):
            payload = report_response({})
            payload["data"].update(artifact_ref=REF, image_url=SIGNED)
            backend.overrides[payload["tool_name"]] = payload
            ctx = context(c, scope=SCOPE)
            task = SimpleNamespace(
                task_id="t", capability="rehab.single_report", effect="prepare_artifact"
            )
            args = {"session_ref": "session1"}
            if workflow == "irego":
                result = await IReGoWorkflow(RehabAdapter())._finish(
                    task,
                    SimpleNamespace(need_artifact=True),
                    TaskResult(task_id="t", outputs=args),
                    ctx,
                )
            else:
                result = await RehabAdapter().execute(task, args, ctx)
            assert result.outputs["artifact"]["url"] == MARKED
            assert result.outputs["artifact"]["expires_at"] is None

    asyncio.run(check())


@pytest.mark.parametrize(
    ("domain", "label"),
    [
        ("irego", "下肢机器人"),
        ("iretour", "智能步道"),
        ("irecog", "认知训练"),
        ("assessment", "量表"),
    ],
)
def test_followup_prompt_and_single_device_delivery(domain, label):
    """脚本模型验证上一轮可见、提示词和工具链，模型自主选路需另做实测。"""

    async def check():
        async with runtime(**SETTINGS, artifact_allowed_hosts=[HOST]) as (c, backend):
            analysis, report, args = _prepare(backend, domain)
            backend.overrides[report]["data"].update(
                artifact_ref=REF, image_url=SHARED, expires_at=None
            )
            model = activate(
                c,
                [
                    tool_call(analysis, {"selector": "latest_usable"}),
                    AIMessage(f"已查到{label}记录。"),
                    tool_call(report, {**args, "delivery": "generate_and_interpret"}, "turn2"),
                    AIMessage(EXPLANATION),
                ],
            )
            await c.application.execute(request(f"查询最新的{label}记录", scope=SCOPE))
            run = await c.application.execute(request("生成最新的报表并解读", "r2", scope=SCOPE))
            prompt = model.seen[2][0].content
            assert "沿用上一轮明确的设备或数据类型" in prompt and "先问要哪类报表" in prompt
            assert analysis in prompt and report in prompt and "generate_and_interpret" in prompt
            assert f"已查到{label}记录" in str(model.seen[2][1:])
            assert [name for name, _ in backend.calls if name.startswith("generate_")] == [report]
            assert answers(run.record) == f"[Cweb]{MARKED}[Answer:]{EXPLANATION}"
            assert REF not in str(model.seen[-1])

    asyncio.run(check())
