"""Port of src/app/api/transactions/bulk-book/__tests__/route.test.ts (18): POST /transactions/bulk-book.

The TS mocked applyTemplate (in one case), propagateUnderlagForBookedTransaction, detectBookingDuplicate,
appendProcessingHistory and the event bus: replaced the same way here and recorded (`seams`). It queued the
bulk_book_transactions RPC's answers; here the RPC is the real port (api.transactions.bulk_book) over database rows,
so each case seeds what makes it answer what the TS queued: a posted voucher whose 19xx net is the row sum for the
link path, a period and chart for the create path, two dates for BULK_BOOK_DATE_MISMATCH. "The RPC was not called" is
the recorded call list of the RPC port.
"""

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.events.bus import event_bus
from api.models.user import User
from api.tests.banking.categorize_fakes import set_settings
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.ledger.conftest import anonymous, insert_account, insert_entry, insert_period
from api.transactions import booking_duplicate, bulk_book, inbox_underlag
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

DAY = date(2026, 6, 5)


class Seams:
  def __init__(self) -> None:
    self.rpc_calls: list[tuple[Any, ...]] = []
    self.propagated: list[tuple[Any, ...]] = []
    self.detect_calls: list[tuple[Any, ...]] = []
    self.detect_answers: list[Any] = []
    self.detect_error: Exception | None = None
    self.history: list[Any] = []
    self.events: list[Any] = []
    self.template_calls: list[tuple[Any, ...]] = []


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> Seams:
  s = Seams()
  real_rpc = bulk_book.bulk_book_transactions_rpc

  async def rpc(*args: Any, **kwargs: Any) -> Any:
    s.rpc_calls.append(args)
    return await real_rpc(*args, **kwargs)

  async def propagate(session: Any, company_id: Any, tx_id: str, je: str) -> None:
    s.propagated.append((str(company_id), tx_id, je))

  async def detect(session: Any, company_id: Any, target: Any, opts: Any = None) -> Any:
    s.detect_calls.append((str(company_id), target, opts))
    if s.detect_error is not None:
      raise s.detect_error
    return s.detect_answers.pop(0) if s.detect_answers else None

  async def append(session: Any, event: Any) -> UUID:
    s.history.append(event)
    return uuid4()

  async def emit(evt: Any, *args: Any, **kwargs: Any) -> None:
    s.events.append(evt)

  monkeypatch.setattr(bulk_book, "bulk_book_transactions_rpc", rpc)
  monkeypatch.setattr(inbox_underlag, "propagate_underlag_for_booked_transaction", propagate)
  monkeypatch.setattr(booking_duplicate, "detect_booking_duplicate", detect)
  monkeypatch.setattr(booking_duplicate, "append_processing_history_with_session", append)
  monkeypatch.setattr(event_bus, "emit", emit)
  return s


async def books(session: AsyncSession, company: UUID, user: User) -> None:
  """An open 2026 period and the chart the bookings use."""
  await insert_period(session, company, user.id)
  for account in ("1930", "3001", "2611"):
    await insert_account(session, company, user.id, account)


async def tx(
  session: AsyncSession, company: UUID, user: User, amount: Any, *, currency: str | None = "SEK", description: str = "Swish", day: date = DAY
) -> UUID:
  async with replica(session):
    tx_id = await insert_transaction(session, company, user.id, amount=Decimal(str(amount)), tx_date=day, description=description, currency="SEK")
    if currency != "SEK":
      await session.execute(text("UPDATE transactions SET currency = :cur WHERE id = :id"), {"cur": currency, "id": tx_id})
  return tx_id


async def voucher(session: AsyncSession, company: UUID, user: User, amount: int = 300) -> UUID:
  """A posted voucher whose 19xx net is the selected rows' sum (the link path's precondition)."""
  period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": company})).scalar_one()
  je, _ = await insert_entry(session, company, user.id, period, [("1930", amount, 0), ("3001", 0, amount)], entry_date=DAY, voucher_number=12)
  return je


def post(client: httpx.AsyncClient, body: dict[str, Any]) -> Any:
  return client.post("/transactions/bulk-book", json=body)


