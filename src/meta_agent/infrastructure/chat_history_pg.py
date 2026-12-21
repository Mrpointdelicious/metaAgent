"""
创建日期：2026-12-17
文件功能：M1 持久会话目录、桥接别名和按轮追加的问答记录。
"""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime
from importlib.resources import files

from meta_agent.adapters.chat_content import (
    sanitize_history_text,
    sanitize_public_inputs,
    strip_signed_report_urls,
)
from meta_agent.contracts import ConversationProgress, DomainError, HistoryTurn
from meta_agent.orchestration.identity import owner_key, thread_id_for_scope

_IDENTITY = ("tenant_id", "end_user_id", "role", "client_id")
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
    "next_seq",
    "last_turn_id",
    "created_at",
    "updated_at",
)
_COLUMNS = ", ".join(f'"{field}"' for field in _FIELDS)
_TURN_COLUMNS = "thread_id, turn_id, seq, user_text, assistant_text, display_json, created_at"
_WIDTHS = {
    "conversation_id": 160,
    "origin_default_conversation_id": 160,
    "end_user_id": 160,
    "role": 32,
    "agent_kind": 32,
    "owner_key": 64,
    "thread_id": 64,
    "authorization_scope": 64,
    "consultation_context": 64,
}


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


def _new_row(binding, thread_id, scope, alias_key):
    expected = thread_id_for_scope(
        binding.authorization_scope,
        binding.agent_kind,
        binding.consultation_context,
        binding.conversation_id,
    )
    if (
        thread_id != expected
        or owner_key(scope) != binding.owner
        or scope.scope_hash != binding.authorization_scope
        or len(alias_key) > 64
        or not binding.conversation_id
        or binding.access_version < 1
        or bool(binding.source_app) != bool(binding.caller_conversation_id)
    ):
        raise _conflict()
    row = {
        "owner_key": binding.owner,
        "thread_id": thread_id,
        "space_id": scope.space_id,
        **{key: getattr(scope, key) for key in _IDENTITY},
        **{key: getattr(binding, key) for key in _BINDING},
    }
    for key, value in row.items():
        if not isinstance(value, str):
            continue
        if len(value) > _WIDTHS.get(key, 256) or "\x00" in value:
            raise DomainError("invalid_conversation_context", "会话标识或场景字段无效。")
        # 主键中的凭据不得以脱敏文本替换，避免多个身份被合并。
        if strip_signed_report_urls(value) != value:
            raise DomainError("invalid_conversation_context", "会话标识或位置不能携带访问凭据。")
    return {
        **row,
        "name": "新对话",
        "public_inputs": {},
        "status": "pending",
        "next_seq": 0,
        "last_turn_id": None,
        "created_at": binding.created_at,
        "updated_at": binding.created_at,
    }


def _check_binding(row, binding, thread_id):
    if (
        not row
        or row["owner_key"] != binding.owner
        or row["thread_id"] != thread_id
        or row["status"] not in {"normal", "pending"}
        or any(row[k] != getattr(binding, k) for k in _BINDING)
    ):
        raise _conflict()


def _check_existing(current, binding, thread_id, scope):
    _check_binding(current, binding, thread_id)
    # A caller-supplied ID cannot move an existing binding to another space.
    if current["space_id"] != scope.space_id:
        raise _conflict()


def _progress(row, last_seq, last_turn_id):
    if (
        not row
        or row["status"] not in {"normal", "pending"}
        or row["next_seq"] != (0 if last_seq is None else last_seq + 1)
        or row["last_turn_id"] != last_turn_id
    ):
        raise _inconsistent()
    return ConversationProgress(next_seq=row["next_seq"], last_turn_id=row["last_turn_id"])


def _append(row, previous, turn, expected_last_turn_id, name, inputs):
    if not 1 <= len(turn.turn_id) <= 128 or max(len(turn.user), len(turn.assistant)) > 2000:
        raise _inconsistent()
    # 重试可能晚于下一轮提交，先比对原记录，再检查乐观版本。
    if previous is not None:
        if previous != turn.model_copy(update={"seq": previous.seq}):
            raise _inconsistent()
        return previous, None
    if row["last_turn_id"] != expected_last_turn_id:
        raise _inconsistent()
    turn = turn.model_copy(update={"seq": row["next_seq"]})
    title = sanitize_history_text(name or "")[:50] or "新对话"
    return turn, {
        "name": title if row["status"] == "pending" else row["name"],
        "public_inputs": sanitize_public_inputs(inputs),
        "status": "normal",
        "updated_at": max(turn.created_at, row["updated_at"]),
        "next_seq": turn.seq + 1,
        "last_turn_id": turn.turn_id,
    }


