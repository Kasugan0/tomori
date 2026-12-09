import uuid
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from itertools import product

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from tomori.models.scope_authorization import ScopeAuthorization
from tomori.schemas.dispatch import MaterialItemIn
from tomori.services.dispatching.candidates import (
    _is_scope_valid_at,
    score_candidate,
)
from tomori.services.dispatching.repair import (
    _normalize_optional_utc,
    _validate_unique_material_codes,
)
from tomori.services.exceptions import AppError
from tomori.services.grading import (
    _condition_matches,
    evaluate_grading,
    validate_rule_payload,
    verify_grading_completeness,
)
from tomori.services.sla import compute_accept_deadline, compute_deadlines
from tomori.services.state_machine import (
    build_audit_entry,
    compute_notification_backoff,
    create_notification_task,
    enqueue_notifications,
)
from tomori.services.state_machine.support import assert_transition
from tomori.services.state_machine.ticket import (
    _TICKET_ALLOWED_FROM,
    TICKET_TRANSITIONS,
)
from tomori.services.tickets.ai import _pick_primary_candidate


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        ({}, True),
        ({"fault_type": "LAMP_OUT"}, True),
        ({"fault_type": "DAMAGED"}, False),
        ({"fault_type_in": ["DAMAGED"]}, False),
        ({"fault_type_in": ["LAMP_OUT"]}, True),
        ({"fault_type_in": None}, True),
        ({"road_level": "MAIN"}, True),
        ({"road_level_in": ["SECONDARY"]}, False),
        ({"road_level_in": ["MAIN"]}, True),
        ({"road_level_in": None}, True),
        ({"asset_importance_in": None}, True),
        ({"asset_importance_in": ["HIGH"]}, True),
        ({"asset_importance_in": ["NORMAL"]}, False),
        ({"safety_flag": True}, True),
        ({"safety_flag": False}, False),
        ({"fault_type": None, "road_level": None, "safety_flag": None}, True),
        ({"fault_type": "LAMP_OUT", "road_level": "SECONDARY"}, False),
    ],
)
def test_grading_conditions_are_conjunctive(
    condition: dict[str, object], expected: bool
) -> None:
    assert (
        _condition_matches(
            condition,
            fault_type="LAMP_OUT",
            road_level="MAIN",
            asset_importance="HIGH",
            safety_flag=True,
        )
        is expected
    )


def test_grading_condition_requires_an_asset_for_importance_match() -> None:
    assert not _condition_matches(
        {"asset_importance_in": ["HIGH"]},
        fault_type="LAMP_OUT",
        road_level="MAIN",
        asset_importance=None,
        safety_flag=False,
    )


def test_transition_rejection_explains_allowed_states() -> None:
    assert_transition(
        entity="ticket",
        from_status="PENDING_DISPATCH",
        to_status="DISPATCHED",
        transitions=TICKET_TRANSITIONS,
        allowed_from_map=_TICKET_ALLOWED_FROM,
    )
    with pytest.raises(AppError) as caught:
        assert_transition(
            entity="ticket",
            from_status="CLOSED",
            to_status="DISPATCHED",
            transitions=TICKET_TRANSITIONS,
            allowed_from_map=_TICKET_ALLOWED_FROM,
        )
    assert caught.value.details is not None
    assert caught.value.details["from_status"] == "CLOSED"
    assert caught.value.details["allowed_to"] == []
    assert caught.value.details["allowed_from"] == [
        "PENDING_DISPATCH",
        "REWORK_PENDING_DISPATCH",
    ]


@pytest.mark.parametrize(
    ("attempt", "minutes"), [(0, 1), (1, 1), (2, 5), (3, 15), (10, 15)]
)
def test_notification_retry_backoff(attempt: int, minutes: int) -> None:
    assert compute_notification_backoff(attempt) == timedelta(minutes=minutes)


