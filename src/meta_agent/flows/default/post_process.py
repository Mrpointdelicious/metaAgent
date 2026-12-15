"""
创建日期：2026-10-10
文件功能：默认分支的后处理——把 agent 答复 + 工具结果编译成给前端的协议。

旧协议继续使用 answer。结构化输出与历史展示读取独立视图，避免解析模型文字生成操作。
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from meta_agent.adapters.chat_content import sanitize_display_text
from meta_agent.archive.model import answer_version
from meta_agent.contracts import AnswerView, ReportLinks
from meta_agent.domains.chat_history import build as build_chat_history_url
from meta_agent.domains.hospital import render_hospital_markdown
from meta_agent.orchestration.capabilities import patient_history_restricted
from meta_agent.tools.ai_webapi import normalize_artifact_url

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from meta_agent.application.context import RunContext


# 生成报表的工具：命中后把报告图片链接前置为 [Cweb]，并用品读短句覆盖 LLM 长答复。
REPORT_TOOLS = {
    "generate_irego_single_session_report",
    "generate_irego_longitudinal_report",
    "generate_iretour_single_session_report",
    "generate_iretour_longitudinal_report",
    "generate_irecog_single_session_report",
    "generate_irecog_longitudinal_report",
    "generate_assessment_single_report",
    "generate_assessment_longitudinal_report",
}


def _report_message(tool: str) -> str:
    if "longitudinal" in tool:
        return "连续训练趋势报告已生成，请查看下方图片。"
    return "单次训练报告已生成，请查看下方图片。"


def _public_artifact_url(ctx: RunContext, url: str) -> str:
    """把后端返回的制品 URL 重写到公开反代前缀；未配置前缀时原样返回。"""
    settings = getattr(ctx, "settings", None)
    if settings is None:
        return url
    return normalize_artifact_url(settings, url)


def _web_page_url(ctx: RunContext) -> str:
    """受限患者只能打开已授权报告，不附加聊天历史入口。"""
    if patient_history_restricted(ctx):
        return ""
    out = build_chat_history_url(
        str(getattr(ctx.scope, "end_user_id", "") or ""),
        str(getattr(ctx.scope, "space_id", "") or ""),
        role=getattr(ctx.scope, "role", "patient"),
    )
    return out.get("legacy_web") or ""


def post_process(
    ctx: RunContext,
    answer: str | None,
    collected: list[dict[str, Any]],
    include_timestamp: bool = True,
) -> dict[str, Any]:
    results = getattr(ctx.record, "results", None) or {}
    rules = []
    restricted = patient_history_restricted(ctx)
    history = next(
        (
            item
            for item in collected
            if not restricted
            and item.get("tool") == "open_chat_history"
            and item.get("status") == "succeeded"
            and (item.get("raw") or {}).get("legacy_web")
            and (item.get("raw") or {}).get("web_url")
        ),
        None,
    )
    command = ""
    if history:
        rules.append("open_history")
        raw = history["raw"]
        command = raw["legacy_web"]
        if not any(
            item.get("tool") not in {"open_chat_history", "get_patient_profile"}
            and item.get("status") in {"succeeded", "partial"}
            for item in collected
        ):
            answer = raw.get("patient_message") or answer
            rules.append("history_only")

    # 旧格式采用第一份报告和首张运营表。新格式按制品 ID 收集全部已核验的结果。
    links: dict[str, ReportLinks] = {}
    tables: list[str] = []
    first_report = first_hospital = None
    for item in collected:
        tool = item.get("tool")
        hospital = tool == "query_hospital_operations"
        if (not hospital and tool not in REPORT_TOOLS) or item.get("status") not in {
            "succeeded",
            "partial",
        }:
            continue
        if hospital:
            rendered = render_hospital_markdown(item.get("raw") or {})
            if rendered:
                tables.append(rendered)
        task = results.get(item.get("task_id"))
        if not item.get("task_id"):
            task = next(
                (
                    r
                    for r in results.values()
                    if r.outputs.get("tool_name") == tool and r.status in {"succeeded", "partial"}
                ),
                None,
            )
        if (
            task is None
            or task.status not in {"succeeded", "partial"}
            or task.outputs.get("tool_name") != tool
        ):
            continue
        artifact = task.outputs.get("artifact") or {}
        url = str(artifact.get("url") or "").strip()
        if not url:
            continue
        display_url = _public_artifact_url(ctx, url)
        page_url = _web_page_url(ctx).removeprefix("[web]")
        if ref := artifact.get("artifact_ref"):
            links[ref] = ReportLinks(display_url=display_url, page_url=page_url or None)
        if hospital:
            first_hospital = first_hospital or (display_url, page_url)
        elif not first_report:
            first_report = (display_url, page_url)
            answer = _report_message(tool)
            rules.append("report_notice")

    cweb = web = ""
    if first_hospital or first_report:
        display_url, page_url = first_hospital or first_report
        cweb = "[Cweb]" + display_url
        web = "[web]" + page_url if page_url else ""
    if tables:
        answer = tables[0]
        rules.append("hospital_table")
    # 时间戳作为独立 message 分段下发：前置 [timestamp=…] 进 answer，由 DifyEventAdapter 的
    # split_answer_segments 拆成单独 message（如 "[timestamp=150.26]" + "[Answer:]…"）。
    # 问诊分支由调用方传 include_timestamp=False 关闭。
    timestamp = ""
    if include_timestamp:
        raw_ts = (ctx.record.raw_inputs or {}).get("timestamp")
        timestamp = str(raw_ts).strip() if raw_ts not in (None, "") else ""
    timestamp_prefix = (
        "[timestamp=" + timestamp + "]"
        if re.fullmatch(r"\d{1,20}(?:\.\d{1,9})?", timestamp)
        else ""
    )
    result = {
        # 最终文本 = [timestamp]时间戳 + 指令命令 + [Cweb]报告图 + [web]页面 + [Answer:]答复，
        # 如 "[timestamp=150.26][Answer:]查到了…"。
        "answer": timestamp_prefix + command + cweb + web + "[Answer:]" + (answer or ""),
        "view": AnswerView(
            text=(
                "运营数据已整理，请查看下方表格。"
                if tables
                else sanitize_display_text(answer or "")
            ),
            input_timestamp=timestamp if timestamp_prefix else None,
            report_links=links,
            table_markdown="\n\n".join(tables) or None,
            open_history_task_id=history.get("task_id") if history else None,
        ),
        "command": command,
        "timestamp": timestamp,
        "Cweb": cweb,
        "web": web,
        "query_context": "",
        "evidence_count": str(len(collected)),
    }
    answer_version(
        "post_process",
        result["answer"],
        structured=result["view"],
        rule_ids=rules,
        artifact_refs=list(links),
    )
    logger.info(
        "final answer",
        extra={
            "run_id": getattr(ctx.record, "run_id", ""),
            "event_type": "answer",
            "fields": {"answer_length": len(result["answer"])},
        },
    )
    return result
