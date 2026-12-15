"""
创建日期：2026-12-08
文件功能：核对会话授权与运行版本，在同一线程锁内迁移历史并协调两库提交。
"""

import logging
import re
from dataclasses import dataclass
from typing import Literal

from fastapi import HTTPException
from pydantic import ConfigDict, Field, ValidationError

from meta_agent.adapters.chat_content import sanitize_history_text, sanitize_public_inputs
from meta_agent.application.legacy_conversations import load_legacy_conversation, read_snapshot
from meta_agent.archive.trace import capture, span
from meta_agent.contracts import (
    ConversationState,
    DomainError,
    HistoryTurn,
    StrictModel,
    fingerprint,
    utcnow,
)
from meta_agent.infrastructure.locks import ThreadLockRegistry
from meta_agent.orchestration.identity import owner_key, space_id_from_inputs, thread_id_for_scope

logger = logging.getLogger(__name__)


class ConversationBinding(StrictModel):
    model_config = ConfigDict(frozen=True)
    conversation_id: str
    owner: str
    authorization_scope: str
    access_version: int = 0
    agent_kind: Literal["default", "consultation_room"]
    consultation_context: str = ""
    consultation_id: str = ""
    position: str = ""
    origin_default_conversation_id: str = ""
    source_app: str = ""
    caller_conversation_id: str = ""
    created_at: float = Field(default_factory=lambda: utcnow().timestamp())

    @property
    def thread(self):
        return thread_id_for_scope(
            self.authorization_scope,
            self.agent_kind,
            self.consultation_context,
            self.conversation_id,
        )

    @property
    def alias_key(self):
        if not self.source_app:
            return ""
        return fingerprint(
            [
                self.source_app,
                self.caller_conversation_id,
                self.agent_kind,
                self.consultation_context,
                self.authorization_scope,
            ]
        )


def inconsistent():
    return DomainError("chat_history_inconsistent", "会话绑定或历史版本异常，已停止追加。")


def binding_from_row(row):
    """The SQL row includes progress and metadata. Keep the strict binding narrow."""
    try:
        data = {k: row[k] for k in ConversationBinding.model_fields if k in row}
        data["owner"] = row.get("owner_key", row.get("owner"))
        binding = ConversationBinding.model_validate(data)
    except (ValidationError, TypeError, KeyError) as exc:
        raise inconsistent() from exc
    if row.get("thread_id") != binding.thread:
        raise inconsistent()
    return binding


def parse_binding(data, owner, cid):
    """Never infer ownership or a clinical access version from old directory inputs."""
    try:
        binding = ConversationBinding.model_validate(
            {k: v for k, v in data.items() if k != "authorized_patient_binding"}
        )
    except ValidationError as exc:
        raise inconsistent() from exc
    if (
        owner != binding.owner
        or cid != binding.conversation_id
        or not re.fullmatch("[0-9a-f]{64}", owner)
        or not re.fullmatch("[0-9a-f]{64}", binding.authorization_scope)
        or not cid
        or len(cid) > 160
        or "created_at" not in data
        or not 0 <= binding.created_at < 253402300800
        or binding.access_version not in (0, 1)
        or (binding.agent_kind == "consultation_room" and binding.access_version != 1)
        or (binding.agent_kind == "default" and binding.consultation_context)
        or (
            binding.agent_kind == "consultation_room"
            and not re.fullmatch("[0-9a-f]{64}", binding.consultation_context)
        )
        or bool(binding.source_app) != bool(binding.caller_conversation_id)
    ):
        raise inconsistent()
    return binding


def _binding_accessible(scope, binding):
    if binding.owner != owner_key(scope) or binding.authorization_scope != scope.scope_hash:
        return False
    if (scope.patient_identity or scope.patient_ref) and not scope.has_patient:
        return False
    grant = scope.resource_grant
    if grant and not grant.valid_for(scope):
        return False
    if scope.role == "operator" and scope.current_business_id and not grant:
        return False
    if binding.consultation_id and (not grant or grant.consultation_id != binding.consultation_id):
        return False
    if binding.agent_kind == "consultation_room":
        # A room with only a pos is ordinary chat. Recompute its target fingerprint
        # so a hidden phone-bound target cannot look like an unbound room.
        if binding.access_version != 1 or not binding.position:
            return False
        patient = grant.patient_ref if grant else scope.patient_ref or ""
        expected = fingerprint(
            [
                "room-access-v1",
                binding.position,
                binding.consultation_id,
                patient,
            ]
        )
        if binding.consultation_context != expected:
            return False
    return True