@pytest.mark.parametrize(
    ("active", "capacity", "skill", "rate", "expected"),
    [(0, 3, True, 1.0, 1.0), (3, 3, False, 0.0, 0.0), (5, 0, True, 0.5, 0.475)],
)
def test_dispatch_score_respects_capacity_floor_and_skill(
    active: int, capacity: int, skill: bool, rate: float, expected: float
) -> None:
    assert (
        score_candidate(
            active_dispatch_count=active,
            max_active_dispatch=capacity,
            skill_match=skill,
            on_time_rate=rate,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("active", "start_offset", "end_offset", "expected"),
    [
        (False, -1, 1, False),
        (True, 1, None, False),
        (True, 0, 1, True),
        (True, -1, 0, False),
        (True, -1, None, True),
    ],
)
def test_dispatch_scope_validity_at_exact_boundaries(
    active: bool, start_offset: int, end_offset: int | None, expected: bool
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    scope = ScopeAuthorization(
        account_id=1,
        region_id=1,
        scope_type="REPAIR",
        is_active=active,
        valid_from=now + timedelta(microseconds=start_offset),
        valid_to=now + timedelta(microseconds=end_offset)
        if end_offset is not None
        else None,
    )
    assert _is_scope_valid_at(scope, now) is expected


def test_dispatch_rejects_duplicate_material_codes() -> None:
    first = MaterialItemIn(
        material_code="BOLT", material_name="螺栓", quantity=Decimal("1"), unit="PCS"
    )
    second = MaterialItemIn(
        material_code="LAMP", material_name="灯具", quantity=Decimal("1"), unit="PCS"
    )
    _validate_unique_material_codes([first, second])
    with pytest.raises(AppError) as caught:
        _validate_unique_material_codes([first, second, first])
    assert caught.value.details == {"field": "materials", "material_code": "BOLT"}


def test_repair_timestamp_requires_offset_and_normalizes_to_utc() -> None:
    assert _normalize_optional_utc(None) is None
    local = datetime(2026, 1, 1, 8, tzinfo=timezone(timedelta(hours=8)))
    assert _normalize_optional_utc(local) == datetime(2026, 1, 1, tzinfo=UTC)
    with pytest.raises(AppError) as caught:
        _normalize_optional_utc(datetime(2026, 1, 1))
    assert caught.value.details == {"reason": "NAIVE_DATETIME_FORBIDDEN"}


def test_primary_candidate_ignores_nonfault_and_unknown_types() -> None:
    low = {
        "is_fault_candidate": True,
        "candidate_fault_type": "LAMP_OUT",
        "fused_confidence": 0.3,
    }
    high = {
        "is_fault_candidate": True,
        "candidate_fault_type": "LAMP_OUT",
        "fused_confidence": 0.7,
    }
    nonfault = {
        "is_fault_candidate": False,
        "candidate_fault_type": "LAMP_OUT",
        "fused_confidence": 1.0,
    }
    unknown = {
        "is_fault_candidate": True,
        "candidate_fault_type": "UNKNOWN",
        "fused_confidence": 1.0,
    }
    assert _pick_primary_candidate([{"candidates": [nonfault, unknown]}]) is None
    assert (
        _pick_primary_candidate(
            [{"candidates": [nonfault, low]}, {"candidates": [unknown, high]}]
        )
        == high
    )


def test_sla_response_and_acceptance_cutoff() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    response, repair = compute_deadlines(
        now, {"response_minutes": 30, "statutory_deadline_hours": 48}
    )
    assert response == now + timedelta(minutes=30)
    assert repair == now + timedelta(hours=48)
    assert compute_accept_deadline(now, repair, {"response_minutes": 30}) == response
    assert (
        compute_accept_deadline(
            repair - timedelta(minutes=5), repair, {"response_minutes": 30}
        )
        == repair
    )
    assert compute_accept_deadline(now, repair, {"response_minutes": None}) == repair


@pytest.mark.parametrize("value", [0, -1, True, "30"])
def test_invalid_sla_response_minutes_rejected(value: object) -> None:
    with pytest.raises(AppError):
        compute_deadlines(datetime(2026, 1, 1, tzinfo=UTC), {"response_minutes": value})


@pytest.mark.parametrize("value", [0, -1, True, "48", None])
def test_invalid_sla_statutory_hours_rejected(value: object) -> None:
    with pytest.raises(AppError) as caught:
        compute_deadlines(
            datetime(2026, 1, 1, tzinfo=UTC), {"statutory_deadline_hours": value}
        )
    assert caught.value.details is not None
    assert caught.value.details["statutory_deadline_hours"] == value


@pytest.mark.parametrize("response", [None, False, 0, -1, "30"])
def test_accept_deadline_uses_repair_deadline_for_nonpositive_policy(
    response: object,
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    repair_deadline = now + timedelta(hours=48)
    assert (
        compute_accept_deadline(now, repair_deadline, {"response_minutes": response})
        == repair_deadline
    )


@pytest.mark.parametrize(
    ("fault", "road", "importance", "safety", "bad_field"),
    [
        ("UNKNOWN", "MAIN", "HIGH", False, "fault_type"),
        ("LAMP_OUT", "UNKNOWN", "HIGH", False, "road_level"),
        ("LAMP_OUT", "MAIN", "UNKNOWN", False, "asset_importance"),
        ("LAMP_OUT", "MAIN", "HIGH", 1, "safety_flag"),
    ],
)
def test_grading_rejects_invalid_inputs(
    fault: str, road: str, importance: str, safety: object, bad_field: str
) -> None:
    with pytest.raises(AppError) as caught:
        evaluate_grading(fault, road, importance, safety)  # type: ignore[arg-type]
    assert caught.value.details is not None
    assert caught.value.details["field"] == bad_field


@pytest.mark.parametrize(
    ("code", "payload", "message"),
    [
        (
            "sla_policy",
            {"statutory_deadline_hours": 48, "applies_to_priorities": ["P1"]},
            "P1..P4",
        ),
        (
            "dispatch_scoring_weights",
            {"weights": {"workload": -1, "skill": 1, "on_time_rate": 1}},
            "权重",
        ),
        (
            "dispatch_scoring_weights",
            {"weights": {"workload": 0.1, "skill": 0.1, "on_time_rate": 0.1}},
            "之和",
        ),
        (
            "dispatch_scoring_weights",
            {
                "weights": {"workload": 0.5, "skill": 0.3, "on_time_rate": 0.2},
                "overload_penalty_factor": 2,
            },
            "overload_penalty_factor",
        ),
        (
            "grading_rules",
            {
                "rules": [{"rule_id": "R1", "priority": "P1", "any": [{}]}],
                "default_priority": "P4",
                "default_rule_id": "R4",
            },
            "至少需包含",
        ),
        (
            "grading_rules",
            {
                "rules": [
                    {"rule_id": "R1", "priority": "P1", "any": [{"safety_flag": True}]}
                ],
                "default_priority": "P4",
                "default_rule_id": "R1",
            },
            "不得与",
        ),
    ],
)
def test_rule_validation_rejects_precise_semantic_errors(
    code: str, payload: dict[str, object], message: str
) -> None:
    with pytest.raises(AppError) as caught:
        validate_rule_payload(code, payload)
    assert caught.value.details is not None
    assert any(message in error["msg"] for error in caught.value.details["errors"])


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"default_rule_id": "  "}, "default_rule_id"),
        ({"display_names": {"P1": "紧急"}}, "完整覆盖"),
        (
            {"display_names": {"P1": "紧急", "P2": "高", "P3": "中", "P4": "  "}},
            "不得为空白",
        ),
    ],
)
def test_grading_rule_metadata_validation(
    override: dict[str, object], message: str
) -> None:
    payload: dict[str, object] = {
        "rules": [{"rule_id": "R1", "priority": "P1", "any": [{"safety_flag": True}]}],
        "default_priority": "P4",
        "default_rule_id": "R4",
    }
    payload.update(override)
    with pytest.raises(AppError) as caught:
        validate_rule_payload("grading_rules", payload)
    assert caught.value.details is not None
    assert any(message in error["msg"] for error in caught.value.details["errors"])


