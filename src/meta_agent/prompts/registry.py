"""
创建日期：2026-12-23
文件功能：从随包发布的 Markdown 选择不可变提示词，组合角色与子代理并标识静态版本。
"""

import hashlib
import json
from dataclasses import dataclass, field
from functools import lru_cache
from importlib.resources import files

from meta_agent.prompts.patient_basic import patient_basic_layout

DEFAULT_VERSION = "1.0.0"
DEFAULT_PATIENT_VERSION = "1.0.1"
DEFAULT_TEMPLATE_VERSIONS = {
    "patient": DEFAULT_PATIENT_VERSION,
    "memory_health_guidance": "1.1.0",
    "memory_health_context": "1.1.0",
    "memory_preference_context": "1.1.0",
    "memory_read": "1.1.1",
    "memory_read_tool": "1.1.0",
    "patient_report_delivery": "1.1.0",
    "patient_report_interpretation": "1.0.2",
    "patient_report_style": "1.1.0",
    "wearable_health": "1.0.1",
}
REPORT_KEYS = ("patient_report_delivery", "patient_report_interpretation", "patient_report_style")
PROMPT_KEYS = ("patient", "clinician", "student", "operator", "basic_command", "patient_basic")
MEMORY_KEYS = (
    "memory_health_tool",
    "memory_health_guidance",
    "memory_health_context",
    "memory_preference_tool",
    "memory_preference_context",
    "memory_receipt",
    "memory_read",
    "memory_read_tool",
    "memory_knowledge",
)
_ROOT = files("meta_agent").joinpath("prompts", "templates")


def _valid_version(version: str) -> bool:
    parts = version.split(".")
    return len(parts) == 3 and all(p.isascii() and p.isdecimal() for p in parts)


def _variants(source: str, name: str) -> tuple[str, str]:
    """只处理静态模板中的扁平偏好分支，拒绝缺失、嵌套或未知标记。"""
    normal, preferred = [], []
    for index, block in enumerate(source.split("{{#preferences}}")):
        if index:
            yes, split, tail = block.partition("{{else}}")
            no, end, block = tail.partition("{{/preferences}}")
            if not (split and end):
                raise ValueError(f"模板标记无效：{name}")
            normal.append(no)
            preferred.append(yes)
        normal.append(block)
        preferred.append(block)
    text, preferences = "".join(normal), "".join(preferred)
    for variant in (text, preferences):
        if not variant.strip() or "{{" in variant or "}}" in variant:
            raise ValueError(f"提示词为空或模板标记无效：{name}")
    return text, preferences


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class PromptTemplate:
    key: str
    version: str
    template_hash: str
    text: str = field(repr=False)
    preference_text: str = field(repr=False)

    def metadata(self) -> dict[str, str]:
        # 归档只允许固定标识和摘要，不接收调用方提供的自由文本。
        if (
            self.key not in (*PROMPT_KEYS, *REPORT_KEYS)
            or (self.version != "inline" and not _valid_version(self.version))
            or len(self.template_hash) != 64
            or any(char not in "0123456789abcdef" for char in self.template_hash)
        ):
            raise ValueError("提示词归档标识无效")
        return {
            "prompt_key": self.key,
            "prompt_version": self.version,
            "prompt_template_hash": self.template_hash,
        }


@lru_cache(maxsize=64)
def load_template(key: str, version: str | None = None) -> PromptTemplate:
    """仅在服务端选定的文件中解析偏好分支，不解释运行时插入的数据。"""
    if version is None:
        version = DEFAULT_TEMPLATE_VERSIONS.get(key, DEFAULT_VERSION)
    allowed = (*PROMPT_KEYS, *MEMORY_KEYS, *REPORT_KEYS, "wearable_health")
    if key not in allowed or not _valid_version(version):
        raise ValueError(f"无效的提示词名称或版本：{key}@{version}")
    path = _ROOT.joinpath(key, f"{version}.md")
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"无法读取提示词：{key}@{version}") from exc
    if key == "patient_basic":
        patient_basic_layout(source)
        text = preferences = source
    else:
        text, preferences = _variants(source, f"{key}@{version}")
    return PromptTemplate(key, version, _digest(source), text, preferences)


def configured_template(settings, key: str) -> PromptTemplate:
    version = getattr(settings, f"{key}_prompt_version", None)
    return load_template(key, version)


@dataclass(frozen=True, slots=True)
class PromptBundle:
    """一轮 Agent 固定一组静态模板，动态患者上下文由调用方逐次填入。"""

    primary: PromptTemplate
    extra: PromptTemplate | None = None
    suffix: str = field(default="", repr=False)
    patient_basic: PromptTemplate | None = None

    def render(self, *, preferences: bool) -> str:
        text = self.primary.preference_text if preferences else self.primary.text
        return text + "\n" + self.extra.text if self.extra else text

    def metadata(self, *, preferences: bool = False) -> dict:
        metadata: dict = self.primary.metadata()
        use_variant = preferences and self.primary.preference_text != self.primary.text
        metadata["prompt_variant"] = "preferences" if use_variant else "default"
        if self.extra:
            metadata["prompt_extra"] = self.extra.metadata()
        if self.patient_basic:
            metadata["prompt_patient_basic"] = self.patient_basic.metadata()
        # 只对静态配置做摘要。归档不新增模板、客户端附加文本或患者数据的副本。
        parts = {**metadata, "suffix": self.suffix, "body": self.render(preferences=preferences)}
        metadata["prompt_bundle_hash"] = _digest(json.dumps(parts, sort_keys=True))
        return metadata


def select_prompt(
    settings, role: str, sub_prompt: PromptTemplate | None = None, *, suffix: str = ""
) -> PromptBundle:
    """患者子代理沿用独立提示词，其他角色保留角色约束后再追加子任务。"""
    if role == "patient":
        if sub_prompt:
            return PromptBundle(sub_prompt, suffix=suffix)
        basic = (
            configured_template(settings, "patient_basic")
            if getattr(settings, "patient_basic_enabled", True)
            else None
        )
        override = getattr(settings, "agent_system_prompt", "")
        if override:
            # 旧部署可能将迁移前的默认全文复制到了 ENV，仍保留原偏好行为。
            legacy = load_template("patient", "1.0.0")
            preferred = legacy.preference_text if override == legacy.text else override
            primary = PromptTemplate(role, "inline", _digest(override), override, preferred)
        else:
            primary = configured_template(settings, role)
        return PromptBundle(primary, suffix=suffix, patient_basic=basic)
    return PromptBundle(configured_template(settings, role), sub_prompt, suffix)
