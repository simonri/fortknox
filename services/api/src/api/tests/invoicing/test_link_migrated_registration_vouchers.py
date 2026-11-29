"""Port of src/lib/invoices/__tests__/link-migrated-registration-vouchers.test.ts (36 cases).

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
from uuid import UUID

import pytest
import pytest_asyncio
from api.documents import voucher_ref_resolver as resolver
from api.invoices import attach_settlement_voucher
from api.invoices import link_migrated_registration_vouchers as module
from api.invoices.link_migrated_registration_vouchers import link_migrated_registration_vouchers
from api.money import round_ore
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
    number: int = 329,
    period: str = "period-2025",
    entry_date: str = "2025-03-14",
    seeded: Seeded | None = None,
  ) -> str:
    """A posted, SIE-imported verifikat carrying source ref `<series><number>` (series None: a number-only ref)."""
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
    return str(entry)

  async def supplier_invoice(self, label: str, **columns: Any) -> str:
    invoice_id = str(await insert_supplier_invoice(self.session, self.seeded.company_id, self.seeded.user_id, supplier_invoice_number=f"F-{label}", **columns))
    self.invoices[label] = invoice_id
    return invoice_id

  async def customer_invoice(self, label: str, **columns: Any) -> str:
    invoice_id = str(await insert_invoice(self.session, self.seeded.company_id, self.seeded.user_id, status="sent", invoice_number=f"F-{label}", **columns))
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
      if "journalEntryId" in report:
        report["journalEntryId"] = self.labels.get(report["journalEntryId"], report["journalEntryId"])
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

  async def test_explains_a_foreign_currency_mismatch_as_a_rate_difference_and_still_does_not_link(self, world: World) -> None:
    # total_sek comes from our Riksbanken index; the source booked 2440 at its own rate.
    await world.voucher("je-1", lines=supplier_lines(11240))
    result = await world.run([await world.input("si-1", totalSek=11200, currencyCode="EUR")])

    assert (result["amountMismatch"], result["linked"]) == (1, 0)
    assert result["reports"][0]["reason"] == (
      "net credit on 244x is 11240 but the invoice total is 11200 SEK; the invoice is in EUR, its SEK total uses our rate index and the source "
      + "booked at its own rate, so the amounts are not corroborated"
    )
    assert await world.registration("si-1") is None

  async def test_keeps_an_empty_currency_code_as_the_ts_nullish_fallback_did(self, world: World) -> None:
    # Port-only (invoicing gate): (currencyCode ?? 'SEK') keeps '', so the long foreign-currency reason is reported.
    await world.voucher("je-1", lines=supplier_lines(999))
    result = await world.run([await world.input("si-1", totalSek=1000, currencyCode="")])

    assert result["reports"][0]["reason"] == (
      "net credit on 244x is 999 but the invoice total is 1000 SEK; the invoice is in , its SEK total uses our rate index and the source "
      + "booked at its own rate, so the amounts are not corroborated"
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
    assert (attach.calls[0]["dryRun"], attach.calls[0]["journalEntryId"]) == (False, world.entries["cash"])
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
