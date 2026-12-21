"""
创建日期：2026-09-08
文件功能：按作用域持久化原始证据、会话、运行及缓存，并执行物理TTL清理。
"""

from datetime import datetime, timedelta
from typing import Any
from weakref import WeakValueDictionary

from langgraph.store.base import BaseStore
from pydantic import Field

from meta_agent.adapters.chat_content import strip_signed_report_urls
from meta_agent.archive.http import call_ids
from meta_agent.archive.trace import capture
from meta_agent.config import Settings
from meta_agent.contracts import (
    AnswerView,
    ConversationState,
    DomainError,
    FactView,
    RunRecord,
    StrictModel,
    fingerprint,
    identifier,
    utcnow,
)
from meta_agent.infrastructure.locks import ThreadLockRegistry


def unconfirmed_completion() -> DomainError:
    return DomainError(
        "run_save_unconfirmed", "本轮最终状态未能确认，请先核实操作结果，避免重复提交。"
    )


class EvidenceEnvelope(StrictModel):
    evidence_id: str = Field(default_factory=lambda: identifier("evidence"))
    scope_key: str
    tool_name: str
    request_id: str
    contract_version: str
    source_version: str
    fetched_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime
    raw_payload_hash: str
    payload: dict[str, Any]


def resolve_pointer(payload: Any, pointer: str) -> tuple[bool, Any]:
    current = payload
    try:
        for part in pointer.lstrip("/").split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            current = current[int(part)] if isinstance(current, list) else current[part]
        return True, current
    except (KeyError, IndexError, ValueError, TypeError):
        return False, None


def _scrub_messages(value: Any) -> Any:
    """保留 LangChain 消息配对及结构，只净化文本和敏感凭据。"""
    if isinstance(value, str):
        return strip_signed_report_urls(value)
    if isinstance(value, list):
        return [_scrub_messages(v) for v in value]
    if isinstance(value, dict):
        return {
            k: _scrub_messages(v)
            for k, v in value.items()
            if k.lower()
            not in {
                "access_grant",
                "access_token",
                "authorization",
                "identity_context_token",
                "resource_context_token",
                "api_key",
                "password",
                "token",
                "webyuntoken",
                "refresh_token",
                "auth_token",
                "api_token",
                "id_token",
                "signature",
            }
        }
    return value


