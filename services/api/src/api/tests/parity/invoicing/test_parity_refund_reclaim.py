"""Parity of invoicing.api.26 with Accounted (recorded by docs/port/tools/parity/record_invoicing_api26_refund_reclaim.py):
what a credit note's refund may be and the lines it books (credit-note-refund-plan.ts, refund-credit-note.ts), and the
refused ROT/RUT shares a reclaim books (rot-rut-refused-shares.ts)."""

from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any

from api.invoices.credit_note_refund_plan import RefundRefusal, credit_note_booked_ore, plan_credit_note_refund, refund_ledger_amount
from api.invoices.refund_credit_note import build_credit_note_refund_lines, describe_refund_failure
from api.invoices.rot_rut_reclaim import compute_refused_shares


def _refusal(refusal: RefundRefusal) -> dict[str, Any]:
  return {"ok": False, "code": refusal.code, "details": refusal.details}


def _plan(credit_note: Any, original: Any, credit_used: Any) -> dict[str, Any]:
  plan = plan_credit_note_refund(credit_note, original, credit_used)
  if isinstance(plan, RefundRefusal):
    return _refusal(plan)
  return {"ok": True, "owed": plan.owed, "refunded": plan.refunded, "settlesCredit": plan.settles_credit}


def _lines(credit_note: Any, owed: Any, account: str, custom_lines: Any = None) -> dict[str, Any]:
  built = build_credit_note_refund_lines(credit_note, Decimal(owed), account, custom_lines)
  if isinstance(built, RefundRefusal):
    return _refusal(built)
  return {"ok": True, "amount": built.amount, "description": built.description, "lines": built.lines}


def _shares(request: Mapping[str, Any], items: Any) -> dict[str, Any]:
  result = compute_refused_shares(request, items)
  if not result["ok"]:
    return result
  return {**result, "shares": [{"itemId": s["item_id"], "invoiceId": s["invoice_id"], "refused": s["refused"]} for s in result["shares"]]}


class TestCreditNoteRefund:
  def test_the_plan_matches_ts(self, parity_fixture: Callable[..., Any], assert_parity: Callable[..., None]) -> None:
    assert_parity(_plan, parity_fixture("invoicing/credit_note_refund_plan.expected.json.gz"), signed_zero=False)

  def test_the_booked_ore_matches_ts(self, parity_fixture: Callable[..., Any], assert_parity: Callable[..., None]) -> None:
    assert_parity(credit_note_booked_ore, parity_fixture("invoicing/credit_note_booked_ore.expected.json.gz"), signed_zero=False)

  def test_what_the_refund_takes_off_1510_matches_ts(self, parity_fixture: Callable[..., Any], assert_parity: Callable[..., None]) -> None:
    def ledger_amount(plan: Any, booked_ore: Any) -> Decimal:
      return refund_ledger_amount(Decimal(plan["owed"]), plan["settlesCredit"], Decimal(booked_ore))

    assert_parity(ledger_amount, parity_fixture("invoicing/credit_note_refund_ledger_amount.expected.json.gz"), signed_zero=False)

  def test_the_refund_lines_match_ts(self, parity_fixture: Callable[..., Any], assert_parity: Callable[..., None]) -> None:
    assert_parity(_lines, parity_fixture("invoicing/credit_note_refund_lines.expected.json.gz"), signed_zero=False)

  def test_the_relayed_refusals_match_ts(self, parity_fixture: Callable[..., Any], assert_parity: Callable[..., None]) -> None:
    def describe(failure: Any) -> dict[str, Any]:
      return describe_refund_failure(RefundRefusal(failure["code"], failure.get("details")))

    assert_parity(describe, parity_fixture("invoicing/credit_note_refund_failure.expected.json.gz"))


class TestRefusedShares:
  def test_the_refused_shares_match_ts(self, parity_fixture: Callable[..., Any], assert_parity: Callable[..., None]) -> None:
    assert_parity(_shares, parity_fixture("invoicing/rot_rut_refused_shares.expected.json.gz"), signed_zero=False)
