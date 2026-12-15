"""
创建日期：2026-12-03
文件功能：为不连接数据库的患者对话测试提供记忆仓储。
"""

from meta_agent.contracts import utcnow
from meta_agent.memory.health import revised_record
from meta_agent.memory.repository import InMemoryPreferenceRepository


class TestMemoryRepository(InMemoryPreferenceRepository):
    def __init__(self):
        super().__init__()
        self.health = {}
        self.queries = []

    async def relevant(self, scope, topics, *, only_reports=False):
        self.queries.append((scope, topics))
        rows = [
            r
            for r in self.health.get(scope, {}).values()
            if r.item.topic in topics
            and r.item.state == "active"
            and (not r.item.review_at or r.item.review_at > utcnow())
            and (not only_reports or r.item.kind == "report_link")
        ]
        return tuple(sorted(rows, key=lambda r: (r.updated_at, r.id), reverse=True)[:3])

    async def apply_health(self, scope, args, item, generated_id):
        rows = self.health.setdefault(scope, {})
        old = (
            rows.get(args.id)
            if args.id
            else next(
                (
                    r
                    for r in rows.values()
                    if r.item.item_key == item.item_key and r.item.kind == item.kind
                ),
                None,
            )
        )
        row = revised_record(old, args, item, generated_id, utcnow())
        rows[row.id] = row
        return row
