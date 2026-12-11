"""Parity of the owner values and helpers platform.delta.04 copied for the mails (RULINGS 1) and the platform.api.10
helpers it ported early (docs/port/tools/parity/record_platform_owner_values.py)."""

from typing import Any

from api.auth.invite_ttl import INVITE_TTL_HOURS, INVITE_TTL_SECONDS
from api.bookkeeping.kontantmetod_cutoff import KONTANTMETOD_CARRY_SUPPLIER_STATUSES
from api.common.database_refusal import database_refusal
from api.common.match_si_tx_already_booked import bank_row_already_booked_messages
from api.invoices.payment_rows import INVOICE_AUTOGIRO_TEXT, invoice_autogiro_payer_number
from api.invoices.seller_registered_office import seller_registered_office
from api.reports.service import VAT_ACCOUNTS, VAT_INPUT_ACCOUNTS, VAT_OUTPUT_ACCOUNTS, VAT_SETTLEMENT_NET_ACCOUNTS


def test_owner_values_match_the_ts(parity_fixture) -> None:
  expected = parity_fixture("platform/mail_owner_values.expected.json.gz").cases[0].result
  assert {"INVITE_TTL_HOURS": INVITE_TTL_HOURS, "INVITE_TTL_SECONDS": INVITE_TTL_SECONDS, "INVOICE_AUTOGIRO_TEXT": INVOICE_AUTOGIRO_TEXT} == expected


def test_kontantmetod_vat_owner_values_match_the_ts(parity_fixture) -> None:
  """The values platform.tests.08 copied for the kontantmetod new-year payment suite (RULINGS 1)."""
  expected = parity_fixture("platform/kontantmetod_vat_owner_values.expected.json.gz").cases[0].result
  assert {
    "VAT_ACCOUNTS": VAT_ACCOUNTS,
    "VAT_OUTPUT_ACCOUNTS": VAT_OUTPUT_ACCOUNTS,
    "VAT_INPUT_ACCOUNTS": VAT_INPUT_ACCOUNTS,
    "VAT_SETTLEMENT_NET_ACCOUNTS": VAT_SETTLEMENT_NET_ACCOUNTS,
    "KONTANTMETOD_CARRY_SUPPLIER_STATUSES": list(KONTANTMETOD_CARRY_SUPPLIER_STATUSES),
  } == expected


def test_invoice_autogiro_payer_number_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(invoice_autogiro_payer_number, parity_fixture("platform/autogiro_payer_number.expected.json.gz"))


def test_seller_registered_office_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(seller_registered_office, parity_fixture("platform/seller_registered_office.expected.json.gz"))


def test_bank_row_already_booked_messages_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(bank_row_already_booked_messages, parity_fixture("platform/bank_row_already_booked.expected.json.gz"))


def test_database_refusal_matches_ts(parity_fixture, assert_parity) -> None:
  def refusal(message: str) -> dict[str, Any] | None:
    found = database_refusal(message)
    if found is None:
      return None
    # The TS answers its table row, pattern included (a RegExp, recorded as {}).
    return {"code": found.code, "lockDate": True, "pattern": {}} if found.lock_date else {"code": found.code, "pattern": {}}

  assert_parity(refusal, parity_fixture("platform/database_refusal.expected.json.gz"))