async def entries(session: AsyncSession, company: UUID) -> int:
  return int((await session.execute(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": company})).scalar_one())


def manual(amount: int, currency: str = "SEK") -> list[dict[str, Any]]:
  return [
    {"account_number": "1930", "debit_amount": amount, "credit_amount": 0, "currency": currency},
    {"account_number": "3001", "debit_amount": 0, "credit_amount": amount, "currency": currency},
  ]


class TestBulkBook:
  async def test_returns_401_when_unauthenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", "/transactions/bulk-book", json={"tx_ids": [str(uuid4())], "existing_journal_entry_id": str(uuid4())})
    assert res.status_code == 401

  async def test_returns_400_when_neither_template_id_nor_existing_journal_entry_id_is_set(
    self, client: httpx.AsyncClient, company: UUID, seams: Seams
  ) -> None:
    assert (await post(client, {"tx_ids": [str(uuid4())]})).status_code == 400

  async def test_returns_400_when_both_template_id_and_existing_journal_entry_id_are_set(self, client: httpx.AsyncClient, company: UUID, seams: Seams) -> None:
    res = await post(
      client,
      {
        "tx_ids": [str(uuid4())],
        "template_id": str(uuid4()),
        "existing_journal_entry_id": str(uuid4()),
        "mode": "one_line_per_tx",
        "entry_description": "Test",
      },
    )
    assert res.status_code == 400

  async def test_link_path_passes_through_to_rpc_and_returns_the_success_envelope(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await books(session, company, user)
    t1, t2 = await tx(session, company, user, 100, description="Swish 1"), await tx(session, company, user, 200, description="Swish 2")
    je = await voucher(session, company, user)
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "existing_journal_entry_id": str(je)})
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert (data["mode"], data["journal_entry_id"], data["linked_tx_count"]) == ("link_existing", str(je), 2)
    # Every booked tx gets its matched inbox items completed against the samlingsverifikat.
    assert (str(company), str(t1), str(je)) in seams.propagated
    assert (str(company), str(t2), str(je)) in seams.propagated

  async def test_create_new_path_fetches_template_expands_per_mode_and_calls_rpc(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await books(session, company, user)
    t1, t2 = await tx(session, company, user, 100, description="Swish 1"), await tx(session, company, user, 200, description="Swish 2")
    template_id = uuid4()
    await session.execute(
      text("""
        INSERT INTO booking_template_library (id, name, description, category, entity_type, is_system, lines, is_active)
        VALUES (:id, 'Försäljning 25%', 'Försäljning', 'other', 'all', true, CAST(:lines AS jsonb), true)
      """),
      {
        "id": template_id,
        "lines": json.dumps(
          [
            {"account": "1930", "label": "Bank", "side": "debit", "type": "settlement"},
            {"account": "3001", "label": "Försäljning", "side": "credit", "type": "business", "ratio": 0.8},
            {"account": "2611", "label": "Utg moms 25%", "side": "credit", "type": "vat", "vat_rate": 0.25},
          ]
        ),
      },
    )

    def apply_template(lines: Any, total: Any) -> list[dict[str, str]]:
      seams.template_calls.append((lines, total))
      t = float(total)
      return [
        {"account_number": "1930", "debit_amount": str(t), "credit_amount": "", "line_description": "Bank"},
        {"account_number": "3001", "debit_amount": "", "credit_amount": str(t * 0.8), "line_description": "Försäljning"},
        {"account_number": "2611", "debit_amount": "", "credit_amount": str(t * 0.2), "line_description": "Utg moms 25%"},
      ]

    monkeypatch.setattr(bulk_book, "apply_template", apply_template)
    res = await post(
      client,
      {"tx_ids": [str(t1), str(t2)], "template_id": str(template_id), "mode": "one_line_per_tx", "entry_description": "Samlingsverifikation 2026-06-05"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["data"]["mode"] == "create_new"
    je = res.json()["data"]["journal_entry_id"]
    assert (await session.execute(text("SELECT status FROM journal_entries WHERE id = :id"), {"id": je})).scalar_one() == "posted"
    # Template expansion was invoked once per tx in one_line_per_tx mode.
    assert len(seams.template_calls) == 2

  async def test_maps_rpc_structured_failure_code_to_error_response_from_code(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await books(session, company, user)
    t1 = await tx(session, company, user, 100, description="Swish 1")
    t2 = await tx(session, company, user, 200, description="Swish 2", day=date(2026, 6, 6))
    je = await voucher(session, company, user)
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "existing_journal_entry_id": str(je)})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BULK_BOOK_DATE_MISMATCH"


class TestMixedCurrencyGuard:
  """BFL 4 kap 6 §: one redovisningsvaluta. All three request shapes refuse a SEK+EUR selection with the same code."""

  async def mixed(self, session: AsyncSession, company: UUID, user: User) -> tuple[UUID, UUID]:
    await books(session, company, user)
    return await tx(session, company, user, 100, description="Swish"), await tx(session, company, user, 100, currency="EUR", description="Stripe")

  async def test_refuses_a_mixed_currency_selection_on_the_template_branch(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t1, t2 = await self.mixed(session, company, user)
    res = await post(
      client, {"tx_ids": [str(t1), str(t2)], "template_id": str(uuid4()), "mode": "sum_per_account", "entry_description": "Samlingsverifikation"}
    )
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BULK_BOOK_MIXED_CURRENCY"

  async def test_refuses_a_mixed_currency_selection_on_the_manual_lines_branch(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t1, t2 = await self.mixed(session, company, user)
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "entry_description": "Samlingsverifikation", "manual_lines": manual(200)})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BULK_BOOK_MIXED_CURRENCY"
    # Refused before the RPC: the chart-of-accounts lookup never ran either.
    assert seams.rpc_calls == []

  async def test_refuses_a_mixed_currency_selection_on_the_existing_journal_entry_id_branch(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t1, t2 = await self.mixed(session, company, user)
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "existing_journal_entry_id": str(uuid4())})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BULK_BOOK_MIXED_CURRENCY"
    assert seams.rpc_calls == []

  async def test_refuses_a_homogeneous_non_sek_selection_with_bulk_book_foreign_currency(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await books(session, company, user)
    t1 = await tx(session, company, user, 100, currency="EUR", description="Stripe 1")
    t2 = await tx(session, company, user, 200, currency="EUR", description="Stripe 2")
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "entry_description": "Samlingsverifikation", "manual_lines": manual(300, "EUR")})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BULK_BOOK_FOREIGN_CURRENCY"
    assert res.json()["error"]["details"]["currency"] == "EUR"
    assert seams.rpc_calls == []

  async def test_books_a_single_currency_manual_lines_selection(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await books(session, company, user)
    t1, t2 = await tx(session, company, user, 100), await tx(session, company, user, 100)
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "entry_description": "Samlingsverifikation", "manual_lines": manual(200)})
    assert res.status_code == 200, res.text
    assert res.json()["data"]["mode"] == "create_new"

  async def test_treats_null_currency_as_sek_and_still_books(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await books(session, company, user)
    t1 = await tx(session, company, user, 100, currency=None, description="Legacy row")
    t2 = await tx(session, company, user, 100)
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "entry_description": "Samlingsverifikation", "manual_lines": manual(200)})
    assert res.status_code == 200, res.text

  async def test_books_ore_amounts_exactly_on_the_lines_and_the_links(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    # No TS case: the port's own check that öre amounts reach the numeric columns as their decimal digits.
    await books(session, company, user)
    t1, t2 = await tx(session, company, user, 217.04), await tx(session, company, user, 99.96)
    lines = [
      {"account_number": "1930", "debit_amount": 317, "credit_amount": 0, "currency": "SEK"},
      {"account_number": "3001", "debit_amount": 0, "credit_amount": 253.6, "currency": "SEK"},
      {"account_number": "2611", "debit_amount": 0, "credit_amount": 63.4, "currency": "SEK"},
    ]
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "entry_description": "Samlingsverifikation", "manual_lines": lines})
    assert res.status_code == 200, res.text
    je = res.json()["data"]["journal_entry_id"]
    allocated = (
      await session.execute(text("SELECT allocated_amount FROM transaction_voucher_links WHERE journal_entry_id = :je ORDER BY allocated_amount"), {"je": je})
    ).scalars()
    assert list(allocated) == [Decimal("99.96"), Decimal("217.04")]
    booked = (
      await session.execute(text("SELECT credit_amount FROM journal_entry_lines WHERE journal_entry_id = :je AND account_number = '3001'"), {"je": je})
    ).scalar_one()
    assert booked == Decimal("253.6")
    assert (await session.execute(text("SELECT status FROM journal_entries WHERE id = :je"), {"je": je})).scalar_one() == "posted"


