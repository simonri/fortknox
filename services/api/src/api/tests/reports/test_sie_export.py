"""Port of src/lib/reports/__tests__/sie-export.test.ts over booked verifikat, where the TS queued the reads of a mocked client. The
year is 2026 where the books need only one."""

import re
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from api.common.dates import today_iso_stockholm
from api.reports import sie_export
from api.reports.sie_export import encode_sie_to_cp437, generate_sie_export
from api.tests.reports.cash_flow_books import pair, post_all
from api.tests.reports.conftest import Books
from sqlalchemy import text

OPTIONS = {"company_name": "Test AB", "org_number": "556677-8899", "program_name": "ERPBase"}


@pytest_asyncio.fixture
async def ledger(books: Books) -> Books:
  """The company without the chart and the register it was created with."""
  for table in ("dimension_values", "dimensions", "chart_of_accounts"):
    await books.session.execute(text(f"DELETE FROM {table} WHERE company_id = :c"), {"c": books.company_id})
  return books


async def export(books: Books, period_id: Any = None, **options: Any) -> str:
  return await generate_sie_export(books.session, books.company_id, {**OPTIONS, "fiscal_period_id": str(period_id or books.period_id), **options})


async def records(books: Books, period_id: Any = None, **options: Any) -> list[str]:
  return (await export(books, period_id, **options)).split("\r\n")


def tagged(made: list[str], *tags: str) -> list[str]:
  return [record for record in made if record.split(" ")[0] in tags]


async def dimension(books: Books, number: int, name: str, parent: int | None = None, **values: str) -> str:
  made = await books.insert("dimensions", sie_dim_no=number, name=name, parent_sie_dim_no=parent)
  for code, value in values.items():
    await books.insert("dimension_values", dimension_id=made, code=code, name=value)
  return made


async def cost(books: Books, amount: int, dimensions: dict[str, str], account: str = "5010") -> None:
  """A cost tagged with `dimensions`, its bank line untagged."""
  await books.verifikat("2026-03-15", (account, amount, 0, {"dimensions": dimensions}), ("1930", 0, amount))


@pytest.mark.asyncio
class TestTheHead:
  async def test_an_unknown_fiscal_period_is_refused(self, books: Books) -> None:
    with pytest.raises(LookupError, match="Fiscal period not found"):
      await export(books, "00000000-0000-4000-8000-000000000000")

  async def test_its_records(self, ledger: Books) -> None:
    made = await records(ledger)
    assert made[:4] == ["#FLAGGA 0", "#FORMAT PC8", "#SIETYP 4", '#PROGRAM "ERPBase" "1.0"']
    assert re.fullmatch(r"#GEN \d{8}", made[4])
    assert made[5:8] == ["#ORGNR 556677-8899", '#FNAMN "Test AB"', "#RAR 0 20260101 20261231"]

  async def test_is_stamped_with_the_swedish_day_also_on_new_years_night(self, ledger: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sie_export, "today_iso_stockholm", lambda: today_iso_stockholm(datetime(2026, 12, 31, 23, 30, tzinfo=UTC)))
    assert (await records(ledger))[4] == "#GEN 20270101"

  async def test_hyphenates_a_bare_org_number(self, ledger: Books) -> None:
    assert "#ORGNR 556677-8899" in await records(ledger, org_number="5566778899")

  async def test_leaves_orgnr_out_without_one(self, ledger: Books) -> None:
    assert "#ORGNR" not in await export(ledger, org_number=None)

  async def test_lists_the_chart_with_its_sru_codes(self, ledger: Books) -> None:
    await ledger.accounts(k1930="Företagskonto", k3001="Försäljning")
    await ledger.session.execute(
      text("UPDATE chart_of_accounts SET sru_code = '7301' WHERE company_id = :c AND account_number = '1930'"), {"c": ledger.company_id}
    )
    assert tagged(await records(ledger), "#KONTO", "#SRU") == ['#KONTO 1930 "Företagskonto"', "#SRU 1930 7301", '#KONTO 3001 "Försäljning"']


