"""
创建日期：2026-12-08
文件功能：验证会话回填、稳定分页、权限、双库故障及冷启动。
"""

import asyncio
from copy import deepcopy
from dataclasses import replace

import pytest
from fastapi import HTTPException

from meta_agent.application.conversations import ConversationBinding, owner_key
from meta_agent.contracts import ConversationState, DomainError, HistoryTurn, fingerprint
from meta_agent.infrastructure.migrate_history import migrate_history
from meta_agent.orchestration.capabilities import bind_access_scope
from meta_agent.orchestration.identity import TrustedScope
from tests.helpers.identity import clinical_scope, operator_scope, patient_scope
from tests.helpers.runtime import request, runtime
from tests.test_consultation_sessions import activate
from tests.test_legacy_conversations import CID, OLD_THREAD, SCOPE, seed_legacy

BASE = TrustedScope("tenant", "actor", role="clinician")
CID_V2 = "native:conversation:1"


async def seed_bound(repo, scope, *, cid=CID_V2, count=20, bridge=False):
    binding = ConversationBinding(
        owner=owner_key(scope),
        conversation_id=cid,
        authorization_scope=scope.scope_hash,
        access_version=1,
        agent_kind="default",
        source_app="outer" if bridge else "",
        caller_conversation_id="ext-101" if bridge else "",
        position="大厅",
        created_at=1700000000,
    )
    await repo.put("conversation_bindings_v2", binding.owner, cid, binding.model_dump(), 3600)
    if bridge:
        await repo.put(
            "conversation_aliases_v2",
            binding.owner,
            binding.alias_key,
            {"conversation_id": cid},
            3600,
        )
    state = ConversationState(
        turns=[
            {"user": f"历史第{i}问", "assistant": f"[Answer:]原始第{i}答"} for i in range(count)
        ],
        variables={"marker": "old"},
    )
    await repo.put("conversations", binding.thread, "state", state.model_dump(mode="json"), 3600)
    await repo.save_conversation_index(
        binding.owner, cid, binding.thread, {"pos": "大厅", "token": "never-retain"}, "首轮标题"
    )
    return binding


def sample_turn(run_id, text="同样的内容"):
    return HistoryTurn(
        turn_id=run_id, seq=0, user=text, assistant="测试反馈", created_at=1800000000
    )


@pytest.mark.parametrize("entry", ["continue", "messages", "list"])
def test_first_use_before_dispatch_preserves_window_and_old_cursors(entry, monkeypatch):
    async def check():
        async with runtime() as (c, _):
            app, repo, history = c.application, c.repository, c.chat_history
            selector = app.conversations
            scope = bind_access_scope(BASE, c.settings)
            binding = await seed_bound(repo, scope)
            snapshot = await repo.get_raw("conversations", binding.thread, "state")
            if entry == "list":
                page = await selector.list_page(scope, 20, "")
                assert page["data"][0]["name"] == "首轮标题"
                assert "never-retain" not in str(page)
            elif entry == "messages":
                _, page, more = await selector.message_page(scope, CID_V2, 2, f"{CID_V2}:19")
                assert [t.seq for t in page] == [18, 17] and more
                assert page[-1].created_at == 1700000017
                assert page[-1].assistant == "原始第17答"
                for wrong in ("other:1", f"{CID_V2}:01", f"{CID_V2}:20000", f"{CID_V2}:"):
                    assert (await selector.message_page(scope, CID_V2, 2, wrong))[1] == []
            if entry != "continue":
                current = await repo.get_raw("conversations", binding.thread, "state")
                assert current["expires_at"] == snapshot["expires_at"]
                assert current["value"]["updated_at"] == snapshot["value"]["updated_at"]

            activate(c, ["正常续聊"])
            dispatch = app._dispatch

            async def expire(ctx):
                current = await history.progress(binding.thread)
                assert current.next_seq == len(ctx.memory.turns) == 20
                assert ctx.memory.variables["marker"] == "old"
                await repo.put("conversations", binding.thread, "state", snapshot["value"], -1)
                await dispatch(ctx)

            monkeypatch.setattr(app, "_dispatch", expire)
            run = await app.execute(request("续聊", scope=BASE, conversation=CID_V2))
            assert run.record.status == "succeeded"
            assert (await history.progress(binding.thread)).next_seq == 21
            _, turns, more = await selector.message_page(scope, CID_V2, 100, "")
            assert not more and len(turns) == 21 and turns[0].turn_id == run.record.run_id
            pg = await repo.get_raw("conversations", binding.thread, "state")
            assert pg["last_turn_id"] == turns[0].turn_id
            assert len(pg["value"]["turns"]) == 21

    asyncio.run(check())


