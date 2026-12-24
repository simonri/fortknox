"""Port of src/lib/vat/__tests__/voucher-vat-impact.test.ts: what a verifikat that is not posted yet would do to the
momsdeklaration (crm#1447). The SQL answers the same shapes in tests/bookkeeping/test_pg_voucher_vat_impact_shapes.py."""

import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import pytest
from api.common.format import format_currency
from api.reports import vat_revenue_accounts
from api.tax import service as tax_service
from api.tests.vat.conftest import Filer, MakeFiler
from api.vat.voucher_vat_impact import (
  VoucherVatDeclarationImpact,
  VoucherVatPeriod,
  momsredovisning_shape_of_lines,
  preview_voucher_vat_declaration,
  rutor_change_of_lines,
  voucher_vat_declaration_impact,
)
from sqlalchemy import text

type L = tuple[str, float, float]


def to_lines(lines: Sequence[L]) -> list[dict[str, Any]]:
  return [{"account_number": account, "debit_amount": debit, "credit_amount": credit} for account, debit, credit in lines]


AB = ["1630"]
EF = ["1630", "2012"]
OCTOBER: VoucherVatPeriod = {
  "type": "monthly",
  "year": 2026,
  "period": 10,
  "start": "2026-10-01",
  "end": "2026-10-31",
  "label": "Oktober 2026",
  "filed_on": None,
}
# The correction crm#1447 staged: input VAT taken on an earlier year's verifikat that was never declared moves to cost, and the
# reverse-charge output VAT moves to 2650 for the omprövning of that period, with öresavrundning.
HISTORICAL_CORRECTION: list[L] = [("5420", 1000.4, 0), ("2645", 0, 1000.4), ("2614", 1000.4, 0), ("2650", 0, 1000), ("3740", 0, 0.4)]
# An ordinary domestic sale with VAT of another scheme booked straight to 2650 next to it, every line in credit against the bank.
SALE_WITH_2650_LINE: list[L] = [("1930", 1350, 0), ("3001", 0, 1000), ("2611", 0, 250), ("2650", 0, 100)]
SALE: list[L] = [("1930", 1250, 0), ("3001", 0, 1000), ("2611", 0, 250)]


