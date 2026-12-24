"""量表的出图意图由 Agent 选择，服务端不能从措辞补生成或重选记录。"""

import asyncio

import pytest
from langchain_core.messages import AIMessage

from tests.helpers.runtime import answers, request, runtime
from tests.test_patient_memory import SCOPE, activate
from tests.test_single_agent import tool_call


@pytest.mark.parametrize(
    "query",
    ["帮我看看量表报告，不要生成图片", "生成最新的量表报表，算了，先不做了"],
)
def test_assessment_wording_without_generation_call_never_creates_a_report(query):
    async def check():
        async with runtime(assessment_reports_enabled=True) as (c, backend):
            activate(c, [AIMessage("这次不生成图片。")])
            run = await c.application.execute(request(query, scope=SCOPE))
            assert not any("assessment" in name for name, _ in backend.calls)
            assert "这次不生成图片。" in answers(run.record)
            assert "[Cweb]" not in answers(run.record)

    asyncio.run(check())


@pytest.mark.parametrize("enabled", [True, False])
def test_failed_or_disabled_assessment_does_not_retry_with_another_record(enabled):
    async def check():
        async with runtime(assessment_reports_enabled=enabled) as (c, backend):
            analysis = "get_assessment_result_analysis"
            report = "generate_assessment_single_report"
            ref = "assessment_a_v1_selected"
            backend.overrides[analysis] = {
                "tool_name": analysis,
                "contract_version": "2.0.0",
                "request_id": "synthetic",
                "status": "unavailable",
                "meta": {},
                "data": None,
            }
            model = activate(
                c,
                [
                    tool_call(
                        report, {"assessment_ref": ref, "delivery": "generate_and_interpret"}
                    ),
                    AIMessage("当前无法生成这份报告。"),
                ],
            )
            run = await c.application.execute(request("生成量表报告并解读", scope=SCOPE))
            assert (report in model.seen_tools[0]) == enabled
            calls = [args for name, args in backend.calls if name == analysis]
            assert [args["assessment_ref"] for args in calls] == ([ref] if enabled else [])
            assert report not in backend.started
            assert "[Cweb]" not in answers(run.record)

    asyncio.run(check())
