"""
创建日期：2026-12-18
文件功能：验证 M1 三表作为 turn 权威存储：跨轮持久化、完成事件确认、按线程隔离。
"""

import asyncio

from tests.helpers.identity import patient_scope
from tests.helpers.runtime import request, runtime
from meta_agent.application.service import ApplicationRequest
from meta_agent.contracts import ConversationState


def test_m1_turns_persist_across_rounds_beyond_online_window():
    """三表保留全部轮次，不受在线上下文窗口裁剪影响；完成事件确认终态。"""
    async def check():
        async with runtime(conversation_turn_limit=1) as (c, backend):
            app = c.application
            scope = patient_scope("tenant", "actor", "3799")
            first = await app.execute(
                ApplicationRequest("第一轮", scope, "", "m1-r1", raw_inputs={})
            )
            cid = first.record.conversation_id
            thread = first.context.scope.thread_id(cid)
            await app.execute(
                ApplicationRequest("第二轮", scope, cid, "m1-r2", raw_inputs={})
            )
            await app.execute(
                ApplicationRequest("第三轮", scope, cid, "m1-r3", raw_inputs={})
            )
            # 三表保留全部三轮，不因在线窗口=1 而丢失。
            turns = await c.chat_history.turns(thread)
            assert len(turns) == 3
            assert [t.seq for t in turns] == [2, 1, 0]
            assert all(t.turn_id for t in turns)
            # 进度指向最新已提交轮次。
            progress = await c.chat_history.progress(thread)
            assert progress.last_turn_id == turns[0].turn_id
            assert progress.next_seq == 3
            # 完成事件确认终态：confirmed_status 必须等于完成事件的 outcome，
            # 而不是工作流中途设置的 status。
            assert first.record.completed is not None
            assert first.record.confirmed_status == first.record.completed.payload["outcome"]

    asyncio.run(check())


def test_m1_threads_are_isolated_by_scope():
    """不同作用域的会话落在独立线程，三表不串数据。"""
    async def check():
        async with runtime() as (c, backend):
            app = c.application
            a = patient_scope("tenant", "actor-a", "3799")
            b = patient_scope("tenant", "actor-b", "3799")
            ra = await app.execute(ApplicationRequest("A", a, "", "iso-a", raw_inputs={}))
            rb = await app.execute(ApplicationRequest("B", b, "", "iso-b", raw_inputs={}))
            assert ra.record.conversation_id != rb.record.conversation_id
            ta = ra.context.scope.thread_id(ra.record.conversation_id)
            tb = rb.context.scope.thread_id(rb.record.conversation_id)
            assert ta != tb
            assert len(await c.chat_history.turns(ta)) == 1
            assert len(await c.chat_history.turns(tb)) == 1

    asyncio.run(check())
