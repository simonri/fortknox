"""The invoice register measures (as_of): the open customer and supplier invoices of the reskontra, down to the invoices (port of the
invoice measures of src/lib/measures/definitions.ts)."""

# ruff: noqa: E501 - the definitions and sentences are kept on one line, verbatim from the TS

from collections import defaultdict
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Literal

from api.common.handles.format import to_handle
from api.common.js_collation import root_collation_key
from api.money import round_ore
from api.reports.ar_ledger import generate_ar_ledger
from api.reports.measures.explain import printed, ties_out
from api.reports.measures.types import (
  AsOfScope,
  MeasureBreakdown,
  MeasureCaveat,
  MeasureComputed,
  MeasureContext,
  MeasureContributor,
  MeasureDefinition,
  MeasureDocument,
)
from api.reports.supplier_ledger import generate_supplier_ledger

_ZERO = Decimal(0)


def _fx_caveat(count: int, sv: str, en: str) -> list[MeasureCaveat]:
  if count == 0:
    return []
  return [
    {
      "code": "UNCONVERTED_FX_EXCLUDED",
      "message_sv": f"{count} {sv} i utländsk valuta saknar valutakurs och ingår inte i beloppet. Beloppet är för lågt tills kursen är satt.",
      "message_en": f"{count} foreign-currency {en} have no exchange rate and are not in the amount, which is too low until the rate is set.",
    }
  ]


def _computed(report: dict[str, Any], as_of: str, caveats: list[MeasureCaveat]) -> MeasureComputed[dict[str, Any]]:
  return MeasureComputed(
    {
      "value": report["total_outstanding"],
      "count": report["unpaid_count"],
      "as_of": as_of,
      "period": {"start": as_of, "end": as_of, "fiscal_period_id": None},
      "caveats": caveats,
      "data_status": None,
    },
    report,
  )


async def _unpaid_customer_invoices(ctx: MeasureContext, scope: AsOfScope) -> MeasureComputed[dict[str, Any]]:
  # strict: a failed read refuses instead of answering an empty reskontra.
  report = await generate_ar_ledger(ctx.session, ctx.company_id, None if scope.live else scope.as_of, strict=True)
  caveats = _fx_caveat(report["unconverted_fx_count"], "kundfakturor", "customer invoices")
  coverage = report["register_coverage"]
  if coverage["has_pre_register_invoices"]:
    covers_from = coverage["covers_from"]
    caveats.append(
      {
        "code": "INVOICE_REGISTER_INCOMPLETE",
        "message_sv": f"Fakturaregistret är komplett från {covers_from or 'okänt datum'}. Kundfordringar från tidigare finns bara som verifikat och ingår inte; jämför med måttet accounts_receivable.",
        "message_en": f"The invoice register is complete from {covers_from or 'an unknown date'}. Receivables from before exist only as journal entries and are not in this figure; compare with accounts_receivable.",
      }
    )
  return _computed(report, scope.as_of, caveats)


def _counterparty(kind: Literal["customer", "supplier"], entry: Mapping[str, Any]) -> MeasureContributor:
  id_ = entry[f"{kind}_id"]
  contributor: MeasureContributor = {"kind": kind, "name": entry[f"{kind}_name"], "amount": round_ore(entry["total_outstanding"])}
  contributor["customer_id" if kind == "customer" else "supplier_id"] = id_
  if handle := to_handle(kind, id_):
    contributor["handle"] = handle
  return contributor


async def _explain_customer_invoices(_ctx: MeasureContext, _scope: AsOfScope, computed: MeasureComputed[dict[str, Any]]) -> MeasureBreakdown:
  entries = computed.source["entries"]
  documents: list[MeasureDocument] = [
    {
      "invoice_id": invoice["invoice_id"],
      "handle": to_handle("invoice", invoice["invoice_id"]),
      "number": invoice["invoice_number"] or None,
      "customer_id": entry["customer_id"],
      "counterparty_name": entry["customer_name"],
      "invoice_date": invoice["invoice_date"],
      "due_date": invoice["due_date"],
      "days_overdue": invoice["days_overdue"],
      "currency": invoice["currency"],
      "outstanding": invoice["outstanding"],
      "outstanding_sek": invoice["outstanding_sek"],
    }
    for entry in entries
    for invoice in entry["invoices"]
    if invoice["outstanding"] != 0
  ]
  return _tie_out(computed.result["value"], [_counterparty("customer", entry) for entry in entries], documents, "invoices")