class TestMomsredovisningShapeOfLines:
  @pytest.mark.parametrize(
    ("lines", "shape"),
    [
      pytest.param(HISTORICAL_CORRECTION, "net_account_shape", id="the crm#1447 historical correction"),
      pytest.param([("2611", 250, 0), ("2641", 0, 80), ("2650", 0, 170)], "net_account_shape", id="a classic settlement"),
      pytest.param([("2611", 100, 0), ("2650", 0, 90), ("6570", 0, 10)], "net_account_shape", id="a settlement with a cost line"),
      pytest.param([("2641", 0, 80), ("1650", 80, 0)], "net_account_shape", id="2641 against 1650"),
      pytest.param([("2610", 86217, 0), ("1650", 0, 86217)], "net_account_shape", id="2610 D / 1650 K"),
      pytest.param([("1630", 86217, 0), ("2610", 0, 86217)], "tax_account_shape", id="1630 D / 2610 K"),
      pytest.param([("2611", 249.6, 0), ("2641", 0, 99.2), ("3740", 0, 0.4), ("1630", 0, 150)], "tax_account_shape", id="settled against 1630"),
      pytest.param([("1630", 25136, 0), ("3980", 0, 25136)], None, id="a bidrag received on the skattekonto"),
      pytest.param([("5410", 400, 0), ("2641", 100, 0), ("1630", 0, 500)], None, id="a business verifikat paid from the skattekonto"),
      pytest.param([("2650", 150, 0), ("1630", 0, 150)], None, id="2650 paid from 1630"),
      pytest.param(SALE, None, id="a sale"),
      pytest.param([("2645", 25, 0), ("2614", 0, 25), ("4535", 100, 0), ("2440", 0, 100)], None, id="a reverse-charge purchase"),
      pytest.param([("5420", 1000, 0), ("2645", 0, 1000)], None, id="the correction without its 2650 leg"),
    ],
  )
  def test_reads_the_sql_shapes_over_one_verifikat(self, lines: list[L], shape: str | None) -> None:
    assert momsredovisning_shape_of_lines(to_lines(lines), AB) == shape

  def test_reads_2012_as_the_skattekonto_only_for_an_enskild_firma(self) -> None:
    lines = to_lines([("2611", 300, 0), ("2012", 0, 300)])
    assert momsredovisning_shape_of_lines(lines, EF) == "tax_account_shape"
    assert momsredovisning_shape_of_lines(lines, AB) is None

  @pytest.mark.parametrize(
    "lines",
    [
      pytest.param(SALE_WITH_2650_LINE, id="a sale with a 2650 line next to it, all in credit"),
      pytest.param([(a, c, d) for a, d, c in SALE_WITH_2650_LINE], id="its storno, all in debit"),
      pytest.param([("1510", 1250, 0), ("3001", 0, 1000), ("2650", 0, 250)], id="a sale whose output VAT was booked on 2650"),
      pytest.param([*SALE, ("2650", 0, 0)], id="a sale whose only 2650 line is a zero line"),
      pytest.param([("1630", 30000, 0), ("3980", 0, 24000), ("1650", 0, 6000)], id="a grant next to a VAT refund on the skattekonto"),
    ],
  )
  def test_reads_a_sale_or_a_purchase_with_a_same_side_2650_line_as_ordinary(self, lines: list[L]) -> None:
    assert momsredovisning_shape_of_lines(to_lines(lines), AB) is None

  @pytest.mark.parametrize(
    "lines",
    [
      pytest.param([("2641", 0, 488), ("2650", 0, 891), ("6992", 1379, 0)], id="a write-off of VAT balances to a cost"),
      pytest.param([("2641", 0, 475), ("1650", 0, 6369), ("2012", 6844, 0)], id="VAT balances moved to the owner"),
      pytest.param([("6110", 400, 0), ("2641", 100, 0), ("1650", 50, 0), ("1930", 0, 550)], id="a purchase with only 2641, next to a 1650 line"),
      pytest.param([("1930", 250, 0), ("3001", 0, 0), ("2611", 0, 150), ("2650", 0, 100)], id="a sale whose only base line is a zero line"),
      # With a line against 2650/1650.
      pytest.param([("2611", 1000, 0), ("2641", 0, 400), ("2650", 0, 600), ("2650", 500, 0), ("1930", 0, 500)], id="a settle-and-pay voucher"),
      pytest.param([("1510", 1000, 0), ("3001", 0, 1000), ("2611", 250, 0), ("2650", 0, 250)], id="a year-end voucher next to a sales line"),
      pytest.param([("2611", 300, 0), ("3001", 300, 0), ("3988", 0, 300), ("1650", 0, 300)], id="output VAT moved to 1650 next to a sales correction"),
      pytest.param([*SALE_WITH_2650_LINE, ("3001", 100, 0), ("2611", 25, 0), ("1930", 0, 125)], id="a sale mixed with a refund"),
      # A row from before the single-side constraint: 2650 nets to credit.
      pytest.param([("2611", 250, 0), ("2650", 40, 290)], id="a line stored with both sides"),
    ],
  )
  def test_keeps_these_a_momsredovisning(self, lines: list[L]) -> None:
    assert momsredovisning_shape_of_lines(to_lines(lines), AB) == "net_account_shape"


class TestRutorChangeOfLines:
  def test_folds_the_lines_through_the_declared_map_signed_as_filed(self) -> None:
    assert rutor_change_of_lines(to_lines(SALE)) == {"ruta05": 1000, "ruta10": 250, "ruta49": 250}

  def test_leaves_out_a_ruta_49_that_nets_to_zero(self) -> None:
    lines = to_lines([("2645", 25, 0), ("2614", 0, 25), ("4535", 100, 0), ("2440", 0, 100)])
    assert rutor_change_of_lines(lines) == {"ruta21": 100, "ruta30": 25, "ruta48": 25}

  def test_is_empty_for_a_voucher_on_no_ruta_account(self) -> None:
    assert rutor_change_of_lines(to_lines([("6110", 400, 0), ("1930", 0, 400)])) == {}

  def test_reads_the_companys_own_classification(self) -> None:
    dynamic = {"mappingByAccount": {"3011": {"box": "ruta05", "side": "credit"}}, "explicitAccounts": {"3011"}}
    lines = to_lines([("1930", 100, 0), ("3011", 0, 100)])
    assert rutor_change_of_lines(lines, dynamic) == {"ruta05": 100}
    assert rutor_change_of_lines(lines) == {}


def impact(lines: Sequence[L], **overrides: Any) -> VoucherVatDeclarationImpact:
  asked: dict[str, Any] = {"entry_date": "2026-10-25", "is_opening_balance": False, "vat_period": OCTOBER, "tax_accounts": AB, **overrides}
  return voucher_vat_declaration_impact(lines=to_lines(lines), **asked)


def reading(result: VoucherVatDeclarationImpact) -> tuple[Any, ...]:
  return result["counted"], result["excluded_as"], result["rutor_change"]


