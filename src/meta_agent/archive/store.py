# 创建日期：2026-12-17
# 文件功能：管理 PostgreSQL 三张归档表的幂等读写与完整性。
"""M2 只追加仓储。每次写入先锁定单个 run 的清单，重复提交复用原键。"""

import asyncio
import gzip
import zlib
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from importlib.resources import files

_OPEN = [
    "run_id",
    "request_id",
    "request_hash",
    "scope_key",
    "owner_key",
    "tenant_id",
    "space_id",
    "role",
    "client_id",
    "thread_id",
    "conversation_id",
    "ingress_id",
    "created_at",
    "schema_version",
    "code_revision",
    "agent_id",
    "profile_version",
    "branch",
    "orchestration_mode",
    "protocol",
    "response_mode",
    "response_format",
    "policy_version",
]
_TERMINAL = [
    "terminal_digest",
    "completed_event_id",
    "run_outcome",
    "completed_at",
    "archive_source",
    "error_code",
    "goal_statuses",
    "task_statuses",
    "history_state",
]
_SUMMARY = [
    "trace_complete",
    "content_hash",
    "missing_steps",
    "missing_reason",
    "history_state",
    "transport_state",
    "transport_closed_at",
    "model_call_count",
    "logical_tool_count",
    "http_attempt_count",
    "cache_hit_count",
    "report_count",
    "tool_names",
    "run_elapsed_ms",
    "first_frame_ms",
    "first_business_ms",
    "first_text_ms",
    "transport_elapsed_ms",
    "slowest_leaf_ms",
    "slowest_leaf_span_id",
]
_DELIVERY = [
    "action_id",
    "source_seq",
    "kind",
    "status",
    "transport",
    "recorded_at",
    "event_id",
    "frame_seq",
    "ingress_id",
]
_JSON = {"missing_steps", "goal_statuses", "task_statuses", "tool_names"}
_MAX_RAW = 4 * 1024 * 1024


class ArchiveConflict(Exception):
    """同一归档键出现不同数据。已保留原始记录，等待人工核实。"""


class ArchiveGap(Exception):
    """缺少前序记录或完整性条件尚未满足。"""


def archive_pool(dsn: str, *, read_only=False):
    from psycopg_pool import AsyncConnectionPool

    async def configure(conn):
        await conn.set_read_only(True)

    return AsyncConnectionPool(
        dsn,
        min_size=0,
        max_size=4,
        open=False,
        configure=configure if read_only else None,
    )


def _utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _fields(data, names):
    # SQL 列名来自静态白名单。归档副本不得保留调用方字典的可变引用。
    return {
        k: _utc(data[k]) if k.endswith("_at") and data[k] is not None else deepcopy(data[k])
        for k in names
        if k in data
    }


def _pack(raw):
    if not 0 < len(raw) <= _MAX_RAW:
        raise ValueError("archive block size")
    payload = gzip.compress(raw, compresslevel=3, mtime=0)
    return {
        "codec": "gzip",
        "schema_version": 1,
        "raw_bytes": len(raw),
        "payload": payload,
        "stored_bytes": len(payload),
        "part_hash": sha256(payload).hexdigest(),
    }


def _unpack(block, offset):
    payload = block["payload"]
    if (
        block["codec"] != "gzip"
        or block["schema_version"] != 1
        or block["raw_offset"] != offset
        or not 0 < block["raw_bytes"] <= _MAX_RAW
        or len(payload) != block["stored_bytes"]
        or sha256(payload).hexdigest() != block["part_hash"]
    ):
        raise ArchiveConflict("block integrity")
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        raw = decoder.decompress(payload, block["raw_bytes"] + 1)
    except zlib.error as exc:
        raise ArchiveConflict("invalid gzip") from exc
    if not decoder.eof or decoder.unused_data or len(raw) != block["raw_bytes"]:
        raise ArchiveConflict("raw length")
    return raw


@dataclass
class _Change:
    row: dict
    old_part: dict | None = None
    old_event: dict | None = None
    last_delivery: int = 0
    part: dict | None = None
    event: dict | None = None


