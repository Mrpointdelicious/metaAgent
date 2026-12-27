"""
创建日期：2026-12-23
文件功能：验证模板迁移前后逐字一致，环境选版隔离及异常配置在启动时失败。
"""

import asyncio
import hashlib
from shutil import copytree

import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from meta_agent.domains.patient_basic import PatientBasic
from meta_agent.flows.consultation_room import Flow as RoomFlow
from meta_agent.flows.default import Flow
from meta_agent.orchestration.identity import TrustedScope
from meta_agent.prompts import registry
from meta_agent.prompts.registry import configured_template, load_template, select_prompt
from tests.helpers.integration import context
from tests.helpers.runtime import runtime
from tests.helpers.settings import AppTestSettings
from tests.test_archive_model import payloads, trace_for
from tests.test_consultation_sessions import category
from tests.test_patient_memory import SCOPE, activate

# 从迁移前的常量及 preference_aware_prompt() 输出取得，保留换行和标点。
ORIGINAL = {
    "patient": "6a84eb6ab3eea5696b9820282667a8cd6e0c1274d07b553ac357ac18ee9cbfe6",
    "student": "b9b13d1de56a0bf8a988b1ca8dc363b16f60c899351830c096c6f8a308ed76f0",
    "clinician": "4f2df9178c6d65fc1544b9736c0b866d04354cfaed287b5fab7865c3b4c3f58d",
    "operator": "41b6b63af7b8732adb7a78981189be119e6abba54fac13bb4d8ba020d773dd77",
    "basic_command": "a7bb4725f65078e66360d3eee0a3c8dba347c3efb3b88ff2291c3faea78ed051",
}
PREFERENCE = {
    **ORIGINAL,
    "patient": "fdb96c6338510246f94edd020170fd862c858e848229a01658739de75a62fffe",
    "basic_command": "d5dbe95d2f3a5dd0003a9221fa4cb5155e28e5bc92067e087a415c877d5aff5f",
}


@pytest.mark.parametrize("key", ORIGINAL)
def test_legacy_text_preserved(key):
    template = load_template(key, "1.0.0")
    assert hashlib.sha256(template.text.encode()).hexdigest() == ORIGINAL[key]
    assert hashlib.sha256(template.preference_text.encode()).hexdigest() == PREFERENCE[key]


@pytest.mark.parametrize("key", registry.MEMORY_KEYS)
def test_memory_templates_have_no_role_or_style_branch(key):
    template = load_template(key)
    retrieval = {
        "memory_health_guidance",
        "memory_health_context",
        "memory_preference_context",
        "memory_read",
        "memory_read_tool",
    }
    expected = "1.1.0" if key in retrieval else "1.0.0"
    overrides = {"memory_read": "1.1.1", "memory_receipt": "1.0.1"}
    assert template.version == overrides.get(key, expected)
    assert load_template(key, "1.0.0").version == "1.0.0"
    assert key not in registry.PROMPT_KEYS
    assert template.text.strip() and template.text == template.preference_text


@pytest.fixture
def templates(tmp_path, monkeypatch):
    # 实验模板仅存在于当前测试，不能污染后续配置或随应用打包。
    root = copytree(registry._ROOT, tmp_path / "templates")
    monkeypatch.setattr(registry, "_ROOT", root)
    load_template.cache_clear()
    yield root
    load_template.cache_clear()


