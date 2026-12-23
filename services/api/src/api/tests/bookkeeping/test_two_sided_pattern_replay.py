"""Port of src/lib/bookkeeping/__tests__/two-sided-pattern-replay.test.ts (3 cases).

A learned line pattern whose business lines sit on both sides replays to an entry that balances (crm#1746).

Ratios are stored normalized over every line whichever side it is on, so tjänstepension (7412) with its särskild
löneskatt (7533 against 2514) stores 0.6734 / 0.1633 / 0.1633. Replayed at those ratios the pension took two thirds of
the payment and debits never met credits, so the engine refused every booking from such a template. The replay now
scales by the net of the larger side over the other: counterparty-templates.ts at f55bc8614 (bookkeeping.delta.19),
which also adds verifikatTemplateShape. Those two cases are strict xfails until it lands.
"""

from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping import counterparty_templates
from api.bookkeeping.counterparty_templates import CounterpartyTemplateMatch, build_mapping_result_from_counterparty_template
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs
from api.tests.fixtures.accounted_rows import make_categorization_template, make_transaction
from api.tests.port_manifest import behind_pin

TEMPLATES_HEAD = behind_pin("files", "src/lib/bookkeeping/counterparty-templates.ts", "a two-sided pattern scales by its net side (bookkeeping.delta.19)")

# The pattern production stores for a pension voucher with särskild löneskatt (SIE learner).
PENSION: list[dict[str, Any]] = [
  {"account": "7412", "type": "business", "side": "debit", "ratio": 0.6734},
  {"account": "7533", "type": "business", "side": "debit", "ratio": 0.1633},
  {"account": "2514", "type": "business", "side": "credit", "ratio": 0.1633},
]


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_counterparty_owner_stubs(monkeypatch)


def replay(pattern: list[dict[str, Any]], amount: int) -> list[tuple[str, Decimal, Decimal]]:
  template = make_categorization_template(debit_account="7412", credit_account="1930", vat_treatment=None, vat_account=None, line_pattern=pattern)
  tx = make_transaction(amount=amount)
  match = CounterpartyTemplateMatch(template=template, match_method="exact_normalized", confidence=0.9)
  entry = build_transaction_entry_lines(tx, build_mapping_result_from_counterparty_template(match, tx, "aktiebolag"))
  return [(line["account_number"], Decimal(str(line["debit_amount"])), Decimal(str(line["credit_amount"]))) for line in entry]


def assert_balanced(lines: list[tuple[str, Decimal, Decimal]]) -> None:
  assert sum(debit for _, debit, _ in lines) == sum(credit for *_, credit in lines)


@TEMPLATES_HEAD
def test_books_the_whole_payment_as_pension_and_the_loneskatt_beside_it_balanced() -> None:
  lines = replay(PENSION, -11000)
  assert_balanced(lines)
  assert lines == [
    ("7412", 11000, 0),
    ("7533", Decimal("2667.51"), 0),
    ("2514", 0, Decimal("2667.51")),
    ("1930", 0, 11000),
  ]


@TEMPLATES_HEAD
def test_replays_the_pattern_a_pension_verifikat_teaches_the_same_way() -> None:
  verifikat_template_shape: Any = getattr(counterparty_templates, "verifikat_template_shape")  # noqa: B009
  shape = verifikat_template_shape(
    [
      {"account": "7412", "amount": 10000},
      {"account": "7533", "amount": 2426},
      {"account": "2514", "amount": -2426},
      {"account": "1930", "amount": -10000},
    ]
  )
  assert shape["line_pattern"] == PENSION
  lines = replay(shape["line_pattern"], -10000)
  assert_balanced(lines)
  assert next(line for line in lines if line[0] == "7412") == ("7412", 10000, 0)


def test_leaves_a_one_sided_pattern_exactly_as_before() -> None:
  pattern: list[dict[str, Any]] = [
    {"account": "2641", "type": "vat", "side": "debit", "vat_rate": 0.25},
    {"account": "6540", "type": "business", "side": "debit", "ratio": 0.6},
    {"account": "5420", "type": "business", "side": "debit", "ratio": 0.4},
  ]
  assert replay(pattern, -1250) == [("2641", 250, 0), ("6540", 600, 0), ("5420", 400, 0), ("1930", 0, 1250)]
