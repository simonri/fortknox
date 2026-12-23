"""The booking proposal preview: the lines a proposal posts, built by the code that posts them (port of
src/lib/bookkeeping/proposal-preview.ts).

A bank row's proposal (the review's suggestion, a catalog template, a learned counterparty template, an account the person
picked) is the categorize body the booking sends (proposal.categorize_body_for). The preview maps it with
build_categorize_mapping and builds the lines with build_transaction_entry_lines: the two steps categorize_transaction
posts with, so the review shows the verifikat the booking makes, to the öre.

A template applied to a typed total (Ny verifikation, Bokför från mall, an utlägg's omvänd skattskyldighet) is booked like
a bank row of that total: the template builder, the reverse-charge basis settled with the company's momskoder, the same
line assembly.

Nothing here writes. The row's own guards (already booked, possible duplicate, period lock, inactive accounts, an open
invoice the payment belongs to) are the booking's to answer; the preview shows the kontering.
"""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.booking_templates import BookingTemplate, build_mapping_result_from_template, template_skattekonto_account_for
from api.bookkeeping.chart_vat_treatments import chart_vat_treatments_loader
from api.bookkeeping.rc_basis_reconcile import reconcile_rc_basis_with_chart
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import TransactionLinesNotBalancedError, TransactionMissingSekValueError
from api.bookkeeping.transaction_entries import build_transaction_entry_lines
from api.bookkeeping.vat_entries import get_vat_rate
from api.common import dates
from api.money import from_double, to_double
from api.transactions import categorize_core


def to_proposal_lines(transaction: Mapping[str, Any], lines: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
  """toProposalLines: the verifikat lines as the review shows them. The money leg is the last line on money out and the
  first on money in: build_transaction_entry_lines places it there on every branch (single pair, VAT, private, line
  pattern)."""
  settlement_index = len(lines) - 1 if transaction["amount"] < 0 else 0
  return [
    {
      "side": "debet" if line["debit_amount"] > 0 else "kredit",
      "account": line["account_number"],
      "amount": line["debit_amount"] if line["debit_amount"] > 0 else line["credit_amount"],
      **({"settlement": True} if i == settlement_index else {}),
    }
    for i, line in enumerate(lines)
  ]


async def preview_proposal_lines(session: AsyncSession, company_id: UUID | str, log: Any, request: Mapping[str, Any]) -> dict[str, Any]:
  """previewProposalLines: `{ok: True, lines}` (the proposal's lines as to_proposal_lines shows them), or the refusal the
  booking would answer it with, `{ok: False, code, details?, message?: {sv, en?}}`. `request` is the parsed
  ProposalPreviewSchema: `{transaction_id, booking}`, `{amount, template_id}` or `{amount, pair}`."""
  if "transaction_id" in request:
    return await _preview_for_transaction(session, company_id, log, request["transaction_id"], request["booking"])
  return await _preview_for_total(session, company_id, request)


async def _preview_for_transaction(session: AsyncSession, company_id: UUID | str, log: Any, transaction_id: str, booking: Mapping[str, Any]) -> dict[str, Any]:
  row = (
    (
      await session.execute(
        text("SELECT * FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"), {"id": str(transaction_id), "c": str(company_id)}
      )
    )
    .mappings()
    .one_or_none()
  )
  if row is None:
    return {"ok": False, "code": "TX_CATEGORIZE_TX_NOT_FOUND"}
  transaction = pg_row(row)

  resolved = await categorize_core.resolve_categorize_context(session, company_id, booking)
  if not resolved["ok"]:
    return resolved
  mapped = await categorize_core.build_categorize_mapping(session, company_id, transaction, booking, resolved["context"], log=log, preview=True)
  if not mapped["ok"]:
    return mapped

  try:
    return {"ok": True, "lines": to_proposal_lines(transaction, build_transaction_entry_lines(transaction, mapped["mappingResult"]))}
  except TransactionMissingSekValueError as err:
    return {"ok": False, "code": err.code, "details": {"currency": err.currency, "transaction_date": err.date}, "cause": err}
  except TransactionLinesNotBalancedError as err:
    # The review shows the refusal the booking would answer, not lines that cannot post.
    return categorize_core.lines_not_balanced_refusal(err, transaction, booking)


def _pair_template(pair: Mapping[str, Any]) -> BookingTemplate:
  """A template of one pair, for the template builder: a cost against its liability with the pair's moms, the rest at the
  catalog's neutral values."""
  treatment = pair.get("vat_treatment")
  template: BookingTemplate = {
    "id": "proposal-preview-pair",
    "name_sv": "",
    "name_en": "",
    "group": "professional_services",
    "direction": "expense",
    "entity_applicability": "all",
    "debit_account": pair["debit_account"],
    "credit_account": pair["credit_account"],
    "vat_treatment": treatment,
    "vat_rate": from_double(get_vat_rate(treatment) if treatment else 0.0),
    "deductibility": "full",
    "mcc_codes": [],
    "keywords": [],
    "risk_level": "LOW",
    "requires_review": False,
    "impact_score": 0,
    "auto_match_confidence": from_double(0.0),
    "default_private": False,
    "fallback_category": "expense_other",
    "description_sv": "",
    "common": False,
  }
  supplier_type = pair.get("reverse_charge_supplier_type")
  if supplier_type is not None:
    template["reverse_charge_supplier_type"] = supplier_type
  return template


async def _preview_for_total(session: AsyncSession, company_id: UUID | str, request: Mapping[str, Any]) -> dict[str, Any]:
  template_id = {"template_id": request["template_id"]} if "template_id" in request else {}
  resolved = await categorize_core.resolve_categorize_context(session, company_id, {"is_business": True, **template_id})
  if not resolved["ok"]:
    return resolved
  context = resolved["context"]
  template: BookingTemplate | None = _pair_template(request["pair"]) if "pair" in request else context["template"]
  if template is None:
    return {"ok": False, "code": "TX_CATEGORIZE_INVALID_TEMPLATE", "details": {"reason": "unknown_template"}}

  # The total booked as the bank row it would be: money in for an income template, money out for an expense or a transfer
  # (whose two legs then book as the template writes them).
  total = from_double(abs(to_double(request["amount"])))
  amount = total if template["direction"] == "income" else -total
  transaction = {
    "id": "proposal-preview",
    "company_id": str(company_id),
    "date": dates.today_iso_stockholm(),
    "amount": amount,
    "currency": "SEK",
    "amount_sek": amount,
    "exchange_rate": None,
    "description": "",
    "cash_account_id": None,
  }

  # A template that names the skattekonto (1630) books the company's skattekonto account, as build_categorize_mapping
  # does: 2012 for an enskild firma that runs it there (PH 175).
  skattekonto_account = await template_skattekonto_account_for(session, company_id, template)
  mapping = await reconcile_rc_basis_with_chart(
    build_mapping_result_from_template(template, transaction, context["entityType"], context["vatRegistered"], skattekonto_account),
    chart_vat_treatments_loader(session, company_id),
  )
  return {"ok": True, "lines": to_proposal_lines(transaction, build_transaction_entry_lines(transaction, mapping))}
