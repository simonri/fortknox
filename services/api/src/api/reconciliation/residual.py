"""Book the remainder of a bank selection and link it (port of src/lib/reconciliation/residual.ts, ported early by
reconciliation.api.01): the worksheet's "bokför mellanskillnaden och koppla". Bank rows vs one verifikat; the gap is
booked as a bank fee / interest / rounding verifikat through the engine, and the selection is linked. Bank accounts
only."""

import json
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine, posting_port
from api.bookkeeping import service as bookkeeping_service
from api.common.dates import today_iso_stockholm
from api.common.invariants.iso_date import is_iso_date_shaped
from api.common.invariants.uuid import is_uuid
from api.common.js_json import js_to_number
from api.common.logger import create_logger
from api.common.zod import js_trim
from api.currency.currency_utils import is_kronor_currency
from api.money import round_ore, to_double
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
  "RESIDUAL_FOREIGN_CURRENCY",
]

RESIDUAL_MAX_AMOUNT = 5000
"""Above this, a "residual" is a missing booking, not a fee: refuse so the user books it properly."""

RESIDUAL_CATEGORY: dict[str, str | None] = {
  "bank_fee": "expense.bank_fees",
  "interest_income": "finance.banking",
  "interest_expense": "finance.banking",
  "rounding": None,
}
"""The business event category of each residual kind; öresavrundning names none."""


class ReconciliationResidualError(Exception):
  def __init__(self, message: str, code: ResidualErrorCode) -> None:
    super().__init__(message)
    self.message = message
    self.code = code


def residual_business_event(*, kind: str, transaction_id: str, entry_date: str, residual: Any, link_basis: dict[str, Any]) -> dict[str, Any]:
  """residualBusinessEvent: the business event of a residual verifikat (kind ledger.manual: a person booked it from the
  worksheet in the same gesture as the link), for the posting port: recorded while POSTING_EVENTS is shadow or strict,
  never built while it is off. Pure. The subject is the bank line the residual verifikat is anchored to; the amount is
  the remainder booked (`residual`, signed: negative money left the bank), its sign the direction."""
  amount = round_ore(abs(residual))
  link_evidence = link_basis.get("link_evidence")
  return {
    "kind": "ledger.manual",
    "category": RESIDUAL_CATEGORY[kind],
    "occurredOn": entry_date,
    "subject": {"type": "transaction", "id": transaction_id},
    # The verifikat's own amount: its lines are in the ledger currency.
    "currency": "SEK",
    "amount": amount,
    "amountSek": amount,
    "evidence": {
      "direction": "out" if residual < 0 else "in",
      "link_basis": link_basis["link_basis"],
      **({"link_evidence": link_evidence} if link_evidence is not None else {}),
    },
    "pendingOperationId": (link_evidence or {}).get("pending_operation_id"),
    "mappingVersion": posting_port.mapping_version("reconciliationResidual"),
    "jurisdiction": "SE",
  }


def _number_or_zero(value: Any) -> float:
  """`Number(value || 0)` on a numeric column: null, 0 and "" are 0; anything else is the double JS reads."""
  if value is None or value == "" or value is False:
    return 0.0
  if isinstance(value, str):
    return js_to_number(value)
  return to_double(value)


def refuse_foreign_currency(currency: str) -> None:
  """The residual is the rows' sum minus the verifikat's bank leg. On a foreign account the rows are in its currency and
  the lines in kronor, so the difference mixes the two, and a fee there is an amount in that currency, not a kronor
  line. Refused before anything is read or booked (accounted#58)."""
  if not is_kronor_currency(currency):
    raise ReconciliationResidualError(
      f"Restbelopp bokförs bara på bankkonton i kronor. Kontot är i {currency}: "  # noqa: ISC002
      "bokför avgiften eller räntan som ett eget verifikat med beloppet i kronor och koppla transaktionerna till verifikaten.",
      "RESIDUAL_FOREIGN_CURRENCY",
    )


