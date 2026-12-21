"""
创建日期：2026-09-12
文件功能：在部署前初始化 LangGraph 表、患者偏好表及 P1 患者健康记忆表。
"""

import asyncio
import sys

from meta_agent.config import Settings


async def migrate(settings: Settings) -> None:
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from langgraph.store.postgres.aio import AsyncPostgresStore
    from psycopg.conninfo import make_conninfo
    from psycopg_pool import AsyncConnectionPool

    from meta_agent.infrastructure.chat_history_pg import PostgresChatHistoryRepository
    from meta_agent.memory.health_store import PostgresHealthRepository
    from meta_agent.memory.postgres import PostgresPreferenceRepository

    if not settings.postgres_dsn:
        raise RuntimeError("迁移需要 META_AGENT__POSTGRES_DSN")
    dsn = make_conninfo(settings.postgres_dsn, connect_timeout=5)
    async with AsyncPostgresSaver.from_conn_string(dsn) as saver:
        await saver.setup()
    async with AsyncPostgresStore.from_conn_string(dsn) as store:
        await store.setup()
    async with AsyncConnectionPool(dsn, min_size=1, max_size=1, open=False) as pool:
        # M1 会话三表：目录、轮次、别名。
        await PostgresChatHistoryRepository(pool).setup()
        await PostgresPreferenceRepository(pool).setup()
        if settings.patient_memory_enabled:
            health = PostgresHealthRepository(pool)
            await health.setup()
            if settings.patient_embedding_url:
                await health.setup_vector()
        if settings.chat_archive_enabled:
            from meta_agent.archive.store import PostgresArchiveStore

            await PostgresArchiveStore(pool).migrate()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.run(migrate(Settings()), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(migrate(Settings()))
