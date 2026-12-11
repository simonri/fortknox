"""tenancy.api.02 against Node (fixtures from docs/port/tools/parity/record_tenancy.py): the byrå KPI report numbers
(src/lib/byra/kpi-aggregate.ts) and the brand color formats (src/lib/branding/brand-style.ts and resolve.ts)."""

import dataclasses
from datetime import datetime
from typing import Any

import pytest
from api.common.dates import today_iso_stockholm
from api.companies.brand_style import build_brand_vars_css, hex_to_hsl_triplet
from api.companies.branding import derive_chrome_color, hsl_to_hex
from api.invoices import service as invoices
from api.money import from_double, to_double
from api.teams.kpi import KpiRange, MonthBucket, merge_monthly_series, resolve_period_preset, result_margin, sum_buckets
from api.tests.parity.conftest import UNDEFINED
from api.tests.tenancy.conftest import fake_while_stubbed
from api.tests.tenancy.test_branding import contrast_ratio_copy


def _bucket(raw: dict[str, Any]) -> MonthBucket:
  return MonthBucket(year=raw["year"], month0=raw["month0"], income=raw["income"], expenses=raw["expenses"])


def _range(raw: dict[str, Any]) -> KpiRange:
  return KpiRange(raw["fromDate"], raw["toDate"])


def _margin(revenue: Any, result: Any) -> Any:
  # result_margin answers the JSON number as a float; its shortest digits are what JS printed.
  margin = result_margin(revenue, result)
  return None if margin is None else from_double(margin)


def _preset(raw: Any, today: datetime) -> dict[str, Any]:
  preset, range_ = resolve_period_preset(None if raw is UNDEFINED else raw, today)
  return {"preset": preset, "range": {"fromDate": range_.from_date, "toDate": range_.to_date}}


def _brand_css(brand: dict[str, Any]) -> str | None:
  chrome = brand.get("chromeColor")
  return build_brand_vars_css(brand["brandColor"], None if chrome is UNDEFINED else chrome)


def test_sum_buckets(parity_fixture, assert_parity) -> None:
  assert_parity(sum_buckets, parity_fixture("tenancy/kpi_sum_buckets.expected.json.gz"), args=lambda a: [[_bucket(b) for b in a[0]]])


def test_result_margin(parity_fixture, assert_parity) -> None:
  assert_parity(_margin, parity_fixture("tenancy/kpi_result_margin.expected.json.gz"))


def test_merge_monthly_series(parity_fixture, assert_parity) -> None:
  assert_parity(
    merge_monthly_series, parity_fixture("tenancy/kpi_merge_monthly_series.expected.json.gz"), args=lambda a: [[_bucket(b) for b in a[0]], _range(a[1])]
  )


def _four_digit_stockholm_year(today: datetime) -> bool:
  try:
    return 1000 <= int(today_iso_stockholm(today)[:4]) <= 9999
  except OverflowError:
    return False


def test_resolve_period_preset(parity_fixture, assert_parity) -> None:
  """Days whose Stockholm year is not four digits are left out (DECISIONS 2026-12-07 tenancy.delta.06): the TS slices
  Intl's unpadded year and answers NaN dates there, a "today" no clock gives."""
  fixture = parity_fixture("tenancy/kpi_resolve_period_preset.expected.json.gz")
  kept = [case for case in fixture.cases if _four_digit_stockholm_year(case.args[1])]
  assert len(fixture.cases) - len(kept) == 37
  assert_parity(_preset, dataclasses.replace(fixture, cases=kept))


@pytest.mark.parametrize(("name", "fn"), [("hex_to_hsl_triplet", hex_to_hsl_triplet), ("derive_chrome_color", derive_chrome_color)])
def test_hex_color_formats(name: str, fn: Any, parity_fixture, assert_parity) -> None:
  assert_parity(fn, parity_fixture(f"tenancy/{name}.expected.json.gz"))


def test_hsl_to_hex(parity_fixture, assert_parity) -> None:
  # The TS computes in doubles; the fixture's numbers come back as Decimal.
  assert_parity(hsl_to_hex, parity_fixture("tenancy/hsl_to_hex.expected.json.gz"), args=lambda a: [to_double(v) for v in a])


def test_build_brand_vars_css(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  # getContrastRatio is the invoices module's (a PortStub until it lands): the verbatim copy stands in until then.
  fake_while_stubbed(monkeypatch, invoices, "get_contrast_ratio", contrast_ratio_copy, "#ffffff", "#000000")
  assert_parity(_brand_css, parity_fixture("tenancy/build_brand_vars_css.expected.json.gz"))
