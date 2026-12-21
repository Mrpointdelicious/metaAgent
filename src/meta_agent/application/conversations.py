"""
创建日期：2026-11-03
文件功能：在读取任何历史之前选择并绑定普通或问诊独立会话。
"""

from dataclasses import replace

from pydantic import ConfigDict, Field

from meta_agent.adapters.chat_content import sanitize_history_text
from meta_agent.application.history import OnlineHistory
from meta_agent.application.legacy_conversations import load_legacy_conversation
from meta_agent.contracts import (
    DomainError,
    HistoryTurn,
    StrictModel,
    fingerprint,
    identifier,
    utcnow,
)
from meta_agent.domains.routing import CLINICAL_BRANCHES, ConversationKind, route_from_inputs
from meta_agent.infrastructure.locks import ThreadLockRegistry
from meta_agent.orchestration.identity import owner_key, space_id_from_inputs, thread_id_for_scope


class ConversationBinding(StrictModel):
    model_config = ConfigDict(frozen=True)
    conversation_id: str
    owner: str
    authorization_scope: str
    access_version: int = 0
    agent_kind: ConversationKind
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


def public_inputs(inputs):
    """Persist routing metadata only; credentials and patient lookup keys stay runtime-only."""
    allowed = {
        "pos",
        "timestamp",
        "spaceId",
        "space_id",
        "spaceid",
        "sceneVersion",
        "scene_version",
    }
    result = {k: v for k, v in inputs.items() if k in allowed and isinstance(v, (str, int, float))}
    space = space_id_from_inputs(inputs)
    if space is not None:
        result["space_id"] = space
    return result


def consultation_inputs(inputs):
    """Keep clinical lookup fields runtime-only, outside patient v2 identity."""
    values = {}
    for key, aliases in (
        ("patientphone", ("patientphone", "patientPhone", "patient_phone", "phone")),
        ("requesterphone", ("requesterphone", "requesterPhone", "requester_phone", "phone")),
    ):
        value = next((inputs[name] for name in aliases if inputs.get(name) not in (None, "")), None)
        if value is not None:
            values[key] = str(value)
    return values