class _Store:
    @asynccontextmanager
    async def _write(self, run_id, **options):
        # Persist quarantine in the same transaction, and only then report the error.
        error = None
        async with self._locked(run_id, **options) as change:
            if change.row["archive_state"] == "conflict":
                raise ArchiveConflict("already quarantined")
            before = change.row.copy()
            try:
                yield change
            except ArchiveConflict as exc:
                change.row = {**before, "archive_state": "conflict"}
                change.part = change.event = None
                error = exc
        if error:
            raise error

    async def open(self, meta: dict):
        data = _fields(meta, _OPEN)
        run_id = data["run_id"]
        if not run_id:
            raise ValueError("missing run_id")
        initial = {"created_at": datetime.now(UTC), "schema_version": 1, **data}
        async with self._write(run_id, initial=initial) as tx:
            for k in (
                "request_hash",
                "scope_key",
                "owner_key",
                "tenant_id",
                "space_id",
                "role",
                "client_id",
                "thread_id",
                "conversation_id",
                "request_id",
                "schema_version",
            ):
                if k in data and tx.row.get(k) != data[k]:
                    raise ArchiveConflict("run binding")

    async def append(self, run_id, part_no, raw_offset, raw):
        if not raw:
            raise ValueError("empty block")
        await self._append(run_id, part_no, raw_offset, raw, None)

    async def quarantine(self, run_id):
        async with self._write(run_id) as tx:
            tx.row["archive_state"] = "conflict"

    async def close_body(self, run_id, last_seq, part_no, raw_offset, raw):
        if last_seq is None or last_seq < 0:
            raise ValueError("invalid last_seq")
        await self._append(run_id, part_no, raw_offset, raw, last_seq)

    async def _append(self, run_id, part_no, raw_offset, raw, last_seq):
        if part_no < 1 or raw_offset < 0:
            raise ValueError("invalid block coordinates")
        packed = await asyncio.to_thread(_pack, raw) if raw else None
        async with self._write(run_id, part_no=part_no) as tx:
            row = tx.row
            if (part_no <= row["part_count"]) != (tx.old_part is not None):
                raise ArchiveConflict("block manifest mismatch")
            if tx.old_part:
                if (
                    not packed
                    or tx.old_part["part_hash"] != packed["part_hash"]
                    or tx.old_part["raw_offset"] != raw_offset
                ):
                    raise ArchiveConflict("block content")
            elif part_no != row["part_count"] + 1 or raw_offset != row["raw_bytes"]:
                raise ArchiveGap("block order")
            elif packed:
                if row["archive_state"] != "open" or row["last_seq"] is not None:
                    raise ArchiveConflict("body closed")
                tx.part = dict(packed, run_id=run_id, part_no=part_no, raw_offset=raw_offset)
                row["part_count"] += 1
                row["raw_bytes"] += packed["raw_bytes"]
                row["stored_bytes"] += packed["stored_bytes"]
            if last_seq is not None:
                if row["last_seq"] == last_seq and raw_offset + len(raw) == row["raw_bytes"]:
                    return
                if row["last_seq"] is not None or row["archive_state"] != "open":
                    raise ArchiveConflict("last_seq")
                if raw_offset + len(raw) != row["raw_bytes"]:
                    raise ArchiveConflict("body tail")
                row["last_seq"] = last_seq

    async def terminal(self, run_id, values):
        data = _fields(values, _TERMINAL)
        if not all(data.get(k) for k in ("terminal_digest", "completed_event_id", "run_outcome")):
            raise ArchiveGap("unconfirmed terminal")
        async with self._write(run_id) as tx:
            if tx.row["terminal_digest"] is not None:
                for key in ("terminal_digest", "completed_event_id", "run_outcome"):
                    if tx.row[key] != data[key]:
                        raise ArchiveConflict("terminal mismatch")
                return
            if tx.row["archive_state"] != "open":
                raise ArchiveConflict("terminal after seal")
            tx.row.update(data)

    async def delivery(self, run_id, event):
        data = _fields(event, _DELIVERY)
        if not all(data.get(k) for k in ("action_id", "source_seq", "kind", "status", "transport")):
            raise ValueError("missing delivery fields")
        async with self._write(run_id, event=data) as tx:
            if tx.old_event:
                if any(tx.old_event.get(k) != v for k, v in data.items()):
                    raise ArchiveConflict("delivery mismatch")
                return
            if data["source_seq"] <= tx.last_delivery:
                raise ArchiveConflict("missing committed delivery")
            if data["source_seq"] != tx.last_delivery + 1:
                raise ArchiveGap("delivery order")
            tx.event = {"run_id": run_id, "recorded_at": datetime.now(UTC), **data}

    async def seal(self, run_id, summary):
        data = _fields(summary, _SUMMARY)
        complete = bool(data.get("trace_complete"))
        state = "complete" if complete else "incomplete"
        async with self._write(run_id) as tx:
            row = tx.row
            if row["archive_state"] != "open":
                if row["archive_state"] != state or row["content_hash"] != data.get("content_hash"):
                    raise ArchiveConflict("seal mismatch")
                return
            if complete and not (
                row["last_seq"]
                and row["part_count"]
                and row["terminal_digest"]
                and data.get("transport_state")
                and data.get("content_hash")
            ):
                raise ArchiveGap("seal prerequisites")
            row.update(data, archive_state=state, sealed_at=datetime.now(UTC))

    async def parts(self, run_id):
        """Yield verified, decompressed bytes. Events can span several blocks."""
        row = await self.get(run_id)
        if not row:
            raise ArchiveGap("unknown run")
        digest = sha256()
        offset = stored = 0
        for index in range(1, row["part_count"] + 1):
            block = await self._read_block(run_id, index)
            if not block:
                raise ArchiveGap("missing block")
            raw = await asyncio.to_thread(_unpack, block, offset)
            digest.update(raw)
            offset += len(raw)
            stored += block["stored_bytes"]
            yield raw
        if stored != row["stored_bytes"] or offset != row["raw_bytes"]:
            raise ArchiveConflict("manifest length")
        if row.get("content_hash") and row["content_hash"] != digest.hexdigest():
            raise ArchiveConflict("manifest hash")


