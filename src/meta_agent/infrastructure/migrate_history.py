"""
创建日期：2026-12-08
文件功能：按 PostgreSQL 稳定游标离线核对并迁移有效会话，只输出分类计数。
"""

import argparse
import asyncio
import json
import re
import sys
from collections import Counter
from dataclasses import replace

from meta_agent.application.chat_sessions import (
    binding_from_row,
    bound_meta,
    commit_import,
    inconsistent,
    parse_binding,
    prepare_import,
    prepare_legacy,
)
from meta_agent.application.legacy_conversations import read_snapshot
from meta_agent.config import Settings
from meta_agent.contracts import DomainError, utcnow
from meta_agent.infrastructure.chat_history import MySQLChatHistoryRepository, chat_history_pool
from meta_agent.infrastructure.repository import Repository
from meta_agent.orchestration.identity import trusted_scope_from_inputs


class _MigrationRepository(Repository):
    """LangGraph GetOp uses an UPDATE CTE even for a plain read. Dry runs use SELECT only."""

    async def get_raw(self, kind, scope, key):
        cursor = await self.store.conn.execute(
            "SELECT value FROM store WHERE prefix = %s AND key = %s",
            (".".join(self.namespace(kind, scope)), key),
        )
        row = await cursor.fetchone()
        return row[0] if row else None


async def _scan(repository, kind, batch_size):
    if isinstance(repository, _MigrationRepository):
        prefix = f"{repository.ROOT}.{kind}."
        after = ("", "")
        while True:
            cursor = await repository.store.conn.execute(
                "SELECT prefix, key, value FROM store "
                "WHERE starts_with(prefix, %s) AND (prefix, key) > (%s, %s) "
                "ORDER BY prefix, key LIMIT %s",
                (prefix, *after, batch_size),
            )
            rows = await cursor.fetchall()
            for namespace, key, value in rows:
                yield namespace[len(prefix) :], key, value
            if len(rows) < batch_size:
                break
            after = rows[-1][:2]
    else:
        # Tests use InMemoryStore. Only the state namespace changes during import.
        offset = 0
        while True:
            page = await repository.store.asearch(
                (repository.ROOT, kind),
                limit=batch_size,
                offset=offset,
            )
            for item in page:
                yield item.namespace[2], item.key, item.value
            if len(page) < batch_size:
                break
            offset += len(page)


def _legacy_scope(settings, user, meta):
    client = settings.legacy_conversation_client
    if not client:
        return None
    inputs = dict(meta["inputs"])
    # A historical request may have supplied both keys. The pre-v2 adapter
    # used the localized identity in preference to role.
    if "identity" in inputs:
        inputs.pop("role", None)
    scope = trusted_scope_from_inputs(inputs, user, settings.default_tenant_id)
    return replace(scope, client_id=client)


async def _candidate(repository, kind, owner, key, value, counts):
    if kind == "conversation_bindings_v2":
        binding = parse_binding(value, owner, key)
        meta = await bound_meta(repository, binding)
        if meta is None:
            counts["missing_index"] += 1
        return await prepare_import(repository, binding, meta=meta)
    if kind == "conversation_aliases_v2":
        cid = value.get("conversation_id")
        if not isinstance(cid, str) or not cid:
            raise inconsistent()
        raw = await read_snapshot(repository, "conversation_bindings_v2", owner, cid)
        if not raw:
            counts["orphan_alias"] += 1
        elif parse_binding(raw["value"], owner, cid).alias_key != key:
            raise inconsistent()
        else:
            counts["verified_alias"] += 1
        return None
    if value.get("conversation_id") != key:
        raise inconsistent()
    if value.get("status") == "deleted":
        counts["deleted"] += 1
        return None
    if re.fullmatch("[0-9a-f]{64}", owner):
        # An orphaned directory cannot be reinterpreted as a pre-v2 end-user index.
        if not await read_snapshot(repository, "conversation_bindings_v2", owner, key):
            counts["orphan_index"] += 1
        return None
    scope = _legacy_scope(repository.settings, owner, value)
    legacy = await prepare_legacy(repository, scope, key) if scope else None
    if not legacy:
        counts["rejected"] += 1
    return legacy


