"""
创建日期：2026-11-11
文件功能：验证业务路由分类器（knowledge/navigation/scene/history/patient 标记）。

回归背景：「带我去四楼」能触发场景导航，「带我回四楼」「带我到四楼」却
识别不出——_COMMAND 正则只收录了「带我去」，没有「带回/带我到」等变体。
"""

from meta_agent.domains.business_routing import classify_business_query
from meta_agent.roles.prompts import SYSTEM_PROMPT


def test_explicit_scene_motion():
    for query in [
        "去四楼",
        "前往四楼",
        "带我去四楼",
        "带我回四楼",
        "带我到四楼",
        "带我去五楼并介绍六楼",
        "回到三楼",
        "请带我回四楼",
        "给我去一楼大厅",
    ]:
        assert classify_business_query(query).scene is True, query


def test_question_not_scene():
    for query in ["四楼有什么", "介绍五楼", "怎么去四楼", "评估室在哪"]:
        route = classify_business_query(query)
        assert route.scene is False, query


def test_history_beats_scene():
    # 「打开对话记录」虽是打开类动词，但按设计优先识别为历史对话意图。
    route = classify_business_query("帮我打开对话记录")
    assert route.history is True
    assert route.scene is False


def test_multi_intent_flags():
    route = classify_business_query("带我去五楼并介绍六楼")
    assert route.scene is True
    assert route.knowledge is True
    assert route.navigation_question is True


def test_history_flag():
    route = classify_business_query("带我去四楼并打开对话记录")
    assert route.scene is True
    assert route.history is True


def test_uncertain_not_scene():
    for query in ["能不能带我去四楼", "如果想去四楼怎么办"]:
        route = classify_business_query(query)
        assert route.scene is False, query


def test_open_record_page_is_scene():
    # 回归背景：「打开训练报告」「打开就诊记录」按提示词口径是打开页面的界面指令，
    # 但被 _PATIENT 词（训练报告）误判成患者查询，navigate_scene 被禁用。
    for query in ["打开训练报告", "帮我打开训练报告", "打开就诊记录", "请打开病历信息"]:
        route = classify_business_query(query)
        assert route.scene is True, query
        assert route.patient is False, query


def test_time_record_query_is_patient():
    # 带时间的记录请求（Dify 指令分流 code 1 的 "2"）是患者数据查询，
    # 即使动词是「打开」也查数据，不进场景跳转。
    for query in ["打开今天的训练记录", "查看今天的训练记录", "看昨天的训练报告", "修改病历"]:
        route = classify_business_query(query)
        assert route.patient is True, query
        assert route.scene is False, query
        assert route.record_query is True, query


def test_scale_and_training_intent_is_scene():
    # 量表/训练意图（"0"/"1"）走场景指令：量表→评估室映射由 scene_local 完成。
    for query in ["我想做ADL量表", "做量表", "做AD8量表", "我想做训练", "做康复训练"]:
        assert classify_business_query(query).scene is True, query


def test_scale_question_not_scene():
    # 问量表是什么 → 知识问答，不能因量表关键词进场景跳转。
    for query in ["ADL量表是什么", "MMSE怎么用", "什么是认知训练"]:
        route = classify_business_query(query)
        assert route.scene is False, query
        assert route.knowledge is True, query


def test_scale_time_query_is_patient_record_query():
    """量表时间/类型共现必须走逐条历史查询，不能被当成做量表场景或概览查询。"""
    for query in [
        "具体的安排时间和量表类型",
        "量表什么时候做的",
        "查一下量表测评时间",
        "蒙特利尔量表是哪天测的",
        "后面还排了哪些量表",
    ]:
        route = classify_business_query(query)
        assert route.scale_time_query is True, query
        assert route.patient is True, query
        assert route.record_query is True, query
        assert route.scene is False, query


def test_scale_time_query_guidance_uses_history_not_context():
    hint = classify_business_query("具体的安排时间和量表类型").guidance()
    assert "get_assessment_patient_history" in hint
    assert "测评时间" in hint
    assert "量表名称" in hint
    assert "安排时间" in hint
    assert "get_assessment_patient_context" in hint  # 明确禁止用概览代替


def test_scale_intent_without_time_remains_scene():
    """没有时间/安排语义时，做量表仍是场景指令，不能被新标记误伤。"""
    for query in ["我想做ADL量表", "做量表", "做AD8量表"]:
        route = classify_business_query(query)
        assert route.scale_time_query is False, query
        assert route.scene is True, query


def test_tour_report_query_uses_iretour_not_irego():
    """步道/旅途是 IReTour，不能被下肢机器人 iReGo 的报告顶掉。"""
    for query in ["查步道报告", "旅途报告", "查看智能步道训练历史", "查多功能智能康复步道报告"]:
        route = classify_business_query(query)
        assert route.tour_query is True, query
        assert route.patient is True, query
        hint = route.guidance()
        assert "get_iretour_patient_history" in hint, query
        assert "get_irego_patient_history" in hint, query
        assert "下肢机器人" in hint, query


def test_open_tour_report_remains_scene():
    """「打开步道报告」是界面指令，不能被当成数据查询。"""
    route = classify_business_query("打开步道报告")
    assert route.scene is True
    assert route.tour_query is False
    assert route.patient is False


