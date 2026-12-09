"""派工候选人推荐排序与指派评分快照。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final

from sqlalchemy import Case, and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.db.types import ensure_utc
from tomori.models.account import Account
from tomori.models.account_role import AccountRole
from tomori.models.dispatch_record import DispatchRecord
from tomori.models.fault_ticket import FaultTicket
from tomori.models.role import Role
from tomori.models.scope_authorization import ScopeAuthorization
from tomori.schemas.common import NotEligibleReason
from tomori.schemas.dispatch import (
    DispatchCandidateItem,
    DispatchCandidatesResponseOut,
    DispatchExcludedItem,
)
from tomori.services.grading import get_active_rule

DEFAULT_DISPATCH_SCORING_WEIGHTS: Final[dict[str, Any]] = {
    "weights": {
        "workload": 0.40,
        "skill": 0.35,
        "on_time_rate": 0.25,
    },
    "max_recommendations": 10,
    "overload_penalty_factor": 0.0,
}
_MIN_UTC_DT: Final = datetime.min.replace(tzinfo=UTC)
_DEFAULT_ON_TIME_RATE: Final = 0.5


@dataclass(frozen=True)
class _CandidateActivity:
    active_counts: dict[int, int]
    last_dispatched: dict[int, datetime]
    on_time_rates: dict[int, float]


def _is_scope_valid_at(scope: ScopeAuthorization, at: datetime) -> bool:
    if not scope.is_active or ensure_utc(scope.valid_from) > at:
        return False
    return scope.valid_to is None or ensure_utc(scope.valid_to) > at


def score_candidate(
    *,
    active_dispatch_count: int,
    max_active_dispatch: int,
    skill_match: bool,
    on_time_rate: float,
    workload_weight: float = 0.40,
    skill_weight: float = 0.35,
    on_time_weight: float = 0.25,
) -> float:
    """纯函数计算候选维修员推荐分（四舍五入至 4 位小数）。"""
    effective_cap = max(max_active_dispatch, 1)
    workload_score = max(0.0, 1.0 - (active_dispatch_count / effective_cap))
    skill_score = 1.0 if skill_match else 0.0
    total = (
        workload_weight * workload_score
        + skill_weight * skill_score
        + on_time_weight * on_time_rate
    )
    return round(total, 4)


async def _load_scoring_config(
    session: AsyncSession,
) -> tuple[int, float, float, float, int]:
    loaded = await get_active_rule(session, "dispatch_scoring_weights")
    if loaded is None:
        rule_version = 1
        rule_value = DEFAULT_DISPATCH_SCORING_WEIGHTS
    else:
        rule_version, rule_value = loaded
    raw_weights = rule_value.get("weights")
    weights: Mapping[str, Any] = (
        raw_weights
        if isinstance(raw_weights, Mapping)
        else DEFAULT_DISPATCH_SCORING_WEIGHTS["weights"]
    )
    w_workload = float(weights.get("workload", 0.40))
    w_skill = float(weights.get("skill", 0.35))
    w_on_time = float(weights.get("on_time_rate", 0.25))
    max_rec = int(rule_value.get("max_recommendations", 10))
    return rule_version, w_workload, w_skill, w_on_time, max_rec


def _late_dispatch_case() -> Case[int]:
    return case(
        (
            and_(
                FaultTicket.repair_deadline_at.is_not(None),
                DispatchRecord.completed_at.is_not(None),
                DispatchRecord.completed_at > FaultTicket.repair_deadline_at,
            ),
            1,
        ),
        else_=0,
    )


def _on_time_rate(completed_count: int, late_count: int) -> float:
    if completed_count == 0:
        return _DEFAULT_ON_TIME_RATE
    return (completed_count - late_count) / completed_count


async def _compute_technician_on_time_rate(
    session: AsyncSession,
    technician_account_id: int,
) -> float:
    row = (
        await session.execute(
            select(
                func.count(DispatchRecord.id),
                func.coalesce(func.sum(_late_dispatch_case()), 0),
            )
            .join(FaultTicket, FaultTicket.id == DispatchRecord.ticket_id)
            .where(
                DispatchRecord.technician_account_id == technician_account_id,
                DispatchRecord.status == "COMPLETED",
            )
        )
    ).one()
    return _on_time_rate(int(row[0] or 0), int(row[1] or 0))


async def _build_candidate_snapshot(
    session: AsyncSession,
    *,
    ticket: FaultTicket,
    tech_account: Account,
    scope: ScopeAuthorization,
    active_count: int,
    max_active: int,
    dispatch_mode: str,
    extra: dict[str, Any] | None = None,
) -> tuple[Decimal, dict[str, Any]]:
    rule_version, w_workload, w_skill, w_on_time, _ = await _load_scoring_config(
        session
    )
    skill_match = ticket.fault_type in (tech_account.skills or [])
    on_time_rate = await _compute_technician_on_time_rate(session, tech_account.id)
    score_val = score_candidate(
        active_dispatch_count=active_count,
        max_active_dispatch=max_active,
        skill_match=skill_match,
        on_time_rate=on_time_rate,
        workload_weight=w_workload,
        skill_weight=w_skill,
        on_time_weight=w_on_time,
    )
    snapshot: dict[str, Any] = {
        "rule_code": "dispatch_scoring_weights",
        "rule_version": rule_version,
        "weights": {
            "workload": w_workload,
            "skill": w_skill,
            "on_time_rate": w_on_time,
        },
        "assigned_technician": {
            "account_id": tech_account.id,
            "username": tech_account.username,
            "full_name": tech_account.full_name,
            "scope_authorization_id": scope.id,
            "active_dispatch_count": active_count,
            "max_active_dispatch": max_active,
            "skill_match": skill_match,
            "on_time_rate": round(on_time_rate, 4),
            "recommend_score": score_val,
        },
        "dispatch_mode": dispatch_mode,
    }
    if extra:
        snapshot.update(extra)
    return Decimal(f"{score_val:.4f}"), snapshot


async def _load_candidate_pool(
    session: AsyncSession,
    region_id: int,
) -> dict[int, tuple[Account, str | None]]:
    tech_stmt = (
        select(Account, Role.code)
        .join(AccountRole, AccountRole.account_id == Account.id)
        .join(Role, Role.id == AccountRole.role_id)
        .where(Role.code == "TECHNICIAN")
    )
    scoped_stmt = (
        select(Account, Role.code)
        .outerjoin(AccountRole, AccountRole.account_id == Account.id)
        .outerjoin(Role, Role.id == AccountRole.role_id)
        .join(ScopeAuthorization, ScopeAuthorization.account_id == Account.id)
        .where(
            ScopeAuthorization.region_id == region_id,
            ScopeAuthorization.scope_type == "REPAIR",
        )
    )
    pool: dict[int, tuple[Account, str | None]] = {
        account.id: (account, role_code)
        for account, role_code in (await session.execute(tech_stmt)).all()
    }
    for account, role_code in (await session.execute(scoped_stmt)).all():
        pool.setdefault(account.id, (account, role_code))
    return pool


async def _load_candidate_activity(
    session: AsyncSession,
    account_ids: list[int],
) -> _CandidateActivity:
    technician_id = DispatchRecord.technician_account_id
    active_rows = (
        await session.execute(
            select(technician_id, func.count(DispatchRecord.id))
            .where(
                technician_id.in_(account_ids),
                DispatchRecord.status.in_(("PENDING_ACCEPT", "ACCEPTED")),
            )
            .group_by(technician_id)
        )
    ).all()
    active_counts = {int(aid): int(count) for aid, count in active_rows}
    last_dispatch_rows = (
        await session.execute(
            select(technician_id, func.max(DispatchRecord.dispatched_at))
            .where(technician_id.in_(account_ids))
            .group_by(technician_id)
        )
    ).all()
    last_dispatched = {
        int(aid): ensure_utc(last_at)
        for aid, last_at in last_dispatch_rows
        if last_at is not None
    }
    performance_rows = (
        await session.execute(
            select(
                technician_id,
                func.count(DispatchRecord.id),
                func.coalesce(func.sum(_late_dispatch_case()), 0),
            )
            .join(FaultTicket, FaultTicket.id == DispatchRecord.ticket_id)
            .where(
                technician_id.in_(account_ids),
                DispatchRecord.status == "COMPLETED",
            )
            .group_by(technician_id)
        )
    ).all()
    return _CandidateActivity(
        active_counts=active_counts,
        last_dispatched=last_dispatched,
        on_time_rates={
            int(aid): _on_time_rate(int(completed or 0), int(late or 0))
            for aid, completed, late in performance_rows
        },
    )


async def _load_candidate_scopes(
    session: AsyncSession,
    account_ids: list[int],
    region_id: int,
) -> dict[int, list[ScopeAuthorization]]:
    scopes = await session.scalars(
        select(ScopeAuthorization)
        .where(
            ScopeAuthorization.account_id.in_(account_ids),
            ScopeAuthorization.region_id == region_id,
            ScopeAuthorization.scope_type == "REPAIR",
        )
        .order_by(ScopeAuthorization.id.asc())
    )
    scopes_by_account: dict[int, list[ScopeAuthorization]] = {}
    for scope in scopes.all():
        scopes_by_account.setdefault(scope.account_id, []).append(scope)
    return scopes_by_account


def _find_candidate_scope(
    account: Account,
    role_code: str | None,
    scopes: list[ScopeAuthorization],
    active_count: int,
    at: datetime,
) -> ScopeAuthorization | NotEligibleReason:
    if role_code != "TECHNICIAN":
        return "WRONG_ROLE"
    if account.status != "ACTIVE":
        return "ACCOUNT_INACTIVE"
    scope = next((scope for scope in scopes if _is_scope_valid_at(scope, at)), None)
    if scope is None:
        return "SCOPE_EXPIRED" if scopes else "NO_REGION_SCOPE"
    if active_count >= account.max_active_dispatch:
        return "OVERLOADED"
    return scope


def _rank_candidates(
    ticket: FaultTicket,
    at: datetime,
    account_ids: list[int],
    pool: dict[int, tuple[Account, str | None]],
    activity: _CandidateActivity,
    scopes: dict[int, list[ScopeAuthorization]],
    weights: tuple[float, float, float],
    max_recommendations: int,
) -> tuple[list[DispatchCandidateItem], list[DispatchExcludedItem]]:
    w_workload, w_skill, w_on_time = weights
    ranked: list[tuple[tuple[float, int, datetime, int], DispatchCandidateItem]] = []
    excluded: list[DispatchExcludedItem] = []
    for account_id in account_ids:
        account, role_code = pool[account_id]
        active_count = activity.active_counts.get(account_id, 0)
        scope = _find_candidate_scope(
            account, role_code, scopes.get(account_id, []), active_count, at
        )
        if isinstance(scope, str):
            excluded.append(
                DispatchExcludedItem(
                    account_id=account.id,
                    username=account.username,
                    full_name=account.full_name,
                    reason=scope,
                    active_dispatch_count=active_count,
                    max_active_dispatch=account.max_active_dispatch,
                )
            )
            continue

        skill_match = ticket.fault_type in (account.skills or [])
        on_time_rate = activity.on_time_rates.get(account_id, _DEFAULT_ON_TIME_RATE)
        score = score_candidate(
            active_dispatch_count=active_count,
            max_active_dispatch=account.max_active_dispatch,
            skill_match=skill_match,
            on_time_rate=on_time_rate,
            workload_weight=w_workload,
            skill_weight=w_skill,
            on_time_weight=w_on_time,
        )
        last_dispatched = activity.last_dispatched.get(account_id, _MIN_UTC_DT)
        candidate = DispatchCandidateItem(
            account_id=account.id,
            username=account.username,
            full_name=account.full_name,
            scope_authorization_id=scope.id,
            active_dispatch_count=active_count,
            max_active_dispatch=account.max_active_dispatch,
            skill_match=skill_match,
            on_time_rate=round(on_time_rate, 4),
            recommend_score=score,
        )
        ranked.append(((-score, active_count, last_dispatched, account_id), candidate))

    ranked.sort(key=lambda pair: pair[0])
    return [item for _, item in ranked[:max_recommendations]], excluded


async def compute_dispatch_candidates(
    session: AsyncSession,
    ticket: FaultTicket,
    *,
    now: datetime | None = None,
) -> DispatchCandidatesResponseOut:
    """计算工单推荐维修员列表与不合格排除清单（5 值原因 + 确定性三级并列裁决）。"""
    ts = ensure_utc(now)
    _, w_workload, w_skill, w_on_time, max_recommendations = await _load_scoring_config(
        session
    )
    pool = await _load_candidate_pool(session, ticket.region_id)
    if not pool:
        return DispatchCandidatesResponseOut(
            ticket_id=ticket.id,
            generated_at=ts,
            candidates=[],
            excluded=[],
        )

    account_ids = sorted(pool)
    activity = await _load_candidate_activity(session, account_ids)
    scopes = await _load_candidate_scopes(session, account_ids, ticket.region_id)
    candidates, excluded = _rank_candidates(
        ticket,
        ts,
        account_ids,
        pool,
        activity,
        scopes,
        (w_workload, w_skill, w_on_time),
        max_recommendations,
    )
    return DispatchCandidatesResponseOut(
        ticket_id=ticket.id,
        generated_at=ts,
        candidates=candidates,
        excluded=excluded,
    )
