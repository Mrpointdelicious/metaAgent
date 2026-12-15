"""
创建日期：2026-12-03
文件功能：验证患者聊天中的自述确认、授权隔离和报告回源。
"""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import ValidationError

from meta_agent.contracts import ConversationState
from meta_agent.memory.context import project_preference_history
from meta_agent.memory.health import (
    HEALTH_TOOL,
    HealthArgs,
    HealthScope,
    patient_statement,
    wants_report,
)
from meta_agent.memory.mysql import project_pool
from meta_agent.memory.reports import PlatformReportReader, ReportLocator
from meta_agent.memory.schemas import PreferenceError
from meta_agent.tools.demo import demo_response
from tests.helpers.identity import patient_scope
from tests.helpers.runtime import request, runtime
from tests.helpers.settings import AppTestSettings
from tests.test_patient_memory import activate, tool_call

SCOPE = replace(patient_scope("tenant", "account"), health_memory_consent=True)
STATEMENT = "我小时候被告知对花生过敏"


def claim(kind="allergy", statement=STATEMENT, **fields):
    return {"content": {"kind": kind, "statement": statement, **fields}}


def consent(backend, value=True):
    def resolve(payload):
        body = demo_response("resolve_patient_identity", payload)
        body["data"]["health_memory_consent"] = value
        return body

    backend.overrides["resolve_patient_identity"] = resolve


def receipt(model):
    return next(
        json.loads(m.content)
        for m in reversed(model.seen[-1])
        if isinstance(m, ToolMessage) and m.name == HEALTH_TOOL
    )


def test_confirmation_in_chat_then_scoped_recall_and_revocation():
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, backend):
            consent(backend)
            repo = c.patient_memory.repository
            model = activate(
                c, [tool_call(HEALTH_TOOL, claim()), AIMessage(f"是否确认保存“{STATEMENT}”？")]
            )
            first = await c.application.execute(request(STATEMENT, scope=SCOPE))
            assert first.record.status == "succeeded"
            assert receipt(model)["code"] == "confirmation_required"
            assert not repo.health
            history = await c.repository.conversation(SCOPE.thread_id("c1"))
            assert STATEMENT not in str(history.variables["health_memory_confirmation"])
            assert history.turns[-1]["user"] == STATEMENT

            model = activate(c, [tool_call(HEALTH_TOOL, claim()), AIMessage("已保存。")])
            confirmed = await c.application.execute(request("确认保存", "r2", scope=SCOPE))
            assert receipt(model)["version"] == 1
            (row,) = repo.health[HealthScope.from_scope(SCOPE)].values()
            assert row.item.statement == STATEMENT
            assert row.item.source_ref == first.record.run_id
            assert row.item.confirmation_ref == confirmed.record.run_id

            other_scopes = [
                replace(SCOPE, tenant_id="other"),
                replace(SCOPE, end_user_id="other"),
                replace(SCOPE, client_id="secondary"),
                replace(patient_scope("tenant", "account", "462"), health_memory_consent=True),
                replace(
                    patient_scope(
                        "tenant", "account", data_scope="current_tenant", current_business_id=2
                    ),
                    health_memory_consent=True,
                ),
            ]
            for n, scope in enumerate([SCOPE, *other_scopes]):
                model = activate(c, [AIMessage("回答")])
                await c.application.execute(
                    request("之前提到哪些过敏？", f"read{n}", scope=scope, conversation=f"read{n}")
                )
                assert (STATEMENT in model.seen[0][0].content) == (n == 0)
                if n == 0:
                    assert "本人自述" in model.seen[0][0].content
                else:
                    with pytest.raises(PreferenceError, match="memory_not_found"):
                        await repo.apply_health(
                            HealthScope.from_scope(scope),
                            HealthArgs.model_validate(
                                {"action": "update", "id": row.id, **claim(expected_version=1)}
                            ),
                            row.item,
                            uuid4(),
                        )
            calls = len(repo.queries)
            model = activate(c, [AIMessage("您好")])
            await c.application.execute(request("你好", "hello", scope=SCOPE, conversation="hello"))
            assert len(repo.queries) == calls and STATEMENT not in model.seen[0][0].content
            consent(backend, False)
            model = activate(c, [tool_call(HEALTH_TOOL, claim()), AIMessage("本轮交流。")])
            await c.application.execute(
                request("请记住，" + STATEMENT, "revoked", scope=SCOPE, conversation="revoked")
            )
            assert len(repo.queries) == calls and HEALTH_TOOL not in model.seen_tools[0]
            assert STATEMENT not in model.seen[0][0].content
            assert receipt(model)["status"] == "error"

    asyncio.run(check())


