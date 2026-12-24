"""
创建日期：2026-12-18
文件功能：离线验证原生报告回看使用当前消息的授权，并保留患者访问限制。
"""

import base64
import json
from functools import partial

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from meta_agent.app import create_app
from meta_agent.tools.ai_webapi import AIWebApiClient
from tests.helpers.identity import patient_inputs

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
OWNER = "synthetic-owner"
REPORTS = {
    "第一条": ("irego_scope_v2_" + "a" * 64, "patient_artifact_v2.first." + "x" * 43),
    "第二条": ("irego_scope_v2_" + "b" * 64, "patient_artifact_v2.second." + "y" * 43),
}


class ReportModel(GenericFakeChatModel):
    def bind_tools(self, *args, **kwargs):
        return self


@pytest.mark.parametrize("port, path", [("", "aiwebapi"), (":15043", "api")])
def test_shared_report_replay_requires_original_scope(settings, auth_headers, port, path):
    from tests.helpers.runtime import Backend
    from tests.test_patient_memory import activate
    from tests.test_patient_report_delivery import EXPLANATION, _prepare
    from tests.test_single_agent import tool_call

    settings.patient_history_restricted = False
    settings.history_scope_relaxed = True
    settings.artifact_allowed_hosts = ["reports.example.test"]
    settings.ai_webapi_artifact_path_prefix = "aiwebapi"
    inputs = patient_inputs(spaceid="test-space")
    ref = REPORTS["第一条"][0]
    origin = f"https://reports.example.test{port}"
    shared = f"ai/shared-reports/{ref}/content"
    url = f"{origin}/{path}/{shared}?access_grant=longterm"
    with TestClient(create_app(settings)) as client:
        container = client.app.state.container
        backend = Backend()
        container.application.backend = backend
        _, report, args = _prepare(backend)
        backend.overrides[report]["data"].update(
            artifact_ref=ref, image_url=f"{origin}/api/{shared}", expires_at=None
        )
        activate(
            container,
            [
                tool_call(report, {**args, "delivery": "generate_and_interpret"}),
                AIMessage(EXPLANATION),
            ],
        )
        response = client.post(
            "/v1/chat-messages",
            headers=auth_headers,
            json={
                "query": "生成这次报告并解读",
                "user": OWNER,
                "inputs": inputs,
                "response_mode": "blocking",
            },
        )
        assert response.status_code == 200
        assert url in response.json()["answer"]
        params = {"conversation_id": response.json()["conversation_id"]}

        def replay(identity=inputs, user=OWNER):
            return client.post(
                "/v1/messages/query",
                headers=auth_headers,
                params=params,
                json={"user": user, "inputs": identity},
            )

        page = replay()
        assert page.status_code == 200
        assert page.json()["data"][0]["answer"] == f"[Cweb]{url}[Answer:]{EXPLANATION}"
        assert replay(user="another-owner").status_code == 404
        assert replay(patient_inputs("462", spaceid="test-space")).status_code == 404
        assert replay(patient_inputs(spaceid="another-space")).status_code == 404
        # 即使打开仅传账号的文字兼容查询，也不能在该入口拿到共享图片。
        weak = client.get("/v1/messages", headers=auth_headers, params={**params, "user": OWNER})
        assert weak.status_code == 200
        assert weak.json()["data"][0]["answer"] == EXPLANATION
        assert ref not in weak.text
        settings.patient_history_restricted = True
        assert replay().status_code == 403


