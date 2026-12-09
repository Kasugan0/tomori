"""Scope locks for single-task, request-scoped, single-Engine application sessions.

External connections, multiple binds, concurrent session use and direct connection
transaction/savepoint operations are unsupported. The caller must submit its entire
batch once, before other scope locks are acquired in this transaction.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal
from weakref import WeakKeyDictionary

from sqlalchemy import Engine, event, func, select, text
from sqlalchemy.engine import RootTransaction
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from tomori.models.scope_authorization import ScopeAuthorization

ScopeKey = tuple[int, int, str]
LockMode = Literal["shared", "exclusive"]
_batches: WeakKeyDictionary[SessionTransaction, bool] = WeakKeyDictionary()


@event.listens_for(Session, "after_transaction_end")
def _forget_batch(session: Session, transaction: SessionTransaction) -> None:
    if transaction.parent is None:
        _batches.pop(transaction, None)


def _transaction(session: AsyncSession) -> SessionTransaction:
    transaction = session.sync_session.get_transaction()
    if (
        transaction is None
        or not transaction.is_active
        or not session.is_active
        or session.in_nested_transaction()
    ):
        raise RuntimeError(
            "an active outer transaction without a savepoint is required"
        )
    return transaction


def _normalize(
    requests: Iterable[tuple[ScopeKey, LockMode]],
) -> dict[ScopeKey, LockMode]:
    result: dict[ScopeKey, LockMode] = {}
    for key, mode in requests:
        if (
            not isinstance(key, tuple)
            or len(key) != 3
            or type(key[0]) is not int
            or type(key[1]) is not int
            or not isinstance(key[2], str)
            or mode not in ("shared", "exclusive")
        ):
            raise ValueError("invalid scope lock request")
        if key not in result or mode == "exclusive":
            result[key] = mode
    return dict(sorted(result.items()))


async def _rollback(session: AsyncSession) -> None:
    task = asyncio.create_task(session.rollback())
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
    task.result()


@dataclass(frozen=True)
class ScopeLocks:
    _session: AsyncSession
    _transaction: SessionTransaction
    _connection: AsyncConnection
    _connection_transaction: RootTransaction
    _keys: Mapping[ScopeKey, LockMode]

    def require_session(self, session: AsyncSession) -> None:
        if session is not self._session:
            raise RuntimeError("scope locks belong to a different session")
        if _transaction(session) is not self._transaction:
            raise RuntimeError("scope locks belong to a different transaction")
        sync_connection = self._connection.sync_connection
        if (
            sync_connection is None
            or sync_connection.get_transaction() is not self._connection_transaction
            or not self._connection_transaction.is_active
            or not self._connection.in_transaction()
            or self._connection.in_nested_transaction()
        ):
            raise RuntimeError(
                "scope locks require the original connection outer transaction"
            )

    def require(self, key: ScopeKey, mode: LockMode = "shared") -> None:
        self.require_session(self._session)
        if mode not in ("shared", "exclusive") or self._keys.get(key) not in (
            ("exclusive",) if mode == "exclusive" else ("shared", "exclusive")
        ):
            raise RuntimeError("scope lock does not cover request")

    async def valid_scope(self, key: ScopeKey) -> ScopeAuthorization | None:
        """Read database time and refresh authorization after acquiring the batch."""
        self.require(key)
        now = await self._session.scalar(select(func.clock_timestamp()))
        self.require(key)
        account, region, scope = key
        stmt = (
            select(ScopeAuthorization)
            .where(
                ScopeAuthorization.account_id == account,
                ScopeAuthorization.region_id == region,
                ScopeAuthorization.scope_type == scope,
                ScopeAuthorization.is_active.is_(True),
                ScopeAuthorization.valid_from <= now,
                (ScopeAuthorization.valid_to.is_(None))
                | (ScopeAuthorization.valid_to > now),
            )
            .execution_options(populate_existing=True)
        )
        result = (await self._session.scalars(stmt)).first()
        self.require(key)
        return result


async def acquire_scope_locks(
    session: AsyncSession, requests: Iterable[tuple[ScopeKey, LockMode]]
) -> ScopeLocks:
    keys = _normalize(requests)
    if session.in_nested_transaction():
        raise RuntimeError("scope lock acquisition inside a savepoint is unsupported")
    if not isinstance(session.get_bind(), Engine):
        raise RuntimeError("an engine-bound application session is required")
    existing = session.sync_session.get_transaction()
    if existing is not None:
        _transaction(session)
        if existing in _batches:
            raise RuntimeError("scope lock batch already attempted in this transaction")
    try:
        connection = await session.connection()
        transaction = _transaction(session)
        if connection.in_nested_transaction():
            raise RuntimeError("connection savepoints are unsupported")
        if transaction in _batches:
            raise RuntimeError("scope lock batch already attempted in this transaction")
        sync_connection = connection.sync_connection
        if sync_connection is None:
            raise RuntimeError("an initialized connection is required")
        connection_transaction = sync_connection.get_transaction()
        if connection_transaction is None or not connection_transaction.is_active:
            raise RuntimeError("an active connection outer transaction is required")
        _batches[transaction] = True
        locks = ScopeLocks(
            session,
            transaction,
            connection,
            connection_transaction,
            MappingProxyType(keys),
        )
        for (account, region, scope), mode in keys.items():
            key = (account, region, scope)
            locks.require(key, mode)
            function = (
                "pg_advisory_xact_lock"
                if mode == "exclusive"
                else "pg_advisory_xact_lock_shared"
            )
            await session.execute(
                text(f"SELECT {function}(hashtextextended(:lock_name, 0))"),
                {"lock_name": f"tomori:scope:{account}:{region}:{scope}"},
            )
            locks.require(key, mode)
        return locks
    except BaseException as error:
        try:
            await _rollback(session)
        except BaseException as rollback_error:
            raise error from rollback_error
        raise
