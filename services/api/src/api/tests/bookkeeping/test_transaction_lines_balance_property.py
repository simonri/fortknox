"""Port of src/lib/bookkeeping/__tests__/transaction-lines-balance.property.test.ts (11 cases; an `it.each` is one).

Property: whatever kontering a categorize door builds for a bank row, the lines build_transaction_entry_lines returns
balance, or it refuses with a typed error before anyone previews or posts them. The engine's balance check stays the
floor; this is what keeps a request from reaching it with lines it must refuse.

The grid covers every builder a door uses (category, catalog template, learned single pair, learned line pattern) over
amounts in both directions, VAT treatments, the underlag's moms, foreign rows with a stored SEK value or a rate, and
VAT registration.

The refusals (TX_LINES_NOT_BALANCED, TX_MISSING_SEK_VALUE) are transaction-entries.ts at f55bc8614
(bookkeeping.delta.22) raising classes of errors.ts (bookkeeping.delta.20); a pattern with lines on both sides scales by
its net side with counterparty-templates.ts (bookkeeping.delta.19): strict xfails until those chunks land.
"""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Literal

import pytest
from api.bookkeeping import engine
from api.bookkeeping.booking_templates import BOOKING_TEMPLATES, build_mapping_result_from_template
from api.bookkeeping.category_mapping import build_mapping_result_from_category
from api.bookkeeping.counterparty_templates import CounterpartyTemplateMatch, build_mapping_result_from_counterparty_template
from api.bookkeeping.service import InvalidMappingResultError, TransactionLinesNotBalancedError, TransactionMissingSekValueError
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.bookkeeping.vat_amount_override import apply_vat_amount_override
from api.money import js_math_round
from api.tests.bookkeeping.counterparty_fakes import fake_counterparty_owner_stubs
from api.tests.fixtures.accounted_rows import make_categorization_template, make_transaction
from api.tests.port_manifest import behind_pin, pending_repin

TRANSACTION_ENTRIES = "src/lib/bookkeeping/transaction-entries.ts"
ERRORS = "src/lib/bookkeeping/errors.ts"
TEMPLATES_HEAD = behind_pin("files", "src/lib/bookkeeping/counterparty-templates.ts", "a two-sided pattern scales by its net side (bookkeeping.delta.19)")
REFUSAL_HEAD = pytest.mark.xfail(
  condition=bool({TRANSACTION_ENTRIES, ERRORS} & pending_repin("files")),
  reason=f"behind the pin until {TRANSACTION_ENTRIES} and {ERRORS} close: lines that do not balance are refused",
  strict=True,
)

type Verdict = Literal["balanced", "unbalanced_refused", "other_refusal"]
type Pattern = list[dict[str, Any]]


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_counterparty_owner_stubs(monkeypatch)


def round2(value: float) -> float:
  """Math.round(value * 100) / 100."""
  return js_math_round(value * 100) / 100


def verdict_of(transaction: dict[str, Any], mapping: Any) -> Verdict:
  """The property itself: the lines are ones the engine takes (well formed and balanced), or the builder refused. Lines
  the engine would refuse for their balance fail the test, which is the bug this file pins."""
  try:
    lines = build_transaction_entry_lines(transaction, mapping)
  except TransactionLinesNotBalancedError as err:
    assert err.totalDebit != err.totalCredit
    return "unbalanced_refused"
  except (TransactionMissingSekValueError, InvalidMappingResultError):
    return "other_refusal"
  valid, total_debit, total_credit = engine.validate_balance(lines)
  assert valid, (
    f"unbalanced lines were returned: debit {total_debit}, credit {total_credit}, amount {transaction['amount']} {transaction['currency']}, mapping {mapping}"
  )
  return "balanced"


MAGNITUDES = [0.01, 0.5, 1, 9.99, 99.99, 100, 299, 1250, 1559.84, 7992.16, 11111.84, 12345.67, 999999.99]


def rows_of(amount: float) -> list[dict[str, Any]]:
  """A row of this amount as each currency shape a bank feed stores."""
  return [
    make_transaction(amount=amount),
    # The bank's own settlement amount, at a rate no round number gives.
    make_transaction(amount=amount, currency="EUR", amount_sek=round2(amount * 11.3907), exchange_rate=11.3907),
    # A stored SEK value that disagrees with the stored rate: amount_sek wins.
    make_transaction(amount=amount, currency="USD", amount_sek=round2(amount * 10.61), exchange_rate=9.9),
    # A rate alone.
    make_transaction(amount=amount, currency="DKK", amount_sek=None, exchange_rate=1.4937),
    # No SEK value at all: refused, never booked as kronor.
    make_transaction(amount=amount, currency="CAD", amount_sek=None, exchange_rate=None),
  ]


