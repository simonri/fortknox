"""Supplier payment batch orchestration: preview, create, render (port of src/lib/payments/batch-service.ts).

A batch is an immutable snapshot of payment instructions. Preview and create share evaluate_invoice_for_batch so
nothing can be created that the preview would not have shown; create re-reads and re-evaluates every invoice so a row
that changed since the preview (settled meanwhile, supplier edited) is rejected rather than paid on stale terms.

The write itself is one transactional RPC (create_supplier_payment_batch, purchasing's): it locks the selected
invoices, re-checks active batches inside the transaction, and inserts header + items atomically, so two concurrent
creates can never both land an active batch for the same invoice and a header can never outlive its items (#1503).

The file is rendered deterministically from the stored batch + item rows alone: msg_id and created_at are fixed at
creation, so every download of a batch is byte-identical and bank-side duplicate detection (keyed on MsgId) works.
Generating or downloading a file books nothing and settles nothing.
"""

import hashlib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import structlog
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message, sqlstate
from api.bookkeeping.engine import get_swedish_local_date
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.companies.branding_config import get_branding
from api.money import from_double, round_ore_double, sum_ore, to_double
from api.payment_files import service as luhn
from api.salary import service as bank_account
from api.supplier_invoices import service as supplier_invoices_service
from api.transactions.payments.batch_eligibility import evaluate_invoice_for_batch, iso_day
from api.transactions.payments.pain001_supplier import generate_supplier_pain001
from api.transactions.payments.supplier_payee import format_payee_label

log = structlog.get_logger("payments/batch-service")

_ORE_TOLERANCE = 0.005
_WS = js_re(r"\s")
_NON_DIGIT = js_re(r"\D")
_UUID = js_re(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))

# INVOICE_SELECT: the invoice facts and the embedded supplier (null when it does not resolve).
_INVOICE_SQL = text("""
  SELECT si.id::text AS id, si.status, si.approved_at, si.due_date, si.remaining_amount, si.currency, si.is_credit_note,
         si.payment_reference, si.supplier_invoice_number,
         s.id::text AS supplier_id, s.name AS supplier_name, s.city AS supplier_city, s.bankgiro AS supplier_bankgiro,
         s.plusgiro AS supplier_plusgiro, s.bank_account AS supplier_bank_account,
         s.clearing_number AS supplier_clearing_number, s.account_number AS supplier_account_number
  FROM supplier_invoices si
  LEFT JOIN suppliers s ON s.id = si.supplier_id AND s.company_id = :c
  WHERE si.company_id = :c AND si.id = ANY(:ids)
""").bindparams(_IDS)

_SUPPLIER_KEYS = ("id", "name", "city", "bankgiro", "plusgiro", "bank_account", "clearing_number", "account_number")


def _trimmed(value: Any) -> str:
  """`value?.trim()` as text ('' for null)."""
  return js_trim(value) if isinstance(value, str) else ""


async def _load_invoices(session: AsyncSession, company_id: UUID | str, ids: Sequence[str]) -> list[dict[str, Any]]:
  """The invoice rows with their supplier, as `.in('id', ids)` read them: an id that is not a uuid fails the whole
  PostgREST query, and the TS read the failed query's null data as no rows."""
  if not ids or any(not isinstance(i, str) or _UUID.search(i) is None for i in ids):
    return []
  rows = (await session.execute(_INVOICE_SQL, {"c": company_id, "ids": list(ids)})).mappings().all()
  out: list[dict[str, Any]] = []
  for row in rows:
    invoice = {k: v for k, v in row.items() if not k.startswith("supplier_") or k == "supplier_invoice_number"}
    invoice["supplier"] = None if row["supplier_id"] is None else {k: row[f"supplier_{k}"] for k in _SUPPLIER_KEYS}
    out.append(invoice)
  return out


