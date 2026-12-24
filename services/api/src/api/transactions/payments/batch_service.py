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

The file takes the form the paying bank accepts: ISO 20022 pain.001, or Bankgirot's LB file for a bank that takes no pain.001
(Svea Bank, crm#1424). The company's bank decides it, never the caller.

A resolved debtor is the stored debtor_snapshot: `{name, org_number, iban, bic, bankgiro, city}`, where `bankgiro` (the company's
bankgiro digits) is a debit account only where the debtor's bank takes one, and the sender of an LB file. A Swedbank debtor also
has `swedbank_signer_id` and `swedbank_corporate_pay_id`, a Nordea one `nordea_signer_id` and `nordea_agreement_id`, always both;
absent for every other bank, so their snapshots keep their shape.
"""

import hashlib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

import structlog
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message, sqlstate
from api.auth.dates import js_date_parse
from api.cash_accounts.bic import bic_bank_part
from api.cash_accounts.swedbank import swedbank_iso2_pays_payee
from api.common.composition.payment_attest_gate import PAYMENT_ATTEST_GATE
from api.common.dates import today_iso_stockholm
from api.common.invariants.org_number import org_number_key
from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.companies.branding_config import get_branding
from api.companies.org_number import effective_org_number
from api.money import from_double, round_ore_double, sum_ore, to_double
from api.payment_files import service as luhn
from api.salary.payment.bank_account import SVEA_BANK_BICS
from api.supplier_invoices import service as supplier_invoices_service
from api.transactions.payments.batch_eligibility import evaluate_invoice_for_batch, iso_day
from api.transactions.payments.bg_lb import generate_supplier_bg_lb
from api.transactions.payments.initiating_party import resolve_bank_file_ids
from api.transactions.payments.order_status import OPEN_PAYMENT_ORDER_CANDIDATE_STATUSES, is_open_payment_order
from api.transactions.payments.pain001_supplier import generate_supplier_pain001
from api.transactions.payments.payee_alerts import hold_for, load_payee_holds
from api.transactions.payments.paying_account import paying_account_summary, resolve_paying_account
from api.transactions.payments.supplier_payee import format_payee_label

log = structlog.get_logger("payments/batch-service")

_ORE_TOLERANCE = 0.005
_NON_DIGIT = js_re(r"\D")
_UUID = js_re(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))

# INVOICE_SELECT: the invoice facts and the embedded supplier (null when it does not resolve).
_INVOICE_SQL = text("""
  SELECT si.id::text AS id, si.supplier_id::text AS invoice_supplier_id, si.status, si.approved_at, si.due_date, si.remaining_amount,
         si.currency, si.is_credit_note, si.auto_debit, si.payment_reference, si.supplier_invoice_number, si.payee_bankgiro,
         si.payee_plusgiro, si.payee_clearing, si.payee_account, si.payee_iban,
         s.id::text AS supplier_id, s.name AS supplier_name, s.city AS supplier_city, s.bankgiro AS supplier_bankgiro,
         s.plusgiro AS supplier_plusgiro, s.bank_account AS supplier_bank_account,
         s.clearing_number AS supplier_clearing_number, s.account_number AS supplier_account_number,
         s.iban AS supplier_iban
  FROM supplier_invoices si
  LEFT JOIN suppliers s ON s.id = si.supplier_id AND s.company_id = :c
  WHERE si.company_id = :c AND si.id = ANY(:ids)
""").bindparams(_IDS)

# The company_settings columns the pain.001 debtor is resolved from.
_DEBTOR_SETTINGS_SQL = text("""
  SELECT company_name, org_number, city, iban, bic, bankgiro, swedbank_signer_id, swedbank_corporate_pay_id, nordea_signer_id, nordea_agreement_id
  FROM company_settings WHERE company_id = :c
""")

_OPEN_ORDERS_SQL = text("""
  SELECT supplier_invoice_id::text AS supplier_invoice_id, status, supplier_invoice_payment_id FROM payment_orders
  WHERE company_id = :c AND supplier_invoice_id = ANY(:ids) AND status = ANY(:statuses)
""").bindparams(_IDS)

_SUPPLIER_KEYS = ("id", "name", "city", "bankgiro", "plusgiro", "bank_account", "clearing_number", "account_number", "iban")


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
    invoice["supplier_id"] = invoice.pop("invoice_supplier_id")
    invoice["supplier"] = None if row["supplier_id"] is None else {k: row[f"supplier_{k}"] for k in _SUPPLIER_KEYS}
    out.append(invoice)
  return out


async def _load_batch_payee_holds(session: AsyncSession, company_id: UUID | str, rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
  """What holds each invoice back on the account it states (payee_alerts): the same derivation the bank payment preparation
  uses, so the file and the bank refuse the same invoices."""
  cards = {row["supplier_id"]: row["supplier"] for row in rows if row["supplier"] is not None}
  return await load_payee_holds(session, company_id, rows, cards)


# Banks whose file upload takes Bankgirot's LB file and no pain.001. Svea Bank answers a pain.001 upload with "Content is
# neither BgLon or LbFile" (crm#1424).
_LB_FILE_BICS = SVEA_BANK_BICS

type SupplierPaymentBatchFormat = Literal["pain001", "bg_lb"]


def batch_file_format(bic: str) -> SupplierPaymentBatchFormat:
  """The file form the debtor's bank takes."""
  return "bg_lb" if bic_bank_part(bic) in _LB_FILE_BICS else "pain001"


def resolution_format(resolution: Mapping[str, Any]) -> SupplierPaymentBatchFormat:
  """The form a file for this debtor (resolve_file_debtor's answer) takes, also when its resolution stopped at the bankgiro an LB
  file needs."""
  if resolution["ok"]:
    return resolution["format"]
  return "bg_lb" if resolution["missing"] == "bankgiro" else "pain001"


def pays_through_swedbank_iso2(resolution: Mapping[str, Any]) -> bool:
  """Whether a new file for this debtor takes Swedbank's ISO 2.0 form: a Swedbank debtor with both ids, or one that lacks them
  (it can get no other form; resolve_swedbank_file_ids). Such a file pays to bank accounts only (swedbank_iso2_pays_payee,
  crm#1156)."""
  if not resolution["ok"]:
    return resolution["missing"] == "swedbank_ids"
  debtor = resolution["debtor"]
  return bool(debtor.get("swedbank_signer_id") and debtor.get("swedbank_corporate_pay_id"))


# Why an invoice is left out because the debtor's Swedbank ISO 2.0 agreement does not pay to its payee.
SWEDBANK_ISO2_GIRO_PAYEE = "swedbank_iso2_giro_payee"

# Why an invoice is left out of an LB file: it pays to a bank account, which an LB file reaches only through an
# utbetalningsnummer kept per supplier (TK40), not built here. Every batch line so far paid a bankgiro or PlusGiro number.
LB_BANK_ACCOUNT_PAYEE = "lb_bank_account_payee"


def _payee_outside_file(resolution: Mapping[str, Any], payee_type: str) -> str | None:
  """Why the file this debtor's bank takes cannot carry the payee, or None when it can."""
  if pays_through_swedbank_iso2(resolution) and not swedbank_iso2_pays_payee(payee_type):
    return SWEDBANK_ISO2_GIRO_PAYEE
  if resolution_format(resolution) == "bg_lb" and payee_type == "bank_account":
    return LB_BANK_ACCOUNT_PAYEE
  return None


async def resolve_batch_debtor(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  """The paying company (pain.001 debtor): `{"ok": True, "debtor"}`, or `{"ok": False, "missing", "account"?}`, the company
  setting a payment file cannot be made without. iban and bic: the paying account (paying_account, returned as `account`) has no
  IBAN, or its bank cannot be named. org_number. swedbank_ids: the debtor's bank is Swedbank and its SignerID or Corporate Pay
  agreement id is missing; nordea_signer_id and nordea_agreement_id: the debtor's bank is Nordea and its Signer ID, or else its
  CCM agreement id, is missing. Both banks refuse a file without them (initiating_party).

  The account is the one the salary file pays from too: the primary bank account, with its IBAN and a BIC saved or derived, never
  the customer-invoice IBAN (crm#1483). The org number is required: InitgPty must carry an OrgId (Swedbank Validex PFH_002). The
  bankgiro rides along when valid so bankgiro payees can be debited BGNR-to-BGNR where the debtor's bank takes that."""
  company = (await session.execute(text("SELECT name, org_number FROM companies WHERE id = :c"), {"c": company_id})).mappings().one_or_none()
  settings = (await session.execute(_DEBTOR_SETTINGS_SQL, {"c": company_id})).mappings().one_or_none()
  s: Mapping[str, Any] = settings or {}
  c: Mapping[str, Any] = company or {}

  paying = await resolve_paying_account(session, company_id, log, settings=settings)
  if not paying["ok"]:
    return {"ok": False, "missing": paying["missing"], "account": paying_account_summary(paying["account"])}
  iban, bic = paying["account"]["iban"], paying["account"]["bic"]

  org_number = org_number_key(effective_org_number(s.get("org_number"), c.get("org_number")))
  if not org_number:
    return {"ok": False, "missing": "org_number"}

  file_ids = resolve_bank_file_ids(bic, settings)
  if not file_ids["ok"]:
    return {"ok": False, "missing": file_ids["missing"]}
  ids = file_ids["ids"]

  bankgiro_raw = s.get("bankgiro") or ""
  debtor = {
    "name": s.get("company_name") or c.get("name") or "",
    "org_number": org_number,
    "iban": iban,
    "bic": bic,
    "bankgiro": _NON_DIGIT.sub("", bankgiro_raw) if luhn.validate_bankgiro_number(bankgiro_raw) else None,
    "city": _trimmed(s.get("city")) or None,
  }
  if ids["swedbank"]:
    debtor |= {"swedbank_signer_id": ids["swedbank"]["signer_id"], "swedbank_corporate_pay_id": ids["swedbank"]["corporate_pay_id"]}
  if ids["nordea_signer_id"] and ids["nordea_agreement_id"]:
    debtor |= {"nordea_signer_id": ids["nordea_signer_id"], "nordea_agreement_id": ids["nordea_agreement_id"]}
  return {"ok": True, "debtor": debtor}


async def resolve_file_debtor(session: AsyncSession, company_id: UUID | str) -> dict[str, Any]:
  """The debtor of a supplier payment file and the form its bank takes: resolve_batch_debtor's answer with `format`. An LB file is
  sent from the company's bankgiro, so a debtor whose bank takes only that file has no file without one (`missing` 'bankgiro').
  The tax payment file reads resolve_batch_debtor alone: its form is the person's choice."""
  resolution = await resolve_batch_debtor(session, company_id)
  if not resolution["ok"]:
    return resolution
  format_ = batch_file_format(resolution["debtor"]["bic"])
  if format_ == "bg_lb" and not resolution["debtor"]["bankgiro"]:
    return {"ok": False, "missing": "bankgiro"}
  return {**resolution, "format": format_}


async def _company_attests_for(session: AsyncSession, company_id: UUID | str, rows: Sequence[Mapping[str, Any]]) -> bool:
  """Whether the company attests supplier invoices at all (the attest gate: only faktureringsmetoden with the attest policy on has
  an attest step, crm#1141). Asked only when one of the rows lacks attest: for attested rows the answer changes nothing, since it
  decides only the unattested warning (batch_eligibility)."""
  if all(row["approved_at"] for row in rows):
    return True
  return await PAYMENT_ATTEST_GATE.attests_supplier_invoices(session, company_id)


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


async def load_invoices_in_bank_payment(session: AsyncSession, company_id: UUID | str, invoice_ids: Sequence[str]) -> set[str]:
  """Invoices a bank payment order still covers: a file must not pay them too. The database refuses such an item as well
  (refuse_batch_item_for_invoice_in_payment); reading it here turns that into a named exclusion instead of a failed create. Fails
  closed, like load_active_batch_map."""
  if not invoice_ids:
    return set()
  rows = await session.execute(_OPEN_ORDERS_SQL, {"c": company_id, "ids": list(invoice_ids), "statuses": list(OPEN_PAYMENT_ORDER_CANDIDATE_STATUSES)})
  return {row["supplier_invoice_id"] for row in rows.mappings() if is_open_payment_order(row)}


async def preview_supplier_payment_batch(session: AsyncSession, company_id: UUID | str, input_: Mapping[str, Any]) -> dict[str, Any]:
  """`{"format", "eligible": [BatchPreviewLine], "excluded": [{id, reason}], "total", "debtor_ok", "debtor_missing"?,
  "debtor_account"?}`: `format` the file form the company's bank takes, `debtor_account` the paying account that lacks the IBAN or
  BIC."""
  # Swedish calendar date, not UTC: between 00:00 and 01:59 Swedish summer time a UTC slice is still yesterday, and
  # "pay today" would produce an execution date the bank rejects as passed.
  today = today_iso_stockholm()
  ids = list(input_["ids"])

  invoices = await _load_invoices(session, company_id, ids)
  active_batch_id_by_invoice = await load_active_batch_map(session, company_id)
  debtor_resolution = await resolve_file_debtor(session, company_id)
  in_bank_payment = await load_invoices_in_bank_payment(session, company_id, ids)
  attest_blocked = await PAYMENT_ATTEST_GATE.blocked_invoice_ids(session, company_id, ids)
  payee_holds = await _load_batch_payee_holds(session, company_id, invoices)
  options = {
    "today": today,
    "active_batch_id_by_invoice": active_batch_id_by_invoice,
    "attest_blocked": attest_blocked,
    "company_attests": await _company_attests_for(session, company_id, invoices),
  }

  by_id = {row["id"]: row for row in invoices}
  eligible: list[dict[str, Any]] = []
  excluded: list[dict[str, Any]] = []

  for id_ in ids:
    invoice = by_id.get(id_)
    if invoice is None or invoice["supplier"] is None:
      excluded.append({"id": id_, "reason": "payee_missing" if invoice is not None else "not_found"})
      continue
    if id_ in in_bank_payment:
      excluded.append({"id": id_, "reason": "in_bank_payment"})
      continue
    evaluation = evaluate_invoice_for_batch({**invoice, "payee_hold": hold_for(payee_holds, id_)}, invoice["supplier"], options)
    if not evaluation["eligible"]:
      excluded.append({"id": id_, "reason": evaluation["reason"]})
      continue
    # Left out, not refused: the payees the bank's file form carries still make a file.
    outside = _payee_outside_file(debtor_resolution, evaluation["payee"]["type"])
    if outside:
      excluded.append({"id": id_, "reason": outside})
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
    "format": resolution_format(debtor_resolution),
    "eligible": eligible,
    "excluded": excluded,
    "total": sum_ore([line["amount"] for line in eligible]),
    "debtor_ok": debtor_resolution["ok"],
  }
  if not debtor_resolution["ok"]:
    preview["debtor_missing"] = debtor_resolution["missing"]
    if debtor_resolution.get("account"):
      preview["debtor_account"] = debtor_resolution["account"]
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

  `input_` is the CreateBatchInput: `items` ([{supplier_invoice_id, amount?, payment_date?}]),
  `confirm_already_batched?` and `expected_payees?` ([{supplier_invoice_id, payee_fingerprint, amount}]: when present,
  every pinned line must still pay the same payee and amount, or the whole create is refused with payee_changed; the
  dashboard never sends it, its preview and create are seconds apart).

  Answers `{"ok": True, "plan": {format, debtor, items, warnings, total_amount}}` (warnings parallel to items) or a CreateBatchResult
  failure `{"ok": False, "code", "details" | "missing" (with "account" for an IBAN or BIC)}`."""
  today = today_iso_stockholm()
  items: list[Mapping[str, Any]] = list(input_["items"])
  ids = [item["supplier_invoice_id"] for item in items]

  debtor_resolution = await resolve_file_debtor(session, company_id)
  if not debtor_resolution["ok"]:
    refusal = {"ok": False, "code": "debtor_incomplete", "missing": debtor_resolution["missing"]}
    return refusal | ({"account": debtor_resolution["account"]} if debtor_resolution.get("account") else {})
  debtor = debtor_resolution["debtor"]

  invoices = await _load_invoices(session, company_id, ids)
  active_batch_id_by_invoice = await load_active_batch_map(session, company_id)
  in_bank_payment = await load_invoices_in_bank_payment(session, company_id, ids)
  attest_blocked = await PAYMENT_ATTEST_GATE.blocked_invoice_ids(session, company_id, ids)
  payee_holds = await _load_batch_payee_holds(session, company_id, invoices)
  options = {
    "today": today,
    "active_batch_id_by_invoice": active_batch_id_by_invoice,
    "attest_blocked": attest_blocked,
    "company_attests": await _company_attests_for(session, company_id, invoices),
  }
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
    if invoice["id"] in in_bank_payment:
      ineligible.append({"id": invoice["id"], "reason": "in_bank_payment"})
      continue
    evaluation = evaluate_invoice_for_batch({**invoice, "payee_hold": hold_for(payee_holds, invoice["id"])}, invoice["supplier"], options)
    if not evaluation["eligible"]:
      ineligible.append({"id": invoice["id"], "reason": evaluation["reason"]})
      continue
    # Swedbank refuses a bankgiro or plusgiro payee in an ISO 2.0 file (crm#1156), and an LB file here pays no bank account; the
    # preview leaves such a line out, a create naming it is refused like any other ineligible line.
    outside = _payee_outside_file(debtor_resolution, evaluation["payee"]["type"])
    if outside:
      ineligible.append({"id": invoice["id"], "reason": outside})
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
    "plan": {
      "format": debtor_resolution["format"],
      "debtor": debtor,
      "items": item_rows,
      "warnings": item_warnings,
      "total_amount": sum_ore([row["amount"] for row in item_rows]),
    },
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
        planned["plan"]["format"],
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
  return file["content"].encode("latin-1" if file["charset"] == "iso-8859-1" else "utf-8")


def render_supplier_payment_batch_file(batch: Mapping[str, Any], items: Sequence[Mapping[str, Any]]) -> dict[str, str]:
  """The payment file of a stored batch, `{"content", "content_type", "filename", "charset"}` ('utf-8' or 'iso-8859-1': how
  `content` is written to bytes for the bank). Deterministic: same rows, same bytes, on every call."""
  if batch["format"] == "bg_lb":
    return _render_bg_lb_file(batch, items)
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

  content = generate_supplier_pain001(
    supplier_pain001_debtor(batch["debtor_snapshot"]), payments, {"message_id": batch["msg_id"], "created_at": batch["created_at"]}
  )
  return {
    "content": content,
    "content_type": "application/xml; charset=utf-8",
    "filename": supplier_payment_batch_filename(batch),
    "charset": "utf-8",
  }


def supplier_pain001_debtor(debtor: Mapping[str, Any]) -> dict[str, Any]:
  """The pain.001 debtor of a resolved debtor or a stored snapshot, for the batch file and the tax payment file alike, so a
  bank-assigned id stored in the snapshot always reaches the file. Only a Swedbank batch made since 2026-10-11 has both Swedbank
  ids, only a Nordea batch made since crm#1530 the Signer ID, and only one made since 2026-11-02 the CCM agreement id; an older
  snapshot regenerates exactly as it was first downloaded."""
  signer_id, corporate_pay_id = debtor.get("swedbank_signer_id"), debtor.get("swedbank_corporate_pay_id")
  return {
    "name": debtor["name"],
    "org_number": debtor["org_number"],
    "iban": debtor["iban"],
    "bic": debtor["bic"],
    "bankgiro": debtor.get("bankgiro"),
    "city": debtor.get("city"),
    "swedbank": {"signer_id": signer_id, "corporate_pay_id": corporate_pay_id} if signer_id and corporate_pay_id else None,
    "nordea_signer_id": debtor.get("nordea_signer_id") or None,
    "nordea_agreement_id": debtor.get("nordea_agreement_id") or None,
  }


def _instant(created_at: Any) -> datetime:
  """`new Date(created_at)`: a stored timestamp, or the ISO text PostgREST sends."""
  if isinstance(created_at, datetime):
    return created_at
  ms = js_date_parse(str(created_at))
  if ms is None:
    raise ValueError("Invalid time value")
  return datetime.fromtimestamp(ms / 1000, UTC)


def _render_bg_lb_file(batch: Mapping[str, Any], items: Sequence[Mapping[str, Any]]) -> dict[str, str]:
  """The LB file of a stored batch: one TK14 or TK54 per line, sent from the company's bankgiro. Written the day the batch was
  created (Swedish calendar day), so every download is byte-identical."""
  sender = batch["debtor_snapshot"].get("bankgiro")
  if not sender:
    raise ValueError("LB-filen saknar avsändarens bankgironummer")
  payments: list[dict[str, Any]] = []
  for item in items:
    if item["payee_type"] == "bank_account":
      raise ValueError("LB-filen betalar inte till bankkonton")
    if item["payee_type"] == "bankgiro":
      payee = {"type": "bankgiro", "bankgiro": item.get("payee_bankgiro") or ""}
    else:
      payee = {"type": "plusgiro", "plusgiro": item.get("payee_plusgiro") or ""}
    payments.append(
      {
        "payee": payee,
        "reference": item["reference"],
        "amount": item["amount"],
        "payment_date": iso_day(item["payment_date"]),
        "payee_name": item["payee_name"],
      }
    )
  return {
    "content": generate_supplier_bg_lb(sender, payments, write_date=today_iso_stockholm(_instant(batch["created_at"]))),
    "content_type": "text/plain; charset=iso-8859-1",
    "filename": supplier_payment_batch_filename(batch),
    "charset": "iso-8859-1",
  }


def supplier_payment_batch_filename(batch: Mapping[str, Any]) -> str:
  """The download filename of a batch's file: betalfil_<yyyymmdd>_<first 8 of the id>, .xml for pain.001 and .txt for an
  LB file."""
  date_part = _created_day(batch["created_at"]).replace("-", "")
  short_id = str(batch["id"]).replace("-", "")[:8]
  return f"betalfil_{date_part}_{short_id}.{'txt' if batch["format"] == "bg_lb" else 'xml'}"
