"""
创建日期：2026-12-21
文件功能：医生按患者姓名查找患者（getAllPatient 前置校验）。

上游是 .NET webservice 接口（与 AI_WebApi 工具端点无关）：
    POST http://192.168.8.71:8080/webservice/api/getAllPatient
    body: {"serialnumber":"iReCog-000000000","type":0,"enable":0,"doctorId":0,"roleid":1}
    不带任何 query 参数，接口返回全量患者列表，本地按 name 字段精确匹配姓名。
    真实返回：{"code":200,"message":"查询成功","data":[{"name":"yx","userid":6005,"phone":"...","userDetails":"..."}],"totalCount":N}

行为约束（与需求一致）：
    1. 按姓名精确匹配；未找到患者时不查任何 webapi，直接返回 found=false。
    2. 命中后返回患者ID，供上层写入 run-only 的 lookup_patient_id，
       后续 get_patient_profile / 报告工具据此以 project_user_id 定位患者。

上游返回结构在不同版本间字段位置不一致，这里按多候选路径投影：
    - 列表可能在 body / body.data / body.Data / body.result / body.Result
    - 姓名字段：name / Name / patientName / PatientName / userName / UserName / realName
    - 患者ID：id / Id / userId / UserId / patientId / PatientId / projectUserId / ProjectUserId
只接受「姓名精确命中」且有可用患者ID的记录，避免把同名或模糊结果当成目标。
"""

import logging
from typing import Any

import httpx

from meta_agent.config import Settings
from meta_agent.contracts import DomainError
from meta_agent.medical_tools.errors import ToolError

logger = logging.getLogger(__name__)

DEFAULT_LOOKUP_URL = "http://192.168.8.71:8080/webservice/api/getAllPatient"
DEFAULT_LOOKUP_BODY = {
    "serialnumber": "iReCog-000000000",
    "type": 0,
    "enable": 0,
    "doctorId": 0,
    "roleid": 1,
}

_NAME_KEYS = ("name", "Name", "patientName", "PatientName", "userName", "UserName", "realName", "RealName", "trueName", "TrueName")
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
    for key in ("data", "Data", "result", "Result", "rows", "Rows", "list", "List", "patients", "Patients"):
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


def project_patient(body: Any, name: str) -> dict:
    """按姓名精确匹配，返回命中的患者；未命中返回 found=false。"""
    target = name.strip()
    if not target:
        return {"found": False, "name": name, "reason": "empty_name"}
    matched = None
    for row in _rows(body):
        if _text(row, _NAME_KEYS) == target:
            patient_id = _patient_id(row)
            if patient_id:
                matched = {"patient_id": patient_id, "name": target}
                break
    if matched is None:
        return {"found": False, "name": target, "reason": "not_found"}
    return {"found": True, **matched}


async def _post_lookup(client: httpx.AsyncClient, url, body, timeout) -> dict:
    try:
        response = await client.post(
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


async def resolve_patient_by_name(
    client: httpx.AsyncClient | None, settings: Settings, name: str
) -> dict:
    """调 getAllPatient 并按姓名定位患者；未命中不发起任何 webapi 查询。

    client 为生产环境的共享连接池；合成后端/独立调用无 client 时自建临时连接。
    """
    url = (getattr(settings, "patient_lookup_url", "") or DEFAULT_LOOKUP_URL).strip()
    body = dict(DEFAULT_LOOKUP_BODY)
    configured = getattr(settings, "patient_lookup_body", None)
    if isinstance(configured, dict) and configured:
        body = dict(configured)
    timeout = getattr(settings, "patient_lookup_timeout_seconds", 15)
    if client is not None:
        payload = await _post_lookup(client, url, body, timeout)
    else:
        async with httpx.AsyncClient() as owned:
            payload = await _post_lookup(owned, url, body, timeout)
    return project_patient(payload, name)
