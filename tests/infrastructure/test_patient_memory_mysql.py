"""
创建日期：2026-12-03
文件功能：在一次性 MySQL 容器内，验证 project 增量迁移、聊天读写与并发幂等。
"""

import asyncio
import json
import os
import re
import secrets
import subprocess
import warnings
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import aiomysql
import httpx
import pytest
from langchain_core.messages import AIMessage

from meta_agent.app import create_app
from meta_agent.contracts import utcnow
from meta_agent.medical_tools.gateway import MedicalToolGateway
from meta_agent.memory.health import HEALTH_TOOL, HealthArgs, HealthScope
from meta_agent.memory.import_preferences import copy_preferences
from meta_agent.memory.mysql import MySQLMemoryRepository, project_pool
from meta_agent.memory.reports import PlatformReportReader
from meta_agent.memory.schemas import MemoryArgs, PreferenceError
from meta_agent.orchestration.identity import owner_key
from tests.helpers.identity import patient_inputs
from tests.helpers.runtime import request, runtime
from tests.test_patient_health_memory import SCOPE, STATEMENT, claim, consent, receipt
from tests.test_patient_memory import RecordingModel, activate, preference, tool_call

DDL = Path(__file__).resolve().parents[2] / "docs" / "患者记忆系统" / "记忆增量.sql"


async def check_statement_chat(c, backend):
    app = create_app(c.settings)
    app.state.container = c
    c.medical_tools = MedicalToolGateway.wrap(backend, c.settings)
    inputs = patient_inputs(tenant_id=SCOPE.tenant_id)
    payload = {"user": SCOPE.end_user_id, "response_mode": "blocking", "inputs": inputs}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        consent(backend)
        model = activate(
            c, [tool_call(HEALTH_TOOL, claim()), AIMessage(f"是否确认保存“{STATEMENT}”？")]
        )
        proposed = await client.post(
            "/v1/chat", json={**payload, "request_id": "propose", "query": STATEMENT}
        )
        assert proposed.status_code == 200 and proposed.json()["status"] == "succeeded"
        assert receipt(model)["code"] == "confirmation_required"
        scope = HealthScope.from_scope(SCOPE)
        assert not await c.patient_memory.repository.relevant(scope, ("allergy",))
        model = activate(c, [tool_call(HEALTH_TOOL, claim()), AIMessage("已保存。")])
        saved = await client.post(
            "/v1/chat",
            json={
                **payload,
                "request_id": "save",
                "conversation_id": proposed.json()["conversation_id"],
                "query": "确认保存",
            },
        )
        assert saved.status_code == 200 and saved.json()["status"] == "succeeded"
        assert receipt(model)["version"] == 1
        (record,) = await c.patient_memory.repository.relevant(scope, ("allergy",))
        assert record.item.source_ref == proposed.json()["run_id"]
        assert record.item.confirmation_ref == saved.json()["run_id"]
        for suffix, patient in (
            ("same", inputs),
            ("other", patient_inputs("462", tenant_id=SCOPE.tenant_id)),
        ):
            model = activate(c, [AIMessage("回答")])
            recalled = await client.post(
                "/v1/chat",
                json={
                    **payload,
                    "inputs": patient,
                    "request_id": suffix,
                    "query": "之前说过的过敏？",
                },
            )
            assert recalled.status_code == 200 and recalled.json()["status"] == "succeeded"
            assert (STATEMENT in model.seen[0][0].content) == (suffix == "same")


class ReportModel(RecordingModel):
    def _generate(self, messages, *args, **kwargs):
        result = super()._generate(messages, *args, **kwargs)
        for generation in result.generations:
            for call in generation.message.tool_calls:
                handle = re.search(r'"evidence_handle":"([a-f0-9]{64})"', messages[0].content)
                assert handle
                call["args"]["content"]["evidence_handle"] = handle[1]
        return result


