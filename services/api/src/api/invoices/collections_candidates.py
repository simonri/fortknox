"""Port of src/lib/collections/candidates.ts: overdue invoices that could go to the collections provider, for the agent read
collections.candidates.list and the daily batch (collections_autopilot). The same eligibility as the dialog, without two things
only the handover itself does: the bank check (one bank query per invoice; it runs at handover and refuses there) and the
personnummer reveal (a consumer's age is checked at handover).
"""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.dates import today_iso_stockholm
from api.invoices.collections_eligibility import Eligibility, evaluate_eligibility
from api.invoices.collections_readiness import (
  HANDOVER_CUSTOMER_COLUMNS,
  HANDOVER_INVOICE_COLUMNS,
  delivery_evidence,
  is_closed_paid,
  load_company_ore_rounding,
  reminder_response_of,
  to_handover_customer,
)
from api.invoices.collections_rows import Row, read_rows
from api.invoices.overdue import OWED_INVOICES_SQL

CANDIDATE_SCAN_LIMIT = 200


class CandidateScanRow(TypedDict):
  """One overdue invoice with the facts its answer rests on."""

  # {invoice_id, invoice_number, customer_id, customer_name, due_date, overdue_days, claim_amount, remaining_amount, eligible,
  # blocks (codes), needs_attestation (only a person in the web UI can hand it over)}
  candidate: dict[str, Any]
  invoice: Row
  eligibility: Eligibility
  # The invoice's open case, if any: {id, stage, submission_status}.
  openCase: Row | None
  # The invoice came from another system (a provider migration).
  imported: bool
  # customers.collections_excluded: "Skicka aldrig till inkasso".
  customerExcluded: bool


async def list_collection_candidates(
  session: AsyncSession,
  *,
  company_id: Any,
  connection: Mapping[str, Any],
  features: Mapping[str, Any] | None,
  include_ineligible: bool = False,
  now: datetime | None = None,
) -> list[dict[str, Any]]:
  """The company's overdue invoices the handover checks pass, and with include_ineligible the ones they stop, each with its
  `blocks`."""
  rows = await scan_collection_candidates(session, company_id, connection=connection, features=features, now=now)
  return [row["candidate"] for row in rows if row["candidate"]["eligible"] or include_ineligible]


def _group(rows: Sequence[Row], key: str) -> defaultdict[str, list[Row]]:
  grouped: defaultdict[str, list[Row]] = defaultdict(list)
  for row in rows:
    grouped[row[key]].append(row)
  return grouped


async def scan_collection_candidates(
  session: AsyncSession,
  company_id: Any,
  *,
  connection: Mapping[str, Any],
  features: Mapping[str, Any] | None,
  now: datetime | None = None,
  due_on_or_before: str | None = None,
) -> list[CandidateScanRow]:
  """Every owed invoice past its due date (oldest first, at most CANDIDATE_SCAN_LIMIT), or due on or before `due_on_or_before`,
  each with its eligibility."""
  today = today_iso_stockholm(now or datetime.now(UTC))
  company = str(company_id)
  invoices = await read_rows(
    session,
    f"""SELECT {HANDOVER_INVOICE_COLUMNS} FROM invoices
        WHERE company_id = CAST(:c AS uuid) AND {OWED_INVOICES_SQL} AND due_date < CAST(CAST(:today AS text) AS date)
          AND due_date <= CAST(CAST(:latest AS text) AS date)
        ORDER BY due_date LIMIT :n""",
    c=company,
    today=today,
    latest=due_on_or_before or today,
    n=CANDIDATE_SCAN_LIMIT,
  )
  if not invoices:
    return []
  ids = [i["id"] for i in invoices]

  async def of_the_invoices(columns: str, table: str, key: str = "invoice_id", extra: str = "") -> list[Row]:
    sql = f"SELECT {columns} FROM {table} WHERE company_id = CAST(:c AS uuid) AND {key} = ANY(CAST(:ids AS uuid[])) {extra}"
    return await read_rows(session, sql, c=company, ids=ids)

  ore_rounding = await load_company_ore_rounding(session, company_id)
  customers = {
    c["id"]: c
    for c in await read_rows(
      session,
      f"SELECT {HANDOVER_CUSTOMER_COLUMNS} FROM customers WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))",
      c=company,
      ids=list({i["customer_id"] for i in invoices if i["customer_id"]}),
    )
  }
  cases = await of_the_invoices("id, invoice_id, stage, is_open, submission_status, created_at", "collection_cases", extra="ORDER BY created_at DESC")
  open_cases = _group([c for c in cases if c["is_open"]], "invoice_id")
  # The latest registered case per invoice: one the provider closed as paid blocks a second handover until the collected payment
  # is booked.
  registered = _group([c for c in cases if c["submission_status"] == "registered"], "invoice_id")
  credit_rows = await of_the_invoices("credited_invoice_id, status", "invoices", "credited_invoice_id", "AND status <> 'cancelled'")
  credit_notes = _group(credit_rows, "credited_invoice_id")
  emails = _group(await of_the_invoices("invoice_id, status, provider_status", "invoice_deliveries"), "invoice_id")
  peppol = _group(await of_the_invoices("invoice_id, status", "peppol_deliveries"), "invoice_id")
  migrated = {m["target_id"] for m in await of_the_invoices("target_id", "migration_source_records", "target_id", "AND resource = 'salesInvoices'")}
  reminders = _group(await of_the_invoices("invoice_id, response_type", "invoice_reminders", extra="AND response_type IS NOT NULL"), "invoice_id")

  out: list[CandidateScanRow] = []
  for invoice in invoices:
    invoice_id = invoice["id"]
    customer_row = customers.get(invoice["customer_id"])
    open_case = next(iter(open_cases[invoice_id]), None)
    eligibility = evaluate_eligibility(
      {
        "invoice": invoice,
        "customer": to_handover_customer(customer_row, {"status": "none"}),
        "today": today,
        "companyOreRounding": ore_rounding,
        "connection": connection,
        "features": features,
        "openCase": open_case,
        "latestCaseClosedPaid": is_closed_paid(next(iter(registered[invoice_id]), None)),
        "creditNotes": credit_notes[invoice_id],
        "delivery": delivery_evidence(emails[invoice_id], peppol[invoice_id]),
        "imported": invoice_id in migrated,
        "reminderResponse": reminder_response_of(r["response_type"] for r in reminders[invoice_id]),
      }
    )
    out.append(
      {
        "candidate": {
          "invoice_id": invoice_id,
          "invoice_number": invoice["invoice_number"],
          "customer_id": invoice["customer_id"],
          "customer_name": customer_row["name"] if customer_row else None,
          "due_date": invoice["due_date"],
          "overdue_days": eligibility["overdueDays"],
          "claim_amount": eligibility["claim"]["amount"],
          "remaining_amount": eligibility["claim"]["remaining"],
          "eligible": eligibility["eligible"],
          "blocks": [b["code"] for b in eligibility["blocks"]],
          "needs_attestation": eligibility["deliveryAttestation"] is not None or eligibility["responseAttestation"] is not None,
        },
        "invoice": invoice,
        "eligibility": eligibility,
        "openCase": {k: open_case[k] for k in ("id", "stage", "submission_status")} if open_case else None,
        "imported": invoice_id in migrated,
        "customerExcluded": customer_row is not None and customer_row["collections_excluded"] is True,
      }
    )
  return out
