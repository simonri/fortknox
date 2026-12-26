"""Port of src/lib/collections/__tests__/settlements-view.test.ts over the migrated database: the payouts and collected payments with
their voucher numbers, invoice and customer, the provider's name, and for one payout the choices a person must make before it books
and the voucher a possible duplicate already sits on. The last class runs the settlements routes of
src/app/api/collections/settlements/__tests__/route.test.ts over the real view, with the booking patched as in the TS."""

import itertools
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.invoices import collections_settlements
from api.invoices.collections_rows import Row, insert_row, read_rows
from api.invoices.collections_settlements_view import (
  SETTLEMENT_VAT_CHOICES,
  load_settlement_detail,
  load_settlements_overview,
  validate_settlement_line_choices,
)
from api.models.platform import CollectionCase, CollectionSettlement, CollectionSettlementLine
from api.models.user import User
from api.tests.fixtures.bank_row_shapes import Books, link
from api.tests.fixtures.pg import Line, insert_posted_journal_entry, insert_transaction
from api.tests.invoicing import test_collected_payments as collected_payments
from api.tests.invoicing.collections_world import insert_connection
from api.tests.invoicing.conftest import insert_invoice, upsert_settings
from api.tests.invoicing.test_collected_payments import NOW, World, assert_matches
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

_numbers = itertools.count(8000)


class Payouts:
  """The collected payments' world (an active connection, invoice 1042 of Kund AB and its case) with payouts."""

  def __init__(self, world: World) -> None:
    self.world = world
    self.session = world.session
    self.company = world.company

  async def overview(self) -> dict[str, Any]:
    return await load_settlements_overview(self.session, self.company)

  async def detail(self, settlement_id: str) -> dict[str, Any]:
    found = await load_settlement_detail(self.session, self.company, settlement_id)
    assert found is not None
    return found

  async def add(self, **values: Any) -> str:
    row = {
      "company_id": str(self.company),
      "connection_id": self.world.connection,
      "provider_settlement_ref": "7731",
      "payment_date": "2026-10-01",
      "settlement_date": "2026-10-01",
      "amount": "843.75",
      "currency": "SEK",
      "provider_status_ok": True,
      "bank_reference": "PAYOUT 7731",
      "status": "needs_mapping",
      "needs_mapping_reason": "vat_unconfirmed",
    }
    return str((await insert_row(self.session, CollectionSettlement, {**row, **values}))["id"])

  async def line(self, settlement_id: str, position: int, kind: str, **values: Any) -> str:
    row = {
      "company_id": str(self.company),
      "settlement_id": settlement_id,
      "position": position,
      "kind": kind,
      "in_payout": True,
      "recipient": "creditor" if kind == "principal" else "agency",
      "amount": 100,
      "provider_type": "p",
    }
    return str((await insert_row(self.session, CollectionSettlementLine, {**row, **values}))["id"])

  async def lines(self, settlement_id: str) -> list[Row]:
    return await read_rows(self.session, "SELECT * FROM collection_settlement_lines WHERE settlement_id = CAST(:s AS uuid) ORDER BY position", s=settlement_id)

  async def entry(self, series: str, number: int, source_type: str = "manual") -> UUID:
    lines = [Line("1930", debit_amount="843.75"), Line("1689", credit_amount="843.75")]
    return await insert_posted_journal_entry(
      self.session, self.world.seeded, lines=lines, entry_date=date(2026, 10, 1), voucher_series=series, voucher_number=number, source_type=source_type
    )

  async def not_yet_attempted(self, *, vat_registered: bool) -> str:
    """A payout not yet attempted: a principal of the company's case and a commission with VAT, no VAT line."""
    await upsert_settings(self.session, self.company, self.world.user, vat_registered=vat_registered)
    voucher = await self.world.voucher()
    await self.world.collected(status="booked", booked_at=NOW, journal_entry_id=voucher, invoice_payment_id=await self.world.payment_row(voucher))
    settlement = await self.add(status="received", needs_mapping_reason=None)
    await self.line(settlement, 0, "principal", amount=1000, case_id=self.world.case, invoice_id=self.world.invoice)
    await self.line(settlement, 1, "agency_commission", amount=125, tax_amount="31.25")
    return settlement


