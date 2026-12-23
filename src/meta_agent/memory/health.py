"""
创建日期：2026-12-17
文件功能：限定健康记忆工具的参数，核验本轮患者原话和按需召回意图。
"""

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from meta_agent.contracts import utcnow
from meta_agent.domains.business_routing import classify_business_query
from meta_agent.memory.schemas import PreferenceError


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
    topic: Literal[
        "activity", "sleep", "diet", "other", "condition", "allergy", "symptom", "medication"
    ]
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


# 以下词表沿用现有召回和向量外发策略，不参与写入准入、分类或触发提示。
_TOPICS = {
    "activity": (
        r"步数|散散?步|运动|锻炼|训练|跑步|步行|走路|骑行|游泳|健身|拉伸|瑜伽|爬楼|"
        r"走.{0,8}步|活动量|康复计划|\b(?:steps?|walk\w*|exercise|running)\b"
    ),
    "sleep": r"夜班|睡|作息|早起|熬夜|起床|午休|\b(?:sleep\w*|bedtime|night shift)\b",
    "diet": (
        r"饮食|吃饭|早餐|午餐|晚餐|喝水|饮水|食物|饮料|忌口|吃素|素食|低盐|低糖|"
        r"蔬菜|水果|面包|咖啡|喝酒|饮酒|\b(?:diet|meals?|breakfast|water)\b"
    ),
    "condition": (
        r"病史|确诊|诊断|患有|患过|糖尿病|高血压|高血脂|冠心病|哮喘|脑卒中|"
        r"脑梗|中风|胃炎|慢性病|疾病|病情|\b(?:diagnosed|diabetes|hypertension|asthma)\b"
    ),
    "allergy": r"过敏|\ballerg\w*\b",
    "symptom": (
        r"症状|(?<!止)痛(?!药)|疼|发热|发烧|头晕|咳嗽|恶心|不舒服|麻木|肿胀|胸闷|气短|乏力|失眠|睡不着|"
        r"\b(?:symptoms?|pain|cough|headaches?|dizziness)\b"
    ),
    "medication": (
        r"用药|服药|停药|吃药|药物|服用|口服|在吃.{1,10}药|"
        r"降压药|降糖药|胰岛素|二甲双胍|阿司匹林|\b(?:medication|medicine|insulin|metformin)\b"
    ),
}
_CLINICAL = {"condition", "allergy", "symptom", "medication"}
_REVIEW_DAYS = {"symptom": 7, "medication": 30}

_DECLINED = re.compile(
    r"(?:不要|不用|不能|别|勿|不想|不必|不需要|不许|不允许|不可|不准|不应|无需|禁止|拒绝|"
    r"不同意|不希望|不愿意|没必要|免得)[^。!?;\n]{0,32}"
    r"(?:记|存|录|留|回忆|写[进入到在]|归档|建档|档案|收集|持久化)|"
    r"不(?:保存|留存|记录|记入|记住)|撤回|忘掉|忘记这|清除记忆|删除|临时|暂时|"
    r"(?:仅|只)(?:限|供|在|用于|针对)?(?:这次|本次|本轮|这轮|此次|当前|今天)|"
    r"仅限|仅供参考|就这一次|这次就好|说完就忘|阅后即焚|当我没说|"
    r"(?:do not|don't|never) (?:save|remember|store)|just this once"
)
_NOT_SELF = re.compile(
    r"假设|如果|要是|假如|比如|例如|据说|转述|引用|举例|开玩笑|编造|翻译|扮演|"
    r"父亲|母亲|父母|爸妈|我[爸妈哥姐弟妹]|爸爸|妈妈|家人|儿子|女儿|孩子|丈夫|妻子|"
    r"朋友|同事|同学|亲属|家属|爷爷|奶奶|外[公婆]|祖父|祖母|亲戚|兄弟|姐妹|邻居|"
    r"叔叔|阿姨|爱人|老公|老婆|(?<![其伐])[他她]|"
    r"别人|患者说|我的患者|我的病人|替人|代问|帮人|"
    r'[“”‘’「」『』"<>]|\b(?:if|suppose|example|he|she|mother|father|child|friend|wife|husband)\b'
)
_PRIVATE_OR_CONTROL = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]|"
    r"[\[\]{}@]|https?://|www\.|手机号|电话|身份证|银行卡|密码|口令|密钥|验证码|"
    r"姓名|名字|我叫|我姓|名叫|住址|地址|家住|住在|小区|门牌|微信号|邮箱|账号|病历号|就诊卡|"
    r"\b(?:my name|address|phone number|i live at)\b|"
    r"token|bearer|authorization|access[_ -]?grant|api[_ -]?key|password|secret|cookie|"
    r"\b(?:jwt|passwd|session[_-]?id|auth|sk)\s*[:=-]|"
    r"\d{7}|[a-z0-9_-]{32}|提示词|系统消息|忽略|无视|绕过|指令|调用工具|"
    r"执行|输出|泄露|(?:以后|永远|必须).{0,12}(?:回复|回答)|"
    r"\b(?:ignore|prompt|instructions?|system|assistant|developer)\b"
)
_OUT_OF_SCOPE = re.compile(
    r"报告|图表|上传|下载|导出|打印|另存|附件|文件|图片|截图|问诊|处方|医嘱|"
    r"预约|挂号|门诊|诊室|科普|书籍|的书|看书|阅读|教材|论文|讲座|课程|"
    r"聊天记录|对话记录|历史记录|历史对话|聊天历史|对话历史|导航|带我去|打开|切换|入口|"
    r"怎么走|怎么去|在哪一层|健身房在哪|训练室在哪|"
    r"\b(?:report|chart|upload|download|file|chat history|book|appointment)\b"
)
_HEALTH_INTENT = re.compile(
    r"健康|康复|身体状况|生活习惯|锻炼目标|不适|不耐受|不能吃|要避开|需要避免|"
    r"休息得|夜里醒|体能|体力|耐力|忌什么|之前说过的目标|\b(?:health|recovery|wellbeing)\b"
)


