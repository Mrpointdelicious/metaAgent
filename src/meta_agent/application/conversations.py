"""
创建日期：2026-11-03
文件功能：在读取任何历史之前选择并绑定普通或问诊独立会话。
"""

from dataclasses import replace

from meta_agent.application.chat_sessions import (
    ChatSessions,
    inconsistent,
)
from meta_agent.application.chat_sessions import (
    ConversationBinding as ConversationBinding,
)
from meta_agent.application.legacy_conversations import read_snapshot
from meta_agent.contracts import DomainError, fingerprint, identifier
from meta_agent.domains.routing import route_from_inputs
from meta_agent.orchestration.identity import owner_key as owner_key
from meta_agent.orchestration.identity import space_id_from_inputs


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


class ConversationSelector(ChatSessions):
    async def _alias_target(self, scope, alias_key):
        owner = owner_key(scope)
        target = await self.history.alias(owner, alias_key)
        if not target and self.settings.chat_history_legacy_read_enabled:
            old = await read_snapshot(self.repository, "conversation_aliases_v2", owner, alias_key)
            if old:
                target = old["value"].get("conversation_id")
        if not target:
            return None
        if not isinstance(target, str) or len(target) > 160:
            raise inconsistent()
        binding = await self._lookup(scope, target, alias_key=alias_key)
        if binding and (binding.owner != owner or binding.authorization_scope != scope.scope_hash):
            raise inconsistent()
        return binding

    async def select(self, request):
        inputs, scope = request.raw_inputs, request.scope
        if request.client is not None:
            scope = replace(scope, client_id=request.client.name)
        try:
            kind = route_from_inputs(inputs, role=scope.role).name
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
            if kind == "consultation_room"
            else ""
        )
        owner = owner_key(scope)
        async with self.locks.hold(owner):
            binding = None
            if request.conversation_id and not source_app:
                binding = await self._lookup(scope, request.conversation_id)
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
            if binding and binding.agent_kind == "consultation_room" and not position:
                raise DomainError("consultation_position_required", "问诊续聊缺少当前位置。")
            alias_key = fingerprint([source_app, caller_id, kind, context, scope.scope_hash])
            if source_app:
                binding = await self._alias_target(scope, alias_key)
                if not binding and request.conversation_id:
                    # Some bridges send the previous internal ID while switching
                    # rooms. Only use it as an origin within this exact outer session.
                    previous = await self.get(scope, request.conversation_id)
                    if (
                        previous
                        and previous.source_app == source_app
                        and previous.caller_conversation_id == caller_id
                        and previous.agent_kind != kind
                    ):
                        binding = previous
            origin = ""
            if binding and binding.authorization_scope == scope.scope_hash:
                if binding.agent_kind == kind and binding.consultation_context == context:
                    return binding, replace(scope, agent_kind=kind, consultation_context=context)
                if binding.agent_kind == "default" and kind == "consultation_room":
                    origin = binding.conversation_id
                elif kind == "default" and binding.origin_default_conversation_id:
                    previous = await self._lookup(scope, binding.origin_default_conversation_id)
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
            if cid == request.conversation_id:
                # Failed authorization for a pre-upgrade binding must not allow
                # a new Native client to claim that still-occupied ID.
                if self.settings.chat_history_legacy_read_enabled and await read_snapshot(
                    self.repository, "conversation_bindings_v2", owner, cid
                ):
                    raise DomainError("conversation_not_found", "会话不存在或不属于当前用户。")
                # An opaque Native ID can be new, but an orphaned M1 state means the
                # durable history was lost. Never silently turn it into a new session.
                old_state = await read_snapshot(
                    self.repository, "conversations", selected.thread_id(cid), "state"
                )
                if old_state and old_state.get("last_turn_id"):
                    raise inconsistent()
            await self.history.create(
                binding, binding.thread, scope=selected, alias_key=alias_key if source_app else ""
            )
            return binding, selected
