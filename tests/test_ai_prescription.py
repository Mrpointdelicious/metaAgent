"""
创建日期：2026-11-16
文件功能：验证 AI推荐处方（新建处方）链路：参数合并、处方类型补全、排班时段、
         单/多疾病输出契约，以及 dry_run 下的端到端行为。
"""

import asyncio
import json
import random
import time
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import meta_agent.flows.ai_prescription as prescription
from meta_agent.flows.ai_prescription import params as params_mod
from meta_agent.flows.ai_prescription import render, slots, webyun
from meta_agent.orchestration.identity import TrustedScope
from meta_agent.orchestration.resources import ResourceGrant

EXTRACTION = {
    "疾病": "脑卒中",
    "机器人类型": "下肢机器人",
    "训练模式": ["行走游戏", "平衡游戏"],
    "疾病判断依据": {"脑卒中": "患者自述走路不稳需要步态训练"},
    "地点": "上海",
    "时间": "2026-11-17 下午",
    "量表": "ADL量表-Barthel指数",
}


class _Memory:
    def __init__(self):
        self.vars = {}
        self.turns = []

    def get_variable(self, key, default=None):
        return self.vars.get(key, default)

    def set_variable(self, key, value):
        self.vars[key] = value


class _Budget:
    async def take(self):  # noqa: D401 - 测试桩
        return None


class _Model:
    def __init__(self, gate=True, extraction=None):
        self.gate = gate
        self.extraction = extraction if extraction is not None else EXTRACTION
        self.prompts = []

    async def ainvoke(self, prompt, config=None):  # noqa: ARG002
        self.prompts.append(prompt)
        if "has_medical_location_time" in prompt:
            payload = {"has_medical_location_time": self.gate}
            return SimpleNamespace(content=json.dumps(payload))
        if "医疗信息结构化抽取与疾病推断助手" in prompt:
            return SimpleNamespace(content=json.dumps(self.extraction, ensure_ascii=False))
        if "固定地点" in prompt:
            return SimpleNamespace(content="上海金矢机器人")
        return SimpleNamespace(content="")


def _clinical_scope(capability: str) -> TrustedScope:
    """构造带可信就诊授权的临床范围（ConsultationClient 会按能力校验）。"""
    scope = TrustedScope(
        "tenant",
        "doctor",
        role="clinician",
        consultation_id="consult-1",
        agent_kind="ai_prescription",
    )
    grant = ResourceGrant(
        tenant_id="tenant",
        user="doctor",
        role="clinician",
        client_id="primary",
        expires_at=int(time.time()) + 3600,
        capabilities=frozenset({capability}),
        consultation_id="consult-1",
        patient_ref="patient_scope_v2_synthetic",
        patient_phone="13000000001",
        requester_phone="13000000002",
    )
    return replace(scope, resource_grant=grant)


def _ctx(query="患者脑卒中后走路不稳，想在上海做康复训练，明天下午有号吗？"):
    return SimpleNamespace(
        query=query,
        scope=_clinical_scope("clinical.prescription"),
        record=SimpleNamespace(run_id="run_rx", metrics={}, goal_statuses={}, status="running"),
        memory=_Memory(),
        settings=SimpleNamespace(
            dry_run=True,
            prescription_auto_create=False,
            prescription_api_base="http://127.0.0.1:9",
            webyun_login_phone="",
            knowledge_corpus_path="missing-corpus.json",
        ),
        business_inputs={},
        llm_budget=_Budget(),
    )


# ------------------------- 参数合并 -------------------------


def test_merge_params_maps_games_and_device():
    merged = params_mod.merge_params(EXTRACTION, "", random.Random(0))

    assert merged["disease"] == "脑卒中"
    assert merged["is_multi_disease"] == 1
    assert merged["DeviceType"] == "iReGo"
    assert merged["SerialNumber"] == "iReGo-H000000000"
    assert merged["GameFunc"] == "行走游戏,平衡游戏"
    # 游戏名/图标来自游戏库，数量与训练模式对齐
    assert len(merged["GameName"].split(",")) == 2
    assert len(merged["GameIcon"].split(",")) == 2
    stored = json.loads(merged["params_json"])
    assert stored["disease"] == "脑卒中" and stored["scale"] == "ADL量表-Barthel指数"