@pytest_asyncio.fixture
async def payouts(session: AsyncSession, user: User) -> Payouts:
  world = await collected_payments.world.__wrapped__(session, user)  # type: ignore[attr-defined]
  await upsert_settings(session, world.company, user.id, vat_registered=True)
  return Payouts(world)


async def second_case(world: World) -> tuple[str, str]:
  """An invoice without a customer, and its case."""
  invoice = str(await insert_invoice(world.session, world.company, world.user, status="sent", invoice_number="1043", customer_id=None))
  case = {
    "company_id": str(world.company),
    "invoice_id": invoice,
    "connection_id": world.connection,
    "origin": "handover",
    "start_step": "reminder",
    "submission_status": "registered",
    "provider_case_ref": f"ref-{uuid4()}",
    "stage": "reminder",
    "claim_amount": 500,
    "bank_check": {"outcome": "pass"},
  }
  return invoice, str((await insert_row(world.session, CollectionCase, case))["id"])


def picked(lines: list[dict[str, Any]], *keys: str) -> list[list[Any]]:
  return [[line[key] for key in keys] for line in lines]


class TestLoadSettlementsOverview:
  async def test_names_vouchers_invoices_customers_and_the_provider(self, payouts: Payouts) -> None:
    w = payouts.world
    payout_voucher = await payouts.entry("C", 12, "collection_settlement")
    payment_voucher = str(await payouts.entry("C", 11))
    settlement = await payouts.add(status="booked", needs_mapping_reason=None, journal_entry_id=payout_voucher, booked_at=NOW)
    p1 = await w.collected(
      status="booked",
      booked_at=NOW,
      journal_entry_id=payment_voucher,
      invoice_payment_id=await w.payment_row(payment_voucher),
      settlement_id=settlement,
      to_agency=0,
    )
    invoice, case = await second_case(w)
    p2 = await w.collected(
      case_id=case,
      invoice_id=invoice,
      provider_payment_ref="y",
      paid_at="2026-09-28",
      capital_paid=500,
      status="needs_review",
      review_reason="PERIOD_LOCKED",
    )

    overview = await payouts.overview()

    assert overview["provider"] == "Acme Inkasso"
    [listed] = overview["settlements"]
    assert_matches(
      listed,
      {
        "id": settlement,
        "providerSettlementRef": "7731",
        "paymentDate": "2026-10-01",
        "voucher": "C12",
        "status": "booked",
        "acknowledged": False,
        "duplicateCleared": False,
        "ignoredReason": None,
      },
    )
    by_id = {p["id"]: p for p in overview["collectedPayments"]}
    assert_matches(by_id[p1], {"voucher": "C11", "invoiceNumber": "1042", "customerName": "Kund AB", "settlementId": settlement})
    assert_matches(by_id[p2], {"voucher": None, "invoiceNumber": "1043", "customerName": None, "reviewReason": "PERIOD_LOCKED"})
    # Newest first.
    assert [p["id"] for p in overview["collectedPayments"]] == [p2, p1]

  async def test_keeps_the_name_of_a_disconnected_provider_and_reads_nothing_of_another_company(self, payouts: Payouts, user: User) -> None:
    await payouts.add()
    await payouts.world.collected()
    other = await make_company(payouts.session, user, name="Annat AB")
    await insert_connection(payouts.session, other, user.id, state="disconnected", ended_at=NOW, display_name="Old Agency")
    assert await load_settlements_overview(payouts.session, other) == {"provider": "Old Agency", "settlements": [], "collectedPayments": []}

  async def test_names_the_live_provider_before_a_later_disconnected_one(self, payouts: Payouts) -> None:
    later = datetime(2030, 1, 1, tzinfo=UTC)
    await insert_connection(
      payouts.session, payouts.company, payouts.world.user, state="disconnected", ended_at=NOW, display_name="Old Agency", created_at=later
    )
    assert (await payouts.overview())["provider"] == "Acme Inkasso"

  async def test_has_no_provider_name_without_a_connection(self, session: AsyncSession, company: UUID) -> None:
    assert (await load_settlements_overview(session, company))["provider"] is None

  async def test_lists_every_row_att_gora_counts_however_old_beside_the_newest_200_of_the_rest(self, payouts: Payouts) -> None:
    w = payouts.world
    await payouts.session.execute(
      text("""
        INSERT INTO collection_settlements (company_id, connection_id, provider_settlement_ref, payment_date, amount, currency, provider_status_ok, status)
        SELECT :c, CAST(:conn AS uuid), 'r' || i, date '2026-02-01' + i, 100, 'SEK', false, 'failed' FROM generate_series(0, 204) i
      """),
      {"c": payouts.company, "conn": w.connection},
    )
    # Older than every other payout: beyond the newest 200, still waiting for a person.
    old_settlement = await payouts.add(payment_date="2025-12-01")
    await payouts.session.execute(
      text("""
        INSERT INTO collection_collected_payments (company_id, case_id, invoice_id, provider_payment_ref, paid_at, total, capital_paid, status, review_reason)
        SELECT :c, CAST(:case AS uuid), CAST(:i AS uuid), 'x' || i, date '2026-02-01' + i, 100, 100, 'ignored', 'x' FROM generate_series(0, 204) i
      """),
      {"c": payouts.company, "case": w.case, "i": w.invoice},
    )
    old_payment = await w.collected(paid_at="2025-11-01", status="needs_review", review_reason="PERIOD_LOCKED")

    overview = await payouts.overview()

    settlements, payments = overview["settlements"], overview["collectedPayments"]
    assert (len(settlements), len(payments)) == (201, 201)
    assert_matches(settlements[-1], {"id": old_settlement, "status": "needs_mapping"})
    assert_matches(payments[-1], {"id": old_payment, "status": "needs_review"})
    # The newest 200 of the rest, newest first: the five oldest are cut off.
    days = [row["paymentDate"] for row in settlements[:-1]]
    assert days == sorted(days, reverse=True)
    assert (days[0], days[-1]) == ("2026-08-24", "2026-02-06")
    assert [row["paidAt"] for row in payments[:-1]] == days


