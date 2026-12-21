"""
创建日期：2026-12-17
文件功能：在真实七分支路由下核对 M1 记录与 M2 归档的绑定、隔离、脱敏及可复核性。
"""

import asyncio
import json
import sys
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from meta_agent.app import create_app
from meta_agent.archive.recovery import recover_summary
from meta_agent.archive.scrub import Scrubber
from tests.test_m1_all_flows import DSN, FLOWS, _exercise_round
from tests.test_m1_all_flows import flow_settings as flow_settings


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_archive_follows_m1_in_all_flows(flow_settings, backend):
    settings = flow_settings
    if backend == "postgres":
        if not DSN:
            pytest.skip("需要独立的 META_AGENT_TEST_POSTGRES_DSN")
        assert urlsplit(DSN).path == "/metaagent_test"
        settings.persistence_backend = backend
        settings.postgres_dsn = DSN
        settings.auto_setup_persistence = True
    settings.chat_archive_enabled = True
    settings.chat_archive_code_revision = "test-revision"
    user = "m2-" + uuid4().hex
    sessions = {}

    async def crosscheck(c):
        writer = c.application.archive
        await writer.drain()
        rows = {}
        async for run in c.repository.archive_runs():
            if run.conversation_id not in sessions.values():
                continue
            row = await writer.store.get(run.run_id)
            branch = row["branch"]
            assert sessions[branch] == row["conversation_id"]
            assert row["code_revision"] == "test-revision"
            assert row["archive_state"] == "complete" and row["history_state"] == "committed"
            assert row["run_outcome"] == run.confirmed_status == "succeeded"
            assert row["completed_event_id"] == run.completed.event_id
            assert row["transport_state"] == "closed"
            assert await recover_summary(writer.store, row)
            (turn,) = await c.chat_history.turns(row["thread_id"])
            assert turn.turn_id == run.run_id
            assert branch not in rows
            rows[branch] = row
            body = b"".join([block async for block in writer.store.parts(run.run_id)]).decode()
            for private in (
                "proof-visit-a",
                "prescription-secret",
                "13000000005",
                "13000000006",
                "m1-token-",
                "authority-test",
            ):
                assert private not in body
            events = [json.loads(line) for line in body.splitlines()]
            types = {event["type"] for event in events}
            assert {"decision", "context.loaded", "history.commit", "transport.frame"} <= types
            assert "context.memory" not in types
            assert events[-1]["type"] == "trace.summary"
        assert set(rows) == set(FLOWS)

    options = {"loop_factory": asyncio.SelectorEventLoop} if sys.platform == "win32" else {}
    with TestClient(create_app(settings), backend_options=options) as client:
        _exercise_round(client, user, sessions, 1)
        client.portal.call(crosscheck, client.app.state.container)


def test_command_and_clinical_credential_scrubbing():
    data = Scrubber().clean(
        {
            "text": "[DoctorRecommend:]13912345678[Cweb]https://site/report?access_grant=private"
            "[web]https://site/123[Answer:]已推荐。",
            "payload": '{"webyuntoken":"private","maxkbauth":"private","headers":"private"}',
            "query": "webyuntoken=private access_grant=private",
        }
    )
    assert "已推荐。" in data["text"]
    assert not any(v in str(data) for v in ("private", "13912345678", "https://", "[web]"))
