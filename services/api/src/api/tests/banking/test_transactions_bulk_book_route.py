"""Port of src/app/api/transactions/bulk-book/__tests__/route.test.ts (35): POST /transactions/bulk-book.

The TS mocked applyTemplate (in one case), propagateUnderlagForBookedTransaction, detectBookingDuplicate,
appendProcessingHistory and the event bus: replaced the same way here and recorded (`seams`). It queued the
bulk_book_transactions RPC's answers; here the RPC is the real port (api.transactions.bulk_book) over database rows,
so each case seeds what makes it answer what the TS queued: a posted voucher whose 19xx net is the row sum for the
link path, a period and chart for the create path, two dates for BULK_BOOK_DATE_MISMATCH. "The RPC was not called" is
the recorded call list of the RPC port.

record_decisions, learn_from_bank_link and link_other_account_rows are recorded as the TS mocked them; the matching of
booking review rules is bookkeeping.api.13's stub (needs_stub).
filedPeriodBulkBookWarning is replaced too, as the TS did: it has its own tests (test_filed_vat_bulk_book_lib.py).
"""

import json
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.agent.suggestion_log import record as suggestion_log
from api.bookkeeping import voucher_warnings_guard
from api.events.bus import event_bus
from api.models.user import User
from api.reconciliation import voucher_bank_link
from api.reports import vat_revenue_accounts
from api.tests.banking.categorize_fakes import insert_row, set_settings
from api.tests.banking.conftest import fetch_row, insert_cash_account, insert_transaction, replica
from api.tests.ledger.conftest import anonymous, insert_account, insert_entry, insert_period
from api.transactions import booking_duplicate, bulk_book, filed_vat_bulk_book, inbox_underlag, link_learning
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
    self.filed_vat: Any = None
    self.filed_vat_calls: list[tuple[Any, Any]] = []
    self.decisions: list[Any] = []
    self.learned: list[tuple[Any, ...]] = []
    self.linked: list[tuple[Any, ...]] = []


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

  async def filed_vat(ctx: Any, body: Any) -> Any:
    s.filed_vat_calls.append((ctx, dict(body)))
    return s.filed_vat

  async def record_decisions(session: Any, snapshot: Any, decisions: Any, user_id: Any) -> None:
    s.decisions.append((snapshot, decisions, user_id))

  async def learn(session: Any, *args: Any) -> dict[str, Any]:
    s.learned.append(args)
    return {"outcome": "learned"}

  async def link_other_account_rows(session: Any, *args: Any) -> dict[str, int]:
    s.linked.append(args)
    return {"linked": 0, "suggested": 0}

  monkeypatch.setattr(suggestion_log, "record_decisions", record_decisions)
  monkeypatch.setattr(link_learning, "learn_from_bank_link", learn)
  monkeypatch.setattr(voucher_bank_link, "link_other_account_rows", link_other_account_rows)
  monkeypatch.setattr(filed_vat_bulk_book, "filed_period_bulk_book_warning", filed_vat)
  monkeypatch.setattr(voucher_warnings_guard.processing_history, "append_processing_history_with_session", append)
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
  session: AsyncSession,
  company: UUID,
  user: User,
  amount: Any,
  *,
  currency: str | None = "SEK",
  description: str = "Swish",
  day: date = DAY,
  **columns: Any,
) -> UUID:
  async with replica(session):
    tx_id = await insert_transaction(session, company, user.id, amount=Decimal(str(amount)), tx_date=day, description=description, currency="SEK", **columns)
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