def test_merge_params_prefers_new_values_and_falls_back_to_old():
    old = json.dumps({"疾病": "脊髓损伤", "地点": "北京", "量表": "ADL量表-Barthel指数"})
    merged = params_mod.merge_params({"疾病": "脑卒中"}, old, random.Random(0))

    assert merged["disease"] == "脑卒中"
    assert merged["location"] == "北京"
    assert merged["scale"] == "ADL量表-Barthel指数"
    # 训练模式没给过 → 没有设备
    assert merged["DeviceType"] is None


def test_merge_params_multi_disease_counts_names():
    merged = params_mod.merge_params(
        {"疾病": ["脑卒中", "脊髓损伤"], "训练模式": ["单臂游戏"]}, "", random.Random(0)
    )

    assert merged["disease"] == "脑卒中, 脊髓损伤"
    assert merged["is_multi_disease"] == 2
    assert merged["DeviceType"] == "iReMo"


def test_merge_params_unknown_disease_is_zero():
    merged = params_mod.merge_params({"疾病": None}, "", random.Random(0))
    assert merged["disease"] == "未知"
    assert merged["is_multi_disease"] == 0


def test_parse_json_like_tolerates_fence_and_unquoted_values():
    assert params_mod.parse_json_like('```json\n{"疾病": "脑卒中"}\n```') == {"疾病": "脑卒中"}
    assert params_mod.parse_json_like('{"疾病": 脑卒中}') == {"疾病": "脑卒中"}
    assert params_mod.parse_json_like("不是 JSON") == {}


# ------------------------- 处方类型与请求体 -------------------------


def test_missing_types_lists_absent_codes():
    assert webyun.missing_types([]) == ["0", "1", "2", "3", "4"]
    assert webyun.missing_types([{"Type": 0}, {"Type": 2}]) == ["1", "3", "4"]


def test_build_payloads_covers_offline_and_online_types():
    merged = params_mod.merge_params(EXTRACTION, "", random.Random(0))
    content = {"Evaluation": "ADL评定", "Treatment": "步行训练", "Drug": "", "Device": "x"}
    payloads = webyun.build_payloads(merged, ["0", "1", "2", "3", "4"], content, random.Random(0))

    by_type = {item["Type"]: item for item in payloads}
    assert set(by_type) == {0, 1, 2, 3}
    assert by_type[1]["Name"] == "脑卒中线下处方"
    offline = json.loads(by_type[1]["Content"])
    assert offline[0]["DeviceType"] == "iReGo"
    assert 20 <= offline[0]["SettingTime"] <= 30
    assert json.loads(by_type[0]["Content"])[0]["ScaleName"] == "ADL量表-Barthel指数"
    assert json.loads(by_type[3]["Content"])[0]["ScaleName"] == "步行训练"


def test_build_payloads_skips_offline_without_game():
    merged = params_mod.merge_params({"疾病": "脑卒中"}, "", random.Random(0))
    payloads = webyun.build_payloads(merged, ["1"], {}, random.Random(0))
    assert payloads == []


# ------------------------- 排班时段 -------------------------


def test_available_slots_fills_default_slots_and_filters_date():
    schedule = {"2026/11/17": [{"Time": "09:00-10:00", "Used": 1}]}
    found = slots.available_slots(schedule, "2026/11/17", "上午")

    assert "2026/11/17 09:00-10:00" not in found
    assert "2026/11/17 10:00-11:00" in found
    # 下午的时段被「上午」过滤掉
    assert not any("14:00" in item for item in found)


