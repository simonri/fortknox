"""src/lib/bookkeeping/accruals/business-events.ts, which the TS tests only through the posting port in shadow
(accruals/__tests__/service.engine-input.test.ts and the accruals route's, ported and waiting for the port). The posting
port's own helpers (bookkeeping.api.17/.18) are replaced here."""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping import posting_port
from api.bookkeeping.accruals_business_events import accrual_dissolution_business_event, accrual_storno_business_event, year_end_accrual_business_event

BASIS = {"link_basis": "system_derived", "link_evidence": None}
EVIDENCE = {"evidence": {"link_basis": "system_derived"}, "pendingOperationId": None}


@pytest.fixture(autouse=True)
def _posting_port(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(posting_port, "posting_evidence", lambda basis: {"evidence": {"link_basis": basis["link_basis"]}, "pendingOperationId": None})
  monkeypatch.setattr(posting_port, "mapping_version", lambda source, rubric_version=None: f"{source}@1")


@pytest.mark.parametrize(
  ("schedule", "subject"),
  [
    ({"supplier_invoice_id": "si-1"}, {"type": "supplier_invoice", "id": "si-1"}),
    ({"invoice_id": "inv-1"}, {"type": "invoice", "id": "inv-1"}),
    ({}, None),
    ({"source_kind": "manual", "origin_journal_entry_id": "je-1", "supplier_invoice_id": "si-1"}, {"type": "journal_entry", "id": "je-1"}),
    ({"source_kind": "manual"}, {"type": "accrual_schedule", "id": "s-1"}),
  ],
)
def test_a_dissolution_and_its_storno_name_the_schedules_subject(schedule: dict[str, Any], subject: dict[str, str] | None) -> None:
  schedule = {"id": "s-1", "source_kind": "invoice", **schedule}
  assert accrual_dissolution_business_event(schedule=schedule, occurred_on="2026-03-31", amount=Decimal("-100.50"), link_basis=BASIS) == {
    "kind": "ledger.accrual",
    "category": None,
    "occurredOn": "2026-03-31",
    "subject": subject,
    "currency": "SEK",
    "amount": Decimal("100.50"),
    "amountSek": Decimal("100.50"),
    **EVIDENCE,
    "mappingVersion": "accrualSchedule@1",
    "jurisdiction": "SE",
  }
  assert accrual_storno_business_event(schedule=schedule, occurred_on="2026-04-02", link_basis=BASIS) == {
    "kind": "ledger.storno",
    "category": None,
    "occurredOn": "2026-04-02",
    "subject": subject,
    **EVIDENCE,
    "jurisdiction": "SE",
  }


@pytest.mark.parametrize(
  ("accrual", "kind", "category"),
  [("audit_fee", "ledger.accrual", None), ("vacation_liability_change", "payroll.vacation_liability_adjusted", "expense.personnel")],
)
def test_a_year_end_periodisering_names_the_year_it_closes(accrual: str, kind: str, category: str | None) -> None:
  event = year_end_accrual_business_event(accrual=accrual, fiscal_period_id="fp-1", period_end="2025-12-31", amount=Decimal(-4200), link_basis=BASIS)
  assert event == {
    "kind": kind,
    "category": category,
    "occurredOn": "2025-12-31",
    "subject": {"type": "fiscal_period", "id": "fp-1"},
    "currency": "SEK",
    "amount": Decimal(4200),
    "amountSek": Decimal(4200),
    **EVIDENCE,
    "mappingVersion": "yearEndAccruals@1",
    "jurisdiction": "SE",
  }