ROWS = [row for magnitude in MAGNITUDES for amount in (magnitude, -magnitude) for row in rows_of(amount)]

CATEGORIES = [
  "income_services",
  "income_products",
  "income_other",
  "expense_equipment",
  "expense_software",
  "expense_travel",
  "expense_representation",
  "expense_bank_fees",
  "expense_currency_exchange",
  "expense_other",
  "expense_education",
  "private",
  "uncategorized",
]
TREATMENTS = [None, "standard_25", "reduced_12", "reduced_6", "reverse_charge", "reverse_charge_domestic", "export", "exempt"]
ENTITY_TYPES: list[Any] = ["enskild_firma", "aktiebolag", "ideell_forening"]
REGISTRATIONS = [True, False, None]

# The underlag's moms as shares of the row: none, small, the 25 % share, too much.
VAT_SHARES = [None, 0.01, 0.107, 0.2, 0.5]


def match_of(template: dict[str, Any]) -> CounterpartyTemplateMatch:
  return CounterpartyTemplateMatch(template=template, match_method="exact_alias", confidence=0.9)


class TestCategorizeLineBuildersBalancedLinesOrARefusal:
  def test_a_category_booking_balances_on_every_row_treatment_registration_and_underlag_moms(self) -> None:
    built = 0
    for row in ROWS:
      for category in CATEGORIES:
        for treatment in TREATMENTS:
          kind: Any = "eu_goods" if treatment == "reverse_charge" else None
          for registered in REGISTRATIONS:
            for share in VAT_SHARES:
              vat_amount = None if share is None else round2(abs(row["amount"]) * share)
              for is_business in (True, False):
                try:
                  mapping = build_mapping_result_from_category(category, row, is_business, "aktiebolag", treatment, vat_amount, registered, kind)
                except RuntimeError:
                  # The builder refused the underlag's moms (TX_CATEGORIZE_INVALID_VAT_AMOUNT).
                  continue
                # A single pair nets its moms against the bank line: it never needs the balance refusal.
                assert verdict_of(row, mapping) != "unbalanced_refused"
                built += 1
    assert built > 10_000

  def test_every_catalog_template_balances_on_every_row_with_and_without_the_underlag_moms(self) -> None:
    built = 0
    for row in ROWS:
      underlag_vat = round2(abs(row["amount"]) * 0.11)
      for template in BOOKING_TEMPLATES:
        for entity_type in ENTITY_TYPES:
          for registered in REGISTRATIONS:
            mapping = build_mapping_result_from_template(template, row, entity_type, registered)
            assert verdict_of(row, mapping) != "unbalanced_refused"
            built += 1
            try:
              with_vat = apply_vat_amount_override(mapping, row, template["vat_treatment"], underlag_vat)
            except RuntimeError:
              # No rate-based moms line to replace on this template and row.
              continue
            assert verdict_of(row, with_vat) != "unbalanced_refused"
    assert built > 10_000

  def test_a_learned_single_pair_balances_in_the_learned_direction_and_mirrored(self) -> None:
    pairs = [
      {"debit_account": "6200", "credit_account": "1930", "vat_account": "2641"},
      {"debit_account": "1930", "credit_account": "3001", "vat_account": "2611"},
      {"debit_account": "3001", "credit_account": "1930", "vat_account": "2611"},
      {"debit_account": "4010", "credit_account": "2440", "vat_account": None},
      {"debit_account": "1930", "credit_account": "1940", "vat_account": None},
      {"debit_account": "2013", "credit_account": "1930", "vat_account": None},
      {"debit_account": "5420", "credit_account": "1930", "vat_account": "2645"},
    ]
    for pair in pairs:
      for treatment in ("standard_25", "reduced_12", "reduced_6", "reverse_charge", "exempt", None):
        match = match_of(make_categorization_template(**pair, vat_treatment=treatment))
        for row in ROWS:
          for registered in REGISTRATIONS:
            mapping = build_mapping_result_from_counterparty_template(match, row, "aktiebolag", registered)
            assert verdict_of(row, mapping) != "unbalanced_refused"