async def template(session: AsyncSession, lines: list[dict[str, Any]], *, company: UUID | None = None, name: str = "Försäljning 25%") -> UUID:
  """A booking template: the system's, or `company`'s own."""
  template_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO booking_template_library (id, name, description, category, entity_type, is_system, company_id, lines, is_active)
      VALUES (:id, :name, :name, 'other', 'all', :system, :c, CAST(:lines AS jsonb), true)
    """),
    {"id": template_id, "name": name, "system": company is None, "c": company, "lines": json.dumps(lines)},
  )
  return template_id


async def booked_lines(session: AsyncSession, journal_entry_id: str) -> list[tuple[str, dict[str, str]]]:
  rows = await session.execute(
    text("SELECT account_number, dimensions FROM journal_entry_lines WHERE journal_entry_id = :je ORDER BY sort_order"), {"je": journal_entry_id}
  )
  return [(r.account_number, r.dimensions) for r in rows]


def manual(amount: int, currency: str = "SEK") -> list[dict[str, Any]]:
  return [
    {"account_number": "1930", "debit_amount": amount, "credit_amount": 0, "currency": currency},
    {"account_number": "3001", "debit_amount": 0, "credit_amount": amount, "currency": currency},
  ]


SALE_25: list[dict[str, Any]] = [
  {"account": "1930", "label": "Bank", "side": "debit", "type": "settlement"},
  {"account": "3001", "label": "Försäljning", "side": "credit", "type": "business", "ratio": 0.8},
  {"account": "2611", "label": "Utg moms 25%", "side": "credit", "type": "vat", "vat_rate": 0.25},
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
    # Linking posts no new verifikat: nothing to announce as committed.
    assert [e for e in seams.events if e.type == "journal_entry.committed"] == []

  async def test_create_new_path_fetches_template_expands_per_mode_and_calls_rpc(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await books(session, company, user)
    t1, t2 = await tx(session, company, user, 100, description="Swish 1"), await tx(session, company, user, 200, description="Swish 2")
    template_id = await template(session, SALE_25)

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
    # The new samlingsverifikat is announced like any engine commit.
    assert [str(e.payload.entry["id"]) for e in seams.events if e.type == "journal_entry.committed"] == [je]

  async def test_maps_rpc_structured_failure_code_to_error_response_from_code(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    # Rows of two days: refused for a new samlingsverifikat only, a link takes them (crm#1171).
    await books(session, company, user)
    t1 = await tx(session, company, user, 100, description="Swish 1")
    t2 = await tx(session, company, user, 200, description="Swish 2", day=date(2026, 6, 6))
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "entry_description": "Samlingsverifikation", "manual_lines": manual(300)})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "BULK_BOOK_DATE_MISMATCH"

  @pytest.mark.needs_stub("api.bookkeeping.booking_review_check.match_booking_of_rows")
  async def test_refuses_a_samlingsverifikat_with_a_row_a_booking_review_rule_matches_before_the_rpc(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await books(session, company, user)
    await insert_row(
      session,
      "booking_review_rules",
      company_id=company,
      rule_id=uuid4(),
      version=1,
      accounts=["3001"],
      counterparty_key="kund",
      counterparty_label="Kund AB",
      amount_from_sek=150,
      created_by=user.id,
    )
    t1 = await tx(session, company, user, 100, description="Insättning", merchant_name="Kund AB")
    t2 = await tx(session, company, user, 200, description="Insättning", merchant_name="Kund AB")
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "entry_description": "Samlingsverifikation", "manual_lines": manual(300)})
    assert res.status_code == 409, res.text
    assert res.json()["error"]["code"] == "BOOKING_REVIEW_BULK_REFUSED"
    assert res.json()["error"]["details"]["transaction_ids"] == [str(t2)]
    assert seams.rpc_calls == []

  async def test_one_row_linked_onto_an_existing_verifikat_teaches_its_bank_text_from_it_at_once(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    # crm#1746. Two rows on one verifikat are a samlingsverifikat, which teaches nothing.
    await books(session, company, user)
    first, second = await tx(session, company, user, 100), await tx(session, company, user, 200)
    together = await voucher(session, company, user, 300)
    assert (await post(client, {"tx_ids": [str(first), str(second)], "existing_journal_entry_id": str(together)})).status_code == 200
    assert seams.learned == []
    alone = await tx(session, company, user, 100, description="Swish 1", merchant_name="Kund AB")
    period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": company})).scalar_one()
    je, _ = await insert_entry(session, company, user.id, period, [("1930", 100, 0), ("3001", 0, 100)], entry_date=DAY, voucher_number=13)
    assert (await post(client, {"tx_ids": [str(alone)], "existing_journal_entry_id": str(je)})).status_code == 200
    assert seams.learned == [(company, {"transactionId": str(alone), "journalEntryId": str(je)}, "explicit")]
    # Linking to a verifikat posted earlier books nothing new, so no other account's row is met.
    assert seams.linked == []

  async def test_hands_bulk_accept_and_the_signed_in_user_to_the_rpc(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    # The TS read the RPC's arguments; here what the verifikat records.
    await books(session, company, user)
    t1, t2 = await tx(session, company, user, 100), await tx(session, company, user, 200)
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "entry_description": "Samlingsverifikation", "manual_lines": manual(300)})
    assert res.status_code == 200, res.text
    entry = await fetch_row(session, "journal_entries", UUID(res.json()["data"]["journal_entry_id"]))
    assert (entry["commit_method"], entry["committed_by"], entry["committed_actor_type"], entry["committed_actor_label"]) == (
      "bulk_accept",
      user.id,
      "user",
      None,
    )

  async def test_hands_the_new_samlingsverifikat_to_the_other_accounts_open_rows(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await books(session, company, user)
    t1, t2 = await tx(session, company, user, 100), await tx(session, company, user, 200)
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "entry_description": "Samlingsverifikation", "manual_lines": manual(300)})
    assert res.status_code == 200, res.text
    # The rows' own ledger (one per row) is left out.
    [(company_id, user_id, met, own_ledgers, _log)] = seams.linked
    assert (str(company_id), str(user_id), own_ledgers) == (str(company), str(user.id), ["1930", "1930"])
    assert (met["journal_entry_id"], met["entry_date"]) == (res.json()["data"]["journal_entry_id"], "2026-06-05")
    assert [line["account_number"] for line in met["lines"]] == ["1930", "3001"]

  async def test_books_a_system_skattekonto_template_on_2012_for_a_firm_that_runs_the_skattekonto_there(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    # PH 175.
    await books(session, company, user)
    await set_settings(session, company, entity_type="enskild_firma", skattekonto_account="2012")
    await insert_account(session, company, user.id, "2012")
    t = await tx(session, company, user, -3000, description="Skatteverket")
    deposit = await template(
      session,
      [
        {"account": "1630", "label": "Skattekonto", "side": "debit", "type": "business", "ratio": 1},
        {"account": "1930", "label": "Företagskonto", "side": "credit", "type": "settlement", "ratio": 1},
      ],
      name="Insättning skattekonto",
    )
    res = await post(client, {"tx_ids": [str(t)], "template_id": str(deposit), "mode": "sum_per_account", "entry_description": "Skattekonto juni"})
    assert res.status_code == 200, res.text
    assert [account for account, _ in await booked_lines(session, res.json()["data"]["journal_entry_id"])] == ["2012", "1930"]

  async def test_answers_a_link_refused_for_a_consumed_bank_leg_with_409_and_the_swedish_message(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    # GitHub #3507.
    await books(session, company, user)
    period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": company})).scalar_one()
    je, _ = await insert_entry(session, company, user.id, period, [("5010", 2800, 0), ("1930", 0, 2800)], entry_date=DAY, voucher_number=12)
    await tx(session, company, user, -2800, description="Hyra", journal_entry_id=je)
    t1, t2 = await tx(session, company, user, -1400, description="Hyra del 1"), await tx(session, company, user, -1400, description="Hyra del 2")
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "existing_journal_entry_id": str(je)})
    assert res.status_code == 409, res.text
    assert res.json()["error"]["code"] == "VOUCHER_BANK_LEG_CONSUMED"
    assert res.json()["error"]["message"] == " ".join(
      [
        "Verifikat A-12 bokför -2800 på 1930, och -2800 av det är redan kopplat till andra transaktioner (kvar: 0).",
        "De 2 transaktionerna på sammanlagt -2800 ryms inte i verifikatet. Är de egna affärshändelser, bokför dem som egna verifikat.",
        "Är den andra kopplingen fel, koppla bort den transaktionen först.",
      ]
    )
    # Nothing was linked: no row is announced as reconciled.
    assert (seams.events, seams.propagated) == ([], [])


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

  async def test_refuses_manual_lines_that_book_importmoms_with_no_ruta_50_line_before_the_rpc(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # #83: a company's own mall put its fiktiv moms on 2615. The chart classifies no account itself (reports' stub).
    async def chart(session: Any, company_id: Any) -> dict[str, Any]:
      return {"mappingByAccount": {}, "explicitAccounts": set()}

    monkeypatch.setattr(vat_revenue_accounts, "fetch_dynamic_vat_accounts", chart)
    await books(session, company, user)
    for account in ("4548", "2645", "2615"):
      await insert_account(session, company, user.id, account)
    t = await tx(session, company, user, -1000, description="Leverantör")
    lines = [
      {"account_number": account, "debit_amount": debit, "credit_amount": credit, "currency": "SEK"}
      for account, debit, credit in (("4548", 1000, 0), ("2645", 250, 0), ("2615", 0, 250), ("1930", 0, 1000))
    ]
    res = await post(client, {"tx_ids": [str(t)], "entry_description": "Import", "manual_lines": lines})
    assert res.status_code == 400, res.text
    assert res.json()["error"]["code"] == "IMPORT_VAT_WITHOUT_BASE"
    assert res.json()["error"]["details"] == {"import_vat_accounts": ["2615"]}
    assert "4545, 4546 eller 4547" in res.json()["error"]["message"]
    assert seams.rpc_calls == []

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

  async def test_passes_each_row_s_provider_identity_so_two_stripe_bookings_with_different_ids_never_pair(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    # crm#1271.
    await books(session, company, user)
    t1 = await tx(session, company, user, 100, external_id="stripe_acct_A_txn_0_fee", import_source="stripe")
    t2 = await tx(session, company, user, 200, external_id="stripe_acct_A_txn_1_fee", import_source="stripe")
    je = await voucher(session, company, user)
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "existing_journal_entry_id": str(je)})
    assert res.status_code == 200, res.text
    [target] = [target for _, target, _ in seams.detect_calls if target["id"] == str(t2)]
    assert (target["external_id"], target["import_source"], target["bank_connection_id"]) == ("stripe_acct_A_txn_1_fee", "stripe", None)

  @pytest.mark.parametrize("detector", ["answers", "down"])
  async def test_records_each_row_s_decision_with_what_the_duplicate_guard_said(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams, detector: str
  ) -> None:
    # The recordDecisions asserts of the force and the fails-open cases.
    t1, t2, je = await self.selection(session, company, user)
    request: dict[str, Any] = {"tx_ids": [str(t1), str(t2)], "existing_journal_entry_id": str(je)}
    if detector == "answers":
      seams.detect_answers = [None, CANDIDATE]
      request["force"] = True
      verdicts = [
        {"id": "duplicate", "result": "pass", "detail": None},
        {"id": "duplicate", "result": "warn", "detail": f"force:journal_entry:{CANDIDATE['journal_entry_id']}"},
      ]
    else:
      seams.detect_error = RuntimeError("detector down")
      verdicts = [{"id": "duplicate", "result": "warn", "detail": "detection_failed"}] * 2
    res = await post(client, request)
    assert res.status_code == 200, res.text
    [(_snapshot, decisions, _user_id)] = seams.decisions
    assert [d["final"] for d in decisions] == [{"journal_entry_id": str(je), "booking": None, "account": None, "vat_treatment": None, "lines": []}] * 2
    checks = {UUID(d["transactionId"]): d["checks"] for d in decisions}
    # Linking to an existing verifikat posts no lines: no chart or period check.
    ran = [{"id": "already_booked", "result": "pass", "detail": None}, {"id": "currency", "result": "pass", "detail": None}]
    assert checks == {t1: [*ran, verdicts[0]], t2: [*ran, verdicts[1]]}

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


class TestDefaultDimensionsOnBusinessLinesOnly:
  """crm#1313: the header default_dimensions tag the business lines only. The bank side and the moms lines stay
  untagged, as categorize books them; a line's own bag is the caller's explicit choice and is kept as given."""

  async def by_template(
    self, client: httpx.AsyncClient, session: AsyncSession, template_id: UUID, rows: list[UUID], mode: str, **body: Any
  ) -> list[tuple[str, dict[str, str]]]:
    request = {"tx_ids": [str(t) for t in rows], "template_id": str(template_id), "mode": mode, "entry_description": "Samlingsverifikation 2026-06-05"}
    res = await post(client, {**request, **body})
    assert res.status_code == 200, res.text
    return await booked_lines(session, res.json()["data"]["journal_entry_id"])

  async def test_template_path_the_settlement_and_vat_lines_stay_untagged(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await books(session, company, user)
    rows = [await tx(session, company, user, 100), await tx(session, company, user, 200)]
    own = await template(session, SALE_25, company=company)
    lines = await self.by_template(client, session, own, rows, "one_line_per_tx", default_dimensions={"6": "P001"})
    assert len(lines) == 6
    assert all(bag == ({"6": "P001"} if account == "3001" else {}) for account, bag in lines)

  async def test_template_path_a_tag_the_mall_sets_on_its_business_line_wins_over_the_header_default_per_key(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await books(session, company, user)
    own = await template(session, [SALE_25[0], {**SALE_25[1], "dimensions": {"6": "P777"}}, SALE_25[2]], company=company)
    rows = [await tx(session, company, user, 100)]
    lines = await self.by_template(client, session, own, rows, "sum_per_account", default_dimensions={"1": "KS01", "6": "P001"})
    assert lines == [("1930", {}), ("3001", {"1": "KS01", "6": "P777"}), ("2611", {})]

  async def test_template_path_the_mall_s_own_tags_are_booked_without_a_header_default(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await books(session, company, user)
    own = await template(session, [SALE_25[0], {**SALE_25[1], "ratio": 1, "dimensions": {"6": "P777"}}], company=company)
    lines = await self.by_template(client, session, own, [await tx(session, company, user, 100)], "sum_per_account")
    assert lines == [("1930", {}), ("3001", {"6": "P777"})]

  async def by_hand(
    self, client: httpx.AsyncClient, session: AsyncSession, row: UUID, lines: list[tuple[str, int, int, dict[str, str] | None]]
  ) -> list[tuple[str, dict[str, str]]]:
    manual_lines = [
      {"account_number": account, "debit_amount": debit, "credit_amount": credit, "currency": "SEK", **({"dimensions": bag} if bag else {})}
      for account, debit, credit, bag in lines
    ]
    body = {"tx_ids": [str(row)], "entry_description": "Samlingsverifikation", "default_dimensions": {"6": "P001"}, "manual_lines": manual_lines}
    res = await post(client, body)
    assert res.status_code == 200, res.text
    return await booked_lines(session, res.json()["data"]["journal_entry_id"])

  async def test_manual_path_the_bank_line_and_the_moms_line_stay_untagged(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await books(session, company, user)
    row = await tx(session, company, user, 125)
    lines = await self.by_hand(client, session, row, [("1930", 125, 0, None), ("3001", 0, 100, {"1": "KS01"}), ("2611", 0, 25, None)])
    assert lines == [("1930", {}), ("3001", {"1": "KS01", "6": "P001"}), ("2611", {})]

  async def test_manual_path_a_row_settling_outside_19xx_keeps_that_bank_line_untagged_and_a_line_s_own_bag_is_kept(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    # Stripe on 1686.
    await books(session, company, user)
    for account in ("1686", "3004"):
      await insert_account(session, company, user.id, account)
    stripe = await insert_cash_account(session, company, ledger_account="1686")
    row = await tx(session, company, user, 125, description="Stripe", cash_account_id=stripe)
    lines = await self.by_hand(client, session, row, [("1686", 125, 0, {"1": "KS01"}), ("3004", 0, 125, None)])
    assert lines == [("1686", {"1": "KS01"}), ("3004", {"6": "P001"})]


WARNING = {
  "code": "VAT_PERIOD_ALREADY_FILED",
  "message_sv": "Bokningen ändrar underlaget för en momsdeklaration som redan är inlämnad: 2026-Q3 (inlämnad 2026-11-11).",
  "message_en": "The booking changes the figures behind a VAT return already filed: 2026-Q3 (filed 2026-11-11).",
  "details": {"entry_date": "2026-09-27", "filed_periods": []},
}


class TestTheFiledMomsperiodQuestion:
  """A new samlingsverifikat dated in a momsperiod whose declaration is filed, with lines that declaration reads, is
  asked about before it is booked."""

  async def body(self, session: AsyncSession, company: UUID, user: User) -> dict[str, Any]:
    await books(session, company, user)
    day = date(2026, 9, 27)
    rows = [await tx(session, company, user, 100, day=day), await tx(session, company, user, 100, day=day)]
    return {"tx_ids": [str(t) for t in rows], "entry_description": "Samlingsverifikation", "manual_lines": manual(200)}

  def acknowledged(self, seams: Seams) -> list[Any]:
    return [e for e in seams.history if e.event_type == "VoucherWarningsAcknowledged"]

  async def test_refuses_with_409_and_the_warning_until_the_person_confirms_and_books_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    body = await self.body(session, company, user)
    seams.filed_vat = WARNING
    res = await post(client, body)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "BULK_BOOK_VAT_PERIOD_FILED"
    assert res.json()["error"]["details"]["warnings"] == [WARNING]
    assert (seams.rpc_calls, await entries(session, company)) == ([], 0)
    [(ctx, asked)] = seams.filed_vat_calls
    assert (ctx.company_id, ctx.user_id, [str(i) for i in asked["tx_ids"]]) == (company, user.id, body["tx_ids"])

  async def test_books_with_the_confirmation_and_records_the_verifikat_as_booked_past_the_warning(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    body = await self.body(session, company, user)
    seams.filed_vat = WARNING
    res = await post(client, {**body, "confirm_filed_vat_period": True})
    assert res.status_code == 200, res.text
    je = res.json()["data"]["journal_entry_id"]
    # The answer stays at the door: the question is asked about the booking alone.
    assert "confirm_filed_vat_period" not in seams.filed_vat_calls[0][1]
    assert "confirm_filed_vat_period" not in str(seams.rpc_calls)
    [recorded] = self.acknowledged(seams)
    assert (recorded.aggregate_id, recorded.actor) == (je, {"type": "user", "id": str(user.id)})
    assert (recorded.payload["journal_entry_id"], recorded.payload["door"], recorded.payload["codes"]) == (
      je,
      "dashboard_bulk_book",
      ["VAT_PERIOD_ALREADY_FILED"],
    )

  async def test_records_nothing_on_a_verifikat_the_booking_did_not_create(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    await books(session, company, user)
    t1, t2 = await tx(session, company, user, 100), await tx(session, company, user, 200)
    seams.filed_vat = WARNING
    je = await voucher(session, company, user)
    res = await post(client, {"tx_ids": [str(t1), str(t2)], "existing_journal_entry_id": str(je), "confirm_filed_vat_period": True})
    assert res.status_code == 200, res.text
    assert self.acknowledged(seams) == []

  async def test_books_without_a_question_and_records_nothing_when_the_check_says_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    res = await post(client, await self.body(session, company, user))
    assert res.status_code == 200, res.text
    assert self.acknowledged(seams) == []

  async def test_a_confirmation_sent_for_a_booking_the_check_says_nothing_about_records_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, seams: Seams
  ) -> None:
    res = await post(client, {**await self.body(session, company, user), "confirm_filed_vat_period": True})
    assert res.status_code == 200, res.text
    assert self.acknowledged(seams) == []
