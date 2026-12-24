"""
创建日期：2026-12-17
文件功能：清洗 M1 只读历史，隔离运行凭据、临床载荷和可执行指令。
"""

import json
import re
from datetime import datetime
from urllib.parse import unquote, urlsplit

from meta_agent.adapters.text import model_text
from meta_agent.contracts import OutboundEvent, ReportLinks, RunRecord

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
_CLINICAL_FALLBACK = "本轮问诊结果暂时无法展示。"


def strip_signed_report_urls(text: str) -> str:
    """在投影展示文本前，去除签名链接及凭据。"""

    def redact_link(match):
        if _URL_SECRET.search(unquote(match[0])):
            return match[1] or ""
        return match[0]

    text = _LINK.sub(redact_link, text)
    return _BEARER.sub("（已脱敏）", _SECRET.sub("（已脱敏）", text))


def sanitize_public_inputs(inputs: dict) -> dict:
    # 沿用路由的字段白名单；延迟导入以免仓储初始化循环依赖。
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
    """模型与运行的可见文字不能被解释为场景指令、图片或临床对象。"""
    text = _IMAGE.sub(r"\1", strip_signed_report_urls(text))
    if "{" in text and ('"event"' in text or text.lstrip().startswith("{")):
        obj = _json_object(text)
        if (obj and "event" in obj and ("display_text" in obj or "payload" in obj)) or (
            obj is None and _CLINICAL_KEYS.search(text)
        ):
            return _CLINICAL_FALLBACK
    return _PREFIX.sub(r"\1［\2］", text)


def extract_display_text(raw: str, *, is_consultation: bool = False) -> str:
    """历史消息仅能提供展示文字。即使是合法 JSON 也不能恢复为可执行事件。"""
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
    """只读回看，不保留任何原始可执行控制标记。"""
    return model_text(extract_display_text(text, is_consultation=is_consultation)).replace(
        "\x00", ""
    )


def without_shared_reports(text: str) -> str:
    """旧记录可能把共享图片直接放在正文中。弱身份的文字回看不得返回图片地址。"""
    if "/ai/shared-reports/" not in text:
        return text
    return _LINK.sub(
        lambda m: "" if "/ai/shared-reports/" in m[0] else m[0],
        sanitize_history_text(text),
    )


def shared_report_answer(text: str, display: dict, settings) -> str:
    """只从本轮制品元数据恢复图片，正文和用户输入不能自行生成图片指令。"""
    from meta_agent.domains.rehab import is_shared_report_url, long_lived_report_url
    from meta_agent.tools.ai_webapi import normalize_artifact_url

    links = display.get("shared_reports")
    if not isinstance(links, dict):
        return text
    images = []
    for ref, url in links.items():
        if is_shared_report_url(url, ref, settings=settings):
            public_url = normalize_artifact_url(settings, long_lived_report_url(url, ref))
            images.append("[Cweb]" + public_url)
    if not images:
        return text
    # chatPage 以左方括号为图片 URL 的终止符。正文紧邻图片时也要保留分隔。
    return "".join(images) + "[Answer:]" + text.removeprefix("[Answer:]")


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
    """提取允许直接展示的安全文本、时间戳、表格及报告引用。"""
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
    from meta_agent.tools.ai_webapi import normalize_artifact_url

    item = dict(payload)
    if isinstance(item.get("expires_at"), datetime):
        item["expires_at"] = item["expires_at"].isoformat()
    display_url = (links and links.display_url) or normalize_artifact_url(settings, item["url"])
    if display_url and display_url != item["url"]:
        item["display_url"] = display_url
    if links and (page_url := _safe_page_url(links.page_url)):
        item["page_url"] = page_url
    return item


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
