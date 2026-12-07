"""
创建日期：2026-12-07
文件功能：验证问诊房间子任务优先复用患者基本信息快照，不重复登录/取病历。
"""

import asyncio
import json
from types import SimpleNamespace

from meta_agent.contracts import ConversationState
from meta_agent.domains.patient_basic import PatientBasic
from meta_agent.flows.consultation_room import analysis, medical_order
from meta_agent.flows.consultation_room.medical_record import (
    disease_from_basic,
    medical_text_from_basic,
)


class _Model:
    def __init__(self, content: str) -> None:
        self.content = content
        self.prompt = ""

    async def ainvoke(self, prompt, config=None):
        self.prompt = prompt
        return SimpleNamespace(content=self.content)


class _Client:
    def encounter_summary(self) -> str:
        return "医生与患者本次问诊对话"


class _Budget:
    async def take(self) -> None:
        return None


def _ctx(basic: PatientBasic) -> SimpleNamespace:
    return SimpleNamespace(
        patient_basic=basic,
        memory=ConversationState(),
        record=SimpleNamespace(metrics={}, run_id="run_room_test"),
        llm_budget=_Budget(),
        settings=SimpleNamespace(),
    )


def test_disease_and_medical_text_from_basic() -> None:
    basic = PatientBasic(
        status="loaded",
        facts={"medical_history": "脑卒中，高血压10年", "allergy_history": "青霉素过敏"},
    )

    assert disease_from_basic(basic) == "脑卒中"
    payload = json.loads(medical_text_from_basic(basic))
    assert payload["data"]["PatientDetails"]["MedicalHistory"] == "脑卒中，高血压10年"
    assert payload["data"]["PatientDetails"]["AllergyHistory"] == "青霉素过敏"
    assert disease_from_basic(None) == ""
    assert medical_text_from_basic(None) == ""


def test_analysis_uses_snapshot_without_login(monkeypatch) -> None:
    basic = PatientBasic(status="loaded", facts={"medical_history": "脑卒中，高血压10年"})
    ctx = _ctx(basic)
    model = _Model("分析结果")
    monkeypatch.setattr(analysis, "ConsultationClient", lambda *args, **kwargs: _Client())

    async def fail_login(*args, **kwargs):
        raise AssertionError("snapshot 已提供病情，不应再登录")

    monkeypatch.setattr(analysis, "_login", fail_login)

    text = asyncio.run(analysis.run_analysis(ctx, "分析一下", model))

    assert text == "分析结果"
    assert "脑卒中" in model.prompt


def test_medical_order_uses_snapshot_without_login(monkeypatch) -> None:
    basic = PatientBasic(status="loaded", facts={"medical_history": "脑卒中，高血压10年"})
    ctx = _ctx(basic)
    model = _Model("【主诉】头晕【诊断】脑卒中【处理】继续训练")
    monkeypatch.setattr(medical_order, "ConsultationClient", lambda *args, **kwargs: _Client())

    async def fail_login(*args, **kwargs):
        raise AssertionError("snapshot 已提供病情，不应再登录")

    monkeypatch.setattr(medical_order, "_login", fail_login)

    result = asyncio.run(medical_order.run_medical_order(ctx, "写医嘱", model))

    assert "medical_advice_fill" in result
    assert "脑卒中" in model.prompt