def _initial_turns(row, turns, name, inputs):
    """Resolve the complete legacy tail before publishing any part of a new binding."""
    prepared = []
    ids = set()
    for turn in turns:
        if turn.turn_id in ids:
            raise _inconsistent()
        saved, changes = _append(row, None, turn, row["last_turn_id"], name, inputs or {})
        ids.add(turn.turn_id)
        prepared.append(saved)
        row.update(changes)
    return prepared


def _expose(row):
    if row is None:
        return None
    for key in ("created_at", "updated_at"):
        if isinstance(row[key], datetime):
            row[key] = row[key].timestamp()
    return {**row, "owner": row["owner_key"], "inputs": row["public_inputs"]}


class InMemoryChatHistoryRepository:
    """单事件循环的开发和测试实现。操作期间无外部等待。"""

    def __init__(self):
        self._rows = {}
        self._threads = {}
        self._aliases = {}
        self._turns = {}

    async def setup(self):
        pass

    async def ready(self):
        return True

    async def get(self, owner, conversation_id):
        return _expose(deepcopy(self._rows.get((owner, conversation_id))))

    async def get_for_turn(self, owner, conversation_id, turn_id):
        row = self._rows.get((owner, conversation_id))
        if row and any(t.turn_id == turn_id for t in self._turns[row["thread_id"]]):
            return _expose(deepcopy(row))
        return None

    async def alias(self, owner, alias_key):
        return self._aliases.get((owner, alias_key))

    async def create(
        self, binding, thread_id, *, scope, alias_key="", initial_turns=(), name="", inputs=None
    ):
        row = _new_row(binding, thread_id, scope, alias_key)
        prepared = _initial_turns(row, initial_turns, name, inputs)
        owner, cid = binding.owner, binding.conversation_id
        current = self._rows.get((owner, cid))
        if current:
            _check_existing(current, binding, thread_id, scope)
        elif thread_id in self._threads:
            raise _conflict()
        if alias_key and self._aliases.get((owner, alias_key), cid) != cid:
            raise _conflict()
        if not current:
            row["id"] = len(self._rows) + 1
            self._rows[owner, cid] = self._threads[thread_id] = row
            self._turns[thread_id] = deepcopy(prepared)
        if alias_key:
            self._aliases[owner, alias_key] = cid
        return _expose(deepcopy(current or row))

    async def progress(self, thread_id):
        turns = self._turns.get(thread_id)
        last = turns[-1] if turns else None
        return _progress(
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
                and (authorization_scope is None or r["authorization_scope"] == authorization_scope)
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


def _decode_turn(row):
    if row is None:
        return None
    return HistoryTurn(
        turn_id=row["turn_id"],
        seq=row["seq"],
        user=row["user_text"],
        assistant=row["assistant_text"],
        display=row["display_json"],
        created_at=int(row["created_at"].timestamp()),
    )


class PostgresChatHistoryRepository:
    def __init__(self, pool):
        self.pool = pool

    @asynccontextmanager
    async def _cursor(self):
        from psycopg import Error, IntegrityError, OperationalError
        from psycopg.rows import dict_row

        try:
            async with asyncio.timeout(30), self.pool.connection() as conn:
                try:
                    async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                        yield cur
                except (OperationalError, OSError, EOFError):
                    await conn.close()
                    raise
        except IntegrityError:
            raise _conflict() from None
        except (Error, OSError, EOFError):
            raise _unavailable() from None

    async def _write(self, operation):
        # 提交回执丢失时仅重试带幂等核对的仓储操作，不能重跑业务。
        for attempt in range(2):
            try:
                async with self._cursor() as cur:
                    return await operation(cur)
            except DomainError as exc:
                if attempt or exc.code != "chat_history_unavailable":
                    raise

    async def setup(self):
        ddl = files("meta_agent.infrastructure").joinpath("chat_history_pg.sql").read_text("utf-8")
        async with self._cursor() as cur:
            await cur.execute(ddl)

    async def ready(self):
        async with self._cursor() as cur:
            await cur.execute(f"SELECT id, {_COLUMNS} FROM chat.agent_conversation LIMIT 0")
            await cur.execute(
                f"SELECT id, {_TURN_COLUMNS} FROM chat.agent_conversation_turn LIMIT 0"
            )
            await cur.execute(
                "SELECT owner_key, alias_key, conversation_id, created_at "
                "FROM chat.agent_conversation_alias LIMIT 0"
            )
        return True

    async def get(self, owner, conversation_id):
        async with self._cursor() as cur:
            await cur.execute(
                "SELECT * FROM chat.agent_conversation WHERE owner_key=%s AND conversation_id=%s",
                (owner, conversation_id),
            )
            return _expose(await cur.fetchone())

    async def get_for_turn(self, owner, conversation_id, turn_id):
        async with self._cursor() as cur:
            await cur.execute(
                "SELECT c.* FROM chat.agent_conversation c JOIN chat.agent_conversation_turn t "
                "ON t.thread_id=c.thread_id AND t.turn_id=%s "
                "WHERE c.owner_key=%s AND c.conversation_id=%s",
                (turn_id, owner, conversation_id),
            )
            return _expose(await cur.fetchone())

    async def alias(self, owner, alias_key):
        async with self._cursor() as cur:
            await cur.execute(
                "SELECT conversation_id FROM chat.agent_conversation_alias "
                "WHERE owner_key=%s AND alias_key=%s",
                (owner, alias_key),
            )
            row = await cur.fetchone()
            return row["conversation_id"] if row else None

    async def create(
        self, binding, thread_id, *, scope, alias_key="", initial_turns=(), name="", inputs=None
    ):
        from psycopg.types.json import Jsonb

        row = _new_row(binding, thread_id, scope, alias_key)
        prepared = _initial_turns(row, initial_turns, name, inputs)
        row["public_inputs"] = Jsonb(row["public_inputs"])
        for key in ("created_at", "updated_at"):
            row[key] = datetime.fromtimestamp(row[key], UTC)
        owner, cid = binding.owner, binding.conversation_id

        async def write(cur):
            # Concurrent duplicates can hit either the owner or the thread unique index.
            # Verify both identities under lock after either conflict.
            values = ", ".join(["%s"] * len(_FIELDS))
            await cur.execute(
                f"INSERT INTO chat.agent_conversation ({_COLUMNS}) VALUES ({values}) "
                "ON CONFLICT DO NOTHING RETURNING *",
                tuple(row[k] for k in _FIELDS),
            )
            current = await cur.fetchone()
            if not current:
                await cur.execute(
                    "SELECT * FROM chat.agent_conversation WHERE owner_key=%s "
                    "AND conversation_id=%s FOR UPDATE",
                    (owner, cid),
                )
                current = await cur.fetchone()
                _check_existing(current, binding, thread_id, scope)
            else:
                # One transaction for the directory and every imported turn.
                for saved in prepared:
                    await self._insert_turn(cur, thread_id, saved)
            if alias_key:
                await cur.execute(
                    "INSERT INTO chat.agent_conversation_alias "
                    "(owner_key, alias_key, conversation_id, created_at) VALUES (%s,%s,%s,%s) "
                    "ON CONFLICT (owner_key, alias_key) DO NOTHING RETURNING conversation_id",
                    (owner, alias_key, cid, row["created_at"]),
                )
                if not await cur.fetchone():
                    await cur.execute(
                        "SELECT conversation_id FROM chat.agent_conversation_alias "
                        "WHERE owner_key=%s AND alias_key=%s",
                        (owner, alias_key),
                    )
                    existing = await cur.fetchone()
                    if not existing or existing["conversation_id"] != cid:
                        raise _conflict()
            return _expose(current)

        return await self._write(write)

    async def progress(self, thread_id):
        async with self._cursor() as cur:
            await cur.execute(
                "SELECT c.status, c.next_seq, c.last_turn_id, t.seq, t.turn_id "
                "FROM chat.agent_conversation c LEFT JOIN LATERAL ("
                "  SELECT seq, turn_id FROM chat.agent_conversation_turn "
                "  WHERE thread_id=c.thread_id ORDER BY seq DESC LIMIT 1"
                ") t ON true WHERE c.thread_id=%s",
                (thread_id,),
            )
            row = await cur.fetchone()
            return _progress(row, row and row["seq"], row and row["turn_id"])

    @staticmethod
    async def _insert_turn(cur, thread_id, saved):
        from psycopg.types.json import Jsonb

        await cur.execute(
            f"INSERT INTO chat.agent_conversation_turn ({_TURN_COLUMNS}) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (
                thread_id,
                saved.turn_id,
                saved.seq,
                saved.user,
                saved.assistant,
                Jsonb(saved.display.model_dump(mode="json")) if saved.display is not None else None,
                datetime.fromtimestamp(saved.created_at, UTC),
            ),
        )

    async def append(self, binding, thread_id, turn, *, expected_last_turn_id, inputs, name):
        from psycopg.types.json import Jsonb

        async def write(cur):
            await cur.execute(
                "SELECT * FROM chat.agent_conversation WHERE thread_id=%s FOR UPDATE",
                (thread_id,),
            )
            row = _expose(await cur.fetchone())
            _check_binding(row, binding, thread_id)
            await cur.execute(
                "SELECT seq, turn_id FROM chat.agent_conversation_turn "
                "WHERE thread_id=%s ORDER BY seq DESC LIMIT 1",
                (thread_id,),
            )
            last = await cur.fetchone()
            _progress(row, last and last["seq"], last and last["turn_id"])
            await cur.execute(
                f"SELECT {_TURN_COLUMNS} FROM chat.agent_conversation_turn "
                "WHERE thread_id=%s AND turn_id=%s",
                (thread_id, turn.turn_id),
            )
            previous = _decode_turn(await cur.fetchone())
            saved, changes = _append(row, previous, turn, expected_last_turn_id, name, inputs)
            if changes:
                await self._insert_turn(cur, thread_id, saved)
                await cur.execute(
                    "UPDATE chat.agent_conversation SET name=%s, public_inputs=%s, "
                    "status='normal', updated_at=%s, next_seq=%s, last_turn_id=%s "
                    "WHERE thread_id=%s",
                    (
                        changes["name"],
                        Jsonb(changes["public_inputs"]),
                        datetime.fromtimestamp(changes["updated_at"], UTC),
                        changes["next_seq"],
                        changes["last_turn_id"],
                        thread_id,
                    ),
                )
            return saved

        return await self._write(write)

    async def list_conversations(self, owner, authorization_scope, *, limit=20, cursor=""):
        where = "owner_key=%s AND status='normal'"
        args = (owner,)
        if authorization_scope is not None:
            where += " AND authorization_scope=%s"
            args += (authorization_scope,)
        query = f"SELECT * FROM chat.agent_conversation WHERE {where}"
        if cursor:
            query += (
                " AND (updated_at,id) < (SELECT updated_at,id FROM chat.agent_conversation "
                f"WHERE {where} AND conversation_id=%s)"
            )
            args += (*args, cursor)
        async with self._cursor() as cur:
            await cur.execute(query + " ORDER BY updated_at DESC, id DESC LIMIT %s", (*args, limit))
            return [_expose(row) for row in await cur.fetchall()]

    async def turns(self, thread_id, *, limit=20, before=None):
        where = "thread_id=%s"
        params = (thread_id,)
        if before is not None:
            if not 0 <= before < 2**63:
                return []
            where += (
                " AND seq<%s AND EXISTS (SELECT 1 FROM chat.agent_conversation_turn "
                "WHERE thread_id=%s AND seq=%s)"
            )
            params += (before, thread_id, before)
        async with self._cursor() as cur:
            await cur.execute(
                f"SELECT {_TURN_COLUMNS} FROM chat.agent_conversation_turn "
                f"WHERE {where} ORDER BY seq DESC LIMIT %s",
                (*params, limit),
            )
            return [_decode_turn(row) for row in await cur.fetchall()]
