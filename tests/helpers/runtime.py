"""
创建日期：2026-09-12
文件功能：提供不读取本地密钥的原生链路合成夹具和可控后端。
"""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy

from meta_agent.application.service import ApplicationRequest
from meta_agent.contracts import IntentDecision
from meta_agent.infrastructure.container import create_container
from meta_agent.tools.demo import attach_synthetic_scope, demo_response
from tests.helpers.identity import patient_scope
from tests.helpers.settings import AppTestSettings


class SeedPlanner:
    def __init__(self, goals):
        self.goals = goals

    async def parse(self, query, memory, budget, patient_brief=None):
        return IntentDecision(decision="execute", goals=deepcopy(self.goals))


ENRICHMENT_ENDPOINT = "get_multisource_patient_context"


def tool_calls(backend):
    """领域工具调用列表，过滤链首身份识别装填调用。

    装填调用与领域工作流同端点，以请求体 purpose=enrichment 标记区分。
    """
    return [
        c
        for c in backend.calls
        if not (c[0] == ENRICHMENT_ENDPOINT and c[1].get("purpose") == "enrichment")
    ]


class Backend:
    def __init__(self):
        self.calls = []
        self.overrides = {}
        self.delays = {}
        self.gates = {}
        self.gate_after = {}
        self.started = {}
        self.entered = {}
        self.cancelled = []
        self.artifact_ok = True
        self.doctor_count = 0
        self.directory_entries = [{"hospital_id": 1, "hospital_name": "合成医院"}]

    async def post(self, endpoint, payload):
        self.calls.append((endpoint, deepcopy(payload)))
        self.entered.setdefault(endpoint, asyncio.Event()).set()
        try:
            if endpoint in self.gates:
                await self.gates[endpoint].wait()
            index = self.started.get(endpoint, 0) + 1
            after = self.gate_after.get(endpoint)
            if after and index > after[0]:
                await after[1].wait()
            self.started[endpoint] = index
            if endpoint in self.delays:
                await asyncio.sleep(self.delays[endpoint])
            if endpoint in self.overrides:
                value = self.overrides[endpoint]
                if isinstance(value, Exception):
                    raise value
                return attach_synthetic_scope(
                    deepcopy(value(payload) if callable(value) else value), payload
                )
            body = demo_response(endpoint, payload)
            if endpoint == "search_doctors":
                body["data"]["count"] = self.doctor_count
            return attach_synthetic_scope(body, payload)
        except asyncio.CancelledError:
            self.cancelled.append(endpoint)
            raise

    async def artifact_available(self, url):
        return self.artifact_ok

    async def directory(self):
        return deepcopy(self.directory_entries)


def request(query, rid="r1", *, scope=None, conversation="c1"):
    return ApplicationRequest(
        query,
        scope or patient_scope("tenant", "actor", "461", space_id="space", scene_version=7),
        conversation,
        rid,
    )


@asynccontextmanager
async def runtime(*, memory_repository=None, **settings):
    config = AppTestSettings(
        app_env="test",
        dry_run=True,
        persistence_backend="memory",
        planner_mode="deterministic",
        **settings,
    )
    if (
        config.patient_memory_enabled
        and memory_repository is None
        and not config.patient_memory_mysql_dsn
    ):
        from tests.helpers.patient_memory import TestMemoryRepository

        memory_repository = TestMemoryRepository()
    container = await create_container(config, memory_repository=memory_repository)
    backend = Backend()
    container.application.backend = backend
    try:
        yield container, backend
    finally:
        await container.close()


def answers(record):
    return "\n".join(e.payload["text"] for e in record.events if e.type == "answer_part")


def scene_response(payload):
    return {
        "status": 200,
        "data": {
            "spaceId": payload["spaceId"],
            "version": 7,
            "commands": [
                {
                    "order": i + 1,
                    "sourceText": text,
                    "status": "matched",
                    "result": f"[ClickPoint:]{i}",
                    "intentType": "click_point",
                }
                for i, text in enumerate(payload["target"].split("，"))
            ],
        },
    }


def report_response(payload):
    return {
        "tool_name": "generate_irego_single_session_report",
        "contract_version": "2.0.0",
        "request_id": "synthetic",
        "status": "success",
        "meta": {},
        "data": {
            "artifact_ref": "artifact-synthetic",
            "image_url": "https://images.example.test/report.png",
            "expires_at": "2099-01-01T00:00:00+00:00",
        },
    }
