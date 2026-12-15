"""
创建日期：2026-12-14
文件功能：在已校验的完整离线包上生成八项复盘索引、耗时和只读输出对照。
"""

import argparse
import json
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile

from meta_agent.adapters.chat_content import project_settled
from meta_agent.archive.export import verify
from meta_agent.contracts import AnswerView, OutboundEvent, RunRecord
from meta_agent.events.dify import _legacy_answer

QUESTIONS = {
    "Q1": {"context.loaded", "context.built", "model.input"},
    "Q2": {"decision", "plan.compiled", "model.output", "tool.begin"},
    "Q3": {
        "tool.begin",
        "tool.validated",
        "gateway.input",
        "gateway.request",
        "http.request",
        "transform",
    },
    "Q4": {"http.response", "cache.lookup", "evidence.accepted", "evidence.stored"},
    "Q5": {
        "evidence.accepted",
        "transform",
        "tool.result",
        "model.input",
        "model.output",
        "answer.version",
    },
    "Q6": {"model.output", "answer.version", "transport.frame"},
    "Q7": {"report.stage", "transport.closed"},
    "Q8": {
        "timing",
        "span.start",
        "span.end",
        "scheduler.fork",
        "scheduler.join",
        "transport.frame",
    },
}


def _exclusive(begin, end, intervals):
    """Subtract the union of direct children, clipped to the same clock and parent."""
    spent = 0
    last = begin
    for a, b in sorted(intervals):
        left = max(a, last)
        right = min(b, end)
        if right > left:
            spent += right - left
            last = right
    return end - begin - spent


def _task_path(candidates, tasks):
    """Follow the latest verified prerequisite at each all-of join, not both branches."""
    path = []
    while candidates:
        if any(k not in tasks or k in path for k in candidates):
            return None
        ready = max(tasks[k]["end_us"] for k in candidates)
        last = [k for k in candidates if tasks[k]["end_us"] == ready]
        if len(last) != 1 or (path and ready > tasks[path[-1]]["start_us"]):
            return None
        path.append(last[0])
        candidates = tasks[last[0]]["depends_on"]
    return {"task_ids": path[::-1], "execution_us": sum(tasks[k]["duration_us"] for k in path)}


def _timings(events):
    starts = {}
    finished = {}
    children = defaultdict(list)
    waits = []
    for e in events:
        data = e["data"]
        key = (e["clock_id"], e["span_id"])
        if e["type"] == "timing":
            waits.append(data)
            children[key].append((data["start_us"], data["end_us"]))
        if e["type"] == "span.start":
            starts[key] = e
        if e["type"] == "span.end" and key in starts:
            start = starts.pop(key)
            begin = start["offset_us"]
            end = begin + data["duration_us"]
            parent = (key[0], start["parent_span_id"])
            children[parent].append((begin, end))
            finished[key] = dict(
                span_id=key[1],
                parent_span_id=parent[1],
                clock_id=key[0],
                kind=start["data"]["kind"],
                name=start["data"]["name"],
                start_us=begin,
                end_us=end,
                duration_us=end - begin,
                status=data["status"],
            )
    rows = []
    for key, item in finished.items():
        item["exclusive_us"] = _exclusive(item["start_us"], item["end_us"], children[key])
        item["leaf"] = not children[key]
        rows.append(item)
    leaves = [r for r in rows if r["leaf"] and r["kind"] != "scheduler_wait"]
    # A join identifies the branch that released a first-completed wait. A tie or
    # missing edge remains explicitly unresolved instead of guessing from timestamps.
    joins = []
    tasks = {}
    first_frame = None
    for e in events:
        data = e["data"]
        if (
            e["type"] == "decision"
            and data.get("decision_kind") == "task"
            and (step := finished.get((e["clock_id"], e["span_id"])))
        ):
            tasks[data["task_id"]] = {**step, "depends_on": data.get("depends_on", [])}
        if (
            e["type"] == "transport.frame"
            and data["send_state"] == "sent"
            and data["frame_kind"]
            in {"message", "answer_part", "artifact_ready", "action_ready", "body", "clarification"}
            and first_frame is None
        ):
            first_frame = e["seq"]
        if e["type"] == "scheduler.join":
            ids = e["data"]["completed_ids"]
            joins.append(
                {
                    "seq": e["seq"],
                    "released_by": ids[0] if len(ids) == 1 else None,
                    "completed_ids": ids,
                    "critical_path": _task_path(ids, tasks) if len(ids) == 1 else None,
                }
            )
    before = [j for j in joins if first_frame and j["seq"] < first_frame]
    return dict(
        spans=sorted(rows, key=lambda r: (r["clock_id"], r["start_us"])),
        waits=waits,
        slowest_leaf=max(leaves, key=lambda r: r["duration_us"], default=None),
        joins=joins,
        last_join_before_first_business_frame=before[-1] if before else None,
        last_join_before_finish=joins[-1] if joins else None,
        unclosed=[key[1] for key in starts],
    )


