"""Parity of api.vat.seller_country with Accounted's src/lib/vat/seller-country.ts (recorded by
docs/port/tools/parity/record_vat_seller_country.py): the seller's country off seeded VAT numbers, IBANs, org numbers and
addresses."""

from collections.abc import Callable
from typing import Any

import pytest
from api.vat.seller_country import country_from_address, looks_foreign, seller_country, swedish_vat_number_abroad


@pytest.mark.parametrize(
  ("read", "fixture"),
  [
    (seller_country, "seller_country"),
    (swedish_vat_number_abroad, "swedish_vat_number_abroad"),
    (country_from_address, "country_from_address"),
    (lambda seller: looks_foreign(seller["currency"], seller["address"]), "looks_foreign"),
  ],
  ids=["seller_country", "swedish_vat_number_abroad", "country_from_address", "looks_foreign"],
)
def test_matches_ts(read: Callable[[Any], Any], fixture: str, parity_fixture: Any, assert_parity: Any) -> None:
  assert_parity(read, parity_fixture(f"vat/{fixture}.expected.json.gz"))
