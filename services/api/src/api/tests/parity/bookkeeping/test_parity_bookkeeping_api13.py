"""The owner-module values bookkeeping.api.13 copied as stubs (RULINGS 1), pinned to the TS: the closing and agent request
schemas its routes read (success, the parsed data as JSON text and every issue in order), replanChangesSomething, the
constants and refusals beside them, and corporate's rosterFromRoles; with the chunk's own booking review matching. Recorded by
docs/port/tools/parity/record_bookkeeping_api13.py."""

import json
from decimal import Decimal
from typing import Any

from api.agent.service import REPLAN_NEEDS_A_CHANGE, ReplanAccrualFields, replan_changes_something
from api.bookkeeping.booking_review import bank_row_facts, facts_from_lines, match_booking_review_rules, vat_classes_from_lines
from api.bookkeeping.booking_review_proposals import proposal_facts
from api.bookkeeping.booking_review_rules import BookingReviewRuleInputSchema
from api.closing.contract_revenue import BookContractRevenueSchema, ContractRevenueSettingsSchema, ContractSchema, contract_input
from api.closing.deferred_tax import DeferredTaxAssessmentSchema, DeferredTaxNotApplicableError
from api.closing.finance_lease import FINANCE_LEASE_DEFAULT_ACCOUNTS, BookFinanceLeaseYearSchema, CreateFinanceLeaseSchema, finance_lease_input
from api.closing.forenklat_arsbokslut import ForenklatArsbokslutInputsUpdateSchema
from api.closing.k3_transition import (
  K3_RELIEF_RULE_CODES,
  K3TransitionPostingSchema,
  StartK3TransitionSchema,
  UpdateK3TransitionSchema,
  k3_transition_posting_input,
)
from api.closing.loss_carryforward import SaveLossCarryforwardSchema
from api.closing.ne_declaration_inputs import EfDeclarationNotApplicableError, NeDeclarationInputsSchema
from api.closing.stock_count import (
  STOCK_CATEGORIES,
  STOCK_COUNT_MAX_ROWS,
  BankIdStockCountSchema,
  SaveStockCountSchema,
  SignStockCountSchema,
  stock_count_pdf_filename,
)
from api.common.js_json import json_parse
from api.common.zod import safe_parse, zod_output
from api.corporate.roster import roster_from_roles
from api.money import to_double

SCHEMAS: dict[str, Any] = {
  s.__name__: s
  for s in (
    BankIdStockCountSchema,
    BookContractRevenueSchema,
    BookFinanceLeaseYearSchema,
    BookingReviewRuleInputSchema,
    ContractRevenueSettingsSchema,
    ContractSchema,
    CreateFinanceLeaseSchema,
    DeferredTaxAssessmentSchema,
    ForenklatArsbokslutInputsUpdateSchema,
    K3TransitionPostingSchema,
    NeDeclarationInputsSchema,
    ReplanAccrualFields,
    SaveLossCarryforwardSchema,
    SaveStockCountSchema,
    SignStockCountSchema,
    StartK3TransitionSchema,
    UpdateK3TransitionSchema,
  )
}
# The bodies the routes hand their owner with the keys Zod defaults to null filled in.
OUTPUTS: dict[str, Any] = {
  "ContractSchema": contract_input,
  "CreateFinanceLeaseSchema": finance_lease_input,
  "K3TransitionPostingSchema": k3_transition_posting_input,
}


def _doubles(value: Any) -> Any:
  if isinstance(value, Decimal):
    return to_double(value)
  if isinstance(value, list):
    return [_doubles(v) for v in value]
  if isinstance(value, dict):
    return {k: _doubles(v) for k, v in value.items()}
  return value


def test_request_schemas(parity_fixture) -> None:
  cases = parity_fixture("bookkeeping/api13_schemas.expected.json.gz").cases
  mismatches: list[Any] = []
  accepted: set[str] = set()
  for case in cases:
    name, body = case.args
    result = safe_parse(SCHEMAS[name], json_parse(body))
    if result.success:
      data, issues = _doubles(OUTPUTS.get(name, zod_output)(result.data)), []
      accepted.add(name)
    else:
      assert result.error is not None
      data, issues = None, [{"code": i.code, "path": list(i.path), "message": i.message} for i in result.error.issues]
    expected = case.result
    if (data, issues) != (json.loads(expected["data"]) if expected["data"] else None, expected["issues"]):
      mismatches.append((name, body[:300], expected, data, issues))
  assert not mismatches[:5], f"{len(mismatches)} of {len(cases)} bodies differ"
  assert accepted == set(SCHEMAS)


def test_replan_changes_something(parity_fixture) -> None:
  for case in parity_fixture("bookkeeping/api13_replan_changes_something.expected.json.gz").cases:
    assert replan_changes_something(ReplanAccrualFields.model_validate(json.loads(case.args[0]))) is case.result, case.args


def test_roster_from_roles(parity_fixture, assert_parity) -> None:
  assert_parity(roster_from_roles, parity_fixture("bookkeeping/api13_roster_from_roles.expected.json.gz"))


def test_owner_values(parity_fixture) -> None:
  deferred_tax = DeferredTaxNotApplicableError()
  ef_declaration = EfDeclarationNotApplicableError("aktiebolag")
  assert parity_fixture("bookkeeping/api13_owner_values.expected.json.gz").cases[0].result == {
    "FINANCE_LEASE_DEFAULT_ACCOUNTS": FINANCE_LEASE_DEFAULT_ACCOUNTS,
    "K3_RELIEF_RULE_CODES": list(K3_RELIEF_RULE_CODES),
    "REPLAN_NEEDS_A_CHANGE": REPLAN_NEEDS_A_CHANGE,
    "STOCK_CATEGORIES": list(STOCK_CATEGORIES),
    "STOCK_COUNT_MAX_ROWS": STOCK_COUNT_MAX_ROWS,
    "stockCountPdfFilename": stock_count_pdf_filename("2026-12-31"),
    "deferredTaxNotApplicable": [deferred_tax.code, str(deferred_tax)],
    "efDeclarationNotApplicable": [ef_declaration.code, str(ef_declaration)],
  }


def _facts(facts: Any) -> dict[str, Any]:
  return {
    "accounts": facts.accounts,
    "bankRows": [{"counterpartyKey": r.counterparty_key, "amountSek": r.amount_sek} for r in facts.bank_rows],
    "vatClasses": facts.vat_classes,
  }


def test_booking_review_vat_classes(parity_fixture, assert_parity) -> None:
  assert_parity(vat_classes_from_lines, parity_fixture("bookkeeping/api13_review_vat_classes.expected.json.gz"))


def test_booking_review_matches(parity_fixture, assert_parity) -> None:
  def matches(rules: Any, lines: Any, rows: Any) -> dict[str, Any]:
    facts = facts_from_lines(lines, [bank_row_facts(r) for r in rows])
    return {"facts": _facts(facts), "matched": match_booking_review_rules(rules, facts)}

  assert_parity(matches, parity_fixture("bookkeeping/api13_review_matches.expected.json.gz"))


def test_booking_review_proposal_facts(parity_fixture, assert_parity) -> None:
  assert_parity(lambda p, tx: _facts(proposal_facts(p, tx)), parity_fixture("bookkeeping/api13_review_proposal_facts.expected.json.gz"))
