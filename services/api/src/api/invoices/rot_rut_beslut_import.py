"""Import of Skatteverkets beslutsfil for rot/rut (port of src/lib/invoices/rot-rut-beslut-import.ts, ported early by
invoicing.api.02; the apply_rot_rut_beslut RPC is ported in here).

Records godkänt belopp per ärende on the matching payout request so the settle flow can book the actual utbetalning
(including partial approvals) without the user re-typing SKV's numbers.

Matching is deterministic, never fuzzy:
  - request: by a previously stored skv_referensnummer (idempotent re-import), else by exact name (NamnPaBegaran
    round-trips through SKV's file unchanged). Ambiguity is an error, not a guess.
  - ärende -> item: by fakturanummer against the invoice number, else by the buyer's personnummer. Exactly one
    candidate or the beslut errors.

A beslut applies all-or-nothing; different beslut in the same file are independent. Settlement is NOT booked here.
"""

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message, pg_row
from api.common.db import current_db_context
from api.salary import service as salary_service

_SETTLE_HINT = "POST /api/rot-rut/payout-requests/{request_id}/settle bokför utbetalningen när den landat på banken."
_NON_DIGITS = re.compile(r"\D")


class _ApplyRefused(Exception):
  """A RAISE inside apply_rot_rut_beslut: its message, as PostgREST's error.message carried it."""


def _normalize_org_number(raw: str) -> str:
  """An org number in SKV's 12-digit form (16-prefixed)."""
  digits = _NON_DIGITS.sub("", raw)
  return f"16{digits}" if len(digits) == 10 else digits


async def _apply_rot_rut_beslut(session: AsyncSession, request_id: str, items: Any, decided_total: Any, skv_referensnummer: str, new_status: str) -> None:
  """apply_rot_rut_beslut: the per-item decided amounts and the request header in one transaction.

  SECURITY INVOKER under the payout tables' own-company RLS: a signed-in caller sees only requests of companies it is
  a member of (user_company_ids(), which leaves out archived companies), so another company's request reads as not
  found. A session without an acting user
  is the trusted server path."""
  if not isinstance(items, list):
    raise _ApplyRefused("apply_rot_rut_beslut: p_items must be a jsonb array")
  ctx = current_db_context(session)
  caller = None if ctx is None or ctx.user_id is None else str(ctx.user_id)
  visible = """EXISTS (SELECT 1 FROM rot_rut_payout_requests AS r WHERE r.id = CAST(:r AS uuid)
    AND (CAST(:u AS uuid) IS NULL OR r.company_id IN (
      SELECT m.company_id FROM company_members AS m JOIN companies AS c ON c.id = m.company_id
       WHERE m.user_id = CAST(:u AS uuid) AND c.archived_at IS NULL)))"""
  for item in items:
    if item.get("item_id") is None or item.get("decided_amount") is None:
      raise _ApplyRefused("apply_rot_rut_beslut: every item needs item_id and decided_amount")
    updated = (
      await session.execute(
        text(f"""
          UPDATE rot_rut_payout_request_items SET decided_amount = :a
           WHERE id = CAST(:id AS uuid) AND request_id = CAST(:r AS uuid) AND {visible} RETURNING id
        """),
        {"a": Decimal(item["decided_amount"]), "id": item["item_id"], "r": request_id, "u": caller},
      )
    ).first()
    if updated is None:
      raise _ApplyRefused(f"apply_rot_rut_beslut: item {item['item_id']} not found on request {request_id}")
  updated = (
    await session.execute(
      text(f"""
        UPDATE rot_rut_payout_requests SET decided_total = :t, decided_at = now(), skv_referensnummer = :ref, status = :s
         WHERE id = CAST(:r AS uuid) AND {visible} RETURNING id
      """),
      {"t": Decimal(decided_total), "ref": skv_referensnummer, "s": new_status, "r": request_id, "u": caller},
    )
  ).first()
  if updated is None:
    raise _ApplyRefused(f"apply_rot_rut_beslut: request {request_id} not found")


async def import_rot_rut_beslut_file(session: AsyncSession, company_id: Any, file: Mapping[str, Any]) -> dict[str, Any]:
  """{ok: true, results, imported, already_imported, errors} or {ok: false, code}."""
  # Hard company check: a beslutsfil for another utförare must never touch this company's requests.
  try:
    async with session.begin_nested():
      org_number = (
        await session.execute(text("SELECT org_number FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": str(company_id)})
      ).scalar_one_or_none()
  except DBAPIError:
    return {"ok": False, "code": "ROT_RUT_FILE_CREATE_FAILED"}
  if not org_number or _normalize_org_number(org_number) != _normalize_org_number(file["utforare"]):
    return {"ok": False, "code": "ROT_RUT_BESLUT_WRONG_COMPANY"}

  try:
    async with session.begin_nested():
      requests = [
        pg_row(r)
        for r in (
          await session.execute(
            text("""
              SELECT id, name, status, requested_total, decided_total, decided_at, skv_referensnummer
                FROM rot_rut_payout_requests WHERE company_id = CAST(:c AS uuid)
            """),
            {"c": str(company_id)},
          )
        )
        .mappings()
        .all()
      ]
  except DBAPIError:
    return {"ok": False, "code": "ROT_RUT_FILE_CREATE_FAILED"}

  results = [await _apply_beslut(session, requests, beslut) for beslut in file["beslut"]]
  return {
    "ok": True,
    "results": results,
    "imported": sum(1 for r in results if r["status"] == "imported"),
    "already_imported": sum(1 for r in results if r["status"] == "already_imported"),
    "errors": sum(1 for r in results if r["status"] == "error"),
  }


