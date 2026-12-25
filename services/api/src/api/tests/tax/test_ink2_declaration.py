"""Port of src/lib/reports/ink2/__tests__/ink2-declaration.test.ts (52 cases, the it.each as 10 parametrizations).

These cover the state the engine is actually used in: a CLOSED fiscal year. INK2 is filed after bokslut, so the
resultatavslut has already zeroed every P&L account against 2099. Accounted's engine once summed journal entries raw, which
made the whole resultaträkning collapse to zero (and INK2S with it) while the balance sheet still tied out, so nothing
warned.

The company, its räkenskapsår and its chart are real rows. As in the TS, the trial balance and the tax adjustments (reports'
and closing's stubs) are planted: the pre-closing view feeds the income statement, the closed view the balance sheet.
"""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.closing import asset_building_tax
from api.closing import service as closing
from api.reports import service as reports
from api.tax.ink2.engine import Ink2DeclarationError, generate_ink2_declaration
from api.tax.ink2.sru_generator import Ink2SruBlockedError, generate_sru_submission
from api.tax.ink2.types import INK2Declaration
from api.tests.fixtures.pg import Seeded, insert_company, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user
from api.tests.fixtures.sru_validators import validate_ink2_blanketter_sru
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

Row = dict[str, Any]


def row(account_number: str, account_name: str, balance: float) -> Row:
  """A trial balance row from a debit-positive balance."""
  amount = Decimal(str(balance))
  debit, credit = max(amount, Decimal(0)), max(-amount, Decimal(0))
  return {
    "account_number": account_number,
    "account_name": account_name,
    "account_class": int(account_number[0]),
    "opening_debit": Decimal(0),
    "opening_credit": Decimal(0),
    "period_debit": debit,
    "period_credit": credit,
    "closing_debit": debit,
    "closing_credit": credit,
  }


# Synthetic AB, first fiscal year, closed.
#
# Rörelseresultat      700 000 - 100 000        = 600 000
# Finansiella poster     5 000 -   3 000        =   2 000
# Efter finansiella                             = 602 000
# Periodiseringsfond                  -100 000  = 502 000
# Skatt                                -60 000  = 442 000
#
# 1630 carries a credit (skatteskuld presented as a negative fordran) and 2641 a debit (momsfordran presented as a negative
# skuld): both must be reclassified by sign.
PRE_CLOSING_ROWS = [
  row("1630", "Avräkning skatter och avgifter", -20_000),
  row("1930", "Företagskonto", 610_000),
  row("2081", "Aktiekapital", -25_000),
  row("2099", "Årets resultat", 0),
  row("2125", "Periodiseringsfond", -100_000),
  row("2440", "Leverantörsskulder", -15_000),
  row("2512", "Beräknad inkomstskatt", -60_000),
  row("2518", "Betald F-skatt", 50_000),
  row("2641", "Debiterad ingående moms", 2_000),
  row("3001", "Försäljning", -700_000),
  row("5010", "Lokalhyra", 100_000),
  row("8311", "Ränteintäkter", -5_000),
  row("8410", "Räntekostnader", 3_000),
  row("8811", "Avsättning till periodiseringsfond", 100_000),
  row("8910", "Skatt på årets resultat", 60_000),
]


def replaced(rows: list[Row], balances: dict[str, float]) -> list[Row]:
  return [row(r["account_number"], r["account_name"], balances[r["account_number"]]) if r["account_number"] in balances else r for r in rows]


# Same year after the resultatavslut: P&L zeroed, 2099 carries the result.
CLOSED_ROWS = replaced(PRE_CLOSING_ROWS, {"2099": -442_000, **{r["account_number"]: 0 for r in PRE_CLOSING_ROWS if r["account_number"] >= "3"}})


@dataclass
class Books:
  """What the planted stubs answer."""

  closed: list[Row] = field(default_factory=lambda: CLOSED_ROWS)
  pre_closing: list[Row] = field(default_factory=lambda: PRE_CLOSING_ROWS)
  adjustments: dict[str, Any] = field(default_factory=lambda: {"nonDeductibleExpenses": 4_000, "nonTaxableIncome": 0})
  building: dict[str, Any] = field(default_factory=lambda: {"net": 0, "lines": [], "warnings": []})
  # The adjustments are asked for under the company's legal form.
  entity_type: Any = None

  def both(self, rows: list[Row]) -> None:
    self.closed = self.pre_closing = rows

  def add(self, *rows: Row) -> None:
    self.closed, self.pre_closing = [*self.closed, *rows], [*self.pre_closing, *rows]


@pytest.fixture
def books(monkeypatch: pytest.MonkeyPatch) -> Books:
  books = Books()

  async def snapshot(_session: Any, _company_id: Any, _period_id: str, entity_type: Any = None) -> dict[str, Any]:
    books.entity_type = entity_type
    return books.adjustments

  async def trial_balance(_session: Any, _company_id: Any, _period_id: str, *, closing_entry: str = "exclude") -> dict[str, Any]:
    return {"rows": {"include": books.closed, "exclude-final": books.pre_closing}[closing_entry]}

  async def building(_session: Any, _company_id: Any, _period: Any) -> dict[str, Any]:
    return books.building

  monkeypatch.setattr(closing, "load_tax_adjustment_snapshot", snapshot)
  monkeypatch.setattr(reports, "generate_trial_balance", trial_balance)
  monkeypatch.setattr(asset_building_tax, "load_building_tax_adjustment", building)
  return books


