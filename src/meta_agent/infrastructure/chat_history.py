"""
创建日期：2026-12-08
文件功能：管理长期聊天目录、外部会话别名与逐轮历史，提供 MySQL 和内存实现。
"""

import asyncio
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime
from ssl import create_default_context
from urllib.parse import parse_qs, unquote, urlsplit

import aiomysql
from pymysql import MySQLError

from meta_agent.adapters.chat_content import (
    sanitize_history_text,
    sanitize_public_inputs,
    strip_signed_report_urls,
)
from meta_agent.archive.trace import admission, span
from meta_agent.contracts import ConversationProgress, DomainError, HistoryTurn
from meta_agent.orchestration.identity import owner_key, thread_id_for_scope

_IDENTITY = ("tenant_id", "end_user_id", "role", "client_id")
_WIDTHS = {
    "owner_key": 64,
    "tenant_id": 256,
    "end_user_id": 160,
    "role": 32,
    "client_id": 256,
    "conversation_id": 160,
    "thread_id": 64,
    "authorization_scope": 64,
    "agent_kind": 32,
    "consultation_context": 64,
    "consultation_id": 256,
    "position": 256,
    "origin_default_conversation_id": 160,
    "source_app": 256,
    "caller_conversation_id": 256,
    "space_id": 256,
    "last_turn_id": 128,
}
_BINDING = (
    "conversation_id",
    "authorization_scope",
    "access_version",
    "agent_kind",
    "consultation_context",
    "consultation_id",
    "position",
    "origin_default_conversation_id",
    "source_app",
    "caller_conversation_id",
)
_FIELDS = (
    "owner_key",
    *_IDENTITY,
    *_BINDING,
    "thread_id",
    "space_id",
    "name",
    "public_inputs",
    "status",
    "source",
    "source_count",
    "next_seq",
    "last_turn_id",
    "created_at",
    "updated_at",
)
_COLUMNS = ", ".join(f"`{key}`" for key in _FIELDS)
_TURN_COLUMNS = "thread_id, turn_id, seq, user_text, assistant_text, display_json, created_at"
_INSERT_TURN = (
    f"INSERT INTO agent_conversation_turn ({_TURN_COLUMNS}) VALUES (%s,%s,%s,%s,%s,%s,%s)"
)


@asynccontextmanager
async def chat_history_pool(dsn: str, *, maxsize: int = 8):
    """Use a separate pool even if patient memory uses the same database."""
    url = urlsplit(dsn)
    options = parse_qs(url.query, keep_blank_values=True)
    db = unquote(url.path.lstrip("/")) or "project"
    if (
        url.scheme != "mysql"
        or not url.hostname
        or not url.username
        or "/" in db
        or url.fragment
        or options not in ({}, {"ssl": ["true"]})
    ):
        raise ValueError("聊天历史连接应为 mysql://user:password@host:port/database")
    pool = await aiomysql.create_pool(
        host=url.hostname,
        port=url.port or 3306,
        user=unquote(url.username),
        password=unquote(url.password or ""),
        db=db,
        charset="utf8mb4",
        init_command="SET time_zone = '+00:00'",
        autocommit=True,
        connect_timeout=5,
        ssl=create_default_context() if options else None,
        minsize=0,
        maxsize=maxsize,
        pool_recycle=300,
    )
    try:
        yield pool
    finally:
        pool.close()
        await pool.wait_closed()


def _conflict():
    return DomainError("conversation_binding_changed", "会话归属不能修改。")


def _inconsistent():
    return DomainError("chat_history_inconsistent", "聊天历史进度不一致，已停止追加。")


def _unavailable():
    return DomainError(
        "chat_history_unavailable",
        "聊天历史存储暂不可用，请稍后重试。",
        retryable=True,
        outcome="unavailable",
    )


def _utc(ts):
    return datetime.fromtimestamp(ts, UTC).replace(tzinfo=None)


def _timestamp(dt):
    return dt.replace(tzinfo=UTC).timestamp()


