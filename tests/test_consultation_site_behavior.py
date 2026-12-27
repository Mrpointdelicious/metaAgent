"""问诊室现场行为的最小回归。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from meta_agent.contracts import DomainError
from meta_agent.flows.consultation_room import invite_doctor, patient_info, prescription


def test_patient_info_modes_are_selected_by_current_request():
    prompt = patient_info._build_prompt({}, {}, [], "这次只给我建议")
    assert "这次只给我建议" in prompt
    for mode in ("查询模式（A）", "单独建议模式（B）", "查询+建议模式（C）", "具体点模式（D）"):
        assert mode in prompt


def test_doctor_selection_ignores_non_text_response():
    def selected(text):
        event = json.loads(invite_doctor.parse_doctor_selection(text)["result"])
        return event["payload"]["selected_doctor_ids"]

    assert selected(None) == []
    assert selected("选择邀请[11]") == [11]


def test_prescription_does_not_ignore_denied_medical_access(monkeypatch):
    client = SimpleNamespace(encounter_summary=lambda: "")
    ctx = SimpleNamespace(settings=None, record=SimpleNamespace(run_id="test"))
    monkeypatch.setattr(prescription, "ConsultationClient", lambda *args: client)
    monkeypatch.setattr(prescription, "_login", AsyncMock(return_value="test"))
    monkeypatch.setattr(prescription, "_phone", lambda *args: "synthetic")
    denied = DomainError("resource_denied", "denied", outcome="unsupported")
    monkeypatch.setattr(prescription, "_get", AsyncMock(side_effect=denied))
    with pytest.raises(DomainError) as caught:
        asyncio.run(prescription._run_recommendation(ctx, "test", None))
    assert caught.value is denied
