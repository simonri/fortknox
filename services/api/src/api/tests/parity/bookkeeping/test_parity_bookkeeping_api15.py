"""bookkeeping.api.15 part 1 against Node: ledger-carried-sek.ts, payout-fee-lines.ts, rot-rut-business-events.ts, the two
readers of rc-basis-reconcile.ts' reverse-charge set, and proposal-preview.ts (toProposalLines, and previewProposalLines
for a typed total over the whole template catalog and a grid of pairs)
(docs/port/tools/parity/record_bookkeeping_api15.py)."""

import asyncio
from decimal import Decimal
from typing import Any

import pytest
from api.bookkeeping import booking_templates, chart_vat_treatments, ledger_carried_sek, payout_fee_lines, posting_port
from api.bookkeeping.ledger_carried_sek import carried_sek_of, cleared_sek, paid_of_cleared_sek, stated_settlement
from api.bookkeeping.proposal_preview import preview_proposal_lines, to_proposal_lines
from api.bookkeeping.rc_basis_reconcile import reverse_charge_boxes_booked, reverse_charge_cost_accounts
from api.bookkeeping.rot_rut_business_events import rot_rut_payout_business_event, rot_rut_reclaim_business_event, rot_rut_reclassification_business_event
from api.bookkeeping.vat_entries import chart_vat_treatments_of, generate_reverse_charge_purchase_lines
from api.money import from_double, to_double
from api.tests.bookkeeping.booking_template_fakes import fake_currency_owner_stubs, fake_vat_treatment_stubs
from api.tests.bookkeeping.proposal_preview_fakes import categorize_context, fake_has_ore_to_round
from api.transactions import categorize_core

SESSION: Any = object()


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_currency_owner_stubs(monkeypatch)
  fake_vat_treatment_stubs(monkeypatch)
  fake_has_ore_to_round(monkeypatch)
  # mappingVersion (a stub of bookkeeping.api.18) as the recording ran it: a build without a commit id.
  monkeypatch.setattr(posting_port, "mapping_version", lambda source: {"rotRut": "se.rot-rut-lines@unversioned"}[source])


def _file(name: str) -> str:
  return f"bookkeeping/api15_{name}.expected.json.gz"


def _money(value: Any) -> Any:
  """The request schema's checks answer the doubles Zod compared."""
  return from_double(value) if isinstance(value, float) else value


def test_cleared_sek_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(lambda case: cleared_sek(**case), parity_fixture(_file("cleared_sek")))


def test_paid_of_cleared_sek_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(lambda case: paid_of_cleared_sek(**case), parity_fixture(_file("paid_of_cleared_sek")))


def test_stated_settlement_matches_ts(parity_fixture, assert_parity) -> None:
  def port(case: dict[str, Any]) -> dict[str, Decimal]:
    bank_sek, gain_sek = stated_settlement(cleared=case["cleared"], sek_at_rate=case["sekAtRate"], difference=case.get("difference"))
    return {"bankSek": bank_sek, "gainSek": gain_sek}

  assert_parity(port, parity_fixture(_file("stated_settlement")))


