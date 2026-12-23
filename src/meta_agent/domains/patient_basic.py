"""
创建日期：2026-12-07
文件功能：过滤并格式化现有 get_patient_profile 工具返回的患者基本信息。

本模块只处理工具返回的数据，不访问任何患者信息 API：
- from_profile_tool：解析 v2 get_patient_profile 的响应封套；
- PatientBasic.prompt_block：筛选核心字段后渲染患者端固定中文提示词块。
会话级取数与缓存由 application/patient_context.py 负责。
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal

from meta_agent.prompts.patient_basic import patient_basic_layout
from meta_agent.prompts.registry import DEFAULT_VERSION, PromptTemplate, load_template

SOURCE_PROJECT_PROFILE = "project_profile_v2"
PROMPT_VERSION = DEFAULT_VERSION
STATE_VERSION = 1

CORE_FIELDS = (
    "sex",
    "age",
    "height_cm",
    "weight_kg",
    "diagnosis",
    "medical_history",
    "allergy_history",
    "medication",
)
_FACT_KEYS = frozenset((*CORE_FIELDS, "family_history", "injury"))

MAX_FIELD_CHARS = 240
MAX_FACT_CHARS = 700

_NULL_TEXT = frozenset({"", "null", "none", "undefined", "nan", "-", "—", "无数据"})
_MALE = frozenset({"男", "男性", "m", "male", "man", "boy"})
_FEMALE = frozenset({"女", "女性", "f", "female", "woman", "girl"})
_COMPOUND_SURNAMES = frozenset(
    [
        "欧阳",
        "司马",
        "上官",
        "诸葛",
        "夏侯",
        "皇甫",
        "尉迟",
        "公孙",
        "慕容",
        "令狐",
        "司徒",
        "司空",
        "长孙",
        "宇文",
        "轩辕",
        "东方",
        "独孤",
        "南宫",
        "西门",
        "端木",
        "申屠",
        "司寇",
        "闻人",
        "赫连",
        "澹台",
        "仲孙",
        "太史",
        "完颜",
        "单于",
        "颛孙",
        "公羊",
        "公冶",
        "宗政",
        "濮阳",
        "淳于",
        "太叔",
        "公西",
        "鲜于",
        "拓跋",
        "百里",
    ]
)
_PRIVATE_TEXT = re.compile(
    r"1[3-9]\d{9}|\d{15}|身份证|手机号|联系电话|住址|姓名|密码|验证码|密钥|令牌|"
    r"authorization|bearer|token|accessgrant|apikey|password|secret|cookie|sk-[\w-]{8,}|"
    r"eyJ[A-Za-z0-9]{8,}|[\w.+-]+@[\w.-]+\.[a-z]{2,}",
    re.I,
)

_TEXT_FIELDS = (
    ("diagnosis", ("profile_diagnosis", "diagnosis", "disease_name", "disease")),
    (
        "medical_history",
        ("self_reported_medical_history", "medical_history", "past_history", "previous_history"),
    ),
    ("allergy_history", ("self_reported_allergy_history", "allergy_history", "allergies")),
    ("medication", ("medication", "current_medication", "medication_history")),
    ("family_history", ("self_reported_family_history", "family_history")),
)

# 身高体重共用一行。优先级按字段决定，文案或单位调整不影响裁剪。
_FACT_ROWS = (
    ("sex",),
    ("age",),
    ("height_cm", "weight_kg"),
    ("diagnosis",),
    ("medical_history",),
    ("allergy_history",),
    ("medication",),
    ("family_history",),
    ("injury",),
)
_OPTIONAL_FIELDS = frozenset(("height_cm", "weight_kg", "family_history", "injury"))


def _valid_time(value: Any) -> bool:
    # 仅接受数值秒。年月日可表示的范围也能排除 NaN、无穷大和误传的毫秒时间戳。
    return type(value) in (int, float) and 0 <= value <= 253402300799


@dataclass(frozen=True, slots=True)
class PatientBasic:
    """一次会话内可复用的患者核心基本信息快照。"""

    status: Literal["loaded", "unavailable", "skipped"] = "loaded"
    source: str = ""
    patient_ref: str = ""
    fetched_at: float = 0.0
    retry_at: float = 0.0
    evidence_id: str = ""
    facts: dict[str, str] = field(default_factory=dict)
    # 仅供本轮档案提示词使用，不放入工具事实或会话状态。
    salutation: str = field(default="", repr=False)

    @property
    def available(self) -> bool:
        return self.status == "loaded" and bool(self.facts)

    @property
    def missing(self) -> tuple[str, ...]:
        return tuple(key for key in CORE_FIELDS if not self.facts.get(key))

    def is_fresh(self, *, now: float, ttl_seconds: int) -> bool:
        return (
            self.status == "loaded"
            and _valid_time(self.fetched_at)
            and _valid_time(now)
            and _valid_time(ttl_seconds)
            and 0 < self.fetched_at <= now
            and now - self.fetched_at < ttl_seconds
        )

    def can_retry(self, *, now: float) -> bool:
        return not (
            self.status == "unavailable"
            and _valid_time(now)
            and _valid_time(self.fetched_at)
            and _valid_time(self.retry_at)
            and self.fetched_at <= now < self.retry_at
        )

    def to_state(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "status": self.status,
            "source": self.source,
            "patient_ref": self.patient_ref,
            "fetched_at": self.fetched_at,
            "retry_at": self.retry_at,
            "evidence_id": self.evidence_id,
            "facts": dict(self.facts),
        }

    @classmethod
    def from_state(cls, value: Any) -> PatientBasic | None:
        if not isinstance(value, dict) or type(value.get("version")) is not int:
            return None
        if value["version"] != STATE_VERSION:
            return None
        status = value.get("status")
        if status not in ("loaded", "unavailable", "skipped"):
            return None
        source = value.get("source")
        if source not in (SOURCE_PROJECT_PROFILE, ""):
            return None
        fetched_at = value.get("fetched_at", 0)
        retry_at = value.get("retry_at", 0)
        if not _valid_time(fetched_at) or not _valid_time(retry_at):
            return None
        raw_facts = value.get("facts")
        facts: dict[str, str] = {}
        if isinstance(raw_facts, dict):
            for key, item in raw_facts.items():
                if key in _FACT_KEYS:
                    text = _clean_text(item)
                    if text:
                        facts[key] = text
        return cls(
            status=status,
            source=source,
            patient_ref=_text_id(value.get("patient_ref")),
            fetched_at=fetched_at,
            retry_at=retry_at,
            evidence_id=_text_id(value.get("evidence_id")),
            facts=facts,
        )

    def prompt_block(
        self, *, max_fact_chars: int = MAX_FACT_CHARS, template: PromptTemplate | None = None
    ) -> str:
        """先校验并筛选档案行，再把原文一次性填入本轮选定的静态模板。"""
        if self.status == "skipped":
            return ""
        layout = patient_basic_layout((template or load_template("patient_basic")).text)
        if self.status == "unavailable":
            return layout.unavailable
        lines = []
        optional = set()
        for keys in _FACT_ROWS:
            parts = []
            for key in keys:
                value = _clean_text(self.facts.get(key))
                if value:
                    parts.append(layout.fields[key].replace("{" + key + "}", value))
            if parts:
                if keys[0] in _OPTIONAL_FIELDS:
                    optional.add(len(lines))
                lines.append("- " + "；".join(parts))
        if self.salutation:
            optional.add(len(lines))
            lines.append(
                "- " + layout.fields["salutation"].replace("{salutation}", self.salutation)
            )
        facts = _fit_fact_lines(lines, max_fact_chars, optional=optional)
        if not facts:
            return layout.empty
        return layout.loaded.replace("{facts}", "\n".join(facts))


def from_profile_tool(
    body: Any,
    *,
    today: date | None = None,
) -> PatientBasic:
    """解析现有 get_patient_profile 工具的响应封套或直接 data 体。"""
    source = SOURCE_PROJECT_PROFILE
    if not isinstance(body, dict):
        return PatientBasic(status="unavailable", source=source)
    status = body.get("status", "")
    if not isinstance(status, str):
        return PatientBasic(status="unavailable", source=source)
    status = status.strip().casefold()
    data = body.get("data")
    if not isinstance(data, dict):
        data = body if isinstance(body.get("profile"), dict) else {}
    profile = data.get("profile")
    if not isinstance(profile, dict):
        brief = data.get("profile_brief")
        if isinstance(brief, dict) and isinstance(brief.get("facts"), dict):
            profile = brief["facts"]
        else:
            profile = {}
    patient_ref = _text_id(data.get("patient_ref") or body.get("patient_ref"))
    evidence_id = _text_id(body.get("evidence_id") or data.get("evidence_id"))
    if status not in {"", "success", "succeeded", "partial", "available"} or not data:
        return PatientBasic(
            status="unavailable",
            source=source,
            patient_ref=patient_ref,
            evidence_id=evidence_id,
        )
    facts = _facts_from_mapping(profile, today=today)
    return PatientBasic(
        status="loaded",
        source=source,
        patient_ref=patient_ref,
        evidence_id=evidence_id,
        facts=facts,
        salutation=_profile_salutation(profile, facts.get("sex", "")),
    )


def _profile_salutation(profile: Mapping[str, Any], sex: str) -> str:
    """仅取档案明确提供的姓氏、中文姓名或拉丁字母缩写，不使用登录名或昵称。"""
    if not sex:
        return ""
    for key in ("sex", "gender", "patient_sex"):
        other = _normalize_sex(_lookup(profile, key))
        if other and other != sex:
            return ""
    surname = _lookup(profile, "surname", "family_name")
    name = _lookup(profile, "name", "patient_name", "real_name", "full_name")
    value = surname or name
    if not isinstance(value, str):
        return ""
    value = value.strip()
    suffix = "先生" if sex == "男" else "女士"
    if value.isascii() and value.isalpha():
        # 仅接受姓名栏的短缩写。登录名、昵称、数字和占位值均不可作为姓氏。
        if value.casefold() in {"na", "null", "none", "test", "user", "xx", "xxx"}:
            return ""
        if surname:
            if len(value) != 1 or (
                name and not str(name).strip().casefold().startswith(value.casefold())
            ):
                return ""
        elif not 2 <= len(value) <= 3:
            return ""
        return value[0].upper() + suffix
    if not 1 <= len(value) <= 4 or not all(
        unicodedata.name(c, "").startswith("CJK UNIFIED IDEOGRAPH-") for c in value
    ):
        return ""
    if value.startswith(("未知", "匿名", "患者", "测试", "用户", "游客", "姓名", "保密", "无名氏")):
        return ""
    if surname:
        if len(value) > 2 or (isinstance(name, str) and not name.strip().startswith(value)):
            return ""
    else:
        size = 2 if value[:2] in _COMPOUND_SURNAMES else 1
        if len(value) <= size:
            return ""
        value = value[:size]
    return value + suffix


def _facts_from_mapping(
    mapping: Mapping[str, Any],
    *,
    today: date | None,
) -> dict[str, str]:
    facts: dict[str, str] = {}
    sex = _normalize_sex(_lookup(mapping, "sex", "gender", "patient_sex"))
    if sex:
        facts["sex"] = sex
    age = _normalize_age(
        _lookup(mapping, "age", "patient_age"),
        _lookup(mapping, "birth_date", "birthday", "date_of_birth"),
        today=today,
    )
    if age:
        facts["age"] = age
    height = _normalize_number(_lookup(mapping, "height_cm", "height"), minimum=30, maximum=250)
    if height:
        facts["height_cm"] = height
    weight = _normalize_number(_lookup(mapping, "weight_kg", "weight"), minimum=2, maximum=300)
    if weight:
        facts["weight_kg"] = weight
    for key, names in _TEXT_FIELDS:
        text = _clean_text(_lookup(mapping, *names))
        if text:
            facts[key] = text
    injury = _format_injury(_lookup(mapping, "injury_details", "injury"))
    if injury:
        facts["injury"] = injury
    return facts


def _normalize_sex(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip().casefold()
    if text in _MALE:
        return "男"
    if text in _FEMALE:
        return "女"
    return ""


def _normalize_age(age_value: Any, birth_value: Any, *, today: date | None = None) -> str:
    current = today or date.today()
    age = _to_int(age_value)
    if age is not None and 0 < age <= 120:
        return str(age)
    birth = _parse_date(birth_value, today=current)
    if birth is None:
        return ""
    derived = _age_from_birth(birth, current)
    return str(derived) if derived is not None else ""


def _to_int(value: Any) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"(\d{1,3})\s*岁?", value.strip())
    return int(match[1]) if match else None


def _parse_date(value: Any, *, today: date | None = None) -> date | None:
    parsed: date | None = None
    if isinstance(value, datetime):
        parsed = value.date()
    elif isinstance(value, date):
        parsed = value
    else:
        if type(value) is int and 19000101 <= value <= 99991231:
            value = str(value)
        if not isinstance(value, str):
            return None
        text = value.strip()
        if not text:
            return None
        if re.fullmatch(r"\d{8}", text):
            try:
                parsed = date(int(text[:4]), int(text[4:6]), int(text[6:8]))
            except ValueError:
                return None
        else:
            match = re.search(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})", text)
            if match:
                try:
                    parsed = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
                except ValueError:
                    return None
            else:
                try:
                    parsed = date.fromisoformat(text[:10])
                except ValueError:
                    return None
    if parsed is None:
        return None
    upper = today or date.today()
    if parsed.year < 1900 or parsed > upper:
        return None
    return parsed


def _age_from_birth(birth: date, today: date) -> int | None:
    age = today.year - birth.year - ((today.month, today.day) < (birth.month, birth.day))
    return age if 0 < age <= 120 else None


def _normalize_number(value: Any, *, minimum: float, maximum: float) -> str:
    if type(value) in (int, float):
        number = value
    elif isinstance(value, str):
        match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:cm|kg|厘米|公斤|千克)?", value.strip(), re.I)
        if not match:
            return ""
        number = float(match[1])
    else:
        return ""
    if not minimum <= number <= maximum:
        return ""
    return f"{number:.1f}".rstrip("0").rstrip(".")


def _format_injury(value: Any) -> str:
    if not isinstance(value, Mapping):
        return _clean_text(value)
    parts: list[str] = []
    for key, label in (
        ("description", "描述"),
        ("area_code", "部位代码"),
        ("injured_on", "受伤日期"),
    ):
        item = _clean_text(value.get(key))
        if item:
            parts.append(f"{label}：{item}")
    return _clean_text("；".join(parts))


def _lookup(mapping: Mapping[str, Any], *keys: str) -> Any:
    normalized = {_norm_key(key): value for key, value in mapping.items()}
    for key in keys:
        value = normalized.get(_norm_key(key))
        if _has_value(value):
            return value
    return None


def _norm_key(value: Any) -> str:
    return re.sub(r"[_\-\s]+", "", value).casefold() if isinstance(value, str) else ""


def _has_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        text = value.strip()
        return bool(text) and text.casefold() not in _NULL_TEXT
    if isinstance(value, (list, tuple, set, dict)):
        return bool(value)
    return True


def _clean_text(value: Any) -> str:
    # 仅接受标量及一层文本列表，绝不展开任意字典。损伤信息另有明确字段清单。
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_FIELD_CHARS or not all(isinstance(item, str) for item in value):
            return ""
        if sum(map(len, value)) + len(value) - 1 > MAX_FIELD_CHARS:
            return ""
        value = "；".join(value)
    elif isinstance(value, date):
        value = value.isoformat()
    elif type(value) is int and 0 <= value <= 99999999:
        value = str(value)
    if not isinstance(value, str) or len(value) > MAX_FIELD_CHARS:
        return ""
    text = value.replace("\x00", "")
    # 上游的「←系统已有 / ←AI推断」来源标注只保留真实值。
    text = re.sub(r"←\s*(?:系统已有|AI推断)\s*$", "", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\s*\n+\s*", "；", text)
    text = re.sub(r"[ \t]+", " ", text).strip(" ；;")
    # 病史结论或否定词可能在末尾。敏感或过长的字段整项省略，禁止保留半句。
    if text.casefold() in _NULL_TEXT:
        return ""
    normalized = unicodedata.normalize("NFKC", text)
    if (
        text.endswith(("…", "..."))
        or "摘要截断" in text
        or re.search(r"https?://", normalized, re.I)
        or _PRIVATE_TEXT.search(normalized)
        or _PRIVATE_TEXT.search(re.sub(r"[\s_.\-\u200b;]+", "", normalized))
    ):
        return ""
    return text


def _text_id(value: Any) -> str:
    return value.strip()[:256] if isinstance(value, str) else ""


def _fit_fact_lines(
    lines: list[str], max_chars: int, *, optional: set[int] | frozenset[int] = frozenset()
) -> list[str]:
    """先给核心字段留位置，再按原顺序呈现。预算包含行间换行符。"""
    selected = set()
    for index, line in sorted(enumerate(lines), key=lambda pair: pair[0] in optional):
        size = len(line) + bool(selected)
        if size <= max_chars:
            selected.add(index)
            max_chars -= size
    return [line for index, line in enumerate(lines) if index in selected]


__all__ = [
    "PatientBasic",
    "PROMPT_VERSION",
    "SOURCE_PROJECT_PROFILE",
    "from_profile_tool",
]
