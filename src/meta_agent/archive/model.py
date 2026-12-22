# 创建日期：2026-12-14
# 文件功能：采集模型输入、公开输出及工具调用关系。
"""Capture only public model messages, and link proposed calls to actual executions.

A graph can schedule several tools in independent tasks. The graph-local index is
shared via ContextVar, while the active tool is strictly task-local.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import AIMessage, ToolMessage

from meta_agent.archive.trace import active, capture, current_span, protect, span
from meta_agent.memory.schemas import MEMORY_TOOLS as MEMORY_NAMES

_ASSESSMENT_RULE = "assessment_report_intent_without_artifact"


@dataclass
class Proposal:
    model_id: str
    args_ref: str | None
    name: str
    logical_id: str | None = None
    consumed: bool = False


@dataclass
class GraphTrace:
    turn_start: int
    proposals: dict[str, Proposal | None] = field(default_factory=dict)
    final_ref: str | None = None


_GRAPH: ContextVar[GraphTrace | None] = ContextVar("archive_agent_graph", default=None)


@contextmanager
def graph_trace(turn_start: int):
    graph = GraphTrace(turn_start) if active() else None
    token = _GRAPH.set(graph)
    try:
        yield graph
    finally:
        _GRAPH.reset(token)
        if graph:
            for call_id, proposal in graph.proposals.items():
                if proposal and not proposal.consumed:
                    capture(
                        "transform",
                        stage="not_consumed" if proposal.logical_id else "not_executed",
                        model_call_id=proposal.model_id,
                        tool_call_id=call_id,
                        logical_call_id=proposal.logical_id,
                    )


def _public_content(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        # Provider-specific reasoning, image bytes and unparsed tool calls are private.
        return [
            {"type": "text", "text": item["text"]}
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
            else item
            if isinstance(item, str)
            else {"type": "omitted"}
            for item in value
        ]
    return None


def _calls(calls):
    projected = []
    for call in calls:
        name = call.get("name")
        result = {"name": name, "id": call.get("id")}
        if not name or name in MEMORY_NAMES:
            args = call.get("args")
            if isinstance(args, dict):
                content = args.get("content")
                if isinstance(content, dict):
                    protect(content.get("statement"), content.get("evidence_handle"))
            result["omitted"] = "restricted_arguments"
        else:
            result["args"] = call.get("args")
        projected.append(result)
    return projected


def _memory_receipt(text):
    try:
        body = json.loads(text)
    except (TypeError, ValueError):
        return {}
    if not isinstance(body, dict):
        return {}
    result = {k: body[k] for k in ("code", "status", "memory_id", "version") if k in body}
    if body.get("change") in ("created", "updated", "unchanged"):
        result["change"] = body["change"]
        if type(body.get("previous_version")) is int:
            result["previous_version"] = body["previous_version"]
    return result


def _message(message):
    if isinstance(message, tuple):
        return {"role": message[0], "content": _public_content(message[1])}
    if isinstance(message, str):
        return {"role": "human", "content": message}
    out = {
        "role": message.type,
        "message_id": message.id,
        "name": message.name,
        "content": _public_content(message.content),
    }
    if isinstance(message, AIMessage):
        out["tool_calls"] = _calls(message.tool_calls)
        out["invalid_tool_calls"] = _calls(message.invalid_tool_calls)
    if isinstance(message, ToolMessage):
        out["tool_call_id"] = message.tool_call_id
        if message.name in MEMORY_NAMES:
            out["content"] = _memory_receipt(message.content)
    return out


def _record_input(
    component,
    model,
    messages,
    *,
    prompt="",
    tools=(),
    schema=None,
    context_ref=None,
    restricted=False,
    tool_choice=None,
):
    if not active():
        return
    try:
        graph = _GRAPH.get()
        projected = [_message(m) for m in messages]
        start = None
        if graph:
            # Older history can reuse provider call IDs. Only match this turn's receipts.
            start = next(
                (i for i in range(len(projected) - 1, -1, -1) if projected[i]["role"] == "human"),
                len(projected),
            )
            for item in projected[start:]:
                if item["role"] != "tool":
                    continue
                proposal = graph.proposals.get(item.get("tool_call_id"))
                if proposal and proposal.logical_id:
                    proposal.consumed = True
                    item["logical_call_id"] = proposal.logical_id
        definitions = [
            {
                "name": t.name,
                "description": t.description,
                "schema": t.args_schema
                if isinstance(t.args_schema, dict)
                else t.args_schema.model_json_schema(),
            }
            for t in tools
        ]
        restricted = restricted or any(
            call.get("omitted") for item in projected for call in item.get("tool_calls", ())
        )
        model_name = getattr(model, "model_name", None) or getattr(model, "model", None)
        capture(
            "model.input",
            component=component,
            provider=type(model).__module__.split(".")[0],
            model_name=model_name if isinstance(model_name, str) else None,
            parameters={
                name: getattr(model, name)
                for name in ("temperature", "max_tokens", "max_retries")
                if isinstance(getattr(model, name, None), (int, float))
            },
            model_call_id=current_span(),
            turn_start_index=start,
            history_count_before_projection=graph.turn_start if graph else None,
            messages=projected,
            tools=definitions,
            system_prompt=prompt,
            context_ref=context_ref,
            tool_choice=tool_choice,
            response_schema=schema.model_json_schema() if schema else None,
            _state="redacted" if restricted else "full",
            _reason="restricted_memory" if restricted else None,
        )
    except Exception:
        capture(
            "model.input",
            component=component,
            _state="unavailable",
            _reason="model_input_projection_failed",
        )


def _record_output(component, response):
    if not active():
        return
    try:
        parsed = None
        if isinstance(response, dict) and "parsed" in response:
            parsed, response = response["parsed"], response.get("raw")
        if hasattr(parsed, "model_dump"):
            parsed = parsed.model_dump(mode="json")
        metadata = getattr(response, "response_metadata", {}) or {}
        calls = _calls(getattr(response, "tool_calls", []))
        invalid = _calls(getattr(response, "invalid_tool_calls", []))
        restricted = any(c.get("omitted") for c in calls + invalid)
        if isinstance(response, dict):
            parsed = response
        elif hasattr(response, "model_dump") and not hasattr(response, "content"):
            parsed = response.model_dump(mode="json")
        content = _public_content(getattr(response, "content", response))
        seq = capture(
            "model.output",
            component=component,
            model_call_id=current_span(),
            response_id=getattr(response, "id", None),
            public_content=content,
            model_version=metadata.get("model_name"),
            usage=getattr(response, "usage_metadata", None),
            finish_reason=metadata.get("finish_reason"),
            tool_calls=calls,
            invalid_tool_calls=invalid,
            parsed=parsed,
            _state="redacted" if restricted else "scoped" if content is None else "full",
            _reason="restricted_arguments"
            if restricted
            else "raw_message_unavailable"
            if content is None
            else None,
        )
        graph = _GRAPH.get()
        if graph is None:
            # SDK structured responses are not requests to execute business tools.
            return
        if not calls:
            graph.final_ref = f"{seq}#/data/public_content" if seq else None
            return
        capture(
            "decision",
            origin="model",
            decision_kind="tool_selection",
            model_call_id=current_span(),
            selected=[c["name"] for c in calls],
            tool_call_ids=[c["id"] for c in calls],
        )
        for i, call in enumerate(calls):
            cid = call["id"]
            ref = f"{seq}#/data/tool_calls/{i}/args" if seq and "args" in call else None
            # Duplicate IDs are ambiguous, including parallel same-name tools.
            if cid:
                graph.proposals[cid] = (
                    None if cid in graph.proposals else Proposal(current_span(), ref, call["name"])
                )
    except Exception:
        capture(
            "model.output",
            component=component,
            _state="unavailable",
            _reason="model_output_projection_failed",
        )


async def invoke_traced_model(
    model, component, prompt, *, response_schema=None, archive_prompt=None, **kwargs
):
    """Direct model calls keep exactly the original request, config and timeout."""
    if not active():
        return await model.ainvoke(prompt, **kwargs)
    with span("model", component):
        projected = prompt if archive_prompt is None else archive_prompt
        _record_input(
            component,
            model,
            [projected] if isinstance(projected, str) else projected,
            restricted=archive_prompt is not None,
            schema=response_schema,
        )
        response = await model.ainvoke(prompt, **kwargs)
        _record_output(component, response)
        return response


async def invoke_agent_model(
    request, handler, prompt, messages, tools, private_blocks, context_seq
):
    if not active():
        return await handler(request)
    with span("model", "agent"):
        for block in private_blocks:
            if block:
                prompt = prompt.replace(block, "\n[restricted_memory]")
        _record_input(
            "agent",
            getattr(request, "model", None),
            messages,
            prompt=prompt,
            tools=tools,
            context_ref=f"{context_seq}#/data" if context_seq else None,
            restricted=bool(private_blocks),
            tool_choice=getattr(request, "tool_choice", None),
        )
        response = await handler(request)
        for message in response.result:
            if isinstance(message, AIMessage):
                _record_output("agent", message)
        return response


@dataclass
class ToolCall:
    op: Any
    name: str
    origin: str
    call_id: str | None
    fields: frozenset
    proposal: Proposal | None
    bindings: dict
    validated: bool = False
    compact_ref: str | None = None


_TOOL: ContextVar[ToolCall | None] = ContextVar("archive_tool_call", default=None)


@contextmanager
def tool_trace(name, args, *, origin, call_id=None, bindings=()):
    """A single tool segment includes LangChain validation and the actual task."""
    if not active() or _TOOL.get() is not None:
        yield
        return
    graph = _GRAPH.get()
    proposal = graph.proposals.get(call_id) if graph else None
    if proposal and proposal.name != name:
        proposal = None
    with span("tool", name, origin=origin, tool_call_id=call_id) as op:
        if proposal:
            op.link("selected_by", proposal.model_id)
            proposal.logical_id = op.id
        if origin != "model":
            capture(
                "decision",
                decision_kind="tool_selection",
                origin=origin,
                selected=[name],
                rule_id={
                    "fallback": {
                        "navigate_scene": "missing_scene_action",
                        "get_assessment_result_analysis": _ASSESSMENT_RULE,
                        "generate_assessment_single_report": _ASSESSMENT_RULE,
                    }.get(name),
                    "prefetch": "patient_profile",
                }.get(origin),
            )
        restricted = name in MEMORY_NAMES
        capture(
            "tool.begin",
            name=name,
            origin=origin,
            tool_call_id=call_id,
            model_call_id=proposal.model_id if proposal else None,
            proposed_ref=proposal.args_ref if proposal else None,
            proposed_args=None if restricted else args,
            association="resolved" if proposal else "unresolved" if origin == "model" else "rule",
            _state="metadata_only" if restricted else "full",
            _reason="memory_tool" if restricted else None,
        )
        tool = ToolCall(
            op,
            name,
            origin,
            call_id,
            frozenset(args) if isinstance(args, dict) else frozenset(),
            proposal,
            {b.argument: b for b in bindings},
        )
        token = _TOOL.set(tool)
        try:
            yield
        finally:
            _TOOL.reset(token)


def _field_source(tool, key):
    pointer = "/" + str(key).replace("~", "~0").replace("/", "~1")
    source = {"path": pointer}
    if binding := tool.bindings.get(key):
        source.update(
            source="prior_result",
            source_id=binding.source_id,
            source_kind=binding.source_kind,
            field=binding.field,
        )
    elif key not in tool.fields:
        source["source"] = "schema_default"
    elif tool.origin == "model":
        source["source"] = "model"
        if tool.proposal and tool.proposal.args_ref:
            source["source_ref"] = tool.proposal.args_ref + pointer
    else:
        source["source"] = "rule"
    return source


def schema_rejection(exc):
    """Keep LangChain's original error receipt. Record locations, never rejected input."""
    if active():
        try:
            errors = [
                {"path": list(e["loc"]), "type": e["type"]}
                for e in exc.errors(include_input=False, include_context=False, include_url=False)
            ]
        except Exception:
            errors = []
        validated(None, executed=False, error="schema_rejected", validation_errors=errors)
    return "Tool input validation error"