class ConversationSelector(OnlineHistory):
    def __init__(self, repository):
        super().__init__(repository)
        self.locks = ThreadLockRegistry()

    @staticmethod
    def binding_from_row(row):
        data = {k: row[k] for k in ConversationBinding.model_fields if k != "owner"}
        binding = ConversationBinding(owner=row["owner_key"], **data)
        if binding.thread != row["thread_id"] or binding.access_version != 1:
            raise DomainError("chat_history_inconsistent", "会话绑定校验失败。")
        return binding

    async def get(self, scope, conversation_id):
        row = await self.history.get(owner_key(scope), conversation_id)
        if not row or row["status"] not in {"normal", "pending"}:
            return None
        if scope.space_id is not None and scope.space_id != row["space_id"]:
            return None
        return self.binding_from_row(row)

    async def legacy_matches(self, scope, conversation_id):
        if self.settings.legacy_conversation_client != scope.client_id:
            return False
        ids = (
            [conversation_id]
            if conversation_id
            else [
                meta["conversation_id"]
                for meta in await self.repository.list_conversations(scope.end_user_id)
            ]
        )
        for cid in ids:
            if await load_legacy_conversation(self.repository, scope, cid):
                return True
        return False

    async def _migrate_legacy(self, scope, conversation_id):
        source = await load_legacy_conversation(self.repository, scope, conversation_id)
        if source is None:
            return None
        meta, memory = source
        space = space_id_from_inputs(meta["inputs"])
        if scope.space_id is not None and scope.space_id != space:
            return None
        selected = replace(scope, agent_kind="default", consultation_context="", space_id=space)
        thread = selected.thread_id(conversation_id)
        if await self.history.get(owner_key(scope), conversation_id) is not None:
            return None
        binding = ConversationBinding(
            conversation_id=conversation_id,
            owner=owner_key(scope),
            authorization_scope=scope.scope_hash,
            access_version=1,
            agent_kind="default",
            position=str(meta["inputs"].get("pos", "")),
            created_at=meta["created_at"],
        )
        # Publish the verified owner's plain dialogue and the directory atomically.
        turns = [
            HistoryTurn(
                turn_id=fingerprint(["legacy", thread, seq]),
                user=sanitize_history_text(item["user"])[:2000],
                assistant=sanitize_history_text(item["assistant"])[:2000],
                created_at=int(item.get("created_at", binding.created_at + seq)),
            )
            for seq, item in enumerate(memory.turns)
        ]
        row = await self.history.create(
            binding,
            thread,
            scope=selected,
            initial_turns=turns,
            inputs=public_inputs(meta["inputs"]),
            name=meta["name"],
        )
        # Never overwrite a newer context after a restart during migration.
        if await self.repository.get_raw("conversations", thread, "state") is None:
            await self.repository.save_conversation(
                thread, memory, last_turn_id=row["last_turn_id"]
            )
        return binding

    async def lookup(self, scope, conversation_id):
        async with self.locks.hold(owner_key(scope)):
            return await self.get(scope, conversation_id) or await self._migrate_legacy(
                scope, conversation_id
            )

    async def migrate_history(self, scope):
        if self.repository.settings.legacy_conversation_client == scope.client_id:
            for meta in await self.repository.list_conversations(scope.end_user_id):
                await self.lookup(scope, meta["conversation_id"])

    async def select(self, request):
        inputs, scope = request.raw_inputs, request.scope
        if request.client is not None:
            scope = replace(scope, client_id=request.client.name)
        try:
            kind = route_from_inputs(
                inputs, forced=getattr(request.client, "flow", "") or "", role=scope.role
            ).name
        except ValueError as exc:
            raise DomainError("invalid_position", str(exc)) from exc
        position = inputs.get("pos", "").strip()
        business_id = inputs.get("consultation_id", scope.consultation_id)
        source_app = inputs.get("source_app", "")
        caller_id = inputs.get("caller_conversation_id", "")
        if any(
            not isinstance(v, str) or len(v) > 256 for v in (business_id, source_app, caller_id)
        ):
            raise DomainError("invalid_conversation_context", "会话上下文字段无效。")
        if bool(source_app) != bool(caller_id):
            raise DomainError("invalid_conversation_context", "桥接应用和外层会话必须同时提供。")
        if source_app and not position:
            raise DomainError("bridge_position_required", "桥接请求必须提供当前位置。")
        scope = replace(scope, position=position, consultation_id=business_id)
        grant = scope.resource_grant
        if grant and (
            not grant.valid_for(scope)
            or any(
                grant.lookup_inputs().get(key) != value
                for key, value in consultation_inputs(inputs).items()
            )
        ):
            raise DomainError(
                "resource_denied", "目标与已验证的业务授权不一致。", outcome="unsupported"
            )
        target = consultation_inputs(inputs).get("patientphone", "")
        patient = scope.patient_ref or ""
        if target:
            patient = fingerprint([patient, target])
        context = (
            fingerprint(
                ["room-access-v1", position, business_id, grant.patient_ref if grant else patient]
            )
            if kind in CLINICAL_BRANCHES
            else ""
        )
        owner = owner_key(scope)
        async with self.locks.hold(owner):
            binding = (
                await self.get(scope, request.conversation_id) if request.conversation_id else None
            )
            if binding is None and request.conversation_id and not source_app:
                binding = await self._migrate_legacy(scope, request.conversation_id)
            # Direct requests may only resume a registered ID. Native opaque IDs
            # remain a compatibility alias in the new namespace, without old state.
            if (
                request.conversation_id
                and binding is None
                and not source_app
                and (
                    request.protocol != "native"
                    or request.conversation_id.startswith("conversation_v2_")
                )
            ):
                raise DomainError("conversation_not_found", "会话不存在或不属于当前用户。")
            if (
                binding
                and binding.agent_kind in ("consultation_room", "ai_consultation")
                and not position
            ):
                raise DomainError("consultation_position_required", "问诊续聊缺少当前位置。")
            alias_key = ""
            if source_app:
                alias_key = fingerprint(
                    [source_app, caller_id, kind, context, scope.scope_hash, scope.space_id]
                )
                alias = await self.history.alias(owner, alias_key)
                if alias is None:
                    # Early five-key builds omitted space from the alias digest.
                    old_key = fingerprint([source_app, caller_id, kind, context, scope.scope_hash])
                    old_id = await self.history.alias(owner, old_key)
                    if old_id:
                        old = await self.history.get(owner, old_id)
                        if old and old["space_id"] == scope.space_id:
                            alias = old_id
                binding = await self.get(scope, alias) if alias else None
                if alias and (
                    not binding
                    or binding.agent_kind != kind
                    or binding.consultation_context != context
                    or binding.authorization_scope != scope.scope_hash
                ):
                    raise DomainError("conversation_binding_changed", "桥接会话绑定冲突。")
            origin = ""
            if binding and binding.authorization_scope == scope.scope_hash:
                if binding.agent_kind == kind and binding.consultation_context == context:
                    return binding, replace(scope, agent_kind=kind, consultation_context=context)
                if binding.agent_kind == "default" and kind == "consultation_room":
                    origin = binding.conversation_id
                elif kind == "default" and binding.origin_default_conversation_id:
                    previous = await self.get(scope, binding.origin_default_conversation_id)
                    if (
                        previous
                        and previous.authorization_scope == scope.scope_hash
                        and previous.agent_kind == "default"
                    ):
                        return previous, replace(
                            scope, agent_kind="default", consultation_context=""
                        )
            cid = identifier("conversation_v2")
            if (
                request.protocol == "native"
                and request.conversation_id
                and binding is None
                and not source_app
            ):
                cid = request.conversation_id
            binding = ConversationBinding(
                conversation_id=cid,
                owner=owner,
                authorization_scope=scope.scope_hash,
                access_version=1,
                agent_kind=kind,
                consultation_context=context,
                consultation_id=business_id,
                position=position,
                origin_default_conversation_id=origin,
                source_app=source_app,
                caller_conversation_id=caller_id,
            )
            selected = replace(scope, agent_kind=kind, consultation_context=context)
            await self.history.create(binding, binding.thread, scope=selected, alias_key=alias_key)
            return binding, selected
