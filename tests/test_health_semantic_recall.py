"""
创建日期：2026-12-18
文件功能：验证 P2 语义召回经合并去重后真正注入模型上下文，以及向量服务异常时的主题召回降级。
"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import httpx

from meta_agent.application.conversations import owner_key
from meta_agent.contracts import fingerprint
from meta_agent.memory.health import HealthItem, HealthRecord, HealthScope
from meta_agent.memory.health_service import HealthMemoryService
from meta_agent.memory.health_store import InMemoryHealthRepository
from meta_agent.memory.embedding import EmbeddingService
from tests.helpers.identity import patient_scope
from tests.helpers.settings import AppTestSettings

SCOPE = patient_scope("tenant", "actor", "3799")


def _scope():
    """满足 health_memory 授权的干净普通患者会话。"""
    return replace(
        SCOPE,
        identity_context_token="synthetic-proof-only",
        health_memory_consent=True,
        agent_kind="default",
        position=None,
    )


def _ctx(scope, query, min_similarity=0.5, url="http://127.0.0.1:8080/v1/embeddings"):
    settings = AppTestSettings(
        app_env="test",
        dry_run=True,
        patient_memory_enabled=True,
        patient_embedding_url=url,
        patient_embedding_model="test-zh",
        patient_embedding_revision="r1",
        patient_embedding_dim=2,
        patient_embedding_min_similarity=min_similarity,
        patient_memory_timeout_seconds=3,
    )
    return SimpleNamespace(
        scope=scope,
        settings=settings,
        query=query,
        remaining=30,
        client=SimpleNamespace(flow="", allowed_tools=None, excluded_tools=()),
        record=None,
        health_memory_unavailable=False,
        health_session=None,
    )


def _health_scope(scope):
    return HealthScope(
        owner_key(scope), fingerprint([scope.tenant_id, scope.patient_ref]), scope.scope_hash
    )


def _vector_response(handler_inputs, vector=(1.0, 0.0)):
    """构造一个回显 index、向量固定的 embeddings 响应。"""

    def handle(request):
        body = request.read()
        import json

        texts = json.loads(body)["input"]
        handler_inputs.extend(texts)
        return httpx.Response(
            200,
            json={"data": [{"index": i, "embedding": list(vector)} for i in range(len(texts))]},
        )

    return handle


async def _seed_indexed(repo, scope, model_key, statements, topic="routine", vector=(1.0, 0.0)):
    """准备已持久化并补好向量的记录（写入校验另有测试覆盖，此处只关心召回）。"""
    from meta_agent.contracts import utcnow

    hs = _health_scope(scope)
    for text in statements:
        item = HealthItem("routine", topic, text, "run1")
        row = HealthRecord(uuid4(), item, 1, utcnow())
        repo._rows[row.id] = (hs, row)
        await repo.index(hs, row, model_key, list(vector))


def test_semantic_hit_is_injected_into_model_context():
    """问题无主题词、自述主题不同，只有语义通道能召回；结果必须进入上下文。"""
    query = "之前说过的目标是什么"
    statement = "我每天差不多十点半上床"
    seen = []

    async def check():
        scope = _scope()
        ctx = _ctx(scope, query, min_similarity=0.9)
        repo = InMemoryHealthRepository()
        client = httpx.AsyncClient(transport=httpx.MockTransport(_vector_response(seen)))
        embedding = EmbeddingService(repo, ctx.settings, client=client)
        svc = HealthMemoryService(repo, embedding)
        await _seed_indexed(repo, scope, embedding.model_key, [statement], topic="routine")
        try:
            text = await svc.model_context(ctx)
            assert "<patient_health_memory>" in text
            assert statement in text
            assert '"source":"本人自述"' in text
            assert query in seen, "查询文本必须经向量服务编码一次"
        finally:
            await client.aclose()

    asyncio.run(check())


def test_structured_and_semantic_merge_dedups_and_caps_at_three():
    """主题与语义两路结果合并去重，最多注入 3 条。"""
    query = "我的睡眠和作息习惯"
    statements = [
        "我通常十点睡觉",
        "我早上七点起床",
        "我午休半小时",
        "我周末会睡懒觉",
        "我睡前不喝咖啡",
    ]
    seen = []

    async def check():
        scope = _scope()
        ctx = _ctx(scope, query, min_similarity=0.9)
        repo = InMemoryHealthRepository()
        client = httpx.AsyncClient(transport=httpx.MockTransport(_vector_response(seen)))
        embedding = EmbeddingService(repo, ctx.settings, client=client)
        svc = HealthMemoryService(repo, embedding)
        await _seed_indexed(repo, scope, embedding.model_key, statements, topic="sleep")
        try:
            text = await svc.model_context(ctx)
            # 同一条记录被两路召回只注入一次。
            for statement in statements:
                assert text.count(statement) <= 1
            injected = [s for s in statements if s in text]
            assert 1 <= len(injected) <= 3
        finally:
            await client.aclose()

    asyncio.run(check())


def test_topic_recall_still_works_when_embedding_fails():
    """向量服务异常时仍按主题召回，且本次请求不被整体禁用。"""
    query = "我的睡眠习惯"
    statement = "我通常十点睡觉"

    def handle(request):
        raise httpx.ConnectError("embedding down")

    async def check():
        scope = _scope()
        ctx = _ctx(scope, query, min_similarity=0.9)
        repo = InMemoryHealthRepository()
        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        embedding = EmbeddingService(repo, ctx.settings, client=client)
        svc = HealthMemoryService(repo, embedding)
        await _seed_indexed(repo, scope, embedding.model_key, [statement], topic="sleep")
        try:
            text = await svc.model_context(ctx)
            assert "<patient_health_memory>" in text
            assert statement in text
            assert ctx.health_memory_unavailable is False
        finally:
            await client.aclose()

    asyncio.run(check())


def test_private_query_is_never_sent_to_embedding_service():
    """含凭证的问题不发送到向量服务。"""
    query = "我的健康记忆里 token=abc123 那条睡眠记录"
    statement = "我通常十点睡觉"
    seen = []

    async def check():
        scope = _scope()
        ctx = _ctx(scope, query, min_similarity=0.9)
        repo = InMemoryHealthRepository()
        client = httpx.AsyncClient(transport=httpx.MockTransport(_vector_response(seen)))
        embedding = EmbeddingService(repo, ctx.settings, client=client)
        svc = HealthMemoryService(repo, embedding)
        await _seed_indexed(repo, scope, embedding.model_key, [statement], topic="sleep")
        try:
            await svc.model_context(ctx)
            # 私有问题不走语义通道；查询原文绝不进入向量请求。
            assert all(query not in text for text in seen)
        finally:
            await client.aclose()

    asyncio.run(check())
