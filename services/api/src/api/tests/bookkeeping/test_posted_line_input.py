"""src/lib/core/bookkeeping/__tests__/posted-line-input.test.ts, line for line. normalizeLineDimensions is the
dimensions module's (a PortStub until it lands): its TS body runs as the engine fake while the stub raises."""

import pytest
from api.bookkeeping.posted_line_input import posted_line_as_input
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.accounted_rows import make_journal_entry_line


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


class TestPostedLineAsInput:
  def test_copies_the_whole_dimensions_bag_custom_dimensions_included(self) -> None:
    line = make_journal_entry_line(
      account_number="6540",
      debit_amount=1000,
      dimensions={"1": "KS01", "2": "AVD3", "6": "P001", "7": "ANST9", "20": "KUND42"},
      # The generated mirrors of keys 1 and 6, as a posted row carries them.
      cost_center="KS01",
      project="P001",
    )
    assert posted_line_as_input(line)["dimensions"] == {"1": "KS01", "2": "AVD3", "6": "P001", "7": "ANST9", "20": "KUND42"}

  def test_folds_a_legacy_row_that_only_carries_the_cost_center_project_columns_into_the_bag(self) -> None:
    line = make_journal_entry_line(cost_center="KS01", project="P001")
    assert posted_line_as_input(line)["dimensions"] == {"1": "KS01", "6": "P001"}

  def test_leaves_an_untagged_line_untagged(self) -> None:
    assert "dimensions" not in posted_line_as_input(make_journal_entry_line(dimensions={}))

  def test_copies_amounts_currency_facts_text_and_tax_code_coercing_numeric_strings(self) -> None:
    line = make_journal_entry_line(
      account_number="1930",
      debit_amount="0",
      credit_amount="1150.5",
      currency="EUR",
      amount_in_currency="100",
      exchange_rate="11.505",
      line_description="Betalning",
      tax_code="X",
    )
    assert posted_line_as_input(line) == {
      "account_number": "1930",
      "debit_amount": 0,
      "credit_amount": 1150.5,
      "currency": "EUR",
      "amount_in_currency": 100,
      "exchange_rate": 11.505,
      "line_description": "Betalning",
      "tax_code": "X",
    }
