"""Open customer and supplier invoices, read from the reskontra reports the ledger pages show, so the forecast and the reskontra never
disagree on what is open (port of src/lib/forecast/adapters/invoices.ts).

Customer invoices count on their due date (v1: no payment-delay model). A supplier invoice counts on its due date for the part no
payment order covers: an invoice inside a payment order counts at the order's date (payment_orders.py), never twice. Past their due
date, both are listed apart instead of being projected on a day nobody knows."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import days_between_iso, is_past_due
from api.money import round_ore, to_double
from api.reports.ar_ledger import generate_ar_ledger
from api.reports.forecast_types import CashFlow, ForecastCaveat, ForecastWindow, OverduePayable, OverdueReceivable
from api.reports.supplier_ledger import generate_supplier_ledger


class ReceivablesResult(NamedTuple):
  flows: list[CashFlow]
  overdue: list[OverdueReceivable]
  caveats: list[ForecastCaveat]


class PayablesResult(NamedTuple):
  flows: list[CashFlow]
  overdue: list[OverduePayable]
  caveats: list[ForecastCaveat]


def receivable_flows(report: Mapping[str, Any], window: ForecastWindow) -> ReceivablesResult:
  flows: list[CashFlow] = []
  overdue: list[OverdueReceivable] = []
  unconverted = 0
  for entry in report["entries"]:
    for inv in entry["invoices"]:
      if inv["outstanding_sek"] is None:
        unconverted += 1
        continue
      amount = round_ore(inv["outstanding_sek"])
      # A credit note owed back to a customer is settled against another invoice or refunded: not projected.
      if amount <= 0:
        continue
      if is_past_due(inv["due_date"], window["today"]):
        overdue.append(
          {
            "invoice_id": inv["invoice_id"],
            "invoice_number": inv["invoice_number"],
            "customer_name": entry["customer_name"],
            "due_date": inv["due_date"],
            "days_overdue": days_between_iso(inv["due_date"], window["today"]),
            "amount": amount,
          }
        )
        continue
      if inv["due_date"] > window["end"]:
        continue
      flows.append(
        CashFlow(
          date=inv["due_date"],
          direction="in",
          amount=amount,
          kind="known",
          source="customer_invoice",
          estimate=False,
          counterparty=entry["customer_name"],
          reference=inv["invoice_number"],
          ref={"type": "invoice", "id": inv["invoice_id"]},
          confidence=None,
        )
      )
  caveats: list[ForecastCaveat] = []
  if unconverted > 0:
    caveats.append(
      {
        "code": "RECEIVABLES_WITHOUT_RATE",
        "message_sv": f"{unconverted} kundfaktura i utländsk valuta saknar kurs och ingår inte i prognosen.",
        "message_en": f"{unconverted} foreign-currency customer invoice(s) have no exchange rate and are not in the forecast.",
      }
    )
  return ReceivablesResult(flows, sorted(overdue, key=lambda o: o["due_date"]), caveats)


def payable_flows(report: Mapping[str, Any], covered: Mapping[str, Decimal], window: ForecastWindow) -> PayablesResult:
  """payableFlows. `covered`: per supplier invoice, what payment orders already pay (their own flows carry it). Only the rest is
  projected, on the due date."""
  flows: list[CashFlow] = []
  overdue: list[OverduePayable] = []
  for entry in report["entries"]:
    for inv in entry.get("invoices") or []:
      amount = round_ore(to_double(inv["outstanding_sek"]) - to_double(covered.get(inv["supplier_invoice_id"], 0)))
      if amount <= 0:
        continue
      if is_past_due(inv["due_date"], window["today"]):
        overdue.append(
          {
            "supplier_invoice_id": inv["supplier_invoice_id"],
            "supplier_invoice_number": inv["supplier_invoice_number"],
            "supplier_name": entry["supplier_name"],
            "due_date": inv["due_date"],
            "days_overdue": days_between_iso(inv["due_date"], window["today"]),
            "amount": amount,
          }
        )
        continue
      if inv["due_date"] > window["end"]:
        continue
      flows.append(
        CashFlow(
          date=inv["due_date"],
          direction="out",
          amount=amount,
          kind="known",
          source="supplier_invoice",
          estimate=False,
          counterparty=entry["supplier_name"],
          reference=inv["supplier_invoice_number"],
          ref={"type": "supplier_invoice", "id": inv["supplier_invoice_id"]},
          confidence=None,
        )
      )
  caveats: list[ForecastCaveat] = []
  if (unconverted := report["unconverted_fx_count"]) > 0:
    caveats.append(
      {
        "code": "PAYABLES_WITHOUT_RATE",
        "message_sv": f"{unconverted} leverantörsfaktura i utländsk valuta saknar kurs och ingår inte i prognosen.",
        "message_en": f"{unconverted} foreign-currency supplier invoice(s) have no exchange rate and are not in the forecast.",
      }
    )
  return PayablesResult(flows, sorted(overdue, key=lambda o: o["due_date"]), caveats)


async def load_receivables_report(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  return await generate_ar_ledger(session, company_id, strict=True)


async def load_payables_report(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  return await generate_supplier_ledger(session, company_id, strict=True, include_invoices=True)
