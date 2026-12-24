"""Expense claims (utlägg): port of src/lib/expenses/expense-claims-service.ts (ported early by purchasing.api.01 for
the /expense-claims routes).

Out-of-pocket purchases booked against an owner/employee liability, reimbursed later in payout batches. Registering
a claim posts a verifikat immediately:

  Debit  expense account        (gross − VAT)
  Debit  2641 Ingående moms     (VAT, when > 0)
  Credit liability              (gross)  2893 owner / 2820 employee / 2018 EF

A payout batch reimburses N registered claims for ONE claimant in one bank transfer (Debit liability, Credit 19xx).
Amounts are converted to SEK before booking; the original currency and rate are stored on the claim as provenance
(BFL: bokföring i redovisningsvalutan). All rounding through roundOre, on the TS's doubles.
"""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message, sqlstate
from api.bookkeeping import engine
from api.bookkeeping.document_service import link_to_journal_entry
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import link_basis_columns
from api.common.invariants.account_number import ACCOUNT_NUMBER_RE
from api.common.js_regex import js_re
from api.companies.entity_type import owner_settlement_account, parse_entity_type
from api.currency.riksbanken import fetch_exchange_rate
from api.dimensions.resolver import merge_dimension_bags
from api.expenses.payout_batch_rpc import create_expense_payout_batch
from api.money import round_ore, sum_ore, to_double
from api.salary import service as salary

log = structlog.get_logger("expenses/claims")

# Result (P&L) accounts, classes 3-8: the lines a claim-level bag tags.
_RESULT_ACCOUNT = js_re(r"^[3-8]")
_ACCOUNT_NUMBER = js_re(ACCOUNT_NUMBER_RE)

EXPENSE_LIABILITY_ACCOUNTS = ("2893", "2820", "2018", "2890")


@dataclass(slots=True)
class Failure:
  """A `{ ok: false, code, detail?, error? }` of the service."""

  code: str
  detail: str | None = None
  error: BaseException | None = None
  ok: bool = False


@dataclass(slots=True)
class ExpenseClaimPlan:
  claimant_name: str
  employee_id: str | None
  liability_account: str
  rate: float
  amount_sek: Decimal
  vat_sek: Decimal
  fiscal_period_id: str
  entry_description: str  # the verifikat text, also each generated line's text
  lines: list[dict[str, Any]] = field(default_factory=list)


def _n(value: Any) -> float:
  """`value || 0` of a JSON number."""
  return to_double(value) if value else 0.0


