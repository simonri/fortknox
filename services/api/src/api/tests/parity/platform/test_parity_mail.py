"""platform.api.03 outputs against Node (fixtures from docs/port/tools/parity/record_platform_mail.py): the Intl number
and date formatting the mail templates print with, url.domainToASCII and normalizeDomainName, Buffer's forgiving
base64 decoding (Standard Webhooks secrets and signatures), and the UTC date helpers."""

import math
from decimal import Decimal
from typing import Any

from api.common.dates import add_days_iso, days_between_iso
from api.common.format import format_currency, format_date, intl_decimal
from api.common.whatwg_url import domain_to_ascii
from api.mailer.domain_name import normalize_domain_name
from api.mailer.standard_webhook import node_base64_decode


def _format_currency(amount: Any, currency: str | None, options: dict[str, Any] | None = None) -> str:
  options = options or {}
  return format_currency(
    amount, currency, minimum_fraction_digits=options.get("minimumFractionDigits"), maximum_fraction_digits=options.get("maximumFractionDigits")
  )


def _intl_decimal(locale: str, lo: int, hi: int, x: Any) -> str:
  return intl_decimal(x, locale=locale, minimum_fraction_digits=lo, maximum_fraction_digits=hi)  # type: ignore[arg-type]


def test_format_currency_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/format_currency.expected.json.gz")
  assert len(fixture.cases) == 5_000
  assert_parity(_format_currency, fixture)


def test_intl_decimal_matches_node(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/intl_decimal.expected.json.gz")
  assert len(fixture.cases) == 5_009
  assert_parity(_intl_decimal, fixture)


def test_format_date_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/format_date.expected.json.gz")
  assert len(fixture.cases) == 3_012  # 3 000 seeded and 12 non-ASCII digit / line terminator cases
  assert_parity(format_date, fixture)


def test_domain_to_ascii_matches_node(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/domain_to_ascii.expected.json.gz")
  assert len(fixture.cases) == 3_000
  assert_parity(domain_to_ascii, fixture)


def test_normalize_domain_name_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/normalize_domain_name.expected.json.gz")
  assert len(fixture.cases) == 3_000
  assert_parity(normalize_domain_name, fixture)


def test_base64_decode_matches_node_buffer(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/base64_decode.expected.json.gz")
  assert len(fixture.cases) == 2_000
  assert_parity(lambda s: node_base64_decode(s).hex(), fixture)


def test_add_days_iso_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/add_days_iso.expected.json.gz")
  assert len(fixture.cases) == 2_000
  assert_parity(lambda iso, days: add_days_iso(iso, int(days)), fixture)


def test_days_between_iso_matches_ts(parity_fixture, assert_parity) -> None:
  fixture = parity_fixture("platform/days_between_iso.expected.json.gz")
  assert len(fixture.cases) == 2_000
  assert any(case.result.is_nan() for case in fixture.cases if isinstance(case.result, Decimal))

  def days_between(from_: str, to: str) -> int | Decimal:
    # The port's NaN is float('nan'); the harness reads a recorded NaN as Decimal('NaN') and rejects floats.
    days = days_between_iso(from_, to)
    return Decimal("NaN") if isinstance(days, float) and math.isnan(days) else int(days)

  assert_parity(days_between, fixture)
