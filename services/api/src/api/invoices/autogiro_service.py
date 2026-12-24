"""src/lib/invoices/autogiro/service.ts (ported early by invoicing.api.15): Autogiro for a company, its agreement, its
mandates, and the debit files it uploads in its own bank. The report side (files from Bankgirot) is autogiro_report.py.

A debit names only the payee's bankgiro and the payer number; Bankgirot finds the account in its own register. So existing
mandates come along by linking each payer number to its customer, and nothing here ever holds a payer's account or
personnummer. Which invoices are debited is decided by invoices.autogiro_payer_number (migration
20261025084700_autogiro.sql): set on the draft from the customer's active mandate and frozen at issue, so an invoice is
debited only when it told the customer so.

Every function returns the TS's result union as a dict ({ok: True, ...} or {ok: False, code, details?}) instead of raising
for what the person can fix: the route maps `code` through error_response_from_code. A database error raises.

The writers carry the INSERT/UPDATE policies of autogiro_settings, autogiro_mandates, autogiro_files and autogiro_debits
(company_id = the caller's active company, and the caller may write), which Fortknox has no RLS for (PLAN 4.1 step 4).
"""

import hashlib
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.journal_rpc import RpcError
from api.bookkeeping.posting_rpc import require_writer
from api.bookkeeping.rows import pg_row
from api.common.db import current_db_context
from api.invoices.amount_due import invoice_amount_due
from api.invoices.autogiro_rules import debit_date_for, debit_reference, normalize_payer_number
from api.invoices.autogiro_writer import AutogiroDebit, AutogiroPayee, CancelMandate, autogiro_file, debit_section, mandate_section
from api.invoices.insert_row import insert_returning, insert_rows, update_returning
from api.invoices.matchable_statuses import OWED_INVOICE_STATUSES
from api.invoices.rows import select_one
from api.money import round_ore, to_double
from api.payment_files.service import generate_ocr_reference, validate_bankgiro_number

type Result = dict[str, Any]

AUTOGIRO_STATUS_TEXT = {
  "manual": "Registrerat i Accounted som befintligt medgivande hos Bankgirot.",
  "cancelled_here": "Makulerat i Accounted. Ladda upp makuleringsfilen i banken.",
  "withdrawn": "Återkallad i Accounted innan Bankgirot rapporterade den.",
}

_MANDATE = "id, customer_id, payer_number, status, source, payer_name, status_text, status_changed_on, created_at"

_INSERT_CHUNK = 1000


def _failure(code: str, details: dict[str, Any] | None = None) -> Result:
  return {"ok": False, "code": code, **({"details": details} if details is not None else {})}


