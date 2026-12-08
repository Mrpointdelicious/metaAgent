"""
创建日期：2026-12-03
文件功能：界定患者自述、报告引用、确认依据和记忆归属。
"""

import re
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from meta_agent.contracts import fingerprint, utcnow
from meta_agent.memory.schemas import PreferenceError, memory_enabled
from meta_agent.orchestration.identity import owner_key

HEALTH_TOOL = "manage_patient_health_memory"
HEALTH_NAMESPACE = "patient-health-v1"
Kind = Literal["goal", "routine", "symptom", "condition", "medication", "allergy", "report_link"]
Topic = Literal[
    "activity", "sleep", "diet", "symptom", "condition", "medication", "allergy", "other"
]
State = Literal["active", "inactive", "disputed"]

TOPICS = {
    "activity": r"步数|散步|运动|活动|锻炼|训练|跑步|步行|steps?|walk|exercise",
    "sleep": r"夜班|睡眠|睡觉|入睡|作息|早睡|起床|sleep|night shift",
    "diet": r"饮食|吃饭|早餐|饮水|食物|饮料|忌口|diet|meal",
    "allergy": r"过敏|allerg",
    "medication": r"用药|服药|停药|吃药|药物|服用|口服|medication|medicine",
    "symptom": r"症状|痛|疼|发热|头晕|咳嗽|恶心|不舒服|symptom|pain",
    "condition": r"病史|确诊|诊断|患有|糖尿病|高血压|疾病|病情|diagnos|condition",
}
CLINICAL = frozenset(("allergy", "medication", "symptom", "condition"))
SAVE = r"(?:请|帮我|请帮我)?(?:记住|记下|长期保存|保存到健康记忆|记录下来)|please remember|remember"
NO_SAVE = re.compile(
    r"(?:不要|不用|不能|别|不想|不必|不需要).{0,10}(?:记|存|录)|仅本次|只限本轮|这次就好"
    r"|不(?:保存|留存|记录|记入|记住|记了)|撤回保存|忘掉这条"
    r"|do not (?:save|remember)|don't (?:save|remember)",
    re.I,
)
NOT_SELF = re.compile(
    r"假设|如果|假如|比如|例如|据说|转述|引用|报告.{0,3}(?:写|说|提示)"
    r"|父亲|母亲|爸爸|妈妈|我[爸妈哥姐弟妹]|家人|儿子|女儿|孩子|丈夫|妻子|朋友|亲属|家属|爷爷|奶奶"
    r'|[“”‘’「」『』"<>]|\b(?:if|suppose|my (?:mother|father|child))\b',
    re.I,
)
CONFIRM = re.compile(
    r"(?:是的[，, ]*)?(?:确认保存|同意保存|请保存这条|确认记住|可以记住|yes,? save it)"
    r"[。！.! ]*",
    re.I,
)
FOLLOWUP = re.compile(
    r"下(?:周|次|月).{0,20}(?:比|对照|看|跟进|跟踪)|(?:以后|后续).{0,12}(?:比|对照|跟进)"
    r"|(?:记住|保存).{0,12}(?:图|报告)|compare.{0,30}(?:next|later)",
    re.I,
)
REPORT_QUERY = re.compile(r"报告|(?:这张|那张|上次的|上周的|手表|步数)图|图表|chart|report", re.I)
REPORT_POINT = re.compile(r"(?:图[上中里]|图表中|报告[中里])的?[这那](?:一)?(?:天|项|行|个点)")
# Only a bounded set of ordinary activities can be kept without item-specific confirmation.
# A novel phrase still goes through the same confirmation as a clinical statement.
ROUTINE_WORDS = re.compile(
    r"(?:我的|我是|本人|我|目标|希望|计划|打算|通常|习惯|平时|长期|经常|一直|尽量|每天|每周"
    r"|工作日|周末|每晚|每早|早上|晚上|早睡|早起|起床|睡觉|入睡|夜班|上班|上|散步|跑步"
    r"|步行|锻炼|运动|训练|早餐|吃饭|喝水|饮水|次|步|天|分钟|小时|点|是|会|想|在|去|不"
    r"|[零一两二三四五六七八九十百千万\d\s])+"
)


class HealthContent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Kind
    statement: str | None = Field(default=None, min_length=2, max_length=240)
    evidence_handle: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    state: State = "active"
    expected_version: int | None = Field(default=None, ge=1, strict=True)

    @model_validator(mode="after")
    def source_shape(self) -> Self:
        if self.kind == "report_link":
            if self.statement is not None or self.evidence_handle is None:
                raise ValueError("report_handle_required")
        elif self.statement is None or self.evidence_handle is not None:
            raise ValueError("patient_statement_required")
        return self


class HealthArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["create", "update"] = "create"
    content: HealthContent
    id: UUID | None = None

    @model_validator(mode="after")
    def valid_operation(self) -> Self:
        update = self.action == "update"
        if update != (self.id is not None) or update != (self.content.expected_version is not None):
            raise ValueError("invalid_update_version")
        if not update and self.content.state != "active":
            raise ValueError("invalid_initial_state")
        return self


@dataclass(frozen=True)
class HealthScope:
    owner: str
    subject: str
    scope: str

    @classmethod
    def from_scope(cls, scope):
        if not (scope.has_patient and scope.identity_context_token and scope.health_memory_consent):
            raise PreferenceError("health_memory_not_authorized")
        return cls(
            owner_key(scope), fingerprint([scope.tenant_id, scope.patient_ref]), scope.scope_hash
        )

    @property
    def namespace(self):
        return (HEALTH_NAMESPACE, self.owner, self.subject, self.scope)


@dataclass(frozen=True)
class HealthItem:
    kind: Kind
    topic: Topic
    item_key: str
    source_ref: str
    statement: str | None = None
    report_revision: int | None = None
    source_snapshot: str | None = None
    page_no: int | None = None
    block_ref: str | None = None
    observed_on: date | None = None
    confirmed_at: datetime | None = None
    confirmation_ref: str | None = None
    review_at: datetime | None = None
    state: State = "active"

    def value(self):
        return (
            self.kind,
            self.topic,
            self.statement,
            self.report_revision,
            self.source_snapshot,
            self.source_ref if self.kind == "report_link" else None,
            self.page_no,
            self.block_ref,
            self.observed_on,
            self.state,
        )


@dataclass(frozen=True)
class HealthRecord:
    id: UUID
    item: HealthItem
    version: int
    updated_at: datetime


def revised_record(old, args, item, generated_id, now):
    if old is None:
        if args.action == "update":
            raise PreferenceError("memory_not_found")
        return HealthRecord(generated_id, item, 1, now)
    if old.item.kind != item.kind:
        raise PreferenceError("memory_key_mismatch")
    same = old.item.value() == item.value()
    expired = old.item.review_at is not None and old.item.review_at <= now
    if same and not expired:
        return old
    if (
        same
        and expired
        and item.state == "active"
        and item.confirmation_ref
        and item.confirmation_ref != old.item.confirmation_ref
        and item.review_at
        and item.review_at > now
        and args.action == "create"
    ):
        return HealthRecord(old.id, item, old.version + 1, now)
    if old.item.kind == "report_link" and not same:
        raise PreferenceError("new_report_reference_required")
    if args.action != "update" or old.version != args.content.expected_version:
        raise PreferenceError("memory_version_conflict")
    return HealthRecord(old.id, replace(item, item_key=old.item.item_key), old.version + 1, now)


def topics_for(query):
    return tuple(k for k, pattern in TOPICS.items() if re.search(pattern, query, re.I))


def wants_report(query, locator=None):
    point_requested = REPORT_POINT.search(query)
    if point_requested and not (locator and locator.page_no and locator.block_ref):
        return False
    return bool(
        FOLLOWUP.search(query)
        and (REPORT_QUERY.search(query) or point_requested)
        and not NO_SAVE.search(query)
        and not NOT_SELF.search(query)
        and not re.search(
            r"是否|要不要|[?？]|(?:不|别|无需).{0,20}(?:比|对照|看|跟进|留存)"
            r"|(?:don't|do not).{0,15}(?:compare|save)",
            query,
            re.I,
        )
    )


def health_enabled(ctx):
    return (
        memory_enabled(ctx, HEALTH_TOOL)
        and bool(ctx.scope.identity_context_token)
        and ctx.scope.health_memory_consent
    )


def _statement(query, text, kind):
    if NO_SAVE.search(query) or NOT_SELF.search(query):
        raise PreferenceError("patient_statement_required")
    # Match a complete patient-authored sentence. Never extract a positive substring
    # from a negation, a question, or a time-qualified statement.
    for sentence in re.split(r"[。！!\n；;]", query.strip()):
        sentence = sentence.strip().rstrip(".")
        cleaned = re.sub(
            rf"^(?:{SAVE})[：:，, ]*|(?:[，, ]+|(?=请|帮我))(?:{SAVE})$",
            "",
            sentence,
            flags=re.I,
        )
        if cleaned == text:
            break
    else:
        raise PreferenceError("patient_statement_required")
    if not re.match(r"^(?:我|本人|I\b|My\b)", text, re.I) or re.search(
        r"[?？]|是否|会不会|吗$|假如", text
    ):
        raise PreferenceError("patient_statement_required")
    topics = topics_for(text)
    if kind in CLINICAL:
        if kind not in topics:
            raise PreferenceError("statement_kind_mismatch")
        return kind, cleaned != sentence
    if any(t in CLINICAL for t in topics):
        raise PreferenceError("clinical_confirmation_required")
    intent = (
        r"目标|计划|打算|希望|my goal|I plan"
        if kind == "goal"
        else r"通常|习惯|每天|每周|长期|平时|经常|一直|usually|every (?:day|week)"
    )
    if not re.search(intent, text, re.I) or not topics:
        raise PreferenceError("sustained_statement_required")
    return topics[0], cleaned != sentence


