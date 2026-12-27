"""
创建日期：2026-10-05
文件功能：运行LangChain单Agent循环，通过中间件控制患者上下文与调用预算。
"""

import asyncio
import inspect
import logging
import re
from dataclasses import replace
from typing import Any

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, messages_from_dict, messages_to_dict

from meta_agent.adapters.text import model_text
from meta_agent.agent.context import bounded_history, fit_tool_results, fresh_history
from meta_agent.agent.report_context import has_report_analysis, with_report_context
from meta_agent.agent.report_delivery import (
    REPORT_TOOLS,
    finish_interpretation,
    report_messages,
    report_notice,
    report_task,
    wants_interpretation,
)
from meta_agent.agent.role_context import model_context
from meta_agent.agent.tools import (
    CURRENT_RUN,
    available_tools,
    build_tools,
    invoke_tool,
    tool_allowed,
)
from meta_agent.application.context import RunContext
from meta_agent.application.patient_context import ensure_patient_basic, patient_basic_prompt
from meta_agent.archive.model import (
    answer_version,
    graph_trace,
    invoke_agent_model,
    tool_receipt,
    tool_trace,
)
from meta_agent.archive.trace import active, capture, span
from meta_agent.context.budget import estimate_langchain_input, estimate_tokens
from meta_agent.contracts import DomainError, utcnow
from meta_agent.domains.business_routing import BusinessRoute, classify_business_query
from meta_agent.domains.chat_history import is_chat_history_query
from meta_agent.domains.patient_basic import from_profile_tool
from meta_agent.domains.scene_instruction import (
    is_general_knowledge_question,
    is_knowledge_question,
    is_navigation_question,
)
from meta_agent.memory.acknowledgement import verified_answer
from meta_agent.memory.context import project_read_summary, without_health_calls
from meta_agent.memory.schemas import HEALTH_TOOL, MEMORY_TOOLS
from meta_agent.memory.schemas import TOOL_NAME as MEMORY_TOOL_NAME
from meta_agent.memory.service import build_health_tool, build_memory_tool, tool_result
from meta_agent.prompts.registry import PromptTemplate, load_template, select_prompt
from meta_agent.roles import ROLE_AGENTS

logger = logging.getLogger(__name__)


async def _invoke_rule_tool(ctx, name, args, *, origin):
    with tool_trace(name, args, origin=origin):
        return await invoke_tool(ctx, name, args)


async def _fetch_patient_profile(ctx):
    body = await _invoke_rule_tool(ctx, "get_patient_profile", {}, origin="prefetch")
    return from_profile_tool(body)