@pytest.mark.parametrize("enabled", [False, True])
def test_patient_version_from_env_reaches_model_and_archive(templates, monkeypatch, enabled):
    source = "测试 B {{#preferences}}遵循偏好{{else}}使用默认{{/preferences}}。"
    (templates / "patient/1.1.0.md").write_text(source, encoding="utf-8")
    monkeypatch.setenv("META_AGENT__PATIENT_PROMPT_VERSION", "1.1.0")

    async def check():
        async with runtime(patient_memory_enabled=enabled, patient_basic_enabled=False) as (c, _):
            model = activate(c, [AIMessage("你好。")])
            ctx = context(c, "你好", scope=SCOPE)
            trace = trace_for(ctx)
            with trace.bind():
                await Flow(c.application).execute(ctx)
            sent = model.seen[0][0].content
            assert sent.startswith("测试 B 遵循偏好。" if enabled else "测试 B 使用默认。")
            assert "{{" not in sent
            (built,) = payloads(trace, "context.built")
            assert built["prompt_version"] == "1.1.0"
            assert built["prompt_variant"] == ("preferences" if enabled else "default")
            assert built["prompt_template_hash"] == hashlib.sha256(source.encode()).hexdigest()
            bundle = select_prompt(c.settings, "patient")
            other = bundle.metadata(preferences=not enabled)
            assert built["prompt_bundle_hash"] != other["prompt_bundle_hash"]
            assert configured_template(c.settings, "clinician").version == "1.0.0"
            assert ctx.prompt_bundle is None

    asyncio.run(check())


def test_role_and_sub_agent_versions_are_independent(templates, monkeypatch):
    old = AppTestSettings()
    for key in ("clinician", "student", "operator", "basic_command"):
        (templates / key / "2.0.0.md").write_text(f"{key} B", encoding="utf-8")
        monkeypatch.setenv(f"META_AGENT__{key.upper()}_PROMPT_VERSION", "2.0.0")
    new = AppTestSettings()
    room = configured_template(new, "basic_command")
    assert select_prompt(new, "patient", room).render(preferences=False) == "basic_command B"
    combined = select_prompt(new, "clinician", room)
    assert combined.render(preferences=False) == "clinician B\nbasic_command B"
    assert combined.metadata()["prompt_extra"] == room.metadata()
    plain = select_prompt(new, "clinician")
    assert combined.metadata()["prompt_bundle_hash"] != plain.metadata()["prompt_bundle_hash"]
    assert select_prompt(new, "student").render(preferences=False) == "student B"
    assert select_prompt(new, "operator").render(preferences=False) == "operator B"
    assert configured_template(new, "patient") == configured_template(old, "patient")
    assert configured_template(old, "clinician").version == "1.0.0"
    assert configured_template(old, "basic_command").version == "1.0.0"


def test_clinician_room_injects_and_archives_both_versions(templates, monkeypatch):
    (templates / "clinician/1.2.0.md").write_text("医生 B", encoding="utf-8")
    (templates / "basic_command/1.3.0.md").write_text("问诊 C", encoding="utf-8")
    monkeypatch.setenv("META_AGENT__CLINICIAN_PROMPT_VERSION", "1.2.0")
    monkeypatch.setenv("META_AGENT__BASIC_COMMAND_PROMPT_VERSION", "1.3.0")

    async def check():
        async with runtime(patient_memory_enabled=True) as (c, _):
            model = activate(c, [AIMessage(category()), AIMessage("你好。")])
            scope = TrustedScope(
                "tenant", "actor", role="clinician", agent_kind="consultation_room"
            )
            ctx = context(c, "你好", scope=scope)
            trace = trace_for(ctx)
            with trace.bind():
                await RoomFlow(c.application).execute(ctx)
            prompt = model.seen[-1][0].content
            assert prompt.startswith("医生 B\n问诊 C\n当前没有已核验的业务资源")
            assert prompt.count("问诊 C") == 1
            (built,) = payloads(trace, "context.built")
            assert built["prompt_key"] == "clinician" and built["prompt_version"] == "1.2.0"
            assert built["prompt_extra"] == load_template("basic_command", "1.3.0").metadata()
            assert not payloads(trace, "context.memory")
            assert ctx.prompt_bundle is None

    asyncio.run(check())


@pytest.mark.parametrize("version", ["", "../1.0.0", "1.0", "2.0.0/../1.0.0", "99.0.0", "１.０.０"])
def test_invalid_or_unavailable_version_fails_at_startup(monkeypatch, version):
    monkeypatch.setenv("META_AGENT__STUDENT_PROMPT_VERSION", version)
    with pytest.raises(ValidationError, match="student@"):
        AppTestSettings()