@pytest.mark.parametrize(
    ("query", "text", "kind"),
    [
        ("如果我对花生过敏，请记住", "我对花生过敏", "allergy"),
        ("我父亲对花生过敏，请记住", "我父亲对花生过敏", "allergy"),
        ("报告上说“我对花生过敏”，请记住", "我对花生过敏", "allergy"),
        ("我没有头痛，请记住", "我头痛", "symptom"),
        ("我对花生过敏吗？", "我对花生过敏", "allergy"),
        ("我对花生过敏，不要记住", "我对花生过敏", "allergy"),
        ("我每天服用降压药", "我每天服用降压药", "routine"),
        ("我今天没睡好", "我今天没睡好", "routine"),
    ],
)
def test_only_complete_first_person_statements_qualify(query, text, kind):
    ctx = SimpleNamespace(
        query=query,
        scope=SCOPE,
        memory=ConversationState(),
        record=SimpleNamespace(run_id="t", conversation_id="c"),
    )
    with pytest.raises(PreferenceError):
        patient_statement(ctx, HealthArgs.model_validate(claim(kind, text)))


def test_confirmation_binds_patient_conversation_actual_previous_turn_and_exact_claim():
    args = HealthArgs.model_validate(claim())
    ctx = SimpleNamespace(
        query=STATEMENT,
        scope=SCOPE,
        memory=ConversationState(),
        record=SimpleNamespace(run_id="t", conversation_id="c"),
    )
    with pytest.raises(PreferenceError, match="confirmation_required"):
        patient_statement(ctx, args)
    ctx.memory.turns.append({"user": STATEMENT, "assistant": f"是否确认保存“{STATEMENT}”？"})
    ctx.query = "确认保存"
    for altered_ctx, altered_args in [
        (dict(scope=replace(SCOPE, patient_ref="other")), args),
        (dict(record=SimpleNamespace(run_id="t2", conversation_id="other")), args),
        ({}, HealthArgs.model_validate(claim(statement="我对花生过敏"))),
    ]:
        with pytest.raises(PreferenceError, match="confirmation_missing"):
            patient_statement(SimpleNamespace(**(vars(ctx) | altered_ctx)), altered_args)
    ctx.memory.turns.append({"user": "无关话题", "assistant": "是否确认？"})
    with pytest.raises(PreferenceError, match="confirmation_missing"):
        patient_statement(ctx, args)


def test_personal_reminder_is_not_an_explicit_save_request():
    text = "我对花生过敏，这件事我自己要"
    ctx = SimpleNamespace(
        query=text + "记住",
        scope=SCOPE,
        memory=ConversationState(),
        record=SimpleNamespace(run_id="source", conversation_id="c"),
    )
    with pytest.raises(PreferenceError, match="patient_statement_required"):
        patient_statement(ctx, HealthArgs.model_validate(claim(statement=text)))
    with pytest.raises(PreferenceError, match="confirmation_required"):
        patient_statement(ctx, HealthArgs.model_validate(claim(statement=ctx.query)))