def _safe_meta(binding, meta):
    if meta is None:
        return None
    if (
        meta.get("conversation_id") != binding.conversation_id
        or meta.get("thread_id") != binding.thread
        or meta.get("status", "normal") != "normal"
        or not isinstance(meta.get("inputs"), dict)
        or not isinstance(meta.get("name"), str)
        or any(
            type(meta.get(k)) not in (int, float) or not 0 <= meta[k] < 253402300800
            for k in ("created_at", "updated_at")
        )
    ):
        raise inconsistent()
    try:
        inputs = sanitize_public_inputs(meta["inputs"])
    except ValueError as exc:
        raise inconsistent() from exc
    return {
        "conversation_id": binding.conversation_id,
        "thread_id": binding.thread,
        "name": sanitize_history_text(meta["name"])[:50] or "新对话",
        "inputs": inputs,
        "created_at": meta["created_at"],
        "updated_at": meta["updated_at"],
        "status": "normal",
    }


def _state(snapshot):
    try:
        return ConversationState.model_validate(snapshot["value"])
    except ValidationError as exc:
        raise inconsistent() from exc


def _import_turns(binding, source, snapshot):
    state = _state(snapshot)
    result = []
    thread = binding.thread
    # Text alone cannot prove that an unmarked clinical state is still the
    # imported one. Include variables, messages, timestamps and the original
    # expiry in the deterministic IDs without retaining another raw copy.
    proof = fingerprint([snapshot["expires_at"], snapshot["value"]])
    for i, row in enumerate(state.turns):
        if not all(isinstance(row.get(k), str) for k in ("user", "assistant")):
            raise inconsistent()
        created = row.get("created_at", int(binding.created_at) + i)
        if type(created) not in (int, float) or not 0 <= created < 253402300800:
            raise inconsistent()
        result.append(
            HistoryTurn(
                seq=i,
                turn_id="legacy_" + fingerprint([source, thread, i, proof]),
                user=sanitize_history_text(row["user"])[:2000],
                assistant=sanitize_history_text(
                    row["assistant"], is_consultation=binding.agent_kind == "consultation_room"
                )[:2000],
                created_at=int(created),
            )
        )
    return result


@dataclass
class ImportBatch:
    binding: ConversationBinding
    source: str
    meta: dict | None
    snapshot: dict | None
    turns: list[HistoryTurn]
    aliases: tuple[str, ...] = ()
    seed: ConversationState | None = None
    missing_times: int = 0


async def prepare_import(repository, binding, *, meta=None, legacy=None):
    """Only access the state after the caller verified ownership and directory."""
    aliases = ()
    if binding.alias_key:
        alias = await read_snapshot(
            repository, "conversation_aliases_v2", binding.owner, binding.alias_key
        )
        if alias:
            if alias["value"].get("conversation_id") != binding.conversation_id:
                raise inconsistent()
            aliases = (binding.alias_key,)
    snapshot = await read_snapshot(repository, "conversations", binding.thread, "state")
    source = "pre_v2" if legacy else "bound_v2"
    seed = None
    if legacy and snapshot is None:
        seed, expires_at = legacy
        snapshot = {"expires_at": expires_at, "value": seed.model_dump(mode="json")}
    if snapshot is None:
        return ImportBatch(binding, "unavailable", meta, None, [], aliases)
    turns = _import_turns(binding, source, snapshot)
    return ImportBatch(
        binding,
        source,
        meta,
        snapshot,
        turns,
        aliases,
        seed,
        sum("created_at" not in row for row in snapshot["value"].get("turns", [])),
    )


async def bound_meta(repository, binding):
    index = await read_snapshot(
        repository, "conversation_index", binding.owner, binding.conversation_id
    )
    if index and index["value"].get("status") == "deleted":
        raise DomainError("conversation_not_found", "旧会话已删除。")
    return _safe_meta(binding, index["value"] if index else None)


async def prepare_legacy(repository, scope, cid):
    source = await load_legacy_conversation(repository, scope, cid)
    if source is None:
        return None
    meta, memory, expires_at = source
    binding = ConversationBinding(
        conversation_id=cid,
        owner=owner_key(scope),
        authorization_scope=scope.scope_hash,
        access_version=1,
        agent_kind="default",
        position=str(meta["inputs"].get("pos", "")),
        created_at=meta["created_at"],
    )
    meta = _safe_meta(binding, {**meta, "thread_id": binding.thread})
    return await prepare_import(repository, binding, meta=meta, legacy=(memory, expires_at))


