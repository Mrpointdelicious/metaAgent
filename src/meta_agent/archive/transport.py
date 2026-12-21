# 创建日期：2026-12-14
# 文件功能：在 ASGI 发送边界核验服务端交付。
"""Observe the original response body at ASGI send, including post-completion frames."""

import json
import time

from meta_agent.contracts import utcnow
from meta_agent.events.dify import structured_fields


class Observer:
    def __init__(self):
        self.started = time.monotonic_ns()
        self.started_at = utcnow()
        self.waits = {}
        self.trace = None
        self.record = None
        self.seq = 0
        self.origin = None

    def bind(self, trace, record):
        self.trace = trace
        self.record = record

    def _identify(self, frame):
        events = frame.get("events", [])
        if "event_id" in frame:
            events = [frame]
        ids = [e["event_id"] for e in events if e.get("event_id")]
        meta = frame.get("metadata") or {}
        actions = [a["action_id"] for a in meta.get("actions", []) if a.get("action_id")]
        artifacts = [a["artifact_ref"] for a in meta.get("artifacts", []) if a.get("artifact_ref")]
        answer = frame.get("answer", "")
        if self.trace.meta.get("response_format") == "structured":
            # Five-key answers carry actions and reports in JSON, split per key
            # on streaming agents. End metadata is a summary, not another delivery.
            fields = structured_fields(answer) if frame.get("event") == "message" else {}
            actions = [
                a["action_id"]
                for a in fields.get("actions", [])
                if a.get("action_id") in self.record.action_delivery
            ]
            artifacts = [
                a["artifact_ref"] for a in fields.get("artifacts", []) if a.get("artifact_ref")
            ]
            # Never infer actions from prose or from an echoed workflow output.
            answer = ""
        for event in self.record.events:
            p = event.payload
            if event.type == "artifact_ready" and (
                event.event_id in ids
                or p.get("artifact_ref") in artifacts
                or (p.get("url") and p["url"] in answer)
            ):
                artifacts.append(p["artifact_ref"])
                ids.append(event.event_id)
            elif event.type == "action_ready" and (
                event.event_id in ids
                or p["action_id"] in actions
                or (p.get("command_code") and answer.startswith(p["command_code"]))
            ):
                actions.append(p["action_id"])
                ids.append(event.event_id)
        if self.origin:
            ids.extend(self.origin)
        return (
            list(dict.fromkeys(ids)),
            list(dict.fromkeys(actions)),
            list(dict.fromkeys(artifacts)),
        )

    def frames(self, raw, sent):
        t = self.trace
        if not t or not raw:
            return
        elapsed = t.now() / 1000
        try:
            streaming = t.meta["response_mode"] == "streaming"
            for piece in raw.split(b"\n\n") if streaming else [raw]:
                if not piece or piece.startswith(b"event: ping"):
                    continue
                payload = (
                    next(
                        (v[5:].strip() for v in piece.splitlines() if v.startswith(b"data:")), None
                    )
                    if streaming
                    else piece
                )
                if not payload:
                    continue
                frame = json.loads(payload)
                kind = frame.get("type") or frame.get("event") or "body"
                self.seq += 1
                ids, actions, refs = self._identify(frame)
                data = dict(
                    ingress_id=t.meta["ingress_id"],
                    frame_seq=self.seq,
                    event_ids=ids,
                    action_ids=actions,
                    artifact_refs=refs,
                    frame_kind=kind,
                )
                t.capture(
                    "answer.version",
                    stage="projection",
                    projection_kind="observed",
                    structured=frame,
                    **data,
                )
                t.capture(
                    "transport.frame",
                    **data,
                    payload=frame,
                    bytes=len(piece) + (2 if streaming else 0),
                    send_state="sent" if sent else "failed",
                )
                for ref in refs:
                    if report_id := t.artifacts.get(ref):
                        for stage, result in (
                            ("projection", "ok"),
                            ("server_send", "ok" if sent else "failed"),
                            ("client_ack", "unknown"),
                        ):
                            t.capture(
                                "report.stage",
                                report_id=report_id,
                                stage=stage,
                                result=result,
                                artifact_ref=ref,
                                frame_seq=self.seq,
                            )
                if not sent:
                    continue
                for aid in actions:
                    t.action_frames[aid] = self.seq
                t.summary.setdefault("first_frame_ms", elapsed)
                text = bool(
                    frame.get("answer")
                    or (
                        kind in ("answer_part", "clarification")
                        and frame.get("payload", {}).get("text")
                    )
                    or any(
                        e["type"] in ("answer_part", "clarification")
                        for e in frame.get("events", [])
                    )
                )
                if text or actions or refs:
                    t.summary.setdefault("first_business_ms", elapsed)
                if text:
                    t.summary.setdefault("first_text_ms", elapsed)
        except Exception as exc:
            t.gap(type(exc).__name__)
        finally:
            self.origin = None


class TransportMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        observer = Observer()
        scope.setdefault("state", {})["archive_observer"] = observer
        end = "disconnected"

        async def observe(message):
            nonlocal end
            body = message.get("body", b"") if message["type"] == "http.response.body" else b""
            started = time.monotonic_ns()
            try:
                await send(message)
            except BaseException:
                end = "send_failed"
                observer.frames(body, False)
                raise
            finally:
                if observer.trace and body:
                    t = observer.trace
                    finished = time.monotonic_ns()
                    duration = (finished - started) // 1000
                    key = f"send_{observer.seq + 1}"
                    t.capture(
                        "timing",
                        name="asgi_send",
                        timing_id=key,
                        start_us=(started - t.origin) // 1000,
                        end_us=(finished - t.origin) // 1000,
                        duration_us=duration,
                    )
                    t.leaf(key, duration)
            if message["type"] == "http.response.body":
                observer.frames(body, True)
                if not message.get("more_body", False):
                    end = "closed"

        try:
            await self.app(scope, receive, observe)
        finally:
            if observer.trace:
                observer.trace.close_transport(end)


def frame_origin(request, *events):
    observer = getattr(getattr(request, "state", None), "archive_observer", None)
    if observer and observer.trace:
        observer.origin = [event.event_id for event in events]
