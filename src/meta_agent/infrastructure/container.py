"""
创建日期：2026-09-03
文件功能：装配原生执行链、数据库单实例租约和定时物理清理。
"""

import asyncio
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

import httpx
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from meta_agent.agent.runtime import SingleAgentRuntime
from meta_agent.application.composer import ResponseComposer
from meta_agent.application.service import ApplicationService
from meta_agent.archive.store import MemoryArchiveStore, MySQLArchiveStore, archive_pool
from meta_agent.archive.writer import ArchiveWriter
from meta_agent.config import Settings
from meta_agent.contracts import DomainError
from meta_agent.execution.dispatcher import DomainDispatcher
from meta_agent.execution.scheduler import TaskScheduler
from meta_agent.flows import register_flows
from meta_agent.graph.runtime import build_runtime_graph
from meta_agent.infrastructure.chat_history import (
    InMemoryChatHistoryRepository,
    MySQLChatHistoryRepository,
    chat_history_pool,
)
from meta_agent.infrastructure.limiter import PriorityLimiter
from meta_agent.infrastructure.repository import Repository
from meta_agent.llm.models import create_planner_model
from meta_agent.medical_tools.gateway import MedicalToolGateway
from meta_agent.memory.mysql import MySQLMemoryRepository, project_pool
from meta_agent.memory.reports import PlatformReportReader
from meta_agent.memory.service import PatientMemoryService
from meta_agent.planning.compiler import PlanCompiler
from meta_agent.planning.parser import ConservativePlanner, IntentPlanner, StructuredIntentPlanner
from meta_agent.tools.ai_webapi import AIWebApiClient

logger = logging.getLogger(__name__)
INSTANCE_LOCK = 730914081  # Stable per database: v1 does not provide cross-process run leases.


@dataclass(slots=True)
class ServiceContainer:
    settings: Settings
    graph: Any
    repository: Repository
    application: ApplicationService
    ai_webapi_client: AIWebApiClient
    medical_tools: MedicalToolGateway
    exit_stack: AsyncExitStack
    persistence_status: str
    chat_history: MySQLChatHistoryRepository | InMemoryChatHistoryRepository
    cleanup_task: asyncio.Task | None = None
    lease_connection: Any = None
    patient_memory: PatientMemoryService | None = None

    async def close(self) -> None:
        await self.application.close()
        if self.cleanup_task:
            self.cleanup_task.cancel()
            await asyncio.gather(self.cleanup_task, return_exceptions=True)
        await self.exit_stack.aclose()

    async def ready(self) -> bool:
        if self.lease_connection:
            await self.lease_connection.execute("SELECT 1")
        if not await self.chat_history.ready() or not await self.repository.ready():
            raise RuntimeError("聊天存储未就绪")
        return True


def create_task_planner(settings: Settings) -> IntentPlanner:
    if settings.planner_mode == "deterministic":
        return ConservativePlanner()
    return StructuredIntentPlanner(create_planner_model(settings), settings)


async def cleanup_loop(container: ServiceContainer) -> None:
    while True:
        await asyncio.sleep(container.settings.cleanup_interval_seconds)
        try:
            await container.repository.cleanup()
        except Exception as exc:
            logger.error("TTL cleanup failed error_type=%s", type(exc).__name__)


