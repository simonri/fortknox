"""Port of src/lib/transactions/__tests__/categorize-core.service.test.ts (62 cases, each it.each counted once):
categorize_transaction, the rules every categorize door shares.

Each door used to decide these on its own: whether a dry run runs the guards, what a row a verifikat already books gets,
whether a stale pointer at a reversed verifikat blocks a new booking, how the inbox item a booking started from is
completed, and whether a reverse-charge booking may land on an invoice where the seller charged moms.

categorize_transaction is still a typed stub, ported by banking.delta.17, so the whole file is strict behind_pin on
categorize-core.ts. Rows, documents, inbox items, supplier cards, chart and learned templates are database rows. What the
TS mocked is faked on the seams that chunk is assumed to call: those of `Core`, and here (`Service`) bookkeeping's
ledger_coverage and the bank matcher in their own modules and the invoice-match intercept behind composition's
OPEN_INVOICES. Outcomes keep the TS's shape (`{ok, dryRun, preview | booked}`, or `{ok: False, code, details, message:
{sv, en}}`).
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import ledger_coverage
from api.bookkeeping.ledger_coverage import LedgerCoverage
from api.common.composition import open_invoices
from api.reconciliation import voucher_bank_link
from api.tests.banking.categorize_core_world import Core, behind_categorize_core, core, mute_propagation, race, set_settings, tx
from api.tests.banking.conftest import fetch_row, insert_document, insert_inbox_item, replica
from api.tests.banking.ingest_world import failing_statement
from api.tests.banking.match_fakes import insert_supplier
from api.tests.banking.test_categorize_core_reverse_charge_account import assert_refused
from api.tests.bookkeeping.counterparty_db import insert_template
from api.tests.ledger.conftest import insert_account, insert_entry, insert_period
from api.transactions import categorize_core as core_module
from sqlalchemy import text

pytestmark = [pytest.mark.asyncio, behind_categorize_core("categorizeTransaction, the service behind every categorize door")]
__all__ = ["core"]

BUSINESS = {"is_business": True, "category": "expense_office"}
SOFTWARE = {"is_business": True, "category": "expense_software", "vat_treatment": "reverse_charge"}
CONFIRMED = {"confirm_foreign_seller_vat": True}
SELLER_VAT = "TX_CATEGORIZE_REVERSE_CHARGE_SELLER_VAT"
BOX_UNKNOWN = "TX_CATEGORIZE_REVERSE_CHARGE_BOX_UNKNOWN"
# An agent or API door previewing a booking: a reverse charge without its box reads it off the underlag.
API: dict[str, Any] = {"on_booked": "refuse", "dry_run": True, "reverse_charge_box_param": "reverse_charge_kind"}
DRY: dict[str, Any] = {"on_booked": "refuse", "dry_run": True}

# Paid 1 250: a price of 1 033.06 and 216.94 Dutch VAT (21 %).
DUTCH = {"supplier": {"vatNumber": "NL123456789B01"}, "totals": {"total": 1250, "vatAmount": 216.94}, "invoice": {"currency": "SEK"}}
# A Swedish VAT number beside an address abroad: the seller may not be established in Sweden for the sale (ML 2023:200
# 16 kap. 4 §).
SINGAPORE = {
  "supplier": {"vatNumber": "SE502012345601", "address": "1 Example Road\nSingapore 123456\nSingapore"},
  "totals": {"total": 1250, "vatAmount": 250},
}
LUXEMBOURG = {"vatNumber": "SE502012345601", "address": "38 Example Avenue, L-1855 Luxembourg"}


def no_vat(supplier: Mapping[str, Any]) -> dict[str, Any]:
  """An underlag of the row's sum on which the seller charged no VAT."""
  return {"supplier": dict(supplier), "totals": {"total": 1250, "vatAmount": 0}}


@dataclass
class Service:
  core: Core
  covered: LedgerCoverage | None = None
  coverage_calls: list[tuple[Any, ...]] = field(default_factory=list)
  interception: dict[str, Any] | None = None
  intercept_calls: list[tuple[Any, ...]] = field(default_factory=list)
  linked: list[tuple[Any, ...]] = field(default_factory=list)

  async def row(self, **columns: Any) -> str:
    c = self.core
    values = {
      "amount": -1250,
      "amount_sek": -1250,
      "exchange_rate": 1,
      "tx_date": date(2026, 5, 12),
      "description": "KONTORSBOLAGET",
      "merchant_name": "Kontorsbolaget",
      **columns,
    }
    return await tx(c.session, c.company, c.user, **values)

  async def document(self, extracted: Mapping[str, Any]) -> UUID:
    c = self.core
    document_id = await insert_document(c.session, c.company, c.user.id)
    async with replica(c.session):
      await c.session.execute(
        text("UPDATE document_attachments SET extracted_data = CAST(:e AS jsonb) WHERE id = :id"), {"e": json.dumps(extracted), "id": document_id}
      )
    return document_id

  async def row_with(self, extracted: Mapping[str, Any], **columns: Any) -> str:
    """A bank row holding a document with this reading."""
    return await self.row(document_id=await self.document(extracted), **columns)

  async def item(self, extracted: Mapping[str, Any], *, supplier_type: str | None = None, **columns: Any) -> tuple[str, str]:
    """An inbox item with its own document (and a matched supplier card of this type): (item id, document id)."""
    c = self.core
    document_id = await self.document(extracted)
    if supplier_type:
      columns["matched_supplier_id"] = await insert_supplier(c.session, c.company, c.user.id, supplier_type=supplier_type)
    async with replica(c.session):
      item_id = await insert_inbox_item(c.session, c.company, c.user.id, document_id=document_id, extracted_data=json.dumps(extracted), **columns)
    return str(item_id), str(document_id)

  async def template(self, **fields: Any) -> dict[str, str]:
    values = {"counterparty_name": f"Motpart {uuid4()}", "counterparty_aliases": [], "debit_account": "5420", "credit_account": "1930", **fields}
    return {"counterparty_template_id": str((await insert_template(self.core.session, self.core.company, **values))["id"])}

  async def call(self, input_: Mapping[str, Any], tx_id: str | None = None, **options: Any) -> dict[str, Any]:
    """The service at the dashboard's door unless `options` say otherwise."""
    c = self.core
    return await categorize(c, tx_id or await self.row(), input_, **{"on_booked": "update_flags", **options})

  async def refused_everywhere(self, extracted: Mapping[str, Any], input_: Mapping[str, Any], code: str, **details: Any) -> None:
    """Refused in the preview and in the booking, which posts nothing."""
    for options in (DRY, {"on_booked": "refuse"}):
      message = assert_refused(await self.call(input_, await self.row_with(extracted), **options), code, **details)
      assert "omvänd skattskyldighet" in message["sv"]
    assert self.core.created == []

  def checks(self) -> list[dict[str, Any]]:
    """The checks the last decision was recorded with."""
    _snapshot, (decision,), _user_id = self.core.recorded[-1]
    return list(decision["checks"])


