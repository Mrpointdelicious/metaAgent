"""
创建日期：2026-12-03
文件功能：通过异步连接池读写既有 MySQL project 库内的两张患者记忆表。
"""

from contextlib import asynccontextmanager
from datetime import UTC
from ssl import create_default_context
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID

import aiomysql

from meta_agent.contracts import utcnow
from meta_agent.memory.health import HealthItem, HealthRecord, revised_record
from meta_agent.memory.repository import validate_owner
from meta_agent.memory.schemas import (
    MemoryChange,
    Preference,
    PreferenceError,
    PreferenceRecord,
    PreferenceSnapshot,
)

STYLE = "project.patient_response_preference"
HEALTH = "project.patient_health_memory"
SCOPE = "owner_key=UNHEX(%s) AND subject_key=UNHEX(%s) AND scope_key=UNHEX(%s)"


@asynccontextmanager
async def project_pool(dsn):
    url = urlsplit(dsn)
    options = parse_qs(url.query, keep_blank_values=True)
    if (
        url.scheme != "mysql"
        or not url.hostname
        or not url.username
        or url.path not in ("", "/", "/project")
        or url.fragment
        or options not in ({}, {"ssl": ["true"]})
    ):
        raise ValueError("患者记忆连接应为 mysql://user:password@host:port/project")
    pool = await aiomysql.create_pool(
        host=url.hostname,
        port=url.port or 3306,
        user=unquote(url.username),
        password=unquote(url.password or ""),
        db="project",
        charset="utf8mb4",
        init_command="SET time_zone = '+00:00'",
        autocommit=True,
        connect_timeout=5,
        ssl=create_default_context() if options else None,
        minsize=0,
        maxsize=8,
        pool_recycle=300,
    )
    try:
        yield pool
    finally:
        pool.close()
        await pool.wait_closed()


def _aware(value):
    return value.replace(tzinfo=UTC) if value else None


def _scope_keys(scope):
    return scope.owner, scope.subject, scope.scope


def _health_record(row):
    item = HealthItem(
        kind=row["kind"],
        topic=row["topic"],
        item_key=row["item_key"].hex(),
        source_ref=row["source_ref"],
        statement=row["statement_text"],
        report_revision=row["report_revision"],
        source_snapshot=row["source_snapshot"].hex() if row["source_snapshot"] else None,
        page_no=row["page_no"],
        block_ref=row["block_ref"],
        observed_on=row["observed_on"],
        confirmed_at=_aware(row["confirmed_at"]),
        confirmation_ref=row["confirmation_ref"],
        review_at=_aware(row["review_at"]),
        state=row["state"],
    )
    return HealthRecord(
        UUID(bytes=row["memory_id"]), item, row["version"], _aware(row["updated_at"])
    )


def _health_values(item):
    return (
        item.topic,
        item.source_ref,
        item.statement,
        item.report_revision,
        item.source_snapshot,
        item.page_no,
        item.block_ref,
        item.observed_on,
        item.confirmed_at,
        item.confirmation_ref,
        item.review_at,
        item.state,
    )


