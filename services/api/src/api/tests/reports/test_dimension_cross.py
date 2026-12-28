"""Port of src/lib/reports/__tests__/dimension-cross.test.ts: the generator over a real ledger, where the TS mocked the trial
balance and answered get_dimension_cross_buckets and get_dimension_cross_lines itself."""

from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from api.reports import dimension_cross
from api.reports.dimension_cross import (
  DimensionCrossCursor,
  DimensionCrossNotReadyError,
  DimensionCrossScope,
  dimension_cross_axes_error,
  dimension_cross_measure_note,
  fetch_dimension_cross_lines,
  generate_dimension_cross,
)
from api.reports.resultatrapport import generate_resultatrapport
from api.tests.reports.conftest import Books
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

pytestmark = pytest.mark.asyncio

UNTAGGED = {"code": None, "name": None}


@pytest_asyncio.fixture
async def ledger(books: Books) -> Books:
  """The company with its chart and no dimension in the registry."""
  for table in ("dimension_values", "dimensions", "chart_of_accounts"):
    await books.session.execute(text(f"DELETE FROM {table} WHERE company_id = :c"), {"c": books.company_id})
  await books.accounts(k1930="Bank", k3001="Försäljning", k5010="Lokalhyra", k5420="Programvara")
  return books


async def registry(books: Books) -> None:
  for number, name, values in ((1, "Region", {"NORR": "Region Norr", "SYD": "Region Syd"}), (6, "Kanal", {"WEB": "Webb", "TEL": "Telefon"})):
    dimension = await books.insert("dimensions", sie_dim_no=number, name=name)
    for code, value in values.items():
      # Archived values keep their name.
      await books.insert("dimension_values", dimension_id=dimension, code=code, name=value, is_active=code != "TEL")


@pytest_asyncio.fixture
async def regions(ledger: Books) -> Books:
  """Regions down, channels across: 3001 has 1 650,50 tagged and 100 untagged, 5010 420 and 60."""
  await registry(ledger)
  lines: tuple[tuple[str, Any, Any, dict[str, Any]], ...] = (
    ("3001", 0, 1000, {"1": "NORR", "6": "WEB"}),
    ("3001", 0, Decimal("250.5"), {"1": " NORR ", "6": "TEL"}),
    ("3001", 0, 400, {"1": "SYD"}),
    ("3001", 0, 100, {}),
    ("5010", 300, 0, {"6": "WEB"}),
    ("5010", 120, 0, {"1": "SYD", "6": "WEB"}),
    ("5010", 60, 0, {}),
    # Tagged on a third dimension: untagged on both. (The TS's number for a tag is refused by the database.)
    ("5420", 80, 0, {"7": "EVA"}),
  )
  for day, (account, debit, credit, tags) in enumerate(lines, start=1):
    # The bank line carries the tags too: a balance account is out of the result.
    await ledger.verifikat(f"2026-02-{day:02d}", (account, debit, credit), ("1930", credit, debit), dimensions=tags)
  return ledger


async def cross(books: Books, dim_a: str = "1", dim_b: str = "6", **options: Any) -> dict[str, Any]:
  return await generate_dimension_cross(books.session, books.company_id, books.period_id, DimensionCrossScope(dim_a=dim_a, dim_b=dim_b, **options))