@pytest.mark.parametrize("change", [None, "turn", "variables"])
@pytest.mark.parametrize("resume", ["offline", "online"])
def test_resume_repairs_only_identical_unmarked_migration(change, resume, monkeypatch):
    async def check():
        async with runtime() as (c, _):
            repo, history = c.repository, c.chat_history
            scope = bind_access_scope(BASE, c.settings)
            b = await seed_bound(repo, scope, bridge=True)
            before = deepcopy(await repo.get_raw("conversations", b.thread, "state"))
            report = await migrate_history(repo, history)
            assert report["eligible"] == 1 and report["verified_alias"] == 1
            assert report["synthesized_times"] == 20
            assert await history.get(b.owner, CID_V2) is None
            assert await repo.get_raw("conversations", b.thread, "state") == before

            async def interrupted(*args):
                raise OSError("simulated process death")

            with monkeypatch.context() as patch:
                patch.setattr(repo, "mark_conversation", interrupted)
                with pytest.raises(OSError):
                    await migrate_history(repo, history, mode="apply")
            row = await history.get(b.owner, CID_V2)
            assert row["end_user_id"] is None and row["source_count"] == 20
            assert await history.alias(b.owner, b.alias_key) == CID_V2
            if change:
                changed = deepcopy(before)
                if change == "turn":
                    changed["value"]["turns"][-1]["user"] = "unverified replacement"
                else:
                    changed["value"]["variables"]["marker"] = "unverified replacement"
                await repo.store.aput(repo.namespace("conversations", b.thread), "state", changed)
            if resume == "offline":
                report = await migrate_history(repo, history, mode="resume")
                assert report["existing"] == 1 and not report["imported"]
            memory, expected = await c.application.conversations.load_context(scope, CID_V2)
            current = await repo.get_raw("conversations", b.thread, "state")
            assert current["expires_at"] == before["expires_at"]
            assert current.get("last_turn_id") == (None if change else row["last_turn_id"])
            assert expected == row["last_turn_id"]
            assert len(memory.turns) == (0 if change else 20)
            assert (await history.get(b.owner, CID_V2))["end_user_id"] == BASE.end_user_id
            assert len(await history.turns(b.thread, limit=100)) == 20

    asyncio.run(check())


def test_cli_pre_v2_preserves_remaining_lifetime_and_is_idempotent():
    async def check():
        async with runtime(
            legacy_conversation_client="primary", hospital_ops_open_to_all_roles=True
        ) as (c, _):
            repo = c.repository
            await seed_legacy(repo)
            old = await repo.get_raw("conversations", OLD_THREAD, "state")
            assert (await migrate_history(repo, c.chat_history))["eligible"] == 1
            assert (await migrate_history(repo, c.chat_history, mode="apply"))["imported"] == 1
            assert (await migrate_history(repo, c.chat_history, mode="resume"))["existing"] == 1
            pg = await repo.get_raw("conversations", SCOPE.thread_id(CID), "state")
            assert pg["expires_at"] == old["expires_at"]
            assert pg["value"]["updated_at"] == old["value"]["updated_at"]
            assert "old-tool-payload" not in str(pg)
            master = await c.chat_history.get(owner_key(SCOPE), CID)
            assert master["last_turn_id"] == pg["last_turn_id"]
            assert master["source"] == "pre_v2"

    asyncio.run(check())


