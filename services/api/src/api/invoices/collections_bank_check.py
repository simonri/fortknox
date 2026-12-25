"""Port of src/lib/collections/bank-check.ts: "may this invoice already be paid?" Run when the handover dialog opens and again
inside the commit, and before every escalation the company approves (start, approve_step, confirm_not_paid).

- Candidates: inbound bank rows the books have not explained, dated from the invoice date to today, that could be this invoice's
  payment: the printed OCR or the invoice number in the reference or text (any amount), the customer's name with an amount up to
  what is left to pay (partial payments count), or the matcher's own hint. A candidate the user marked "not a payment of this
  invoice" is listed but does not block.
- Freshness: the bank account the invoice tells the customer to pay to is connected and was synced within the last 24 hours. Bank
  sync runs hourly and syncs each connection once per 23 hours, so 24 hours is the longest a healthy connection goes unsynced.

Outcome: candidates (blocks until each is booked or dismissed), else stale or no_bank (the web dialog asks a person to attest;
the batch and the API refuse), else pass.
"""

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.invariants.reference_number import description_mentions_reference, normalize_ocr_reference
from api.common.js_error import js_slice
from api.common.observability.redact import iso_string
from api.invoices.collections_rows import Row, read_row, read_rows
from api.invoices.invoice_matching import customer_name_matches
from api.invoices.ocr_keys import distinctive_reference_keys, invoice_reference_keys
from api.money import round_ore

BANK_FRESHNESS_HOURS = 24
# Öresavrundning: a customer may pay the rounded amount, up to one krona above what is left.
_NAME_MATCH_TOLERANCE = 1

type BankCheckOutcome = Literal["pass", "candidates", "stale", "no_bank"]
type BankFreshness = Literal["fresh", "stale", "no_bank"]
type BankCandidateReason = Literal["hint", "reference", "name"]

CANDIDATE_COLUMNS = "id, date, amount, description, original_description, merchant_name, reference, potential_invoice_id"


def classify_bank_candidates(
  rows: Sequence[Mapping[str, Any]],
  *,
  invoice: Mapping[str, Any],
  customer_name: str | None,
  remaining: Decimal,
  dismissed_transaction_ids: Collection[str],
) -> list[dict[str, Any]]:
  """Which unexplained inbound rows could be this invoice's payment, and why, newest first: [{transactionId, date, amount,
  description, reason, dismissed}]."""
  exact_keys = {k.key for k in invoice_reference_keys(invoice["invoice_number"])}
  text_keys = distinctive_reference_keys(invoice["invoice_number"])
  out: list[dict[str, Any]] = []
  for row in rows:
    amount = Decimal(row["amount"])
    if not amount > 0:
      continue
    description, original, reference = row["description"], row.get("original_description"), row["reference"]
    text = " ".join(part for part in (description, original) if part)
    reason: BankCandidateReason
    if row["potential_invoice_id"] == invoice["id"]:
      reason = "hint"
    elif (reference and normalize_ocr_reference(reference) in exact_keys) or any(
      description_mentions_reference(text, key) or description_mentions_reference(reference, key) for key in text_keys
    ):
      reason = "reference"
    elif amount <= round_ore(remaining + _NAME_MATCH_TOLERANCE) and customer_name_matches(customer_name, text, row["merchant_name"]):
      reason = "name"
    else:
      continue
    shown = description if description is not None else original if original is not None else ""
    out.append(
      {
        "transactionId": row["id"],
        "date": row["date"],
        "amount": round_ore(amount),
        "description": js_slice(shown, 200),
        "reason": reason,
        "dismissed": row["id"] in dismissed_transaction_ids,
      }
    )
  return sorted(out, key=lambda c: c["date"], reverse=True)


def bank_freshness(accounts: Sequence[Mapping[str, Any]]) -> BankFreshness:
  """Freshness over the payee accounts."""
  if not accounts or any(not a["bankConnectionId"] for a in accounts):
    return "no_bank"
  return "fresh" if all(a["fresh"] for a in accounts) else "stale"


def bank_check_outcome(freshness: BankFreshness, candidates: Sequence[Mapping[str, Any]]) -> BankCheckOutcome:
  if any(not c["dismissed"] for c in candidates):
    return "candidates"
  return "pass" if freshness == "fresh" else freshness


