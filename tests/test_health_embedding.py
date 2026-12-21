"""
创建日期：2026-12-17
文件功能：以模拟服务验证健康记忆向量的隔离、响应校验和并发上限。
"""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from meta_agent.archive.trace import RunTrace
from meta_agent.contracts import utcnow
from meta_agent.memory.embedding import EmbeddingService
from meta_agent.memory.health import HealthItem, HealthRecord, HealthScope
from meta_agent.memory.schemas import PreferenceError
from tests.helpers.settings import AppTestSettings

SCOPE = HealthScope("a" * 64, "b" * 64, "c" * 64)
OTHER = replace(SCOPE, subject="d" * 64)
SILICONFLOW = "https://api.siliconflow.cn/v1/embeddings"
TEST_KEY = "synthetic-embedding-key"


def settings(**overrides):
    values = dict(
        patient_embedding_url="http://127.0.0.1:8080/v1/embeddings",
        patient_embedding_api_key=SecretStr(""),
        patient_embedding_model="test-zh",
        patient_embedding_revision="r1",
        patient_embedding_dim=2,
        patient_embedding_timeout_seconds=1.0,
    )
    return SimpleNamespace(**(values | overrides))


def records():
    return [
        HealthRecord(uuid4(), HealthItem("routine", "sleep", text, "run1"), 1, utcnow())
        for text in ("我通常晚上十点睡觉", "我通常早上七点起床")
    ]


def answer():
    return httpx.Response(200, json={"data": [{"embedding": [1, -0.25], "index": 0}]})


def test_siliconflow_key_from_environment_single_and_batch(monkeypatch, caplog):
    monkeypatch.setenv("META_AGENT__PATIENT_EMBEDDING_API_KEY", TEST_KEY)
    config = AppTestSettings(
        patient_embedding_url=SILICONFLOW,
        patient_embedding_model="BAAI/bge-m3",
        patient_embedding_revision="v1",
    )
    assert TEST_KEY not in repr(config) + config.model_dump_json()
    with pytest.raises(ValidationError) as exc:
        AppTestSettings(patient_embedding_url=SILICONFLOW, patient_embedding_model="")
    assert TEST_KEY not in str(exc.value)
    first, second = records()
    unsafe = replace(first, item=replace(first.item, statement="我平时睡前检查ＡＰＩ＿ＫＥＹ"))
    inputs = []
    vectors = [[1.0, 0.0] + [0.0] * 1022, [0.0, 1.0] + [0.0] * 1022]

    def handle(request):
        assert request.method == "POST" and str(request.url) == SILICONFLOW
        assert request.headers["authorization"] == f"Bearer {TEST_KEY}"
        body = json.loads(request.content)
        assert body == {"model": "BAAI/bge-m3", "input": body["input"]}
        inputs.append(body["input"])
        data = [{"index": i, "embedding": vectors[i]} for i in reversed(range(len(body["input"])))]
        return httpx.Response(200, json={"data": data})

    async def check():
        repo = AsyncMock()
        repo.missing.return_value = [first, unsafe, second]
        repo.index.return_value = True
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            service = EmbeddingService(repo, config, client=client)
            with RunTrace({"run_id": "synthetic"}, writer=None).bind() as trace:
                assert await service.query("运动时间怎么安排") == vectors[0]
                assert await service.backfill(SCOPE, AsyncMock(return_value=SCOPE)) == 2
            assert trace.records == []
            assert "authorization" not in client.headers
            assert inputs == [["运动时间怎么安排"], [first.item.statement, second.item.statement]]
            assert repo.index.await_args_list == [
                call(SCOPE, first, service.model_key, vectors[0]),
                call(SCOPE, second, service.model_key, vectors[1]),
            ]
            assert TEST_KEY not in caplog.text and first.item.statement not in caplog.text

    asyncio.run(check())