def test_migration_over_1000_and_alias_conflicts_expiry_and_orphan_marker():
    async def check():
        async with runtime() as (c, _):
            repo, history = c.repository, c.chat_history
            scope = bind_access_scope(BASE, c.settings)
            for i in range(1001):
                b = ConversationBinding(
                    owner=owner_key(scope),
                    authorization_scope=scope.scope_hash,
                    conversation_id=f"batch-{i}",
                    access_version=1,
                    agent_kind="default",
                )
                await repo.put(
                    "conversation_bindings_v2", b.owner, b.conversation_id, b.model_dump(), 900
                )
            bad = await seed_bound(repo, scope, cid="bad", bridge=True)
            await repo.put(
                "conversation_aliases_v2",
                bad.owner,
                bad.alias_key,
                {"conversation_id": "batch-1"},
                900,
            )
            orphan = await seed_bound(repo, scope, cid="lost")
            await repo.save_conversation(
                orphan.thread, ConversationState(), last_turn_id="m1-existing"
            )
            await seed_bound(repo, scope, cid="expired")
            await repo.put("conversation_bindings_v2", b.owner, "expired", {}, -1)
            report = await migrate_history(repo, history, mode="apply", batch_size=85)
            assert report["imported"] == report["missing"] == 1001
            assert report["conflicts"] >= 2 and report["expired"] == 1
            assert await history.get(b.owner, "batch-1000")
            for cid in ["bad", "lost", "expired"]:
                assert await history.get(b.owner, cid) is None
            with pytest.raises(DomainError, match="历史版本"):
                await c.application.conversations.lookup(scope, "lost")

    asyncio.run(check())


def test_failure_boundaries_do_not_replay_or_advance_old_context(monkeypatch):
    async def check():
        async with runtime() as (c, backend):
            selector, repo, history = c.application.conversations, c.repository, c.chat_history
            scope = bind_access_scope(BASE, c.settings)
            b = await seed_bound(repo, scope)
            await selector.lookup(scope, CID_V2)
            memory, expected = await selector.load_context(scope, CID_V2)
            assert len(memory.turns) == 20
            memory.previous_category = "previous private task"
            memory.variables["unsafe"] = "private"
            memory.agent_messages = [{"content": "private"}]
            turn = sample_turn("run_021")

            async def read_failed(*args, **kwargs):
                raise TimeoutError

            async def failed(*args, **kwargs):
                raise DomainError("chat_history_unavailable", "故障模拟", retryable=True)

            with monkeypatch.context() as patch:
                patch.setattr(repo, "get_raw", read_failed)
                with pytest.raises(DomainError) as failure:
                    await selector.load_context(scope, CID_V2)
                assert failure.value.retryable
            with monkeypatch.context() as patch:
                patch.setattr(history, "append", failed)
                with pytest.raises(DomainError):
                    await selector.save_turn(scope, CID_V2, turn, {}, memory, expected)
            assert (await history.progress(b.thread)).next_seq == 20
            assert (await repo.get_raw("conversations", b.thread, "state"))[
                "last_turn_id"
            ] == expected
            with monkeypatch.context() as patch:
                patch.setattr(repo, "save_conversation", failed)
                await selector.save_turn(scope, CID_V2, turn, {}, memory, expected)
            assert (await history.progress(b.thread)).next_seq == 21
            fresh, latest = await selector.load_context(scope, CID_V2)
            assert not fresh.turns and not fresh.variables and not fresh.agent_messages
            assert latest == "run_021" and not fresh.previous_category and not backend.calls

            fresh.turns.append({"user": "新一轮", "assistant": "反馈"})
            await selector.save_turn(scope, CID_V2, sample_turn("run_022"), {}, fresh, latest)
            await selector.save_turn(scope, CID_V2, turn, {}, memory, expected)
            final, marker = await selector.load_context(scope, CID_V2)
            assert marker == "run_022" and len(final.turns) == 1
            assert (await history.progress(b.thread)).next_seq == 22

    asyncio.run(check())


def test_context_is_bounded_history_remains_and_expired_context_starts_clean():
    async def check():
        async with runtime() as (c, _):
            selector, repo, history = c.application.conversations, c.repository, c.chat_history
            scope = bind_access_scope(BASE, c.settings)
            b = await seed_bound(repo, scope, count=100)
            await selector.lookup(scope, CID_V2)
            for n in [101, 102]:
                memory, expected = await selector.load_context(scope, CID_V2)
                memory.turns.append({"user": "同样的问题", "assistant": "反馈"})
                await selector.save_turn(scope, CID_V2, sample_turn(f"r{n}"), {}, memory, expected)
            assert (await history.progress(b.thread)).next_seq == 102
            assert len((await repo.conversation(b.thread)).turns) == 100
            await repo.put("conversations", b.thread, "state", memory.model_dump(mode="json"), -1)
            fresh, expected = await selector.load_context(scope, CID_V2)
            assert expected == "r102" and not fresh.turns and not fresh.variables
            c.settings.chat_history_legacy_read_enabled = False
            await repo.delete("conversation_bindings_v2", b.owner, CID_V2)
            await repo.delete("conversation_index", b.owner, CID_V2)
            _, rows, more = await selector.message_page(scope, CID_V2, 100, "")
            assert len(rows) == 100 and more
            _, rows, more = await selector.message_page(scope, CID_V2, 100, f"{CID_V2}:2")
            assert [t.seq for t in rows] == [1, 0] and not more

    asyncio.run(check())


