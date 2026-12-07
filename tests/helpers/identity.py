"""
创建日期：2026-10-29
文件功能：提供隔离测试的合成患者身份，不签发真实业务凭证。
"""

import time
from dataclasses import replace

from pydantic import SecretStr

from meta_agent.orchestration.identity import PatientIdentity, TrustedScope
from meta_agent.orchestration.resources import ResourceGrant
from meta_agent.roles import FIXED_CLINICAL_CAPABILITIES
from meta_agent.tools.demo import synthetic_binding


def patient_scope(
    tenant_id,
    end_user_id,
    patient_id="461",
    *,
    role="patient",
    space_id=None,
    scene_version=None,
    data_scope="all_tenants",
    current_business_id=None,
    identity_type="project_user_id",
):
    identity = PatientIdentity(type=identity_type, value=str(patient_id))
    ref, digest = synthetic_binding(
        {
            "system_context": {
                "user": end_user_id,
                "patient_identity": identity.model_dump(),
                "current_business_id": current_business_id,
            },
            "data_scope": data_scope,
        }
    )
    return TrustedScope(
        tenant_id,
        end_user_id,
        identity,
        role,
        space_id,
        scene_version,
        current_business_id,
        data_scope,
        "synthetic-proof-only",
        ref,
        digest,
    )


def clinical_scope(
    consultation_id="visit-a",
    patient_ref=None,
    *,
    scope=None,
    capabilities=None,
):
    """合成已核验的就诊授权；不用于真实业务请求。"""
    base = scope or TrustedScope("tenant", "doctor", role="clinician")
    patient = patient_ref or base.patient_ref or "target-a"
    granted = frozenset(capabilities or {"clinical.basic"})
    grant = ResourceGrant(
        tenant_id=base.tenant_id,
        user=base.end_user_id,
        role=base.role,
        client_id=base.client_id,
        expires_at=int(time.time()) + 3600,
        capabilities=granted,
        consultation_id=consultation_id,
        patient_ref=patient,
        patient_phone=SecretStr("13800000001"),
        requester_phone=SecretStr("13800000002"),
    )
    return replace(
        base,
        consultation_id=consultation_id,
        patient_ref=patient,
        resource_grant=grant,
    )


def clinical_flow_scope(branch: str, *, client_id: str = "visit-summary"):
    """合成功能令牌绑定的独立临床流程授权。"""
    base = TrustedScope("tenant", "doctor", role="clinician", client_id=client_id)
    return replace(
        clinical_scope(
            scope=base,
            capabilities={FIXED_CLINICAL_CAPABILITIES[branch]},
        ),
        agent_kind=branch,
    )


def operator_scope(
    hospital_id: int = 1,
    *,
    sections=("all",),
    capabilities=None,
):
    """合成已核验的机构运营授权。"""
    grant = ResourceGrant(
        tenant_id="tenant",
        user="operator",
        role="operator",
        client_id="backoffice",
        expires_at=int(time.time()) + 3600,
        capabilities=frozenset(capabilities or {"hospital.directory", "hospital.metrics"}),
        hospital_id=hospital_id,
        sections=frozenset(sections),
    )
    return TrustedScope(
        "tenant",
        "operator",
        role="operator",
        current_business_id=hospital_id,
        client_id="backoffice",
        resource_grant=grant,
    )


def patient_inputs(value="461", identity_type="project_user_id", **extra):
    return {
        "patient_identity": {"type": identity_type, "value": str(value)},
        "identity_context_token": "synthetic-proof-only",
        **extra,
    }
