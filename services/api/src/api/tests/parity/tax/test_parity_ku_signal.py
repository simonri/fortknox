"""The kontrolluppgift signal against Accounted, recorded by docs/port/tools/parity/record_tax_ku_signal.py."""

from typing import Any

from api.tax.service import ku_signal_triggers


def test_the_triggers(parity_fixture: Any, assert_parity: Any) -> None:
  fixture = parity_fixture("tax/ku_signal.expected.json.gz")
  assert {trigger["kind"] for case in fixture.cases for trigger in case.result} == {"owner_loan_interest", "dividend"}
  assert_parity(ku_signal_triggers, fixture)
