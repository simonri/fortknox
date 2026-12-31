"""Parity of the OSS underlag with Accounted (recorded by docs/port/tools/parity/record_webshops_oss_underlag.py): 1,500 seeded
quarters, each from its verifikat, orders, chart and ECB rates to the underlag."""

from decimal import Decimal
from typing import Any

from api.currency.ecb import EcbEuroRate, EcbRateLookup
from api.webshop_orders.oss_underlag import (
  OssAccountCountry,
  OssChartAccount,
  OssClassifyInput,
  OssQuarter,
  classify_oss_bookings,
  finalize_oss_underlag,
  oss_accounts_of,
  oss_rate_needs,
)


def _lookup(recorded: dict[str, Any]) -> EcbRateLookup:
  rate = recorded.get("rate")
  return EcbRateLookup(ok=recorded["ok"], rate=EcbEuroRate(**{**rate, "rate": Decimal(str(rate["rate"]))}) if rate else None)


def _chart(recorded: list[dict[str, Any]]) -> list[OssChartAccount]:
  return [OssChartAccount(**{**a, "vat_rate": None if a["vat_rate"] is None else Decimal(str(a["vat_rate"]))}) for a in recorded]


def oss_underlag(input_: dict[str, Any]) -> dict[str, Any]:
  quarter = OssQuarter(**input_["quarter"])
  classification = classify_oss_bookings(
    OssClassifyInput(
      quarter=quarter,
      revenue_accounts=set(input_["revenueAccounts"]),
      vat_accounts=set(input_["vatAccounts"]),
      entries=input_["entries"],
      orders=input_["orders"],
      parent_booking_dates=dict(input_["parentBookingDates"]),
      account_countries={account: OssAccountCountry(**named) for account, named in input_["accountCountries"]},
      linked_entry_dates=dict(input_["linkedEntryDates"]),
      quarter_orders=input_["quarterOrders"],
      released_entry_ids=set(input_["releasedEntryIds"]),
    )
  )
  accounts = oss_accounts_of(
    sales_accounts=_chart(input_["chart"]["salesAccounts"]),
    vat_accounts=_chart(input_["chart"]["vatAccounts"]),
    oss_vat_accounts=set(input_["vatAccounts"]),
    accounts_without_country=classification.accounts_without_country,
  )
  rates = {(key.split("|")[0], key.split("|")[1]): _lookup(lookup) for key, lookup in input_["rates"]}
  return {
    "needs": [{"currency": currency, "date": day} for currency, day in oss_rate_needs(classification, quarter)],
    "accountsWithoutCountry": classification.accounts_without_country,
    "underlag": finalize_oss_underlag(quarter, classification, rates, accounts),
  }


def test_oss_underlag_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("webshops/ossUnderlag.expected.json.gz")
  answers = [case.result["underlag"] for case in fixture.cases]
  # The recording reaches every warning, the nil return, corrections and a rate mismatch.
  assert len({w["code"] for a in answers for w in a["warnings"]}) == 8
  assert any(a["nil_return"] for a in answers)
  assert any(a["corrections"] for a in answers)
  assert_parity(oss_underlag, fixture)
