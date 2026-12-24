"""Port of src/lib/bank-feed/__tests__/handover.test.ts (5): which Enable Banking rows an Open Payments connection takes over
(api.transactions.bank_feed_handover)."""

from typing import Any

from api.transactions.bank_feed_handover import enable_banking_rows_taken_over

NAMED = "9f6c1a2b-9c0d-4e8f-8a1b-2c3d4e5f6a7b"
SAME = "8e6c1a2b-9c0d-4e8f-8a1b-2c3d4e5f6a7b"
IBAN_A = "SE8050000000052131234567"
IBAN_B = "SE4550000000058398257466"
READS_A = [{"iban": IBAN_A, "currency": "SEK"}]


def account(iban: str | None, *, enabled: bool = True, currency: str = "SEK") -> dict[str, Any]:
  return {"iban": iban, "enabled": enabled, "currency": currency}


def eb(row_id: str, *accounts: dict[str, Any], aggregator: str = "enable_banking") -> dict[str, Any]:
  return {"id": row_id, "aggregator": aggregator, "accounts_data": [{"uid": f"{row_id}-{i}", **a} for i, a in enumerate(accounts)]}


def taken(live: list[dict[str, Any]], *, reads: list[dict[str, Any]] = READS_A, replaced: str | None = None) -> list[str]:
  return enable_banking_rows_taken_over(reads=reads, replaced=replaced, live=live)


class TestEnableBankingRowsTakenOver:
  def test_takes_over_the_row_a_switch_named_whatever_it_reads(self) -> None:
    assert taken([eb(NAMED, account(IBAN_B))], replaced=NAMED) == [NAMED]
    assert taken([eb(NAMED, account(None))], replaced=NAMED) == [NAMED]

  def test_takes_over_a_row_whose_every_account_it_reads_is_now_read_the_iban_spaced_or_cased_and_the_currency_sek_when_unnamed(self) -> None:
    assert taken([eb(SAME, account("se80 5000 0000 0521 3123 4567", currency=""), account(IBAN_B, enabled=False))]) == [SAME]

  def test_keeps_a_row_still_reading_an_account_the_new_one_does_not_or_one_without_an_iban_or_in_another_currency(self) -> None:
    assert taken([eb(SAME, account(IBAN_A), account(IBAN_B))]) == []
    assert taken([eb(SAME, account(IBAN_A), account(None))]) == []
    assert taken([eb(SAME, account(IBAN_A, currency="EUR"))]) == []

  def test_keeps_a_row_that_reads_nothing_never_takes_an_open_payments_row_and_takes_nothing_when_the_new_one_reads_no_iban(self) -> None:
    assert taken([eb(SAME, account(IBAN_A, enabled=False))]) == []
    assert taken([eb(SAME, account(IBAN_A), aggregator="open_payments")], replaced=SAME) == []
    assert taken([eb(SAME, account(None))], reads=[{"iban": None, "currency": "SEK"}]) == []

  def test_names_the_switchs_row_only_when_it_is_still_live_and_each_row_once(self) -> None:
    assert taken([], replaced=NAMED) == []
    assert taken([eb(NAMED, account(IBAN_A))], replaced=NAMED) == [NAMED]