async def resolve_batch_debtor(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  """The paying company (pain.001 debtor) from settings: `{"ok": True, "debtor"}` or `{"ok": False, "missing": "iban"
  | "bic" | "org_number"}`.

  Mirrors the salary pain001 route: saved BIC first, then derivation from the clearing number or bank name the company
  already entered, so most users only ever fill in the IBAN. The org number is required: InitgPty must carry an OrgId
  (Swedbank Validex PFH_002). The bankgiro rides along when valid so bankgiro payees can be debited BGNR-to-BGNR."""
  company = (await session.execute(text("SELECT name, org_number FROM companies WHERE id = :c"), {"c": company_id})).mappings().one_or_none()
  settings = (
    (
      await session.execute(
        text("SELECT company_name, org_number, city, iban, bic, bankgiro, clearing_number, bank_name FROM company_settings WHERE company_id = :c"),
        {"c": company_id},
      )
    )
    .mappings()
    .one_or_none()
  )
  s: Mapping[str, Any] = settings or {}
  c: Mapping[str, Any] = company or {}

  iban = _WS.sub("", s.get("iban") or "").upper()
  if not iban:
    return {"ok": False, "missing": "iban"}

  bic = (
    _trimmed(s.get("bic"))
    or bank_account.lookup_bic_by_clearing(bank_account.normalize_bank_number(s.get("clearing_number")))
    or bank_account.lookup_bic_by_bank_name(s.get("bank_name"))
  )
  if not bic:
    return {"ok": False, "missing": "bic"}

  # Settings first: it is the maintained value; companies.org_number is the write-once onboarding snapshot and may be
  # empty.
  org_number = _trimmed(s.get("org_number")) or _trimmed(c.get("org_number")) or ""
  if not _NON_DIGIT.sub("", org_number):
    return {"ok": False, "missing": "org_number"}

  bankgiro_raw = s.get("bankgiro") or ""
  bankgiro = _NON_DIGIT.sub("", bankgiro_raw) if luhn.validate_bankgiro_number(bankgiro_raw) else None

  return {
    "ok": True,
    "debtor": {
      "name": s.get("company_name") or c.get("name") or "",
      "org_number": org_number,
      "iban": iban,
      "bic": bic,
      "bankgiro": bankgiro,
      "city": _trimmed(s.get("city")) or None,
    },
  }


async def load_active_batch_map(session: AsyncSession, company_id: UUID | str) -> dict[str, str]:
  """invoice id -> id of the active (created) batch it already sits in.

  Fails CLOSED: a lookup error raises to the caller, because treating it as "no active batches" would silently
  disable the duplicate-batch guard and let a second payable file be created without confirm_already_batched."""
  rows = (
    await session.execute(
      text("""
        SELECT i.supplier_invoice_id::text AS supplier_invoice_id, b.id::text AS batch_id
        FROM supplier_payment_batch_items i
        JOIN supplier_payment_batches b ON b.id = i.batch_id AND b.company_id = :c
        WHERE i.company_id = :c AND b.status = 'created'
      """),
      {"c": company_id},
    )
  ).all()
  out: dict[str, str] = {}
  for invoice_id, batch_id in rows:
    out.setdefault(invoice_id, batch_id)
  return out


async def preview_supplier_payment_batch(session: AsyncSession, company_id: UUID | str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """`{"eligible": [BatchPreviewLine], "excluded": [{id, reason}], "total", "debtor_ok", "debtor_missing"?}`."""
  # Swedish calendar date, not UTC: between 00:00 and 01:59 Swedish summer time a UTC slice is still yesterday, and
  # "pay today" would produce an execution date the bank rejects as passed.
  today = get_swedish_local_date()
  ids = list(input_["ids"])

  invoices = await _load_invoices(session, company_id, ids)
  active_batch_id_by_invoice = await load_active_batch_map(session, company_id)
  debtor_resolution = await resolve_batch_debtor(session, company_id)

  by_id = {row["id"]: row for row in invoices}
  eligible: list[dict[str, Any]] = []
  excluded: list[dict[str, Any]] = []

  for id_ in ids:
    invoice = by_id.get(id_)
    if invoice is None or invoice["supplier"] is None:
      excluded.append({"id": id_, "reason": "payee_missing" if invoice is not None else "not_found"})
      continue
    evaluation = evaluate_invoice_for_batch(invoice, invoice["supplier"], {"today": today, "active_batch_id_by_invoice": active_batch_id_by_invoice})
    if not evaluation["eligible"]:
      excluded.append({"id": id_, "reason": evaluation["reason"]})
      continue
    eligible.append(
      {
        "id": id_,
        "supplier_name": invoice["supplier"]["name"],
        "invoice_number": invoice["supplier_invoice_number"],
        "amount": evaluation["defaults"]["amount"],
        "payment_date": evaluation["defaults"]["payment_date"],
        "payee": {"type": evaluation["payee"]["type"], "label": format_payee_label(evaluation["payee"])},
        "reference": evaluation["reference"],
        "warnings": evaluation["warnings"],
        "active_batch_id": evaluation["active_batch_id"],
      }
    )

  preview: dict[str, Any] = {
    "eligible": eligible,
    "excluded": excluded,
    "total": sum_ore([line["amount"] for line in eligible]),
    "debtor_ok": debtor_resolution["ok"],
  }
  if not debtor_resolution["ok"]:
    preview["debtor_missing"] = debtor_resolution["missing"]
  return preview


def payee_fingerprint(payee: Mapping[str, str]) -> str:
  """Exact identity of a payee as a lowercase hex SHA-256 over its type and canonical digits. Equal fingerprints mean
  the same bankgiro, plusgiro or clearing + account number; any edit to the supplier's payment details changes it.

  What a line was expected to pay is pinned with it when a create is staged for approval (MCP) or copied from a dry run
  (v1): a fingerprint, never the account itself, because a Swedish personkonto number IS the owner's personnummer and
  staged params are stored and shown verbatim."""
  if payee["type"] == "bankgiro":
    canonical = f"bankgiro:{payee['bankgiro']}"
  elif payee["type"] == "plusgiro":
    canonical = f"plusgiro:{payee['plusgiro']}"
  else:
    canonical = f"bank_account:{payee['clearing']}:{payee['account']}"
  return hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).hexdigest()


async def plan_supplier_payment_batch(session: AsyncSession, company_id: UUID | str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """Everything create checks, and nothing it writes: resolve the debtor, re-read and re-evaluate every invoice, and
  build the item rows. Reads only, so it is also the dry run (an MCP stage, ?dry_run=true); no batch id or MsgId is
  minted here.

  `input_` is the CreateBatchInput: `format` ('pain001'), `items` ([{supplier_invoice_id, amount?, payment_date?}]),
  `confirm_already_batched?` and `expected_payees?` ([{supplier_invoice_id, payee_fingerprint, amount}]: when present,
  every pinned line must still pay the same payee and amount, or the whole create is refused with payee_changed; the
  dashboard never sends it, its preview and create are seconds apart).

  Answers `{"ok": True, "plan": {debtor, items, warnings, total_amount}}` or a CreateBatchResult failure `{"ok":
  False, "code", "details" | "missing"}`."""
  today = get_swedish_local_date()
  items: list[Mapping[str, Any]] = list(input_["items"])
  ids = [item["supplier_invoice_id"] for item in items]

  debtor_resolution = await resolve_batch_debtor(session, company_id)
  if not debtor_resolution["ok"]:
    return {"ok": False, "code": "debtor_incomplete", "missing": debtor_resolution["missing"]}
  debtor = debtor_resolution["debtor"]

  invoices = await _load_invoices(session, company_id, ids)
  active_batch_id_by_invoice = await load_active_batch_map(session, company_id)
  by_id = {row["id"]: row for row in invoices}

  ineligible: list[dict[str, Any]] = []
  excessive: list[dict[str, Any]] = []
  invalid_amount: list[dict[str, Any]] = []
  already_batched: list[dict[str, Any]] = []
  payee_changed: list[dict[str, Any]] = []
  pins = {pin["supplier_invoice_id"]: pin for pin in (input_.get("expected_payees") or [])}
  item_rows: list[dict[str, Any]] = []
  item_warnings: list[list[str]] = []

  for item in items:
    invoice = by_id.get(item["supplier_invoice_id"])
    if invoice is None or invoice["supplier"] is None:
      ineligible.append({"id": item["supplier_invoice_id"], "reason": "payee_missing" if invoice is not None else "not_found"})
      continue
    evaluation = evaluate_invoice_for_batch(invoice, invoice["supplier"], {"today": today, "active_batch_id_by_invoice": active_batch_id_by_invoice})
    if not evaluation["eligible"]:
      ineligible.append({"id": invoice["id"], "reason": evaluation["reason"]})
      continue
    if evaluation["active_batch_id"] and not input_.get("confirm_already_batched"):
      already_batched.append({"id": invoice["id"], "batch_id": evaluation["active_batch_id"]})
      continue

    if "amount" in item:
      amount = round_ore_double(to_double(item["amount"] if item["amount"] is not None else 0))
    else:
      amount = to_double(evaluation["defaults"]["amount"])
    if amount <= 0:
      invalid_amount.append({"id": invoice["id"]})
      continue
    if amount > to_double(invoice["remaining_amount"]) + _ORE_TOLERANCE:
      excessive.append({"id": invoice["id"]})
      continue

    # A payment date in the past is normalized to today: banks reject passed execution dates, and "pay now" is what
    # an overdue due date means.
    requested = item.get("payment_date")
    requested_date = iso_day(requested) if requested is not None else evaluation["defaults"]["payment_date"]
    payment_date = requested_date if requested_date > today else today

    payee = evaluation["payee"]

    # A line staged for approval pays exactly what the approver saw: a supplier whose payment details (or remaining
    # amount) changed since is refused, never silently paid to the new account.
    pin = pins.get(invoice["id"])
    if pin is not None:
      changed: list[str] = []
      if pin["payee_fingerprint"] != payee_fingerprint(payee):
        changed.append("payee")
      if abs(round_ore_double(to_double(pin["amount"])) - amount) > _ORE_TOLERANCE:
        changed.append("amount")
      if changed:
        payee_changed.append({"id": invoice["id"], "supplier_name": invoice["supplier"]["name"], "changed": changed})
        continue

    city = _trimmed(invoice["supplier"]["city"])
    item_rows.append(
      {
        "company_id": str(company_id),
        "supplier_invoice_id": invoice["id"],
        "amount": from_double(amount),
        "payment_date": payment_date,
        "payee_type": payee["type"],
        "payee_bankgiro": payee["bankgiro"] if payee["type"] == "bankgiro" else None,
        "payee_plusgiro": payee["plusgiro"] if payee["type"] == "plusgiro" else None,
        "payee_clearing": payee["clearing"] if payee["type"] == "bank_account" else None,
        "payee_account": payee["account"] if payee["type"] == "bank_account" else None,
        "payee_name": invoice["supplier"]["name"],
        "payee_city": city or None,
        "reference_type": evaluation["reference"]["type"],
        "reference": evaluation["reference"]["value"],
      }
    )
    item_warnings.append(evaluation["warnings"])

  if ineligible:
    return {"ok": False, "code": "ineligible", "details": ineligible}
  if invalid_amount:
    return {"ok": False, "code": "invalid_amount", "details": invalid_amount}
  if excessive:
    return {"ok": False, "code": "amount_exceeds_remaining", "details": excessive}
  if payee_changed:
    return {"ok": False, "code": "payee_changed", "details": payee_changed}
  if already_batched:
    return {"ok": False, "code": "already_batched", "details": already_batched}
  if not item_rows:
    return {"ok": False, "code": "create_failed"}

  return {
    "ok": True,
    "plan": {"debtor": debtor, "items": item_rows, "warnings": item_warnings, "total_amount": sum_ore([row["amount"] for row in item_rows])},
  }


def batch_msg_id(org_number: str, batch_id: str) -> str:
  """`${appName.toUpperCase()}-${orgDigits}-B${first 8 of the id, upper}`, cut to Max35Text."""
  org_digits = _NON_DIGIT.sub("", org_number)
  return f"{get_branding().app_name.upper()}-{org_digits}-B{batch_id.replace('-', '')[:8].upper()}"[:35]


def _json_ready(row: Mapping[str, Any]) -> dict[str, Any]:
  """An item row as the RPC's p_items element: company_id dropped (it rides in p_company_id), amount kept as Decimal."""
  return {k: v for k, v in row.items() if k != "company_id"}


async def create_supplier_payment_batch(session: AsyncSession, company_id: UUID | str, user_id: UUID | str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """Plan, then write through the create_supplier_payment_batch RPC: `{"ok": True, "batch"}` or a CreateBatchResult
  failure."""
  planned = await plan_supplier_payment_batch(session, company_id, input_)
  if not planned["ok"]:
    return planned
  debtor = planned["plan"]["debtor"]
  item_rows = planned["plan"]["items"]

  # The id is minted here (not by the DB default) because msg_id derives from it and both must land in the same
  # transaction.
  batch_id = str(uuid4())
  msg_id = batch_msg_id(debtor["org_number"], batch_id)

  # The RPC is the authority: it locks the invoices, re-runs the active-batch check inside the transaction (the
  # load_active_batch_map pass above is the friendly fast path, not the guarantee), and writes header + items
  # atomically. company_id rides in p_company_id, so it is stripped from the item rows. Domain refusals come back as
  # {ok: false, code}; constraint violations and the tenant guard raise.
  try:
    async with session.begin_nested():
      result = await supplier_invoices_service.create_supplier_payment_batch(
        session,
        company_id,
        batch_id,
        # The request no longer names a format (lib/api/schemas.ts at the f55bc8614 pin): pain.001, the one format this
        # port writes, until banking brings batchFileFormat (the bank decides) to the pin.
        input_.get("format", "pain001"),
        msg_id,
        debtor,
        [_json_ready(row) for row in item_rows],
        bool(input_.get("confirm_already_batched", False)),
        user_id,
      )
  except DBAPIError as error:
    # The client only ever sees create_failed. What tells the RPC's tenant guard (42501), a constraint violation and
    # a missing function right after a deploy apart is the SQLSTATE plus the message, so those two go to the log
    # (#2060). The driver's detail ("Failing row contains (...)", "Key (...)=(...)") and hint are never logged, so
    # payee and account data cannot reach a log line through them; debtor_snapshot and the item rows are not logged
    # either. company_id, batch_id and the item count make the line greppable.
    log.error(  # noqa: TRY400 -- no traceback: the driver error's detail quotes row data (payee, account)
      "create_supplier_payment_batch RPC failed",
      companyId=str(company_id),
      batchId=batch_id,
      itemCount=len(item_rows),
      rpcError={"code": sqlstate(error), "message": db_message(error)},
    )
    return {"ok": False, "code": "create_failed"}

  if not result:
    log.error("create_supplier_payment_batch RPC returned no payload", companyId=str(company_id), batchId=batch_id, itemCount=len(item_rows))
    return {"ok": False, "code": "create_failed"}
  if not result.get("ok"):
    code = result.get("code")
    if code in ("already_batched", "amount_exceeds_remaining", "ineligible"):
      return {"ok": False, "code": code, "details": result.get("details")}
    # An RPC refusal code with no client mapping (a code added in SQL without this switch learning it, or the RPC's
    # own payload-shape refusals) must stay visible rather than vanish behind create_failed.
    log.error(
      "create_supplier_payment_batch RPC refused with an unmapped code",
      companyId=str(company_id),
      batchId=batch_id,
      itemCount=len(item_rows),
      rpcCode=code,
      rpcDetails=result.get("details"),
    )
    return {"ok": False, "code": "create_failed"}

  return {"ok": True, "batch": result["batch"]}


def _created_day(created_at: Any) -> str:
  """`created_at.slice(0, 10)` of the timestamp PostgREST sends (UTC)."""
  if isinstance(created_at, datetime):
    moment = created_at if created_at.tzinfo is not None else created_at.replace(tzinfo=UTC)
    return moment.astimezone(UTC).date().isoformat()
  return str(created_at)[:10]


def batch_file_bytes(file: Mapping[str, Any]) -> bytes:
  """The file's bytes as the bank takes them: UTF-8 for pain.001, ISO 8859-1 for an LB file."""
  return file["content"].encode("latin-1" if file.get("charset") == "iso-8859-1" else "utf-8")


def render_supplier_payment_batch_file(batch: Mapping[str, Any], items: Sequence[Mapping[str, Any]]) -> dict[str, str]:
  """The payment file of a stored batch, `{"content", "content_type", "filename"}`. Deterministic: same rows, same
  bytes, on every call."""
  if batch["format"] != "pain001":
    raise ValueError(f"Filformatet stöds inte: {batch['format']}")

  payments: list[dict[str, Any]] = []
  for item in items:
    if item["payee_type"] == "bankgiro":
      payee = {"type": "bankgiro", "bankgiro": item.get("payee_bankgiro") or ""}
    elif item["payee_type"] == "plusgiro":
      payee = {"type": "plusgiro", "plusgiro": item.get("payee_plusgiro") or ""}
    else:
      payee = {"type": "bank_account", "clearing": item.get("payee_clearing") or "", "account": item.get("payee_account") or ""}
    payments.append(
      {
        "payee": payee,
        "payee_name": item["payee_name"],
        "payee_city": item.get("payee_city"),
        "amount": item["amount"],
        "payment_date": iso_day(item["payment_date"]),
        "reference": {"type": item["reference_type"], "value": item["reference"]},
      }
    )

  debtor = batch["debtor_snapshot"]
  content = generate_supplier_pain001(
    {
      "name": debtor["name"],
      "org_number": debtor["org_number"],
      "iban": debtor["iban"],
      "bic": debtor["bic"],
      "bankgiro": debtor.get("bankgiro"),
      "city": debtor.get("city"),
    },
    payments,
    {"message_id": batch["msg_id"], "created_at": batch["created_at"]},
  )
  return {"content": content, "content_type": "application/xml; charset=utf-8", "filename": supplier_payment_batch_filename(batch)}


def supplier_payment_batch_filename(batch: Mapping[str, Any]) -> str:
  """The download filename of a batch's file: betalfil_<yyyymmdd>_<first 8 of the id>.xml."""
  date_part = _created_day(batch["created_at"]).replace("-", "")
  short_id = str(batch["id"]).replace("-", "")[:8]
  return f"betalfil_{date_part}_{short_id}.xml"
