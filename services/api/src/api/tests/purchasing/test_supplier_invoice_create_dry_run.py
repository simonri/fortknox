"""Port of src/lib/supplier-invoices/__tests__/create.test.ts (38): the dry-run path of createSupplierInvoice. Every check
runs and the result is the row that would be written, but no ankomstnummer is drawn and nothing is written or booked.

The TS answered each table from a queue and asserted no write method and no RPC was called; here the supplier and the
settings are rows, the registration entry, the claims writer and the arrival-number draw are `Seams` (si_fakes) that
record their calls, and "nothing written" is also read back from the tables.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.bookkeeping.supplier_invoice_registration_lines import supplier_invoice_registration_lines
from api.supplier_invoices import create as create_service
from api.tests.ledger.conftest import insert_period
from api.tests.purchasing.si_fakes import VALID_UUID, Seams, momskod, seams, stub_registration
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio
__all__ = ["seams"]

SUPPLIER_ID = VALID_UUID
log = structlog.get_logger("test")


def body(**overrides: Any) -> dict[str, Any]:
  return {
    "supplier_id": SUPPLIER_ID,
    "supplier_invoice_number": "LF-DRY",
    "invoice_date": "2024-06-01",
    "due_date": "2024-07-01",
    "items": [{"description": "Material", "amount": 1000, "account_number": "4010", "vat_rate": 0.25}],
    **overrides,
  }


@pytest_asyncio.fixture(autouse=True)
async def open_years(session: AsyncSession, company: UUID, seams: Seams) -> None:
  """openPeriod: open fiscal years, which the registration builder resolves the verifikat's period in."""
  for year in (2024, 2026):
    await insert_period(session, company, seams.user.id, start=date(year, 1, 1), end=date(year, 12, 31))


async def create(session: AsyncSession, company: UUID, s: Seams, payload: dict[str, Any], **options: Any) -> create_service.CreateSupplierInvoiceResult:
  return await create_service.create_supplier_invoice(session, company, s.user.id, log, payload, **options)


async def preview(session: AsyncSession, company: UUID, s: Seams, payload: dict[str, Any], **options: Any) -> dict[str, Any]:
  result = await create(session, company, s, payload, dry_run=True, **options)
  assert result.ok and result.dry_run and result.preview is not None, result
  return result.preview


def refused(result: create_service.CreateSupplierInvoiceResult, code: str) -> dict[str, Any]:
  assert (result.ok, result.code) == (False, code), result
  return result.details or {}


def floats(*amounts: Any) -> list[float]:
  return [float(a) for a in amounts]


async def dry_run(session: AsyncSession, company: UUID, s: Seams, payload: dict[str, Any]) -> create_service.CreateSupplierInvoiceResult:
  return await create_service.create_supplier_invoice(session, company, s.user.id, log, payload, dry_run=True)