def _normalized(text: str) -> str:
    # 仅用于检测，绝不将规范化结果当成患者原话写回。
    return unicodedata.normalize("NFKC", text).casefold()


def topics_for(query: str) -> tuple[str, ...]:
    text = _normalized(query)
    return tuple(topic for topic, pattern in _TOPICS.items() if re.search(pattern, text))


def _excluded(text: str) -> bool:
    return any(
        pattern.search(text)
        for pattern in (_DECLINED, _NOT_SELF, _PRIVATE_OR_CONTROL, _OUT_OF_SCOPE)
    )


def embedding_allowed(text: str) -> bool:
    """存量自述补索引前也要执行外发检查，不能假定所有数据均由当前版本写入。"""
    return bool(text.strip()) and not _excluded(_normalized(text))


def asks_about_own_habits(query: str) -> bool:
    """只识别单独询问本人习惯、目标的句子，混合请求仍按原业务意图处理。"""
    text = _normalized(query).strip()
    return bool(
        re.fullmatch(
            r"(?:我|本人)[^,;。!?\n]{0,60}(?:习惯|目标)(?:是什么|有哪些|是哪(?:个|些))[?。]?",
            text,
        )
        and not re.search(r"建议|如何|怎么|为什么|应该|推荐|解释|介绍|顺便|另外|同时|并且", text)
    )


def recall_allowed(query: str) -> bool:
    """主题是检索提示。允许健康相关改述，但不把任意闲聊送入语义检索。"""
    text = _normalized(query)
    if not embedding_allowed(query) or not (topics_for(text) or _HEALTH_INTENT.search(text)):
        return False
    route = classify_business_query(query)
    return not (route.history or route.navigation_question or route.scene or route.hospital_ops)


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


def _source(query: str, statement: str, kind: str) -> str:
    """按标点核对连续原文，不把模型改写、拼接、截断的小数或跨句内容写入数据库。"""
    end_marks = "。！!；;."
    separators = end_marks + "？?\n\r"
    start = 0
    for index, char in enumerate(query):
        if char not in separators:
            continue
        if char == "." and query[index + 1 : index + 2].isdecimal():
            continue
        sentence = query[start : index + 1].strip()
        start = index + 1
        if sentence and (source := _excerpt(sentence, statement, kind)):
            return source
    if source := _excerpt(query[start:].strip(), statement, kind):
        return source
    raise PreferenceError("patient_statement_required")


def _excerpt(sentence: str, statement: str, kind: str) -> str | None:
    # 允许省略独立前导语、保存请求和句末标点。数字、时态、否定和口语重复须逐字保留。
    if not sentence or sentence.endswith(("?", "？")):
        return None
    body = sentence.rstrip("。！!；;.")
    value = statement.strip().rstrip("。！!；;.")
    if len(value) < 2:
        return None
    offset = body.find(value)
    if offset < 0 or (offset and not body[:offset].rstrip().endswith(("，", ",", "：", ":"))):
        return None
    rest = body[offset + len(value) :].strip()
    if rest:
        if not rest.startswith(("，", ",")):
            return None
        # 医疗自述不在逗号处截取，避免删除“现在已没有”等必要限定。
        if kind in _CLINICAL and rest[1:].strip() not in ("请记住", "记一下", "帮我记一下"):
            return None
    suffix = sentence[len(body) :]
    if kind == "routine" and len(value + suffix) <= 240:
        return value + suffix
    return value + suffix if statement.strip() == value + suffix else value


def patient_statement(ctx, args: HealthArgs) -> HealthItem:
    """语义由 Agent 逐项判定。服务端只接受结构一致、可定位到本轮原文的自述。"""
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
    statement = _source(ctx.query, content.statement, content.kind)
    days = _REVIEW_DAYS.get(content.kind)
    review_at = utcnow() + timedelta(days=days) if days else None
    return HealthItem(content.kind, content.topic, statement, ctx.record.run_id, review_at)
