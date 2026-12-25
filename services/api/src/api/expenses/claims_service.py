"""Expense claims (utlägg): port of src/lib/expenses/expense-claims-service.ts.

Out-of-pocket purchases booked against an owner/employee liability, reimbursed later in payout batches. Registering
a claim posts a verifikat immediately:

  Debit  expense account        (gross − VAT)
  Debit  2641 Ingående moms     (VAT, when > 0)
  Credit liability              (gross)  2893 owner / 2820 employee / 2018 EF

With reverse_charge (a service bought abroad without VAT) the verifikat also carries the fiktiv moms 2645 D / 2614 K and
the 45xx D / 4598 K basis pair.

A payout batch reimburses N registered claims for ONE claimant in one bank transfer (Debit liability, Credit 19xx).
Amounts are converted to SEK before booking; the original currency and rate are stored on the claim as provenance
(BFL: bokföring i redovisningsvalutan). All rounding through roundOre, on the TS's doubles.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import db_message, sqlstate
from api.agent import service as agent
from api.bookkeeping import engine, posting_port
from api.bookkeeping.document_service import link_to_journal_entry
from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.link_stamp import link_basis_columns
from api.bookkeeping.mapping_version import mapping_version
from api.bookkeeping.rows import pg_row
from api.bookkeeping.sql_posting_business_events import expense_payout_business_event
from api.common.dates import today_iso_stockholm
from api.common.invariants.account_number import ACCOUNT_NUMBER_RE
from api.common.js_json import js_stringify
from api.common.js_regex import js_re
from api.companies.entity_type import owner_settlement_account, parse_entity_type
from api.currency.currency_utils import sek_of_foreign
from api.currency.riksbanken import fetch_exchange_rate
from api.dimensions.resolver import merge_dimension_bags
from api.documents.inbox_item_claim import ClaimOptions, claim_inbox_item_for_entry, read_inbox_item_booking_state, release_inbox_item_claim
from api.expenses.expense_claim_vat import expense_claim_reverse_charge_lines
from api.money import from_double, round_ore, sum_ore, to_double
from api.salary import expense_claim_payout_state as payout_state
from api.salary import invalidate_calculation
from api.salary import service as salary

log = structlog.get_logger("expenses/claims")

# Result (P&L) accounts, classes 3-8: the lines a claim-level bag tags.
_RESULT_ACCOUNT = js_re(r"^[3-8]")
_ACCOUNT_NUMBER = js_re(ACCOUNT_NUMBER_RE)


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


def _sek(amount: Any, rate: float) -> Decimal:
  return round_ore(sek_of_foreign(to_double(amount), rate))


async def plan_expense_claim(session: AsyncSession, company_id: Any, input_: dict[str, Any], *, dry_run: bool = False) -> ExpenseClaimPlan | Failure:
  """Everything registration decides before it writes: the claimant and the liability account they are owed on, the
  SEK amounts, the fiscal year and the verifikat lines. Reads only, so it is also the dry run of a registration."""
  lines_in = input_.get("lines")
  amount = to_double(input_["amount"])
  vat_amount = to_double(input_.get("vat_amount") or 0)
  if not lines_in and (vat_amount < 0 or vat_amount >= amount):
    return Failure("VAT_EXCEEDS_AMOUNT")
  reverse_charge = input_.get("reverse_charge")
  if reverse_charge and (lines_in or vat_amount != 0):
    return Failure("INVALID_LINES", "reverse_charge books a receipt without VAT on the generated lines")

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
    if not line_balance(lines_in).balanced:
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
  amount_sek = _sek(amount, rate)
  # With custom lines the claim's displayed VAT is the actually debited 2641 side.
  if lines_in:
    vat_sek = sum_ore(_sek(_n(line.get("debit_amount")), rate) for line in lines_in if line["account_number"].startswith("2641"))
  else:
    vat_sek = _sek(vat_amount, rate)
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
          "debit_amount": _sek(line["debit_amount"], rate) if _n(line.get("debit_amount")) > 0 else Decimal(0),
          "credit_amount": amount_sek
          if line["account_number"] == liability
          else (_sek(line["credit_amount"], rate) if _n(line.get("credit_amount")) > 0 else Decimal(0)),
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
  if reverse_charge:
    # The cost account's chart row decides whether it reports ruta 20-24 itself, read as the declaration reads it.
    account = input_["expense_account"]
    cost_row = (
      (
        await session.execute(
          text("SELECT default_vat_treatment, default_vat_rate FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND account_number = :account"),
          {"c": str(company_id), "account": account},
        )
      )
      .mappings()
      .first()
    )
    reverse_charge_lines = expense_claim_reverse_charge_lines(amount_sek, reverse_charge, account, cost_row)
    if reverse_charge_lines is None:
      return Failure(
        "INVALID_LINES",
        f"expense_account {account} reports its own VAT box, which does not match reverse_charge {reverse_charge}: use an ordinary cost account",
      )
    lines.extend(reverse_charge_lines)
  lines.append({"account_number": liability, "debit_amount": Decimal(0), "credit_amount": amount_sek, "line_description": desc})
  return ExpenseClaimPlan(claimant_name, employee_id, liability, rate, amount_sek, vat_sek, fiscal_period_id, desc, lines)


def _magnitude(amount: Any) -> Decimal:
  return from_double(abs(to_double(amount)))


def _evidence(link_basis: LinkBasisColumns, **facts: Any) -> dict[str, Any]:
  evidence = {**facts, "link_basis": link_basis["link_basis"], "link_evidence": link_basis["link_evidence"]}
  return {key: value for key, value in evidence.items() if value is not None}


def _pending_operation_id(link_basis: LinkBasisColumns) -> str | None:
  return (link_basis["link_evidence"] or {}).get("pending_operation_id")


def expense_claim_business_event(claim_id: str, input_: Mapping[str, Any], plan: ExpenseClaimPlan, link_basis: LinkBasisColumns) -> dict[str, Any]:
  """The business event of a registered claim (kind expense.claimed), for the posting port. The claimant is a party only
  as an employee; an owner's claim names nobody, the claim row carries the name."""
  return {
    "kind": "expense.claimed",
    "category": None,
    "occurredOn": str(input_["expense_date"]),
    "subject": {"type": "expense_claim", "id": claim_id},
    "party": {"type": "employee", "id": plan.employee_id} if plan.employee_id else None,
    "currency": input_.get("currency") or "SEK",
    "amount": _magnitude(input_["amount"]),
    "amountSek": _magnitude(plan.amount_sek),
    "taxAmounts": [{"tax": "vat", "treatment": None, "amount_sek": plan.vat_sek}] if plan.vat_sek > 0 else [],
    "evidence": _evidence(link_basis, document_id=_text(input_.get("document_id")), inbox_item_id=_text(input_.get("inbox_item_id"))),
    "pendingOperationId": _pending_operation_id(link_basis),
    # The generated lines are this module's rules; a person's own lines are no automatic kontering.
    "mappingVersion": None if input_.get("lines") else mapping_version("expenseClaim"),
    "jurisdiction": "SE",
  }