class MemoryArchiveStore(_Store):
    """Test adapter. Uses the same state transitions, byte format and checks as PostgreSQL."""

    def __init__(self):
        self._rows = {}
        self._blocks = {}
        self._events = {}

    @asynccontextmanager
    async def _locked(self, run_id, initial=None, part_no=None, event=None):
        # No await between the copy and commit of a mutation.
        if run_id not in self._rows and not initial:
            raise ArchiveGap("unknown run")
        row = self._rows.get(run_id) or dict(
            dict.fromkeys(_OPEN + _TERMINAL + _SUMMARY),
            **initial,
            archive_state="open",
            history_state="unknown",
            trace_complete=False,
            part_count=0,
            raw_bytes=0,
            stored_bytes=0,
            last_seq=None,
            sealed_at=None,
            model_call_count=0,
            logical_tool_count=0,
            http_attempt_count=0,
            cache_hit_count=0,
            report_count=0,
        )
        tx = _Change(row.copy(), self._blocks.get((run_id, part_no)))
        if event:
            events = self._events.setdefault((run_id, event["action_id"]), {})
            tx.old_event = events.get(event["source_seq"])
            tx.last_delivery = max(events, default=0)
        yield tx
        self._rows[run_id] = tx.row
        if tx.part:
            self._blocks[run_id, part_no] = tx.part
        if tx.event:
            events[tx.event["source_seq"]] = tx.event

    async def existing(self, keys):
        return self._rows.keys() & set(keys)

    async def get(self, run_id):
        return deepcopy(self._rows.get(run_id))

    async def pending(self, limit=100, after=""):
        return [
            deepcopy(self._rows[k])
            for k in sorted(self._rows)
            if k > after and self._rows[k]["archive_state"] == "open"
        ][:limit]

    async def deliveries(self, run_id):
        return [
            deepcopy(event)
            for (rid, _), events in sorted(self._events.items())
            if rid == run_id
            for event in events.values()
        ]

    async def _read_block(self, run_id, part_no):
        return self._blocks.get((run_id, part_no))


def _encode(name, value):
    if value is not None and name in _JSON:
        from psycopg.types.json import Jsonb

        return Jsonb(value)
    return value


def _decode(row):
    if row:
        for key, value in row.items():
            if isinstance(value, datetime):
                row[key] = _utc(value)
            elif isinstance(value, Decimal):
                # 位移、投递序号和末序号必须完整保留整数精度。
                row[key] = float(value) if key.endswith("_ms") else int(value)
    return row


async def _insert(cur, table, data, *, reuse=False):
    from psycopg import sql

    stmt = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        sql.Identifier("archive", table),
        sql.SQL(",").join(map(sql.Identifier, data)),
        sql.SQL(",").join(sql.Placeholder() for _ in data),
    )
    if reuse:
        stmt += sql.SQL(" ON CONFLICT (run_id) DO NOTHING")
    # psycopg 直接绑定 bytes 到 bytea。原 gzip 字节包含任意零字节。
    await cur.execute(stmt, tuple(_encode(k, v) for k, v in data.items()))


