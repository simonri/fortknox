"""Port of src/lib/bokslut/__tests__/ef-declaration-preview.test.ts (23 cases). The real NE engine runs over a company in Postgres on
a planted trial balance, so the preview's base is whatever NE R11 says for these rows; R13 and R14 are zero except in the case
that reads them from the accounts."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.closing.enskild_firma.declaration_preview import (
  R29_FROM_BOOKED_RESULT,
  EfDeclarationNotApplicableError,
  EfDeclarationPreview,
  compute_ef_declaration_preview,
)
from api.closing.enskild_firma.types import EfDeclarationItem
from api.common.errors import get_structured_error
from api.common.structured_errors import get_error_entry
from api.companies.entity_type import UnknownEntityTypeError
from api.reports import service as reports
from api.tax.ne_bilaga.engine import generate_ne_declaration
from api.tests.closing.dispositions_books import Row, books_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

YEAR = ("2025-01-01", "2025-12-31")


def row(account_number: str, credit: str | int) -> Row:
  """A trial balance row from a credit-positive balance."""
  amount = Decimal(credit)
  return {
    "account_number": account_number,
    "account_name": f"Konto {account_number}",
    "account_class": int(account_number[0]),
    "closing_debit": max(-amount, Decimal(0)),
    "closing_credit": max(amount, Decimal(0)),
  }


class Books:
  def __init__(self) -> None:
    # One sale of 120 000 kr: NE R11 = 120 000. The engine computes no R15-R28, so R29 = R11.
    self.rows_for: Callable[[str], list[Row]] = lambda _: [row("3001", 120_000)]
    self.closing_entries: list[str] = []


@pytest.fixture(autouse=True)
def books(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Books:
  books = Books()

  async def trial_balance(_session: Any, _company_id: Any, _period_id: Any, *, closing_entry: str = "exclude") -> Row:
    books.closing_entries.append(closing_entry)
    return {"rows": books.rows_for(closing_entry)}

  async def adjustments(*_: Any, **__: Any) -> Row:
    return {"items": [], "nonDeductibleExpenses": Decimal(0), "nonTaxableIncome": Decimal(0)}

  monkeypatch.setattr(reports, "generate_trial_balance", trial_balance)
  if request.node.get_closest_marker("needs_stub") is None:
    monkeypatch.setattr(reports, "load_booked_tax_adjustments", adjustments)
  return books


class Firm:
  def __init__(self, session: AsyncSession, company_id: UUID, period_id: str) -> None:
    self.session, self.id, self.period_id = session, company_id, period_id

  async def preview(self, **inputs: Any) -> EfDeclarationPreview:
    return await compute_ef_declaration_preview(self.session, self.id, self.period_id, inputs)


@pytest_asyncio.fixture
async def firm(session: AsyncSession) -> Firm:
  _, company_id, period_id = await books_company(session, *YEAR, "enskild_firma")
  return Firm(session, company_id, period_id)


def item(preview: EfDeclarationPreview, kind: str) -> EfDeclarationItem:
  (found,) = [item for item in preview["items"] if item["kind"].startswith(kind)]
  return found


def kinds(preview: EfDeclarationPreview) -> list[str]:
  return [item["kind"] for item in preview["items"]]


def rutor(preview: EfDeclarationPreview, *names: str) -> dict[str, int]:
  return {name: preview["rutor"][name] for name in names}  # type: ignore[literal-required]


class TestLegalFormGate:
  @pytest.mark.parametrize("entity_type", ["aktiebolag", "ideell_forening"])
  async def test_refuses_the_form_with_a_typed_coded_error_before_reading_the_period(self, session: AsyncSession, books: Books, entity_type: str) -> None:
    _, company_id, _ = await books_company(session, *YEAR, entity_type)
    # A period that is not there: the form is refused first.
    with pytest.raises(EfDeclarationNotApplicableError) as refused:
      await compute_ef_declaration_preview(session, company_id, str(uuid4()))
    assert (refused.value.code, refused.value.entity_type) == ("EF_DECLARATION_WRONG_LEGAL_FORM", entity_type)
    assert books.closing_entries == []

  async def test_still_computes_the_preview_for_an_enskild_firma(self, firm: Firm) -> None:
    preview = await firm.preview()
    assert preview["fiscalPeriod"] == {"id": firm.period_id, "name": "Räkenskapsår 2025", "period_start": YEAR[0], "period_end": YEAR[1]}
    assert preview["bookedSurplus"] == 120_000
    assert "egenavgifter" in kinds(preview)

  async def test_takes_the_caller_resolved_form_as_a_hint_over_the_companies_row(self, session: AsyncSession, firm: Firm) -> None:
    with pytest.raises(EfDeclarationNotApplicableError):
      await firm.preview(entityType="aktiebolag")
    # The company's own row says aktiebolag: the hint is what lets it through.
    await session.execute(text("UPDATE companies SET entity_type = 'aktiebolag' WHERE id = :c"), {"c": firm.id})
    await session.execute(text("UPDATE company_settings SET entity_type = 'enskild_firma' WHERE company_id = :c"), {"c": firm.id})
    assert (await firm.preview(entityType="enskild_firma"))["bookedSurplus"] == 120_000

  async def test_never_defaults_the_form(self, session: AsyncSession) -> None:
    with pytest.raises(UnknownEntityTypeError) as unknown:
      await compute_ef_declaration_preview(session, uuid4(), str(uuid4()))
    assert unknown.value.code == "COMPANY_ENTITY_TYPE_UNKNOWN"

  async def test_resolves_to_a_registered_400_code_with_swedish_and_english_text(self) -> None:
    structured = get_structured_error(EfDeclarationNotApplicableError("aktiebolag"))
    assert structured.code == "EF_DECLARATION_WRONG_LEGAL_FORM"
    entry = get_error_entry("EF_DECLARATION_WRONG_LEGAL_FORM")
    assert entry is not None
    assert entry.http_status == 400
    assert "enskild firma" in entry.message_sv
    assert "enskild firma" in entry.message_en


class TestTheBaseIsR11:
  """Sale 200 000, rent 50 000 and a year-end depreciation entry of 20 000 (source_type 'year_end'). The operating income statement
  reads the books with 'exclude-all-year-end' and would leave the depreciation out (150 000); NE R11 keeps every bokslut entry but
  the result transfer (130 000)."""

  @pytest.fixture(autouse=True)
  def year_end_depreciation(self, books: Books) -> None:
    books.rows_for = lambda closing_entry: [
      row("3001", 200_000),
      row("5010", -50_000),
      *([] if closing_entry == "exclude-all-year-end" else [row("7832", -20_000)]),
    ]

  async def test_takes_the_booked_surplus_from_ne_r11_year_end_depreciation_included(self, firm: Firm, books: Books) -> None:
    preview = await firm.preview()
    declaration = await generate_ne_declaration(firm.session, firm.id, firm.period_id)
    assert preview["bookedSurplus"] == declaration["rutor"]["R11"] == 130_000
    assert set(books.closing_entries) == {"exclude-final"}

  async def test_computes_egenavgifter_on_that_base(self, firm: Firm) -> None:
    # No periodiseringsfond, so nothing stands between R29 and R42.
    preview = await firm.preview(pfondDesiredAmount=0)
    assert item(preview, "egenavgifter")["computation"]["surplusBeforeEgenavgifter"] == 130_000
    assert rutor(preview, "R29", "R42", "R43") == {"R29": 130_000, "R42": 130_000, "R43": 32_500}


class TestPeriodiseringsfondBaseIsR33:
  """R33 = R29 - R30 (positiv räntefördelning) + R31 (negativ). Egenavgifter (R40-R43) come after R34 on the form: IL 30 kap 6 § adds
  the avdrag back, so it never reduces the base."""

  async def test_does_not_deduct_egenavgifter_from_the_base(self, firm: Firm) -> None:
    # 30 % of 120 000, not 30 % of (120 000 - 30 000 schablonavdrag).
    pfond = item(await firm.preview(), "periodiseringsfond_avsattning")
    assert (pfond["amount"], pfond["computation"]["surplus"], pfond["ne_ruta"]) == (36_000, 120_000, "R34")

  async def test_deducts_positiv_rantefordelning_before_the_30_percent_cap(self, firm: Firm) -> None:
    # Inkomstår 2025: 1 000 000 x 7,96 % = 79 600 in R30 (8,55 % is the 2026 rate).
    preview = await firm.preview(kapitalunderlag=1_000_000)
    pfond = item(preview, "periodiseringsfond_avsattning")
    assert rutor(preview, "R30", "R33") == {"R30": 79_600, "R33": 40_400}
    assert (pfond["amount"], pfond["computation"]["surplus"]) == (12_120, 40_400)

  async def test_adds_negativ_rantefordelning_before_the_30_percent_cap(self, firm: Firm) -> None:
    # Inkomstår 2025: 600 000 x 2,96 % = 17 760 in R31.
    preview = await firm.preview(kapitalunderlag=-600_000)
    pfond = item(preview, "periodiseringsfond_avsattning")
    assert rutor(preview, "R31", "R33") == {"R31": 17_760, "R33": 137_760}
    assert (pfond["amount"], pfond["computation"]["surplus"]) == (41_328, 137_760)


class TestExpansionsfondUsesTheClosingKapitalunderlag:
  async def test_caps_the_fund_at_125_94_percent_of_the_closing_kapitalunderlag_not_the_opening_one(self, firm: Firm) -> None:
    # Opening, for räntefördelning (IL 33 kap): the cap would be 12 594. Closing, for expansionsfond: 503 760.
    fund = item(await firm.preview(kapitalunderlag=10_000, expansionsfondKapitalunderlag=400_000, expansionsfondDesiredChange=50_000), "expansionsfond_")
    assert (fund["computation"]["kapitalunderlag"], fund["computation"]["maxTotalBalance"]) == (400_000, 503_760)
    assert (fund["amount"], fund["ne_ruta"]) == (50_000, "R36")

  async def test_caps_the_okning_at_the_result_before_it(self, firm: Firm) -> None:
    # R35 = 120 000: an underskott made by R36 is what the form forbids ("dock högst överskott vid R35").
    preview = await firm.preview(pfondDesiredAmount=0, expansionsfondKapitalunderlag=400_000, expansionsfondDesiredChange=300_000)
    assert item(preview, "expansionsfond_")["amount"] == 120_000
    assert rutor(preview, "R35", "R36", "R42", "R43") == {"R35": 120_000, "R36": 120_000, "R42": 0, "R43": 0}

  async def test_returns_the_part_of_an_earlier_fund_above_the_cap_without_being_asked(self, firm: Firm) -> None:
    preview = await firm.preview(pfondDesiredAmount=0, expansionsfondKapitalunderlag=100_000, expansionsfondExistingBalance=200_000)
    fund = item(preview, "expansionsfond_")
    assert (fund["kind"], fund["amount"]) == ("expansionsfond_ateforing", 74_060)
    # R42 = 120 000 + 74 060; R43 = 25 %.
    assert rutor(preview, "R37", "R42", "R43") == {"R37": 74_060, "R42": 194_060, "R43": 48_515}
    assert preview["ovrigaUppgifter"] == [{"faltkod": "8012", "label": "Kapitalunderlag expansionsfond (positivt)", "amount": 100_000}]

  async def test_never_borrows_the_opening_kapitalunderlag_when_the_closing_one_is_missing(self, firm: Firm) -> None:
    fund = item(await firm.preview(kapitalunderlag=1_000_000, expansionsfondDesiredChange=50_000), "expansionsfond_")
    assert (fund["kind"], fund["amount"]) == ("expansionsfond_avsattning", 0)
    assert (fund["computation"]["kapitalunderlag"], fund["computation"]["actualChange"]) == (None, 0)


class TestAteforingOfEarlierPeriodiseringsfonder:
  """Per the swedish-ef-skatteplanering skill a fund returns at the latest in the sixth year after the avsättning (a 2019 fund in
  2025), oldest first, in R32, and R33 is the result after räntefördelning and återföring, before this year's avsättning (IL 30
  kap 6 §)."""

  async def test_returns_a_fund_in_its_last_year_and_adds_it_to_the_r33_base(self, firm: Firm) -> None:
    preview = await firm.preview(pfondExistingFonder=[{"cohort_year": 2019, "balance": 50_000}])
    ateforing, avsattning = item(preview, "periodiseringsfond_ateforing"), item(preview, "periodiseringsfond_avsattning")
    assert (ateforing["amount"], ateforing["ne_ruta"], ateforing["label"]) == (50_000, "R32", "Periodiseringsfond 2019: återföring")
    # R33 = 120 000 + 50 000; R34 max 30 % = 51 000.
    assert (avsattning["computation"]["surplus"], avsattning["amount"]) == (170_000, 51_000)
    assert kinds(preview).index("periodiseringsfond_ateforing") < kinds(preview).index("periodiseringsfond_avsattning")
    assert preview["pfondFonder"] == [{"cohort_year": 2019, "balance": 50_000, "latest_return_year": 2025, "status": "mandatory"}]

  async def test_lists_a_fund_not_yet_due_with_its_last_year_and_never_returns_it_on_its_own(self, firm: Firm) -> None:
    preview = await firm.preview(pfondExistingFonder=[{"cohort_year": 2021, "balance": 30_000}])
    assert "periodiseringsfond_ateforing" not in kinds(preview)
    assert item(preview, "periodiseringsfond_avsattning")["amount"] == 36_000
    assert preview["pfondFonder"] == [{"cohort_year": 2021, "balance": 30_000, "latest_return_year": 2027, "status": "optional"}]

  async def test_changes_nothing_without_earlier_funds(self, firm: Firm) -> None:
    preview = await firm.preview()
    assert "periodiseringsfond_ateforing" not in kinds(preview)
    assert item(preview, "periodiseringsfond_avsattning")["amount"] == 36_000
    assert preview["pfondFonder"] == []

  async def test_puts_every_fund_that_cannot_wait_in_one_line_naming_the_years(self, firm: Firm) -> None:
    ateforing = item(
      await firm.preview(pfondExistingFonder=[{"cohort_year": 2019, "balance": 20_000}, {"cohort_year": 2018, "balance": 10_000}]),
      "periodiseringsfond_ateforing",
    )
    assert (ateforing["amount"], ateforing["label"]) == (30_000, "Periodiseringsfonder 2018 och 2019: återföring")
    assert any("senast i 2024 års deklaration" in warning for warning in ateforing["warnings"])


@pytest.mark.needs_stub("api.reports.service.load_booked_tax_adjustments")
async def test_adds_non_deductible_representation_back_and_takes_tax_free_income_out_before_every_later_ruta(firm: Firm, books: Books) -> None:
  # R11 = 203 850 + 150 - 4 000 = 200 000 (each ruta öre-truncated).
  books.rows_for = lambda _: [row("3001", "203850.6"), row("6072", "-4000.6"), row("8314", 150)]
  preview = await firm.preview()
  # R13 and R14 are the NE-bilaga's own sida 2, the figures its SRU file carries. Every base after R29 moves with them: the
  # periodiseringsfond cap is 30 % of R33, 61 155 kr, not 60 000.
  assert rutor(preview, "R12", "R13", "R14", "R29", "R33", "R34") == {
    "R12": 200_000,
    "R13": 4_000,
    "R14": 150,
    "R29": 203_850,
    "R33": 203_850,
    "R34": 61_155,
  }


class TestSida2FromR29ToR43:
  """The form's sums (SKV 2161): R33 = R29 - R30 + R31 + R32, R35 = R33 - R34, R42 = R35 - R36 + R37 - R38 - R39 + R40 - R41, and R43
  at most 25 % of "det resultat som näringsverksamheten visar före ruta R43" (Skatteverket, NE hjälptext). Inkomstår 2025."""

  async def test_fills_every_ruta_from_one_worked_example(self, firm: Firm, books: Books) -> None:
    books.rows_for = lambda _: [row("3001", 500_000)]
    preview = await firm.preview(
      kapitalunderlag=1_000_000,
      pfondExistingFonder=[{"cohort_year": 2019, "balance": 50_000}],
      expansionsfondKapitalunderlag=400_000,
      expansionsfondExistingBalance=100_000,
      expansionsfondDesiredChange=200_000,
      priorYearSchablonavdrag=30_000,
      priorYearActualCharged=25_000,
    )
    assert preview["rutor"] == {
      "R12": 500_000,
      "R13": 0,
      "R14": 0,
      "R29": 500_000,
      "R30": 79_600,  # 7,96 % of 1 000 000
      "R31": 0,
      "R32": 50_000,  # the 2019 fund, in its sixth year
      "R33": 470_400,
      "R34": 141_120,  # 30 % of R33
      "R35": 329_280,
      "R36": 200_000,  # under both R35 and the 125,94 % room (403 760)
      "R37": 0,
      "R40": 30_000,
      "R41": 25_000,
      "R42": 134_280,
      "R43": 33_570,  # not 25 % of R11 + R40 - R41 = 126 250, every deduction above it left out
    }
    assert [(item["ne_ruta"], item["amount"]) for item in preview["items"]] == [
      ("R30", 79_600),
      ("R32", 50_000),
      ("R34", 141_120),
      ("R36", 200_000),
      ("R43", 33_570),
    ]
    assert preview["ovrigaUppgifter"] == [
      {"faltkod": "8009", "label": "Kapitalunderlag för räntefördelning (positivt)", "amount": 1_000_000},
      {"faltkod": "8012", "label": "Kapitalunderlag expansionsfond (positivt)", "amount": 400_000},
    ]

  async def test_caps_r30_at_r29_and_reports_the_saved_fordelningsbelopp(self, firm: Firm, books: Books) -> None:
    books.rows_for = lambda _: [row("3001", 50_000)]
    preview = await firm.preview(kapitalunderlag=1_000_000)
    assert rutor(preview, "R29", "R30", "R33", "R34", "R42", "R43") == {"R29": 50_000, "R30": 50_000, "R33": 0, "R34": 0, "R42": 0, "R43": 0}
    assert preview["ovrigaUppgifter"] == [
      {"faltkod": "8009", "label": "Kapitalunderlag för räntefördelning (positivt)", "amount": 1_000_000},
      {"faltkod": "8011", "label": "Positivt fördelningsbelopp som sparas till nästa beskattningsår", "amount": 29_600},
    ]

  async def test_uses_a_sparat_fordelningsbelopp_and_states_a_negative_kapitalunderlag_in_8010(self, firm: Firm) -> None:
    preview = await firm.preview(kapitalunderlag=-100_000, sparatFordelningsbelopp=20_000)
    assert rutor(preview, "R30", "R31", "R33") == {"R30": 20_000, "R31": 0, "R33": 100_000}
    assert preview["ovrigaUppgifter"] == [{"faltkod": "8010", "label": "Kapitalunderlag för räntefördelning (negativt)", "amount": 100_000}]

  async def test_tells_the_owner_what_r29_leaves_out(self, firm: Firm) -> None:
    preview = await firm.preview()
    assert preview["warnings"] == [R29_FROM_BOOKED_RESULT]
    assert preview["ovrigaUppgifter"] == []
