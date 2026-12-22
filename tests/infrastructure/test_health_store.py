"""
创建日期：2026-12-17
文件功能：验证健康记忆的读写隔离、并发更正、失效与 pgvector 精确检索。
"""

import asyncio
import os
from dataclasses import replace
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from meta_agent.contracts import utcnow
from meta_agent.memory.health import HealthArgs, HealthItem, HealthScope
from meta_agent.memory.health_store import InMemoryHealthRepository, PostgresHealthRepository
from meta_agent.memory.schemas import PreferenceError

DSN = os.getenv("META_AGENT_TEST_POSTGRES_DSN", "").strip()
GOAL = HealthItem("goal", "activity", "我希望每天散步半小时", "run-a")
MODEL = "synthetic:v1:2d"


def _scope():
    return HealthScope(uuid4().hex * 2, uuid4().hex * 2, uuid4().hex * 2)


def _save(repo, scope, item=GOAL, previous=None):
    args = HealthArgs(
        action="update" if previous else "create",
        id=previous.id if previous else None,
        content={
            "kind": item.kind,
            "statement": item.statement,
            "expected_version": previous.version if previous else None,
        },
    )
    return repo.apply(scope, args, item, uuid4())


async def _sources(repo, scope):
    await repo.setup()
    await repo.setup()
    await repo.ready()
    records = await asyncio.gather(*(_save(repo, scope) for _ in range(4)))
    row = records[0]
    assert row.version == 1 and all(other == row for other in records)
    assert await _save(repo, scope, replace(GOAL, source_ref="run-b")) == row
    assert await repo.relevant(scope, ()) == []
    assert await repo.relevant(scope, ("activity",)) == [row]
    assert await repo.current(scope, []) == []
    assert await repo.current(scope, [row]) == [row]
    with pytest.raises(PreferenceError, match="invalid_memory_scope"):
        await repo.relevant(replace(scope, owner=""), ("activity",))
    for key in ("owner", "subject", "scope"):
        other = replace(scope, **{key: uuid4().hex * 2})
        assert await repo.relevant(other, ("activity",)) == []
        assert await repo.current(other, [row]) == []
        with pytest.raises(PreferenceError, match="memory_not_found"):
            await _save(repo, other, GOAL, row)
    with pytest.raises(PreferenceError, match="kind_mismatch"):
        await _save(repo, scope, replace(GOAL, kind="routine"), row)
    with pytest.raises(PreferenceError, match="invalid_memory_arguments"):
        await _save(repo, scope, HealthItem("symptom", "symptom", "我最近膝盖疼", "run-s"))
    with pytest.raises(PreferenceError, match="invalid_memory_arguments"):
        await _save(repo, scope, replace(GOAL, review_at=utcnow() - timedelta(days=1)))
    return row