async def plan_expense_claim(session: AsyncSession, company_id: Any, input_: dict[str, Any], *, dry_run: bool = False) -> ExpenseClaimPlan | Failure:
  """Everything registration decides before it writes: the claimant and the liability account they are owed on, the
  SEK amounts, the fiscal year and the verifikat lines. Reads only, so it is also the dry run of a registration."""
  lines_in = input_.get("lines")
  amount = to_double(input_["amount"])
  vat_amount = to_double(input_.get("vat_amount") or 0)
  if not lines_in and (vat_amount < 0 or vat_amount >= amount):
    return Failure("VAT_EXCEEDS_AMOUNT")

  # AB owners are creditors (2893), enskild firma owners make egna insättningar (2018); employees are 2820.
  entity = (await session.execute(text("SELECT entity_type FROM companies WHERE id = CAST(:c AS uuid)"), {"c": str(company_id)})).scalar_one_or_none()
  if not entity:
    return Failure("COMPANY_NOT_FOUND")
  owner_liability = owner_settlement_account(parse_entity_type(entity), "contribution")
  claimant_name = (input_.get("claimant_name") or "").strip()
  employee_id: str | None = None
  liability = owner_liability
  if input_.get("employee_id"):
    employee = (
      (
        await session.execute(
          text("SELECT id, first_name, last_name FROM employees WHERE id = CAST(:e AS uuid) AND company_id = CAST(:c AS uuid)"),
          {"e": str(input_["employee_id"]), "c": str(company_id)},
        )
      )
      .mappings()
      .first()
    )
    if employee is None:
      return Failure("EMPLOYEE_NOT_FOUND")
    employee_id = str(employee["id"])
    # The employee row is the authority: one employee_id cannot be paired with another person's name.
    claimant_name = f"{employee['first_name']} {employee['last_name']}".strip()
    liability = "2820"
  if not claimant_name:
    return Failure("CLAIMANT_REQUIRED")

  # Custom lines: validated in claim currency before any conversion.
  if lines_in:
    if len(lines_in) < 2 or len(lines_in) > 20:
      return Failure("INVALID_LINES", "line count")
    for line in lines_in:
      debit, credit = _n(line.get("debit_amount")), _n(line.get("credit_amount"))
      if _ACCOUNT_NUMBER.search(line["account_number"]) is None:
        return Failure("INVALID_LINES", f"account {line['account_number']}")
      if debit < 0 or credit < 0 or (debit > 0) == (credit > 0):
        return Failure("INVALID_LINES", "each line needs exactly one side")
    sum_debit = sum_ore(_n(line.get("debit_amount")) for line in lines_in)
    sum_credit = sum_ore(_n(line.get("credit_amount")) for line in lines_in)
    if abs(to_double(sum_debit) - to_double(sum_credit)) > 0.005:
      return Failure("INVALID_LINES", "unbalanced")
    # The payout reimburses claim.amount_sek from the liability account: one line, right account, right amount.
    liability_lines = [line for line in lines_in if line["account_number"] == liability and _n(line.get("credit_amount")) > 0]
    if len(liability_lines) != 1 or abs(_n(liability_lines[0].get("credit_amount")) - amount) > 0.005:
      return Failure("INVALID_LINES", f"liability line must credit {liability} with the gross amount")

  # Convert to SEK. The claim total is gross; VAT converts at the same rate so the split stays consistent.
  rate = 1.0
  currency = input_.get("currency") or "SEK"
  if currency != "SEK":
    explicit = input_.get("exchange_rate")
    if explicit and to_double(explicit) > 0:
      rate = to_double(explicit)
    else:
      # A dry run reads the rate without the session, so the rate cache is not written either.
      fetched = await fetch_exchange_rate(currency, str(input_["expense_date"]), None if dry_run else session)
      if not fetched:
        return Failure("RATE_UNAVAILABLE")
      rate = to_double(fetched["rate"])
  amount_sek = round_ore(amount * rate)
  # With custom lines the claim's displayed VAT is the actually debited 2641 side.
  if lines_in:
    vat_sek = round_ore(sum_ore(_n(line.get("debit_amount")) * rate for line in lines_in if line["account_number"].startswith("2641")))
  else:
    vat_sek = round_ore(vat_amount * rate)
  net_sek = round_ore(to_double(amount_sek) - to_double(vat_sek))

  fiscal_period_id = await engine.find_fiscal_period(session, company_id, str(input_["expense_date"]))
  if not fiscal_period_id:
    return Failure("FISCAL_PERIOD_NOT_FOUND")

  desc = f"Utlägg: {input_['description']} ({claimant_name})"
  claim_bag = input_.get("dimensions")

  if lines_in:
    # Convert each custom line at the claim rate; the per-line öre residual lands on the largest non-liability line
    # so the liability credit stays exactly amount_sek (the payout contract).
    converted = []
    for line in lines_in:
      line_bag = line.get("dimensions")
      converted.append(
        {
          "account_number": line["account_number"],
          "debit_amount": round_ore(to_double(line["debit_amount"]) * rate) if _n(line.get("debit_amount")) > 0 else Decimal(0),
          "credit_amount": amount_sek
          if line["account_number"] == liability
          else (round_ore(to_double(line["credit_amount"]) * rate) if _n(line.get("credit_amount")) > 0 else Decimal(0)),
          "line_description": (line.get("line_description") or "").strip() or desc,
          "dimensions": merge_dimension_bags(claim_bag, line_bag) if claim_bag and _RESULT_ACCOUNT.search(line["account_number"]) else line_bag,
        }
      )
    residual = round_ore(to_double(sum_ore(c["debit_amount"] for c in converted)) - to_double(sum_ore(c["credit_amount"] for c in converted)))
    if residual != 0:
      candidates = [c for c in converted if c["account_number"] != liability]
      # Array.prototype.sort is stable: the first of equal-sized lines wins.
      candidates.sort(key=lambda c: -(to_double(c["debit_amount"]) + to_double(c["credit_amount"])))
      if not candidates:
        return Failure("INVALID_LINES", "no adjustable line")
      target = candidates[0]
      if target["debit_amount"] > 0:
        target["debit_amount"] = round_ore(to_double(target["debit_amount"]) - to_double(residual))
      else:
        target["credit_amount"] = round_ore(to_double(target["credit_amount"]) + to_double(residual))
      if target["debit_amount"] < 0 or target["credit_amount"] < 0:
        return Failure("INVALID_LINES", "rounding residual exceeds line")
    plan_lines = []
    for c in converted:
      out = {k: c[k] for k in ("account_number", "debit_amount", "credit_amount", "line_description")}
      if c["dimensions"]:
        out["dimensions"] = c["dimensions"]
      if currency != "SEK" and c["account_number"] == liability:
        out.update({"currency": currency, "amount_in_currency": round_ore(amount), "exchange_rate": rate})
      plan_lines.append(out)
    return ExpenseClaimPlan(claimant_name, employee_id, liability, rate, amount_sek, vat_sek, fiscal_period_id, desc, plan_lines)

  expense_line: dict[str, Any] = {"account_number": input_["expense_account"], "debit_amount": net_sek, "credit_amount": Decimal(0), "line_description": desc}
  if claim_bag:
    expense_line["dimensions"] = claim_bag
  if currency != "SEK":
    expense_line.update({"currency": currency, "amount_in_currency": round_ore(amount - vat_amount), "exchange_rate": rate})
  lines: list[dict[str, Any]] = [expense_line]
  if vat_sek > 0:
    lines.append({"account_number": "2641", "debit_amount": vat_sek, "credit_amount": Decimal(0), "line_description": f"Ingående moms, {desc}"})
  lines.append({"account_number": liability, "debit_amount": Decimal(0), "credit_amount": amount_sek, "line_description": desc})
  return ExpenseClaimPlan(claimant_name, employee_id, liability, rate, amount_sek, vat_sek, fiscal_period_id, desc, lines)


