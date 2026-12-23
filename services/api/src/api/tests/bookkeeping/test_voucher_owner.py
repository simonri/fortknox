"""Port of src/lib/core/bookkeeping/__tests__/voucher-owner.test.ts (21 cases), against real register rows. Added: the
component replacement and nedskrivning owners, another company's owner, a refused read, and what a list may ask for."""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping.voucher_owner import VoucherOwner, may_have_voucher_owner, resolve_voucher_owner, voucher_owner_or_null
from api.tests.bookkeeping.reverse_entry_harness import replica
from api.tests.fixtures.pg import Seeded, insert_posted_journal_entry, scalar, seed_company
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class Registers:
  """A company with register rows, and the owner of a verifikat that names them."""

  def __init__(self, session: AsyncSession, s: Seeded) -> None:
    self.session, self.s = session, s
    self.vouchers = 0
    self.arrivals = 0

  async def row(self, table: str, **values: Any) -> str:
    """One register row, with the triggers and foreign keys off."""
    values = {"id": uuid4(), "company_id": self.s.company_id, "user_id": self.s.user_id, **values}
    await replica(self.session, f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join(f':{c}' for c in values)})", **values)
    return str(values["id"])

  async def invoice(self, number: str, status: str) -> str:
    return await self.row("invoices", invoice_number=number, status=status, invoice_date=date(2026, 3, 1), due_date=date(2026, 4, 1))

  async def supplier_invoice(self, number: str | None, status: str, credited: UUID | None = None) -> str:
    self.arrivals += 1
    return await self.row(
      "supplier_invoices",
      supplier_id=uuid4(),
      arrival_number=self.arrivals,
      supplier_invoice_number=number,
      status=status,
      credited_invoice_id=credited,
      invoice_date=date(2026, 3, 1),
      due_date=date(2026, 4, 1),
    )

  async def accrual(self, description: str | None) -> str:
    return await self.row(
      "accrual_schedules",
      description=description,
      direction="expense",
      source_kind="manual",
      balance_account="1710",
      target_account="5010",
      total_amount=Decimal(6000),
      period_start=date(2026, 1, 1),
      period_end=date(2026, 6, 30),
      months=6,
    )

  async def asset(self, name: str, **values: Any) -> str:
    return await self.row(
      "assets",
      name=name,
      category="equipment",
      acquisition_date=date(2025, 1, 1),
      acquisition_cost=Decimal(100000),
      useful_life_months=60,
      bas_asset_account="1220",
      bas_accumulated_account="1229",
      bas_expense_account="7832",
      **values,
    )

  async def voucher(self, source_type: str, source_id: str | None = None, *, corrects: str | None = None, reverses: str | None = None) -> str:
    self.vouchers += 1
    entry = await insert_posted_journal_entry(self.session, self.s, voucher_number=self.vouchers, source_type="manual")
    await replica(
      self.session,
      """
        UPDATE journal_entries
           SET source_type = :t, source_id = CAST(:s AS uuid), correction_of_id = CAST(:o AS uuid), reverses_id = CAST(:r AS uuid)
         WHERE id = :id
      """,
      t=source_type,
      s=source_id,
      o=corrects,
      r=reverses,
      id=entry,
    )
    return str(entry)

  async def owner(self, source_type: str, source_id: str | None = None, *, entry_id: str | None = None) -> VoucherOwner | None:
    return await resolve_voucher_owner(self.session, self.s.company_id, {"id": entry_id or str(uuid4()), "source_type": source_type, "source_id": source_id})


@pytest_asyncio.fixture
async def r(session: AsyncSession) -> Registers:
  return Registers(session, await seed_company(session))


def matches(owner: VoucherOwner | None, **expected: Any) -> VoucherOwner:
  assert owner is not None
  assert {key: owner.get(key) for key in expected} == expected
  return owner


