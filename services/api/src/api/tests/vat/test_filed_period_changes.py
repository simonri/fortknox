"""Port of src/lib/vat/__tests__/filed-period-changes.test.ts: what moved a filed momsdeklaration after it was filed, on
real verifikat, rättelser and filings.

Which verifikat the rutor leave out is asked of the ported SQL and compared with Accounted's own function (the pg_temp twin
of tests/vat/accounted_vat_totals.sql). reports' dynamic VAT accounts and the deferral shares answer what each case sets, as
the TS suite mocked them."""

from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices import service as invoices_service
from api.reports import vat_revenue_accounts
from api.reports.service import VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS
from api.tax import service as tax_service
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry
from api.tests.vat.conftest import Filer
from api.vat import filed_period_changes
from api.vat.declaration_totals_rpc import vat_declaration_special_entries
from api.vat.filed_period_changes import VatFilingChange, baseline_after_imports, filing_baseline, list_vat_filings_with_changes, with_changes_after_filing
from api.vat.filing_record import VatFilingRecord
from api.vat.schemas import VatFilingChange as VatFilingChangeSchema
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TWINS = (Path(__file__).parent / "accounted_vat_totals.sql").read_text()

JULY: VatFilingRecord = {
  "deadline_id": "11111111-1111-4111-8111-111111111111",
  "period_type": "monthly",
  "year": 2026,
  "period": 7,
  "tax_period": "2026-07",
  "period_start": "2026-07-01",
  "period_end": "2026-07-31",
  "filed_on": "2026-08-10",
  "source": "manual",
  "reference": None,
}


def debit(account: str, amount: float) -> Line:
  return Line(account, debit_amount=Decimal(str(amount)))


def credit(account: str, amount: float) -> Line:
  return Line(account, credit_amount=Decimal(str(amount)))


# A sale of 16 952 + 25 % moms.
SALE = [debit("1510", 21190), credit("3001", 16952), credit("2611", 4238)]


def imported(entry_id: str, batch: str, committed_at: str) -> dict[str, Any]:
  return {"id": entry_id, "source_type": "import", "import_batch_id": batch, "committed_at": committed_at, "created_at": committed_at}


class TestFilingBaseline:
  def test_starts_after_the_stockholm_day_a_hand_mark_was_filed_on(self) -> None:
    assert filing_baseline("2026-08-10", "2026-07-31") == "2026-08-10T21:59:59Z"

  def test_never_starts_before_the_period_has_ended(self) -> None:
    assert filing_baseline("2026-07-15", "2026-07-31") == "2026-07-31T21:59:59Z"

  def test_takes_the_exact_instant_of_a_later_signing_through_the_connection(self) -> None:
    assert filing_baseline("2026-08-10", "2026-07-31", "2026-10-05T18:30:43.000Z") == "2026-10-05T18:30:43.000Z"

  def test_takes_the_signing_instant_on_the_filed_day_itself(self) -> None:
    assert filing_baseline("2026-10-03", "2026-07-31", "2026-10-02T22:30:42.837Z") == "2026-10-02T22:30:42.837Z"

  def test_keeps_the_hand_mark_when_it_is_newer_than_the_signing(self) -> None:
    assert filing_baseline("2026-09-20", "2026-07-31", "2026-08-21T14:30:00Z") == "2026-09-20T21:59:59Z"


class TestBaselineAfterImports:
  def test_moves_past_the_first_import_batch_after_the_filing(self) -> None:
    entries = [
      imported("i1", "b1", "2026-09-01T10:00:00Z"),
      imported("i2", "b1", "2026-09-01T10:05:00Z"),
      imported("i3", "b2", "2026-09-03T09:00:00Z"),
    ]
    assert baseline_after_imports(entries, "2026-08-10T21:59:59Z") == "2026-09-01T10:05:00Z"

  def test_keeps_the_baseline_when_nothing_was_imported_after_it(self) -> None:
    entries = [{**imported("m1", "b1", "2026-09-01T10:00:00Z"), "source_type": "manual"}]
    assert baseline_after_imports(entries, "2026-08-10T21:59:59Z") == "2026-08-10T21:59:59Z"