class Repository:
    ROOT = "metaagent-v1"

    def __init__(
        self, store: BaseStore, settings: Settings, checkpointer: Any = None, *, chat_history=None
    ) -> None:
        if chat_history is None:
            from meta_agent.infrastructure.chat_history_pg import InMemoryChatHistoryRepository

            chat_history = InMemoryChatHistoryRepository()
        self.chat_history = chat_history
        self.store, self.settings, self.checkpointer = store, settings, checkpointer
        self._run_locks = ThreadLockRegistry()
        self._context_locks = ThreadLockRegistry()
        # 同一活动对象可连续写进度，替换对象时必须再次核对持久化终态。
        self._writers: WeakValueDictionary[str, RunRecord] = WeakValueDictionary()
        self._request_locks = ThreadLockRegistry()

    def namespace(self, kind: str, scope: str) -> tuple[str, ...]:
        return (self.ROOT, kind, scope)

    async def put(self, kind: str, scope: str, key: str, value: dict[str, Any], ttl: int) -> None:
        await self.store.aput(
            self.namespace(kind, scope),
            key,
            {"expires_at": utcnow().timestamp() + ttl, "value": value},
        )

    async def get_raw(self, kind: str, scope: str, key: str) -> dict[str, Any] | None:
        """读取同一快照中的版本、到期时间和数据，不续期、不删除过期项。"""
        item = await self.store.aget(self.namespace(kind, scope), key)
        return item.value if item is not None else None

    async def get(self, kind: str, scope: str, key: str) -> dict[str, Any] | None:
        item = await self.store.aget(self.namespace(kind, scope), key)
        if item is None:
            return None
        if item.value["expires_at"] <= utcnow().timestamp():
            await self._delete_expired(kind, scope, key)
            return None
        return item.value["value"]

    async def _delete_expired(self, kind: str, scope: str, key: str) -> bool:
        # 扫描与删除之间可能完成了一轮续聊。只在原条目仍已过期时清理。
        if kind == "conversations":
            lock = self._context_locks.hold(scope)
        elif kind == "runs":
            lock = self._run_locks.hold(key)
        elif kind == "requests":
            lock = self._request_locks.hold(fingerprint([scope, key]))
        else:
            await self.delete(kind, scope, key)
            return True
        async with lock:
            current = await self.get_raw(kind, scope, key)
            if current is None or current["expires_at"] > utcnow().timestamp():
                return False
            await self.delete(kind, scope, key)
            return True

    async def delete(self, kind: str, scope: str, key: str) -> None:
        if kind == "runs" and self.checkpointer is not None:
            await self.checkpointer.adelete_thread(key)
        await self.store.adelete(self.namespace(kind, scope), key)

    async def save_evidence(
        self, scope: str, tool: str, request_id: str, payload: dict[str, Any], version: str
    ) -> EvidenceEnvelope:
        digest = fingerprint(payload)
        meta = payload.get("meta") or {}
        watermark = meta.get("watermark") or digest
        evidence = EvidenceEnvelope(
            scope_key=scope,
            tool_name=tool,
            request_id=request_id,
            contract_version=version,
            source_version=f"{version}:{watermark}",
            expires_at=utcnow() + timedelta(seconds=self.settings.evidence_ttl_seconds),
            raw_payload_hash=digest,
            payload=payload,
        )
        await self.put(
            "evidence",
            scope,
            evidence.evidence_id,
            evidence.model_dump(mode="json"),
            self.settings.evidence_ttl_seconds,
        )
        capture(
            "evidence.stored",
            evidence_id=evidence.evidence_id,
            source_version=evidence.source_version,
            tool=tool,
            backend_call_ids=call_ids(),
            _state="metadata_only",
            _reason="evidence_reference",
        )
        return evidence

    async def evidence(self, scope: str, evidence_id: str) -> EvidenceEnvelope | None:
        value = await self.get("evidence", scope, evidence_id)
        if not value:
            return None
        evidence = EvidenceEnvelope.model_validate(value)
        if evidence.scope_key != scope or evidence.expires_at <= utcnow():
            return None
        return evidence

    async def verify_fact(self, scope: str, view: FactView) -> bool:
        fact = view.fact
        evidence = await self.evidence(scope, fact.evidence_id)
        if evidence is None or fact.source_version != evidence.source_version:
            return False
        if not self._fact_metadata_matches(evidence, fact):
            return False
        exists, value = resolve_pointer(evidence.payload, fact.path)
        if not exists:
            return fact.value is None and fact.value_status == "missing"
        return type(value) is type(fact.value) and value == fact.value

    async def context_snapshot(self, thread_id: str) -> tuple[ConversationState, str | None] | None:
        snapshot = await self.get_raw("conversations", thread_id, "state")
        if not snapshot or snapshot["expires_at"] <= utcnow().timestamp():
            return None
        return ConversationState.model_validate(snapshot["value"]), snapshot.get("last_turn_id")

    async def conversation(self, thread_id: str) -> ConversationState:
        data = await self.get("conversations", thread_id, "state")
        return ConversationState.model_validate(data) if data else ConversationState()

    async def verify_facts(self, scope: str, views: list[FactView]) -> bool:
        sources = {}
        for view in views:
            fact = view.fact
            if fact.evidence_id not in sources:
                sources[fact.evidence_id] = await self.evidence(scope, fact.evidence_id)
            evidence = sources[fact.evidence_id]
            if evidence is None or evidence.source_version != fact.source_version:
                return False
            if not self._fact_metadata_matches(evidence, fact):
                return False
            exists, value = resolve_pointer(evidence.payload, fact.path)
            if not exists:
                if fact.value is not None or fact.value_status != "missing":
                    return False
            elif type(value) is not type(fact.value) or value != fact.value:
                return False
        return True

    @staticmethod
    def _fact_metadata_matches(evidence, fact):
        from meta_agent.domains.facts import record_tenant_for

        scope = (evidence.payload.get("query_scope") or {}).get("scope_fingerprint")
        return fact.scope_fingerprint == scope and fact.record_tenant == record_tenant_for(
            evidence.payload, fact.path, fact.record_ref
        )

    def _context_value(self, memory: ConversationState) -> dict[str, Any]:
        value = memory.model_dump(mode="json")
        value["turns"] = [
            {
                "user": strip_signed_report_urls(str(t.get("user", "")))[:2000],
                "assistant": strip_signed_report_urls(str(t.get("assistant", "")))[:2000],
                **{key: t[key] for key in ("created_at", "turn_id") if key in t},
            }
            for t in memory.turns[-self.settings.conversation_turn_limit :]
        ]
        value["agent_messages"] = _scrub_messages(value["agent_messages"])
        return value

    async def save_conversation(
        self, thread_id: str, memory: ConversationState, *, last_turn_id: str | None = None
    ) -> None:
        async with self._context_locks.hold(thread_id):
            memory.updated_at = utcnow()
            value = self._context_value(memory)
            memory.turns = value["turns"]
            if last_turn_id is None and memory.turns:
                last_turn_id = memory.turns[-1].get("turn_id")
            memory.agent_messages = value["agent_messages"]
            await self.store.aput(
                self.namespace("conversations", thread_id),
                "state",
                {
                    "expires_at": memory.updated_at.timestamp()
                    + self.settings.conversation_ttl_seconds,
                    "last_turn_id": last_turn_id,
                    "value": value,
                },
            )

    async def mark_conversation(self, thread_id, snapshot, last_turn_id) -> bool:
        # 仅在持有会话锁或停写迁移租约时调用。拒绝为变化或过期的快照补标。
        async with self._context_locks.hold(thread_id):
            current = await self.get_raw("conversations", thread_id, "state")
            if not current or current != snapshot or current["expires_at"] <= utcnow().timestamp():
                return False
            if current.get("last_turn_id") not in (None, last_turn_id):
                return False
            value = self._context_value(ConversationState.model_validate(current["value"]))
            await self.store.aput(
                self.namespace("conversations", thread_id),
                "state",
                {**current, "last_turn_id": last_turn_id, "value": value},
            )
            return True

    async def seed_conversation(self, thread_id, memory, expires_at, last_turn_id) -> bool:
        async with self._context_locks.hold(thread_id):
            if await self.get_raw("conversations", thread_id, "state") is not None:
                return False
            if expires_at <= utcnow().timestamp():
                return False
            await self.store.aput(
                self.namespace("conversations", thread_id),
                "state",
                {
                    "expires_at": expires_at,
                    "last_turn_id": last_turn_id,
                    "value": self._context_value(memory),
                },
            )
            return True

    async def save_run_views(self, scope: str, run_id: str, views: dict[str, AnswerView]) -> None:
        async with self._run_locks.hold(run_id):
            if views:
                await self.put(
                    "run_views",
                    scope,
                    run_id,
                    {
                        k: v.model_dump(mode="json", exclude_none=True, exclude_defaults=True)
                        for k, v in views.items()
                    },
                    self.settings.run_ttl_seconds,
                )

    async def run_views(self, scope: str, run_id: str) -> dict[str, AnswerView]:
        data = await self.get("run_views", scope, run_id)
        return {k: AnswerView.model_validate(v) for k, v in (data or {}).items()}

    async def save_conversation_index(
        self,
        user: str,
        conversation_id: str,
        thread_id: str,
        inputs: dict[str, Any],
        name: str,
    ) -> None:
        """维护 user -> 会话 的索引；created_at / name 仅首次写入时确定。"""
        now = utcnow().timestamp()
        existing = await self.get("conversation_index", user, conversation_id)
        if existing:
            if existing["thread_id"] != thread_id:
                raise DomainError("conversation_binding_changed", "会话归属不能修改。")
            meta = {
                **existing,
                "thread_id": thread_id,
                "inputs": inputs,
                "updated_at": now,
            }
        else:
            meta = {
                "conversation_id": conversation_id,
                "thread_id": thread_id,
                "name": (name or "新对话")[:50],
                "inputs": inputs,
                "status": "normal",
                "created_at": now,
                "updated_at": now,
            }
        await self.put(
            "conversation_index",
            user,
            conversation_id,
            meta,
            self.settings.conversation_ttl_seconds,
        )

    async def conversation_meta(self, user: str, conversation_id: str) -> dict[str, Any] | None:
        # Compatibility for callers of the old directory API. New sessions live in M1.
        row = await self.chat_history.get(user, conversation_id)
        if row:
            if row["status"] != "normal":
                return None
            return {
                k: row[k]
                for k in (
                    "conversation_id",
                    "thread_id",
                    "name",
                    "inputs",
                    "created_at",
                    "updated_at",
                )
            }
        return await self.get("conversation_index", user, conversation_id)

    async def list_conversations(self, user: str, limit: int = 1000) -> list[dict[str, Any]]:
        items = await self.store.asearch(
            self.namespace("conversation_index", user),
            filter={"expires_at": {"$gt": utcnow().timestamp()}},
            limit=limit,
        )
        metas: list[dict[str, Any]] = []
        for item in items:
            value = item.value.get("value") if isinstance(item.value, dict) else None
            if isinstance(value, dict):
                metas.append(value)
        return metas

    async def save_run(self, record: RunRecord) -> None:
        async with self._run_locks.hold(record.run_id):
            if self._writers.get(record.run_id) is not record:
                current = await self.get_raw("runs", record.scope_key, record.run_id)
                if current and RunRecord.model_validate(current["value"]).completed:
                    return
                self._writers[record.run_id] = record
            value = record.model_dump(mode="json")
            value["status"] = record.confirmed_status
            await self.put(
                "runs",
                record.scope_key,
                record.run_id,
                value,
                self.settings.run_ttl_seconds,
            )
            if record.completed:
                self._writers.pop(record.run_id, None)

    async def commit_completion(
        self, candidate: RunRecord, *, recovery: bool
    ) -> tuple[RunRecord, bool]:
        """串行确认完成快照，回执丢失时核对同一事件。返回已存快照及是否为本次写入。"""
        key, scope = candidate.run_id, candidate.scope_key
        async with self._run_locks.hold(key):
            self._writers.pop(key, None)
            namespace = self.namespace("runs", scope)
            expires_at = utcnow().timestamp() + self.settings.run_ttl_seconds
            try:
                current = await self.get_raw("runs", scope, key)
                if recovery:
                    if not current or current["expires_at"] <= utcnow().timestamp():
                        raise DomainError("conversation_not_found", "运行已过期。")
                    expires_at = current["expires_at"]
                if current:
                    saved = RunRecord.model_validate(current["value"])
                    if saved.completed:
                        saved.status = saved.confirmed_status
                        return saved, False
                envelope = {"expires_at": expires_at, "value": candidate.model_dump(mode="json")}
                for attempt in range(2):
                    try:
                        await self.store.aput(namespace, key, envelope)
                        return candidate, True
                    except Exception:
                        current = await self.get_raw("runs", scope, key)
                        if current:
                            saved = RunRecord.model_validate(current["value"])
                            if saved.completed:
                                saved.status = saved.confirmed_status
                                return saved, saved.completed == candidate.completed
                        if attempt or not current or current["expires_at"] <= utcnow().timestamp():
                            raise
            except DomainError:
                raise
            except Exception as exc:
                raise unconfirmed_completion() from exc
            raise unconfirmed_completion()

    async def save_delivery(self, record: RunRecord) -> None:
        """迟到的传输回执只更新动作字段，不覆盖完成事件或刷新 TTL。"""
        key, scope = record.run_id, record.scope_key
        async with self._run_locks.hold(key):
            current = await self.get_raw("runs", scope, key)
            if not current or current["expires_at"] <= utcnow().timestamp():
                return
            value = current["value"].copy()
            delivery = value.get("action_delivery", {}).copy()
            for action_id in delivery.keys() & record.action_delivery.keys():
                delivery[action_id] = record.action_delivery[action_id]
            value["action_delivery"] = delivery
            if timing := record.metrics.get("action_transport_ms"):
                metrics = value["metrics"].copy()
                metrics["action_transport_ms"] = {
                    **metrics.get("action_transport_ms", {}),
                    **timing,
                }
                value["metrics"] = metrics
            await self.store.aput(self.namespace("runs", scope), key, {**current, "value": value})

    async def archive_run(self, scope, run_id):
        """Read only a live snapshot. Do not refresh or delete an expired PG entry."""
        item = await self.get_raw("runs", scope, run_id)
        if item and item["expires_at"] > utcnow().timestamp():
            return RunRecord.model_validate(item["value"])
        return None

    async def archive_runs(self, *, existing=None):
        """按页检查归档标记，已有清单的运行无需再次反序列化全部模型和工具结果。"""
        offset = 0
        while True:
            rows = await self.store.asearch(
                (self.ROOT, "runs"),
                filter={"expires_at": {"$gt": utcnow().timestamp()}},
                limit=50,
                offset=offset,
            )
            candidates = [item for item in rows if item.value["value"].get("archive_meta")]
            present = (
                await existing([item.key for item in candidates])
                if existing and candidates
                else set()
            )
            for item in candidates:
                if item.key not in present:
                    yield RunRecord.model_validate(item.value["value"])
            if len(rows) < 50:
                return
            offset += len(rows)

    async def unfinished_runs(self) -> list[tuple[str, str]]:
        """先收集未完成运行的键，再恢复。避免更新改变分页顺序。"""
        result = []
        now = utcnow().timestamp()
        offset = 0
        while True:
            items = await self.store.asearch(
                (self.ROOT, "runs"), filter={"expires_at": {"$gt": now}}, limit=100, offset=offset
            )
            for item in items:
                events = item.value["value"].get("events", ())
                if not any(e["type"] == "completed" for e in events):
                    result.append((item.namespace[2], item.key))
            if len(items) < 100:
                return result
            offset += len(items)

    async def run(self, scope: str, run_id: str) -> RunRecord | None:
        value = await self.get("runs", scope, run_id)
        if not value:
            return None
        record = RunRecord.model_validate(value)
        record.status = record.confirmed_status
        return record

    async def request_run(self, scope: str, request_id: str) -> RunRecord | None:
        mapping = await self.get("requests", scope, fingerprint(request_id))
        return await self.run(scope, mapping["run_id"]) if mapping else None

    async def map_request(self, record: RunRecord) -> None:
        key = fingerprint(record.request_id)
        async with self._request_locks.hold(fingerprint([record.scope_key, key])):
            await self.put(
                "requests",
                record.scope_key,
                key,
                {"run_id": record.run_id},
                self.settings.run_ttl_seconds,
            )

    async def cleanup(self) -> int:
        count = 0
        # Always delete the first expired page. Offset pagination while deleting skips rows.
        while True:
            expired = await self.store.asearch(
                (self.ROOT,), filter={"expires_at": {"$lte": utcnow().timestamp()}}, limit=100
            )
            if not expired:
                return count
            for item in expired:
                if await self._delete_expired(item.namespace[1], item.namespace[2], item.key):
                    count += 1

    async def ready(self) -> bool:
        await self.store.asearch((self.ROOT,), limit=1)
        return True
