"""
创建日期：2026-12-03
文件功能：将旧 PostgreSQL 的枚举偏好一次性导入 project 库，保留 UUID 和 UTC 时间。
"""

import asyncio
import sys
from datetime import UTC

from meta_agent.config import Settings
from meta_agent.memory.mysql import STYLE, MySQLMemoryRepository, project_pool
from meta_agent.memory.repository import validate_owner
from meta_agent.memory.schemas import Preference


async def copy_preferences(rows, repository):
    count = 0
    async with repository.transaction() as cur:
        async for owner, uid, key, value, created, updated in rows:
            validate_owner(owner)
            Preference(key=key, value=value)
            times = tuple(t.astimezone(UTC).replace(tzinfo=None) for t in (created, updated))
            await cur.execute(
                f"INSERT INTO {STYLE} (owner_key,memory_id,preference_key,preference_value,"
                "created_at,updated_at) VALUES (UNHEX(%s),UNHEX(%s),%s,%s,%s,%s) "
                "ON DUPLICATE KEY UPDATE memory_id=memory_id",
                (owner, uid.hex, key, value, *times),
            )
            await cur.execute(
                f"SELECT memory_id,preference_value,created_at,updated_at FROM {STYLE} "
                "WHERE owner_key=UNHEX(%s) AND preference_key=%s FOR UPDATE",
                (owner, key),
            )
            existing = await cur.fetchone()
            columns = ("memory_id", "preference_value", "created_at", "updated_at")
            if not existing or tuple(existing[k] for k in columns) != (uid.bytes, value, *times):
                raise ValueError("已有风格条目与迁移来源不一致，导入已回滚。")
            count += 1
    return count


async def main():
    from psycopg import AsyncConnection

    settings = Settings()
    if not settings.postgres_dsn:
        raise ValueError("需要配置旧风格表的 PostgreSQL 连接")
    async with (
        await AsyncConnection.connect(settings.postgres_dsn) as source,
        project_pool(settings.patient_memory_mysql_dsn.get_secret_value()) as pool,
        source.cursor(name="read_legacy_styles") as rows,
    ):
        await source.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        await rows.execute(
            "SELECT owner_key,memory_id,preference_key,preference_value,created_at,updated_at "
            "FROM public.patient_preferences ORDER BY owner_key,preference_key"
        )
        count = await copy_preferences(rows, MySQLMemoryRepository(pool))
    print(f"已核对并导入 {count} 条回复风格。")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(main())
