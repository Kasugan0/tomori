"""SLA rule payloads must retain the fixed statutory deadline."""

import pytest

from tomori.services.exceptions import INVALID_RULE_PAYLOAD, AppError
from tomori.services.grading import validate_rule_payload


@pytest.mark.parametrize("hours", [24, 49, 0, -1, True, False, 48.0, 48.5])
def test_sla_rule_rejects_nonstatutory_deadline(hours: object) -> None:
    with pytest.raises(AppError) as caught:
        validate_rule_payload("sla_policy", {"statutory_deadline_hours": hours})

    assert caught.value.code == INVALID_RULE_PAYLOAD


def test_sla_rule_defaults_preserve_all_priorities() -> None:
    result = validate_rule_payload("sla_policy", {"statutory_deadline_hours": 48})

    assert result == {
        "statutory_deadline_hours": 48,
        "response_minutes": None,
        "emergency_notice_hours": 24,
        "applies_to_priorities": ["P1", "P2", "P3", "P4"],
    }


def test_sla_rule_preserves_explicit_values() -> None:
    payload = {
        "statutory_deadline_hours": 48,
        "response_minutes": 30,
        "emergency_notice_hours": 12,
        "applies_to_priorities": ["P4", "P2", "P1", "P3"],
    }

    assert validate_rule_payload("sla_policy", payload) == payload


@pytest.mark.parametrize("priorities", [["P1", "P2", "P3"], ["P1", "P2", "P3", "P5"]])
def test_sla_rule_rejects_incomplete_or_invalid_priorities(
    priorities: list[str],
) -> None:
    with pytest.raises(AppError) as caught:
        validate_rule_payload(
            "sla_policy",
            {"statutory_deadline_hours": 48, "applies_to_priorities": priorities},
        )

    assert caught.value.code == INVALID_RULE_PAYLOAD
