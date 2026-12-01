"""
创建日期：2026-10-21
文件功能：验证第二个前端 Bearer Token 映射客户端身份，并按客户端排除工具（去挂号）。
"""

import asyncio
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from meta_agent.agent.tools import tool_allowed
from meta_agent.api.security import ClientIdentity, require_service_identity
from meta_agent.orchestration.identity import TrustedScope
from meta_agent.orchestration.resources import ResourceGrant
from tests.helpers.settings import AppTestSettings


def _request(token: str | None, settings) -> Request:
    headers = [(b"authorization", f"Bearer {token}".encode())] if token else []
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/v1/chat-messages",
        "headers": headers,
        "query_string": b"",
        "server": ("testserver", 80),
        "client": ("testclient", 50000),
        "scheme": "http",
        "app": SimpleNamespace(state=SimpleNamespace(container=SimpleNamespace(settings=settings))),
    }
    return Request(scope)


def test_require_service_identity_maps_tokens_to_clients():
    settings = AppTestSettings(
        service_bearer_token="primary-token",
        service_bearer_token_secondary="secondary-token",
    )
    primary = asyncio.run(require_service_identity(_request("primary-token", settings)))
    assert primary.name == "primary"
    assert primary.excluded_tools == frozenset()

    secondary = asyncio.run(require_service_identity(_request("secondary-token", settings)))
    assert secondary.name == "secondary"
    assert secondary.excluded_tools == frozenset({"search_doctors"})


def test_require_service_identity_rejects_unknown_token():
    settings = AppTestSettings(
        service_bearer_token="primary-token",
        service_bearer_token_secondary="secondary-token",
    )
    with pytest.raises(HTTPException) as exc:
        asyncio.run(require_service_identity(_request("unknown-token", settings)))
    assert exc.value.status_code == 401


def _ctx(client: ClientIdentity) -> SimpleNamespace:
    return SimpleNamespace(
        client=client,
        settings=SimpleNamespace(
            iretour_reports_enabled=False,
            scene_enabled=True,
            scene_actions_enabled=False,
            doctors_enabled=True,
            knowledge_backend="maxkb",
            # AppTestSettings 隔离 .env，需显式模拟测试服已开启的开放口径。
            hospital_ops_open_to_all_roles=True,
        ),
        scope=SimpleNamespace(has_patient=True, role="patient"),
        record=SimpleNamespace(raw_inputs={}),
    )


def test_tool_allowed_excludes_search_doctors_only_for_secondary():
    secondary = _ctx(ClientIdentity("secondary", frozenset({"search_doctors"})))
    assert tool_allowed(secondary, "search_doctors") is False
    # 其余工具组不受影响。
    assert tool_allowed(secondary, "search_knowledge") is True
    assert tool_allowed(secondary, "get_patient_profile") is True

    primary = _ctx(ClientIdentity("primary"))
    assert tool_allowed(primary, "search_doctors") is True


def test_hospital_ops_open_to_patient_by_default():
    """产品口径：患者也能查运营数据，机构目录与运营查询必须同时放行。"""
    ctx = _ctx(ClientIdentity("primary"))
    assert ctx.scope.role == "patient"
    assert tool_allowed(ctx, "query_hospital_operations") is True
    assert tool_allowed(ctx, "query_hospital_directory") is True


def test_hospital_ops_can_be_restricted_to_operator():
    """回滚开关：关闭后恢复仅 operator 可见。"""
    ctx = _ctx(ClientIdentity("primary"))
    ctx.settings.hospital_ops_open_to_all_roles = False
    assert tool_allowed(ctx, "query_hospital_operations") is False
    assert tool_allowed(ctx, "query_hospital_directory") is False

    # 运营角色只能由 backoffice 接入方使用，且必须携带机构资源授权。
    grant = ResourceGrant(
        tenant_id="tenant",
        user="actor",
        role="operator",
        client_id="backoffice",
        expires_at=int(time.time()) + 3600,
        capabilities=frozenset({"hospital.directory", "hospital.metrics"}),
        hospital_id=1,
        sections=frozenset({"all"}),
    )
    ctx.client = ClientIdentity("backoffice")
    ctx.scope = TrustedScope(
        tenant_id="tenant",
        end_user_id="actor",
        role="operator",
        client_id="backoffice",
        current_business_id=1,
        resource_grant=grant,
    )
    assert tool_allowed(ctx, "query_hospital_operations") is True
    assert tool_allowed(ctx, "query_hospital_directory") is True
