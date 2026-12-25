"""The create_expense_payout_batch RPC (db_objects: purchasing, python_service; migration 20260904171000), ported by
purchasing.api.01 for POST /expense-claims/payouts and the bank-line match.

Books one reimbursement transfer for N registered expense claims atomically: locks the claims (and the bank
transaction when given), posts liability -> cash through the engine (draft, then commit_entry: the SQL's
commit_journal_entry), marks the claims paid and links the transaction. Refuses claims scheduled on a payslip line
(ON_PAYSLIP). The whole call runs in a savepoint, as the RPC ran in one transaction: a raise rolls the batch, the
verifikat and the claim updates back together.
"""

from collections.abc import Iterable
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping import engine
from api.common.business_event_links import link_business_events_to_draft
from api.common.js_regex import js_re
from api.supplier_invoices.rpc_common import RpcRaise, session_link_basis, session_user_id
from api.transactions.bank_booking_state import capture_bank_booking_context, lock_cash_account_booking_state

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))
_CASH_ACCOUNT = js_re(r"^19[0-9]{2}$")
_SERIES = js_re(r"^[A-Z]$")


def _refusal(code: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
  out: dict[str, Any] = {"ok": False, "code": code}
  if details is not None:
    out["details"] = details
  return out


async def create_expense_payout_batch(
  session: AsyncSession,
  company_id: UUID | str,
  claim_ids: list[str],
  payout_date: str,
  cash_account: str | None,
  notes: str | None = None,
  user_id: UUID | str | None = None,
  transaction_id: str | None = None,
  event_ids: Iterable[UUID | str | None] | None = None,
  event_mode: str | None = None,
) -> dict[str, Any]:
  """`event_ids`: the posting port's expense.paid_out events, one per claim, linked to the verifikat before its number."""
  async with session.begin_nested():
    return await _create(session, str(company_id), claim_ids, payout_date, cash_account, notes, user_id, transaction_id, event_ids, event_mode)


async def _create(
  session: AsyncSession,
  company: str,
  claim_ids: list[str],
  payout_date: str,
  cash_account: str | None,
  notes: str | None,
  user_id: UUID | str | None,
  transaction_id: str | None,
  event_ids: Iterable[UUID | str | None] | None,
  event_mode: str | None,
) -> dict[str, Any]:
  # A signed-in caller is pinned to itself; p_user_id is honored only on a service path (auth.role() = service_role).
  caller = session_user_id(session) or user_id
  if caller is None:
    return _refusal("FORBIDDEN")
  # The expense tables' write policies (owner/admin/member), explicit because the RPC bypassed RLS.
  member = (
    await session.execute(
      text("SELECT 1 FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid) AND role IN ('owner', 'admin', 'member')"),
      {"c": company, "u": str(caller)},
    )
  ).first()
  if member is None:
    return _refusal("FORBIDDEN")

  ids = list(dict.fromkeys(str(i) for i in claim_ids))
  if not ids:
    return _refusal("NO_CLAIMS")
  if cash_account is None or _CASH_ACCOUNT.search(cash_account) is None:
    return _refusal("INVALID_CASH_ACCOUNT")

  await lock_cash_account_booking_state(session, company)

  # Lock the claims: a concurrent caller for the same rows queues here and then reads them as 'paid'.
  claims = (
    (
      await session.execute(
        text("""
          SELECT ec.id, ec.status, ec.employee_id, ec.claimant_name, ec.liability_account, ec.amount_sek
            FROM expense_claims ec
           WHERE ec.id = ANY(:ids) AND ec.company_id = CAST(:c AS uuid)
           ORDER BY ec.id FOR UPDATE
        """).bindparams(_IDS),
        {"ids": ids, "c": company},
      )
    )
    .mappings()
    .all()
  )
  count = 0
  first: dict[str, Any] | None = None
  claimant_key = ""
  total = Decimal(0)
  for claim in claims:
    count += 1
    if claim["status"] != "registered":
      return _refusal("ALREADY_PAID", {"claim_id": str(claim["id"])})
    # A claim on a payslip line is repaid by that salary run (#2331): a bank transfer on top would pay twice.
    payslip = (
      (
        await session.execute(
          text("""
            SELECT sr.id AS salary_run_id, sr.period_year, sr.period_month, sr.status
              FROM salary_line_items sli
              JOIN salary_run_employees sre ON sre.id = sli.salary_run_employee_id
              JOIN salary_runs sr ON sr.id = sre.salary_run_id
             WHERE sli.source_expense_claim_id = :id AND sli.company_id = CAST(:c AS uuid)
             LIMIT 1
          """),
          {"id": claim["id"], "c": company},
        )
      )
      .mappings()
      .first()
    )
    if payslip is not None and payslip["salary_run_id"] is not None:
      return _refusal(
        "ON_PAYSLIP",
        {
          "claim_id": str(claim["id"]),
          "salary_run_id": str(payslip["salary_run_id"]),
          "salary_run_status": payslip["status"],
          "period": f"{payslip['period_year']}-{str(payslip['period_month']).rjust(2, '0')}",
        },
      )
    key = str(claim["employee_id"]) if claim["employee_id"] is not None else "name:" + claim["claimant_name"].strip(" ").lower()
    if first is None:
      first = dict(claim)
      claimant_key = key
    else:
      if key != claimant_key:
        return _refusal("MIXED_CLAIMANTS")
      if claim["liability_account"] != first["liability_account"]:
        return _refusal("MIXED_LIABILITY")
    total += claim["amount_sek"]

  if count != len(ids) or first is None:
    return _refusal("CLAIMS_NOT_FOUND")

  # Bank-line mode: the transfer repaying these claims, locked with them. Its amount must equal the claims exactly.
  if transaction_id is not None:
    tx = (
      (
        await session.execute(
          text("SELECT id, amount, currency, date FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) FOR UPDATE"),
          {"id": transaction_id, "c": company},
        )
      )
      .mappings()
      .first()
    )
    if tx is None:
      return _refusal("TX_NOT_FOUND")
    if (await session.execute(text("SELECT public.is_transaction_booked(:id)"), {"id": tx["id"]})).scalar_one():
      return _refusal("TX_ALREADY_BOOKED")
    if (tx["currency"] or "SEK").upper() != "SEK":
      return _refusal("TX_CURRENCY", {"currency": tx["currency"]})
    if tx["amount"] >= 0 or round(-tx["amount"], 2) != total:
      return _refusal("TX_AMOUNT_MISMATCH", {"transaction_amount": float(tx["amount"]), "claims_total": float(total)})

  # The open fiscal year covering the payout date (mirrors engine.findFiscalPeriod).
  period = (
    (
      await session.execute(
        text("""
          SELECT id, locked_at FROM fiscal_periods
           WHERE company_id = CAST(:c AS uuid) AND period_start <= CAST(CAST(:d AS text) AS date) AND period_end >= CAST(CAST(:d AS text) AS date)
             AND is_closed = false
           ORDER BY period_start DESC LIMIT 1
        """),
        {"c": company, "d": payout_date},
      )
    )
    .mappings()
    .first()
  )
  if period is None:
    return _refusal("FISCAL_PERIOD_NOT_FOUND")
  if period["locked_at"] is not None:
    return _refusal("PERIOD_LOCKED", {"fiscal_period_id": str(period["id"])})

  liability = first["liability_account"]
  # An enskild firma owner's claim sits on 2018 (egen insättning); its repayment is an eget uttag on 2013.
  debit = "2013" if liability == "2018" else liability
  for account in (cash_account, debit):
    active = (
      await session.execute(
        text("SELECT 1 FROM chart_of_accounts WHERE company_id = CAST(:c AS uuid) AND account_number = :a AND COALESCE(is_active, true)"),
        {"c": company, "a": account},
      )
    ).first()
    if active is None:
      return _refusal("ACCOUNT_NOT_IN_CHART", {"account": account})

  # The voucher series: the per-source-type default from company_settings, 'A' otherwise.
  series_raw = (
    await session.execute(
      text("SELECT default_voucher_series_per_source_type ->> 'expense_payout' FROM company_settings WHERE company_id = CAST(:c AS uuid)"), {"c": company}
    )
  ).scalar_one_or_none()
  series = series_raw if isinstance(series_raw, str) and _SERIES.search(series_raw) is not None else "A"

  description = f"Utbetalning utlägg: {first['claimant_name']} ({count} st)"
  batch_id = str(uuid4())
  await session.execute(
    text("""
      INSERT INTO expense_payout_batches (id, company_id, user_id, employee_id, claimant_name, payout_date, cash_account, liability_account, total_sek, notes)
      VALUES (CAST(:id AS uuid), CAST(:c AS uuid), CAST(:u AS uuid), :e, :name, CAST(CAST(:d AS text) AS date), :cash, :liability, :total, :notes)
    """),
    {
      "id": batch_id,
      "c": company,
      "u": str(caller),
      "e": first["employee_id"],
      "name": first["claimant_name"],
      "d": payout_date,
      "cash": cash_account,
      "liability": liability,
      "total": total,
      "notes": notes,
    },
  )

  bank_context = await capture_bank_booking_context(session, company, [transaction_id]) if transaction_id is not None else []
  draft = await engine.create_draft_entry(
    session,
    company,
    str(caller),
    {
      "fiscal_period_id": str(period["id"]),
      "entry_date": payout_date,
      "description": description,
      "source_type": "expense_payout",
      "source_id": batch_id,
      "voucher_series": series,
      "bank_booking_context": bank_context,
      "lines": [
        {"account_number": debit, "debit_amount": total, "credit_amount": Decimal(0), "currency": "SEK", "line_description": description},
        {"account_number": cash_account, "debit_amount": Decimal(0), "credit_amount": total, "currency": "SEK", "line_description": description},
      ],
    },
    # The RPC inserted its lines as they were; no dimension registry ran on them.
    replay_dimensions=True,
  )
  await link_business_events_to_draft(session, company, str(draft["id"]), event_ids, "produced", event_mode)
  committed = await engine.commit_entry(session, company, str(caller), draft["id"], function_commit=True)
  entry_id = str(draft["id"])

  await session.execute(
    text("UPDATE expense_payout_batches SET journal_entry_id = CAST(:je AS uuid) WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
    {"je": entry_id, "id": batch_id, "c": company},
  )
  marked = (
    await session.execute(
      text(
        "UPDATE expense_claims SET status = 'paid', payout_batch_id = CAST(:b AS uuid)"
        + " WHERE id = ANY(:ids) AND company_id = CAST(:c AS uuid) AND status = 'registered' RETURNING id"
      ).bindparams(_IDS),
      {"b": batch_id, "ids": ids, "c": company},
    )
  ).all()
  if len(marked) != len(ids):
    raise RpcRaise(f"create_expense_payout_batch: marked {len(marked)} of {len(ids)} claims paid")

  if transaction_id is not None:
    # The bulk-book RPCs' stamp: the 1:1 pointer plus is_business, so every "unbooked" predicate drops the row.
    linked = (
      await session.execute(
        text("""
          UPDATE transactions SET journal_entry_id = CAST(:je AS uuid), is_business = TRUE, reconciliation_method = 'manual',
                 link_basis = :basis, link_evidence = NULL, updated_at = now()
           WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid) AND journal_entry_id IS NULL
          RETURNING id
        """),
        {"je": entry_id, "id": transaction_id, "c": company, "basis": await session_link_basis(session, "user_confirmed")},
      )
    ).all()
    if len(linked) != 1:
      raise RpcRaise(f"create_expense_payout_batch: transaction {transaction_id} could not be linked")

  return {
    "ok": True,
    "batch_id": batch_id,
    "journal_entry_id": entry_id,
    "voucher_number": committed["voucher_number"],
    "total_sek": total,
    "claim_count": len(ids),
    "transaction_id": transaction_id,
  }
