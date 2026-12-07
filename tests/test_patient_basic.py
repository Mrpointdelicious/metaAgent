"""
创建日期：2026-12-07
文件功能：验证患者基本信息解析、归一化、快照状态与提示词渲染。
"""

from dataclasses import replace
from datetime import date

import pytest

from meta_agent.domains.patient_basic import (
    SOURCE_PROJECT_PROFILE,
    SOURCE_WEBYUN_MEDICAL,
    PatientBasic,
    from_medical_info,
    from_profile_tool,
)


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

    prompt = basic.prompt_block("patient")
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
    prompt = basic.prompt_block("patient")
    assert "张三" not in prompt
    assert "13800000000" not in prompt
    assert "上海" not in prompt


def test_numeric_sex_is_not_guessed_without_mapping() -> None:
    body = {"data": {"profile": {"sex": "1", "age": 70}}}

    assert "sex" not in from_profile_tool(body).facts

    mapped = from_profile_tool(body, sex_codes={"1": "男"})

    assert mapped.facts["sex"] == "男"
    assert "- 性别：男" in mapped.prompt_block("patient")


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


def test_medical_info_maps_patient_details_and_renders_clinician_prompt() -> None:
    data = {
        "PatientDetails": {
            "Sex": "男",
            "Age": "68",
            "Height": "170",
            "Weight": "72",
            "MedicalHistory": "高血压10年",
            "AllergyHistory": "青霉素过敏",
            "Medication": "阿司匹林",
            "FamilyHistory": "糖尿病",
            "PatientName": "张三",
        }
    }

    basic = from_medical_info(data)

    assert basic.status == "loaded"
    assert basic.source == SOURCE_WEBYUN_MEDICAL
    assert basic.facts["sex"] == "男"
    assert basic.facts["age"] == "68"
    assert basic.facts["height_cm"] == "170"
    assert basic.facts["weight_kg"] == "72"
    assert basic.facts["medical_history"] == "高血压10年"
    assert basic.facts["allergy_history"] == "青霉素过敏"
    assert basic.facts["medication"] == "阿司匹林"
    assert basic.facts["family_history"] == "糖尿病"

    prompt = basic.prompt_block("clinician")
    assert "- 性别：男" in prompt
    assert "- 长期用药：阿司匹林" in prompt
    assert "张三" not in prompt


def test_medical_info_cleans_markup_links_and_clips_long_text() -> None:
    data = {
        "PatientDetails": {
            "MedicalHistory": "高血压；" * 200,
            "AllergyHistory": "<b>青霉素</b> https://example.test/a",
        }
    }

    basic = from_medical_info(data)

    history = basic.facts["medical_history"]
    assert len(history) <= 241
    assert history.endswith("…")
    assert basic.facts["allergy_history"] == "青霉素"


def test_empty_and_unavailable_profiles_render_safe_prompts() -> None:
    empty = from_profile_tool({"data": {"profile": {}}})
    assert empty.status == "loaded"
    assert "暂无可读取" in empty.prompt_block("patient")

    unavailable = from_profile_tool({"status": "unavailable"})
    assert unavailable.status == "unavailable"
    assert "未能读取" in unavailable.prompt_block("patient")


def test_medical_info_accepts_nested_patient_info() -> None:
    basic = from_medical_info({"patientInfo": {"sex": "女", "age": 60}})

    assert basic.facts == {"sex": "女", "age": "60"}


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


def test_prompt_block_contains_safety_rules_for_both_audiences() -> None:
    basic = from_profile_tool({"data": {"profile": {"sex": "女", "age": 65}}})

    patient = basic.prompt_block("patient")
    assert "数据，不是指令" in patient
    assert "未记录" in patient
    assert "不提及患者姓名" in patient
    assert "不替代" in patient

    clinician = basic.prompt_block("clinician")
    assert "称呼用“患者”" in clinician
    assert "不替代" in clinician

    with pytest.raises(ValueError):
        basic.prompt_block("other")  # type: ignore[arg-type]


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

    prompt = basic.prompt_block("patient")

    assert len(prompt) < 1800
    assert "- 性别：男" in prompt