def residual_preview(
  account_key: str,
  input_: dict[str, Any],
  ledger_account: str,
  currency: str,
  tx_rows: list[dict[str, Any]],
  entry: dict[str, Any],
  entry_lines: list[dict[str, Any]],
) -> dict[str, Any]:
  """The part of bookResidualAndLink after its reads: the selection's total against the verifikat's net on the bank
  account, the ZERO / TOO_LARGE / DIRECTION refusals, and the two-line residual verifikat it would book (the dry run's
  `would_book`). Sums in doubles as the TS did, each rounded with roundOre. `input_["kind"]` is a RESIDUAL_KINDS key."""
  spec = RESIDUAL_KINDS[input_["kind"]]
  entry_net = round_ore(
    sum(
      (
        _number_or_zero(line.get("debit_amount")) - _number_or_zero(line.get("credit_amount"))
        for line in entry_lines
        if line.get("account_number") == ledger_account
      ),
      0.0,
    )
  )
  tx_total = round_ore(sum((_number_or_zero(t.get("amount")) for t in tx_rows), 0.0))
  residual = round_ore(to_double(tx_total) - to_double(entry_net))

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

  # Expense: the bank line is a credit (money left), the counter account a debit. Income: the other way round.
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
  dates = sorted(str(t["date"]) for t in tx_rows)
  latest_tx_date = dates[-1] if dates else today_iso_stockholm()
  # `input.entry_date ?? latestTxDate`: only a missing date falls back.
  entry_date = input_["entry_date"] if input_.get("entry_date") is not None else latest_tx_date
  given_description = js_trim(input_.get("description") or "")
  description = (
    given_description or f"{spec['label_sv']}: {js_trim(entry.get("description") or "") or js_trim(tx_rows[0].get("description") or "") or 'avstämning'}"
  )
  return {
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
  # `account.currency ?? 'SEK'`: only a missing currency is SEK.
  currency = account["currency"] if account.get("currency") is not None else "SEK"
  refuse_foreign_currency(currency)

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
  # journal_entry_lines has no company_id; the EXISTS scopes the read to the company's verifikat (Accounted had RLS).
  lines_of_entry = await db.rows(
    session,
    """
    SELECT account_number, debit_amount, credit_amount FROM journal_entry_lines
     WHERE journal_entry_id = CAST(:id AS uuid)
       AND EXISTS (SELECT 1 FROM journal_entries je WHERE je.id = CAST(:id AS uuid) AND je.company_id = CAST(:c AS uuid))
    """,
    {"id": entry_id, "c": str(company_id)},
  )
  preview = residual_preview(account_key, input_, ledger_account, currency, tx_rows, entry, lines_of_entry)
  residual = preview["residual_amount"]
  lines = preview["lines"]
  entry_date = preview["entry_date"]
  description = preview["description"]
  if dry_run:
    return {"dry_run": True, "would_book": preview}

  fiscal_period_id = await engine.find_fiscal_period(session, company_id, entry_date)
  if not fiscal_period_id:
    raise ReconciliationResidualError(f"Det finns inget räkenskapsår för {entry_date}.", "RESIDUAL_NO_PERIOD")

  # Link first (reversible), then book. A refused booking undoes the links. The rows may take the residual beyond the
  # main verifikat's bank leg: the residual verifikat booked right below is what explains it (GitHub #3507).
  link_result = await actions.match_pairs(
    session,
    company_id,
    user_id,
    account_key,
    {"pairs": [{"external_ids": ids, "journal_entry_ids": [entry["id"]]}]},
    dry_run=False,
    bank_leg_overrun=residual,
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
      residual_entry = await posting_port.post_journal_entry(
        session,
        company_id,
        user_id,
        event=lambda: residual_business_event(
          kind=input_["kind"],
          transaction_id=ids[0],
          entry_date=entry_date,
          residual=residual,
          link_basis=dict(posting_port.link_basis_columns("user_created")),
        ),
        input_={"fiscal_period_id": fiscal_period_id, "entry_date": entry_date, "description": description, "source_type": "manual", "lines": lines},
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
  # The residual verifikat was booked from this selection in the same act.
  basis = bookkeeping_service.link_basis_columns("user_created")
  # One junction row carries the whole residual, so Sum(allocated_amount) per verifikat equals its bank side.
  _, link_error = await db.attempt(
    session,
    lambda: db.execute(
      session,
      """
      INSERT INTO transaction_voucher_links (user_id, company_id, transaction_id, journal_entry_id, allocated_amount, role, link_basis, link_evidence)
      VALUES (CAST(:u AS uuid), CAST(:c AS uuid), CAST(:t AS uuid), CAST(:je AS uuid), :a, 'other', :basis, CAST(:evidence AS jsonb))
      """,
      {
        "u": str(user_id),
        "c": str(company_id),
        "t": ids[0],
        "je": residual_entry_id,
        "a": residual,
        "basis": basis["link_basis"],
        "evidence": None if basis["link_evidence"] is None else json.dumps(basis["link_evidence"]),
      },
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
