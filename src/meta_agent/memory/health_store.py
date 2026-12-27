"""
创建日期：2026-12-17
文件功能：持久化患者本人健康自述，按授权范围回源校验可重建的语义索引。
"""

import json
import math
import re
from array import array
from dataclasses import dataclass
from hashlib import sha256
from importlib.resources import files
from typing import Literal
from uuid import UUID

from meta_agent.contracts import utcnow
from meta_agent.memory.health import HealthArgs, HealthItem, HealthRecord, HealthScope
from meta_agent.memory.schemas import PreferenceError


@dataclass(frozen=True)
class HealthWriteResult:
    record: HealthRecord
    change: Literal["created", "updated", "unchanged"]


def _same_content(current: HealthRecord, item: HealthItem) -> bool:
    # 相同自述仅句末标点或来源轮次不同，沿用原记录与复核期。
    old = current.item
    return (
        _active(current)
        and old.kind == item.kind
        and old.topic == item.topic
        and old.statement.rstrip("。！!；;.") == item.statement.rstrip("。！!；;.")
    )


def _keys(scope: HealthScope) -> tuple[bytes, ...]:
    values = (scope.owner, scope.subject, scope.scope)
    if not all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v) for v in values):
        raise PreferenceError("invalid_memory_scope")
    return tuple(bytes.fromhex(v) for v in values)


def _digest(item: HealthItem) -> bytes:
    return sha256(item.statement.encode("utf-8")).digest()


def _validate(args: HealthArgs, item: HealthItem) -> None:
    if (
        item.kind != args.content.kind
        or item.statement != args.content.statement
        or len(item.statement.strip()) < 2
        or not item.topic.strip()
        or len(item.topic) > 32
        or not item.source_ref.strip()
        or len(item.source_ref) > 191
        or "\x00" in item.statement + item.source_ref + item.topic
        or (item.kind in ("symptom", "medication") and item.review_at is None)
        or (
            item.review_at is not None
            and (item.review_at.utcoffset() is None or item.review_at <= utcnow())
        )
    ):
        raise PreferenceError("invalid_memory_arguments")


def _check_update(row: HealthRecord | None, args: HealthArgs) -> None:
    if row is None:
        raise PreferenceError("memory_not_found")
    if row.item.kind != args.content.kind:
        raise PreferenceError("memory_kind_mismatch")
    if row.version != args.content.expected_version:
        raise PreferenceError("memory_version_conflict")


def _vector(model_key: str, embedding: list[float]) -> list[float]:
    # 与 pgvector 的 float4 精度一致，转换后重新检查下溢、溢出和非有限值。
    if not model_key.strip() or len(model_key) > 256 or "\x00" in model_key:
        raise PreferenceError("invalid_embedding_model")
    if not all(type(n) in (int, float) for n in embedding):
        raise PreferenceError("invalid_embedding")
    try:
        values = array("f", embedding).tolist()
    except (TypeError, ValueError, OverflowError) as exc:
        raise PreferenceError("invalid_embedding") from exc
    if not any(values) or not all(map(math.isfinite, values)):
        raise PreferenceError("invalid_embedding")
    return values


def _active(row: HealthRecord) -> bool:
    return row.item.review_at is None or row.item.review_at > utcnow()


def _unchanged(rows, current):
    # 召回与提示词构建之间可能发生更正。旧命中不能替新版本背书。
    fresh = {row.id: row for row in current}
    return [fresh[row.id] for row in rows if fresh.get(row.id) == row]


