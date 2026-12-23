"""
创建日期：2026-11-16
文件功能：验证处方病种提取、线下处方筛选及无明确病种时的澄清。
"""

import json

from meta_agent.flows.consultation_room.prescription import (
    filter_available_indications,
    no_prescription_message,
    parse_disease_recommendation,
)


def test_all_sources_empty_returns_empty():
    assert parse_disease_recommendation("", "", "", "", answer="") == {
        "disease": "",
        "source": "",
    }


def test_model_answer_aligned_to_glossary():
    result = parse_disease_recommendation("", "", "推荐处方", "", answer="脑卒中")
    assert result["disease"] == "脑卒中"


def test_doctor_query_substring_wins_when_answer_unusable():
    result = parse_disease_recommendation("", "", "给患者推荐一份脑卒中的处方", "", answer="不知道")
    assert result["disease"] == "脑卒中"


def test_unrelated_status_is_not_a_disease():
    conversation = json.dumps({"code": 200, "message": "用户不在线", "data": []})
    result = parse_disease_recommendation("", conversation, "推荐处方", "", answer="")
    assert result == {"disease": "", "source": ""}


def test_offline_indications_prefer_matching_term_without_changing_requested_disease():
    terms = filter_available_indications(
        {
            "data": {
                "offline_prescriptions": [
                    {"Type": 1, "Indication": "脑卒中"},
                    {"Type": 0, "Indication": "肌少症"},
                ]
            }
        },
        ["脑卒中后遗症", "脑卒中", "肌少症"],
    )
    assert terms == ["脑卒中"]
    result = parse_disease_recommendation("", "脑卒中后遗症", "推荐处方", terms=terms)
    assert result == {"disease": "脑卒中", "source": "conversation"}
    assert "脑卒中" in no_prescription_message(**result)
    result = parse_disease_recommendation("", "脑卒中后遗症", "推荐肌少症处方", terms=terms)
    assert result == {"disease": "肌少症", "source": "query"}
    assert "患者的疾病信息" not in no_prescription_message(**result)


def test_medical_history_is_used_when_other_sources_missing():
    medical = json.dumps({"data": {"PatientDetails": {"MedicalHistory": "脑卒中后遗症，高血压"}}})
    result = parse_disease_recommendation(medical, "", "", "", answer="")
    assert result["disease"] == "脑卒中后遗症"


def test_re_recommend_reuses_last_disease():
    result = parse_disease_recommendation("", "", "重新推荐", "脊髓损伤", last_source="query")
    assert result == {"disease": "脊髓损伤", "source": "query"}