@pytest.mark.parametrize(
    ("url", "key"),
    [
        (SILICONFLOW, ""),
        (SILICONFLOW, "bad\r\nheader"),
        (SILICONFLOW, "key with spaces"),
        ("http://localhost/v1/embeddings", TEST_KEY),
        ("https://api.siliconflow.cn.example.org/v1/embeddings", TEST_KEY),
        ("https://api.siliconflow.cn:8443/v1/embeddings", TEST_KEY),
        ("https://api.siliconflow.cn/v1/other", TEST_KEY),
    ],
)
def test_siliconflow_credential_bound_to_endpoint(url, key):
    config = settings(patient_embedding_url=url, patient_embedding_api_key=SecretStr(key))
    with pytest.raises(ValueError, match="^invalid patient embedding authentication$"):
        EmbeddingService(None, config)


@pytest.mark.parametrize(
    ("status", "code"),
    [(401, None), (402, None), (403, None), (429, None), (400, 30001), (200, "30001")],
)
def test_siliconflow_failure_pauses_both_paths_and_recovers(monkeypatch, status, code):
    now = 100.0
    monkeypatch.setattr("meta_agent.memory.embedding.monotonic", lambda: now)
    requests = []

    def handle(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(status, json={"code": code, "message": "private response"})
        return answer()

    async def check():
        nonlocal now
        repo = AsyncMock()
        config = settings(
            patient_embedding_url=SILICONFLOW, patient_embedding_api_key=SecretStr(TEST_KEY)
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            service = EmbeddingService(repo, config, client=client)
            with pytest.raises(PreferenceError, match="^embedding_unavailable$"):
                await service.query("本轮问题")
            now += 59
            assert service.paused
            with pytest.raises(PreferenceError, match="^embedding_unavailable$"):
                await service.query("下一轮问题")
            assert await service.backfill(SCOPE, AsyncMock(return_value=SCOPE)) == 0
            repo.missing.assert_not_awaited()
            assert len(requests) == 1
            now += 1
            assert not service.paused
            assert await service.query("恢复") == [1.0, -0.25]
            assert len(requests) == 2

    asyncio.run(check())


def test_embedding_transport_model_key_and_no_trace():
    def handle(request):
        assert request.method == "POST" and str(request.url) == settings().patient_embedding_url
        assert "authorization" not in request.headers
        assert json.loads(request.content) == {"model": "test-zh", "input": ["我睡觉的时间"]}
        return answer()

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            service = EmbeddingService(None, settings(), client=client)
            keys = {
                EmbeddingService(None, config, client=client).model_key
                for config in (
                    settings(),
                    settings(patient_embedding_dim=3),
                    settings(patient_embedding_revision="r2"),
                    settings(patient_embedding_model="other"),
                )
            }
            assert service.model_key in keys and len(keys) == 4
            with RunTrace({"run_id": "test"}, writer=None).bind() as trace:
                assert await service.query("我睡觉的时间") == [1.0, -0.25]
            assert trace.records == []
            await service.close()
            assert not client.is_closed

    asyncio.run(check())


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://name:pass@internal/v1",
        "https://internal/v1?token=private",
        "https://internal/v1#arg",
        "http://untrusted.example/v1",
        "http://169.254.169.254/",
        "file:///embeddings",
    ],
)
def test_invalid_endpoint(endpoint):
    with pytest.raises(ValueError):
        EmbeddingService(None, settings(patient_embedding_url=endpoint))


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b" " * 5000,
        [],
        {"data": []},
        {"data": [{"embedding": [1, 2]}, {"embedding": [1, 2]}]},
        {"data": [{"index": 1, "embedding": [1, 2]}]},
        {"data": [{"embedding": [1, 2, 3]}]},
        {"data": [{"embedding": [0, 0]}]},
        {"data": [{"embedding": [1, True]}]},
        {"data": [{"embedding": ["1", 2]}]},
        {"data": [{"embedding": [1, float("nan")]}]},
        {"data": [{"embedding": [1, float("inf")]}]},
    ],
)
def test_reject_invalid_embeddings(body):
    def handle(request):
        return httpx.Response(200, content=body if isinstance(body, bytes) else json.dumps(body))

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            service = EmbeddingService(None, settings(), client=client)
            with pytest.raises(PreferenceError, match="embedding_unavailable"):
                await service.query("本轮问题")

    asyncio.run(check())


