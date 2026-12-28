"""Port of src/lib/import/__tests__/sie-reimport-closed-year.test.ts. The SIE export writes #RES 0 of a closed year before
the resultatavslut and keeps that voucher in #VER, and importing the file again must book nothing extra (crm#1727). When
vouchers are skipped, the migration adjustment compares #RES with what was imported: with the resultatavslut left in, every
result account's delta was the whole year's result, booked a second time.

The re-imports read the exported year as exported() writes it; that the export writes it so waits for the export."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from api.reports.sie_export import generate_sie_export
from api.sie.import_entries import build_sie_migration_adjustment_entry, movements_before_result_closing, result_closing_movements_of
from api.sie.parser import parse_sie_file
from api.sie.voucher_preparation import prepare_sie_vouchers
from api.tests.fixtures.pg import Line, Seeded, insert_fiscal_period, insert_posted_journal_entry, seed_company
from api.tests.import_export.sie_files import sie
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

type Lines = list[tuple[str, int]]

# 2024: two sales, depreciation booked as a year_end entry, and the closing voucher.
VOUCHERS: list[tuple[date, Lines]] = [
  (date(2024, 3, 1), [("1930", 500), ("3001", -500)]),
  (date(2024, 6, 1), [("1930", 300), ("3001", -300)]),
  (date(2024, 12, 31), [("7832", 100), ("1229", -100)]),
]
# The resultatavslut zeroes the result accounts; a previous system books the result Dr 8999 / Cr 2099 (crm#1869).
CLOSINGS: dict[str, Lines] = {
  "zeroing": [("3001", 800), ("7832", -100), ("2099", -700)],
  "through 8999": [("8999", 700), ("2099", -700)],
}
RESULTS = {
  "zeroing": ("#RES 0 3001 -800.00", "#RES 0 7832 100.00"),
  "through 8999": ("#RES 0 3001 -800.00", "#RES 0 7832 100.00", "#RES 0 8999 700.00"),
}


def exported(closing: str) -> str:
  vouchers = []
  for number, (day, lines) in enumerate([*VOUCHERS, (date(2024, 12, 31), CLOSINGS[closing])], start=1):
    vouchers += [f'#VER "A" {number} {day:%Y%m%d} "e{number}"', "{", *(f"#TRANS {account} {{}} {amount}.00" for account, amount in lines), "}"]
  balances = ("#UB 0 1229 -100.00", "#UB 0 1930 800.00", "#UB 0 2099 -700.00")
  return sie("#FLAGGA 0", '#PROGRAM "Fortknox" "1.0"', "#SIETYP 4", "#RAR 0 20240101 20241231", *balances, *RESULTS[closing], *vouchers)


def reimport_skipping_a2(content: str, *, guarded: bool = True) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
  """What the import takes for the resultatavslut, and what the adjustment for the skipped sale A2 books."""
  parsed = parse_sie_file(content)
  used = {line["account"] for voucher in parsed["vouchers"] for line in voucher["lines"]}
  used |= {balance["account"] for balance in parsed["closingBalances"] + parsed["resultBalances"]}
  accounts = {account: account for account in used}
  prepared = prepare_sie_vouchers(parsed, accounts, "A", "import-1", start_ordinal=0, account_ids={account: f"acc-{account}" for account in used})
  booked = [entry for entry in prepared["preparedEntries"] if entry["sourceNumber"] != 2]
  assert len(booked) == 3
  net: dict[str, Decimal] = defaultdict(Decimal)
  for entry in booked:
    for line in entry["lines"]:
      net[line["account_number"]] += line["debit_amount"] - line["credit_amount"]
  closing = result_closing_movements_of(booked, parsed["stats"]["fiscalYearEnd"], "2099") if guarded else {}
  skipped: list[dict[str, Any]] = [{"voucherId": "A 2", "date": "2024-06-01", "reason": "unmapped"}]
  adjustment = build_sie_migration_adjustment_entry("fp-1", parsed, accounts, net, skipped, 1, closing)
  lines = adjustment.input["lines"] if adjustment.input else []
  return dict(closing), {line["account_number"]: Decimal(str(line["debit_amount"])) - Decimal(str(line["credit_amount"])) for line in lines}


class TestReimport:
  def test_finds_the_resultatavslut_and_not_the_depreciation_of_the_same_day(self) -> None:
    closing, _ = reimport_skipping_a2(exported("zeroing"))
    assert closing == {"3001": 800, "7832": -100, "2099": -700}

  def test_the_adjustment_books_the_skipped_voucher_and_never_the_year_again(self) -> None:
    _, lines = reimport_skipping_a2(exported("zeroing"))
    assert lines == {"1930": 300, "3001": -300}

  def test_without_the_guard_it_would(self) -> None:
    _, lines = reimport_skipping_a2(exported("zeroing"), guarded=False)
    assert (lines["3001"], lines["7832"]) == (-1100, 100)

  def test_a_file_whose_res_was_written_after_the_closing_is_compared_as_before(self) -> None:
    """The export before crm#1727, and any program that writes #RES that way."""
    after = exported("zeroing").replace("#RES 0 3001 -800.00", "#RES 0 3001 0.00").replace("#RES 0 7832 100.00", "#RES 0 7832 0.00")
    closing, lines = reimport_skipping_a2(after)
    assert closing != {}
    assert lines == {"1930": 300, "3001": -300}

  def test_a_closing_through_8999_is_already_in_res(self) -> None:
    closing, lines = reimport_skipping_a2(exported("through 8999"))
    assert closing == {"8999": 700, "2099": -700}
    assert lines == {"1930": 300, "3001": -300}


