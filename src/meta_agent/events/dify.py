"""
创建日期：2026-09-12
文件功能：将原生终态事件适配为交互聊天文本、报表与 SSE，不重放场景动作。
"""

import json
import re
from typing import Any

from meta_agent.adapters.chat_content import (
    clinical_text,
    extract_display_text,
    history_save_failure,
    normalize_artifact_item,
    open_history_url,
    sanitize_display_text,
    sanitize_history_text,
    scene_action,
)
from meta_agent.contracts import RunRecord
from meta_agent.domains.routing import CLINICAL_BRANCHES


def history_text(event, branch=""):
    text = event.payload.get("text", "")
    branch = branch or (event.goal_id or "").partition(":")[0]
    if branch in CLINICAL_BRANCHES:
        return sanitize_history_text(clinical_text(text, branch), is_consultation=True)
    return sanitize_history_text(text)


def settled_events(record):
    """阻塞响应与 M1 保存使用同一套修订选择规则。"""
    visible = {}
    event_keys = {}
    failures = {}
    artifacts = {}
    for event in record.events:
        if event.type in {"answer_part", "clarification"}:
            replaced_key = event_keys.get(event.payload.get("replaces"))
            key = event.goal_id or replaced_key or event.event_id
            if replaced_key is not None and replaced_key != key:
                visible.pop(replaced_key, None)
                # Later revisions may still refer to an event from the previous goal.
                event_keys = {
                    event_id: key if value == replaced_key else value
                    for event_id, value in event_keys.items()
                }
            visible[key] = event
            event_keys[event.event_id] = key
        elif event.type == "task_failed":
            failures[event.goal_id or event.event_id] = event.payload["text"]
        elif event.type == "artifact_ready":
            artifacts[event.payload["artifact_ref"]] = event.model_dump(mode="json")["payload"]
    return visible, failures, artifacts


def structured_fields(answer: str) -> dict:
    """Read a server-generated five-key object or one top-level SSE field."""
    if not isinstance(answer, str) or not answer.startswith(("{", '"actions":', '"artifacts":')):
        return {}
    try:
        fields = json.loads(answer if answer.startswith("{") else "{" + answer.rstrip(",") + "}")
    except (ValueError, RecursionError):
        return {}
    if not isinstance(fields, dict):
        return {}
    if answer.startswith("{") and set(fields) != {
        "text",
        "voice",
        "actions",
        "artifacts",
        "timestamp",
    }:
        return {}
    return fields


def dispatched_action_ids(frame: dict) -> list[str]:
    if frame.get("event") != "message":
        return []
    return [
        item["action_id"]
        for item in structured_fields(frame.get("answer", "")).get("actions", [])
        if isinstance(item, dict) and item.get("action_id")
    ]


# 场景指令标签到新 answer.actions[].type 的映射（与规划稿一致）。
_SCENE_ACTION_TYPES = {
    "Telepor": "telepor",
    "ScenePoint": "scene_point",
    "ClickPoint": "click_point",
    "GamePoint": "game_point",
}
_SCENE_CODE_VALUE = re.compile(r"^\[(Telepor|ScenePoint|ClickPoint|GamePoint):\](\d+)$")


def _pack_action(action: dict) -> dict:
    """把现有 action_ready 投影转成规划稿的动作对象（type + target_id）。"""
    code = action.get("command_code") or ""
    matched = _SCENE_CODE_VALUE.fullmatch(code)
    if matched:
        action_type = _SCENE_ACTION_TYPES[matched.group(1)]
        target_id: Any = int(matched.group(2))
    else:
        # 未知指令保留原样，避免丢失；前端可据 command_code 自行处理。
        action_type = action.get("type") or "scene_command"
        target_id = action.get("target_id")
    packed = {
        "action_id": action.get("action_id") or "",
        "command_order": action.get("command_order", 1),
        "type": action_type,
        "target_id": target_id,
    }
    # 打开历史对话记录这类跳转动作，前端需要用 url 打开页面，必须保留。
    if url := action.get("url"):
        packed["url"] = url
    return packed


def _history_web_url(record) -> str:
    """从本轮成功的 open_chat_history 任务结果直取聊天页 web 地址。

    旧接口格式把 [web]<url> 前置到回答文本里交给前端打开；改五键后这条前缀被
    sanitize 剥掉，改由 artifacts/actions 承载。此处不依赖 AnswerView 时序，
    只认本轮已成功落证据的工具结果，避免动作/制品漂移或丢失。
    """
    for task_id, result in (record.results or {}).items():
        outputs = getattr(result, "outputs", None) or {}
        if outputs.get("tool_name") == "open_chat_history" and getattr(result, "status", "") in {
            "succeeded",
            "partial",
        }:
            url = open_history_url(record, task_id)
            if url:
                return url
    return ""