async def _all(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
  return [pg_row(r) for r in (await session.execute(text(sql), params)).mappings().all()]


async def _require_policy(session: AsyncSession, company_id: UUID | str) -> None:
  ctx = current_db_context(session)
  if ctx is not None and ctx.user_id is not None and ctx.company_id is not None and str(ctx.company_id) != str(company_id):
    raise RpcError(f"unauthorized autogiro write for company {company_id}", "42501")
  await require_writer(session, str(company_id), "autogiro write")


# -- Settings --


async def load_autogiro_settings(session: AsyncSession, company_id: UUID | str) -> dict[str, Any] | None:
  """{ customer_number, bankgiro (digits only) }."""
  return await select_one(session, "SELECT customer_number, bankgiro FROM autogiro_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})


async def save_autogiro_settings(session: AsyncSession, company_id: UUID | str, settings_input: Mapping[str, str]) -> Result:
  await _require_policy(session, company_id)
  customer_number = "".join(settings_input["customer_number"].split())
  bankgiro = "".join(settings_input["bankgiro"].split()).replace("-", "")
  if not (customer_number.isascii() and customer_number.isdigit() and len(customer_number) <= 6):
    return _failure("AUTOGIRO_SETTINGS_INVALID", {"field": "customer_number"})
  if not (bankgiro.isascii() and bankgiro.isdigit() and len(bankgiro) in (7, 8) and validate_bankgiro_number(bankgiro)):
    return _failure("AUTOGIRO_SETTINGS_INVALID", {"field": "bankgiro"})
  settings = {"customer_number": customer_number.lstrip("0") or "0", "bankgiro": bankgiro}
  await session.execute(
    text("""
      INSERT INTO autogiro_settings (company_id, customer_number, bankgiro) VALUES (CAST(:c AS uuid), :customer_number, :bankgiro)
      ON CONFLICT (company_id) DO UPDATE SET customer_number = EXCLUDED.customer_number, bankgiro = EXCLUDED.bankgiro
    """),
    {"c": str(company_id), **settings},
  )
  return {"ok": True, "settings": settings}


def payee_of(settings: Mapping[str, Any]) -> AutogiroPayee:
  """The payee for the file writer."""
  return AutogiroPayee(customer_number=settings["customer_number"], bankgiro=settings["bankgiro"])


# -- Mandates --


async def load_mandates(session: AsyncSession, company_id: UUID | str) -> list[dict[str, Any]]:
  return await _all(session, f"SELECT {_MANDATE} FROM autogiro_mandates WHERE company_id = CAST(:c AS uuid) ORDER BY created_at, id", {"c": str(company_id)})


async def load_customer_mandates(session: AsyncSession, company_id: UUID | str, customer_id: str) -> list[dict[str, Any]]:
  """One customer's mandates, newest first (the mandates route's own query)."""
  return await _all(
    session,
    f"SELECT {_MANDATE} FROM autogiro_mandates WHERE company_id = CAST(:c AS uuid) AND customer_id = CAST(:cu AS uuid) ORDER BY created_at DESC",
    {"c": str(company_id), "cu": customer_id},
  )


async def _customer_belongs(session: AsyncSession, company_id: UUID | str, customer_id: str) -> bool:
  row = await select_one(
    session, "SELECT id FROM customers WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", {"id": customer_id, "c": str(company_id)}
  )
  return row is not None


async def _active_mandate_of(session: AsyncSession, company_id: UUID | str, customer_id: str) -> str | None:
  row = await select_one(
    session,
    "SELECT id FROM autogiro_mandates WHERE company_id = CAST(:c AS uuid) AND customer_id = CAST(:cu AS uuid) AND status = 'active'",
    {"c": str(company_id), "cu": customer_id},
  )
  return row["id"] if row else None


async def _mandate(session: AsyncSession, company_id: UUID | str, mandate_id: str) -> dict[str, Any] | None:
  return await select_one(
    session,
    f"SELECT {_MANDATE} FROM autogiro_mandates WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": mandate_id, "c": str(company_id)},
  )


async def _update_mandate(session: AsyncSession, company_id: UUID | str, mandate_id: str, values: dict[str, Any]) -> dict[str, Any]:
  [row] = await update_returning(session, "autogiro_mandates", values, {"id": mandate_id, "company_id": company_id}, _MANDATE)
  return row


async def add_existing_mandate(session: AsyncSession, company_id: UUID | str, input_: Mapping[str, str]) -> Result:
  """addExistingMandate: a mandate the customer already gave on the company's bankgiro (moved from another system),
  registered by its payer number. Bankgirot holds the account; a wrong payer number shows as a rejected debit."""
  await _require_policy(session, company_id)
  payer_number, customer_id = normalize_payer_number(input_["payer_number"]), input_["customer_id"]
  if not payer_number:
    return _failure("AUTOGIRO_PAYER_NUMBER_INVALID")
  if not await _customer_belongs(session, company_id, customer_id):
    return _failure("AUTOGIRO_CUSTOMER_NOT_FOUND")
  if await _active_mandate_of(session, company_id, customer_id):
    return _failure("AUTOGIRO_CUSTOMER_HAS_MANDATE")
  row = await select_one(
    session,
    f"SELECT {_MANDATE} FROM autogiro_mandates WHERE company_id = CAST(:c AS uuid) AND payer_number = :p",
    {"c": str(company_id), "p": payer_number},
  )
  if row and row["status"] == "active" and row["customer_id"] and row["customer_id"] != customer_id:
    return _failure("AUTOGIRO_PAYER_NUMBER_TAKEN")
  values = {"customer_id": customer_id, "status": "active", "status_text": AUTOGIRO_STATUS_TEXT["manual"], "status_changed_on": None}
  if row:
    return {"ok": True, "mandate": await _update_mandate(session, company_id, row["id"], values)}
  inserted = await insert_returning(session, "autogiro_mandates", {"company_id": company_id, "payer_number": payer_number, "source": "manual", **values})
  return {"ok": True, "mandate": _mandate_columns(inserted)}


def _mandate_columns(row: Mapping[str, Any]) -> dict[str, Any]:
  return {column: row[column] for column in _MANDATE.split(", ")}


async def link_mandate(session: AsyncSession, company_id: UUID | str, mandate_id: str, customer_id: str | None) -> Result:
  """Links a mandate to a customer, or unlinks it (None)."""
  await _require_policy(session, company_id)
  mandate = await _mandate(session, company_id, mandate_id)
  if mandate is None:
    return _failure("AUTOGIRO_MANDATE_NOT_FOUND")
  if customer_id:
    if not await _customer_belongs(session, company_id, customer_id):
      return _failure("AUTOGIRO_CUSTOMER_NOT_FOUND")
    if mandate["status"] == "active":
      other = await _active_mandate_of(session, company_id, customer_id)
      if other and other != mandate_id:
        return _failure("AUTOGIRO_CUSTOMER_HAS_MANDATE")
  return {"ok": True, "mandate": await _update_mandate(session, company_id, mandate_id, {"customer_id": customer_id})}


async def _store_file(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, kind: str, filename: str, content: str, summary: Any) -> Result:
  row = await insert_returning(
    session,
    "autogiro_files",
    {
      "company_id": company_id,
      "direction": "to_bankgirot",
      "kind": kind,
      "filename": filename,
      "file_hash": hashlib.sha256(content.encode()).hexdigest(),
      "content": content,
      "summary": summary,
      "created_by": user_id,
    },
  )
  return {"id": row["id"], "filename": filename}


async def cancel_mandate(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, mandate_id: str, today: str) -> Result:
  """Cancels a mandate: debiting stops at once, and the file that tells Bankgirot (TK03, payer number only) is stored for
  download. The customer's drafts drop Autogiro with it (the mandate trigger)."""
  await _require_policy(session, company_id)
  settings = await load_autogiro_settings(session, company_id)
  if settings is None:
    return _failure("AUTOGIRO_SETTINGS_MISSING")
  mandate = await _mandate(session, company_id, mandate_id)
  if mandate is None:
    return _failure("AUTOGIRO_MANDATE_NOT_FOUND")
  if mandate["status"] in ("cancelled", "rejected"):
    return _failure("AUTOGIRO_MANDATE_NOT_ACTIVE")
  payer_number = mandate["payer_number"]
  content = autogiro_file([mandate_section(payee_of(settings), today, [CancelMandate(payer_number)])])
  file = await _store_file(
    session,
    company_id,
    user_id,
    "mandates",
    f"autogiro-makulering-{payer_number}-{today}.txt",
    content,
    {"cancelled": 1, "payer_number": payer_number},
  )
  updated = await _update_mandate(
    session, company_id, mandate_id, {"status": "cancelled", "status_text": AUTOGIRO_STATUS_TEXT["cancelled_here"], "status_changed_on": today}
  )
  return {"ok": True, "mandate": updated, "file": file}


# -- Invoices to debit --


async def load_due_autogiro_invoices(
  session: AsyncSession, company_id: UUID | str, today: str, only_invoice_ids: Sequence[str] | None = None
) -> list[dict[str, Any]]:
  """Every issued invoice that announced Autogiro and still asks for money, not already in a live debit: what the next file
  can take, each with its payment day and amount, or why it cannot go in now (`blocker`)."""
  params: dict[str, Any] = {"c": str(company_id), "owed": list(OWED_INVOICE_STATUSES)}
  only = ""
  if only_invoice_ids is not None:
    only, params["ids"] = "AND i.id = ANY(CAST(:ids AS uuid[]))", list(only_invoice_ids)
  invoices = await _all(
    session,
    f"""
      SELECT i.id, i.invoice_number, i.invoice_date, i.due_date, i.status, i.document_type, i.credited_invoice_id, i.total, i.currency, i.ore_rounding,
             i.deduction_total, i.paid_amount, i.remaining_amount, i.autogiro_payer_number, i.customer_id, cu.name AS customer_name,
             (SELECT min(CAST(d.sent_at AT TIME ZONE 'UTC' AS date)) FROM invoice_deliveries d
               WHERE d.company_id = i.company_id AND d.invoice_id = i.id AND d.sent_at IS NOT NULL) AS first_sent,
             (SELECT m.id FROM autogiro_mandates m
               WHERE m.company_id = i.company_id AND m.payer_number = i.autogiro_payer_number AND m.status = 'active') AS mandate_id
        FROM invoices i LEFT JOIN customers cu ON cu.id = i.customer_id
       WHERE i.company_id = CAST(:c AS uuid) AND i.autogiro_payer_number IS NOT NULL AND i.status = ANY(:owed) {only}
         AND NOT EXISTS (SELECT 1 FROM autogiro_debits b
                          WHERE b.company_id = i.company_id AND b.invoice_id = i.id AND b.status IN ('sent', 'debited'))
       ORDER BY i.due_date, i.id
    """,
    params,
  )
  if not invoices:
    return []
  company = await select_one(session, "SELECT ore_rounding FROM company_settings WHERE company_id = CAST(:c AS uuid)", {"c": str(company_id)})

  out: list[dict[str, Any]] = []
  for invoice in invoices:
    # The day the invoice went out: its first delivery, else its invoice date.
    notice_date = invoice["first_sent"] or invoice["invoice_date"]
    amount = round_ore(invoice_amount_due(invoice, company))
    reference = debit_reference(generate_ocr_reference(invoice["invoice_number"])) if invoice["invoice_number"] else None
    blocker = None
    if not invoice["mandate_id"]:
      blocker = "mandate_not_active"
    elif amount <= 0:
      blocker = "nothing_to_pay"
    elif not reference:
      blocker = "reference_unusable"
    out.append(
      {
        "invoice_id": invoice["id"],
        "invoice_number": invoice["invoice_number"],
        "customer_id": invoice["customer_id"],
        "customer_name": invoice["customer_name"],
        "payer_number": invoice["autogiro_payer_number"],
        "mandate_id": invoice["mandate_id"],
        "due_date": invoice["due_date"],
        "notice_date": notice_date,
        "debit_date": debit_date_for(due_date=invoice["due_date"], notice_date=notice_date, today=today),
        "amount": amount,
        "reference": reference,
        "blocker": blocker,
      }
    )
  return out


async def create_debit_file(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any]) -> Result:
  """createDebitFile: writes the debit file for the chosen invoices (`invoice_ids`, or every debitable one): one TK82 per
  invoice on its payment day, stored for download, each debit recorded as sent. An invoice that cannot go in is reported, not
  written. The TS wrote the debits first and undid them by hand when the file failed; one savepoint holds both here."""
  await _require_policy(session, company_id)
  today: str = input_["today"]
  settings = await load_autogiro_settings(session, company_id)
  if settings is None:
    return _failure("AUTOGIRO_SETTINGS_MISSING")
  due = await load_due_autogiro_invoices(session, company_id, today, input_.get("invoice_ids"))
  ready = [d for d in due if d["blocker"] is None]
  skipped = [d for d in due if d["blocker"] is not None]
  if not ready:
    return _failure("AUTOGIRO_NOTHING_TO_DEBIT", {"skipped": len(skipped)})

  content = autogiro_file(
    [debit_section(payee_of(settings), today, [AutogiroDebit(d["debit_date"], d["payer_number"], d["amount"], d["reference"]) for d in ready])]
  )
  total = round_ore(sum((d["amount"] for d in ready), Decimal(0)))
  dates = sorted(d["debit_date"] for d in ready)
  summary = {"debits": len(ready), "total": to_double(total), "first_date": dates[0], "last_date": dates[-1]}
  try:
    async with session.begin_nested():
      file = await _store_file(session, company_id, user_id, "debits", f"autogiro-betalningar-{today}.txt", content, summary)
      columns = ("invoice_id", "mandate_id", "payer_number", "amount", "debit_date", "reference")
      rows = [{"company_id": company_id, "file_id": file["id"], "status": "sent", **{c: d[c] for c in columns}} for d in ready]
      for start in range(0, len(rows), _INSERT_CHUNK):
        await insert_rows(session, "autogiro_debits", rows[start : start + _INSERT_CHUNK])
  except IntegrityError as e:
    # autogiro_debits_one_live_per_invoice: another request put the invoice in a file a moment ago.
    if getattr(e.orig, "sqlstate", None) == "23505":
      return _failure("AUTOGIRO_DEBIT_ALREADY_LIVE")
    raise
  return {"ok": True, "file": file, "debits": len(ready), "total": total, "skipped": skipped}