class InMemoryHealthRepository:
    """开发和测试用。同一事件循环中的操作不在校验与写入之间让出控制权。"""

    def __init__(self):
        self._rows: dict[UUID, tuple[HealthScope, HealthRecord]] = {}
        self._vectors: dict[tuple[UUID, str], tuple[int, bytes, list[float]]] = {}

    async def setup(self):
        pass

    async def setup_vector(self):
        pass

    async def ready(self):
        pass

    async def vector_ready(self):
        pass

    def _rows_for(self, scope):
        _keys(scope)
        return [row for owner, row in self._rows.values() if owner == scope]

    async def adopt_legacy(self, old: HealthScope, new: HealthScope) -> int:
        seen = {(r.item.kind, _digest(r.item)) for r in self._rows_for(new)}
        moved = 0
        for row in self._rows_for(old):
            if (row.item.kind, _digest(row.item)) not in seen:
                self._rows[row.id] = (new, row)
                moved += 1
        return moved

    def _eligible(self, scope):
        return sorted(
            (r for r in self._rows_for(scope) if _active(r)),
            key=lambda r: (-r.updated_at.timestamp(), r.id),
        )

    async def apply(
        self, scope: HealthScope, args: HealthArgs, item: HealthItem, generated_id: UUID
    ) -> HealthRecord:
        return (await self.apply_with_result(scope, args, item, generated_id)).record

    async def apply_with_result(
        self, scope: HealthScope, args: HealthArgs, item: HealthItem, generated_id: UUID
    ) -> HealthWriteResult:
        _validate(args, item)
        rows = self._rows_for(scope)
        previous = next((r for r in rows if r.id == args.id), None)
        if args.action == "update":
            _check_update(previous, args)
            if _same_content(previous, item):
                return HealthWriteResult(previous, "unchanged")
        for row in rows:
            if row.item.kind != item.kind or row.item.statement.rstrip(
                "。！!；;."
            ) != item.statement.rstrip("。！!；;."):
                continue
            if args.action == "create":
                if not _active(row):
                    raise PreferenceError("memory_not_found")
                return HealthWriteResult(row, "unchanged")
            if row.id != args.id:
                raise PreferenceError("memory_conflict")
        if previous:
            result = HealthRecord(previous.id, item, previous.version + 1, utcnow())
        else:
            if generated_id in self._rows:
                raise PreferenceError("memory_conflict")
            result = HealthRecord(generated_id, item, 1, utcnow())
        self._rows[result.id] = (scope, result)
        return HealthWriteResult(result, "updated" if previous else "created")

    async def relevant(
        self, scope, topics: tuple[str, ...], limit: int | None = None
    ) -> list[HealthRecord]:
        return [r for r in self._eligible(scope) if r.item.topic in topics][:limit]

    async def by_kind(
        self,
        scope: HealthScope,
        kinds: tuple[str, ...],
        *,
        topic: str | None = None,
        limit: int | None = None,
    ) -> list[HealthRecord]:
        return [
            r
            for r in self._eligible(scope)
            if r.item.kind in kinds and (topic is None or r.item.topic == topic)
        ][:limit]

    async def current(self, scope, rows: list[HealthRecord]) -> list[HealthRecord]:
        return _unchanged(rows, self._eligible(scope))

    def _embedding(self, row, model_key):
        entry = self._vectors.get((row.id, model_key))
        if entry and entry[:2] == (row.version, _digest(row.item)):
            return entry[2]
        return None

    async def missing(self, scope, model_key: str, limit=3) -> list[HealthRecord]:
        return [r for r in self._eligible(scope) if self._embedding(r, model_key) is None][:limit]

    async def has_vectors(
        self, scope, model_key: str, dim: int, *, kinds: tuple[str, ...] | None = None
    ) -> bool:
        return any(
            len(vector) == dim
            for row in self._eligible(scope)
            if kinds is None or row.item.kind in kinds
            if (vector := self._embedding(row, model_key)) is not None
        )

    async def index(self, scope, row: HealthRecord, model_key: str, embedding: list[float]) -> bool:
        _keys(scope)
        values = _vector(model_key, embedding)
        if self._rows.get(row.id) != (scope, row) or not _active(row):
            return False
        if self._embedding(row, model_key) is None:
            self._vectors[row.id, model_key] = (row.version, _digest(row.item), values)
        return True

    async def search(
        self,
        scope,
        model_key: str,
        embedding: list[float],
        threshold: float | None = None,
        limit: int | None = None,
        *,
        kinds: tuple[str, ...] | None = None,
    ) -> list[HealthRecord]:
        query = _vector(model_key, embedding)
        matches = []
        for row in self._eligible(scope):
            if kinds is not None and row.item.kind not in kinds:
                continue
            vector = self._embedding(row, model_key)
            if vector is None or len(vector) != len(query):
                continue
            score = math.sumprod(vector, query) / (math.hypot(*vector) * math.hypot(*query))
            if threshold is None or score >= threshold:
                matches.append((score, row))
        matches.sort(key=lambda pair: -pair[0])
        return [row for _, row in matches[:limit]]