async def _load_payee_accounts(session: AsyncSession, company_id: Any, invoice: Mapping[str, Any], now: datetime) -> list[dict[str, Any]]:
  """The bank account the invoice asks the customer to pay to (its own choice, else the default for its currency) with its bank
  connection's last sync; empty when there is none."""
  account = await read_row(
    session,
    """SELECT ca.id, ca.name, ca.ledger_account, ca.bank_connection_id, bc.status, bc.last_synced_at
       FROM cash_accounts ca LEFT JOIN bank_connections bc ON bc.id = ca.bank_connection_id AND bc.company_id = ca.company_id
       WHERE ca.company_id = CAST(:c AS uuid) AND ca.id = COALESCE(CAST(:chosen AS uuid),
         (SELECT cash_account_id FROM invoice_payee_defaults WHERE company_id = CAST(:c AS uuid) AND currency = :currency))""",
    c=str(company_id),
    chosen=invoice["payment_cash_account_id"],
    currency=invoice["currency"],
  )
  if account is None:
    return []
  synced_at = account["last_synced_at"]
  synced_hours_ago = (now - datetime.fromisoformat(synced_at)).total_seconds() / 3600 if synced_at else None
  return [
    {
      "cashAccountId": account["id"],
      "name": account["name"],
      "ledgerAccount": account["ledger_account"],
      "bankConnectionId": account["bank_connection_id"],
      "syncedAt": synced_at,
      "fresh": account["status"] == "active" and synced_hours_ago is not None and synced_hours_ago <= BANK_FRESHNESS_HOURS,
    }
  ]


async def load_unexplained_inbound_rows(session: AsyncSession, company_id: Any, *, invoice_date: str, today: str) -> list[Row]:
  """Every unexplained inbound row from the invoice date to today, by id. All of them, with no cap: a row skipped here is a
  payment the check never saw, and the oldest rows (a customer who paid near the due date) are the ones a cap would drop."""
  return await read_rows(
    session,
    f"""SELECT {CANDIDATE_COLUMNS} FROM open_bank_rows
        WHERE company_id = CAST(:c AS uuid) AND amount > 0 AND invoice_id IS NULL AND supplier_invoice_id IS NULL
          AND date BETWEEN CAST(CAST(:from_day AS text) AS date) AND CAST(CAST(:to_day AS text) AS date)
        ORDER BY id""",
    c=str(company_id),
    from_day=invoice_date,
    to_day=today,
  )


async def load_allocated_transaction_ids(session: AsyncSession, company_id: Any, ids: Sequence[str]) -> set[str]:
  """The bank rows among `ids` that a batch allocation already applied to an invoice (explained, so not a candidate)."""
  if not ids:
    return set()
  rows = await read_rows(
    session,
    "SELECT DISTINCT transaction_id FROM invoice_payments WHERE company_id = CAST(:c AS uuid) AND transaction_id = ANY(CAST(:ids AS uuid[]))",
    c=str(company_id),
    ids=list(ids),
  )
  return {r["transaction_id"] for r in rows}


async def run_bank_check(
  session: AsyncSession,
  company_id: Any,
  *,
  invoice: Mapping[str, Any],
  customer_name: str | None,
  remaining: Decimal,
  dismissed_transaction_ids: Collection[str],
  today: str,
  now: datetime,
) -> dict[str, Any]:
  """Load and decide: {outcome, freshness, checkedAt, payeeAccounts, candidates, lastSyncedAt}. `remaining` is what is left of the
  claim (the customer's share), `today` the date in Europe/Stockholm; lastSyncedAt is the oldest sync among the payee accounts."""
  payee_accounts = await _load_payee_accounts(session, company_id, invoice, now)
  rows = await load_unexplained_inbound_rows(session, company_id, invoice_date=invoice["invoice_date"], today=today)
  matched = classify_bank_candidates(
    rows, invoice=invoice, customer_name=customer_name, remaining=remaining, dismissed_transaction_ids=dismissed_transaction_ids
  )
  allocated = await load_allocated_transaction_ids(session, company_id, [c["transactionId"] for c in matched])
  candidates = [c for c in matched if c["transactionId"] not in allocated]
  freshness = bank_freshness(payee_accounts)
  return {
    "outcome": bank_check_outcome(freshness, candidates),
    "freshness": freshness,
    "checkedAt": iso_string(now),
    "payeeAccounts": payee_accounts,
    "candidates": candidates,
    "lastSyncedAt": min((a["syncedAt"] for a in payee_accounts if a["syncedAt"] is not None), default=None),
  }


def bank_check_snapshot(
  result: Mapping[str, Any],
  *,
  actor_user_id: str | None,
  bank_attested: bool,
  delivered_outcome: Literal["delivered", "attested", "none"],
  imported_attestation: bool,
  response_attestation: bool,
) -> dict[str, Any]:
  """The snapshot stored on the case (collection_cases.bank_check)."""
  checked_at = result["checkedAt"]
  return {
    "checked_at": checked_at,
    "outcome": result["outcome"],
    "payee_accounts": [{"cash_account_id": a["cashAccountId"], "synced_at": a["syncedAt"]} for a in result["payeeAccounts"]],
    "candidate_transaction_ids": [c["transactionId"] for c in result["candidates"]],
    "dismissed": [{"transaction_id": c["transactionId"], "by": actor_user_id, "at": checked_at} for c in result["candidates"] if c["dismissed"]],
    "attested_by": actor_user_id if bank_attested else None,
    "attested_at": checked_at if bank_attested else None,
    "delivered_outcome": delivered_outcome,
    "imported_attestation": imported_attestation,
    "response_attestation": response_attestation,
  }
