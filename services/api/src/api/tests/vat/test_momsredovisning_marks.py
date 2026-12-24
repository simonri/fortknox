"""Port of src/lib/vat/__tests__/momsredovisning-marks.test.ts (crm#1849), on real verifikat: the declaration's own totals decide
which ones the momsredovisning shapes catch. The case for a database without the table (Vercel shipped code before the migration
ran) has no counterpart: Fortknox migrates first."""

from datetime import date
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.bookkeeping import period_status
from api.bookkeeping.period_status import PeriodStatusForDate
from api.invoices import service as invoices_service
from api.reports import vat_declaration
from api.reports.service import VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS
from api.tax import service as tax_service
from api.tests.fixtures.pg import Line, Seeded, insert_posted_journal_entry
from api.tests.vat.conftest import Filer
from api.vat import declaration_totals_rpc
from api.vat.momsredovisning_marks import (
  is_marked_not_momsredovisning,
  list_marked_in_period,
  mark_not_momsredovisning,
  preview_momsredovisning_mark,
  withdraw_not_momsredovisning,
)
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

DAY = "2026-09-30"
Q3 = {"start": "2026-07-01", "end": "2026-09-30"}
# A correction that moves output VAT to 1650 next to a sales correction: the lines of a partial omföring.
SHAPED = [
  Line("2611", debit_amount=Decimal(300)),
  Line("3001", debit_amount=Decimal(300)),
  Line("3988", credit_amount=Decimal(300)),
  Line("1650", credit_amount=Decimal(300)),
]
SALE = [Line("1930", debit_amount=Decimal(1250)), Line("3001", credit_amount=Decimal(1000)), Line("2611", credit_amount=Decimal(250))]


class Books:
  def __init__(self, filer: Filer, fiscal_period_id: UUID) -> None:
    self.filer = filer
    self.session = filer.session
    self.company_id = filer.company_id
    self.user_id = filer.user_id
    self.seeded = Seeded(filer.user_id, filer.company_id, fiscal_period_id)
    self.numbers = 157

  async def post(self, lines: list[Line] = SHAPED, *, day: str = DAY, **columns: Any) -> UUID:
    self.numbers += 1
    return await insert_posted_journal_entry(
      self.session,
      self.seeded,
      voucher_number=self.numbers,
      lines=lines,
      entry_date=date.fromisoformat(day),
      description="Rättelse: Offentliga bidrag för personal",
      **columns,
    )

  async def marks(self) -> list[tuple[Any, ...]]:
    rows = await self.session.execute(text("SELECT company_id, journal_entry_id, action, actor FROM vat_momsredovisning_marks ORDER BY created_at"))
    return [tuple(row) for row in rows]

  async def record(self, entry_id: UUID, action: Literal["not_momsredovisning", "withdrawn"], minute: int) -> None:
    """A mark at a chosen time: rows of one transaction share now()."""
    await self.session.execute(
      text(
        "INSERT INTO vat_momsredovisning_marks (company_id, journal_entry_id, action, actor, created_at)"
        + " VALUES (:c, :e, :a, :u, timestamptz '2026-10-01 10:00Z' + make_interval(mins => :m))"
      ),
      {"c": self.company_id, "e": entry_id, "a": action, "u": self.user_id, "m": minute},
    )

  async def file_q3(self) -> None:
    await self.filer.deadline(tax_period="2026-Q3", due_date="2026-11-12", is_completed=True, completed_at="2026-11-11T10:00:00+00:00", status="submitted")

  async def mark(self, entry_id: UUID) -> dict[str, Any]:
    return await mark_not_momsredovisning(self.session, self.company_id, self.user_id, entry_id)

  async def withdraw(self, entry_id: UUID) -> dict[str, Any]:
    return await withdraw_not_momsredovisning(self.session, self.company_id, self.user_id, entry_id)

  async def preview(self, entry_id: UUID, action: Literal["mark", "withdraw"]) -> dict[str, Any]:
    return await preview_momsredovisning_mark(self.session, self.company_id, entry_id, action)