def _validate_keys(fields):
    # MySQL can silently truncate strings in installations without strict SQL mode.
    for key, width in _WIDTHS.items():
        value = fields.get(key)
        if not value:
            continue
        if len(value) > width:
            raise DomainError("invalid_conversation_context", "会话标识或场景长度超过存储限制。")
        # Never redact an identifier and accidentally join two different accounts.
        if strip_signed_report_urls(value) != value:
            raise DomainError("invalid_conversation_context", "会话标识或位置不能携带访问凭据。")


def _identity(binding, scope):
    if scope is not None and (
        owner_key(scope) != binding.owner or scope.scope_hash != binding.authorization_scope
    ):
        raise _conflict()
    values = {key: getattr(scope, key, None) for key in _IDENTITY}
    _validate_keys(values)
    return values


def _check_binding(row, binding, thread_id):
    if (
        not row
        or row["owner_key"] != binding.owner
        or row["thread_id"] != thread_id
        or row["status"] not in {"normal", "pending"}
        or any(row[key] != getattr(binding, key) for key in _BINDING)
    ):
        raise _conflict()


def _metadata(name, inputs):
    return (sanitize_history_text(name or "")[:50] or "新对话"), sanitize_public_inputs(inputs)


def _seed(binding, thread_id, turns, source, meta, scope):
    expected = thread_id_for_scope(
        binding.authorization_scope,
        binding.agent_kind,
        binding.consultation_context,
        binding.conversation_id,
    )
    meta = meta or {}
    if (
        expected != thread_id
        or meta.get("thread_id", thread_id) != thread_id
        or meta.get("conversation_id", binding.conversation_id) != binding.conversation_id
        or meta.get("status", "normal") != "normal"
    ):
        raise _conflict()
    if any(t.seq != i or not 1 <= len(t.turn_id) <= 128 for i, t in enumerate(turns)):
        raise _inconsistent()
    if len({t.turn_id for t in turns}) != len(turns):
        raise _inconsistent()
    progress = ConversationProgress(
        source=source,
        source_count=len(turns),
        next_seq=len(turns),
        last_turn_id=turns[-1].turn_id if turns else None,
    )
    name, inputs = _metadata(
        meta.get("name") or (turns[0].user if turns else ""), meta.get("inputs", {})
    )
    created = meta.get("created_at", binding.created_at)
    row = {
        "owner_key": binding.owner,
        "thread_id": thread_id,
        **_identity(binding, scope),
        **{k: getattr(binding, k) for k in _BINDING},
        "space_id": getattr(scope, "space_id", None) or inputs.get("space_id"),
        "name": name,
        "public_inputs": inputs,
        "status": "normal" if meta or turns else "pending",
        **progress.model_dump(),
        "created_at": created,
        "updated_at": meta.get("updated_at", turns[-1].created_at if turns else created),
    }
    _validate_keys(row)
    return row


def _check_progress(row, last_seq, last_turn_id):
    if (
        not row
        or row["status"] not in {"normal", "pending"}
        or row["next_seq"] != (0 if last_seq is None else last_seq + 1)
        or row["last_turn_id"] != last_turn_id
        or row["source_count"] > row["next_seq"]
    ):
        raise _inconsistent()
    return ConversationProgress.model_validate(
        {key: row[key] for key in ConversationProgress.model_fields}
    )


def _append(row, previous, turn, expected_last_turn_id, name, inputs):
    """Reconcile a duplicate before checking the optimistic version or allocating a sequence."""
    if not 1 <= len(turn.turn_id) <= 128:
        raise _inconsistent()
    if previous is not None:
        if previous != turn.model_copy(update={"seq": previous.seq}):
            raise _inconsistent()
        return previous, None
    if row["last_turn_id"] != expected_last_turn_id:
        raise _inconsistent()
    turn = turn.model_copy(update={"seq": row["next_seq"]})
    title, public = _metadata(name, inputs)
    return turn, {
        "name": title if row["status"] == "pending" else row["name"],
        "public_inputs": public,
        "status": "normal",
        "updated_at": max(turn.created_at, row["updated_at"]),
        "next_seq": turn.seq + 1,
        "last_turn_id": turn.turn_id,
    }


