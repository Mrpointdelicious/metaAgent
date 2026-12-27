"""验证记忆读取在模型及工具留档中的参数脱敏。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from langchain_core.messages import AIMessage, ToolMessage

from meta_agent.archive.model import (
    graph_trace,
    invoke_traced_model,
    tool_receipt,
    tool_trace,
    validated,
)
from meta_agent.archive.scrub import MASK
from meta_agent.archive.trace import RunTrace


def test_memory_read_hides_query_and_cursor_but_keeps_scope_and_other_queries():
    name = "read_patient_memory"
    fields = {"categories": ["routine"], "mode": "relevant", "topic": "activity"}
    args = {**fields, "query": "private-summary", "cursor": "private-page"}
    call = {"name": name, "id": "read-1", "args": args}
    other = {"name": "search_knowledge", "id": "other", "args": {"query": "ordinary"}}
    proposal = AIMessage(
        content="",
        tool_calls=[call, other],
        invalid_tool_calls=[{"name": name, "id": "bad", "args": '{"query":"private-broken'}],
    )
    receipt = ToolMessage(
        name=name,
        tool_call_id=call["id"],
        content=json.dumps({"status": "success", "next_cursor": "private-next"}),
    )
    trace = RunTrace({"run_id": "memory-read"}, None)

    async def check():
        model = SimpleNamespace(ainvoke=AsyncMock(side_effect=[proposal, AIMessage("已回答")]))
        with trace.bind(), graph_trace(0):
            await invoke_traced_model(model, "agent", "我的习惯")
            with tool_trace(name, args, origin="model", call_id=call["id"]):
                validated(args, "task")
                tool_receipt(receipt)
            await invoke_traced_model(model, "agent", [proposal, receipt])

    asyncio.run(check())
    assert not trace.gaps and "private-" not in json.dumps(trace.records)
    assert proposal.tool_calls[0]["args"]["query"] == "private-summary"
    events = {r["type"]: r["data"] for r in trace.records}
    stored_proposal, stored_receipt = events["model.input"]["messages"]
    first_output = next(r["data"] for r in trace.records if r["type"] == "model.output")
    assert first_output["tool_calls"][1]["args"] == other["args"]
    for projected in (
        first_output["tool_calls"][0]["args"],
        events["tool.begin"]["proposed_args"],
        events["tool.validated"]["validated_args"],
        stored_proposal["tool_calls"][0]["args"],
    ):
        assert projected == {**fields, "query": MASK, "cursor": MASK}
    assert json.loads(stored_receipt["content"])["next_cursor"] == MASK
