"""The settle_expense_claims_via_salary_run RPC (db_objects: purchasing, python_service; migration
20260906210300_utlagg_via_lon), called by src/lib/salary/book-run.ts once the salary verifikat is posted.

Marks the expense claims behind a booked run's expense_reimbursement lines paid: one expense_payout_batches row per
(employee, liability account) pointing at the salary verifikat, no verifikat of its own. Every claim is locked and
validated before any write; a claim already settled by this run's salary entry counts as already_settled, so a retry
is idempotent. The whole call runs in a savepoint, as the RPC ran in one transaction.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from api.supplier_invoices.rpc_common import RpcRaise, session_user_id

_IDS = bindparam("ids", type_=ARRAY(PG_UUID(as_uuid=False)))

_CLAIM_LINES = """
  FROM salary_line_items sli
  JOIN salary_run_employees sre ON sre.id = sli.salary_run_employee_id
  JOIN expense_claims ec ON ec.id = sli.source_expense_claim_id AND ec.company_id = sli.company_id
 WHERE sre.salary_run_id = CAST(:run AS uuid)
   AND sli.company_id = CAST(:c AS uuid)
   AND sli.source_expense_claim_id IS NOT NULL
"""


def _text(value: Any) -> str | None:
  return None if value is None else str(value)


def _refusal(code: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
  out: dict[str, Any] = {"ok": False, "code": code}
  if details is not None:
    out["details"] = details
  return out


async def settle_expense_claims_via_salary_run(
  session: AsyncSession, company_id: UUID | str, salary_run_id: UUID | str, user_id: UUID | str | None = None
) -> dict[str, Any]:
  async with session.begin_nested():
    return await _settle(session, str(company_id), str(salary_run_id), user_id)


async def _settle(session: AsyncSession, company: str, run_id: str, user_id: UUID | str | None) -> dict[str, Any]:
  # A signed-in caller is pinned to itself; p_user_id is honored only on a service path (auth.role() = service_role).
  caller = session_user_id(session) or user_id
  if caller is None:
    return _refusal("FORBIDDEN")
  member = (
    await session.execute(
      text("SELECT 1 FROM company_members WHERE company_id = CAST(:c AS uuid) AND user_id = CAST(:u AS uuid) AND role IN ('owner', 'admin', 'member')"),
      {"c": company, "u": str(caller)},
    )
  ).first()
  if member is None:
    return _refusal("FORBIDDEN")

  # The run is locked for the duration so two callers (a retry, the MCP path and the dashboard at once) serialize on it.
  run = (
    (
      await session.execute(
        text("""
          SELECT sr.id, sr.status, sr.salary_entry_id, sr.payment_date, sr.period_year, sr.period_month
            FROM salary_runs sr
           WHERE sr.id = CAST(:run AS uuid) AND sr.company_id = CAST(:c AS uuid)
             FOR UPDATE
        """),
        {"run": run_id, "c": company},
      )
    )
    .mappings()
    .first()
  )
  if run is None:
    return _refusal("SALARY_RUN_NOT_FOUND")
  if run["status"] != "booked" or run["salary_entry_id"] is None:
    return _refusal("SALARY_RUN_NOT_BOOKED", {"status": run["status"]})
  salary_entry_id = run["salary_entry_id"]
  posted = (
    await session.execute(
      text("""
        SELECT 1 FROM journal_entries je
         WHERE je.id = :je AND je.company_id = CAST(:c AS uuid) AND je.status = 'posted'
           AND je.source_type = 'salary_payment' AND je.source_id = CAST(:run AS uuid)
      """),
      {"je": salary_entry_id, "c": company, "run": run_id},
    )
  ).first()
  if posted is None:
    return _refusal("SALARY_ENTRY_NOT_POSTED")

  period = f"{run['period_year']}-{str(run['period_month']).rjust(2, '0')}"

  # Lock the claims behind this run's lines and validate every one before writing anything. A claim already settled by
  # THIS run (retry after a partial failure) is fine; one paid any other way is a refusal, since the salary verifikat
  # already debited 2820 for it.
  lines = (
    await session.execute(
      text(f"""
        SELECT sli.amount AS line_amount, sre.employee_id AS line_employee_id, ec.id AS claim_id, ec.status,
               ec.employee_id AS claim_employee_id, ec.amount_sek, ec.payout_batch_id,
               round(sli.amount, 2) <> ec.amount_sek AS amount_differs
        {_CLAIM_LINES}
         ORDER BY ec.id
           FOR UPDATE OF ec
      """),
      {"run": run_id, "c": company},
    )
  ).mappings()
  already = 0
  for line in lines.all():
    if line["status"] == "paid":
      own = (
        await session.execute(
          text("SELECT 1 FROM expense_payout_batches b WHERE b.id = :b AND b.company_id = CAST(:c AS uuid) AND b.journal_entry_id = :je"),
          {"b": line["payout_batch_id"], "c": company, "je": salary_entry_id},
        )
      ).first()
      if own is not None:
        already += 1
        continue
      return _refusal("CLAIM_NOT_OPEN", {"claim_id": str(line["claim_id"])})
    if line["claim_employee_id"] != line["line_employee_id"]:
      return _refusal("CLAIM_EMPLOYEE_MISMATCH", {"claim_id": str(line["claim_id"])})
    if line["amount_differs"]:
      return _refusal("CLAIM_AMOUNT_MISMATCH", {"claim_id": str(line["claim_id"]), "line_amount": line["line_amount"], "claim_amount": line["amount_sek"]})

  # One batch per person (the batch table's unit: one claimant, one liability account), pointing at the salary
  # verifikat. The cash side is the salary entry's 1930 net-pay credit.
  groups = (
    await session.execute(
      text(f"""
        SELECT sre.employee_id, max(ec.claimant_name) AS claimant_name, ec.liability_account,
               sum(ec.amount_sek) AS total_sek, array_agg(ec.id ORDER BY ec.id)::text[] AS claim_ids,
               count(*)::integer AS claim_count
        {_CLAIM_LINES}
           AND ec.status = 'registered'
         GROUP BY sre.employee_id, ec.liability_account
         ORDER BY sre.employee_id, ec.liability_account
      """),
      {"run": run_id, "c": company},
    )
  ).mappings()
  batches: list[dict[str, Any]] = []
  settled = 0
  total = Decimal(0)
  for group in groups.all():
    batch_id = str(uuid4())
    await session.execute(
      text("""
        INSERT INTO expense_payout_batches
          (id, company_id, user_id, employee_id, claimant_name, payout_date, cash_account, liability_account, total_sek, journal_entry_id, notes)
        VALUES (CAST(:id AS uuid), CAST(:c AS uuid), CAST(:u AS uuid), :e, :name, :d, '1930', :liability, :total, :je, :notes)
      """),
      {
        "id": batch_id,
        "c": company,
        "u": str(caller),
        "e": group["employee_id"],
        "name": group["claimant_name"],
        "d": run["payment_date"],
        "liability": group["liability_account"],
        "total": group["total_sek"],
        "je": salary_entry_id,
        "notes": "Utbetalt via lön " + period,
      },
    )
    marked = (
      await session.execute(
        text("""
          UPDATE expense_claims SET status = 'paid', payout_batch_id = CAST(:b AS uuid)
           WHERE id = ANY(:ids) AND company_id = CAST(:c AS uuid) AND status = 'registered'
        """).bindparams(_IDS),
        {"b": batch_id, "ids": list(group["claim_ids"]), "c": company},
      )
    ).rowcount  # type: ignore[attr-defined]
    if marked != group["claim_count"]:
      # Cannot happen while the rows are locked above; the raise rolls every batch of this call back together.
      raise RpcRaise(f"settle_expense_claims_via_salary_run: marked {marked} of {group['claim_count']} claims paid")
    settled += marked
    total += group["total_sek"]
    batches.append({"batch_id": batch_id, "employee_id": _text(group["employee_id"]), "total_sek": group["total_sek"], "claim_count": group["claim_count"]})

  return {
    "ok": True,
    "salary_run_id": run_id,
    "journal_entry_id": str(salary_entry_id),
    "batches": batches,
    "claim_count": settled,
    "already_settled": already,
    "total_sek": total,
  }