def _expose(row):
    if row is None:
        return None
    return {**row, "owner": row["owner_key"], "inputs": row["public_inputs"]}


def _import_row(binding, thread_id, turns, source, meta, aliases, scope):
    if any(not 1 <= len(key) <= 64 for key in aliases):
        raise _conflict()
    row = _seed(binding, thread_id, turns, source, meta, scope)
    # Conversion can fail even for finite Unix seconds when the PG value is
    # outside the platform/MySQL DATETIME range. Reject it before any writes.
    try:
        _utc(row["created_at"])
        _utc(row["updated_at"])
        for turn in turns:
            _utc(turn.created_at)
    except (ValueError, OverflowError, OSError):
        raise DomainError("invalid_conversation_context", "旧会话时间超出存储范围。") from None
    return row


class ChatHistoryRepository:
    async def create(self, binding, thread_id, *, scope=None, alias_key=""):
        if len(alias_key) > 64:
            raise _conflict()
        row = _seed(binding, thread_id, [], "new", None, scope)
        current, _ = await self._insert(binding, row, [], [alias_key] if alias_key else [])
        return current

    async def validate_import(
        self, binding, thread_id, turns, *, source, meta=None, aliases=(), scope=None
    ):
        """Read-only preflight. The write path repeats conflict checks in its transaction."""
        aliases = tuple(aliases)
        _import_row(binding, thread_id, turns, source, meta, aliases, scope)
        current = await self.get(binding.owner, binding.conversation_id)
        if current:
            _check_binding(current, binding, thread_id)
        elif await self._thread_exists(thread_id):
            raise _conflict()
        for alias in aliases:
            existing = await self.alias(binding.owner, alias)
            if existing is not None and existing != binding.conversation_id:
                raise _conflict()

    async def import_history(
        self, binding, thread_id, turns, *, source, meta=None, aliases=(), scope=None
    ):
        """Insert one complete verified snapshot, never overwrite an existing conversation."""
        aliases = tuple(aliases)
        row = _import_row(binding, thread_id, turns, source, meta, aliases, scope)
        _, inserted = await self._insert(binding, row, turns, aliases)
        return inserted


class InMemoryChatHistoryRepository(ChatHistoryRepository):
    """Single event-loop test/dev store. No mutation below yields control mid-operation."""

    def __init__(self):
        self._rows = {}
        self._threads = {}
        self._aliases = {}
        self._turns = {}

    async def ready(self):
        return True

    async def get(self, owner, conversation_id):
        return _expose(deepcopy(self._rows.get((owner, conversation_id))))

    async def get_for_turn(self, owner, conversation_id, turn_id):
        row = self._rows.get((owner, conversation_id))
        if row and any(t.turn_id == turn_id for t in self._turns[row["thread_id"]]):
            return _expose(deepcopy(row))
        return None

    async def _thread_exists(self, thread_id):
        return thread_id in self._threads

    async def alias(self, owner, alias_key):
        return self._aliases.get((owner, alias_key))

    async def _insert(self, binding, row, turns, aliases):
        owner, cid, thread = binding.owner, binding.conversation_id, row["thread_id"]
        current = self._rows.get((owner, cid))
        if current:
            _check_binding(current, binding, thread)
        elif thread in self._threads:
            raise _conflict()
        if any(self._aliases.get((owner, alias), cid) != cid for alias in aliases):
            raise _conflict()
        if not current:
            row["id"] = len(self._rows) + 1
            self._rows[owner, cid] = self._threads[thread] = row
            self._turns[thread] = deepcopy(list(turns))
        for alias in aliases:
            self._aliases[owner, alias] = cid
        return _expose(deepcopy(current or row)), current is None

    async def complete_identity(self, binding, thread_id, scope):
        row = self._threads.get(thread_id)
        _check_binding(row, binding, thread_id)
        for key, value in _identity(binding, scope).items():
            if row[key] is None:
                row[key] = value

    async def progress(self, thread_id):
        turns = self._turns.get(thread_id)
        last = turns[-1] if turns else None
        return _check_progress(
            self._threads.get(thread_id), last.seq if last else None, last.turn_id if last else None
        )

    async def append(self, binding, thread_id, turn, *, expected_last_turn_id, inputs, name):
        row = self._threads.get(thread_id)
        _check_binding(row, binding, thread_id)
        await self.progress(thread_id)
        turns = self._turns[thread_id]
        previous = next((t for t in turns if t.turn_id == turn.turn_id), None)
        saved, changes = _append(row, previous, turn, expected_last_turn_id, name, inputs)
        if changes:
            turns.append(saved.model_copy(deep=True))
            row.update(changes)
        return saved.model_copy(deep=True)

    async def list_conversations(self, owner, authorization_scope, *, limit=20, cursor=""):
        rows = sorted(
            (
                r
                for r in self._rows.values()
                if r["owner_key"] == owner
                and r["authorization_scope"] == authorization_scope
                and r["status"] == "normal"
            ),
            key=lambda r: (r["updated_at"], r["id"]),
            reverse=True,
        )
        start = 0
        if cursor:
            start = next(
                (i + 1 for i, row in enumerate(rows) if row["conversation_id"] == cursor), len(rows)
            )
        return [_expose(deepcopy(r)) for r in rows[start : start + limit]]

    async def turns(self, thread_id, *, limit=20, before=None):
        turns = self._turns.get(thread_id, [])
        if before is not None and not 0 <= before < len(turns):
            return []
        end = len(turns) if before is None else before
        return deepcopy(turns[max(0, end - limit) : end][::-1])


