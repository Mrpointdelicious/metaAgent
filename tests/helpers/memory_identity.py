"""
创建日期：2026-12-18
文件功能：构造经过模拟 V2 身份解析的患者范围，不使用真实凭据。
"""

import base64
import json
from dataclasses import replace

from meta_agent.tools.demo import demo_response


def bound_patient(scope, **changes):
    claims = {
        "purpose": "patient_rehab_v2",
        "actor_role": "patient",
        "subject": scope.end_user_id,
        **changes,
    }
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    scope = replace(scope, identity_context_token=f"patient_identity_v2.{body}.fixture")
    return scope.bind(demo_response("resolve_patient_identity", scope.patient_payload({})))
