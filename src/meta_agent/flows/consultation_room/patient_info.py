"""
文件功能：问诊内「患者信息查询」子流程：读取 webyun 病历/补充信息/历史就诊记录，整理展示给医生。

沿用问诊登录和病历接口，按业务授权方绑定的患者手机号取数；三路数据均可选，
单路接口失败或缺失只告警后按空继续，仅三路都无有效内容时明确告知未查到，
不套用分析草稿模板，也不依赖本次对话摘要。
"""

import logging
from typing import Any

from meta_agent.application.context import RunContext
from meta_agent.archive.model import invoke_traced_model
from meta_agent.archive.trace import capture
from meta_agent.contracts import DomainError
from meta_agent.orchestration.capabilities import require_for_run

from .client import ConsultationClient
from .medical_record import (
    MEDICAL_INFO_URL,
    ONLINE_CONSULTATION_RECORDS_URL,
    TEMPLATE_CONTENT_URL,
    USER_ROLE_URL,
    _extract_content,
    _get,
    _login,
    _phone,
    _to_text,
    parse_medical_data,
    parse_user_role,
)
from .prompts import PATIENT_INFO_PROMPT

logger = logging.getLogger(__name__)


def _has_content(obj: Any) -> bool:
    """判断取数结果是否含有效内容（忽略空串、空 dict/list、None）。"""
    if obj is None:
        return False
    if isinstance(obj, str):
        return bool(obj.strip())
    if isinstance(obj, dict):
        return any(_has_content(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_content(v) for v in obj)
    return True


def _build_prompt(
    medical_data: dict[str, Any],
    template_data: dict[str, Any],
    visit_data: Any,
    query: str,
) -> str:
    return (
        PATIENT_INFO_PROMPT.replace("{{medical_info}}", _to_text(medical_data))
        .replace("{{template_content}}", _to_text(template_data))
        .replace("{{visit_records}}", _to_text(visit_data))
        .replace("{{query}}", query)
    )


async def _fetch_optional(
    client: ConsultationClient,
    url: str,
    token: str,
    params: dict[str, str],
    *,
    step: str,
    label: str,
) -> str:
    """可选取数：接口失败只告警返回空串，不中断查询。"""
    try:
        resp = await _get(client, url, token=token, params=params, step=step, label=label)
        return resp.text
    except DomainError as exc:
        if exc.outcome != "unavailable":
            raise
        logger.warning(
            "patient info source unavailable, continuing with empty",
            extra={
                "run_id": client.ctx.record.run_id,
                "event_type": "consultation_patient_info_source_unavailable",
                "fields": {"code": exc.code, "step": step},
            },
        )
        return ""


async def run_patient_info(ctx: RunContext, query: str, model: Any) -> str:
    """执行患者信息查询取数与整理链路，返回可读的患者信息文本。"""
    if model is None:
        raise DomainError(
            "patient_info_model_unavailable", "患者信息查询模型暂不可用。", outcome="unavailable"
        )

    client = ConsultationClient(ctx, "clinical.analysis")

    medical_data: dict[str, Any] = {}
    template_data: dict[str, Any] = {}
    visit_data: Any = []
    patient_phone = _phone(ctx, "patientphone", "phone")
    if not patient_phone:
        logger.warning(
            "patient info query skipped, patient phone missing",
            extra={
                "run_id": ctx.record.run_id,
                "event_type": "consultation_patient_info_missing_phone",
            },
        )
    else:
        token = await _login(client, ctx.settings)
        medical_body = await _fetch_optional(
            client,
            MEDICAL_INFO_URL,
            token,
            {"Phone": patient_phone},
            step="patient_info_medical",
            label="病历信息查询",
        )
        if medical_body:
            medical_data = parse_medical_data(medical_body).get("data", {})

        role_body = await _fetch_optional(
            client,
            USER_ROLE_URL,
            token,
            {"Phone": patient_phone},
            step="patient_info_user_role",
            label="用户角色查询",
        )
        try:
            user_id = parse_user_role(role_body)["UserId"]
        except ValueError:
            user_id = ""
        if user_id:
            template_body = await _fetch_optional(
                client,
                TEMPLATE_CONTENT_URL,
                token,
                {"userId": user_id},
                step="patient_info_template",
                label="病历模板查询",
            )
            if template_body:
                template_data = parse_medical_data(template_body).get("data", {})

        visit_body = await _fetch_optional(
            client,
            ONLINE_CONSULTATION_RECORDS_URL,
            token,
            {"Phone": patient_phone},
            step="patient_info_visit_records",
            label="历史就诊记录查询",
        )
        if visit_body:
            visit_data = parse_medical_data(visit_body).get("data", [])

    sources = [
        key
        for key, data in (
            ("medical", medical_data),
            ("template", template_data),
            ("visits", visit_data),
        )
        if _has_content(data)
    ]
    capture(
        "decision",
        origin="rule",
        decision_kind="patient_info_sources",
        selected=sources,
        fallback_code=None if sources else "no_information",
    )
    if not sources:
        return "未查询到该患者的病历或就诊信息，请确认患者手机号或就诊授权后重试。"

    require_for_run(ctx, "clinical.analysis")
    await ctx.llm_budget.take()
    response = await invoke_traced_model(
        model,
        "consultation.patient_info",
        _build_prompt(medical_data, template_data, visit_data, query),
        config={
            "tags": ["consultation_room", "patient_info"],
            "metadata": {"component": "consultation_room_patient_info"},
        },
    )
    text = _extract_content(response).strip()
    if not text:
        raise DomainError("patient_info_empty", "暂未生成有效患者信息。", outcome="unavailable")
    return text