@pytest.mark.asyncio
class TestVerifikat:
  async def test_ver_and_trans_records(self, ledger: Books) -> None:
    lines = ("1510", 1250, 0), ("3001", 0, 1000, {"line_description": "Revenue"}), ("2611", 0, 250)
    await ledger.verifikat("2026-03-15", *lines, description="Sale invoice")
    made = await records(ledger)
    start = made.index('#VER "A" 1 20260315 "Sale invoice"')
    assert (made[start + 1], made[start + 5]) == ("{", "}")
    assert {*made[start + 2 : start + 5]} == {
      "\t#TRANS 1510 {} 1250.00 20260315",
      '\t#TRANS 3001 {} -1000.00 20260315 "Revenue"',
      "\t#TRANS 2611 {} -250.00 20260315",
    }

  async def test_closing_records_for_balance_accounts_and_results_for_the_rest(self, ledger: Books) -> None:
    await ledger.verifikat("2026-01-15", ("1510", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250))
    assert tagged(await records(ledger), "#UB", "#RES") == ["#UB 0 1510 1250.00", "#UB 0 2611 -250.00", "#RES 0 3001 -1000.00"]

  @pytest.mark.parametrize(
    ("description", "written"),
    [
      ('Invoice for "consulting"', r'"Invoice for \"consulting\""'),
      ("Periodisering: Konsultation\nSeptember 2026", '"Periodisering: Konsultation September 2026"'),
      ('Sökväg C:\\temp\\"fil"', r'"Sökväg C:\\temp\\\"fil\""'),
    ],
    ids=["quotes", "line breaks", "backslashes"],
  )
  async def test_a_text_stays_on_its_record_and_reads_back(self, ledger: Books, description: str, written: str) -> None:
    await ledger.verifikat("2026-01-15", ("1930", 100, 0, {"line_description": "Rad 1\r\nRad 2"}), ("3001", 0, 100), description=description)
    made = await records(ledger)
    assert f'#VER "A" 1 20260115 {written}' in made
    assert '\t#TRANS 1930 {} 100.00 20260115 "Rad 1 Rad 2"' in made
    assert all(re.match(r"\s*[#{}]", record) for record in made if record)

  async def test_every_line_ends_with_crlf(self, ledger: Books) -> None:
    file = await export(ledger)
    assert file.endswith("\r\n")
    assert not re.search(r"(?<!\r)\n", file)

  async def test_a_year_without_verifikat_has_none(self, ledger: Books) -> None:
    made = await export(ledger)
    assert "#VER" not in made
    assert "#TRANS" not in made

  async def test_a_large_year_is_not_cut_short(self, ledger: Books) -> None:
    """Well past the 1 000 rows of one page: it once stopped at some 30 vouchers."""
    count = 2_500
    await post_all(ledger, [(str(ledger.period_id), "2026-06-01", pair("1510", "3001", 100))] * count)
    made = await records(ledger)
    assert tagged(made, "#VER") == [f'#VER "A" {number} 20260601 "Verifikat"' for number in range(1, count + 1)]
    assert len(tagged(made, "\t#TRANS")) == 2 * count


