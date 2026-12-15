"""
创建日期：2026-12-13
文件功能：验证中断恢复按精确轮次查证历史且不会创建、迁移或修改会话。
"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from meta_agent.application.conversations import ConversationBinding, ConversationSelector
from meta_agent.contracts import DomainError, HistoryTurn, fingerprint
from meta_agent.infrastructure.chat_history import InMemoryChatHistoryRepository
from meta_agent.infrastructure.locks import ThreadLockRegistry
from meta_agent.orchestration.identity import TrustedScope, owner_key


@pytest.mark.parametrize("kind", ["default", "consultation_room"])
def test_lookup_interrupted_turn_is_exact_authorized_and_read_only(kind):
    async def check():
        scope = TrustedScope("tenant", "actor", space_id="space")
        history = InMemoryChatHistoryRepository()
        settings = SimpleNamespace(
            knowledge_sources=["isolated"], chat_history_legacy_read_enabled=True
        )
        repo = SimpleNamespace(settings=settings)
        sessions = ConversationSelector(repo, history, ThreadLockRegistry())
        position = "问诊房间" if kind == "consultation_room" else ""
        binding = ConversationBinding(
            conversation_id="cid",
            owner=owner_key(scope),
            authorization_scope=scope.scope_hash,
            access_version=1,
            agent_kind=kind,
            position=position,
            consultation_context=(
                fingerprint(["room-access-v1", position, "", ""]) if position else ""
            ),
        )
        turns = [
            HistoryTurn(turn_id=f"run_{i}", seq=i, user="q", assistant="a", created_at=1700000000)
            for i in range(2)
        ]
        # 旧目录缺少身份列，恢复核验不得触发 complete_identity 或访问旧 PG 目录。
        await history.import_history(
            binding,
            binding.thread,
            turns,
            source="bound_v2",
            meta={"inputs": {"space_id": "space"}},
        )
        before = await history.get(binding.owner, "cid")
        assert before["tenant_id"] is None and before["last_turn_id"] == "run_1"
        assert await sessions.has_committed_turn(scope, "cid", "run_0")
        assert not await sessions.has_committed_turn(scope, "cid", "run_2")
        assert not await sessions.has_committed_turn(scope, "missing", "run_0")
        assert await history.get(binding.owner, "missing") is None
        for other in (
            replace(scope, end_user_id="other"),
            replace(scope, policy_scope="changed"),
            replace(scope, space_id="other"),
        ):
            assert not await sessions.has_committed_turn(other, "cid", "run_0")
        assert await history.get(binding.owner, "cid") == before
        assert await history.turns(binding.thread) == turns[::-1]

        row = history._rows[binding.owner, "cid"]
        row["status"] = "deleted"
        assert not await sessions.has_committed_turn(scope, "cid", "run_0")
        row["status"] = "normal"
        row["conversation_id"] = "corrupt-binding"
        with pytest.raises(DomainError) as error:
            await sessions.has_committed_turn(scope, "cid", "run_0")
        assert error.value.code == "chat_history_inconsistent"

    asyncio.run(check())