async def expect_nothing_written(session: AsyncSession, company: UUID, s: Seams) -> None:
  # No get_next_arrival_number draw, no verifikat, no claim, no row.
  assert s.arrival_calls == 0
  assert s.entry_calls == []
  assert s.claim_calls == []
  for table in ("supplier_invoices", "journal_entries", "expense_claims"):
    count = (await session.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :c"), {"c": company})).scalar_one()
    assert count == 0, table
  arrival = (await session.execute(text("SELECT next_arrival_number FROM company_settings WHERE company_id = :c"), {"c": company})).scalar_one_or_none()
  assert arrival in (7, None)


class TestCreateSupplierInvoiceDryRun:
  async def test_returns_the_preview_under_faktureringsmetoden_and_writes_nothing(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await stub_registration(session, company, seams.user, settings={"accounting_method": "accrual", "vat_registered": True}, arrival=7)

    result = await dry_run(session, company, seams, body())

    assert result.ok is True
    assert result.dry_run is True and result.preview is not None
    expected = {
      "supplier_id": SUPPLIER_ID,
      "supplier_invoice_number": "LF-DRY",
      "status": "registered",
      "currency": "SEK",
      "vat_treatment": "standard_25",
      "reverse_charge": False,
      "subtotal": 1000,
      "vat_amount": 250,
      "total": 1250,
      "total_sek": 1250,
      "remaining_amount": 1250,
      "would_create_registration_journal_entry": True,
    }
    assert {k: result.preview[k] for k in expected} == expected
    assert len(result.preview["items"]) == 1
    line = result.preview["items"][0]
    assert (line["account_number"], line["line_total"], line["vat_amount"]) == ("4010", 1000, 250)
    await expect_nothing_written(session, company, seams)

  async def test_would_not_create_a_registration_verifikat_under_kontantmetoden(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await stub_registration(session, company, seams.user, settings={"accounting_method": "cash", "vat_registered": True}, arrival=7)

    result = await dry_run(session, company, seams, body())

    assert result.ok and result.dry_run and result.preview is not None
    assert result.preview["would_create_registration_journal_entry"] is False
    await expect_nothing_written(session, company, seams)

  async def test_would_not_create_a_registration_verifikat_when_booking_is_deferred(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    # #967
    await stub_registration(session, company, seams.user, settings={"accounting_method": "accrual", "defer_invoice_booking": True}, arrival=7)

    result = await dry_run(session, company, seams, body())

    assert result.ok and result.dry_run and result.preview is not None
    assert result.preview["would_create_registration_journal_entry"] is False
    await expect_nothing_written(session, company, seams)

  async def test_a_privately_paid_invoice_would_post_the_utlagg_verifikat_even_under_kontantmetoden(
    self, session: AsyncSession, company: UUID, seams: Seams
  ) -> None:
    # The company is an aktiebolag (make_company's entity_type).
    await stub_registration(session, company, seams.user, settings={"accounting_method": "cash"}, arrival=7)

    result = await dry_run(session, company, seams, body(paid_with_private_funds=True))

    assert result.ok and result.dry_run and result.preview is not None
    expected = {"status": "paid", "paid_with_private_funds": True, "remaining_amount": 0, "would_create_registration_journal_entry": True}
    assert {k: result.preview[k] for k in expected} == expected
    await expect_nothing_written(session, company, seams)

  async def test_surfaces_the_same_period_locked_refusal_a_live_commit_would(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await stub_registration(session, company, seams.user, settings={"accounting_method": "accrual", "bookkeeping_locked_through": "2024-12-31"}, arrival=7)

    result = await dry_run(session, company, seams, body())

    assert (result.ok, result.code) == (False, "PERIOD_LOCKED")
    await expect_nothing_written(session, company, seams)

  # accounted#58: an unreadable settings row used to mean "accrual, VAT-registered".
  async def test_refuses_when_the_accounting_method_cannot_be_read_and_writes_nothing(
    self, session: AsyncSession, company: UUID, seams: Seams, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await stub_registration(session, company, seams.user, arrival=7)
    real_one = create_service._one

    async def one(db: AsyncSession, sql: str, **params: Any) -> Any:
      if "FROM company_settings" in sql:
        return None, TimeoutError("statement timeout")
      return await real_one(db, sql, **params)

    monkeypatch.setattr(create_service, "_one", one)
    details = refused(await create(session, company, seams, body()), "SETTINGS_ACCOUNTING_METHOD_UNREADABLE")
    assert details["reason"] == "read_failed"
    await expect_nothing_written(session, company, seams)

  async def test_refuses_when_the_settings_row_is_missing_and_writes_nothing(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await stub_registration(session, company, seams.user, arrival=7)
    await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company})

    refused(await create(session, company, seams, body()), "SETTINGS_ACCOUNTING_METHOD_MISSING")
    await expect_nothing_written(session, company, seams)


def eu_goods(**overrides: Any) -> dict[str, Any]:
  return body(
    **{
      "reverse_charge": True,
      "reverse_charge_kind": "eu_goods",
      "items": [{"description": "Varor", "amount": 1000, "account_number": "4010", "vat_rate": 0}],
      **overrides,
    }
  )


class TestAnEuGoodsAcquisitionUnderKontantmetoden:
  """#73: ML 2023:200 7 kap. 26 and 40 §§ put its reverse-charge moms in the invoice's period whatever the method."""

  async def arrange(self, session: AsyncSession, company: UUID, s: Seams, **settings: Any) -> None:
    await stub_registration(session, company, s.user, settings={"accounting_method": "cash", **settings}, supplier={"supplier_type": "eu_business"}, arrival=7)

  async def test_would_create_the_registration_verifikat_on_the_invoice_date(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await self.arrange(session, company, seams)
    p = await preview(session, company, seams, eu_goods())
    assert (p["reverse_charge"], p["reverse_charge_kind"], p["total"]) == (True, "eu_goods", 1000)
    assert p["would_create_registration_journal_entry"] is True
    assert p["verifikat"]["entry_date"] == "2024-06-01"
    await expect_nothing_written(session, company, seams)

  async def test_keeps_an_eu_service_purchase_for_the_payment(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    # 7 kap. 16 § andra stycket
    await self.arrange(session, company, seams)
    p = await preview(session, company, seams, eu_goods(reverse_charge_kind="eu_services"))
    assert p["would_create_registration_journal_entry"] is False
    assert p["verifikat"] is None
    await expect_nothing_written(session, company, seams)

  async def test_refuses_an_invoice_date_in_a_locked_period_as_it_now_books_there(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await self.arrange(session, company, seams, bookkeeping_locked_through="2024-12-31")
    refused(await dry_run(session, company, seams, eu_goods()), "PERIOD_LOCKED")
    await expect_nothing_written(session, company, seams)

  # #93: 7 kap. 26 § caps the moms period at the one holding the 15th of the month after delivery.
  @pytest.mark.parametrize("accounting_method", ["cash", "accrual"])
  async def test_checks_the_lock_on_the_15th_of_the_month_after_delivery_when_the_invoice_is_later(
    self, session: AsyncSession, company: UUID, seams: Seams, accounting_method: str
  ) -> None:
    await self.arrange(session, company, seams, accounting_method=accounting_method, bookkeeping_locked_through="2024-05-31")
    dates = {"invoice_date": "2024-06-20", "due_date": "2024-07-20"}
    # Delivered in April, invoiced in June: the verifikat is dated 15 May, inside the lock.
    refused(await dry_run(session, company, seams, eu_goods(**dates, delivery_date="2024-04-10")), "PERIOD_LOCKED")
    # Without a delivery date the invoice date is all there is, and it is open.
    p = await preview(session, company, seams, eu_goods(**dates))
    assert p["would_create_registration_journal_entry"] is True
    await expect_nothing_written(session, company, seams)

  async def test_leaves_an_eu_service_on_its_invoice_date_whatever_the_delivery_date(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await self.arrange(session, company, seams, accounting_method="accrual", bookkeeping_locked_through="2024-05-31")
    payload = eu_goods(reverse_charge_kind="eu_services", invoice_date="2024-06-20", due_date="2024-07-20", delivery_date="2024-04-10")
    assert (await dry_run(session, company, seams, payload)).ok is True
    await expect_nothing_written(session, company, seams)


class TestVatAsTheDocumentStatesIt:
  """crm#1367: SF-CE-202608 rounded line by line came to 3 864,12; the document says 3 864,11."""

  SELF_BILL_LINES = (
    {"description": "Flexintäkt", "amount": 17564.15, "account_number": "4010", "vat_rate": 0.25},
    {"description": "Handelsavgift", "amount": -2107.7, "account_number": "4010", "vat_rate": 0.25},
  )

  @pytest_asyncio.fixture(autouse=True)
  async def registered_company(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await stub_registration(session, company, seams.user, arrival=7)

  async def test_books_the_vat_on_the_summed_base_per_rate_and_spreads_it_over_the_lines(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    p = await preview(session, company, seams, body(items=list(self.SELF_BILL_LINES)))
    assert floats(p["subtotal"], p["vat_amount"], p["total"]) == [15456.45, 3864.11, 19320.56]
    assert floats(*(i["vat_amount"] for i in p["items"])) == [4391.04, -526.93]
    assert p["vat_by_rate"] == [{"rate": 0.25, "base": 15456.45, "vat": 3864.11, "source": "computed"}]
    await expect_nothing_written(session, company, seams)

  async def test_books_the_vat_breakdown_the_document_states_when_it_is_within_the_per_line_rounding(
    self, session: AsyncSession, company: UUID, seams: Seams
  ) -> None:
    payload = body(items=list(self.SELF_BILL_LINES), vat_breakdown=[{"vat_rate": 0.25, "vat_amount": 3864.12}])
    p = await preview(session, company, seams, payload)
    assert floats(p["vat_amount"], p["total"]) == [3864.12, 19320.57]
    assert (p["vat_by_rate"][0]["vat"], p["vat_by_rate"][0]["source"]) == (3864.12, "stated")

  async def test_refuses_a_vat_breakdown_further_off_than_a_sellers_rounding_writing_nothing(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    payload = body(items=list(self.SELF_BILL_LINES), vat_breakdown=[{"vat_rate": 0.25, "vat_amount": 3870}])
    details = refused(await dry_run(session, company, seams, payload), "VAT_BREAKDOWN_MISMATCH")
    assert {k: details[k] for k in ("rate", "stated", "computed", "reason")} == {
      "rate": 0.25,
      "stated": 3870,
      "computed": 3864.11,
      "reason": "outside_tolerance",
    }
    await expect_nothing_written(session, company, seams)

  async def test_keeps_a_lines_own_vat_amount_as_given(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    material = {"description": "Material", "amount": 9.98, "account_number": "4010", "vat_rate": 0.25}
    items = [{"description": "Bil", "amount": 1000, "account_number": "5611", "vat_rate": 0.25, "vat_amount": 125}, material, material]
    p = await preview(session, company, seams, body(items=items))
    assert floats(*(i["vat_amount"] for i in p["items"])) == [125, 2.49, 2.5]
    assert float(p["vat_amount"]) == 129.99

  # #3571: the stored 0 kr was read back as "nothing stored", and the verifikat booked 250 on 2641.
  async def test_books_an_explicit_vat_amount_of_0_as_no_moms_the_way_the_invoice_stores_it(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    items = [
      {"description": "Test", "quantity": 1, "unit_price": 1000, "amount": 1000, "account_number": "5010", "vat_rate": 0.25, "vat_amount": 0},
      {"description": "Material", "amount": 1000, "account_number": "4010", "vat_rate": 0.25},
    ]
    p = await preview(session, company, seams, body(items=items))
    assert (p["subtotal"], p["vat_amount"], p["total"]) == (2000, 250, 2250)
    assert [(i["vat_rate"], i["vat_amount"]) for i in p["items"]] == [(0, 0), (0.25, 250)]

    lines = supplier_invoice_registration_lines(p, p["items"], "swedish_business", "LF", None)
    assert [line["debit_amount"] for line in lines if line["account_number"] == "2641"] == [250]
    assert [line["credit_amount"] for line in lines if line["account_number"] == "2440"] == [p["total"]]


def period_body(account: str, start: str, end: str, **line: Any) -> dict[str, Any]:
  return body(
    invoice_date="2026-10-05",
    due_date="2026-11-04",
    items=[
      {
        "description": "Period",
        "amount": 3000,
        "account_number": account,
        "vat_rate": 0.25,
        "accrual_period_start": start,
        "accrual_period_end": end,
        **line,
      }
    ],
  )


class TestWithAnUpplupenKostnad:
  """29xx: July-September electricity on an October invoice. A month that cannot take its entry refuses the registration
  before an ankomstnummer is drawn, live and dry run alike."""

  def accrued(self) -> dict[str, Any]:
    return period_body("5020", "2026-07-01", "2026-09-30", accrual_balance_account="2990")

  @pytest.mark.parametrize("is_dry_run", [True, False])
  async def test_refuses_a_month_on_or_before_the_company_lock_date_and_writes_nothing(
    self, session: AsyncSession, company: UUID, seams: Seams, is_dry_run: bool
  ) -> None:
    await stub_registration(session, company, seams.user, settings={"bookkeeping_locked_through": "2026-08-31"}, arrival=7)
    result = await create(session, company, seams, self.accrued(), dry_run=is_dry_run)
    refused(result, "SI_CREATE_FAILED")
    error: Any = result.error
    assert error.code == "SI_ACCRUED_COST_PERIOD_LOCKED"
    assert [(str(b["date"]), b["reason"]) for b in error.blocked] == [
      ("2026-07-31", "company_lock_date_covers"),
      ("2026-08-31", "company_lock_date_covers"),
    ]
    await expect_nothing_written(session, company, seams)

  async def test_previews_the_line_on_2990_when_every_month_is_open(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await stub_registration(session, company, seams.user, arrival=7)
    line = (await preview(session, company, seams, self.accrued()))["items"][0]
    assert (line["account_number"], line["accrual_balance_account"]) == ("5020", "2990")
    assert (line["accrual_period_start"], line["accrual_period_end"]) == ("2026-07-01", "2026-09-30")
    await expect_nothing_written(session, company, seams)

  async def test_leaves_the_months_to_the_bokfor_step_when_booking_is_deferred(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await stub_registration(session, company, seams.user, settings={"defer_invoice_booking": True, "bookkeeping_locked_through": "2026-08-31"}, arrival=7)
    assert (await dry_run(session, company, seams, self.accrued())).ok is True
    await expect_nothing_written(session, company, seams)


class TestAnOmittedPeriodiseringAccount:
  """accounted#113: it takes the form's suggestion, so months before the invoice month book as an upplupen kostnad."""

  @pytest_asyncio.fixture(autouse=True)
  async def registered_company(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await stub_registration(session, company, seams.user, arrival=7)

  async def test_stores_2990_for_months_before_the_invoice_month_and_2960_for_a_rantekostnad(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    cost = await preview(session, company, seams, period_body("5020", "2026-07-01", "2026-09-30"))
    assert cost["items"][0]["accrual_balance_account"] == "2990"
    interest = await preview(session, company, seams, period_body("8410", "2026-07-01", "2026-09-30"))
    assert interest["items"][0]["accrual_balance_account"] == "2960"

  async def test_keeps_the_17xx_convention_for_months_from_the_invoice_month_on(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    p = await preview(session, company, seams, period_body("5010", "2026-10-01", "2027-09-30"))
    assert p["items"][0]["accrual_balance_account"] == "1710"

  async def test_refuses_an_explicit_17xx_account_for_past_months_before_anything_is_written(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    result = await dry_run(session, company, seams, period_body("5020", "2026-07-01", "2026-09-30", accrual_balance_account="1790"))
    refused(result, "SI_CREATE_FAILED")
    error: Any = result.error
    assert (error.code, error.suggestedAccount) == ("SI_PREPAID_COST_PERIOD_PAST", "2990")
    await expect_nothing_written(session, company, seams)


class TestTheSupplierDefaultDimensions:
  """accounted#144: the default bag is the invoice's when the request sends none; a bag sent, {} included, overrides it."""

  @pytest_asyncio.fixture(autouse=True)
  async def tagged_supplier(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await stub_registration(session, company, seams.user, supplier={"default_dimensions": {"1": "FAST01"}}, arrival=7)

  async def test_tags_the_invoice_and_every_line_of_its_verifikat_with_the_default_when_the_request_names_none(
    self, session: AsyncSession, company: UUID, seams: Seams
  ) -> None:
    p = await preview(session, company, seams, body())
    assert p["default_dimensions"] == {"1": "FAST01"}
    lines = p["verifikat"]["lines"]
    assert len(lines) > 0
    assert [line["dimensions"] for line in lines] == [{"1": "FAST01"}] * len(lines)

  async def test_keeps_a_bag_the_request_sends_and_an_empty_one_registers_the_invoice_untagged(
    self, session: AsyncSession, company: UUID, seams: Seams
  ) -> None:
    own = await preview(session, company, seams, body(default_dimensions={"6": "P001"}))
    assert own["default_dimensions"] == {"6": "P001"}
    none = await preview(session, company, seams, body(default_dimensions={}))
    assert none["default_dimensions"] == {}
    assert none["verifikat"]["lines"]
    assert all((line.get("dimensions") or {}) == {} for line in none["verifikat"]["lines"])

  async def test_lets_a_lines_own_bag_win_per_key_over_the_supplier_default(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    item = {"description": "Material", "amount": 1000, "account_number": "4010", "vat_rate": 0.25, "dimensions": {"1": "FAST02", "6": "P001"}}
    p = await preview(session, company, seams, body(items=[item]))
    by_account = {line["account_number"]: line.get("dimensions") for line in p["verifikat"]["lines"]}
    assert by_account["4010"] == {"1": "FAST02", "6": "P001"}
    assert by_account["2440"] == {"1": "FAST01"}


class TestRegisterOnly:
  """crm#1548: a suppliers:register key registers only what posts nothing."""

  async def test_refuses_a_faktureringsmetoden_registration_which_posts_a_verifikat_and_writes_nothing(
    self, session: AsyncSession, company: UUID, seams: Seams
  ) -> None:
    await stub_registration(session, company, seams.user, arrival=7)
    details = refused(await create(session, company, seams, body(), register_only=True), "INSUFFICIENT_SCOPE")
    assert (details["required_scope"], details["reason"]) == ("suppliers:write", "posts_verifikat")
    await expect_nothing_written(session, company, seams)

  async def test_refuses_the_dry_run_the_same_way_so_the_preview_never_promises_a_write_the_call_refuses(
    self, session: AsyncSession, company: UUID, seams: Seams
  ) -> None:
    await stub_registration(session, company, seams.user, arrival=7)
    refused(await create(session, company, seams, body(), dry_run=True, register_only=True), "INSUFFICIENT_SCOPE")
    await expect_nothing_written(session, company, seams)

  async def test_refuses_an_eu_goods_acquisition_under_kontantmetoden_which_books_at_registration(
    self, session: AsyncSession, company: UUID, seams: Seams
  ) -> None:
    await stub_registration(session, company, seams.user, settings={"accounting_method": "cash"}, supplier={"supplier_type": "eu_business"}, arrival=7)
    details = refused(await create(session, company, seams, eu_goods(), dry_run=True, register_only=True), "INSUFFICIENT_SCOPE")
    assert details["reason"] == "posts_verifikat"
    await expect_nothing_written(session, company, seams)

  @pytest.mark.parametrize(
    ("overrides", "reason"),
    [
      pytest.param({"paid_with_private_funds": True}, "paid_privately", id="a privately paid invoice (the utlägg verifikat)"),
      pytest.param({"is_self_billed": True}, "self_billed", id="a självfaktura, issued with its SF number at registration"),
    ],
  )
  async def test_refuses_before_anything_is_read(self, company: UUID, seams: Seams, overrides: dict[str, Any], reason: str) -> None:
    # No session: any read would fail.
    unread: Any = None
    details = refused(await create(unread, company, seams, body(**overrides), register_only=True), "INSUFFICIENT_SCOPE")
    assert details["reason"] == reason

  @pytest.mark.parametrize(
    "settings",
    [
      pytest.param({"accounting_method": "cash"}, id="kontantmetoden"),
      pytest.param({"accounting_method": "accrual", "defer_invoice_booking": True}, id="deferred booking (#967)"),
    ],
  )
  async def test_lets_a_registration_that_posts_nothing_through(self, session: AsyncSession, company: UUID, seams: Seams, settings: dict[str, Any]) -> None:
    await stub_registration(session, company, seams.user, settings=settings, arrival=7)
    assert (await preview(session, company, seams, body(), register_only=True))["would_create_registration_journal_entry"] is False


def rc(account: str) -> dict[str, Any]:
  return body(
    reverse_charge=True,
    items=[
      {"description": "Licens", "amount": 500, "account_number": "6540", "vat_rate": 0},
      {"description": "Köp", "amount": 1000, "account_number": account, "vat_rate": 0},
    ],
  )


class TestAReverseChargeLineOnAnAccountWithABoxOfItsOwn:
  """The import basis (ruta 50), trepartshandel (ruta 37) and the 4598 offset got the basis pair beside them: one purchase
  in two boxes. Refused before anything is written, also under kontantmetoden."""

  async def arrange(self, session: AsyncSession, company: UUID, s: Seams, supplier_type: str = "non_eu_business") -> None:
    await stub_registration(session, company, s.user, settings={"accounting_method": "cash"}, supplier={"supplier_type": supplier_type}, arrival=7)

  @pytest.mark.parametrize("is_dry_run", [True, False])
  async def test_refuses_the_import_basis_4545_and_writes_nothing(self, session: AsyncSession, company: UUID, seams: Seams, is_dry_run: bool) -> None:
    await self.arrange(session, company, seams)
    details = refused(await create(session, company, seams, rc("4545"), dry_run=is_dry_run), "SI_REVERSE_CHARGE_ACCOUNT")
    assert details == {"field": "items[1].account_number", "account_number": "4545", "reason": "other_box", "account_box": "ruta50"}
    await expect_nothing_written(session, company, seams)

  async def test_refuses_trepartshandel_4512_and_the_4598_offset(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await self.arrange(session, company, seams)
    triangular = refused(await dry_run(session, company, seams, rc("4512")), "SI_REVERSE_CHARGE_ACCOUNT")
    assert (triangular["reason"], triangular["account_box"]) == ("other_box", "ruta37")
    offset = refused(await dry_run(session, company, seams, rc("4598")), "SI_REVERSE_CHARGE_ACCOUNT")
    assert (offset["reason"], offset["account_number"]) == ("basis_offset", "4598")

  async def test_refuses_a_cost_account_whose_momskod_is_import_or_reverse_charge_without_a_sats(
    self, session: AsyncSession, company: UUID, seams: Seams
  ) -> None:
    await self.arrange(session, company, seams)
    for number, treatment, rate in (("4010", "import_goods", 0.25), ("5420", "reverse_charge_non_eu_services", 0)):
      await momskod(session, company, seams.user.id, number, treatment, rate)
    imported = refused(await dry_run(session, company, seams, rc("4010")), "SI_REVERSE_CHARGE_ACCOUNT")
    assert (imported["reason"], imported["account_box"]) == ("other_box", "ruta50")
    assert refused(await dry_run(session, company, seams, rc("5420")), "SI_REVERSE_CHARGE_ACCOUNT")["reason"] == "no_rate"

  async def test_registers_4531_which_reports_ruta_22_itself_and_an_ordinary_cost_account_as_before(
    self, session: AsyncSession, company: UUID, seams: Seams
  ) -> None:
    await self.arrange(session, company, seams)
    for account in ("4531", "6550"):
      p = await preview(session, company, seams, rc(account))
      assert (p["reverse_charge"], p["total"]) == (True, 1500)
    await expect_nothing_written(session, company, seams)

  async def test_leaves_an_invoice_without_reverse_charge_alone(self, session: AsyncSession, company: UUID, seams: Seams) -> None:
    await self.arrange(session, company, seams, "swedish_business")
    items = [{"description": "Köp", "amount": 1000, "account_number": "4545", "vat_rate": 0.25}]
    assert (await dry_run(session, company, seams, body(items=items))).ok is True