def test_carried_sek_of_matches_ts_and_reads_the_ledger_as_often(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  def port(side: Any, document: dict[str, Any], answer: dict[str, Any] | None) -> dict[str, Any]:
    reads = 0

    async def document_carried_sek(*_args: Any) -> dict[str, Any] | None:
      nonlocal reads
      reads += 1
      return answer

    monkeypatch.setattr(ledger_carried_sek.document_ledger, "document_carried_sek", document_carried_sek)
    ids = "00000000-0000-4000-8000-000000000001"
    sek = asyncio.run(carried_sek_of(SESSION, ids, side, {**document, "id": ids}))
    return {"sek": sek, "reads": reads}

  assert_parity(port, parity_fixture(_file("carried_sek_of")))


def test_payout_fee_lines_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(payout_fee_lines.payout_fee_lines, parity_fixture(_file("payout_fee_lines")))


def test_payout_fee_total_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(lambda fees: _money(payout_fee_lines.payout_fee_total(fees)), parity_fixture(_file("payout_fee_total")))


def test_is_payout_fee_account_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(payout_fee_lines.is_payout_fee_account, parity_fixture(_file("is_payout_fee_account")))


def test_no_account_a_momsdeklaration_ruta_reads_can_take_a_fee_the_fee_carries_no_vat(parity_fixture) -> None:
  [case] = parity_fixture(_file("vat_account_table_keys")).cases
  assert "2611" in case.result
  assert [account for account in case.result if payout_fee_lines.is_payout_fee_account(account)] == []


def test_payout_bank_amount_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(payout_fee_lines.payout_bank_amount, parity_fixture(_file("payout_bank_amount")))


def test_payout_fees_within_invoices_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(lambda a, f: payout_fee_lines.payout_fees_within_invoices(to_double(a), to_double(f)), parity_fixture(_file("payout_fees_within_invoices")))


def _context(context: dict[str, Any]) -> Any:
  names = {"linkBasis": "link_basis", "bankLine": "bank_line"}
  return {names[key]: value for key, value in context.items()}


def test_rot_rut_payout_event_matches_ts(parity_fixture, assert_parity) -> None:
  def port(payout: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    return rot_rut_payout_business_event(
      payment_date=payout["paymentDate"], amount=payout["amount"], recognised_vat_sek=payout.get("recognisedVatSek"), context=_context(context)
    )

  assert_parity(port, parity_fixture(_file("rot_rut_payout_event")))


def test_rot_rut_reclaim_event_matches_ts(parity_fixture, assert_parity) -> None:
  def port(reclaim: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    return rot_rut_reclaim_business_event(booking_date=reclaim["bookingDate"], amount=reclaim["amount"], context=_context(context))

  assert_parity(port, parity_fixture(_file("rot_rut_reclaim_event")))


def test_rot_rut_reclassification_event_matches_ts(parity_fixture, assert_parity) -> None:
  def port(moved: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    return rot_rut_reclassification_business_event(
      invoice_id=moved["invoiceId"], booking_date=moved["bookingDate"], amount=moved["amount"], context=_context(context)
    )

  assert_parity(port, parity_fixture(_file("rot_rut_reclassification_event")))


def _reverse_charge_set(purchase: dict[str, Any], mirrored: bool, cost_lines: list[dict[str, Any]], chart_rows: list[dict[str, Any]]) -> dict[str, Any]:
  """bookkeeping_api15_oracle.ts reverseChargeSetCase."""

  def line(account: str, debit: Any, credit: Any, **extra: Any) -> dict[str, Any]:
    return {
      "account_number": account,
      "debit_amount": credit if mirrored else debit,
      "credit_amount": debit if mirrored else credit,
      "description": "",
      **extra,
    }

  base = to_double(purchase["base"])
  built = generate_reverse_charge_purchase_lines(kind=purchase["kind"], rate=to_double(purchase["rate"]), base=base, basis_base=base)
  lines = [line(leg["account_number"], leg["debit_amount"], leg["credit_amount"]) for leg in built]
  pattern = len(cost_lines) != 1
  business = [line(cost["account"], cost["amount"], 0, business_line=True) for cost in cost_lines]
  cost = cost_lines[0]["account"] if cost_lines else "5420"
  result = {
    "debit_account": "1930" if mirrored else cost,
    "credit_account": cost if mirrored else "1930",
    "vat_lines": [*business, *lines] if pattern else lines,
    **({"all_lines_complete": True} if pattern else {}),
  }
  return {"accounts": reverse_charge_cost_accounts(result), "boxes": reverse_charge_boxes_booked(result, chart_vat_treatments_of(chart_rows))}


def test_reverse_charge_cost_accounts_and_boxes_match_ts(parity_fixture, assert_parity) -> None:
  assert_parity(_reverse_charge_set, parity_fixture(_file("reverse_charge_set")))


def test_to_proposal_lines_matches_ts(parity_fixture, assert_parity) -> None:
  assert_parity(to_proposal_lines, parity_fixture(_file("to_proposal_lines")))


def test_preview_of_a_typed_total_matches_ts(parity_fixture, assert_parity, monkeypatch: pytest.MonkeyPatch) -> None:
  def port(request: dict[str, Any], settings: dict[str, Any], chart_rows: list[dict[str, Any]], skattekonto: str) -> dict[str, Any]:
    async def context(_session: Any, _company_id: Any, input_: Any) -> dict[str, Any]:
      return categorize_context(settings, input_)

    async def chart(_session: Any, _company_id: Any) -> Any:
      return chart_vat_treatments_of(chart_rows)

    async def account(_session: Any, _company_id: Any) -> str:
      return skattekonto

    monkeypatch.setattr(categorize_core, "resolve_categorize_context", context)
    monkeypatch.setattr(chart_vat_treatments, "fetch_chart_vat_treatments", chart)
    monkeypatch.setattr(booking_templates, "resolve_skattekonto_account", account)
    outcome = asyncio.run(preview_proposal_lines(SESSION, "company-1", None, request))
    return {"ok": True, "lines": outcome["lines"]} if outcome["ok"] else {"ok": False, "code": outcome["code"]}

  assert_parity(port, parity_fixture(_file("preview_total")))
