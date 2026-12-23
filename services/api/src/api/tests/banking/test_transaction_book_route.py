"""Port of src/app/api/transactions/[id]/book/__tests__/route.test.ts (43): POST /transactions/{id}/book.

The TS mocked createJournalEntry, resolveSettlementAccount, reverseOrphanedJournalEntry, detectBookingDuplicate and
appendProcessingHistory, and queued the Supabase reads. The same seams are faked here (`fakes`); everything else
(the transaction row, the already-booked guard, the cash-account topology, the series override, the CAS link UPDATE
and the underlag propagation) runs against the database. Where a case needs the "new" verifikat to exist (the
underlag link checks its company), the faked engine answers a real posted entry.
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.agent.suggestion_log import record as suggestion_log
from api.bookkeeping import engine
from api.bookkeeping.actor_context import get_actor
from api.bookkeeping.cash_account_busy import CASH_ACCOUNT_BUSY_RETRY
from api.bookkeeping.service import BookkeepingDatabaseError
from api.bookkeeping.voucher_block_warnings import VoucherBlockWarning
from api.common.composition import voucher_block_warnings
from api.common.error_messages import get_error_message
from api.events.bus import event_bus
from api.models.user import User
from api.reconciliation import voucher_bank_link
from api.reports import vat_revenue_accounts
from api.tests.banking.conftest import (
  busy_link,
  fetch_row,
  insert_bank_connection,
  insert_cash_account,
  insert_document,
  insert_inbox_item,
  insert_transaction,
  refuse,
  replica,
  set_role,
)
from api.tests.fixtures.accounted_rows import make_journal_entry
from api.tests.ledger.conftest import anonymous, insert_entry, insert_period
from api.transactions import booking_duplicate, skattekonto_tax_double
from api.transactions import endpoints as tx_endpoints
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

VALID_UUID = "550e8400-e29b-41d4-a716-446655440000"
SIBLING_UUID = "660e8400-e29b-41d4-a716-446655440111"
OTHER_UUID = "770e8400-e29b-41d4-a716-446655440222"
VOUCHER_JE_UUID = "880e8400-e29b-41d4-a716-446655440333"
IBAN = "SE4550000000058398257466"

VALID_BODY: dict[str, Any] = {
  "fiscal_period_id": VALID_UUID,
  "entry_date": "2025-01-15",
  "description": "Test booking",
  "lines": [
    {"account_number": "6200", "debit_amount": 500, "credit_amount": 0},
    {"account_number": "1930", "debit_amount": 0, "credit_amount": 500},
  ],
}


@dataclass
class Fakes:
  settlement: str = "1930"
  created: list[dict[str, Any]] = field(default_factory=list)
  rest: list[tuple[Any, ...]] = field(default_factory=list)
  entry: Any = None
  reversed: list[tuple[Any, ...]] = field(default_factory=list)
  duplicate: Any = None
  detected: list[tuple[Any, ...]] = field(default_factory=list)
  # snapshotSuggestions' rule version, recordDecisions' decisions, linkOtherAccountRows' calls.
  rule_version: str | None = None
  decisions: list[dict[str, Any]] = field(default_factory=list)
  linked_other: list[tuple[Any, ...]] = field(default_factory=list)
  # The blocks' booking-time warning (the moms of a filed period), and what it was asked.
  block_warning: Any = None
  block_asked: list[dict[str, Any]] = field(default_factory=list)
  history: list[Any] = field(default_factory=list)
  emitted: list[Any] = field(default_factory=list)
  on_create: Any = None


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
  f = Fakes()

  async def settlement(*_args: Any, **_kw: Any) -> str:
    return f.settlement

  async def create(_session: Any, company_id: Any, user_id: Any, input_: dict[str, Any], *rest: Any) -> Any:
    f.created.append(input_)
    f.rest.append(rest)
    if isinstance(f.entry, BaseException):
      raise f.entry
    if f.on_create:
      await f.on_create()
    return f.entry or make_journal_entry(id="je-new")

  async def reverse(*args: Any) -> None:
    f.reversed.append(args[1:])

  async def detect(_session: Any, company_id: Any, target: Any, *rest: Any) -> Any:
    f.detected.append((company_id, target, *rest))
    return f.duplicate

  async def history(_session: Any, event: Any) -> UUID:
    f.history.append(event)
    return uuid4()

  async def emit(evt: Any, **_kw: Any) -> None:
    f.emitted.append(evt)

  async def snapshot(_session: Any, company_id: Any, _ids: Any) -> dict[str, Any]:
    return {"companyId": company_id, "byTransaction": {}} | ({"ruleVersion": f.rule_version} if f.rule_version else {})

  async def record(_session: Any, _snapshot: Any, decisions: Any, _user_id: Any) -> None:
    f.decisions.extend(decisions)

  async def link_other(*args: Any) -> dict[str, int]:
    f.linked_other.append(args[1:5])
    return {"linked": 0, "suggested": 0}

  async def block_warn(_session: Any, _company: Any, entry: Any) -> Any:
    f.block_asked.append(entry)
    return f.block_warning

  # The company's chart classifies no account itself (reports' stub).
  async def chart(_session: Any, _company_id: Any) -> dict[str, Any]:
    return {"mappingByAccount": {}, "explicitAccounts": set()}

  monkeypatch.setattr(vat_revenue_accounts, "fetch_dynamic_vat_accounts", chart)
  monkeypatch.setattr(tx_endpoints, "resolve_settlement_account", settlement)
  monkeypatch.setattr(engine, "create_journal_entry", create)
  monkeypatch.setattr(tx_endpoints, "reverse_orphaned_journal_entry", reverse)
  monkeypatch.setattr(skattekonto_tax_double, "detect_booking_duplicate", detect)
  monkeypatch.setattr(suggestion_log, "snapshot_suggestions", snapshot)
  monkeypatch.setattr(suggestion_log, "record_decisions", record)
  monkeypatch.setattr(voucher_bank_link, "link_other_account_rows", link_other)
  monkeypatch.setattr(voucher_block_warnings, "VOUCHER_BLOCK_WARNINGS", (VoucherBlockWarning(id="vat-period-already-filed", module="vat", warn=block_warn),))
  monkeypatch.setattr(booking_duplicate, "append_processing_history_with_session", history)
  monkeypatch.setattr(event_bus, "emit", emit)
  return f


def book(client: httpx.AsyncClient, tx_id: Any, body: Any = None) -> Any:
  return client.post(f"/transactions/{tx_id}/book", json=VALID_BODY if body is None else body)


async def tx(session: AsyncSession, company: UUID, user: User, *, amount: Any = -500, **columns: Any) -> UUID:
  async with replica(session):
    return await insert_transaction(session, company, user.id, amount=amount, tx_date=date(2024, 6, 15), **columns)


async def posted(session: AsyncSession, company: UUID, user: User) -> UUID:
  """A posted verifikat in 2024 (the period is created on first use)."""
  period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c AND period_start = '2024-01-01'"), {"c": company})).scalar()
  period = period or await insert_period(session, company, user.id, start=date(2024, 1, 1), end=date(2024, 12, 31))
  entry, _ = await insert_entry(session, company, user.id, period, [("6200", 500, 0), ("1930", 0, 500)], entry_date=date(2024, 6, 15))
  return entry


async def tx_row(session: AsyncSession, tx_id: UUID) -> dict[str, Any]:
  return await fetch_row(session, "transactions", tx_id)


class TestAuthAndValidation:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI, fakes: Fakes) -> None:
    res = await anonymous(app, "POST", "/transactions/tx-1/book", json=VALID_BODY)
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_returns_403_when_the_caller_is_a_viewer(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    await set_role(session, company, user.id, "viewer")
    assert (await book(client, "tx-1")).status_code == 403
    assert fakes.created == []

  async def test_returns_400_when_missing_required_fields(self, client: httpx.AsyncClient, company: UUID, fakes: Fakes) -> None:
    res = await book(client, "tx-1", {"fiscal_period_id": VALID_UUID})
    assert res.status_code == 400
    assert res.json()["error"].startswith("Valideringsfel: ")
    assert "Datum: Obligatoriskt fält saknas" in res.json()["error"]

  async def test_returns_404_when_transaction_not_found(self, client: httpx.AsyncClient, company: UUID, fakes: Fakes) -> None:
    res = await book(client, uuid4())
    assert res.status_code == 404
    assert res.json()["error"] == "Transaction not found"

  async def test_rejects_a_malformed_voucher_series_with_400(self, client: httpx.AsyncClient, company: UUID, fakes: Fakes) -> None:
    assert (await book(client, "tx-1", {**VALID_BODY, "voucher_series": "ab"})).status_code == 400
    assert fakes.created == []

  async def test_returns_400_when_force_is_sent_without_an_expected_id(self, client: httpx.AsyncClient, company: UUID, fakes: Fakes) -> None:
    assert (await book(client, "tx-1", {**VALID_BODY, "force": True})).status_code == 400


class TestAlreadyBooked:
  async def test_returns_409_when_transaction_already_has_a_journal_entry(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    existing = await posted(session, company, user)
    t = await tx(session, company, user, journal_entry_id=existing)
    res = await book(client, t)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TRANSACTION_ALREADY_CATEGORIZED"
    assert res.json()["error"]["details"] == {"journal_entry_id": str(existing), "via": "pointer"}
    assert fakes.created == []

  async def test_returns_409_and_books_nothing_for_a_row_anchored_only_by_a_bank_line_link(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    samling = await posted(session, company, user)
    t = await tx(session, company, user)
    await session.execute(
      text(
        """INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
           VALUES (:u, :c, :t, :je, -500, 'bank_line')"""
      ),
      {"u": user.id, "c": company, "t": t, "je": samling},
    )
    before = await tx_row(session, t)
    res = await book(client, t)
    assert res.status_code == 409
    assert res.json()["error"]["details"] == {"journal_entry_id": str(samling), "via": "link"}
    assert fakes.created == []
    assert await tx_row(session, t) == before

  async def test_books_a_row_whose_pointer_names_a_reversed_verifikat_locking_on_that_pointer(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    stale = await posted(session, company, user)
    async with replica(session):
      await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": stale})
    t = await tx(session, company, user, journal_entry_id=stale)
    new = await posted(session, company, user)
    fakes.entry = make_journal_entry(id=str(new))
    res = await book(client, t)
    assert res.status_code == 200
    assert res.json()["journal_entry_id"] == str(new)
    assert (await tx_row(session, t))["journal_entry_id"] == new

  async def test_returns_409_and_books_nothing_for_a_row_no_anchor_names_that_a_posted_verifikat_was_booked_from(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    period = await insert_period(session, company, user.id, start=date(2024, 1, 1), end=date(2024, 12, 31))
    first, _ = await insert_entry(session, company, user.id, period, [("6200", 500, 0), ("1930", 0, 500)], entry_date=date(2024, 6, 15), voucher_number=31)
    async with replica(session):
      await session.execute(text("UPDATE journal_entries SET source_type = 'bank_transaction', source_id = :t WHERE id = :id"), {"t": t, "id": first})
    before = await tx_row(session, t)
    res = await book(client, t)
    assert res.status_code == 409
    err = res.json()["error"]
    assert err["code"] == "TRANSACTION_ALREADY_CATEGORIZED"
    assert err["details"] == {"journal_entry_id": str(first), "via": "named", "voucher": "A31"}
    assert fakes.created == []
    assert await tx_row(session, t) == before
    # The page names the verifikat and both ways on: link the two, or reverse it.
    shown = get_error_message(res.json())
    assert "verifikat A31" in shown and "Matcha manuellt" in shown and "återför verifikatet" in shown


FILED = {
  "code": "VAT_PERIOD_ALREADY_FILED",
  "message_sv": "Verifikationen ändrar momsen i en period som redan är deklarerad: 2025-01 (inlämnad 2025-03-12).",
  "message_en": "The voucher changes the VAT of a period already declared: 2025-01 (filed 2025-03-12).",
  "details": {"entry_date": "2025-01-15", "filed_periods": []},
}


def line(account: str, debit: float, credit: float) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit}


class TestGuardsBeforeTheDraft:
  @pytest.mark.needs_stub("api.bookkeeping.voucher_plausibility.check_voucher_plausibility")
  async def test_asks_for_confirmation_before_booking_reverse_charge_vat_as_a_lone_2614_debit(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=-195.3)
    res = await book(client, t, {**VALID_BODY, "lines": [line("6540", 156.24, 0), line("2614", 39.06, 0), line("1930", 0, 195.3)]})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "VOUCHER_NEEDS_CONFIRMATION"
    assert [w["code"] for w in res.json()["error"]["details"]["warnings"]] == ["REVERSE_CHARGE_ONE_SIDED"]
    assert fakes.created == []

  async def test_asks_for_confirmation_before_booking_a_row_that_changes_the_moms_of_a_filed_period(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=-625)
    fakes.block_warning = FILED
    lines = [line("6200", 500, 0), line("2641", 125, 0), line("1930", 0, 625)]
    res = await book(client, t, {**VALID_BODY, "lines": lines})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "VOUCHER_NEEDS_CONFIRMATION"
    assert [w["code"] for w in res.json()["error"]["details"]["warnings"]] == ["VAT_PERIOD_ALREADY_FILED"]
    assert fakes.block_asked == [{"entry_date": "2025-01-15", "lines": lines, "replaces": None}]
    assert fakes.created == []

  async def test_books_past_a_warning_once_it_is_acknowledged_and_records_it_on_the_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=-625)
    new = await posted(session, company, user)
    fakes.entry = make_journal_entry(id=str(new))
    fakes.block_warning = FILED
    lines = [line("6200", 500, 0), line("2641", 125, 0), line("1930", 0, 625)]
    res = await book(client, t, {**VALID_BODY, "lines": lines, "acknowledged_warnings": ["VAT_PERIOD_ALREADY_FILED"]})
    assert res.status_code == 200, res.text
    [(aggregate, payload)] = (
      await session.execute(
        text("SELECT aggregate_id, payload FROM processing_history WHERE company_id = :c AND event_type = 'VoucherWarningsAcknowledged'"), {"c": company}
      )
    ).all()
    assert (str(aggregate), payload["door"], payload["codes"]) == (str(new), "bank_row_booking", ["VAT_PERIOD_ALREADY_FILED"])

  async def test_refuses_a_rate_less_foreign_row_booked_with_its_foreign_amount_as_kronor(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=-500, currency="EUR")
    res = await book(client, t)
    assert res.status_code == 400
    err = res.json()["error"]
    assert err["code"] == "TX_MISSING_SEK_VALUE"
    assert "som om det vore kronor" in err["message"]
    assert err["details"] == {"currency": "EUR", "settlement_account": "1930"}
    assert fakes.created == []

  async def test_books_a_rate_less_foreign_row_when_the_kronor_were_typed_from_the_bank_statement(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=-50, currency="EUR")
    fakes.entry = make_journal_entry(id=str(await posted(session, company, user)))
    res = await book(client, t)
    assert res.status_code == 200, res.text
    assert len(fakes.created) == 1

  async def test_returns_400_import_vat_without_base_for_importmoms_with_no_ruta_50_line(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=-1000)
    res = await book(client, t, {**VALID_BODY, "lines": [line("4548", 1000, 0), line("2645", 250, 0), line("2615", 0, 250), line("1930", 0, 1000)]})
    assert res.status_code == 400
    err = res.json()["error"]
    assert (err["code"], err["details"]["import_vat_accounts"]) == ("IMPORT_VAT_WITHOUT_BASE", ["2615"])
    assert "4545, 4546 eller 4547" in err["message"]
    assert fakes.created == []

  async def test_books_importmoms_carried_by_its_base_on_4545(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=-1000)
    fakes.entry = make_journal_entry(id=str(await posted(session, company, user)))
    lines = [line("4545", 1000, 0), line("2645", 250, 0), line("2615", 0, 250), line("1930", 0, 1000)]
    assert (await book(client, t, {**VALID_BODY, "lines": lines})).status_code == 200
    assert fakes.created[0]["lines"] == lines

  async def test_books_inside_the_signed_in_users_commit_actor_scope_passing_no_method(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    fakes.entry = make_journal_entry(id=str(await posted(session, company, user)))
    seen: list[Any] = []

    async def look() -> None:
      seen.append(get_actor())

    fakes.on_create = look
    assert (await book(client, t)).status_code == 200
    [actor] = seen
    assert (actor.type, actor.without_review) == ("user", False)
    # The engine derives the method; the last argument is the rules version the snapshot was taken under.
    assert fakes.rest == [(None, None)]

  async def test_records_the_guards_it_ran_and_stamps_the_rules_version_on_the_voucher(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    fakes.entry = make_journal_entry(id=str(await posted(session, company, user)))
    fakes.rule_version = "bank-proposals.1+a38016f12abc"
    assert (await book(client, t)).status_code == 200
    assert fakes.rest == [(None, "bank-proposals.1+a38016f12abc")]
    [decision] = fakes.decisions
    assert decision["checks"] == [
      {"id": check, "result": "pass", "detail": None} for check in ("already_booked", "duplicate", "counter_legs", "bank_line_direction")
    ]


class TestBusyLock:
  """The link refused while another booking of the company is being numbered (CASH_ACCOUNT_OPERATION_BUSY)."""

  @pytest.fixture(autouse=True)
  def no_waits(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(CASH_ACCOUNT_BUSY_RETRY, "delays_ms", (0, 0, 0, 0))

  async def test_tries_the_link_again_while_the_lock_is_busy_and_keeps_the_verifikat_once_it_lands(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    new = await posted(session, company, user)
    fakes.entry = make_journal_entry(id=str(new))
    async with busy_link(session, times=2) as attempts:
      res = await book(client, t)
      assert await attempts() == 3
    assert res.status_code == 200, res.text
    assert (await tx_row(session, t))["journal_entry_id"] == new
    assert fakes.reversed == []

  async def test_gives_the_verifikat_up_only_when_the_lock_stays_busy_answering_the_retryable_409(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    fakes.entry = make_journal_entry(id=str(await posted(session, company, user)))
    async with busy_link(session, times=99) as attempts:
      res = await book(client, t)
      assert await attempts() == 5
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "CASH_ACCOUNT_OPERATION_BUSY"
    assert len(fakes.reversed) == 1


class TestEngineAndDirection:
  async def test_returns_400_when_journal_entry_creation_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    fakes.entry = RuntimeError("Entry is not balanced")
    res = await book(client, t)
    assert res.status_code == 400
    assert res.json()["error"] == "Kunde inte hantera transaktionen. Försök igen."

  async def test_refuses_a_withdrawal_that_debits_the_bank_ledger_naming_the_account_and_side(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=-25000)
    lines = [{"account_number": "1930", "debit_amount": 25000, "credit_amount": 0}, {"account_number": "1933", "debit_amount": 0, "credit_amount": 25000}]
    res = await book(client, t, {**VALID_BODY, "lines": lines})
    assert res.status_code == 400
    err = res.json()["error"]
    assert err["code"] == "TRANSACTION_BOOK_BANK_LINE_DIRECTION"
    assert "uttag på 25 000" in err["message"] or "uttag på 25 000" in err["message"]
    assert "konto 1930 ska stå i kredit" in err["message"]
    assert err["details"] == {"settlement_account": "1930", "required_side": "credit"}
    assert fakes.created == []

  async def test_refuses_a_deposit_that_credits_the_bank_ledger(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=500)
    res = await book(client, t)
    assert res.status_code == 400
    assert "konto 1930 ska stå i debet" in res.json()["error"]["message"]
    assert res.json()["error"]["details"] == {"settlement_account": "1930", "required_side": "debit"}
    assert fakes.created == []

  async def test_answers_a_named_database_refusal_at_commit_with_its_own_code_and_message(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    fakes.entry = BookkeepingDatabaseError("commit_entry", "BANK_BOOKING_SOURCE_CHANGED", "PT409")
    res = await book(client, t)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "BANK_BOOKING_SOURCE_CHANGED"
    assert get_error_message(res.json()) == "Transaktionen har ändrats sedan du öppnade den. Ladda om sidan och bokför igen."


class TestHappyPathAndSeries:
  async def test_creates_journal_entry_and_links_to_transaction(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    new = await posted(session, company, user)
    fakes.entry = make_journal_entry(id=str(new))
    res = await book(client, t)
    assert res.status_code == 200
    body = res.json()
    assert (body["success"], body["journal_entry_id"], body["data"]["id"]) == (True, str(new), str(new))
    assert fakes.created == [
      {
        "fiscal_period_id": VALID_UUID,
        "entry_date": "2025-01-15",
        "description": "Test booking",
        "source_type": "bank_transaction",
        "source_id": str(t),
        "bank_booking_context": [
          {"transaction_id": str(t), "cash_account_id": None, "settlement_account": "1930", "date": "2024-06-15", "amount": -500.0, "currency": "SEK"}
        ],
        "lines": VALID_BODY["lines"],
      }
    ]
    # The verifikat's lines on other bank-fed accounts meet their open rows; the row's own account holds its line already.
    voucher = {"journal_entry_id": str(new), "entry_date": fakes.entry["entry_date"], "lines": VALID_BODY["lines"]}
    assert fakes.linked_other == [(company, user.id, voucher, ["1930"])]
    assert [e.type for e in fakes.emitted] == ["transaction.categorized"]
    row = await tx_row(session, t)
    assert (row["journal_entry_id"], row["is_business"], row["category"]) == (new, True, "uncategorized")

  async def test_books_into_the_bank_accounts_own_verifikationsserie(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    card = await insert_cash_account(session, company, ledger_account="1930", voucher_series="M")
    t = await tx(session, company, user, cash_account_id=card)
    new = await posted(session, company, user)
    fakes.entry = make_journal_entry(id=str(new), voucher_series="M")
    assert (await book(client, t)).status_code == 200
    assert fakes.created[0]["source_type"] == "bank_transaction"
    assert fakes.created[0]["voucher_series"] == "M"

  async def test_lets_an_explicit_voucher_series_from_the_dialog_win(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    card = await insert_cash_account(session, company, ledger_account="1930", voucher_series="M")
    t = await tx(session, company, user, cash_account_id=card)
    new = await posted(session, company, user)
    fakes.entry = make_journal_entry(id=str(new), voucher_series="V")
    assert (await book(client, t, {**VALID_BODY, "voucher_series": "V"})).status_code == 200
    assert fakes.created[0]["voucher_series"] == "V"

  async def test_atomically_unignores_an_ignored_transaction_when_booking_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, is_ignored=True)
    new = await posted(session, company, user)
    fakes.entry = make_journal_entry(id=str(new))
    assert (await book(client, t)).status_code == 200
    row = await tx_row(session, t)
    assert (row["journal_entry_id"], row["is_business"], row["is_ignored"]) == (new, True, False)


class TestCounterLines:
  async def test_returns_400_when_a_line_books_the_settlement_row_against_its_active_twin(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    live = await insert_bank_connection(session, company, user.id, status="active")
    own = await insert_cash_account(session, company, ledger_account="1930", iban=IBAN, bank_connection_id=live, source="enable_banking")
    await insert_cash_account(session, company, ledger_account="1931", iban=IBAN, bank_connection_id=live, source="enable_banking", external_uid="b")
    t = await tx(session, company, user, amount=500, cash_account_id=own)
    lines = [{"account_number": "1930", "debit_amount": 500, "credit_amount": 0}, {"account_number": "1931", "debit_amount": 0, "credit_amount": 500}]
    res = await book(client, t, {**VALID_BODY, "lines": lines})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_ORPHANED_COUNTER_ACCOUNT"
    assert res.json()["error"]["details"]["accountNumber"] == "1931"
    assert fakes.created == []

  async def test_re_points_a_stranded_row_onto_the_live_sibling_when_its_single_bank_line_is_that_ledger(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    live = await insert_bank_connection(session, company, user.id, status="active")
    orphan = await insert_cash_account(session, company, ledger_account="1931", iban=IBAN)
    live_row = await insert_cash_account(
      session, company, ledger_account="1940", iban=IBAN, bank_connection_id=live, source="enable_banking", voucher_series="M"
    )
    t = await tx(session, company, user, amount=500, cash_account_id=orphan)
    new = await posted(session, company, user)
    fakes.entry = make_journal_entry(id=str(new))
    fakes.settlement = "1940"
    lines = [{"account_number": "1940", "debit_amount": 500, "credit_amount": 0}, {"account_number": "8311", "debit_amount": 0, "credit_amount": 500}]
    # The faked engine's verifikat books 1930: the bank-anchor trigger would refuse the link the real one passes.
    async with replica(session):
      res = await book(client, t, {**VALID_BODY, "lines": lines})
    assert fakes.created[0]["bank_booking_context"] == [
      {
        "transaction_id": str(t),
        "cash_account_id": str(orphan),
        "target_cash_account_id": str(live_row),
        "settlement_account": "1940",
        "date": "2024-06-15",
        "amount": 500.0,
        "currency": "SEK",
      }
    ]
    assert res.status_code == 200
    assert len(fakes.created) == 1
    row = await tx_row(session, t)
    assert (row["journal_entry_id"], row["cash_account_id"]) == (new, live_row)
    # The series follows the account the row ends up on, not the stale one.
    assert fakes.created[0]["voucher_series"] == "M"

  async def test_returns_400_when_the_single_bank_line_sits_on_a_dead_twin_of_the_live_own_row(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    live = await insert_bank_connection(session, company, user.id, status="active")
    old = await insert_bank_connection(session, company, user.id, status="revoked")
    own = await insert_cash_account(session, company, ledger_account="1940", iban=IBAN, bank_connection_id=live, source="enable_banking")
    await insert_cash_account(session, company, ledger_account="1931", iban=IBAN, bank_connection_id=old, source="enable_banking")
    t = await tx(session, company, user, amount=500, cash_account_id=own)
    lines = [{"account_number": "1931", "debit_amount": 500, "credit_amount": 0}, {"account_number": "3011", "debit_amount": 0, "credit_amount": 500}]
    res = await book(client, t, {**VALID_BODY, "lines": lines})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_ORPHANED_COUNTER_ACCOUNT"
    assert res.json()["error"]["details"]["accountNumber"] == "1931"
    assert fakes.created == []


class TestLinkFailures:
  async def test_returns_500_when_transaction_update_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    je_new = str(await posted(session, company, user))
    fakes.entry = make_journal_entry(id=je_new)
    async with refuse(session, "transactions", "UPDATE", "Update failed", "XX000"):
      res = await book(client, t)
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INTERNAL_ERROR"
    assert res.json()["error"]["message"] == "Ett oväntat fel uppstod. Försök igen om en stund, och kontakta support om det fortsätter."
    assert [r[1:3] for r in fakes.reversed] == [(user.id, je_new)]

  async def test_stornos_the_posted_orphan_when_another_booking_wins_the_link_race(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    winner = await posted(session, company, user)

    async def concurrent_booking() -> None:
      async with replica(session):
        await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :id"), {"je": winner, "id": t})

    fakes.on_create = concurrent_booking
    je_new = str(uuid4())
    fakes.entry = make_journal_entry(id=je_new)
    res = await book(client, t)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_RACE"
    assert [r[1:3] for r in fakes.reversed] == [(user.id, je_new)]
    assert (await tx_row(session, t))["journal_entry_id"] == winner

  async def test_maps_the_ignored_row_constraint_to_a_typed_conflict_and_stornos_the_orphan(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, is_ignored=True)
    fakes.entry = make_journal_entry(id=str(await posted(session, company, user)))
    message = 'new row for relation "transactions" violates check constraint "transactions_is_ignored_no_journal_entry"'
    async with refuse(session, "transactions", "UPDATE", message.replace("'", "''"), "23514"):
      res = await book(client, t)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_IGNORED_CONFLICT"
    assert "check constraint" not in res.json()["error"]["message"]
    assert len(fakes.reversed) == 1


class TestUnderlag:
  async def test_anchors_the_pinned_document_to_the_new_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    doc = await insert_document(session, company, user.id)
    t = await tx(session, company, user, document_id=doc)
    new = await posted(session, company, user)
    fakes.entry = make_journal_entry(id=str(new))
    assert (await book(client, t)).status_code == 200
    stored = await fetch_row(session, "document_attachments", doc)
    assert (stored["journal_entry_id"], stored["journal_entry_line_id"]) == (new, None)
    # The pinned document follows the bank row onto its verifikat.
    assert (stored["link_basis"], stored["link_evidence"]) == ("system_derived", {"rule_id": "bank_row_document_pin"})

  async def test_stamps_a_matched_inbox_item_consumed_by_the_booking(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    item = await insert_inbox_item(session, company, user.id, matched_transaction_id=t)
    new = await posted(session, company, user)
    fakes.entry = make_journal_entry(id=str(new))
    assert (await book(client, t)).status_code == 200
    assert (await fetch_row(session, "invoice_inbox_items", item))["created_journal_entry_id"] == new

  async def test_still_returns_success_when_underlag_propagation_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    doc = await insert_document(session, company, user.id)
    t = await tx(session, company, user, document_id=doc)
    # The faked engine's entry is not in journal_entries: linkToJournalEntry's entry lookup fails.
    fakes.entry = make_journal_entry(id=str(uuid4()))
    before = await fetch_row(session, "document_attachments", doc)
    async with replica(session):  # the link UPDATE names an entry the FK would refuse
      res = await book(client, t)
    assert res.status_code == 200
    assert res.json()["success"] is True
    assert await fetch_row(session, "document_attachments", doc) == before


class TestDuplicateGuard:
  async def test_returns_409_duplicate_warning_when_a_booked_sibling_shares_date_and_amount(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    fakes.duplicate = {
      "transaction_id": SIBLING_UUID,
      "journal_entry_id": "je-existing",
      "voucher_label": "A142",
      "entry_date": "2025-01-15",
      "description": "redan bokförd",
      "amount": -500,
    }
    res = await book(client, t)
    assert res.status_code == 409
    err = res.json()["error"]
    assert err["code"] == "TRANSACTION_BOOK_POSSIBLE_DUPLICATE"
    assert (err["details"]["candidate"]["transaction_id"], err["details"]["candidate"]["voucher_label"]) == (SIBLING_UUID, "A142")
    assert fakes.created == []
    assert fakes.history == []

  async def test_books_when_force_and_the_expected_sibling_still_matches(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    new = await posted(session, company, user)
    fakes.entry = make_journal_entry(id=str(new))
    fakes.duplicate = _candidate(SIBLING_UUID, "je-existing", -500)
    res = await book(client, t, {**VALID_BODY, "force": True, "expected_duplicate_transaction_id": SIBLING_UUID})
    assert res.status_code == 200
    assert (res.json()["success"], res.json()["journal_entry_id"]) == (True, str(new))
    assert len(fakes.created) == 1
    [recorded] = fakes.history
    assert (recorded.event_type, recorded.aggregate_type, recorded.aggregate_id, dict(recorded.actor)) == (
      "BankTransactionDuplicateDismissed",
      "BankTransaction",
      str(t),
      {"type": "user", "id": str(user.id)},
    )
    assert (recorded.payload["transaction_id"], recorded.payload["dismissed_transaction_id"]) == (str(t), SIBLING_UUID)

  async def test_returns_409_when_a_ledger_only_voucher_already_books_this_movement(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=98565)
    fakes.duplicate = _candidate(None, VOUCHER_JE_UUID, 98565)
    res = await book(client, t)
    assert res.status_code == 409
    candidate = res.json()["error"]["details"]["candidate"]
    assert (res.json()["error"]["code"], candidate["transaction_id"], candidate["journal_entry_id"]) == (
      "TRANSACTION_BOOK_POSSIBLE_DUPLICATE",
      None,
      VOUCHER_JE_UUID,
    )
    assert fakes.created == []

  async def test_books_a_voucher_keyed_duplicate_when_force_binds_the_expected_journal_entry_id(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=-98565)
    new = await posted(session, company, user)
    fakes.entry = make_journal_entry(id=str(new))
    fakes.duplicate = _candidate(None, VOUCHER_JE_UUID, -98565)
    res = await book(client, t, {**VALID_BODY, "force": True, "expected_duplicate_journal_entry_id": VOUCHER_JE_UUID})
    assert res.status_code == 200
    assert len(fakes.created) == 1
    [recorded] = fakes.history
    assert (recorded.event_type, recorded.payload["dismissed_transaction_id"], recorded.payload["dismissed_journal_entry_id"]) == (
      "BankTransactionDuplicateDismissed",
      None,
      VOUCHER_JE_UUID,
    )

  async def test_rejects_force_when_the_expected_sibling_no_longer_matches(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    fakes.duplicate = _candidate(SIBLING_UUID, "je-existing", -500)
    res = await book(client, t, {**VALID_BODY, "force": True, "expected_duplicate_transaction_id": OTHER_UUID})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TRANSACTION_BOOK_FORCE_CANDIDATE_MISMATCH"
    assert fakes.created == []

  async def test_hands_the_rows_provider_identity_to_the_duplicate_detector(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, external_id="stripe_acct_A_txn_1_fee", import_source="stripe")
    fakes.duplicate = _candidate(SIBLING_UUID, "je-existing", -500)
    await book(client, t)
    [(asked_company, target, *rest)] = fakes.detected
    assert asked_company == company
    assert {k: target[k] for k in ("id", "external_id", "import_source", "bank_connection_id")} == {
      "id": str(t),
      "external_id": "stripe_acct_A_txn_1_fee",
      "import_source": "stripe",
      "bank_connection_id": None,
    }
    # No same-batch exclusions on a single booking.
    assert all(not extra for extra in rest)


def _candidate(transaction_id: str | None, journal_entry_id: str, amount: float) -> dict[str, Any]:
  return {
    "transaction_id": transaction_id,
    "journal_entry_id": journal_entry_id,
    "voucher_label": "A142",
    "entry_date": "2025-01-15",
    "description": None,
    "amount": amount,
    "account_number": None,
    "currency": None,
    "amount_in_currency": None,
    "amount_verified": True,
    "unverified_reason": None,
  }
