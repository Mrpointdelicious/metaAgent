"""
创建日期：2026-10-27
更新：对齐 MaxKB live 检索契约（登录 → 实时列库 → hit_test）。
文件功能：验证MaxKB原生API直连、可信医院范围、发布原文和调用预算。
"""

import asyncio
import hashlib
import json

import httpx
import pytest
from pydantic import ValidationError

from meta_agent.config import Settings
from meta_agent.context.budget import estimate_tokens
from meta_agent.integrations.knowledge import (
    KnowledgeAccessDenied,
    KnowledgeContractError,
    KnowledgeSourceConfig,
    search,
    tool_schema,
)

KB = "11111111-1111-4111-8111-111111111111"
DOC = "22222222-2222-4222-8222-222222222222"
PARAGRAPH = "33333333-3333-4333-8333-333333333333"
SPACE = "医院A"
SPACE_B = "d23735f8-9ad9-4546-9093-685b1b14592c"
SHORT_B = "d23735f8"
TEXT = "电脑端按空格键跳跃，按 Shift 键奔跑。"
DOC_CODE = "abcdef12"  # document_name 中的 __<hex>__ 片段
# 库名格式：<归属标志>｜<类型>｜<载体>｜<角色>
LIBRARY = f"{SPACE}｜操作说明｜MaxKB｜operator"
MULTI_LIBRARY = f"{SPACE},{SHORT_B}｜操作说明｜MaxKB｜operator"


@pytest.fixture
def source_data(monkeypatch):
    # live 模式不再读取 catalog 快照；凭据仍来自可信环境变量。
    monkeypatch.setenv("MAXKB_TEST_USER", "native-user")
    monkeypatch.setenv("MAXKB_TEST_PASSWORD", "native-password")
    return {
        "id": "maxkb",
        "description": "原生MaxKB知识源",
        "protocol": "maxkb",
        "url": "http://maxkb.test:18081/admin/api",
        "domains": ["help"],
        "scoped_domains": ["help"],
        "roles": ["operator"],
        "maxkb": {
            "username_env": "MAXKB_TEST_USER",
            "password_env": "MAXKB_TEST_PASSWORD",
            "allowed_space_ids": [SPACE, SPACE_B],
            "owner_aliases": {SHORT_B: SPACE_B},
        },
    }


def mock_native(monkeypatch, *, mode="ok", libraries=None):
    """模拟 live 链路：登录、列库、hit_test；任何额外调用都视为违规。"""
    seen = []

    def handle(request):
        seen.append(request)
        assert request.url.host == "maxkb.test" and request.url.port == 18081
        assert "bridge" not in str(request.url) and "adapter" not in str(request.url)
        if request.url.path.endswith("/user/login"):
            assert request.method == "POST"
            assert json.loads(request.content) == {
                "username": "native-user",
                "password": "native-password",
            }
            return httpx.Response(200, json={"code": 200, "data": {"token": "native-session"}})
        assert request.headers["Authorization"] == "Bearer native-session"
        if request.method == "GET" and request.url.path.endswith("/workspace/default/knowledge"):
            names = libraries if libraries is not None else [LIBRARY]
            return httpx.Response(
                200,
                json={"code": 200, "data": [{"id": KB, "name": name} for name in names]},
            )
        if request.method == "POST" and request.url.path.endswith("/hit_test"):
            assert json.loads(request.content) == {
                "query_text": "电脑端如何跳跃？",
                "top_number": 24,
                "similarity": 0,
                "search_mode": "blend",
            }
            if mode == "provider_failure":
                return httpx.Response(
                    200, json={"code": 500, "message": "do-not-log-provider-secret"}
                )
            if mode == "timeout":
                raise httpx.ReadTimeout("timeout")
            rows = (
                []
                if mode == "empty"
                else [
                    {
                        "id": PARAGRAPH,
                        "knowledge_id": KB,
                        "document_id": DOC,
                        "document_name": f"操作说明__{DOC_CODE}__",
                        "is_active": mode != "disabled",
                        "content": "changed text" if mode == "changed" else TEXT,
                        "comprehensive_score": 0.9,
                        "title": "键盘操作",
                    }
                ]
            )
            return httpx.Response(200, json={"code": 200, "data": rows})
        pytest.fail(f"unexpected native request: {request.method} {request.url}")

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "meta_agent.integrations.maxkb_native.httpx.AsyncClient",
        lambda **kwargs: original(**kwargs, transport=httpx.MockTransport(handle)),
    )
    return seen


def invoke(data, *, role=None, **changes):
    payload = {
        "query": "电脑端如何跳跃？",
        "domain": "help",
        "scope": {"space_id": SPACE},
        "limits": {"max_context_tokens": 4000},
    }
    payload.update(changes)
    return asyncio.run(
        search(
            KnowledgeSourceConfig(**data),
            payload,
            request_id="native-probe",
            max_bytes=4096,
            role=role,
        )
    )


def test_calls_native_maxkb_only_and_preserves_sources(source_data, monkeypatch):
    seen = mock_native(monkeypatch)
    value = invoke(source_data)
    revision = hashlib.sha256(TEXT.encode("utf-8")).hexdigest()[:12]
    assert value["status"] == "ok" and TEXT in value["context"]
    assert value["sources"][0]["ref"] == (
        f"{DOC_CODE}@v-{revision}#c-{PARAGRAPH.replace('-', '')}"
    )
    assert "键盘操作" in value["sources"][0]["locator"]
    assert "PDF 物理页" not in value["sources"][0]["locator"]
    # live 契约：登录 → 列库 → hit_test，无 document/paragraph 回查。
    assert [r.method for r in seen] == ["POST", "GET", "POST"]
    assert seen[0].url.path.endswith("/user/login")
    assert seen[1].url.path.endswith("/workspace/default/knowledge")
    assert seen[2].url.path.endswith(f"/knowledge/{KB}/hit_test")
    assert "native-password" not in str(value) and "native-session" not in str(value)
    assert tool_schema([KnowledgeSourceConfig(**source_data)])["properties"]["source"]["enum"] == [
        "maxkb"
    ]