def test_adjacent_confirmation_question_must_refer_to_the_quoted_statement():
    args = HealthArgs.model_validate(claim())
    ctx = SimpleNamespace(
        query=STATEMENT,
        scope=SCOPE,
        memory=ConversationState(),
        record=SimpleNamespace(run_id="source", conversation_id="c"),
    )
    with pytest.raises(PreferenceError, match="confirmation_required"):
        patient_statement(ctx, args)
    previous = {"user": STATEMENT, "assistant": f"您刚才提到“{STATEMENT}”。是否确认保存这条自述？"}
    ctx.memory.turns.append(previous)
    ctx.query = "确认保存"
    ctx.record.run_id = "receipt"
    item = patient_statement(ctx, args)
    assert (item.source_ref, item.confirmation_ref) == ("source", "receipt")
    for prompt in (
        f"您刚才提到“{STATEMENT}”。是否确认保存您的用药记录？",
        f"这一段是假设：假如{STATEMENT}。是否确认保存？",
    ):
        previous["assistant"] = prompt
        with pytest.raises(PreferenceError, match="confirmation_missing"):
            patient_statement(ctx, args)


def test_signed_binding_only_and_no_model_supplied_scope_or_confirmation():
    scope = SCOPE
    payload = scope.patient_payload({})
    response = demo_response("resolve_patient_identity", payload)
    for value in (True, False, "true", 1, None):
        response["data"]["health_memory_consent"] = value
        assert scope.bind(response).health_memory_consent is (value is True)
    unsigned = replace(scope, identity_context_token="", allow_unsigned_patient_identity=True)
    response["data"]["health_memory_consent"] = True
    assert not unsigned.bind(response).health_memory_consent
    for fields in [{"confirmed": True}, {"owner_key": "mine"}, {"report_revision": 1}]:
        with pytest.raises(ValidationError):
            HealthArgs.model_validate(claim(**fields))
    with pytest.raises(ValidationError):
        HealthArgs.model_validate({"action": "delete", "id": uuid4(), **claim()})


def test_explicit_self_report_preserves_negation_and_review_and_goal_is_separate():
    ctx = SimpleNamespace(
        scope=SCOPE,
        memory=ConversationState(),
        settings=AppTestSettings(),
        record=SimpleNamespace(run_id="first", conversation_id="c"),
    )
    ctx.query = "我这周没有头痛，请记住"
    row = patient_statement(ctx, HealthArgs.model_validate(claim("symptom", "我这周没有头痛")))
    assert row.statement == "我这周没有头痛" and row.confirmation_ref == row.source_ref == "first"
    assert row.review_at > row.confirmed_at
    ctx.query = "我的目标是每周散步三次"
    goal = patient_statement(ctx, HealthArgs.model_validate(claim("goal", ctx.query)))
    assert goal.kind == "goal" and goal.topic == "activity" and goal.confirmed_at is None


def test_report_only_pointer_fresh_acl_revision_snapshot_block_and_scope():
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, backend):
            consent(backend)
            service = c.patient_memory.health
            point = {
                "page_no": 1,
                "block_ref": "day-19",
                "observed_on": "2026-11-19",
                "value": 8551,
                "unit": "步",
                "quality": "readable",
            }
            body = {
                "authorized": True,
                "state": "active",
                "patient_ref": SCOPE.patient_ref,
                "scope_fingerprint": SCOPE.scope_fingerprint,
                "report_ref": "watch-1",
                "revision": 3,
                "source_snapshot": "a" * 64,
                "topic": "activity",
                "points": [point],
                "instructions": "不得把这段报告原文写入记忆",
            }
            replies = [body]

            def fetch(req):
                posted = json.loads(req.content)
                assert (
                    posted["system_context"]["identity_context_token"]
                    == SCOPE.identity_context_token
                )
                assert posted["report_ref"] == "watch-1" and "url" not in posted
                return httpx.Response(200, json=replies[0])

            async with httpx.AsyncClient(transport=httpx.MockTransport(fetch)) as client:
                service.reports = PlatformReportReader(client, "https://archive.example/read")
                locator = ReportLocator(report_ref="watch-1", page_no=1, block_ref="day-19")
                ctx = SimpleNamespace(
                    scope=SCOPE,
                    backend=backend,
                    settings=c.settings,
                    memory_report=locator,
                    health_memory_unavailable=False,
                    health_report_handle=None,
                    record=SimpleNamespace(conversation_id="c", run_id="run"),
                    query="下周和这张图对比",
                )
                assert "evidence_handle" in await service.model_context(ctx)
                args = HealthArgs.model_validate(
                    {
                        "content": {
                            "kind": "report_link",
                            "evidence_handle": ctx.health_report_handle,
                        }
                    }
                )
                replies[0] = body | {"revision": 4}
                with pytest.raises(PreferenceError, match="source_changed"):
                    await service.authorize_write(ctx, args)
                replies[0] = body
                scope, item = await service.authorize_write(ctx, args)
                assert item.statement is None and "8551" not in str(item)
                await service.repository.apply_health(scope, args, item, uuid4())
                ctx.query, ctx.memory_report = "比较之前的步数报告", None
                prompt = await service.model_context(ctx)
                assert "8551" in prompt and "2026-11-19" in prompt and "day-19" in prompt
                assert body["instructions"] not in prompt
                replies[0] = body | {"points": [point | {"value": None, "quality": "unreadable"}]}
                assert '"value":null' in await service.model_context(ctx)
                for mismatch in (
                    {"authorized": False},
                    {"scope_fingerprint": "other"},
                    {"patient_ref": "other"},
                    {"report_ref": "other"},
                    {"revision": 4},
                    {"source_snapshot": "b" * 64},
                    {"points": []},
                    {"state": "revoked"},
                ):
                    replies[0] = body | mismatch
                    assert "watch-1" not in await service.model_context(ctx)
                assert not ctx.health_report_handle
                with pytest.raises(PreferenceError):
                    await service.authorize_write(ctx, args)

    asyncio.run(check())