@dataclass
class Company:
  session: AsyncSession
  id: UUID
  user_id: UUID

  async def period(self, start: str = "2025-01-01", end: str = "2025-12-31", *, is_closed: bool = True, linked: bool = True) -> UUID:
    """A räkenskapsår, `linked` to a closing entry of our own year-end run."""
    period_id = await insert_fiscal_period(
      self.session, self.user_id, self.id, name="Räkenskapsår 1", period_start=date.fromisoformat(start), period_end=date.fromisoformat(end)
    )
    entry_id = None
    if linked:
      seeded = Seeded(self.user_id, self.id, period_id)
      entry_id = await insert_posted_journal_entry(self.session, seeded, voucher_number=1, entry_date=date.fromisoformat(end), source_type="year_end")
    await self.session.execute(
      text("UPDATE fiscal_periods SET closing_entry_id = :e, is_closed = :closed, closed_at = CASE WHEN :closed THEN now() END WHERE id = :p"),
      {"e": entry_id, "closed": is_closed, "p": period_id},
    )
    return period_id

  async def settings(self, **columns: Any) -> None:
    assignments = ", ".join(f"{column} = :{column}" for column in columns)
    await self.session.execute(text(f"UPDATE company_settings SET {assignments} WHERE company_id = :c"), {**columns, "c": self.id})

  async def saved_sru_codes(self, codes: dict[str, str | None]) -> None:
    for account, code in codes.items():
      await self.session.execute(
        text("""
          INSERT INTO chart_of_accounts
            (user_id, company_id, account_number, account_name, account_class, account_group, account_type, normal_balance, sru_code)
          VALUES (:u, :c, CAST(:a AS text), 'Eget konto', CAST(left(CAST(:a AS text), 1) AS integer), left(CAST(:a AS text), 2), 'asset', 'debit', :s)
          ON CONFLICT (company_id, account_number) DO UPDATE SET sru_code = EXCLUDED.sru_code
        """),
        {"u": self.user_id, "c": self.id, "a": account, "s": code},
      )


@pytest_asyncio.fixture
async def company(session: AsyncSession, books: Books) -> Company:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id)
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, company_name, org_number, entity_type, address_line1, postal_code, city, email)
      VALUES (:c, :u, 'Testbolaget AB', '5560000001', 'aktiebolag', 'Testgatan 1', '11122', 'Stockholm', 'test@example.com')
    """),
    {"c": company_id, "u": user_id},
  )
  return Company(session, company_id, user_id)


type Declare = Callable[..., Awaitable[INK2Declaration]]


@pytest.fixture
def declare(company: Company) -> Declare:
  async def run(**period: Any) -> INK2Declaration:
    return await generate_ink2_declaration(company.session, company.id, await company.period(**period))

  return run


OPEN: dict[str, Any] = {"linked": False, "is_closed": False}


def sru_of(declaration: INK2Declaration) -> str:
  """The SRU file of a declaration whose fields a test pins. The fixtures here change one figure at a time without
  rebalancing the books, so the file's gate (sruBlockers) would refuse most of them; the gate itself is pinned below."""
  return generate_sru_submission({**declaration, "sruBlockers": []})["blanketterSru"]


def warned(declaration: INK2Declaration, part: str) -> bool:
  return any(part in warning for warning in declaration["warnings"])


def accounts_of(declaration: INK2Declaration, code: str) -> list[str]:
  return [account["accountNumber"] for account in declaration["breakdown"][code]["accounts"]]


class TestSavedAccountSruCodes:
  async def test_maps_custom_accounts_1398_and_1399_to_their_saved_sru_7235(self, books: Books, company: Company, declare: Declare) -> None:
    books.add(row("1398", "Kapitalförsäkring 1", 250_000), row("1399", "Kapitalförsäkring 2", 150_000), row("2899", "Övriga skulder", -400_000))
    await company.saved_sru_codes({"1398": "7235", "1399": "7235"})
    result = await declare()
    assert result["ink2r"]["7235"] == 400_000
    assert result["breakdown"]["7235"]["accounts"] == [
      {"accountNumber": "1398", "accountName": "Kapitalförsäkring 1", "amount": 250_000},
      {"accountNumber": "1399", "accountName": "Kapitalförsäkring 2", "amount": 150_000},
    ]
    assert not warned(result, "1398") and not warned(result, "1399")
    assert (result["totals"]["totalAssets"], result["totals"]["totalEquityLiabilities"]) == (1_012_000, 1_012_000)

  async def test_still_warns_when_a_custom_account_has_an_unknown_sru_code(self, books: Books, company: Company, declare: Declare) -> None:
    books.add(row("1398", "Kapitalförsäkring", 250_000))
    await company.saved_sru_codes({"1398": "9999"})
    result = await declare()
    assert result["ink2r"]["7235"] == 0
    assert any("1398" in w and "kunde inte mappas" in w for w in result["warnings"])