def test_untrusted_text_cannot_promote_a_shared_url_to_a_report(settings):
    from meta_agent.adapters.chat_content import (
        sanitize_history_text,
        shared_report_answer,
        without_shared_reports,
    )

    ref = REPORTS["第一条"][0]
    url = f"https://reports.example.test/api/ai/shared-reports/{ref}/content"
    assert without_shared_reports(f"正文\n{url}") == "正文\n"
    assert without_shared_reports(f"[Cweb]{url}[Answer:]正文") == "正文"
    assert sanitize_history_text(f"[Cweb]{url}?access_grant=longterm[Answer:]正文") == "正文"
    assert shared_report_answer("正文", {"shared_reports": {ref: url}}, settings) == "正文"
    settings.artifact_allowed_hosts = ["reports.example.test"]
    for invalid in (url + "?token=x", url.replace(ref, REPORTS["第二条"][0]), url + "[web]x"):
        assert shared_report_answer("正文", {"shared_reports": {ref: invalid}}, settings) == "正文"


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_native_history_replay(method, settings, auth_headers, monkeypatch):
    # GET 只携带 user，POST 同时验证患者身份绑定。只在本测试中开启历史权限。
    settings.orchestration_mode = "agent"
    settings.history_scope_relaxed = True
    settings.patient_history_restricted = False
    settings.patient_identity_require_token = method == "POST"
    settings.ai_webapi_base_url = "https://backend.invalid/api/ai/patients/tools"
    settings.ai_webapi_bearer_token = "synthetic-backend-token"
    inputs = patient_inputs() if method == "POST" else {}
    requests = []
    backend_status = 200

    def backend(request):
        requests.append(request)
        if backend_status != 200:
            # 即使后端错误体回显了原请求，历史接口也不能透传授权材料。
            return httpx.Response(backend_status, content=request.content)
        return httpx.Response(200, content=PNG, headers={"Content-Type": "image/png"})

    def with_report(query):
        ref, grant = REPORTS[query]
        link = f"https://old.invalid/api/ai/patients/report-artifacts/{ref}/content"
        return AIMessage(content=f"测试报告\n{link}?access_grant={grant}")

    # 仅替换模型和网络，使用原生的报告提取、历史落库和授权读取链路。
    model = ReportModel(messages=iter(with_report(q) for q in ("第一条", "第二条", "第一条")))
    monkeypatch.setattr("meta_agent.infrastructure.container.create_planner_model", lambda _: model)
    monkeypatch.setattr(
        "meta_agent.infrastructure.container.AIWebApiClient",
        partial(AIWebApiClient, transport=httpx.MockTransport(backend)),
    )

    with TestClient(create_app(settings)) as client:

        def chat(query, cid=""):
            response = client.post(
                "/v1/chat-messages",
                headers=auth_headers,
                json={
                    "query": query,
                    "user": OWNER,
                    "inputs": inputs,
                    "conversation_id": cid,
                    "response_mode": "blocking",
                },
            )
            assert response.status_code == 200
            return response.json()["conversation_id"]

        def read(user=OWNER, identity=inputs, headers=auth_headers, **params):
            if method == "GET":
                response = client.get(
                    "/v1/messages", headers=headers, params={"user": user, **params}
                )
            else:
                response = client.post(
                    "/v1/messages/query",
                    headers=headers,
                    params=params,
                    json={"user": user, "inputs": identity},
                )
            for sensitive in (
                "access_grant",
                "original_grant",
                "report_bindings",
                "patient_artifact_v2.",
                "synthetic-proof-only",
                settings.ai_webapi_bearer_token,
            ):
                assert sensitive.encode() not in response.content
                assert sensitive not in str(response.headers)
            return response

        cid = chat("第一条")
        assert chat("第二条", cid) == cid
        other_cid = chat("第一条")
        page = read(conversation_id=cid)
        assert page.status_code == 200
        rows = {row["query"]: row for row in page.json()["data"]}
        first, grant = REPORTS["第一条"]
        assert rows["第一条"]["report_artifacts"] == [first]
        assert rows["第二条"]["report_artifacts"] == [REPORTS["第二条"][0]]
        params = {
            "conversation_id": cid,
            "message_id": rows["第一条"]["id"],
            "artifact_ref": first,
        }
        assert read(headers={}, **params).status_code == 401
        assert read(user="another-owner", **params).status_code == 404
        if method == "POST":
            assert read(identity=patient_inputs("462"), **params).status_code == 404
        for mismatch in (
            {"conversation_id": other_cid},
            {"message_id": rows["第二条"]["id"]},
            {"artifact_ref": REPORTS["第二条"][0]},
            {"message_id": ""},
            {"limit": 1},
        ):
            assert read(**{**params, **mismatch}).status_code == 404
        assert not requests

        image = read(**params, access_grant=REPORTS["第二条"][1])
        assert image.status_code == 200 and image.content == PNG
        assert image.headers["Content-Type"] == "image/png"
        assert image.headers["Cache-Control"] == "private, no-store"
        assert image.headers["X-Content-Type-Options"] == "nosniff"
        [request] = requests
        assert request.method == "POST"
        assert (
            str(request.url)
            == f"https://backend.invalid/api/ai/patients/report-artifacts/{first}/content"
        )
        assert request.headers["Authorization"] == f"Bearer {settings.ai_webapi_bearer_token}"
        payload = json.loads(request.content)
        assert payload["original_grant"] == grant
        assert payload["system_context"]["user"] == OWNER
        assert payload["system_context"]["conversation_id"] == cid
        if method == "POST":
            assert payload["system_context"]["patient_identity"] == inputs["patient_identity"]

        backend_status = 403
        assert read(**params).status_code == 404
        backend_status = 503
        assert read(**params).status_code == 503
        assert len(requests) == 3
        requests.clear()
        settings.patient_history_restricted = True
        assert read(conversation_id=cid).status_code == 403
        assert read(**params).status_code == 403
        assert not requests
