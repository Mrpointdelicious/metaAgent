"""
创建日期：2026-12-23
文件功能：离线验证真实 Agent 注入的静态提示词与 M2 版本记录、公开响应的边界。
"""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from meta_agent.api.security import ClientIdentity
from meta_agent.app import create_app
from meta_agent.flows.consultation_room import Flow as RoomFlow
from meta_agent.flows.default import Flow
from meta_agent.orchestration.identity import TrustedScope
from meta_agent.prompts.registry import load_template, select_prompt
from meta_agent.tools.demo import demo_response
from tests.helpers.integration import context
from tests.helpers.runtime import runtime
from tests.test_archive_model import payloads, records, trace_for
from tests.test_archive_runtime import read
from tests.test_consultation_sessions import category
from tests.test_native_api import payload
from tests.test_patient_memory import SCOPE, activate
from tests.test_single_agent import tool_call

INLINE = "仅用于本地测试的提示词覆盖。"


def test_archived_prompt_ids_survive_overlapping_private_values():
    async def check():
        async with runtime(patient_basic_enabled=False) as (c, _):
            activate(c, [AIMessage("你好。")])
            ctx = context(c, "你好", scope=SCOPE)
            trace = trace_for(ctx)
            expected = select_prompt(ctx.settings, "patient").metadata()
            prefix = expected["prompt_template_hash"][:5]
            version = expected["prompt_version"]
            trace.scrub.protect(prefix, "patient", version)
            with trace.bind():
                await Flow(c.application).execute(ctx)
            (built,) = payloads(trace, "context.built")
            assert "prompt_patient_basic" not in built
            assert all(built[key] == value for key, value in expected.items())
            # 相同值出现在普通文本里时仍必须脱敏。
            trace.capture("context.built", query=f"patient {version} {prefix}")
            assert payloads(trace, "context.built")[-1]["query"] == " ".join(["[restricted]"] * 3)

    asyncio.run(check())


def _check_version(built, key, profile_version, version="1.0.0"):
    assert built["prompt_key"] == key
    assert built["prompt_version"] == version
    assert built["profile_version"] == profile_version
    for field in ("prompt_template_hash", "prompt_bundle_hash"):
        assert len(built[field]) == 64 and set(built[field]) <= set("0123456789abcdef")


def test_agent_prompt_fingerprints_exclude_turn_data_but_include_client_suffix(monkeypatch):
    async def check():
        async with runtime(patient_basic_enabled=False) as (c, backend):

            def switch_during_tool(arguments):
                c.settings.agent_system_prompt = INLINE
                return demo_response("get_patient_consultation", arguments)

            backend.overrides["get_patient_consultation"] = switch_during_tool

            async def run(query, day, suffix="", *, use_tool=False):
                now = datetime(2026, 12, day, tzinfo=UTC)
                monkeypatch.setattr("meta_agent.agent.runtime.utcnow", lambda: now)
                calls = [tool_call("get_patient_consultation")] if use_tool else []
                model = activate(c, [*calls, AIMessage("已答复。")])
                ctx = context(c, query, scope=SCOPE)
                ctx.client = ClientIdentity("primary", prompt_suffix=suffix)
                trace = trace_for(ctx)
                with trace.bind():
                    await Flow(c.application).execute(ctx)
                assert ctx.prompt_bundle is None
                builds = records(trace, "context.built")
                inputs = payloads(trace, "model.input")
                assert len(inputs) == len(builds) == len(model.seen) == len(calls) + 1
                for event, sent, seen in zip(builds, inputs, model.seen, strict=True):
                    prompt = seen[0].content
                    assert sent["system_prompt"] == prompt
                    assert sent["context_ref"] == f"{event['seq']}#/data"
                    assert (
                        load_template("patient").text.strip() in prompt
                        and now.isoformat() in prompt
                    )
                    if suffix:
                        assert prompt.count(suffix) == 1
                    _check_version(event["data"], "patient", ctx.profile.version, version="1.0.1")
                return [event["data"] for event in builds]

            first, followup = await run("查询病史", 20, use_tool=True)
            # 工具执行中配置发生变化，第二次模型调用仍须使用本轮固定的版本。
            assert c.settings.agent_system_prompt == INLINE
            c.settings.agent_system_prompt = ""
            (next_day,) = await run("查询病史", 21)
            (other,) = await run("换一个问题", 21)
            (custom,) = await run("换一个问题", 21, "只答复当前话题。")
            shared = (first, followup, next_day, other)
            assert len({b["prompt_template_hash"] for b in (*shared, custom)}) == 1
            assert len({b["prompt_bundle_hash"] for b in shared}) == 1
            assert custom["prompt_bundle_hash"] != first["prompt_bundle_hash"]

    asyncio.run(check())


@pytest.mark.parametrize("key", ["clinician", "student", "operator", "basic_command"])
def test_patient_inline_override_does_not_replace_other_roles_or_room(key):
    async def check():
        async with runtime(agent_system_prompt=INLINE) as (c, _):
            room = key == "basic_command"
            scope = (
                replace(SCOPE, agent_kind="consultation_room")
                if room
                else TrustedScope("tenant", "actor", role=key)
            )
            ctx = context(c, "你好", scope=scope)
            calls = [AIMessage(category())] if room else []
            model = activate(c, [*calls, AIMessage("你好。")])
            trace = trace_for(ctx)
            with trace.bind():
                await (RoomFlow if room else Flow)(c.application).execute(ctx)
            assert ctx.prompt_bundle is None
            (built,) = payloads(trace, "context.built")
            assert "prompt_patient_basic" not in built
            (request,) = [x for x in payloads(trace, "model.input") if x["component"] == "agent"]
            expected = load_template(key).text
            assert request["system_prompt"] == model.seen[-1][0].content
            assert (
                expected.strip() in request["system_prompt"]
                and INLINE not in request["system_prompt"]
            )
            _check_version(built, key, ctx.profile.version)

    asyncio.run(check())


@pytest.mark.parametrize("url", ["/v1/chat", "/v1/chat-messages"])
def test_inline_version_is_archived_and_stays_out_of_public_response(settings, auth_headers, url):
    settings.chat_archive_enabled = True
    settings.agent_system_prompt = INLINE
    settings.patient_basic_enabled = False
    with TestClient(create_app(settings)) as client:
        c = client.app.state.container
        model = activate(c, [AIMessage("你好。")])
        msg = payload("你好", conversation_id="")
        response = client.post(url, json=msg, headers=auth_headers)
        assert response.status_code == 200
        public = response.json()
        assert INLINE in model.seen[0][0].content
        if url == "/v1/chat-messages":
            assert public["answer"] == "[Answer:]你好。"
        run = public.get("run_id") or public["task_id"]
        row, events = client.portal.call(read, c.application.archive, run)
        assert row["archive_state"] == "complete"
        (built,) = [e["data"] for e in events if e["type"] == "context.built"]
        _check_version(built, "patient", row["profile_version"], version="inline")
        exposed = json.dumps(public, ensure_ascii=False)
        for field in ("prompt_key", "prompt_version", "prompt_template_hash", "prompt_bundle_hash"):
            assert field not in exposed
        assert INLINE not in exposed
        assert all(
            built[key] not in exposed for key in ("prompt_bundle_hash", "prompt_template_hash")
        )