class TestTheNumberItFilesUnder:
  async def test_reads_a_number_held_only_on_the_company_row(self, company: Company, declare: Declare) -> None:
    await company.settings(org_number=None)
    await company.session.execute(text("UPDATE companies SET org_number = '556677-8899' WHERE id = :c"), {"c": company.id})
    assert (await declare())["companyInfo"]["orgNumber"] == "556677-8899"


class TestClosedFiscalYear:
  async def test_reads_the_income_statement_from_the_pre_closing_books(self, declare: Declare) -> None:
    ink2r = (await declare())["ink2r"]
    expected = {"7410": 700_000, "7513": 100_000, "7417": 5_000, "7522": 3_000, "7525": 100_000, "7528": 60_000, "7450": 442_000, "7550": 0}
    assert {code: ink2r[code] for code in expected} == expected

  async def test_files_a_negative_net_on_a_plus_minus_row_in_the_minus_box_field(self, books: Books, declare: Declare) -> None:
    """Lager minskade med 50 000: a debit on 4990 is a cost, on 7510 and never as a negative 7411."""
    books.add(row("4990", "Förändring av lager", 50_000))
    result = await declare()
    assert (result["ink2r"]["7411"], result["ink2r"]["7510"]) == (0, 50_000)
    assert (accounts_of(result, "7510"), accounts_of(result, "7411")) == (["4990"], [])
    assert (result["totals"]["operatingResult"], result["totals"]["aretsResultat"]) == (550_000, 392_000)

  async def test_computes_the_result_subtotals(self, declare: Declare) -> None:
    totals = (await declare())["totals"]
    assert (totals["operatingResult"], totals["aretsResultat"]) == (600_000, 442_000)

  async def test_reads_the_balance_sheet_from_the_closed_books_so_7302_carries_the_result(self, declare: Declare) -> None:
    ink2r = (await declare())["ink2r"]
    assert (ink2r["7302"], ink2r["7301"], ink2r["7321"]) == (442_000, 25_000, 100_000)

  async def test_does_not_double_count_arets_resultat_in_equity(self, declare: Declare) -> None:
    result = await declare()
    assert (result["totals"]["totalEquityLiabilities"], result["totals"]["totalAssets"]) == (612_000, 612_000)
    assert not warned(result, "inte i balans")

  async def test_derives_ink2s_from_the_restored_result(self, books: Books, declare: Declare) -> None:
    result = await declare()
    # 442 000 + 60 000 + 4 000
    expected = {"7650": 442_000, "7750": 0, "7651": 60_000, "7653": 4_000, "7670": 506_000, "7770": 0}
    assert {code: result["ink2s"][code] for code in expected} == expected
    assert result["ink2"]["7104"] == 506_000
    assert books.entity_type == "aktiebolag"

  async def test_does_not_re_add_the_periodiseringsfond_which_is_already_in_the_result(self, declare: Declare) -> None:
    result = await declare()
    assert (result["ink2r"]["7525"], result["ink2s"]["7670"]) == (100_000, 506_000)


class TestSchablonintaktPaPeriodiseringsfonder:
  """INK2S 4.6a."""

  @pytest.fixture
  def opening_fond(self, books: Books) -> None:
    """The same year, with a fond of 200 000 already there when the year opened."""
    books.add({**row("2124", "Periodiseringsfond 2024", -200_000), "opening_credit": Decimal(200_000), "period_credit": Decimal(0)})

  @pytest.mark.usefixtures("opening_fond")
  async def test_adds_the_schablonintakt_to_the_taxable_result_and_files_it_on_7654(self, declare: Declare) -> None:
    result = await declare()
    # 200 000 x 1,96 % (statslåneräntan 30 nov 2024) = 3 920. 506 000 + 3 920.
    assert (result["ink2s"]["7654"], result["ink2s"]["7670"], result["ink2"]["7104"]) == (3_920, 509_920, 509_920)
    sru = sru_of(result)
    assert "#UPPGIFT 7654 3920" in sru
    assert validate_ink2_blanketter_sru(sru).errors == []
    assert not warned(result, "4.6a")

  async def test_yields_nothing_for_a_fond_avsatt_in_this_years_bokslut(self, declare: Declare) -> None:
    result = await declare()
    assert (result["ink2s"]["7654"], result["ink2s"]["7670"]) == (0, 506_000)
    assert "#UPPGIFT 7654" not in sru_of(result)
    assert not warned(result, "4.6a")

  @pytest.mark.usefixtures("opening_fond")
  async def test_computes_it_for_a_brutet_rakenskapsar_with_the_rate_of_the_year_it_ends_in(self, declare: Declare) -> None:
    result = await declare(start="2025-03-01", end="2026-02-28")
    # Ends 2026: 200 000 x 2,55 % (statslåneräntan 30 nov 2025) = 5 100.
    assert (result["ink2s"]["7654"], result["ink2s"]["7670"]) == (5_100, 511_100)
    assert "#UPPGIFT 7654 5100" in sru_of(result)
    assert not warned(result, "4.6a")

  @pytest.mark.usefixtures("opening_fond")
  async def test_leaves_it_to_the_user_for_a_year_that_starts_mid_month_and_says_so(self, declare: Declare) -> None:
    """The TS case ends mid-month, which fiscal_period_end_last_of_month refuses on a real row; same branch."""
    result = await declare(start="2025-03-15", end="2025-12-31")
    assert (result["ink2s"]["7654"], result["ink2s"]["7670"]) == (0, 506_000)
    assert "#UPPGIFT 7654" not in sru_of(result)
    assert any(re.search(r"200000 kr vid beskattningsårets ingång.*punkt 4\.6a", w) for w in result["warnings"])