def _decode_row(row):
    if row is None:
        return None
    try:
        row["public_inputs"] = json.loads(row["public_inputs"])
        if not isinstance(row["public_inputs"], dict):
            raise _inconsistent()
        for key in ("created_at", "updated_at"):
            row[key] = _timestamp(row[key])
        for key in _BINDING:
            if row[key] is None:
                row[key] = ""
        return _expose(row)
    except (TypeError, ValueError):
        raise _inconsistent() from None


def _decode_turn(row):
    if row is None:
        return None
    try:
        return HistoryTurn(
            turn_id=row["turn_id"],
            seq=row["seq"],
            user=row["user_text"],
            assistant=row["assistant_text"],
            display=json.loads(row["display_json"]) if row["display_json"] else None,
            created_at=int(_timestamp(row["created_at"])),
        )
    except (TypeError, ValueError):
        raise _inconsistent() from None


def _encode_turn(thread_id, turn):
    return (
        thread_id,
        turn.turn_id,
        turn.seq,
        turn.user,
        turn.assistant,
        turn.display.model_dump_json(exclude_none=True) if turn.display else None,
        _utc(turn.created_at),
    )


class MySQLChatHistoryRepository(ChatHistoryRepository):
    def __init__(self, pool):
        self.pool = pool

    @asynccontextmanager
    async def _cursor(self):
        try:
            async with (
                asyncio.timeout(30),
                admission(self.pool.acquire(), "db_pool_wait") as conn,
                conn.cursor(aiomysql.DictCursor) as cur,
            ):
                yield conn, cur
        except aiomysql.IntegrityError:
            raise _conflict() from None
        except (MySQLError, OSError, EOFError):
            raise _unavailable() from None

    async def _transaction(self, write):
        # Each operation first locks the same master row and checks the idempotency key.
        # If COMMIT loses its acknowledgement, repeat only that check/write on a fresh
        # primary connection. A previous committed turn will be returned, never replayed.
        for attempt in range(2):
            async with self._cursor() as (conn, cur):
                await conn.begin()
                try:
                    with span("db", "history_tx", attempt=attempt + 1):
                        result = await write(cur)
                except BaseException:
                    if not conn.closed:
                        try:
                            await conn.rollback()
                        except BaseException:
                            conn.close()
                            raise
                    raise
                try:
                    async with asyncio.timeout(5):
                        with span("db", "history_commit", attempt=attempt + 1):
                            await conn.commit()
                except (MySQLError, OSError, EOFError):
                    conn.close()
                    if attempt:
                        raise _unavailable() from None
                    continue
                except BaseException:
                    conn.close()
                    raise
                return result

    async def ready(self):
        async with self._cursor() as (_, cur):
            await cur.execute(f"SELECT id, {_COLUMNS} FROM agent_conversation LIMIT 0")
            await cur.execute(f"SELECT id, {_TURN_COLUMNS} FROM agent_conversation_turn LIMIT 0")
            await cur.execute(
                "SELECT owner_key, alias_key, conversation_id, created_at "
                "FROM agent_conversation_alias LIMIT 0"
            )
        return True

    async def get(self, owner, conversation_id):
        async with self._cursor() as (_, cur):
            await cur.execute(
                "SELECT * FROM agent_conversation WHERE owner_key=%s AND conversation_id=%s",
                (owner, conversation_id),
            )
            return _decode_row(await cur.fetchone())

    async def get_for_turn(self, owner, conversation_id, turn_id):
        # 同一快照核对属主、线程和精确轮次。后续提问可能已推进 last_turn_id。
        async with self._cursor() as (_, cur):
            await cur.execute(
                "SELECT c.* FROM agent_conversation c JOIN agent_conversation_turn t "
                "ON t.thread_id=c.thread_id AND t.turn_id=%s "
                "WHERE c.owner_key=%s AND c.conversation_id=%s",
                (turn_id, owner, conversation_id),
            )
            return _decode_row(await cur.fetchone())

    async def _thread_exists(self, thread_id):
        async with self._cursor() as (_, cur):
            await cur.execute("SELECT 1 FROM agent_conversation WHERE thread_id=%s", (thread_id,))
            return await cur.fetchone() is not None

    async def alias(self, owner, alias_key):
        async with self._cursor() as (_, cur):
            await cur.execute(
                "SELECT conversation_id FROM agent_conversation_alias "
                "WHERE owner_key=%s AND alias_key=%s",
                (owner, alias_key),
            )
            row = await cur.fetchone()
            return row["conversation_id"] if row else None

    async def _insert(self, binding, row, turns, aliases):
        owner, cid, thread = binding.owner, binding.conversation_id, row["thread_id"]
        values = {
            **row,
            "public_inputs": json.dumps(row["public_inputs"], ensure_ascii=False),
            "created_at": _utc(row["created_at"]),
            "updated_at": _utc(row["updated_at"]),
        }
        placeholders = ", ".join(["%s"] * len(_FIELDS))

        async def write(cur):
            await cur.execute(
                "SELECT * FROM agent_conversation WHERE owner_key=%s AND conversation_id=%s "
                "FOR UPDATE",
                (owner, cid),
            )
            current = _decode_row(await cur.fetchone())
            if current:
                _check_binding(current, binding, thread)
            else:
                await cur.execute(
                    f"INSERT INTO agent_conversation ({_COLUMNS}) VALUES ({placeholders})",
                    tuple(values[key] for key in _FIELDS),
                )
                row["id"] = cur.lastrowid
                if turns:
                    await cur.executemany(_INSERT_TURN, [_encode_turn(thread, t) for t in turns])
            for alias in aliases:
                await cur.execute(
                    "SELECT conversation_id FROM agent_conversation_alias "
                    "WHERE owner_key=%s AND alias_key=%s FOR UPDATE",
                    (owner, alias),
                )
                existing = await cur.fetchone()
                if existing and existing["conversation_id"] != cid:
                    raise _conflict()
                if not existing:
                    await cur.execute(
                        "INSERT INTO agent_conversation_alias "
                        "(owner_key, alias_key, conversation_id, created_at) VALUES (%s,%s,%s,%s)",
                        (owner, alias, cid, values["created_at"]),
                    )
            return current or _expose(row), current is None

        return await self._transaction(write)

    async def complete_identity(self, binding, thread_id, scope):
        fields = _identity(binding, scope)

        async def write(cur):
            await cur.execute(
                "SELECT * FROM agent_conversation WHERE thread_id=%s FOR UPDATE", (thread_id,)
            )
            _check_binding(_decode_row(await cur.fetchone()), binding, thread_id)
            await cur.execute(
                "UPDATE agent_conversation SET tenant_id=COALESCE(tenant_id,%s), "
                "end_user_id=COALESCE(end_user_id,%s), `role`=COALESCE(`role`,%s), "
                "client_id=COALESCE(client_id,%s) WHERE thread_id=%s",
                (*fields.values(), thread_id),
            )

        await self._transaction(write)

    async def progress(self, thread_id):
        # A single consistent read avoids combining a pre-commit master and post-commit turn.
        async with self._cursor() as (_, cur):
            await cur.execute(
                "SELECT c.status, c.source, c.source_count, c.next_seq, c.last_turn_id, "
                "t.seq, t.turn_id FROM agent_conversation c LEFT JOIN agent_conversation_turn t "
                "ON t.thread_id=c.thread_id WHERE c.thread_id=%s ORDER BY t.seq DESC LIMIT 1",
                (thread_id,),
            )
            row = await cur.fetchone()
            return _check_progress(row, row and row["seq"], row and row["turn_id"])

    async def append(self, binding, thread_id, turn, *, expected_last_turn_id, inputs, name):
        async def write(cur):
            with span("db", "history_row_for_update"):
                await cur.execute(
                    "SELECT * FROM agent_conversation WHERE thread_id=%s FOR UPDATE", (thread_id,)
                )
                row = _decode_row(await cur.fetchone())
            _check_binding(row, binding, thread_id)
            await cur.execute(
                "SELECT seq, turn_id FROM agent_conversation_turn WHERE thread_id=%s "
                "ORDER BY seq DESC LIMIT 1",
                (thread_id,),
            )
            last = await cur.fetchone()
            _check_progress(row, last and last["seq"], last and last["turn_id"])
            await cur.execute(
                "SELECT * FROM agent_conversation_turn WHERE thread_id=%s AND turn_id=%s",
                (thread_id, turn.turn_id),
            )
            previous = _decode_turn(await cur.fetchone())
            saved, changes = _append(row, previous, turn, expected_last_turn_id, name, inputs)
            if changes:
                await cur.execute(_INSERT_TURN, _encode_turn(thread_id, saved))
                await cur.execute(
                    "UPDATE agent_conversation SET name=%s, public_inputs=%s, status='normal', "
                    "updated_at=%s, next_seq=%s, last_turn_id=%s WHERE thread_id=%s",
                    (
                        changes["name"],
                        json.dumps(changes["public_inputs"], ensure_ascii=False),
                        _utc(changes["updated_at"]),
                        changes["next_seq"],
                        saved.turn_id,
                        thread_id,
                    ),
                )
            return saved

        return await self._transaction(write)

    async def list_conversations(self, owner, authorization_scope, *, limit=20, cursor=""):
        where = "owner_key=%s AND authorization_scope=%s AND status='normal'"
        params = (owner, authorization_scope)
        async with self._cursor() as (_, cur):
            if cursor:
                await cur.execute(
                    f"SELECT updated_at, id FROM agent_conversation WHERE {where} "
                    "AND conversation_id=%s",
                    (*params, cursor),
                )
                anchor = await cur.fetchone()
                if not anchor:
                    return []
                where += " AND (updated_at < %s OR (updated_at=%s AND id < %s))"
                params += (anchor["updated_at"], anchor["updated_at"], anchor["id"])
            await cur.execute(
                f"SELECT * FROM agent_conversation WHERE {where} "
                "ORDER BY updated_at DESC, id DESC LIMIT %s",
                (*params, limit),
            )
            return [_decode_row(row) for row in await cur.fetchall()]

    async def turns(self, thread_id, *, limit=20, before=None):
        where = "thread_id=%s"
        params = (thread_id,)
        if before is not None:
            if not 0 <= before < 2**64:
                return []
            where += (
                " AND seq<%s AND EXISTS (SELECT 1 FROM agent_conversation_turn "
                "WHERE thread_id=%s AND seq=%s)"
            )
            params += (before, thread_id, before)
        async with self._cursor() as (_, cur):
            await cur.execute(
                f"SELECT * FROM agent_conversation_turn WHERE {where} ORDER BY seq DESC LIMIT %s",
                (*params, limit),
            )
            return [_decode_turn(row) for row in await cur.fetchall()]
