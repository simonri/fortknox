"""Parity of the owner values and helpers platform.delta.04 copied for the mails (RULINGS 1;
docs/port/tools/parity/record_platform_owner_values.py)."""

from api.auth.invite_ttl import INVITE_TTL_HOURS, INVITE_TTL_SECONDS
from api.invoices.payment_rows import INVOICE_AUTOGIRO_TEXT, invoice_autogiro_payer_number
from api.invoices.seller_registered_office import seller_registered_office


def test_owner_values_match_the_ts(parity_fixture) -> None:
  expected = parity_fixture("platform/mail_owner_values.expected.json.gz").cases[0].result
  assert {"INVITE_TTL_HOURS": INVITE_TTL_HOURS, "INVITE_TTL_SECONDS": INVITE_TTL_SECONDS, "INVOICE_AUTOGIRO_TEXT": INVOICE_AUTOGIRO_TEXT} == expected


def test_invoice_autogiro_payer_number_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(invoice_autogiro_payer_number, parity_fixture("platform/autogiro_payer_number.expected.json.gz"))


def test_seller_registered_office_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(seller_registered_office, parity_fixture("platform/seller_registered_office.expected.json.gz"))
