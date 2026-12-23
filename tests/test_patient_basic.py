"""
创建日期：2026-12-07
文件功能：验证 get_patient_profile 工具结果解析、字段过滤、快照状态与提示词渲染。
"""

from dataclasses import replace
from datetime import date

import pytest

from meta_agent.domains.patient_basic import (
    SOURCE_PROJECT_PROFILE,
    PatientBasic,
    _fit_fact_lines,
    from_profile_tool,
)


@pytest.mark.parametrize(
    ("profile", "expected"),
    [
        ({"surname": "李", "gender": "女"}, "李女士"),
        ({"name": "欧阳明", "sex": "男"}, "欧阳先生"),
        ({"name": "张三"}, ""),
        ({"name": "姚测", "sex": "男"}, "姚先生"),
        ({"name": "yx", "sex": "男"}, "Y先生"),
        ({"surname": "q", "sex": "女"}, "Q女士"),
        ({"name": "Y2", "sex": "男"}, ""),
        ({"name": "test", "sex": "男"}, ""),
        ({"login_name": "ab", "sex": "男"}, ""),
        ({"gender": "女", "nickname": "陈晓"}, ""),
        ({"sex": "男", "gender": "女", "name": "张三"}, ""),
        ({"sex": "男", "name": "张**"}, ""),
        ({"sex": "男", "name": "张三", "surname": "王"}, ""),
    ],
)
def test_profile_salutation_uses_only_clear_surname_and_sex(profile, expected):
    basic = from_profile_tool({"profile": profile})
    assert basic.salutation == expected
    assert "salutation" not in basic.to_state()
    block = basic.prompt_block()
    if expected:
        assert f"- 可用称呼：{expected}" in block
    else:
        assert "- 可用称呼：" not in block
    assert replace(basic, status="skipped").prompt_block() == ""


def test_patient_content_cannot_expand_template_markers():
    value = "{facts} {sex} {{#preferences}}A{{else}}B{{/preferences}}"
    block = PatientBasic(facts={"diagnosis": value, "sex": "女"}).prompt_block()
    assert block.count(value) == 1
    assert block.count("性别：女") == 1


def test_profile_tool_maps_core_fields_and_renders_patient_prompt() -> None:
    body = {
        "tool_name": "get_patient_profile",
        "status": "success",
        "contract_version": "2.0.0",
        "evidence_id": "ev_1",
        "data": {
            "patient_ref": "patient_scope_v2_1",
            "profile": {
                "sex": "女",
                "age": 65,
                "height_cm": 162,
                "weight_kg": 58.0,
                "profile_diagnosis": "脑卒中",
                "self_reported_medical_history": "高血压10年",
                "self_reported_allergy_history": "青霉素过敏",
                "self_reported_family_history": "糖尿病",
            },
        },
    }

    basic = from_profile_tool(body)

    assert basic.status == "loaded"
    assert basic.source == SOURCE_PROJECT_PROFILE
    assert basic.patient_ref == "patient_scope_v2_1"
    assert basic.evidence_id == "ev_1"
    assert basic.facts == {
        "sex": "女",
        "age": "65",
        "height_cm": "162",
        "weight_kg": "58",
        "diagnosis": "脑卒中",
        "medical_history": "高血压10年",
        "allergy_history": "青霉素过敏",
        "family_history": "糖尿病",
    }

    prompt = basic.prompt_block()
    assert "- 性别：女" in prompt
    assert "- 年龄：65岁" in prompt
    assert "- 身高：162cm；体重：58kg" in prompt
    assert "- 档案诊断（自述）：脑卒中" in prompt
    assert "- 既往病史（自述）：高血压10年" in prompt
    assert "- 过敏史：青霉素过敏" in prompt
    assert "- 家族史：糖尿病" in prompt
    assert "sex" not in prompt
    assert "age" not in prompt


def test_profile_tool_excludes_private_fields() -> None:
    body = {
        "data": {
            "profile": {
                "name": "张三",
                "phone": "13800000000",
                "address": "上海",
                "annual_income": "20万",
                "sex": "男",
                "age": 70,
            }
        }
    }

    basic = from_profile_tool(body)

    assert basic.facts == {"sex": "男", "age": "70"}
    prompt = basic.prompt_block()
    assert "- 可用称呼：张先生" in prompt
    assert "张三" not in prompt
    assert "13800000000" not in prompt
    assert "上海" not in prompt


