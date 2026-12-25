"""Port of src/lib/reports/ne-bilaga/__tests__/ne-declaration.test.ts (18 cases): the NE declaration of a CLOSED räkenskapsår.

R1-R11 are an income statement. The resultatavslut zeroes every P&L account at year-end, and NE-bilaga is always filed after
bokslut, so a raw journal scan once reported an empty näringsverksamhet.

The company and its räkenskapsår are real rows; the trial balance (reports' stub) is planted, as in the TS. The tax adjustments
are read by the real reports function in the two cases that detect them (needs_stub), and planted in the others.
"""

import re
from collections.abc import Awaitable, Callable
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.reports import service as reports
from api.tax.ne_bilaga.engine import NEDeclarationError, generate_ne_declaration
from api.tax.ne_bilaga.sru_generator import NESruBlockedError, generate_ne_sru_submission
from api.tax.ne_bilaga.types import NEDeclaration
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_fiscal_period, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

BOOKED_ADJUSTMENTS = pytest.mark.needs_stub("api.reports.service.load_booked_tax_adjustments")

type Row = dict[str, Any]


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


# Pre-closing books: revenue 400 000, costs 150 000, result 250 000.
PRE_CLOSING_ROWS = [
  row("1930", "Företagskonto", 250_000),
  row("3001", "Försäljning", -400_000),
  row("5010", "Lokalhyra", 120_000),
  row("6110", "Kontorsmateriel", 30_000),
]
SALES = row("3001", "Försäljning", -400_000)
# Skatteverket, "Skattemässiga justeringar" (NE-bilagan): R13 takes back representation, föreningsavgifter, böter and the
# skattekonto's kostnadsränta; R14 takes out its inkomstränta.
ADJUSTED_ROWS = [
  *PRE_CLOSING_ROWS,
  row("6072", "Representation, ej avdragsgill", 4_000.6),
  row("8423", "Räntekostnader för skatter och avgifter", 120),
  row("8314", "Skattefria ränteintäkter", -49),
]


def item(account_number: str | None, adjustment_type: str, amount: str, *, included: bool = True) -> Row:
  return {
    "sourceKey": f"account:{account_number}" if account_number else f"manual:{adjustment_type}",
    "source": "detected" if account_number else "manual",
    "adjustmentType": adjustment_type,
    "description": f"Justering {account_number}",
    "accountNumber": account_number,
    "amount": Decimal(amount),
    "included": included,
  }


class Books:
  """What the planted stubs answer, and what they were asked."""

  def __init__(self) -> None:
    self.rows = PRE_CLOSING_ROWS
    self.adjustments: Row = {"items": [], "nonDeductibleExpenses": Decimal(0), "nonTaxableIncome": Decimal(0)}
    self.trial_balance_calls: list[tuple[UUID, str, str]] = []
    self.adjustment_calls: list[tuple[str, Any]] = []


