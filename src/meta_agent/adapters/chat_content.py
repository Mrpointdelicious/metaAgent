"""
创建日期：2026-12-17
文件功能：清洗 M1 只读历史，隔离运行凭据、临床载荷和可执行指令。
"""

import json
import re
from urllib.parse import unquote

from meta_agent.adapters.text import model_text

_TIMESTAMP = re.compile(r"^\[timestamp=(\d{1,20}(?:\.\d{1,9})?)\]")
_IMAGE = re.compile(r"!\[([^\]\r\n]*)\]\([^\r\n)]*\)?")
_PREFIX = re.compile(
    r"^(\s*)\[(Answer:|Telepor:|ScenePoint:|ClickPoint:|GamePoint:|DoctorRecommend:|"
    r"[Cc]web|web|timestamp=[^\]\r\n]*|answer|mode|image)\]"
)
_LEGACY_COMMAND = re.compile(
    r"^(?:\[(?:[Cc]web|web)\][^\[\s]*|\[(?:Telepor|ScenePoint|ClickPoint|GamePoint):\]\d+)"
)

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
