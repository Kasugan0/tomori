"""Public API for the ticket, dispatch, rework and notification state machines.

Each state machine validates its transitions and writes the corresponding audit and
notification records in the caller's transaction (DESIGN §1.1, §2.1–2.4, §3.1).
"""

from tomori.services.state_machine.dispatch import (
    DISPATCH_STATES,
    DISPATCH_TERMINAL_STATES,
    DISPATCH_TRANSITIONS,
    create_dispatch_record,
    transition_dispatch,
)
from tomori.services.state_machine.notification import (
    NOTIFICATION_EVENT_TYPES,
    NOTIFICATION_STATES,
    NOTIFICATION_TERMINAL_STATES,
    NOTIFICATION_TRANSITIONS,
    compute_notification_backoff,
    create_notification_task,
    enqueue_notifications,
    transition_notification,
)
from tomori.services.state_machine.recipients import (
    list_all_active_admin_ids,
    list_all_admin_ids,
    list_region_admin_ids,
)
from tomori.services.state_machine.rework import (
    REWORK_STATES,
    REWORK_TERMINAL_STATES,
    REWORK_TRANSITIONS,
    create_rework_order,
    transition_rework,
)
from tomori.services.state_machine.support import build_audit_entry
from tomori.services.state_machine.ticket import (
    TICKET_INITIAL_STATES,
    TICKET_STATES,
    TICKET_TERMINAL_STATES,
    TICKET_TRANSITIONS,
    create_ticket_record,
    ticket_deep_link,
    transition_ticket,
)

__all__ = [
    "DISPATCH_STATES",
    "DISPATCH_TERMINAL_STATES",
    "DISPATCH_TRANSITIONS",
    "NOTIFICATION_EVENT_TYPES",
    "NOTIFICATION_STATES",
    "NOTIFICATION_TERMINAL_STATES",
    "NOTIFICATION_TRANSITIONS",
    "REWORK_STATES",
    "REWORK_TERMINAL_STATES",
    "REWORK_TRANSITIONS",
    "TICKET_INITIAL_STATES",
    "TICKET_STATES",
    "TICKET_TERMINAL_STATES",
    "TICKET_TRANSITIONS",
    "build_audit_entry",
    "compute_notification_backoff",
    "create_dispatch_record",
    "create_notification_task",
    "create_rework_order",
    "create_ticket_record",
    "enqueue_notifications",
    "list_all_active_admin_ids",
    "list_all_admin_ids",
    "list_region_admin_ids",
    "ticket_deep_link",
    "transition_dispatch",
    "transition_notification",
    "transition_rework",
    "transition_ticket",
]