def test_unbound_room_visibility_filters_rows_and_cursors_before_pagination():
    async def check():
        async with runtime(patient_identity_require_token=False) as (c, _):
            selector, history = c.application.conversations, c.chat_history
            scope = bind_access_scope(BASE, c.settings)
            for i in range(6):
                position = "问诊房间"
                binding = ConversationBinding(
                    owner=owner_key(scope),
                    authorization_scope=scope.scope_hash,
                    conversation_id=f"room-{i}",
                    agent_kind="consultation_room",
                    access_version=1,
                    position=position,
                    consultation_context=fingerprint(
                        ["room-access-v1", position, "", "" if i in (0, 4) else "private-target"]
                    ),
                )
                await history.import_history(
                    binding,
                    binding.thread,
                    [sample_turn(f"old-{i}")],
                    source="bound_v2",
                    scope=scope,
                )
            page = await selector.list_page(scope, 1, "")
            assert [r["id"] for r in page["data"]] == ["room-4"] and page["has_more"]
            page = await selector.list_page(scope, 1, "room-4")
            assert [r["id"] for r in page["data"]] == ["room-0"] and not page["has_more"]
            assert not (await selector.list_page(scope, 1, "room-3"))["data"]
            with pytest.raises(HTTPException) as exc:
                await selector.message_page(scope, "room-3", 1, "")
            assert exc.value.status_code == 404

    asyncio.run(check())


@pytest.mark.parametrize("actor", ["clinician", "patient", "operator"])
def test_bound_history_requires_exact_target_and_current_grant(actor):
    async def check():
        async with runtime(patient_identity_require_token=False) as (c, _):
            selector = c.application.conversations
            if actor == "clinician":
                authorized = clinical_scope()
                unbound = replace(authorized, consultation_id="", resource_grant=None)
            elif actor == "patient":
                authorized = patient_scope("tenant", "actor")
                unbound = TrustedScope("tenant", "actor")
            else:
                authorized = operator_scope()
                unbound = replace(authorized, current_business_id=None, resource_grant=None)
            scope = bind_access_scope(authorized, c.settings)
            unbound = bind_access_scope(unbound, c.settings)
            pos = "问诊房间" if actor == "clinician" else "大厅"
            req = replace(request("问答", scope=scope), raw_inputs={"pos": pos})
            b, selected = await selector.select(req)
            await selector.save_turn(
                selected, b.conversation_id, sample_turn("id"), {}, ConversationState(), None
            )
            assert (await selector.list_page(scope, 20, ""))["data"]
            assert (await selector.message_page(scope, b.conversation_id, 20, ""))[1]
            assert not (await selector.list_page(unbound, 20, ""))["data"]
            with pytest.raises(HTTPException) as exc:
                await selector.message_page(unbound, b.conversation_id, 20, "")
            assert exc.value.status_code == 404

    asyncio.run(check())