async def categorize(c: Core, tx_id: str, input_: Mapping[str, Any], **options: Any) -> dict[str, Any]:
  return await core_module.categorize_transaction(c.session, c.user.id, c.company, tx_id, input_, **options)


@pytest_asyncio.fixture
async def door(core: Core, monkeypatch: pytest.MonkeyPatch) -> Service:
  s = Service(core)
  mute_propagation(monkeypatch, core)
  core.period_lock = {"locked": False}

  async def coverage(_session: Any, *args: Any) -> LedgerCoverage | None:
    s.coverage_calls.append(args)
    return s.covered

  async def intercept(_session: Any, *args: Any) -> dict[str, Any] | None:
    s.intercept_calls.append(args)
    return s.interception

  async def link_other(_session: Any, *args: Any) -> dict[str, int]:
    s.linked.append(args)
    return {"linked": 0, "suggested": 0}

  monkeypatch.setattr(ledger_coverage, "ledger_coverage", coverage)
  invoices = replace(open_invoices.OPEN_INVOICES, find_categorize_interception=intercept)
  monkeypatch.setattr(open_invoices, "OPEN_INVOICES", invoices)
  monkeypatch.setattr(core_module, "OPEN_INVOICES", invoices, raising=False)
  monkeypatch.setattr(voucher_bank_link, "link_other_account_rows", link_other)
  monkeypatch.setattr(core_module, "link_other_account_rows", link_other, raising=False)
  await set_settings(core.session, core.company, entity_type="aktiebolag", fiscal_year_start_month=1, vat_registered=True)
  await insert_period(core.session, core.company, core.user.id)
  return s


def preview(outcome: Mapping[str, Any]) -> dict[str, Any]:
  assert (outcome["ok"], outcome.get("dryRun")) == (True, True), outcome
  return dict(outcome["preview"])


def lines(outcome: Mapping[str, Any]) -> list[tuple[str, float, float]]:
  return [(line["account_number"], float(line["debit_amount"]), float(line["credit_amount"])) for line in preview(outcome)["lines"]]


def accounts(outcome: Mapping[str, Any]) -> list[str]:
  return [account for account, _, _ in lines(outcome)]


def booked(outcome: Mapping[str, Any]) -> dict[str, Any]:
  assert (outcome["ok"], outcome.get("dryRun")) == (True, False), outcome
  return dict(outcome["booked"])


async def period_count(c: Core) -> int:
  """The company's räkenskapsår, the faked engine's own 2020 left out."""
  sql = "SELECT count(*) FROM fiscal_periods WHERE company_id = :c AND period_start > '2020-12-31'"
  return int((await c.session.execute(text(sql), {"c": c.company})).scalar_one())


class TestDryRun:
  async def test_answers_with_the_lines_the_booking_posts_and_writes_nothing(self, door: Service) -> None:
    tx_id = await door.row()
    before = await fetch_row(door.core.session, "transactions", UUID(tx_id))

    outcome = await door.call(BUSINESS, tx_id, dry_run=True)

    assert preview(outcome)["would_create_journal_entry"] is True
    posted = lines(outcome)
    assert round(sum(debit for _, debit, _ in posted), 2) == round(sum(credit for _, _, credit in posted), 2)
    assert ("1930", 0, 1250) in posted
    assert door.core.created == []
    assert await fetch_row(door.core.session, "transactions", UUID(tx_id)) == before
    assert await period_count(door.core) == 1

  # crm#1962: the preview shows the document the row holds; it says whether that document's total is the row's sum.
  @pytest.mark.parametrize(
    ("extracted", "matches"),
    [
      pytest.param({"totals": {"total": 1250}, "invoice": {"currency": "SEK"}}, True, id="the row's own sum"),
      pytest.param({"totals": {"total": 1280}, "invoice": {"currency": "SEK"}}, False, id="another sum in the same currency"),
      pytest.param({"totals": {"total": 1250}}, True, id="no currency read, taken as kronor"),
      pytest.param({"totals": {"total": 110}, "invoice": {"currency": "EUR"}}, None, id="another currency"),
      pytest.param({"totals": {}, "invoice": {"currency": "SEK"}}, None, id="no total"),
    ],
  )
  async def test_says_whether_the_rows_underlag_shows_its_sum(self, door: Service, extracted: dict[str, Any], matches: bool | None) -> None:
    document_id = await door.document(extracted)
    underlag = preview(await door.call(BUSINESS, await door.row(document_id=document_id), dry_run=True))["underlag"]
    assert (str(underlag["document_id"]), underlag["matches_row_amount"]) == (str(document_id), matches)

  async def test_refuses_a_stripe_feed_row_on_a_day_the_ledger_already_covers_in_the_dry_run_too(self, door: Service) -> None:
    door.covered = LedgerCoverage(through="2026-05-12", source="migrated_ledger")
    tx_id = await door.row(import_source="stripe")

    outcome = await door.call(BUSINESS, tx_id, dry_run=True)

    # The day and what holds it reach the person and the agent (crm#1901).
    message = assert_refused(outcome, "TX_CATEGORIZE_LEDGER_DAY_COVERED", covered_through="2026-05-12", settlement_account="1930", covered_by="migrated_ledger")
    assert "Bokföringen du importerade från ditt förra program når till och med 2026-05-12" in message["sv"]
    assert "Det gäller den här raden." in message["sv"]
    assert "reaches 2026-05-12 (its last imported verifikat, on any account)" in message["en"]
    assert [(str(company), ledgers, day) for company, ledgers, day in door.coverage_calls] == [(str(door.core.company), ["1930"], "2026-05-12")]
    assert door.core.created == []
    assert (await fetch_row(door.core.session, "transactions", UUID(tx_id)))["category"] == "uncategorized"

  async def test_never_reads_coverage_for_a_bank_row(self, door: Service) -> None:
    # A manual verifikat on 1930 says nothing about which days are booked.
    door.covered = LedgerCoverage(through="2026-12-31", source="manual_voucher")
    assert (await door.call(BUSINESS, dry_run=True))["ok"] is True
    assert door.coverage_calls == []

  async def test_runs_the_period_lock_and_the_invoice_match_intercept_like_the_booking(self, door: Service) -> None:
    door.core.period_lock = {"locked": True, "reason": "period_locked_at_set", "fiscal_period_id": "fp-1"}
    assert_refused(await door.call(BUSINESS, dry_run=True), "PERIOD_LOCKED", reason="period_locked_at_set")

    door.core.period_lock = {"locked": False}
    door.interception = {"code": "TX_CATEGORIZE_SUGGEST_SI_MATCH", "details": {"candidates": []}}
    assert_refused(await door.call(BUSINESS, dry_run=True), "TX_CATEGORIZE_SUGGEST_SI_MATCH")

  async def test_creates_no_year_for_a_booking_the_lock_refuses(self, door: Service) -> None:
    door.core.period_lock = {"locked": True, "reason": "company_lock_date_covers"}
    # A date no räkenskapsår covers.
    outcome = await door.call(BUSINESS, await door.row(tx_date=date(2027, 5, 12)))
    assert_refused(outcome, "PERIOD_LOCKED", reason="company_lock_date_covers")
    assert await period_count(door.core) == 1

  async def test_hands_the_invoice_match_intercept_the_row_the_mappings_accounts_and_the_override(self, door: Service) -> None:
    candidates = [{"supplier_invoice_id": "si-1"}]
    door.interception = {"code": "TX_CATEGORIZE_SUGGEST_SI_MATCH", "details": {"candidates": candidates}}
    tx_id = await door.row()

    outcome = await door.call({**BUSINESS, "confirm_no_match": False}, tx_id, dry_run=True)

    assert_refused(outcome, "TX_CATEGORIZE_SUGGEST_SI_MATCH", candidates=candidates)
    ((company_id, handed, log),) = door.intercept_calls
    assert str(company_id) == str(door.core.company)
    transaction = handed["transaction"]
    assert (str(transaction["id"]), float(transaction["amount"]), transaction["merchant_name"]) == (tx_id, -1250, "Kontorsbolaget")
    assert {key: value for key, value in handed.items() if key != "transaction"} == {
      "debitAccount": "6110",
      "creditAccount": "1930",
      "isBusiness": True,
      "confirmNoMatch": False,
    }
    assert callable(log.warning)

  async def test_leaves_the_invoice_match_intercept_to_the_doors_that_keep_it(self, door: Service) -> None:
    door.interception = {"code": "TX_CATEGORIZE_SUGGEST_SI_MATCH", "details": {"candidates": []}}
    assert (await door.call(BUSINESS, **DRY, invoice_match_intercept=False))["ok"] is True
    assert door.intercept_calls == []