def claim_receipt_document_id(input_: dict[str, Any], inbox_item_document_id: str | None) -> Any:
  """The receipt a claim's verifikat carries: the settled inbox item's own document, as every door that books an inbox
  item links it; document_id is the receipt of a claim without an item, or of an item that holds no document. The dry run
  and the registration answer the same receipt."""
  return inbox_item_document_id if inbox_item_document_id is not None else input_.get("document_id")


async def register_expense_claim(session: AsyncSession, company_id: Any, user_id: Any, input_: dict[str, Any]) -> dict[str, Any] | Failure:
  """Insert the claim row, post its verifikat (source_id the claim) and link it back; then attach the receipt and
  settle the inbox item, both best effort. Answers the claim row as stored (PostgREST JSON)."""
  planned = await plan_expense_claim(session, company_id, input_)
  if isinstance(planned, Failure):
    return planned
  plan = planned
  currency = input_.get("currency") or "SEK"
  company = str(company_id)

  try:
    async with session.begin_nested():
      claim = (
        (
          await session.execute(
            text("""
              INSERT INTO expense_claims (company_id, user_id, employee_id, claimant_name, description, expense_date, amount_sek, vat_sek, currency,
                                          amount_in_currency, exchange_rate, expense_account, liability_account, document_id, status)
              VALUES (CAST(:c AS uuid), :u, CAST(:e AS uuid), :name, :description, CAST(CAST(:d AS text) AS date), :amount_sek, :vat_sek, :currency,
                      :aic, :rate, :expense_account, :liability, CAST(:doc AS uuid), 'registered')
              RETURNING *
            """),
            {
              "c": company,
              "u": user_id,
              "e": plan.employee_id,
              "name": plan.claimant_name,
              "description": input_["description"],
              "d": str(input_["expense_date"]),
              "amount_sek": plan.amount_sek,
              "vat_sek": plan.vat_sek,
              "currency": currency,
              "aic": None if currency == "SEK" else round_ore(to_double(input_["amount"])),
              "rate": None if currency == "SEK" else Decimal(repr(plan.rate)),
              "expense_account": input_["expense_account"],
              "liability": plan.liability_account,
              "doc": str(input_["document_id"]) if input_.get("document_id") else None,
            },
          )
        )
        .mappings()
        .one()
      )
  except DBAPIError as error:
    return Failure("CLAIM_INSERT_FAILED", db_message(error))
  claim_id = str(claim["id"])

  try:
    entry = await engine.create_journal_entry(
      session,
      company,
      user_id,
      {
        "fiscal_period_id": plan.fiscal_period_id,
        "entry_date": str(input_["expense_date"]),
        "description": plan.entry_description,
        "source_type": "expense_claim",
        "source_id": claim_id,
        "lines": plan.lines,
      },
    )
  except Exception:
    await session.execute(text("DELETE FROM expense_claims WHERE id = :id AND company_id = CAST(:c AS uuid)"), {"id": claim_id, "c": company})
    raise
  journal_entry_id = str(entry["id"])

  try:
    async with session.begin_nested():
      await session.execute(
        text("UPDATE expense_claims SET journal_entry_id = CAST(:je AS uuid) WHERE id = :id AND company_id = CAST(:c AS uuid)"),
        {"je": journal_entry_id, "id": claim_id, "c": company},
      )
  except DBAPIError as error:
    # The verifikat is posted and immutable; without the back-link the claim cannot be storno-deleted or paid out.
    return Failure("LINK_WRITE_FAILED", f"claim {claim_id} posted as entry {journal_entry_id}: {db_message(error)}")

  document_id = input_.get("document_id")
  if document_id:
    try:
      await _attach_receipt(session, company, claim_id, str(document_id), journal_entry_id)
    except Exception as err:
      log.warning(
        "expense claim receipt could not be attached to the verifikat",
        claim_id=claim_id,
        document_id=str(document_id),
        journal_entry_id=journal_entry_id,
        error=str(err),
      )
  if input_.get("inbox_item_id"):
    # "Processed" is derived from created_journal_entry_id; the status column only tracks extraction.
    try:
      async with session.begin_nested():
        await session.execute(
          text("UPDATE invoice_inbox_items SET created_journal_entry_id = CAST(:je AS uuid) WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
          {"je": journal_entry_id, "id": str(input_["inbox_item_id"]), "c": company},
        )
    except DBAPIError:
      pass  # the TS awaited the update without reading its error

  return {**pg_row(claim), "journal_entry_id": journal_entry_id}


async def _attach_receipt(session: AsyncSession, company: str, claim_id: str, document_id: str, journal_entry_id: str) -> None:
  doc = (
    (
      await session.execute(
        text("""
          SELECT journal_entry_id, user_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash, uploaded_by, upload_source
            FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)
        """),
        {"id": document_id, "c": company},
      )
    )
    .mappings()
    .first()
  )
  if doc is None:
    return
  anchored_to = str(doc["journal_entry_id"]) if doc["journal_entry_id"] is not None else None
  if anchored_to is None:
    await link_to_journal_entry(session, company, document_id, journal_entry_id, link_basis_columns("user_created"))
  elif anchored_to != journal_entry_id:
    # Anchored to another verifikat (typically a stornoed booking this claim replaces). BFL 5 kap 6 § forbids
    # re-pointing an anchored document: reference the same stored file from a new attachment row instead.
    async with session.begin_nested():
      copy_id = (
        await session.execute(
          text("""
            INSERT INTO document_attachments (company_id, user_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash, uploaded_by,
                                              upload_source, journal_entry_id)
            VALUES (CAST(:c AS uuid), :u, :path, :name, :size, :mime, :sha, :by, :source, CAST(:je AS uuid))
            RETURNING id
          """),
          {
            "c": company,
            "u": doc["user_id"],
            "path": doc["storage_path"],
            "name": doc["file_name"],
            "size": doc["file_size_bytes"],
            "mime": doc["mime_type"],
            "sha": doc["sha256_hash"],
            "by": doc["uploaded_by"],
            "source": doc["upload_source"],
            "je": journal_entry_id,
          },
        )
      ).scalar_one()
    await session.execute(
      text("UPDATE expense_claims SET document_id = :doc WHERE id = :id AND company_id = CAST(:c AS uuid)"), {"doc": copy_id, "id": claim_id, "c": company}
    )


async def list_expense_claims(session: AsyncSession, company_id: Any, *, status: str | None = None) -> list[dict[str, Any]]:
  """`select('*, document:document_attachments(id, file_name), batch:expense_payout_batches(id, payout_date,
  journal_entry_id)')`, newest expense first."""
  where = "ec.company_id = CAST(:c AS uuid)" + (" AND ec.status = :status" if status else "")
  rows = await session.execute(
    text(f"""
      SELECT ec.*,
             (SELECT json_build_object('id', d.id, 'file_name', d.file_name) FROM document_attachments d WHERE d.id = ec.document_id) AS document,
             (SELECT json_build_object('id', b.id, 'payout_date', b.payout_date, 'journal_entry_id', b.journal_entry_id)
                FROM expense_payout_batches b WHERE b.id = ec.payout_batch_id) AS batch
        FROM expense_claims ec WHERE {where}
       ORDER BY ec.expense_date DESC, ec.created_at DESC
    """),
    {"c": str(company_id), "status": status},
  )
  return [pg_row(r) for r in rows.mappings()]


async def lookup_payslip_line(session: AsyncSession, company_id: Any, claim_id: str) -> tuple[bool, dict[str, Any] | None, str | None]:
  """findPayslipLineForClaim's throw folded into the result: (ok, payslip, detail)."""
  try:
    return True, await salary.find_payslip_line_for_claim(session, company_id, claim_id), None
  except Exception as error:
    return False, None, str(error)


async def delete_expense_claim(session: AsyncSession, company_id: Any, user_id: Any, claim_id: str) -> dict[str, Any] | Failure:
  """Remove a registered claim. The booked verifikat is never deleted: it is reversed with a storno entry (BFL 5 kap
  5 §), then the register row goes. The receipt stays linked to the original entry. Paid claims are refused, as is
  one on a payslip that has left draft (a draft run's line goes first)."""
  company = str(company_id)
  try:
    async with session.begin_nested():
      claim = (
        (
          await session.execute(
            text("SELECT id, status, journal_entry_id FROM expense_claims WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
            {"id": claim_id, "c": company},
          )
        )
        .mappings()
        .first()
      )
  except DBAPIError as error:
    # A malformed id: PostgREST's 22P02 answered as an error, which the TS turned into DELETE_FAILED.
    return Failure("DELETE_FAILED", db_message(error))
  if claim is None:
    return Failure("NOT_FOUND")
  if claim["status"] == "paid":
    return Failure("ALREADY_PAID")

  ok, payslip, detail = await lookup_payslip_line(session, company, claim_id)
  if not ok:
    return Failure("DELETE_FAILED", detail)
  if payslip and payslip["run_status"] != "draft":
    return Failure("ON_PAYSLIP", f"claim {claim_id} is on salary run {payslip['salary_run_id']} ({payslip['run_status']})")
  if payslip:
    try:
      async with session.begin_nested():
        await session.execute(
          text("DELETE FROM salary_line_items WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"), {"id": payslip["line_id"], "c": company}
        )
    except DBAPIError as error:
      return Failure("DELETE_FAILED", db_message(error))

  entry_id = str(claim["journal_entry_id"]) if claim["journal_entry_id"] is not None else None
  if entry_id is None:
    # NULL either because the back-link write failed (the verifikat is still posted) or because the verifikat was
    # deleted (ON DELETE SET NULL). journal_entries keeps the reverse link, so it decides.
    sourced = (
      await session.execute(
        text("SELECT id FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND source_type = 'expense_claim' AND source_id = CAST(:id AS uuid)"),
        {"c": company, "id": claim_id},
      )
    ).scalar_one_or_none()
    if sourced is None:
      try:
        async with session.begin_nested():
          await session.execute(
            text("DELETE FROM expense_claims WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"), {"id": claim_id, "c": company}
          )
      except DBAPIError as error:
        return Failure("DELETE_FAILED", db_message(error))
      return {"ok": True, "reversal_entry_id": None}
    entry_id = str(sourced)

  # Retry safety: a previous attempt may have posted the storno but failed to delete the row.
  entry = (
    (
      await session.execute(
        text("SELECT status, reversed_by_id FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
        {"id": entry_id, "c": company},
      )
    )
    .mappings()
    .first()
  )
  if entry is not None and entry["status"] == "reversed":
    reversal_entry_id = str(entry["reversed_by_id"]) if entry["reversed_by_id"] is not None else None
  else:
    reversal = await engine.reverse_entry(session, company, user_id, entry_id, expense_claim_removal=True)
    reversal_entry_id = str(reversal["id"])

  try:
    async with session.begin_nested():
      await session.execute(text("DELETE FROM expense_claims WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"), {"id": claim_id, "c": company})
  except DBAPIError as error:
    # The storno is already posted; report the register desync loudly.
    return Failure("DELETE_FAILED", db_message(error))
  return {"ok": True, "reversal_entry_id": reversal_entry_id}


_PAYOUT_RPC_CODES = frozenset(
  {
    "NO_CLAIMS",
    "CLAIMS_NOT_FOUND",
    "ALREADY_PAID",
    "MIXED_CLAIMANTS",
    "MIXED_LIABILITY",
    "FISCAL_PERIOD_NOT_FOUND",
    "PERIOD_LOCKED",
    "ACCOUNT_NOT_IN_CHART",
    "INVALID_CASH_ACCOUNT",
    "FORBIDDEN",
    "TX_NOT_FOUND",
    "TX_ALREADY_BOOKED",
    "TX_CURRENCY",
    "TX_AMOUNT_MISMATCH",
    "ON_PAYSLIP",
  }
)


async def create_payout_batch(session: AsyncSession, company_id: Any, user_id: Any, input_: dict[str, Any]) -> dict[str, Any] | Failure:
  """Reimburse N registered claims for one claimant in one transfer, all inside create_expense_payout_batch (claims
  locked, verifikat posted, batch linked, claims paid; one transaction). A concurrent or retried request queues on the
  lock and is refused with ALREADY_PAID."""
  claim_ids = list(dict.fromkeys(str(i) for i in input_["claim_ids"]))
  if not claim_ids:
    return Failure("NO_CLAIMS")
  try:
    row = await create_expense_payout_batch(
      session,
      company_id,
      claim_ids,
      str(input_["payout_date"]),
      input_.get("cash_account"),
      input_.get("notes"),
      user_id,
      input_.get("transaction_id"),
    )
  except Exception as error:
    # Period-lock and lock-date triggers surface here as database errors; the route maps the trigger's own text.
    log.error("create_expense_payout_batch RPC error", companyId=str(company_id), code=sqlstate(error), message=db_message(error))  # noqa: TRY400
    return Failure("BATCH_INSERT_FAILED", db_message(error), error)
  if not row.get("ok"):
    code = row.get("code")
    details = row.get("details")
    return Failure(code if code in _PAYOUT_RPC_CODES else "BATCH_INSERT_FAILED", _json_detail(details) if details else code)
  if not row.get("batch_id") or not row.get("journal_entry_id"):
    return Failure("BATCH_INSERT_FAILED", "RPC returned ok without ids")
  return {
    "batch_id": row["batch_id"],
    "journal_entry_id": row["journal_entry_id"],
    "voucher_number": row.get("voucher_number"),
    "total_sek": round_ore(to_double(row.get("total_sek") or 0)),
    "claim_count": row.get("claim_count") or len(claim_ids),
  }


def _json_detail(details: Any) -> str:
  import json

  return json.dumps(details, separators=(",", ":"), ensure_ascii=False, default=str)


async def list_payout_batches(session: AsyncSession, company_id: Any) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("SELECT * FROM expense_payout_batches WHERE company_id = CAST(:c AS uuid) ORDER BY payout_date DESC"), {"c": str(company_id)}
  )
  return [pg_row(r) for r in rows.mappings()]