class TestResolveVoucherOwner:
  async def test_sends_an_issued_invoice_voucher_to_kreditera_on_the_invoice(self, r: Registers) -> None:
    invoice = await r.invoice("1043", "sent")
    owner = matches(
      await r.owner("invoice_created", invoice),
      kind="invoice",
      owner_id=invoice,
      label="1043",
      action="credit_invoice",
      href=f"/invoices/{invoice}",
      action_href=f"/invoices/{invoice}/credit",
      tool="gnubok_credit_invoice",
    )
    assert owner["hint_sv"] == (
      "Verifikationen hör till faktura 1043. Kreditera fakturan i stället, så följer fakturan, kundreskontran och periodiseringarna med."
    )
    assert owner["hint_en"] == (
      "This voucher belongs to invoice 1043. Credit the invoice instead, so the invoice, the receivables ledger and its accruals follow."
    )

  async def test_opens_an_invoice_that_is_already_credited_instead_of_offering_a_second_credit(self, r: Registers) -> None:
    invoice = await r.invoice("1043", "credited")
    page = f"/invoices/{invoice}"
    matches(await r.owner("invoice_created", invoice), action="open_invoice", href=page, action_href=page, tool=None)

  async def test_opens_a_customer_credit_note(self, r: Registers) -> None:
    note = await r.invoice("1050", "sent")
    matches(await r.owner("credit_note", note), kind="credit_note", action="open_invoice", href=f"/invoices/{note}")

  async def test_sends_an_attested_supplier_invoice_voucher_to_kreditera_on_its_page(self, r: Registers) -> None:
    invoice = await r.supplier_invoice("3744267", "approved")
    owner = matches(
      await r.owner("supplier_invoice_registered", invoice),
      kind="supplier_invoice",
      label="3744267",
      action="credit_supplier_invoice",
      href=f"/supplier-invoices/{invoice}",
      action_href=f"/supplier-invoices/{invoice}?action=credit",
      tool="gnubok_credit_supplier_invoice",
    )
    assert "leverantörsfaktura 3744267" in owner["hint_sv"]

  async def test_opens_a_paid_supplier_invoice_which_its_page_does_not_credit(self, r: Registers) -> None:
    invoice = await r.supplier_invoice(None, "paid")
    owner = matches(await r.owner("supplier_invoice_registered", invoice), action="open_supplier_invoice", href=f"/supplier-invoices/{invoice}", label=None)
    assert "hör till leverantörsfaktura." in owner["hint_sv"]

  @pytest.mark.parametrize("status", ["paid", "partially_paid"])
  async def test_tells_a_paid_supplier_invoice_its_page_does_not_change_the_voucher_not_angra_kreditering(self, r: Registers, status: str) -> None:
    invoice = await r.supplier_invoice("3744267", status)
    owner = matches(await r.owner("supplier_invoice_registered", invoice), action="open_supplier_invoice", tool=None)
    assert "dess sida ändrar inte verifikationen" in owner["hint_sv"]
    assert "its page does not change the voucher" in owner["hint_en"]
    assert "Ångra kreditering" not in owner["hint_sv"] and "Undo credit" not in owner["hint_en"]
    assert "gnubok_" not in owner["hint_sv"] + owner["hint_en"]

  async def test_sends_no_storno_of_a_paid_supplier_invoice_voucher_to_a_tool_that_refuses_a_storno(self, r: Registers) -> None:
    invoice = await r.supplier_invoice("3744267", "paid")
    registration = await r.voucher("supplier_invoice_registered", invoice)
    storno = await r.voucher("storno", invoice, reverses=registration)
    owner = matches(
      await resolve_voucher_owner(r.session, r.s.company_id, {"id": storno, "source_type": "storno", "source_id": invoice, "reverses_id": registration}),
      kind="supplier_invoice",
      owner_id=invoice,
      action="open_supplier_invoice",
    )
    assert "Ångra kreditering" not in owner["hint_sv"]
    assert "gnubok_" not in owner["hint_sv"]

  async def test_names_angra_kreditering_for_a_credited_supplier_invoice_whose_page_has_it(self, r: Registers) -> None:
    invoice = await r.supplier_invoice("3744267", "credited")
    owner = matches(await r.owner("supplier_invoice_registered", invoice), action="open_supplier_invoice", href=f"/supplier-invoices/{invoice}")
    assert "Ångra kreditering" in owner["hint_sv"]
    assert "Undo credit" in owner["hint_en"]

  async def test_names_no_angra_kreditering_for_a_registered_supplier_invoice_that_is_not_credited(self, r: Registers) -> None:
    invoice = await r.supplier_invoice(None, "registered")
    owner = matches(await r.owner("supplier_invoice_registered", invoice), action="open_supplier_invoice")
    assert "Ångra kreditering" not in owner["hint_sv"]
    assert "Undo credit" not in owner["hint_en"]

  async def test_sends_a_supplier_credit_note_to_the_invoice_it_credits_where_angra_kreditering_is(self, r: Registers) -> None:
    invoice = await r.supplier_invoice("3744267", "credited")
    note = await r.supplier_invoice("K-9", "credited", credited=UUID(invoice))
    owner = matches(await r.owner("supplier_credit_note", note), kind="supplier_credit_note", owner_id=note, href=f"/supplier-invoices/{invoice}")
    assert "Ångra kreditering" in owner["hint_sv"]

  async def test_opens_the_periodisering_a_dissolution_belongs_to(self, r: Registers) -> None:
    matches(
      await r.owner("accrual", await r.accrual("Hyra sep-mar")),
      kind="accrual_schedule",
      label="Hyra sep-mar",
      action="open_accrual",
      href="/bookkeeping/periodiseringar",
    )

  async def test_opens_the_payroll_run_labelled_by_its_period(self, r: Registers) -> None:
    run = await r.row("salary_runs", period_year=2026, period_month=9, payment_date=date(2026, 9, 25))
    matches(await r.owner("salary_payment", run), kind="salary_run", label="2026-09", href=f"/salary/runs/{run}", tool="gnubok_correct_salary_run")

  async def test_finds_the_asset_a_depreciation_verifikat_posts_through_its_register_row(self, r: Registers) -> None:
    entry, asset = str(uuid4()), await r.asset("Bil")
    await r.row(
      "depreciation_schedules", asset_id=UUID(asset), fiscal_period_id=r.s.fiscal_period_id, planned_depreciation=Decimal(4000), journal_entry_id=UUID(entry)
    )
    matches(await r.owner("year_end", entry_id=entry), kind="asset", owner_id=asset, label="Bil", action="open_asset")

  async def test_leaves_a_year_end_verifikat_without_a_depreciation_row_ownerless(self, r: Registers) -> None:
    assert await r.owner("year_end") is None

  async def test_finds_the_asset_an_avyttring_verifikat_books(self, r: Registers) -> None:
    entry = str(uuid4())
    asset = await r.asset("Bil", disposed_at=date(2026, 5, 1), disposed_proceeds=Decimal(0), disposal_journal_entry_id=UUID(entry))
    matches(await r.owner("system", entry_id=entry), kind="asset", owner_id=asset)

  async def test_finds_the_asset_whose_component_a_replacement_took_off_the_books(self, r: Registers) -> None:
    entry, asset = str(uuid4()), await r.asset("Fastighet")
    await r.row(
      "asset_components",
      asset_id=UUID(asset),
      name="Tak",
      cost=Decimal(50000),
      acquisition_date=date(2025, 1, 1),
      derecognised_at=date(2026, 5, 1),
      derecognition_journal_entry_id=UUID(entry),
    )
    matches(await r.owner("system", entry_id=entry), kind="asset", owner_id=asset, label="Fastighet")

  async def test_finds_the_asset_a_nedskrivning_wrote_down(self, r: Registers) -> None:
    entry, asset = str(uuid4()), await r.asset("Maskin")
    await r.row(
      "asset_value_adjustments",
      asset_id=UUID(asset),
      kind="impairment",
      adjustment_date=date(2026, 5, 1),
      fiscal_period_id=r.s.fiscal_period_id,
      amount=Decimal(1000),
      reason="Skada",
      expense_account="7730",
      accumulated_account="1228",
      journal_entry_id=UUID(entry),
    )
    matches(await r.owner("system", entry_id=entry), kind="asset", owner_id=asset, label="Maskin")

  async def test_gives_a_payment_voucher_no_owner_and_reads_nothing(self, r: Registers, monkeypatch: pytest.MonkeyPatch) -> None:
    invoice = await r.invoice("1043", "paid")
    refuse_reads(r.session, monkeypatch)
    assert await r.owner("invoice_paid", invoice) is None

  async def test_resolves_a_correction_of_a_dissolution_to_the_same_periodisering(self, r: Registers) -> None:
    schedule = await r.accrual("Hyra")
    original = await r.voucher("accrual", schedule)
    correction = await r.voucher("correction", corrects=original)
    owner = await resolve_voucher_owner(
      r.session, r.s.company_id, {"id": correction, "source_type": "correction", "source_id": None, "correction_of_id": original}
    )
    matches(owner, kind="accrual_schedule", owner_id=schedule)

  async def test_resolves_a_storno_of_an_invoice_voucher_to_the_invoice(self, r: Registers) -> None:
    invoice = await r.invoice("1043", "sent")
    original = await r.voucher("invoice_created", invoice)
    storno = await r.voucher("storno", invoice, reverses=original)
    # Only the id given: the chain is read off the row.
    matches(await resolve_voucher_owner(r.session, r.s.company_id, {"id": storno}), kind="invoice", owner_id=invoice)

  async def test_reads_the_source_columns_itself_when_only_the_id_is_given(self, r: Registers) -> None:
    entry = await r.voucher("accrual", await r.accrual(None))
    matches(await resolve_voucher_owner(r.session, r.s.company_id, {"id": entry}), kind="accrual_schedule", label=None)
    assert await resolve_voucher_owner(r.session, r.s.company_id, {"id": str(uuid4())}) is None

  async def test_answers_none_when_the_owner_row_is_gone_or_belongs_to_another_company(self, r: Registers, session: AsyncSession) -> None:
    assert await r.owner("invoice_created", str(uuid4())) is None
    other = Registers(session, await seed_company(session))
    assert await r.owner("invoice_created", await other.invoice("1043", "sent")) is None
    assert await r.owner("invoice_created") is None


