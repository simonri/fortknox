"""invoicing.api.15 against Node (fixtures from docs/port/tools/parity/record_invoicing_collections.py): the collections family of
packages/connect-contract, lib/collections/activation-form.ts and the fake adapter's cases."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from api.common.zod import SafeParseResult, safe_parse, zod_output
from api.invoices import collections_activation_form as form
from api.invoices.collections_adapters import fake
from api.invoices.collections_errors import CollectionsError
from api.invoices.collections_port import CollectionsCallContext
from api.mcp import connect_collections_contract as contract
from api.tests.parity.invoicing.test_parity_peppol_inbound import _js_message

SCHEMAS = {
  "consent": form.ConsentBodySchema,
  "onboarding": form.OnboardingBodySchema,
  "terms": form.TermsBodySchema,
  "signature": form.SignatureBodySchema,
  "settings": form.SettingsPatchSchema,
}
OPENED_AT = datetime(2026, 10, 4, 8, tzinfo=UTC)
CALLS = {
  "getCase": "get_case",
  "caseAction": "case_action",
  "registerPayment": "register_payment",
  "revertPayment": "revert_payment",
  "registerCreditNote": "register_credit_note",
}


def _parsed(result: SafeParseResult[Any]) -> dict[str, Any]:
  if result.success:
    return {"success": True, "data": zod_output(result.data)}
  assert result.error is not None
  return {"success": False, "issues": [{"code": i.code, "path": list(i.path), "message": i.message} for i in result.error.issues]}


def _table() -> dict[str, Any]:
  return {
    "operations": {name: {"method": op["method"], "path": op["path"], "company": op["company"]} for name, op in contract.COLLECTIONS_OPERATIONS.items()},
    "startActions": contract.COLLECTIONS_START_ACTIONS,
    "startOperations": contract.COLLECTIONS_START_OPERATIONS,
    "maxDocumentChars": contract.COLLECTIONS_MAX_DOCUMENT_CHARS,
    "fakeProfile": fake.FAKE_PROVIDER_PROFILE,
    "fakeFeatures": fake.FAKE_COLLECTIONS_FEATURES,
    "fakeDeliveryFeatures": fake.FAKE_DELIVERY_FEATURES,
  }


def _walk(open_case: dict[str, Any], steps: list[tuple[Any, str, dict[str, Any]]]) -> list[Any]:
  now = OPENED_AT
  adapter = fake.FakeCollectionsAdapter(now=lambda: now, store=fake.FakeCollectionsStore())
  ctx = CollectionsCallContext("company-1", "fake-connection-company-1")

  async def run() -> list[Any]:
    nonlocal now
    receipt = await adapter.open_case(ctx, open_case)
    case_ref = receipt["case"]["caseRef"]
    answers: list[Any] = [receipt]
    for minutes, operation, body in steps:
      now = OPENED_AT + timedelta(minutes=float(minutes))
      try:
        answers.append(await getattr(adapter, CALLS[operation])(ctx, {**body, "caseRef": case_ref}))
      except CollectionsError as error:
        answers.append({"refused": error.code, "message": str(error), "detail": error.detail})
      answers.append(await adapter.get_case(ctx, {"caseRef": case_ref}))
    return answers

  return asyncio.run(run())


def _payout_option(option: form.PayoutOption) -> dict[str, Any]:
  return {
    "cashAccountId": option.cash_account_id,
    "kind": option.kind,
    "number": option.number,
    "ledgerAccount": option.ledger_account,
    "accountName": option.account_name,
  }


def test_operation_table_and_fake_profile(parity_fixture, assert_parity) -> None:
  assert_parity(_table, parity_fixture("invoicing/collections_table.expected.json.gz"))


def test_contract_schemas(parity_fixture, assert_parity) -> None:
  assert_parity(
    lambda operation, side, body: _parsed(contract.safe_parse_collections(operation, side, body)),
    parity_fixture("invoicing/collections_contract_parse.expected.json.gz"),
  )


def test_activation_form_schemas(parity_fixture, assert_parity) -> None:
  assert_parity(lambda name, body: _parsed(safe_parse(SCHEMAS[name], _js_message(body))), parity_fixture("invoicing/collections_form_parse.expected.json.gz"))


def test_company_step(parity_fixture, assert_parity) -> None:
  assert_parity(form.validate_company_step, parity_fixture("invoicing/collections_company_step.expected.json.gz"))


def test_kyc_step(parity_fixture, assert_parity) -> None:
  assert_parity(form.validate_kyc_step, parity_fixture("invoicing/collections_kyc_step.expected.json.gz"))


def test_rules_step(parity_fixture, assert_parity) -> None:
  assert_parity(
    lambda rules, ctx: form.validate_rules_step(rules, today=ctx["today"], require_ladder_choice=ctx["requireLadderChoice"]),
    parity_fixture("invoicing/collections_rules_step.expected.json.gz"),
  )


def test_booking_accounts(parity_fixture, assert_parity) -> None:
  assert_parity(
    lambda accounts: form.validate_booking_accounts(clearing_account=accounts["clearingAccount"], payout_account=accounts["payoutAccount"]),
    parity_fixture("invoicing/collections_booking_accounts.expected.json.gz"),
  )


def test_payout_options(parity_fixture, assert_parity) -> None:
  assert_parity(
    lambda accounts: [_payout_option(o) for o in form.payout_options(accounts)],
    parity_fixture("invoicing/collections_payout_options.expected.json.gz"),
  )


def test_fake_adapter_walks(parity_fixture, assert_parity) -> None:
  assert_parity(_walk, parity_fixture("invoicing/collections_fake_walk.expected.json.gz"))