@pytest.mark.parametrize(
    "data",
    [
        "  ",
        "{{unknown}}",
        "{{#preferences}}未闭合",
        "{{#preferences}}{{#preferences}}x{{else}}y{{/preferences}}{{else}}z{{/preferences}}",
        b"\xff",
    ],
)
def test_invalid_template_fails_at_startup(templates, data):
    (templates / "clinician/1.1.0.md").write_bytes(
        data if isinstance(data, bytes) else data.encode()
    )
    with pytest.raises(ValidationError, match="clinician@1.1.0"):
        AppTestSettings(clinician_prompt_version="1.1.0")


def test_conflicting_patient_override_rejected(templates):
    (templates / "patient/1.1.0.md").write_text("候选", encoding="utf-8")
    with pytest.raises(ValidationError, match="AGENT_SYSTEM_PROMPT"):
        AppTestSettings(patient_prompt_version="1.1.0", agent_system_prompt="旧配置")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("{facts}", "{facts}\n{facts}"),
        ("{facts}", "{name}"),
        ("{sex}", "{patient_ref}"),
        ("{age}", "{sex}"),
        ("{height_cm}", "{height_cm}{age}"),
        ("## unavailable", "## empty"),
        ("## empty", "## unknown"),
        ("## loaded", "## loaded\n{{#preferences}}A{{else}}B{{/preferences}}"),
    ],
)
def test_invalid_patient_basic_template_is_rejected_at_startup(templates, old, new):
    src = load_template("patient_basic").text
    assert old in src
    (templates / "patient_basic/1.1.0.md").write_text(src.replace(old, new), encoding="utf-8")
    with pytest.raises(ValidationError, match="patient_basic"):
        AppTestSettings(patient_basic_prompt_version="1.1.0")


def test_patient_basic_template_version_reaches_agent_and_trace(templates, monkeypatch):
    src = load_template("patient_basic").text
    candidate = (
        src.replace("本次会话读取的档案数据", "档案模板试验版")
        .replace("身高：", "高度：")
        .replace("暂无可读取", "尚未填写")
        .replace("未能读取到", "无法载入")
    )
    (templates / "patient_basic/1.1.0.md").write_text(candidate, encoding="utf-8")
    monkeypatch.setenv("META_AGENT__PATIENT_BASIC_PROMPT_VERSION", "1.1.0")
    selected = configured_template(AppTestSettings(), "patient_basic")
    assert selected.version == "1.1.0"
    assert "尚未填写" in PatientBasic().prompt_block(template=selected)
    assert "无法载入" in PatientBasic(status="unavailable").prompt_block(template=selected)
    # 换了身高标签之后，有限预算仍须优先保留核心过敏史整行。
    basic = PatientBasic(facts={"height_cm": "160", "allergy_history": "未发现过敏"})
    line = "- 过敏史：未发现过敏"
    block = basic.prompt_block(template=selected, max_fact_chars=len(line))
    assert line in block and "高度：" not in block

    async def check():
        async with runtime(patient_basic_prompt_version="1.1.0") as (c, _):
            model = activate(c, [AIMessage("已答复。")])
            ctx = context(c, "你好", scope=SCOPE)
            trace = trace_for(ctx)
            with trace.bind():
                await Flow(c.application).execute(ctx)
            assert "档案模板试验版" in model.seen[0][0].content
            (built,) = payloads(trace, "context.built")
            assert built["prompt_patient_basic"] == selected.metadata()
            assert built["prompt_version"] == "1.0.1"
            assert "档案模板试验版" not in str(built)

    asyncio.run(check())


def test_inline_copy_of_original_keeps_preference_style():
    template = load_template("patient", "1.0.0")
    settings = AppTestSettings(agent_system_prompt=template.text)
    bundle = select_prompt(settings, "patient")
    assert bundle.primary.version == "inline"
    assert bundle.render(preferences=True) == template.preference_text
    assert bundle.render(preferences=False) == template.text
