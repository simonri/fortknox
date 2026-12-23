"""bookkeeping.delta.27 against Accounted, recorded by docs/port/tools/parity/record_bookkeeping_delta27.py: the pure
money half of api.bookkeeping.kontantmetod_cutoff at f55bc8614.

- build_kontantmetod_carry_plan with carry_business_event_facts, over customer and supplier documents;
- build_paid_before_posting_correction_lines, over cash verifikat and the carries they clear;
- build_kontantmetod_manual_carry_plan, over right and wrong lines;
- cutoff_preview_fingerprint (the hash covers JSON.stringify of the collection, so key order and the number text are what
  is compared), with the lines build_cutoff_lines builds from the collection.

A refusal is compared by its whole message and code. The amounts are the TS's doubles: the recorded ones go in as floats
and the answers come back as their decimals. The builders' still-stubbed helpers run as their TS bodies until the owners
land.
"""

import re
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping.kontantmetod_cutoff import (
  CutoffCollection,
  CutoffPayable,
  CutoffReceivable,
  KontantmetodCarryPlan,
  LegacyCoveredInvoice,
  PaidBeforePosting,
  PaidBeforePostingCorrectionPreview,
  PaidBeforePostingCorrectionRefusal,
  PaidBeforePostingManual,
  RotPartialManualInvoice,
  build_cutoff_lines,
  build_kontantmetod_carry_plan,
  build_kontantmetod_manual_carry_plan,
  build_paid_before_posting_correction_lines,
  carry_business_event_facts,
  cutoff_preview_fingerprint,
)
from api.money import from_double
from api.tests.bookkeeping.invoice_fakes import fake_invoice_owner_stubs
from api.tests.bookkeeping.supplier_fakes import fake_supplier_owner_stubs
from api.tests.parity.conftest import UNDEFINED


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_invoice_owner_stubs(monkeypatch)
  fake_supplier_owner_stubs(monkeypatch)


def _in(value: Any) -> Any:
  """A recorded value as the module takes it: doubles, an undefined key left out."""
  if isinstance(value, Decimal):
    return float(value)
  if isinstance(value, dict):
    return {k: _in(v) for k, v in value.items() if v is not UNDEFINED}
  if isinstance(value, list):
    return [_in(v) for v in value]
  return value


def _out(value: Any) -> Any:
  if isinstance(value, float):
    return from_double(value)
  if isinstance(value, dict):
    return {k: _out(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_out(v) for v in value]
  return value


def _kwargs(raw: dict[str, Any]) -> dict[str, Any]:
  return {re.sub(r"(?<=[a-z])([A-Z])", lambda m: f"_{m[1].lower()}", k): v for k, v in raw.items()}


def _answer(build: Callable[[], dict[str, Any]]) -> dict[str, Any]:
  try:
    return _out(build())
  except Exception as e:
    return {"refused": str(e), "code": getattr(e, "code", None)}


def _plan_answer(plan: KontantmetodCarryPlan) -> dict[str, Any]:
  facts = carry_business_event_facts(plan)
  return {
    "plan": {
      "side": plan.side,
      "invoiceId": plan.invoice_id,
      "reference": plan.reference,
      "creditNote": plan.credit_note,
      "mode": plan.mode,
      "description": plan.description,
      "notes": plan.notes,
      "lines": plan.lines,
      "total": plan.total,
    },
    "facts": {"amount": facts["amount"], "taxAmounts": facts["tax_amounts"], "manualLines": facts["manual_lines"]},
  }


def carry(doc: dict[str, Any], entity_type: str) -> dict[str, Any]:
  return _answer(lambda: _plan_answer(build_kontantmetod_carry_plan(_in(doc), entity_type)))


def correction(args: dict[str, Any]) -> dict[str, Any]:
  return _answer(lambda: {"lines": build_paid_before_posting_correction_lines(_in(args))})


def manual(target: dict[str, Any], lines: Any) -> dict[str, Any]:
  return _answer(lambda: _plan_answer(build_kontantmetod_manual_carry_plan(RotPartialManualInvoice(**_kwargs(_in(target))), _in(lines))))


def fingerprint(raw: dict[str, Any]) -> str:
  args = _in(raw)
  rows = args["collection"]

  def many(cls: Callable[..., Any], items: list[dict[str, Any]]) -> list[Any]:
    return [cls(**_kwargs(item)) for item in items]

  collection = CutoffCollection(
    **{
      **_kwargs(rows),
      "receivables": many(CutoffReceivable, rows["receivables"]),
      "payables": many(CutoffPayable, rows["payables"]),
      "rot_partial_manual_invoices": many(RotPartialManualInvoice, rows["rotPartialManualInvoices"]),
      "paid_before_posting": many(PaidBeforePosting, rows["paidBeforePosting"]),
      "paid_before_posting_manual": many(PaidBeforePostingManual, rows["paidBeforePostingManual"]),
      "legacy_covered": many(LegacyCoveredInvoice, rows["legacyCovered"]),
    }
  )
  options: dict[str, Any] = {}
  if "plans" in args:
    options = {
      "plans": many(KontantmetodCarryPlan, args["plans"]),
      "corrections": many(PaidBeforePostingCorrectionPreview, args["corrections"]),
      "correction_refusals": many(PaidBeforePostingCorrectionRefusal, args["correctionRefusals"]),
      "acknowledged_filed_vat_periods": args["acknowledgedFiledVatPeriods"],
      "acknowledged_legacy_invoice_ids": args["acknowledgedLegacyInvoiceIds"],
    }
  lines = build_cutoff_lines(collection.receivables, collection.payables, args["entityType"])
  return cutoff_preview_fingerprint(collection=collection, lines=lines, entity_type=args["entityType"], period_end=args["periodEnd"], **options)


def test_carry_plans_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(carry, parity_fixture("bookkeeping/delta27_cutoff_carry.expected.json.gz"))


def test_correction_lines_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(correction, parity_fixture("bookkeeping/delta27_cutoff_correction.expected.json.gz"))


def test_manual_carry_plans_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(manual, parity_fixture("bookkeeping/delta27_cutoff_manual_carry.expected.json.gz"))


def test_cutoff_preview_fingerprint_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(fingerprint, parity_fixture("bookkeeping/delta27_cutoff_fingerprint.expected.json.gz"))