async def check_report_chat(c):
    from meta_agent.agent.runtime import SingleAgentRuntime

    replies = {
        "authorized": True,
        "state": "active",
        "patient_ref": SCOPE.patient_ref,
        "scope_fingerprint": SCOPE.scope_fingerprint,
        "report_ref": "watch",
        "revision": 2,
        "source_snapshot": "a" * 64,
        "topic": "activity",
        "points": [
            {
                "page_no": 1,
                "block_ref": "d1",
                "observed_on": "2026-11-19",
                "value": 8551,
                "quality": "readable",
                "unit": "步",
            }
        ],
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=replies))
    ) as client:
        c.patient_memory.health.reports = PlatformReportReader(
            client, "https://archive.example/read"
        )
        model = ReportModel(
            messages=iter(
                [
                    tool_call(HEALTH_TOOL, {"content": {"kind": "report_link"}}),
                    AIMessage("已保存引用。"),
                ]
            )
        )
        c.application.agent_runtime = SingleAgentRuntime(
            model,
            checkpointer=c.repository.checkpointer,
            store=c.repository.store,
            memory_service=c.patient_memory,
        )
        req = replace(
            request("下周和这张图对比", "pointer", scope=SCOPE, conversation="chart"),
            raw_inputs={"memory_report": {"report_ref": "watch", "page_no": 1, "block_ref": "d1"}},
        )
        run = await c.application.execute(req)
        assert run.record.status == "succeeded" and receipt(model)["version"] == 1
        assert not run.record.raw_inputs.get("memory_report")
        store = c.patient_memory.repository
        (row,) = await store.relevant(HealthScope.from_scope(SCOPE), ("activity",))
        assert row.item.source_snapshot == "a" * 64 and row.item.source_ref == "watch"
        assert row.item.statement is None and "8551" not in str(row)
        assert "8551" not in json.dumps(receipt(model))
        for i, allowed in enumerate([True, False]):
            replies["authorized"] = allowed
            model = activate(c, [AIMessage("回复")])
            await c.application.execute(
                request("和上次的图比呢？", f"chart{i}", scope=SCOPE, conversation=f"compare{i}")
            )
            assert ("8551" in model.seen[0][0].content) == allowed


@pytest.fixture
def disposable_project():
    if os.environ.get("META_AGENT_TEST_MYSQL_CONTAINER") != "1":
        pytest.skip("设置 META_AGENT_TEST_MYSQL_CONTAINER=1 运行临时 MySQL 集成测试")
    credentials = secrets.token_hex(24)
    env = {
        **os.environ,
        "MYSQL_ROOT_PASSWORD": secrets.token_hex(24),
        "MYSQL_PASSWORD": credentials,
    }
    proc = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--detach",
            "--pull=never",
            "--tmpfs",
            "/var/lib/mysql",
            "--publish",
            "127.0.0.1::3306",
            "-e",
            "MYSQL_DATABASE=project",
            "-e",
            "MYSQL_USER=memory_test",
            "-e",
            "MYSQL_PASSWORD",
            "-e",
            "MYSQL_ROOT_PASSWORD",
            "mysql:8.0",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    container = proc.stdout.strip()
    try:
        port = (
            subprocess.check_output(
                ["docker", "port", container, "3306/tcp"], text=True, timeout=10
            )
            .strip()
            .rsplit(":", 1)[1]
        )
        yield f"mysql://memory_test:{credentials}@127.0.0.1:{int(port)}/project"
    finally:
        subprocess.run(
            ["docker", "stop", "--time", "2", container],
            check=True,
            capture_output=True,
            timeout=30,
        )