@pytest.mark.asyncio
class TestDimensions:
  async def test_registry_dimensions_and_objects(self, ledger: Books) -> None:
    await dimension(ledger, 1, "Kostnadsställe", CC1="Avdelning 1")
    await dimension(ledger, 6, "Projekt", P001="Projekt Alpha")
    assert tagged(await records(ledger), "#DIM", "#OBJEKT") == [
      '#DIM 1 "Kostnadsställe"',
      '#DIM 6 "Projekt"',
      '#OBJEKT 1 "CC1" "Avdelning 1"',
      '#OBJEKT 6 "P001" "Projekt Alpha"',
    ]

  async def test_a_lines_tags_are_its_objects(self, ledger: Books) -> None:
    await cost(ledger, 8000, {"1": "CC1", "6": "P001"})
    made = await records(ledger)
    assert '\t#TRANS 5010 {1 "CC1" 6 "P001"} 8000.00 20260315' in made
    assert "\t#TRANS 1930 {} -8000.00 20260315" in made

  async def test_an_archived_value_is_declared_by_its_name(self, ledger: Books) -> None:
    """Visma rejects a file whose #TRANS names an undeclared #OBJEKT."""
    number = await dimension(ledger, 1, "Kostnadsställe")
    await ledger.insert("dimension_values", dimension_id=number, code="CC9", name="Nedlagd avdelning", is_active=False)
    await cost(ledger, 500, {"1": "CC9"})
    made = await records(ledger)
    assert tagged(made, "#DIM", "#OBJEKT") == ['#DIM 1 "Kostnadsställe"', '#OBJEKT 1 "CC9" "Nedlagd avdelning"']
    assert '\t#TRANS 5010 {1 "CC9"} 500.00 20260315' in made

  async def test_an_archived_dimension_is_declared_by_its_name(self, ledger: Books) -> None:
    await ledger.insert("dimensions", sie_dim_no=20, name="Kundsegment", is_active=False)
    await cost(ledger, 500, {"20": "S1"})
    assert '#DIM 20 "Kundsegment"' in await records(ledger)

  async def test_values_past_the_thousandth_keep_their_registry_names(self, ledger: Books) -> None:
    projects = await dimension(ledger, 6, "Projekt", P1500="Villa Almgren")
    await ledger.session.execute(
      text("""
        INSERT INTO dimension_values (company_id, dimension_id, code, name)
        SELECT :c, CAST(:d AS uuid), 'P' || lpad(i::text, 4, '0'), 'Projekt ' || i FROM generate_series(0, 999) i
      """),
      {"c": ledger.company_id, "d": projects},
    )
    await cost(ledger, 500, {"6": "P1500"})
    made = await records(ledger)
    assert len(tagged(made, "#OBJEKT")) == 1_001
    assert {'#OBJEKT 6 "P1500" "Villa Almgren"', '#OBJEKT 6 "P0999" "Projekt 999"'} <= {*made}
    assert '\t#TRANS 5010 {6 "P1500"} 500.00 20260315' in made

  async def test_a_code_or_number_the_registry_lacks_gets_a_placeholder(self, ledger: Books) -> None:
    await cost(ledger, 900, {"6": "GHOST", "13": "X1"}, "4010")
    made = await records(ledger)
    assert tagged(made, "#DIM", "#OBJEKT") == ['#DIM 6 "Projekt"', '#DIM 13 "Dimension 13"', '#OBJEKT 6 "GHOST" "GHOST"', '#OBJEKT 13 "X1" "X1"']
    assert '\t#TRANS 4010 {6 "GHOST" 13 "X1"} 900.00 20260315' in made

  async def test_a_lines_dimensions_go_by_number(self, ledger: Books) -> None:
    await dimension(ledger, 1, "Kostnadsställe", KS01="Kontoret")
    await dimension(ledger, 6, "Projekt", P001="Projekt Alpha")
    await cost(ledger, 30000, {"13": "X1", "7": "EMP1", "1": "KS01", "6": "P001"}, "7010")
    made = await records(ledger)
    assert '\t#TRANS 7010 {1 "KS01" 6 "P001" 7 "EMP1" 13 "X1"} 30000.00 20260315' in made
    # A number SIE reserves, so not "Dimension 7".
    assert {'#DIM 7 "Anställd"', '#OBJEKT 7 "EMP1" "EMP1"'} <= {*made}

  async def test_a_child_dimension_declares_its_parent(self, ledger: Books) -> None:
    await dimension(ledger, 1, "Kostnadsställe")
    await dimension(ledger, 2, "Kostnadsbärare", 1, KB1="Bärare 1")
    assert tagged(await records(ledger), "#DIM", "#UNDERDIM", "#OBJEKT") == [
      '#DIM 1 "Kostnadsställe"',
      '#UNDERDIM 2 "Kostnadsbärare" 1',
      '#OBJEKT 2 "KB1" "Bärare 1"',
    ]

  async def test_the_parent_comes_first_also_with_the_higher_number(self, ledger: Books) -> None:
    await dimension(ledger, 7, "Anställd", EMP1="Anna")
    await dimension(ledger, 3, "Underavdelning", 7, UND1="Under 1")
    assert tagged(await records(ledger), "#DIM", "#UNDERDIM") == ['#DIM 7 "Anställd"', '#UNDERDIM 3 "Underavdelning" 7']

  async def test_none_without_dimensions(self, ledger: Books) -> None:
    assert tagged(await records(ledger), "#DIM", "#OBJEKT") == []

  async def test_seeded_dimensions_nobody_used_stay_silent(self, ledger: Books) -> None:
    await dimension(ledger, 1, "Kostnadsställe")
    await dimension(ledger, 6, "Projekt")
    assert tagged(await records(ledger), "#DIM", "#OBJEKT") == []


