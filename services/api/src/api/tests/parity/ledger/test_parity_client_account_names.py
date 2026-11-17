"""ledger.api.07 against Node (fixtures from docs/port/tools/parity/record_ledger.py): the UI account name map
(src/lib/bookkeeping/client-account-names.ts) over every 4-digit number, so all 72 mapped names and the unmapped
fallback are compared, plus non-4-digit shapes ('', '15100', ...)."""

from api.accounts.client_account_names import ACCOUNT_NAMES, format_account_with_name, get_account_name


def test_get_account_name(parity_fixture, assert_parity) -> None:
  assert_parity(get_account_name, parity_fixture("ledger/get_account_name.expected.json.gz"))


def test_format_account_with_name(parity_fixture, assert_parity) -> None:
  assert_parity(format_account_with_name, parity_fixture("ledger/format_account_with_name.expected.json.gz"))


def test_mapped_names_cover_the_fixture() -> None:
  # The fixture names exactly 72 numbers (the recorder checks it); the Python map holds the same 72, nothing extra.
  assert len(ACCOUNT_NAMES) == 72
  assert all(len(n) == 4 and n.isdigit() for n in ACCOUNT_NAMES)
  assert format_account_with_name("5010") == "5010 Lokalhyra"