def _pack_artifacts(items: list[dict]) -> list[dict]:
    """把现有制品投影转成规划稿的 artifacts（Cweb 图片 / web 页面）。

    规划稿要求每张报告图（Cweb）与配套页（web）成对出现：Cweb 始终输出
    （优先 display_url，回退 url），有 page_url 时紧随其后追加一条 web。
    """
    packed = []
    for item in items:
        cweb_url = item.get("display_url") or item.get("url", "")
        packed.append(
            {
                "type": "Cweb",
                "artifact_ref": item.get("artifact_ref", ""),
                "url": cweb_url,
                "evidence_id": item.get("evidence_id", ""),
            }
        )
        if page_url := item.get("page_url"):
            packed.append({"type": "web", "url": page_url})
    return packed


# language 档 -> 音色 ID。en=WeJack 英文男声 101050，方言女声优先。
# 英文/方言音色按中性播报，不下发 EmotionCategory；仅普通话默认音色 101001 下发情感。
_LANG_VOICE = {"en": 101050, "四川话": 404004, "川话": 404004, "粤语": 101019}
_DEFAULT_VOICE = 101001

# 腾讯云实时语音合成 EmotionCategory 全量合法枚举 -> EmotionIntensity（范围 [50,200]）。
# 明确情感档用 120 表达语气强度；中性、播报、客服风格保持默认 100。
_EMOTION_INTENSITY = {
    "neutral": 100,
    "sad": 120,
    "happy": 120,
    "angry": 120,
    "fear": 120,
    "news": 100,
    "story": 100,
    "radio": 100,
    "poetry": 100,
    "call": 100,
    "sajiao": 120,
    "disgusted": 120,
    "amaze": 120,
    "peaceful": 120,
    "exciting": 120,
    "aojiao": 120,
    "jieshuo": 100,
}


def _pack_voice(actions, lang, tone="", emotion=""):
    """按 language 档选音色：en/方言用对应音色且去掉情感参数，普通话默认 101001。

    普通话多情感音色的情感优先级：
      本轮明确语气词(emotion) > 场景动作(call) > 长期 tone 偏好(warm→peaceful) > neutral。
    emotion 只接受腾讯云合法枚举，非法值忽略。方言/英文音色一律不带情感参数。
    """
    voice_type = _LANG_VOICE.get(lang, _DEFAULT_VOICE)
    voice = {"VoiceType": voice_type}
    if voice_type not in _LANG_VOICE.values():
        if emotion in _EMOTION_INTENSITY:
            category = emotion
        elif actions:
            category = "call"
        elif tone == "warm":
            category = "peaceful"
        else:
            category = "neutral"
        voice["EmotionCategory"] = category
        voice["EmotionIntensity"] = _EMOTION_INTENSITY[category]
    return voice


def pack_structured_answer(
    text: str,
    fields: dict,
    timestamp: str = "",
    lang: str = "",
    tone: str = "",
    emotion: str = "",
    history_web: str = "",
) -> str:
    """普通问答的 answer：一行紧凑 JSON 字符串，五键结构（规划稿口径）。

    仅用于 structured 分支；诊室业务事件（structured=False）保持原样。
    voice 按 language 档映射：en 101050 / 四川话 404004 / 粤语 101019（均不下发情感）；默认 101001。
    普通话音色再按 emotion(本轮语气词) > 场景动作 > tone 偏好 展开情感。
    timestamp 取本轮 inputs.timestamp（原样保留小数位），无则回退历史投影值。
    history_web 是本轮打开历史对话记录的聊天页地址：旧接口把它作为 [web] 前缀拼进
    文本，改五键后由 artifacts 的 web 承载（前端统一处理跳转入口）。打开对话记录
    不是场景指令，不进 actions——避免 voice 被误判为 call，也避免前端当作可执行指令。
    """
    # 打开对话记录产出的 open_page 不进 actions：它不是场景指令；web 已在 artifacts 承载。
    actions = [
        packed
        for packed in (_pack_action(a) for a in fields.get("actions", []))
        if packed.get("type") != "open_page"
    ]
    artifacts = _pack_artifacts(fields.get("artifacts", []))
    if history_web and not any(
        a.get("type") == "web" and a.get("url") == history_web for a in artifacts
    ):
        # 报表 web 与本地址同源；已有同 url 的 web 时不重复追加。
        artifacts.append({"type": "web", "url": history_web})
    body = {
        "text": text,
        "voice": _pack_voice(actions, lang, tone, emotion),
        "actions": actions,
        "artifacts": artifacts,
        "timestamp": timestamp if timestamp else fields.get("input_timestamp", ""),
    }
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"))