def test_custom_grading_rules_match_and_fall_back() -> None:
    rules = {
        "rules": [
            {"rule_id": "  CUSTOM  ", "priority": "P2", "any": [{"road_level": "MAIN"}]}
        ],
        "default_priority": "P4",
        "default_rule_id": "  FALLBACK  ",
    }
    matched = evaluate_grading("LAMP_OUT", "MAIN", "HIGH", False, rules, rule_version=3)
    fallback = evaluate_grading(
        "LAMP_OUT", "BRANCH", None, False, rules, rule_version=3
    )
    assert (matched.priority, matched.matched_rule_id, matched.rule_version) == (
        "P2",
        "CUSTOM",
        3,
    )
    assert (fallback.priority, fallback.matched_rule_id) == ("P4", "FALLBACK")
    assert not fallback.emergency_action_required


@pytest.mark.parametrize(
    ("event_type", "channel", "max_attempts", "field"),
    [
        ("UNKNOWN", "IN_APP", 3, "event_type"),
        ("REPAIR_COMPLETED", "UNKNOWN", 3, "channel"),
        ("REPAIR_COMPLETED", "IN_APP", 0, "max_attempts"),
    ],
)
def test_notification_validation_identifies_the_bad_field(
    event_type: str, channel: str, max_attempts: int, field: str
) -> None:
    session = AsyncSession()
    with pytest.raises(AppError) as caught:
        create_notification_task(
            session,
            recipient_account_id=1,
            event_type=event_type,
            title="示例",
            body="示例",
            channel=channel,
            max_attempts=max_attempts,
        )
    assert caught.value.details is not None
    assert caught.value.details["field"] == field
    assert not session.new