class TestPriorYearDeficit:
  """INK2S 4.14 a."""

  async def test_deducts_the_saved_deficit_from_the_taxable_result_and_files_it_on_7763(self, books: Books, declare: Declare) -> None:
    books.adjustments["deficitCarryforward"] = Decimal("100000.75")
    result = await declare()
    # Whole kronor, ören dropped: 100 000. 506 000 - 100 000.
    assert {code: result["ink2s"][code] for code in ("7763", "7670", "7770")} == {"7763": 100_000, "7670": 406_000, "7770": 0}
    assert (result["ink2"]["7104"], result["ink2"]["7114"]) == (406_000, 0)

  async def test_turns_a_deficit_larger_than_the_result_into_this_years_underskott(self, books: Books, declare: Declare) -> None:
    books.adjustments["deficitCarryforward"] = 600_000
    result = await declare()
    # 506 000 - 600 000 = -94 000: nothing on 4.15, the remainder rolls forward.
    assert {code: result["ink2s"][code] for code in ("7763", "7670", "7770")} == {"7763": 600_000, "7670": 0, "7770": 94_000}
    assert (result["ink2"]["7104"], result["ink2"]["7114"]) == (0, 94_000)

  async def test_leaves_7763_out_when_there_is_no_deficit(self, declare: Declare) -> None:
    result = await declare()
    assert result["ink2s"]["7763"] == 0
    assert "#UPPGIFT 7763" not in generate_sru_submission(result)["blanketterSru"]

  async def test_files_7763_in_the_ink2s_block(self, books: Books, declare: Declare) -> None:
    """The second half of the TS's one case."""
    books.adjustments["deficitCarryforward"] = 100_000
    sru = generate_sru_submission(await declare())["blanketterSru"]
    assert "#UPPGIFT 7763 100000" in sru and "#UPPGIFT 7670 406000" in sru
    assert validate_ink2_blanketter_sru(sru).is_valid

  @pytest.mark.parametrize(
    ("overridden", "blocked", "warnings"),
    [
      (
        False,
        20_000,
        [
          "Underskottsregistret har spärrade belopp, så punkt 4.14 a visar underskottet netto (80000 kr). I deklarationen ska 4.14 a vara 100000 kr, "
          + "4.14 b 20000 kr och 4.14 c 0 kr (4.14 c även i punkt 1.2). Ange dem i Skatteverkets e-tjänst."
        ],
      ),
      (False, 0, []),
      (True, 20_000, []),
    ],
  )
  async def test_warns_that_it_is_net_when_the_register_holds_sparrade_amounts(
    self, books: Books, declare: Declare, overridden: bool, blocked: int, warnings: list[str]
  ) -> None:
    register = {"broughtForward": 100_000, "amountBlockReduction": blocked, "groupBlockReduction": 0, "deductible": 100_000 - blocked}
    books.adjustments |= {"deficitCarryforward": 100_000 - blocked, "lossRegister": {"row": register, "overridden": overridden}}
    result = await declare()
    assert (result["ink2s"]["7763"], result["ink2s"]["7670"]) == (100_000 - blocked, 406_000 + blocked)
    assert [w for w in result["warnings"] if w.startswith("Underskottsregistret")] == warnings

  async def test_reminds_about_last_years_underskott_until_it_is_entered(self, books: Books, company: Company, declare: Declare) -> None:
    """Not in the TS: the reminder through the engine, over two real räkenskapsår whose books carry a loss."""
    books.both(replaced(PRE_CLOSING_ROWS, {"5010": 900_000, "1930": -190_000}))
    await company.period("2024-01-01", "2024-12-31", **OPEN)
    result = await declare(**OPEN)
    # 700 000 - 900 000 + 2 000 - 100 000 + 4 000.
    assert result["ink2s"]["7770"] == 294_000
    assert warned(result, "Förra räkenskapsåret (Räkenskapsår 1) slutade med ett underskott på 294000 kr enligt dess deklaration i Fortknox")
    books.adjustments["deficitCarryforward"] = 294_000
    period_id = (await company.session.execute(text("SELECT id FROM fiscal_periods WHERE period_start = '2025-01-01'"))).scalar_one()
    assert not warned(await generate_ink2_declaration(company.session, company.id, period_id), "Förra räkenskapsåret")


