# 创建日期：2026-12-14
# 文件功能：跟踪报告生成与可用性各阶段。
"""Track independent report stages without changing generation, expiry or retry rules."""

from uuid import uuid4

from meta_agent.archive.http import backend_calls
from meta_agent.archive.trace import capture, current_span


class ReportTrace:
    """Always account for every short circuit without inventing unobserved outcomes."""

    def __init__(self):
        self.report_id = current_span() or uuid4().hex
        self.pending = ["analysis", "generation", "artifact", "availability"]

    def stage(self, stage, result, **facts):
        if stage in self.pending:
            self.pending.remove(stage)
        capture("report.stage", report_id=self.report_id, stage=stage, result=result, **facts)

    def finish(self, code=None):
        if self.pending and code:
            uncertain = code in {
                "request_cancelled",
                "tool_timeout",
                "tool_internal_error",
                "transport_error",
                "CancelledError",
                "TimeoutError",
            }
            self.stage(self.pending[0], "unknown" if uncertain else "failed", reason=code)
        for stage in list(self.pending):
            self.stage(stage, "skipped", reason=code or "upstream_unavailable")

    async def check(self, backend, ref, url, expired):
        """Probe exactly once, including the existing HEAD to Range GET fallback."""
        self.stage(
            "artifact",
            "failed" if expired else "ok",
            artifact_ref=ref,
            reason="expired" if expired else None,
        )
        with backend_calls() as ids:
            try:
                accessible = not expired and await backend.artifact_available(url)
            except BaseException:
                self.stage("availability", "unknown", artifact_ref=ref, backend_call_ids=ids)
                raise
        self.stage(
            "availability",
            "skipped" if expired else "ok" if accessible else "failed",
            artifact_ref=ref,
            backend_call_ids=ids,
            reason="expired" if expired else None if accessible else "probe_failed",
        )
        return accessible
