"""The rows and events the behandlingshistorik cases build, as the sources hand them over: PostgREST's JSON."""

from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any

from api.reports.behandlingshistorik_audit import NormaliseContext, audit_row_to_event
from api.reports.behandlingshistorik_values import RawEvent

_ids = count(1)
NBSP = "\u00a0"
USER_ACTOR = {"type": "user", "user_id": "user-1", "actor_label": None}
LABELS = {"user-1": "anna@example.se", "user-2": "anna@example.se"}

BASE_ENTRY: dict[str, Any] = {
  "id": "entry-1",
  "voucher_series": "A",
  "voucher_number": 12,
  "entry_date": "2026-03-09",
  "description": "Hyra mars",
  "source_type": "manual",
  "status": "posted",
  "committed_at": "2026-03-10T09:30:00.000Z",
  "user_id": "user-1",
  "committed_actor_type": None,
  "committed_actor_label": None,
  "commit_method": "user_accept",
  "reverses_id": None,
  "correction_of_id": None,
}


def entry(**values: Any) -> dict[str, Any]:
  return {**BASE_ENTRY, **values}


def audit_row(table: str, action: str, old: dict[str, Any] | None = None, new: dict[str, Any] | None = None, **values: Any) -> dict[str, Any]:
  return {
    "id": f"audit-{next(_ids)}",
    "user_id": "user-1",
    "action": action,
    "table_name": table,
    "record_id": "rec-1",
    "actor_id": "user-1",
    "actor_type": "user",
    "actor_label": None,
    "old_state": old,
    "new_state": new,
    "description": None,
    "created_at": "2026-03-10T10:00:00.000Z",
    **values,
  }


def audit_event(
  table: str, action: str, old: dict[str, Any] | None = None, new: dict[str, Any] | None = None, *, ctx: NormaliseContext | None = None, **values: Any
) -> RawEvent:
  """The event of one row; a row that says nothing fails here."""
  event = audit_row_to_event(audit_row(table, action, old, new, **values), ctx)
  assert event is not None
  return event


def silent(table: str, action: str, old: dict[str, Any] | None = None, new: dict[str, Any] | None = None, **values: Any) -> bool:
  return audit_row_to_event(audit_row(table, action, old, new, **values)) is None


def raw_event(**values: Any) -> RawEvent:
  event: Any = {
    "id": f"ev-{next(_ids)}",
    "occurred_at": "2026-03-10T10:00:00.000Z",
    "category": "kontoplan",
    "code": "account.created",
    "event": "Konto tillagt",
    "object": "1930 Företagskonto",
    "actor": USER_ACTOR,
    "details": [],
    "source": "audit_log",
    "count": 1,
    **values,
  }
  return event


def later(iso: str, milliseconds: int) -> str:
  return (datetime.fromisoformat(iso).astimezone(UTC) + timedelta(milliseconds=milliseconds)).isoformat()


def has(actual: Any, /, **expected: Any) -> bool:
  """The event carries these values (toMatchObject)."""
  assert {key: actual[key] for key in expected} == expected
  return True