class TestBuildingsOnTheirTaxPlan:
  """INK2S 4.9 (one TS case, its two halves)."""

  async def test_adds_a_book_depreciation_above_the_tax_plan_back_on_7666(self, books: Books, declare: Declare) -> None:
    books.building = {"net": Decimal("10000.6"), "lines": [], "warnings": ["Lager: ange skattemässig avskrivning"]}
    result = await declare()
    # Whole kronor: 506 000 + 10 000.
    assert (result["ink2s"]["7666"], result["ink2s"]["7765"], result["ink2s"]["7670"]) == (10_000, 0, 516_000)
    assert "Lager: ange skattemässig avskrivning" in result["warnings"]
    sru = generate_sru_submission(result)["blanketterSru"]
    assert "#UPPGIFT 7666 10000" in sru
    assert validate_ink2_blanketter_sru(sru).is_valid

  async def test_files_a_deduction_above_the_books_on_7765(self, books: Books, declare: Declare) -> None:
    books.building = {"net": -6_000, "lines": [], "warnings": []}
    ink2s = (await declare())["ink2s"]
    assert (ink2s["7765"], ink2s["7670"]) == (6_000, 500_000)


class TestSignBasedReclassification:
  async def test_a_skattekonto_credit_is_a_skatteskuld_even_with_a_non_default_saved_sru_code(self, company: Company, declare: Declare) -> None:
    await company.saved_sru_codes({"1630": "7369", "2641": "7270"})
    ink2r = (await declare())["ink2r"]
    # 2512 - 2518 = 10 000, plus the reclassified 1630 credit of 20 000.
    assert ink2r["7368"] == 30_000
    assert ink2r["7261"] >= 0

  async def test_an_input_vat_debit_is_a_fordran_even_with_a_non_default_saved_sru_code(self, company: Company, declare: Declare) -> None:
    await company.saved_sru_codes({"1630": "7369", "2641": "7270"})
    ink2r = (await declare())["ink2r"]
    assert (ink2r["7261"], ink2r["7369"]) == (2_000, 0)

  async def test_moves_the_account_rows_so_the_breakdown_matches_the_post_totals(self, declare: Declare) -> None:
    result = await declare()
    for code in ("7261", "7368", "7369"):
      assert sum(a["amount"] for a in result["breakdown"][code]["accounts"]) == result["ink2r"][code]
    assert "1630" in accounts_of(result, "7368")
    assert "2641" in accounts_of(result, "7261")
    assert "1630" not in accounts_of(result, "7261")

  async def test_warns_about_each_reclassification_it_performed(self, declare: Declare) -> None:
    result = await declare()
    assert warned(result, "1630-1659") and warned(result, "2610-2659")

  async def test_leaves_normally_signed_accounts_alone_and_stays_silent(self, books: Books, declare: Declare) -> None:
    books.both(replaced(PRE_CLOSING_ROWS, {"1630": 20_000, "2641": -2_000}))
    result = await declare(**OPEN)
    assert (result["ink2r"]["7261"], result["ink2r"]["7369"]) == (20_000, 2_000)
    assert not warned(result, "1630-1659") and not warned(result, "2610-2659")


class TestOpenFiscalYear:
  @pytest.fixture(autouse=True)
  def _no_resultatavslut_yet(self, books: Books) -> None:
    books.both(PRE_CLOSING_ROWS)

  async def test_still_adds_the_computed_result_to_equity_so_the_balance_sheet_ties_out(self, declare: Declare) -> None:
    result = await declare(**OPEN)
    assert result["ink2r"]["7302"] == 0
    assert (result["totals"]["totalAssets"], result["totals"]["totalEquityLiabilities"]) == (612_000, 612_000)
    assert not warned(result, "inte i balans")

  async def test_warns_that_the_year_is_not_closed(self, declare: Declare) -> None:
    assert warned(await declare(**OPEN), "inte stängt")

  async def test_treats_a_reversed_closing_entry_as_not_closed_into_equity(self, declare: Declare) -> None:
    """Undo year-end stornoes the closing entry: it nets to zero against its storno, so the result is back in the P&L
    accounts while the period still links the entry."""
    result = await declare(is_closed=False)
    assert result["totals"]["totalEquityLiabilities"] == 612_000
    assert not warned(result, "inte i balans")


