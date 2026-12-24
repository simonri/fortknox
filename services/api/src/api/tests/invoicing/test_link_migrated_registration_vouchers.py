"""Port of src/lib/invoices/__tests__/link-migrated-registration-vouchers.test.ts (58 cases).

The linker joins a migrated invoice to the SIE-imported verifikat that booked it in the source system (#1463): a link
is written only for exactly one posted, unclaimed, amount-corroborated verifikat; every other case stays NULL with a
reason, and journal tables are never written.

The TS queued one Supabase result per read. Here the reads run against real rows: a company with 2024 and 2025 fiscal
years, posted verifikat carrying source voucher refs and their lines, supplier and customer invoices. What the TS
asserted on the query chain is asserted on the database instead: the row that was (or was not) linked, the journal
rows before and after. Two states the triggers make impossible to build are served by patching that one read, as the
docstrings say. attachSupplierInvoiceSettlementVoucher was mocked in the TS and is faked the same way here.
"""

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.documents import voucher_ref_resolver as resolver
from api.invoices import attach_settlement_voucher
from api.invoices import link_migrated_registration_vouchers as module
from api.invoices.link_migrated_registration_vouchers import link_migrated_registration_vouchers
from api.invoices.register_booked_rules import rate_giving_back
from api.money import js_round2, round_ore
from api.tests.banking.match_fakes import insert_supplier_invoice
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_fiscal_period, insert_lines, post, seed_company
from api.tests.invoicing.conftest import insert_invoice, refuse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


def supplier_lines(total: float = 1000) -> list[Line]:
  """A standard supplier registration voucher: Dr 5010 800, Dr 2641 200, Cr 2440 1000."""
  net = round_ore(total * 0.8)
  vat = round_ore(Decimal(str(total)) - net)
  return [Line("5010", debit_amount=net), Line("2641", debit_amount=vat), Line("2440", credit_amount=Decimal(str(total)))]


def customer_lines(total: float = 1000) -> list[Line]:
  """A standard customer registration voucher: Dr 1510 1000, Cr 3001 800, Cr 2611 200."""
  net = round_ore(total * 0.8)
  vat = round_ore(Decimal(str(total)) - net)
  return [Line("1510", debit_amount=Decimal(str(total))), Line("3001", credit_amount=net), Line("2611", credit_amount=vat)]


class World:
  """The TS's queue, as rows: verifikat by label, invoices by label, and the linker run over this company."""

  def __init__(self, session: AsyncSession, seeded: Seeded, periods: dict[str, UUID]) -> None:
    self.session = session
    self.seeded = seeded
    self.periods = periods
    self.entries: dict[str, str] = {}
    self.labels: dict[str, str] = {}
    self.invoices: dict[str, str] = {}
    self._number = 0

  async def voucher(
    self,
    label: str,
    *,
    lines: Sequence[Line],
    series: str | None = "A",
    number: int | None = 329,
    period: str = "period-2025",
    entry_date: str = "2025-03-14",
    seeded: Seeded | None = None,
    reversed_copy: bool = False,
  ) -> str:
    """A posted, SIE-imported verifikat carrying source ref `<series><number>` (series None: a number-only ref).
    `reversed_copy`: the copy an SIE re-sync replaced, reversed by a storno that carries no source ref."""
    self._number += 1
    owner = seeded or self.seeded
    entry = await insert_draft_journal_entry(
      self.session,
      owner,
      voucher_number=self._number,
      entry_date=date.fromisoformat(entry_date),
      fiscal_period_id=self.periods[period] if owner is self.seeded else owner.fiscal_period_id,
    )
    await self.session.execute(
      text("UPDATE journal_entries SET source_voucher_series = :s, source_voucher_number = :n WHERE id = :id"), {"s": series, "n": number, "id": entry}
    )
    await insert_lines(self.session, entry, lines)
    await post(self.session, entry)
    self.entries[label] = str(entry)
    self.labels[str(entry)] = label
    if reversed_copy:
      storno = await self.voucher(f"storno-{label}", lines=lines, series=None, number=None, period=period, entry_date=entry_date)
      await self.session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :o"), {"s": storno, "o": entry})
    return str(entry)

  async def supplier_invoice(self, label: str, **columns: Any) -> str:
    invoice_id = str(await insert_supplier_invoice(self.session, self.seeded.company_id, self.seeded.user_id, supplier_invoice_number=f"F-{label}", **columns))
    self.invoices[label] = invoice_id
    return invoice_id

  async def customer_invoice(self, label: str, **columns: Any) -> str:
    invoice_id = str(
      await insert_invoice(self.session, self.seeded.company_id, self.seeded.user_id, **{"status": "sent", "invoice_number": f"F-{label}", **columns})
    )
    self.invoices[label] = invoice_id
    return invoice_id

  async def input(self, label: str, **over: Any) -> dict[str, Any]:
    """The TS's input(): supplier kind, ref A329, invoice date 2025-03-14, total 1000; the invoice row is created."""
    kind = over.get("kind", "supplier")
    invoice_id = self.invoices.get(label) or (await self.supplier_invoice(label) if kind == "supplier" else await self.customer_invoice(label))
    return {
      "invoiceId": invoice_id,
      "kind": kind,
      "sourceVoucher": {"series": "A", "number": 329},
      "invoiceDate": "2025-03-14",
      "totalSek": 1000,
      "invoiceNumber": f"F-{label}",
      **over,
    }

  async def run(self, invoices: list[dict[str, Any]], **options: Any) -> dict[str, Any]:
    result = await link_migrated_registration_vouchers(self.session, company_id=self.seeded.company_id, invoices=invoices, **options)
    for report in result["reports"]:
      for key in ("journalEntryId", "replacesJournalEntryId"):
        if key in report:
          report[key] = self.labels.get(report[key], report[key])
    return result

  async def registration(self, label: str) -> str | None:
    """The supplier invoice's registration_journal_entry_id, as the voucher's label."""
    value = (
      await self.session.execute(text("SELECT registration_journal_entry_id FROM supplier_invoices WHERE id = :id"), {"id": self.invoices[label]})
    ).scalar_one()
    return self.labels.get(str(value), str(value)) if value else None

  async def customer_link(self, label: str) -> str | None:
    value = (await self.session.execute(text("SELECT journal_entry_id FROM invoices WHERE id = :id"), {"id": self.invoices[label]})).scalar_one()
    return self.labels.get(str(value), str(value)) if value else None

  async def stored(self, label: str, columns: str, table: str = "invoices") -> tuple[Any, ...]:
    return tuple((await self.session.execute(text(f"SELECT {columns} FROM {table} WHERE id = :id"), {"id": self.invoices[label]})).one())

  async def journal_snapshot(self) -> list[Any]:
    return [
      tuple(row)
      for row in (
        await self.session.execute(
          text("""
            SELECT je.id, je.status, je.updated_at, je.reversed_by_id, l.id, l.debit_amount, l.credit_amount
            FROM journal_entries je LEFT JOIN journal_entry_lines l ON l.journal_entry_id = je.id
            WHERE je.company_id = :c ORDER BY je.id, l.id
          """),
          {"c": self.seeded.company_id},
        )
      ).all()
    ]


