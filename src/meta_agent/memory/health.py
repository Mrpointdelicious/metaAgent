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


_SAVE = (
    r"(?:(?:请|请帮我|帮我)?(?:记住|记下|记一下|长期保存|保存到健康记忆|记录下来)(?:吧)?|"
    r"(?:please )?remember)"
)
_SAVE_ENVELOPE = re.compile(rf"^{_SAVE}[：:，, ]*|(?:[，, ]+|(?=请|帮我)){_SAVE}$", re.I)
_QUESTION_OR_REQUEST = re.compile(
    r"\?|是否|会不会|是不是|有没有|能不能|能否|该不该|怎么|如何|什么|哪些|"
    r"请|帮我|建议|告诉|提醒|"
    r"记住|保存|记录下来|推荐|想问|了解|担心|怀疑|不确定|似乎|可能|好像|"
    r"也许|大概|疑似|有关|关于|查询|查一下|查查|搜索|知道|研究|听说|[吗呢吧]$|"
    r"介绍|解释|科普|文献|文章|查看|学习|你要|你必须|你应该|从现在开始|"
    r"\b(?:might|maybe|wonder|please|remember|should|could)\b"
)
_GOAL = re.compile(r"目标|计划|打算|希望|我想|\b(?:my goal|i plan|i want|i hope)\b")
_REGULAR = re.compile(
    r"通常|习惯|每[天日周年月晚早]|每个|每隔|长期|平时|平常|日常|一般都|经常|常常|"
    r"一直|总是|常年|坚持|定期|"
    r"\b(?:usually|regularly|every|daily|weekly|always)\b"
)
_ONE_OFF = re.compile(r"今天|今晚|明天|这次|本次|一次性|\b(?:today|tonight|tomorrow)\b")
_FILLER = re.compile(r"^[嗯呃啊哦][嗯呃啊哦，, ]*(?=我|本人|请|帮我)")
_AMOUNT = (
    r"(?:\d+(?:\.\d+)?|[一二两三四五六七八九十百千半]+)\s*(?:分钟|小时|钟头|公里|千米|步|次|杯)"
)
_APPROXIMATE = re.compile(rf"大概(?=\s*{_AMOUNT})")
_SOFT_ENDING = re.compile(rf"(?P<amount>{_AMOUNT}(?:左右)?)吧$")
_UPDATE_PREFIX = re.compile(r"^\s*(?:请)?(?:更正|纠正|更新)(?:一下)?[：:,，。！! ]+")
_CORRECTION = re.compile(
    r"说错|记错|写错|搞错|说反|更正|纠正|有误|不准确|不属实|不是真的|"
    r"(?:^|[。!;\n])\s*(?:不对|其实|实际上)|(?:上一句|前一句|刚才|前面).{0,12}(?:错|不算|作废)"
)

# 只剥离主语和常见时间、频率、否定修饰语来识别谓词；原话连同这些限定完整保留。
_SUBJECT = re.compile(
    r"^(?:我|本人)的?(?:小时候|从小|从来|去年|今年|过去|之前|以前|曾经?|近期|最近|"
    r"[上这本][周月]|上个月|这几天|今天|昨天|现在|目前|每[天日晚早]|早上|晚上|平时|一直|经常|"
    r"总是|容易|偶尔|有时|通常|长期|定期|按时|早晚|已经|已|正在|开始|都|并|从未|没|不再|不|"
    r"在?\d{4}-\d\d-\d\d|\s)*+"
)
_PREDICATES = {
    "condition": r"有|患|得了|得过|查出|被?(?:医生)?(?:诊断|确诊|告知)|病史|是.+患者",
    "allergy": r"对|有|过敏|被告知对|[^,]{1,12}过敏(?:史|反应)?$",
    "symptom": (
        r"有|觉得|感觉|出现|伴有|症状|发[热烧]|咳嗽|恶心|失眠|睡不着|乏力|气短|舒服|"
        r"[左右上下前后双]*(?:头|眼|耳|喉|嗓|手|脚|腿|膝|肩|颈|腰|背|胸|心|腹|胃|肚|关节|全身)"
    ),
    "medication": r"在?(?:服|吃|用|打|注射|使用)|停[药用服止]|口服|药物是",
}