class MySQLMemoryRepository:
    def __init__(self, pool):
        self.pool = pool

    @asynccontextmanager
    async def transaction(self):
        async with self.pool.acquire() as conn:
            await conn.begin()
            try:
                async with conn.cursor(aiomysql.DictCursor) as cursor:
                    yield cursor
                await conn.commit()
            except BaseException:
                if not conn.closed:
                    await conn.rollback()
                raise

    async def snapshot(self, owner):
        validate_owner(owner)
        async with self.pool.acquire() as conn, conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                f"SELECT * FROM {STYLE} WHERE owner_key=UNHEX(%s) ORDER BY preference_key", (owner,)
            )
            return PreferenceSnapshot(
                tuple(
                    PreferenceRecord(
                        UUID(bytes=r["memory_id"]),
                        Preference(key=r["preference_key"], value=r["preference_value"]),
                        _aware(r["created_at"]),
                        _aware(r["updated_at"]),
                    )
                    for r in await cur.fetchall()
                )
            )

    async def apply(self, owner, args, generated_id):
        validate_owner(owner)
        key, value = args.content.key, args.content.value
        async with self.transaction() as cur:
            if args.action == "create":
                await cur.execute(
                    f"INSERT INTO {STYLE} (owner_key,memory_id,preference_key,preference_value) "
                    "VALUES (UNHEX(%s),UNHEX(%s),%s,%s) "
                    "ON DUPLICATE KEY UPDATE memory_id=memory_id",
                    (owner, generated_id.hex, key, value),
                )
                await cur.execute(
                    f"SELECT * FROM {STYLE} WHERE owner_key=UNHEX(%s) AND preference_key=%s "
                    "FOR UPDATE",
                    (owner, key),
                )
            else:
                await cur.execute(
                    f"SELECT * FROM {STYLE} WHERE owner_key=UNHEX(%s) AND memory_id=UNHEX(%s) "
                    "FOR UPDATE",
                    (owner, args.id.hex),
                )
            row = await cur.fetchone()
            if not row:
                raise PreferenceError("memory_not_found")
            if row["preference_key"] != key:
                raise PreferenceError("memory_key_mismatch")
            if row["preference_value"] != value:
                await cur.execute(
                    f"UPDATE {STYLE} SET preference_value=%s,updated_at=UTC_TIMESTAMP(6) "
                    "WHERE owner_key=UNHEX(%s) AND preference_key=%s",
                    (value, owner, key),
                )
            return MemoryChange("saved", UUID(bytes=row["memory_id"]))

    async def relevant(self, scope, topics, *, only_reports=False):
        if not topics:
            return ()
        marks = ",".join(["%s"] * len(topics))
        kind_filter = "AND kind='report_link' " if only_reports else ""
        async with self.pool.acquire() as conn, conn.cursor(aiomysql.DictCursor) as cur:
            await cur.execute(
                f"SELECT * FROM {HEALTH} WHERE {SCOPE} AND state='active' "
                f"AND topic IN ({marks}) AND (review_at IS NULL OR review_at>UTC_TIMESTAMP(6)) "
                f"{kind_filter}ORDER BY updated_at DESC,memory_id LIMIT 3",
                (*_scope_keys(scope), *topics),
            )
            return tuple(_health_record(row) for row in await cur.fetchall())

    async def apply_health(self, scope, args, item, generated_id):
        keys = _scope_keys(scope)
        attrs = (
            "topic",
            "source_ref",
            "statement_text",
            "report_revision",
            "source_snapshot",
            "page_no",
            "block_ref",
            "observed_on",
            "confirmed_at",
            "confirmation_ref",
            "review_at",
            "state",
        )
        field_marks = tuple("UNHEX(%s)" if name == "source_snapshot" else "%s" for name in attrs)
        async with self.transaction() as cur:
            inserted = False
            if args.action == "create":
                values = (
                    generated_id.hex,
                    *keys,
                    item.kind,
                    item.item_key,
                    "report" if item.kind == "report_link" else "patient_turn",
                    *_health_values(item),
                )
                marks = ",".join(("UNHEX(%s)",) * 4 + ("%s", "UNHEX(%s)", "%s") + field_marks)
                await cur.execute(
                    f"INSERT INTO {HEALTH} (memory_id,owner_key,subject_key,scope_key,kind,"
                    f"item_key,source_kind,{','.join(attrs)}) VALUES ({marks}) "
                    "ON DUPLICATE KEY UPDATE memory_id=memory_id",
                    values,
                )
                inserted = cur.rowcount == 1
                predicate, params = "kind=%s AND item_key=UNHEX(%s)", (item.kind, item.item_key)
            else:
                predicate, params = "memory_id=UNHEX(%s)", (args.id.hex,)
            await cur.execute(
                f"SELECT * FROM {HEALTH} WHERE {SCOPE} AND {predicate} FOR UPDATE", (*keys, *params)
            )
            row = await cur.fetchone()
            if not row:
                raise PreferenceError("memory_not_found")
            previous = _health_record(row)
            if inserted:
                return previous
            record = revised_record(previous, args, item, generated_id, utcnow())
            if record.version != previous.version:
                assignments = ",".join(
                    f"{field}={mark}" for field, mark in zip(attrs, field_marks, strict=True)
                )
                await cur.execute(
                    f"UPDATE {HEALTH} SET {assignments},version=%s,updated_at=%s "
                    f"WHERE {SCOPE} AND memory_id=UNHEX(%s)",
                    (
                        *_health_values(item),
                        record.version,
                        record.updated_at,
                        *keys,
                        record.id.hex,
                    ),
                )
            return record