async def _vectors(repo, scope, row):
    await repo.setup_vector()
    await repo.setup_vector()
    await repo.vector_ready()
    assert await repo.missing(scope, MODEL) == [row]
    assert not await repo.has_vectors(scope, MODEL, 2)
    for vector in ([], [True, 0], [0, 0], [1, float("nan")], [float("inf"), 1]):
        with pytest.raises(PreferenceError, match="invalid_embedding"):
            await repo.index(scope, row, MODEL, vector)
    assert await repo.index(scope, row, MODEL, [1, 0])
    assert await repo.has_vectors(scope, MODEL, 2)
    assert not await repo.has_vectors(scope, MODEL, 3)
    assert not await repo.has_vectors(scope, "next", 2)
    # 同一来源版本、同一模型的重复回写不能覆盖已经提交的向量。
    assert await repo.index(scope, row, MODEL, [0, 1])
    assert await repo.missing(scope, MODEL) == []
    assert await repo.missing(scope, "next") == [row]
    assert await repo.search(scope, "next", [1, 0], 0) == []
    assert await repo.search(scope, MODEL, [1, 0, 0], 0) == []
    assert await repo.search(scope, MODEL, [-1, 0], 0) == []
    assert await repo.search(scope, MODEL, [1, 0], 0.9) == [row]
    for key in ("owner", "subject", "scope"):
        other = replace(scope, **{key: uuid4().hex * 2})
        assert not await repo.index(other, row, MODEL, [1, 0])
        assert not await repo.has_vectors(other, MODEL, 2)
        assert await repo.missing(other, "next") == []
        assert await repo.search(other, MODEL, [1, 0], 0) == []

    # 不同请求号、相同内容。并发 update 保留版本、来源、时间及已有向量。
    duplicate = replace(row.item, source_ref="another-run")
    repeated = await asyncio.gather(*(_save(repo, scope, duplicate, row) for _ in range(10)))
    assert all(result == row for result in repeated)
    assert await repo.missing(scope, MODEL) == []
    assert await repo.search(scope, MODEL, [1, 0], 0.9) == [row]
    with pytest.raises(PreferenceError, match="memory_version_conflict"):
        await _save(repo, scope, duplicate, replace(row, version=row.version + 1))

    # 两次更正携带同一版本，只有一个能生效；旧索引立即失效。
    results = await asyncio.gather(
        *(
            _save(repo, scope, replace(GOAL, statement=text, source_ref="run-c"), row)
            for text in ("我希望每天步行一小时", "我希望每天跑步半小时")
        ),
        return_exceptions=True,
    )
    (fresh,) = await repo.relevant(scope, ("activity",))
    assert fresh.id == row.id and fresh.version == 2 and fresh in results
    assert any(
        isinstance(r, PreferenceError) and r.code == "memory_version_conflict" for r in results
    )
    assert await _save(repo, scope, replace(fresh.item, source_ref="repeated"), fresh) == fresh
    with pytest.raises(PreferenceError, match="memory_version_conflict"):
        await _save(repo, scope, fresh.item, row)
    assert await repo.search(scope, MODEL, [1, 0], 0) == []
    assert not await repo.has_vectors(scope, MODEL, 2)
    assert await repo.missing(scope, MODEL) == [fresh]
    assert await repo.index(scope, fresh, MODEL, [0, 1])
    assert not await repo.index(scope, row, MODEL, [1, 0])
    assert not await repo.index(scope, replace(fresh, item=GOAL), MODEL, [1, 0])

    second = await _save(repo, scope, HealthItem("routine", "sleep", "我每晚十点入睡", "run-d"))
    assert await repo.current(scope, [fresh, row, second]) == [fresh, second]
    assert await repo.current(scope, [second, fresh]) == [second, fresh]
    assert await repo.current(scope, [replace(fresh, item=GOAL)]) == []
    assert await repo.index(scope, second, MODEL, [3, 4])
    assert await repo.search(scope, MODEL, [0, 2], 0.75) == [fresh, second]
    assert await repo.search(scope, MODEL, [0, 2], 0.75, limit=1) == [fresh]
    assert await repo.search(scope, MODEL, [0, 2], 0.85) == [fresh]
    assert await repo.index(scope, second, "next", [0, 0, 1])
    assert await repo.search(scope, "next", [0, 0, 1], 0.9) == [second]
    assert await repo.search(scope, MODEL, [0, 0, 1], 0.9) == []
    return fresh


def test_duplicate_is_scoped_and_reviewed_items_keep_existing_update_rules():
    async def check():
        repo = InMemoryHealthRepository()
        scope = _scope()
        first = await _save(repo, scope)
        other = replace(scope, owner=uuid4().hex * 2)
        separate = await _save(repo, other)
        assert first.id != separate.id and first.version == separate.version == 1
        with pytest.raises(PreferenceError, match="memory_not_found"):
            await _save(repo, other, GOAL, first)
        for kind, days in (("symptom", 7), ("medication", 30)):
            expiry = utcnow() + timedelta(days=days)
            item = HealthItem(kind, kind, "本轮本人自述", "old", expiry)
            row = await _save(repo, scope, item)
            fresh = replace(item, source_ref="new", review_at=expiry + timedelta(hours=1))
            assert await _save(repo, scope, fresh) == row
            corrected = await _save(repo, scope, fresh, row)
            assert corrected.item == fresh and corrected.version == 2

    asyncio.run(check())