class TestVoucherVatDeclarationImpact:
  def test_says_the_correction_stays_out_of_the_periods_rutor_and_why(self) -> None:
    result = impact(HISTORICAL_CORRECTION)
    assert (result["status"], result["vat_period"], *reading(result)) == ("ok", OCTOBER, False, "net_account_shape", {})
    assert result["summary"] == (
      "Ingår inte i momsdeklarationen för Oktober 2026: verifikatet har en rad på ett momsdeklarationskonto och en på 2650/1650 och räknas "
      + "därför som momsredovisning. Ingen ruta ändras."
    )

  def test_shows_the_rutor_the_same_correction_would_move_without_its_2650_leg(self) -> None:
    result = impact([("5420", 1000, 0), ("2645", 0, 1000)])
    assert reading(result) == (True, None, {"ruta48": -1000, "ruta49": 1000})
    kr = format_currency(1000)
    assert result["summary"] == f"Ändrar momsdeklarationen för Oktober 2026: ruta 48 -{kr}, ruta 49 +{kr}."

  def test_says_when_the_period_it_moves_is_already_filed(self) -> None:
    filed = {**OCTOBER, "filed_on": "2026-11-12"}
    moved = impact([("5420", 1000, 0), ("2645", 0, 1000)], vat_period=filed)
    assert "Momsperioden är redan deklarerad (inlämnad 2026-11-12)" in moved["summary"]
    # Nothing to say about a filed period when no ruta moves.
    assert "redan deklarerad" not in impact(HISTORICAL_CORRECTION, vat_period=filed)["summary"]

  def test_reads_a_sale_with_a_2650_line_next_to_it(self) -> None:
    result = impact(SALE_WITH_2650_LINE)
    assert reading(result) == (True, None, {"ruta05": 1000, "ruta10": 250, "ruta49": 250})
    base, moms = format_currency(1000), format_currency(250)
    assert result["summary"] == f"Ändrar momsdeklarationen för Oktober 2026: ruta 05 +{base}, ruta 10 +{moms}, ruta 49 +{moms}."

  def test_names_the_skattekonto_shape(self) -> None:
    result = impact([("1630", 300, 0), ("2610", 0, 300)])
    assert reading(result) == (False, "tax_account_shape", {})
    assert "verifikatet flyttar bara moms mellan momskonton och skattekontot" in result["summary"]

  def test_says_when_a_counted_voucher_moves_no_ruta(self) -> None:
    result = impact([("6110", 400, 0), ("1930", 0, 400)])
    assert reading(result) == (True, None, {})
    assert result["summary"] == "Påverkar ingen ruta i momsdeklarationen."

  def test_shows_moving_vilande_moms_as_a_ruta_48_deduction(self) -> None:
    result = impact([("2641", 321.75, 0), ("2648", 0, 321.75)])
    assert reading(result) == (True, None, {"ruta48": Decimal("321.75"), "ruta49": Decimal("-321.75")})
    kr = format_currency(321.75)
    assert result["summary"] == f"Ändrar momsdeklarationen för Oktober 2026: ruta 48 +{kr}, ruta 49 -{kr}."

  def test_moves_no_ruta_while_moms_rests_on_2648(self) -> None:
    assert reading(impact([("6210", 1287.25, 0), ("2648", 321.75, 0), ("1930", 0, 1609)])) == (True, None, {})

  def test_keeps_an_opening_balance_on_the_periods_first_day_out_and_is_never_a_shape(self) -> None:
    result = impact([("2641", 300, 0), ("2650", 0, 300)], is_opening_balance=True, entry_date="2026-10-01")
    assert reading(result) == (False, "opening_balance", {})

  def test_leaves_an_opening_balance_later_in_the_period_undecided_until_posting(self) -> None:
    result = impact([("1630", 300, 0), ("2611", 0, 300)], is_opening_balance=True, entry_date="2026-10-03")
    assert reading(result) == (None, None, {"ruta10": 300, "ruta49": 300})
    assert "bara om inget annat verifikat i perioden är daterat före den" in result["summary"]

  def test_works_without_a_momsperiod_setting(self) -> None:
    result = impact(HISTORICAL_CORRECTION, vat_period=None)
    assert (result["vat_period"], result["counted"], result["excluded_as"]) == (None, False, "net_account_shape")
    assert re.match(r"^Ingår inte i momsdeklarationen: ", result["summary"])


