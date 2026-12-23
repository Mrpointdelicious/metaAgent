"""
创建日期：2026-12-23
文件功能：核对现场旧规划器的结构化流式响应。未发送动作时 M2 不得记录已投递。
"""

import json

import pytest
from fastapi.testclient import TestClient

from meta_agent.adapters.chat_content import sanitize_history_text
from meta_agent.app import create_app
from meta_agent.contracts import DomainError
from meta_agent.medical_tools.adapters.platform.patient_search import matches_patient
from meta_agent.orchestration.capabilities import denial
from meta_agent.orchestration.identity import TrustedScope, validate_clinician_patient_envelope
from tests.helpers.runtime import Backend, scene_response
from tests.test_archive_runtime import read
from tests.test_consultation_sessions import clinical_scope
from tests.test_native_api import payload


def test_no_action_is_invented_for_planned_stream(settings, auth_headers):
    settings.chat_archive_enabled = True
    settings.chat_structured_response_enabled = True
    settings.scene_actions_enabled = True
    with TestClient(create_app(settings)) as client:
        app = client.app.state.container.application
        assert not app.agent_runtime
        backend = Backend()
        backend.overrides["navigate_scene"] = scene_response
        app.backend = backend
        data = payload(
            "打开面板",
            conversation_id="",
            inputs={"spaceId": "space", "sceneVersion": 7},
            response_mode="streaming",
        )
        response = client.post("/v1/chat-messages", headers=auth_headers, json=data)
        assert response.status_code == 200
        frames = [
            json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
        ]
        message = next(e for e in frames if e["event"] == "message")
        assert json.loads(message["answer"])["actions"] == []
        row, events = client.portal.call(read, app.archive, message["task_id"])
        assert row["archive_state"] == "complete"
        sent = [e["data"] for e in events if e["type"] == "transport.frame"]
        assert len(sent) == len(frames) and all(not f["action_ids"] for f in sent)
        deliveries = client.portal.call(app.archive.store.deliveries, message["task_id"])
        assert all(item["status"] != "dispatched" for item in deliveries)


def test_lookup_does_not_grant_clinician_access_or_select_ambiguous_patient(settings):
    scope = clinical_scope("clinical.analysis")
    assert denial(TrustedScope("t", "d", role="clinician"), settings, "search_patient_by_name")
    assert denial(scope, settings, "search_patient_by_name") is None
    assert denial(scope, settings, "read_patient_habits")
    phone = scope.resource_grant.patient_phone.get_secret_value()
    entry = {"userid": 11, "name": "王小测", "phone": phone}
    assert matches_patient({"data": [entry]}, "王小测", phone)
    assert not matches_patient([entry], "王小测", "different")
    assert not matches_patient([entry, dict(entry, userid=12)], "王小测", phone)
    envelope = {
        "tool_name": "get_patient_profile",
        "contract_version": "2.0.0",
        "status": "success",
        "query_scope": {"effective": scope.data_scope, "scope_fingerprint": "fixture"},
        "data": {"patient_ref": "another"},
    }
    with pytest.raises(DomainError):
        validate_clinician_patient_envelope(scope, "get_patient_profile", envelope)


def test_doctor_selection_history_has_display_text_without_action_or_ids():
    raw = json.dumps(
        {
            "event": "doctor_selection",
            "display_text": "[Answer:]已选择医生，请确认。",
            "payload": {"selected_doctor_ids": ["private-id"]},
        }
    )
    assert sanitize_history_text(raw, is_consultation=True) == "已选择医生，请确认。"