class TestMovementsBeforeResultClosing:
  def test_are_the_imported_ones_when_a_closing_through_8999_is_in_res(self) -> None:
    imported = {"8999": Decimal(700), "2099": Decimal(-700)}
    assert movements_before_result_closing({"8999": 700.0}, imported, {"8999": Decimal(700), "2099": Decimal(-700)}) is imported

  def test_are_the_imported_ones_without_a_resultatavslut(self) -> None:
    imported = {"3001": Decimal(-800)}
    assert movements_before_result_closing({"3001": -800.0}, imported, {}) is imported


@pytest.mark.asyncio
@pytest.mark.parametrize("closing", ["zeroing", "through 8999"])
@pytest.mark.needs_stub("api.migration_providers.service.compute_prior_opening_balances")
async def test_the_export_writes_res_before_the_resultatavslut_and_keeps_its_voucher(session: AsyncSession, closing: str) -> None:
  company = await seed_company(session)
  period = await insert_fiscal_period(session, company.user_id, company.company_id, name="2024", period_start=date(2024, 1, 1), period_end=date(2024, 12, 31))
  year = Seeded(company.user_id, company.company_id, period)
  source_types = ("manual", "manual", "year_end", "year_end" if closing == "zeroing" else "import")
  for number, (day, lines) in enumerate([*VOUCHERS, (date(2024, 12, 31), CLOSINGS[closing])], start=1):
    closed = await insert_posted_journal_entry(
      session,
      year,
      voucher_series="A",
      voucher_number=number,
      entry_date=day,
      source_type=source_types[number - 1],
      description=f"e{number}",
      lines=[Line(account, debit_amount=max(amount, 0), credit_amount=max(-amount, 0)) for account, amount in lines],
    )
  await session.execute(
    text("UPDATE fiscal_periods SET is_closed = true, closed_at = now(), closing_entry_id = :e, closed_externally = :x WHERE id = :p"),
    {"p": period, "e": closed if closing == "zeroing" else None, "x": closing != "zeroing"},
  )
  options = {"fiscal_period_id": str(period), "company_name": "Test AB", "org_number": "556677-8899", "program_name": "Fortknox"}
  records = (await generate_sie_export(session, company.company_id, options)).split("\r\n")
  assert {*RESULTS[closing], "#UB 0 2099 -700.00"} <= set(records)
  assert any(record.startswith("#VER ") and record.endswith('"e4"') for record in records)