async def link_opening(books: Books, entry_id: str, period_id: Any = None) -> None:
  await books.session.execute(
    text("UPDATE fiscal_periods SET opening_balance_entry_id = CAST(:e AS uuid) WHERE id = CAST(:p AS uuid)"),
    {"e": entry_id, "p": str(period_id or books.period_id)},
  )


@pytest.mark.asyncio
class TestOpeningBalances:
  async def test_are_derived_from_earlier_years_without_an_ib_verifikat(self, ledger: Books) -> None:
    """After a multi-year import nothing is linked, and the file once had no #IB at all."""
    # A gap before 2026, so this is no year -1.
    earlier = await ledger.insert("fiscal_periods", name="2024", period_start="2024-01-01", period_end="2024-12-31")
    await ledger.verifikat("2024-06-01", ("1930", 50000, 0), ("2440", 0, 50000), fiscal_period_id=earlier)
    made = await records(ledger)
    assert sorted(tagged(made, "#IB")) == ["#IB 0 1930 50000.00", "#IB 0 2440 -50000.00"]
    assert tagged(made, "#UB") == ["#UB 0 1930 50000.00", "#UB 0 2440 -50000.00"]

  async def test_are_the_linked_ib_verifikats(self, ledger: Books) -> None:
    await link_opening(ledger, await ledger.verifikat("2026-01-01", ("1930", 12000, 0), ("2440", 0, 12000), source_type="opening_balance"))
    made = await records(ledger)
    assert sorted(tagged(made, "#IB")) == ["#IB 0 1930 12000.00", "#IB 0 2440 -12000.00"]
    assert tagged(made, "#UB") == ["#UB 0 1930 12000.00", "#UB 0 2440 -12000.00"]

  async def test_the_ib_verifikat_is_no_movement_and_no_ver(self, ledger: Books) -> None:
    """Counted twice, an account emptied during the year kept its #IB as #UB."""
    opening = await ledger.verifikat("2026-01-01", ("1933", "96466.59", 0), ("2019", 0, "96466.59"), source_type="opening_balance", description="IB 2026")
    await link_opening(ledger, opening)
    await ledger.verifikat("2026-08-07", ("1930", "96466.59", 0), ("1933", 0, "96466.59"), description="Stängning Bokio")
    made = await records(ledger)
    assert "#IB 0 1933 96466.59" in made
    assert {"#UB 0 1933 0.00", "#UB 0 1930 96466.59"} <= {*made}
    assert tagged(made, "#VER") == ['#VER "A" 2 20260807 "Stängning Bokio"']