@pytest_asyncio.fixture
async def world(session: AsyncSession) -> World:
  seeded = await seed_company(session)
  periods = {
    "period-2024": await insert_fiscal_period(
      session, seeded.user_id, seeded.company_id, period_start=date(2024, 1, 1), period_end=date(2024, 12, 31), name="2024"
    ),
    "period-2025": await insert_fiscal_period(
      session, seeded.user_id, seeded.company_id, period_start=date(2025, 1, 1), period_end=date(2025, 12, 31), name="2025"
    ),
  }
  return World(session, seeded, periods)


class Spy:
  """Wraps a module function, recording each call's positional arguments after the session."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch, owner: Any, name: str) -> None:
    self.calls: list[tuple[Any, ...]] = []
    real = getattr(owner, name)

    async def wrapper(session: AsyncSession, *args: Any, **kwargs: Any) -> Any:
      self.calls.append(args)
      return await real(session, *args, **kwargs)

    monkeypatch.setattr(owner, name, wrapper)


class AttachMock:
  """vi.mock of attachSupplierInvoiceSettlementVoucher: records the params and answers `result`."""

  def __init__(self, result: Any) -> None:
    self.calls: list[dict[str, Any]] = []
    self.result = result

  async def __call__(self, session: AsyncSession, params: dict[str, Any]) -> Any:
    self.calls.append(params)
    return self.result


def meanwhile(monkeypatch: pytest.MonkeyPatch, statement: str, **params: Any) -> None:
  """Runs `statement` right after the draft read, the linker's last read: what another writer did before the write."""
  real = module._fetch_draft_ids

  async def read_then_change(session: AsyncSession, company_id: str, ids: list[str]) -> set[str]:
    drafts = await real(session, company_id, ids)
    await session.execute(text(statement), params)
    return drafts

  monkeypatch.setattr(module, "_fetch_draft_ids", read_then_change)


ZERO_COUNTS = {"scanned": 0, "linked": 0, "noRef": 0, "refNotFetched": 0, "unresolved": 0, "ambiguous": 0, "amountMismatch": 0, "alreadyLinked": 0}