@pytest.mark.parametrize("space", [None, "另一家医院"])
def test_scope_denial_happens_before_login(source_data, monkeypatch, space):
    seen = mock_native(monkeypatch)
    with pytest.raises(KnowledgeAccessDenied):
        invoke(source_data, scope={} if space is None else {"space_id": space})
    assert not seen


def test_multi_space_tenant_reads_the_same_knowledge(source_data, monkeypatch):
    # 库名首段的短标志通过 owner_aliases 解析为完整 spaceid。
    seen = mock_native(monkeypatch, libraries=[MULTI_LIBRARY])
    value = invoke(source_data, scope={"space_id": SPACE_B})
    assert value["status"] == "ok" and TEXT in value["context"]
    assert len(seen) == 3


def test_space_allowed_but_no_visible_library_yields_no_evidence(source_data, monkeypatch):
    """白名单放行但 live 库列表中无该 space 归属的库时，不得发 hit_test。"""
    seen = mock_native(monkeypatch)
    data = {
        **source_data,
        "maxkb": {
            **source_data["maxkb"],
            "allowed_space_ids": [SPACE, SPACE_B, "未登记院区"],
        },
    }
    value = invoke(data, scope={"space_id": "未登记院区"})
    assert value["status"] == "no_evidence" and not value["sources"]
    assert [r.url.path.endswith("/hit_test") for r in seen] == [False, False]


def test_live_retrieval_does_not_read_local_catalog(source_data, monkeypatch):
    """live 模式不依赖本地快照：伪造 catalog 配置仍必须从 MaxKB 实时取证。"""
    seen = mock_native(monkeypatch)
    data = {
        **source_data,
        "maxkb": {
            **source_data["maxkb"],
            "catalog_path": "does-not-exist.json",
            "catalog_sha256": "0" * 64,
        },
    }
    value = invoke(data)
    assert value["status"] == "ok" and TEXT in value["context"]
    assert len(seen) == 3


def test_errors_do_not_become_empty_evidence_or_expose_provider_details(source_data, monkeypatch):
    mock_native(monkeypatch, mode="provider_failure")
    with pytest.raises(KnowledgeContractError) as error:
        invoke(source_data)
    assert "do-not-log" not in str(error.value)


def test_changed_content_yields_fresh_verifiable_reference(source_data, monkeypatch):
    """live 取证的内容变化是合法的：引用中的版本哈希必须随正文更新。"""
    mock_native(monkeypatch, mode="changed")
    value = invoke(source_data)
    revision = hashlib.sha256("changed text".encode("utf-8")).hexdigest()[:12]
    assert value["status"] == "ok"
    assert value["sources"][0]["ref"].startswith(f"{DOC_CODE}@v-{revision}#")


@pytest.mark.parametrize("mode", ["disabled", "empty"])
def test_disabled_or_missing_native_evidence_is_not_returned(source_data, monkeypatch, mode):
    mock_native(monkeypatch, mode=mode)
    value = invoke(source_data)
    assert value["status"] == "no_evidence" and not value["sources"] and not value["context"]


def test_native_timeout_is_not_retried(source_data, monkeypatch):
    seen = mock_native(monkeypatch, mode="timeout")
    with pytest.raises(httpx.ReadTimeout):
        invoke(source_data)
    assert [r.method for r in seen] == ["POST", "GET", "POST"]


def test_small_budget_is_enforced(source_data, monkeypatch):
    mock_native(monkeypatch)
    value = invoke(source_data, limits={"max_context_tokens": 128})
    assert value["status"] in {"partial", "no_evidence"} and value["gaps"]
    assert estimate_tokens({"context": value["context"], "sources": value["sources"]}) <= 128


def test_catalog_role_filters_libraries(source_data, monkeypatch):
    """catalog_role 为 patient 时，operator-only 的库不得进入 hit_test。"""
    seen = mock_native(monkeypatch)
    data = {**source_data, "roles": ["operator", "patient"]}
    value = invoke(data, role="patient")
    assert value["status"] == "no_evidence" and not value["sources"]
    assert [r.url.path.endswith("/hit_test") for r in seen] == [False, False]


def test_native_credentials_can_be_configured_in_dotenv(source_data, tmp_path, monkeypatch):
    monkeypatch.delenv("MAXKB_TEST_USER")
    monkeypatch.delenv("MAXKB_TEST_PASSWORD")
    p = tmp_path / ".env"
    p.write_text(
        "META_AGENT__KNOWLEDGE_SOURCES="
        + json.dumps([source_data])
        + "\nMAXKB_TEST_USER=file-user\nMAXKB_TEST_PASSWORD=file-password\n",
        encoding="utf-8",
    )
    settings = Settings(_env_file=p)
    assert settings.knowledge_sources[0].maxkb.credentials() == ("file-user", "file-password")
    monkeypatch.setenv("MAXKB_TEST_PASSWORD", "process-password")
    assert Settings(_env_file=p).knowledge_sources[0].maxkb.credentials() == (
        "file-user",
        "process-password",
    )


def test_native_provider_requires_explicit_configuration_and_scope(source_data):
    with pytest.raises(ValidationError):
        KnowledgeSourceConfig(**{**source_data, "maxkb": None})
    with pytest.raises(ValidationError):
        KnowledgeSourceConfig(**{**source_data, "scoped_domains": []})
