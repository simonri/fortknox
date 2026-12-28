"""Port of src/lib/import/__tests__/sie-dimensions-roundtrip.test.ts: the dimensions an SIE file mentions, and that a
parse, an import and an export of them lose nothing. Until import_export.api.11 ports the parser a stand-in reads the
files (sie_fakes)."""

from typing import Any
from uuid import UUID

import pytest
from api.dimensions.resolver import normalize_line_dimensions
from api.reports.service import generate_sie_export
from api.sie import service
from api.sie.dimensions import collect_sie_dimension_usage
from api.tests.fixtures.pg import Line, insert_posted_journal_entry, seed_company
from api.tests.import_export import sie_fakes
from api.tests.ledger.conftest import insert_dimension_value
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SOURCE_SIE = "\n".join(
  [
    "#FLAGGA 0",
    "#SIETYP 4",
    '#FNAMN "Roundtrip AB"',
    "#RAR 0 20260101 20261231",
    '#KONTO 5010 "Lokalhyra"',
    '#KONTO 1930 "Företagskonto"',
    '#DIM 1 "Kostnadsställe"',
    '#DIM 6 "Projekt"',
    '#UNDERDIM 2 "Kostnadsbärare" 1',
    # A custom dimension and its child, as "Ny dimension" (SIE 20 and up, optional parent) creates them.
    '#DIM 20 "Avdelning"',
    '#UNDERDIM 25 "Team" 20',
    '#OBJEKT 1 "KS01" "Butiken"',
    '#OBJEKT 2 "KB1" "Bärare ett"',
    '#OBJEKT 6 "P001" "Villa Almgren"',
    '#OBJEKT 20 "SYD" "Avdelning Syd"',
    '#OBJEKT 25 "T1" "Team ett"',
    '#VER A 1 20260115 "Hyra januari"',
    "{",
    '#TRANS 5010 {1 "KS01" 2 "KB1" 6 "P001"} 15000.00',
    "#TRANS 1930 {} -15000.00",
    "}",
    '#VER A 2 20260116 "Odeklarerat projekt"',
    "{",
    # P002 has no #OBJEKT: the import makes it up (name = code) and the export must declare it.
    '#TRANS 5010 {6 "P002"} 500.00',
    "#TRANS 1930 {} -500.00",
    "}",
    '#VER A 3 20260117 "Avdelningskostnad"',
    "{",
    '#TRANS 5010 {20 "SYD" 25 "T1"} 800.00',
    "#TRANS 1930 {} -800.00",
    "}",
  ]
)


def _parse(*lines: str) -> Any:
  return service.parse_sie_file("\n".join(["#FLAGGA 0", "#SIETYP 4", "#RAR 0 20260101 20261231", *lines]))


def _declarations(parsed: Any) -> set[tuple[int, str, int | None]]:
  return {(dim["sieDimNo"], dim["name"], dim.get("parentSieDimNo")) for dim in parsed["dimensions"]}


def _objects(parsed: Any) -> set[tuple[int, str, str]]:
  return {(value["sieDimNo"], value["code"], value["name"]) for value in parsed["dimensionValues"]}


def _line_dimensions(parsed: Any) -> list[dict[str, str] | None]:
  return [line.get("dimensions") for voucher in parsed["vouchers"] for line in voucher["lines"]]


class TestCollectUsage:
  @pytest.fixture(autouse=True)
  def _parser(self, monkeypatch: pytest.MonkeyPatch) -> None:
    sie_fakes.install(monkeypatch)

  def test_collects_what_the_file_declares_and_the_object_it_only_references(self) -> None:
    parsed = service.parse_sie_file(SOURCE_SIE)
    usage = collect_sie_dimension_usage(parsed)
    assert {(number, dim.name, dim.parent) for number, dim in usage.dims.items()} == _declarations(parsed)
    assert {(value.sie_dim_no, value.code, value.name) for value in usage.values.values()} == {*_objects(parsed), (6, "P002", "P002")}
    assert (usage.tagged_lines, usage.invalid_codes) == (3, set())

  def test_makes_up_reserved_names_and_prefers_declared_ones(self) -> None:
    # 7 is reserved for Anställd and not declared; 6 is declared under a name of its own.
    parsed = _parse('#DIM 6 "Mina projekt"', '#VER A 1 20260115 "Löner"', "{", '#TRANS 7010 {7 "ANNA" 6 "P001" 42 "X"} 1000.00', "#TRANS 1930 {} -1000.00", "}")
    usage = collect_sie_dimension_usage(parsed)
    assert {number: dim.name for number, dim in usage.dims.items()} == {6: "Mina projekt", 7: "Anställd", 42: "Dimension 42"}
    assert usage.tagged_lines == 1
    assert sorted(usage.values) == [(6, "P001"), (7, "ANNA"), (42, "X")]

  def test_leaves_a_code_the_registry_refuses_to_the_line(self) -> None:
    long_code = "X" * 41
    parsed = _parse('#VER A 1 20260115 "För lång kod"', "{", f'#TRANS 5010 {{6 "{long_code}"}} 100.00', "#TRANS 1930 {} -100.00", "}")
    assert parsed["vouchers"][0]["lines"][0]["dimensions"] == {"6": long_code}
    usage = collect_sie_dimension_usage(parsed)
    assert (usage.values, usage.invalid_codes) == ({}, {f"6:{long_code}"})


async def _import_dimensions(session: AsyncSession, company_id: UUID, parsed: Any) -> None:
  """The registry rows as the SIE job inserts them."""
  usage = collect_sie_dimension_usage(parsed)
  ids: dict[int, UUID] = {}
  for number, dim in sorted(usage.dims.items(), key=lambda item: item[1].parent is not None):
    ids[number] = (
      await session.execute(
        text("INSERT INTO dimensions (company_id, sie_dim_no, parent_sie_dim_no, name) VALUES (:c, :n, :parent, :name) RETURNING id"),
        {"c": company_id, "n": number, "parent": dim.parent, "name": dim.name},
      )
    ).scalar_one()
  for value in usage.values.values():
    await insert_dimension_value(session, company_id, ids[value.sie_dim_no], value.code, name=value.name)


@pytest.mark.asyncio
@pytest.mark.needs_stub("api.reports.service.generate_sie_export")
async def test_round_trip_keeps_the_dimensions(session: AsyncSession) -> None:
  source = service.parse_sie_file(SOURCE_SIE)
  assert not [issue for issue in source["issues"] if issue["severity"] == "error"]
  seeded = await seed_company(session)
  await _import_dimensions(session, seeded.company_id, source)
  for voucher in source["vouchers"]:
    lines = [
      Line(
        line["account"],
        debit_amount=str(max(line["amount"], 0)),
        credit_amount=str(max(-line["amount"], 0)),
        dimensions=normalize_line_dimensions({"dimensions": line.get("dimensions")}),
      )
      for line in voucher["lines"]
    ]
    await insert_posted_journal_entry(
      session, seeded, voucher_number=voucher["number"], lines=lines, entry_date=voucher["date"], description=voucher["description"]
    )

  options = {"fiscal_period_id": str(seeded.fiscal_period_id), "company_name": "Roundtrip AB", "org_number": None, "program_name": "Fortknox"}
  exported = service.parse_sie_file(await generate_sie_export(session, seeded.company_id, options))

  assert not [issue for issue in exported["issues"] if issue["severity"] == "error"]
  assert _declarations(source) <= _declarations(exported)
  assert _objects(source) | {(6, "P002", "P002")} <= _objects(exported)
  assert _line_dimensions(exported) == _line_dimensions(source)