def validated(args, task_id=None, *, executed=True, error=None, validation_errors=None):
    tool = _TOOL.get()
    if not tool or tool.validated:
        return
    tool.validated = True
    restricted = tool.name in MEMORY_NAMES
    if not executed:
        tool.op.status = "denied"
    capture(
        "tool.validated",
        name=tool.name,
        origin=tool.origin,
        task_id=task_id,
        logical_call_id=tool.op.id,
        tool_call_id=tool.call_id,
        model_call_id=tool.proposal.model_id if tool.proposal else None,
        proposed_ref=tool.proposal.args_ref if tool.proposal else None,
        validation="passed" if executed else "failed",
        executed=executed,
        error_code=error,
        validation_errors=validation_errors,
        validated_args=None if restricted else args,
        field_sources=[] if restricted else [_field_source(tool, key) for key in (args or {})],
        _state="metadata_only" if restricted else "full",
        _reason="memory_tool" if restricted else None,
    )


def _changed_paths(source, output, path=""):
    """Only path and transform, never a second copy of a removed private value."""
    if isinstance(source, dict) and isinstance(output, dict):
        for key, value in source.items():
            pointer = path + "/" + str(key).replace("~", "~0").replace("/", "~1")
            if key not in output:
                yield {"path": pointer, "reason": "omitted"}
            else:
                yield from _changed_paths(value, output[key], pointer)
    elif isinstance(source, list) and isinstance(output, list):
        if len(output) < len(source):
            yield {"path": path, "reason": "list_limit", "kept": len(output), "total": len(source)}
        for i, item in enumerate(output):
            yield from _changed_paths(source[i], item, f"{path}/{i}")
    elif isinstance(source, str) and source != output:
        yield {
            "path": path,
            "reason": "restricted_link" if "access_grant=" in source else "text_limit",
        }