class Ledger:
  """A company's verifikat, posted and corrected at chosen instants."""

  def __init__(self, filer: Filer, fiscal_period_id: UUID) -> None:
    self.session = filer.session
    self.company_id = filer.company_id
    self.user_id = filer.user_id
    self.seeded = Seeded(filer.user_id, filer.company_id, fiscal_period_id)
    self.shares: list[dict[str, Any]] = []
    self.numbers = 0

  async def post(self, lines: Sequence[Line], *, at: str, day: str = "2026-07-20", number: int | None = None, **columns: Any) -> UUID:
    self.numbers += 1
    return await insert_posted_journal_entry(
      self.session,
      self.seeded,
      voucher_number=number or 100 + self.numbers,
      lines=lines,
      entry_date=date.fromisoformat(day),
      committed_at=datetime.fromisoformat(at),
      **columns,
    )

  async def rattelse(self, entry_id: UUID, at: str, **columns: Any) -> None:
    row = {"company_id": self.company_id, "journal_entry_id": entry_id, "created_at": datetime.fromisoformat(at), "actor": self.user_id, **columns}
    marks = ", ".join(f"CAST(:{name} AS jsonb)" if name.endswith("_lines") else f":{name}" for name in row)
    await self.session.execute(text(f"INSERT INTO journal_entry_rattelse_log ({', '.join(row)}) VALUES ({marks})"), row)

  async def corrected(self, entry_id: UUID, at: str, struck: str, added: str) -> None:
    await self.rattelse(entry_id, at, rattelse_type="lines", struck_lines=struck, added_lines=added)

  async def redated(self, entry_id: UUID, at: str, old: str, new: str) -> None:
    await self.rattelse(entry_id, at, rattelse_type="metadata", old_entry_date=date.fromisoformat(old), new_entry_date=date.fromisoformat(new))

  def defers(self, entry_id: UUID, share: int = 1, accrued_share: int = 0) -> None:
    """Invoicing reads the verifikat's interim lines as a sale on 3001 (vat_invoice_deferral_shares)."""
    self.shares.append({"journal_entry_id": entry_id, "target_account": "3001", "share": Decimal(share), "accrued_share": Decimal(accrued_share)})

  async def change(self) -> VatFilingChange | None:
    (record,) = await with_changes_after_filing(self.session, self.company_id, [JULY])
    change = record["changed_after_filing"]
    if change is not None:
      VatFilingChangeSchema.model_validate(change)
    return change

  async def rutor_change(self) -> dict[str, Decimal]:
    change = await self.change()
    assert change is not None
    return change["rutor_change"]


def lines_json(*lines: tuple[str, float, float]) -> str:
  return "[" + ", ".join(f'{{"account_number": "{a}", "debit_amount": {d}, "credit_amount": {c}}}' for a, d, c in lines) + "]"


