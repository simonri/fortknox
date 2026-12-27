"""Port of src/lib/reports/__tests__/sie-export-prior-year.test.ts: the previous year's records and the whole file around them, over
three years of books. sie_export_prior_year.snap is Accounted's own snapshot file, unchanged."""

import re
from itertools import product
from pathlib import Path
from typing import Literal, get_args

import pytest
from api.reports import sie_export
from api.tests.fixtures.report_books import BooksForm, LedgerRow, report_books
from api.tests.reports.conftest import Books
from api.tests.reports.ledger_rows import store_ledger
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

type Variant = Literal["linked", "fallback-ib", "unlinked-closing"]

SNAPSHOTS = dict(
  re.findall(
    r'^exports\[`generateSIEExport: previous-year records over a ledger > (.+?): the file is unchanged 1`\] = `\n"(.*?)"\n`;$',
    (Path(__file__).parent / "sie_export_prior_year.snap").read_text(),
    re.M | re.S,
  )
)


def reshaped(form: BooksForm, variant: Variant) -> dict[str, list[LedgerRow]]:
  tables = report_books(form)
  # Typed as a reversal is booked: compute_prior_opening_balances leaves out both sides of the pair, or neither.
  for entry in tables["journal_entries"]:
    if entry["reverses_id"]:
      entry["source_type"] = "storno"
  [prior] = [period for period in tables["fiscal_periods"] if period["id"] == "fp-2024"]
  if variant == "fallback-ib":
    # A continuation import: 2024 opens from compute_prior_opening_balances over 2023's lines.
    opening, prior["opening_balance_entry_id"] = prior["opening_balance_entry_id"], None
    tables["journal_entries"] = [entry for entry in tables["journal_entries"] if entry["id"] != opening]
    tables["journal_entry_lines"] = [line for line in tables["journal_entry_lines"] if line["journal_entry_id"] != opening]
  if variant == "unlinked-closing":
    # A closed year whose resultatavslut was never linked.
    prior["closing_entry_id"] = None
  return tables


@pytest.fixture(autouse=True)
def today(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(sie_export, "today_iso_stockholm", lambda: "2026-02-01")


async def export(books: Books, form: BooksForm = "aktiebolag", variant: Variant = "linked", *, exclude: bool = False) -> str:
  await books.session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c"), {"c": books.company_id})
  await books.session.execute(text("UPDATE companies SET entity_type = :e WHERE id = :c"), {"e": form, "c": books.company_id})
  ids = await store_ledger(books, reshaped(form, variant))
  options = {"company_name": "Bokföringsexempel", "org_number": "5566778899", "program_name": "Accounted", "exclude_year_end_closing": exclude}
  return await sie_export.generate_sie_export(books.session, books.company_id, {"fiscal_period_id": ids["fp-2025"], **options})


@pytest.mark.parametrize(
  ("form", "variant", "exclude"), list(product(("aktiebolag", "enskild_firma"), get_args(Variant.__value__), (False, True)))
)
async def test_the_file_is_accounteds(books: Books, form: BooksForm, variant: Variant, exclude: bool) -> None:
  file = await export(books, form, variant, exclude=exclude)
  assert re.search(r"^#(IB|UB|RES) -1 ", file, re.M)
  assert file.count("\n") == file.count("\r\n")
  file = file.replace("\r\n", "\n")
  if variant == "fallback-ib":
    # The derived balances come in no order of their own.
    file = re.sub(r"(?:^#IB -1 .*\n)+", lambda records: "".join(sorted(records[0].splitlines(keepends=True))), file, flags=re.M)
  assert file == SNAPSHOTS[f"{form}, {variant}, exclude_year_end_closing={str(exclude).lower()}"]


async def test_ib_of_the_year_before_keeps_the_ib_verifikats_line_order(books: Books) -> None:
  """Descending account order in these books."""
  accounts = re.findall(r"^#IB -1 (\d+)", await export(books), re.M)
  assert accounts == sorted(accounts, reverse=True) != []
  # Its pair nets to zero.
  assert "1630" not in accounts


async def test_its_ub_is_this_years_ib_and_its_res_is_read_before_the_resultatavslut(books: Books) -> None:
  records = (await export(books)).split("\r\n")
  # 2099 is carried to 2098 by the next IB.
  opening = [record.removeprefix("#IB 0 ") for record in records if record.startswith("#IB 0 ") and " 2098 " not in record]
  assert opening
  assert {f"#UB -1 {balance}" for balance in opening} <= {*records}
  results = ("3001 -20000.00", "7832 1000.00", "6570 123.75", "6110 0.00")
  assert {"#UB -1 1510 0.00", *(f"#RES -1 {result}" for result in results)} <= {*records}