@pytest.fixture
def books(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Books:
  books = Books()

  async def trial_balance(_session: Any, company_id: UUID, period_id: str, *, closing_entry: str = "exclude") -> Row:
    books.trial_balance_calls.append((company_id, period_id, closing_entry))
    return {"rows": books.rows}

  async def adjustments(_session: Any, _company_id: Any, _period_id: str, form: str, trial_balance_rows: Any = None) -> Row:
    books.adjustment_calls.append((form, trial_balance_rows))
    return books.adjustments

  monkeypatch.setattr(reports, "generate_trial_balance", trial_balance)
  if request.node.get_closest_marker("needs_stub") is None:
    monkeypatch.setattr(reports, "load_booked_tax_adjustments", adjustments)
  return books


class Company:
  def __init__(self, session: AsyncSession, company_id: UUID, user_id: UUID, period_id: UUID) -> None:
    self.session, self.id, self.user_id, self.period_id = session, company_id, user_id, period_id

  async def update(self, table: str, key: str, **columns: Any) -> None:
    assignments = ", ".join(f"{column} = :{column}" for column in columns)
    row_id = self.period_id if table == "fiscal_periods" else self.id
    await self.session.execute(text(f"UPDATE {table} SET {assignments} WHERE {key} = :k"), {**columns, "k": row_id})


@pytest_asyncio.fixture
async def company(session: AsyncSession, books: Books) -> Company:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id, entity_type="enskild_firma")
  await insert_company_member(session, company_id, user_id)
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, company_name, org_number, entity_type, address_line1, postal_code, city, email)
      VALUES (:c, :u, 'Testfirman', '199001019802', 'enskild_firma', 'Testgatan 1', '11122', 'Stockholm', 'test@example.com')
    """),
    {"c": company_id, "u": user_id},
  )
  period_id = await insert_fiscal_period(session, user_id, company_id, name="Räkenskapsår 2025", period_start=date(2025, 1, 1), period_end=date(2025, 12, 31))
  await session.execute(text("UPDATE fiscal_periods SET is_closed = true, closed_at = now() WHERE id = :p"), {"p": period_id})
  return Company(session, company_id, user_id, period_id)


type Declare = Callable[[], Awaitable[NEDeclaration]]


@pytest.fixture
def declare(company: Company) -> Declare:
  return lambda: generate_ne_declaration(company.session, company.id, company.period_id)


def blanketter(declaration: NEDeclaration) -> str:
  return generate_ne_sru_submission(declaration)["blanketterSru"]


class TestSida2FromTheTaxAdjustments:
  @BOOKED_ADJUSTMENTS
  async def test_adds_back_representation_and_kostnadsranta_on_r13_takes_out_the_inkomstranta_on_r14_and_files_both(
    self, books: Books, declare: Declare
  ) -> None:
    books.rows = ADJUSTED_ROWS
    result = await declare()
    # 4 000,60 + 120 kr, öre truncated (SFL 22 kap. 1 §).
    assert result["sida2"] == {"R12": result["rutor"]["R11"], "R13": 4_120, "R14": 49}
    assert [i["accountNumber"] for i in result["sida2Breakdown"]["R13"]["items"]] == ["6072", "8423"]
    assert [i["accountNumber"] for i in result["sida2Breakdown"]["R14"]["items"]] == ["8314"]
    # The books are read once: the adjustments use R1-R11's own trial balance.
    assert len(books.trial_balance_calls) == 1
    assert "#UPPGIFT 7601 4120" in blanketter(result)
    assert "#UPPGIFT 7700 49" in blanketter(result)

  @BOOKED_ADJUSTMENTS
  async def test_leaves_out_an_adjustment_the_owner_unticked_for_the_year(self, books: Books, company: Company, declare: Declare) -> None:
    books.rows = ADJUSTED_ROWS
    await company.session.execute(
      text("""
        INSERT INTO fiscal_period_tax_adjustments
          (user_id, company_id, fiscal_period_id, source_key, adjustment_type, source, description, account_number, amount, included)
        VALUES (:u, :c, :p, 'account:6072', 'non_deductible_expense', 'detected', '', '6072', 4000.6, false)
      """),
      {"u": company.user_id, "c": company.id, "p": company.period_id},
    )
    assert (await declare())["sida2"]["R13"] == 120

  async def test_has_nothing_on_r13_or_r14_for_books_without_such_accounts(self, declare: Declare) -> None:
    result = await declare()
    assert result["sida2"] == {"R12": result["rutor"]["R11"], "R13": 0, "R14": 0}
    assert "#UPPGIFT 7601" not in blanketter(result)
    assert "#UPPGIFT 7700" not in blanketter(result)

  async def test_shows_the_included_adjustments_with_an_amount_and_truncates_the_totals(self, books: Books, declare: Declare) -> None:
    """The two cases above over planted adjustments, live until reports' function lands."""
    books.rows = ADJUSTED_ROWS
    books.adjustments = {
      "items": [
        item("6072", "non_deductible_expense", "4000.60"),
        item("6992", "non_deductible_expense", "0"),
        item("8423", "non_deductible_expense", "120"),
        item("6982", "non_deductible_expense", "75", included=False),
        item("8314", "non_taxable_income", "49"),
        item(None, "deficit_carryforward", "10"),
      ],
      "nonDeductibleExpenses": Decimal("4120.60"),
      "nonTaxableIncome": Decimal("49.00"),
    }
    result = await declare()
    assert books.adjustment_calls == [("enskild_firma", ADJUSTED_ROWS)]
    assert result["sida2"] == {"R12": result["rutor"]["R11"], "R13": 4_120, "R14": 49}
    assert result["sida2Breakdown"] == {
      "R13": {
        "items": [
          {"accountNumber": "6072", "description": "Justering 6072", "amount": Decimal("4000.60")},
          {"accountNumber": "8423", "description": "Justering 8423", "amount": Decimal(120)},
        ],
        "total": 4_120,
      },
      "R14": {"items": [{"accountNumber": "8314", "description": "Justering 8314", "amount": Decimal(49)}], "total": 49},
    }
    assert "#UPPGIFT 7601 4120" in blanketter(result)
    assert "#UPPGIFT 7700 49" in blanketter(result)


