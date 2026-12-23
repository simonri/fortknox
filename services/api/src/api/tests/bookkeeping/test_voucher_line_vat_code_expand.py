"""Port of src/lib/bookkeeping/__tests__/voucher-line-vat-code-expand.test.ts (24 cases): the momskod of a voucher line
on the v1 voucher routes and the MCP tool create_voucher (crm#1096).

Pinned here: nothing is generated without an explicit code, and a code that cannot post as asked is refused per line
instead of adjusted, also when it is the kontoplan row of the basis account the code books that says otherwise. That a
vat_code posts the lines the manual verifikat form posts for the same code is held against the form's own derivation
as Node runs it (formPosts, over every kontoplan row where the server reads only the configured class 4-6 ones):
the literal lines below, and the grid of tests/parity/bookkeeping/test_parity_bookkeeping_api16.py.
"""

from collections.abc import Sequence
from typing import Any
from unittest.mock import AsyncMock

import pytest
from api.bookkeeping.chart_vat_treatments import chart_account_names_loader, chart_vat_treatments_loader
from api.bookkeeping.vat_entries import chart_vat_treatments_of
from api.bookkeeping.voucher_line_vat_code import expand_voucher_line_vat_codes
from api.common.refusal import FieldIssue
from api.reports.service import rutor_from_totals
from api.tests.bookkeeping.booking_template_fakes import fake_vat_treatment_stubs
from api.tests.fixtures.pg import seed_company
from api.tests.ledger.conftest import insert_account
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

type Row = dict[str, Any]

NON_EU_25 = {"kind": "non_eu_services", "rate": 0.25}
EU_SERVICES_25 = {"kind": "eu_services", "rate": 0.25}


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_vat_treatment_stubs(monkeypatch)


def row(account: str, treatment: str | None = None, rate: float | str | None = None) -> Row:
  return {"account_number": account, "default_vat_treatment": treatment, "default_vat_rate": rate}


# A kontoplan where every account the cases book has a row; most have no momskod.
KONTOPLAN = [
  *(row(account) for account in ("1930", "2440", "2645", "2614", "4531", "4598", "5410", "6540", "6550", "4545")),
  row("6560", "reverse_charge_eu_services", "0.12"),
  row("4010", "reverse_charge_domestic", 0.25),
  row("6570", "reverse_charge_eu_services", 0),
]


def loader_of(rows: Sequence[Row] = KONTOPLAN) -> AsyncMock:
  """What fetch_chart_vat_treatments loads from those rows: the configured class 4-6 ones."""
  return AsyncMock(return_value=chart_vat_treatments_of([r for r in rows if r["account_number"][0] in "456" and r["default_vat_treatment"] is not None]))


def line(account: str, debit: float = 0, credit: float = 0, vat_code: Any = None, **extra: Any) -> dict[str, Any]:
  return {"account_number": account, "debit_amount": debit, "credit_amount": credit, "vat_code": vat_code, **extra}


async def expand(lines: Sequence[dict[str, Any]], rows: Sequence[Row] = KONTOPLAN) -> list[dict[str, Any]]:
  result = await expand_voucher_line_vat_codes(lines, loader_of(rows))
  assert result["ok"], result
  return result["lines"]


async def refusals_of(lines: Sequence[dict[str, Any]], rows: Sequence[Row] = KONTOPLAN) -> list[FieldIssue]:
  result = await expand_voucher_line_vat_codes(lines, loader_of(rows))
  assert not result["ok"]
  return result["refusals"]


def posted(lines: Sequence[dict[str, Any]]) -> list[tuple[str, float, float]]:
  return [(ln["account_number"], float(ln["debit_amount"]), float(ln["credit_amount"])) for ln in lines]


def accounts(lines: Sequence[dict[str, Any]]) -> list[str]:
  return [ln["account_number"] for ln in lines]