@pytest.fixture
def tax_reads(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  """The skattekonto accounts and the chart's own classification answered; the companies the first was asked for."""
  asked: list[Any] = []

  async def tax_accounts(_session: Any, company_id: Any) -> list[str]:
    asked.append(company_id)
    return AB

  async def no_own_classification(*_: Any) -> dict[str, Any]:
    return {"mappingByAccount": {}, "explicitAccounts": set()}

  monkeypatch.setattr(tax_service, "skattekonto_shape_accounts", tax_accounts)
  monkeypatch.setattr(vat_revenue_accounts, "fetch_dynamic_vat_accounts", no_own_classification)
  return asked


async def preview(filer: Filer, lines: Sequence[L] = HISTORICAL_CORRECTION, *, day: str = "2026-10-25", ib: bool = False) -> VoucherVatDeclarationImpact:
  return await preview_voucher_vat_declaration(filer.session, filer.company_id, entry_date=day, lines=to_lines(lines), is_opening_balance=ib)


@pytest.mark.asyncio
class TestPreviewVoucherVatDeclaration:
  async def test_resolves_the_monthly_period_and_reads_the_skattekonto_accounts(self, make_filer: MakeFiler, tax_reads: list[Any]) -> None:
    filer = await make_filer(vat_registered=True, moms_period="monthly")
    result = await preview(filer)
    assert tax_reads == [filer.company_id]
    assert (result["status"], result["vat_period"], *reading(result)) == ("ok", OCTOBER, False, "net_account_shape", {})

  @pytest.mark.usefixtures("tax_reads")
  async def test_carries_the_filing_record_of_the_period_that_holds_the_date(self, make_filer: MakeFiler) -> None:
    filer = await make_filer(vat_registered=True, moms_period="monthly")
    for month, completed in [("2026-09", "2026-10-12T08:00:00+00:00"), ("2026-10", "2026-11-10T08:00:00+00:00")]:
      await filer.deadline(tax_deadline_type="moms_monthly", tax_period=month, is_completed=True, completed_at=completed, status="confirmed", notes=None)
    assert (await preview(filer))["vat_period"] == {**OCTOBER, "filed_on": "2026-11-10"}

  @pytest.mark.usefixtures("tax_reads")
  async def test_resolves_a_quarter(self, make_filer: MakeFiler) -> None:
    filer = await make_filer(vat_registered=True, moms_period="quarterly")
    assert (await preview(filer))["vat_period"] == {
      "type": "quarterly",
      "year": 2026,
      "period": 4,
      "start": "2026-10-01",
      "end": "2026-12-31",
      "label": "Kvartal 4 2026",
      "filed_on": None,
    }

  @pytest.mark.usefixtures("tax_reads")
  async def test_takes_helarsmoms_from_the_rakenskapsar_named_by_the_year_it_ends(self, make_filer: MakeFiler) -> None:
    filer = await make_filer(vat_registered=True, moms_period="yearly", fiscal_year_start_month=7)
    await filer.years(("2026-07-01", "2027-06-30"))
    period = (await preview(filer))["vat_period"]
    assert period is not None
    assert (period["type"], period["year"], period["period"], period["start"], period["end"]) == ("yearly", 2027, 1, "2026-07-01", "2027-06-30")

  @pytest.mark.usefixtures("tax_reads")
  async def test_names_the_rakenskapsar_that_holds_the_date_not_the_one_ending_in_its_calendar_year(self, make_filer: MakeFiler) -> None:
    filer = await make_filer(vat_registered=True, moms_period="yearly", fiscal_year_start_month=7)
    await filer.years(("2024-07-01", "2025-06-30"), ("2025-07-01", "2026-06-30"))
    result = await preview(filer, SALE, day="2025-09-15")
    period = result["vat_period"]
    assert period is not None
    assert (period["year"], period["start"], period["end"], period["label"]) == (2026, "2025-07-01", "2026-06-30", "Helår 2026")
    assert "för Helår 2026" in result["summary"]
    # An opening balance on the first day of that year is on the year's first day.
    opening = await preview(filer, [("1930", 1000, 0), ("2081", 0, 1000)], day="2025-07-01", ib=True)
    assert (opening["counted"], opening["excluded_as"]) == (False, "opening_balance")

  @pytest.mark.usefixtures("tax_reads")
  async def test_takes_the_calendar_year_when_no_rakenskapsar_holds_the_date(self, make_filer: MakeFiler) -> None:
    filer = await make_filer(vat_registered=True, moms_period="yearly")
    period = (await preview(filer))["vat_period"]
    assert period is not None
    assert (period["year"], period["start"], period["end"]) == (2026, "2026-01-01", "2026-12-31")

  async def test_answers_not_vat_registered_without_reading_further(self, make_filer: MakeFiler, tax_reads: list[Any]) -> None:
    result = await preview(await make_filer(vat_registered=False))
    assert (result["status"], result["counted"], result["rutor_change"]) == ("not_vat_registered", None, {})
    assert tax_reads == []

  @pytest.mark.usefixtures("tax_reads")
  async def test_answers_unavailable_when_a_read_fails_and_leaves_the_session_usable(self, make_filer: MakeFiler, monkeypatch: pytest.MonkeyPatch) -> None:

    async def boom(session: Any, _company_id: Any) -> Any:
      await session.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(tax_service, "skattekonto_shape_accounts", boom)
    filer = await make_filer(vat_registered=True, moms_period="monthly")
    result = await preview(filer)
    assert (result["status"], *reading(result)) == ("unavailable", None, None, {})
    assert (await filer.session.execute(text("SELECT 1"))).scalar_one() == 1
