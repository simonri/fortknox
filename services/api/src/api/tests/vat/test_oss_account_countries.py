"""Port of src/lib/vat/__tests__/oss-account-countries.test.ts: which EU country each OSS account is for, on real kontoplan rows."""

from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
import structlog
from api.accounts.ops import LedgerOperationContext
from api.tests.ledger.conftest import insert_account
from api.tests.vat.conftest import Filer, MakeFiler
from api.vat import service as vat_service
from api.vat.oss_account_countries import oss_account_countries_title, set_oss_account_countries
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

CHART = [
  ("3149", "Försäljning OSS Tyskland 19 %", "oss", None, None),
  ("3150", "Försäljning OSS Frankrike 20 %", "oss", "FR", 20),
  ("2671", "Utgående moms OSS Tyskland", None, None, None),
  ("3001", "Försäljning varor 25 %", "standard_25", None, None),
  ("2650", "Redovisningskonto för moms", None, None, None),
]


class Chart:
  def __init__(self, filer: Filer, other: UUID) -> None:
    self.session = filer.session
    self.company_id = filer.company_id
    self.other = other
    self.ctx = LedgerOperationContext(session=filer.session, company_id=filer.company_id, log=structlog.get_logger("test"), user_id=filer.user_id)

  async def countries(self, company_id: UUID | None = None) -> dict[str, tuple[str | None, Decimal | None]]:
    rows = await self.session.execute(
      text("SELECT account_number, oss_country, oss_vat_rate FROM chart_of_accounts WHERE company_id = :c"), {"c": company_id or self.company_id}
    )
    return {row.account_number: (row.oss_country, row.oss_vat_rate) for row in rows}

  async def set(self, *items: dict[str, Any], dry_run: bool = False) -> Any:
    return await set_oss_account_countries(self.ctx, items, dry_run=dry_run)


@pytest_asyncio.fixture
async def chart(filer: Filer, make_filer: MakeFiler) -> Chart:
  """The chart, and the same one in another company of the user's: a write never reaches it."""
  other = await make_filer()
  for company in (filer, other):
    for number, name, treatment, country, rate in CHART:
      await insert_account(company.session, company.company_id, company.user_id, number, account_name=name, default_vat_treatment=treatment)
      if country:
        await company.session.execute(
          text("UPDATE chart_of_accounts SET oss_country = :o, oss_vat_rate = :r WHERE company_id = :c AND account_number = :n"),
          {"o": country, "r": rate, "c": company.company_id, "n": number},
        )
  return Chart(filer, other.company_id)


UNSET = (None, None)
STANDING = {"3149": UNSET, "3150": ("FR", 20), "2671": UNSET, "3001": UNSET, "2650": UNSET}


