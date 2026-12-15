"""
创建日期：2026-11-15
文件功能：将医疗工具统一路由至 AI_WebApi 或中台适配器，沿用已有调用行为。
"""

from pydantic import ValidationError

from meta_agent.archive.http import backend_calls, business_args, call_ids
from meta_agent.archive.trace import capture, span
from meta_agent.config import Settings
from meta_agent.contracts import DomainError, HospitalRequest
from meta_agent.medical_tools.adapters.ai_webapi import AIWebApiAdapter
from meta_agent.medical_tools.contracts import ToolAdapter, ToolContext, ToolRequest, ToolResult
from meta_agent.medical_tools.errors import ToolError
from meta_agent.medical_tools.registry import require_enabled
from meta_agent.orchestration.capabilities import require
from meta_agent.orchestration.identity import TrustedScope
from meta_agent.tools.ai_webapi import AIWebApiClient


class MedicalToolGateway:
    def __init__(self, settings: Settings, transport=None, *, backend=None):
        from meta_agent.medical_tools.adapters.platform.doctors import DoctorToolAdapter
        from meta_agent.medical_tools.adapters.platform.scene import SceneToolAdapter

        self.settings = settings
        self.backend = backend if backend is not None else AIWebApiClient(settings, transport)
        self._owns_backend = backend is None
        webapi = AIWebApiAdapter(self.backend)
        self.adapters: dict[str, ToolAdapter] = {"ai_webapi": webapi}
        # 兼容已有测试/嵌入方注入的 post 后端；生产始终使用显式的提供方配置。
        native = isinstance(self.backend, AIWebApiClient)
        self.adapters["platform_scene"] = (
            SceneToolAdapter(self.backend.client, settings) if native else webapi
        )
        self.adapters["platform_doctors"] = (
            DoctorToolAdapter(self.backend.client, settings) if native else webapi
        )

    @classmethod
    def wrap(cls, backend, settings: Settings):
        return backend if isinstance(backend, cls) else cls(settings, backend=backend)

    @property
    def client(self):
        # 问诊流程的其他中台接口继续复用原 HTTP 连接池。
        return self.backend.client

    async def close(self):
        if self._owns_backend:
            await self.backend.close()

    async def execute(
        self, name: str, arguments: dict, context: ToolContext | None = None
    ) -> ToolResult:
        spec = require_enabled(name, self.settings)
        provider = "ai_webapi" if self.settings.dry_run else spec.provider
        with span("gateway", name), backend_calls() as ids:
            try:
                return await self._execute(name, arguments, context, provider)
            except DomainError as exc:
                # Never copy an upstream reason or error body into a pre-validation event.
                code = (
                    exc.code
                    if exc.code
                    in {
                        "scope_required",
                        "space_scope_mismatch",
                        "client_denied",
                        "resource_denied",
                        "invalid_request",
                        "invalid_contract",
                        "invalid_json",
                        "invalid_envelope",
                        "patient_scope_mismatch",
                        "patient_scope_changed",
                        "resource_mismatch",
                        "transport_error",
                        "response_too_large",
                        "tool_not_allowed",
                    }
                    else "upstream_error"
                )
                capture(
                    "gateway.rejected",
                    endpoint=name,
                    provider=provider,
                    backend_call_ids=ids,
                    rejection_code=code,
                    _state="metadata_only",
                    _reason="rejected",
                )
                raise

    async def _execute(self, name, arguments, context, provider):
        if context is None:
            raise ToolError("scope_required", "业务调用缺少可信运行上下文。", outcome="unsupported")
        operation = "scene.resolve" if name == "navigate_scene" else name
        if (
            name in {"search_doctors", "navigate_scene"}
            and arguments.get("spaceId") != context.scope.space_id
        ):
            raise ToolError(
                "space_scope_mismatch", "请求的空间不属于本轮上下文。", outcome="unsupported"
            )
        if name in context.excluded_tools:
            raise ToolError("client_denied", "该接入方不允许调用此工具。", outcome="unsupported")
        require(
            context.scope,
            self.settings,
            operation,
            excluded=context.excluded_tools,
            arguments=arguments,
        )
        original = arguments
        if context.scope.role == "operator" and name == "query_hospital_operations":
            try:
                query = HospitalRequest.model_validate(arguments)
            except ValidationError:
                raise ToolError("invalid_request", "机构指标查询参数无效。") from None
            if query.hospital_name:
                raise ToolError("resource_denied", "机构名称须先在授权目录中核验。")
            arguments = query.model_dump(exclude_unset=True, exclude_none=True)
            arguments["hospital_id"] = context.scope.resource_grant.hospital_id
        capture(
            "gateway.request",
            endpoint=name,
            provider=provider,
            bound_args=business_args(arguments),
            auth_result="allowed",
            changed_paths=[k for k in arguments if arguments[k] != original.get(k)],
            simulated=self.settings.dry_run,
        )
        result = await self.adapters[provider].execute(ToolRequest(name, arguments), context)
        if context.scope.resource_grant:
            require(
                context.scope,
                self.settings,
                operation,
                excluded=context.excluded_tools,
                arguments=arguments,
            )
        # The domain layer still has to validate target record and contract.
        capture(
            "gateway.response",
            endpoint=name,
            provider=provider,
            backend_call_ids=call_ids(),
            auth_result="allowed",
            _state="metadata_only",
            _reason="await_validation",
        )
        return result

    async def post(self, name: str, arguments: dict, context: ToolContext | None = None) -> dict:
        return (await self.execute(name, arguments, context)).domain_payload()

    async def resolve_patient_identity(
        self, scope: TrustedScope, *, excluded=frozenset()
    ) -> TrustedScope:
        result = await self.execute(
            "resolve_patient_identity", {}, ToolContext(scope, excluded_tools=excluded)
        )
        return scope.bind(result.domain_payload())

    async def artifact_available(self, url: str) -> bool:
        return await self.backend.artifact_available(url)