class TestLinkMigratedRegistrationVouchers:
  async def test_returns_zeros_and_reads_nothing_for_an_empty_input(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    reads = Spy(monkeypatch, resolver, "fetch_source_ref_vouchers")
    periods = Spy(monkeypatch, resolver, "fetch_fiscal_periods")
    assert await world.run([]) == {**ZERO_COUNTS, "reports": []}
    assert reads.calls == periods.calls == []

  async def test_links_a_supplier_invoice_to_the_posted_verifikat_that_credits_2440_with_its_sek_total(self, world: World) -> None:
    await world.voucher("je-1", lines=supplier_lines())
    result = await world.run([await world.input("si-1")])

    assert result["linked"] == 1
    report = result["reports"][0]
    assert (report["invoiceId"], report["outcome"], report["journalEntryId"]) == (world.invoices["si-1"], "linked", "je-1")
    assert await world.registration("si-1") == "je-1"

  async def test_links_a_supplier_credit_note_on_its_payable_effect_never_on_the_stored_magnitude(self, world: World) -> None:
    # A supplier kreditfaktura's verifikat DEBITS 2440 (Dr 2440 1000, Cr 5010 800, Cr 2641 200), a net credit of -1000.
    # The row stores 1000 beside is_credit_note, so the callers pass the payable effect (purchasing's
    # supplierPayableEffectSek(1000, true), -1000).
    credit_lines = [Line("2440", debit_amount=1000), Line("5010", credit_amount=800), Line("2641", credit_amount=200)]
    await world.voucher("je-1", lines=credit_lines)
    mismatched = await world.run([await world.input("scn-1", totalSek=1000)])
    assert mismatched["reports"][0]["outcome"] == "amountMismatch"
    assert await world.registration("scn-1") is None

    linked = await world.run([await world.input("scn-1", totalSek=-1000)])
    assert (linked["reports"][0]["outcome"], linked["reports"][0]["journalEntryId"]) == ("linked", "je-1")
    assert await world.registration("scn-1") == "je-1"

  async def test_links_a_customer_invoice_to_the_posted_verifikat_that_debits_1510_with_its_sek_total(self, world: World) -> None:
    await world.voucher("je-2", lines=customer_lines(2500), number=12)
    await world.supplier_invoice("bystander")
    result = await world.run([await world.input("inv-1", kind="customer", sourceVoucher={"series": "A", "number": 12}, totalSek=2500)])

    assert result["linked"] == 1
    assert await world.customer_link("inv-1") == "je-2"
    assert await world.registration("bystander") is None

  async def draft(self, world: World) -> dict[str, Any]:
    await world.voucher("je-2", lines=customer_lines(2500), number=12)
    await world.customer_invoice("inv-1", status="draft")
    return await world.input("inv-1", kind="customer", sourceVoucher={"series": "A", "number": 12}, totalSek=2500)

  async def test_marks_a_draft_customer_invoice_sent_in_the_write_that_links_its_verifikat(self, world: World) -> None:
    # The source booked it, so it was issued there; a draft holding the verifikat booked the sale again on Skicka.
    result = await world.run([await self.draft(world)])

    assert (result["reports"][0]["outcome"], result["reports"][0]["reason"]) == ("linked", "registration voucher linked; the draft is marked sent")
    assert await world.customer_link("inv-1") == "je-2"
    assert await world.stored("inv-1", "status") == ("sent",)

  async def test_reports_a_draft_that_stopped_being_one_before_the_write_as_already_linked(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    invoice = await self.draft(world)
    meanwhile(monkeypatch, "UPDATE invoices SET status = 'cancelled' WHERE id = :id", id=invoice["invoiceId"])
    result = await world.run([invoice])

    assert (result["reports"][0]["outcome"], result["reports"][0]["reason"]) == (
      "alreadyLinked",
      "invoice already carried a registration link, or is no longer a draft",
    )
    assert await world.stored("inv-1", "status, journal_entry_id") == ("cancelled", None)

  async def test_says_a_dry_run_would_mark_the_draft_sent_and_writes_nothing(self, world: World) -> None:
    result = await world.run([await self.draft(world)], dry_run=True)

    assert (result["reports"][0]["outcome"], result["reports"][0]["reason"]) == ("linked", "would link; the draft is marked sent (dry run)")
    assert await world.stored("inv-1", "status, journal_entry_id") == ("draft", None)

  async def test_resolves_a_series_less_ref_when_exactly_one_verifikat_carries_the_number_in_that_year(self, world: World) -> None:
    await world.voucher("je-1", lines=supplier_lines())
    await world.voucher("je-old", lines=supplier_lines(), period="period-2024", entry_date="2024-03-14")
    result = await world.run([await world.input("si-1", sourceVoucher={"series": None, "number": 329})])

    assert result["linked"] == 1
    assert result["reports"][0]["journalEntryId"] == "je-1"

  async def test_reports_no_ref_and_writes_nothing_when_the_provider_named_no_voucher(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.voucher("je-1", lines=supplier_lines())
    lines = Spy(monkeypatch, module.entry_lines, "fetch_lines_by_entry_ids")
    result = await world.run([await world.input("si-1", sourceVoucher=None)])

    assert (result["noRef"], result["linked"], result["reports"][0]["outcome"]) == (1, 0, "noRef")
    assert result["reports"][0]["reason"] == "provider reported no booking voucher"
    assert await world.registration("si-1") is None
    # Only the two index reads happened.
    assert lines.calls == []

  async def test_reports_ref_not_fetched_not_no_ref_when_the_provider_detail_payload_was_never_fetched(self, world: World) -> None:
    await world.voucher("je-1", lines=supplier_lines())
    result = await world.run([await world.input("si-1", sourceVoucher=None, refNotFetched=True)])

    assert (result["refNotFetched"], result["noRef"], result["reports"][0]["outcome"]) == (1, 0, "refNotFetched")
    assert "not fetched" in result["reports"][0]["reason"]
    assert await world.registration("si-1") is None

  async def test_does_not_link_a_december_invoice_to_the_previous_years_same_numbered_voucher(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # Fortnox restarts numbering per year: an invoice dated 2024-12-28 the source booked in January 2025 carries FY2025's
    # B3; resolving in the invoice-date year finds FY2024's B3, an unrelated January-2024 voucher with the same amount.
    await world.voucher("je-wrong-year", lines=supplier_lines(), series="B", number=3, period="period-2024", entry_date="2024-01-10")
    lines = Spy(monkeypatch, module.entry_lines, "fetch_lines_by_entry_ids")
    result = await world.run([await world.input("si-1", sourceVoucher={"series": "B", "number": 3}, invoiceDate="2024-12-28")])

    assert (result["linked"], result["unresolved"]) == (0, 1)
    assert result["reports"][0]["reason"] == (
      "verifikat is dated 2024-01-10, 353 days before the invoice date 2024-12-28: outside the 14/90-day corridor, likely another year's voucher"
    )
    assert await world.registration("si-1") is None
    # Never reached the corroboration reads.
    assert lines.calls == []

  async def test_applies_the_date_corridor_to_series_less_refs_too(self, world: World) -> None:
    await world.voucher("je-far", lines=supplier_lines(), entry_date="2025-11-30")
    result = await world.run([await world.input("si-1", sourceVoucher={"series": None, "number": 329})])

    assert result["unresolved"] == 1
    assert "after the invoice date" in result["reports"][0]["reason"]

  async def test_accepts_a_verifikat_booked_a_few_weeks_after_or_a_few_days_before_the_invoice_date(self, world: World) -> None:
    await world.voucher("je-late", lines=supplier_lines(), entry_date="2025-04-30")
    await world.voucher("je-early", lines=supplier_lines(), number=330, entry_date="2025-03-04")
    result = await world.run([await world.input("si-1"), await world.input("si-2", sourceVoucher={"series": "A", "number": 330})])

    assert result["linked"] == 2
    assert (await world.registration("si-1"), await world.registration("si-2")) == ("je-late", "je-early")

  async def test_reports_unresolved_when_no_verifikat_carries_the_ref_in_the_invoice_year(self, world: World) -> None:
    await world.voucher("je-old", lines=supplier_lines(), period="period-2024", entry_date="2024-03-14")
    result = await world.run([await world.input("si-1")])

    assert (result["unresolved"], result["reports"][0]["outcome"]) == (1, "unresolved")
    assert "A329" in result["reports"][0]["reason"]
    assert await world.registration("si-1") is None

  async def test_reports_unresolved_when_no_fiscal_period_covers_the_invoice_date(self, world: World) -> None:
    await world.voucher("je-1", lines=supplier_lines())
    result = await world.run([await world.input("si-1", invoiceDate="2019-05-05")])

    assert result["unresolved"] == 1
    assert result["reports"][0]["reason"] == "no fiscal period covers invoice date 2019-05-05"

  async def test_reports_ambiguous_when_two_verifikat_in_the_year_carry_the_same_source_ref(self, world: World) -> None:
    await world.voucher("je-1", lines=supplier_lines())
    await world.voucher("je-1b", lines=supplier_lines())
    result = await world.run([await world.input("si-1")])

    assert (result["ambiguous"], result["reports"][0]["outcome"]) == (1, "ambiguous")
    assert await world.registration("si-1") is None

  async def test_reports_ambiguous_for_a_series_less_ref_when_several_dated_series_carry_the_total(self, world: World) -> None:
    await world.voucher("je-1", lines=supplier_lines(), series="A")
    await world.voucher("je-1b", lines=supplier_lines(), series="B")
    both = await world.run([await world.input("si-1", sourceVoucher={"series": None, "number": 329})])
    assert both["ambiguous"] == 1
    assert "2 series dated with the invoice; 2 of them carry the invoice total" in both["reports"][0]["reason"]
    assert await world.registration("si-1") is None

  async def test_reports_ambiguous_for_a_series_less_ref_when_none_of_the_dated_series_carries_the_total(self, world: World) -> None:
    # The second half of the TS case (a fresh queue): the same two series booking 500 and 700.
    await world.voucher("je-1", lines=supplier_lines(500), series="A")
    await world.voucher("je-1b", lines=supplier_lines(700), series="B")
    none = await world.run([await world.input("si-1", sourceVoucher={"series": None, "number": 329})])
    assert none["ambiguous"] == 1
    assert "0 of them carry the invoice total" in none["reports"][0]["reason"]
    assert await world.registration("si-1") is None

  async def test_picks_the_series_dated_with_the_invoice_when_a_series_less_number_is_carried_by_several(self, world: World) -> None:
    # Visma keeps kundfakturor in K and their payments in I, numbered independently, and names only the number.
    await world.voucher("je-k", lines=customer_lines(4156), series="K", number=1884, entry_date="2025-06-01")
    await world.voucher("je-i", lines=[Line("1930", debit_amount=4156), Line("1510", credit_amount=4156)], series="I", number=1884, entry_date="2025-04-01")
    result = await world.run(
      [await world.input("inv-1", kind="customer", sourceVoucher={"series": None, "number": 1884}, invoiceDate="2025-06-01", totalSek=4156)]
    )

    assert result["linked"] == 1
    assert result["reports"][0]["journalEntryId"] == "je-k"
    assert await world.customer_link("inv-1") == "je-k"

  async def test_picks_among_several_series_dated_with_the_invoice_the_one_that_books_its_total_on_1510(self, world: World) -> None:
    await world.voucher("je-k", lines=customer_lines(4156), series="K", number=1884, entry_date="2025-06-01")
    # The payment voucher nets the receivable the other way: Dr 1930, Cr 1510.
    await world.voucher("je-i", lines=[Line("1930", debit_amount=4156), Line("1510", credit_amount=4156)], series="I", number=1884, entry_date="2025-06-19")
    result = await world.run(
      [await world.input("inv-1", kind="customer", sourceVoucher={"series": None, "number": 1884}, invoiceDate="2025-06-01", totalSek=4156)]
    )

    assert result["linked"] == 1
    assert result["reports"][0]["journalEntryId"] == "je-k"
    assert await world.customer_link("inv-1") == "je-k"

  async def test_reports_ambiguous_for_both_invoices_when_they_resolve_to_the_same_verifikat(self, world: World) -> None:
    await world.voucher("je-1", lines=supplier_lines())
    result = await world.run([await world.input("si-1"), await world.input("si-2")])

    assert (result["ambiguous"], result["linked"]) == (2, 0)
    assert result["reports"][0]["reason"] == "2 migrated invoices resolve to the same verifikat"
    assert (await world.registration("si-1"), await world.registration("si-2")) == (None, None)

  async def test_reports_amount_mismatch_when_the_2440_net_credit_differs_from_the_invoice_total(self, world: World) -> None:
    await world.voucher("je-1", lines=supplier_lines(999))
    result = await world.run([await world.input("si-1", totalSek=1000)])

    assert result["amountMismatch"] == 1
    # JS prints the doubles as 999 and 1000, never 999.0.
    assert result["reports"][0]["reason"] == "net credit on 244x is 999 but the invoice total is 1000 SEK"
    assert await world.registration("si-1") is None

  async def test_does_not_link_a_foreign_currency_invoice_at_the_source_rate_when_its_row_cannot_be_read(self, world: World) -> None:
    # Within the band the invoice takes the booked amount instead (crm#1039), but the rate is derived from its row, and
    # this row is gone.
    await world.voucher("je-1", lines=supplier_lines(11240))
    result = await world.run([await world.input("si-1", invoiceId=str(uuid4()), totalSek=11200, currencyCode="EUR")])

    assert (result["amountMismatch"], result["linked"]) == (1, 0)
    report = result["reports"][0]
    assert report["reason"] == ("net credit on 244x is 11240 but the invoice total is 11200 SEK; the invoice is in EUR and its row cannot take the source rate")
    # The two amounts travel with the report, so the import review can show the difference without parsing the reason.
    assert (report["bookedSek"], report["expectedSek"]) == (11240, 11200)
    assert await world.registration("si-1") is None

  async def test_keeps_an_empty_currency_code_as_the_ts_nullish_fallback_did(self, world: World) -> None:
    # Port-only (invoicing gate): (currencyCode ?? 'SEK') keeps '', so the foreign-currency reason is reported, while
    # isForeignCurrency('') is false and no row is read.
    await world.voucher("je-1", lines=supplier_lines(999))
    result = await world.run([await world.input("si-1", totalSek=1000, currencyCode="")])

    assert result["reports"][0]["reason"] == (
      "net credit on 244x is 999 but the invoice total is 1000 SEK; the invoice is in  and its row cannot take the source rate"
    )

  async def test_reports_unresolved_never_links_on_a_kontantmetod_style_voucher_with_no_244x_line(self, world: World) -> None:
    # Cash-method companies book the expense on payment: Dr 5010 / Cr 1930. Not a registration voucher.
    await world.voucher("je-1", lines=[Line("5010", debit_amount=1000), Line("1930", credit_amount=1000)])
    result = await world.run([await world.input("si-1")])

    assert (result["unresolved"], result["amountMismatch"], result["linked"]) == (1, 0, 0)
    assert "no 244x line" in result["reports"][0]["reason"]
    assert await world.registration("si-1") is None

  async def test_reports_unresolved_for_a_customer_invoice_whose_named_voucher_has_no_151x_line(self, world: World) -> None:
    await world.voucher("je-1", lines=[Line("1930", debit_amount=1000), Line("3001", credit_amount=1000)])
    result = await world.run([await world.input("inv-1", kind="customer")])

    assert result["unresolved"] == 1
    assert "no 151x line" in result["reports"][0]["reason"]
    assert await world.customer_link("inv-1") is None

  async def test_reports_amount_mismatch_when_the_invoice_has_no_sek_total(self, world: World) -> None:
    await world.voucher("je-1", lines=supplier_lines())
    result = await world.run([await world.input("si-1", totalSek=None)])

    assert result["amountMismatch"] == 1
    assert result["reports"][0]["reason"] == "invoice has no SEK total to corroborate against"
    assert "bookedSek" not in result["reports"][0]

  async def test_tolerates_half_an_ore_and_sums_several_244x_lines(self, world: World) -> None:
    # journal_entry_lines stores two decimals, so the TS's 1000.004 debit is the 1000.00 the database keeps; the
    # tolerance is exercised by the invoice total.
    await world.voucher("je-1", lines=[Line("5010", debit_amount=1000), Line("2440", credit_amount=600), Line("2441", credit_amount=400)])
    result = await world.run([await world.input("si-1", totalSek=Decimal("1000.004"))])

    assert result["linked"] == 1
    assert await world.registration("si-1") == "je-1"

  async def test_reports_already_linked_when_another_invoice_already_references_the_verifikat(self, world: World) -> None:
    entry = await world.voucher("je-1", lines=supplier_lines())
    await world.supplier_invoice("si-other", registration_journal_entry_id=UUID(entry))
    result = await world.run([await world.input("si-1")])

    assert result["alreadyLinked"] == 1
    assert "another invoice" in result["reports"][0]["reason"]
    assert await world.registration("si-1") is None

  async def test_reports_already_linked_idempotent_re_run_when_the_invoice_itself_already_links_the_verifikat(self, world: World) -> None:
    entry = await world.voucher("je-1", lines=supplier_lines())
    await world.supplier_invoice("si-1", registration_journal_entry_id=UUID(entry))
    result = await world.run([await world.input("si-1")])

    assert result["alreadyLinked"] == 1
    assert "already links" in result["reports"][0]["reason"]
    assert await world.registration("si-1") == "je-1"

  async def test_reports_already_linked_when_the_null_guarded_update_matches_no_row(self, world: World) -> None:
    # The invoice already carries a link to another verifikat, which the referencing read (by THIS entry) cannot see.
    await world.voucher("je-1", lines=supplier_lines())
    elsewhere = await world.voucher("je-elsewhere", lines=supplier_lines(), number=900)
    await world.supplier_invoice("si-1", registration_journal_entry_id=UUID(elsewhere))
    result = await world.run([await world.input("si-1")])

    assert (result["alreadyLinked"], result["linked"]) == (1, 0)
    assert result["reports"][0]["reason"] == "invoice already carried a registration link"
    assert await world.registration("si-1") == "je-elsewhere"

  async def test_rejects_a_verifikat_the_company_scoped_status_read_does_not_return(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # The index read is company-scoped too, so a foreign verifikat can only reach the status read through a patched
    # index (the TS's queued voucher list): the other company's verifikat, served as this company's.
    other = await seed_company(world.session)
    await world.session.execute(
      text("UPDATE fiscal_periods SET period_start = '2025-01-01', period_end = '2025-12-31' WHERE id = :p"), {"p": other.fiscal_period_id}
    )
    await world.voucher("je-foreign", lines=supplier_lines(), seeded=other, entry_date="2025-03-14")
    real = resolver.fetch_source_ref_vouchers

    async def foreign_index(session: AsyncSession, company_id: Any) -> list[Any]:
      rows = await real(session, other.company_id)
      return [{**row, "fiscal_period_id": str(world.periods["period-2025"])} for row in rows]

    monkeypatch.setattr(resolver, "fetch_source_ref_vouchers", foreign_index)
    result = await world.run([await world.input("si-1")])

    assert result["unresolved"] == 1
    assert result["reports"][0]["reason"] == "verifikat not found in this company"
    assert await world.registration("si-1") is None

  async def test_rejects_a_verifikat_that_is_not_posted(self, world: World) -> None:
    entry = await world.voucher("je-1", lines=supplier_lines())
    storno = await world.voucher("storno", lines=supplier_lines(), number=901)
    await world.session.execute(text("UPDATE journal_entries SET status = 'reversed', reversed_by_id = :s WHERE id = :o"), {"s": storno, "o": entry})
    result = await world.run([await world.input("si-1")])

    assert result["unresolved"] == 1
    assert "reversed" in result["reports"][0]["reason"]

  async def test_reports_a_reversal_even_when_the_original_voucher_still_has_posted_status(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # A posted verifikat with reversed_by_id set is a state the storno flow never leaves behind (it moves both at once),
    # so the entry read is patched to serve it, as the TS's queue did.
    await world.voucher("je-1", lines=supplier_lines())
    real = module._fetch_entries

    async def half_reversed(session: AsyncSession, company_id: str, ids: list[str]) -> list[dict[str, Any]]:
      return [{**row, "reversed_by_id": "storno-1"} for row in await real(session, company_id, ids)]

    monkeypatch.setattr(module, "_fetch_entries", half_reversed)
    result = await world.run([await world.input("si-1")])

    assert (result["reports"][0]["outcome"], result["reports"][0]["reason"]) == ("unresolved", "verifikat has been reversed (storno)")
    assert await world.registration("si-1") is None

  async def test_dry_run_decides_without_writing(self, world: World) -> None:
    await world.voucher("je-1", lines=supplier_lines())
    result = await world.run([await world.input("si-1")], dry_run=True)

    assert result["linked"] == 1
    assert "dry run" in result["reports"][0]["reason"]
    assert await world.registration("si-1") is None

  async def test_throws_on_a_database_error_instead_of_reporting_a_phantom_outcome(self, world: World) -> None:
    await world.voucher("je-1", lines=supplier_lines())
    invoice = await world.input("si-1")
    async with refuse(world.session, "supplier_invoices", "UPDATE", "boom"):
      with pytest.raises(RuntimeError, match="boom"):
        # The savepoint keeps the test's transaction usable after the refused statement.
        async with world.session.begin_nested():
          await world.run([invoice])

  async def test_never_writes_to_journal_tables(self, world: World) -> None:
    await world.voucher("je-1", lines=supplier_lines())
    before = await world.journal_snapshot()
    result = await world.run([await world.input("si-1")])

    assert result["linked"] == 1
    assert await world.journal_snapshot() == before


async def test_limits_a_durable_batch_to_its_source_voucher_numbers_and_preserves_dry_run_safety(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
  await world.voucher("v1", lines=supplier_lines())
  numbers = Spy(monkeypatch, resolver, "fetch_vouchers_for_numbers")
  whole = Spy(monkeypatch, resolver, "fetch_source_ref_vouchers")
  result = await world.run([await world.input("i1")], bounded=True, dry_run=True)

  assert result["linked"] == 1
  assert numbers.calls == [(str(world.seeded.company_id), [329])]
  assert whole.calls == []
  assert await world.registration("i1") is None


class TestBokioCashPurchaseSourceReferences:
  async def cash(self, world: World) -> None:
    await world.voucher("cash", lines=[Line("4000", debit_amount=800), Line("2641", debit_amount=200), Line("1930", credit_amount=1000)])

  async def cash_input(self, world: World, **over: Any) -> dict[str, Any]:
    defaults: dict[str, Any] = {
      "currencyCode": "SEK",
      "sourceVoucher": {"series": "A", "number": 329, "date": "2025-03-14"},
      "settlement": {"sourcePaid": True, "userId": "user"},
    }
    return await world.input("paid", **{**defaults, **over})

  @pytest.fixture
  def attach(self, monkeypatch: pytest.MonkeyPatch) -> AttachMock:
    mock = AttachMock({"ok": True})
    monkeypatch.setattr(attach_settlement_voucher, "attach_supplier_invoice_settlement_voucher", mock)
    return mock

  async def test_attaches_settlement_evidence_without_writing_the_registration_fk(self, world: World, attach: AttachMock) -> None:
    await self.cash(world)
    report = (await world.run([await self.cash_input(world)]))["reports"][0]

    assert (report["outcome"], report["linkType"]) == ("linked", "settlement")
    call = attach.calls[0]
    assert (call["dryRun"], call["journalEntryId"], call["linkBasis"]) == (False, world.entries["cash"], "import_carried_over")
    assert await world.registration("paid") is None

  async def test_uses_the_source_entry_date_across_a_fiscal_year_boundary(self, world: World, attach: AttachMock) -> None:
    await self.cash(world)
    result = await world.run([await self.cash_input(world, invoiceDate="2024-12-20")], dry_run=True)

    assert result["linked"] == 1
    assert attach.calls[0]["dryRun"] is True

  async def test_reports_an_open_source_invoice_and_refuses_a_mismatched_source_date(self, world: World, attach: AttachMock) -> None:
    await self.cash(world)
    open_source = await world.run([await self.cash_input(world, settlement={"sourcePaid": False, "userId": "user"})])
    assert open_source["unresolved"] == 1
    assert attach.calls == []

    mismatched = await world.run([await self.cash_input(world, sourceVoucher={"series": "A", "number": 329, "date": "2025-03-15"})])
    assert mismatched["linked"] == 0
    assert attach.calls == []


class TestForeignCurrencyInvoicesAtTheSourceRate:
  """crm#1039. 1 000 EUR imported at our 11.20 (11 200.00 kr); the source booked 1510 at its own 11.2345 (11 234.50 kr),
  dated with the invoice."""

  SOURCE_RATE = {
    "total": 1000,
    "totalSek": 11234.5,
    "subtotalSek": 11234.5,
    "vatAmountSek": 0,
    "exchangeRate": 11.2345,
    "exchangeRateDate": "2025-03-14",
    "previousTotalSek": 11200,
    "previousExchangeRate": 11.2,
  }
  STORED = "exchange_rate, CAST(exchange_rate_date AS text), total_sek, subtotal_sek, vat_amount_sek"

  async def eur_customer(self, world: World, **columns: Any) -> dict[str, Any]:
    await world.voucher("je-eur", lines=[Line("1510", debit_amount=11234.5), Line("3105", credit_amount=11234.5)], series="B", number=501)
    await world.customer_invoice(
      "inv-eur",
      **{"currency": "EUR", "total": 1000, "subtotal": 1000, "vat_amount": 0, "total_sek": 11200, "exchange_rate": Decimal("11.2"), **columns},
    )
    return await world.input("inv-eur", kind="customer", sourceVoucher={"series": "B", "number": 501}, totalSek=11200, currencyCode="EUR")

  async def test_links_the_invoice_and_reports_the_sek_amount_the_verifikat_books_writing_nothing_in_a_dry_run(self, world: World) -> None:
    result = await world.run([await self.eur_customer(world)], dry_run=True)

    assert (result["linked"], result["amountMismatch"]) == (1, 0)
    report = result["reports"][0]
    assert (report["outcome"], report["journalEntryId"], report["sourceRate"]) == ("linked", "je-eur", self.SOURCE_RATE)
    # The rate gives the 1510 debit back the way the reskontra and the payment lines round it.
    assert js_round2(1000 * report["sourceRate"]["exchangeRate"]) == Decimal("11234.5")
    assert await world.stored("inv-eur", "journal_entry_id, total_sek, exchange_rate") == (None, 11200, Decimal("11.2"))

  async def test_writes_the_link_and_the_sek_amount_in_one_update_from_null(self, world: World) -> None:
    result = await world.run([await self.eur_customer(world)])

    assert (result["reports"][0]["outcome"], result["reports"][0]["reason"]) == ("linked", "registration voucher linked at the source rate")
    assert await world.customer_link("inv-eur") == "je-eur"
    assert await world.stored("inv-eur", self.STORED) == (Decimal("11.2345"), "2025-03-14", Decimal("11234.5"), Decimal("11234.5"), 0)

  async def test_writes_nothing_when_the_total_the_rate_was_derived_from_has_changed(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # The TS asserts `.eq('total', 1000)` on the same update.
    invoice = await self.eur_customer(world)
    meanwhile(monkeypatch, "UPDATE invoices SET total = 900, subtotal = 900 WHERE id = :id", id=invoice["invoiceId"])
    result = await world.run([invoice])

    assert (result["reports"][0]["outcome"], result["reports"][0]["reason"]) == (
      "alreadyLinked",
      "invoice already carried a registration link, or its total changed since it was read",
    )
    assert await world.stored("inv-eur", "journal_entry_id, exchange_rate") == (None, Decimal("11.2"))

  async def test_marks_a_draft_sent_in_the_same_write_that_takes_the_source_rate(self, world: World) -> None:
    result = await world.run([await self.eur_customer(world, status="draft")])

    assert (result["reports"][0]["outcome"], result["reports"][0]["reason"]) == (
      "linked",
      "registration voucher linked at the source rate; the draft is marked sent",
    )
    assert await world.customer_link("inv-eur") == "je-eur"
    assert await world.stored("inv-eur", "status, exchange_rate") == ("sent", Decimal("11.2345"))

  async def test_takes_a_supplier_credit_notes_magnitude_from_the_2440_debit(self, world: World) -> None:
    # 250 EUR, imported at 11.30 (2 825.00 kr); the verifikat debits 2440 with 2 811.25 kr, the source's 11.245.
    await world.voucher("je-cn", lines=[Line("2440", debit_amount=2811.25), Line("4010", credit_amount=2811.25)])
    await world.supplier_invoice(
      "scn-eur",
      currency="EUR",
      total=250,
      subtotal=250,
      vat_amount=0,
      total_sek=2825,
      exchange_rate=Decimal("11.3"),
      is_credit_note=True,
      remaining_amount=0,
      status="credited",
    )
    result = await world.run([await world.input("scn-eur", currencyCode="EUR", totalSek=-2825)], dry_run=True)

    report = result["reports"][0]
    assert (report["outcome"], report["journalEntryId"]) == ("linked", "je-cn")
    rate = report["sourceRate"]
    assert (rate["total"], rate["totalSek"], rate["subtotalSek"], rate["exchangeRate"]) == (250, 2811.25, 2811.25, 11.245)

  async def test_keeps_a_verifikat_more_than_ten_percent_from_the_sek_total_as_amount_mismatch(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.voucher("je-1", lines=supplier_lines(12500))
    rows = Spy(monkeypatch, module, "_fetch_foreign_invoice_rows")
    result = await world.run([await world.input("si-1", totalSek=11200, currencyCode="EUR")])

    assert result["amountMismatch"] == 1
    assert result["reports"][0]["reason"] == (
      "net credit on 244x is 12500 but the invoice total is 11200 SEK; the invoice is in EUR and the two are more than 10% apart, "
      + "so the verifikat is not this invoice at another rate"
    )
    assert "sourceRate" not in result["reports"][0]
    assert rows.calls == []
    assert await world.registration("si-1") is None

  async def test_never_re_rates_a_sek_invoice_whatever_the_difference(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.voucher("je-1", lines=supplier_lines(1001))
    rows = Spy(monkeypatch, module, "_fetch_foreign_invoice_rows")
    result = await world.run([await world.input("si-1", totalSek=1000, currencyCode="SEK")])

    assert result["amountMismatch"] == 1
    assert "sourceRate" not in result["reports"][0]
    assert rows.calls == []

  async def test_falls_back_to_the_plain_quotient_when_no_four_or_six_decimal_rate_gives_the_booked_amount_back(self, world: World) -> None:
    await world.voucher("je-big", lines=[Line("1510", debit_amount=Decimal("1688215.44")), Line("3105", credit_amount=Decimal("1688215.44"))])
    total = Decimal("162973.57")
    await world.customer_invoice("inv-big", currency="EUR", total=total, subtotal=total, vat_amount=0, total_sek=1688000, exchange_rate=Decimal("10.3575"))
    result = await world.run([await world.input("inv-big", kind="customer", totalSek=1688000, currencyCode="EUR")], dry_run=True)

    rate = result["reports"][0]["sourceRate"]["exchangeRate"]
    assert rate == 1688215.44 / 162973.57
    assert round_ore(162973.57 * rate) == Decimal("1688215.44")
    assert js_round2(162973.57 * rate) == Decimal("1688215.44")

  async def test_never_uses_the_band_to_choose_between_several_candidates_for_a_series_less_ref(self, world: World) -> None:
    # Two series carry number 329 dated with the invoice, both within 10% of its SEK total: only an exact amount may
    # pick one, so it stays ambiguous.
    await world.voucher("je-a", lines=supplier_lines(11240), series="A")
    await world.voucher("je-b", lines=supplier_lines(11180), series="B")
    result = await world.run([await world.input("si-1", sourceVoucher={"series": None, "number": 329}, totalSek=11200, currencyCode="EUR")])

    assert (result["ambiguous"], result["linked"]) == (1, 0)
    assert await world.registration("si-1") is None


class TestAFiscalYearAnSieReSyncReplaced:
  """Replacing a fiscal year by an SIE re-sync reverses every verifikat the previous import brought in and imports the
  year again: each source ref is then carried twice in that year, by the reversed first copy and by the live second one.
  Every re-synced ref used to stop as ambiguous, and invoices an earlier run had linked kept pointing at the copies."""

  async def copies(self, world: World, lines: Sequence[Line] | None = None, **copy: Any) -> None:
    lines = lines or customer_lines(2500)
    await world.voucher("je-copy", lines=lines, series="B", number=57, reversed_copy=True, **copy)
    await world.voucher("je-live", lines=lines, series="B", number=57)

  async def customer_input(self, world: World, label: str = "inv-1", **over: Any) -> dict[str, Any]:
    return await world.input(label, **{"kind": "customer", "sourceVoucher": {"series": "B", "number": 57}, "totalSek": 2500, **over})

  async def linked_to_copy(self, world: World, label: str = "inv-1", **columns: Any) -> None:
    await world.customer_invoice(label, journal_entry_id=UUID(world.entries["je-copy"]), **columns)

  async def test_resolves_the_live_copy_and_links_an_unlinked_invoice_from_null(self, world: World) -> None:
    await self.copies(world)
    result = await world.run([await self.customer_input(world)])

    assert result["ambiguous"] == 0
    report = result["reports"][0]
    assert (report["outcome"], report["journalEntryId"], report["reason"]) == ("linked", "je-live", "registration voucher linked")
    assert "replacesJournalEntryId" not in report
    assert await world.customer_link("inv-1") == "je-live"

  async def test_moves_the_link_of_an_invoice_that_still_points_at_the_reversed_copy(self, world: World) -> None:
    await self.copies(world)
    await self.linked_to_copy(world)
    result = await world.run([await self.customer_input(world)])

    assert result["linked"] == 1
    report = result["reports"][0]
    assert (report["outcome"], report["journalEntryId"], report["replacesJournalEntryId"], report["reason"]) == (
      "linked",
      "je-live",
      "je-copy",
      "registration voucher linked in place of its reversed copy",
    )
    assert await world.customer_link("inv-1") == "je-live"

  async def test_reports_the_move_in_a_dry_run_and_writes_nothing(self, world: World) -> None:
    await self.copies(world)
    await self.linked_to_copy(world)
    result = await world.run([await self.customer_input(world)], dry_run=True)

    report = result["reports"][0]
    assert (report["outcome"], report["journalEntryId"], report["replacesJournalEntryId"], report["reason"]) == (
      "linked",
      "je-live",
      "je-copy",
      "would move the link from its reversed copy (dry run)",
    )
    assert await world.customer_link("inv-1") == "je-copy"

  async def test_reports_a_moved_link_that_no_longer_applies_as_already_linked(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await self.copies(world)
    await self.linked_to_copy(world)
    meanwhile(monkeypatch, "UPDATE invoices SET journal_entry_id = NULL WHERE id = :id", id=world.invoices["inv-1"])
    result = await world.run([await self.customer_input(world)])

    report = result["reports"][0]
    assert (report["outcome"], report["reason"]) == ("alreadyLinked", "invoice no longer points at the reversed copy")
    assert "replacesJournalEntryId" not in report
    # From the reversed copy only: an invoice without a link is not linked by a move.
    assert await world.customer_link("inv-1") is None

  async def test_leaves_both_links_alone_when_another_invoice_holds_the_reversed_copy(self, world: World) -> None:
    await self.copies(world)
    await self.linked_to_copy(world, "inv-other")
    result = await world.run([await self.customer_input(world)])

    report = result["reports"][0]
    assert (report["outcome"], report["reason"]) == ("alreadyLinked", "a reversed copy of the verifikat is the registration voucher of another invoice")
    assert (await world.customer_link("inv-1"), await world.customer_link("inv-other")) == (None, "je-copy")

  async def test_moves_a_supplier_invoices_link_the_same_way(self, world: World) -> None:
    copy = await world.voucher("je-copy", lines=supplier_lines(), reversed_copy=True)
    await world.voucher("je-live", lines=supplier_lines())
    await world.supplier_invoice("si-1", registration_journal_entry_id=UUID(copy))
    result = await world.run([await world.input("si-1")])

    report = result["reports"][0]
    assert (report["outcome"], report["journalEntryId"], report["replacesJournalEntryId"]) == ("linked", "je-live", "je-copy")
    assert await world.registration("si-1") == "je-live"

  async def test_never_takes_a_reversed_copy_from_another_fiscal_year_for_this_ones(self, world: World) -> None:
    # The same source ref a year earlier, reversed and linked to this invoice, is not a copy of this year's verifikat.
    await self.copies(world, period="period-2024", entry_date="2024-03-14")
    await self.linked_to_copy(world)
    result = await world.run([await self.customer_input(world)])

    report = result["reports"][0]
    assert (report["outcome"], report["reason"]) == ("alreadyLinked", "invoice already carried a registration link")
    assert await world.customer_link("inv-1") == "je-copy"

  async def test_moves_the_link_at_the_source_rate_for_a_foreign_currency_invoice(self, world: World) -> None:
    await self.copies(world, [Line("1510", debit_amount=4405), Line("3105", credit_amount=4405)])
    await self.linked_to_copy(world, "inv-eur", currency="EUR", total=400, subtotal=400, vat_amount=0, total_sek=4398, exchange_rate=Decimal("10.995"))
    result = await world.run([await self.customer_input(world, "inv-eur", totalSek=4398, currencyCode="EUR")])

    report = result["reports"][0]
    assert (report["outcome"], report["replacesJournalEntryId"], report["reason"]) == (
      "linked",
      "je-copy",
      "registration voucher linked in place of its reversed copy at the source rate",
    )
    rate = report["sourceRate"]
    assert (rate["total"], rate["totalSek"], rate["exchangeRate"]) == (400, 4405, 11.0125)
    assert await world.customer_link("inv-eur") == "je-live"
    assert await world.stored("inv-eur", "total_sek, exchange_rate") == (4405, Decimal("11.0125"))

  async def test_reports_a_ref_only_reversed_copies_carry_as_unresolved_saying_so(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.voucher("je-copy", lines=customer_lines(2500), series="B", number=57, reversed_copy=True)
    lines = Spy(monkeypatch, module.entry_lines, "fetch_lines_by_entry_ids")
    result = await world.run([await self.customer_input(world)])

    assert (result["reports"][0]["outcome"], result["reports"][0]["reason"]) == (
      "unresolved",
      "source ref B57 is carried only by reversed (storno) verifikat in that fiscal year",
    )
    # Only the two index reads happened.
    assert lines.calls == []

  async def test_resolves_a_series_less_ref_past_the_reversed_copy_and_says_so_when_only_copies_carry_it(self, world: World) -> None:
    await world.voucher("je-copy", lines=customer_lines(2500), series="B", number=57, reversed_copy=True)
    invoice = await self.customer_input(world, sourceVoucher={"series": None, "number": 57})
    copies_only = await world.run([invoice])
    assert (copies_only["reports"][0]["outcome"], copies_only["reports"][0]["reason"]) == (
      "unresolved",
      "source number 57 is carried only by reversed (storno) verifikat in that fiscal year",
    )

    await world.voucher("je-live", lines=customer_lines(2500), series="B", number=57)
    resolved = await world.run([invoice])
    assert (resolved["reports"][0]["outcome"], resolved["reports"][0]["journalEntryId"]) == ("linked", "je-live")

  async def test_keeps_two_live_copies_of_one_ref_ambiguous_whatever_is_reversed_beside_them(self, world: World) -> None:
    await self.copies(world)
    await world.voucher("je-live-2", lines=customer_lines(2500), series="B", number=57)
    result = await world.run([await self.customer_input(world)])

    assert result["ambiguous"] == 1
    assert "more than one verifikat" in result["reports"][0]["reason"]
    assert await world.customer_link("inv-1") is None


class TestRateGivingBack:
  """Port-only: rateGivingBack's order of candidates; its own TS cases arrive with register-booked-invoice.test.ts."""

  @pytest.mark.parametrize(
    ("total", "total_sek", "stated", "rate"),
    [
      (7, 80, None, 11.4286),
      (300, 3334, None, 11.113333),
      (7, 80, 11.42857, 11.42857),
      (7, 80, 11.5, 11.4286),
      (7, -80, None, None),
      (0, 80, None, None),
      (0.001, 100, None, None),
    ],
  )
  def test_takes_the_first_rate_that_gives_the_booked_kronor_back(self, total: float, total_sek: float, stated: float | None, rate: float | None) -> None:
    assert rate_giving_back(total, total_sek, stated) == rate
