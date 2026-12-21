"""
创建日期：2026-09-03
文件功能：装配原生执行链、数据库单实例租约和定时物理清理。
"""

import asyncio
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from meta_agent.agent.runtime import SingleAgentRuntime
from meta_agent.application.composer import ResponseComposer
from meta_agent.application.service import ApplicationService
from meta_agent.config import Settings
from meta_agent.contracts import DomainError
from meta_agent.execution.dispatcher import DomainDispatcher
from meta_agent.execution.scheduler import TaskScheduler
from meta_agent.flows import register_flows
from meta_agent.graph.runtime import build_runtime_graph
from meta_agent.infrastructure.limiter import PriorityLimiter
from meta_agent.infrastructure.repository import Repository
from meta_agent.llm.models import create_planner_model
from meta_agent.medical_tools.gateway import MedicalToolGateway
from meta_agent.memory.repository import InMemoryPreferenceRepository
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
    cleanup_task: asyncio.Task | None = None
    lease_connection: Any = None
    patient_memory: PatientMemoryService | None = None

    @property
    def chat_history(self):
        return self.repository.chat_history

    async def close(self) -> None:
        await self.application.close()
        if self.cleanup_task:
            self.cleanup_task.cancel()
            await asyncio.gather(self.cleanup_task, return_exceptions=True)
        await self.exit_stack.aclose()

    async def ready(self) -> bool:
        if self.lease_connection:
            await self.lease_connection.execute("SELECT 1")
        return await self.repository.ready()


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


async def create_container(settings: Settings) -> ServiceContainer:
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
            from psycopg_pool import AsyncConnectionPool

            from meta_agent.infrastructure.chat_history_pg import PostgresChatHistoryRepository

            history_pool = await stack.enter_async_context(
                AsyncConnectionPool(dsn, min_size=1, max_size=8, open=False)
            )
            await history_pool.wait(timeout=settings.postgres_connect_timeout_seconds)
            history = PostgresChatHistoryRepository(history_pool)
            if settings.auto_setup_persistence:
                await history.setup()
            persistence = "postgres"
        else:
            checkpointer, store = InMemorySaver(), InMemoryStore()
            from meta_agent.infrastructure.chat_history_pg import InMemoryChatHistoryRepository

            history = InMemoryChatHistoryRepository()
            persistence = "memory"
        if not await history.ready():
            raise RuntimeError("M1 聊天历史表未就绪，请先运行 migrate")
        patient_memory = None
        if settings.patient_memory_enabled:
            if settings.persistence_backend == "postgres":
                from psycopg_pool import AsyncConnectionPool

                from meta_agent.memory.health_store import PostgresHealthRepository
                from meta_agent.memory.postgres import PostgresPreferenceRepository

                pool = await stack.enter_async_context(
                    AsyncConnectionPool(dsn, min_size=1, max_size=4, open=False)
                )
                await pool.wait(timeout=settings.postgres_connect_timeout_seconds)
                preference_repository = PostgresPreferenceRepository(pool)
                if settings.auto_setup_persistence:
                    await preference_repository.setup()
                await preference_repository.ready()
                health_repository = PostgresHealthRepository(pool)
                if settings.auto_setup_persistence:
                    await health_repository.setup()
                await health_repository.ready()
            else:
                preference_repository = InMemoryPreferenceRepository()
                from meta_agent.memory.health_store import InMemoryHealthRepository

                health_repository = InMemoryHealthRepository()
            embedding = None
            if settings.patient_embedding_url:
                from meta_agent.memory.embedding import EmbeddingService

                if settings.auto_setup_persistence:
                    await health_repository.setup_vector()
                await health_repository.vector_ready()
                embedding = EmbeddingService(health_repository, settings)
                stack.push_async_callback(embedding.close)
            patient_memory = PatientMemoryService(
                preference_repository, health_repository, embedding
            )
        client = AIWebApiClient(settings)
        stack.push_async_callback(client.close)
        repository = Repository(store, settings, checkpointer, chat_history=history)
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
            # 按角色独立 LLM 配置：每个角色可用不同模型标识（留空回退到 agent_model）。
            # 与角色工具白名单配合，实现"不同角色=不同模型+不同工具集"的硬隔离。
            from meta_agent.roles import USER_ROLES

            role_models: dict[str, object] = {}
            for role in USER_ROLES:
                role_model_name = getattr(settings, f"{role}_agent_model", "") or (
                    settings.agent_model or settings.planner_model
                )
                if role_model_name == (settings.agent_model or settings.planner_model) and role == USER_ROLES[0]:
                    # 首个角色复用已创建的默认模型实例，避免重复建连。
                    role_models[role] = agent_model
                else:
                    role_models[role] = create_planner_model(
                        settings.model_copy(
                            update={
                                "planner_model": role_model_name,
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
                role_models=role_models,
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
        # M2：运行归档写入器，默认关闭。开启时按持久化后端选内存/Postgres store。
        archive = None
        if settings.chat_archive_enabled:
            from meta_agent.archive.store import (
                MemoryArchiveStore,
                PostgresArchiveStore,
                archive_pool,
            )
            from meta_agent.archive.writer import ArchiveWriter

            if persistence == "postgres":
                archive_archive_pool = await stack.enter_async_context(archive_pool(dsn))
                archive_store = PostgresArchiveStore(archive_archive_pool)
                if settings.auto_setup_persistence:
                    await archive_store.migrate()
            else:
                archive_store = MemoryArchiveStore()
            archive = ArchiveWriter(archive_store, settings, repository, history)
            stack.push_async_callback(archive.close)
        application = ApplicationService(
            archive=archive,
            settings=settings,
            planner=ConservativePlanner() if agent_runtime else create_task_planner(settings),
            compiler=PlanCompiler(settings),
            scheduler=TaskScheduler(DomainDispatcher()),
            repository=repository,
            backend=client,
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
            MedicalToolGateway.wrap(client, settings),
            stack,
            persistence,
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
        # M1：取到实例租约后恢复未完成运行；只有持久化的完成事件能证明终态。
        await application.recover_interrupted_runs()
        # M2：归档写入器在容器完全就绪后启动消费协程。
        if archive:
            archive.start()
        await repository.cleanup()
        container.cleanup_task = asyncio.create_task(
            cleanup_loop(container), name="metaagent:ttl-cleanup"
        )
        return container
    except BaseException:
        await stack.aclose()
        raise
