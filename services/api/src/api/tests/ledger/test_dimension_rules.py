"""src/lib/bookkeeping/__tests__/dimension-rules.test.ts (a bookkeeping.api.02 row; its subject is ledger's, so ported
early by ledger.api.08): the account dimension rule layer (PR10) and the per-source-type policy.

apply_dimension_rules: 'default' fills only absent bag keys, 'fixed' always overwrites (alias-sourced values too, with
the deprecated aliases cleared on changed lines), and the zero-effect paths keep list/line identity.
assert_mandatory_dimensions: one violation per (account, dimension) however many lines miss it; alias-sourced values
satisfy; no 'required' rule, no-op. fetch_active_dimension_rules (no TS case) is covered against the database below.
"""

from typing import Any, get_args
from uuid import UUID

import pytest
from api.common.api_schemas.enums import JournalEntrySourceTypeSchema
from api.common.api_schemas.journal import API_VOUCHER_SOURCE_TYPES, DASHBOARD_VOUCHER_SOURCE_TYPES, CreateApiJournalEntrySchema
from api.common.zod import safe_parse
from api.dimensions.errors import MANDATORY_DIMENSION_MISSING, MandatoryDimensionMissingError
from api.dimensions.rules import (
  DIMENSION_RULE_EXEMPT_SOURCE_TYPES,
  DIMENSION_RULE_POLICY,
  DIMENSION_VALIDATION_EXEMPT_SOURCE_TYPES,
  apply_dimension_rules,
  assert_mandatory_dimensions,
  fetch_active_dimension_rules,
  is_dimension_rule_exempt_source,
  is_dimension_validation_exempt_source,
)
from api.tests.ledger.conftest import insert_dimension, insert_dimension_value
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def make_rule(**overrides: Any) -> dict[str, Any]:
  return {"account_number": "4010", "rule_type": "default", "sie_dim_no": "6", "dimension_name": "Projekt", "value_code": "P001", **overrides}


class TestApplyDimensionRules:
  def test_default_fills_only_absent_keys_caller_set_keys_win(self) -> None:
    lines = [{"account_number": "4010", "dimensions": {"6": "CALLER"}}]
    rules = [
      make_rule(rule_type="default", sie_dim_no="6", value_code="PDEF"),
      make_rule(rule_type="default", sie_dim_no="1", dimension_name="Kostnadsställe", value_code="KS01"),
    ]
    out = apply_dimension_rules(lines, rules)
    # Absent key '1' filled; present key '6' untouched.
    assert out[0]["dimensions"] == {"6": "CALLER", "1": "KS01"}
    # The input line was not mutated.
    assert lines[0]["dimensions"] == {"6": "CALLER"}

  def test_default_does_not_override_an_alias_sourced_value(self) -> None:
    lines = [{"account_number": "4010", "cost_center": "KS-ALIAS"}]
    rules = [make_rule(rule_type="default", sie_dim_no="1", dimension_name="Kostnadsställe", value_code="KS99")]
    # normalize folds cost_center into key '1', so the default has nothing to fill: the SAME list comes back.
    assert apply_dimension_rules(lines, rules) is lines
    assert lines[0]["cost_center"] == "KS-ALIAS"

  def test_fixed_overwrites_an_alias_sourced_value_and_clears_the_aliases(self) -> None:
    lines = [{"account_number": "4010", "cost_center": "OLD"}]
    rules = [make_rule(rule_type="fixed", sie_dim_no="1", dimension_name="Kostnadsställe", value_code="KS99")]
    out = apply_dimension_rules(lines, rules)
    assert out[0]["dimensions"] == {"1": "KS99"}
    # Aliases nulled so downstream normalization cannot resurrect 'OLD'.
    assert out[0]["cost_center"] is None
    assert out[0]["project"] is None

  def test_fixed_overwrites_a_caller_supplied_bag_value(self) -> None:
    lines = [{"account_number": "4010", "dimensions": {"6": "CALLER"}}]
    out = apply_dimension_rules(lines, [make_rule(rule_type="fixed", sie_dim_no="6", value_code="PLOCK")])
    assert out[0]["dimensions"] == {"6": "PLOCK"}

  def test_a_fixed_rule_already_satisfied_is_a_no_op_same_list_identity(self) -> None:
    lines = [{"account_number": "4010", "dimensions": {"6": "P001"}}]
    assert apply_dimension_rules(lines, [make_rule(rule_type="fixed", sie_dim_no="6", value_code="P001")]) is lines

  def test_untouched_lines_keep_identity_while_changed_lines_are_copied(self) -> None:
    lines: list[dict[str, Any]] = [{"account_number": "4010"}, {"account_number": "1930", "dimensions": {"1": "KS01"}}]
    out = apply_dimension_rules(lines, [make_rule(rule_type="fixed", sie_dim_no="6", value_code="P001")])
    assert out is not lines
    assert out[0] is not lines[0]
    assert out[0]["dimensions"] == {"6": "P001"}
    # The 1930 line has no rule: the exact same object rides through.
    assert out[1] is lines[1]

  def test_returns_the_same_list_for_zero_rules_and_for_required_only_rules(self) -> None:
    lines = [{"account_number": "4010"}]
    assert apply_dimension_rules(lines, []) is lines
    # 'required' rules carry no value: they never apply at draft time.
    assert apply_dimension_rules(lines, [make_rule(rule_type="required", value_code=None)]) is lines

  def test_rules_for_other_accounts_do_not_leak_onto_unrelated_lines(self) -> None:
    lines: list[dict[str, Any]] = [{"account_number": "4010"}]
    rules = [make_rule(account_number="5010", rule_type="fixed", value_code="P001"), make_rule(account_number="5010", rule_type="default", value_code="P002")]
    assert apply_dimension_rules(lines, rules) is lines
    assert "dimensions" not in lines[0]


