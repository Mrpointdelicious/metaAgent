"""
创建日期：2026-12-14
文件功能：在已校验的完整离线包上生成八项复盘索引、耗时和只读输出对照。
"""

import argparse
import json
import os
from collections import defaultdict
from pathlib import Path

from meta_agent.adapters.chat_content import display_summary, sanitize_history_text
from meta_agent.archive.export import read_receipt, verified_package, verify
from meta_agent.archive.scrub import Scrubber
from meta_agent.archive.store import ArchiveConflict
from meta_agent.contracts import OutboundEvent, RunRecord
from meta_agent.events.dify import history_text, settled_events

QUESTIONS = {
    "Q1": {"context.loaded", "context.built", "context.memory", "model.input"},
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
    leaves = []
    for e in events:
        data = e["data"]
        key = (e["clock_id"], e["span_id"])
        if e["type"] == "timing":
            waits.append(data)
            if data.get("leaf", True):
                leaves.append({**data, "span_id": data["timing_id"], "kind": "timing"})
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
                leaf=data.get("leaf", not children[key]),
            )
            if finished[key]["leaf"] and finished[key]["kind"] != "scheduler_wait":
                leaves.append(finished[key])
    rows = []
    for key, item in finished.items():
        item["exclusive_us"] = _exclusive(item["start_us"], item["end_us"], children[key])
        rows.append(item)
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
            and data.get("send_state") == "sent"
            and data.get("frame_kind")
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
    for e in events:
        data = e["data"]
        if e["type"] == "event.emitted":
            item = data["event"]
            if item["type"] in {
                "answer_part",
                "clarification",
                "artifact_ready",
                "task_failed",
                "completed",
            }:
                if item["run_id"] != row["run_id"]:
                    raise ArchiveConflict("event outside run")
                raw.append(OutboundEvent.model_validate(item))
    if not raw:
        return {"unavailable": "no_observed_events"}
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
    branch = row.get("branch") or "default"
    visible, failures, artifacts = settled_events(record)
    texts = [history_text(event, branch) for event in visible.values()]
    texts.extend(
        sanitize_history_text(text)
        for key, text in failures.items()
        if key not in visible and (key in record.goal_statuses or not visible)
    )
    if interrupted := record.interruption:
        texts, artifacts = [history_text(interrupted, branch)], {}
    answer = "\n\n".join(dict.fromkeys(text for text in texts if text.strip()))
    fields = display_summary(answer, branch)
    return dict(
        projection_kind="derived",
        source_revision=row.get("code_revision"),
        rule="settled_readonly_v1",
        structured=answer,
        table=fields.get("table_markdown"),
        artifact_refs=list(artifacts),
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
    return Scrubber().clean(result)


def inspect_package(directory, checksum, run_id):
    verify(directory, checksum)
    receipt = read_receipt(directory, checksum)
    selected = next((x for x in receipt["runs"] if x["run_id"] == run_id), None)
    if not receipt["full"] or selected is None:
        raise PermissionError("review requires a verified full export of this run")
    with verified_package(directory, selected) as package:
        row = json.loads(package.read("summary.json"))
        if (
            row["schema_version"] != 1
            or row["archive_state"] != "complete"
            or not row["trace_complete"]
        ):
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
    if args.output.resolve().is_relative_to(args.batch.resolve()):
        parser.error("write review into a separate controlled directory")
    try:
        data = inspect_package(args.batch, args.sha256, args.run_id)
        fd = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as dest:
            json.dump(data, dest, ensure_ascii=False, indent=2)
    except Exception as exc:
        parser.exit(1, f"archive review failed ({type(exc).__name__})\n")


if __name__ == "__main__":
    main()