def capture_compaction(task_id, body, compact, budget, source_seq):
    """Reference the authorized payload and record only the added evidence ID."""
    try:
        if source_seq and body.get("evidence_id"):
            source_ref = f"{source_seq}#/data/payload"
        else:
            source_seq = capture("transform", stage="tool_result", task_id=task_id, output=body)
            source_ref = f"{source_seq}#/data/output" if source_seq else None
        seq = capture(
            "transform",
            stage="compact_result",
            task_id=task_id,
            evidence_id=body.get("evidence_id"),
            input_refs=[source_ref] if source_ref else [],
            token_budget=budget,
            truncated=bool(compact.get("context_truncated")),
            changed_paths=list(_changed_paths(body, compact)),
            output=compact,
        )
        if (tool := _TOOL.get()) and seq:
            tool.compact_ref = f"{seq}#/data/output"
    except Exception:
        capture(
            "transform",
            stage="compact_result",
            task_id=task_id,
            _state="unavailable",
            _reason="compaction_projection_failed",
        )


def tool_receipt(result):
    tool = _TOOL.get()
    if not tool:
        return
    ok = getattr(result, "status", None) == "success"
    if tool.name in MEMORY_NAMES:
        content = _memory_receipt(getattr(result, "content", None))
        validated(None, executed=ok, error=None if ok else content.get("code"))
        capture(
            "transform",
            stage="memory_receipt",
            tool_call_id=tool.call_id,
            output=content,
            _state="metadata_only",
            _reason="memory_tool",
        )
    elif not tool.validated:
        validated(None, executed=False, error="schema_rejected" if not ok else "not_executed")
    elif isinstance(result, ToolMessage):
        capture(
            "transform",
            stage="tool_message",
            tool_call_id=tool.call_id,
            output=_message(result),
            input_refs=[tool.compact_ref] if tool.compact_ref else [],
        )


def answer_version(stage, text, **fields):
    capture("answer.version", stage=stage, text=text, projection_kind="observed", **fields)