class PostgresArchiveStore(_Store):
    """单个运行的写入通过清单行锁串行化。导出按块使用独立只读事务。"""

    def __init__(self, pool):
        self.pool = pool

    @asynccontextmanager
    async def _cursor(self, *, write=False):
        from psycopg import OperationalError
        from psycopg.rows import dict_row

        async with asyncio.timeout(15), self.pool.connection() as conn:
            try:
                async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                    if not write:
                        await cur.execute("SET TRANSACTION READ ONLY")
                    yield cur
            except (OperationalError, OSError, EOFError, asyncio.CancelledError):
                # COMMIT 结果可能未知。让写入器在另一条连接上按原键复核。
                await conn.close()
                raise

    async def migrate(self):
        ddl = files("meta_agent.archive").joinpath("schema.sql").read_text(encoding="utf-8")
        async with self._cursor(write=True) as cur:
            await cur.execute(ddl)
            await self._check_columns(cur)

    @staticmethod
    async def _check_columns(cur):
        from psycopg import sql

        names = dict.fromkeys(
            _OPEN
            + _TERMINAL
            + _SUMMARY
            + ["archive_state", "sealed_at", "last_seq", "part_count", "raw_bytes", "stored_bytes"]
        )
        await cur.execute(
            sql.SQL("SELECT {} FROM archive.agent_run_archive LIMIT 0").format(
                sql.SQL(",").join(map(sql.Identifier, names))
            )
        )
        await cur.execute(
            "SELECT run_id,part_no,raw_offset,codec,schema_version,payload,raw_bytes,"
            "stored_bytes,part_hash FROM archive.agent_run_archive_part LIMIT 0"
        )
        await cur.execute(
            sql.SQL("SELECT run_id,{} FROM archive.agent_run_delivery_event LIMIT 0").format(
                sql.SQL(",").join(map(sql.Identifier, _DELIVERY))
            )
        )

    async def ready(self):
        async with self._cursor() as cur:
            await self._check_columns(cur)
        return True

    @asynccontextmanager
    async def _locked(self, run_id, initial=None, part_no=None, event=None):
        from psycopg import sql

        async with self._cursor(write=True) as cur:
            if initial:
                await _insert(cur, "agent_run_archive", initial, reuse=True)
            await cur.execute(
                "SELECT * FROM archive.agent_run_archive WHERE run_id=%s FOR UPDATE", (run_id,)
            )
            row = _decode(await cur.fetchone())
            if not row:
                raise ArchiveGap("unknown run")
            tx = _Change(row.copy())
            if part_no is not None:
                # 清单已锁定。即使遇到游离块也要提交隔离状态，不能让重复键中止事务。
                await cur.execute(
                    "SELECT raw_offset,part_hash FROM archive.agent_run_archive_part "
                    "WHERE run_id=%s AND part_no=%s",
                    (run_id, part_no),
                )
                tx.old_part = _decode(await cur.fetchone())
            if event:
                params = (run_id, event["action_id"])
                await cur.execute(
                    "SELECT max(source_seq) AS high FROM archive.agent_run_delivery_event "
                    "WHERE run_id=%s AND action_id=%s",
                    params,
                )
                tx.last_delivery = int((await cur.fetchone())["high"] or 0)
                if event["source_seq"] <= tx.last_delivery:
                    await cur.execute(
                        "SELECT * FROM archive.agent_run_delivery_event "
                        "WHERE run_id=%s AND action_id=%s AND source_seq=%s",
                        (*params, event["source_seq"]),
                    )
                    tx.old_event = _decode(await cur.fetchone())
            yield tx
            if tx.part:
                await _insert(cur, "agent_run_archive_part", tx.part)
            if tx.event:
                await _insert(cur, "agent_run_delivery_event", tx.event)
            diff = {k: v for k, v in tx.row.items() if v != row[k]}
            if diff:
                updates = sql.SQL(",").join(
                    sql.SQL("{}=%s").format(sql.Identifier(k)) for k in diff
                )
                await cur.execute(
                    sql.SQL("UPDATE archive.agent_run_archive SET {} WHERE run_id=%s").format(
                        updates
                    ),
                    (*(_encode(k, v) for k, v in diff.items()), run_id),
                )

    async def get(self, run_id):
        async with self._cursor() as cur:
            await cur.execute("SELECT * FROM archive.agent_run_archive WHERE run_id=%s", (run_id,))
            return _decode(await cur.fetchone())

    async def existing(self, keys):
        async with self._cursor() as cur:
            await cur.execute(
                "SELECT run_id FROM archive.agent_run_archive WHERE run_id = ANY(%s)",
                (keys,),
            )
            return {row["run_id"] for row in await cur.fetchall()}

    async def pending(self, limit=100, after=""):
        async with self._cursor() as cur:
            await cur.execute(
                "SELECT * FROM archive.agent_run_archive WHERE archive_state='open' AND run_id>%s "
                "ORDER BY run_id LIMIT %s",
                (after, limit),
            )
            return [_decode(row) for row in await cur.fetchall()]

    async def deliveries(self, run_id):
        async with self._cursor() as cur:
            await cur.execute(
                "SELECT * FROM archive.agent_run_delivery_event WHERE run_id=%s "
                "ORDER BY action_id,source_seq",
                (run_id,),
            )
            return [_decode(row) for row in await cur.fetchall()]

    async def _read_block(self, run_id, part_no):
        async with self._cursor() as cur:
            await cur.execute(
                "SELECT * FROM archive.agent_run_archive_part WHERE run_id=%s AND part_no=%s",
                (run_id, part_no),
                binary=True,
            )
            return _decode(await cur.fetchone())