def _decrypted_digits(encrypted: str | None) -> str | None:
  if not encrypted:
    return None
  try:
    return _NON_DIGITS.sub("", salary_service.decrypt_personnummer(encrypted))
  except Exception:
    return None


async def _apply_beslut(session: AsyncSession, all_requests: list[dict[str, Any]], beslut: Mapping[str, Any]) -> dict[str, Any]:
  base = {"namn": beslut["namn"], "referensnummer": beslut["referensnummer"]}

  # 1. The request. Referensnummer wins (set by a previous import of the same beslut); name matching only considers
  #    undecided, active requests without a stored referensnummer.
  by_ref = [r for r in all_requests if r["skv_referensnummer"] == beslut["referensnummer"]]
  request = by_ref[0] if by_ref else None
  if request is not None and request.get("decided_at"):
    return {**base, "status": "already_imported", "request_id": request["id"]}

  if request is None:
    by_name = [r for r in all_requests if r["name"] == beslut["namn"] and r["skv_referensnummer"] is None and r["status"] in ("generated", "submitted")]
    if not by_name:
      return {**base, "status": "error", "error": f'Ingen aktiv begäran med namnet "{beslut["namn"]}" hittades.'}
    if len(by_name) > 1:
      return {**base, "status": "error", "error": f'Flera begäran har namnet "{beslut["namn"]}": beslutet kan inte matchas entydigt.'}
    request = by_name[0]
    if request.get("decided_at"):
      return {**base, "status": "already_imported", "request_id": request["id"]}

  # 2. The request's items with the invoice keys used for matching.
  try:
    async with session.begin_nested():
      item_rows = (
        (
          await session.execute(
            text("""
              SELECT it.id, it.invoice_id, it.requested_amount, i.invoice_number, i.deduction_personnummer_encrypted
                FROM rot_rut_payout_request_items it LEFT JOIN invoices i ON i.id = it.invoice_id
               WHERE it.request_id = CAST(:r AS uuid)
            """),
            {"r": request["id"]},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    return {**base, "status": "error", "request_id": request["id"], "error": pg_error_message(e)}
  items = [
    {
      "id": str(row["id"]),
      "invoice_number": str(row["invoice_number"]) if row["invoice_number"] is not None else None,
      "personnummer": _decrypted_digits(row["deduction_personnummer_encrypted"]),
    }
    for row in item_rows
  ]

  # 3. Every ärende to exactly one item (all-or-nothing per beslut).
  consumed: set[str] = set()
  matches: list[dict[str, Any]] = []
  for arende in beslut["arenden"]:
    available = [i for i in items if i["id"] not in consumed]
    fakturanummer = arende.get("fakturanummer")
    candidates = [i for i in available if i["invoice_number"] == fakturanummer] if fakturanummer else []
    if len(candidates) != 1:
      candidates = [i for i in available if i["personnummer"] == arende["personnummer"]]
    if len(candidates) != 1:
      faktura = f", faktura {fakturanummer}" if fakturanummer else ""
      matched = "ingen" if not candidates else "flera"
      error = f"Ärendet (personnummer ...{arende['personnummer'][-4:]}{faktura}) matchar {matched} fakturor i begäran. Inget har importerats."
      return {**base, "status": "error", "request_id": request["id"], "error": error}
    consumed.add(candidates[0]["id"])
    matches.append({"item_id": candidates[0]["id"], "decided_amount": arende["godkantBelopp"]})

  # 4. Apply atomically. A beslut proves the file was submitted; 0 kr on every ärende is an avslag.
  decided_total = sum(m["decided_amount"] for m in matches)
  rejected = decided_total == 0
  new_status = "rejected" if rejected else ("submitted" if request["status"] == "generated" else request["status"])
  try:
    async with session.begin_nested():
      await _apply_rot_rut_beslut(session, request["id"], matches, decided_total, beslut["referensnummer"], new_status)
  except _ApplyRefused as e:
    return {**base, "status": "error", "request_id": request["id"], "error": str(e)}
  except DBAPIError as e:
    return {**base, "status": "error", "request_id": request["id"], "error": pg_error_message(e)}

  # Keep the shared in-memory list in sync: a later beslut in the same file must see this request as decided.
  request["skv_referensnummer"] = beslut["referensnummer"]
  request["decided_at"] = datetime.now(UTC).isoformat()
  request["decided_total"] = decided_total
  request["status"] = new_status

  outcome = {
    **base,
    "status": "imported",
    "request_id": request["id"],
    "decided_total": decided_total,
    "items_updated": len(matches),
    "rejected": rejected,
  }
  if not rejected:
    outcome["next"] = _SETTLE_HINT.replace("{request_id}", request["id"])
  return outcome
