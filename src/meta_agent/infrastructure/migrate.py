"""
创建日期：2026-09-12
文件功能：在部署前初始化 LangGraph 的聊天持久化表。患者记忆使用 project 库增量 SQL。
"""

import asyncio
import sys

from meta_agent.config import Settings


async def migrate(settings: Settings) -> None:
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from langgraph.store.postgres.aio import AsyncPostgresStore
    from psycopg.conninfo import make_conninfo

    if not settings.postgres_dsn:
        raise RuntimeError("迁移需要 META_AGENT__POSTGRES_DSN")
    dsn = make_conninfo(settings.postgres_dsn, connect_timeout=5)
    async with AsyncPostgresSaver.from_conn_string(dsn) as saver:
        await saver.setup()
    async with AsyncPostgresStore.from_conn_string(dsn) as store:
        await store.setup()
    if settings.chat_archive_enabled:
        from meta_agent.archive.store import MySQLArchiveStore, archive_pool

        async with archive_pool(settings.chat_history_mysql_dsn.get_secret_value()) as pool:
            await MySQLArchiveStore(pool).migrate()


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.run(migrate(Settings()), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(migrate(Settings()))
