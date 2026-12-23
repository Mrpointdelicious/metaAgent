"""仅在医生获准读取的本次就诊内核验姓名。患者目录不写入缓存、日志或工具回包。"""

from typing import Any

import httpx

from meta_agent.archive.http import request
from meta_agent.config import Settings
from meta_agent.medical_tools.errors import ToolError

_NAME_KEYS = (
    "name",
    "Name",
    "patientName",
    "PatientName",
    "userName",
    "UserName",
    "realName",
    "RealName",
    "trueName",
    "TrueName",
)
_ID_KEYS = (
    "projectUserId",
    "ProjectUserId",
    "patientId",
    "PatientId",
    "userid",  # getAllPatient 真实字段（小写）
    "userId",
    "UserId",
    "id",
    "Id",
)


def _rows(body: Any) -> list[dict]:
    """从多种封套形态中取出患者列表。"""
    if isinstance(body, list):
        return [row for row in body if isinstance(row, dict)]
    if not isinstance(body, dict):
        return []
    for key in (
        "data",
        "Data",
        "result",
        "Result",
        "rows",
        "Rows",
        "list",
        "List",
        "patients",
        "Patients",
    ):
        value = body.get(key)
        if isinstance(value, list):
            return [row for row in value if isinstance(row, dict)]
        if isinstance(value, dict):
            nested = _rows(value)
            if nested:
                return nested
    return []


def _text(row: dict, keys) -> str:
    for key in keys:
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _patient_id(row: dict) -> str:
    for key in _ID_KEYS:
        value = row.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value > 0:
            return str(value)
        if isinstance(value, str) and value.strip().isdigit() and int(value.strip()) > 0:
            return value.strip()
    return ""


def matches_patient(body: Any, name: str, phone: str) -> bool:
    """全名、授权患者手机号均需精确匹配，遇到不同 ID 的重名拒绝选择。"""
    if not phone or not name.strip():
        return False
    rows = [row for row in _rows(body) if _text(row, _NAME_KEYS) == name.strip()]
    ids = {_patient_id(row) for row in rows}
    return bool(
        len(ids) == 1
        and "" not in ids
        and all(_text(row, ("phone", "Phone")) == phone for row in rows)
    )


async def _post_lookup(client: httpx.AsyncClient, url, body, timeout) -> dict:
    try:
        # 只记录 HTTP 次数与结果，不记录全院患者目录或请求凭证。
        response = await request(
            client,
            "platform.patient_lookup",
            "POST",
            url,
            json=body,
            timeout=timeout,
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        raise ToolError(
            f"http_{code}",
            "患者查询服务暂时不可用。",
            retryable=code in {408, 429, 502, 503, 504},
            outcome="unavailable" if code in {401, 403} else "failed",
        ) from exc
    except httpx.HTTPError as exc:
        raise ToolError("transport_error", "患者查询服务暂时无法访问。", retryable=True) from exc
    try:
        return response.json()
    except ValueError as exc:
        raise ToolError("invalid_contract", "患者查询服务返回了无效数据。") from exc


async def verify_patient_name(
    client: httpx.AsyncClient, settings: Settings, name: str, phone: str
) -> bool:
    payload = await _post_lookup(
        client,
        settings.patient_lookup_url,
        settings.patient_lookup_body,
        settings.patient_lookup_timeout_seconds,
    )
    return matches_patient(payload, name, phone)
