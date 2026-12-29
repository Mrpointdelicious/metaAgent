"""患者本人穿戴数据工具的参数、授权及同一 Agent 按需读取自述。"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage
from pydantic import ValidationError

from meta_agent.agent.schemas import WearableMetricsArgs, WearableSummaryArgs
from meta_agent.agent.tools import TOOL_SPECS, tool_allowed
from meta_agent.orchestration.capabilities import denial
from meta_agent.roles import ROLE_AGENTS, WEARABLE_TOOLS
from tests.helpers.memory_identity import bound_patient
from tests.helpers.runtime import runtime
from tests.helpers.settings import AppTestSettings
from tests.test_patient_health_memory import HABIT, S, recall_activity, save, talk
from tests.test_single_agent import tool_call


@pytest.mark.parametrize("name", sorted(WEARABLE_TOOLS))
def test_only_bound_self_in_ordinary_patient_chat(name):
    settings = AppTestSettings(patient_memory_enabled=False, patient_identity_require_token=False)
    unsigned = replace(
        S,
        identity_context_token="",
        verified_patient_self=False,
        allow_unsigned_patient_identity=True,
    )
    assert denial(S, settings, name) is None
    assert denial(unsigned, settings, name) is None
    assert denial(unsigned, AppTestSettings(patient_identity_require_token=True), name)
    assert denial(S, settings, name, excluded={name})
    assert denial(replace(S, allowed_tools=frozenset()), settings, name)
    for role in ("student", "clinician", "operator"):
        assert name not in ROLE_AGENTS.for_role(role).tools
    ctx = SimpleNamespace(scope=S, settings=settings, record=SimpleNamespace(metrics={}))
    assert tool_allowed(ctx, name)
    ctx.record.metrics["branch"] = "consultation"
    assert not tool_allowed(ctx, name)
    for scope in (
        replace(S, role="clinician"),
        replace(S, patient_entry=False),
        replace(S, patient_ref=None),
        replace(S, agent_kind="consultation"),
        replace(S, consultation_id="visit"),
        bound_patient(S, actor_role="student"),
        bound_patient(S, doctor_delegation={"visit": "visit"}),
    ):
        assert denial(scope, settings, name)
        assert denial(scope, settings.model_copy(update={"disable_capability_policy": True}), name)
    with pytest.raises(ValidationError):
        TOOL_SPECS[name][0].model_validate({"patient_id": "other"})


def test_wearable_dates_and_metrics():
    assert WearableSummaryArgs().period == "day"
    with pytest.raises(ValidationError):
        WearableSummaryArgs(date="2026-02-30")
    args = WearableMetricsArgs(
        metrics=["steps", "sleep", "steps"], start_date="2026-01-01", end_date="2026-01-31"
    )
    assert args.metrics == ["steps", "sleep"]
    for overrides in (
        {"metrics": []},
        {"metrics": ["unknown"]},
        {"granularity": "hour"},
        {"provider": "other"},
        {"start_date": "2026-01-01"},
        {"start_date": "20260101", "end_date": "2026-01-02"},
        {"start_date": "2026-01-01", "end_date": "2026-02-01"},
        {"start_date": "2026-01-02", "end_date": "2026-01-01"},
    ):
        with pytest.raises(ValidationError):
            WearableMetricsArgs.model_validate({"metrics": ["steps"], **overrides})


def test_main_agent_can_read_wearable_then_recall_routine():
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, backend):
            await talk(c, HABIT, "seed", save(HABIT))
            name = "get_wearable_health_metrics"
            backend.overrides[name] = {
                "tool_name": name,
                "contract_version": "2.0.0",
                "request_id": "synthetic",
                "status": "success",
                "meta": {},
                "data": {
                    "days_with_data": 1,
                    "requested_days": 7,
                    "items": [{"date": "2026-12-01", "values": {"steps": 4628}}],
                },
            }
            model = await talk(
                c,
                "看看我最近七天的华为手表步数，结合我的锻炼习惯给些建议",
                "wearable",
                tool_call(name, {"metrics": ["steps"]}),
                recall_activity(memory_only=False),
            )
            assert WEARABLE_TOOLS.issubset(model.seen_tools[0])
            assert "缺测不当作零" in model.seen[0][0].content
            (payload,) = (p for n, p in backend.calls if n == name)
            assert payload["system_context"]["patient_identity"] == S.patient_identity.model_dump()
            assert payload["metrics"] == ["steps"]
            assert HABIT in model.seen[-1][0].content
            assert any(
                isinstance(m, ToolMessage) and m.name == name and "4628" in m.content
                for m in model.seen[-1]
            )

    asyncio.run(check())