class TestAVatCodePostsWhatTheManualVerifikatFormPosts:
  @pytest.mark.parametrize(
    ("lines", "expected"),
    [
      pytest.param(
        [line("6540", 1000, 0, NON_EU_25), line("1930", 0, 1000)],
        [("6540", 1000, 0), ("2645", 250, 0), ("2614", 0, 250), ("4531", 1000, 0), ("4598", 0, 1000), ("1930", 0, 1000)],
        id="an ordinary cost account, tjänst utanför EU 25 %",
      ),
      pytest.param(
        [line("5410", 200, 0, {"kind": "eu_goods", "rate": 0.12}), line("6550", 1000, 0, EU_SERVICES_25), line("1930", 0, 1200)],
        [
          *(("5410", 200, 0), ("2645", 24, 0), ("2624", 0, 24), ("4516", 200, 0), ("4598", 0, 200)),
          *(("6550", 1000, 0), ("2645", 250, 0), ("2614", 0, 250), ("4535", 1000, 0), ("4598", 0, 1000), ("1930", 0, 1200)),
        ],
        id="two purchases, varor från EU 12 % and tjänst från EU 25 %",
      ),
      pytest.param(
        [line("6540", 1000, 0, {"kind": "domestic_services", "rate": 0.06}), line("2440", 0, 1000)],
        [("6540", 1000, 0), ("2647", 60, 0), ("2634", 0, 60), ("4427", 1000, 0), ("4598", 0, 1000), ("2440", 0, 1000)],
        id="domestic reverse charge at 6 %",
      ),
      pytest.param(
        [line("4531", 1000, 0, NON_EU_25), line("2440", 0, 1000)],
        [("4531", 1000, 0), ("2645", 250, 0), ("2614", 0, 250), ("2440", 0, 1000)],
        id="4531, which reports ruta 22 itself, with its own code",
      ),
      pytest.param(
        [line("6560", 500, 0, {"kind": "eu_services", "rate": 0.12}), line("1930", 0, 500)],
        [("6560", 500, 0), ("2645", 60, 0), ("2624", 0, 60), ("1930", 0, 500)],
        id="an account set to EU services at 12 % in the kontoplan, with its own code",
      ),
      pytest.param(
        [line("4010", 1000, 0, {"kind": "domestic_services", "rate": 0.25}), line("2440", 0, 1000)],
        [("4010", 1000, 0), ("2647", 250, 0), ("2614", 0, 250), ("2440", 0, 1000)],
        id="an account set to domestic reverse charge (ruta 23), with its own code",
      ),
      pytest.param(
        [line("2440", 400), line("6540", 0, 400, EU_SERVICES_25)],
        [("2440", 400, 0), ("6540", 0, 400), ("2645", 0, 100), ("2614", 100, 0), ("4535", 0, 400), ("4598", 400, 0)],
        id="a credit note on the credit side",
      ),
      pytest.param(
        [line("6540", 1000, 0, NON_EU_25), line("5410", 100), line("1930", 0, 1100)],
        [("6540", 1000, 0), ("2645", 250, 0), ("2614", 0, 250), ("4531", 1000, 0), ("4598", 0, 1000), ("5410", 100, 0), ("1930", 0, 1100)],
        id="a coded line beside hand-typed lines on other accounts",
      ),
    ],
  )
  async def test_posts_the_forms_lines(self, lines: list[dict[str, Any]], expected: list[tuple[str, float, float]]) -> None:
    assert posted(await expand(lines)) == expected

  @pytest.mark.needs_stub("api.reports.service.rutor_from_totals")
  async def test_declares_the_purchase_in_its_rutor_and_leaves_ruta_49_at_zero(self) -> None:
    totals: dict[str, dict[str, float]] = {}
    for account, debit, credit in posted(await expand([line("6540", 1000, 0, NON_EU_25), line("1930", 0, 1000)])):
      total = totals.setdefault(account, {"debit": 0, "credit": 0})
      total["debit"] += debit
      total["credit"] += credit
    rutor = rutor_from_totals(totals)
    assert [rutor[f"ruta{n}"] for n in ("22", "30", "48", "49")] == [1000, 250, 250, 0]

  async def test_puts_each_generated_set_directly_under_its_line_keeps_the_typed_line_whole_and_adds_no_dimensions(self) -> None:
    whole = {"line_description": "Licens", "dimensions": {"6": "P001"}, "currency": "USD", "amount_in_currency": 95, "exchange_rate": 10.5263}
    lines = await expand([line("6540", 1000, 0, NON_EU_25, **whole), line("1930", 0, 1000)])
    assert accounts(lines) == ["6540", "2645", "2614", "4531", "4598", "1930"]
    assert lines[0] == {"account_number": "6540", "debit_amount": 1000, "credit_amount": 0, **whole}
    assert not any("vat_code" in ln for ln in lines)
    assert not any("dimensions" in ln or "currency" in ln for ln in lines[1:5])
    assert sum(ln["debit_amount"] for ln in lines) == sum(ln["credit_amount"] for ln in lines)


