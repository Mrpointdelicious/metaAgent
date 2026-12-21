"""
创建日期：2026-12-08
文件功能：统一处理聊天正文、获准动作、报告与问诊事件的首次展示和只读回看。
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime
from typing import Any
from urllib.parse import unquote, urlsplit

from meta_agent.adapters.text import model_text
from meta_agent.contracts import (
    AnswerView,
    OutboundEvent,
    ReportLinks,
    RunRecord,
    TurnArtifactRef,
    TurnDisplaySummary,
    utcnow,
)
from meta_agent.medical_tools.registry import PATIENT_ENDPOINTS
from meta_agent.tools.ai_webapi import normalize_artifact_url

logger = logging.getLogger(__name__)

_TIMESTAMP = re.compile(r"^\[timestamp=(\d{1,20}(?:\.\d{1,9})?)\]")
_IMAGE = re.compile(r"!\[([^\]\r\n]*)\]\([^\r\n)]*\)?")
_PREFIX = re.compile(
    r"^(\s*)\[(Answer:|Telepor:|ScenePoint:|ClickPoint:|GamePoint:|DoctorRecommend:|"
    r"[Cc]web|web|timestamp=[^\]\r\n]*|answer|mode|image)\]"
)
_LEGACY_COMMAND = re.compile(
    r"^(?:\[(?:[Cc]web|web)\][^\[\s]*|\[(?:Telepor|ScenePoint|ClickPoint|GamePoint):\]\d+)"
)
_SCENE_CODE = re.compile(r"\[(?:Telepor|ScenePoint|ClickPoint|GamePoint):\][0-9]+")
_SECRET_NAME = (
    r"access[_-]?grant|(?:identity_context|resource_context|access|refresh|auth|id)[_-]?token|"
    r"web[_-]?yun[_-]?token|maxkbauth|token|authorization|api[_-]?(?:key|token)|password|signature|sig|"
    r"x-(?:amz|oss|goog)-(?:signature|credential|security-token)"
)
_SECRET = re.compile(
    rf"""(?<![A-Za-z0-9_-])["']?(?:{_SECRET_NAME})["']?\s*[:=]\s*"""
    r"""(?:Bearer\s+)?(?:"[^"]*"|'[^']*'|[^\s&\[\]{},;'"<>]+)""",
    re.I,
)
_LINK = re.compile(
    _IMAGE.pattern
    + r"|\[[Cc]web\][^\[\s]*(?:\[web\][^\[\s]*)?|\[web\][^\[\s]*|"
    + r"""https?://[^\s\[\]<>"']+""",
    re.I,
)
_URL_SECRET = re.compile(
    rf"(?:[?&#](?:{_SECRET_NAME}|auth|sign|auth_key|jwt|session_?id|client_secret)=|"
    r"https?://[^/?#\s@]+:[^/?#\s@]*@)",
    re.I,
)
_BEARER = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", re.I)
_CLINICAL_KEYS = re.compile(r'"(?:event|display_text|payload)"\s*:')
_CLINICAL_EVENTS = frozenset(
    {
        "medical_record_fill",
        "medical_advice_fill",
        "doctor_recommendation",
        "prescription_recommendation",
        "prescription_selection",
        "end_consultation",
    }
)
_CLINICAL_FALLBACK = "本轮问诊结果暂时无法展示。"


def strip_signed_report_urls(text: str) -> str:
    """只擦除真实凭据，保留用户原话与健康记忆确认所需的 [Answer:] 分隔符。"""

    def redact_link(match):
        if _URL_SECRET.search(unquote(match[0])):
            return match[1] or ""
        return match[0]

    text = _LINK.sub(redact_link, text)
    return _BEARER.sub("（已脱敏）", _SECRET.sub("（已脱敏）", text))


def sanitize_public_inputs(inputs: dict) -> dict:
    # 迁移和新写入都沿用路由的字段白名单；延迟导入以免仓储初始化循环依赖。
    from meta_agent.application.conversations import public_inputs

    return {
        key: sanitize_history_text(value) if isinstance(value, str) else value
        for key, value in public_inputs(inputs).items()
    }