class RoleContextMiddleware(AgentMiddleware):
    def __init__(self, memory_service=None):
        self.memory_service = memory_service

    async def awrap_tool_call(self, request, handler):
        call = request.tool_call
        with tool_trace(call["name"], call.get("args"), origin="model", call_id=call.get("id")):
            result = await self._execute_tool(request, handler)
            tool_receipt(result)
            return result

    async def _execute_tool(self, request, handler):
        ctx = request.runtime.context
        if request.tool_call["name"] in MEMORY_TOOLS:
            if self.memory_service is None or not tool_allowed(ctx, request.tool_call["name"]):
                return tool_result(request, "memory_not_available")
            return await self.memory_service.run_once(request, handler)
        if (
            ctx.settings.knowledge_sources
            and request.tool is not None
            and request.tool.name == "search_knowledge"
        ):
            selected = available_tools(ctx, [request.tool])
            if selected:
                request = request.override(tool=selected[0])
        return await handler(request)

    async def awrap_model_call(self, request, handler):
        ctx = request.runtime.context
        report = report_task(ctx) if ctx.scope.role == "patient" else None
        if report is None:
            return await self._main_model_call(request, handler)
        if not wants_interpretation(ctx, report.outputs.get("arguments") or {}):
            return ModelResponse(result=[AIMessage(report_notice(report.outputs["tool_name"]))])

        # 出图后仍走同一个 Agent 循环。给图片交付和记录持久化留出时间。
        try:
            timeout = min(ctx.remaining - 1, ctx.settings.agent_model_timeout_seconds)
            if timeout > 0:
                async with asyncio.timeout(timeout):
                    messages = await report_messages(ctx, report, request.messages)
                    if messages:
                        response = await self._main_model_call(
                            request.override(messages=messages), handler, generated=True
                        )
                        return finish_interpretation(report, response)
        except Exception as exc:
            logger.warning("report interpretation unavailable: %s", type(exc).__name__)
        return finish_interpretation(report, None)

    async def _main_model_call(self, request, handler, *, generated=False):
        ctx = request.runtime.context
        try:
            await ctx.llm_budget.take()
        except DomainError as exc:
            capture("decision", origin="rule", decision_kind="budget_denied", rule_id=exc.code)
            raise
        profile = ctx.profile
        route = BusinessRoute() if generated else classify_business_query(ctx.query)
        if "patient.read" not in profile.capabilities:
            route = BusinessRoute(
                scene=route.scene and "scene.act" in profile.capabilities,
                history=route.history and "history.open" in profile.capabilities,
                hospital_ops=route.hospital_ops and "hospital.metrics" in profile.capabilities,
            )
        with span("context", "agent_context"):
            built = await model_context(ctx, request.messages, self.memory_service)
        # 两个记忆数据源在组装上下文时分别确认可用性，再按本轮状态选择工具。
        tools = available_tools(ctx, request.tools)
        if generated:
            tools = [tool for tool in tools if tool.name == "read_patient_memory"]
        if self.memory_service is None:
            tools = [tool for tool in tools if tool.name != MEMORY_TOOL_NAME]
        if self.memory_service is None or self.memory_service.health is None:
            tools = [
                tool for tool in tools if tool.name not in {HEALTH_TOOL, "read_patient_memory"}
            ]
        if route.scene:
            # A preview can never satisfy an explicit request to execute an action.
            tools = [tool for tool in tools if tool.name != "resolve_scene_instruction"]
        messages = built.history
        private_blocks = built.private_blocks
        prompt = built.prompt + f"\n当前时间：{utcnow().isoformat()}。"
        # 专门回问记忆时无需再搜知识库。混合请求仍保留其他业务工具。
        read = ctx.memory_read
        if read is not None:
            prompt += "\n" + load_template("memory_read").text
        ordinary = not (route.patient or route.scene or route.navigation_question)
        if ordinary and read is not None and read.memory_only:
            route = replace(route, knowledge=False, general_knowledge=False)
            tools = [tool for tool in tools if tool.name != "search_knowledge"]
        knowledge_tool = next((t.name for t in tools if t.name == "search_knowledge"), None)
        if is_navigation_question(ctx.query) and knowledge_tool:
            domain = "的 product 领域（场景库）" if knowledge_tool == "search_knowledge" else ""
            prompt += (
                "\n本轮用户输入是在问路/问怎么去某个楼层或区域，请调用资料检索工具"
                f"（{knowledge_tool}）{domain}按知识库内容回答，不要凭常识编造电梯、楼梯、"
                "走廊等路线。"
            )
        if (
            ordinary
            and route.knowledge
            and not route.general_knowledge
            and knowledge_tool
            and read is None
            and any(tool.name == "read_patient_memory" for tool in tools)
        ):
            # 首次判断由 Agent 完成，避免把“我的习惯是什么”强制分派给知识库。
            route = replace(route, knowledge=False)
            prompt += "\n" + load_template("memory_knowledge").text
        elif is_knowledge_question(ctx.query) and knowledge_tool:
            # 通用常识（外部地理/高校/通识科普）没有本院锚点，允许直接用通用知识回答，
            # 不再强制检索本院资料库；其余介绍/说明/功能类问题仍走原来的检索约束。
            if is_general_knowledge_question(ctx.query):
                prompt += (
                    "\n本轮用户输入是通用常识问题（如外部地理、高校、通识科普），"
                    "与本院布局、设备、服务无关：可直接用通用知识简洁回答，"
                    "不必检索本院资料库，资料库没有相关信息也不算缺失。"
                    "回答完即可，不要反问用户身体是否舒服，也不要把话题拐到康复或就诊上。"
                )
            else:
                prompt += (
                    "\n本轮用户输入是介绍/说明/功能类问题，请先调用资料检索工具"
                    f"（{knowledge_tool}）检索知识库，不要还没检索就先反问用户或凭通用知识作答；"
                    "检索后再判断信息是否足够。"
                    "涉及楼层、科室、布局、场景、医院环境介绍时，必须选 product 领域"
                    "（场景库 scene_kb），不要选 help。"
                )
        if is_chat_history_query(ctx.query) and any(t.name == "open_chat_history" for t in tools):
            prompt += (
                "\n本轮用户输入是打开/查看历史对话记录，请调用打开历史对话记录工具"
                "（open_chat_history），不要调用场景指令解析工具，也不要自行拼网址。"
            )
        # 路由提示必须对所有分支生效：患者数据查询、历史对话等非场景路由同样需要
        # 点名工具，否则模型没有落点，会直接自由作答（实测 steps 0）。
        route_hint = route.guidance()
        if route_hint:
            prompt += "\n" + route_hint
        if route.hospital_ops:
            if any(t.name == "query_hospital_operations" for t in tools):
                hint = (
                    "\n本轮要查医院运营数据：先用机构目录工具（query_hospital_directory）"
                    "确认机构编号，再调用 query_hospital_operations；机构不明确时先问清是哪家医院，"
                    "不要凭常识或场景描述作答。"
                )
                if not any(t.name == "query_hospital_directory" for t in tools):
                    hint = (
                        "\n本轮要查医院运营数据，请调用查询医院运营数据工具"
                        "（query_hospital_operations），不要凭常识或场景描述作答。"
                    )
                prompt += hint
            else:
                prompt += (
                    "\n本轮要查医院运营数据，但当前配置未启用该工具：直接说明暂时无法查询运营数据，"
                    "不编造数字，也不指引去某楼层看大屏。"
                )
        if route.scene:
            if any(t.name == "navigate_scene" for t in tools):
                prompt += "\n将本轮原话中的动作片段作为target；场景版本由服务端解析，无需追问用户。"
            else:
                prompt += "\n本轮场景执行工具未启用，请如实说明无法下发动作，不把预览当作执行。"
        if (
            ctx.llm_budget.calls >= ctx.llm_budget.maximum
            or ctx.tool_calls >= ctx.settings.max_tool_calls
        ):
            tools = []
            prompt += "\n本轮查询预算已结束，请根据已有结果直接回答，并说明仍无法确认的部分。"
        if ctx.scope.position:
            prompt += (
                "\n用户当前位置（pos）：「" + ctx.scope.position + "」。"
                "回答位置、就近推荐、导航类问题时以此为参考。"
            )
        # 功能令牌的专属边界追加在通用约束之后：只能收窄能力，不能覆盖安全规则。
        if profile.role == "patient" and any(t.name in REPORT_TOOLS for t in tools):
            prompt += "\n" + load_template("patient_report_delivery").text
        if built.bundle.suffix:
            prompt += "\n" + built.bundle.suffix
        if ctx.memory_rejections:
            tools = [tool for tool in tools if tool.name not in ctx.memory_rejections]
        if ctx.llm_budget.calls == 1 and any(tool.name == HEALTH_TOOL for tool in tools):
            prompt += "\n" + load_template("memory_health_guidance").text
        if (
            ctx.memory_receipts
            or ctx.memory_rejections
            or any(t.name in MEMORY_TOOLS for t in tools)
        ):
            prompt += "\n" + load_template("memory_receipt").text
        model_input = {
            "prompt": prompt,
            "messages": messages_to_dict(messages),
            "tools": [
                t.args_schema
                if isinstance(t.args_schema, dict)
                else t.args_schema.model_json_schema()
                for t in tools
            ],
        }
        limit = ctx.settings.model_context_tokens - ctx.settings.planner_max_tokens
        # 先为当前请求、工具和报告留足空间。旧轮次只能使用剩余的总预算。
        required_prompt = prompt
        if generated:
            required_prompt += "\n" + load_template("patient_report_style").text

        def estimate(items):
            return estimate_tokens(
                {**model_input, "prompt": required_prompt, "messages": messages_to_dict(items)}
            )

        required = estimate_tokens({**model_input, "prompt": required_prompt})
        if required > limit:
            messages = bounded_history(messages, limit, fits=lambda items: estimate(items) <= limit)
            required = estimate(messages)
        basic = patient_basic_prompt(ctx)
        if basic and required > limit:
            prompt = prompt.replace("\n" + basic, "")
            required_prompt = required_prompt.replace("\n" + basic, "")
            basic = ""
            required = estimate(messages)
        if required > limit and not generated:
            messages = fit_tool_results(messages, limit, estimate)
            required = estimate(messages)
        model_input.update(prompt=prompt, messages=messages_to_dict(messages))
        token_estimate = required
        bundle = built.bundle if basic else replace(built.bundle, patient_basic=None)
        if ctx.health_session:
            ctx.health_session.read_summary = None
        if generated or (profile.role == "patient" and has_report_analysis(ctx)):
            before_report = prompt
            prompt = await with_report_context(
                ctx,
                self.memory_service,
                prompt,
                private_blocks,
                lambda text: estimate_tokens({**model_input, "prompt": text}),
                generated=generated,
            )
            if prompt != before_report and bundle.extra is None:
                bundle = replace(bundle, extra=load_template("patient_report_style"))
            elif generated and prompt == before_report:
                raise DomainError("agent_context_overflow", "报告解读上下文预算不足。")
            token_estimate = estimate_tokens({**model_input, "prompt": prompt})
        elif profile.role == "patient" and self.memory_service and self.memory_service.health:
            # 在业务证据、工具和历史都就绪后，按实际余量装入私有记忆。
            block = await self.memory_service.health.model_context(
                ctx,
                fits=lambda block: (
                    estimate_tokens({**model_input, "prompt": prompt + block}) <= limit
                ),
            )
            if block:
                private_blocks.append(block)
                prompt += block
                token_estimate = estimate_tokens({**model_input, "prompt": prompt})
        if read and read.kinds and ctx.health_session and ctx.health_session.read_summary:
            messages = project_read_summary(messages, ctx.health_session.read_summary)
            token_estimate = estimate_tokens(
                {**model_input, "prompt": prompt, "messages": messages_to_dict(messages)}
            )
        context_seq = None
        if active():
            selected = [t.name for t in tools]
            candidates = [t.name for t in request.tools]
            capture(
                "decision",
                origin="rule",
                decision_kind="available_tools",
                rule_id="role_access_and_budget",
                candidates=candidates,
                selected=selected,
                excluded=[n for n in candidates if n not in selected],
                route_hint=route_hint,
                budget_calls=ctx.llm_budget.calls,
                max_model_calls=ctx.llm_budget.maximum,
                tool_calls=ctx.tool_calls,
                max_tool_calls=ctx.settings.max_tool_calls,
                client_exclusions=list(getattr(getattr(ctx, "client", None), "excluded_tools", ())),
            )
            context_seq = capture(
                "context.built",
                before_count=len(request.messages),
                after_count=len(messages),
                turn_start_index=next(
                    (
                        i
                        for i in range(len(messages) - 1, -1, -1)
                        if isinstance(messages[i], HumanMessage)
                    ),
                    None,
                ),
                token_budget=ctx.settings.model_context_tokens,
                estimated_tokens=token_estimate,
                # 以 context_ref → model_call_id 关联真实 input_tokens，仅供 M2 校准。
                langchain_estimated_tokens=(
                    estimate_langchain_input(prompt, messages, tools)
                    if ctx.record.metrics.get("branch", "default") == "default"
                    else None
                ),
                profile_version=profile.version,
                # 未授权、未加载或预算裁剪时，不把未使用的档案模板记入本次输入。
                _prompt_bundle=bundle,
                _prompt_preferences=built.preferences,
                source_blocks=[
                    {"kind": "system", "included": True},
                    {"kind": "dynamic_memory", "included": bool(private_blocks)},
                    *([{"kind": "report_text", "included": True}] if generated else []),
                    {
                        "kind": "patient_profile",
                        "included": bool(basic),
                    },
                    {"kind": "position", "included": bool(ctx.scope.position)},
                    {"kind": "routing", "included": bool(route_hint)},
                ],
            )
        if token_estimate + ctx.settings.planner_max_tokens > ctx.settings.model_context_tokens:
            capture(
                "decision",
                origin="rule",
                decision_kind="budget_denied",
                rule_id="agent_context_overflow",
                estimated_tokens=token_estimate,
            )
            raise DomainError(
                "agent_context_overflow", "本轮上下文过大，请缩小查询范围。", outcome="unavailable"
            )
        ctx.record.metrics.setdefault("agent_context_estimated_tokens", []).append(token_estimate)
        response = await invoke_agent_model(
            request.override(system_prompt=prompt, messages=messages, tools=tools),
            handler,
            prompt,
            messages,
            tools,
            private_blocks,
            context_seq,
        )
        for message in response.result:
            if isinstance(message, AIMessage):
                if (
                    generated
                    and message.tool_calls
                    and (
                        len(message.tool_calls) != 1
                        or not tools
                        or message.tool_calls[0]["name"] != "read_patient_memory"
                    )
                ):
                    raise DomainError("tool_not_allowed", "当前报告已生成。")
                if message.usage_metadata:
                    ctx.llm_budget.usage.append(dict(message.usage_metadata))
                ctx.record.metrics.setdefault("agent_model_steps", []).append(
                    {
                        "call": ctx.llm_budget.calls,
                        "tools": [{"name": c["name"]} for c in message.tool_calls],
                    }
                )
                logger.info(
                    "agent model round",
                    extra={
                        "run_id": ctx.record.run_id,
                        "event_type": "agent_model_round",
                        "fields": {
                            "call": ctx.llm_budget.calls,
                            "tools": [{"name": c["name"]} for c in message.tool_calls],
                        },
                    },
                )
        return response