def test_notification_creation_preserves_payload_and_enqueues_once() -> None:
    session = AsyncSession()
    notification = create_notification_task(
        session,
        recipient_account_id=42,
        event_type="REPAIR_COMPLETED",
        title="  ",
        body="需要验收",
        related_ticket_id=11,
        payload_json={"price": Decimal("12.50")},
    )
    assert notification in session.new
    assert notification.status == "PENDING"
    assert notification.title == "REPAIR_COMPLETED"
    assert notification.recipient_account_id == 42
    assert notification.related_ticket_id == 11
    assert notification.payload_json == {"price": "12.50"}


def test_notification_fanout_deduplicates_per_event_and_preserves_associations() -> (
    None
):
    session = AsyncSession()
    created = enqueue_notifications(
        session,
        [1, 1, 2],
        "TICKET_CONFIRMED",
        notify=[("REPAIR_COMPLETED", [2, 2, 3])],
        related_ticket_id=7,
        related_dispatch_id=8,
        payload_json={"reason": "test"},
    )
    assert [(item.event_type, item.recipient_account_id) for item in created] == [
        ("TICKET_CONFIRMED", 1),
        ("TICKET_CONFIRMED", 2),
        ("REPAIR_COMPLETED", 2),
        ("REPAIR_COMPLETED", 3),
    ]
    assert all(
        item.related_ticket_id == 7 and item.related_dispatch_id == 8
        for item in created
    )
    assert all(item.payload_json == {"reason": "test"} for item in created)
    assert len(session.new) == 4


def test_audit_snapshot_preserves_json_safe_values_and_error_context() -> None:
    request_id = uuid.UUID("12345678-1234-5678-1234-567812345678")
    timestamp = datetime(2026, 1, 1, tzinfo=UTC)
    audit = build_audit_entry(
        action="REPAIR_COMPLETED",
        resource_type="FAULT_TICKET",
        resource_id=42,
        ticket_id=42,
        request_id=request_id,
        response_status=422,
        method="unknown",
        snapshot={"values": (timestamp, Decimal("12.50"), request_id)},
    )
    assert audit.request_id == request_id
    assert audit.method == "POST"
    assert audit.error_code == "ERROR"
    assert audit.business_snapshot_json == {
        "values": [timestamp.isoformat(), "12.50", str(request_id)]
    }


