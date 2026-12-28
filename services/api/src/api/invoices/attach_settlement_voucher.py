"""src/lib/invoices/attach-settlement-voucher.ts (invoicing.api.03): attach the verifikat that paid an ALREADY settled
supplier invoice as the evidence of that settlement.

A provider migration imports the general ledger through SIE and the supplier register through the provider API. An
invoice the provider reports as settled lands as 'paid' with no supplier_invoice_payments row, so the supplier invoice
page shows no paying verifikat and the kontantmetoden year-end cut-off, which reads the rows and nothing else, counts
it as a leverantörsskuld at year end. link_supplier_invoice_to_voucher RECORDS a payment and rightly refuses a paid
invoice. The rules for this other job live in one place, the attach_supplier_invoice_settlement_voucher RPC
(purchasing's, api.supplier_invoices.service). This module only:

- calls it for one pair;
- resolves a batch written the way the customer knows their data (their supplier's invoice number, the verifikat
  number from the old system) to ids, with the same never-guess resolver the registration linker uses
  (api.documents.voucher_ref_resolver), and calls it pair by pair.

The one write is the RPC's single payment row. Nothing here touches supplier_invoices or the journal.
"""

import math
from collections.abc import Mapping
from typing import Any, Literal
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.zod import compile_js_regex
from api.documents.voucher_ref_resolver import build_voucher_index, fetch_fiscal_periods, fetch_source_ref_vouchers, resolve_dated_ref
from api.money import ORE_TOLERANCE, from_double, round_ore_double, to_double
from api.supplier_invoices import service as supplier_invoices

log = structlog.get_logger("attach-settlement-voucher")

SettlementLinkOutcome = Literal[
  "attached", "would_attach", "already_linked", "invalid_input", "invoice_not_found", "invoice_ambiguous", "voucher_not_found", "refused", "error"
]

_OUTCOMES: tuple[SettlementLinkOutcome, ...] = (
  "attached",
  "would_attach",
  "already_linked",
  "invalid_input",
  "invoice_not_found",
  "invoice_ambiguous",
  "voucher_not_found",
  "refused",
  "error",
)

_ORE_TOL = to_double(ORE_TOLERANCE)

_VOUCHER_REF_RE = compile_js_regex(r"^([A-Za-z]+)\s*(\d+)$")

_MAX_SAFE_INTEGER = 2**53 - 1


def _js_trim(value: str) -> str:
  """String.prototype.trim: whitespace and line terminators, as JS defines them."""
  return value.strip(" \t\n\v\f\r                 　﻿")


async def attach_supplier_invoice_settlement_voucher(session: AsyncSession, params: Mapping[str, Any]) -> dict[str, Any]:
  """attachSupplierInvoiceSettlementVoucher: one pair through the RPC. `params`: {companyId, userId, supplierInvoiceId,
  journalEntryId, notes?, dryRun?, linkBasis? (a ScopeFreeLinkBasis: why the pair is linked, on a door no person chose it
  on)}. {ok: True, dryRun, paymentId, supplierInvoiceId, journalEntryId, paymentDate,
  amount, voucherCapacityAfter} or {ok: False, code, details?}; a database error or a malformed result is
  ATTACH_SI_SETTLEMENT_DB_ERROR, never a success."""
  basis: dict[str, Any] = {"link_basis": params["linkBasis"]} if params.get("linkBasis") else {}
  try:
    async with session.begin_nested():
      data = await supplier_invoices.attach_supplier_invoice_settlement_voucher(
        session,
        supplier_invoice_id=params["supplierInvoiceId"],
        journal_entry_id=params["journalEntryId"],
        user_id=params["userId"],
        company_id=params["companyId"],
        notes=params.get("notes"),
        dry_run=params.get("dryRun") or False,
        **basis,
      )
  except DBAPIError as error:
    message = pg_error_message(error)
    log.error(  # noqa: TRY400 (the TS logged the RPC error at error level without a stack)
      "attach_supplier_invoice_settlement_voucher RPC error",
      companyId=str(params["companyId"]),
      supplierInvoiceId=params["supplierInvoiceId"],
      journalEntryId=params["journalEntryId"],
      message=message,
    )
    return {"ok": False, "code": "ATTACH_SI_SETTLEMENT_DB_ERROR", "details": {"reason": message}}

  result = data if isinstance(data, Mapping) else None
  if result is None or not isinstance(result.get("ok"), bool):
    return {"ok": False, "code": "ATTACH_SI_SETTLEMENT_DB_ERROR", "details": {"reason": "malformed RPC result"}}
  if not result["ok"]:
    refused: dict[str, Any] = {"ok": False, "code": result.get("code")}
    if result.get("details") is not None:
      refused["details"] = result["details"]
    return refused
  return {
    "ok": True,
    "dryRun": bool(result.get("dry_run")),
    "paymentId": result.get("payment_id"),
    "supplierInvoiceId": result.get("supplier_invoice_id"),
    "journalEntryId": result.get("journal_entry_id"),
    "paymentDate": result.get("payment_date"),
    "amount": from_double(to_double(result["amount"])),
    "voucherCapacityAfter": from_double(to_double(result["voucher_capacity_after"])),
  }


