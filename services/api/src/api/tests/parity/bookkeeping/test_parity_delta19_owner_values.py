"""The owner-module values bookkeeping.delta.19 copied as stubs (RULINGS 1), pinned to the TS:
api.cash_accounts.card_ledger.is_card_ledger_account (lib/cash-accounts/card-ledger.ts), api.vat.moms_box_mapping's
booking_vat_role, reverse_charge_basis_accounts and import_basis_accounts over BASIS_ACCOUNTS (lib/vat/moms-box-mapping.ts)
and api.reports.vat_filing_gate.rc_basis_account_rate (lib/reports/vat-filing-gate.ts). Recorded by
docs/port/tools/parity/record_bookkeeping_delta19_owner_values.py."""

from decimal import Decimal
from typing import Any

from api.cash_accounts.card_ledger import is_card_ledger_account
from api.reports.vat_filing_gate import rc_basis_account_rate
from api.tests.parity.conftest import UNDEFINED
from api.vat.moms_box_mapping import booking_vat_role, import_basis_accounts, reverse_charge_basis_accounts


def _opt(value: Any) -> Any:
  """An optional TS parameter: undefined is the Python default (None)."""
  undefined = value is UNDEFINED or (type(value).__name__ == type(UNDEFINED).__name__ and repr(value) == "UNDEFINED")
  return None if undefined else value


def _rate(value: Decimal | None) -> float | None:
  """A recorded sats as the port compares it: the vat-entries replay computes in doubles."""
  return None if value is None else float(value)


def _decimal(value: float | None) -> Decimal | None:
  """The port's double sats at the parity boundary."""
  return None if value is None else Decimal(str(value))


def test_is_card_ledger_account(parity_fixture, assert_parity) -> None:
  assert_parity(lambda a: is_card_ledger_account(_opt(a)), parity_fixture("bookkeeping/owner_is_card_ledger_account.expected.json.gz"))


def test_booking_vat_role(parity_fixture, assert_parity) -> None:
  assert_parity(booking_vat_role, parity_fixture("bookkeeping/owner_booking_vat_role.expected.json.gz"))


def test_basis_accounts(parity_fixture, assert_parity) -> None:
  assert_parity(lambda r: reverse_charge_basis_accounts(_rate(_opt(r))), parity_fixture("bookkeeping/owner_reverse_charge_basis_accounts.expected.json.gz"))
  assert_parity(import_basis_accounts, parity_fixture("bookkeeping/owner_import_basis_accounts.expected.json.gz"))


def test_rc_basis_account_rate(parity_fixture, assert_parity) -> None:
  assert_parity(lambda a: _decimal(rc_basis_account_rate(a)), parity_fixture("bookkeeping/owner_rc_basis_account_rate.expected.json.gz"))