def _json_object(text: str) -> dict | None:
    try:
        obj = json.loads(text)
    except (ValueError, TypeError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def sanitize_display_text(text: str) -> str:
    """模型或旧运行的可见文字不能被解释为场景指令、图片或临床对象。"""
    text = _IMAGE.sub(r"\1", strip_signed_report_urls(text))
    if "{" in text and ('"event"' in text or text.lstrip().startswith("{")):
        obj = _json_object(text)
        if (obj and "event" in obj and ("display_text" in obj or "payload" in obj)) or (
            obj is None and _CLINICAL_KEYS.search(text)
        ):
            return _CLINICAL_FALLBACK
    return _PREFIX.sub(r"\1［\2］", text)


def strip_executable_web_prefix(text: str, *, has_open_history: bool = True) -> str:
    """仅移除独立跳页前缀，保留报告的 [Cweb] 图片与配套的 [web]。"""
    if not has_open_history:
        return text
    stamp = _TIMESTAMP.match(text)
    offset = stamp.end() if stamp else 0
    return text[:offset] + re.sub(r"^(?:\[web\][^\[\s]*)+", "", text[offset:])


def extract_legacy_text(raw: str, *, is_consultation: bool = False) -> str:
    """旧消息仅能提供展示文字。即使是合法 JSON 也不能恢复为可执行事件。"""
    text = _TIMESTAMP.sub("", raw)
    while match := _LEGACY_COMMAND.match(text):
        text = text[match.end() :]
    text = text.removeprefix("[Answer:]")
    if is_consultation and text.lstrip().startswith("{"):
        obj = _json_object(text)
        if obj and isinstance(obj.get("display_text"), str) and "event" in obj:
            text = obj["display_text"].removeprefix("[Answer:]").rstrip("\r\n")
        elif not obj or _CLINICAL_KEYS.search(text):
            return _CLINICAL_FALLBACK
    return sanitize_display_text(text)


def sanitize_history_text(text: str, *, is_consultation: bool = False) -> str:
    """旧模式也能安全回看，不保留任何原始可执行控制标记。"""
    return model_text(extract_legacy_text(text, is_consultation=is_consultation)).replace(
        "\x00", ""
    )


def _valid_clinical_object(obj: dict | None, expected_event: str) -> bool:
    return (
        obj is not None
        and expected_event in _CLINICAL_EVENTS
        and obj.get("event") == expected_event
        and isinstance(obj.get("display_text"), str)
        and isinstance(obj.get("payload"), dict)
    )


def checked_clinical_object(raw_text: str, *, expected_event: str) -> dict | None:
    obj = _json_object(raw_text)
    return obj if _valid_clinical_object(obj, expected_event) else None


def build_clinical_view(result_text: str, allowed_events) -> AnswerView:
    """仅供问诊处理器调用。处理器指定允许的事件，视图不复制临床载荷。"""
    if not result_text.lstrip().startswith("{"):
        return AnswerView(text=extract_legacy_text(result_text))
    obj = _json_object(result_text)
    name = obj.get("event") if obj else None
    if (
        not isinstance(name, str)
        or name not in allowed_events
        or not _valid_clinical_object(obj, name)
    ):
        return AnswerView(text=_CLINICAL_FALLBACK)
    return AnswerView(
        text=sanitize_display_text(obj["display_text"].removeprefix("[Answer:]").rstrip("\r\n")),
        clinical_event_name=name,
    )


def open_history_url(record: RunRecord, task_id: str | None) -> str:
    """跳转的唯一可信来源是本轮成功的打开历史工具。"""
    result = record.results.get(task_id) if task_id else None
    if result is None or result.status != "succeeded":
        return ""
    fields = result.outputs
    if fields.get("tool_name") != "open_chat_history":
        return ""
    web = fields.get("web_url")
    if not isinstance(web, str) or not _safe_page_url(web):
        return ""
    command = fields.get("command") or fields.get("legacy_web")
    if command and command != "[web]" + web:
        return ""
    return web


def normalize_artifact_item(payload: dict, links: ReportLinks | None, settings) -> dict:
    item = dict(payload)
    if isinstance(item.get("expires_at"), datetime):
        item["expires_at"] = item["expires_at"].isoformat()
    display_url = (links and links.display_url) or normalize_artifact_url(settings, item["url"])
    if display_url and display_url != item["url"]:
        item["display_url"] = display_url
    if links and links.page_url:
        item["page_url"] = links.page_url
    return item


def filter_legacy_action_delivery(record: RunRecord) -> dict:
    return {
        key: status
        for key, status in record.action_delivery.items()
        if not key.startswith("action_open_")
    }


def scene_action(event: OutboundEvent) -> dict | None:
    payload = event.payload
    if event.type != "action_ready" or not _SCENE_CODE.fullmatch(payload["command_code"]):
        return None
    return {
        "type": "scene_command",
        **{key: payload[key] for key in ("action_id", "command_order", "command_code")},
    }


def history_save_failure(record: RunRecord) -> OutboundEvent | None:
    """聊天事务未确认提交时，全局错误优先于任一已经完成的业务目标。"""
    return next(
        (
            e
            for e in reversed(record.events)
            if e.type == "task_failed" and e.payload.get("code") == "chat_history_save_failed"
        ),
        None,
    )


def select_settled_events(record: RunRecord) -> list[OutboundEvent]:
    """按目标和显式替换关系选择最终版本，并补出没有对应答复的失败目标。"""
    visible, event_keys, failures = {}, {}, {}
    for event in record.events:
        key = event.goal_id or event.event_id
        if event.type in {"answer_part", "clarification"}:
            replaced_key = event_keys.get(event.payload.get("replaces"))
            if replaced_key is not None and replaced_key != key:
                visible.pop(replaced_key, None)
                # 同一原文被多次修订时，把指向被替换键的别名一并改指最新键，
                # 否则后续再次 replaces 原文会 pop 到已删除的旧键，留下多份中间稿。
                event_keys = {
                    event_id: key if value == replaced_key else value
                    for event_id, value in event_keys.items()
                }
            visible[key] = event
            event_keys[event.event_id] = key
        elif event.type == "task_failed":
            failures[key] = event
    return list(visible.values()) + [
        event
        for goal, event in failures.items()
        if goal not in visible and (goal in record.goal_statuses or not visible)
    ]


def project_event(record, event, views, *, readonly, settings) -> tuple[str, dict]:
    """投影一条正文。动作必须同时具备生产端冻结的标记和当前可信任务结果。"""
    view = views.get(event.event_id)
    raw = event.payload.get("text", "")
    consultation = (event.goal_id or "").startswith("consultation_room:")
    if view is None:
        return extract_legacy_text(raw, is_consultation=consultation), {}
    metadata: dict[str, Any] = {}
    if view.input_timestamp:
        metadata["input_timestamp"] = view.input_timestamp
    if view.table_markdown:
        metadata["table_markdown"] = strip_signed_report_urls(view.table_markdown)
    if not readonly and view.open_history_action_id and view.open_history_command_order:
        url = open_history_url(record, view.open_history_task_id)
        if url:
            metadata["actions"] = [
                {
                    "type": "open_page",
                    "url": url,
                    "action_id": view.open_history_action_id,
                    "command_order": view.open_history_command_order,
                }
            ]
    if not readonly and consultation and view.clinical_event_name:
        obj = checked_clinical_object(raw, expected_event=view.clinical_event_name)
        if obj:
            metadata["clinical_events"] = [obj]
    return sanitize_display_text(view.text), metadata


def project_settled(record, views, *, readonly, settings, include_scene_actions):
    """阻塞、定稿 SSE 和长期摘要共用相同的修订、顺序和制品引用逻辑。"""
    texts, tables, clinical = [], [], []
    reports, links, actions = {}, {}, {}
    metadata = {}
    for event in record.events:
        if event.type == "artifact_ready":
            reports[event.payload["artifact_ref"]] = event.model_dump(mode="json")["payload"]
        if include_scene_actions and not readonly and (command := scene_action(event)):
            actions[command["action_id"]] = command
    for event in select_settled_events(record):
        text, fields = project_event(record, event, views, readonly=readonly, settings=settings)
        if text.strip():
            texts.append(text)
        if view := views.get(event.event_id):
            links.update(view.report_links)
        if "input_timestamp" in fields:
            metadata.setdefault("input_timestamp", fields["input_timestamp"])
        if "table_markdown" in fields:
            tables.append(fields["table_markdown"])
        clinical.extend(fields.get("clinical_events", []))
        for action in fields.get("actions", []):
            actions[action["action_id"]] = action
    if actions:
        metadata["actions"] = sorted(actions.values(), key=lambda x: x["command_order"])
    if clinical:
        metadata["clinical_events"] = clinical
    if tables:
        metadata["table_markdown"] = "\n\n".join(tables)
    metadata["artifacts"] = [
        normalize_artifact_item(payload, links.get(ref), settings)
        for ref, payload in reports.items()
    ]
    return "\n\n".join(dict.fromkeys(texts)), metadata


def _safe_page_url(value: str | None) -> str | None:
    if not value or _URL_SECRET.search(unquote(value)) or strip_signed_report_urls(value) != value:
        return None
    if value.startswith("//") or re.search(r"[\[\]\\\s]", value):
        return None
    if not value.startswith("/"):
        try:
            parts = urlsplit(value)
            if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username:
                return None
        except ValueError:
            return None
    return value


def build_turn_display_summary(record, views, *, settings) -> TurnDisplaySummary:
    """仅长期保存展示信息与证据引用。签名图片即使仍然有效也不直接落入历史。"""
    text, fields = project_settled(
        record, views, readonly=True, settings=settings, include_scene_actions=False
    )
    artifacts = []
    for item in fields["artifacts"][:10]:
        ref, eid = item["artifact_ref"], item["evidence_id"]
        if strip_signed_report_urls(ref) != ref or strip_signed_report_urls(eid) != eid:
            continue
        expiry = item.get("expires_at")
        if expiry and strip_signed_report_urls(expiry) != expiry:
            continue
        artifacts.append(
            TurnArtifactRef(
                artifact_ref=ref,
                evidence_id=eid,
                expires_at=expiry,
                page_url=_safe_page_url(item.get("page_url")),
            )
        )
    table = fields.get("table_markdown")
    if table:
        table = model_text(strip_signed_report_urls(table))
        if len(table) > 12000:
            suffix = "\n\n（表格内容有所省略）"
            table = table[: 12000 - len(suffix)] + suffix
    stamp = fields.get("input_timestamp", "")
    return TurnDisplaySummary(
        text=model_text(text)[:2000],
        input_timestamp=stamp if re.fullmatch(r"\d{1,20}(?:\.\d{1,9})?", stamp) else None,
        table_markdown=table,
        artifacts=artifacts,
    )


async def _restore_report(ref, repository, scope_hash, settings) -> dict | None:
    # These helpers load the repository types. Delay the imports to avoid a repository cycle.
    from meta_agent.domains.facts import aware_date
    from meta_agent.domains.hospital import hospital_report_urls

    expiry = aware_date(ref.expires_at)
    if expiry is None or expiry <= utcnow():
        return None
    try:
        evidence = await repository.evidence(scope_hash, ref.evidence_id)
    except Exception:
        # 可选制品依赖短期证据。依赖故障不能抹掉已授权、已提交的 MySQL 文字历史。
        logger.warning("history report evidence unavailable")
        return None
    if not evidence:
        return None
    body = evidence.payload
    data = body.get("data")
    if not isinstance(data, dict):
        return None
    if evidence.tool_name == "query_hospital_operations":
        url = hospital_report_urls(body)
        data = data.get("report")
    elif evidence.tool_name in PATIENT_ENDPOINTS and evidence.tool_name.startswith("generate_"):
        url = data.get("image_url")
    else:
        return None
    if (
        not isinstance(url, str)
        or not url.startswith(("https://", "http://"))
        or re.search(r"[\[\]\s]", url)
        or not isinstance(data, dict)
        or data.get("artifact_ref") != ref.artifact_ref
    ):
        return None
    payload = {
        "artifact_ref": ref.artifact_ref,
        "evidence_id": ref.evidence_id,
        "expires_at": ref.expires_at,
        "url": url,
    }
    return normalize_artifact_item(
        payload, ReportLinks(page_url=_safe_page_url(ref.page_url)), settings
    )


async def project_history_row(row, turn, *, repository, scope, binding, settings, structured):
    """只投影已通过会话授权的当页数据，历史操作不能再次派发。"""
    display = turn.display
    if not display:
        text = sanitize_history_text(
            turn.assistant, is_consultation=binding.agent_kind == "consultation_room"
        )
        return {**row, "answer": text}
    text = sanitize_display_text(display.text)
    artifacts = []
    if scope.scope_hash == binding.authorization_scope:
        for ref in display.artifacts:
            item = await _restore_report(ref, repository, scope.scope_hash, settings)
            if item:
                artifacts.append(item)
    metadata = {}
    if display.input_timestamp:
        metadata["input_timestamp"] = display.input_timestamp
    if display.table_markdown:
        metadata["table_markdown"] = display.table_markdown
    if artifacts:
        metadata["artifacts"] = artifacts
    if structured:
        return {**row, "answer": text, **({"metadata": metadata} if metadata else {})}
    prefix = f"[timestamp={display.input_timestamp}]" if display.input_timestamp else ""
    for item in artifacts:
        prefix += "[Cweb]" + item.get("display_url", item["url"])
        if item.get("page_url"):
            prefix += "[web]" + item["page_url"]
    return {**row, "answer": prefix + "[Answer:]" + model_text(display.table_markdown or text)}


def clinical_text(text: str, branch: str) -> str:
    """仅展示临床流程允许阅读的字段，不重新交付处方、填充或跳转指令。"""
    if not text.lstrip().startswith("{"):
        return text
    obj = _json_object(text)
    if not obj:
        return _CLINICAL_FALLBACK
    if "event" in obj:
        value = obj.get("display_text")
        return value if isinstance(value, str) and value.strip() else _CLINICAL_FALLBACK
    if branch == "ai_medical_order":
        labels = {"ChiefComplaint": "主诉", "Diagnosis": "诊断", "Management": "处理建议"}
        return (
            "\n".join(
                f"{label}  {obj[key]}"
                for key, label in labels.items()
                if isinstance(obj.get(key), str) and obj[key].strip()
            )
            or _CLINICAL_FALLBACK
        )
    if branch == "ai_prescription":
        summary = obj.get("summary")
        return summary if isinstance(summary, str) and summary.strip() else _CLINICAL_FALLBACK
    if branch == "ai_summary":
        return (
            "\n".join(
                dict.fromkeys(
                    obj[k].strip() for k in ("part", "all") if isinstance(obj.get(k), str)
                )
            )
            or _CLINICAL_FALLBACK
        )
    return _CLINICAL_FALLBACK


def display_summary(raw, branch, report_refs=()):
    """提取允许直接展示的安全文本、时间戳、表格及报告引用（M1 历史/归档共用）。"""
    stamp = _TIMESTAMP.match(raw)
    text = sanitize_history_text(raw, is_consultation=branch != "default")
    fields = {"text": text[:2000]}
    if stamp:
        fields["input_timestamp"] = stamp[1]
    if re.search(r"(?m)^\s*\|?\s*:?-{3,}:?\s*\|", text):
        fields["table_markdown"] = text[:12000]
    if report_refs:
        fields["report_artifacts"] = list(report_refs)[:10]
    return fields