# ── Learned line patterns ────────────────────────────────────────────────


def business(account: str, side: str, ratio: float, kind: str = "business") -> dict[str, Any]:
  return {"account": account, "type": kind, "side": side, "ratio": ratio}


def vat(account: str, side: str, rate: float) -> dict[str, Any]:
  return {"account": account, "type": "vat", "side": side, "vat_rate": rate}


def pattern_match(pattern: Pattern, settles: str = "credit") -> CounterpartyTemplateMatch:
  return match_of(
    make_categorization_template(
      line_pattern=pattern,
      debit_account="5010" if settles == "credit" else "1930",
      credit_account="1930" if settles == "credit" else "3001",
      vat_treatment=None,
      vat_account=None,
    )
  )


def pattern_verdict(pattern: Pattern, row: dict[str, Any], registered: bool | None = True) -> Verdict:
  return verdict_of(row, build_mapping_result_from_counterparty_template(pattern_match(pattern), row, "aktiebolag", registered))


def sek(amount: float) -> dict[str, Any]:
  return make_transaction(amount=amount)


# Patterns as the learners store them from real verifikat: cost and moms on one side.
LEARNED_PATTERNS: dict[str, Pattern] = {
  "two cost lines and moms": [business("5010", "debit", 0.7), business("5020", "debit", 0.3), vat("2641", "debit", 0.25)],
  "three even cost lines (over-allocating ratios)": [business(account, "debit", 0.3334) for account in ("5010", "5020", "5030")],
  "a sale with moms at two rates": [
    business("3001", "credit", 0.6),
    business("3002", "credit", 0.4),
    vat("2611", "credit", 0.25),
    vat("2621", "credit", 0.12),
  ],
  "a cost with a reverse-charge basis pair": [business("5420", "debit", 0.3334), business("4535", "debit", 0.3333), business("4598", "credit", 0.3333)],
  "a cost and a tax line": [business("4010", "debit", 0.9), business("2490", "debit", 0.1, "tax"), vat("2641", "debit", 0.12)],
}

# A sale net of what the counterparty kept, learned from money in.
PAYOUT: Pattern = [business("3001", "credit", 0.86), business("6570", "debit", 0.14)]