def test_pick_slot_falls_back_to_target_date_when_full():
    # 全部时段占满 → 按目标日期 + 时段兜底；目标日期是「未来某天」时原样返回。
    target = (datetime.now() + timedelta(days=2)).strftime("%Y/%m/%d")
    schedule = {
        target: [{"Time": slot["Time"], "Used": 1} for slot in slots.DEFAULT_TIME_SLOTS],
    }
    picked = slots.pick_slot(schedule, target, "下午", random.Random(0))
    assert picked == f"{target} 14:00-15:00"


def test_pick_slot_bumps_today_to_tomorrow_when_full():
    # 目标日期是「今天」且时段全部占满/已结束 → 推到明天兜底。
    today = datetime.now().strftime("%Y/%m/%d")
    schedule = {
        today: [{"Time": slot["Time"], "Used": 1} for slot in slots.DEFAULT_TIME_SLOTS],
    }
    picked = slots.pick_slot(schedule, today, "下午", random.Random(0))
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y/%m/%d")
    assert picked == f"{tomorrow} 14:00-15:00"


# ------------------------- 排班与机构名契约（ScheduleInfo 为唯一来源） -------------------------


def test_extract_occupied_slots_reads_used_slots_from_schedule():
    """占用时段以 ScheduleInfo.Schedule 的 Used=1 表达，只读取显式排班表。"""
    schedule = {
        "2026/11/17": [
            {"Time": "09:00-10:00", "Used": 1},
            {"Time": "10:00-11:00", "Used": 0},
        ],
        "2026/11/18": [{"Time": "14:00-15:00", "Used": 1}],
    }

    assert slots.extract_occupied_slots(schedule) == [
        "2026/11/17 09:00-10:00",
        "2026/11/18 14:00-15:00",
    ]


def test_pick_slot_uses_recommended_free_slot():
    """只留一个空闲时段 Used=0 时直接选它；没有空闲才按目标日期兜底。"""
    target = (datetime.now() + timedelta(days=2)).strftime("%Y/%m/%d")
    schedule = {
        target: [
            {"Time": slot["Time"], "Used": 0 if slot["Time"] == "14:00-15:00" else 1}
            for slot in slots.DEFAULT_TIME_SLOTS
        ]
    }

    assert slots.pick_slot(schedule, target, "下午", random.Random(0)) == f"{target} 14:00-15:00"


def test_schedule_of_does_not_rebuild_from_hospitals():
    """新版只认显式 ScheduleInfo；Hospitals[].occupied_slots 不再被反建成排班。"""
    item = {
        "Hospitals": [{"Name": "康复医院C", "occupied_slots": ["2026/11/17 09:00-10:00"]}]
    }
    assert render._schedule_of(item, {}) == []

    detail = {"ScheduleInfo": [{"TenantName": "康复医院C", "Schedule": {}}]}
    assert render._schedule_of(item, detail) == detail["ScheduleInfo"]


def test_schedule_of_prefers_explicit_schedule_info():
    """item 自带的 ScheduleInfo 优先，不被详情覆盖。"""
    explicit = [{"TenantName": "原始医院", "Schedule": {"2026/11/17": []}}]
    item = {"ScheduleInfo": explicit, "Hospitals": [{"Name": "不应出现", "occupied_slots": []}]}
    assert render._schedule_of(item, {}) == explicit


def test_nearest_hospitals_collects_tenant_names_from_schedule_info():
    """机构名只从详情的 ScheduleInfo.TenantName 收集后交给 LLM 筛选。"""

    class _LocationModel:
        def __init__(self):
            self.prompts = []

        async def ainvoke(self, prompt, config=None):  # noqa: ARG002
            self.prompts.append(prompt)
            return SimpleNamespace(content="医院A")

    ctx = _ctx()
    model = _LocationModel()
    details = {
        "1": {"ScheduleInfo": [{"TenantName": "医院A"}]},
        "2": {"ScheduleInfo": [{"TenantName": "医院B"}, {"TenantName": "医院C"}]},
        "3": {"ScheduleInfo": []},
    }

    selected = asyncio.run(prescription._nearest_hospitals(ctx, model, "上海", details))

    assert selected == "医院A"
    assert "医院A" in model.prompts[0]
    assert "医院B" in model.prompts[0]
    assert "医院C" in model.prompts[0]