@pytest.mark.parametrize("mode", ["dry-run", "apply", "resume"])
def test_migration_isolates_rejected_bindings_conflicts_and_deleted_rows(mode):
    async def check():
        async with runtime() as (c, _):
            repo, history = c.repository, c.chat_history
            scope = bind_access_scope(BASE, c.settings)
            old = await seed_bound(repo, scope, cid="conflicting-alias", bridge=True)
            other = old.model_copy(update={"conversation_id": "current-alias"})
            await history.create(other, other.thread, alias_key=other.alias_key, scope=scope)
            bound = await seed_bound(repo, scope, cid="changed-binding")
            different = bound.model_copy(update={"position": "新位置"})
            await history.create(different, different.thread, scope=scope)

            for cid, position in (
                ("oversize", "x" * 257),
                ("credential", "https://example.test/?access_grant=bad"),
            ):
                invalid = await seed_bound(repo, scope, cid=cid)
                await repo.put(
                    "conversation_bindings_v2",
                    invalid.owner,
                    cid,
                    {**invalid.model_dump(), "position": position},
                    500,
                )
            deleted = await seed_bound(repo, scope, cid="deleted")
            meta = await repo.conversation_meta(deleted.owner, "deleted")
            await repo.put(
                "conversation_index", deleted.owner, "deleted", {**meta, "status": "deleted"}, 500
            )
            expired = await seed_bound(repo, scope, cid="expired-context")
            await repo.put("conversations", expired.thread, "state", {}, -1)
            good = await seed_bound(repo, scope, cid="ok", count=0)
            report = await migrate_history(repo, history, mode=mode)
            assert report["conflicts"] == 2 and report["rejected"] == 2
            assert report["deleted_bindings"] == 1 and report["expired_state"] == 1
            assert report["eligible"] == 2
            assert report["imported"] == (0 if mode == "dry-run" else 2)
            assert await repo.get_raw("conversations", expired.thread, "state") is not None
            assert await history.alias(old.owner, old.alias_key) == "current-alias"
            for cid in ["deleted", "credential", "oversize", "conflicting-alias"]:
                assert await history.get(good.owner, cid) is None
            if mode == "dry-run":
                assert await history.get(good.owner, "ok") is None
            else:
                assert (await history.progress(expired.thread)).source == "unavailable"
                assert (await history.progress(good.thread)).source == "bound_v2"
                assert not (await history.progress(good.thread)).last_turn_id
            page = await c.application.conversations.list_page(scope, 20, "")
            assert {r["id"] for r in page["data"]} == {"ok", "expired-context"}

    asyncio.run(check())


@pytest.mark.parametrize("mode", ["dry-run", "apply"])
def test_migration_does_not_swallow_db_failure(monkeypatch, mode):
    async def check():
        async with runtime() as (c, _):
            scope = bind_access_scope(BASE, c.settings)
            await seed_bound(c.repository, scope)

            async def unavailable(*args, **kwargs):
                raise DomainError("chat_history_unavailable", "测试连接故障", retryable=True)

            monkeypatch.setattr(c.chat_history, "get", unavailable)
            with pytest.raises(DomainError, match="测试连接故障"):
                await migrate_history(c.repository, c.chat_history, mode=mode)

    asyncio.run(check())


def test_wrong_scope_cannot_reclaim_an_unmigrated_native_id():
    async def check():
        async with runtime() as (c, _):
            scope = bind_access_scope(BASE, c.settings)
            b = await seed_bound(c.repository, scope)
            changed = replace(scope, data_scope="current_tenant", current_business_id=31)
            with pytest.raises(DomainError, match="不存在"):
                await c.application.conversations.select(
                    request("冒用", scope=changed, conversation=CID_V2)
                )
            assert await c.chat_history.get(b.owner, CID_V2) is None
            await c.application.conversations.lookup(scope, CID_V2)
            assert (await c.chat_history.progress(b.thread)).next_seq == 20

    asyncio.run(check())


def test_bridge_alias_survives_cutover_and_keeps_an_exact_origin():
    async def check():
        async with runtime() as (c, _):
            scope = bind_access_scope(BASE, c.settings)
            selector = c.application.conversations
            old = await seed_bound(c.repository, scope, bridge=True)
            req = replace(
                request("继续", scope=scope, conversation="external:101"),
                raw_inputs={
                    "pos": "大厅",
                    "source_app": "outer",
                    "caller_conversation_id": "ext-101",
                },
            )
            original, _ = await selector.select(req)
            assert original.conversation_id == CID_V2
            await c.repository.delete("conversation_aliases_v2", old.owner, old.alias_key)
            await c.repository.delete("conversation_bindings_v2", old.owner, CID_V2)
            c.settings.chat_history_legacy_read_enabled = False
            room_request = replace(
                req, conversation_id=CID_V2, raw_inputs={**req.raw_inputs, "pos": "问诊房间"}
            )
            room, _ = await selector.select(room_request)
            assert room.origin_default_conversation_id == CID_V2
            assert (await selector.select(req))[0].conversation_id == CID_V2
            other_request = replace(
                room_request,
                raw_inputs={**room_request.raw_inputs, "caller_conversation_id": "ext-102"},
            )
            other, _ = await selector.select(other_request)
            assert not other.origin_default_conversation_id
            assert other.conversation_id != room.conversation_id

    asyncio.run(check())
