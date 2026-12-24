"""
创建日期：2026-12-17
文件功能：M1 只读历史与短期对话上下文。运行终态独立确认。
"""

import re
from dataclasses import replace

from meta_agent.adapters.chat_content import (
    clinical_text,
    display_summary,
    sanitize_history_text,
    shared_report_answer,
    without_shared_reports,
)
from meta_agent.application.report_history import REPORT, report_turn
from meta_agent.archive.trace import capture, span
from meta_agent.contracts import ConversationState, DomainError, HistoryTurn, fingerprint
from meta_agent.domains.routing import CLINICAL_BRANCHES
from meta_agent.events.dify import settled_events
from meta_agent.orchestration.identity import owner_key


class OnlineHistory:
    def __init__(self, repository):
        self.repository = repository
        self.history = repository.chat_history
        self.settings = repository.settings

    def _relaxed(self, scope):
        # 仅允许显式启用的无身份文本列表兼容入口，不能放宽带身份查询。
        return (
            self.settings.history_scope_relaxed
            and scope.role == "patient"
            and not scope.patient_identity
            and not scope.patient_ref
            and not scope.resource_grant
            and not scope.space_id
            and not scope.current_business_id
        )

    def _visible(self, scope, row, *, relaxed=False):
        if not row or row["status"] != "normal" or row["owner_key"] != owner_key(scope):
            return False
        binding = self.binding_from_row(row)
        grant = scope.resource_grant
        if grant and not grant.valid_for(scope):
            return False
        if scope.role == "operator" and scope.current_business_id and not grant:
            return False
        if binding.consultation_id and (
            not grant or binding.consultation_id != grant.consultation_id
        ):
            return False
        if binding.agent_kind == "default" and relaxed and self._relaxed(scope):
            return True
        if row["space_id"] != scope.space_id or binding.authorization_scope != scope.scope_hash:
            return False
        if (scope.patient_identity or scope.patient_ref) and not scope.has_patient:
            return False
        if binding.agent_kind in CLINICAL_BRANCHES:
            # 仅凭账号无法证明输入手机号指向的患者。按可信授权重算问诊绑定。
            patient = grant.patient_ref if grant else scope.patient_ref or ""
            return binding.consultation_context == fingerprint(
                ["room-access-v1", binding.position, binding.consultation_id, patient]
            )
        return not binding.consultation_context

    async def history_scope(self, scope, conversation_id=""):
        """仅在相同租户、接入方和账号下推断唯一可见的角色。"""
        candidates = []
        roles = (
            ("operator",)
            if scope.client_id == "backoffice"
            else ("patient", "clinician", "student")
        )
        for role in roles:
            candidate = replace(scope, role=role)
            if conversation_id:
                row = await self.history.get(owner_key(candidate), conversation_id)
                matched = self._visible(candidate, row, relaxed=True)
            else:
                matched = bool((await self.list_page(candidate, 1, ""))["data"])
            if matched:
                candidates.append(candidate)
        if len(candidates) > 1:
            raise DomainError(
                "history_identity_required",
                "该用户存在多个角色的历史，请提供当前 role 或 identity。",
            )
        return candidates[0] if candidates else scope

    async def list_page(self, scope, limit, cursor):
        owner = owner_key(scope)
        if cursor and not self._visible(scope, await self.history.get(owner, cursor), relaxed=True):
            return {"limit": limit, "has_more": False, "data": []}
        visible = []
        while len(visible) <= limit:
            rows = await self.history.list_conversations(
                owner,
                None if self._relaxed(scope) else scope.scope_hash,
                limit=limit + 1,
                cursor=cursor,
            )
            for row in rows:
                if self._visible(scope, row, relaxed=True):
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
            if len(rows) <= limit:
                break
            cursor = rows[-1]["conversation_id"]
        return {"limit": limit, "has_more": len(visible) > limit, "data": visible[:limit]}

    async def message_page(self, scope, cid, limit, cursor, *, image=False):
        row = await self.history.get(owner_key(scope), cid)
        if not self._visible(scope, row, relaxed=not image):
            raise DomainError("conversation_not_found", "会话不存在或不属于当前作用域")
        binding = self.binding_from_row(row)
        before = None
        if cursor:
            prefix, _, seq = cursor.rpartition(":")
            if prefix != cid or not re.fullmatch(r"0|[1-9][0-9]{0,18}", seq):
                return binding, [], False
            before = int(seq)
            if before >= row["next_seq"]:
                return binding, [], False
        turns = await self.history.turns(binding.thread, limit=limit + 1, before=before)
        page = turns[:limit]
        if not image:
            # 仅按账号可见的兼容列表不能拿到原患者或其他空间的共享图片。
            full_scope = self._visible(scope, row)
            for turn in page:
                if full_scope:
                    turn.assistant = shared_report_answer(
                        turn.assistant, turn.display or {}, self.settings
                    )
                else:
                    turn.assistant = without_shared_reports(turn.assistant)
                    turn.user = without_shared_reports(turn.user)
                    if turn.display:
                        turn.display.pop("shared_reports", None)
        return binding, page, len(turns) > limit

    async def has_committed_turn(self, scope, cid, run_id):
        row = await self.history.get_for_turn(owner_key(scope), cid, run_id)
        return self._visible(scope, row)

    async def _active(self, scope, cid):
        binding = await self.get(scope, cid)
        if (
            not binding
            or binding.thread != scope.thread_id(cid)
            or binding.authorization_scope != scope.scope_hash
            or scope.resource_grant
            and not scope.resource_grant.valid_for(scope)
        ):
            raise DomainError("conversation_binding_changed", "会话归属或业务授权已改变。")
        return binding

    async def load_context(self, scope, cid):
        binding = await self._active(scope, cid)
        progress = await self.history.progress(binding.thread)
        expected = progress.last_turn_id
        snapshot = await self.repository.context_snapshot(binding.thread) if expected else None
        actual = snapshot[1] if snapshot else None
        state = snapshot[0] if snapshot and actual == expected else ConversationState()
        capture(
            "context.loaded",
            expected=expected,
            actual=actual,
            source="m1",
            cold_start=(
                "no_history"
                if not expected
                else "no_context"
                if not snapshot
                else "version_mismatch"
                if actual != expected
                else None
            ),
            turns=len(state.turns),
            agent_messages=len(state.agent_messages),
        )
        return state, expected

    async def save_turn(self, ctx, expected):
        record, scope = ctx.record, ctx.scope
        binding = await self._active(scope, record.conversation_id)
        events, failures, artifacts = settled_events(record)
        texts = []
        for event in events.values():
            text = event.payload["text"]
            if binding.agent_kind in CLINICAL_BRANCHES:
                text = clinical_text(text, binding.agent_kind)
            texts.append(text)
        texts.extend(
            text
            for goal, text in failures.items()
            if goal not in events and (goal in record.goal_statuses or not events)
        )
        answer = "\n\n".join(dict.fromkeys(texts))
        from meta_agent.domains.rehab import is_shared_report_url

        shared = {}
        for ref, item in artifacts.items():
            url = item.get("url")
            if is_shared_report_url(url, ref, settings=self.settings):
                # artifact_ready 已验证可达性。只保存无查询参数的图片地址，避免进入模型上下文。
                shared[ref] = url.partition("?")[0]
            elif url and url not in answer:
                answer += "\n" + url
        created_at = int(record.created_at.timestamp())
        private = report_turn(ctx.query, answer, created_at)
        links = private.get("report_bindings", {})
        refs = {
            m["ref"]: m["base"] for m in REPORT.finditer(private["assistant"]) if m["ref"] in links
        }
        display = display_summary(private["assistant"], binding.agent_kind, refs)
        if shared:
            display["shared_reports"] = shared
        # 旧前端通过 answer 中的无签名地址定位图片。原始授权单独按轮次过期。
        for ref in display.get("report_artifacts", []):
            base = refs[ref]
            if base not in display["text"] and len(display["text"]) + len(base) < 2000:
                display["text"] += "\n" + base
        turn = HistoryTurn(
            turn_id=record.run_id,
            user=sanitize_history_text(ctx.query)[:2000],
            assistant=display["text"],
            created_at=created_at,
            display=display,
        )
        capture(
            "answer.version",
            stage="history",
            projection_kind="observed",
            text=answer,
            structured=display,
            history_text=turn.assistant,
            turn_id=turn.turn_id,
        )
        with span("persistence", "history_append"):
            saved = await self.history.append(
                binding,
                binding.thread,
                turn,
                expected_last_turn_id=expected,
                inputs=record.raw_inputs,
                name=turn.user,
            )
        capture(
            "history.commit",
            thread_id=binding.thread,
            turn_id=saved.turn_id,
            history_state="committed",
        )
        if (await self.history.progress(binding.thread)).last_turn_id != saved.turn_id:
            capture("context.save", context_state="superseded", turn_id=saved.turn_id)
            return
        if refs:
            # 私有授权独立过期。不得进入模型输入、展示摘要或长期历史。
            await self.repository.put(
                "chat_reports",
                binding.thread,
                saved.turn_id,
                {
                    ref: {"base": refs[ref], "grant": links[ref]}
                    for ref in display["report_artifacts"]
                },
                self.settings.conversation_ttl_seconds,
            )
        ctx.memory.turns.append(
            {
                "turn_id": saved.turn_id,
                "user": saved.user,
                "assistant": saved.assistant,
                "created_at": saved.created_at,
            }
        )
        try:
            with span("persistence", "context_save"):
                await self.repository.save_conversation(
                    binding.thread, ctx.memory, last_turn_id=saved.turn_id
                )
        except Exception:
            capture("context.save", context_state="failed", turn_id=saved.turn_id)
            raise
        capture("context.save", context_state="committed", turn_id=saved.turn_id)