async def withdraw_debit_file(session: AsyncSession, company_id: UUID | str, file_id: str) -> Result:
  """Withdraws a debit file Bankgirot has not reported on: its debits become cancelled, so the invoices can go into a new
  file. It does not stop a file already uploaded in the bank; the page says so."""
  await _require_policy(session, company_id)
  params = {"id": file_id, "c": str(company_id)}
  file = await select_one(session, "SELECT kind, direction FROM autogiro_files WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)", params)
  if file is None or file["kind"] != "debits" or file["direction"] != "to_bankgirot":
    return _failure("AUTOGIRO_FILE_NOT_FOUND")
  debits = await _all(session, "SELECT status FROM autogiro_debits WHERE company_id = CAST(:c AS uuid) AND file_id = CAST(:id AS uuid)", params)
  if any(d["status"] not in ("sent", "cancelled") for d in debits):
    return _failure("AUTOGIRO_FILE_ALREADY_REPORTED")
  cancelled = await update_returning(
    session,
    "autogiro_debits",
    {"status": "cancelled", "status_text": AUTOGIRO_STATUS_TEXT["withdrawn"]},
    {"company_id": company_id, "file_id": file_id, "status": "sent"},
    "id",
  )
  return {"ok": True, "cancelled": len(cancelled)}