def test_conservative_planner_maps_tour_alias_to_iretour():
    """离线兜底解析器也要把中文步道别名落到 iretour，而不是 irego。"""
    import asyncio

    from meta_agent.context.budget import LLMBudget
    from meta_agent.contracts import ConversationState
    from meta_agent.planning.parser import ConservativePlanner

    decision = asyncio.run(
        ConservativePlanner().parse("查步道报告", ConversationState(), LLMBudget())
    )
    assert decision.decision == "execute"
    assert len(decision.goals) == 1
    goal = decision.goals[0]
    assert goal.kind == "iretour"
    assert goal.domain == "iretour"
    assert goal.iretour is not None
    assert goal.irego is None


def test_partial_report_name_is_patient():
    """「下肢报告」「上肢报告」这类按部位叫的报告是查患者数据，不是界面指令。"""
    for query in ["查下肢报告", "查看下肢报告", "查上肢报告", "我的康复报告在哪"]:
        route = classify_business_query(query)
        assert route.patient is True, query
        assert route.scene is False, query


def test_partial_report_name_with_open_verb_is_scene():
    """「打开下肢报告」仍是打开页面的界面指令（提示词口径）。"""
    route = classify_business_query("打开下肢报告")
    assert route.scene is True
    assert route.patient is False


def test_patient_guidance_names_tools():
    """患者数据路由必须点名具体工具，否则模型没有落点会自由作答（实测 steps 0）。"""
    hint = classify_business_query("查下肢报告").guidance()
    assert "get_irego_patient_history" in hint
    assert "get_assessment_patient_history" in hint


def test_short_followup_is_marked():
    """「查」「好」这类承接上一轮的省略追问要有 followup 标记与提示。"""
    for query in ["查", "查吧", "看看", "好"]:
        route = classify_business_query(query)
        assert route.followup is True, query
        assert route.scene is False, query
        assert "上一轮" in route.guidance(), query
    assert classify_business_query("查下肢报告").followup is False


def test_weather_chat_not_patient():
    """闲聊含「今天」不能被当成带时间的记录查询。"""
    for query in ["今天天气怎么样", "我看今天天气不错"]:
        route = classify_business_query(query)
        assert route.patient is False, query
        assert route.record_query is False, query


def test_hospital_operations_flagged():
    """运营数据请求要单独标记：它走 query_hospital_operations，不是患者数据也不是场景。"""
    for query in [
        "查医院运营数据",
        "医院运营数据",
        "今天门诊量多少",
        "床位使用率怎么样",
        "查一下运营报表",
    ]:
        route = classify_business_query(query)
        assert route.hospital_ops is True, query
        assert route.patient is False, query
        assert route.scene is False, query


def test_hospital_operations_guidance_states_permission():
    """运营数据提示必须点名工具并说明权限边界，否则模型会编造数字或指路看大屏。"""
    hint = classify_business_query("查医院运营数据").guidance()
    assert "query_hospital_directory" in hint
    assert "query_hospital_operations" in hint


def test_navigation_unaffected_by_hospital_ops():
    """「我要去五楼」仍是场景指令，不能被运营数据口径误伤。"""
    route = classify_business_query("我要去五楼")
    assert route.scene is True
    assert route.hospital_ops is False


def test_prompt_requires_record_facts_before_followup():
    """已有训练记录时必须先报事实，不能反问工具已返回的时间/地点/次数/项目。"""
    assert "必须先报出工具已确认的具体事实" in SYSTEM_PROMPT
    assert "不得反问患者工具已经返回的日期、地点、次数或项目" in SYSTEM_PROMPT


def test_general_knowledge_questions_are_flagged():
    """外部地理/高校/通识科普属通用常识，可直接用通用知识回答，不强制检索本院资料。"""
    for query in ["介绍北京大学", "上海在哪", "介绍上海大学", "高血压是什么", "什么是糖尿病"]:
        route = classify_business_query(query)
        assert route.general_knowledge is True, query
        assert route.knowledge is True, query
        assert route.patient is False, query


def test_local_scene_knowledge_is_not_general():
    """本院布局/界面/设备/服务类介绍仍走资料检索，不能被当成通用常识编造。"""
    for query in [
        "二层评估室在哪",
        "这个按钮干什么用",
        "康复机器人怎么用",
        "个人中心是什么",
    ]:
        route = classify_business_query(query)
        assert route.general_knowledge is False, query
        assert route.knowledge is True, query


def test_general_knowledge_excluded_for_patient_ops_navigation():
    """患者数据、运营数据、问路、混合场景不能因为含介绍词就被判为通用常识。"""
    for query in ["查我的下肢报告", "门诊量是多少", "怎么去四楼", "带我去五楼并介绍六楼"]:
        route = classify_business_query(query)
        assert route.general_knowledge is False, query


def test_general_knowledge_guidance_allows_direct_answer():
    """通用常识提示须明确可直接答、且不要把话题拐到身体不适。"""
    hint = classify_business_query("介绍北京大学").guidance()
    assert "可直接用通用知识" in hint
    assert "不必检索本院资料库" in hint
    assert "不要反问用户身体是否舒服" in hint


def test_prompt_knowledge_class_has_no_health_followup():
    """知识问答禁止套用「身体还难受吗」这类健康追问话术。"""
    assert "通用常识类" in SYSTEM_PROMPT
    assert "不必检索本院资料库" in SYSTEM_PROMPT
    assert "不要追问，尤其不要问" in SYSTEM_PROMPT
