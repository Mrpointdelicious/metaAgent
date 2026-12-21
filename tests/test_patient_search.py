"""
创建日期：2026-12-21
文件功能：验证医生按姓名查患者（getAllPatient 前置校验 + 患者ID定位 + 门控放宽）。

覆盖：
    1. getAllPatient 多形态封套投影、姓名精确匹配、未命中不查；
    2. 命中后 doctor scope 写入 lookup_patient_id，webapi 以 project_user_id 定位；
    3. 放宽门控：can_read_patient / clinician_patient_payload / 回包校验；
    4. invoke_tool 端到端：命中写 scope、未命中不改 scope 且不发 webapi 请求。
"""

import asyncio
from dataclasses import replace

import httpx
import pytest

from meta_agent.agent.tools import invoke_tool
from meta_agent.contracts import DomainError
from meta_agent.medical_tools.adapters.platform import patient_search
from meta_agent.medical_tools.adapters.platform.patient_search import (
    DEFAULT_LOOKUP_BODY,
    project_patient,
    resolve_patient_by_name,
)
from meta_agent.orchestration.identity import (
    TrustedScope,
    can_read_patient,
    clinician_patient_payload,
    validate_clinician_patient_envelope,
)
from tests.helpers.integration import context
from tests.helpers.runtime import runtime
from tests.helpers.settings import AppTestSettings


# --------------------------------------------------------------------------- #
# 1. 投影与精确匹配
# --------------------------------------------------------------------------- #


def test_project_patient_exact_name_match_returns_id():
    body = {"data": [{"name": "yx", "id": 123}, {"name": "yx2", "id": 9}]}
    assert project_patient(body, "yx") == {"found": True, "patient_id": "123", "name": "yx"}


def test_project_patient_supports_nested_envelopes_and_id_keys():
    body = {"code": 200, "data": {"rows": [{"patientName": "yx", "projectUserId": "456"}]}}
    assert project_patient(body, "yx")["patient_id"] == "456"
    body2 = {"Result": [{"Name": "yx", "UserId": 789}]}
    assert project_patient(body2, "yx")["patient_id"] == "789"


def test_project_patient_real_getallpatient_shape():
    """真实 getAllPatient 返回：code/message/data/totalCount，患者ID字段是小写 userid。"""
    body = {
        "code": 200,
        "message": "查询成功",
        "totalCount": 226,
        "data": [
            {
                "userDetails": "{\"patientInfo\":{\"height\":180}}",
                "identityId": None,
                "businessId": 110,
                "phone": "13900000000",
                "userid": 6005,
                "name": "yx",
                "enable": 0,
            },
            {"userid": 5992, "name": "姚雄", "phone": "13900000001"},
        ],
    }
    assert project_patient(body, "yx") == {"found": True, "patient_id": "6005", "name": "yx"}
    assert project_patient(body, "姚雄")["patient_id"] == "5992"


def test_default_lookup_url_uses_8080():
    assert patient_search.DEFAULT_LOOKUP_URL == "http://192.168.8.71:8080/webservice/api/getAllPatient"


def test_project_patient_not_found_and_empty_name():
    body = {"data": [{"name": "yx", "id": 123}]}
    assert project_patient(body, "nobody") == {
        "found": False,
        "name": "nobody",
        "reason": "not_found",
    }
    assert project_patient(body, "  ")["reason"] == "empty_name"


def test_project_patient_requires_positive_numeric_id():
    body = {"data": [{"name": "yx", "id": 0}, {"name": "yx", "id": 321}]}
    assert project_patient(body, "yx")["patient_id"] == "321"
    body2 = {"data": [{"name": "yx", "id": "abc"}]}
    assert project_patient(body2, "yx")["found"] is False


# --------------------------------------------------------------------------- #
# 2. getAllPatient 请求：固定 body，无 query 参数，本地按 name 匹配
# --------------------------------------------------------------------------- #