def _project_answer(record, views, *, reused, structured, settings, include_scene_actions):
    """与 M1 共用最终修订选择，重试不重新交付制品、跳转或场景动作。"""
    events, failures, artifacts = settled_events(record)
    if reused:
        artifacts = {}
        if not record.completed:
            events, failures = {}, {}
    texts, links = [], {}
    for event in events.values():
        if reused:
            text = history_text(event, record.metrics.get("branch"))
        elif structured:
            if view := views.get(event.event_id):
                text = sanitize_display_text(view.text)
                links.update(view.report_links)
            else:
                text = extract_display_text(event.payload["text"])
        else:
            text = event.payload["text"]
        texts.append(text)
    for goal, text in failures.items():
        if goal not in events and (goal in record.goal_statuses or not events):
            texts.append(sanitize_display_text(text) if structured or reused else text)
    answer = "\n\n".join(dict.fromkeys(text for text in texts if text.strip()))
    if structured:
        actions = []
        if not reused and include_scene_actions:
            actions = [command for event in record.events if (command := scene_action(event))]
            actions.sort(key=lambda action: action["command_order"])
        return answer, {
            "actions": actions,
            "artifacts": [
                normalize_artifact_item(payload, links.get(ref), settings)
                for ref, payload in artifacts.items()
            ],
        }
    for ref, artifact in artifacts.items():
        if artifact["url"] not in answer and not (ref and ref in answer):
            answer += ("\n\n" if answer else "") + f"![报告图片]({artifact['url']})"
    if not answer and record.confirmed_status != "running":
        answer = "本次请求未形成可展示的回答，请查看运行状态或重新提问。"
    return answer, {"artifacts": list(artifacts.values())}


class DifyEventAdapter:
    def __init__(self, *, structured=False, views=None, settings=None):
        self.structured = structured
        self.views = {} if views is None else views
        self.settings = settings

    def message(
        self, record: RunRecord, *, reused: bool = False, include_scene_actions: bool = True
    ) -> dict[str, Any]:
        if failure := record.interruption or history_save_failure(record):
            answer = sanitize_display_text(failure.payload["text"])
            fields = {"artifacts": []}
        else:
            answer, fields = _project_answer(
                record,
                self.views,
                reused=reused,
                structured=self.structured,
                settings=self.settings,
                include_scene_actions=include_scene_actions,
            )
        if self.structured:
            # 普通问答：answer 本身是五键 JSON 字符串；时间戳已在其中，外层去重。
            # 诊室业务事件走 structured=False，不进入此分支，answer 结构不变。
            stamp = record.raw_inputs.get("timestamp", "")
            lang = record.metrics.get("voice_lang", "")
            tone = record.metrics.get("voice_tone", "")
            emotion = record.metrics.get("voice_emotion", "")
            history_web = "" if failure or reused else _history_web_url(record)
            answer = pack_structured_answer(
                answer,
                fields,
                str(stamp) if stamp is not None else "",
                lang,
                tone,
                emotion,
                history_web,
            )
            # metadata 必须与线上部署版本保持同一组字段：部署版本只暴露 artifacts，
            # actions/clinical_events/table_markdown/input_timestamp 等一律不外泄到 metadata。
            # actions 已经完整收进 answer 五键，重复放一份正是本次多出来的差异字段。
            fields = {"artifacts": fields.get("artifacts", [])}
        message_id = "message_" + record.run_id.removeprefix("run_")
        return {
            "event": "message",
            "task_id": record.run_id,
            "id": message_id,
            "message_id": message_id,
            "conversation_id": record.conversation_id,
            "mode": "chat",
            "answer": answer,
            "metadata": {
                "status": record.confirmed_status,
                "request_id": record.request_id,
                "reused": reused,
                "tool_calls": record.metrics.get("tool_calls", 0),
                "llm_calls": record.metrics.get("llm_calls", 0),
                "knowledge_retrieval": record.metrics.get("knowledge_retrieval", []),
                **fields,
                "action_delivery": dict(record.action_delivery),
            },
            "created_at": int(record.created_at.timestamp()),
        }

    def frames(self, record: RunRecord) -> list[dict[str, Any]]:
        return list(self.iter_frames(record))

    def iter_frames(self, record: RunRecord):
        message = self.message(record, include_scene_actions=False)
        if record.status in {"failed", "cancelled"}:
            failure = history_save_failure(record) or next(
                (e for e in reversed(record.events) if e.type == "task_failed"), None
            )
            text = message["answer"]
            if self.structured and failure:
                text = sanitize_display_text(failure.payload["text"])
            yield {
                "event": "error",
                "task_id": record.run_id,
                "message_id": message["message_id"],
                "conversation_id": record.conversation_id,
                "status": 500,
                "code": failure.payload["code"] if failure else "request_" + record.status,
                "message": text,
            }
        else:
            yield message
        # 业务 message 交给传输层后，路由才会更新交付状态。
        end_metadata = {
            k: message["metadata"][k]
            for k in (
                "status",
                "request_id",
                "reused",
                "tool_calls",
                "llm_calls",
                "knowledge_retrieval",
                "artifacts",
            )
        }
        end_metadata["action_delivery"] = dict(record.action_delivery)
        yield {
            **{k: message[k] for k in ("task_id", "message_id", "conversation_id", "created_at")},
            "event": "message_end",
            "metadata": end_metadata,
        }

    def encode(self, frame: dict[str, Any]) -> str:
        return "data: " + json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n\n"