async def _matches_import(history, binding, progress, source, turns):
    if (
        progress.source != source
        or progress.next_seq != progress.source_count
        or progress.source_count != len(turns)
        or not turns
        or progress.last_turn_id != turns[-1].turn_id
    ):
        return False
    rows = await history.turns(binding.thread, limit=len(turns))
    return rows == list(reversed(turns))


async def commit_import(repository, history, batch, *, scope=None):
    """Import MySQL first. Never force a marker onto an unrelated PG snapshot."""
    binding, snapshot = batch.binding, batch.snapshot
    current = await history.get(binding.owner, binding.conversation_id)
    if current:
        if current.get("status") == "deleted" or binding_from_row(current).thread != binding.thread:
            raise inconsistent()
    elif snapshot and snapshot.get("last_turn_id"):
        raise inconsistent()
    inserted = await history.import_history(
        binding,
        binding.thread,
        batch.turns,
        source=batch.source,
        meta=batch.meta,
        aliases=batch.aliases,
        scope=scope,
    )
    if snapshot and batch.turns and not snapshot.get("last_turn_id"):
        progress = await history.progress(binding.thread)
        if await _matches_import(history, binding, progress, batch.source, batch.turns):
            if batch.seed is not None:
                await repository.seed_conversation(
                    binding.thread, batch.seed, snapshot["expires_at"], progress.last_turn_id
                )
            else:
                await repository.mark_conversation(binding.thread, snapshot, progress.last_turn_id)
    return inserted


