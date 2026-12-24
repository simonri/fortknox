"""Port of src/app/api/transactions/[id]/categorize/__tests__/route.test.ts (82): POST /transactions/{id}/categorize.

The mocked seams are faked by api.tests.banking.categorize_fakes; the transaction, settings, cash-account topology,
fiscal periods, chart rows, counterparty templates, invoices and inbox rows are database rows the case inserts. The
TS's mocked engine answered `{ id: 'je-1' }`; here it answers a real posted verifikat, since the CAS UPDATE links
it. Invoice and transaction dates sit inside the ±60 day suggestion window the TS's queued rows bypassed.
"""

import json
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from api.bookkeeping import booking_templates
from api.bookkeeping.actor_context import get_actor
from api.bookkeeping.cash_account_busy import CASH_ACCOUNT_BUSY_RETRY
from api.bookkeeping.service import AccountsNotInChartError, BookkeepingDatabaseError, JournalEntryNotBalancedError, TransactionLinesNotBalancedError
from api.models.user import User
from api.tests.banking.categorize_fakes import DEFAULT_MAPPING, Fakes, fakes, generate_ocr_reference, insert_row, posted_entry, set_settings, tx
from api.tests.banking.conftest import busy_link, fetch_row, insert_bank_connection, insert_cash_account, insert_document, insert_inbox_item, refuse, replica
from api.tests.fixtures.accounted_rows import make_categorization_template
from api.tests.ledger.conftest import anonymous, insert_dimension, insert_period
from api.transactions import filed_vat_categorize
from api.transactions.category_suggestions import build_counterparty_suggestion
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["fakes"]

TEMPLATE_ID = "11111111-1111-4111-8111-111111111111"
SIBLING_UUID = "660e8400-e29b-41d4-a716-446655440111"
EXPENSE = {"is_business": True, "category": "expense_software"}


def categorize(client: httpx.AsyncClient, tx_id: Any, body: Any = None) -> Any:
  return client.post(f"/transactions/{tx_id}/categorize", json=EXPENSE if body is None else body)


async def tx_row(session: AsyncSession, tx_id: UUID) -> dict[str, Any]:
  return await fetch_row(session, "transactions", tx_id)


async def enskild(session: AsyncSession, company: UUID, **values: Any) -> None:
  await set_settings(session, company, entity_type="enskild_firma", fiscal_year_start_month=1, **values)


async def link_template(session: AsyncSession, company: UUID, **overrides: Any) -> UUID:
  values: dict[str, Any] = {
    "id": UUID(TEMPLATE_ID),
    "company_id": company,
    "counterparty_name": "Telia",
    "counterparty_aliases": [],
    "debit_account": "6200",
    "credit_account": "1930",
    "occurrence_count": 3,
    "confidence": 0.9,
    "source": "user_approved",
    "is_active": True,
    **overrides,
  }
  return await insert_row(session, "categorization_templates", **values)