class TestLoadSettlementDetail:
  async def test_marks_the_lines_a_person_must_place_while_the_payout_waits(self, payouts: Payouts) -> None:
    settlement = await payouts.add()
    await payouts.line(settlement, 0, "principal", account_number="1689")
    await payouts.line(settlement, 1, "agency_commission", account_number="6062", tax_amount=25)
    await payouts.line(settlement, 2, "unknown")
    await payouts.line(settlement, 3, "informational", in_payout=False)
    await payouts.line(settlement, 4, "interest_to_creditor", account_number="8313")

    detail = await payouts.detail(settlement)

    assert picked(detail["lines"], "position", "needsAccount", "needsVatAccount") == [
      [0, None, False],
      [1, None, True],
      [2, "any", False],
      [3, None, False],
      [4, None, False],
    ]
    assert detail["lines"][3]["direction"] is None
    assert detail["duplicateOf"] is None

  async def test_asks_for_the_vat_line_itself_when_the_payout_has_one_and_nothing_once_the_person_chose(self, payouts: Payouts) -> None:
    settlement = await payouts.add()
    await payouts.line(settlement, 0, "agency_commission", account_number="6062", tax_amount=25)
    vat = await payouts.line(settlement, 1, "agency_fee_vat")
    assert picked((await payouts.detail(settlement))["lines"], "needsAccount", "needsVatAccount") == [[None, False], ["vat", False]]

    await payouts.world.set("collection_settlement_lines", vat, account_number="2641", account_chosen_by=payouts.world.user)
    assert_matches((await payouts.detail(settlement))["lines"][1], {"needsAccount": None, "chosenByPerson": True, "accountNumber": "2641"})

  async def test_asks_nothing_of_a_payout_that_does_not_wait_for_a_person(self, payouts: Payouts, monkeypatch: pytest.MonkeyPatch) -> None:
    settlement = await payouts.add(status="failed", needs_mapping_reason=None)
    await payouts.line(settlement, 0, "unknown")
    unasked = {"needsAccount": None, "needsVatAccount": False}
    detail = await payouts.detail(settlement)
    assert_matches(detail["lines"][0], unasked)
    assert (detail["voucherPreview"], detail["voucherDraft"]) == (None, None)

    # The TS case: a received payout whose connection cannot be read has no plan to ask from (here the foreign key rules it out).
    async def no_connection(*_: Any) -> None:
      return None

    monkeypatch.setattr(collections_settlements, "load_connection_by_id", no_connection)
    await payouts.world.set("collection_settlements", settlement, status="received")
    assert_matches((await payouts.detail(settlement))["lines"][0], unasked)

  async def test_shows_where_a_payout_not_yet_booked_would_put_each_line_and_the_voucher_it_would_post(self, payouts: Payouts) -> None:
    settlement = await payouts.not_yet_attempted(vat_registered=False)
    detail = await payouts.detail(settlement)
    assert picked(detail["lines"], "accountNumber", "vatAccountNumber", "needsAccount", "needsVatAccount", "direction") == [
      ["1689", None, None, False, "credit"],
      ["6062", "6062", None, False, "debit"],
    ]
    assert picked(detail["voucherPreview"], "accountNumber", "debit", "credit") == [
      ["1930", pytest.approx(843.75), 0],
      ["1689", 0, 1000],
      ["6062", 125, 0],
      ["6062", pytest.approx(31.25), 0],
    ]
    # Nothing is recorded by reading it.
    assert [line["account_number"] for line in await payouts.lines(settlement)] == [None, None]

  async def test_asks_on_the_first_click_for_what_the_ledger_cannot_place_and_previews_no_voucher_until_then(self, payouts: Payouts) -> None:
    detail = await payouts.detail(await payouts.not_yet_attempted(vat_registered=True))
    assert picked(detail["lines"], "accountNumber", "needsAccount", "needsVatAccount") == [["1689", None, False], ["6062", None, True]]
    assert detail["voucherPreview"] is None

  async def test_shows_the_voucher_a_payout_with_fees_will_book_the_vat_row_waiting_for_the_persons_choice(self, payouts: Payouts) -> None:
    detail = await payouts.detail(await payouts.not_yet_attempted(vat_registered=True))
    assert picked(detail["voucherDraft"], "accountNumber", "waitsFor", "debit", "credit") == [
      ["1930", None, pytest.approx(843.75), 0],
      ["1689", None, 0, 1000],
      ["6062", None, 125, 0],
      [None, {"position": 1, "field": "vatAccount"}, pytest.approx(31.25), 0],
    ]

  async def test_gives_the_full_voucher_as_the_draft_once_nothing_waits(self, payouts: Payouts) -> None:
    detail = await payouts.detail(await payouts.not_yet_attempted(vat_registered=False))
    assert detail["voucherPreview"]
    assert detail["voucherDraft"] == [{**row, "waitsFor": None} for row in detail["voucherPreview"]]

  async def test_plans_a_merged_line_over_the_cases_of_its_original_invoices(self, payouts: Payouts) -> None:
    settlement = await payouts.not_yet_attempted(vat_registered=False)
    [principal, _] = await payouts.lines(settlement)
    await payouts.world.set("collection_settlement_lines", principal["id"], case_id=None, original_invoice_ids=[UUID(payouts.world.invoice)])
    assert (await payouts.detail(settlement))["voucherPreview"] is not None
    # An original invoice without a case leaves the line for a person.
    invoices = [UUID(payouts.world.invoice), await insert_invoice(payouts.session, payouts.company, payouts.world.user)]
    await payouts.world.set("collection_settlement_lines", principal["id"], original_invoice_ids=invoices)
    detail = await payouts.detail(settlement)
    assert (detail["voucherPreview"], detail["voucherDraft"]) == (None, None)

  async def test_never_plans_over_a_collected_payment_whose_voucher_was_reversed(self, payouts: Payouts) -> None:
    settlement = await payouts.not_yet_attempted(vat_registered=False)
    reversed_voucher = UUID(await payouts.world.voucher("reversed"))
    await payouts.session.execute(
      text("UPDATE collection_collected_payments SET journal_entry_id = :e WHERE company_id = :c"), {"e": reversed_voucher, "c": payouts.company}
    )
    detail = await payouts.detail(settlement)
    assert (detail["voucherPreview"], detail["voucherDraft"]) == (None, None)

  async def test_names_the_voucher_a_possible_duplicate_already_sits_on(self, payouts: Payouts) -> None:
    settlement = await payouts.add(needs_mapping_reason="possible_duplicate")
    entry = await payouts.entry("A", 88)
    w = payouts.world
    # Outside the window, and the right amount without the payout's text: neither is it.
    for day, description in ((date(2026, 10, 7), "Insättning PAYOUT 7731"), (date(2026, 10, 2), "Insättning")):
      await insert_transaction(w.session, w.company, w.user, amount=Decimal("843.75"), transaction_date=day, description=description, journal_entry_id=entry)
    assert (await payouts.detail(settlement))["duplicateOf"] is None
    bank_row = await insert_transaction(
      w.session, w.company, w.user, amount=Decimal("843.75"), transaction_date=date(2026, 10, 2), description="Insättning PAYOUT 7731"
    )
    assert (await payouts.detail(settlement))["duplicateOf"] is None
    # Linked to the voucher without a pointer of its own.
    await link(w.session, Books(w.user, w.company, w.seeded.fiscal_period_id, uuid4()), bank_row, entry, 843)
    assert (await payouts.detail(settlement))["duplicateOf"] == {"journalEntryId": str(entry), "voucher": "A88"}

  async def test_answers_none_for_another_company(self, payouts: Payouts, user: User) -> None:
    settlement = await payouts.add()
    other = await make_company(payouts.session, user, name="Annat AB")
    assert await load_settlement_detail(payouts.session, other, settlement) is None


