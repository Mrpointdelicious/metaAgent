"""
创建日期：2026-12-23
文件功能：校验随包发布的档案模板，限定可用字段。只缓存静态文案。
"""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from types import MappingProxyType

_FIELDS = frozenset(
    (
        "sex",
        "age",
        "height_cm",
        "weight_kg",
        "diagnosis",
        "medical_history",
        "allergy_history",
        "medication",
        "family_history",
        "injury",
        "salutation",
    )
)


@dataclass(frozen=True, slots=True)
class PatientBasicLayout:
    loaded: str
    empty: str
    unavailable: str
    fields: Mapping[str, str]


@lru_cache(maxsize=16)
def patient_basic_layout(source: str) -> PatientBasicLayout:
    """仅解析固定的 Markdown 二级标题和字段槽位，患者原文不参与解析。"""
    sections = {}
    for block in ("\n" + source.strip()).split("\n## "):
        if not block:
            continue
        key, _, text = block.partition("\n")
        if key in sections or not text.strip():
            raise ValueError("patient_basic 模板分区缺失或重复")
        sections[key] = text.strip()
    if sections.keys() != {"loaded", "fields", "empty", "unavailable"}:
        raise ValueError("patient_basic 模板分区无效")
    if sections["loaded"].splitlines().count("{facts}") != 1:
        raise ValueError("patient_basic 需要独立的 {facts} 行")
    fixed = (
        sections["loaded"].replace("{facts}", "", 1) + sections["empty"] + sections["unavailable"]
    )
    if "{" in fixed or "}" in fixed:
        raise ValueError("patient_basic 模板含未知占位符")
    fields = {}
    for line in sections["fields"].splitlines():
        prefix, _, tail = line.partition("{")
        key, end, suffix = tail.partition("}")
        if (
            not end
            or key not in _FIELDS
            or key in fields
            or "{" in suffix
            or "}" in prefix + suffix
        ):
            raise ValueError("patient_basic 字段占位符无效或重复")
        fields[key] = line
    if fields.keys() != _FIELDS:
        raise ValueError("patient_basic 缺少字段占位符")
    return PatientBasicLayout(
        sections["loaded"], sections["empty"], sections["unavailable"], MappingProxyType(fields)
    )
