"""
创建日期：2026-10-10
文件功能：默认分支的后处理——把 agent 答复 + 工具结果编译成给前端的协议。

TODO（你在这里接 Dify 里 main() 的逻辑）：
    post_process(ctx, answer, collected) -> dict
      - answer    ~ 原 main() 的 arg1（agent 答复文本）
      - collected ~ 原 main() 的 agent_trace（工具调用 + 原始契约），
                    由 meta_agent.agent.results.collect_agent_results 产出
    返回 dict 的 answer 字段（如 "[Answer:]..."）会被作为 answer_part.text
    下发给前端；dict 里其余字段（command/Cweb/web/...）当前不随事件下发。

    字段对照你 main() 的返回：
      answer / command / Cweb / web / query_context / evidence_count
      / command_1..command_5 / timestamp

    移植注意（已确认）：
      - 工具名映射：KINDS 里的 504 工具名要换成 MetaAgent 工具名；
      - 契约格式：collected[].raw 直接是新后端契约，无需再拆 504-compact-v1 信封。
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from meta_agent.agent.report_delivery import REPORT_TOOLS, report_notice, report_task
from meta_agent.archive.model import answer_version
from meta_agent.archive.trace import capture
from meta_agent.domains.chat_history import build as build_chat_history_url
from meta_agent.domains.hospital import render_hospital_markdown
from meta_agent.tools.ai_webapi import normalize_artifact_url

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from meta_agent.application.context import RunContext


def _public_artifact_url(ctx: RunContext, url: str) -> str:
    """把后端返回的制品 URL 重写到公开反代前缀；未配置前缀时原样返回。"""
    settings = getattr(ctx, "settings", None)
    if settings is None:
        return url
    return normalize_artifact_url(settings, url)


def _web_page_url(ctx: RunContext) -> str:
    """生成报表时与 [Cweb] 成对输出的 [web] 页面地址。

    有 [Cweb] 就必须有 [web]；地址与「打开历史对话记录」完全一致（复用同一个
    chat_history.build），保证两个入口拼出的 user/space 链接不漂移。
    """
    if getattr(ctx.scope, "role", None) == "patient" and getattr(
        getattr(ctx, "settings", None), "patient_history_restricted", True
    ):
        return ""
    out = build_chat_history_url(
        str(getattr(ctx.scope, "end_user_id", "") or ""),
        str(getattr(ctx.scope, "space_id", "") or ""),
    )
    return out.get("legacy_web") or ""


def post_process(
    ctx: RunContext,
    answer: str | None,
    collected: list[dict[str, Any]],
    include_timestamp: bool = True,
) -> dict[str, Any]:
    # TODO: 替换成你 Dify 里 main() 的完整逻辑（下面先把指令命令前置到答复前）。
    # 场景/医生指令段（[ScenePoint:]/[DoctorRecommend:]）已在工具返回时作为独立 message
    # 实时下发（见 agent.tools.invoke_tool），此处不再拼进最终答复。
    original_answer = answer
    rules = []
    command = ""
    if not command:
        # 打开历史对话记录：legacy_web 即 "[web]<url>"，前置到答复前。
        # 单意图（本轮只成功打开了对话记录）时用工具固定短句覆盖答复，
        # 不采纳 LLM 可能拼出的网址/多余话术；
        # 多意图（还有其他成功的工具结果，如场景导航、知识检索）时保留 LLM
        # 答复，只前置 [web]，不能把其他意图的回答覆盖掉。
        history_item = next(
            (item for item in collected if item.get("tool") == "open_chat_history"),
            None,
        )
        if history_item is not None:
            raw = history_item.get("raw") or {}
            command = raw.get("legacy_web") or ""
            if command:
                rules.append("open_history")
                has_other_results = any(
                    item.get("tool") not in {"open_chat_history", "get_patient_profile"}
                    and item.get("status") in {"succeeded", "partial"}
                    for item in collected
                )
                if not has_other_results:
                    answer = raw.get("patient_message") or answer
                    rules.append("history_only")
    # 图和正文必须来自同一次校验通过的工具调用。联合交付时保留解读正文。
    cweb = ""
    web = ""
    patient_report = (
        report_task(ctx) if any(i.get("tool") in REPORT_TOOLS for i in collected) else None
    )
    if patient_report is not None:
        cweb = "[Cweb]" + _public_artifact_url(ctx, patient_report.outputs["artifact"]["url"])
        web = _web_page_url(ctx)
        if patient_report.outputs.get("interpretation_status"):
            rules.append("report_interpretation")
        else:
            # 普通患者的短提示已由工具收尾产生。医生等原有路径仍沿用固定提示。
            if ctx.scope.role != "patient" or not answer:
                answer = report_notice(patient_report.outputs["tool_name"])
            rules.append("report_notice")
    # 医院运营：用确定性表格渲染覆盖 LLM 自由答复（对齐 Dify render 代码节点）；
    # 报表图片前置为 [Cweb]、完整报告页为 [web]（有 [Cweb] 必须有 [web]），正文仍是表格。
    for item in collected:
        if patient_report is not None or item.get("tool") != "query_hospital_operations":
            continue
        if item.get("status") not in {"succeeded", "partial"}:
            continue
        raw = item.get("raw") or {}
        rendered = render_hospital_markdown(raw)
        if rendered:
            answer = rendered
            rules.append("hospital_table")
        verified = next(
            (
                r.outputs.get("artifact")
                for r in ctx.record.results.values()
                if r.outputs.get("tool_name") == "query_hospital_operations"
                and r.status in {"succeeded", "partial"}
            ),
            None,
        )
        report = (verified or {}).get("url")
        if report:
            cweb = "[Cweb]" + _public_artifact_url(ctx, report)
            web = _web_page_url(ctx)
        break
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
        "command": command,
        "timestamp": timestamp,
        "Cweb": cweb,
        "web": web,
        "query_context": "",
        "evidence_count": str(len(collected)),
    }
    if patient_report is not None and patient_report.outputs.get("interpretation_status"):
        status = patient_report.outputs["interpretation_status"]
        capture(
            "transform",
            stage="report_interpretation",
            task_id=patient_report.task_id,
            delivery="generate_and_interpret",
            status=status,
            answer_source="main_agent" if status == "succeeded" else "fallback",
            evidence_source="report_text",
            artifact_attached=bool(cweb),
            answer_preserved=answer == original_answer,
        )
    answer_version(
        "post_process",
        result["answer"],
        rule_ids=rules,
    )
    logger.info(
        "final answer",
        extra={
            "run_id": getattr(ctx.record, "run_id", ""),
            "event_type": "answer",
            "fields": {
                "client": getattr(getattr(ctx, "scope", None), "client_id", "primary"),
                "answer_length": len(result["answer"]),
            },
        },
    )
    return result