async def row_on_verifikat(door: Service, status: str) -> tuple[str, str]:
  """A bank row whose pointer names a verifikat in this status: (row id, verifikat id)."""
  c = door.core
  period = (await c.session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c AND period_start = '2026-01-01'"), {"c": c.company})).scalar_one()
  entry, _ = await insert_entry(c.session, c.company, c.user.id, period, [("6110", 1250, 0), ("1930", 0, 1250)], entry_date=date(2026, 5, 12))
  if status != "posted":
    async with replica(c.session):
      await c.session.execute(text("UPDATE journal_entries SET status = :s WHERE id = :id"), {"s": status, "id": entry})
  return await door.row(journal_entry_id=entry), str(entry)


class TestARowAVerifikatAlreadyBooks:
  async def test_updates_the_flags_only_on_the_dashboard_and_v1_doors(self, door: Service) -> None:
    tx_id, entry = await row_on_verifikat(door, "posted")
    before = await fetch_row(door.core.session, "transactions", UUID(tx_id))

    result = booked(await door.call(BUSINESS, tx_id))

    assert (result["journal_entry_created"], str(result["journal_entry_id"]), result["already_had_journal_entry"]) == (False, entry, True)
    after = await fetch_row(door.core.session, "transactions", UUID(tx_id))
    flags = {"is_business": True, "category": "expense_office", "is_ignored": False}
    assert {k: v for k, v in after.items() if k != "updated_at"} == {**{k: v for k, v in before.items() if k != "updated_at"}, **flags}
    assert door.core.created == []

  async def test_refuses_on_the_approval_doors_which_must_not_report_a_booking_that_did_not_happen(self, door: Service) -> None:
    tx_id, entry = await row_on_verifikat(door, "posted")
    before = await fetch_row(door.core.session, "transactions", UUID(tx_id))
    outcome = await door.call(BUSINESS, tx_id, on_booked="refuse")
    assert_refused(outcome, "TRANSACTION_ALREADY_CATEGORIZED", journal_entry_id=entry, via="pointer")
    assert await fetch_row(door.core.session, "transactions", UUID(tx_id)) == before

  async def test_books_a_row_whose_pointer_names_a_reversed_verifikat_compare_and_set_on_that_pointer(
    self, door: Service, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    tx_id, _ = await row_on_verifikat(door, "reversed")
    result = booked(await door.call(BUSINESS, tx_id))
    assert (result["journal_entry_created"], result["journal_entry_id"]) == (True, door.core.journal_entry_ids[0])
    assert str((await fetch_row(door.core.session, "transactions", UUID(tx_id)))["journal_entry_id"]) == door.core.journal_entry_ids[0]

    # A pointer somebody else moved meanwhile is not the one compared with.
    contested, _ = await row_on_verifikat(door, "reversed")
    winner = await race(door.core, monkeypatch, contested)
    assert_refused(await door.call(BUSINESS, contested), "TX_CATEGORIZE_RACE")
    assert (await fetch_row(door.core.session, "transactions", UUID(contested)))["journal_entry_id"] == winner


class TestAfterTheBooking:
  async def test_matches_the_inbox_item_the_booking_started_from_then_propagates_its_underlag(self, door: Service) -> None:
    c = door.core
    item_id, _ = await door.item({})
    # Only an item nothing has consumed yet joins the row.
    consumed = [(await door.item({}, **{column: uuid4()}))[0] for column in ("created_journal_entry_id", "created_supplier_invoice_id")]
    tx_id = await door.row()

    assert (await door.call({**BUSINESS, "inbox_item_id": item_id}, tx_id))["ok"] is True

    assert str((await fetch_row(c.session, "invoice_inbox_items", UUID(item_id)))["matched_transaction_id"]) == tx_id
    assert c.propagated is not None
    assert [tuple(map(str, args)) for args in c.propagated] == [(str(c.company), tx_id, c.journal_entry_ids[0])]
    for other in consumed:
      assert (await door.call({**BUSINESS, "inbox_item_id": other}))["ok"] is True
      assert (await fetch_row(c.session, "invoice_inbox_items", UUID(other)))["matched_transaction_id"] is None

  async def test_asks_the_bank_matcher_about_the_verifikats_other_bank_fed_accounts_the_rows_own_left_out(self, door: Service) -> None:
    c = door.core
    assert (await door.call(BUSINESS))["ok"] is True
    ((company_id, user_id, voucher, own_ledgers, _log),) = door.linked
    assert (str(company_id), str(user_id), list(own_ledgers)) == (str(c.company), str(c.user.id), ["1930"])
    assert (str(voucher["journal_entry_id"]), voucher["lines"]) == (c.journal_entry_ids[0], [])

  async def test_asks_nothing_for_a_booking_that_lost_its_write(self, door: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    tx_id = await door.row()
    await race(door.core, monkeypatch, tx_id)
    assert_refused(await door.call(BUSINESS, tx_id), "TX_CATEGORIZE_RACE")
    assert door.linked == []

  async def test_learns_the_merchant_rule_only_from_a_booking_that_won_its_write(self, door: Service, monkeypatch: pytest.MonkeyPatch) -> None:
    assert (await door.call(BUSINESS))["ok"] is True
    assert len(door.core.rules) == 1

    tx_id = await door.row()
    await race(door.core, monkeypatch, tx_id)
    assert_refused(await door.call(BUSINESS, tx_id), "TX_CATEGORIZE_RACE")
    assert len(door.core.rules) == 1

  async def test_names_the_counterpart_template_the_row_was_booked_on_to_the_learner(self, door: Service) -> None:
    # accounted#36.
    c = door.core
    by = await door.template(debit_account="5410", vat_treatment=None, vat_account=None)
    tx_id = await door.row()

    assert (await door.call({"is_business": True, **by}, tx_id))["ok"] is True

    ((company_id, transaction, mapping, source),) = c.upserts
    assert (str(company_id), str(transaction["id"]), mapping["debit_account"], source) == (str(c.company), tx_id, "5410", "user_approved")
    # The company's registration rides along: a booking without moms corrects a rated template only for a
    # VAT-registered company.
    assert c.upsert_options == [{"booked_on_template_id": by["counterparty_template_id"], "vat_registered": True}]

  async def test_refuses_to_book_a_template_whose_moms_is_unknown_as_the_template(self, door: Service) -> None:
    # Its replay has no moms line for it.
    by = await door.template(debit_account="5410", vat_treatment="unknown", vat_account="2641")
    assert_refused(await door.call({"is_business": True, **by}), "TX_CATEGORIZE_TEMPLATE_VAT_UNKNOWN")
    assert door.core.created == []

  async def test_names_no_template_to_the_learner_for_a_category_booking(self, door: Service) -> None:
    assert (await door.call(BUSINESS))["ok"] is True
    (options,) = door.core.upsert_options
    assert (options.get("booked_on_template_id"), options["vat_registered"]) == (None, True)


class TestRefusalsEveryDoorShares:
  async def test_refuses_reverse_charge_when_the_pinned_underlag_shows_the_seller_charged_moms(self, door: Service) -> None:
    document_id = await door.document({"totals": {"total": 1250, "vatAmount": 250}, "invoice": {"currency": "EUR"}})
    outcome = await door.call({**BUSINESS, "vat_treatment": "reverse_charge"}, await door.row(document_id=document_id), on_booked="refuse")
    assert_refused(outcome, SELLER_VAT, document_id=str(document_id), seller_vat_amount=250)
    assert door.core.created == []

  async def test_refuses_an_account_override_on_a_private_marking(self, door: Service) -> None:
    outcome = await door.call({"is_business": False, "account_override": "4020"})
    assert_refused(outcome, "VALIDATION_ERROR", field="account_override")
    assert door.core.created == []


class TestReverseChargeOnAnUnderlagThatShowsTheSellersVat:
  """crm#1765: foreign VAT the seller charged in error. The law is cited on FOREIGN_SELLER_VAT_FLAG in
  lib/vat/reverse-charge-box.ts."""

  async def test_names_the_flag_and_what_it_states_when_it_refuses(self, door: Service) -> None:
    outcome = await door.call(SOFTWARE, await door.row_with(DUTCH), **DRY)
    message = assert_refused(outcome, SELLER_VAT, reason="not_confirmed", confirm_with="confirm_foreign_seller_vat")
    assert "confirm_foreign_seller_vat=true" in message["sv"]
    assert "hela det betalda beloppet" in message["sv"]
    assert "confirm_foreign_seller_vat=true" in message["en"]

  @pytest.mark.parametrize(("kind", "basis_account"), [("eu_services", "4535"), ("non_eu_services", "4531"), ("eu_goods", "4515")])
  async def test_with_the_flag_books_the_whole_amount_paid_as_cost_and_basis(self, door: Service, kind: str, basis_account: str) -> None:
    outcome = await door.call({**SOFTWARE, **CONFIRMED, "reverse_charge_kind": kind}, await door.row_with(DUTCH), **DRY)
    # The seller's VAT is never debiterad ingående moms: no 2641 among these.
    assert sorted(lines(outcome)) == sorted(
      [
        # The cost is everything the seller was paid, the foreign VAT included.
        ("5420", 1250, 0),
        ("1930", 0, 1250),
        # Fiktiv moms on the same basis: 25 % of 1 250.
        ("2645", 312.5, 0),
        ("2614", 0, 312.5),
        (basis_account, 1250, 0),
        ("4598", 0, 1250),
      ]
    )
    assert preview(outcome)["underlag"]["foreign_seller_vat"] == {"could_be_swedish_vat": False}

  async def test_says_when_the_charge_is_25_percent_of_the_price_and_the_document_cannot_tell_whose_vat_it_is(self, door: Service) -> None:
    texas = {"supplier": {"address": "1 Main St, Austin, Texas 78701, United States"}, "totals": {"total": 1250, "vatAmount": 250}}
    outcome = await door.call({**SOFTWARE, **CONFIRMED, "reverse_charge_kind": "non_eu_services"}, await door.row_with(texas), **DRY)
    assert preview(outcome)["underlag"]["foreign_seller_vat"] == {"could_be_swedish_vat": True}

  async def test_refuses_a_swedish_sellers_vat_whatever_the_caller_states(self, door: Service) -> None:
    swedish = {"supplier": {"vatNumber": "SE556677889901"}, "totals": {"total": 1250, "vatAmount": 250}}
    outcome = await door.call({**SOFTWARE, **CONFIRMED, "reverse_charge_kind": "eu_services"}, await door.row_with(swedish), **DRY)
    message = assert_refused(outcome, SELLER_VAT, reason="seller_vat_swedish")
    assert "confirm_with" not in outcome["details"]
    assert "svensk moms" in message["sv"]

  async def test_asks_about_a_swedish_vat_number_beside_an_address_abroad_naming_the_country(self, door: Service) -> None:
    # Instead of refusing it as Swedish.
    outcome = await door.call(SOFTWARE, await door.row_with(SINGAPORE), **DRY)
    message = assert_refused(outcome, SELLER_VAT, reason="not_confirmed", confirm_with="confirm_foreign_seller_vat", address_country="SG")
    assert "svenskt momsnummer men adressen på underlaget är i Singapore" in message["sv"]
    assert "not established in Sweden" in message["en"]

  async def test_with_the_flag_books_it_in_the_addresss_box_the_charge_never_deducted_and_tells_the_approver(self, door: Service) -> None:
    outcome = await door.call({**SOFTWARE, **CONFIRMED}, await door.row_with(SINGAPORE), **API)
    # Singapore is outside the EU: ruta 22 (4531).
    assert {("5420", 1250, 0), ("2645", 312.5, 0), ("2614", 0, 312.5), ("4531", 1250, 0), ("4598", 0, 1250)} <= set(lines(outcome))
    assert "2641" not in accounts(outcome)
    assert preview(outcome)["underlag"]["foreign_seller_vat"] == {"could_be_swedish_vat": False, "address_country": "SG"}

  async def test_never_takes_the_sellers_vat_as_a_deduction(self, door: Service) -> None:
    # vat_amount stays refused with reverse charge.
    input_ = {**SOFTWARE, **CONFIRMED, "reverse_charge_kind": "eu_services", "vat_amount": 216.94}
    assert_refused(await door.call(input_, await door.row_with(DUTCH), **DRY), "TX_CATEGORIZE_INVALID_VAT_AMOUNT")

  async def test_books_it_live_and_records_the_statement_as_a_warned_check(self, door: Service) -> None:
    outcome = await door.call({**SOFTWARE, **CONFIRMED, "reverse_charge_kind": "eu_services"}, await door.row_with(DUTCH), on_booked="refuse")
    assert outcome["ok"] is True
    assert len(door.core.created) == 1
    assert {"id": "reverse_charge_seller_vat", "result": "warn", "detail": "confirm_foreign_seller_vat"} in door.checks()


STATED = {"is_business": True, "vat_treatment": "reverse_charge", **CONFIRMED}
AT_RATE = {"vat_treatment": "standard_25", "vat_account": "2641"}


def cost(account: str, ratio: float) -> dict[str, Any]:
  return {"account": account, "type": "business", "side": "debit", "ratio": ratio}


MOMS_25 = {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25}
BASIS_PAIR = [cost("4535", 1), {"account": "4598", "type": "business", "side": "credit", "ratio": 1}]
NO_MOMS: dict[str, Any] = {"vat_treatment": None, "vat_account": None}


class TestReverseChargeStatedWithATemplateThatBooksItsOwnMoms:
  """A template books its own moms: a reverse charge stated beside one at a rate would deduct the seller's VAT the flag
  says is foreign."""

  async def test_refuses_a_catalog_template_at_25_percent_in_the_preview_and_the_booking(self, door: Service) -> None:
    by = {"template_id": "it_saas_subscription"}
    await door.refused_everywhere(DUTCH, {**STATED, **by}, "VALIDATION_ERROR", field="vat_treatment", **by)

  async def test_refuses_a_counterpart_template_at_25_percent_in_the_preview_and_the_booking(self, door: Service) -> None:
    by = await door.template(**AT_RATE)
    await door.refused_everywhere(DUTCH, {**STATED, **by}, "VALIDATION_ERROR", field="vat_treatment", **by)

  # A pattern replays its lines, not its field: 25 % moms in it is deducted however the field or a basis pair beside it
  # reads.
  @pytest.mark.parametrize(
    "learned",
    [
      pytest.param({**NO_MOMS, "line_pattern": [cost("5420", 0.6), cost("6540", 0.4)]}, id="a pattern without a basis pair or moms"),
      pytest.param(
        {"vat_treatment": "reverse_charge", "vat_account": "2645", "line_pattern": [cost("5420", 0.8), cost("6540", 0.2)]},
        id="a pattern without a basis pair or moms whose field says reverse charge",
      ),
      pytest.param({**NO_MOMS, "line_pattern": None}, id="a pair without moms"),
      pytest.param(
        {"vat_treatment": "reverse_charge", "vat_account": None, "line_pattern": [cost("5420", 1), MOMS_25]},
        id="a pattern at 25 % whose field says reverse charge",
      ),
      pytest.param({**NO_MOMS, "line_pattern": [cost("5420", 1), *BASIS_PAIR, MOMS_25]}, id="a pattern with a basis pair beside 25 % moms"),
    ],
  )
  async def test_refuses_a_learned_template_in_the_preview_and_the_booking(self, door: Service, learned: dict[str, Any]) -> None:
    by = await door.template(**learned)
    await door.refused_everywhere(DUTCH, {**STATED, **by}, "VALIDATION_ERROR", field="vat_treatment", **by)

  async def test_refuses_it_without_the_flag_when_the_underlag_shows_no_vat(self, door: Service) -> None:
    input_ = {"is_business": True, "template_id": "it_saas_subscription", "vat_treatment": "reverse_charge"}
    outcome = await door.call(input_, await door.row_with({"totals": {"total": 1250}}), **DRY)
    assert_refused(outcome, "VALIDATION_ERROR", field="vat_treatment")

  async def test_books_a_reverse_charge_template_as_reverse_charge_nothing_deducted(self, door: Service) -> None:
    outcome = await door.call({**STATED, "template_id": "it_saas_eu"}, await door.row_with(DUTCH), **DRY)
    assert {"2645", "2614"} <= set(accounts(outcome))
    assert "2641" not in accounts(outcome)

  async def test_books_a_reverse_charge_sale_which_carries_no_moms_lines(self, door: Service) -> None:
    # It rightly books no fiktiv moms: the treatment is compared, not the lines.
    input_ = {"is_business": True, "template_id": "revenue_eu_services", "vat_treatment": "reverse_charge"}
    outcome = await door.call(input_, await door.row(amount=1250, amount_sek=1250), **DRY)
    assert "2611" not in accounts(outcome)

  # A learned sale at a rate would charge output VAT on a sale stated as reverse charge. One without moms is refused
  # too, sale or refund, though the category path books the same lines on money in: one rule for every direction, and a
  # refusal books nothing.
  @pytest.mark.parametrize(
    "learned",
    [
      pytest.param({"vat_treatment": "standard_25", "vat_account": "2611", "credit_account": "3308"}, id="a sale at 25 %"),
      pytest.param({**NO_MOMS, "credit_account": "3308"}, id="a sale without moms"),
      pytest.param({**NO_MOMS, "credit_account": "5420"}, id="a refund of a purchase without moms"),
    ],
  )
  async def test_refuses_a_learned_template_beside_a_stated_reverse_charge_on_money_in(self, door: Service, learned: dict[str, Any]) -> None:
    by = await door.template(**{"debit_account": "1930", "line_pattern": None, **learned})
    outcome = await door.call({"is_business": True, "vat_treatment": "reverse_charge", **by}, await door.row(amount=1250, amount_sek=1250), **DRY)
    assert_refused(outcome, "VALIDATION_ERROR", field="vat_treatment", **by)

  @pytest.mark.parametrize(
    "learned",
    [
      pytest.param({"vat_treatment": "reverse_charge", "vat_account": "2645", "line_pattern": None}, id="a learned reverse-charge pair"),
      pytest.param({**NO_MOMS, "line_pattern": [cost("5420", 1), *BASIS_PAIR]}, id="a learned pattern with a basis pair"),
    ],
  )
  async def test_books_a_counterpart_template_that_is_reverse_charge(self, door: Service, learned: dict[str, Any]) -> None:
    outcome = await door.call({**STATED, **await door.template(**learned)}, await door.row_with(DUTCH), **DRY)
    assert {"2645", "2614"} <= set(accounts(outcome))
    assert "2641" not in accounts(outcome)

  async def test_books_the_template_as_it_is_when_no_treatment_is_stated(self, door: Service) -> None:
    outcome = await door.call({"is_business": True, **await door.template(**AT_RATE)}, await door.row_with(DUTCH), **DRY)
    assert "2641" in accounts(outcome)


EQUIPMENT = {**SOFTWARE, "category": "expense_equipment"}


class TestTheReverseChargeBoxAtAnAgentOrApiDoor:
  """#94: a reverse charge sent without its box at an agent or API door takes the box its underlag's seller and the
  category give, as the bulk doors do, and is refused when they cannot tell it. The dashboard shows the box it books and
  keeps the EU-services default."""

  async def test_dashboard_keeps_the_eu_services_default_the_review_shows(self, door: Service) -> None:
    assert "4535" in accounts(await door.call(SOFTWARE, **DRY))

  async def test_refuses_when_no_underlag_names_the_seller_country_naming_the_doors_parameter(self, door: Service) -> None:
    message = assert_refused(await door.call(SOFTWARE, **API), BOX_UNKNOWN, reason="seller_country_unknown", parameter="reverse_charge_kind")
    asked = message["sv"].split("reverse_charge_kind ", 1)[1]
    assert '"non_eu_services" (tjänst från ett land utanför EU, ruta 22)' in asked

  async def test_books_a_us_seller_on_the_pinned_underlag_in_ruta_22_not_21(self, door: Service) -> None:
    seller = {"address": "548 Market St, San Francisco, California 94104, United States"}
    outcome = await door.call(SOFTWARE, await door.row_with(no_vat(seller)), **API)
    assert "4531" in accounts(outcome) and "4535" not in accounts(outcome)
    assert preview(outcome)["reverse_charge_kind"] == "non_eu_services"

  async def test_reads_the_inbox_item_the_booking_started_from_when_the_row_has_no_document(self, door: Service) -> None:
    item_id, _ = await door.item({"supplier": {"vatNumber": "IE3668997OH"}})
    outcome = await door.call({**SOFTWARE, "inbox_item_id": item_id}, **API)
    assert "4535" in accounts(outcome)
    assert preview(outcome)["reverse_charge_kind"] == "eu_services"

  # A Swedish VAT number beside an address abroad: the flag's statement (a seller not established in Sweden for the sale
  # of a service) boxes a service only, and only on the document whose refusal asked for it.

  async def test_leaves_goods_from_a_swedish_vat_number_with_an_address_abroad_for_the_caller_to_box(self, door: Service) -> None:
    outcome = await door.call({**EQUIPMENT, **CONFIRMED}, await door.row_with(no_vat(LUXEMBOURG)), **API)
    assert_refused(outcome, BOX_UNKNOWN, reason="goods_under_swedish_vat_number")

  async def test_boxes_a_confirmed_service_from_a_swedish_vat_number_with_an_address_abroad_by_the_address(self, door: Service) -> None:
    outcome = await door.call({**SOFTWARE, **CONFIRMED}, await door.row_with(no_vat(LUXEMBOURG)), **API)
    assert "4535" in accounts(outcome)
    assert preview(outcome)["reverse_charge_kind"] == "eu_services"

  async def test_asks_for_the_purchase_kind_when_a_confirmed_category_says_neither_goods_nor_service(self, door: Service) -> None:
    # Not for the seller's country.
    outcome = await door.call({**SOFTWARE, **CONFIRMED, "category": "expense_office"}, await door.row_with(no_vat(LUXEMBOURG)), **API)
    assert_refused(outcome, BOX_UNKNOWN, reason="purchase_kind_unknown")

  # The inbox item the booking started from is the underlag the booking anchors when the row has no document: it is read
  # as a pinned one is.

  async def test_boxes_a_confirmed_service_on_the_inbox_items_underlag_by_its_address(self, door: Service) -> None:
    item_id, _ = await door.item({"supplier": LUXEMBOURG})
    outcome = await door.call({**SOFTWARE, **CONFIRMED, "inbox_item_id": item_id}, **API)
    assert "4535" in accounts(outcome)
    assert preview(outcome)["reverse_charge_kind"] == "eu_services"

  async def test_refuses_a_reverse_charge_on_the_inbox_items_underlag_where_the_seller_charged_vat(self, door: Service) -> None:
    # Whatever the supplier card says.
    item_id, document_id = await door.item(SINGAPORE, supplier_type="non_eu_business")
    outcome = await door.call({**SOFTWARE, "inbox_item_id": item_id}, **API)
    assert_refused(outcome, SELLER_VAT, document_id=document_id, reason="not_confirmed", confirm_with="confirm_foreign_seller_vat", address_country="SG")
    dutch, _ = await door.item({k: DUTCH[k] for k in ("supplier", "totals")})
    at_the_dashboard = await door.call({**SOFTWARE, "inbox_item_id": dutch}, **DRY)
    assert_refused(at_the_dashboard, SELLER_VAT, reason="not_confirmed")

  async def test_checks_the_inbox_items_matched_to_the_row_when_the_caller_names_none(self, door: Service) -> None:
    # As the agent door sends it. Only this row's unbooked items are read.
    tx_id, other = await door.row(), await door.row()
    for columns in (
      {"matched_transaction_id": UUID(other)},
      {"matched_transaction_id": UUID(tx_id), "created_journal_entry_id": uuid4()},
      {"matched_transaction_id": UUID(tx_id), "created_supplier_invoice_id": uuid4()},
    ):
      await door.item(DUTCH, **columns)
    assert_refused(await door.call(SOFTWARE, tx_id, **API), BOX_UNKNOWN, reason="seller_country_unknown")

    _, document_id = await door.item(DUTCH, matched_transaction_id=UUID(tx_id))
    assert_refused(await door.call(SOFTWARE, tx_id, **API), SELLER_VAT, document_id=document_id, reason="not_confirmed")

  async def test_refuses_a_reverse_charge_when_the_underlag_cannot_be_read_never_taking_it_for_none(self, door: Service) -> None:
    # The caller names no item, so the read that fails is the one of the items matched to the row.
    tx_id = await door.row()
    input_ = {**SOFTWARE, "reverse_charge_kind": "eu_services"}
    async with failing_statement(door.core.session, "invoice_inbox_items", "timeout"):
      outcome = await door.call(input_, tx_id, on_booked="refuse", reverse_charge_box_param="reverse_charge_kind")
    assert_refused(outcome, "INTERNAL_ERROR")
    assert door.core.created == []

  async def test_checks_the_inbox_items_document_beside_the_rows_own_since_the_booking_anchors_both(self, door: Service) -> None:
    item_id, document_id = await door.item(DUTCH)
    outcome = await door.call({**SOFTWARE, "inbox_item_id": item_id}, await door.row_with(no_vat({"vatNumber": "IE3668997OH"})), **API)
    assert_refused(outcome, SELLER_VAT, document_id=document_id, reason="not_confirmed")

  async def test_reads_the_charge_off_the_vat_breakdown_when_the_total_states_none_as_the_bulk_door_does(self, door: Service) -> None:
    reading = {"supplier": DUTCH["supplier"], "totals": {"total": 1250}, "vatBreakdown": [{"rate": 21, "amount": 216.94}]}
    item_id, document_id = await door.item(reading)
    outcome = await door.call({**SOFTWARE, "inbox_item_id": item_id}, **API)
    assert_refused(outcome, SELLER_VAT, document_id=document_id, seller_vat_amount=216.94, reason="not_confirmed")

  async def test_with_the_flag_books_the_inbox_items_purchase_in_the_addresss_box_and_tells_the_approver(self, door: Service) -> None:
    item_id, document_id = await door.item(SINGAPORE)
    outcome = await door.call({**SOFTWARE, **CONFIRMED, "inbox_item_id": item_id}, **API)
    assert "4531" in accounts(outcome) and "2641" not in accounts(outcome)
    underlag = preview(outcome)["underlag"]
    assert (str(underlag["document_id"]), underlag["foreign_seller_vat"]) == (document_id, {"could_be_swedish_vat": False, "address_country": "SG"})

  async def test_lets_no_supplier_card_box_goods_from_a_swedish_vat_number_with_an_address_abroad(self, door: Service) -> None:
    # A card of type eu_business says where the seller is, not that the goods were sent here from another member state
    # (ruta 20). On either underlag, flag or not.
    for on_the_row in (True, False):
      for confirm in (True, False):
        # The row's own document has the number and the item reads nothing, or the item has it and the row no document.
        tx_id = await door.row_with(no_vat(LUXEMBOURG)) if on_the_row else await door.row()
        item_id, _ = await door.item({} if on_the_row else {"supplier": LUXEMBOURG}, supplier_type="eu_business")
        outcome = await door.call({**EQUIPMENT, "inbox_item_id": item_id, "confirm_foreign_seller_vat": confirm}, tx_id, **API)
        message = assert_refused(outcome, BOX_UNKNOWN, reason="goods_under_swedish_vat_number", parameter="reverse_charge_kind")
        assert "ruta 23" in message["sv"]

  async def test_leaves_goods_unboxed_when_any_underlag_matched_to_the_row_shows_a_swedish_vat_number_abroad(self, door: Service) -> None:
    german, abroad = no_vat({"vatNumber": "DE123456789"}), no_vat(LUXEMBOURG)
    # The items matched to the row in both orders, as the agent door sends it; then the row's own document names a German
    # seller and an item matched to the row has the number.
    for row_document, matched in ((None, (german, abroad)), (None, (abroad, german)), (german, (abroad,))):
      tx_id = await door.row_with(row_document) if row_document else await door.row()
      for reading in matched:
        await door.item(reading, matched_transaction_id=UUID(tx_id))
      outcome = await door.call(EQUIPMENT, tx_id, **API)
      assert_refused(outcome, BOX_UNKNOWN, reason="goods_under_swedish_vat_number")

  # The underlag check reads the inbox item first and refuses on its own when that read fails; in these two only the
  # box's own read of the item (its reading and supplier card) fails.

  async def test_takes_no_box_for_goods_when_the_inbox_item_could_not_be_read_whatever_the_rows_document_says(self, door: Service) -> None:
    item_id, _ = await door.item({})
    tx_id = await door.row_with(no_vat({"vatNumber": "DE123456789"}))
    async with failing_statement(door.core.session, "matched_supplier_id", "connection reset"):
      outcome = await door.call({**EQUIPMENT, "inbox_item_id": item_id}, tx_id, **API)
    # A failure of ours to retry: no box, and no refusal that says the underlag named no country.
    assert_refused(outcome, "INTERNAL_ERROR")

  async def test_boxes_a_service_by_the_rows_document_without_reading_the_inbox_item_which_cannot_change_it(self, door: Service) -> None:
    item_id, _ = await door.item({})
    tx_id = await door.row_with(no_vat({"vatNumber": "DE123456789"}))
    async with failing_statement(door.core.session, "matched_supplier_id", "connection reset"):
      outcome = await door.call({**SOFTWARE, "inbox_item_id": item_id}, tx_id, **API)
    assert preview(outcome)["reverse_charge_kind"] == "eu_services"

  async def test_still_boxes_a_service_from_the_same_seller_by_its_supplier_card(self, door: Service) -> None:
    item_id, _ = await door.item({"supplier": LUXEMBOURG}, supplier_type="eu_business")
    outcome = await door.call({**SOFTWARE, "inbox_item_id": item_id}, **API)
    assert preview(outcome)["reverse_charge_kind"] == "eu_services"

  async def test_keeps_a_box_the_caller_named_and_refuses_a_category_that_says_neither_goods_nor_service(self, door: Service) -> None:
    assert "4515" in accounts(await door.call({**SOFTWARE, "reverse_charge_kind": "eu_goods"}, **API))
    other = await door.call({**SOFTWARE, "category": "expense_other"}, await door.row_with(no_vat({"vatNumber": "IE3668997OH"})), **API)
    assert_refused(other, BOX_UNKNOWN, reason="purchase_kind_unknown")


def passed(check: str, detail: str | None = None) -> dict[str, Any]:
  return {"id": check, "result": "pass", "detail": detail}


def warned(check: str, detail: str) -> dict[str, Any]:
  return {"id": check, "result": "warn", "detail": detail}


def twin(**ids: str | None) -> dict[str, Any]:
  """A candidate the faked bank-line detector answers."""
  return {
    "transaction_id": None,
    "journal_entry_id": None,
    "voucher_label": "A7",
    "entry_date": "2026-05-12",
    "description": "KONTORSBOLAGET",
    "amount": -1250,
    "account_number": None,
    "currency": None,
    "amount_in_currency": None,
    "amount_verified": True,
    "unverified_reason": None,
    **ids,
  }


class TestTheDecisionRecord:
  async def test_records_the_guards_it_ran_in_order_and_stamps_the_rules_version_on_the_voucher(self, door: Service) -> None:
    door.core.suggestion_snapshot["ruleVersion"] = "bank-proposals.1+a38016f12abc"

    outcome = await door.call(BUSINESS)

    result = booked(outcome)
    assert door.core.created[0]["options"] == {
      "rubricVersion": "bank-proposals.1+a38016f12abc",
      # What the door tells the posting port about the decision (read only while POSTING_EVENTS is shadow or strict).
      "businessEvent": {
        "category": "expense_office",
        "source": "category",
        "vatTreatment": None,
        "linkBasis": {"link_basis": "user_created", "link_evidence": None},
        "inboxItemId": None,
        "proposalId": None,
        "templateId": None,
        "counterpartyTemplateId": None,
      },
    }
    expected = [passed(check) for check in ("already_booked", "duplicate", "counter_legs", "chart", "period_lock")]
    assert door.checks() == expected
    assert result["checks"] == expected

  async def test_records_the_seller_vat_check_only_when_a_reverse_charge_met_an_underlag(self, door: Service) -> None:
    reading = {"totals": {"total": 1250, "vatAmount": 0}}
    await door.call({**BUSINESS, "vat_treatment": "reverse_charge"}, await door.row_with(reading))
    assert passed("reverse_charge_seller_vat") in door.checks()

  async def test_records_the_invoice_match_intercept_where_it_applies_and_a_confirmed_no_match_as_a_warning(self, door: Service) -> None:
    await insert_account(door.core.session, door.core.company, door.core.user.id, "2440")
    supplier_payment = {**BUSINESS, "category": "expense_other", "account_override": "2440"}

    await door.call(supplier_payment)
    assert passed("invoice_match", "supplier") in door.checks()

    await door.call({**supplier_payment, "confirm_no_match": True})
    assert warned("invoice_match", "confirm_no_match") in door.checks()

  async def test_records_a_duplicate_booked_over_with_force_as_a_warning_that_names_the_candidate(self, door: Service) -> None:
    door.core.duplicate = twin(journal_entry_id="je-twin")
    await door.call({**BUSINESS, "force": True, "expected_duplicate_journal_entry_id": "je-twin"})
    assert warned("duplicate", "force:journal_entry:je-twin") in door.checks()

  async def test_hands_the_rows_provider_identity_to_the_duplicate_guard(self, door: Service) -> None:
    # crm#1271.
    tx_id = await door.row(external_id="stripe_acct_A_txn_1_fee", import_source="stripe")
    await door.call(BUSINESS, tx_id)
    ((target, exclude),) = door.core.detect_calls
    assert (str(target["id"]), target["external_id"], target["import_source"], target["bank_connection_id"]) == (
      tx_id,
      "stripe_acct_A_txn_1_fee",
      "stripe",
      None,
    )
    assert exclude is None

  async def test_records_an_agents_allow_duplicate(self, door: Service) -> None:
    # A warning when it bypassed a candidate, a pass when there was none.
    door.core.duplicate = twin(transaction_id="tx-twin")
    await door.call({**BUSINESS, "allow_duplicate": True}, on_booked="refuse")
    assert warned("duplicate", "allow_duplicate:transaction:tx-twin") in door.checks()

    door.core.duplicate = None
    await door.call({**BUSINESS, "allow_duplicate": True}, on_booked="refuse")
    assert passed("duplicate", "allow_duplicate") in door.checks()