class TestTheMatrix:
  async def test_a_down_and_b_across_with_trimmed_codes_summing_to_the_resultatrapport(self, regions: Books) -> None:
    report = await cross(regions)
    assert report == {
      "dim_a": {"sie_dim_no": "1", "name": "Region"},
      "dim_b": {"sie_dim_no": "6", "name": "Kanal"},
      "accounts": {"from": "3000", "to": "8999"},
      "rows": [{"code": "NORR", "name": "Region Norr"}, {"code": "SYD", "name": "Region Syd"}, UNTAGGED],
      "columns": [{"code": "TEL", "name": "Telefon"}, {"code": "WEB", "name": "Webb"}, UNTAGGED],
      # The untagged x untagged cell: 3001 100, 5010 -60, 5420 -80.
      "cells": [[Decimal("250.5"), 1000, 0], [0, -120, 400], [0, -300, -40]],
      "row_totals": [Decimal("1250.5"), 280, -340],
      "column_totals": [Decimal("250.5"), 580, 360],
      "total": Decimal("1190.5"),
      "period": {"start": "2026-01-01", "end": "2026-12-31"},
    }
    rapport = await generate_resultatrapport(regions.session, regions.company_id, regions.period_id)
    assert (report["total"], report["period"]) == (rapport["net_result_current"], rapport["period"])
    assert dimension_cross_measure_note(report) == "Belopp: resultatet, konto 3000-8999"

  async def test_swapping_the_axes_transposes_the_matrix(self, regions: Books) -> None:
    ab, ba = await cross(regions), await cross(regions, "6", "1")
    assert (ba["rows"], ba["columns"], ba["row_totals"], ba["total"]) == (ab["columns"], ab["rows"], ab["column_totals"], ab["total"])
    assert ba["cells"] == [list(column) for column in zip(*ab["cells"], strict=True)]

  async def test_an_account_range_narrows_the_total_and_the_cells_alike(self, regions: Books) -> None:
    report = await cross(regions, account_from="3000", account_to="3999")
    assert (report["accounts"], report["total"]) == ({"from": "3000", "to": "3999"}, Decimal("1750.5"))
    assert [column["code"] for column in report["columns"]] == ["TEL", "WEB", None]
    assert report["cells"] == [[Decimal("250.5"), 1000, 0], [0, 0, 400], [0, 0, 100]]
    assert dimension_cross_measure_note(report) == "Belopp: konto 3000-3999"

  async def test_the_window_narrows_both_and_is_the_reports_period(self, regions: Books) -> None:
    report = await cross(regions, from_date="2026-02-02", to_date="2026-02-03")
    assert report["cells"] == [[Decimal("250.5"), 0], [0, 400]]
    assert (report["total"], report["period"]) == (Decimal("650.5"), {"start": "2026-02-02", "end": "2026-02-03"})

  async def test_no_untagged_row_or_column_when_every_line_carries_both_tags(self, ledger: Books) -> None:
    await registry(ledger)
    await ledger.verifikat("2026-02-01", ("1930", 500, 0), ("3001", 0, 500), dimensions={"1": "NORR", "6": "WEB"})
    report = await cross(ledger)
    assert ([r["code"] for r in report["rows"]], [c["code"] for c in report["columns"]]) == (["NORR"], ["WEB"])
    assert (report["cells"], report["total"]) == ([[500]], 500)

  async def test_each_cell_rounds_to_whole_ore_and_the_grand_total_stays_exact(self, ledger: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    half = {"account_number": "3001", "code_b": "WEB", "debit": Decimal(0), "credit": Decimal("0.105")}
    monkeypatch.setattr(dimension_cross, "get_dimension_cross_buckets", AsyncMock(return_value=[{**half, "code_a": "NORR"}, {**half, "code_a": "SYD"}]))
    await ledger.verifikat("2026-02-01", ("1930", Decimal("0.21"), 0), ("3001", 0, Decimal("0.21")))
    report = await cross(ledger)
    ore = Decimal("0.11")
    # 0,105 rounds half up twice; the remainder takes the -0,01.
    assert report["cells"] == [[ore, 0], [ore, 0], [0, Decimal("-0.01")]]
    assert report["total"] == sum(report["row_totals"]) == Decimal("0.21")

  async def test_a_dimension_the_registry_lacks_is_named_by_its_number(self, ledger: Books) -> None:
    await ledger.verifikat("2026-02-01", ("1930", 500, 0), ("3001", 0, 500), dimensions={"6": "WEB", "9": "X"})
    report = await cross(ledger, "6", "9")
    assert (report["dim_a"]["name"], report["dim_b"]["name"]) == ("Projekt", "Dimension 9")
    assert report["rows"] == [{"code": "WEB", "name": None}]


class TestRefusals:
  async def test_not_ready_while_its_migration_is_not_applied(self, regions: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = Exception('relation "ledger_tagset_days" does not exist')
    missing.sqlstate = "42P01"  # type: ignore[attr-defined]
    for name in ("get_dimension_cross_buckets", "get_dimension_cross_lines"):
      monkeypatch.setattr(dimension_cross, name, AsyncMock(side_effect=ProgrammingError("SELECT", {}, missing)))
    with pytest.raises(DimensionCrossNotReadyError):
      await cross(regions)
    with pytest.raises(DimensionCrossNotReadyError):
      await lines_of(regions, "NORR", "WEB")

  async def test_one_dimension_twice_and_a_broken_range_are_refused_before_anything_is_read(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("get_dimension_cross_buckets", "resultatrapport_rows"):
      monkeypatch.setattr(dimension_cross, name, AsyncMock(side_effect=AssertionError("read")))
    with pytest.raises(ValueError, match="två olika dimensioner"):
      await cross(books, "1", "1")
    with pytest.raises(ValueError, match="anges tillsammans"):
      await cross(books, account_from="4000")

  async def test_another_companys_period_is_not_found(self, books: Books) -> None:
    with pytest.raises(LookupError, match="Fiscal period not found"):
      await generate_dimension_cross(books.session, "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", books.period_id, DimensionCrossScope(dim_a="1", dim_b="6"))

  @pytest.mark.parametrize(
    ("axes", "expected"),
    [
      (("1", "6"), None),
      (("1", "6", "4000", "7999"), None),
      (("1", "1"), "två olika"),
      (("0", "6"), "SIE-dimensionsnummer"),
      (("1", None), "SIE-dimensionsnummer"),
      (("1", "6", "4000"), "tillsammans"),
      (("1", "6", "2000", "3999"), "3000-8999"),
      (("1", "6", "3000", "9999"), "3000-8999"),
      (("1", "6", "4999", "4000"), "får inte vara efter"),
      (("1", "6", "40", "4000"), "fyrsiffriga"),
    ],
  )
  async def test_the_axes(self, axes: tuple[Any, ...], expected: str | None) -> None:
    error = dimension_cross_axes_error(*axes)
    assert error is None if expected is None else error is not None and expected in error


async def lines_of(books: Books, code_a: str | None, code_b: str | None, **options: Any) -> dict[str, Any]:
  scope = DimensionCrossScope(dim_a="1", dim_b="6", from_date="2026-01-01")
  return await fetch_dimension_cross_lines(books.session, books.company_id, books.period_id, scope, code_a=code_a, code_b=code_b, **options)


class TestTheLinesBehindACell:
  async def test_a_trimmed_cell_a_blank_code_as_untagged_and_the_next_cursor(self, regions: Books) -> None:
    await regions.verifikat("2026-03-02", ("1930", Decimal("4800.5"), 0), ("3001", 0, Decimal("4800.5")), dimensions={"1": "NORR"})
    await regions.verifikat("2026-03-03", ("1930", 7, 0), ("3001", 0, 7), dimensions={"1": "NORR"})
    page = await lines_of(regions, " NORR ", "  ", limit=1)
    [line] = page["lines"]
    assert (line["entry_date"], line["account_number"], line["credit_amount"], page["has_more"]) == ("2026-03-02", "3001", Decimal("4800.5"), True)
    assert page["next"] == {"after_date": "2026-03-02", "after_voucher": line["voucher_number"], "after_line": line["line_id"]}

    rest = await lines_of(regions, "NORR", None, after=DimensionCrossCursor(*page["next"].values()))
    assert ([line["credit_amount"] for line in rest["lines"]], rest["has_more"], rest["next"]) == ([7], False, None)

  async def test_an_empty_page_has_no_next(self, regions: Books) -> None:
    assert await lines_of(regions, "ÖST", None) == {"lines": [], "has_more": False, "next": None}

  async def test_two_hundred_lines_a_page_by_default(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    read = AsyncMock(return_value={"lines": [], "has_more": False})
    monkeypatch.setattr(dimension_cross, "get_dimension_cross_lines", read)
    await lines_of(books, "NORR", None)
    assert read.await_args is not None
    assert read.await_args.args[-1] == 200