def test_memory_health_store():
    async def check():
        repo = InMemoryHealthRepository()
        scope = _scope()
        await _vectors(repo, scope, await _sources(repo, scope))

    asyncio.run(check())


@pytest.mark.skipif(not DSN, reason="需要独立的 META_AGENT_TEST_POSTGRES_DSN")
@pytest.mark.parametrize("vector", [False, True])
def test_postgres_health_store(vector):
    assert urlsplit(DSN).path in ("/metaagent_test", "/meta_agent_test")

    async def check():
        from psycopg_pool import AsyncConnectionPool

        scope = _scope()
        async with AsyncConnectionPool(DSN, min_size=1, max_size=4, open=False) as pool:
            async with pool.connection() as conn:
                assert conn.info.dbname == urlsplit(DSN).path[1:]
            repo = PostgresHealthRepository(pool)
            try:
                row = await _sources(repo, scope)
                if not vector:
                    return
                async with pool.connection() as conn:
                    cur = await conn.execute("SELECT to_regtype('public.vector')")
                    if not (await cur.fetchone())[0]:
                        pytest.skip("隔离库未安装 pgvector")
                fresh = await _vectors(repo, scope, row)
                # 单独破坏向量摘要：即使版本相同也不能命中，下次补写可以修复。
                async with pool.connection() as conn:
                    await conn.execute(
                        "UPDATE memory.agent_memory_embedding SET input_hash=%s WHERE memory_id=%s",
                        (bytes(32), fresh.id),
                    )
                assert await repo.missing(scope, MODEL) == [fresh]
                assert await repo.search(scope, MODEL, [0, 1], 0.9) == []
                assert await repo.index(scope, fresh, MODEL, [0, 1])
                for assignment in (
                    "state='inactive'",
                    "state='disputed'",
                    "state='active',review_at=clock_timestamp()-interval '1 second'",
                ):
                    async with pool.connection() as conn:
                        await conn.execute(
                            f"UPDATE memory.patient_health_memory SET {assignment} "
                            "WHERE memory_id=%s",
                            (fresh.id,),
                        )
                    assert await repo.relevant(scope, ("activity",)) == []
                    assert await repo.current(scope, [fresh]) == []
                    assert await repo.search(scope, MODEL, [0, 1], 0.9) == []
                    assert fresh.id not in {r.id for r in await repo.missing(scope, "next")}
                    assert not await repo.index(scope, fresh, "next", [0, 1])
                    with pytest.raises(PreferenceError, match="memory_not_found"):
                        await _save(repo, scope, fresh.item)
                    if "review_at" not in assignment:
                        with pytest.raises(PreferenceError, match="memory_not_found"):
                            await _save(repo, scope, fresh.item, fresh)
                refreshed = await _save(repo, scope, replace(fresh.item, source_ref="new"), fresh)
                assert refreshed.version == fresh.version + 1
                assert await repo.missing(scope, MODEL) == [refreshed]
                assert await repo.search(scope, MODEL, [0, 1], 0.9) == []
                assert await repo.index(scope, refreshed, MODEL, [0, 1])
                # 模拟中台物理删除本次测试数据；外键必须清除关联向量。
                async with pool.connection() as conn:
                    await conn.execute(
                        "DELETE FROM memory.patient_health_memory WHERE memory_id=%s", (fresh.id,)
                    )
                    cur = await conn.execute(
                        "SELECT 1 FROM memory.agent_memory_embedding WHERE memory_id=%s",
                        (fresh.id,),
                    )
                    assert await cur.fetchone() is None
                assert not await repo.index(scope, refreshed, MODEL, [0, 1])
                assert await repo.current(scope, [refreshed]) == []
            finally:
                async with pool.connection() as conn:
                    await conn.execute(
                        "DELETE FROM memory.patient_health_memory WHERE owner_key=%s",
                        (bytes.fromhex(scope.owner),),
                    )

    asyncio.run(check(), loop_factory=asyncio.SelectorEventLoop)