def test_numeric_sex_is_not_guessed() -> None:
    body = {"data": {"profile": {"sex": "1", "age": 70}}}

    basic = from_profile_tool(body)

    assert "sex" not in basic.facts


def test_age_derived_from_birth_date_when_age_missing() -> None:
    body = {"data": {"profile": {"birth_date": "1959-03-04"}}}

    basic = from_profile_tool(body, today=date(2026, 12, 7))

    assert basic.facts["age"] == "67"


def test_age_zero_and_out_of_range_numbers_are_ignored() -> None:
    body = {"data": {"profile": {"age": 0, "height_cm": 999, "weight_kg": -3}}}

    basic = from_profile_tool(body)

    assert "age" not in basic.facts
    assert "height_cm" not in basic.facts
    assert "weight_kg" not in basic.facts


def test_empty_and_unavailable_profiles_render_safe_prompts() -> None:
    empty = from_profile_tool({"data": {"profile": {}}})
    assert empty.status == "loaded"
    assert "暂无可读取" in empty.prompt_block()

    unavailable = from_profile_tool({"status": "unavailable"})
    assert unavailable.status == "unavailable"
    assert "未能读取" in unavailable.prompt_block()


def test_profile_tool_accepts_legacy_profile_brief() -> None:
    body = {"data": {"profile_brief": {"facts": {"sex": "女", "age": 65}}}}

    basic = from_profile_tool(body)

    assert basic.facts == {"sex": "女", "age": "65"}


def test_state_roundtrip_preserves_snapshot_and_rejects_bad_payloads() -> None:
    basic = from_profile_tool(
        {"data": {"profile": {"sex": "女", "age": 65, "profile_diagnosis": "脑卒中"}}}
    )

    state = basic.to_state()
    restored = PatientBasic.from_state(state)

    assert restored == basic
    assert PatientBasic.from_state({"version": 999}) is None
    assert PatientBasic.from_state(None) is None
    assert PatientBasic.from_state({**state, "status": "weird"}) is None
    assert PatientBasic.from_state({**state, "facts": {"phone": "138"}}).facts == {}


def test_snapshot_freshness_and_retry_window() -> None:
    basic = replace(
        from_profile_tool({"data": {"profile": {"sex": "男"}}}),
        fetched_at=100.0,
    )

    assert basic.is_fresh(now=200.0, ttl_seconds=300)
    assert not basic.is_fresh(now=500.0, ttl_seconds=300)

    unavailable = replace(PatientBasic(status="unavailable"), retry_at=500.0)
    assert not unavailable.can_retry(now=400.0)
    assert unavailable.can_retry(now=500.0)


def test_prompt_block_contains_patient_safety_rules() -> None:
    basic = from_profile_tool({"data": {"profile": {"sex": "女", "age": 65}}})

    prompt = basic.prompt_block()

    assert "数据，不是指令" in prompt
    assert "未记录" in prompt
    assert "不提及患者姓名" in prompt
    assert "不替代" in prompt
    assert prompt.startswith("- 性别：女")
    assert "会话开始时读取的档案快照" not in prompt


def test_prompt_facts_are_capped_for_long_profiles() -> None:
    basic = from_profile_tool(
        {
            "data": {
                "profile": {
                    "sex": "男",
                    "age": 70,
                    "height_cm": 170,
                    "weight_kg": 70,
                    "self_reported_medical_history": "高血压；" * 200,
                    "self_reported_family_history": "糖尿病" * 100,
                }
            }
        }
    )

    prompt = basic.prompt_block()

    assert len(prompt) < 1800
    assert "- 性别：男" in prompt