class TestValidateSettlementLineChoices:
  LINES: list[Row] = [
    {"id": str(i), "position": i, "kind": kind, "in_payout": in_payout, "account_number": "6062", "vat_account_number": None}
    for i, (kind, in_payout) in enumerate([("agency_commission", True), ("agency_fee_vat", True), ("unknown", True), ("unknown", False)])
  ]

  async def test_records_only_what_was_chosen_and_the_fee_vat_on_2641_or_6062(self) -> None:
    choices = [{"position": 0, "vatAccountNumber": "2641"}, {"position": 2, "accountNumber": "6570", "vatAccountNumber": None}]
    assert validate_settlement_line_choices("received", self.LINES, choices) == {
      "ok": True,
      "patches": [
        {"id": "0", "position": 0, "account": "6062", "vatAccount": "2641"},
        {"id": "2", "position": 2, "account": "6570", "vatAccount": None},
      ],
    }
    assert SETTLEMENT_VAT_CHOICES == ("2641", "6062")

  @pytest.mark.parametrize(
    "choice",
    [
      {"position": 0, "vatAccountNumber": "2645"},
      {"position": 0, "accountNumber": "19"},
      {"position": 1, "accountNumber": "1930"},
      {"position": 2, "vatAccountNumber": "2641"},
      {"position": 3, "accountNumber": "6570"},
    ],
  )
  async def test_refuses_an_account_the_line_cannot_take(self, choice: dict[str, Any]) -> None:
    refused = {"ok": False, "code": "COLLECTION_SETTLEMENT_LINE_INVALID", "position": choice["position"]}
    assert validate_settlement_line_choices("needs_mapping", self.LINES, [choice]) == refused