class TestLearnedLinePatternsBalancedLinesOrARefusal:
  @pytest.mark.parametrize(
    "name",
    [pytest.param(name, marks=TEMPLATES_HEAD) if name == "a cost with a reverse-charge basis pair" else name for name in LEARNED_PATTERNS],
  )
  def test_books_balanced_in_both_directions_on_every_row(self, name: str) -> None:
    for row in ROWS:
      for registered in REGISTRATIONS:
        assert pattern_verdict(LEARNED_PATTERNS[name], row, registered) != "unbalanced_refused"

  @REFUSAL_HEAD
  def test_a_two_sided_pattern_books_balanced_on_every_row_of_the_sign_it_was_learned_on(self) -> None:
    # Tjänstepension with its särskild löneskatt against 2514 (crm#1746): the lines net on debit, so the pattern books
    # money out.
    pension = [business("7412", "debit", 0.6731), business("7533", "debit", 0.1634), business("2514", "credit", 0.1635)]
    for row in ROWS:
      if row["amount"] < 0:
        assert pattern_verdict(pension, row) != "unbalanced_refused"
    # Money in has no direction to mirror by: refused, never unbalanced lines.
    assert pattern_verdict(pension, sek(5000)) == "unbalanced_refused"

  @REFUSAL_HEAD
  def test_refuses_a_two_sided_pattern_on_a_row_that_runs_against_the_side_its_lines_net_on(self) -> None:
    # The business lines sit on both sides, so the pattern has no direction to mirror by, and on money out its lines net
    # on the bank's own side.
    assert pattern_verdict(PAYOUT, sek(1000)) == "balanced"
    assert pattern_verdict(PAYOUT, sek(-1000)) == "unbalanced_refused"

  @REFUSAL_HEAD
  def test_refuses_a_pattern_whose_moms_line_sits_opposite_its_cost_lines(self) -> None:
    pattern = [business("5010", "debit", 1), vat("2611", "credit", 0.25)]
    assert pattern_verdict(pattern, sek(-1000)) == "unbalanced_refused"
    # The same pattern for a company with no moms lines has nothing opposite.
    assert pattern_verdict(pattern, sek(-1000), False) == "balanced"

  @REFUSAL_HEAD
  def test_refuses_a_pattern_whose_tax_line_outweighs_the_cost_lines_its_direction_is_read_from(self) -> None:
    pattern = [business("6991", "debit", 0.3), business("2420", "credit", 0.7, "tax")]
    assert pattern_verdict(pattern, sek(-1000)) == "unbalanced_refused"

  @REFUSAL_HEAD
  def test_refuses_a_pattern_of_tax_lines_alone_when_its_ratios_leave_a_remainder(self) -> None:
    # No business line says which side the remainder belongs on, so the "rounding" line lands opposite the lines it
    # should fill up.
    assert pattern_verdict([business("2420", "debit", 0.8367, "tax")], sek(-1000)) == "unbalanced_refused"
    assert pattern_verdict([business("2420", "debit", 1, "tax")], sek(-1000)) == "balanced"

  @REFUSAL_HEAD
  def test_names_both_totals_and_that_the_lines_came_from_a_line_pattern(self) -> None:
    row = sek(-720)
    mapping = build_mapping_result_from_counterparty_template(pattern_match(PAYOUT), row, "aktiebolag", True)
    with pytest.raises(TransactionLinesNotBalancedError) as raised:
      build_transaction_entry_lines(row, mapping)
    err = raised.value
    assert err.code == "TX_LINES_NOT_BALANCED"
    assert err.fromLinePattern is True
    assert err.transactionId == row["id"]
    # The lines net 720 on the credit side, beside a bank credit of 720.
    assert Decimal(str(err.totalCredit)) - Decimal(str(err.totalDebit)) == 1440

  @REFUSAL_HEAD
  def test_any_pattern_at_all_on_any_row_balanced_lines_or_a_refusal_never_unbalanced_lines(self) -> None:
    # A small deterministic generator (no dependency): the same patterns on every run, wide enough to reach every side,
    # type and rate combination.
    state = 20261113

    def draw() -> float:
      nonlocal state
      state = (state * 1664525 + 1013904223) % 4294967296
      return state / 4294967296

    def pick[T](items: Sequence[T]) -> T:
      return items[int(draw() * len(items))]

    accounts = ["4010", "5010", "5420", "6570", "7010", "7412", "7533", "3001", "3740", "2514", "4535", "4598", "6991"]
    tax_accounts = ["2420", "2490"]
    vat_accounts = ["2641", "2611", "2621", "2631"]
    seen: dict[Verdict, int] = {"balanced": 0, "unbalanced_refused": 0, "other_refusal": 0}

    for _ in range(6000):
      weights = [0.05 + draw() for _ in range(1 + int(draw() * 4))]
      total = sum(weights, 0.0)
      pattern: Pattern = []
      for weight in weights:
        is_tax = draw() < 0.15
        account = pick(tax_accounts if is_tax else accounts)
        side = "debit" if draw() < 0.7 else "credit"
        pattern.append(business(account, side, js_math_round((weight / total) * 10000) / 10000, "tax" if is_tax else "business"))
      for _ in range(int(draw() * 3)):
        account = pick(vat_accounts)
        side = "debit" if draw() < 0.7 else "credit"
        pattern.append(vat(account, side, pick([0.25, 0.12, 0.06])))
      row = pick(ROWS)
      settles = "credit" if draw() < 0.5 else "debit"
      mapping = build_mapping_result_from_counterparty_template(pattern_match(pattern, settles), row, "aktiebolag", pick(REGISTRATIONS))
      seen[verdict_of(row, mapping)] += 1
    # The generator reaches all three outcomes; none of them is unbalanced lines.
    assert seen["balanced"] > 1000
    assert seen["unbalanced_refused"] > 100
    assert seen["other_refusal"] > 100

  def test_returns_only_lines_the_engine_takes_as_they_are(self) -> None:
    for row in ROWS:
      if row["currency"] == "CAD":
        continue
      mapping = build_mapping_result_from_counterparty_template(pattern_match(LEARNED_PATTERNS["two cost lines and moms"]), row, "aktiebolag", True)
      lines = build_transaction_entry_lines(row, mapping)
      assert engine.validate_balance(lines)[0]
      # 0,01 kr shares no moms and no second cost line: a zero line is the engine's to refuse, not a balance question.
      if abs(row["amount"]) >= 1:
        engine.assert_lines_well_formed(lines)