async def migrate_history(repository, history, *, mode="dry-run", batch_size=200):
    """The same replay-safe import path is used for --apply and --resume."""
    if mode not in {"dry-run", "apply", "resume"} or batch_size < 1:
        raise ValueError("迁移模式或批次大小无效。")
    counts = Counter(
        dict.fromkeys(
            ("eligible", "existing", "imported", "expired", "missing", "conflicts", "rejected"), 0
        )
    )
    for kind in ("conversation_bindings_v2", "conversation_index", "conversation_aliases_v2"):
        async for owner, key, raw in _scan(repository, kind, batch_size):
            try:
                if not isinstance(raw, dict) or not isinstance(raw.get("value"), dict):
                    counts["rejected"] += 1
                    continue
                if raw["expires_at"] <= utcnow().timestamp():
                    counts["expired"] += 1
                    continue
                batch = await _candidate(repository, kind, owner, key, raw["value"], counts)
                if not batch:
                    continue
                binding = batch.binding
                row = await history.get(binding.owner, binding.conversation_id)
                if row:
                    if row["status"] == "deleted":
                        counts["deleted"] += 1
                        continue
                    if binding_from_row(row).thread != binding.thread:
                        raise inconsistent()
                    await history.progress(binding.thread)
                elif batch.snapshot and batch.snapshot.get("last_turn_id"):
                    raise inconsistent()
                if mode == "dry-run":
                    await history.validate_import(
                        binding,
                        binding.thread,
                        batch.turns,
                        source=batch.source,
                        meta=batch.meta,
                        aliases=batch.aliases,
                    )
                elif await commit_import(repository, history, batch):
                    counts["imported"] += 1
                counts["existing" if row else "eligible"] += 1
                if batch.source == "unavailable":
                    counts["missing"] += 1
                    if await repository.get_raw("conversations", binding.thread, "state"):
                        counts["expired_state"] += 1
                if binding.alias_key and not batch.aliases:
                    counts["missing_alias"] += 1
                if len(batch.turns) >= repository.settings.conversation_turn_limit:
                    counts["window_only"] += 1
                counts["synthesized_times"] += batch.missing_times
            except DomainError as exc:
                if exc.code == "conversation_not_found":
                    counts["deleted_bindings"] += 1
                elif exc.code == "invalid_conversation_context":
                    counts["rejected"] += 1
                elif exc.code in {"chat_history_inconsistent", "conversation_binding_changed"}:
                    counts["conflicts"] += 1
                else:
                    raise
            except (KeyError, TypeError, ValueError, OverflowError):
                counts["rejected"] += 1
    return dict(counts)


async def run(settings, mode):
    from langgraph.store.postgres.aio import AsyncPostgresStore
    from psycopg import AsyncConnection
    from psycopg.conninfo import make_conninfo

    from meta_agent.infrastructure.container import INSTANCE_LOCK

    mysql = settings.chat_history_mysql_dsn.get_secret_value().strip()
    if not settings.postgres_dsn or not mysql:
        raise RuntimeError("历史迁移需要 PostgreSQL 和聊天 MySQL 两个独立连接配置。")
    dsn = make_conninfo(
        settings.postgres_dsn, connect_timeout=settings.postgres_connect_timeout_seconds
    )
    async with await AsyncConnection.connect(dsn, autocommit=True) as conn:
        cursor = await conn.execute("SELECT pg_try_advisory_lock(%s)", (INSTANCE_LOCK,))
        if not (await cursor.fetchone())[0]:
            raise RuntimeError("数据库已有在线实例或迁移任务，请在停写窗口执行。")
        if mode == "dry-run":
            await conn.execute("SET default_transaction_read_only = on")
        async with chat_history_pool(mysql) as pool:
            history = MySQLChatHistoryRepository(pool)
            await history.ready()
            async with AsyncPostgresStore(conn) as store:
                repository = _MigrationRepository(store, settings)
                return await migrate_history(repository, history, mode=mode)


def main():
    parser = argparse.ArgumentParser(description="停写后迁移可核验的聊天历史")
    modes = parser.add_mutually_exclusive_group(required=True)
    for mode in ("dry-run", "apply", "resume"):
        modes.add_argument("--" + mode, action="store_const", const=mode, dest="mode")
    args = parser.parse_args()
    kwargs = {"loop_factory": asyncio.SelectorEventLoop} if sys.platform == "win32" else {}
    result = asyncio.run(run(Settings(), args.mode), **kwargs)
    print(json.dumps(result, sort_keys=True))
    if result["conflicts"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
