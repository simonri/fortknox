"""The business events of imports and opening balances (port of src/lib/import/__tests__/import-business-events.test.ts)."""

from typing import Any

from api.bookkeeping.posting_port import build_row
from api.sie.opening_balance.business_events import opening_balance_business_event, opening_balance_storno_business_event, sie_import_business_event

COMPANY = "11111111-1111-4111-8111-111111111111"
PERIOD = "22222222-2222-4222-8222-222222222222"
JOB = "33333333-3333-4333-8333-333333333333"
OPERATION = "44444444-4444-4444-8444-444444444444"


def stored(event: Any, *columns: str) -> tuple[Any, ...]:
  row: Any = build_row(COMPANY, event, lambda: "55555555-5555-4555-8555-555555555555", None)
  return tuple(row[column] for column in columns)


def test_an_ib_is_dated_the_years_first_day_subject_the_year_with_no_amount() -> None:
  evidence: Any = {"link_basis": "agent_proposed_user_approved", "link_evidence": {"pending_operation_id": OPERATION}}
  event = opening_balance_business_event(PERIOD, "2026-01-01", evidence)
  assert stored(event, "kind", "category", "occurred_on", "subject_type", "subject_id") == (
    *("ledger.opening_balance", None, "2026-01-01"),
    *("fiscal_period", PERIOD),
  )
  assert stored(event, "party_type", "currency", "amount", "amount_sek", "mapping_version", "idempotency_key") == (None,) * 6
  assert stored(event, "pending_operation_id", "evidence") == (OPERATION, evidence)


def test_a_storno_of_an_ib_is_dated_the_day_subject_the_year() -> None:
  event = opening_balance_storno_business_event(PERIOD, "2026-10-18", {"link_basis": "system_derived", "link_evidence": None})
  assert stored(event, "kind", "occurred_on", "subject_type", "subject_id", "pending_operation_id", "evidence") == (
    *("ledger.storno", "2026-10-18", "fiscal_period", PERIOD, None),
    {"link_basis": "system_derived"},
  )


def test_an_import_job_is_one_event_keyed_by_the_job_with_references_only() -> None:
  event = sie_import_business_event(JOB, "f" * 64, 1204, "2026-10-18")
  assert stored(event, "kind", "category", "occurred_on", "subject_type", "subject_id") == ("ledger.history_import", None, "2026-10-18", "sie_import", JOB)
  assert stored(event, "party_type", "amount", "amount_sek", "mapping_version", "actor_type") == (None,) * 5
  assert stored(event, "tax_amounts", "evidence", "idempotency_key") == (
    [],
    {"link_basis": "import_carried_over", "file_hash": "f" * 64, "voucher_count": 1204},
    f"ledger.history_import:sie_import:{JOB}",
  )