async def load_stored_file(session: AsyncSession, company_id: UUID | str, file_id: str) -> Result:
  """A stored file's text, for download."""
  row = await select_one(
    session,
    "SELECT filename, content FROM autogiro_files WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
    {"id": file_id, "c": str(company_id)},
  )
  if row is None:
    return _failure("AUTOGIRO_FILE_NOT_FOUND")
  if row["content"] is None:
    return _failure("AUTOGIRO_FILE_NOT_STORED")
  return {"ok": True, "filename": row["filename"] if row["filename"] is not None else "autogiro.txt", "content": row["content"]}


# -- The page --


async def load_autogiro_overview(session: AsyncSession, company_id: UUID | str, today: str) -> dict[str, Any]:
  """Everything the Autogiro page shows: { settings, mandates, due, debits, files }, the latest 200 debits and 50 files."""
  params = {"c": str(company_id)}
  return {
    "settings": await load_autogiro_settings(session, company_id),
    "mandates": await _all(
      session,
      """
        SELECT m.id, m.customer_id, m.payer_number, m.status, m.source, m.payer_name, m.status_text, m.status_changed_on, m.created_at,
               cu.name AS customer_name
          FROM autogiro_mandates m LEFT JOIN customers cu ON cu.id = m.customer_id AND cu.company_id = m.company_id
         WHERE m.company_id = CAST(:c AS uuid) ORDER BY m.created_at, m.id
      """,
      params,
    ),
    "due": await load_due_autogiro_invoices(session, company_id, today),
    "debits": await _all(
      session,
      """
        SELECT b.id, b.invoice_id, b.payer_number, b.amount, b.debit_date, b.reference, b.status, b.status_text, b.status_date, b.file_id,
               i.invoice_number, cu.name AS customer_name
          FROM autogiro_debits b LEFT JOIN invoices i ON i.id = b.invoice_id LEFT JOIN customers cu ON cu.id = i.customer_id
         WHERE b.company_id = CAST(:c AS uuid) ORDER BY b.debit_date DESC, b.id LIMIT 200
      """,
      params,
    ),
    "files": await _all(
      session,
      """
        SELECT id, direction, kind, filename, summary, created_at, content IS NOT NULL AS stored
          FROM autogiro_files WHERE company_id = CAST(:c AS uuid) ORDER BY created_at DESC LIMIT 50
      """,
      params,
    ),
  }