class TestExplicitOnly:
  async def test_generates_nothing_for_a_line_without_a_code_also_on_4531_where_the_form_switches_its_own_code_on(self) -> None:
    load_chart = loader_of()
    result = await expand_voucher_line_vat_codes([line("4531", 1000), line("1930", 0, 1000)], load_chart)
    assert result == {
      "ok": True,
      "lines": [{"account_number": "4531", "debit_amount": 1000, "credit_amount": 0}, {"account_number": "1930", "debit_amount": 0, "credit_amount": 1000}],
    }
    # No code anywhere: the kontoplan is never read.
    load_chart.assert_not_awaited()
    # Beside a coded line too. (That the form does switch 4531 on is the web copy's test.)
    assert accounts(await expand([line("6540", 100, 0, EU_SERVICES_25), line("4531", 1000), line("1930", 0, 1100)]))[-2:] == ["4531", "1930"]

  async def test_treats_a_null_vat_code_as_none(self) -> None:
    lines = [line("6540", 100), {"account_number": "1930", "debit_amount": 0, "credit_amount": 100}]
    assert accounts(await expand(lines)) == ["6540", "1930"]

  async def test_reads_the_kontoplan_once_for_a_request_with_several_codes(self) -> None:
    load_chart = loader_of()
    await expand_voucher_line_vat_codes([line("6540", 100, 0, NON_EU_25), line("6550", 100, 0, EU_SERVICES_25), line("1930", 0, 200)], load_chart)
    load_chart.assert_awaited_once_with()


class TestACodeThatCannotPostAsAskedIsRefusedNeverAdjusted:
  @pytest.mark.parametrize("account", ["1930", "2440", "3001", "7010", "4598"])
  async def test_refuses_a_code_on_an_account_that_is_no_purchase_cost_account(self, account: str) -> None:
    [refusal] = await refusals_of([line(account, 1000, 0, EU_SERVICES_25), line("2893", 0, 1000)])
    assert refusal.field == "lines.0.vat_code"
    assert f"Account {account} takes no vat_code" in refusal.en
    assert f"Konto {account} kan inte ha en momskod" in refusal.sv
    assert "class 4-6" in refusal.en

  @pytest.mark.parametrize("account", ["4545", "6570"])
  async def test_refuses_a_code_on_the_import_basis_and_on_a_reverse_charge_momskod_at_0_percent(self, account: str) -> None:
    [refusal] = await refusals_of([line(account, 1000, 0, EU_SERVICES_25), line("1930", 0, 1000)])
    assert refusal.field == "lines.0.vat_code"
    assert "momsruta outside 20-24" in refusal.en

  async def test_refuses_another_code_on_an_account_that_reports_ruta_20_24_itself_naming_the_one_that_would_post(self) -> None:
    [kind] = await refusals_of([line("4531", 1000, 0, EU_SERVICES_25), line("1930", 0, 1000)])
    assert "reports ruta 22 at 25 % itself" in kind.en
    assert '{"kind":"non_eu_services","rate":0.25}' in kind.en
    assert '{"kind":"non_eu_services","rate":0.25}' in kind.sv
    [rate] = await refusals_of([line("6560", 500, 0, EU_SERVICES_25), line("1930", 0, 500)])
    assert "reports ruta 21 at 12 % itself" in rate.en
    assert '{"kind":"eu_services","rate":0.12}' in rate.en

  async def test_refuses_a_code_on_a_line_without_an_amount(self) -> None:
    [refusal] = await refusals_of([line("6540", 0, 0, NON_EU_25), line("6550", 100), line("1930", 0, 100)])
    assert refusal.field == "lines.0.vat_code"
    assert "needs a debit or credit amount" in refusal.en

  async def test_refuses_a_code_beside_lines_that_book_the_accounts_it_creates_by_hand_as_the_form_does(self) -> None:
    [fiktiv] = await refusals_of([line("6540", 1000, 0, NON_EU_25), line("2645", 250), line("2614", 0, 250), line("1930", 0, 1000)])
    assert fiktiv.field == "lines.0.vat_code"
    assert "creates 2614, 2645 itself" in fiktiv.en
    assert "köpet skulle räknas två gånger" in fiktiv.sv
    [offset] = await refusals_of([line("6540", 1000, 0, NON_EU_25), line("4598", 0, 1000)])
    assert "creates 4598 itself" in offset.en

  async def test_refuses_a_coded_purchase_beside_a_line_on_the_basis_account_its_code_creates_and_says_to_split(self) -> None:
    """Two purchases by their codes, but by its lines not told apart from one purchase whose basis is both generated and
    typed: the form's rule."""
    [refusal] = await refusals_of([line("6540", 1000, 0, EU_SERVICES_25), line("4535", 500, 0, EU_SERVICES_25), line("1930", 0, 1500)])
    assert refusal.field == "lines.0.vat_code"
    assert "creates 4535 itself" in refusal.en
    assert "if they are another purchase, book it in a voucher of its own" in refusal.en
    assert "är de ett annat inköp bokförs det i ett eget verifikat" in refusal.sv

  async def test_accepts_the_bas_shape_4531s_own_code_beside_a_typed_4531_4598_statistic_pair(self) -> None:
    lines = [line("6540", 1000), line("1930", 0, 1000), line("4531", 1000, 0, NON_EU_25), line("4598", 0, 1000)]
    assert posted(await expand(lines)) == [
      *(("6540", 1000, 0), ("1930", 0, 1000), ("4531", 1000, 0)),
      *(("2645", 250, 0), ("2614", 0, 250), ("4598", 0, 1000)),
    ]

  @pytest.mark.parametrize("code", [{"kind": "import", "rate": 0.25}, {"kind": "eu_services", "rate": 0.2}, {"kind": "eu_services", "rate": "0.25"}, {}])
  async def test_refuses_a_code_that_is_not_one_of_the_offered_kinds_and_rates(self, code: dict[str, Any]) -> None:
    [refusal] = await refusals_of([line("6540", 1000, 0, code), line("1930", 0, 1000)])
    shape = '{"kind": eu_goods | eu_services | non_eu_services | domestic_services, "rate": 0.25 | 0.12 | 0.06}'
    assert refusal.en == f"vat_code must be {shape}."

  async def test_reports_every_refused_line_at_once_each_in_english_and_swedish(self) -> None:
    refusals = await refusals_of([line("1930", 1000, 0, NON_EU_25), line("4531", 1000, 0, EU_SERVICES_25), line("2440", 0, 2000)])
    assert [r.field for r in refusals] == ["lines.0.vat_code", "lines.1.vat_code"]
    assert all(r.en and r.sv and r.en != r.sv for r in refusals)


