"""banking.api.04 against Accounted (fixtures from docs/port/tools/parity/record_banking_api04.py): history-window.ts'
day arithmetic over V8's date parsing, api-client.ts' convertTransaction (the ledger's amount, dates, description and
dedup id) and pickAccountIdentifier, and transaction-label.ts' deriveTransactionLabel (ported early from
banking.api.05). convertTransaction's normalizeBankTransactionCode is mcp's, faked with its TS body while it is a
stub."""

import pytest
from api.open_banking.api_client import convert_transaction, pick_account_identifier
from api.open_banking.history_window import date_from_days_before, history_window_days
from api.open_banking.transaction_label import derive_transaction_label
from api.tests.banking.eb_fakes import fake_connect_codes


def test_history_window_days_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(history_window_days, parity_fixture("banking/history_window_days.expected.json.gz"))


def test_date_from_days_before_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(date_from_days_before, parity_fixture("banking/date_from_days_before.expected.json.gz"))


def test_convert_transaction_matches_ts(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  fake_connect_codes(monkeypatch)
  assert_parity(convert_transaction, parity_fixture("banking/convert_transaction.expected.json.gz"))


def test_pick_account_identifier_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(pick_account_identifier, parity_fixture("banking/pick_account_identifier.expected.json.gz"))


def test_derive_transaction_label_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(derive_transaction_label, parity_fixture("banking/derive_transaction_label.expected.json.gz"))
