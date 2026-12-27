# 创建日期：2026-12-14
# 文件功能：在入队前清洗敏感内容并生成不可变副本。
"""Freeze only allowed values, before any queue, digest, log or persistence boundary."""

import json
import re
from datetime import date
from enum import Enum
from uuid import UUID

from pydantic import BaseModel

MASK = "[restricted]"
# Do not conflate token counts / token budgets with credentials.
_PRIVATE = re.compile(
    r"(?i)(?:password|passwd|authorization|cookie|apikey|secret|signature|"
    r"bearer|credential|privatekey|signedurl|loginname|phone|commandcode|^command$|"
    r"accessgrant|systemcontext|displaynameprivate|identitycontext|resourcecontext|"
    r"patientidentity|reasoningcontent|chainofthought|"
    r"memoryreport|memoryblock|reportpages|rawheaders|accesstoken|refreshtoken|"
    r"webyuntoken|maxkbauth|authtoken|sessiontoken|(?:id|api|auth|user|session|jwt|security|access|refresh|context)token$|"
    r"^token$|^headers$|^reasoning$|^thinking$|^sig$|^legacyweb$)"
)
_URL = re.compile(r"""https?://[^\s<>"'\\]+""", re.I)
_AUTH = re.compile(r"(?i)\b(?:bearer|basic)\s+[\w+./=~-]+")
_SECRET = re.compile(
    r"""(?i)(?<![a-z_])(?:password|passwd|api[_-]?key|authorization|cookie|secret|"""
    r"""(?:[a-z_]{1,32}_)?token|webyuntoken|maxkbauth|access[_-]?grant|signature|"""
    r"""(?:[a-z_]{1,24})?phone[s]?|login[_-]?name)"""
    r"""[\s"']*[:=][\s"']*[^"',\s&}\]]+"""
)
_TOKEN = re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]+")
_THINK = re.compile(r"(?is)<(?:think|reasoning)>.*?(?:</(?:think|reasoning)>|$)")
_COMMAND = re.compile(
    r"(?i)\[(?:Telepor|ScenePoint|ClickPoint|GamePoint|DoctorRecommend):\][^\s\[]+"
    r"|\[(?:Cweb|web)\][^\s\[]+"
)
_MEMORY = re.compile(r"(?i)(?:manage|save|remember|update|write|record).*(?:memory|preference)")


def _safe_url(m):
    url = m.group()
    if "@" in url or "?" in url or "#" in url:
        return "[url]"
    return url


class Scrubber:
    def __init__(self):
        self.secrets = set()
        self.private_numbers = set()
        self.omitted = []

    def protect(self, *values):
        for value in values:
            if isinstance(value, str) and value:
                self.secrets.add(value)
            elif isinstance(value, (float, int)) and not isinstance(value, bool):
                self.private_numbers.add(str(value))
            elif isinstance(value, dict):
                self.protect(*value.values())
            elif isinstance(value, (list, tuple, set)):
                self.protect(*value)

    def _omit(self, path):
        if len(self.omitted) < 32:
            self.omitted.append(path)
        return MASK

    def clean(self, obj, path="", depth=0, *, memory_read=False):
        if depth > 32:
            return self._omit(path)
        if isinstance(obj, BaseModel):
            obj = obj.model_dump(mode="json")
        if isinstance(obj, dict):
            result = {}
            is_memory = bool(_MEMORY.search(str(obj.get("name", ""))[:128]))
            # 只处理记忆读取的调用和回执，不掩盖其他业务查询或工具定义。
            memory_read = memory_read or "read_patient_memory" in (
                obj.get("name"),
                obj.get("tool_name"),
                obj.get("tool"),
            )
            for k, v in obj.items():
                key = str(k)
                normalized = re.sub(r"[^a-z0-9]", "", key.lower())
                child = f"{path}/{key}"
                private_read = (
                    memory_read
                    and v is not None
                    and normalized in {"query", "cursor", "nextcursor"}
                )
                private_write = is_memory and normalized in {
                    "args",
                    "arguments",
                    "content",
                    "input",
                    "proposedargs",
                    "validatedargs",
                }
                if private_read or private_write or _PRIVATE.search(normalized):
                    result[key] = self._omit(child)
                else:
                    result[key] = self.clean(
                        v, child, depth + 1, memory_read=memory_read and normalized != "schema"
                    )
            return result
        if isinstance(obj, (list, tuple, set, frozenset)):
            return [
                self.clean(v, f"{path}/{i}", depth + 1, memory_read=memory_read)
                for i, v in enumerate(obj)
            ]
        if isinstance(obj, str):
            raw_read_args = memory_read and path.rsplit("/", 1)[-1] in {"args", "arguments"}
            stripped = obj.lstrip()
            if stripped.startswith(("{", "[")):
                try:
                    parsed = json.loads(obj)
                except (ValueError, RecursionError):
                    pass
                else:
                    start = len(self.omitted)
                    clean = self.clean(parsed, path, depth + 1, memory_read=memory_read)
                    if raw_read_args or len(self.omitted) > start or clean != parsed:
                        return json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
            if raw_read_args:
                # 无法解析的供应商原始参数也可能带有查询原文或分页游标。
                return self._omit(path)
            value = obj
            content = any(
                k in path.split("/")
                for k in (
                    "text",
                    "answer",
                    "content",
                    "public_content",
                    "history_text",
                    "system_prompt",
                    "message",
                    "display_text",
                    "table_markdown",
                    "statement",
                    "query",
                )
            )
            for item in self.secrets:
                if item == value or ((len(item) > 3 or content) and item in value):
                    value = value.replace(item, MASK)
            if content:
                for number in self.private_numbers:
                    value = re.sub(r"(?<![0-9.])" + re.escape(number) + r"(?![0-9.])", MASK, value)
            if not any(c in value for c in ("<", ":", "=", " ", ".", "[", "\\", "/")):
                if value != obj:
                    self._omit(path)
                return value
            value = _THINK.sub(MASK, value)
            value = _COMMAND.sub(MASK, value)
            value = _URL.sub(_safe_url, value)
            value = _AUTH.sub(MASK, value)
            value = _SECRET.sub(MASK, value)
            value = _TOKEN.sub(MASK, value)
            if value != obj:
                self._omit(path)
            return value
        if isinstance(obj, (date, UUID)):
            return str(obj)
        if isinstance(obj, Enum):
            return self.clean(obj.value, path, depth + 1)
        if obj is None or isinstance(obj, (int, float, bool)):
            return obj
        # Never call repr/str on unknown SDK objects, exceptions, credentials, or bytes.
        return self._omit(path)