class TestResultMovedIntoEquityOutsideOurYearEndRun:
  # A member books 1 000 of revenue straight into 2099 on bokslutsdagen and nothing else is closed.
  PARTIAL = replaced(PRE_CLOSING_ROWS, {"3001": -699_000, "2099": -1_000})

  async def test_reads_a_year_closed_by_an_imported_resultatavslut_without_counting_the_result_twice(self, declare: Declare) -> None:
    result = await declare(linked=False)
    assert {code: result["ink2r"][code] for code in ("7410", "7450", "7302")} == {"7410": 700_000, "7450": 442_000, "7302": 442_000}
    assert (result["totals"]["totalAssets"], result["totals"]["totalEquityLiabilities"]) == (612_000, 612_000)
    assert not warned(result, "inte i balans") and not warned(result, "konto 2099")

  async def test_adds_back_only_the_remainder_after_a_partial_transfer_against_2099_in_an_open_year(self, books: Books, declare: Declare) -> None:
    """Equity must carry the 1 000 on 2099 plus the 441 000 still on the result accounts, not drop the whole add-back."""
    books.closed = self.PARTIAL
    result = await declare(**OPEN)
    assert {code: result["ink2r"][code] for code in ("7410", "7450", "7302")} == {"7410": 700_000, "7450": 442_000, "7302": 1_000}
    assert (result["totals"]["totalAssets"], result["totals"]["totalEquityLiabilities"]) == (612_000, 612_000)
    # Not fully closed, so the declared-versus-2099 check does not apply.
    assert not warned(result, "inte i balans") and not warned(result, "konto 2099")

  async def test_warns_when_a_closed_year_still_has_part_of_the_result_on_the_result_accounts(self, books: Books, declare: Declare) -> None:
    books.closed = self.PARTIAL
    result = await declare(linked=False)
    assert result["totals"]["totalEquityLiabilities"] == 612_000
    assert warned(result, "441000 kr av årets resultat finns kvar")

  async def test_does_not_warn_about_a_remainder_once_the_result_is_fully_in_equity(self, declare: Declare) -> None:
    assert not warned(await declare(), "finns kvar på resultatkontona")


class TestGuards:
  async def test_rejects_a_non_aktiebolag(self, company: Company, declare: Declare) -> None:
    await company.settings(entity_type="enskild_firma", org_number="5566778899")
    with pytest.raises(Ink2DeclarationError, match="(?i)aktiebolag"):
      await declare()

  async def test_refuses_another_companys_period(self, session: AsyncSession, company: Company) -> None:
    """Not in the TS, which mocked the query: the period is read within the company."""
    owner = await insert_user(session)
    other = await insert_company(session, owner)
    period_id = await insert_fiscal_period(session, owner, other)
    with pytest.raises(Ink2DeclarationError, match="Fiscal period not found"):
      await generate_ink2_declaration(session, company.id, period_id)

  async def test_a_malformed_period_id_is_not_found_and_leaves_the_transaction_usable(self, session: AsyncSession, company: Company) -> None:
    with pytest.raises(Ink2DeclarationError, match="Fiscal period not found"):
      await generate_ink2_declaration(session, company.id, "not-a-uuid")
    assert (await session.execute(text("SELECT 1"))).scalar_one() == 1

  async def test_accepts_an_ekonomisk_forening(self, books: Books, company: Company) -> None:
    await company.settings(company_name="Testkooperativet ek. för.", org_number="7696001234", entity_type="ekonomisk_forening")
    period_id = await company.period()
    result = await generate_ink2_declaration(company.session, company.id, period_id)
    assert result["fiscalYear"] == {"id": str(period_id), "name": "Räkenskapsår 1", "start": "2025-01-01", "end": "2025-12-31", "isClosed": True}
    assert (result["ink2r"]["7410"], result["ink2s"]["7650"]) == (700_000, 442_000)
    assert books.entity_type == "ekonomisk_forening"

  @pytest.mark.parametrize("entered", [False, True])
  async def test_warns_an_ekonomisk_forening_about_the_add_back_until_it_is_entered(
    self, books: Books, company: Company, declare: Declare, entered: bool
  ) -> None:
    await company.settings(company_name="Kooperativet", org_number="7696001234", entity_type="ekonomisk_forening")
    items = [{"sourceKey": "account:3901", "source": "detected", "adjustmentType": "non_taxable_income", "amount": 12_000, "included": True}]
    if entered:
      items.append(
        {"sourceKey": "manual:non_deductible_expenses", "source": "manual", "adjustmentType": "non_deductible_expense", "amount": 4_000, "included": True}
      )
    books.adjustments = {"items": items, "nonDeductibleExpenses": 4_000 if entered else 0, "nonTaxableIncome": 12_000, "deficitCarryforward": 0}
    result = await declare()
    assert warned(result, "4.3c") is not entered
    assert (result["ink2s"]["7754"], result["ink2s"]["7653"]) == (12_000, 4_000 if entered else 0)

  async def test_rejects_an_ideell_forening(self, company: Company, declare: Declare) -> None:
    """INK3, not modelled."""
    await company.settings(entity_type="ideell_forening", org_number="8020001234")
    with pytest.raises(Ink2DeclarationError, match="(?i)aktiebolag and ekonomisk förening"):
      await declare()

  async def test_warns_about_a_bas_account_with_no_sru_mapping(self, books: Books, declare: Declare) -> None:
    books.both([*PRE_CLOSING_ROWS, row("1305", "Okänt konto", 1_000)])
    assert warned(await declare(), "1305")

  async def test_does_not_warn_about_an_unmapped_account_with_no_balance(self, books: Books, declare: Declare) -> None:
    books.both([*PRE_CLOSING_ROWS, row("1305", "Okänt konto", 0)])
    assert not warned(await declare(), "1305")