async def create_container(
    settings: Settings, *, memory_repository=None, chat_history=None, archive_store=None
) -> ServiceContainer:
    issues = settings.production_issues()
    if issues:
        raise RuntimeError("；".join(issues))
    stack = AsyncExitStack()
    await stack.__aenter__()
    lease = None
    try:
        if settings.persistence_backend == "postgres":
            from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
            from langgraph.store.postgres.aio import AsyncPostgresStore
            from psycopg import AsyncConnection
            from psycopg.conninfo import make_conninfo

            if not settings.postgres_dsn:
                raise RuntimeError("PostgreSQL 持久化缺少 META_AGENT__POSTGRES_DSN")
            dsn = make_conninfo(
                settings.postgres_dsn, connect_timeout=settings.postgres_connect_timeout_seconds
            )
            lease = await stack.enter_async_context(
                await AsyncConnection.connect(dsn, autocommit=True)
            )
            cursor = await lease.execute("SELECT pg_try_advisory_lock(%s)", (INSTANCE_LOCK,))
            if not (await cursor.fetchone())[0]:
                raise RuntimeError("v1数据库已有运行实例；尚不支持多worker或多副本")
            checkpointer = await stack.enter_async_context(AsyncPostgresSaver.from_conn_string(dsn))
            store = await stack.enter_async_context(AsyncPostgresStore.from_conn_string(dsn))
            if settings.auto_setup_persistence:
                await checkpointer.setup()
                await store.setup()
            persistence = "postgres"
        else:
            checkpointer, store = InMemorySaver(), InMemoryStore()
            persistence = "memory"
        if chat_history is None:
            history_dsn = settings.chat_history_mysql_dsn.get_secret_value().strip()
            if history_dsn:
                history_pool = await stack.enter_async_context(chat_history_pool(history_dsn))
                chat_history = MySQLChatHistoryRepository(history_pool)
            elif settings.persistence_backend == "memory" or settings.app_env == "test":
                chat_history = InMemoryChatHistoryRepository()
            else:
                raise RuntimeError("持久化聊天历史需要 META_AGENT__CHAT_HISTORY_MYSQL_DSN")
        if not await chat_history.ready():
            raise RuntimeError("聊天历史仓储未就绪")
        patient_memory = None
        if settings.patient_memory_enabled:
            if memory_repository is None:
                dsn = settings.patient_memory_mysql_dsn.get_secret_value()
                pool = await stack.enter_async_context(project_pool(dsn))
                memory_repository = MySQLMemoryRepository(pool)
            reports = None
            if settings.patient_memory_report_url:
                reader_client = await stack.enter_async_context(
                    httpx.AsyncClient(
                        trust_env=False,
                        timeout=settings.patient_memory_timeout_seconds,
                    )
                )
                reports = PlatformReportReader(reader_client, settings.patient_memory_report_url)
            patient_memory = PatientMemoryService(memory_repository, reports)
        client = AIWebApiClient(settings)
        stack.push_async_callback(client.close)
        medical_tools = MedicalToolGateway(settings, backend=client)
        repository = Repository(store, settings, checkpointer)
        await repository.ready()
        await checkpointer.aget_tuple({"configurable": {"thread_id": "metaagent-startup-probe"}})
        agent_runtime = None
        model = None
        if settings.orchestration_mode == "agent":
            agent_model = create_planner_model(
                settings.model_copy(
                    update={
                        "planner_model": settings.agent_model or settings.planner_model,
                        "planner_timeout_seconds": settings.agent_model_timeout_seconds,
                        "planner_max_retries": 0,
                    }
                )
            )
            agent_runtime = SingleAgentRuntime(
                agent_model,
                checkpointer=checkpointer,
                store=store,
                memory_service=patient_memory,
            )
        elif settings.answer_mode == "llm_select":
            model = create_planner_model(
                settings.model_copy(
                    update={
                        "planner_model": settings.answer_model,
                        "planner_timeout_seconds": settings.answer_timeout_seconds,
                        "planner_max_retries": 0,
                    }
                )
            )
        archive = None
        if settings.chat_archive_enabled:
            if archive_store is None:
                archive_dsn = settings.chat_history_mysql_dsn.get_secret_value().strip()
                if archive_dsn:
                    archive_store = MySQLArchiveStore(
                        await stack.enter_async_context(archive_pool(archive_dsn))
                    )
                elif settings.app_env == "test":
                    archive_store = MemoryArchiveStore()
                else:
                    raise RuntimeError("归档需要配置聊天历史 MySQL")
            archive = ArchiveWriter(archive_store, settings, repository, chat_history)
            stack.push_async_callback(archive.close)
        application = ApplicationService(
            archive=archive,
            settings=settings,
            chat_history=chat_history,
            planner=ConservativePlanner() if agent_runtime else create_task_planner(settings),
            compiler=PlanCompiler(settings),
            scheduler=TaskScheduler(DomainDispatcher()),
            repository=repository,
            backend=medical_tools,
            tool_limiter=PriorityLimiter(settings.max_concurrent_tools),
            composer=ResponseComposer(model),
            agent_runtime=agent_runtime,
        )
        graph = (
            agent_runtime.graph
            if agent_runtime
            else build_runtime_graph(application, checkpointer, store)
        )
        if not agent_runtime:
            application.graph = graph
        register_flows(application)
        container = ServiceContainer(
            settings,
            graph,
            repository,
            application,
            client,
            medical_tools,
            stack,
            persistence,
            chat_history=chat_history,
            lease_connection=lease,
            patient_memory=patient_memory,
        )
        if lease:

            async def guard():
                try:
                    async with asyncio.timeout(2):
                        await lease.execute("SELECT 1")
                except Exception as exc:
                    raise DomainError(
                        "instance_lease_lost", "运行实例租约不可用，已停止新操作。"
                    ) from exc

            application.runtime_guard = guard
            await application.recover_interrupted_runs()
        if archive:
            try:
                async with asyncio.timeout(3):
                    await archive.reconcile()
            except TimeoutError:
                logger.warning("archive startup check deferred")
            archive.start()
        await repository.cleanup()
        container.cleanup_task = asyncio.create_task(
            cleanup_loop(container), name="metaagent:ttl-cleanup"
        )
        return container
    except BaseException:
        await stack.aclose()
        raise
