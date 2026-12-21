"""
创建日期：2026-12-21
文件功能：验证按角色独立的 LLM 配置 + 工具白名单硬隔离。

覆盖：
    1. 三套角色工具白名单互不串权：患者无 search_patient_by_name，医生有，学生仅知识检索；
    2. available_tools 在能力门关闭（disable_capability_policy=true）时仍按角色过滤；
    3. 白名单工具全部在 TOOL_SPECS 内（无拼写错误）；
    4. SingleAgentRuntime 按角色建独立 graph，execute 选对应图。
"""

import asyncio

from meta_agent.agent.runtime import SingleAgentRuntime
from meta_agent.agent.tools import TOOL_SPECS, available_tools, build_tools
from meta_agent.config import Settings
from meta_agent.roles import ROLE_AGENTS
from meta_agent.roles.prompts import SYSTEM_PROMPT
from tests.helpers.identity import patient_scope
from tests.helpers.integration import context
from tests.helpers.runtime import runtime


def _scope(role):
    if role == "patient":
        return patient_scope("tenant", "actor", "3799")
    from meta_agent.orchestration.identity import TrustedScope

    return TrustedScope("tenant", "actor", role=role)


def test_role_whitelists_are_disjoint_on_sensitive_tools():
    patient = ROLE_AGENTS.for_role("patient").tools
    clinician = ROLE_AGENTS.for_role("clinician").tools
    student = ROLE_AGENTS.for_role("student").tools

    # 患者严禁按姓名查他人
    assert "search_patient_by_name" not in patient
    # 医生可用按姓名查患者
    assert "search_patient_by_name" in clinician
    # 学生仅知识检索
    assert student == frozenset({"search_knowledge"})

    # 患者可查本人资料与记忆；医生无个人偏好/健康记忆工具
    assert "get_patient_profile" in patient
    assert "manage_patient_preference" in patient
    assert "manage_patient_health_memory" in patient
    assert "manage_patient_preference" not in clinician
    assert "manage_patient_health_memory" not in clinician


def test_whitelists_only_reference_known_tools():
    known = set(TOOL_SPECS) | {"manage_patient_preference", "manage_patient_health_memory"}
    for role in ("patient", "clinician", "student"):
        tools = ROLE_AGENTS.for_role(role).tools
        assert tools is not None
        assert tools - known == set(), f"{role} 含未知工具: {tools - known}"


def test_available_tools_filters_by_role_even_when_capability_policy_disabled():
    """能力门关闭时，角色白名单仍必须挡住患者看到 search_patient_by_name。"""
    settings = Settings(_env_file=None)
    settings.disable_capability_policy = True  # 模拟 .env 里的开关

    all_tools = build_tools()

    async def check():
        # 患者上下文：即使能力门关了，也不该看到医生工具
        async with runtime() as (c, backend):
            c.settings = settings
            patient_ctx = context(c, query="查 yx", scope=_scope("patient"))
            names = {t.name for t in available_tools(patient_ctx, all_tools)}
            assert "search_patient_by_name" not in names, "患者不应看到按姓名查患者工具"
            assert "get_patient_profile" in names, "患者应能看到本人档案工具"

            clinician_ctx = context(c, query="查 yx", scope=_scope("clinician"))
            names = {t.name for t in available_tools(clinician_ctx, all_tools)}
            assert "search_patient_by_name" in names, "医生应能看到按姓名查患者工具"
            assert "manage_patient_preference" not in names, "医生不应看到患者记忆工具"

            student_ctx = context(c, query="学习", scope=_scope("student"))
            names = {t.name for t in available_tools(student_ctx, all_tools)}
            assert names <= {"search_knowledge"}, f"学生工具越界: {names}"

    asyncio.run(check())


def test_runtime_builds_role_graphs_and_execute_selects_by_role():
    """配置了 role_models 时，每个角色有独立 graph，execute 按角色选图。"""
    settings = Settings(_env_file=None)
    model_a = object()
    model_b = object()
    rt = SingleAgentRuntime(
        model_a,
        role_models={"patient": model_a, "clinician": model_b},
    )
    assert set(rt.role_graphs) == {"patient", "clinician"}
    assert rt.role_graphs["patient"] is not rt.role_graphs["clinician"]
    # 未配置角色的 execute 会回退到 self.graph（此处仅验证选图映射存在）
    assert rt.graph is not None


def test_patient_prompt_forbids_name_lookup_via_doctor_tool():
    """回归：患者问‘查yx的信息’不得被当成找医生而调用 search_doctors。"""
    # 提示词明确把“查<姓名>的信息/资料”归为按姓名查人，且禁止走在线医生工具。
    assert "查yx的信息" in SYSTEM_PROMPT
    assert "不要调用在线医生工具" in SYSTEM_PROMPT
    assert "按姓名查" in SYSTEM_PROMPT
    # 工具描述也收紧：不用于按姓名查某个人的信息。
    _, doctors_desc = TOOL_SPECS["search_doctors"]
    assert "不用于按姓名查询" in doctors_desc
    # 患者工具白名单里没有医生端按姓名查患者工具。
    assert "search_patient_by_name" not in ROLE_AGENTS.for_role("patient").tools


def test_clinician_prompts_hide_verification_and_patient_id():
    """回归：医生查到患者后，回答不得复述‘已核验XX存在’或输出患者ID。"""
    from meta_agent.agent.context import BASIC_COMMAND_SYSTEM_PROMPT
    from meta_agent.roles.prompts import CLINICIAN_SYSTEM_PROMPT

    for prompt in (CLINICIAN_SYSTEM_PROMPT, BASIC_COMMAND_SYSTEM_PROMPT):
        assert "不要复述" in prompt
        assert "患者ID" in prompt
        assert "核验只是内部步骤" in prompt
