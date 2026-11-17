"""Book the remainder of a bank selection and link it (port of src/lib/reconciliation/residual.ts, ported early by
reconciliation.api.01): the worksheet's "bokför mellanskillnaden och koppla". Bank rows vs one verifikat; the gap is
booked as a bank fee / interest / rounding verifikat through the engine, and the selection is linked. Bank accounts
only."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.invariants.uuid import is_uuid
from api.common.logger import create_logger
from api.money import round_ore
from api.reconciliation import actions, db
from api.reconciliation.residual_kinds import RESIDUAL_KINDS as RESIDUAL_KINDS
from api.reconciliation.schemas import parse_account_key

log = create_logger("reconciliation/residual")

type ResidualKind = Literal["bank_fee", "rounding", "interest_income", "interest_expense"]

type ResidualErrorCode = Literal[
  "RESIDUAL_UNSUPPORTED_KIND",
  "RESIDUAL_ROWS_NOT_FOUND",
  "RESIDUAL_ROW_NOT_OPEN",
  "RESIDUAL_ENTRY_NOT_FOUND",
  "RESIDUAL_ENTRY_NOT_POSTED",
  "RESIDUAL_ZERO",
  "RESIDUAL_TOO_LARGE",
  "RESIDUAL_DIRECTION",
  "RESIDUAL_NO_PERIOD",
  "RESIDUAL_LINK_FAILED",
  "RESIDUAL_INVALID_DATE",
]

RESIDUAL_MAX_AMOUNT = 5000


class ReconciliationResidualError(Exception):
  def __init__(self, message: str, code: ResidualErrorCode) -> None:
    super().__init__(message)
    self.message = message
    self.code = code


async def book_residual_and_link(
  session: AsyncSession,
  company_id: Any,
  user_id: Any,
  account_key: str,
  input_: dict[str, Any],
  *,
  dry_run: bool = False,
) -> dict[str, Any] | None:
  """bookResidualAndLink: `{dry_run: True, would_book}` or `{dry_run: False, residual_journal_entry_id,
  residual_amount, applied, skipped}`; None for an unknown key or account. `input_`: {external_ids, journal_entry_id,
  kind, entry_date?, description?}. Refusals raise ReconciliationResidualError."""
  parsed = parse_account_key(account_key)
  if not parsed:
    return None
  if parsed.kind != "bank":
    raise ReconciliationResidualError(
      "Restbelopp bokförs bara på bankkonton. På skattekontot är ränta och avgifter egna händelser: koppla dem i stället.", "RESIDUAL_UNSUPPORTED_KIND"
    )
  spec = RESIDUAL_KINDS.get(input_.get("kind") or "")
  if not spec:
    raise ReconciliationResidualError("Okänd typ av restbelopp.", "RESIDUAL_UNSUPPORTED_KIND")
  if input_.get("entry_date") and not is_iso_date_shaped(input_["entry_date"]):
    raise ReconciliationResidualError("Ogiltigt datum. Ange ÅÅÅÅ-MM-DD.", "RESIDUAL_INVALID_DATE")

  found = await db.guarded(
    session,
    lambda: db.rows(
      session,
      "SELECT id, ledger_account, currency FROM cash_accounts WHERE company_id = CAST(:c AS uuid) AND id = CAST(:id AS uuid)",
      {"c": str(company_id), "id": parsed.cash_account_id},
    ),
    [],
  )
  if len(found) != 1:
    return None
  account = found[0]
  ledger_account = account["ledger_account"]
  currency = account.get("currency") or "SEK"

  ids = list(dict.fromkeys(input_.get("external_ids") or []))
  if not ids or len(ids) > 50:
    raise ReconciliationResidualError("Välj mellan 1 och 50 banktransaktioner.", "RESIDUAL_ROWS_NOT_FOUND")
  tx_rows = None
  if all(is_uuid(i) for i in ids):
    tx_rows = await db.guarded(
      session,
      lambda: db.rows(
        session,
        """
        SELECT id, date, amount, description, journal_entry_id, is_ignored, cash_account_id FROM transactions
         WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))
        """,
        {"c": str(company_id), "ids": ids},
      ),
      None,
    )
  if tx_rows is None or len(tx_rows) != len(ids):
    raise ReconciliationResidualError("Någon av banktransaktionerna hittades inte.", "RESIDUAL_ROWS_NOT_FOUND")
  if any(t.get("journal_entry_id") or t.get("is_ignored") for t in tx_rows):
    raise ReconciliationResidualError("En av transaktionerna är redan kopplad eller ignorerad.", "RESIDUAL_ROW_NOT_OPEN")

  entry_id = str(input_.get("journal_entry_id") or "")
  entry = None
  if is_uuid(entry_id):
    entry = await db.guarded(
      session,
      lambda: db.one(
        session,
        "SELECT id, status, description FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)",
        {"id": entry_id, "c": str(company_id)},
      ),
      None,
    )
  if not entry:
    raise ReconciliationResidualError("Verifikatet hittades inte.", "RESIDUAL_ENTRY_NOT_FOUND")
  if entry["status"] != "posted":
    raise ReconciliationResidualError("Verifikatet är inte bokfört.", "RESIDUAL_ENTRY_NOT_POSTED")
  lines_of_entry = await db.rows(
    session, "SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines WHERE journal_entry_id = CAST(:id AS uuid)", {"id": entry_id}
  )
  entry_net = round_ore(
    sum((db.num(line["debit_amount"]) - db.num(line["credit_amount"]) for line in lines_of_entry if line["account_number"] == ledger_account), Decimal(0))
  )
  tx_total = round_ore(sum((db.num(t.get("amount")) for t in tx_rows), Decimal(0)))
  residual = round_ore(tx_total - entry_net)

  if abs(residual) < Decimal("0.005"):
    raise ReconciliationResidualError("Summorna stämmer redan: koppla utan restbelopp.", "RESIDUAL_ZERO")
  if abs(residual) > RESIDUAL_MAX_AMOUNT:
    raise ReconciliationResidualError(
      f"Restbeloppet är större än {RESIDUAL_MAX_AMOUNT} kr. Det är en saknad bokföring, inte en avgift: bokför den som ett eget verifikat.",
      "RESIDUAL_TOO_LARGE",
    )
  direction = "out" if residual < 0 else "in"
  if spec["direction"] != "any" and spec["direction"] != direction:
    raise ReconciliationResidualError(
      "Banken har betalat ut mer än vad som är bokfört: restbeloppet är en kostnad (avgift eller räntekostnad), inte en intäkt."
      if direction == "out"
      else "Banken har tagit emot mer än vad som är bokfört: restbeloppet är en intäkt (ränteintäkt), inte en kostnad.",
      "RESIDUAL_DIRECTION",
    )

  amount = round_ore(abs(residual))
  zero = Decimal(0)
  lines = (
    [
      {"account_number": spec["account"], "debit_amount": amount, "credit_amount": zero},
      {"account_number": ledger_account, "debit_amount": zero, "credit_amount": amount},
    ]
    if direction == "out"
    else [
      {"account_number": ledger_account, "debit_amount": amount, "credit_amount": zero},
      {"account_number": spec["account"], "debit_amount": zero, "credit_amount": amount},
    ]
  )
  dates = sorted(t["date"] for t in tx_rows)
  latest_tx_date = dates[-1] if dates else datetime.now(UTC).date().isoformat()
  entry_date = input_.get("entry_date") or latest_tx_date
  given_description = (input_.get("description") or "").strip()
  description = (
    given_description or f"{spec['label_sv']}: {(entry.get('description') or '').strip() or (tx_rows[0].get('description') or '').strip() or 'avstämning'}"
  )

  preview = {
    "account_key": account_key,
    "kind": input_["kind"],
    "counter_account": spec["account"],
    "ledger_account": ledger_account,
    "currency": currency,
    "transactions_total": tx_total,
    "entry_net": entry_net,
    "residual_amount": residual,
    "entry_date": entry_date,
    "description": description,
    "lines": lines,
  }
  if dry_run:
    return {"dry_run": True, "would_book": preview}

  fiscal_period_id = await engine.find_fiscal_period(session, company_id, entry_date)
  if not fiscal_period_id:
    raise ReconciliationResidualError(f"Det finns inget räkenskapsår för {entry_date}.", "RESIDUAL_NO_PERIOD")

  # Link first (reversible), then book. A refused booking undoes the links.
  link_result = await actions.match_pairs(
    session, company_id, user_id, account_key, {"pairs": [{"external_ids": ids, "journal_entry_ids": [entry["id"]]}]}, dry_run=False
  )
  if not link_result or len(link_result.applied) != len(ids):
    for a in link_result.applied if link_result else []:
      try:
        async with session.begin_nested():
          await actions.unmatch_link(session, company_id, user_id, account_key, a["external_id"])
      except Exception:
        pass
    first = link_result.skipped[0] if link_result and link_result.skipped else None
    raise ReconciliationResidualError(first["message"] if first else "Kunde inte koppla transaktionerna till verifikatet.", "RESIDUAL_LINK_FAILED")

  try:
    async with session.begin_nested():
      residual_entry = await engine.create_journal_entry(
        session,
        company_id,
        user_id,
        {"fiscal_period_id": fiscal_period_id, "entry_date": entry_date, "description": description, "source_type": "manual", "lines": lines},
      )
  except Exception:
    for i in ids:
      try:
        async with session.begin_nested():
          await actions.unmatch_link(session, company_id, user_id, account_key, i)
      except Exception:
        pass
    raise

  residual_entry_id = str(residual_entry["id"])
  # One junction row carries the whole residual, so Sum(allocated_amount) per verifikat equals its bank side.
  _, link_error = await db.attempt(
    session,
    lambda: db.execute(
      session,
      """
      INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role)
      VALUES (CAST(:u AS uuid), CAST(:c AS uuid), CAST(:t AS uuid), CAST(:je AS uuid), :a, 'other')
      """,
      {"u": str(user_id), "c": str(company_id), "t": ids[0], "je": residual_entry_id, "a": residual},
    ),
  )
  if link_error is not None:
    log.error(
      "residual verifikat booked but the junction link failed",
      link_error,
      {"companyId": str(company_id), "accountKey": account_key, "residualEntryId": residual_entry_id},
    )

  log.info(
    "residual booked and linked",
    {
      "companyId": str(company_id),
      "accountKey": account_key,
      "kind": input_["kind"],
      "residual": float(residual),
      "residualEntryId": residual_entry_id,
      "linked": len(ids),
    },
  )
  return {
    "dry_run": False,
    "residual_journal_entry_id": residual_entry_id,
    "residual_amount": residual,
    "applied": link_result.applied,
    "skipped": link_result.skipped,
  }