def _medical_claim(text: str, kind: str) -> bool:
    if text.startswith(("i ", "i'", "my ")):
        return bool(
            re.match(
                r"^(?:i(?:'m| (?:am|have|had|take|was|feel))|my (?:allergies|medication))\b",
                text,
            )
        )
    predicate = _SUBJECT.sub("", text, count=1)
    if predicate in {"过敏史", "病史", "用药", "用药记录", "症状", "诊断"}:
        return False
    return bool(re.match(_PREDICATES[kind], predicate))


def _routine_key(text: str) -> str:
    # 仅容许等义口语差异。不能丢掉时间、数值、约数或否定限定。
    text = _normalized(_FILLER.sub("", text.strip())).rstrip("。!;.")
    text = _SOFT_ENDING.sub(r"\g<amount>", text)
    return re.sub(r"[, ]", "", text.replace("散散步", "散步"))


def _sentences(query: str):
    # 不在逗号、数字小数点或否定词处拆分。最终以患者本轮原文为准。
    for raw in re.split(r"(?<=[。！!；;])|(?<=\.)(?=\s|$)|[\r\n]", query):
        sentence = raw.strip()
        body = sentence.rstrip("。！!；;.")
        text = _SAVE_ENVELOPE.sub("", _FILLER.sub("", body)).strip()
        yield text, text + sentence[len(body) :]


def _source_sentence(query: str, statement: str, kind: str) -> str | None:
    for text, source in _sentences(query):
        if (
            kind == "routine"
            and len(source) <= 240
            and _routine_key(statement) == _routine_key(text)
        ):
            return source
        if statement in (text, source):
            return statement
    return None


def has_routine_statement(ctx) -> bool:
    """只为通过同一套来源校验的日常习惯提供工具提示，不写入或回显患者原文。"""
    if len(ctx.query) > 600:
        return False
    for _, source in _sentences(ctx.query):
        if not 2 <= len(source) <= 240 or not _REGULAR.search(_normalized(source)):
            continue
        try:
            patient_statement(ctx, HealthArgs(content={"kind": "routine", "statement": source}))
        except PreferenceError:
            continue
        return True
    return False


def patient_statement(ctx, args: HealthArgs) -> HealthItem:
    """以本轮完整原句为唯一来源，不用模型归纳、历史消息或工具返回补齐自述。"""
    raw = ctx.query
    # 仅更正已展示的条目时允许独立的更正前缀。不从前后矛盾的两句话中猜测。
    if args.action == "update":
        raw = _UPDATE_PREFIX.sub("", raw, count=1)
    query = _normalized(raw)
    if _DECLINED.search(query):
        raise PreferenceError("patient_declined_memory")
    kind = args.content.kind
    statement = _source_sentence(raw, args.content.statement, kind)
    if not statement:
        raise PreferenceError("patient_statement_required")
    text = _normalized(statement).rstrip("。!;.")
    # “大概30分钟左右吧”修饰时长，不等于“大概有某种疾病”。
    if kind == "routine":
        text = _APPROXIMATE.sub("", _SOFT_ENDING.sub(r"\g<amount>", text))
    if (
        _excluded(query)
        or _CORRECTION.search(query)
        or not re.match(r"^(?:我(?!们)|本人|i\b|my\b)", text)
        or _QUESTION_OR_REQUEST.search(text)
    ):
        raise PreferenceError("patient_statement_required")
    topics = topics_for(text)
    goal = bool(_GOAL.search(text))
    if kind in _CLINICAL:
        if kind not in topics or goal or not _medical_claim(text, kind):
            raise PreferenceError("statement_kind_mismatch")
        # 非时效性类别不能绕过症状和用药的复核期，药物过敏不代表正在服药。
        if "symptom" in topics and kind != "symptom":
            raise PreferenceError("statement_kind_mismatch")
        if "medication" in topics and "allergy" in topics and kind == "medication":
            raise PreferenceError("statement_kind_mismatch")
        if kind == "condition" and "medication" in topics:
            raise PreferenceError("statement_kind_mismatch")
        topic = kind
    else:
        if _CLINICAL.intersection(topics):
            raise PreferenceError("statement_kind_mismatch")
        sustained = goal if kind == "goal" else not goal and _REGULAR.search(text)
        if not topics or _ONE_OFF.search(text) or not sustained:
            raise PreferenceError("sustained_statement_required")
        topic = topics[0]
    days = _REVIEW_DAYS.get(kind)
    review_at = utcnow() + timedelta(days=days) if days else None
    return HealthItem(kind, topic, statement, ctx.record.run_id, review_at)