# ------------------------- 输出契约 -------------------------


def _online(name, indication="脑卒中", type_code=0):
    return {
        "Id": name,
        "Name": name,
        "Indication": indication,
        "Prescription": "",
        "Details": [],
        "Type": type_code,
    }


def _offline(name, indication="脑卒中"):
    return {
        "Id": name,
        "Name": name,
        "Indication": indication,
        "Prescription": "",
        "Hospitals": [],
        "Details": [],
        "time_slot_recommendation": [
            {"Hospital": "上海金矢机器人", "Time": "2026/11/17 14:00-15:00"}
        ],
        "Type": 1,
    }


def test_single_output_trims_and_summarizes():
    online = [_online(f"线上{i}") for i in range(8)]
    offline = [_offline(f"线下{i}") for i in range(10)]

    result = render.single_output(online, offline, {"脑卒中": "走路不稳"})

    assert len(result["online_prescriptions"]) == 6
    assert len(result["offline_prescriptions"]) == 8
    assert result["summary"].startswith("根据走路不稳推荐相关处方。")
    assert "推荐地点：上海金矢机器人" in result["summary"]


def test_multi_output_allocates_per_disease_and_merges():
    online = [_online("脑卒中线上处方", "脑卒中"), _online("脊髓损伤线上处方", "脊髓损伤")]
    offline = [_offline("脑卒中线下处方", "脑卒中")]
    reasons = {"脑卒中": "走路不稳", "脊髓损伤": "双下肢无力"}

    result = render.multi_output(online, offline, ["脑卒中", "脊髓损伤"], reasons)

    online_ids = {item["Id"] for item in result["online_prescriptions"]}
    assert online_ids == {"脑卒中线上处方", "脊髓损伤线上处方"}
    assert "针对脊髓损伤" in result["summary"] or "双下肢无力" in result["summary"]


# ------------------------- 端到端 -------------------------


def test_flow_returns_three_field_json_in_dry_run():
    ctx = _ctx()
    answer = asyncio.run(prescription.run_prescription(ctx, ctx.query, _Model()))

    payload = json.loads(answer)
    assert set(payload) == {"online_prescriptions", "offline_prescriptions", "summary"}
    assert len(payload["online_prescriptions"]) == 2
    assert payload["offline_prescriptions"][0]["time_slot_recommendation"][0]["Hospital"]
    assert ctx.record.metrics["prescription_mode"] == "single"
    # 会话变量按 Dify 语义累积
    assert ctx.memory.get_variable("talk")
    assert json.loads(ctx.memory.get_variable("params_json"))["disease"] == "脑卒中"


def test_flow_short_circuits_without_medical_signal():
    ctx = _ctx("你好呀")
    answer = asyncio.run(prescription.run_prescription(ctx, ctx.query, _Model(gate=False)))

    empty = {"online_prescriptions": [], "offline_prescriptions": [], "summary": ""}
    assert json.loads(answer) == empty
    assert ctx.record.metrics["prescription_mode"] == "no_signal"


def test_flow_short_circuits_when_no_rehab_disease():
    ctx = _ctx()
    model = _Model(extraction={"疾病": None, "地点": "上海"})
    answer = asyncio.run(prescription.run_prescription(ctx, ctx.query, model))

    assert json.loads(answer)["summary"] == ""
    assert ctx.record.metrics["prescription_mode"] == "no_disease"


def test_flow_requires_model():
    ctx = _ctx()
    with pytest.raises(Exception) as excinfo:
        asyncio.run(prescription.run_prescription(ctx, ctx.query, None))
    assert "model_unavailable" in str(excinfo.value) or "模型" in str(excinfo.value)