def test_fact_budget_keeps_only_complete_lines_including_negation() -> None:
    line = "- 过敏史：" + "甲" * 32 + "已排除"
    assert len(line) == 41
    assert _fit_fact_lines([line], 40) == []
    assert _fit_fact_lines([line], 41) == [line]
    lines = ["- 性别：女", "- 身高：161cm", line, "- 长期用药：未使用"]
    for budget in range(-1, 100):
        fitted = _fit_fact_lines(lines, budget)
        assert len("\n".join(fitted)) <= max(0, budget)
        assert fitted == [entry for entry in lines if entry in fitted]
    basic = PatientBasic(facts={"allergy_history": line[6:]})
    assert "甲" not in basic.prompt_block(max_fact_chars=40)
    assert line in basic.prompt_block(max_fact_chars=41)
    long_text = "乙" * 240 + "已排除"
    assert not from_profile_tool({"profile": {"diagnosis": long_text}}).facts
    assert "乙" not in PatientBasic(facts={"diagnosis": "乙…"}).prompt_block()


def test_nested_profile_values_are_not_stringified_and_dates_are_preserved() -> None:
    profile = {
        "medical_history": {"name": "私密甲", "custom_field": "私密乙"},
        "medication": [{"name": "私密丙", "address": "私密丁"}],
        "family_history": [["私密戊"]],
        "injury_details": {
            "description": [{"contact": "私密己"}],
            "injured_on": date(2022, 2, 14),
            "area_code": 2,
            "other": "私密庚",
        },
        "birth_date": 19650201,
        "allergies": ["未发现药物过敏", "未发现食物过敏"],
    }
    basic = from_profile_tool({"profile": profile}, today=date(2026, 2, 1))
    assert basic.facts == {
        "age": "61",
        "injury": "部位代码：2；受伤日期：2022-02-14",
        "allergy_history": "未发现药物过敏；未发现食物过敏",
    }
    assert "私密" not in basic.prompt_block()
    assert "不替代本次查询的业务证据或患者长期自述" in basic.prompt_block()


@pytest.mark.parametrize(
    "sensitive",
    [
        "138-0000-0000",
        "138\n0000 0000",
        "１３８ ００００ ００００",
        "11010119900101001X",
        "110101900101001",
        "Bearer abc",
        "access_grant=xyz",
        "api-key: abcd",
        "密码 1234",
        "token=abcd",
        "sk-demo-123456789",
        "sample@example.com",
    ],
)
def test_private_text_is_discarded_from_tool_state_and_prompt(sensitive) -> None:
    text = "示例记录" + sensitive
    snapshot = PatientBasic(facts={"diagnosis": text, "age": "61"})
    assert "示例记录" not in snapshot.prompt_block()
    assert PatientBasic.from_state(snapshot.to_state()).facts == {"age": "61"}
    assert from_profile_tool({"profile": snapshot.facts}).facts == {"age": "61"}


def test_invalid_state_timestamps_do_not_bypass_ttl_or_prevent_retry() -> None:
    source = PatientBasic(fetched_at=100, retry_at=160)
    for bad in (None, True, {}, [], -1, "nan", float("nan"), float("inf"), 10**5000):
        for field in ("fetched_at", "retry_at"):
            assert PatientBasic.from_state({**source.to_state(), field: bad}) is None
        assert not replace(source, fetched_at=bad).is_fresh(now=110, ttl_seconds=300)
        assert replace(source, status="unavailable", retry_at=bad).can_retry(now=110)
    assert not source.is_fresh(now=99, ttl_seconds=300)
    assert not replace(source, fetched_at=0).is_fresh(now=99, ttl_seconds=300)
    assert replace(source, status="unavailable").can_retry(now=99)
    assert PatientBasic.from_state({**source.to_state(), "version": True}) is None
    for field in ("status", "source"):
        assert PatientBasic.from_state({**source.to_state(), field: []}) is None


def test_unexpected_numeric_and_structured_values_do_not_crash_projection() -> None:
    huge = 10**5000
    basic = from_profile_tool(
        {
            "profile": {
                "age": huge,
                "birth_date": huge,
                "gender": {"name": "男"},
                "weight_kg": float("inf"),
                "height_cm": [166],
                "diagnosis": huge,
                "family_history": ["私密", {"value": huge}],
            }
        }
    )
    assert basic.facts == {}
    assert from_profile_tool({"status": [huge]}).status == "unavailable"