REQUIRED_PROJEKT = make_rule(rule_type="required", value_code=None)


def _violations(lines: list[dict[str, Any]], rules: list[dict[str, Any]]) -> MandatoryDimensionMissingError:
  with pytest.raises(MandatoryDimensionMissingError) as caught:
    assert_mandatory_dimensions(lines, rules)
  return caught.value


class TestAssertMandatoryDimensions:
  def test_throws_with_one_deduped_violation_across_multiple_missing_lines(self) -> None:
    error = _violations([{"account_number": "4010", "dimensions": {}}, {"account_number": "4010"}, {"account_number": "1930"}], [REQUIRED_PROJEKT])
    assert error.code == MANDATORY_DIMENSION_MISSING
    # Two 4010 lines miss the same rule: ONE violation, not two.
    assert error.violations == [{"account_number": "4010", "sie_dim_no": "6", "dimension_name": "Projekt"}]

  def test_reports_one_violation_per_account_dimension_pair(self) -> None:
    rules = [REQUIRED_PROJEKT, make_rule(account_number="5010", rule_type="required", sie_dim_no="1", dimension_name="Kostnadsställe", value_code=None)]
    error = _violations([{"account_number": "4010"}, {"account_number": "5010"}], rules)
    assert error.violations == [
      {"account_number": "4010", "sie_dim_no": "6", "dimension_name": "Projekt"},
      {"account_number": "5010", "sie_dim_no": "1", "dimension_name": "Kostnadsställe"},
    ]

  def test_uses_the_swedish_message_format_naming_account_and_dimension(self) -> None:
    with pytest.raises(MandatoryDimensionMissingError, match="^Konto 4010 kräver Projekt: välj ett värde innan bokföring.$"):
      assert_mandatory_dimensions([{"account_number": "4010"}], [REQUIRED_PROJEKT])

  def test_is_satisfied_via_the_deprecated_cost_center_alias_through_normalize(self) -> None:
    required = make_rule(rule_type="required", sie_dim_no="1", dimension_name="Kostnadsställe", value_code=None)
    assert_mandatory_dimensions([{"account_number": "4010", "cost_center": "KS01"}], [required])

  def test_is_satisfied_by_a_bag_value_on_the_required_key(self) -> None:
    assert_mandatory_dimensions([{"account_number": "4010", "dimensions": {"6": "P001"}}], [REQUIRED_PROJEKT])

  def test_never_throws_when_no_required_rule_exists(self) -> None:
    lines = [{"account_number": "4010"}]
    assert_mandatory_dimensions(lines, [make_rule(rule_type="default"), make_rule(rule_type="fixed", sie_dim_no="1", value_code="KS01")])
    assert_mandatory_dimensions(lines, [])

  def test_required_rules_on_other_accounts_do_not_fire(self) -> None:
    assert_mandatory_dimensions([{"account_number": "4010"}], [make_rule(account_number="5010", rule_type="required", value_code=None)])


ENFORCED = [
  "manual",
  "bank_transaction",
  "inbox_item",
  "invoice_created",
  "invoice_paid",
  "invoice_cash_payment",
  "supplier_invoice_registered",
  "supplier_invoice_paid",
  "supplier_invoice_cash_payment",
  "supplier_invoice_privately_paid",
  "salary_payment",
  "webshop_order",
  "pos_daily_sales",
  "expense_claim",
  "reminder_fee",
]
EXEMPT = [
  "opening_balance",
  "import",
  "year_end",
  "result_appropriation",
  "currency_revaluation",
  "storno",
  "correction",
  "credit_note",
  "supplier_credit_note",
  "system",
  "tax_account",
  "accrual",
  "vat_settlement",
  "rot_rut_payout",
  "rot_rut_reclaim",
  "customer_loss",
  "counterparty_setoff",
  "rot_rut_reclassification",
  "expense_payout",
  "stripe_payout",
  "collection_settlement",
]
SOURCE_TYPES: list[str] = list(get_args(JournalEntrySourceTypeSchema.__value__))