@pytest_asyncio.fixture
async def ledger(filer: Filer, monkeypatch: pytest.MonkeyPatch) -> Ledger:
  await filer.years(("2026-01-01", "2026-12-31"))
  year = (await filer.session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": filer.company_id})).scalar_one()
  ledger = Ledger(filer, year)
  connection = await filer.session.connection()
  for statement in TWINS.split("-- @@statement"):
    await connection.exec_driver_sql(statement)

  async def no_own_classification(session: AsyncSession, company_id: Any) -> dict[str, Any]:
    return {"mappingByAccount": {}, "explicitAccounts": set()}

  async def shares(session: AsyncSession, company_id: UUID) -> list[dict[str, Any]]:
    return ledger.shares

  async def tax_accounts(session: AsyncSession, company_id: UUID) -> list[str]:
    return ["1630"]

  monkeypatch.setattr(vat_revenue_accounts, "fetch_dynamic_vat_accounts", no_own_classification)
  monkeypatch.setattr(invoices_service, "vat_invoice_deferral_shares", shares)
  monkeypatch.setattr(tax_service, "skattekonto_shape_accounts", tax_accounts)
  return ledger


@pytest.mark.asyncio
class TestWithChangesAfterFiling:
  async def test_reads_nothing_for_a_company_with_no_filings(self) -> None:
    unread: Any = None
    assert await with_changes_after_filing(unread, uuid4(), []) == []

  async def test_names_a_verifikat_posted_into_the_filed_month_afterwards(self, ledger: Ledger) -> None:
    at = "2026-10-24T18:29:38+00:00"
    sale = await ledger.post(SALE, at=at, day="2026-07-29", number=2, voucher_series="B", source_type="invoice_created")
    settlement = [debit("2611", 4238), credit("2650", 4238)]
    await ledger.post(settlement, at="2026-10-24T19:00:00Z", source_type="vat_settlement")
    # Untagged, but shaped as a momsredovisning.
    shaped = await ledger.post(settlement, at="2026-10-24T19:05:00Z")
    # Outside the month, and before the filing.
    await ledger.post(SALE, at=at, day="2026-08-01")
    await ledger.post(SALE, at="2026-08-10T21:59:59Z")

    moved = {"ruta05": 16952, "ruta10": 4238, "ruta49": 4238}
    assert await ledger.change() == {
      "changed_after": "2026-08-10T21:59:59Z",
      "rutor_change": moved,
      "verifikat": [{"journal_entry_id": str(sale), "voucher": "B2", "entry_date": "2026-07-29", "changed_at": at, "kind": "posted", "rutor_change": moved}],
    }

    start, end = date(2026, 7, 1), date(2026, 7, 31)
    special = await vat_declaration_special_entries(ledger.session, ledger.company_id, start, end, VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS)
    assert {"journal_entry_id": str(shaped), "reason": "momsredovisning_shape"} in special
    twin = await ledger.session.execute(
      text("""
        SELECT journal_entry_id::text, reason FROM pg_temp.vat_declaration_special_entries(
          :c, :s, :e, CAST(:ruta AS text[]), CAST(:net AS text[]), CAST(:ruta AS text[]), CAST(:net AS text[]))
      """),
      {"c": ledger.company_id, "s": start, "e": end, "ruta": VAT_ACCOUNTS, "net": VAT_SETTLEMENT_NET_ACCOUNTS},
    )
    assert sorted((row["journal_entry_id"], row["reason"]) for row in special) == sorted(map(tuple, twin))

  async def test_counts_the_periodiserad_part_of_a_late_invoice_as_sale(self, ledger: Ledger) -> None:
    # crm#1919: 4 000 on 3001 and 12 000 periodiserad on 2970, 25 % moms on both.
    lines = [debit("1510", 20000), credit("2970", 12000), credit("3001", 4000), credit("2611", 4000)]
    ledger.defers(await ledger.post(lines, at="2026-10-24T18:29:38Z", day="2026-07-29", source_type="invoice_created"))
    assert await ledger.rutor_change() == {"ruta05": 16000, "ruta10": 4000, "ruta49": 4000}

  async def test_leaves_a_release_of_a_periodiserad_line_out_also_when_moved_out_of_the_period(self, ledger: Ledger) -> None:
    # Different amounts, so neither can hide the other: read off the accounts alone, the late release adds 2 000 and the moved
    # one takes 3 000 away.
    release = await ledger.post([debit("2970", 2000), credit("3001", 2000)], at="2026-10-24T18:29:38Z", day="2026-07-01", source_type="accrual")
    moved_out = await ledger.post([debit("2970", 3000), credit("3001", 3000)], at="2026-07-01T08:00:00Z", day="2026-08-01", source_type="accrual")
    await ledger.redated(moved_out, "2026-10-24T19:00:00Z", "2026-07-01", "2026-08-01")
    assert await ledger.rutor_change() == {"ruta05": -1000}
    ledger.defers(release)
    ledger.defers(moved_out)
    assert await ledger.change() is None

  async def test_leaves_out_the_month_of_an_upplupen_intakt_booked_afterwards(self, ledger: Ledger) -> None:
    # An August invoice for July work: its July month, Dr 1790 / Cr 3001 on 2026-07-31, is posted with the invoice, after July
    # was filed. The sale and its moms are the invoice's, in August; July holds nothing of it.
    month = await ledger.post([debit("1790", 8000), credit("3001", 8000)], at="2026-08-20T09:00:00Z", day="2026-07-31", source_type="accrual")
    assert await ledger.rutor_change() == {"ruta05": 8000}
    ledger.defers(month, share=0, accrued_share=1)
    assert await ledger.change() is None

  async def test_moves_no_ruta_when_a_rattelse_changes_what_a_release_releases(self, ledger: Ledger) -> None:
    release = await ledger.post([debit("2970", 1500), credit("3001", 1500)], at="2026-07-01T08:00:00Z", day="2026-07-01", source_type="accrual")
    ledger.defers(release)
    await ledger.corrected(release, "2026-09-01T12:00:00Z", lines_json(("2970", 2000, 0), ("3001", 0, 2000)), lines_json(("2970", 1500, 0), ("3001", 0, 1500)))
    assert await ledger.change() is None

  async def test_counts_the_sale_a_rattelse_of_a_release_adds(self, ledger: Ledger) -> None:
    lines = [debit("2970", 2000), credit("3001", 2000), debit("1510", 1250), credit("3001", 1000), credit("2611", 250)]
    release = await ledger.post(lines, at="2026-07-01T08:00:00Z", day="2026-07-01", source_type="accrual")
    ledger.defers(release)
    await ledger.corrected(release, "2026-09-01T12:00:00Z", "[]", lines_json(("1510", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)))
    assert await ledger.rutor_change() == {"ruta05": 1000, "ruta10": 250, "ruta49": 250}

  async def test_leaves_the_posted_bokslut_out(self, ledger: Ledger) -> None:
    bokslut = await ledger.post([debit("3001", 16952), credit("8999", 16952)], at="2026-10-01T08:00:00Z", source_type="year_end")
    assert await ledger.rutor_change() == {"ruta05": -16952}
    await ledger.session.execute(text("SET LOCAL session_replication_role = replica"))
    await ledger.session.execute(text("UPDATE fiscal_periods SET closing_entry_id = :e WHERE company_id = :c"), {"e": bokslut, "c": ledger.company_id})
    await ledger.session.execute(text("SET LOCAL session_replication_role = origin"))
    assert await ledger.change() is None

  async def test_counts_an_inline_rattelse_of_a_verifikat_the_filing_already_read(self, ledger: Ledger) -> None:
    lines = [debit("5410", 500), debit("2641", 125), credit("1930", 625)]
    purchase = await ledger.post(lines, at="2026-08-01T09:00:00Z", day="2026-07-15", number=4)
    struck = lines_json(("5410", 400, 0), ("2641", 100, 0), ("1930", 0, 500))
    await ledger.corrected(purchase, "2026-09-01T12:00:00Z", struck, lines_json(("5410", 500, 0), ("2641", 125, 0), ("1930", 0, 625)))
    change = await ledger.change()
    assert change is not None
    assert change["rutor_change"] == {"ruta48": 25, "ruta49": -25}
    assert [(v["journal_entry_id"], v["kind"], v["voucher"]) for v in change["verifikat"]] == [(str(purchase), "rattelse", "A4")]

  async def test_does_not_count_a_rattelse_twice_on_a_verifikat_posted_after_the_filing(self, ledger: Ledger) -> None:
    late = await ledger.post(SALE, at="2026-10-24T18:29:38Z", day="2026-07-29")
    await ledger.corrected(late, "2026-10-25T08:00:00Z", lines_json(("2611", 0, 1000)), lines_json(("2611", 0, 4238)))
    assert await ledger.rutor_change() == {"ruta05": 16952, "ruta10": 4238, "ruta49": 4238}

  async def test_counts_a_verifikat_redated_into_the_filed_month(self, ledger: Ledger) -> None:
    # Posted on the filed day, dated in August, then re-dated into July.
    lines = [debit("1930", 1250), credit("3001", 1000), credit("2611", 250)]
    moved = await ledger.post(lines, at="2026-08-10T08:00:00Z", day="2026-07-31")
    await ledger.redated(moved, "2026-08-13T06:51:02Z", "2026-08-09", "2026-07-31")
    change = await ledger.change()
    assert change is not None
    assert change["rutor_change"] == {"ruta05": 1000, "ruta10": 250, "ruta49": 250}
    assert [(v["journal_entry_id"], v["kind"]) for v in change["verifikat"]] == [(str(moved), "redated")]

  @pytest.mark.parametrize("as_text", [True, False])
  async def test_takes_a_corrected_declaration_signed_through_the_connection_as_the_latest_filing(self, ledger: Ledger, as_text: bool) -> None:
    await ledger.post(SALE, at="2026-10-24T18:29:38Z", day="2026-07-29")
    state = "CAST(:v AS jsonb)" if not as_text else "to_jsonb(CAST(:v AS text))"
    await ledger.session.execute(
      text(f"INSERT INTO extension_data (company_id, user_id, extension_id, key, value) VALUES (:c, :u, 'skatteverket', 'submission_202607', {state})"),
      {"c": ledger.company_id, "u": ledger.user_id, "v": '{"status": "signed", "updatedAt": "2026-10-25T10:00:00.000Z"}'},
    )
    assert await ledger.change() is None

  async def test_treats_history_imported_after_the_filing_as_the_books_as_filed(self, ledger: Ledger) -> None:
    await ledger.post(SALE, at="2026-09-01T10:00:00Z", day="2026-07-05", source_type="import")
    lines = [debit("6110", 800), debit("2641", 200), credit("1930", 1000)]
    after = await ledger.post(lines, at="2026-09-02T10:00:00Z", day="2026-07-31")
    change = await ledger.change()
    assert change is not None
    assert change["changed_after"] == "2026-09-01T10:00:00+00:00"
    assert change["rutor_change"] == {"ruta48": 200, "ruta49": -200}
    assert [v["journal_entry_id"] for v in change["verifikat"]] == [str(after)]

  async def test_keeps_the_filing_list_when_the_changes_cannot_be_read(self, ledger: Ledger, filer: Filer, monkeypatch: pytest.MonkeyPatch) -> None:
    await filer.deadline(
      tax_deadline_type="moms_monthly",
      tax_period="2026-07",
      due_date="2026-09-14",
      is_completed=True,
      completed_at="2026-08-10T10:00:00+00:00",
      status="submitted",
    )
    await ledger.post(SALE, at="2026-10-24T18:29:38Z")
    (read,) = await list_vat_filings_with_changes(ledger.session, ledger.company_id)
    assert read["changed_after_filing"] is not None

    async def timeout(session: AsyncSession, *args: Any) -> Any:
      await session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(filed_period_changes, "vat_declaration_special_entries", timeout)
    assert await list_vat_filings_with_changes(ledger.session, ledger.company_id) == [{**read, "changed_after_filing": None}]
    assert (await ledger.session.execute(text("SELECT 1"))).scalar_one() == 1

  async def test_answers_none_for_a_filed_period_nothing_touched_since(self, ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unread(*args: Any) -> Any:
      raise AssertionError("read")

    monkeypatch.setattr(filed_period_changes, "vat_declaration_special_entries", unread)
    monkeypatch.setattr(invoices_service, "vat_invoice_deferral_shares", unread)
    records = await with_changes_after_filing(ledger.session, ledger.company_id, [JULY])
    assert records == [{**JULY, "changed_after_filing": None}]
