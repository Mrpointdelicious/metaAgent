"""验证主 Agent 的记忆查询范围及旧工具调用的转换。"""

import pytest
from langchain_core.tools import StructuredTool
from pydantic import ValidationError

from meta_agent.memory.schemas import MemoryReadArgs


def test_relevant_prefers_requested_kinds_and_complete_stays_in_scope():
    args = MemoryReadArgs(query="  在家锻炼  ", categories=["routine"])
    assert args.query == "在家锻炼"
    assert args.kinds == ("routine",)
    assert args.allowed_kinds == ("routine", "goal")
    assert not args.preference_keys
    exact = MemoryReadArgs(
        mode="complete", categories=["routine", "symptom"], include_clinical=True
    )
    assert exact.allowed_kinds == exact.kinds == ("routine", "symptom")
    voice = MemoryReadArgs(categories=["preference"], topic="voice", include_clinical=True)
    assert voice.preference_keys == ("tone", "emotion")
    assert voice.allowed_kinds == voice.kinds == ()


def test_empty_categories_cover_only_permitted_records():
    ordinary = MemoryReadArgs(mode="complete")
    assert ordinary.kinds == ("routine", "goal")
    assert "tone" in ordinary.preference_keys
    clinical = MemoryReadArgs(mode="complete", include_clinical=True, cursor="opaque")
    assert set(clinical.allowed_kinds) == {
        "routine",
        "goal",
        "condition",
        "symptom",
        "allergy",
        "medication",
    }


@pytest.mark.parametrize(
    "args",
    [
        {"query": "字" * 241},
        {"categories": ["symptom"]},
        {"categories": ["goal", "condition"], "include_clinical": "true"},
        {"categories": ["preference"], "topic": "sleep"},
        {"categories": ["routine"], "patient_id": "another"},
        {"category": "habits", "categories": ["goal"]},
    ],
)
def test_invalid_scope(args):
    with pytest.raises(ValidationError):
        MemoryReadArgs.model_validate(args)


def test_existing_langchain_calls_keep_scope_without_advertising_legacy_fields():
    tool = StructuredTool.from_function(
        func=lambda **kwargs: MemoryReadArgs.model_validate(kwargs),
        name="read_patient_memory",
        description="读取本人记忆",
        args_schema=MemoryReadArgs,
    )
    assert not {"category", "also"}.intersection(tool.args)
    pair = tool.invoke({"category": "habits", "also": "preferences"})
    assert pair.allowed_kinds == ("routine",) and pair.preference_keys
    health = tool.invoke({"category": "health", "topic": "symptom"})
    assert health.include_clinical and health.allowed_kinds == ("symptom",)
    assert tool.invoke({"category": "all"}) == MemoryReadArgs(
        mode="complete", categories=["preference", "routine", "goal"]
    )