class ChatSessions:
    def __init__(self, repository, history, locks):
        self.repository, self.history = repository, history
        self.locks = ThreadLockRegistry()  # owner lock precedes the existing conversation lock
        self.threads = locks
        self.settings = repository.settings

    @property
    def isolated(self):
        settings = self.settings
        return bool(
            settings.knowledge_sources
            or settings.knowledge_corpus_path
            or settings.portfolio_enabled
        )

    def check_space(self, scope):
        if self.isolated and not (scope.space_id or "").strip():
            raise HTTPException(422, "启用知识空间隔离时必须提供 space_id")

    def _visible(self, scope, row):
        if not row or row.get("status") != "normal":
            return False
        if self.isolated and row.get("space_id") != scope.space_id:
            return False
        return _binding_accessible(scope, binding_from_row(row))

    async def get(self, scope, conversation_id):
        row = await self.history.get(owner_key(scope), conversation_id)
        if row is None or row["status"] == "deleted":
            return None
        return binding_from_row(row)

    async def has_committed_turn(self, scope, cid: str, run_id: str) -> bool:
        """核实中断轮次是否可回看，不触发会话选择、旧历史迁移或身份补写。"""
        self.check_space(scope)
        row = await self.history.get_for_turn(owner_key(scope), cid, run_id)
        # 重试尚未选择流程。沿用历史读取的授权检查和已绑定的问诊线程。
        return self._visible(scope, row)

    async def _migrate(self, scope, cid, *, alias_key=""):
        if not self.settings.chat_history_legacy_read_enabled:
            return None
        owner = owner_key(scope)
        old = await read_snapshot(self.repository, "conversation_bindings_v2", owner, cid)
        if old:
            try:
                binding = parse_binding(old["value"], owner, cid)
            except DomainError:
                logger.warning("rejected unverified pre-upgrade conversation")
                return None
            if not _binding_accessible(scope, binding):
                return None
            if alias_key and binding.alias_key != alias_key:
                return None
            thread = binding.thread
        elif alias_key or self.settings.legacy_conversation_client != scope.client_id:
            return None
        else:
            thread = thread_id_for_scope(scope.scope_hash, "default", "", cid)
        async with self.threads.hold("conversation:" + thread):
            row = await self.history.get(owner, cid)
            if row:
                return binding_from_row(row) if self._visible(scope, row) else None
            if old:
                meta = await bound_meta(self.repository, binding)
                if self.isolated and (
                    not meta or space_id_from_inputs(meta["inputs"]) != scope.space_id
                ):
                    return None
                batch = await prepare_import(self.repository, binding, meta=meta)
            else:
                batch = await prepare_legacy(self.repository, scope, cid)
                if batch is None:
                    return None
            try:
                await commit_import(self.repository, self.history, batch, scope=scope)
            except DomainError:
                raise
            except Exception as exc:
                raise DomainError(
                    "chat_history_unavailable",
                    "会话恢复暂不可用，请稍后重试。",
                    retryable=True,
                    outcome="unavailable",
                ) from exc
            return batch.binding

    async def _lookup(self, scope, cid, *, alias_key=""):
        row = await self.history.get(owner_key(scope), cid)
        if row is None:
            return await self._migrate(scope, cid, alias_key=alias_key)
        if row["status"] == "deleted":
            return None
        binding = binding_from_row(row)
        if alias_key and binding.alias_key != alias_key:
            raise inconsistent()
        return binding

    async def lookup(self, scope, conversation_id):
        async with self.locks.hold(owner_key(scope)):
            return await self._lookup(scope, conversation_id)

    async def migrate_history(self, scope):
        """Only scan the current owner's legacy directory during the cutover."""
        if not self.settings.chat_history_legacy_read_enabled:
            return
        owners = [owner_key(scope)]
        if self.settings.legacy_conversation_client == scope.client_id:
            owners.append(scope.end_user_id)
        for owner in owners:
            offset = 0
            while True:
                try:
                    page = await self.repository.store.asearch(
                        self.repository.namespace("conversation_index", owner),
                        filter={"expires_at": {"$gt": utcnow().timestamp()}},
                        limit=100,
                        offset=offset,
                    )
                except Exception as exc:
                    raise DomainError(
                        "chat_history_unavailable",
                        "旧会话目录暂不可用。",
                        retryable=True,
                        outcome="unavailable",
                    ) from exc
                for item in page:
                    if item.namespace != self.repository.namespace("conversation_index", owner):
                        continue
                    meta = item.value.get("value", {})
                    if not isinstance(meta, dict) or meta.get("conversation_id") != item.key:
                        continue
                    if meta.get("status") == "deleted":
                        continue
                    try:
                        await self.lookup(scope, item.key)
                    except DomainError as exc:
                        # An unrelated rejected legacy key must not prevent reading
                        # already-migrated rows. Do not suppress storage failures.
                        if exc.code not in {
                            "invalid_conversation_context",
                            "conversation_not_found",
                            "conversation_binding_changed",
                            "chat_history_inconsistent",
                        }:
                            raise
                        logger.warning("skipping unverified legacy directory row: %s", exc.code)
                if len(page) < 100:
                    break
                offset += len(page)

    async def list_page(self, scope, limit, cursor):
        self.check_space(scope)
        limit = max(1, min(100, limit))
        owner = owner_key(scope)
        await self.migrate_history(scope)
        if cursor and not self._visible(scope, await self.history.get(owner, cursor)):
            return {"limit": limit, "has_more": False, "data": []}
        visible = []
        while len(visible) <= limit:
            candidates = await self.history.list_conversations(
                owner, scope.scope_hash, limit=limit + 1, cursor=cursor
            )
            for row in candidates:
                if self._visible(scope, row):
                    visible.append(
                        {
                            "id": row["conversation_id"],
                            "name": row["name"],
                            "inputs": row["inputs"],
                            "status": "normal",
                            "agent_kind": row["agent_kind"],
                            "created_at": int(row["created_at"]),
                            "updated_at": int(row["updated_at"]),
                        }
                    )
            if len(candidates) <= limit:
                break
            cursor = candidates[-1]["conversation_id"]
        return {"limit": limit, "has_more": len(visible) > limit, "data": visible[:limit]}

    async def message_page(self, scope, conversation_id, limit, cursor):
        self.check_space(scope)
        limit = max(1, min(100, limit))
        owner = owner_key(scope)
        row = await self.history.get(owner, conversation_id)
        if row is None and self.settings.chat_history_legacy_read_enabled:
            try:
                await self.lookup(scope, conversation_id)
            except DomainError as exc:
                if exc.code != "invalid_conversation_context":
                    raise
                raise HTTPException(404, "会话不存在或不属于当前作用域") from exc
            row = await self.history.get(owner, conversation_id)
        if not self._visible(scope, row):
            raise HTTPException(404, "会话不存在或不属于当前作用域")
        binding = binding_from_row(row)
        if row.get("tenant_id") is None:
            await self.history.complete_identity(binding, binding.thread, scope)
        before = None
        if cursor:
            cid, _, seq = cursor.rpartition(":")
            if cid != conversation_id or not re.fullmatch(r"0|[1-9][0-9]{0,19}", seq):
                return binding, [], False
            before = int(seq)
            if before >= row["next_seq"]:
                return binding, [], False
        turns = await self.history.turns(binding.thread, limit=limit + 1, before=before)
        return binding, turns[:limit], len(turns) > limit

    async def _active(self, scope, cid):
        row = await self.history.get(owner_key(scope), cid)
        if not row or row["status"] == "deleted":
            raise inconsistent()
        binding = binding_from_row(row)
        if (
            binding.owner != owner_key(scope)
            or binding.authorization_scope != scope.scope_hash
            or binding.thread != scope.thread_id(cid)
            or (self.isolated and row.get("space_id") != scope.space_id)
        ):
            raise DomainError("conversation_binding_changed", "会话归属已改变。")
        if row.get("tenant_id") is None:
            await self.history.complete_identity(binding, binding.thread, scope)
        return binding

    async def load_context(self, scope, cid):
        """Caller holds the existing thread lock through dispatch and save_turn."""
        binding = await self._active(scope, cid)
        progress = await self.history.progress(binding.thread)
        expected = progress.last_turn_id
        snapshot = await read_snapshot(self.repository, "conversations", binding.thread, "state")
        if snapshot is None or expected is None:
            capture(
                "context.loaded",
                expected=expected,
                source=progress.source,
                cold_start="no_context" if snapshot is None else "no_history",
            )
            return ConversationState(), expected
        actual = snapshot.get("last_turn_id")
        if (
            not actual
            and progress.source in ("bound_v2", "pre_v2")
            and progress.next_seq == progress.source_count
        ):
            # The original binding can predate the first directory entry by
            # several seconds. Its time was used for missing legacy turn times.
            if (
                self.settings.chat_history_legacy_read_enabled
                and progress.source == "bound_v2"
                and any("created_at" not in t for t in snapshot["value"].get("turns", []))
            ):
                old = await read_snapshot(
                    self.repository, "conversation_bindings_v2", binding.owner, cid
                )
                if old:
                    original = parse_binding(old["value"], binding.owner, cid)
                    if original.thread == binding.thread:
                        binding = original
            turns = _import_turns(binding, progress.source, snapshot)
            if await _matches_import(
                self.history, binding, progress, progress.source, turns
            ) and await self.repository.mark_conversation(binding.thread, snapshot, expected):
                # The marker write also scrubs legacy credentials in turns and messages.
                snapshot = await read_snapshot(
                    self.repository, "conversations", binding.thread, "state"
                )
                actual = snapshot.get("last_turn_id") if snapshot else None
        capture(
            "context.loaded",
            expected=expected,
            actual=actual,
            source=progress.source,
            cold_start="version_mismatch" if actual != expected else None,
        )
        if actual != expected:
            logger.warning(
                "conversation context version mismatch",
                extra={
                    "fields": {"thread_id": binding.thread, "expected": expected, "actual": actual}
                },
            )
            return ConversationState(), expected
        return _state(snapshot), expected

    async def save_turn(self, scope, cid, turn, inputs, memory, expected):
        binding = await self._active(scope, cid)
        thread = binding.thread
        with span("persistence", "history_append"):
            saved = await self.history.append(
                binding,
                thread,
                turn,
                expected_last_turn_id=expected,
                inputs=sanitize_public_inputs(inputs),
                name=sanitize_history_text(turn.user)[:50] or "新对话",
            )
        capture(
            "history.commit", thread_id=thread, turn_id=saved.turn_id, history_state="committed"
        )
        # A late retry may refer to an already committed, superseded turn.
        with span("persistence", "history_progress"):
            progress = await self.history.progress(thread)
        if progress.last_turn_id != saved.turn_id:
            capture("context.save", context_state="superseded", turn_id=saved.turn_id)
            return
        try:
            with span("persistence", "context_save"):
                await self.repository.save_conversation(thread, memory, last_turn_id=saved.turn_id)
            capture("context.save", context_state="committed", turn_id=saved.turn_id)
        except Exception as exc:
            capture("context.save", context_state="failed", turn_id=saved.turn_id)
            # Durable history is committed. The next turn compares both stores again.
            logger.error(
                "failed to save context after history commit",
                extra={"fields": {"thread_id": thread, "error_type": type(exc).__name__}},
            )