class TestSettlementRoutes:
  """The cases of the settlements route test that the real view decides."""

  @pytest_asyncio.fixture
  async def settlement(self, payouts: Payouts) -> str:
    settlement = await payouts.add()
    await payouts.line(settlement, 0, "principal", amount=1000, account_number="1689")
    await payouts.line(settlement, 1, "agency_fee_vat", amount="31.25")
    return settlement

  @pytest.fixture
  def booked(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []

    async def book(_session: AsyncSession, company_id: Any, settlement_id: str, *, user_id: Any, log: Any = None) -> dict[str, Any]:
      calls.append((company_id, settlement_id, user_id))
      return {"ok": True, "journalEntryId": "je-d1", "alreadyBooked": False, "acknowledged": True}

    monkeypatch.setattr(collections_settlements, "book_settlement", book)
    return calls

  @staticmethod
  async def book(client: httpx.AsyncClient, settlement_id: str, position: int, account: str) -> httpx.Response:
    return await client.post(f"/collections/settlements/{settlement_id}/book", json={"lines": [{"position": position, "account_number": account}]})

  async def test_answers_the_companys_payouts_and_collected_payments(self, client: httpx.AsyncClient, payouts: Payouts, settlement: str) -> None:
    payment = await payouts.world.collected()
    res = await client.get("/collections/settlements")
    assert res.status_code == 200
    data = res.json()["data"]
    [listed], [collected] = data["settlements"], data["collectedPayments"]
    assert_matches(listed, {"id": settlement, "status": "needs_mapping", "needsMappingReason": "vat_unconfirmed", "amount": 843.75})
    assert_matches(collected, {"id": payment, "status": "pending", "capitalPaid": 1000})

  async def test_answers_the_payout_with_its_lines_and_404_for_one_the_company_does_not_have(self, client: httpx.AsyncClient, settlement: str) -> None:
    res = await client.get(f"/collections/settlements/{settlement}")
    assert res.status_code == 200
    assert picked(res.json()["data"]["lines"], "position", "kind", "accountNumber") == [[0, "principal", "1689"], [1, "agency_fee_vat", None]]
    assert (await client.get(f"/collections/settlements/{uuid4()}")).status_code == 404

  async def test_records_a_persons_vat_account_and_books_the_payout(
    self, client: httpx.AsyncClient, payouts: Payouts, settlement: str, booked: list[tuple[Any, ...]]
  ) -> None:
    res = await self.book(client, settlement, 1, "6062")
    assert res.status_code == 200
    assert_matches(res.json()["data"], {"outcome": "booked", "journal_entry_id": "je-d1", "acknowledged": True})
    [principal, vat] = await payouts.lines(settlement)
    assert_matches(vat, {"account_number": "6062", "account_chosen_by": str(payouts.world.user)})
    assert_matches(principal, {"account_number": "1689", "account_chosen_by": None})
    assert booked == [(payouts.company, settlement, payouts.world.user)]

  async def test_refuses_an_account_the_vat_line_cannot_take_and_a_principal_line_without_booking(
    self, client: httpx.AsyncClient, payouts: Payouts, settlement: str, booked: list[tuple[Any, ...]]
  ) -> None:
    for position, account in ((1, "1930"), (0, "1930"), (7, "6062")):
      assert (await self.book(client, settlement, position, account)).status_code == 400
    assert booked == []
    assert [line["account_chosen_by"] for line in await payouts.lines(settlement)] == [None, None]

  async def test_answers_404_and_409_for_the_refusals(
    self, client: httpx.AsyncClient, payouts: Payouts, settlement: str, booked: list[tuple[Any, ...]]
  ) -> None:
    assert (await self.book(client, str(uuid4()), 1, "6062")).status_code == 404
    await payouts.world.set(
      "collection_settlements", settlement, status="booked", journal_entry_id=await payouts.entry("C", next(_numbers), "collection_settlement"), booked_at=NOW
    )
    assert (await self.book(client, settlement, 1, "6062")).status_code == 409
    assert booked == []