def _projections(row, events):
    """Read-only text/table/artifact comparison. Never execute actions or renew a URL."""
    raw = []
    views = {}
    for e in events:
        data = e["data"]
        if e["type"] == "event.emitted":
            item = data["event"]
            if item["type"] in {"answer_part", "clarification", "artifact_ready", "task_failed"}:
                raw.append(OutboundEvent.model_validate(item))
        if (
            e["type"] == "answer.version"
            and data.get("stage") == "internal"
            and data.get("structured")
        ):
            for event_id in data["event_ids"]:
                views[event_id] = AnswerView.model_validate(data["structured"])
    record = RunRecord(
        run_id=row["run_id"],
        request_id=row["request_id"],
        request_hash=row["request_hash"],
        conversation_id=row["conversation_id"],
        scope_key=row["scope_key"],
        status=row["run_outcome"],
        goal_statuses=row.get("goal_statuses") or {},
        events=raw,
    )
    structured, fields = project_settled(
        record, views, readonly=True, settings=None, include_scene_actions=False
    )
    legacy, _ = _legacy_answer(record, False)
    return dict(
        projection_kind="derived",
        source_revision=row.get("code_revision"),
        rule="settled_readonly_v1",
        structured=structured,
        legacy=legacy,
        table=fields.get("table_markdown"),
        artifact_refs=[a["artifact_ref"] for a in fields.get("artifacts", [])],
    )


def review(row, events, delivery):
    index = {key: [] for key in QUESTIONS}
    reports = defaultdict(list)
    for e in events:
        for key, types in QUESTIONS.items():
            if e["type"] in types:
                index[key].append(e["seq"])
        if e["type"] == "report.stage":
            stage = e["data"]
            reports[stage["report_id"]].append(
                {"seq": e["seq"], "stage": stage["stage"], "result": stage["result"]}
            )
    result = {
        "run_id": row["run_id"],
        "trace_complete": row["trace_complete"],
        "evidence_sequences": index,
        "reports": reports,
        "timings": _timings(events),
        "observed_ms": {
            key: row.get(key)
            for key in (
                "first_frame_ms",
                "first_business_ms",
                "first_text_ms",
                "run_elapsed_ms",
                "transport_elapsed_ms",
                "slowest_leaf_ms",
            )
        },
        "slowest_leaf_span_id": row.get("slowest_leaf_span_id"),
        "deliveries": delivery,
        "history_state": row["history_state"],
        "outcome": row["run_outcome"],
    }
    if row["trace_complete"]:
        try:
            result["comparison"] = _projections(row, events)
        except (KeyError, TypeError, ValueError):
            result["comparison"] = {"unavailable": "incompatible_projection"}
    return result


def inspect_package(directory, checksum, run_id):
    verify(directory, checksum)
    receipt = json.loads((directory / "batch.json").read_bytes())
    if not receipt["full"] or not any(x["run_id"] == run_id for x in receipt["runs"]):
        raise PermissionError("review requires a verified full export of this run")
    with ZipFile(directory / (sha256(run_id.encode()).hexdigest() + ".zip")) as package:
        row = json.loads(package.read("summary.json"))
        if row["schema_version"] != 1 or not row["trace_complete"]:
            raise ValueError("only complete trace v1 runs support automatic comparisons")
        with package.open("trace.jsonl") as f:
            events = [json.loads(line) for line in f]
        return review(row, events, json.loads(package.read("delivery.json")))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch", required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    data = inspect_package(args.batch, args.sha256, args.run_id)
    if args.output.resolve().is_relative_to(args.batch.resolve()):
        parser.error("write review into a separate controlled directory")
    with args.output.open("x", encoding="utf-8") as dest:
        json.dump(data, dest, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
