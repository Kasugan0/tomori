"""应用异步数据库引擎、会话工厂和请求级会话。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from functools import lru_cache

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from tomori.settings import get_settings


def async_engine_url(database_url: str) -> str:
    """为未指定 PostgreSQL 驱动的 DSN 选用 psycopg 异步方言。"""
    if database_url.startswith("postgresql://"):
        return database_url.replace("postgresql://", "postgresql+psycopg://", 1)
    return database_url


@lru_cache(maxsize=1)
def get_engine() -> AsyncEngine:
    """获取进程级 AsyncEngine。"""
    return create_async_engine(
        async_engine_url(get_settings().database_url),
        echo=False,
        pool_pre_ping=True,
    )


@lru_cache(maxsize=1)
def get_async_sessionmaker() -> async_sessionmaker[AsyncSession]:
    (
        "获取 async_sessionmaker（必须设置 expire_on_commit=False"
        r" 防序列化 MissingGreenlet）。"
    )
    return async_sessionmaker(
        bind=get_engine(),
        class_=AsyncSession,
        expire_on_commit=False,
    )


async def dispose_engine() -> None:
    """释放已创建的引擎，再清除引擎与会话工厂缓存。"""
    if get_engine.cache_info().currsize == 0:
        return
    await get_engine().dispose()
    get_async_sessionmaker.cache_clear()
    get_engine.cache_clear()


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI 请求级 AsyncSession 依赖（不跨并发任务共享）。"""
    session_factory = get_async_sessionmaker()
    async with session_factory() as session:
        yield session