def test_audit_metadata_is_normalized_for_database_storage() -> None:
    audit = build_audit_entry(
        action="TICKET_CREATED",
        resource_type="FAULT_TICKET",
        resource_id=1,
        ticket_id=1,
        audit_meta={
            "request_id": "not-a-uuid",
            "method": "patch",
            "path": "/" + "x" * 300,
            "response_status": 409,
            "request_payload": {1: [None, True, Decimal("1.20")]},
            "response_body_json": {"values": frozenset({"one"})},
            "user_agent": "a" * 300,
        },
    )
    assert isinstance(audit.request_id, uuid.UUID)
    assert audit.method == "PATCH"
    assert len(audit.path) == 256
    assert audit.response_status == 409
    assert audit.error_code == "ERROR"
    assert audit.request_payload == {"1": [None, True, "1.20"]}
    assert audit.response_body_json == {"values": ["one"]}
    assert audit.user_agent == "a" * 256


@pytest.mark.parametrize(
    ("fault", "road", "importance", "safety"),
    list(
        product(
            (
                "LAMP_OUT",
                "FIXTURE_DAMAGED",
                "OCCLUDED",
                "ELECTRIC_HAZARD",
                "FLICKERING",
                "OTHER",
            ),
            ("EXPRESS", "MAIN", "BRANCH"),
            ("CRITICAL", "HIGH", "NORMAL", None),
            (False, True),
        )
    ),
)
def test_grading_each_input_has_expected_result(
    fault: str, road: str, importance: str | None, safety: bool
) -> None:
    # Columns are CRITICAL, HIGH, NORMAL, None; rows apply when safety is false.
    matrix = {
        "LAMP_OUT": ("1122", "2222", "2233"),
        "FIXTURE_DAMAGED": ("1122", "2222", "2233"),
        "OCCLUDED": ("1122", "2233", "2233"),
        "ELECTRIC_HAZARD": ("1111", "1111", "1111"),
        "FLICKERING": ("1122", "2233", "2233"),
        "OTHER": ("1122", "2233", "2244"),
    }
    road_index = ("EXPRESS", "MAIN", "BRANCH").index(road)
    importance_index = ("CRITICAL", "HIGH", "NORMAL", None).index(importance)
    grade = "1" if safety else matrix[fault][road_index][importance_index]
    rule_ids = {
        "1": "R1_SAFETY_OR_EXPRESS_CRITICAL",
        "2": "R2_EXPRESS_OR_MAIN_CORE_OR_CRITICAL_ASSET",
        "3": "R3_BRANCH_OR_MAIN_MINOR",
        "4": "R4_FALLBACK_OBSERVATION",
    }
    outcome = evaluate_grading(fault, road, importance, safety, rule_version=7)
    assert outcome.priority == f"P{grade}"
    assert outcome.matched_rule_id == rule_ids[grade]
    assert outcome.emergency_action_required is (safety or fault == "ELECTRIC_HAZARD")
    assert outcome.rule_version == 7
    assert outcome.inputs == {
        "fault_type": fault,
        "road_level": road,
        "asset_importance": importance,
        "safety_flag": safety,
    }


def test_grading_rule_table_covers_all_144_combinations() -> None:
    assert verify_grading_completeness() == {
        "R1_SAFETY_OR_EXPRESS_CRITICAL": 94,
        "R2_EXPRESS_OR_MAIN_CORE_OR_CRITICAL_ASSET": 34,
        "R3_BRANCH_OR_MAIN_MINOR": 14,
        "R4_FALLBACK_OBSERVATION": 2,
    }


def test_invalid_rule_reports_validation_error() -> None:
    with pytest.raises(AppError) as caught:
        validate_rule_payload("sla_policy", {"response_minutes": -1})
    assert caught.value.details is not None
    assert caught.value.details["rule_code"] == "sla_policy"
    assert caught.value.details["errors"]
