"""Port of src/lib/invoices/__tests__/duplicate-guard-history.test.ts (8 cases): the behandlingshistorik record written
when the duplicate-payment guard is bypassed with force. The TS mocked the detector and the
service-role insert; here the detector is a recording fake and the row lands in the real audit_log (a refused insert
is a trigger raising on it)."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.invoices import duplicate_payment_candidates
from api.invoices.duplicate_guard_history import (
  GUARD_BYPASSED_ACTION,
  INVOICE_DUPLICATE_PAYMENT_GUARD,
  SUPPLIER_INVOICE_DUPLICATE_PAYMENT_GUARD,
  record_invoice_duplicate_guard_bypass,
  record_supplier_invoice_duplicate_guard_bypass,
)
from api.models.user import User
from api.tests.invoicing.conftest import refuse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio


class Detector:
  def __init__(self) -> None:
    self.calls: list[dict[str, Any]] = []
    self.result: list[dict[str, Any]] = []
    self.error: Exception | None = None

  async def __call__(self, session: AsyncSession, **kwargs: Any) -> list[dict[str, Any]]:
    self.calls.append(kwargs)
    if self.error:
      raise self.error
    return self.result


@pytest.fixture
def detector(monkeypatch: pytest.MonkeyPatch) -> Detector:
  fake = Detector()
  monkeypatch.setattr(duplicate_payment_candidates, "find_duplicate_payment_candidates_for_supplier_invoice", fake)
  monkeypatch.setattr(duplicate_payment_candidates, "find_duplicate_payment_candidates_for_invoice", fake)
  return fake


SI = str(uuid4())
JE = str(uuid4())


def call_args(company: UUID, user: User, **over: Any) -> dict[str, Any]:
  return {
    "company_id": company,
    "invoice": {
      "id": SI,
      "supplier_invoice_number": "LF-7",
      "payment_reference": "123456789",
      "supplier_name": "Hi3G Access AB",
      "currency": "SEK",
      "total": 1000,
      "total_sek": 1000,
      "exchange_rate": None,
    },
    "payment_amount": 1000,
    "payment_date": "2026-05-12",
    "payment_account": "1930",
    "journal_entry_id": JE,
    "actor": {"user_id": str(user.id), "actor_type": "user"},
    **over,
  }


async def audit_rows(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM audit_log WHERE company_id = :c AND action = 'GUARD_BYPASSED'"), {"c": company})
  return [dict(r) for r in rows.mappings()]


async def test_names_the_bank_row_the_guard_would_have_flagged_and_the_voucher_it_already_carries(
  session: AsyncSession, company: UUID, user: User, detector: Detector
) -> None:
  detector.result = [
    {
      "id": "tx-1",
      "date": "2026-05-11",
      "amount": -1000,
      "description": "HI3G",
      "merchant_name": None,
      "reference": None,
      "journal_entry_id": "je-bank",
      "match_reason": "already_booked",
      "match_confidence": 0.85,
    }
  ]
  await record_supplier_invoice_duplicate_guard_bypass(session, **call_args(company, user))

  [row] = await audit_rows(session, company)
  assert row["action"] == GUARD_BYPASSED_ACTION
  assert row["table_name"] == "supplier_invoices"
  assert str(row["record_id"]) == SI
  assert row["company_id"] == company
  assert row["user_id"] == user.id
  assert row["actor_type"] == "user"
  assert row["new_state"] == {
    "guard": SUPPLIER_INVOICE_DUPLICATE_PAYMENT_GUARD,
    "reason": "force",
    "supplier_invoice_id": SI,
    "supplier_invoice_number": "LF-7",
    "payment_amount": 1000,
    "payment_currency": "SEK",
    "payment_date": "2026-05-12",
    "payment_account": "1930",
    "journal_entry_id": JE,
    "detector_failed": False,
    "candidate_count": 1,
    "candidates": [
      {
        "transaction_id": "tx-1",
        "date": "2026-05-11",
        "amount": -1000,
        "match_reason": "already_booked",
        "match_confidence": 0.85,
        "journal_entry_id": "je-bank",
      }
    ],
  }


async def test_re_runs_the_detector_with_the_invoice_currency_the_payment_was_banded_in(
  session: AsyncSession, company: UUID, user: User, detector: Detector
) -> None:
  invoice = {
    "id": str(uuid4()),
    "supplier_invoice_number": "LF-8",
    "payment_reference": None,
    "supplier_name": "Leverantör AB",
    "currency": "EUR",
    "total": 1000,
    "total_sek": 11500,
    "exchange_rate": 11.5,
  }
  await record_supplier_invoice_duplicate_guard_bypass(session, **call_args(company, user, invoice=invoice))

  assert detector.calls == [
    {
      "company_id": company,
      "invoice": {
        "supplier_invoice_number": "LF-8",
        "payment_reference": None,
        "supplier_name": "Leverantör AB",
        "currency": "EUR",
        "total": 1000,
        "total_sek": 11500,
        "exchange_rate": 11.5,
      },
      "payment_amount": 1000,
      "payment_date": "2026-05-12",
    }
  ]


async def test_records_the_override_even_when_the_guard_found_nothing_at_that_moment(
  session: AsyncSession, company: UUID, user: User, detector: Detector
) -> None:
  await record_supplier_invoice_duplicate_guard_bypass(session, **call_args(company, user))

  [row] = await audit_rows(session, company)
  assert row["new_state"]["candidate_count"] == 0
  assert row["new_state"]["candidates"] == []
  assert row["new_state"]["detector_failed"] is False
  assert "0 candidate transaction(s)" in row["description"]


async def test_records_the_override_flagged_as_unevaluated_when_the_detector_fails(
  session: AsyncSession, company: UUID, user: User, detector: Detector
) -> None:
  detector.error = RuntimeError("sweep exploded")
  await record_supplier_invoice_duplicate_guard_bypass(session, **call_args(company, user))

  [row] = await audit_rows(session, company)
  assert row["new_state"]["detector_failed"] is True
  assert row["new_state"]["candidate_count"] == 0


async def test_records_the_api_key_actor_the_v1_surface_passes(session: AsyncSession, company: UUID, user: User, detector: Detector) -> None:
  key_id = str(uuid4())
  actor = {"user_id": str(user.id), "actor_id": key_id, "actor_type": "api_key", "actor_label": "CI key"}
  await record_supplier_invoice_duplicate_guard_bypass(session, **call_args(company, user, actor=actor))

  [row] = await audit_rows(session, company)
  assert row["user_id"] == user.id
  assert str(row["actor_id"]) == key_id
  assert row["actor_type"] == "api_key"
  assert row["actor_label"] == "CI key"


async def test_rounds_the_payment_to_ore_and_tolerates_a_missing_payment_account(session: AsyncSession, company: UUID, user: User, detector: Detector) -> None:
  args = call_args(company, user, payment_amount=1000.005)
  del args["payment_account"]
  await record_supplier_invoice_duplicate_guard_bypass(session, **args)

  [row] = await audit_rows(session, company)
  assert row["new_state"]["payment_amount"] == 1000.01
  assert row["new_state"]["payment_account"] is None


async def test_never_throws_the_payment_is_already_posted_and_immutable(
  session: AsyncSession, company: UUID, user: User, detector: Detector, monkeypatch: pytest.MonkeyPatch
) -> None:
  with capture_logs() as logs:
    async with refuse(session, "audit_log", "INSERT", "rls"):
      assert await record_supplier_invoice_duplicate_guard_bypass(session, **call_args(company, user)) is None

    original = session.execute

    async def network_down(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if "INSERT INTO audit_log" in str(statement):
        raise ConnectionError("network down")
      return await original(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", network_down)
    assert await record_supplier_invoice_duplicate_guard_bypass(session, **call_args(company, user)) is None
    monkeypatch.setattr(session, "execute", original)

  assert [entry["event"] for entry in logs if entry["log_level"] == "error"] == ["audit_log insert failed for duplicate-guard bypass"] * 2
  # The request transaction survives both failures.
  assert await audit_rows(session, company) == []


async def test_labels_the_invoice_by_an_empty_number_and_by_its_id_only_when_the_number_is_missing(
  session: AsyncSession, company: UUID, user: User, detector: Detector
) -> None:
  args = call_args(company, user)
  await record_supplier_invoice_duplicate_guard_bypass(session, **{**args, "invoice": {**args["invoice"], "supplier_invoice_number": ""}})
  await record_supplier_invoice_duplicate_guard_bypass(session, **{**args, "invoice": {**args["invoice"], "supplier_invoice_number": None}})

  descriptions = sorted(row["description"] for row in await audit_rows(session, company))
  assert descriptions == sorted(
    [
      "Duplicate-payment guard bypassed with force on supplier invoice : 0 candidate transaction(s) at booking time",
      f"Duplicate-payment guard bypassed with force on supplier invoice {SI}: 0 candidate transaction(s) at booking time",
    ]
  )


async def test_keeps_an_empty_currency_and_falls_back_to_sek_only_when_it_is_missing(
  session: AsyncSession, company: UUID, user: User, detector: Detector
) -> None:
  # TS: invoice.currency ?? 'SEK'
  args = call_args(company, user)
  await record_supplier_invoice_duplicate_guard_bypass(session, **{**args, "invoice": {**args["invoice"], "currency": ""}})
  await record_supplier_invoice_duplicate_guard_bypass(session, **{**args, "invoice": {**args["invoice"], "currency": None}})

  currencies = sorted(row["new_state"]["payment_currency"] for row in await audit_rows(session, company))
  assert currencies == ["", "SEK"]


async def test_writes_the_same_record_on_the_customer_side_naming_the_invoice_and_the_voucher(
  session: AsyncSession, company: UUID, user: User, detector: Detector
) -> None:
  detector.result = [{"id": "tx-9", "date": "2026-03-26", "amount": 1250, "match_reason": "ocr_exact", "match_confidence": 0.99}]
  invoice = {"id": SI, "invoice_number": "F-1", "customer_name": "Kund AB", "currency": "SEK", "total": 1250, "total_sek": 1250, "exchange_rate": None}
  await record_invoice_duplicate_guard_bypass(session, **call_args(company, user, invoice=invoice, payment_amount=1250, payment_date="2026-03-30"))

  assert detector.calls[0]["invoice"]["customer_name"] == "Kund AB"
  [row] = await audit_rows(session, company)
  assert (row["action"], row["table_name"], str(row["record_id"])) == (GUARD_BYPASSED_ACTION, "invoices", SI)
  state = row["new_state"]
  assert {k: state[k] for k in ("guard", "invoice_id", "invoice_number", "journal_entry_id", "candidate_count")} == {
    "guard": INVOICE_DUPLICATE_PAYMENT_GUARD,
    "invoice_id": SI,
    "invoice_number": "F-1",
    "journal_entry_id": JE,
    "candidate_count": 1,
  }
  assert (state["candidates"][0]["transaction_id"], state["candidates"][0]["match_reason"]) == ("tx-9", "ocr_exact")
  # PII-safe: the record names ids and amounts, never the customer.
  assert "Kund AB" not in str(row)