class TestCrossSurfaceSelfCheck:
  DISAGREES = "stämmer inte med det bokförda resultatet"

  async def test_warns_when_the_declared_result_disagrees_with_the_booked_2099(self, books: Books, declare: Declare) -> None:
    """The form said 0 kr while the books carried 442 000 kr on 2099; the balance sheet still tied out on its own."""
    books.both(CLOSED_ROWS)
    result = await declare()
    assert result["ink2r"]["7450"] == 0
    assert warned(result, self.DISAGREES)

  async def test_stays_silent_when_the_declaration_agrees_with_the_books(self, declare: Declare) -> None:
    result = await declare()
    assert result["ink2r"]["7450"] == 442_000
    assert not warned(result, self.DISAGREES)

  async def test_does_not_fire_on_an_open_year_where_2099_is_legitimately_empty(self, books: Books, declare: Declare) -> None:
    books.both(PRE_CLOSING_ROWS)
    assert not warned(await declare(**OPEN), self.DISAGREES)


class TestWholeKronaDrift:
  """#2597: sums of doubles that landed just under an integer, their negative counterparts, and clean controls."""

  @pytest.mark.parametrize(
    ("balances", "expected"),
    [
      ([1033.54, 1203.03, 259.43], 2496),
      ([1668.37, 210.04, 132.59], 2011),
      ([1686, 1275.82, 688.18], 3650),
      ([-1033.54, -1203.03, -259.43], -2496),
      ([-1668.37, -210.04, -132.59], -2011),
      ([-1686, -1275.82, -688.18], -3650),
      ([1000, 1200, 296], 2496),
      ([1000, 1200, 295.99], 2495),
      ([-1000, -1200, -295.99], -2495),
      ([0, 0, 0], 0),
    ],
  )
  async def test_files_revenue_in_whole_kronor(self, books: Books, declare: Declare, balances: list[float], expected: int) -> None:
    books.pre_closing = [r for r in PRE_CLOSING_ROWS if r["account_number"] != "3001"] + [
      row(account, "Försäljning", -balance) for account, balance in zip(("3001", "3002", "3003"), balances, strict=True)
    ]
    result = await declare()
    assert (result["ink2r"]["7410"], result["breakdown"]["7410"]["total"]) == (expected, expected)
    sru = sru_of(result)
    assert validate_ink2_blanketter_sru(sru).errors == []
    assert [line for line in sru.split("\r\n") if line.startswith("#UPPGIFT 7410 ")] == ([f"#UPPGIFT 7410 {expected}"] if expected else [])


class TestRowsFiledBesideTheCatchAlls:
  async def test_files_write_downs_on_4_3b_and_dividends_on_4_5b_the_totals_unchanged(self, books: Books, declare: Declare) -> None:
    books.adjustments = {
      "items": [],
      "nonDeductibleExpenses": 34_000,
      "nonTaxableIncome": 12_000,
      "deficitCarryforward": 0,
      "financialWriteDowns": 30_000,
      "dividends": 10_000,
    }
    result = await declare()
    # 7670: 442 000 + 60 000 tax + 34 000 - 12 000.
    expected = {"7652": 30_000, "7653": 4_000, "7753": 10_000, "7754": 2_000, "7670": 524_000}
    assert {code: result["ink2s"][code] for code in expected} == expected
    sru = sru_of(result)
    assert all(f"#UPPGIFT {code} {amount}" in sru for code, amount in expected.items())
    assert validate_ink2_blanketter_sru(sru).errors == []


class TestUpprakningPaAterfordaPeriodiseringsfonder:
  """INK2S 4.6d."""

  @pytest.fixture(autouse=True)
  def _returned_fond(self, books: Books) -> None:
    """A 2019 fond of 60 000 held at the year's start and återförd in this bokslut (8819). The återföring sits in the result,
    so the closed books carry it on 2099."""
    fond = {**row("2129", "Periodiseringsfond 2019", 0), "opening_credit": Decimal(60_000), "period_debit": Decimal(60_000)}
    name = "Återföring från periodiseringsfonder"
    books.closed = [*replaced(CLOSED_ROWS, {"2099": -502_000}), fond, row("8819", name, 0)]
    books.pre_closing = [*PRE_CLOSING_ROWS, fond, row("8819", name, -60_000)]

  async def test_adds_4_percent_of_a_fond_set_aside_for_2019_and_files_it_on_7673(self, declare: Declare) -> None:
    result = await declare()
    assert result["ink2r"]["7420"] == 60_000
    # 502 000 + 60 000 tax + 4 000 non-deductible + 60 000 x 1,96 % schablonintäkt (1 176) + 2 400.
    assert {code: result["ink2s"][code] for code in ("7673", "7654", "7670")} == {"7673": 2_400, "7654": 1_176, "7670": 569_576}
    assert "#UPPGIFT 7673 2400" in sru_of(result)
    assert not warned(result, "4.6d")

  async def test_leaves_it_to_the_user_when_the_fond_year_cannot_be_told(self, declare: Declare) -> None:
    """A brutet år with no 2018/19 year in the books: 2129 may be a 2018/19 fond (106 %) or a calendar 2019 one (104 %)."""
    result = await declare(start="2024-07-01", end="2025-06-30")
    assert result["ink2s"]["7673"] == 0
    assert any(re.search(r"2018-07-01 eller 2019-01-01.*punkt 4\.6d", w) for w in result["warnings"])

  async def test_reads_the_fond_year_from_the_companys_rakenskapsar(self, company: Company, declare: Declare) -> None:
    """Not in the TS suite: the same books with the 2018/19 year in fiscal_periods settle it at 106 %."""
    await company.period("2018-07-01", "2019-06-30", **OPEN)
    assert (await declare(start="2024-07-01", end="2025-06-30"))["ink2s"]["7673"] == 3_600