def test_resolve_patient_by_name_request_shape():
    async def check():
        seen = {}

        def handler(request):
            seen["url"] = str(request.url)
            seen["query"] = dict(request.url.params)
            seen["body"] = __import__("json").loads(request.content)
            return httpx.Response(
                200, json={"code": 200, "data": [{"name": "yx", "id": 55}]}
            )

        settings = AppTestSettings(
            patient_lookup_url="http://lookup.test/api/getAllPatient",
            patient_lookup_body=dict(DEFAULT_LOOKUP_BODY),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            result = await resolve_patient_by_name(client, settings, "yx")
        assert result == {"found": True, "patient_id": "55", "name": "yx"}
        assert seen["query"] == {}
        assert seen["body"] == DEFAULT_LOOKUP_BODY

    asyncio.run(check())


def test_resolve_patient_by_name_http_error_is_unavailable():
    async def check():
        def handler(request):
            return httpx.Response(503, json={"message": "busy"})

        settings = AppTestSettings(
            patient_lookup_url="http://lookup.test/api/getAllPatient",
            patient_lookup_body=dict(DEFAULT_LOOKUP_BODY),
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(Exception):
                await resolve_patient_by_name(client, settings, "yx")

    asyncio.run(check())


# --------------------------------------------------------------------------- #
# 3. 门控放宽：lookup_patient_id 让医生免就诊授权查患者
# --------------------------------------------------------------------------- #


def _clinician_scope(**kw):
    return TrustedScope("tenant", "doctor-1", role="clinician", **kw)


def test_can_read_patient_with_lookup_id_without_grant():
    scope = _clinician_scope(lookup_patient_id="123")
    assert can_read_patient(scope) is True
    assert can_read_patient(_clinician_scope()) is False


def test_clinician_payload_uses_project_user_id_on_lookup_path():
    scope = _clinician_scope(lookup_patient_id="123")
    payload = clinician_patient_payload(scope, {})
    ident = payload["system_context"]["patient_identity"]
    assert ident == {"type": "project_user_id", "value": "123"}


def test_clinician_payload_requires_target_when_no_grant_no_lookup():
    scope = _clinician_scope()
    with pytest.raises(DomainError):
        clinician_patient_payload(scope, {})


def test_validate_envelope_lookup_path_skips_grant_ref_check():
    scope = _clinician_scope(lookup_patient_id="123", data_scope="all_tenants")
    body = {
        "tool_name": "get_patient_profile",
        "contract_version": "2.0.0",
        "status": "success",
        "query_scope": {"effective": "all_tenants", "scope_fingerprint": "fp"},
        "data": {"patient_ref": "some-other-ref"},
    }
    validate_clinician_patient_envelope(scope, "get_patient_profile", body)


# --------------------------------------------------------------------------- #
# 4. invoke_tool 端到端：命中写 scope，未命中不改 scope 且不发 webapi
# --------------------------------------------------------------------------- #


def test_invoke_tool_hit_sets_lookup_patient_id(monkeypatch):
    import meta_agent.agent.tools as tools_mod

    async def fake(client, settings, name):
        return {"found": True, "patient_id": "123", "name": name}

    monkeypatch.setattr(tools_mod, "resolve_patient_by_name", fake)

    async def check():
        async with runtime() as (c, backend):
            ctx = context(c, query="查 yx 的信息", scope=_clinician_scope())
            out = await invoke_tool(ctx, "search_patient_by_name", {"name": "yx"})
            assert ctx.scope.lookup_patient_id == "123"
            assert out["status"] == "succeeded"
            assert out["data"]["found"] is True
            assert out["data"]["patient_id"] == "123"

    asyncio.run(check())


def test_invoke_tool_miss_keeps_scope_and_no_webapi(monkeypatch):
    import meta_agent.agent.tools as tools_mod

    called = {}

    async def fake(client, settings, name):
        called["name"] = name
        return {"found": False, "name": name, "reason": "not_found"}

    monkeypatch.setattr(tools_mod, "resolve_patient_by_name", fake)

    async def check():
        async with runtime() as (c, backend):
            ctx = context(c, query="查 nobody 的信息", scope=_clinician_scope())
            out = await invoke_tool(ctx, "search_patient_by_name", {"name": "nobody"})
            assert called["name"] == "nobody"
            assert ctx.scope.lookup_patient_id == ""
            assert out["data"]["found"] is False
            assert "未找到" in out["patient_message"]
            assert backend.calls == []

    asyncio.run(check())
