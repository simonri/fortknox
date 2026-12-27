"""The momsdeklaration over stored verifikat: src/lib/reports/__tests__/vat-declaration.test.ts, vat-declaration-customer-loss.test.ts
and vat-period-resolution.test.ts. What get_vat_declaration_totals counts has its own tests against Accounted's SQL (tests/vat)."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from api.reports.period_dates import calculate_period_dates, format_period_label
from api.reports.vat_accounts import VAT_INPUT_ACCOUNTS, VAT_OUTPUT_ACCOUNTS
from api.reports.vat_declaration import calculate_vat_declaration, rc_input_totals_from_declaration, resolve_period_dates
from api.reports.vat_declaration_checks import run_vat_declaration_checks
from api.reports.vat_settlement import build_vat_settlement_proposal
from api.tests.reports.conftest import Books
from api.vat import declaration_totals_rpc
from sqlalchemy import text

JANUARY = ("monthly", 2026, 1)
CALENDAR_YEAR = {"start": "2026-01-01", "end": "2026-12-31", "source": "calendar_fallback"}
RENT = "Frivilligt momspliktiga hyresintäkter"
RECOVERED = "Återvunna, tidigare avskrivna kundfordringar"

type Lines = Sequence[tuple[str, float | str]]
type Account = tuple[str, str, str | None, str | None]


def account(number: str, name: str = "Konto", rate: str | None = None, treatment: str | None = None) -> Account:
  return number, name, rate, treatment


@pytest_asyncio.fixture
async def empty(books: Books, accounted_sql: None) -> Books:
  """The company without the chart it is seeded with."""
  await books.session.execute(text("DELETE FROM chart_of_accounts WHERE company_id = :c"), {"c": books.company_id})
  return books


async def add_chart(books: Books, *accounts: Account) -> None:
  for number, name, rate, treatment in accounts:
    await books.insert_chart(number, name, rate=rate, treatment=treatment)


async def declare(
  books: Books, lines: Lines, *chart: Account, sources: Sequence[str] = ("manual",), period: tuple[str, int, int] = JANUARY, **options: Any
) -> dict[str, Any]:
  """The declaration of a period whose first verifikat holds `lines`: (account, amount), debit positive. The rest of `sources`
  are verifikat without a line the declaration reads."""
  await add_chart(books, *chart)
  day = f"{period[1]}-{period[2] if period[0] == 'monthly' else 1:02d}-15"
  for number, source in enumerate(sources):
    posted = [(on, max(Decimal(amount), 0), max(-Decimal(amount), 0)) for on, amount in lines] if number == 0 else []
    await books.verifikat(day, *posted, source_type=source)
  return await calculate_vat_declaration(books.session, books.company_id, *period, **options)


def filled(declaration: dict[str, Any]) -> dict[str, Decimal]:
  return {ruta.removeprefix("ruta"): amount for ruta, amount in declaration["rutor"].items() if amount != 0}


def bases(declaration: dict[str, Any]) -> list[Decimal]:
  return [declaration["breakdown"]["invoices"][rate] for rate in ("base25", "base12", "base6")]


def codes(findings: Sequence[Any]) -> list[str]:
  return [finding["code"] for finding in findings]


def r(**rutor: float | str) -> dict[str, Decimal]:
  """The rutor that are not zero: r(_05=100)."""
  return {ruta.removeprefix("_"): Decimal(amount) for ruta, amount in rutor.items()}


SALE = (("2611", -2500), ("3001", -10000))
THREE_RATES = (("3001", -10000), ("2611", -2500), ("3002", -5000), ("2621", -600), ("3003", -3000), ("2631", -180))


class TestPeriodDatesAndLabels:
  @pytest.mark.parametrize(
    ("period", "dates"),
    [
      (("monthly", 2024, 1), ("2024-01-01", "2024-01-31")),
      (("monthly", 2024, 12), ("2024-12-01", "2024-12-31")),
      (("quarterly", 2024, 1), ("2024-01-01", "2024-03-31")),
      (("quarterly", 2024, 4), ("2024-10-01", "2024-12-31")),
      (("yearly", 2024, 1), ("2024-01-01", "2024-12-31")),
    ],
  )
  def test_the_dates_of_a_calendar_period(self, period: Any, dates: tuple[str, str]) -> None:
    assert calculate_period_dates(*period) == dates

  @pytest.mark.parametrize(
    ("period", "label"),
    [
      (("monthly", 2024, 1), "Januari 2024"),
      (("monthly", 2024, 6), "Juni 2024"),
      (("monthly", 2024, 12), "December 2024"),
      (("quarterly", 2024, 3), "Kvartal 3 2024"),
      (("yearly", 2024, 1), "Helår 2024"),
    ],
  )
  def test_the_label_of_a_period(self, period: Any, label: str) -> None:
    assert format_period_label(*period) == label


@pytest.mark.asyncio
class TestRutorOffTheLedger:
  """Each account on its ruta; every ruta not named is zero."""

  @pytest.mark.parametrize(
    ("lines", "rutor"),
    [
      pytest.param((), r(), id="no ledger lines"),
      pytest.param((("1510", 10000), ("2897", -10000)), r(), id="a refundable deposit on a liability account is no turnover"),
      pytest.param((("2641", 250), ("2641", 120)), r(_48=370, _49=-370), id="input VAT off 2641"),
      pytest.param((("2645", 500), ("2641", 200)), r(_48=700, _49=-700), id="calculated input VAT of an EU purchase"),
      pytest.param((("3308", -8000), ("3305", -12000)), r(_39=8000, _40=12000), id="EU services and export"),
      pytest.param((*SALE, ("2611", 625), ("3001", 2500)), r(_05=7500, _10=1875, _49=1875), id="a credit note is a net reduction"),
      pytest.param((*SALE, ("2641", 350)), r(_05=10000, _10=2500, _48=350, _49=2150), id="ruta 49 is output less input"),
      pytest.param((("2611", -500), ("2641", 3000)), r(_10=500, _48=3000, _49=-2500), id="a refund"),
      pytest.param((*THREE_RATES, ("2641", 1000)), r(_05=18000, _10=2500, _11=600, _12=180, _48=1000, _49=2280), id="three rates in a period"),
      pytest.param((("2614", -1250), ("2624", -120), ("2634", -60), ("2645", 1430)), r(_30=1250, _31=120, _32=60, _48=1430), id="fiktiv moms per rate"),
      pytest.param(
        (*SALE, ("2614", -500), ("2641", 300), ("2645", 500)), r(_05=10000, _10=2500, _30=500, _48=800, _49=2200), id="ruta 49 counts the fiktiva momsen"
      ),
      pytest.param((("4515", 25000), ("2614", -6250), ("2645", 6250)), r(_20=25000, _30=6250, _48=6250), id="EU goods"),
      pytest.param((("4531", 3000), ("2614", -750), ("2645", 750)), r(_22=3000, _30=750, _48=750), id="services from outside the EU"),
      pytest.param((("4415", 100000), ("2614", -25000), ("2647", 25000)), r(_23=100000, _30=25000, _48=25000), id="domestic goods"),
      pytest.param((("4425", 8000), ("2614", -2000), ("2647", 2000)), r(_24=8000, _30=2000, _48=2000), id="domestic services"),
      pytest.param(SALE, r(_05=10000, _10=2500, _49=2500), id="no purchase base without a cost account of reverse charge"),
      pytest.param(
        (("4535", 5000), ("4535", -1000), ("2614", -1250), ("2614", 250), ("2645", 1250), ("2645", -250)),
        r(_21=4000, _30=1000, _48=1000),
        id="a credit note nets out of the purchase base",
      ),
      pytest.param((("2647", 500), ("2614", -500)), r(_30=500, _48=500), id="domestic calculated input VAT"),
      pytest.param((("2615", -2500), ("2625", -600), ("2635", -180), ("2641", 3280)), r(_48=3280, _60=2500, _61=600, _62=180), id="import VAT"),
      pytest.param((("4545", 10000), ("2615", -2500), ("2641", 2500)), r(_48=2500, _50=10000, _60=2500), id="the import base"),
      pytest.param((("3401", -1000), ("2612", -250)), r(_06=1000, _10=250, _49=250), id="uttag"),
      pytest.param((("3004", -1000), ("3100", -2000), ("3404", -500), ("3980", -3000), ("3994", -1500)), r(_42=8000), id="exempt sales"),
      pytest.param((("3108", -15000), ("3105", -8000)), r(_35=15000, _36=8000), id="goods to the EU and export"),
      pytest.param((("2612", -1000), ("2623", -200), ("2636", -50)), r(_10=1000, _11=200, _12=50, _49=1250), id="the other output accounts"),
      pytest.param((("2621", -600), ("3002", -5000), ("2641", 200)), r(_05=5000, _11=600, _48=200, _49=400), id="output VAT at one rate only"),
      pytest.param((("3001", -10000), ("2610", -2500)), r(_05=10000, _10=2500, _49=2500), id="2610 posted to directly"),
      pytest.param((("2620", -600), ("2630", -180)), r(_11=600, _12=180, _49=780), id="2620 and 2630 posted to directly"),
      pytest.param((("2618", -500), ("2628", -120), ("2638", -60)), r(), id="vilande output VAT while it rests"),
      pytest.param((("2618", 500), ("2611", -500)), r(_10=500, _49=500), id="vilande output VAT moved to 2611 (crm#1562)"),
      pytest.param((("2610", -1000), ("2611", -500)), r(_10=1500, _49=1500), id="a group account and its sub-account"),
      pytest.param((("2640", 200),), r(_48=200, _49=-200), id="2640 posted to directly"),
      pytest.param((("2648", 250),), r(), id="vilande input VAT while it rests"),
      pytest.param((("2641", "321.75"), ("2648", "-321.75")), r(_48="321.75", _49="-321.75"), id="vilande input VAT moved to 2641 (crm#1562)"),
      pytest.param((("2641", 1000), ("2648", 250)), r(_48=1000, _49=-1000), id="2641 beside a resting 2648"),
      pytest.param((("3001", -10000),), r(_05=10000), id="SKV rule 1: a sales base without output VAT is left for the checks"),
      pytest.param((("4535", 5000),), r(_21=5000), id="SKV rule 3: a purchase base without output VAT"),
      pytest.param((("4545", 10000),), r(_50=10000), id="SKV rule 5: an import base without import VAT"),
      pytest.param(
        (("2611", -2500), ("2621", -600), ("2631", -180), ("2614", -1250), ("2615", -500), ("2641", 1000), ("2645", 1250)),
        r(_10=2500, _11=600, _12=180, _30=1250, _48=2250, _49=2780, _60=500),
        id="SKV rule 7: summaMoms",
      ),
    ],
  )
  async def test_the_rutor_of(self, empty: Books, lines: Lines, rutor: dict[str, Decimal]) -> None:
    assert filled(await declare(empty, lines)) == rutor

  async def test_sales_and_their_base_per_rate(self, empty: Books) -> None:
    declaration = await declare(empty, THREE_RATES, sources=("invoice_created", "invoice_created"))
    assert filled(declaration) == r(_05=18000, _10=2500, _11=600, _12=180, _49=3280)
    assert bases(declaration) == [10000, 5000, 3000]

  async def test_eu_services_and_the_breakdown_of_reverse_charge(self, empty: Books) -> None:
    declaration = await declare(empty, (("4535", 5000), ("2614", -1250), ("2645", 1250)))
    assert filled(declaration) == r(_21=5000, _30=1250, _48=1250)
    assert {ruta: amount for ruta, amount in declaration["breakdown"]["reverseCharge"].items() if amount} == {"ruta21": 5000, "ruta30": 1250}

  @pytest.mark.parametrize(
    ("sources", "counts"),
    [
      ((), (0, 0)),
      (("invoice_created", "invoice_created"), (2, 0)),
      (("invoice_created", "credit_note"), (2, 0)),
      (("bank_transaction", "bank_transaction", "manual"), (0, 2)),
    ],
  )
  async def test_counts_the_verifikat_of_invoices_and_of_bank_transactions(self, empty: Books, sources: Sequence[str], counts: tuple[int, int]) -> None:
    declaration = await declare(empty, (), sources=sources)
    assert (declaration["invoiceCount"], declaration["transactionCount"]) == counts

  async def test_domestic_reverse_charge_on_accounts_with_only_a_momskod(self, empty: Books) -> None:
    """4420 (tjänster) in ruta 24 and 4410 (varor) in ruta 23: neither is a BAS basis account (crm#1754)."""
    declaration = await declare(
      empty,
      (("4420", 8000), ("4410", 4000), ("2614", -3000), ("2647", 3000)),
      account("4420", "Inköp av tjänster i Sverige, omvänd betalningsskyldighet", treatment="reverse_charge_domestic"),
      account("4410", "Inköp av råvaror och material i Sverige, omvänd betalningsskyldighet", treatment="reverse_charge_domestic"),
    )
    assert filled(declaration) == r(_23=4000, _24=8000, _30=3000, _48=3000)

  @pytest.mark.parametrize("read", ["get_vat_declaration_totals", "invoice_write_offs", "chart_of_accounts"])
  async def test_a_read_that_fails_is_no_empty_declaration(self, empty: Books, monkeypatch: pytest.MonkeyPatch, read: str) -> None:
    fail_reading(monkeypatch, empty, read)
    with pytest.raises(RuntimeError, match="canceling statement"):
      await declare(empty, SALE)


def fail_reading(monkeypatch: pytest.MonkeyPatch, books: Books, read: str) -> None:
  if read == "get_vat_declaration_totals":

    async def refuse(*_: Any) -> Any:
      raise RuntimeError("canceling statement due to statement timeout")

    monkeypatch.setattr(declaration_totals_rpc, read, refuse)
    return
  execute = books.session.execute

  async def guarded(statement: Any, *args: Any, **kwargs: Any) -> Any:
    if "SELECT" in str(statement) and f"FROM {read}" in str(statement):
      raise RuntimeError("canceling statement due to statement timeout")
    return await execute(statement, *args, **kwargs)

  monkeypatch.setattr(books.session, "execute", guarded)


INFERRED_25 = "Försäljning tjänster inom Sverige, 25 % moms"


@pytest.mark.asyncio
class TestTheCompanysOwnRevenueAccounts:
  """Membership of ruta 05 follows the account's Standard moms, not a BAS list (#1261)."""

  @pytest.mark.parametrize(
    ("lines", "chart", "rutor", "per_rate"),
    [
      pytest.param(
        (("3011", -9725), ("2611", "-2431.25")),
        [account("3011", INFERRED_25)],
        r(_05=9725, _10="2431.25", _49="2431.25"),
        [9725, 0, 0],
        id="a rate the number and the name agree on (#1289)",
      ),
      pytest.param(
        (("3013", -8000), ("2631", -480)), [account("3013", rate="0.06")], r(_05=8000, _12=480, _49=480), [0, 0, 8000], id="an account with a momssats"
      ),
      pytest.param(
        (("3011", -4000), ("3013", -1000), ("3001", -2000)),
        [account("3011", rate="0.25"), account("3013", rate="0.06")],
        r(_05=7000),
        [6000, 0, 1000],
        id="each in the base of its own rate",
      ),
      pytest.param((("3000", -5000), ("2611", -1250)), [account("3000", rate="0.25")], r(_05=5000, _10=1250, _49=1250), [5000, 0, 0], id="3000 counted once"),
      pytest.param((("3000", -5000), ("3001", -2000)), [account("3000", rate="0.25")], r(_05=7000), [7000, 0, 0], id="a rated 3000 in its base"),
      pytest.param((("3000", -5000),), [], r(_05=5000), [0, 0, 0], id="3000 without a rate has no base"),
      pytest.param((("3013", -8000), ("3013", 1000)), [account("3013", rate="0.06")], r(_05=7000), [0, 0, 7000], id="a credit note on the account"),
      pytest.param((("3001", -10000),), [account("3001", rate="0.25")], r(_05=10000), [10000, 0, 0], id="a BAS account with its rate counted once"),
      pytest.param(
        (("3211", -5000), ("3231", -3000)),
        [account("3211", rate="0.25"), account("3231", rate="0.25")],
        r(_41=3000),
        [0, 0, 0],
        id="accounts of other rutor stay out of ruta 05",
      ),
      pytest.param((("3108", -4000),), [account("3108", rate="0.25")], r(_35=4000), [0, 0, 0], id="a rate does not move 3108 from ruta 35"),
      pytest.param(
        (("3106", -2000), ("2611", -500)), [account("3106", rate="0.25")], r(_05=2000, _10=500, _49=500), [2000, 0, 0], id="taxable sales to the EU on 3106"
      ),
      pytest.param(
        (("3001", -7000), ("3106", -2000), ("2670", -1710)),
        [account("3001", treatment="oss"), account("3106", "Försäljning enl. OSS (Tyskland 19%)", treatment="oss")],
        r(),
        [0, 0, 0],
        id="OSS sales are in no ruta, 3001 included",
      ),
      pytest.param(
        (("3013", -8000), ("3011", -2000), ("3098", -1000), ("3023", -500)),
        [
          account("3013", "Varugrupp C"),
          account("3011", "Varugrupp A, 25 % moms", "0"),
          account("3098", "Försäljning 25 % moms"),
          account("3023", "Försäljning 25 % moms"),
        ],
        r(),
        [0, 0, 0],
        id="no rate without matching evidence, and an explicit 0 % wins",
      ),
      pytest.param(
        (("3011", -4000), ("3021", -3000), ("3031", -2000)),
        [
          account("3011", "Försäljning konsult 25 %"),
          account("3021", "Försäljning varugrupp 1, provision 25 %"),
          account("3031", "Försäljning 25 % moms och 6 % moms"),
        ],
        r(),
        [0, 0, 0],
        id="a bare percent is no momssats, and two rates are none",
      ),
      pytest.param(
        (("3011", -5000), ("3021", -4000), ("3031", -3000), ("3041", -2000)),
        [
          account("3011", "Försäljning byggtjänster 25 % moms, omvänd betalningsskyldighet"),
          account("3021", "Försäljning begagnat 25 % moms (VMB)"),
          account("3031", "Export utanför EU, tidigare 25 % moms"),
          account("3041", "Momsfri försäljning, tidigare 25 % moms"),
        ],
        r(),
        [0, 0, 0],
        id="a name that contradicts its rate vetoes it",
      ),
      pytest.param(
        (("3011", -5000), ("3021", -3000)),
        [account("3011", "Försäljning varor 25 % moms, rabatt 30 %"), account("3021", "Försäljning varor 25 % moms, 100 % ägt dotterbolag")],
        r(_05=8000),
        [8000, 0, 0],
        id="a percentage ending in zero is no 0 %",
      ),
      pytest.param((("3011", -5000),), [account("3011", "Försäljning 0 % moms")], r(), [0, 0, 0], id="a name stating 0 %"),
      pytest.param((("3913", -8000), ("2613", -2000)), [account("3913", RENT, "0.25")], r(_08=8000, _10=2000, _49=2000), [0, 0, 0], id="3913 with a rate"),
      pytest.param((("3913", -5000),), [account("3913", RENT, treatment="exempt")], r(_42=5000), [0, 0, 0], id="a momskod on 3913 wins"),
      pytest.param((("3913", -5000),), [account("3913", RENT, treatment="rental_voluntary")], r(_08=5000), [0, 0, 0], id="3913 as rental_voluntary once"),
    ],
  )
  async def test_ruta_05(self, empty: Books, lines: Lines, chart: list[Account], rutor: dict[str, Decimal], per_rate: list[int]) -> None:
    declaration = await declare(empty, lines, *chart)
    assert (filled(declaration), bases(declaration)) == (rutor, per_rate)

  @pytest.mark.parametrize(
    ("lines", "own"),
    [((("3011", -9725), ("2611", "-2431.25")), account("3011", INFERRED_25)), ((("3013", -8000), ("2631", -480)), account("3013", rate="0.06"))],
  )
  async def test_output_vat_with_its_sales_base_is_not_blocked(self, empty: Books, lines: Lines, own: Account) -> None:
    declaration = await declare(empty, lines, own)
    assert run_vat_declaration_checks(declaration["rutor"]) == []

  @pytest.mark.parametrize(
    ("number", "measured", "shape"),
    [("3013", True, False), ("3543", True, False), ("2617", True, False), ("3913", True, True), ("3001", True, True), ("2618", False, False)],
  )
  async def test_an_own_account_is_measured_but_never_makes_a_momsredovisning(
    self, empty: Books, monkeypatch: pytest.MonkeyPatch, number: str, measured: bool, shape: bool
  ) -> None:
    """The third list decides which verifikat are left out as a momsredovisning: 3013 D / 2650 K must not vanish."""
    read = declaration_totals_rpc.get_vat_declaration_totals
    asked: list[Any] = []

    async def spy(session: Any, *args: Any) -> Any:
      asked.extend(args)
      return await read(session, *args)

    monkeypatch.setattr(declaration_totals_rpc, "get_vat_declaration_totals", spy)
    await declare(empty, ((number, -8000),), account("3013", rate="0.06"), account("3543"), account("2617"))
    assert (number in asked[3], number in asked[4]) == (measured, shape)

  async def test_the_vilande_accounts_are_no_moms_accounts_of_the_declaration(self) -> None:
    assert not {"2618", "2628", "2638", "2648"} & {*VAT_INPUT_ACCOUNTS, *VAT_OUTPUT_ACCOUNTS}


@pytest.mark.asyncio
class TestAccountsWithoutARuta:
  """Named for the user to classify; no figure moves (#3387)."""

  async def test_a_revenue_account_nothing_places(self, empty: Books) -> None:
    declaration = await declare(empty, (("3001", -10000), ("3543", -1250), ("2611", "-2812.5")), account("3543", "Faktureringsavgift"))
    named = declaration["revenueAccountsWithoutRuta"]
    assert named == [{"account_number": "3543", "account_name": "Faktureringsavgift", "amount": 1250}]
    assert filled(declaration) == r(_05=10000, _10="2812.5", _49="2812.5")
    assert run_vat_declaration_checks(declaration["rutor"]) == []
    [finding] = run_vat_declaration_checks(declaration["rutor"], None, {"revenueAccountsWithoutRuta": named})
    assert (finding["code"], finding["status"]) == ("REVENUE_ACCOUNT_WITHOUT_RUTA", "WARNING")

  async def test_is_silent_for_classified_empty_and_non_turnover_accounts(self, empty: Books) -> None:
    lines = (*((number, -1000) for number in ("3001", "3544", "3545", "3546", "3011")), ("3547", 500), ("3547", -500), ("3740", "-0.4"), ("3960", -120))
    chart = [
      account("3001", "Försäljning"),
      account("3544", "Avgift", "0.25"),
      account("3545", "Ej försäljning", "0"),
      account("3546", "Avgift", treatment="exempt"),
      account("3011", INFERRED_25),
      account("3547", "Avgift"),
      account("3740", "Öres- och kronutjämning"),
      account("3960", "Valutakursvinster"),
    ]
    assert (await declare(empty, lines, *chart))["revenueAccountsWithoutRuta"] == []

  async def test_moms_accounts_of_a_chart_before_2026(self, empty: Books) -> None:
    chart = [
      account("2617", "Utg moms omvänd skattskyldighet, 25 %"),
      account("2644", "Ing moms omvänd skattskyldighet"),
      account("2641", "Debiterad ingående moms"),
    ]
    declaration = await declare(empty, (("2617", -2500), ("2644", 2000), ("2641", 500)), *chart)
    named = declaration["vatAccountsWithoutRuta"]
    assert named == [
      {"account_number": "2617", "account_name": "Utg moms omvänd skattskyldighet, 25 %", "amount": 2500},
      {"account_number": "2644", "account_name": "Ing moms omvänd skattskyldighet", "amount": 2000},
    ]
    assert filled(declaration) == r(_48=500, _49=-500)
    assert run_vat_declaration_checks(declaration["rutor"]) == []
    [finding] = run_vat_declaration_checks(declaration["rutor"], None, {"vatAccountsWithoutRuta": named})
    assert (finding["code"], finding["status"]) == ("VAT_ACCOUNT_WITHOUT_RUTA", "WARNING")

  async def test_rent_on_3913_is_read_by_its_number(self, empty: Books) -> None:
    lines = (("3001", -2000), ("2611", -500), ("3913", -40000), ("2613", -10000), ("3004", -3000), ("2641", 1500))
    declaration = await declare(empty, lines, account("3913", RENT), sources=("import", "manual"), period=("quarterly", 2026, 1))
    assert filled(declaration) == r(_05=2000, _08=40000, _10=10500, _42=3000, _48=1500, _49=9000)
    assert declaration["revenueAccountsWithoutRuta"] == []
    assert run_vat_declaration_checks(declaration["rutor"], None, {"revenueAccountsWithoutRuta": []}) == []

  async def test_rent_on_3911_is_named_not_guessed(self, empty: Books) -> None:
    declaration = await declare(empty, (("3911", -6000),), account("3911", "Hyresintäkter"))
    assert filled(declaration) == {}
    assert declaration["revenueAccountsWithoutRuta"] == [{"account_number": "3911", "account_name": "Hyresintäkter", "amount": 6000}]


# 50 000 kr of fiktiv moms with its basbelopp and no calculated input VAT: the ordinary input VAT hides it in ruta 48.
MASKED = (("4535", 200000), ("2614", -50000), ("2641", 60000), ("2640", 1000), ("2642", 2000), ("2646", 3000), ("2649", 4000))


def totals_of(lines: Lines) -> dict[str, dict[str, Decimal]]:
  totals: dict[str, dict[str, Decimal]] = {}
  for number, amount in lines:
    total = totals.setdefault(number, {"debit": Decimal(0), "credit": Decimal(0)})
    total["debit" if Decimal(amount) > 0 else "credit"] += abs(Decimal(amount))
  return totals


@pytest.mark.asyncio
class TestTheReverseChargeInputPair:
  async def test_carries_both_accounts_and_no_other(self, empty: Books) -> None:
    declaration = await declare(empty, (("2645", 12000), ("2645", -2000), ("2647", 500), ("2641", 60000)))
    assert declaration["rcInputAccountTotals"] == {"2645": {"debit": 12000, "credit": 2000}, "2647": {"debit": 500, "credit": 0}}

  async def test_carries_zeros_without_reverse_charge(self, empty: Books) -> None:
    declaration = await declare(empty, (("2641", 60000),))
    assert declaration["rcInputAccountTotals"] == {"2645": {"debit": 0, "credit": 0}, "2647": {"debit": 0, "credit": 0}}

  @pytest.mark.parametrize(("booked", "missing"), [(0, "50 000"), (20000, "30 000"), (50000, None)])
  async def test_finds_the_shortfall_ruta_48_hides_as_the_full_totals_do(self, empty: Books, booked: int, missing: str | None) -> None:
    lines = (*MASKED, *((("2645", booked),) if booked else ()))
    declaration = await declare(empty, lines)
    assert (declaration["rutor"]["ruta30"], declaration["rutor"]["ruta48"]) == (50000, 70000 + booked)
    assert run_vat_declaration_checks(declaration["rutor"]) == []
    findings = run_vat_declaration_checks(declaration["rutor"], rc_input_totals_from_declaration(declaration))
    assert findings == run_vat_declaration_checks(declaration["rutor"], totals_of(lines))
    assert codes(findings) == (["RC_INPUT_VAT_MISMATCH"] if missing else [])
    if missing:
      assert findings[0]["status"] == "WARNING"
      assert f"{missing} kr saknas" in " ".join(findings[0]["message"].split())

  async def test_leaves_a_company_without_reverse_charge_alone(self, empty: Books) -> None:
    declaration = await declare(empty, (("3001", -400000), ("2611", -100000), ("2641", 60000)))
    assert run_vat_declaration_checks(declaration["rutor"], rc_input_totals_from_declaration(declaration)) == []
    assert run_vat_declaration_checks(declaration["rutor"]) == []


async def years(books: Books, *bounds: tuple[str, str]) -> list[str]:
  """The company's räkenskapsår, instead of 2026."""
  await books.session.execute(text("DELETE FROM fiscal_periods WHERE company_id = :c"), {"c": books.company_id})
  return [await books.insert("fiscal_periods", name=start, period_start=start, period_end=end) for start, end in bounds]


async def resolve(books: Books, *asked: Any) -> dict[str, Any]:
  return dict(await resolve_period_dates(books.session, books.company_id, *asked))


async def refused(books: Books, *asked: Any) -> str:
  with pytest.raises(Exception, match="No räkenskapsår ends in") as refusal:
    await resolve(books, *asked)
  assert vars(refusal.value)["code"] == "VAT_REPORT_FISCAL_YEAR_NOT_FOUND"
  return str(refusal.value)


EXTENDED = ("2025-07-17", "2026-12-31")
CALENDAR = (("2025-01-01", "2025-12-31"), ("2026-01-01", "2026-12-31"))
BROKEN = (("2024-04-01", "2025-03-31"), ("2025-04-01", "2026-03-31"))


@pytest.mark.asyncio
class TestHelarsmomsFollowsTheRakenskapsar:
  async def test_refuses_a_year_no_rakenskapsar_ends_in(self, books: Books) -> None:
    await years(books, EXTENDED)
    message = await refused(books, "yearly", 2025, 1)
    assert "2025-07-17..2026-12-31 (year 2026)" in message
    assert "2025-01-01" not in message
    await years(books, *BROKEN)
    assert "2024-04-01..2025-03-31 (year 2025), 2025-04-01..2026-03-31 (year 2026)" in await refused(books, "yearly", 2027, 1)

  @pytest.mark.parametrize(
    ("recorded", "year", "found"), [((EXTENDED,), 2026, EXTENDED), (CALENDAR, 2025, CALENDAR[0]), (BROKEN, 2026, BROKEN[1])], ids=["long", "calendar", "broken"]
  )
  async def test_is_named_by_the_year_it_ends(self, books: Books, recorded: Any, year: int, found: tuple[str, str]) -> None:
    await years(books, *recorded)
    assert await resolve(books, "yearly", year, 1) == {"start": found[0], "end": found[1], "source": "fiscal_period"}

  @pytest.mark.parametrize("given", [None, "00000000-0000-4000-8000-000000000001", "missing"])
  async def test_is_the_calendar_year_for_a_company_with_none_recorded(self, books: Books, given: str | None) -> None:
    await years(books)
    assert await resolve(books, "yearly", 2026, 1, given) == CALENDAR_YEAR

  async def test_a_fiscal_period_of_another_company_falls_back_to_the_year(self, books: Books) -> None:
    await years(books, EXTENDED)
    assert (await resolve(books, "yearly", 2026, 1, str(uuid4())))["start"] == "2025-07-17"
    await refused(books, "yearly", 2025, 1, str(uuid4()))

  async def test_a_failed_read_is_no_calendar_year(self, books: Books, monkeypatch: pytest.MonkeyPatch) -> None:
    fail_reading(monkeypatch, books, "fiscal_periods")
    with pytest.raises(RuntimeError, match="canceling statement"):
      await resolve(books, "yearly", 2026, 1)

  @pytest.mark.parametrize(("period", "dates"), [(("quarterly", 2025, 3), ("2025-07-01", "2025-09-30")), (("monthly", 2025, 7), ("2025-07-01", "2025-07-31"))])
  async def test_months_and_quarters_are_calendar_ones(self, books: Books, period: Any, dates: tuple[str, str]) -> None:
    [extended] = await years(books, EXTENDED)
    assert await resolve(books, *period, extended) == {"start": dates[0], "end": dates[1], "source": "calendar"}

  async def test_the_declaration_spans_the_given_rakenskapsar(self, empty: Books) -> None:
    """An extended first year: a sale in its first autumn is declared with the year it ends."""
    [first] = await years(empty, ("2025-07-03", "2026-12-31"))
    await empty.verifikat("2025-07-03", ("3001", 0, 20000), fiscal_period_id=first)
    lines = (("3001", -1600), ("2610", -9768), ("2641", "7048.45"))
    declaration = await declare(empty, lines, period=("yearly", 2026, 1), fiscal_period_id=first)
    assert (declaration["period"]["start"], declaration["period"]["end"]) == ("2025-07-03", "2026-12-31")
    assert filled(declaration) == r(_05=21600, _10=9768, _48="7048.45", _49="2719.55")

  async def test_the_declaration_of_a_broken_year_without_a_given_one(self, empty: Books) -> None:
    await years(empty, ("2025-07-01", "2026-06-30"))
    declaration = await calculate_vat_declaration(empty.session, empty.company_id, "yearly", 2026, 1)
    assert (declaration["period"]["start"], declaration["period"]["end"]) == ("2025-07-01", "2026-06-30")

  async def test_2610_in_a_calendar_year_is_owed_not_refunded(self, empty: Books) -> None:
    await years(empty)
    declaration = await declare(empty, (("3001", -21600), ("2610", -9768), ("2641", "7048.45")), period=("yearly", 2026, 1))
    assert filled(declaration) == r(_05=21600, _10=9768, _48="7048.45", _49="2719.55")

  @pytest.mark.needs_stub("api.reports.vat_settlement.build_vat_settlement_proposal")
  async def test_no_momsredovisning_for_a_year_without_a_period(self, books: Books) -> None:
    await years(books, EXTENDED)
    with pytest.raises(Exception, match="No räkenskapsår ends in") as refusal:
      await build_vat_settlement_proposal(books.session, books.company_id, "yearly", 2025, 1)
    assert vars(refusal.value)["code"] == "VAT_REPORT_FISCAL_YEAR_NOT_FOUND"


async def decide(books: Books, kind: str, day: str, net: int, vat: int, moms_account: str = "2611", **columns: Any) -> str:
  """A kundförlust decision on a 25 % sale."""
  shares = [{"account": moms_account, "rate": 25, "vat": vat, "base": net}]
  stored = {"reason": "other", "evidence_document_id": uuid4(), "journal_entry_id": uuid4(), "invoice_id": uuid4()}
  return await books.insert(
    "invoice_write_offs", kind=kind, entry_date=day, amount=net + vat, net_amount=net, vat_amount=vat, vat_by_rate=shares, **stored, **columns
  )


@pytest.mark.asyncio
class TestKundforlust:
  async def test_a_konstaterad_loss_lowers_the_base_with_the_output_vat(self, empty: Books) -> None:
    await decide(empty, "confirmed", "2026-06-15", 500, 125)
    lines = (("1510", 2500), ("3001", -2000), ("2611", -500), ("6351", 500), ("2611", 125), ("1510", -625))
    declaration = await declare(empty, lines, period=("monthly", 2026, 6))
    assert filled(declaration) == r(_05=1500, _10=375, _49=375)
    assert bases(declaration) == [1500, 0, 0]

  async def test_a_loss_on_rent_lowers_ruta_08(self, empty: Books) -> None:
    await decide(empty, "confirmed", "2026-06-15", 1000, 250, "2613")
    declaration = await declare(empty, (("6351", 1000), ("2613", 250), ("1510", -1250)), period=("monthly", 2026, 6))
    assert filled(declaration) == r(_08=-1000, _10=-250, _49=-250)

  async def test_a_recovery_raises_ruta_05_and_is_no_account_without_a_ruta(self, empty: Books) -> None:
    await decide(empty, "recovered", "2026-07-15", 100, 25)
    lines = (("1930", 125), ("3950", -100), ("2611", -25))
    declaration = await declare(empty, lines, account("3950", RECOVERED), period=("monthly", 2026, 7))
    assert filled(declaration) == r(_05=100, _10=25, _49=25)
    assert declaration["revenueAccountsWithoutRuta"] == []

  async def test_3950_booked_by_hand_is_still_named(self, empty: Books) -> None:
    by_hand = [{"account_number": "3950", "account_name": RECOVERED, "amount": 300}]
    july = ("monthly", 2026, 7)
    declaration = await declare(empty, (("1930", 300), ("3950", -300)), account("3950", RECOVERED), period=july)
    assert declaration["revenueAccountsWithoutRuta"] == by_hand
    await decide(empty, "recovered", "2026-07-15", 100, 25)
    declaration = await declare(empty, (("1930", 125), ("3950", -100), ("2611", -25)), period=july)
    assert declaration["revenueAccountsWithoutRuta"] == by_hand

  async def test_an_annulment_puts_the_base_back_in_its_own_period(self, empty: Books) -> None:
    loss = await decide(empty, "confirmed", "2026-06-15", 500, 125)
    await decide(empty, "annulled", "2026-08-10", 500, 125, reverses_id=loss)
    declaration = await declare(empty, (("6351", -500), ("2611", -125), ("1510", 625)), period=("monthly", 2026, 8))
    assert filled(declaration) == r(_05=500, _10=125, _49=125)
