"""Port of src/app/api/transactions/[id]/categorize/__tests__/route.test.ts (50): POST /transactions/{id}/categorize.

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
from api.bookkeeping.service import AccountsNotInChartError, BookkeepingDatabaseError, JournalEntryNotBalancedError
from api.models.user import User
from api.tests.banking.categorize_fakes import DEFAULT_MAPPING, Fakes, fakes, generate_ocr_reference, insert_row, posted_entry, set_settings, tx
from api.tests.banking.conftest import fetch_row, insert_bank_connection, insert_cash_account, insert_document, insert_inbox_item, refuse, replica
from api.tests.ledger.conftest import anonymous, insert_dimension, insert_period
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

    # Another request stamps journal_entry_id first: after the learning writes, before the CAS.
    async def lost_race() -> None:
      async with replica(session):
        await session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :id"), {"je": winner, "id": t})

    fakes.entry = {"id": str(mine)}
    fakes.on_upsert = lost_race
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

  async def test_books_a_transaction_dated_before_the_first_fiscal_year_without_minting_a_period(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    await insert_period(session, company, user.id, start=date(2026, 5, 12), end=date(2026, 12, 31))
    t = await tx(session, company, user, amount=25000, tx_date=date(2026, 3, 10), description="Insättning aktiekapital")
    await set_settings(session, company, entity_type="aktiebolag", fiscal_year_start_month=1)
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
    assert err["message_en"] == "Bookkeeping database operation failed."
    assert err["details"]["cause"] == "BOOKKEEPING_DATABASE_ERROR"
    assert await tx_row(session, t) == before
    assert (fakes.saved_rules, fakes.reversed) == ([], [])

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
    t = await tx(session, company, user, merchant_name="Sparkonto")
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


class TestReceiptsTenancy:
  """The receipts read (Accounted's RLS receipts_select): a receipt of another company never anchors its document."""

  async def test_links_the_receipt_document_of_the_company_and_never_another_companys(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, fakes: Fakes
  ) -> None:
    from api.tests.tenancy.conftest import make_company

    other = await make_company(session, user, name="Annat AB", active=False)
    foreign_doc = await insert_document(session, other, user.id)
    foreign_receipt = await insert_row(session, "receipts", user_id=user.id, company_id=other, image_url="x", document_id=foreign_doc)
    t = await tx(session, company, user, receipt_id=foreign_receipt)
    await enskild(session, company)
    assert (await categorize(client, t)).status_code == 200
    assert (await fetch_row(session, "document_attachments", foreign_doc))["journal_entry_id"] is None

    own_doc = await insert_document(session, company, user.id)
    own_receipt = await insert_row(session, "receipts", user_id=user.id, company_id=company, image_url="y", document_id=own_doc)
    t2 = await tx(session, company, user, amount=-501, receipt_id=own_receipt)
    res = await categorize(client, t2)
    assert res.status_code == 200
    assert (await fetch_row(session, "document_attachments", own_doc))["journal_entry_id"] == UUID(res.json()["journal_entry_id"])