class TestDimensionRulePolicyPerSourceType:
  """A closed classification: every journal source_type sits in exactly one bucket."""

  def test_classifies_every_source_type_of_the_enum_into_exactly_one_bucket(self) -> None:
    assert sorted(ENFORCED + EXEMPT) == sorted(SOURCE_TYPES)
    assert [t for t in ENFORCED if t in EXEMPT] == []
    assert sorted(DIMENSION_RULE_POLICY) == sorted(SOURCE_TYPES)

  def test_exempts_exactly_the_exempt_bucket_from_rules(self) -> None:
    for source_type in ENFORCED:
      assert is_dimension_rule_exempt_source(source_type) is False, source_type
    for source_type in EXEMPT:
      assert is_dimension_rule_exempt_source(source_type) is True, source_type
    assert sorted(DIMENSION_RULE_EXEMPT_SOURCE_TYPES) == sorted(EXEMPT)
    # Unknown or missing source types are never exempt: the engine enforces.
    assert is_dimension_rule_exempt_source(None) is False
    assert is_dimension_rule_exempt_source("not_a_source_type") is False

  def test_exempts_accrual_dissolutions_from_rules_not_only_from_registry_validation(self) -> None:
    assert is_dimension_rule_exempt_source("accrual") is True
    assert is_dimension_validation_exempt_source("accrual") is True

  def test_lets_a_caller_claim_no_exemption_through_a_generic_voucher_door_beyond_the_documented_label(self) -> None:
    # The caller-authorable labels of the generic create doors (v1 POST and batch-create, the dashboard route). A
    # caller never picks a validation-exempt label. The API door has no rule-exempt label at all ('import' needs the
    # SIE import's batch identity, which the database demands); the dashboard's one is 'vat_settlement' for the
    # reviewed momsredovisning.
    for door_types in (API_VOUCHER_SOURCE_TYPES, DASHBOARD_VOUCHER_SOURCE_TYPES):
      for source_type in door_types:
        assert source_type in SOURCE_TYPES, source_type
        assert is_dimension_validation_exempt_source(source_type) is False, source_type
    assert [t for t in API_VOUCHER_SOURCE_TYPES if is_dimension_rule_exempt_source(t)] == []
    assert [t for t in DASHBOARD_VOUCHER_SOURCE_TYPES if is_dimension_rule_exempt_source(t)] == ["vat_settlement"]

  def test_opens_the_v1_voucher_doors_to_exactly_the_enforced_source_types(self) -> None:
    def body(source_type: str) -> dict[str, Any]:
      return {
        "fiscal_period_id": "550e8400-e29b-41d4-a716-446655440000",
        "entry_date": "2026-05-12",
        "description": "Verifikat",
        "source_type": source_type,
        "lines": [
          {"account_number": "6570", "debit_amount": 50, "credit_amount": 0},
          {"account_number": "1930", "debit_amount": 0, "credit_amount": 50},
        ],
      }

    accepted = [t for t in SOURCE_TYPES if safe_parse(CreateApiJournalEntrySchema, body(t)).success]
    assert sorted(accepted) == sorted(ENFORCED)
    assert sorted(API_VOUCHER_SOURCE_TYPES) == sorted(ENFORCED)

  def test_keeps_the_registry_validation_exemption_a_narrow_subset_of_the_rule_exemption(self) -> None:
    assert list(DIMENSION_VALIDATION_EXEMPT_SOURCE_TYPES) == ["accrual"]
    for source_type in DIMENSION_VALIDATION_EXEMPT_SOURCE_TYPES:
      assert source_type in DIMENSION_RULE_EXEMPT_SOURCE_TYPES, source_type


@pytest.mark.asyncio
class TestFetchActiveDimensionRules:
  async def test_reads_the_active_rules_with_their_dimension_and_value(self, session: AsyncSession, company: UUID) -> None:
    proj = await insert_dimension(session, company, 6, "Projekt", resets_annually=False)
    value = await insert_dimension_value(session, company, proj, "P001")
    rows = [("4010", "required", None, True), ("5010", "default", value, True), ("6010", "fixed", value, False)]
    for account, rule_type, value_id, active in rows:
      await session.execute(
        text("""
          INSERT INTO account_dimension_rules (company_id, account_number, dimension_id, rule_type, value_id, is_active)
          VALUES (:c, :a, :d, :t, :v, :active)
        """),
        {"c": company, "a": account, "d": proj, "t": rule_type, "v": value_id, "active": active},
      )
    rules = await fetch_active_dimension_rules(session, company)
    assert rules is not None
    assert sorted(rules, key=lambda r: r["account_number"]) == [
      {"account_number": "4010", "rule_type": "required", "sie_dim_no": "6", "dimension_name": "Projekt", "value_code": None},
      {"account_number": "5010", "rule_type": "default", "sie_dim_no": "6", "dimension_name": "Projekt", "value_code": "P001"},
    ]

  async def test_fails_open_with_none_when_the_read_errors(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("ALTER TABLE account_dimension_rules RENAME COLUMN rule_type TO rule_type_gone"))
    assert await fetch_active_dimension_rules(session, company) is None