class TestWhoFiles:
  async def test_reads_a_number_held_only_on_the_company_row(self, company: Company, declare: Declare) -> None:
    await company.update("company_settings", "company_id", org_number=None)
    await company.update("companies", "id", org_number="800374-0118")
    assert (await declare())["companyInfo"]["orgNumber"] == "800374-0118"

  async def test_refuses_a_company_that_files_ink2(self, company: Company, declare: Declare) -> None:
    await company.update("company_settings", "company_id", entity_type="aktiebolag", org_number="5560000001")
    with pytest.raises(NEDeclarationError, match="only for enskild firma"):
      await declare()

  async def test_finds_no_period_of_another_company_or_under_a_malformed_id(self, company: Company) -> None:
    other = await insert_company(company.session, company.user_id)
    for company_id, period_id in ((other, company.period_id), (company.id, "not-a-uuid")):
      with pytest.raises(NEDeclarationError, match="Fiscal period not found"):
        await generate_ne_declaration(company.session, company_id, period_id)


class TestClosedFiscalYear:
  async def test_requests_the_pre_closing_trial_balance(self, books: Books, company: Company, declare: Declare) -> None:
    await declare()
    assert books.trial_balance_calls == [(company.id, str(company.period_id), "exclude-final")]

  async def test_reports_the_year_the_resultatavslut_would_have_zeroed(self, declare: Declare) -> None:
    result = await declare()
    assert result["rutor"]["R1"] == 400_000
    assert result["rutor"]["R6"] == 150_000
    assert result["rutor"]["R11"] == 250_000
    assert result["warnings"] == []

  async def test_warns_about_an_open_year_without_any_result(self, books: Books, company: Company, declare: Declare) -> None:
    books.rows = [row("1930", "Företagskonto", 1_000), row("2010", "Eget kapital", -1_000)]
    await company.update("fiscal_periods", "id", is_closed=False, closed_at=None)
    warnings = (await declare())["warnings"]
    assert [w.split(";")[0] for w in warnings] == ["Räkenskapsåret är inte stängt", "Inga bokförda intäkter eller kostnader hittades för perioden."]