def parse_source_voucher_ref(raw: Any) -> dict[str, Any] | None:
  """parseSourceVoucherRef: "V342" / "v 342" to {series: 'V', number: 342}; None when it is not a series plus a
  positive number."""
  if not isinstance(raw, str):
    return None
  match = _VOUCHER_REF_RE.search(_js_trim(raw))
  if match is None:
    return None
  number = float(match.group(2))
  if not math.isfinite(number) or number != math.floor(number) or number > _MAX_SAFE_INTEGER or number <= 0:
    return None
  return {"series": match.group(1).upper(), "number": int(number)}


def _empty_counts() -> dict[str, int]:
  return dict.fromkeys(_OUTCOMES, 0)


def _string_field(row: Any, key: str) -> str:
  value = row.get(key) if isinstance(row, Mapping) else None
  return _js_trim(value) if isinstance(value, str) else ""


async def _fetch_invoice_keys(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("""
      SELECT CAST(id AS text) AS id, supplier_invoice_number, CAST(invoice_date AS text) AS invoice_date
      FROM supplier_invoices WHERE company_id = CAST(:c AS uuid) ORDER BY id ASC
    """),
    {"c": str(company_id)},
  )
  return [dict(r) for r in rows.mappings().all()]


async def attach_settlement_vouchers_batch(session: AsyncSession, options: Mapping[str, Any]) -> dict[str, Any]:
  """attachSettlementVouchersBatch: resolve and attach a batch (`options`: {companyId, userId, links
  [{supplier_invoice_number, invoice_date?, voucher, voucher_date}], dryRun?, notes?}), pair by pair and in order (a
  batch payment's capacity is shared between the invoices that name it). {dryRun, total, counts, reports}.

  A dry run agrees with the run that follows it: the RPC judges each pair against what is stored, and a dry run stores
  nothing, so the preview keeps its own tally and refuses a second pair for one invoice, or a pair that would overrun
  a verifikat earlier pairs use up, the way the real run will."""
  company_id, user_id = options["companyId"], options["userId"]
  links = list(options["links"])
  dry_run = bool(options.get("dryRun") or False)
  notes = options.get("notes")

  invoice_rows = await _fetch_invoice_keys(session, company_id)
  voucher_rows = await fetch_source_ref_vouchers(session, company_id)
  periods = await fetch_fiscal_periods(session, company_id)

  invoices_by_number: dict[str, list[dict[str, Any]]] = {}
  for row in invoice_rows:
    number = _js_trim(row["supplier_invoice_number"]) if row["supplier_invoice_number"] is not None else ""
    if not number:
      continue
    invoices_by_number.setdefault(number, []).append(row)
  voucher_index = build_voucher_index(voucher_rows)

  planned_by_voucher: dict[str, float] = {}
  planned_invoices: set[str] = set()
  reports: list[dict[str, Any]] = []

  for index, link in enumerate(links):
    number = _string_field(link, "supplier_invoice_number")
    ref = parse_source_voucher_ref(link.get("voucher") if isinstance(link, Mapping) else None)
    voucher_date = _string_field(link, "voucher_date")
    invoice_date = _string_field(link, "invoice_date")

    if not number or ref is None or not is_iso_date_shaped(voucher_date) or (invoice_date and not is_iso_date_shaped(invoice_date)):
      if not number:
        reason = "supplier_invoice_number is missing"
      elif ref is None:
        reason = "voucher must be a series and a positive number, like V342"
      elif not is_iso_date_shaped(voucher_date):
        reason = "voucher_date must be YYYY-MM-DD"
      else:
        reason = "invoice_date must be YYYY-MM-DD"
      reports.append({"index": index, "input": link, "outcome": "invalid_input", "reason": reason})
      continue

    same_number = invoices_by_number.get(number, [])
    invoice_matches = [row for row in same_number if (row["invoice_date"] or "")[:10] == invoice_date] if invoice_date else same_number
    if len(invoice_matches) == 0:
      reports.append(
        {
          "index": index,
          "input": link,
          "outcome": "invoice_not_found",
          "reason": "no supplier invoice carries this number" + (" on this date" if invoice_date else ""),
        }
      )
      continue
    if len(invoice_matches) > 1:
      reports.append(
        {
          "index": index,
          "input": link,
          "outcome": "invoice_ambiguous",
          "reason": f"{len(invoice_matches)} supplier invoices carry this number on this date"
          if invoice_date
          else f"{len(invoice_matches)} supplier invoices carry this number: add invoice_date",
        }
      )
      continue
    supplier_invoice_id = invoice_matches[0]["id"]

    # Same resolution the registration linker uses: the date picks the fiscal year, and a ref that is missing or names
    # two verifikat there is unresolved.
    journal_entry_id = resolve_dated_ref(voucher_index, periods, {"series": ref["series"], "number": ref["number"], "date": voucher_date})
    if not journal_entry_id:
      reports.append(
        {
          "index": index,
          "input": link,
          "outcome": "voucher_not_found",
          "supplierInvoiceId": supplier_invoice_id,
          "reason": f"no single imported verifikat carries {ref['series']}{ref['number']} in the fiscal year of {voucher_date}",
        }
      )
      continue

    if dry_run and supplier_invoice_id in planned_invoices:
      reports.append(
        {
          "index": index,
          "input": link,
          "outcome": "refused",
          "code": "ATTACH_SI_SETTLEMENT_NOTHING_TO_EXPLAIN",
          "supplierInvoiceId": supplier_invoice_id,
          "journalEntryId": journal_entry_id,
          "reason": "an earlier pair in this batch already explains the whole settlement",
        }
      )
      continue

    result = await attach_supplier_invoice_settlement_voucher(
      session,
      {
        "companyId": company_id,
        "userId": user_id,
        "supplierInvoiceId": supplier_invoice_id,
        "journalEntryId": journal_entry_id,
        "notes": notes,
        "dryRun": dry_run,
      },
    )

    if not result["ok"]:
      code = result["code"]
      outcome: SettlementLinkOutcome = (
        "already_linked" if code == "ATTACH_SI_SETTLEMENT_ALREADY_LINKED" else "error" if code == "ATTACH_SI_SETTLEMENT_DB_ERROR" else "refused"
      )
      reports.append(
        {
          "index": index,
          "input": link,
          "outcome": outcome,
          "code": code,
          "details": result.get("details"),
          "supplierInvoiceId": supplier_invoice_id,
          "journalEntryId": journal_entry_id,
        }
      )
      continue

    amount = to_double(result["amount"])
    if dry_run:
      planned = planned_by_voucher.get(journal_entry_id, 0.0)
      capacity_before = round_ore_double(to_double(result["voucherCapacityAfter"]) + amount)
      if round_ore_double(planned + amount) > capacity_before + _ORE_TOL:
        reports.append(
          {
            "index": index,
            "input": link,
            "outcome": "refused",
            "code": "ATTACH_SI_SETTLEMENT_EXCEEDS_VOUCHER",
            "supplierInvoiceId": supplier_invoice_id,
            "journalEntryId": journal_entry_id,
            "reason": "earlier pairs in this batch already use the verifikat up",
            "details": {
              "unexplained": result["amount"],
              "capacity": from_double(round_ore_double(capacity_before - planned)),
              "planned_in_batch": from_double(planned),
            },
          }
        )
        continue
      planned_by_voucher[journal_entry_id] = round_ore_double(planned + amount)
      planned_invoices.add(supplier_invoice_id)

    reports.append(
      {
        "index": index,
        "input": link,
        "outcome": "would_attach" if dry_run else "attached",
        "supplierInvoiceId": supplier_invoice_id,
        "journalEntryId": journal_entry_id,
        "amount": result["amount"],
        "paymentDate": result["paymentDate"],
      }
    )

  counts = _empty_counts()
  for report in reports:
    counts[report["outcome"]] += 1
  log.info("settlement voucher batch finished", companyId=str(company_id), dryRun=dry_run, total=len(links), **counts)
  return {"dryRun": dry_run, "total": len(links), "counts": counts, "reports": reports}