def expense_claim_removal_business_event(claim_id: str, occurred_on: str, link_basis: LinkBasisColumns) -> dict[str, Any]:
  """The business event of a claim's removal: the storno of its verifikat (kind ledger.storno, linked with role
  reversal)."""
  return {
    "kind": "ledger.storno",
    "occurredOn": occurred_on,
    "subject": {"type": "expense_claim", "id": claim_id},
    "evidence": _evidence(link_basis),
    "pendingOperationId": _pending_operation_id(link_basis),
    "jurisdiction": "SE",
  }


def claim_receipt_document_id(input_: dict[str, Any], inbox_item_document_id: str | None) -> Any:
  """The receipt a claim's verifikat carries: the settled inbox item's own document, as every door that books an inbox
  item links it; document_id is the receipt of a claim without an item, or of an item that holds no document. The dry run
  and the registration answer the same receipt."""
  return inbox_item_document_id if inbox_item_document_id is not None else input_.get("document_id")


def _text(value: Any) -> str | None:
  return str(value) if value else None


async def register_expense_claim(session: AsyncSession, company_id: Any, user_id: Any, registration: dict[str, Any]) -> dict[str, Any] | Failure:
  """Insert the claim row, post its verifikat (source_id the claim) and link it back; then settle the inbox item with a
  compare-and-set and attach the receipt, best effort. Answers the claim row as stored (PostgREST JSON)."""
  planned = await plan_expense_claim(session, company_id, registration)
  if isinstance(planned, Failure):
    return planned
  plan = planned
  currency = registration.get("currency") or "SEK"
  company = str(company_id)

  # The inbox item this claim settles must not be booked already: registering the same underlag twice left two posted
  # verifikat (accounted#14). A pointer at a reversed verifikat is stale and is replaced.
  replaces_entry_id: str | None = None
  inbox_document_id: str | None = None
  inbox_item_id = _text(registration.get("inbox_item_id"))
  if inbox_item_id:
    booking = await read_inbox_item_booking_state(session, company, inbox_item_id)
    if booking["state"] == "error":
      return Failure("CLAIM_INSERT_FAILED", booking["error"].get("message"))
    if booking["state"] == "missing":
      return Failure("INBOX_ITEM_NOT_FOUND")
    if booking["state"] == "booked":
      return Failure("INBOX_ITEM_BOOKED")
    replaces_entry_id = booking["replaces"]
    inbox_document_id = booking.get("document_id")
    # The other half of this purchase is booked already: refused before anything is written.
    pair_booked = await agent.refuse_when_pair_booked(session, company_id, inbox_item_id)
    if pair_booked:
      return Failure("INBOX_ITEM_PAIR_BOOKED", pair_booked["message_sv"])
  # The item's document is the receipt, so a caller that sends only inbox_item_id still gets the underlag onto the
  # verifikat (crm#2018).
  document_id = _text(claim_receipt_document_id(registration, inbox_document_id))
  input_ = {**registration, "document_id": document_id}

  try:
    async with session.begin_nested():
      claim = (
        (
          await session.execute(
            text("""
              INSERT INTO expense_claims (company_id, user_id, employee_id, claimant_name, description, expense_date, amount_sek, vat_sek, currency,
                                          amount_in_currency, exchange_rate, expense_account, liability_account, document_id, metadata, status)
              VALUES (CAST(:c AS uuid), :u, CAST(:e AS uuid), :name, :description, CAST(CAST(:d AS text) AS date), :amount_sek, :vat_sek, :currency,
                      :aic, :rate, :expense_account, :liability, CAST(:doc AS uuid), CAST(:metadata AS jsonb),
                      'registered')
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
              "doc": document_id,
              "metadata": js_stringify({"inbox_item_id": inbox_item_id}),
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
    entry = await posting_port.post_journal_entry(
      session,
      company,
      user_id,
      event=lambda: expense_claim_business_event(claim_id, input_, plan, link_basis_columns("user_created")),
      input_={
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

  # Two registrations that both passed the read above each posted a verifikat; the loser takes its claim back out (storno
  # of its verifikat, the row removed) before it attaches anything, so the receipt stays on the winner's verifikat.
  # "Processed" is derived from created_journal_entry_id; the status column only tracks extraction.
  if inbox_item_id:
    item_claim = await claim_inbox_item_for_entry(session, company, inbox_item_id, journal_entry_id, ClaimOptions(expected=replaces_entry_id))
    if item_claim["status"] != "claimed":
      if item_claim["status"] == "failed":
        await release_inbox_item_claim(session, company, inbox_item_id, journal_entry_id, replaces_entry_id)
      try:
        undone = await delete_expense_claim(session, company, user_id, claim_id)
      except Exception as err:
        undone = Failure("DELETE_FAILED", str(err))
      if isinstance(undone, Failure):
        log.error(
          "expense claim lost its inbox item but could not be removed (manual storno needed)",
          error=undone.code,
          claim_id=claim_id,
          journal_entry_id=journal_entry_id,
          inbox_item_id=inbox_item_id,
          detail=undone.detail,
        )
      return Failure("INBOX_ITEM_BOOKED") if item_claim["status"] == "taken" else Failure("CLAIM_INSERT_FAILED", item_claim["error"].get("message"))

  if document_id:
    try:
      await _attach_receipt(session, company, claim_id, document_id, journal_entry_id)
    except Exception as err:
      log.warning(
        "expense claim receipt could not be attached to the verifikat",
        claim_id=claim_id,
        document_id=document_id,
        journal_entry_id=journal_entry_id,
        error=str(err),
      )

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
  # The claim's verifikat was booked from this receipt.
  basis = link_basis_columns("user_created")
  if anchored_to is None:
    await link_to_journal_entry(session, company, document_id, journal_entry_id, basis)
  elif anchored_to != journal_entry_id:
    # Anchored to another verifikat (typically a stornoed booking this claim replaces). BFL 5 kap 6 § forbids
    # re-pointing an anchored document: reference the same stored file from a new attachment row instead.
    async with session.begin_nested():
      copy_id = (
        await session.execute(
          text("""
            INSERT INTO document_attachments (company_id, user_id, storage_path, file_name, file_size_bytes, mime_type, sha256_hash, uploaded_by,
                                              upload_source, journal_entry_id, link_basis, link_evidence)
            VALUES (CAST(:c AS uuid), :u, :path, :name, :size, :mime, :sha, :by, :source, CAST(:je AS uuid), :basis, CAST(:evidence AS jsonb))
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
            "basis": basis["link_basis"],
            "evidence": js_stringify(basis["link_evidence"]) if basis["link_evidence"] is not None else None,
          },
        )
      ).scalar_one()
    await session.execute(
      text("UPDATE expense_claims SET document_id = :doc WHERE id = :id AND company_id = CAST(:c AS uuid)"), {"doc": copy_id, "id": claim_id, "c": company}
    )


async def list_expense_claims(session: AsyncSession, company_id: Any, *, status: str | None = None) -> list[dict[str, Any]]:
  """`select('*, document:document_attachments(id, file_name), batch:expense_payout_batches(id, payout_date,
  journal_entry_id)')`, newest expense first, id as the unique tiebreaker. Each claim says whether it waits for a payout
  and, when it is on a payslip instead, which salary run repays it, so no reader decides that from the status alone."""
  where = "ec.company_id = CAST(:c AS uuid)" + (" AND ec.status = :status" if status else "")
  rows = await session.execute(
    text(f"""
      SELECT ec.*,
             (SELECT json_build_object('id', d.id, 'file_name', d.file_name) FROM document_attachments d WHERE d.id = ec.document_id) AS document,
             (SELECT json_build_object('id', b.id, 'payout_date', b.payout_date, 'journal_entry_id', b.journal_entry_id)
                FROM expense_payout_batches b WHERE b.id = ec.payout_batch_id) AS batch
        FROM expense_claims ec WHERE {where}
       ORDER BY ec.expense_date DESC, ec.created_at DESC, ec.id ASC
    """),
    {"c": str(company_id), "status": status},
  )
  return await payout_state.with_expense_claim_payout_state(session, company_id, [pg_row(r) for r in rows.mappings()])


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
    invalidated = await invalidate_calculation.invalidate_run_calculation(session, company, salary_run_id=payslip["salary_run_id"])
    if invalidated:
      return Failure("DELETE_FAILED", invalidated["details"]["message"])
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
    # The claim goes right after its verifikat, so the reversal hook that refuses a storno of it while the claim stands
    # lets this one through.
    reversal = await posting_port.reverse_journal_entry(
      session,
      company,
      user_id,
      entry_id=entry_id,
      options={"expenseClaimRemoval": True},
      event=lambda: expense_claim_removal_business_event(claim_id, today_iso_stockholm(), link_basis_columns("user_created")),
      role="reversal",
    )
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
  locked, verifikat posted, batch linked, claims paid; one transaction), called through the posting port's SQL step and
  the engine door. A concurrent or retried request queues on the lock and is refused with ALREADY_PAID. While the port is
  on, one expense.paid_out event per claim is recorded first."""
  claim_ids = list(dict.fromkeys(str(i) for i in input_["claim_ids"]))
  if not claim_ids:
    return Failure("NO_CLAIMS")
  try:
    business_events = await posting_port.record_events_for_sql(session, company_id, events=lambda: _payout_events(session, company_id, claim_ids, input_))
  except Exception as error:
    # strict: an event that could not be recorded stops the payout before any number.
    log.error("create_expense_payout_batch business events not recorded (strict)", companyId=str(company_id), error=str(error))  # noqa: TRY400
    return Failure("BATCH_INSERT_FAILED", str(error), error)

  payout = {
    "claim_ids": claim_ids,
    "payout_date": str(input_["payout_date"]),
    "cash_account": input_.get("cash_account"),
    "notes": input_.get("notes"),
    "transaction_id": input_.get("transaction_id"),
    **({"business_events": business_events} if business_events else {}),
  }
  try:
    row = await posting_port.commit_sql_posting(session, company_id, user_id, fn="create_expense_payout_batch", args=[payout])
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


async def _payout_events(session: AsyncSession, company_id: Any, claim_ids: list[str], input_: Mapping[str, Any]) -> list[dict[str, Any]]:
  """One expense.paid_out per claim in the order of claim_ids; none when a claim is not there (the RPC then refuses as
  before)."""
  rows = await session.execute(
    text(
      "SELECT id::text AS id, employee_id::text AS employee_id, amount_sek, document_id::text AS document_id FROM expense_claims"
      + " WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(CAST(:ids AS text[]) AS uuid[]))"
    ),
    {"c": str(company_id), "ids": claim_ids},
  )
  by_id = {row["id"]: row for row in rows.mappings()}
  if any(id_ not in by_id for id_ in claim_ids):
    return []
  link_basis = link_basis_columns("user_created")
  return [
    expense_payout_business_event(
      by_id[id_],  # type: ignore[arg-type]
      payout_date=str(input_["payout_date"]),
      bank_line=bool(input_.get("transaction_id")),
      link_basis=link_basis,
    )
    for id_ in claim_ids
  ]


def _json_detail(details: Any) -> str:
  import json

  return json.dumps(details, separators=(",", ":"), ensure_ascii=False, default=str)


async def list_payout_batches(session: AsyncSession, company_id: Any) -> list[dict[str, Any]]:
  rows = await session.execute(
    text("SELECT * FROM expense_payout_batches WHERE company_id = CAST(:c AS uuid) ORDER BY payout_date DESC"), {"c": str(company_id)}
  )
  return [pg_row(r) for r in rows.mappings()]
