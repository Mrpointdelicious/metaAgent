"""
创建日期：2026-11-30
文件功能：验证报告 URL 被改写为匿名长期链接，且前端能直接渲染、历史不误判过期。
"""

import re
from pathlib import Path
from types import SimpleNamespace

from meta_agent.domains.irego import IReGoWorkflow
from meta_agent.domains.rehab import long_lived_report_url
from meta_agent.infrastructure.repository import EvidenceEnvelope
from meta_agent.tools.ai_webapi import normalize_artifact_url

REF = "irego_scope_v2_" + "a" * 64
ORIGIN = "http://192.168.8.160:15043"


def _short_url(path_prefix: str = "/api") -> str:
    return (
        f"{ORIGIN}{path_prefix}/ai/patients/report-artifacts/{REF}/content"
        "?access_grant=patient_artifact_v2.payload.signature"
    )


def test_rewrite_direct_and_proxy_prefixes():
    """反代前缀原样保留，只把 ai/patients/report-artifacts 换成 ai/shared-reports。
    正式服 /aiwebapi 前缀不得拼成 /aiwebapi/api/...（双 api 会 404）。"""
    for path_prefix, expected_prefix in (
        ("/api", "/api"),
        ("", "/api"),
        ("/aiwebapi", "/aiwebapi"),
    ):
        url = long_lived_report_url(_short_url(path_prefix), REF)
        assert url == (
            f"{ORIGIN}{expected_prefix}/ai/shared-reports/{REF}/content"
            "?access_grant=longterm"
        ), url
        assert "/report-artifacts/" not in url
        assert url.endswith("?access_grant=longterm")


def test_production_domain_proxy_prefix():
    """正式服：WebApi 生成 /aiwebapi/ai/patients/report-artifacts，长期链接必须
    命中 /aiwebapi/ai/shared-reports（现有 nginx /aiwebapi/ -> /api/ 规则）。"""
    prod = (
        "http://www.ga-robot.com/aiwebapi/ai/patients/report-artifacts/"
        f"{REF}/content?access_grant=patient_artifact_v2.payload.signature"
    )
    url = long_lived_report_url(prod, REF)
    assert url == (
        f"http://www.ga-robot.com/aiwebapi/ai/shared-reports/{REF}/content"
        "?access_grant=longterm"
    ), url


def test_rewrite_preserves_only_host_and_drops_old_grant():
    url = long_lived_report_url(_short_url(), REF)
    assert "patient_artifact_v2.payload.signature" not in url
    assert url.startswith(ORIGIN + "/")


def test_artifact_projection_uses_long_lived_url_and_no_expiry():
    """IReGoWorkflow._artifact 的投影必须是长期链接且 expires_at 为空。"""
    payload = {
        "status": "available",
        "data": {
            "artifact_ref": REF,
            "image_url": _short_url(),
            "expires_at": "2026-11-30T06:00:00+00:00",
        },
    }
    evidence = SimpleNamespace(payload=payload, evidence_id="ev:1")
    artifact = IReGoWorkflow._artifact(evidence)
    assert artifact["artifact_ref"] == REF
    assert artifact["url"] == f"{ORIGIN}/api/ai/shared-reports/{REF}/content?access_grant=longterm"
    assert artifact["expires_at"] is None
    assert artifact["evidence_id"] == "ev:1"


def test_normalize_keeps_shared_link_without_prefix_configured():
    """当前线上未配置反代前缀；normalize 必须原样保留共享链接（含 grant 占位）。"""
    url = long_lived_report_url(_short_url(), REF)
    assert normalize_artifact_url(SimpleNamespace(ai_webapi_artifact_path_prefix=""), url) == url


def test_aweb_webimage_treats_shared_link_as_direct_renderable():
    """AIweb WebImage 靠 access_grant= 判定可直连；新 URL 必须命中该分支，
    否则会走后端回源并在历史里显示「报告图片已过期」。"""
    url = long_lived_report_url(_short_url(), REF)
    assert re.search(r"(?:^|[?&])access_grant=", url) is not None


def test_chatpage_and_aweb_ref_regexes_do_not_block_direct_render():
    """chatPage 的 images 正则只匹配旧 report-artifacts 路径；新 URL 不匹配时应回退
    到 <img src=src> 直连。此处锁定两个正则的现状，避免改动后新 URL 被误判为需回源。"""
    chatpage = (
        Path(__file__).resolve().parents[1]
        / "scripts"
        / "chatpage"
        / "report-history.js"
    )
    line = next(
        line for line in chatpage.read_text(encoding="utf-8").splitlines()
        if "const images =" in line
    )
    pattern = line.split("const images = /", 1)[1].rsplit("/g;", 1)[0]
    url = long_lived_report_url(_short_url(), REF)
    assert re.search(pattern, url) is None, "chatPage 不应把共享链接当作需回源的旧 URL"

    aweb = Path(__file__).resolve().parents[2] / "AIweb" / "src" / "components" / "ParseParams.jsx"
    if aweb.exists():
        source = aweb.read_text(encoding="utf-8")
        assert "report-artifacts" in source  # 解析 ref 仍只认旧路径
        assert "access_grant=" in source  # 直连判定仍靠 grant 占位