class TestR11EqualsTheBookedResult:
  async def test_maps_6991_7960_and_8210_so_r11_equals_the_booked_result(self, books: Books, declare: Declare) -> None:
    books.rows = [
      row("1930", "Företagskonto", 300_000),
      SALES,
      row("6991", "Övriga externa kostnader, avdragsgilla", 50_000),
      row("7960", "Valutakursförluster", 2_000),
      row("8210", "Utdelningar på andelar i andra företag", -1_500),
    ]
    result = await declare()
    assert result["rutor"]["R6"] == 50_000
    assert result["rutor"]["R8"] == 2_000
    assert result["rutor"]["R4"] == 1_500
    assert result["rutor"]["R11"] == 349_500
    assert result["bookedResult"] == 349_500
    assert result["sruBlockers"] == []
    generate_ne_sru_submission(result)

  async def test_names_an_account_without_a_ruta_and_refuses_the_sru_file(self, books: Books, declare: Declare) -> None:
    books.rows = [SALES, row("5010", "Lokalhyra", 100_000), row("8470", "Egen räntepost", 2_500)]
    result = await declare()
    assert result["rutor"]["R11"] == 300_000
    assert result["bookedResult"] == 297_500
    [blocker] = result["sruBlockers"]
    assert "8470 Egen räntepost" in blocker
    assert "SRU-filen kan inte laddas ner" in blocker
    assert blocker in result["warnings"]
    with pytest.raises(NESruBlockedError, match="8470"):
      generate_ne_sru_submission(result)

  async def test_refuses_even_when_unmapped_accounts_cancel_out_since_the_rutor_still_miss_them(self, books: Books, declare: Declare) -> None:
    books.rows = [SALES, row("7750", "Egen kostnad", 1_000), row("8470", "Egen intäkt", -1_000)]
    result = await declare()
    assert result["rutor"]["R11"] == result["bookedResult"]
    assert re.match(r"Kontona 7750 Egen kostnad .*8470 Egen intäkt", result["sruBlockers"][0])
    assert "R11 blir" not in result["sruBlockers"][0]

  async def test_truncates_ore_toward_zero_in_every_ruta_not_to_the_nearest_krona(self, books: Books, declare: Declare) -> None:
    books.rows = [
      row("3001", "Försäljning", -100_000.75),
      row("5010", "Lokalhyra", 20_000.5),
      # Återföring av nedskrivning: a credit on a cost ruta makes R9 negative.
      row("7770", "Återföring av nedskrivningar av byggnader", -1_000.6),
    ]
    result = await declare()
    # Rounded, these would be 100 001, 20 001 and -1 001.
    assert result["rutor"]["R1"] == 100_000
    assert result["rutor"]["R6"] == 20_000
    assert result["rutor"]["R9"] == -1_000
    assert result["breakdown"]["R1"]["accounts"][0]["amount"] == 100_000
    assert result["rutor"]["R11"] == 81_000
    assert result["bookedResult"] == Decimal("81000.85")
    assert result["sruBlockers"] == []
    assert "#UPPGIFT 7400 100000\r\n" in blanketter(result)

  async def test_does_not_block_on_the_ore_truncation_of_the_rutor(self, books: Books, declare: Declare) -> None:
    books.rows = [
      row("3001", "Försäljning", -100_000.4),
      row("3004", "Momsfri försäljning", -10_000.4),
      row("5010", "Lokalhyra", 20_000.6),
      row("6110", "Kontorsmateriel", 1_000.6),
    ]
    result = await declare()
    # R1 100 000 + R2 10 000 - R6 21 001 (21 001,20) = 88 999; booked 88 999,60.
    assert result["rutor"]["R11"] == 88_999
    assert result["bookedResult"] == Decimal("88999.6")
    assert result["sruBlockers"] == []

  async def test_warns_by_name_about_88xx_bokslutsdispositioner_but_keeps_them_in_their_ruta(self, books: Books, declare: Declare) -> None:
    books.rows = [
      SALES,
      row("8853", "Förändring av överavskrivningar, maskiner respektive inventarier", 5_000),
      row("8860", "Förändring av ersättningsfond", 10_000),
    ]
    result = await declare()
    assert result["rutor"]["R8"] == 10_000
    assert result["rutor"]["R10"] == 5_000
    assert result["rutor"]["R11"] == 385_000
    assert result["sruBlockers"] == []
    assert sum("bokslutsdispositioner som en enskild firma" in w for w in result["warnings"]) == 2
    assert any(w.startswith("Konto 8860 Förändring av ersättningsfond") for w in result["warnings"])

  async def test_refuses_the_sru_file_for_a_booked_skatt_which_is_the_owners_private_tax(self, books: Books, declare: Declare) -> None:
    books.rows = [SALES, row("8910", "Skatt som belastar årets resultat", 5_000), row("8980", "Övriga skatter", 1_000)]
    result = await declare()
    # Still in R8, so R11 is the booked result: only the file is refused.
    assert result["rutor"]["R8"] == 6_000
    assert result["rutor"]["R11"] == 394_000
    assert result["bookedResult"] == 394_000
    [blocker] = result["sruBlockers"]
    assert re.match(r"Kontona 8910 Skatt som belastar årets resultat .*8980 Övriga skatter .*bokför skatt som en kostnad", blocker)
    assert "eget uttag (2013)" in blocker
    assert result["warnings"][0] == blocker
    assert sum("8910" in w for w in result["warnings"]) == 1
    with pytest.raises(NESruBlockedError):
      generate_ne_sru_submission(result)

  async def test_refuses_the_sru_file_for_koncernbidrag_which_ne_ej_k1_gives_no_ruta(self, books: Books, declare: Declare) -> None:
    books.rows = [SALES, row("8820", "Mottagna koncernbidrag", -50_000)]
    result = await declare()
    assert result["rutor"]["R4"] == 0
    assert result["rutor"]["R11"] == 400_000
    assert result["bookedResult"] == 450_000
    [blocker] = result["sruBlockers"]
    assert re.match(r"Konto 8820 Mottagna koncernbidrag .*hör inte till någon ruta", blocker)
    with pytest.raises(NESruBlockedError, match="8820"):
      generate_ne_sru_submission(result)

  async def test_refuses_the_sru_file_for_a_booked_periodiseringsfond_which_an_enskild_firma_claims_only_on_the_ne(
    self, books: Books, declare: Declare
  ) -> None:
    books.rows = [SALES, row("8811", "Avsättning till periodiseringsfond", 100_000), row("8860", "Förändring av ersättningsfond", 10_000)]
    result = await declare()
    # Still in its BAS ruta, so R11 is the booked result: only the file is refused.
    assert result["rutor"]["R8"] == 110_000
    assert result["rutor"]["R11"] == 290_000
    assert result["bookedResult"] == 290_000
    [blocker] = result["sruBlockers"]
    assert re.match(r"Konto 8811 Avsättning till periodiseringsfond .*bokför en periodiseringsfond", blocker)
    assert result["warnings"][0] == blocker
    # Ersättningsfond is booked by an enskild firma too: a warning, never a blocker.
    assert any(w.startswith("Konto 8860") for w in result["warnings"])
    assert sum(w.startswith("Konto 8811") for w in result["warnings"]) == 1
    with pytest.raises(NESruBlockedError):
      generate_ne_sru_submission(result)

  async def test_leaves_899x_out_of_both_r11_and_the_booked_result(self, books: Books, declare: Declare) -> None:
    books.rows = [SALES, row("8999", "Årets resultat", 400_000)]
    result = await declare()
    assert result["rutor"]["R11"] == 400_000
    assert result["bookedResult"] == 400_000
    assert result["sruBlockers"] == []