def test_project_schema_real_agent_and_concurrent_persistence(disposable_project):
    async def check():
        async with project_pool(disposable_project) as pool:
            for attempt in range(50):
                try:
                    async with pool.acquire() as conn, conn.cursor() as cur:
                        await cur.execute("SELECT DATABASE(), VERSION()")
                        schema, version = await cur.fetchone()
                    break
                except aiomysql.OperationalError:
                    if attempt == 49:
                        raise
                    await asyncio.sleep(1)
            assert schema == "project" and version.startswith("8.0")
            async with pool.acquire() as conn, conn.cursor() as cur:
                await cur.execute("CREATE TABLE existing_project_table (id INT PRIMARY KEY)")
                await cur.execute("INSERT INTO existing_project_table VALUES (42)")
                ddl = "\n".join(
                    line
                    for line in DDL.read_text(encoding="utf-8").splitlines()
                    if not line.lstrip().startswith("--")
                )
                with warnings.catch_warnings():
                    warnings.filterwarnings("ignore", message="Table .* already exists")
                    for _ in range(2):
                        for statement in ddl.split(";"):
                            if statement.strip():
                                await cur.execute(statement)
                await cur.execute("SHOW TABLES")
                assert {r[0] for r in await cur.fetchall()} == {
                    "existing_project_table",
                    "patient_response_preference",
                    "patient_health_memory",
                }
                await cur.execute("SELECT id FROM existing_project_table")
                assert await cur.fetchone() == (42,)

            repo = MySQLMemoryRepository(pool)
            async with runtime(
                patient_memory_enabled=True, patient_memory_mysql_dsn=disposable_project
            ) as (c, backend):
                assert isinstance(c.patient_memory.repository, MySQLMemoryRepository)
                await check_statement_chat(c, backend)
                await check_report_chat(c)

            scope = HealthScope.from_scope(SCOPE)
            (row,) = await repo.relevant(scope, ("allergy",))
            style = MemoryArgs.model_validate(preference())
            owner = owner_key(SCOPE)
            results = await asyncio.gather(*(repo.apply(owner, style, uuid4()) for _ in range(20)))
            assert len({r.id for r in results}) == 1
            first_style = await repo.snapshot(owner)
            await repo.apply(owner, style, uuid4())
            assert await repo.snapshot(owner) == first_style
            legacy_owner = "c" * 64
            legacy_id, legacy_time = uuid4(), utcnow() - timedelta(days=2)

            async def legacy_rows(second_value="warm"):
                yield legacy_owner, legacy_id, "tone", second_value, legacy_time, legacy_time

            assert await copy_preferences(legacy_rows(), repo) == 1
            assert await copy_preferences(legacy_rows(), repo) == 1
            with pytest.raises(ValueError, match="回滚"):
                await copy_preferences(legacy_rows("neutral"), repo)
            (imported,) = (await repo.snapshot(legacy_owner)).items
            assert (
                imported.id,
                imported.created_at,
                imported.updated_at,
                imported.content.value,
            ) == (legacy_id, legacy_time, legacy_time, "warm")
            with pytest.raises(PreferenceError, match="not_found"):
                await repo.apply(
                    "b" * 64,
                    MemoryArgs(action="update", id=results[0].id, content=style.content),
                    uuid4(),
                )

            args = HealthArgs.model_validate(claim())
            same = await asyncio.gather(
                *(repo.apply_health(scope, args, row.item, uuid4()) for _ in range(20))
            )
            assert all(x.id == row.id and x.version == 1 for x in same)
            update = HealthArgs.model_validate(
                {"action": "update", "id": row.id, **claim(expected_version=1)}
            )
            changed = replace(row.item, statement="我小时候没有发生过花生过敏")
            assert (await repo.apply_health(scope, update, changed, uuid4())).version == 2
            assert (await repo.apply_health(scope, update, changed, uuid4())).version == 2
            with pytest.raises(PreferenceError, match="version_conflict"):
                await repo.apply_health(scope, update, row.item, uuid4())
            for foreign in (
                replace(scope, owner="b" * 64),
                replace(scope, subject="b" * 64),
                replace(scope, scope="b" * 64),
            ):
                assert not await repo.relevant(foreign, ("allergy",))
                with pytest.raises(PreferenceError, match="not_found"):
                    await repo.apply_health(foreign, update, changed, uuid4())
            ended = replace(
                row.item,
                kind="medication",
                topic="medication",
                item_key="f" * 64,
                statement="我曾经服用过药物",
                review_at=utcnow() - timedelta(days=1),
            )
            await repo.apply_health(
                scope,
                HealthArgs.model_validate(claim("medication", ended.statement)),
                ended,
                uuid4(),
            )
            assert not await repo.relevant(scope, ("medication",))
            async with pool.acquire() as conn, conn.cursor() as cur:
                with pytest.raises(aiomysql.OperationalError, match="ck_phm_explicit"):
                    await cur.execute(
                        "UPDATE patient_health_memory SET confirmed_at=NULL,confirmation_ref=NULL "
                        "WHERE memory_id=UNHEX(%s)",
                        (row.id.hex,),
                    )

    asyncio.run(check())
