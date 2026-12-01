"""
创建日期：2026-11-26
文件功能：验证历史报告的消息绑定、图片读取和地址转换。
"""

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from meta_agent.application.report_history import historical_images, read_history_image, report_turn
from meta_agent.tools.ai_webapi import normalize_artifact_url

REF = "irego_scope_v2_" + "a" * 64
GRANT = "patient_artifact_v2.payload." + "b" * 43
BASE = "http://lan:15043/aiwebapi/ai/patients/report-artifacts/" + REF + "/content"
DIRECT = BASE.replace("/aiwebapi/", "/api/")


def test_saved_and_legacy_turns_read_by_ref_in_the_original_message():
    text = "[Cweb]" + BASE + "?access_grant=" + GRANT + "\n[web]https://front/chat"
    turn = report_turn("question", text, 100)
    assert GRANT not in turn["assistant"]
    rows = [{"id": "c:1", "answer": turn["assistant"], "report_bindings": turn["report_bindings"]}, {"id": "c:2", "answer": text}]
    client = SimpleNamespace(read_report_image=AsyncMock(return_value=b"png"))
    scope = object()
    for i in ("c:1", "c:2"):
        assert asyncio.run(read_history_image(rows, REF, i, scope, client, "c")) == b"png"
    assert asyncio.run(read_history_image(rows, REF, "wrong-id", scope, client, "c")) is None
    client.read_report_image.assert_awaited_with(REF, GRANT, scope, "c")
    historical_images(rows, lambda u: normalize_artifact_url(SimpleNamespace(), u))
    assert [row["answer"] for row in rows] == ["[Cweb]" + DIRECT + "\n[web]https://front/chat"] * 2
    assert all(row["report_artifacts"] == [REF] and "report_bindings" not in row for row in rows)


def test_15043_direct_and_proxy_prefixes():
    settings = SimpleNamespace(ai_webapi_artifact_path_prefix="aiwebapi")
    assert normalize_artifact_url(settings, BASE) == DIRECT
    assert normalize_artifact_url(settings, DIRECT + "?access_grant=old") == DIRECT + "?access_grant=old"
    assert normalize_artifact_url(settings, DIRECT.replace(":15043", ":9443")) == BASE.replace(":15043", ":9443")


def test_assessment_report_url_is_readable_from_a_non_15043_origin():
    """Assessment shares the IReGo artifact ref, but its PublicBaseUrl may be
    localhost/LAN rather than the production 15043 proxy. The history relay
    must keep the original grant server-side and expose a stable ref."""
    ref = "irego_scope_v2_" + "c" * 64
    grant = "patient_artifact_v2.assessment." + "d" * 43
    local = (
        "http://10.98.219.185:5043/api/ai/patients/report-artifacts/"
        f"{ref}/content?access_grant={grant}"
    )
    turn = report_turn("生成量表报表", "[Cweb]" + local, 100)
    assert grant not in turn["assistant"]
    assert turn["report_bindings"] == {ref: grant}

    rows = [{"id": "c:1", "conversation_id": "c", "answer": turn["assistant"],
             "report_bindings": turn["report_bindings"]}]

    client = SimpleNamespace(read_report_image=AsyncMock(return_value=b"png"))
    scope = object()
    assert asyncio.run(read_history_image(rows, ref, "c:1", scope, client, "c")) == b"png"
    client.read_report_image.assert_awaited_once_with(ref, grant, scope, "c")

    historical_images(rows, lambda url: url)
    assert rows[0]["answer"] == (
        "[Cweb]http://10.98.219.185:5043/api/ai/patients/report-artifacts/"
        f"{ref}/content"
    )
    assert rows[0]["report_artifacts"] == [ref]


def test_chatpage_adapter_matches_assessment_urls_on_any_host():
    """The browser adapter must not pin 192.168.8.160:15043: assessment was
    verified against a LAN/localhost PublicBaseUrl and silently fell back to
    the five-minute grant when the host did not match."""
    path = Path(__file__).resolve().parents[1] / "scripts" / "chatpage" / "report-history.js"
    line = next(line for line in path.read_text(encoding="utf-8").splitlines()
                if "const images =" in line)
    pattern = line.split("const images = /", 1)[1].rsplit("/g;", 1)[0]
    assert "192.168.8.160:15043" not in pattern

    regex = re.compile(pattern)
    ref = "irego_scope_v2_" + "e" * 64
    grant = "patient_artifact_v2.assessment." + "f" * 43
    path = f"/ai/patients/report-artifacts/{ref}/content?access_grant={grant}"
    urls = (
        f"http://10.98.219.185:5043/api{path}",
        f"http://127.0.0.1:15044/api{path}",
        f"http://192.168.8.160:15043/aiwebapi{path}",
        f"https://reports.example.test/api{path}",
    )
    for url in urls:
        match = regex.search(url)
        assert match is not None, url
        assert match.group(1) == ref