def kontoplan_with(changed: Row) -> list[Row]:
  """KONTOPLAN with one row replaced or added."""
  return [*(r for r in KONTOPLAN if r["account_number"] != changed["account_number"]), changed]


class TestTheBasisPairLandsInTheRutaAndMomssatsAskedForOrTheCodeIsRefused:
  async def test_refuses_a_12_percent_code_when_the_kontoplan_sets_its_basis_account_4426_to_25_percent(self) -> None:
    lines = [line("6540", 1000, 0, {"kind": "domestic_services", "rate": 0.12}), line("2440", 0, 1000)]
    [refusal] = await refusals_of(lines, kontoplan_with(row("4426", "reverse_charge_domestic", 0.25)))
    assert refusal.field == "lines.0.vat_code"
    assert "books its basis on 4426" in refusal.en
    assert "report ruta 24 at 25 %, not ruta 24 at 12 %" in refusal.en
    assert "redovisar ruta 24 med 25 %, inte ruta 24 med 12 %" in refusal.sv
    # The same account at the sats BAS gives it posts, as in the form.
    matching = kontoplan_with(row("4426", "reverse_charge_domestic", "0.12"))
    assert accounts(await expand(lines, matching)) == ["6540", "2647", "2624", "4426", "4598", "2440"]

  async def test_refuses_a_code_when_the_kontoplan_sets_its_basis_account_to_another_ruta(self) -> None:
    changed = kontoplan_with(row("4531", "reverse_charge_eu_services", 0.25))
    [refusal] = await refusals_of([line("6540", 1000, 0, NON_EU_25), line("1930", 0, 1000)], changed)
    assert refusal.field == "lines.0.vat_code"
    assert "books its basis on 4531" in refusal.en
    assert "report ruta 21 at 25 %, not ruta 22 at 25 %" in refusal.en
    assert "an account that reports ruta 22 at 25 % itself" in refusal.en

  @pytest.mark.parametrize(
    "changed",
    [
      pytest.param(row("4535", "reverse_charge_eu_services", 0), id="a reverse-charge momskod at 0 %"),
      pytest.param(row("4535", "exempt", 0), id="a momskod that reports no purchase ruta"),
      pytest.param(row("4535", "import_goods", 0.25), id="a momskod for another purchase ruta"),
    ],
  )
  async def test_refuses_a_code_when_its_basis_account_reports_no_such_ruta(self, changed: Row) -> None:
    [refusal] = await refusals_of([line("6540", 1000, 0, EU_SERVICES_25), line("1930", 0, 1000)], kontoplan_with(changed))
    assert "books its basis on 4535" in refusal.en
    assert "report no ruta 20-24 at 25, 12 or 6 %, not ruta 21 at 25 %" in refusal.en
    assert "redovisar ingen ruta 20-24 med 25, 12 eller 6 %, inte ruta 21 med 25 %" in refusal.sv

  async def test_does_not_ask_the_basis_account_anything_on_an_account_with_its_own_ruta_no_pair_is_booked_there(self) -> None:
    changed = kontoplan_with(row("4536", "reverse_charge_eu_services", 0.25))
    lines = [line("6560", 500, 0, {"kind": "eu_services", "rate": 0.12}), line("1930", 0, 500)]
    assert accounts(await expand(lines, changed)) == ["6560", "2645", "2624", "1930"]