class TestSarskildLoneskatt:
  """INK2 1.4."""

  async def test_files_the_pension_premiums_as_the_underlag_on_page_1(self, books: Books, declare: Declare) -> None:
    premium, slp = "Premier för kollektiva pensionsförsäkringar", "Särskild löneskatt för pensionskostnader"
    books.closed = [*CLOSED_ROWS, row("7411", premium, 0), row("7533", slp, 0)]
    books.pre_closing = [*PRE_CLOSING_ROWS, row("7411", premium, 50_000), row("7533", slp, 12_130)]
    result = await declare()
    assert (result["ink2"]["7132"], result["ink2"]["7133"]) == (50_000, 0)
    assert "#UPPGIFT 7132 50000" in sru_of(result).split("#BLANKETT INK2R-")[0]
    assert not warned(result, "punkt 1.4")

  async def test_files_no_underlag_without_pension_costs(self, declare: Declare) -> None:
    result = await declare()
    assert result["ink2"]["7132"] == 0
    assert "#UPPGIFT 7132" not in sru_of(result)


class TestTheBookedTaxAgainstTheDeclaredOverskott:
  TAX_WARNING = "Skatten är bokförd på ett annat underlag än deklarationen"

  async def test_warns_when_8910_is_not_20_6_percent_of_the_declared_overskott(self, declare: Declare) -> None:
    # The fixture books 60 000 kr on an överskott of 506 000 kr (tax 104 236 kr).
    result = await declare()
    assert warned(result, self.TAX_WARNING)
    assert warned(result, "(konto 8910) är 60000 kr")
    assert warned(result, "är 104236 kr")

  async def test_stays_silent_when_the_booked_tax_is_the_tax_on_the_declared_overskott(self, books: Books, declare: Declare) -> None:
    # T = 20,6 % of 506 000 = 104 236.
    books.closed = replaced(CLOSED_ROWS, {"2512": -104_236, "2099": -397_764})
    books.pre_closing = replaced(PRE_CLOSING_ROWS, {"2512": -104_236, "8910": 104_236})
    result = await declare()
    assert result["ink2r"]["7528"] == 104_236
    assert not warned(result, self.TAX_WARNING)

  async def test_stays_silent_in_an_open_year_whose_tax_is_not_booked_yet(self, books: Books, declare: Declare) -> None:
    books.both([r for r in PRE_CLOSING_ROWS if r["account_number"] not in ("8910", "2512")])
    assert not warned(await declare(**OPEN), self.TAX_WARNING)


class TestTheSruFileIsRefusedWhenTheFormDoesNotTie:
  async def test_refuses_a_closed_year_whose_declared_result_is_not_the_booked_2099(self, books: Books, declare: Declare) -> None:
    books.both(CLOSED_ROWS)
    result = await declare()
    [blocker] = result["sruBlockers"]
    assert "stämmer inte med det bokförda resultatet på konto 2099" in blocker
    with pytest.raises(Ink2SruBlockedError):
      generate_sru_submission(result)

  async def test_refuses_an_account_no_sru_field_takes(self, books: Books, declare: Declare) -> None:
    # 1 000 kr moved from the bank to 1395, which no INK2R field takes.
    unmapped = row("1395", "Övriga långfristiga fordringar", 1_000)
    books.closed = [*replaced(CLOSED_ROWS, {"1930": 609_000}), unmapped]
    books.pre_closing = [*replaced(PRE_CLOSING_ROWS, {"1930": 609_000}), unmapped]
    result = await declare()
    assert any("Konto 1395" in blocker for blocker in result["sruBlockers"])
    with pytest.raises(Ink2SruBlockedError):
      generate_sru_submission(result)

  async def test_files_the_books_that_tie(self, declare: Declare) -> None:
    result = await declare()
    assert result["sruBlockers"] == []
    assert "#UPPGIFT 7104" in generate_sru_submission(result)["blanketterSru"]