class TestGuardsAndFastPaths:
  async def test_returns_409_and_books_nothing_for_a_row_anchored_only_by_a_bank_line_link(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    samling = await posted_entry(session, company, user)
    t = await tx(session, company, user)
    await insert_row(
      session,
      "transaction_voucher_links",
      user_id=user.id,
      company_id=company,
      transaction_id=t,
      journal_entry_id=samling,
      allocated_amount=500,
      role="bank_line",
    )
    before = await tx_row(session, t)
    res = await categorize(client, t)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TRANSACTION_ALREADY_CATEGORIZED"
    assert res.json()["error"]["details"] == {"journal_entry_id": str(samling), "via": "link"}
    assert fakes.created == []
    assert await tx_row(session, t) == before

  async def test_books_a_row_whose_only_link_names_a_reversed_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    old = await posted_entry(session, company, user)
    async with replica(session):
      await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": old})
    t = await tx(session, company, user, merchant_name="GitHub")
    await insert_row(
      session, "transaction_voucher_links", user_id=user.id, company_id=company, transaction_id=t, journal_entry_id=old, allocated_amount=500, role="bank_line"
    )
    await enskild(session, company)
    res = await categorize(client, t)
    assert res.status_code == 200, res.text
    assert res.json()["journal_entry_id"] == str((await tx_row(session, t))["journal_entry_id"])

  async def test_delegates_the_cas_race_orphan_to_engine_backed_storno_compensation(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, merchant_name="GitHub")
    await enskild(session, company)
    winner = await posted_entry(session, company, user)
    mine = await posted_entry(session, company, user)

    # Another request stamps journal_entry_id while this one books, before the CAS.
    async def lost_race() -> None:
      async with replica(session):
        await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :id"), {"je": winner, "id": t})

    fakes.entry = {"id": str(mine)}
    fakes.on_create = lost_race
    res = await categorize(client, t)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_RACE"
    assert fakes.reversed == [
      (company, user.id, str(mine), "Kategoriseringsverifikation utan transaktionskoppling; automatisk storno misslyckades. Manuell avstämning krävs.")
    ]

  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    res = await anonymous(app, "POST", "/transactions/tx-1/categorize", json=EXPENSE)
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}

  async def test_returns_404_when_transaction_not_found(self, client: httpx.AsyncClient, company: UUID, fakes: Fakes) -> None:
    res = await categorize(client, uuid4())
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_TX_NOT_FOUND"

  async def test_updates_category_only_when_transaction_already_has_journal_entry(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    existing = await posted_entry(session, company, user)
    t = await tx(session, company, user, journal_entry_id=existing, category="uncategorized")
    res = await categorize(client, t)
    assert res.status_code == 200
    body = res.json()
    assert (body["success"], body["already_had_journal_entry"], body["journal_entry_id"]) == (True, True, str(existing))
    assert fakes.created == []
    assert (await tx_row(session, t))["category"] == "expense_software"

  async def test_rejects_a_malformed_dimensions_bag_with_400(self, client: httpx.AsyncClient, company: UUID, fakes: Fakes) -> None:
    res = await categorize(client, uuid4(), {**EXPENSE, "dimensions": {"projekt": "P001"}})
    assert res.status_code == 400
    assert fakes.created == []


class TestBooking:
  @pytest.mark.parametrize("vat_registered", [False, True])
  async def test_hands_company_settings_vat_registered_to_the_category_mapping_as_loaded(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes, vat_registered: bool
  ) -> None:
    t = await tx(session, company, user, merchant_name="Adobe")
    await set_settings(session, company, entity_type="ideell_forening", fiscal_year_start_month=1, vat_registered=vat_registered)
    res = await categorize(client, t)
    assert res.status_code == 200, res.text
    [args] = fakes.mapping_calls
    assert (args[0], args[1]["id"], args[2], args[3], args[4], args[5], args[6]) == (
      "expense_software",
      str(t),
      True,
      "ideell_forening",
      None,
      None,
      vat_registered,
    )

  async def test_creates_journal_entry_for_business_expense(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, merchant_name="GitHub")
    await enskild(session, company)
    res = await categorize(client, t)
    assert res.status_code == 200
    body = res.json()
    assert (body["success"], body["journal_entry_created"], body["category"]) == (True, True, "expense_software")
    assert body["journal_entry_id"] == str((await tx_row(session, t))["journal_entry_id"])
    assert fakes.saved_rules == [(company, "GitHub", "6200", "1930", False, None, None)]
    assert [e.type for e in fakes.emitted] == ["transaction.categorized"]

  async def test_books_a_standardmall_bank_leg_on_the_single_enabled_cash_account_when_cash_account_id_is_null(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    await insert_cash_account(session, company, ledger_account="1920")
    t = await tx(session, company, user, merchant_name="Banken")
    await enskild(session, company)
    res = await categorize(client, t, {"is_business": True, "template_id": "bank_fees"})
    assert res.status_code == 200, res.text
    assert (res.json()["success"], res.json()["journal_entry_created"]) == (True, True)
    mapping = fakes.created[0]["mapping"]
    assert (mapping["debit_account"], mapping["credit_account"]) == ("6570", "1920")

  @pytest.mark.parametrize(("template_id", "accounts"), [("goods_purchase_eu", ["2614", "2645"]), ("it_saas_non_eu", ["2614", "2645", "4531", "4598"])])
  async def test_a_reverse_charge_standardmall_reports_the_purchase_in_its_ruta_once(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes, template_id: str, accounts: list[str]
  ) -> None:
    t = await tx(session, company, user, merchant_name="Lieferant")
    await enskild(session, company)
    res = await categorize(client, t, {"is_business": True, "template_id": template_id})
    assert res.status_code == 200, res.text
    assert sorted(line["account_number"] for line in fakes.created[0]["mapping"]["vat_lines"]) == accounts

  async def test_books_a_transaction_dated_before_the_first_fiscal_year_without_minting_a_period(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    await insert_period(session, company, user.id, start=date(2026, 5, 12), end=date(2026, 12, 31))
    t = await tx(session, company, user, amount=25000, tx_date=date(2026, 3, 10), description="Insättning aktiekapital")
    await set_settings(session, company, entity_type="aktiebolag", fiscal_year_start_month=1)
    # A deposit books the bank in debet (the default fixture is an expense).
    fakes.mapping = {**DEFAULT_MAPPING, "debit_account": "1930", "credit_account": "2081", "vat_lines": []}
    res = await categorize(client, t, {"is_business": True, "category": "income_other"})
    assert res.status_code == 200, res.text
    assert (res.json()["success"], res.json()["journal_entry_created"]) == (True, True)
    minted = (await session.execute(text("SELECT count(*) FROM fiscal_periods WHERE company_id = :c AND period_start = '2026-01-01'"), {"c": company})).scalar()
    assert minted == 0

  async def test_atomically_unignores_an_ignored_transaction_when_categorizing_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, is_ignored=True)
    await enskild(session, company)
    res = await categorize(client, t, {"is_business": False})
    assert res.status_code == 200, res.text
    row = await tx_row(session, t)
    assert (row["is_business"], row["category"], row["is_ignored"], row["journal_entry_id"] is not None) == (False, "private", False, True)
    [emitted] = fakes.emitted
    assert emitted.payload.transaction["is_ignored"] is False

  async def test_passes_body_dimensions_onto_the_mapping_result_the_engine_books(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, merchant_name="GitHub")
    await enskild(session, company)
    res = await categorize(client, t, {**EXPENSE, "dimensions": {"1": "KS1", "6": "P001"}})
    assert res.status_code == 200
    assert fakes.created[0]["transaction"]["id"] == str(t)
    assert fakes.created[0]["mapping"]["dimensions"] == {"1": "KS1", "6": "P001"}

  async def test_flags_an_inbox_underlag_matched_to_the_transaction_as_booked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, merchant_name="GitHub")
    doc = await insert_document(session, company, user.id)
    item = await insert_inbox_item(session, company, user.id, document_id=doc, matched_transaction_id=t)
    await enskild(session, company)
    res = await categorize(client, t)
    assert res.status_code == 200
    je = UUID(res.json()["journal_entry_id"])
    assert (await fetch_row(session, "invoice_inbox_items", item))["created_journal_entry_id"] == je
    assert (await fetch_row(session, "document_attachments", doc))["journal_entry_id"] == je

  async def test_does_not_touch_the_inbox_when_no_underlag_is_matched_to_the_transaction(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, merchant_name="GitHub")
    other = await insert_document(session, company, user.id)
    before = await fetch_row(session, "document_attachments", other)
    await enskild(session, company)
    assert (await categorize(client, t)).status_code == 200
    assert await fetch_row(session, "document_attachments", other) == before

  async def test_categorizes_as_private_when_is_business_is_false(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    await enskild(session, company)
    res = await categorize(client, t, {"is_business": False})
    assert res.status_code == 200
    assert res.json()["category"] == "private"
    assert fakes.saved_rules == []

  async def test_books_inside_the_signed_in_users_commit_actor_scope(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, merchant_name="GitHub")
    await enskild(session, company)
    seen: list[Any] = []

    async def look() -> None:
      seen.append(get_actor())

    fakes.on_create = look
    assert (await categorize(client, t)).status_code == 200
    [actor] = seen
    assert (actor.type, actor.without_review) == ("user", False)

  async def test_records_the_decision_with_the_suggestion_it_started_from_the_snapshot_taken_before_booking(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, merchant_name="GitHub")
    await enskild(session, company)
    snapshots_at_booking: list[int] = []

    async def look() -> None:
      snapshots_at_booking.append(len(fakes.snapshots))

    fakes.on_create = look
    res = await categorize(client, t, {**EXPENSE, "proposal_id": f"assistant:{t}"})
    assert res.status_code == 200
    assert snapshots_at_booking == [1]
    [(snapshot, [decision], user_id)] = fakes.recorded
    assert (str(snapshot["companyId"]), user_id) == (str(company), user.id)
    assert (decision["transactionId"], decision["actedOn"]) == (str(t), f"assistant:{t}")
    assert "reviewShown" not in decision
    assert (decision["final"]["journal_entry_id"], decision["final"]["account"]) == (res.json()["journal_entry_id"], "6200")
    # A 6200 booking has no open invoice to match, so the intercept is not recorded.
    assert decision["checks"] == [
      {"id": check, "result": "pass", "detail": None} for check in ("already_booked", "duplicate", "counter_legs", "chart", "period_lock")
    ]

  async def test_records_nothing_when_the_verifikat_could_not_be_created(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, merchant_name="GitHub")
    await enskild(session, company)
    fakes.entry = RuntimeError("boom")
    assert (await categorize(client, t, {**EXPENSE, "proposal_id": f"assistant:{t}"})).status_code == 409
    assert fakes.recorded == []

  async def test_books_a_refund_to_a_customer_without_learning_a_mapping_rule_from_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=-125, merchant_name="Kund AB")
    await enskild(session, company)
    fakes.mapping = {
      **DEFAULT_MAPPING,
      "debit_account": "3001",
      "vat_lines": [{"account_number": "2611", "debit_amount": 25, "credit_amount": 0, "description": "Återföring utgående moms 25%"}],
      "direction_mismatch": True,
    }
    res = await categorize(client, t, {"is_business": True, "category": "income_services"})
    assert res.status_code == 200, res.text
    mapping = fakes.created[0]["mapping"]
    assert (mapping["debit_account"], mapping["credit_account"], mapping["direction_mismatch"]) == ("3001", "1930", True)
    assert fakes.saved_rules == []

  async def test_books_insattning_skattekonto_on_2012_for_an_enskild_firma_that_runs_its_skattekonto_there(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    asked: list[UUID] = []

    async def skattekonto(_session: Any, company_id: Any) -> str:
      asked.append(company_id)
      return "2012"

    monkeypatch.setattr(booking_templates, "resolve_skattekonto_account", skattekonto)
    await insert_cash_account(session, company, ledger_account="1930")
    t = await tx(session, company, user, amount=-3000, merchant_name="Skatteverket")
    await enskild(session, company)
    res = await categorize(client, t, {"is_business": True, "template_id": "financial_tax_account"})
    assert res.status_code == 200, res.text
    mapping = fakes.created[0]["mapping"]
    assert (mapping["debit_account"], mapping["credit_account"]) == ("2012", "1930")
    assert len(asked) == 1

  async def test_refuses_a_booking_that_puts_another_account_on_the_bank_side_before_any_draft(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=900)
    await set_settings(session, company, entity_type="aktiebolag", fiscal_year_start_month=1)
    fakes.mapping = {**DEFAULT_MAPPING, "debit_account": "1630", "vat_lines": []}
    res = await categorize(client, t, {"is_business": True, "category": "expense_other"})
    assert res.status_code == 400
    err = res.json()["error"]
    assert err["code"] == "TRANSACTION_BOOK_BANK_LINE_DIRECTION"
    assert "konto 1930 ska stå i debet" in err["message"] and "konto 1630" in err["message"]
    assert (err["details"]["settlement_account"], err["details"]["required_side"], err["details"]["booked_account"]) == ("1930", "debit", "1630")
    assert fakes.created == []


SETTLED = build_counterparty_suggestion(
  make_categorization_template(id="t-settled", counterparty_name="github", occurrence_count=9, source="user_approved"), 0.95
)
IMPORTED = build_counterparty_suggestion(
  make_categorization_template(id="t-imported", counterparty_name="github", occurrence_count=140, source="sie_import"), 0.95
)


class TestOneClick:
  """The row's one click (review_shown false) books only what the direct-booking policy lets through without a review,
  judged on what is on offer now and the company's switch read with it."""

  async def setup(self, session: AsyncSession, company: UUID, user: User, fakes: Fakes, *proposals: Any, enabled: bool = True) -> UUID:
    t = await tx(session, company, user, merchant_name="GitHub")
    await enskild(session, company)
    if proposals:
      offered = {"proposals": list(proposals), "read": None, "documentId": None, "inputHash": None}
      fakes.suggestion_snapshot = {"directBooking": {"enabled": enabled}, "byTransaction": {str(t): offered}}
    return t

  def click(self, client: httpx.AsyncClient, t: UUID, proposal_id: str, review_shown: Any = False) -> Any:
    return categorize(client, t, {**EXPENSE, "proposal_id": proposal_id, "review_shown": review_shown})

  async def test_rejects_a_review_shown_that_is_not_a_boolean_with_400(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await self.setup(session, company, user, fakes)
    assert (await self.click(client, t, SETTLED["template_id"], "no")).status_code == 400
    assert fakes.created == []

  @pytest.mark.parametrize(
    ("proposal", "enabled", "reason"),
    [
      (IMPORTED, True, "rule_import_unconfirmed"),
      (SETTLED, False, "company_off"),
      ({**SETTLED, "rule_always_review": True}, True, "rule_always_review"),
      ({**SETTLED, "review_blocked": True}, True, "booking_blocked"),
    ],
  )
  async def test_refuses_what_the_policy_sends_to_a_review_before_any_guard_runs_and_books_nothing(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    company: UUID,
    user: User,
    fakes: Fakes,
    proposal: dict[str, Any],
    enabled: bool,
    reason: str,
  ) -> None:
    t = await self.setup(session, company, user, fakes, proposal, enabled=enabled)
    before = await tx_row(session, t)
    # A guard that ran would answer the duplicate instead.
    fakes.duplicate = {"journal_entry_id": str(uuid4())}
    res = await self.click(client, t, proposal["template_id"])
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_REVIEW_REQUIRED"
    assert res.json()["error"]["details"] == {"proposal_id": proposal["template_id"], "reason": reason}
    assert (fakes.created, fakes.recorded) == ([], [])
    assert await tx_row(session, t) == before

  async def test_refuses_a_proposal_that_is_not_on_offer_now(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await self.setup(session, company, user, fakes, SETTLED)
    res = await self.click(client, t, "cp:gone")
    assert res.status_code == 409
    assert res.json()["error"]["details"] == {"proposal_id": "cp:gone", "reason": "proposal_not_on_offer"}

  async def test_books_a_settled_habit_on_the_one_snapshot_it_was_judged_on_and_records_that_no_review_was_shown(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await self.setup(session, company, user, fakes, SETTLED)
    seen: list[Any] = []

    async def look() -> None:
      seen.append(get_actor())

    fakes.on_create = look
    res = await self.click(client, t, SETTLED["template_id"])
    assert res.status_code == 200, res.text
    assert res.json()["journal_entry_id"] == str((await tx_row(session, t))["journal_entry_id"])
    assert fakes.snapshots == [[str(t)]]
    [(_, [decision], _)] = fakes.recorded
    assert (decision["actedOn"], decision["reviewShown"]) == (SETTLED["template_id"], False)
    assert seen[0].without_review is True

  async def test_books_an_imported_rule_from_its_review_and_records_that_the_review_was_shown(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await self.setup(session, company, user, fakes)
    res = await self.click(client, t, IMPORTED["template_id"], True)
    assert res.status_code == 200, res.text
    [(_, [decision], _)] = fakes.recorded
    assert (decision["actedOn"], decision["reviewShown"]) == (IMPORTED["template_id"], True)


FILED = {
  "code": "VAT_PERIOD_ALREADY_FILED",
  "message_sv": "Bokningen ändrar underlaget för en momsdeklaration som redan är inlämnad: 2026-Q3 (inlämnad 2026-11-11).",
  "message_en": "The booking changes the figures behind a VAT return already filed: 2026-Q3 (filed 2026-11-11).",
  "details": {"entry_date": "2026-09-27", "filed_periods": []},
}


class TestFiledMomsperiod:
  @pytest.fixture
  def asked(self, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def warning(_session: Any, user_id: Any, company_id: Any, tx_id: str, booking: Any, **options: Any) -> Any:
      options.pop("log")
      calls.append({"args": (user_id, company_id, tx_id), "booking": dict(booking), "options": options})
      return self.answer

    self.answer: Any = FILED
    monkeypatch.setattr(filed_vat_categorize, "filed_period_categorize_warning", warning)
    return calls

  async def setup(self, session: AsyncSession, company: UUID, user: User) -> UUID:
    t = await tx(session, company, user, merchant_name="Loopia")
    await set_settings(session, company, entity_type="aktiebolag", fiscal_year_start_month=1)
    return t

  async def acknowledged(self, session: AsyncSession, company: UUID) -> list[Any]:
    rows = await session.execute(
      text("SELECT aggregate_id, payload FROM processing_history WHERE company_id = :c AND event_type = 'VoucherWarningsAcknowledged'"), {"c": company}
    )
    return [(str(r.aggregate_id), r.payload) for r in rows]

  async def test_asks_before_booking_when_the_booking_changes_the_underlag_for_the_filed_declaration(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes, asked: list[dict[str, Any]]
  ) -> None:
    t = await self.setup(session, company, user)
    res = await categorize(client, t)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_VAT_PERIOD_FILED"
    assert res.json()["error"]["details"]["warnings"] == [FILED]
    assert fakes.created == []
    assert [c["args"] for c in asked] == [(user.id, company, str(t))]
    assert (asked[0]["booking"]["is_business"], asked[0]["booking"]["category"]) == (True, "expense_software")
    assert asked[0]["options"] == {"on_booked": "update_flags"}

  async def test_books_once_the_person_has_confirmed_and_records_the_booking_as_made_past_the_warning(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes, asked: list[dict[str, Any]]
  ) -> None:
    t = await self.setup(session, company, user)
    res = await categorize(client, t, {**EXPENSE, "confirm_filed_vat_period": True})
    assert res.status_code == 200, res.text
    [(aggregate, payload)] = await self.acknowledged(session, company)
    assert aggregate == res.json()["journal_entry_id"]
    assert (payload["door"], payload["codes"]) == ("dashboard_categorize", ["VAT_PERIOD_ALREADY_FILED"])

  async def test_records_nothing_when_the_confirmed_booking_posts_no_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes, asked: list[dict[str, Any]]
  ) -> None:
    old = await posted_entry(session, company, user)
    t = await tx(session, company, user, journal_entry_id=old)
    res = await categorize(client, t, {**EXPENSE, "confirm_filed_vat_period": True})
    assert res.status_code == 200, res.text
    assert res.json()["journal_entry_created"] is False
    assert await self.acknowledged(session, company) == []

  async def test_refuses_one_of_a_selection_to_be_asked_about_once_with_the_rest(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes, asked: list[dict[str, Any]]
  ) -> None:
    t = await self.setup(session, company, user)
    res = await categorize(client, t, {**EXPENSE, "in_bulk": True})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_VAT_PERIOD_FILED"
    assert asked[0]["options"]["without_review"] is True

  async def test_books_as_before_with_nothing_recorded_when_there_is_nothing_to_ask(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes, asked: list[dict[str, Any]]
  ) -> None:
    self.answer = None
    t = await self.setup(session, company, user)
    assert (await categorize(client, t)).status_code == 200
    assert len(asked) == 1
    assert await self.acknowledged(session, company) == []

  async def test_never_asks_about_a_private_marking(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes, asked: list[dict[str, Any]]
  ) -> None:
    t = await tx(session, company, user)
    await enskild(session, company)
    await categorize(client, t, {"is_business": False})
    assert asked == []


class TestBusyLock:
  """The bank-row link refused while another booking of the company is being numbered (CASH_ACCOUNT_OPERATION_BUSY)."""

  @pytest.fixture(autouse=True)
  def no_waits(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(CASH_ACCOUNT_BUSY_RETRY, "delays_ms", (0, 0, 0, 0))

  async def test_links_the_row_on_a_retry_and_keeps_the_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    await enskild(session, company)
    async with busy_link(session, times=1) as attempts:
      res = await categorize(client, t)
      assert await attempts() == 2
    assert res.status_code == 200, res.text
    assert res.json()["journal_entry_id"] == str((await tx_row(session, t))["journal_entry_id"])
    assert fakes.reversed == []

  async def test_answers_the_retryable_409_in_swedish_when_the_lock_outlasts_the_retries_and_stornos_the_verifikat(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    await enskild(session, company)
    async with busy_link(session, times=99) as attempts:
      res = await categorize(client, t)
      assert await attempts() == 5
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "CASH_ACCOUNT_OPERATION_BUSY"
    assert "försök igen" in res.json()["error"]["message"]
    assert [r[:2] for r in fakes.reversed] == [(company, user.id)]


class TestFailsClosed:
  async def setup(self, session: AsyncSession, company: UUID, user: User) -> UUID:
    t = await tx(session, company, user, merchant_name="Test")
    await enskild(session, company)
    return t

  async def test_refuses_the_booking_and_leaves_the_row_untouched_when_the_period_is_locked(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await self.setup(session, company, user)
    before = await tx_row(session, t)
    fakes.entry = BookkeepingDatabaseError("commit_entry", 'Cannot write to locked/closed fiscal period "2025"')
    res = await categorize(client, t)
    assert res.status_code == 409
    err = res.json()["error"]
    assert err["code"] == "TX_CATEGORIZE_JOURNAL_ENTRY_FAILED"
    assert err["message"] == "Perioden är låst. Verifikationen kan inte skapas i en stängd eller låst period."
    assert await tx_row(session, t) == before
    assert (fakes.saved_rules, fakes.reversed) == ([], [])

  async def test_names_the_lock_in_both_languages_and_in_the_cause(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await self.setup(session, company, user)
    fakes.entry = BookkeepingDatabaseError("commit_entry", 'Cannot write to locked/closed fiscal period "2025"')
    err = (await categorize(client, t)).json()["error"]
    assert (err["message_en"], err["details"]["cause"]) == ("Period is locked or closed; entries cannot be added.", "PERIOD_LOCKED")

  async def test_translates_typed_engine_errors_to_swedish_in_the_refusal(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await self.setup(session, company, user)
    before = await tx_row(session, t)
    fakes.entry = JournalEntryNotBalancedError(100, 80)
    res = await categorize(client, t)
    assert res.status_code == 409
    message = res.json()["error"]["message"]
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_JOURNAL_ENTRY_FAILED"
    assert "balanserar inte" in message and "100" in message and "80" in message
    assert "not balanced" not in message and "check constraint" not in message
    assert await tx_row(session, t) == before

  async def test_answers_lines_that_do_not_balance_as_a_400_that_names_both_totals_before_any_draft(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await self.setup(session, company, user)
    before = await tx_row(session, t)
    fakes.entry = TransactionLinesNotBalancedError(str(t), 800, 1200, True)
    res = await categorize(client, t)
    assert res.status_code == 400
    err = res.json()["error"]
    assert err["code"] == "TX_LINES_NOT_BALANCED"
    for part in ("Den inlärda konteringen för motparten passar inte", "800,00 kr i debet", "1\u00a0200,00 kr i kredit"):
      assert part in err["message"]
    assert "do not balance" in err["message_en"]
    assert {k: err["details"][k] for k in ("total_debit", "total_credit", "from_line_pattern")} == {
      "total_debit": 800,
      "total_credit": 1200,
      "from_line_pattern": True,
    }
    assert await tx_row(session, t) == before
    assert fakes.saved_rules == []

  async def test_maps_untyped_errors_to_the_swedish_transaction_fallback_without_leaking_the_raw_text(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await self.setup(session, company, user)
    fakes.entry = RuntimeError("boom")
    res = await categorize(client, t)
    assert res.status_code == 409
    assert res.json()["error"]["message"] == "Kunde inte hantera transaktionen. Försök igen."

  async def test_returns_no_open_period_for_date_when_the_engine_finds_no_covering_period(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await self.setup(session, company, user)
    before = await tx_row(session, t)
    fakes.entry = None
    res = await categorize(client, t)
    assert res.status_code == 400
    assert (res.json()["error"]["code"], res.json()["error"]["details"]["reason"]) == ("NO_OPEN_PERIOD_FOR_DATE", "no_fiscal_period")
    assert await tx_row(session, t) == before
    assert (fakes.saved_rules, fakes.reversed) == ([], [])

  async def test_returns_period_locked_when_the_covering_year_is_closed(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await self.setup(session, company, user)
    fakes.entry = None
    fakes.period_lock = {"locked": True, "reason": "period_is_closed", "fiscal_period_id": "fp-2024"}
    res = await categorize(client, t)
    assert res.status_code == 400
    err = res.json()["error"]
    assert (err["code"], err["details"]["reason"], err["details"]["fiscal_period_id"]) == ("PERIOD_LOCKED", "period_is_closed", "fp-2024")
    assert (fakes.saved_rules, fakes.reversed) == ([], [])

  async def test_returns_private_period_locked_with_suggested_action_ignore_for_a_private_marking(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await self.setup(session, company, user)
    fakes.period_lock = {"locked": True, "reason": "period_locked_at_set", "fiscal_period_id": "fp-2024"}
    res = await categorize(client, t, {"is_business": False})
    assert res.status_code == 400
    err = res.json()["error"]
    assert err["code"] == "TX_CATEGORIZE_PRIVATE_PERIOD_LOCKED"
    assert "Ignorera" in err["message"]
    assert (err["details"]["reason"], err["details"]["suggested_action"]) == ("period_locked_at_set", "ignore")
    assert fakes.created == []


class TestLinkFailures:
  async def test_returns_500_when_transaction_update_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    await enskild(session, company)
    async with refuse(session, "transactions", "UPDATE", "Update failed", "XX000"):
      res = await categorize(client, t)
    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INTERNAL_ERROR"
    assert len(fakes.reversed) == 1
    assert fakes.reversed[0][:2] == (company, user.id)

  async def test_maps_an_ignored_row_constraint_to_a_typed_conflict_and_stornos_the_posted_orphan(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, is_ignored=True)
    await enskild(session, company)
    message = 'new row for relation "transactions" violates check constraint "transactions_is_ignored_no_journal_entry"'
    async with refuse(session, "transactions", "UPDATE", message, "23514"):
      res = await categorize(client, t, {"is_business": False})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_IGNORED_CONFLICT"
    assert "check constraint" not in res.json()["error"]["message"]
    assert len(fakes.reversed) == 1

  async def test_returns_400_when_mapping_result_has_empty_debit_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    await enskild(session, company)
    fakes.mapping = {**DEFAULT_MAPPING, "debit_account": ""}
    res = await categorize(client, t)
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_INVALID_MAPPING"
    assert fakes.created == []


_numbers = iter(range(1, 10**6))


async def supplier_invoice(session: AsyncSession, company: UUID, user: User, supplier: UUID, remaining: float, currency: str = "SEK", **extra: Any) -> UUID:
  return await insert_row(
    session,
    "supplier_invoices",
    user_id=user.id,
    company_id=company,
    supplier_id=supplier,
    arrival_number=(n := next(_numbers)),
    supplier_invoice_number="INV-2026-0042" if n == 1 else f"INV-2026-{n:04d}",
    invoice_date=date(2026, 5, 1),
    due_date=date(2026, 5, 31),
    status="registered",
    remaining_amount=remaining,
    total=remaining,
    currency=currency,
    total_sek=extra.pop("total_sek", remaining),
    **extra,
  )


async def customer_invoice(
  session: AsyncSession, company: UUID, user: User, customer: UUID | None, remaining: float, currency: str = "SEK", **extra: Any
) -> UUID:
  return await insert_row(
    session,
    "invoices",
    user_id=user.id,
    company_id=company,
    customer_id=customer,
    invoice_number=extra.pop("invoice_number", None) or f"2026-{next(_numbers) + 100:04d}",
    invoice_date=date(2026, 5, 1),
    due_date=date(2026, 5, 31),
    status="sent",
    remaining_amount=remaining,
    total=remaining,
    currency=currency,
    total_sek=extra.pop("total_sek", remaining),
    **extra,
  )


class TestSupplierInvoiceSuggestion:
  async def setup(self, session: AsyncSession, company: UUID, user: User, fakes: Fakes, **tx_columns: Any) -> tuple[UUID, UUID]:
    columns = {"amount": -10000, "merchant_name": "Leverantör AB", **tx_columns}
    t = await tx(session, company, user, **columns)
    await enskild(session, company)
    fakes.mapping = {**DEFAULT_MAPPING, "debit_account": "2440"}
    supplier = await insert_row(session, "suppliers", user_id=user.id, company_id=company, name="Leverantör AB")
    return t, supplier

  async def test_returns_409_suggest_si_match_when_2440_mapping_matches_an_open_supplier_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t, supplier = await self.setup(session, company, user, fakes)
    await supplier_invoice(session, company, user, supplier, 10000)
    res = await categorize(client, t)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_SUGGEST_SI_MATCH"
    assert len(res.json()["error"]["details"]["candidates"]) == 1
    assert fakes.created == []

  async def test_proceeds_with_2440_categorization_when_confirm_no_match(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t, supplier = await self.setup(session, company, user, fakes)
    await supplier_invoice(session, company, user, supplier, 10000)
    res = await categorize(client, t, {**EXPENSE, "confirm_no_match": True})
    assert res.status_code == 200
    assert (res.json()["success"], res.json()["journal_entry_created"]) == (True, True)

  async def test_does_not_trigger_si_suggestion_when_2440_has_no_matching_open_supplier_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t, _ = await self.setup(session, company, user, fakes)
    res = await categorize(client, t)
    assert res.status_code == 200
    assert res.json()["journal_entry_created"] is True

  async def test_eur_transaction_a_1000_sek_supplier_invoice_is_not_suggested_for_a_1000_eur_payment(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t, supplier = await self.setup(session, company, user, fakes, amount=-1000, currency="EUR", exchange_rate=11.5)
    await supplier_invoice(session, company, user, supplier, 1000)
    res = await categorize(client, t)
    assert res.status_code == 200
    assert res.json()["journal_entry_created"] is True

  async def test_eur_transaction_with_a_rate_the_11500_sek_supplier_invoice_is_suggested(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t, supplier = await self.setup(session, company, user, fakes, amount=-1000, currency="EUR", exchange_rate=11.5)
    si = await supplier_invoice(session, company, user, supplier, 11500)
    res = await categorize(client, t)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_SUGGEST_SI_MATCH"
    assert [c["supplier_invoice_id"] for c in res.json()["error"]["details"]["candidates"]] == [str(si)]
    assert fakes.created == []

  async def test_eur_transaction_without_a_rate_kronor_invoices_are_excluded_never_compared_raw(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t, supplier = await self.setup(session, company, user, fakes, amount=-1000, currency="EUR")
    await supplier_invoice(session, company, user, supplier, 1000)
    res = await categorize(client, t)
    assert res.status_code == 200
    assert res.json()["success"] is True

  async def test_eur_transaction_a_1000_eur_supplier_invoice_still_matches_in_its_own_currency(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t, supplier = await self.setup(session, company, user, fakes, amount=-1000, currency="EUR", exchange_rate=11.5)
    await supplier_invoice(session, company, user, supplier, 1000, "EUR", total_sek=11500, exchange_rate=11.5)
    res = await categorize(client, t)
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_SUGGEST_SI_MATCH"


class TestCustomerInvoiceSuggestion:
  async def setup(self, session: AsyncSession, company: UUID, user: User, fakes: Fakes, **tx_columns: Any) -> tuple[UUID, UUID]:
    columns = {"amount": 12500, "description": "Inbetalning Acme AB", "merchant_name": "Acme AB", **tx_columns}
    t = await tx(session, company, user, **columns)
    await enskild(session, company)
    fakes.mapping = {**DEFAULT_MAPPING, "debit_account": "1930", "credit_account": "1510"}
    customer = await insert_row(session, "customers", user_id=user.id, company_id=company, name="Acme AB")
    return t, customer

  async def test_eur_inbound_transaction_a_1000_sek_customer_invoice_is_not_suggested(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t, customer = await self.setup(session, company, user, fakes, amount=1000, currency="EUR", exchange_rate=11.5)
    await customer_invoice(session, company, user, customer, 1000)
    res = await categorize(client, t, {"is_business": True, "category": "income_services"})
    assert res.status_code == 200
    assert res.json()["success"] is True

  async def test_eur_inbound_transaction_with_a_rate_the_11500_sek_customer_invoice_is_suggested(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t, customer = await self.setup(session, company, user, fakes, amount=1000, currency="EUR", amount_sek=11500)
    inv = await customer_invoice(session, company, user, customer, 11500)
    res = await categorize(client, t, {"is_business": True, "category": "income_services"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_SUGGEST_CI_MATCH"
    assert [c["invoice_id"] for c in res.json()["error"]["details"]["candidates"]] == [str(inv)]

  async def test_returns_409_suggest_ci_match_when_1930_1510_mapping_matches_an_open_customer_invoice(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t, customer = await self.setup(session, company, user, fakes)
    inv = await customer_invoice(session, company, user, customer, 12500)
    res = await categorize(client, t, {"is_business": True, "category": "income_services"})
    assert res.status_code == 409
    candidates = res.json()["error"]["details"]["candidates"]
    assert res.json()["error"]["code"] == "TX_CATEGORIZE_SUGGEST_CI_MATCH"
    assert [(c["invoice_id"], c["match_reason"]) for c in candidates] == [(str(inv), "name_amount_fuzzy")]
    assert fakes.created == []

  async def test_suggests_the_invoice_when_the_bank_reference_is_the_printed_ocr_check_digit_and_all(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t, _ = await self.setup(session, company, user, fakes, description="Bg inbetalning", merchant_name=None, reference=generate_ocr_reference("2026-0042"))
    other = await insert_row(session, "customers", user_id=user.id, company_id=company, name="Annan kund")
    inv = await customer_invoice(session, company, user, other, 12500, invoice_number="2026-0042")
    res = await categorize(client, t, {"is_business": True, "category": "income_services"})
    assert res.status_code == 409
    candidates = res.json()["error"]["details"]["candidates"]
    assert [(c["invoice_id"], c["match_reason"]) for c in candidates] == [(str(inv), "ocr_exact")]
    assert fakes.created == []

  async def test_proceeds_with_1930_1510_categorization_when_confirm_no_match(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t, customer = await self.setup(session, company, user, fakes)
    await customer_invoice(session, company, user, customer, 12500)
    res = await categorize(client, t, {"is_business": True, "category": "income_services", "confirm_no_match": True})
    assert res.status_code == 200
    assert res.json()["journal_entry_id"] == str((await tx_row(session, t))["journal_entry_id"])


class TestDuplicateGuard:
  async def test_warns_409_and_books_nothing_when_a_booked_sibling_shares_date_and_amount(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user)
    fakes.duplicate = {
      "transaction_id": SIBLING_UUID,
      "journal_entry_id": "je-existing",
      "voucher_label": "A142",
      "entry_date": "2025-01-15",
      "description": "x",
      "amount": -500,
    }
    res = await categorize(client, t, {"is_business": True, "category": "income_services", "confirm_no_match": True})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "TRANSACTION_BOOK_POSSIBLE_DUPLICATE"
    assert res.json()["error"]["details"]["candidate"]["voucher_label"] == "A142"
    assert (fakes.created, fakes.history) == ([], [])

  async def test_persists_a_behandlingshistorik_event_when_force_dismisses_a_duplicate(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, merchant_name="GitHub")
    await enskild(session, company)
    fakes.duplicate = {
      "transaction_id": SIBLING_UUID,
      "journal_entry_id": "je-existing",
      "voucher_label": "A142",
      "entry_date": "2025-01-15",
      "description": None,
      "amount": -500,
      "currency": None,
      "amount_in_currency": None,
      "amount_verified": True,
      "unverified_reason": None,
    }
    res = await categorize(client, t, {**EXPENSE, "force": True, "expected_duplicate_transaction_id": SIBLING_UUID})
    assert res.status_code == 200
    assert (res.json()["success"], res.json()["journal_entry_created"]) == (True, True)
    [recorded] = fakes.history
    assert (recorded.event_type, recorded.aggregate_type, recorded.aggregate_id, dict(recorded.actor), recorded.payload["dismissed_transaction_id"]) == (
      "BankTransactionDuplicateDismissed",
      "BankTransaction",
      str(t),
      {"type": "user", "id": str(user.id)},
      SIBLING_UUID,
    )


class TestAccounts:
  async def test_returns_400_accounts_not_in_chart_when_the_mapped_debit_account_is_not_active(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, merchant_name="GitHub")
    await enskild(session, company)
    fakes.missing = ["6200"]
    res = await categorize(client, t)
    assert res.status_code == 400
    err = res.json()["error"]
    assert (err["code"], err["account_numbers"]) == ("ACCOUNTS_NOT_IN_CHART", ["6200"])
    assert "Följande konton behöver aktiveras" in err["message"]
    assert (fakes.created, fakes.saved_rules) == ([], [])

  async def test_returns_400_accounts_not_in_chart_listing_every_missing_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=-1000, merchant_name="Acme")
    await enskild(session, company)
    fakes.missing = ["5410", "2641"]
    res = await categorize(client, t, {"is_business": True, "category": "expense_office"})
    assert res.status_code == 400
    err = res.json()["error"]
    assert (err["code"], err["account_numbers"]) == ("ACCOUNTS_NOT_IN_CHART", ["2641", "5410"])
    assert "2641" in err["message"] and "5410" in err["message"]

  async def test_returns_400_accounts_not_in_chart_when_the_engine_throws_it(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, merchant_name="GitHub")
    await enskild(session, company)
    fakes.entry = AccountsNotInChartError(["6200"])
    res = await categorize(client, t)
    assert res.status_code == 400
    assert (res.json()["error"]["code"], res.json()["error"]["account_numbers"]) == ("ACCOUNTS_NOT_IN_CHART", ["6200"])

  async def test_returns_400_invalid_account_when_account_override_is_not_in_the_chart(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=-869.25, merchant_name="Paddle")
    await enskild(session, company)
    res = await categorize(client, t, {**EXPENSE, "account_override": "5420"})
    assert res.status_code == 400
    assert (res.json()["error"]["code"], res.json()["error"]["details"]["accountNumber"]) == ("TX_CATEGORIZE_INVALID_ACCOUNT", "5420")
    assert fakes.created == []

  async def test_still_books_a_transfer_whose_19xx_counter_is_a_live_cash_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    own = await insert_cash_account(session, company, ledger_account="1930")
    t = await tx(session, company, user, merchant_name="Sparkonto", cash_account_id=own)
    await set_settings(session, company, entity_type="aktiebolag", fiscal_year_start_month=1)
    live = await insert_bank_connection(session, company, user.id, status="active")
    await insert_cash_account(session, company, ledger_account="1940", iban="SE455", bank_connection_id=live, source="enable_banking")
    await insert_row(
      session,
      "chart_of_accounts",
      user_id=user.id,
      company_id=company,
      account_number="1940",
      account_name="Sparkonto",
      account_class=1,
      account_type="asset",
      normal_balance="debit",
      is_active=True,
    )
    res = await categorize(client, t, {"is_business": True, "category": "expense_other", "account_override": "1940"})
    assert res.status_code == 200, res.text
    assert res.json()["success"] is True
    assert len(fakes.created) == 1

  @pytest.mark.parametrize(
    ("account", "treatment", "expected"),
    [("4531", None, ["2645", "2614"]), ("6540", None, ["2645", "2614", "4535", "4598"]), ("6541", "reverse_charge_non_eu_services", ["2645", "2614"])],
  )
  async def test_reconciles_the_reverse_charge_basis_pair_with_the_override(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes, account: str, treatment: str | None, expected: list[str]
  ) -> None:
    t = await tx(session, company, user, amount=-250, merchant_name="Google Play")
    await set_settings(session, company, entity_type="aktiebolag", fiscal_year_start_month=1)
    fakes.mapping = {
      **DEFAULT_MAPPING,
      "debit_account": "5420",
      "credit_account": "1930",
      "vat_lines": [
        {"account_number": "2645", "debit_amount": 62.5, "credit_amount": 0, "description": ""},
        {"account_number": "2614", "debit_amount": 0, "credit_amount": 62.5, "description": ""},
        {"account_number": "4535", "debit_amount": 250, "credit_amount": 0, "description": ""},
        {"account_number": "4598", "debit_amount": 0, "credit_amount": 250, "description": ""},
      ],
    }
    await insert_row(
      session,
      "chart_of_accounts",
      user_id=user.id,
      company_id=company,
      account_number=account,
      account_name="Konto",
      account_class=int(account[0]),
      account_type="expense",
      normal_balance="debit",
      is_active=True,
      default_vat_treatment=treatment,
    )
    res = await categorize(client, t, {**EXPENSE, "vat_treatment": "reverse_charge", "account_override": account})
    assert res.status_code == 200, res.text
    mapping = fakes.created[0]["mapping"]
    assert mapping["debit_account"] == account
    assert [ln["account_number"] for ln in mapping["vat_lines"]] == expected

  @pytest.mark.parametrize(("kind", "basis"), [(None, "4535"), ("eu_goods", "4515"), ("non_eu_services", "4531")])
  async def test_books_the_reverse_charge_basis_in_the_box_the_review_names(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes, kind: str | None, basis: str
  ) -> None:
    fakes.real_mapping = True
    t = await tx(session, company, user, amount=-1000)
    await set_settings(session, company, entity_type="aktiebolag", fiscal_year_start_month=1)
    body = {**EXPENSE, "vat_treatment": "reverse_charge", **({"reverse_charge_kind": kind} if kind else {})}
    res = await categorize(client, t, body)
    assert res.status_code == 200, res.text
    assert [ln["account_number"] for ln in fakes.created[0]["mapping"]["vat_lines"]] == ["2645", "2614", basis, "4598"]


class TestCounterpartyTemplates:
  async def test_returns_400_orphaned_counter_account_when_a_learned_template_credits_a_ledger_held_by_a_revoked_connection(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    new = await insert_bank_connection(session, company, user.id, status="active")
    old = await insert_bank_connection(session, company, user.id, status="revoked")
    live = await insert_cash_account(session, company, ledger_account="1940", iban="SE455", bank_connection_id=new, source="enable_banking")
    await insert_cash_account(session, company, ledger_account="1931", iban="SE455", bank_connection_id=old, source="enable_banking")
    t = await tx(session, company, user, amount=217.04, merchant_name="SEB", cash_account_id=live)
    await set_settings(session, company, entity_type="aktiebolag", fiscal_year_start_month=1)
    await link_template(session, company, counterparty_name="SEB", debit_account="1940", credit_account="1931", source="auto_learned")
    res = await categorize(client, t, {"is_business": True, "counterparty_template_id": TEMPLATE_ID})
    assert res.status_code == 400
    assert (res.json()["error"]["code"], res.json()["error"]["details"]["accountNumber"]) == ("TX_CATEGORIZE_ORPHANED_COUNTER_ACCOUNT", "1931")
    assert fakes.created == []

  async def test_rewrites_a_learned_template_whose_stale_bank_leg_is_a_twin_of_the_settlement_row(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    new = await insert_bank_connection(session, company, user.id, status="active")
    live = await insert_cash_account(session, company, ledger_account="1940", iban="SE455", bank_connection_id=new, source="enable_banking")
    await insert_cash_account(session, company, ledger_account="1931", iban="SE455")
    t = await tx(session, company, user, amount=-1200, merchant_name="Hyresvärden", cash_account_id=live)
    await set_settings(session, company, entity_type="aktiebolag", fiscal_year_start_month=1)
    await link_template(session, company, counterparty_name="Hyresvärden", debit_account="5010", credit_account="1931", source="auto_learned")
    res = await categorize(client, t, {"is_business": True, "counterparty_template_id": TEMPLATE_ID})
    assert res.status_code == 200, res.text
    mapping = fakes.created[0]["mapping"]
    assert (mapping["debit_account"], mapping["credit_account"]) == ("5010", "1940")

  async def test_drops_a_learned_dimension_code_the_registry_has_archived_and_books_the_active_ones(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=-1250, merchant_name="Telia")
    await set_settings(session, company, entity_type="aktiebolag", fiscal_year_start_month=1, dimensions_enabled=True)
    await link_template(session, company, default_dimensions=json.dumps({"1": "KS01", "6": "P001"}))
    d1 = await insert_dimension(session, company, 1, "Kostnadsställe")
    d6 = await insert_dimension(session, company, 6, "Projekt")
    await insert_row(session, "dimension_values", company_id=company, dimension_id=d1, code="KS01", name="KS01", is_active=True)
    await insert_row(session, "dimension_values", company_id=company, dimension_id=d6, code="P001", name="P001", is_active=False)
    res = await categorize(client, t, {"is_business": True, "counterparty_template_id": TEMPLATE_ID})
    assert res.status_code == 200, res.text
    assert fakes.created[0]["mapping"]["dimensions"] == {"1": "KS01"}

  async def test_never_filters_an_explicit_pick(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes) -> None:
    t = await tx(session, company, user, amount=-1250, merchant_name="Telia")
    await set_settings(session, company, entity_type="aktiebolag", fiscal_year_start_month=1)
    await link_template(session, company)
    res = await categorize(client, t, {"is_business": True, "counterparty_template_id": TEMPLATE_ID, "dimensions": {"6": "P001"}})
    assert res.status_code == 200
    assert fakes.created[0]["mapping"]["dimensions"] == {"6": "P001"}

  async def test_returns_404_for_a_counterparty_template_that_is_not_an_active_template_of_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await tx(session, company, user, amount=-1250, merchant_name="Telia")
    await set_settings(session, company, entity_type="aktiebolag", fiscal_year_start_month=1)
    res = await categorize(client, t, {"is_business": True, "counterparty_template_id": TEMPLATE_ID})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "NOT_FOUND"
    assert fakes.created == []

  @pytest.mark.parametrize(
    ("amount", "sek", "template", "expected"),
    [
      # Learned on the GBP card, booked on the row's own EUR account (crm#1046).
      (-0.5, -5.48, {"counterparty_name": "wise card fee", "debit_account": "6570", "credit_account": "1934"}, ("6570", "1932")),
      # A learned transfer between two own accounts keeps its counter leg.
      (-200, -2192, {"counterparty_name": "wise transfer", "debit_account": "1934", "credit_account": "1932"}, ("1934", "1932")),
    ],
  )
  async def test_books_a_learned_template_on_the_transactions_own_currency_account_and_keeps_a_transfers_counter_leg(
    self,
    client: httpx.AsyncClient,
    session: AsyncSession,
    company: UUID,
    user: User,
    fakes: Fakes,
    amount: float,
    sek: float,
    template: dict[str, Any],
    expected: tuple[str, str],
  ) -> None:
    conn = await insert_bank_connection(session, company, user.id, status="active")
    eur = await insert_cash_account(session, company, ledger_account="1932", currency="EUR", iban="BE001", bank_connection_id=conn, source="enable_banking")
    await insert_cash_account(session, company, ledger_account="1934", currency="GBP", iban="GB002", bank_connection_id=conn, source="enable_banking")
    t = await tx(session, company, user, amount=amount, currency="EUR", amount_sek=sek, exchange_rate=10.96, merchant_name="Wise", cash_account_id=eur)
    await enskild(session, company)
    await link_template(session, company, occurrence_count=6, **template)
    res = await categorize(client, t, {"is_business": True, "counterparty_template_id": TEMPLATE_ID})
    assert res.status_code == 200, res.text
    [created] = fakes.created
    assert (created["mapping"]["debit_account"], created["mapping"]["credit_account"]) == expected


def rc_mapping(basis: str = "4535") -> dict[str, Any]:
  """A 250 kr reverse-charge purchase as the category mapping books it, its basis pair on `basis`."""
  return {
    **DEFAULT_MAPPING,
    "debit_account": "5420",
    "vat_lines": [
      {"account_number": "2645", "debit_amount": 62.5, "credit_amount": 0, "description": ""},
      {"account_number": "2614", "debit_amount": 0, "credit_amount": 62.5, "description": ""},
      {"account_number": basis, "debit_amount": 250, "credit_amount": 0, "description": ""},
      {"account_number": "4598", "debit_amount": 0, "credit_amount": 250, "description": ""},
    ],
  }


async def chart_account(session: AsyncSession, company: UUID, user: User, account: str, treatment: str | None = None) -> None:
  await insert_row(
    session,
    "chart_of_accounts",
    user_id=user.id,
    company_id=company,
    account_number=account,
    account_name="Konto",
    account_class=int(account[0]),
    account_type="expense",
    normal_balance="debit",
    is_active=True,
    default_vat_treatment=treatment,
    default_vat_rate=0.25 if treatment else None,
  )


def vat_accounts(fakes: Fakes) -> list[str]:
  return [ln["account_number"] for ln in fakes.created[0]["mapping"]["vat_lines"]]


class TestReverseChargeBox:
  REVERSE = {**EXPENSE, "vat_treatment": "reverse_charge"}

  async def setup(self, session: AsyncSession, company: UUID, user: User, fakes: Fakes, basis: str = "4535") -> UUID:
    fakes.mapping = rc_mapping(basis)
    await set_settings(session, company, entity_type="aktiebolag", fiscal_year_start_month=1)
    return await tx(session, company, user, amount=-250, merchant_name="Vercel")

  @pytest.mark.parametrize(("account", "treatment"), [("4545", None), ("6550", "import_goods")])
  async def test_refuses_an_override_that_declares_another_box_itself(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes, account: str, treatment: str | None
  ) -> None:
    t = await self.setup(session, company, user, fakes)
    await chart_account(session, company, user, account, treatment)
    res = await categorize(client, t, {**self.REVERSE, "account_override": account})
    assert res.status_code == 400
    err = res.json()["error"]
    assert err["code"] == "TX_CATEGORIZE_REVERSE_CHARGE_ACCOUNT"
    assert f"Konto {account} är beskattningsunderlaget vid import (ruta 50)" in err["message"]
    assert "utan omvänd betalningsskyldighet" in err["message"]
    assert (err["details"]["reason"], err["details"]["account_number"], err["details"]["account_box"]) == ("other_box", account, "ruta50")
    assert fakes.created == []

  async def test_books_an_own_box_account_in_its_own_box_whatever_box_the_review_body_carries(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await self.setup(session, company, user, fakes)
    await chart_account(session, company, user, "4531")
    res = await categorize(client, t, {**self.REVERSE, "reverse_charge_kind": "eu_services", "account_override": "4531"})
    assert res.status_code == 200, res.text
    assert vat_accounts(fakes) == ["2645", "2614"]

  @pytest.mark.parametrize("in_bulk", [True, False])
  async def test_a_box_chosen_for_a_selection_that_the_account_contradicts_is_refused_and_one_rows_is_the_accounts(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes, in_bulk: bool
  ) -> None:
    t = await self.setup(session, company, user, fakes, "4531")
    await chart_account(session, company, user, "5420", "reverse_charge_eu_services")
    body = {**self.REVERSE, "reverse_charge_kind": "non_eu_services", **({"in_bulk": True} if in_bulk else {})}
    res = await categorize(client, t, body)
    if not in_bulk:
      assert res.status_code == 200, res.text
      assert vat_accounts(fakes) == ["2645", "2614"]
      return
    assert res.status_code == 400
    err = res.json()["error"]
    assert err["code"] == "TX_CATEGORIZE_REVERSE_CHARGE_ACCOUNT"
    assert "Konto 5420 redovisar själv ruta 21, men den valda rutan är 22" in err["message"]
    assert (err["details"]["reason"], err["details"]["account_box"], err["details"]["requested_box"]) == ("other_kind", "ruta21", "ruta22")
    assert fakes.created == []

  async def test_posts_no_basis_pair_when_the_category_account_itself_has_a_reverse_charge_momskod(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await self.setup(session, company, user, fakes)
    await chart_account(session, company, user, "5420", "reverse_charge_eu_services")
    res = await categorize(client, t, self.REVERSE)
    assert res.status_code == 200, res.text
    assert vat_accounts(fakes) == ["2645", "2614"]

  async def test_hands_the_reverse_charge_kind_of_the_body_to_the_category_mapping(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await self.setup(session, company, user, fakes, "4531")
    res = await categorize(client, t, {**self.REVERSE, "reverse_charge_kind": "non_eu_services"})
    assert res.status_code == 200, res.text
    assert (fakes.mapping_calls[0][4], fakes.mapping_calls[0][7]) == ("reverse_charge", "non_eu_services")
    assert vat_accounts(fakes) == ["2645", "2614", "4531", "4598"]

  @pytest.mark.parametrize("kind", ["eu_goods", "eu_services", "non_eu_services"])
  async def test_hands_the_reviews_box_to_the_category_mapping_on_an_overridden_account(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes, kind: str
  ) -> None:
    t = await self.setup(session, company, user, fakes)
    fakes.mapping = {**DEFAULT_MAPPING, "debit_account": "5420", "vat_lines": []}
    await chart_account(session, company, user, "6540")
    res = await categorize(client, t, {**self.REVERSE, "account_override": "6540", "reverse_charge_kind": kind})
    assert res.status_code == 200, res.text
    assert (fakes.mapping_calls[0][4], fakes.mapping_calls[0][7]) == ("reverse_charge", kind)
    assert fakes.created[0]["mapping"]["debit_account"] == "6540"

  async def test_rejects_a_reverse_charge_kind_on_a_treatment_that_is_not_reverse_charge_with_400(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    t = await self.setup(session, company, user, fakes)
    res = await categorize(client, t, {**EXPENSE, "vat_treatment": "standard_25", "reverse_charge_kind": "non_eu_services"})
    assert res.status_code == 400
    assert fakes.mapping_calls == []