class SingleAgentRuntime:
    def __init__(
        self,
        model: Any,
        *,
        checkpointer=None,
        store=None,
        memory_service=None,
        role_models: dict[str, Any] | None = None,
    ):
        self.model = model
        self._checkpointer = checkpointer
        self._store = store
        self.memory_service = memory_service
        self.role_models = dict(role_models or {})
        self.role_graphs: dict[str, Any] = {}
        for role, role_model in self.role_models.items():
            profile = ROLE_AGENTS.for_role(role)
            self.role_graphs[role] = self._build_agent(
                build_tools(profile.tools),
                "按服务端选定的角色方案作答。",
                f"meta_agent_{role}",
                model=role_model,
                include_memory=profile.memory == "patient_preferences",
            )
        self.graph = self._build_agent(
            build_tools(), "按服务端选定的角色方案作答。", "meta_agent_single"
        )

    def _build_agent(
        self, tools, system_prompt: str, name: str, *, include_memory=True, model=None
    ):
        memory_service = self.memory_service if include_memory else None
        if memory_service is not None:
            tools = [*tools, build_memory_tool()]
            if memory_service.health is not None:
                tools.append(build_health_tool())
        return create_agent(
            model=self.model if model is None else model,
            tools=tools,
            system_prompt=system_prompt,
            middleware=[RoleContextMiddleware(memory_service)],
            # Context is runtime-only; it contains authenticated identities and dependencies.
            context_schema=RunContext,
            checkpointer=self._checkpointer,
            store=self._store,
            name=name,
        )

    def sub_agent(self, *, tool_names: frozenset[str], system_prompt: str, name: str):
        """构建仅暴露指定工具子集的子代理（如基础问答 + 指令）。"""
        return self._build_agent(
            build_tools(tool_names),
            system_prompt,
            name,
            include_memory=False,
        )

    async def execute(self, ctx, *, emit_answer: bool = True) -> str | None:
        """按可信角色选择主 Agent；未配置独立模型时仍使用同一套角色权限。"""
        return await self._run(
            ctx,
            self.role_graphs.get(ctx.profile.role, self.graph),
            goal_id="agent",
            emit_answer=emit_answer,
            enrich_profile=True,
            system_prompt=None,
            scene_fallback=True,
        )

    async def execute_sub(
        self,
        ctx,
        graph,
        *,
        goal_id: str,
        emit_answer: bool,
        system_prompt: PromptTemplate,
    ) -> str | None:
        """运行一个子代理（工具子集 + 独立系统提示词），返回最终答复文本。"""
        return await self._run(
            ctx,
            graph,
            goal_id=goal_id,
            emit_answer=emit_answer,
            enrich_profile=False,
            system_prompt=system_prompt,
            scene_fallback=False,
        )

    async def _run(
        self,
        ctx,
        graph,
        *,
        goal_id: str,
        emit_answer: bool,
        enrich_profile: bool,
        system_prompt: PromptTemplate | None,
        scene_fallback: bool = False,
    ) -> str | None:
        """单 Agent 循环核心，主代理与子代理共用，仅 graph / goal_id / 提示词 / 档案装填不同。

        Agent 始终产出自然语言答复（作为返回值）；emit_answer 只控制是否
        立即以 answer_part 事件下发。emit_answer=False 时答复文本仍返回、
        工具结果也留在 ctx.record.results（含 evidence 原始数据），由调用方
        （如分支 Flow）把「答复 + 工具结果」一起做特殊处理后再输出。
        """
        token = CURRENT_RUN.set(ctx)
        ctx.record.metrics["orchestration_mode"] = "agent"
        logger.info(
            "agent run start",
            extra={
                "run_id": ctx.record.run_id,
                "event_type": "agent_run_start",
                "fields": {"client": getattr(getattr(ctx, "scope", None), "client_id", "primary")},
            },
        )
        try:
            previous_prompt = ctx.prompt_bundle
            ctx.prompt_bundle = select_prompt(
                ctx.settings,
                ctx.profile.role,
                system_prompt,
                suffix=getattr(ctx.client, "prompt_suffix", ""),
            )
            try:
                ctx.patient_basic_scope = ""
                if (
                    enrich_profile
                    and ctx.scope.has_patient
                    and tool_allowed(ctx, "get_patient_profile")
                ):
                    ctx.patient_basic_scope = ctx.scope.patient_data_scope
                    await ensure_patient_basic(ctx, lambda: _fetch_patient_profile(ctx))
                with span("context", "fresh_history"):
                    messages = await fresh_history(
                        messages_from_dict(ctx.memory.agent_messages),
                        ctx,
                        patient_history=enrich_profile and ctx.profile.role == "patient",
                        has_profile=bool(patient_basic_prompt(ctx)),
                    )
                messages.append(
                    HumanMessage(
                        content=ctx.query, id=ctx.record.run_id if enrich_profile else None
                    )
                )
                stage_text = "正在结合记录回答。" if emit_answer else "正在调用相关接口。"
                await ctx.emitter.emit("progress", {"stage": "agent", "text": stage_text})
                with span("orchestration", goal_id), graph_trace(len(messages) - 1) as graph_run:
                    result = await graph.ainvoke(
                        {"messages": messages},
                        config={
                            "configurable": {"thread_id": ctx.record.run_id},
                            "recursion_limit": ctx.settings.agent_max_model_calls * 3 + 5,
                        },
                        context=ctx,
                    )
            finally:
                ctx.prompt_bundle = previous_prompt
                ctx.patient_basic_scope = ""
            history = result["messages"]
            final = next(
                (m for m in reversed(history) if isinstance(m, AIMessage) and not m.tool_calls),
                None,
            )
            if final is None:
                raise DomainError("agent_no_answer", "本轮未形成回答，请重新提问。")
            answer = final.content
            if isinstance(answer, list):
                answer = "\n".join(
                    b.get("text", "")
                    for b in answer
                    if isinstance(b, dict) and b.get("type") == "text"
                )
            if not isinstance(answer, str) or not answer.strip():
                raise DomainError("agent_no_answer", "本轮未形成回答，请重新提问。")
            answer_version(
                "extracted",
                answer,
                goal_id=goal_id,
                input_refs=[graph_run.final_ref] if graph_run and graph_run.final_ref else [],
            )
            answer = model_text(answer)
            answer_version("model_text", answer, goal_id=goal_id)
            if scene_fallback and report_task(ctx) is None:
                answer = await self._deliver_scene_action(ctx, answer)
                answer_version("scene_fallback", answer, goal_id=goal_id)
            processor = ctx.answer_post_processor
            if processor is not None:
                processed = processor(answer, ctx)
                if inspect.isawaitable(processed):
                    processed = await processed
                if not isinstance(processed, str) or not processed.strip():
                    raise DomainError("agent_no_answer", "回答后处理结果为空，请检查后处理逻辑。")
                answer = processed
                answer_version("answer_post_processor", answer, goal_id=goal_id)
            if goal_id == "agent":
                checked = verified_answer(ctx, history, answer)
                if checked != answer:
                    answer = checked
                    history = [
                        m.model_copy(update={"content": answer}) if m is final else m
                        for m in history
                    ]
                    answer_version("memory_receipt_guard", answer, goal_id=goal_id)
            if emit_answer:
                await ctx.emitter.emit(
                    "answer_part",
                    {
                        "text": answer,
                        "fact_ids": [],
                        "doc_refs": [],
                        "revision": 1,
                        "replaces": None,
                    },
                    goal_id=goal_id,
                )
            # 原始患者消息和最终回答照常保留，避免把健康写入参数再存为历史工具消息。
            if ctx.health_session is not None or ctx.memory_read is not None:
                history = without_health_calls(history)
            ctx.memory.agent_messages = messages_to_dict(
                bounded_history(history, ctx.settings.agent_history_tokens)
            )
            latest = {}
            for task in ctx.record.results.values():
                # 档案预取是辅助上下文。快照命中与否不应改变业务终态。
                if not task.outputs.get("profile_prefetch"):
                    latest[task.outputs.get("tool_name", task.task_id)] = task.status
            good = any(s in {"succeeded", "partial"} for s in latest.values())
            bad = any(s not in {"succeeded", "partial"} for s in latest.values())
            ctx.record.status = "partial" if good and bad else "unavailable" if bad else "succeeded"
            if any(s == "partial" for s in latest.values()) or any(
                task.outputs.get("interpretation_status") == "unavailable"
                for task in ctx.record.results.values()
            ):
                ctx.record.status = "partial"
            ctx.record.goal_statuses[goal_id] = ctx.record.status
            logger.info(
                "agent run done",
                extra={
                    "run_id": ctx.record.run_id,
                    "event_type": "agent_run_done",
                    "fields": {
                        "status": ctx.record.status,
                        "tool_calls": ctx.tool_calls,
                        "llm_calls": ctx.llm_budget.calls,
                        "client": getattr(getattr(ctx, "scope", None), "client_id", "primary"),
                    },
                },
            )
            return answer
        finally:
            CURRENT_RUN.reset(token)
            ctx.memory_read = None
            ctx.memory_reads.clear()
            ctx.preference_read_hit = False
            ctx.memory_receipts.clear()
            ctx.memory_attempts.clear()
            ctx.memory_rejections.clear()
            if ctx.health_session is not None:
                await ctx.health_session.close()
                ctx.health_session = None

    # 模型没执行动作时常见的道歉话术，用于判断答复是否可被导航结果替换。
    _SCENE_APOLOGY = re.compile(
        "没认出来|没听懂|没识别|没带您|没给您带|无法带您|无法为您|抱歉|对不起|没找到|查不到"
    )

    async def _deliver_scene_action(self, ctx, answer: str) -> str:
        """模型漏调场景工具时，按原话确定性补执行一次。

        场景指令由 agent 本地解析（scene_local，直连点位库），口语话术归一、
        同义词、拼音兜底与多动作拆句都在本地完成，不再受 AI_WebApi 词表限制。
        但多轮上下文里模型仍可能整轮不调工具、只回道歉话术；此处不依赖模型
        决策，把原话整句交给场景工具，成功下发后用确定性话术替换道歉。
        """
        if ctx.record.action_delivery or not classify_business_query(ctx.query).scene:
            return answer
        if not tool_allowed(ctx, "navigate_scene"):
            return answer
        try:
            await _invoke_rule_tool(ctx, "navigate_scene", {"target": ctx.query}, origin="fallback")
        except DomainError as exc:
            logger.info(
                "scene fallback skipped",
                extra={
                    "run_id": ctx.record.run_id,
                    "event_type": "scene_fallback_skipped",
                    "fields": {"code": exc.code},
                },
            )
            return answer
        if not ctx.record.action_delivery:
            return answer
        names = [
            action.get("matchName")
            for result in ctx.record.results.values()
            for action in (result.outputs.get("actions") or {}).values()
            if action.get("status") == "matched" and action.get("matchName")
        ]
        logger.info(
            "scene fallback delivered",
            extra={
                "run_id": ctx.record.run_id,
                "event_type": "scene_fallback_delivered",
                "fields": {"actions": len(ctx.record.action_delivery), "names": names[:3]},
            },
        )
        notice = f"好的，这就带您去{names[0]}。" if names else "好的，已经为您带路。"
        if self._SCENE_APOLOGY.search(answer):
            return notice
        return answer if notice in answer else f"{answer}\n{notice}"