_FIELDS = (
    "h.memory_id,h.kind,h.topic,h.statement_text,h.source_ref,h.review_at,h.version,h.updated_at"
)
_SCOPE = "h.owner_key=%s AND h.subject_key=%s AND h.scope_key=%s AND h.state='active'"
_VALID = _SCOPE + " AND (h.review_at IS NULL OR h.review_at > statement_timestamp())"
_ORDER = " ORDER BY h.updated_at DESC,h.memory_id LIMIT %s"
_MATCH = (
    "e.memory_id=h.memory_id AND e.model_key=%s "
    "AND e.source_version=h.version AND e.input_hash=h.input_hash"
)
_ELIGIBLE_VECTORS = (
    "FROM memory.patient_health_memory h "
    f"JOIN memory.agent_memory_embedding e ON {_MATCH} "
    f"WHERE {_VALID} AND e.embedding_dim=%s"
)


def _eligible_vectors(scope, model_key, dim, kinds):
    params = (model_key, *_keys(scope), dim)
    if kinds is None:
        return _ELIGIBLE_VECTORS, params
    return _ELIGIBLE_VECTORS + " AND h.kind=ANY(%s)", (*params, list(kinds))


def _record(row) -> HealthRecord:
    return HealthRecord(row[0], HealthItem(*row[1:6]), row[6], row[7])