def test_redirect_not_followed_and_no_request_in_exception():
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(307, headers={"location": "https://untrusted.example/"})

    async def check():
        transport = httpx.MockTransport(handle)
        async with httpx.AsyncClient(transport=transport, follow_redirects=True) as client:
            config = settings(
                patient_embedding_url=SILICONFLOW, patient_embedding_api_key=SecretStr(TEST_KEY)
            )
            with pytest.raises(PreferenceError, match="^embedding_unavailable$"):
                await EmbeddingService(None, config, client=client).query("本轮问题")
        assert len(requests) == 1

    asyncio.run(check())


def test_backfill_rechecks_authorization_and_maps_indexes_to_source():
    rows = records()

    def handle(request):
        assert json.loads(request.content)["input"] == [r.item.statement for r in rows]
        data = [{"index": 1, "embedding": [0, 1]}, {"index": 0, "embedding": [1, 0]}]
        return httpx.Response(200, json={"data": data})

    async def check():
        repo = AsyncMock()
        repo.missing.return_value = rows
        repo.index.side_effect = [True, False]
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            service = EmbeddingService(repo, settings(), client=client)
            assert await service.backfill(None, AsyncMock(return_value=None)) == 0
            assert await service.backfill(SCOPE, AsyncMock(return_value=OTHER)) == 0
            repo.missing.assert_not_awaited()
            changed = AsyncMock(side_effect=[SCOPE, SCOPE, OTHER])
            assert await service.backfill(SCOPE, changed) == 0
            repo.index.assert_not_awaited()
            assert await service.backfill(SCOPE, AsyncMock(return_value=SCOPE)) == 1
            repo.missing.assert_awaited_with(SCOPE, service.model_key, limit=3)
            assert repo.index.await_args_list == [
                call(SCOPE, rows[0], service.model_key, [1, 0]),
                call(SCOPE, rows[1], service.model_key, [0, 1]),
            ]

    asyncio.run(check())


def test_ambiguous_batch_indexes_do_not_write():
    async def check():
        def handle(request):
            data = [{"index": 0, "embedding": [0, 1]}, {"index": 0, "embedding": [1, 0]}]
            return httpx.Response(200, json={"data": data})

        repo = AsyncMock()
        repo.missing.return_value = records()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            service = EmbeddingService(repo, settings(), client=client)
            with pytest.raises(PreferenceError):
                await service.backfill(SCOPE, AsyncMock(return_value=SCOPE))
            repo.index.assert_not_awaited()

    asyncio.run(check())


def test_separate_limits_and_cancel_release_slots():
    async def check():
        started = asyncio.Event()
        done = asyncio.Event()
        count = 0

        async def handle(request):
            nonlocal count
            count += 1
            if count == 3:
                started.set()
            await done.wait()
            return answer()

        repo = AsyncMock()
        repo.missing.return_value = records()[:1]
        authorized = AsyncMock(return_value=SCOPE)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            service = EmbeddingService(repo, settings(), client=client)
            q1, q2 = [asyncio.create_task(service.query("缓存")) for _ in range(2)]
            job = asyncio.create_task(service.backfill(SCOPE, authorized))
            await asyncio.wait_for(started.wait(), timeout=0.5)
            with pytest.raises(PreferenceError):
                await service.query("超过在线并发上限")
            assert await service.backfill(SCOPE, authorized) == 0
            assert count == 3
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
            repo.index.assert_not_awaited()
            done.set()
            await asyncio.gather(q1, q2)
            repo.index.return_value = True
            assert await service.backfill(SCOPE, authorized) == 1

    asyncio.run(check())


def test_timeout():
    async def check():
        async def handle(request):
            await asyncio.Event().wait()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            config = settings(patient_embedding_timeout_seconds=0.01)
            with pytest.raises(TimeoutError):
                await EmbeddingService(None, config, client=client).query("本轮问题")

    asyncio.run(check())