def _asked_to_save(answer, statement):
    # The chat frontend displays the text after [Answer:]. The archived reply
    # can also contain preceding timestamp, navigation or report markers.
    if answer.startswith("["):
        _, marker, displayed = answer.partition("[Answer:]")
        if not marker:
            return False
        answer = displayed
    # A save question must name the exact pending statement or refer directly
    # to the just-quoted statement. A question about another item is insufficient.
    literal = re.escape(statement)
    quoted = rf"""[“‘「"']{literal}[”’」"']"""
    named = rf"(?:{quoted}|{literal})"
    preceding = rf"(?:{quoted}|(?:^|[：:，,。；;\n]\s*){literal})"
    ask = r"(?:请问)?(?:您|你)?(?:是否|愿意|要我|可以)?(?:确认|同意)?(?:保存|记住)"
    referent = r"(?:这(?:一)?条(?:自述|信息|记录|健康记忆)?|这句话|此条自述)?(?:吗|么)?"
    end = r"[？?。！!\s]*$"
    return bool(
        re.search(rf"(?:^|[。！!？?，,\n；;]\s*){ask}[：:，,\s]*{named}(?:吗|么)?{end}", answer)
        or re.search(rf"{preceding}[。！!\n；;，,\s]+{ask}{referent}{end}", answer)
        or re.search(
            rf"(?:shall I|may I|should I|would you like me to) save\s+{named}{end}", answer, re.I
        )
    )


def patient_statement(ctx, args):
    content, now = args.content, utcnow()
    text, kind = content.statement, content.kind
    query = ctx.query.strip()
    if NO_SAVE.search(query):
        raise PreferenceError("patient_declined_memory")
    ref = ctx.record.run_id
    pending = ctx.memory.variables.get("health_memory_confirmation", {})
    signature = fingerprint(
        [ctx.scope.scope_hash, ctx.record.conversation_id, args.model_dump(mode="json")]
    )
    confirmed = False
    if CONFIRM.fullmatch(query):
        previous = ctx.memory.turns[-1] if ctx.memory.turns else {}
        if (
            pending.get("signature") != signature
            or pending.get("until", 0) < now.timestamp()
            or pending.get("turn_count") != len(ctx.memory.turns) - 1
            or fingerprint(previous.get("user", "")) != pending.get("query_hash")
            or not _asked_to_save(previous.get("assistant", ""), text)
            or not previous.get("user")
        ):
            raise PreferenceError("confirmation_missing")
        query, ref, confirmed = previous["user"], pending["turn"], True
    topic, explicit = _statement(query, text, kind)
    confirmed = confirmed or explicit
    if content.state != "active" and not re.search(
        r"停止|结束|不再|停用|停药|有误|存疑|不确定|纠正", text
    ):
        raise PreferenceError("correction_required")
    if not confirmed and (
        kind in CLINICAL or args.action == "update" or not ROUTINE_WORDS.fullmatch(text)
    ):
        ctx.memory.variables["health_memory_confirmation"] = {
            "signature": signature,
            "turn": ref,
            "query_hash": fingerprint(query),
            "turn_count": len(ctx.memory.turns),
            "until": (now + timedelta(minutes=15)).timestamp(),
        }
        raise PreferenceError("confirmation_required")
    observed = None
    dated = re.match(r"^(?:我|本人)(?:曾经?|当时)?(?:在|于)\s*(\d{4}-\d\d-\d\d)", text)
    if dated:
        try:
            observed = date.fromisoformat(dated[1])
        except ValueError:
            raise PreferenceError("invalid_observation_date") from None
    review = None
    if kind in ("symptom", "medication"):
        days = getattr(ctx.settings, f"patient_memory_{kind}_review_days")
        review = now + timedelta(days=days)
        end = re.search(r"(?:到|截至|直到|至|until)\s*(\d{4}-\d\d-\d\d)", text, re.I)
        if end:
            try:
                end_day = date.fromisoformat(end[1]) + timedelta(days=1)
            except (ValueError, OverflowError):
                raise PreferenceError("invalid_review_date") from None
            review = min(review, datetime.combine(end_day, time.min, UTC))
    return HealthItem(
        kind,
        topic,
        fingerprint([kind, text]),
        ref,
        statement=text,
        observed_on=observed,
        confirmed_at=now if confirmed else None,
        confirmation_ref=ctx.record.run_id if confirmed else None,
        review_at=review,
        state=content.state,
    )