class PostgresHealthRepository:
    def __init__(self, pool):
        self.pool = pool

    async def adopt_legacy(self, old: HealthScope, new: HealthScope) -> int:
        """原位换归属，保留来源、版本、状态、复核期和向量。已有相同记录优先。"""
        from psycopg.errors import UniqueViolation

        target = _keys(new)
        try:
            async with self.pool.connection() as conn, conn.transaction():
                cur = await conn.execute(
                    "UPDATE memory.patient_health_memory h "
                    "SET owner_key=%s,subject_key=%s,scope_key=%s "
                    "WHERE h.owner_key=%s AND h.subject_key=%s AND h.scope_key=%s "
                    "AND NOT EXISTS (SELECT 1 FROM memory.patient_health_memory n "
                    "WHERE n.owner_key=%s AND n.subject_key=%s AND n.scope_key=%s "
                    "AND n.kind=h.kind AND n.input_hash=h.input_hash)",
                    (*target, *_keys(old), *target),
                )
                return cur.rowcount
        except UniqueViolation:
            # 两个旧入口同时遇到相同自述，保留已提交版本，其余记录下轮再迁。
            return 0

    async def _setup(self, name):
        sql = files("meta_agent.memory").joinpath(name).read_text(encoding="utf-8")
        async with self.pool.connection() as conn, conn.transaction():
            await conn.execute(sql)

    async def setup(self):
        await self._setup("health.sql")

    async def setup_vector(self):
        await self._setup("vector.sql")

    async def ready(self):
        async with self.pool.connection() as conn:
            await conn.execute(
                f"SELECT {_FIELDS},h.owner_key,h.subject_key,h.scope_key,h.input_hash,h.state "
                "FROM memory.patient_health_memory h LIMIT 0"
            )

    async def vector_ready(self):
        async with self.pool.connection() as conn:
            await conn.execute(
                "SELECT memory_id,model_key,source_version,input_hash,embedding_dim,"
                "embedding OPERATOR(public.<=>) embedding "
                "FROM memory.agent_memory_embedding LIMIT 0"
            )

    async def apply(
        self, scope: HealthScope, args: HealthArgs, item: HealthItem, generated_id: UUID
    ) -> HealthRecord:
        return (await self.apply_with_result(scope, args, item, generated_id)).record

    async def apply_with_result(
        self, scope: HealthScope, args: HealthArgs, item: HealthItem, generated_id: UUID
    ) -> HealthWriteResult:
        from psycopg.errors import UniqueViolation

        _validate(args, item)
        keys = _keys(scope)
        values = (item.topic, item.statement, _digest(item), item.source_ref, item.review_at)
        try:
            async with self.pool.connection() as conn, conn.transaction():
                if args.action == "create":
                    # 旧记录可能省略句末标点。按患者与类别查重，内容哈希仍用于并发插入约束。
                    cur = await conn.execute(
                        f"SELECT {_FIELDS},h.state FROM memory.patient_health_memory h "
                        "WHERE h.owner_key=%s AND h.subject_key=%s AND h.scope_key=%s "
                        "AND h.kind=%s AND rtrim(h.statement_text,'。！!；;.')=%s "
                        "ORDER BY (h.input_hash=%s) DESC,h.updated_at DESC LIMIT 1 FOR UPDATE",
                        (*keys, item.kind, item.statement.rstrip("。！!；;."), _digest(item)),
                    )
                    if prior := await cur.fetchone():
                        record = _record(prior)
                        if prior[-1] != "active" or not _active(record):
                            raise PreferenceError("memory_not_found")
                        return HealthWriteResult(record, "unchanged")
                    cur = await conn.execute(
                        "INSERT INTO memory.patient_health_memory AS h "
                        "(memory_id,owner_key,subject_key,scope_key,kind,topic,statement_text,"
                        "input_hash,source_ref,review_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT ON CONSTRAINT uq_health_statement DO NOTHING "
                        f"RETURNING {_FIELDS}",
                        (generated_id, *keys, item.kind, *values),
                    )
                    if inserted := await cur.fetchone():
                        return HealthWriteResult(_record(inserted), "created")
                    # 重复保存不能延长复核期、覆盖原来源或重新激活已停用的记忆。
                    cur = await conn.execute(
                        f"SELECT {_FIELDS} FROM memory.patient_health_memory h "
                        f"WHERE {_VALID} AND h.kind=%s AND h.input_hash=%s",
                        (*keys, item.kind, _digest(item)),
                    )
                    if existing := await cur.fetchone():
                        return HealthWriteResult(_record(existing), "unchanged")
                    raise PreferenceError("memory_not_found")

                # 明确更正允许替换已过复核期的内容，但须先核对作用域、状态、类别和版本。
                cur = await conn.execute(
                    f"SELECT {_FIELDS} FROM memory.patient_health_memory h "
                    f"WHERE {_SCOPE} AND h.memory_id=%s FOR UPDATE",
                    (*keys, args.id),
                )
                raw = await cur.fetchone()
                current = _record(raw) if raw else None
                _check_update(current, args)
                if _same_content(current, item):
                    return HealthWriteResult(current, "unchanged")
                cur = await conn.execute(
                    "UPDATE memory.patient_health_memory AS h SET topic=%s,statement_text=%s,"
                    "input_hash=%s,source_ref=%s,review_at=%s,version=version+1,"
                    f"updated_at=clock_timestamp() WHERE {_SCOPE} AND h.memory_id=%s "
                    f"RETURNING {_FIELDS}",
                    (*values, *keys, args.id),
                )
                return HealthWriteResult(_record(await cur.fetchone()), "updated")
        except UniqueViolation:
            raise PreferenceError("memory_conflict") from None

    async def _read(self, sql, params) -> list[HealthRecord]:
        async with self.pool.connection() as conn:
            cur = await conn.execute(sql, params)
            return [_record(row) for row in await cur.fetchall()]

    async def relevant(
        self, scope, topics: tuple[str, ...], limit: int | None = None
    ) -> list[HealthRecord]:
        if not topics:
            return []
        return await self._read(
            f"SELECT {_FIELDS} FROM memory.patient_health_memory h "
            f"WHERE {_VALID} AND h.topic=ANY(%s)" + _ORDER,
            (*_keys(scope), list(topics), limit),
        )

    async def by_kind(
        self,
        scope: HealthScope,
        kinds: tuple[str, ...],
        *,
        topic: str | None = None,
        limit: int | None = None,
    ) -> list[HealthRecord]:
        topic_filter = " AND h.topic=%s" if topic is not None else ""
        params = (*_keys(scope), list(kinds))
        if topic is not None:
            params += (topic,)
        return await self._read(
            f"SELECT {_FIELDS} FROM memory.patient_health_memory h "
            f"WHERE {_VALID} AND h.kind=ANY(%s)" + topic_filter + _ORDER,
            (*params, limit),
        )

    async def current(self, scope, rows: list[HealthRecord]) -> list[HealthRecord]:
        if not rows:
            return []
        current = await self._read(
            f"SELECT {_FIELDS} FROM memory.patient_health_memory h "
            f"WHERE {_VALID} AND h.memory_id=ANY(%s)",
            (*_keys(scope), [row.id for row in rows]),
        )
        return _unchanged(rows, current)

    async def missing(self, scope, model_key: str, limit=3) -> list[HealthRecord]:
        return await self._read(
            f"SELECT {_FIELDS} FROM memory.patient_health_memory h "
            f"WHERE {_VALID} AND NOT EXISTS "
            f"(SELECT 1 FROM memory.agent_memory_embedding e WHERE {_MATCH})" + _ORDER,
            (*_keys(scope), model_key, limit),
        )

    async def has_vectors(
        self, scope, model_key: str, dim: int, *, kinds: tuple[str, ...] | None = None
    ) -> bool:
        eligible, params = _eligible_vectors(scope, model_key, dim, kinds)
        async with self.pool.connection() as conn:
            cur = await conn.execute(f"SELECT EXISTS (SELECT 1 {eligible})", params)
            return (await cur.fetchone())[0]

    async def index(self, scope, row: HealthRecord, model_key: str, embedding: list[float]) -> bool:
        values = _vector(model_key, embedding)
        async with self.pool.connection() as conn, conn.transaction():
            # 生成向量在事务之外。回写时重新锁定源行，拒绝生成期间发生的更正或失效。
            cur = await conn.execute(
                f"SELECT {_FIELDS} FROM memory.patient_health_memory h "
                f"WHERE {_VALID} AND h.memory_id=%s FOR UPDATE",
                (*_keys(scope), row.id),
            )
            current = await cur.fetchone()
            if not current or _record(current) != row:
                return False
            await conn.execute(
                "INSERT INTO memory.agent_memory_embedding AS e "
                "(memory_id,model_key,source_version,input_hash,embedding_dim,embedding) "
                "VALUES (%s,%s,%s,%s,%s,%s::public.vector) "
                "ON CONFLICT (memory_id,model_key) DO UPDATE SET "
                "source_version=EXCLUDED.source_version,input_hash=EXCLUDED.input_hash,"
                "embedding_dim=EXCLUDED.embedding_dim,embedding=EXCLUDED.embedding,"
                "indexed_at=clock_timestamp() WHERE e.source_version<>EXCLUDED.source_version "
                "OR e.input_hash<>EXCLUDED.input_hash",
                (
                    row.id,
                    model_key,
                    row.version,
                    _digest(row.item),
                    len(values),
                    json.dumps(values),
                ),
            )
            return True

    async def search(
        self,
        scope,
        model_key: str,
        embedding: list[float],
        threshold: float | None = None,
        limit: int | None = None,
        *,
        kinds: tuple[str, ...] | None = None,
    ) -> list[HealthRecord]:
        query = _vector(model_key, embedding)
        eligible, params = _eligible_vectors(scope, model_key, len(query), kinds)
        params += (json.dumps(query),)
        score_filter = ""
        if threshold is not None:
            score_filter = " WHERE score BETWEEN %s AND 1"
            params += (threshold,)
        # 先物化同一授权范围和维度的候选，防止优化器提前计算不同维度向量的距离。
        return await self._read(
            f"WITH eligible AS MATERIALIZED (SELECT {_FIELDS},e.embedding {eligible}), "
            "ranked AS (SELECT *,1-(embedding OPERATOR(public.<=>) %s::public.vector) AS score "
            "FROM eligible) "
            f"SELECT {_FIELDS} FROM ranked h{score_filter} "
            "ORDER BY score DESC,h.updated_at DESC,h.memory_id LIMIT %s",
            (*params, limit),
        )
