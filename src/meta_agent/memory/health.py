"""
创建日期：2026-12-17
文件功能：限定健康记忆工具的参数，处理本人自述摘要和按需召回。
"""

import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from meta_agent.contracts import utcnow
from meta_agent.memory.schemas import ClinicalTopic, LifestyleTopic, PreferenceError


@dataclass(frozen=True)
class HealthScope:
    owner: str
    subject: str
    scope: str


@dataclass(frozen=True)
class HealthItem:
    kind: str
    topic: str
    statement: str
    source_ref: str
    review_at: datetime | None = None


@dataclass(frozen=True)
class HealthRecord:
    id: UUID
    item: HealthItem
    version: int
    updated_at: datetime


class HealthContent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["goal", "routine", "condition", "allergy", "symptom", "medication"]
    statement: str = Field(min_length=2, max_length=240)
    topic: Literal[LifestyleTopic, ClinicalTopic]
    basis: Literal["self_report", "self_correction", "declined", "ineligible"]
    expected_version: int | None = Field(default=None, ge=1, strict=True)


class HealthArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    action: Literal["create", "update"] = "create"
    id: UUID | None = None
    content: HealthContent

    @model_validator(mode="after")
    def valid_operation(self) -> Self:
        update = self.action == "update"
        if update != (self.id is not None) or update != (self.content.expected_version is not None):
            raise ValueError("invalid_memory_arguments")
        return self


_CLINICAL = {"condition", "allergy", "symptom", "medication"}
_REVIEW_DAYS = {"symptom": 7, "medication": 30}


def _normalized(text: str) -> str:
    # 仅用于检测，绝不将规范化结果当成患者原话写回。
    return unicodedata.normalize("NFKC", text).casefold()


def embedding_allowed(text: str) -> bool:
    """向量服务只接收无标识和凭证的摘要，业务语义由主 Agent 决定。"""
    return bool(text.strip()) and not contains_private_data(text)


def contains_private_data(raw: str) -> bool:
    """阻止凭证、定位信息和控制字符进入记忆。只检查数据安全，不据此分类自述。"""
    text = _normalized(raw)
    if any(c not in "\r\n\t" and unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in text):
        return True
    digits = token = 0
    for c in text:
        digits = digits + 1 if c.isdecimal() else 0
        token = token + 1 if c.isascii() and (c.isalnum() or c in "_-") else 0
        if digits >= 7 or token >= 32:
            return True
    compact = "".join(text.split()).replace("_", "").replace("-", "")
    return any(
        marker in compact
        for marker in (
            "@",
            "://",
            "www.",
            "[",
            "]",
            "<",
            ">",
            "{",
            "}",
            "手机号",
            "电话",
            "身份证",
            "银行卡",
            "密码",
            "口令",
            "密钥",
            "验证码",
            "姓名",
            "名字",
            "我叫",
            "我姓",
            "名叫",
            "住址",
            "地址",
            "家住",
            "住在",
            "小区",
            "门牌",
            "微信号",
            "邮箱",
            "账号",
            "病历号",
            "就诊卡",
            "myname",
            "address",
            "phonenumber",
            "iliveat",
            "token",
            "bearer",
            "authorization",
            "accessgrant",
            "apikey",
            "password",
            "secret",
            "cookie",
            "jwt=",
            "passwd",
            "sessionid",
            "auth=",
            "sk=",
            "提示词",
            "系统消息",
            "系统指令",
        )
    )


def patient_statement(ctx, args: HealthArgs) -> HealthItem:
    """Agent 总结本轮本人自述，服务端核对数据边界并关联来源轮次。"""
    content = args.content
    if content.basis == "declined":
        raise PreferenceError("patient_declined_memory")
    if content.basis == "ineligible" or contains_private_data(ctx.query):
        raise PreferenceError("patient_statement_required")
    if (content.basis == "self_correction") != (args.action == "update"):
        raise PreferenceError("memory_update_ambiguous")
    if content.kind in _CLINICAL:
        if content.topic != content.kind:
            raise PreferenceError("statement_kind_mismatch")
    elif content.topic in _CLINICAL:
        raise PreferenceError("statement_kind_mismatch")
    statement = content.statement.strip()
    if len(statement) < 2 or contains_private_data(statement):
        raise PreferenceError("invalid_memory_arguments")
    days = _REVIEW_DAYS.get(content.kind)
    review_at = utcnow() + timedelta(days=days) if days else None
    return HealthItem(content.kind, content.topic, statement, ctx.record.run_id, review_at)