class TestBalansrakning:
  async def test_reads_b1_b16_off_the_same_books_b10_as_tillgangar_minus_skulder(self, books: Books, declare: Declare) -> None:
    books.rows = [
      row("1220", "Inventarier", 30_000),
      row("1930", "Företagskonto", 120_000),
      row("2010", "Eget kapital", -90_000),
      row("2440", "Leverantörsskulder", -10_000),
      row("2611", "Utgående moms", -20_000),
      row("3001", "Försäljning", -200_000),
      row("5010", "Lokalhyra", 170_000),
    ]
    result = await declare()
    assert {ruta: total for ruta, total in result["balans"].items() if total} == {"B4": 30_000, "B9": 120_000, "B15": 10_000, "B16": 20_000, "B10": 120_000}
    assert result["rutor"]["R11"] == 30_000
    assert not any("balansräkning" in w for w in result["warnings"])
    assert "#UPPGIFT 7300 120000" in blanketter(result)
    assert "#UPPGIFT 7600 30000" in blanketter(result)

  async def test_warns_by_name_about_a_balance_account_the_table_leaves_out(self, books: Books, declare: Declare) -> None:
    books.rows = [row("1930", "Företagskonto", 10_000), row("2510", "Skatteskulder", -2_000), row("2010", "Eget kapital", -8_000)]
    result = await declare()
    assert any("Konto 2510 Skatteskulder" in w for w in result["warnings"])
    assert result["sruBlockers"] == []
