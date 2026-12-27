"""对照 M2 记录的输入估算、主 Agent 的真实请求和模型上报用量。"""

import asyncio

import pytest
from langchain_core.messages import AIMessage
from langchain_core.messages.utils import count_tokens_approximately

from meta_agent.context import budget
from meta_agent.flows.default import Flow
from tests.helpers.integration import context
from tests.helpers.runtime import runtime
from tests.test_archive_model import payloads, records, trace_for
from tests.test_patient_memory import SCOPE, activate


@pytest.mark.parametrize("counter_failure", [False, True])
def test_usage_estimates_are_linked_to_the_same_model_call(monkeypatch, counter_failure):
    calls = []

    def count(messages, *, tools):
        calls.append((messages, tools))
        if counter_failure:
            raise ValueError("unsupported schema")
        return count_tokens_approximately(messages, tools=tools)

    monkeypatch.setattr(budget, "count_tokens_approximately", count)

    async def check():
        async with runtime() as (c, _):
            usage = {"input_tokens": 1234, "output_tokens": 3, "total_tokens": 1237}
            model = activate(c, [AIMessage(content="您好。", usage_metadata=usage)])
            ctx = context(c, "你好", scope=SCOPE)
            trace = trace_for(ctx)
            with trace.bind():
                await Flow(c.application).execute(ctx)
            assert len(model.seen) == len(calls) == 1
            messages, tools = calls[0]
            assert messages == model.seen[0]
            assert tools and [t.name for t in tools] == model.seen_tools[0]
            (built,) = records(trace, "context.built")
            (request,) = payloads(trace, "model.input")
            (response,) = payloads(trace, "model.output")
            assert request["context_ref"] == f"{built['seq']}#/data"
            assert request["model_call_id"] == response["model_call_id"]
            assert response["usage"]["input_tokens"] == usage["input_tokens"]
            assert built["data"]["estimated_tokens"] > 0
            observed = built["data"]["langchain_estimated_tokens"]
            if counter_failure:
                assert observed is None
            else:
                assert observed == count_tokens_approximately(messages, tools=tools)

    asyncio.run(check())