def names_of(names: dict[str, str]) -> AsyncMock:
  async def load(asked: Sequence[str]) -> dict[str, str]:
    return {account: names[account] for account in asked if account in names}

  return AsyncMock(side_effect=load)


PURCHASE = [line("5410", 1000, 0, NON_EU_25), line("1930", 0, 1000)]


class TestABasBasisNumberTheCompanyRenamed:
  """crm#1453."""

  async def test_refuses_to_post_the_basis_on_a_renamed_4531_when_the_company_has_no_basis_account_of_its_own(self) -> None:
    result = await expand_voucher_line_vat_codes(PURCHASE, loader_of(), names_of({"4531": "Förråd - studio och location"}))
    assert not result["ok"]
    [refusal] = result["refusals"]
    assert refusal.field == "lines.0.vat_code"
    assert "Förråd - studio och location" in refusal.en
    assert "ruta 22" in refusal.sv

  async def test_books_the_basis_on_the_companys_own_ruta_22_account_when_4531_is_renamed(self) -> None:
    rows = [*KONTOPLAN, row("4539", "reverse_charge_non_eu_services", 0.25)]
    names = names_of({"4531": "Säkerhet", "4539": "Import tjänster utanför EU 25%"})
    result = await expand_voucher_line_vat_codes(PURCHASE, loader_of(rows), names)
    assert result["ok"]
    assert "4531" not in accounts(result["lines"])
    assert [ln["debit_amount"] for ln in result["lines"] if ln["account_number"] == "4539"] == [1000]

  @pytest.mark.parametrize(
    "name",
    [
      "Inköp av tjänster från ett land utanför EU, 25 % moms",
      "Purchases of services from a country outside the EU, 25%",
      "Impo tj utanf EU 25%",
      "Inköp av tjänster från ett lan",
    ],
  )
  async def test_keeps_4531_when_its_name_reads_as_the_basis_account_in_any_of_the_spellings_charts_use(self, name: str) -> None:
    result = await expand_voucher_line_vat_codes(PURCHASE, loader_of(), names_of({"4531": name}))
    assert result["ok"]
    assert "4531" in accounts(result["lines"])

  async def test_reads_no_names_when_no_basis_pair_is_generated_and_keeps_the_old_behaviour_without_a_loader(self) -> None:
    load_names = names_of({})
    await expand_voucher_line_vat_codes([line("5410", 1000), line("1930", 0, 1000)], loader_of(), load_names)
    await expand_voucher_line_vat_codes([line("4531", 1000, 0, NON_EU_25), line("1930", 0, 1000)], loader_of(), load_names)
    load_names.assert_not_awaited()
    assert (await expand_voucher_line_vat_codes([line("5410", 1000, 0, EU_SERVICES_25), line("1930", 0, 1000)], loader_of()))["ok"]

  async def test_reads_the_companys_own_kontoplan(self, session: AsyncSession) -> None:
    """Fortknox: the two loaders a door passes, over real chart rows."""
    s = await seed_company(session)
    await insert_account(session, s.company_id, s.user_id, "4531", account_name="Säkerhet")
    result = await expand_voucher_line_vat_codes(
      PURCHASE, chart_vat_treatments_loader(session, s.company_id), chart_account_names_loader(session, s.company_id)
    )
    assert not result["ok"]
    assert '"Säkerhet"' in result["refusals"][0].en