class TestSetOssAccountCountries:
  async def test_sets_the_country_and_rate_and_leaves_what_already_stands(self, chart: Chart) -> None:
    outcome = await chart.set(
      {"account_number": "3149", "country": "DE", "vat_rate": 19},
      {"account_number": "3150", "country": "FR", "vat_rate": 20},
      {"account_number": "2671", "country": "DE"},
    )
    assert outcome.ok
    assert outcome.data == {
      "accounts": [
        {"account_number": "3149", "account_name": "Försäljning OSS Tyskland 19 %", "kind": "sales", "oss_country": "DE", "oss_vat_rate": 19},
        {"account_number": "3150", "account_name": "Försäljning OSS Frankrike 20 %", "kind": "sales", "oss_country": "FR", "oss_vat_rate": 20},
        {"account_number": "2671", "account_name": "Utgående moms OSS Tyskland", "kind": "vat", "oss_country": "DE", "oss_vat_rate": None},
      ],
      "updated": 2,
      "unchanged": 1,
    }
    assert await chart.countries() == {**STANDING, "3149": ("DE", 19), "2671": ("DE", None)}
    # Every read and write stays inside the company.
    assert await chart.countries(chart.other) == STANDING

  async def test_takes_eu_on_a_shared_vat_account_and_clears_an_account_with_none(self, chart: Chart) -> None:
    outcome = await chart.set({"account_number": "2671", "country": "EU"}, {"account_number": "3150", "country": None, "vat_rate": 20})
    assert (outcome.data["updated"], outcome.data["unchanged"]) == (2, 0)
    assert await chart.countries() == {**STANDING, "2671": ("EU", None), "3150": UNSET}

  async def test_stores_and_answers_the_rate_with_the_two_decimals_the_column_keeps(self, chart: Chart) -> None:
    outcome = await chart.set({"account_number": "3149", "country": "DE", "vat_rate": 19.000000001})
    assert outcome.data["updated"] == 1
    assert outcome.data["accounts"][0]["oss_vat_rate"] == 19
    assert (await chart.countries())["3149"] == ("DE", 19)

  async def test_a_dry_run_answers_what_would_change_and_writes_nothing(self, chart: Chart) -> None:
    items = [{"account_number": "3149", "country": "DE", "vat_rate": 19}, {"account_number": "3150", "country": "FR", "vat_rate": 20}]
    outcome = await vat_service.set_oss_account_countries(chart.ctx, items, dry_run=True)
    assert outcome.ok
    assert outcome.dry_run
    assert outcome.preview == {
      "changes": [
        {
          "account_number": "3149",
          "account_name": "Försäljning OSS Tyskland 19 %",
          "kind": "sales",
          "current": {"oss_country": None, "oss_vat_rate": None},
          "next": {"oss_country": "DE", "oss_vat_rate": 19},
        }
      ],
      "unchanged": 1,
    }
    assert await chart.countries() == STANDING

  @pytest.mark.parametrize(
    ("item", "sv"),
    [
      pytest.param({"account_number": "3001", "country": "DE", "vat_rate": 19}, "momskod OSS", id="an account that is no OSS account"),
      pytest.param({"account_number": "2650", "country": "DE"}, "26xx utom 2650", id="the momsredovisning account"),
      pytest.param({"account_number": "3149", "country": "SE", "vat_rate": 25}, "inte ett annat EU-land", id="Sweden"),
      pytest.param({"account_number": "3149", "country": "NO", "vat_rate": 25}, "inte ett annat EU-land", id="a country outside the EU"),
      pytest.param({"account_number": "3149", "country": "EU", "vat_rate": 19}, "inte ett annat EU-land", id="EU on a sales account"),
      pytest.param({"account_number": "3149", "country": "DE"}, "momssats i procent", id="a sales account without a rate"),
      pytest.param({"account_number": "3149", "country": "DE", "vat_rate": 19.123}, "momssats i procent", id="a rate finer than two decimals"),
      pytest.param({"account_number": "2671", "country": "DE", "vat_rate": 19}, "anger bara land", id="a rate on a VAT account"),
    ],
  )
  async def test_refuses_the_whole_call_for_one_account_that_cannot_take_what_it_is_given(self, chart: Chart, item: dict[str, Any], sv: str) -> None:
    # Beside an account that is fine, unless the refused one is that account.
    fine = [] if item["account_number"] == "3149" else [{"account_number": "3149", "country": "DE", "vat_rate": 19}]
    outcome = await chart.set(*fine, item)
    assert not outcome.ok
    assert outcome.code == "VALIDATION_ERROR"
    assert outcome.details["account_number"] == item["account_number"]
    assert sv in outcome.message_sv
    assert outcome.message_en
    assert await chart.countries() == STANDING

  async def test_answers_account_not_found_for_a_number_outside_the_chart(self, chart: Chart) -> None:
    outcome = await chart.set({"account_number": "3149", "country": "DE", "vat_rate": 19}, {"account_number": "3999", "country": "FR", "vat_rate": 20})
    assert (outcome.ok, outcome.code) == (False, "ACCOUNT_NOT_FOUND")
    assert outcome.details == {"account_number": "3999", "account_numbers": ["3999"]}
    assert await chart.countries() == STANDING

  async def test_refuses_a_number_listed_twice(self, chart: Chart) -> None:
    outcome = await chart.set({"account_number": "3149", "country": "DE", "vat_rate": 19}, {"account_number": "3149", "country": "FR", "vat_rate": 20})
    assert (outcome.ok, outcome.code, outcome.details["account_number"]) == (False, "VALIDATION_ERROR", "3149")
    assert await chart.countries() == STANDING


async def test_the_title_names_the_accounts_and_counts_the_ones_past_the_first_eight() -> None:
  assert oss_account_countries_title(["3149", "2671"]) == "OSS-land på konton: 3149, 2671"
  eleven = [str(3140 + i) for i in range(11)]
  assert oss_account_countries_title(eleven) == "OSS-land på konton: 3140, 3141, 3142, 3143, 3144, 3145, 3146, 3147 och 3 till"