def refuse_reads(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, error: Exception | None = None) -> None:
  async def execute(statement: Any, *_args: Any, **_kwargs: Any) -> Any:
    raise error or AssertionError(f"read: {statement}")

  monkeypatch.setattr(session, "execute", execute)


class TestVoucherOwnerOrNull:
  async def test_answers_none_instead_of_failing_the_action_it_rides_on(self, r: Registers, monkeypatch: pytest.MonkeyPatch) -> None:
    refuse_reads(r.session, monkeypatch, RuntimeError("connection reset"))
    assert await voucher_owner_or_null(r.session, r.s.company_id, {"id": str(uuid4())}) is None

  async def test_a_read_the_database_refuses_answers_none_and_leaves_the_transaction_usable(self, r: Registers) -> None:
    assert await voucher_owner_or_null(r.session, r.s.company_id, {"id": "not-a-uuid"}) is None
    assert await scalar(r.session, "SELECT 1") == 1

  async def test_the_resolver_reads_a_refused_owner_row_as_no_owner(self, r: Registers, monkeypatch: pytest.MonkeyPatch) -> None:
    refuse_reads(r.session, monkeypatch, DBAPIError("SELECT", {}, Exception("connection reset")))
    assert await r.owner("invoice_created", str(uuid4())) is None


def _asks(source_types: Sequence[str | None]) -> list[bool]:
  return [may_have_voucher_owner(t) for t in source_types]


async def test_a_list_asks_only_for_the_owned_source_types_and_their_chains() -> None:
  assert all(_asks(["invoice_created", "accrual", "year_end", "system", "salary_payment", "storno", "correction"]))
  assert not any(_asks(["manual", "invoice_paid", "import", "", None]))