CANDIDATE = {
  "transaction_id": None,
  "journal_entry_id": "55555555-5555-4555-8555-555555555555",
  "voucher_label": "A17",
  "entry_date": "2026-06-05",
  "description": "Swish inbetalning",
  "amount": 200,
  "account_number": "1930",
  "currency": None,
  "amount_in_currency": None,
  "amount_verified": True,
  "unverified_reason": None,
}


class TestDuplicateGuard:
  """Booking-time duplicate guard on the samlingsverifikation path (parity with /categorize and /book)."""

  async def selection(self, session: AsyncSession, company: UUID, user: User) -> tuple[UUID, UUID, UUID]:
    await books(session, company, user)
    t1, t2 = await tx(session, company, user, 100, description="Swish 1"), await tx(session, company, user, 200, description="Swish 2")
    return t1, t2, await voucher(session, company, user)

  async def test_returns_409_with_the_candidate_and_the_flagged_tx_before_the_rpc(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t1, t2, je = await self.selection(session, company, user)
    # TX1 clean, TX2 flagged (checked in tx_ids order).
    seams.detect_answers = [None, CANDIDATE]
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "existing_journal_entry_id": str(je)})
    assert res.status_code == 409
    error = res.json()["error"]
    assert error["code"] == "TRANSACTION_BOOK_POSSIBLE_DUPLICATE"
    assert error["details"]["transaction_id"] == str(t2)
    assert error["details"]["candidate"]["journal_entry_id"] == CANDIDATE["journal_entry_id"]
    assert seams.rpc_calls == []

  async def test_passes_intra_batch_exclusions_so_siblings_and_the_link_target_never_flag_each_other(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t1, t2, je = await self.selection(session, company, user)
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "existing_journal_entry_id": str(je)})
    assert res.status_code == 200, res.text
    assert len(seams.detect_calls) == 2
    company_id, target, opts = seams.detect_calls[0]
    assert company_id == str(company)
    assert (target["id"], target["date"], target["amount"]) == (str(t1), "2026-06-05", 100)
    assert opts == {"excludeTransactionIds": [str(t1), str(t2)], "excludeJournalEntryIds": [str(je)]}

  async def test_force_true_books_through_and_records_each_dismissed_candidate_in_behandlingshistorik(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t1, t2, je = await self.selection(session, company, user)
    # Re-detection under force: TX1 clean, TX2 had the candidate.
    seams.detect_answers = [None, CANDIDATE]
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "existing_journal_entry_id": str(je), "force": True})
    assert res.status_code == 200, res.text
    [recorded] = seams.history
    assert (recorded.aggregate_id, recorded.event_type) == (str(t2), "BankTransactionDuplicateDismissed")
    assert recorded.payload["dismissed_journal_entry_id"] == CANDIDATE["journal_entry_id"]
    assert recorded.payload["via"] == "bulk_book_force"

  async def test_fails_open_when_detection_itself_throws(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t1, t2, je = await self.selection(session, company, user)
    seams.detect_error = RuntimeError("detector down")
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "existing_journal_entry_id": str(je)})
    assert res.status_code == 200, res.text


