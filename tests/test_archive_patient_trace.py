"""
创建日期：2026-12-23
文件功能：在应用仍在线时核对 hc202 患者入口的 M1、M2、模板版本与实际模型工具链。
"""

import asyncio
import json
import os
import sys
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from meta_agent.agent.runtime import SingleAgentRuntime
from meta_agent.app import create_app
from meta_agent.archive.http import accepted_evidence
from meta_agent.archive.trace import RunTrace
from tests.test_archive_runtime import read
from tests.test_native_api import payload
from tests.test_patient_memory import RecordingModel
from tests.test_single_agent import tool_call


def test_patient_trace_is_complete_while_app_is_running(settings, auth_headers):
    settings.chat_archive_enabled = True
    settings.patient_basic_enabled = True
    settings.patient_memory_enabled = False
    if dsn := os.getenv("META_AGENT_TEST_POSTGRES_DSN"):
        url = urlsplit(dsn)
        assert url.hostname in {"127.0.0.1", "localhost", "::1"}
        assert url.path == "/metaagent_test"
        settings.persistence_backend = "postgres"
        settings.postgres_dsn = dsn
        settings.auto_setup_persistence = True
    options = {"loop_factory": asyncio.SelectorEventLoop} if sys.platform == "win32" else {}
    with TestClient(create_app(settings), backend_options=options) as client:
        app = client.app.state.container.application
        model = RecordingModel(
            messages=iter(
                [
                    tool_call("get_patient_consultation", {"page_size": 1}),
                    AIMessage("已查到最近就诊记录。"),
                ]
            )
        )
        app.agent_runtime = SingleAgentRuntime(model)
        request = payload(
            "请查询我的就诊记录",
            request_id="trace-" + uuid4().hex,
            conversation_id="",
        )
        response = client.post("/v1/chat-messages", headers=auth_headers, json=request)
        assert response.status_code == 200
        key = response.json()["task_id"]
        writer = app.archive
        # 必须早于 lifespan 关闭，不能靠 shutdown 补齐。
        row, events = client.portal.call(read, writer, key)
        assert key not in writer.live
        assert row["archive_state"] == "complete" and row["trace_complete"]
        assert row["part_count"] > 0 and row["raw_bytes"] > 0
        assert row["history_state"] == "committed" and row["transport_state"] == "closed"
        assert row["run_outcome"] == "succeeded" and not row["missing_reason"]
        assert row["model_call_count"] == len(model.seen) == 2
        assert row["logical_tool_count"] >= 1
        turns = client.portal.call(client.app.state.container.chat_history.turns, row["thread_id"])
        assert len(turns) == 1 and turns[0].turn_id == key
        kinds = [e["type"] for e in events]
        assert kinds.count("trace.summary") == kinds.count("run.terminal") == 1
        assert kinds.index("history.commit") < kinds.index("run.terminal")
        assert kinds.index("transport.closed") < kinds.index("trace.summary")
        assert {"tool.validated", "tool.result", "evidence.stored", "answer.version"} <= set(kinds)
        assert kinds.count("model.input") == kinds.count("model.output") == 2
        ctx = [e["data"] for e in events if e["type"] == "context.built"]
        assert len(ctx) == 2
        for item in ctx:
            assert item["prompt_version"] == "1.0.1"
            assert item["prompt_patient_basic"]["prompt_version"] == "1.0.0"
        retry = client.post("/v1/chat-messages", headers=auth_headers, json=request)
        assert retry.json()["task_id"] == key and len(model.seen) == 2
        assert client.portal.call(read, writer, key) == (row, events)


def test_unavailable_projection_is_a_gap_but_redaction_is_not():
    trace = RunTrace({"run_id": "synthetic", "response_mode": "blocking"}, None)
    trace.capture("http.response", _state="metadata_only", _reason="await_validation")
    assert not trace.gaps
    trace.capture("model.input", _state="unavailable", _reason="model_input_projection_failed")
    assert trace.gaps["model_input_projection_failed"]["first_seq"] == 2
    trace.close_run()
    assert not trace.sealed
    trace.close_transport("closed")
    assert trace.sealed
    assert "model_input_projection_failed" in trace.records[-1]["data"]["gaps"]


def test_profile_trace_only_uses_permitted_fields_without_mutating_evidence():
    profile = {"name": "林春华", "address": "测试地址", "gender": "女", "age": 62}
    evidence = SimpleNamespace(
        evidence_id="test-evidence",
        tool_name="get_patient_profile",
        source_version="2.0.0",
        payload={"status": "success", "data": {"profile": profile}},
    )
    trace = RunTrace({"run_id": "profile"}, None)
    with trace.bind():
        accepted_evidence(evidence)
    assert trace.records[0]["data"]["payload"]["data"]["profile"] == {"sex": "女", "age": "62"}
    assert "林春华" not in json.dumps(trace.records, ensure_ascii=False)
    assert evidence.payload["data"]["profile"]["name"] == "林春华"