UNPAID_CUSTOMER_INVOICES = MeasureDefinition(
  id="unpaid_customer_invoices",
  name_sv="Obetalda kundfakturor",
  name_en="Unpaid customer invoices",
  definition="The open customer invoices in the invoice register (kundreskontra) at as_of_date: amount = their outstanding amount in SEK at each invoice's rate (credit notes net), count = the invoices with an amount outstanding. Sent, overdue and partly paid invoices, and paid ones still waiting for Skatteverket's ROT/RUT share. A past as_of_date rebuilds the register as it stood that day. The register figure; the booked receivables are accounts_receivable.",
  definition_sv="Öppna kundfakturor i kundreskontran per as_of_date: belopp = utestående i kronor efter varje fakturas kurs (kreditfakturor nettade), antal = fakturor med utestående belopp. Ett tidigare datum återskapar reskontran som den såg ut den dagen. Fakturaregistrets siffra; bokförda kundfordringar är måttet accounts_receivable.",
  dimension="as_of",
  equals={
    "report": "Kundreskontra",
    "figure": "total_outstanding (amount) and unpaid_count (count), same as_of_date",
    "v1_path": "/reports/ar-ledger",
    "mcp_tool": "gnubok_get_ar_ledger",
  },
  compute=_unpaid_customer_invoices,
  explain=_explain_customer_invoices,
)


async def _unpaid_supplier_invoices(ctx: MeasureContext, scope: AsOfScope) -> MeasureComputed[dict[str, Any]]:
  # include_invoices adds the per-invoice detail the explanation lists; it changes no total.
  report = await generate_supplier_ledger(ctx.session, ctx.company_id, None if scope.live else scope.as_of, strict=True, include_invoices=True)
  return _computed(report, scope.as_of, _fx_caveat(report["unconverted_fx_count"], "leverantörsfakturor", "supplier invoices"))


def _supplier_invoice_number(invoice: Mapping[str, Any]) -> str | None:
  number, arrival = invoice["supplier_invoice_number"], invoice["arrival_number"]
  return number if number is not None else None if arrival is None else str(arrival)


async def _explain_supplier_invoices(_ctx: MeasureContext, _scope: AsOfScope, computed: MeasureComputed[dict[str, Any]]) -> MeasureBreakdown:
  entries = computed.source["entries"]
  documents: list[MeasureDocument] = [
    {
      "supplier_invoice_id": invoice["supplier_invoice_id"],
      "handle": to_handle("supplier_invoice", invoice["supplier_invoice_id"]),
      "number": _supplier_invoice_number(invoice),
      "supplier_id": entry["supplier_id"],
      "counterparty_name": entry["supplier_name"],
      "invoice_date": invoice["invoice_date"],
      "due_date": invoice["due_date"],
      "days_overdue": invoice["days_overdue"],
      "currency": invoice["currency"],
      "outstanding": invoice["outstanding"],
      "outstanding_sek": round_ore(invoice["outstanding_sek"]),
    }
    for entry in entries
    for invoice in entry["invoices"]
  ]
  return _tie_out(computed.result["value"], [_counterparty("supplier", entry) for entry in entries], documents, "supplier_invoices")


UNPAID_SUPPLIER_INVOICES = MeasureDefinition(
  id="unpaid_supplier_invoices",
  name_sv="Obetalda leverantörsfakturor",
  name_en="Unpaid supplier invoices",
  definition="The open supplier invoices in the supplier invoice register (leverantörsreskontra) at as_of_date: amount = their remaining amount in SEK at each invoice's rate, count = the open invoices. Registered, approved, overdue and partly paid invoices; disputed and credited ones are not included. A past as_of_date rebuilds the register as it stood that day. The register figure; the booked payables are accounts_payable.",
  definition_sv="Öppna leverantörsfakturor i leverantörsreskontran per as_of_date: belopp = återstående i kronor efter varje fakturas kurs, antal = öppna fakturor. Ett tidigare datum återskapar reskontran som den såg ut den dagen. Registrets siffra; bokförda leverantörsskulder är måttet accounts_payable.",
  dimension="as_of",
  equals={
    "report": "Leverantörsreskontra",
    "figure": "total_outstanding (amount) and unpaid_count (count), same as_of_date",
    "v1_path": "/reports/supplier-ledger",
    "mcp_tool": "gnubok_get_supplier_ledger",
  },
  compute=_unpaid_supplier_invoices,
  explain=_explain_supplier_invoices,
)


def _key(row: Mapping[str, Any]) -> str:
  return row.get("customer_id") or row.get("supplier_id") or ""


def _tie_out(
  value: Decimal, contributors: list[MeasureContributor], documents: list[MeasureDocument], kind: Literal["invoices", "supplier_invoices"]
) -> MeasureBreakdown:
  """documentBreakdown: documents add up to their counterparty, counterparties to the value."""
  amounts: dict[str, list[Decimal]] = defaultdict(list)
  for document in documents:
    amounts[_key(document)].append(document["outstanding_sek"] or _ZERO)
  problems = []
  for contributor in contributors:
    key, listed = _key(contributor), amounts[_key(contributor)]
    if not ties_out(sum(listed, _ZERO), contributor["amount"], len(listed)):
      problems.append(f"{contributor['kind']} {key}: documents {printed(round_ore(sum(listed, _ZERO)))} vs {printed(contributor['amount'])}")
  total = sum((c["amount"] for c in contributors), _ZERO)
  if not ties_out(total, value, len(contributors)):
    problems.append(f"contributors sum {printed(round_ore(total))} vs value {printed(value)}")
  ordered = sorted(documents, key=lambda d: (d["due_date"], root_collation_key(d["number"] or "")))
  return MeasureBreakdown(contributors, {"kind": kind, "items": ordered}, problems)