class TestDimensionPolicy:
  """The shared bulk-book service runs the whole dimension policy, registry validation included, before the RPC."""

  async def registry(self, session: AsyncSession, company: UUID, user: User, *, active: bool) -> UUID:
    await books(session, company, user)
    await set_settings(session, company, dimensions_enabled=True)
    dim = (
      await session.execute(
        text(
          """
            INSERT INTO dimensions (company_id, sie_dim_no, name, resets_annually, is_system, sort_order)
            VALUES (:c, 6, 'Projekt', false, true, 20) RETURNING id
          """
        ),
        {"c": company},
      )
    ).scalar_one()
    await session.execute(
      text("INSERT INTO dimension_values (company_id, dimension_id, code, name, is_active) VALUES (:c, :d, 'P001', 'Projekt 1', :active)"),
      {"c": company, "d": dim, "active": active},
    )
    return await tx(session, company, user, 100)

  def body(self, t: UUID) -> dict[str, Any]:
    lines = manual(100)
    lines[1]["dimensions"] = {"6": "P001"}
    return {"tx_ids": [str(t)], "entry_description": "Samlingsverifikation", "manual_lines": lines}

  async def test_refuses_an_archived_dimension_value_with_400_before_the_rpc(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t = await self.registry(session, company, user, active=False)
    res = await post(client, self.body(t))
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "DIMENSION_VALIDATION_FAILED"
    assert seams.rpc_calls == []

  async def test_books_when_the_tagged_value_is_registered_and_active(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    t = await self.registry(session, company, user, active=True)
    res = await post(client, self.body(t))
    assert res.status_code == 200, res.text
    [call] = seams.rpc_calls
    new_entry = call[3]
    assert any(line["account_number"] == "3001" and line.get("dimensions") == {"6": "P001"} for line in new_entry["lines"])
    booked = (
      await session.execute(
        text("SELECT dimensions FROM journal_entry_lines WHERE journal_entry_id = :je AND account_number = '3001'"),
        {"je": res.json()["data"]["journal_entry_id"]},
      )
    ).scalar_one()
    assert booked == {"6": "P001"}
    assert await entries(session, company) == 1