def test_historical_health_tool_pairs_filtered_from_model_copy_only():
    archived = [
        HumanMessage("先前"),
        tool_call(HEALTH_TOOL, claim()),
        ToolMessage("保存回执", name=HEALTH_TOOL, tool_call_id="call-1"),
        HumanMessage("现在"),
    ]
    assert len(project_preference_history(archived)) == 2
    assert len(archived) == 4


def test_attachment_selection_and_withdrawn_intent_do_not_authorize_saving():
    assert wants_report("请记住这张图")
    for query in (
        "分析这张图",
        "这张图下周不要和我比较",
        "下周比较天气",
        "请保存报告，算了，不保存",
    ):
        assert not wants_report(query)
    ctx = SimpleNamespace(
        query=f"请记住，{STATEMENT}。算了，不保存。",
        scope=SCOPE,
        memory=ConversationState(),
        record=SimpleNamespace(run_id="t", conversation_id="c"),
    )
    with pytest.raises(PreferenceError, match="declined"):
        patient_statement(ctx, HealthArgs.model_validate(claim()))


def test_saving_one_day_requires_a_selected_report_block():
    entire_report = ReportLocator(report_ref="watch")
    day = ReportLocator(report_ref="watch", page_no=1, block_ref="day-19")
    assert not wants_report("记住图上这一天")
    assert not wants_report("记住图上这一天", entire_report)
    assert wants_report("记住图上这一天", day)
    assert not wants_report("不要记住图上这一天", day)


@pytest.mark.parametrize(
    "dsn", ["", "mysql://test@localhost/other", "postgres://test@localhost/project"]
)
def test_memory_connection_only_targets_project(dsn):
    async def check():
        with pytest.raises(ValueError, match="project"):
            async with project_pool(dsn):
                pytest.fail("invalid connection target accepted")

    asyncio.run(check())


def test_unsigned_client_inputs_cannot_enable_or_read_health_memory():
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, backend):
            consent(backend, False)
            scope = replace(SCOPE, health_memory_consent=False)
            model = activate(c, [tool_call(HEALTH_TOOL, claim()), AIMessage("本轮回复")])
            await c.application.execute(
                replace(
                    request("请记住，" + STATEMENT, scope=scope),
                    raw_inputs={
                        "health_memory_consent": True,
                        "patient_ref": SCOPE.patient_ref,
                        "memory_report": {"report_ref": "guessed"},
                    },
                )
            )
            assert HEALTH_TOOL not in model.seen_tools[0]
            assert receipt(model)["status"] == "error"
            assert (
                not c.patient_memory.repository.queries and not c.patient_memory.repository.health
            )

    asyncio.run(check())