@pytest.mark.asyncio
class TestTheYearBefore:
  """2024 opens on the derived balances of 2023's one voucher, sells 500, books 100 of depreciation (year_end, but not the closing)
  and is closed into 2099. 2025 opens from the IB verifikat that close made, and has one sale. Without the year -1 records an
  importing årsredovisning program read an empty year."""

  @pytest_asyncio.fixture
  async def years(self, ledger: Books) -> dict[str, str]:
    made = {
      year: await ledger.insert("fiscal_periods", name=year, period_start=f"{year}-01-01", period_end=f"{year}-12-31") for year in ("2023", "2024", "2025")
    }
    await ledger.verifikat("2023-06-01", ("1930", 1000, 0), ("2081", 0, 1000), fiscal_period_id=made["2023"])
    await ledger.verifikat("2024-03-01", ("1930", 500, 0), ("3001", 0, 500), fiscal_period_id=made["2024"])
    await ledger.verifikat("2024-12-31", ("7832", 100, 0), ("1229", 0, 100), fiscal_period_id=made["2024"], source_type="year_end")
    closing = await ledger.verifikat(
      "2024-12-31",
      ("3001", 500, 0),
      ("7832", 0, 100),
      ("2099", 0, 400),
      fiscal_period_id=made["2024"],
      source_type="year_end",
      description="e-close",
    )
    carried = ("1930", 1500, 0), ("2081", 0, 1000), ("1229", 0, 100), ("2099", 0, 400)
    await link_opening(ledger, await ledger.verifikat("2025-01-01", *carried, fiscal_period_id=made["2025"], source_type="opening_balance"), made["2025"])
    await ledger.verifikat("2025-02-01", ("1930", 200, 0), ("3001", 0, 200), fiscal_period_id=made["2025"], description="Sale 2025")
    await ledger.session.execute(
      text("UPDATE fiscal_periods SET closing_entry_id = CAST(:e AS uuid), is_closed = true, closed_at = now() WHERE id = CAST(:p AS uuid)"),
      {"e": closing, "p": made["2024"]},
    )
    return made

  @pytest.fixture
  def looked_for(self, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The years whose resultatavslut is looked for."""
    spy = AsyncMock(wraps=sie_export.closing.result_closing_entry_ids)
    monkeypatch.setattr(sie_export.closing, "result_closing_entry_ids", spy)
    return spy

  @pytest.mark.parametrize("exclude", [False, True])
  async def test_its_ub_is_this_years_ib_and_its_res_keeps_the_depreciation(
    self, ledger: Books, years: dict[str, str], exclude: bool, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    trial_balance = AsyncMock(wraps=sie_export.generate_trial_balance)
    monkeypatch.setattr(sie_export, "generate_trial_balance", trial_balance)
    made = await records(ledger, years["2025"], exclude_year_end_closing=exclude)
    assert "#RAR -1 20240101 20241231" in made
    assert {"#IB -1 1930 1000.00", "#IB -1 2081 -1000.00"} <= {*made}
    opening = [record.removeprefix("#IB 0 ") for record in made if record.startswith("#IB 0 ")]
    assert len(opening) == 4
    assert [record for record in made if record.startswith("#UB -1 ")] == [f"#UB -1 {balance}" for balance in sorted(opening)]
    # Before the resultatavslut, the year_end depreciation included.
    assert {"#RES -1 3001 -500.00", "#RES -1 7832 100.00"} <= {*made}
    # The flag shapes year 0 only.
    assert [call.kwargs["closing_entry"] for call in trial_balance.await_args_list] == ["include"]

  async def test_the_balance_records_come_before_the_first_ver_by_type(self, ledger: Books, years: dict[str, str]) -> None:
    made = await records(ledger, years["2025"])
    balances = [index for index, record in enumerate(made) if re.match(r"#(IB|UB|RES) (0|-1) ", record)]
    assert balances[-1] < next(index for index, record in enumerate(made) if record.startswith("#VER "))
    kinds = [made[index].split(" ")[0] for index in balances]
    assert kinds == sorted(kinds, key=["#IB", "#UB", "#RES"].index)
    assert {"#UB 0 1930 1700.00", "#RES 0 3001 -200.00"} <= {*made}

  async def test_a_closed_years_res_is_before_the_resultatavslut_which_ub_and_ver_keep(
    self, ledger: Books, years: dict[str, str], looked_for: AsyncMock
  ) -> None:
    made = await records(ledger, years["2024"])
    # Together the 400 the closing moved to 2099.
    assert tagged(made, "#RES") == ["#RES 0 3001 -500.00", "#RES 0 7832 100.00"]
    assert "#UB 0 2099 -400.00" in made
    assert any(record.endswith('"e-close"') for record in tagged(made, "#VER"))
    assert years["2024"] in {str(call.args[2]) for call in looked_for.await_args_list}

  async def test_a_closed_year_without_its_year_end_entries(self, ledger: Books, years: dict[str, str]) -> None:
    made = await records(ledger, years["2024"], exclude_year_end_closing=True)
    assert [record for record in tagged(made, "#RES") if record.startswith("#RES 0 ")] == ["#RES 0 3001 -500.00"]
    assert not any(record.endswith('"e-close"') for record in made)

  async def test_no_resultatavslut_is_looked_for_in_a_year_without_a_verifikat_on_its_last_day(
    self, ledger: Books, years: dict[str, str], looked_for: AsyncMock
  ) -> None:
    assert "#RES 0 3001 -200.00" in await records(ledger, years["2025"])
    assert [str(call.args[2]) for call in looked_for.await_args_list] == [years["2024"]]

  async def test_no_records_without_a_year_before(self, ledger: Books, looked_for: AsyncMock) -> None:
    await ledger.verifikat("2026-06-01", ("1930", 200, 0), ("2081", 0, 200))
    file = await export(ledger)
    assert "#UB 0 1930 200.00" in file
    assert not re.search(r"^#(RAR|IB|UB|RES) -1 ", file, re.M)
    looked_for.assert_not_awaited()


@pytest.mark.asyncio
class TestAnUndoneBokslut:
  """A sale, a wrong cost with its storno, and the depreciation J1 undone by its storno J2: left out by source type alone, J1 went
  and J2 stayed, the negation of a bokslut that never happened."""

  @pytest_asyncio.fixture(autouse=True)
  async def undone(self, ledger: Books) -> None:
    await ledger.verifikat("2026-03-01", ("1930", 1000, 0), ("3001", 0, 1000), description="Sale")
    wrong = await ledger.verifikat("2026-04-01", ("6110", 50, 0), ("1930", 0, 50), description="Wrong cost", status="reversed")
    storno = {"source_type": "storno"}
    await ledger.verifikat("2026-04-02", ("1930", 50, 0), ("6110", 0, 50), description="Storno A2", reverses_id=wrong, **storno)
    series: dict[str, Any] = {"voucher_series": "J"}
    bokslut = await ledger.verifikat(
      "2026-12-31",
      ("7832", 100, 0),
      ("1229", 0, 100),
      description="Avskrivning",
      status="reversed",
      source_type="year_end",
      **series,
      voucher_number=1,
    )
    await ledger.verifikat("2026-12-31", ("1229", 100, 0), ("7832", 0, 100), description="Storno J1", reverses_id=bokslut, **storno, **series, voucher_number=2)

  async def test_goes_with_its_storno(self, ledger: Books) -> None:
    made = await records(ledger, exclude_year_end_closing=True)
    assert not any(record.startswith(('#VER "J"', "#RES 0 7832 ", "#UB 0 1229 ")) for record in made)

  async def test_and_everything_else_stays_an_ordinary_storno_pair_included(self, ledger: Books) -> None:
    made = await records(ledger, exclude_year_end_closing=True)
    assert tagged(made, "#VER") == ['#VER "A" 1 20260301 "Sale"', '#VER "A" 2 20260401 "Wrong cost"', '#VER "A" 3 20260402 "Storno A2"']
    assert {"#UB 0 1930 1000.00", "#RES 0 3001 -1000.00", "#RES 0 6110 0.00"} <= {*made}

  async def test_both_stay_when_the_year_end_entries_are_not_left_out(self, ledger: Books) -> None:
    made = await records(ledger)
    assert {'#VER "J" 1 20261231 "Avskrivning"', '#VER "J" 2 20261231 "Storno J1"', "#RES 0 7832 0.00", "#UB 0 1229 0.00"} <= {*made}


class TestTheCp437File:
  def test_ascii_passes_through(self) -> None:
    assert encode_sie_to_cp437('#VER "A" 1 20250101 "Hyra"') == b'#VER "A" 1 20250101 "Hyra"'

  def test_the_swedish_letters(self) -> None:
    assert encode_sie_to_cp437("åäöÅÄÖéü") == bytes([0x86, 0x84, 0x94, 0x8F, 0x8E, 0x99, 0x82, 0x81])

  def test_a_character_of_every_row_of_the_code_page(self) -> None:
    """crm#1869: a middle dot in a verifikat's text came out as "?"."""
    anchors = {
      "·": 0xFA,
      "°": 0xF8,
      "²": 0xFD,
      "÷": 0xF6,
      "ß": 0xE1,
      "µ": 0xE6,
      "█": 0xDB,
      "─": 0xC4,
      "│": 0xB3,
      "½": 0xAB,
      "á": 0xA0,
      "£": 0x9C,
      "É": 0x90,
      "Ç": 0x80,
      "\u00a0": 0xFF,
    }
    assert {character: encode_sie_to_cp437(character)[0] for character in anchors} == anchors

  def test_a_question_mark_only_for_what_it_cannot_carry(self) -> None:
    assert encode_sie_to_cp437("€") == b"?"
    assert encode_sie_to_cp437("Hyra · mars € 10") == b"Hyra \xfa mars ? 10"
