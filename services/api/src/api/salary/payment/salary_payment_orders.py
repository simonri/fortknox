"""The draft bank payments of a salary run (port of the create_salary_payment_orders RPC, called by
src/lib/salary/payment/pay-via-bank.ts): one draft order per employee with a positive payable amount
(salary_run_payable_amounts), to the account on the employee card. The amounts and accounts are read here, never passed.
Answers `{"ok": True, "orders", "replaced_draft_ids"}` or `{"ok": False, "code", "details"?}`; a caller without a write
role in the company raises (SQLSTATE 42501, as the function did)."""

from collections.abc import Mapping
from typing import Any

from api.bookkeeping.rows import pg_error_message
from api.common.db_error import db_error
from api.common.js_json import js_stringify, to_js_value
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

# A salary payment that is approved, at the bank or executed: its employee is not paid again.
IN_PAYMENT_STATUSES = ("approved", "submitted", "awaiting_signature", "awaiting_second_signer", "accepted", "executed")

_LIVE_PER_EMPLOYEE = "uq_payment_orders_live_salary_per_employee"

# Who is paid: every employee with a positive payable amount and no payment approved, at the bank or executed. A payment
# that was rejected, failed or cancelled leaves the employee to be paid again; a draft nobody approved is replaced. An
# overpaid employee (a negative payable) is never paid.
_PAYEES_SQL = text(r"""
  SELECT x.employee_id, x.amount, x.clearing, x.account, x.name,
         x.clearing ~ '^[0-9]{4,5}$' AND x.account ~ '^[0-9]{1,17}$' AS payable_account
    FROM (
      SELECT pa.employee_id, pa.payable AS amount,
             regexp_replace(coalesce(e.clearing_number, ''), '\D', '', 'g') AS clearing,
             regexp_replace(coalesce(e.bank_account_number, ''), '\D', '', 'g') AS account,
             left(btrim(coalesce(e.first_name, '') || ' ' || coalesce(e.last_name, '')), 140) AS name
        FROM public.salary_run_payable_amounts(:c, :run) pa
        JOIN employees e ON e.id = pa.employee_id AND e.company_id = :c
       WHERE pa.payable > 0
         AND NOT EXISTS (
           SELECT 1 FROM payment_orders po
            WHERE po.company_id = :c AND po.salary_run_id = :run AND po.employee_id = pa.employee_id AND po.purpose = 'salary'
              AND po.status = ANY(CAST(:in_payment AS text[])))
    ) x
   ORDER BY x.name, x.employee_id
""")

_INSERT_SQL = text("""
  WITH inserted AS (
    INSERT INTO payment_orders (
      company_id, user_id, purpose, supplier_invoice_id, salary_run_id, employee_id, status, amount, currency,
      requested_execution_date, cash_account_id, debtor_snapshot, payee_type, payee_clearing, payee_account, payee_name,
      payee_source, payee_check, reference_type, reference, idempotency_key)
    SELECT :c, :u, 'salary', NULL, :run, p.employee_id, 'draft', p.amount, 'SEK',
           CAST(CAST(:day AS text) AS date), :account, CAST(:debtor AS jsonb), 'bank_account', p.clearing, p.account,
           CASE WHEN p.name = '' THEN '-' ELSE p.name END, 'employee',
           CASE WHEN EXISTS (
             SELECT 1 FROM payment_orders prior
              WHERE prior.company_id = :c AND prior.purpose = 'salary' AND prior.employee_id = p.employee_id AND prior.status = 'executed'
                AND prior.payee_clearing = p.clearing AND prior.payee_account = p.account) THEN 'known' ELSE 'unchecked' END,
           'message', btrim(:reference), :key || ':' || p.employee_id::text
      FROM unnest(CAST(:employees AS uuid[]), CAST(:amounts AS numeric[]), CAST(:clearings AS text[]), CAST(:accounts AS text[]), CAST(:names AS text[]))
             AS p(employee_id, amount, clearing, account, name)
    RETURNING *
  ), events AS (
    INSERT INTO payment_order_events (company_id, payment_order_id, event_type, to_status, actor_user_id)
    SELECT :c, i.id, 'created', 'draft', :u FROM inserted i
  )
  SELECT to_jsonb(i) AS "order" FROM inserted i ORDER BY i.payee_name, i.id
""")


def _refused(code: str, details: Any = None) -> dict[str, Any]:
  return {"ok": False, "code": code} if details is None else {"ok": False, "code": code, "details": details}