@pytest_asyncio.fixture
async def books(filer: Filer, monkeypatch: pytest.MonkeyPatch) -> Books:
  async def no_shares(*_: Any) -> list[Any]:
    return []

  async def tax_accounts(*_: Any) -> list[str]:
    return ["1630"]

  monkeypatch.setattr(invoices_service, "vat_invoice_deferral_shares", no_shares)
  monkeypatch.setattr(tax_service, "skattekonto_shape_accounts", tax_accounts)
  await filer.years(("2026-01-01", "2026-12-31"))
  year = (await filer.session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c"), {"c": filer.company_id})).scalar_one()
  return Books(filer, year)


def refused(code: str) -> dict[str, Any]:
  return {"ok": False, "code": code}


class TestMark:
  async def test_records_the_mark_as_the_person_for_a_posted_verifikat_in_an_open_unfiled_period(self, books: Books) -> None:
    entry = await books.post()
    assert await books.mark(entry) == {"ok": True, "data": {"journal_entry_id": str(entry), "marked": True, "changed": True}}
    assert await books.marks() == [(books.company_id, entry, "not_momsredovisning", books.user_id)]
    assert await is_marked_not_momsredovisning(books.session, books.company_id, entry)

  async def test_the_declaration_reads_a_marked_verifikat(self, books: Books) -> None:
    entry = await books.post()
    before = await vat_declaration.fetch_vat_account_totals(books.session, books.company_id, DAY, DAY)
    assert "2611" not in before["totals"]
    await books.mark(entry)
    after = await vat_declaration.fetch_vat_account_totals(books.session, books.company_id, DAY, DAY)
    assert after["settlement_shaped_entries"] == []
    assert after["totals"]["2611"] == {"debit": 300, "credit": 0}

  async def test_asks_the_declarations_own_shapes_about_the_verifikats_day_with_its_account_lists(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[Any, ...]] = []
    real = declaration_totals_rpc.get_vat_declaration_totals

    async def spy(_session: Any, *args: Any) -> Any:
      asked.append(args)
      return await real(_session, *args)

    monkeypatch.setattr(declaration_totals_rpc, "get_vat_declaration_totals", spy)
    await books.mark(await books.post())
    day = date.fromisoformat(DAY)
    assert asked == [(books.company_id, day, day, [*VAT_ACCOUNTS, *VAT_SETTLEMENT_NET_ACCOUNTS], VAT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS)]

  async def test_refuses_a_verifikat_the_shapes_do_not_catch(self, books: Books) -> None:
    sale = await books.post(SALE)
    assert await books.mark(sale) == refused("VAT_MARK_NOT_SHAPE")
    # Another verifikat of the day is shaped, this one still is not.
    await books.post()
    assert await books.mark(sale) == refused("VAT_MARK_NOT_SHAPE")
    assert await books.marks() == []

  async def test_writes_nothing_when_the_verifikat_is_already_marked(self, books: Books) -> None:
    entry = await books.post()
    await books.record(entry, "not_momsredovisning", 0)
    assert await books.mark(entry) == {"ok": True, "data": {"journal_entry_id": str(entry), "marked": True, "changed": False}}
    assert len(await books.marks()) == 1

  async def test_marks_again_after_a_withdrawal(self, books: Books) -> None:
    entry = await books.post()
    await books.record(entry, "not_momsredovisning", 0)
    await books.record(entry, "withdrawn", 1)
    assert (await books.mark(entry))["data"]["changed"] is True
    assert len(await books.marks()) == 3

  async def test_refuses_a_verifikat_the_company_does_not_have(self, books: Books) -> None:
    assert await books.mark(uuid4()) == refused("JOURNAL_ENTRY_NOT_FOUND")

  async def test_refuses_a_draft_the_apps_own_momsredovisning_and_a_storno(self, books: Books) -> None:
    draft = uuid4()
    await books.session.execute(
      text(
        "INSERT INTO journal_entries (id, user_id, company_id, fiscal_period_id, voucher_number, entry_date, description, source_type, status)"
        + " VALUES (:id, :u, :c, :f, 0, :d, 'Utkast', 'manual', 'draft')"
      ),
      {"id": draft, "u": books.user_id, "c": books.company_id, "f": books.seeded.fiscal_period_id, "d": date.fromisoformat(DAY)},
    )
    assert await books.mark(draft) == refused("VAT_MARK_NOT_POSTED")
    original = await books.post()
    for columns, code in [
      ({"source_type": "vat_settlement"}, "VAT_MARK_TAGGED_SETTLEMENT"),
      ({"source_type": "storno", "reverses_id": original}, "VAT_MARK_STORNO"),
      ({"source_type": "manual", "reverses_id": await books.post()}, "VAT_MARK_STORNO"),
    ]:
      assert await books.mark(await books.post(**columns)) == refused(code)
    assert await books.marks() == []

  @pytest.mark.parametrize("status", ["closed", "locked"])
  async def test_refuses_a_closed_or_locked_period(self, books: Books, status: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = await books.post()

    async def shut(*_: Any) -> PeriodStatusForDate:
      return PeriodStatusForDate(period_id="p1", status=status, lock_date=None)

    monkeypatch.setattr(period_status, "resolve_period_status_for_date", shut)
    assert await books.mark(entry) == refused("VAT_MARK_PERIOD_LOCKED")
    assert await books.marks() == []

  async def test_refuses_a_verifikat_behind_the_company_lock_date(self, books: Books) -> None:
    entry = await books.post()
    await books.session.execute(text("UPDATE company_settings SET bookkeeping_locked_through = '2026-09-30' WHERE company_id = :c"), {"c": books.company_id})
    assert await books.mark(entry) == refused("VAT_MARK_PERIOD_LOCKED")

  async def test_refuses_a_verifikat_in_a_vat_period_already_filed(self, books: Books) -> None:
    entry = await books.post()
    await books.file_q3()
    assert await books.mark(entry) == refused("VAT_MARK_PERIOD_FILED")
    assert await books.marks() == []

  async def test_marks_a_verifikat_dated_outside_every_filed_period(self, books: Books) -> None:
    await books.file_q3()
    assert (await books.mark(await books.post(day="2026-10-05")))["ok"] is True


class TestWithdraw:
  async def test_records_the_withdrawal_as_the_person(self, books: Books) -> None:
    entry = await books.post()
    await books.record(entry, "not_momsredovisning", 0)
    assert await books.withdraw(entry) == {"ok": True, "data": {"journal_entry_id": str(entry), "marked": False, "changed": True}}
    assert (await books.marks())[-1] == (books.company_id, entry, "withdrawn", books.user_id)

  async def test_answers_not_found_when_nothing_is_marked(self, books: Books) -> None:
    entry = await books.post()
    assert await books.withdraw(entry) == refused("VAT_MARK_NOT_FOUND")
    await books.record(entry, "withdrawn", 0)
    assert await books.withdraw(entry) == refused("VAT_MARK_NOT_FOUND")
    assert len(await books.marks()) == 1

  async def test_refuses_a_withdrawal_in_a_filed_period_like_the_mark(self, books: Books) -> None:
    entry = await books.post()
    await books.record(entry, "not_momsredovisning", 0)
    await books.file_q3()
    assert await books.withdraw(entry) == refused("VAT_MARK_PERIOD_FILED")


class TestListMarkedInPeriod:
  async def test_lists_the_posted_verifikat_whose_latest_mark_is_not_momsredovisning(self, books: Books) -> None:
    marked = await books.post()
    withdrawn = await books.post()
    earlier = await books.post(day="2026-08-15")
    outside = await books.post(day="2026-10-01")
    annulled = await books.post()
    for entry in (marked, withdrawn, earlier, outside, annulled):
      await books.record(entry, "not_momsredovisning", 0)
    await books.record(withdrawn, "withdrawn", 1)
    # An annulled one nets out with its storno and cannot be withdrawn: not offered.
    await books.session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": annulled})

    assert await list_marked_in_period(books.session, books.company_id, Q3) == [
      {"journal_entry_id": str(earlier), "voucher_series": "A", "voucher_number": 160, "entry_date": "2026-08-15"},
      {"journal_entry_id": str(marked), "voucher_series": "A", "voucher_number": 158, "entry_date": DAY},
    ]

  async def test_is_empty_when_nothing_is_marked(self, books: Books) -> None:
    await books.record(await books.post(), "withdrawn", 0)
    assert await list_marked_in_period(books.session, books.company_id, Q3) == []


class TestPreview:
  async def test_names_the_verifikat_and_whether_it_is_marked_now(self, books: Books) -> None:
    entry = await books.post()
    preview = {
      "journal_entry_id": str(entry),
      "verifikat": "A158",
      "entry_date": DAY,
      "description": "Rättelse: Offentliga bidrag för personal",
      "marked_now": False,
    }
    assert await books.preview(entry, "mark") == {"ok": True, "preview": preview}
    assert await books.marks() == []
    await books.record(entry, "not_momsredovisning", 0)
    assert await books.preview(entry, "withdraw") == {"ok": True, "preview": {**preview, "marked_now": True}}
    assert len(await books.marks()) == 1

  async def test_refuses_what_the_commit_refuses(self, books: Books) -> None:
    assert await books.preview(uuid4(), "mark") == refused("JOURNAL_ENTRY_NOT_FOUND")
    assert await books.preview(await books.post(source_type="vat_settlement"), "mark") == refused("VAT_MARK_TAGGED_SETTLEMENT")
    entry = await books.post()
    await books.file_q3()
    assert await books.preview(entry, "mark") == refused("VAT_MARK_PERIOD_FILED")

  async def test_refuses_to_stage_a_mark_the_shapes_would_not_need(self, books: Books) -> None:
    assert await books.preview(await books.post(SALE), "mark") == refused("VAT_MARK_NOT_SHAPE")

  async def test_stages_a_withdrawal_without_asking_the_shapes(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = await books.post(SALE)
    await books.record(entry, "not_momsredovisning", 0)

    async def asked(*_: Any) -> Any:
      raise AssertionError("the shapes were asked")

    monkeypatch.setattr(vat_declaration, "fetch_vat_account_totals", asked)
    assert (await books.preview(entry, "withdraw"))["preview"]["marked_now"] is True

  async def test_refuses_to_stage_a_withdrawal_of_a_verifikat_that_carries_no_mark(self, books: Books) -> None:
    entry = await books.post()
    assert await books.preview(entry, "withdraw") == refused("VAT_MARK_NOT_FOUND")
    await books.record(entry, "withdrawn", 0)
    assert await books.preview(entry, "withdraw") == refused("VAT_MARK_NOT_FOUND")