async def create_salary_payment_orders(
  session: AsyncSession,
  *,
  company_id: Any,
  salary_run_id: str,
  cash_account_id: str,
  debtor_snapshot: Mapping[str, Any],
  requested_execution_date: str,
  reference: str | None,
  idempotency_key: str | None,
  confirmed_unpaid: bool,
  user_id: Any,
) -> dict[str, Any]:
  scope = {"c": company_id, "run": salary_run_id}
  role = (await session.execute(text("SELECT role FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": company_id, "u": user_id})).scalar()
  if role not in ("owner", "admin", "member"):
    raise db_error({"code": "42501", "message": f"unauthorized: caller has no write role in company {company_id}"}, None)

  # Never in a sandbox company: the service refuses first, and the sandbox teardown refuses on purpose to unwind a
  # payment order.
  if (await session.execute(text("SELECT 1 FROM company_settings WHERE company_id = :c AND is_sandbox"), {"c": company_id})).first():
    return _refused("sandbox", "bank payments are not available in a sandbox company")

  # The key leaves room for the colon and the employee id within the column's 200 characters.
  if idempotency_key is None or not 1 <= len(idempotency_key) <= 160:
    return _refused("invalid_payload", "run, cash account, debtor, execution date and idempotency_key are required")
  if reference is None or not 1 <= len(reference.strip(" ")) <= 140:
    return _refused("invalid_payload", "the message is 1 to 140 characters")

  # The run, locked: a second preparation, an unapprove and the paid step queue behind this one.
  run = (
    (
      await session.execute(
        text("SELECT status, to_jsonb(payment_file_generated_at) AS file_at FROM salary_runs WHERE id = :run AND company_id = :c FOR UPDATE"), scope
      )
    )
    .mappings()
    .first()
  )
  if run is None:
    return _refused("run_not_found")

  # Replays: an existing key returns its orders, but only salary orders of this run; a key used for anything else is a
  # caller bug.
  existing = (
    (
      await session.execute(
        text("""
          SELECT po.id::text AS id, to_jsonb(po) AS "order",
                 po.purpose IS DISTINCT FROM 'salary' OR po.salary_run_id IS DISTINCT FROM CAST(:run AS uuid) AS mismatch
            FROM payment_orders po
           WHERE po.company_id = :c AND left(po.idempotency_key, length(CAST(:key AS text)) + 1) = CAST(:key AS text) || ':'
           ORDER BY po.created_at, po.id
        """),
        {**scope, "key": idempotency_key},
      )
    )
    .mappings()
    .all()
  )
  mismatch = next((row["id"] for row in existing if row["mismatch"]), None)
  if mismatch is not None:
    return _refused("idempotency_mismatch", {"idempotency_key": idempotency_key, "payment_order_id": mismatch})
  if existing:
    return {"ok": True, "orders": [row["order"] for row in existing], "replaced_draft_ids": []}

  # A run that is not approved may already be paid: the book step marks it paid by itself, and a payment file may have
  # paid it. The person confirms it was not before anything is prepared.
  if run["status"] not in ("approved", "paid", "booked"):
    return _refused("run_not_payable", {"status": run["status"]})
  if (run["status"] != "approved" or run["file_at"] is not None) and not confirmed_unpaid:
    return _refused("confirmation_required", {"status": run["status"], "payment_file_generated_at": run["file_at"]})

  payees = (await session.execute(_PAYEES_SQL, {**scope, "in_payment": list(IN_PAYMENT_STATUSES)})).mappings().all()
  if not payees:
    live = (
      await session.execute(
        text(
          "SELECT count(*) FROM payment_orders WHERE company_id = :c AND salary_run_id = :run AND purpose = 'salary' "
          + "AND status = ANY(CAST(:in_payment AS text[]))"
        ),
        {**scope, "in_payment": list(IN_PAYMENT_STATUSES)},
      )
    ).scalar_one()
    return _refused("nothing_to_pay", {"in_payment": live})

  # Every payee needs a domestic account the order can carry. The service names a wrong one first
  # (payee_account_problem); this is the last word on its shape, before anything is written.
  missing = [{"employee_id": str(p["employee_id"]), "name": p["name"]} for p in payees if not p["payable_account"]]
  if missing:
    return _refused("employee_bank_missing", {"employees": missing})

  # A race the lock above did not see ends in a clean refusal, not an error. The function kept the cancelled drafts then;
  # so does this: only the insert is in the savepoint.
  replaced = await _cancel_drafts(session, scope, user_id)
  try:
    async with session.begin_nested():
      orders = (
        await session.execute(
          _INSERT_SQL,
          {
            **scope,
            "u": user_id,
            "account": cash_account_id,
            "debtor": js_stringify(to_js_value(dict(debtor_snapshot))),
            "day": requested_execution_date,
            "reference": reference,
            "key": idempotency_key,
            "employees": [p["employee_id"] for p in payees],
            "amounts": [p["amount"] for p in payees],
            "clearings": [p["clearing"] for p in payees],
            "accounts": [p["account"] for p in payees],
            "names": [p["name"] for p in payees],
          },
        )
      ).scalars()
      return {"ok": True, "orders": list(orders), "replaced_draft_ids": replaced}
  except IntegrityError as error:
    if _LIVE_PER_EMPLOYEE in pg_error_message(error):
      return _refused("already_in_payment", {})
    raise


async def _cancel_drafts(session: AsyncSession, scope: dict[str, Any], user_id: Any) -> list[str]:
  """The run's drafts nobody approved go first: the unique index allows one live order per employee, and the latest
  preparation wins."""
  cancelled = (
    await session.execute(
      text("""
        WITH cancelled AS (
          UPDATE payment_orders SET status = 'cancelled', cancelled_at = now(), cancelled_by = :u
           WHERE company_id = :c AND salary_run_id = :run AND purpose = 'salary' AND status = 'draft'
          RETURNING id
        ), events AS (
          INSERT INTO payment_order_events (company_id, payment_order_id, event_type, from_status, to_status, actor_user_id, detail)
          SELECT :c, id, 'cancelled', 'draft', 'cancelled', :u, jsonb_build_object('replaced_by_new_draft', true) FROM cancelled
        )
        SELECT id::text FROM cancelled
      """),
      {**scope, "u": user_id},
    )
  ).scalars()
  return list(cancelled)
