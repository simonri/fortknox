# ruff: noqa: E501 (the seeding and snapshot statements are kept on single lines)
"""DB-level parity for complete_bokio_supplier_invoice and settle_expense_claims_via_salary_run (PLAN §6.2: a function
that needs a database is compared against Accounted's own). The oracle is Accounted's plpgsql, run live:
accounted_purchasing_gate_rpcs.sql holds their bodies (and attach_supplier_invoice_settlement_voucher, which the Bokio
completion calls) as pg_temp twins, generated verbatim by docs/port/tools/parity/extract_purchasing_gate_rpcs_sql.py.

Each seeded case runs the SQL in a savepoint, snapshots what it answered and wrote, rolls back, runs the Python port on
the same rows and compares. A raise is compared by its message and SQLSTATE.

- settle: one to three employees with claims on a run's payslip lines; runs booked, not booked, or with an entry that
  is a draft or of another source type; drifted line amounts, swapped employees, claims paid by another batch or
  already settled by this run; owner, viewer and stranger callers, signed in or on the service path.
- complete: SEK, foreign and credit-note invoices; header plans valid and not; item rows valid and malformed per key;
  AP and cash vouchers, mismatched voucher identities; leases held, expired, of another run or missing; a saved
  receipt; existing and conflicting provenance; uploads that resolve to one, two or no documents; fabricated paid
  dates; import mode, single and batched; dry runs; stale `expected` values; signed-in owner, viewer and stranger.

The settlement attach is the twin on the SQL side and the Python port on the other: its own parity is
test_db_parity_supplier_voucher_settlement.py.
"""

import json
import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.db.context import DBContext, set_session_context
from api.expenses.salary_settlement_rpc import settle_expense_claims_via_salary_run
from api.supplier_invoices.bokio_completion_rpc import complete_bokio_supplier_invoice
from api.tests.fixtures.pg import Line, Seeded, insert_company_member, insert_draft_journal_entry, insert_lines, insert_user, post, seed_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SQL = (Path(__file__).parent / "accounted_purchasing_gate_rpcs.sql").read_text()
SETTLE_CASES = 80
COMPLETE_CASES = 300
SEED = 3117


async def install(session: AsyncSession) -> None:
  for statement in SQL.split("-- @@statement"):
    await (await session.connection()).exec_driver_sql(statement)


def normalize(value: Any) -> Any:
  """JSON values with every number a Decimal, ids and dates as their text. A jsonb read back as text is parsed."""
  if isinstance(value, str) and value[:1] in ("{", "["):
    value = json.loads(value, parse_float=Decimal, parse_int=Decimal)
  if isinstance(value, dict):
    return {k: normalize(v) for k, v in value.items()}
  if isinstance(value, list | tuple):
    return [normalize(v) for v in value]
  if isinstance(value, bool) or value is None:
    return value
  if isinstance(value, int | float | Decimal):
    number = Decimal(str(value))
    return number.normalize() if number != 0 else Decimal(0)
  return str(value)


def scrub(value: Any, keys: tuple[str, ...]) -> Any:
  if isinstance(value, dict):
    return {k: ("<id>" if k in keys and v is not None else scrub(v, keys)) for k, v in value.items()}
  if isinstance(value, list):
    return [scrub(v, keys) for v in value]
  return value


def raised(err: DBAPIError) -> tuple[str, str, str | None]:
  orig = err.orig
  cause = orig.__cause__ if orig is not None else None
  if cause is not None:
    return ("raised", str(cause).splitlines()[0], getattr(cause, "sqlstate", None))
  return ("raised", str(err), getattr(err, "sqlstate", None))


async def rows(session: AsyncSession, sql: str, **params: Any) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text(sql), params)).mappings().all()]


async def as_caller(session: AsyncSession, caller: tuple[str, UUID | None], company_id: UUID, *, sql: bool) -> None:
  kind, user = caller
  if kind == "signed_in":
    await set_session_context(session, DBContext(user_id=user, company_id=company_id, actor_type="user"))
  else:
    await set_session_context(session, DBContext())
  if sql:
    await session.execute(text("SELECT set_config('parity.role', :r, true)"), {"r": "service_role" if kind == "service" else ""})


# ── settle_expense_claims_via_salary_run ─────────────────────────────────────────────────────────────────────


async def seed_settle(session: AsyncSession, rng: random.Random, index: int) -> tuple[Seeded, UUID, tuple[str, UUID | None], UUID | None]:
  s = await seed_company(session)
  employees = []
  for n in range(rng.randint(1, 3)):
    employees.append(
      (
        await session.execute(
          text("""
            INSERT INTO employees (company_id, user_id, first_name, last_name, personnummer, personnummer_last4,
                                   employment_type, employment_start, employment_degree, salary_type)
            VALUES (:c, :u, :f, 'Anställd', :p, '1234', 'employee', '2026-01-01', 100, 'monthly') RETURNING id
          """),
          {"c": s.company_id, "u": s.user_id, "f": f"P{n}", "p": f"1990010{index % 10}{1000 + n}"},
        )
      ).scalar_one()
    )
  month = rng.randint(1, 12)
  run_status = rng.choice(["paid", "paid", "paid", "draft"])
  run_id = (
    await session.execute(
      text("""
        INSERT INTO salary_runs (company_id, user_id, period_year, period_month, payment_date, status)
        VALUES (:c, :u, 2026, :m, :d, :st) RETURNING id
      """),
      {"c": s.company_id, "u": s.user_id, "m": month, "d": date(2026, month, 25), "st": run_status},
    )
  ).scalar_one()
  total = Decimal(0)
  for employee in employees:
    sre = (
      await session.execute(
        text("""
          INSERT INTO salary_run_employees (salary_run_id, employee_id, company_id, employment_degree, monthly_salary, salary_type)
          VALUES (:r, :e, :c, 100, 30000, 'monthly') RETURNING id
        """),
        {"r": run_id, "e": employee, "c": s.company_id},
      )
    ).scalar_one()
    for _ in range(rng.randint(0, 3)):
      amount = Decimal(rng.choice(["100", "250.50", "1196", "80", "0.01", "999.99"]))
      claim_employee = employee if rng.random() < 0.93 else rng.choice(employees + [None])
      claim_id = uuid4()
      await session.execute(
        text("""
          INSERT INTO expense_claims (id, company_id, user_id, employee_id, claimant_name, description, expense_date, amount_sek, expense_account, liability_account, status)
          VALUES (:id, :c, :u, :e, :name, 'Kabel', '2026-05-01', :a, '5410', :l, 'registered')
        """),
        {
          "id": claim_id,
          "c": s.company_id,
          "u": s.user_id,
          "e": claim_employee,
          "name": rng.choice(["Anna A", "Bo B"]),
          "a": amount,
          "l": rng.choice(["2820", "2820", "2890"]),
        },
      )
      line_amount = amount if rng.random() < 0.92 else amount + Decimal(rng.choice(["0.004", "1", "-0.01", "0.005"]))
      await session.execute(
        text("""
          INSERT INTO salary_line_items (salary_run_employee_id, company_id, item_type, description, amount, is_taxable, is_avgift_basis,
                                         is_vacation_basis, account_number, source_expense_claim_id)
          VALUES (:sre, :c, 'expense_reimbursement', 'Utlägg', :a, false, false, false, '2820', :claim)
        """),
        {"sre": sre, "c": s.company_id, "a": line_amount, "claim": claim_id},
      )
      total += amount
      if rng.random() < 0.08:
        other = uuid4()
        await session.execute(
          text("""
            INSERT INTO expense_payout_batches (id, company_id, user_id, employee_id, claimant_name, payout_date, cash_account, liability_account, total_sek)
            VALUES (:id, :c, :u, :e, 'Anna A', '2026-05-20', '1930', '2820', :a)
          """),
          {"id": other, "c": s.company_id, "u": s.user_id, "e": claim_employee, "a": amount},
        )
        await session.execute(text("UPDATE expense_claims SET status = 'paid', payout_batch_id = :b WHERE id = :id"), {"b": other, "id": claim_id})

  entry_id = None
  booking = rng.choice(["booked"] * 6 + ["unbooked", "draft_entry", "other_source"])
  if booking != "unbooked" and run_status == "paid":
    amount = total if total > 0 else Decimal(100)
    entry_id = await insert_draft_journal_entry(
      session,
      s,
      voucher_number=index + 1,
      entry_date=date(2026, month, 25),
      description="Lön",
      voucher_series="L",
      source_type="manual" if booking == "other_source" else "salary_payment",
      source_id=run_id,
    )
    await insert_lines(session, entry_id, (Line("2820", debit_amount=amount), Line("1930", credit_amount=amount)))
    if booking != "draft_entry":
      await post(session, entry_id)
    await session.execute(text("UPDATE salary_runs SET status = 'booked', salary_entry_id = :je WHERE id = :id"), {"id": run_id, "je": entry_id})

  roll = rng.random()
  if roll < 0.55:
    caller: tuple[str, UUID | None] = ("service", s.user_id)
  elif roll < 0.62:
    caller = ("service", None)
  elif roll < 0.85:
    caller = ("signed_in", s.user_id)
  else:
    other_user = await insert_user(session)
    if rng.random() < 0.5:
      await insert_company_member(session, s.company_id, other_user, rng.choice(["viewer", "member"]))
    caller = ("signed_in", other_user)
  return s, run_id, caller, entry_id


async def settle_snapshot(session: AsyncSession, s: Seeded, result: Any) -> Any:
  batches = await rows(
    session,
    """
    SELECT employee_id, claimant_name, payout_date::text AS payout_date, cash_account, liability_account, total_sek, journal_entry_id, notes, user_id
      FROM expense_payout_batches WHERE company_id = :c ORDER BY employee_id NULLS FIRST, liability_account, total_sek
    """,
    c=s.company_id,
  )
  claims = await rows(
    session,
    """
    SELECT ec.id, ec.status, b.employee_id AS batch_employee, b.liability_account AS batch_liability, b.notes AS batch_notes
      FROM expense_claims ec LEFT JOIN expense_payout_batches b ON b.id = ec.payout_batch_id
     WHERE ec.company_id = :c ORDER BY ec.id
    """,
    c=s.company_id,
  )
  return normalize({"result": scrub(normalize(result), ("batch_id",)), "batches": batches, "claims": claims})


async def test_settle_expense_claims_via_salary_run_matches_accounted_sql_on_seeded_cases(session: AsyncSession) -> None:
  await install(session)
  rng = random.Random(SEED)
  seen: dict[str, int] = {}
  for index in range(SETTLE_CASES):
    s, run_id, caller, _ = await seed_settle(session, rng, index)
    snaps: list[Any] = []
    repeat = rng.random() < 0.2
    for side in ("sql", "python"):
      savepoint = await session.begin_nested()
      try:
        out: Any = None
        for _ in range(2 if repeat else 1):
          await as_caller(session, caller, s.company_id, sql=side == "sql")
          if side == "sql":
            out = (
              await session.execute(
                text("SELECT pg_temp.settle_expense_claims_via_salary_run(CAST(:c AS uuid), CAST(:r AS uuid), CAST(:u AS uuid))"),
                {"c": str(s.company_id), "r": str(run_id), "u": None if caller[1] is None else str(caller[1])},
              )
            ).scalar_one()
          else:
            out = await settle_expense_claims_via_salary_run(session, s.company_id, run_id, caller[1])
        await set_session_context(session, DBContext())
        snaps.append(await settle_snapshot(session, s, out))
      except DBAPIError as err:
        snaps.append(raised(err))
      await savepoint.rollback()
      await set_session_context(session, DBContext())
    sql_snap, py_snap = snaps
    assert py_snap == sql_snap, f"settle case {index}"
    result = sql_snap["result"] if isinstance(sql_snap, dict) else {}
    key = "ok" if result.get("ok") else str(result.get("code", sql_snap))
    if result.get("ok") and result.get("already_settled"):
      key += "+already"
    seen[key] = seen.get(key, 0) + 1

  for path in ("ok", "ok+already", "FORBIDDEN", "SALARY_RUN_NOT_BOOKED", "SALARY_ENTRY_NOT_POSTED", "CLAIM_AMOUNT_MISMATCH", "CLAIM_NOT_OPEN"):
    assert seen.get(path, 0) > 0, (path, sorted(seen.items()))


# ── complete_bokio_supplier_invoice ──────────────────────────────────────────────────────────────────────────


ITEM = {
  "sort_order": 0,
  "description": "Inköp",
  "quantity": 1,
  "unit": "st",
  "unit_price": 1000,
  "line_total": 1000,
  "vat_rate": 0.25,
  "vat_amount": 250,
  "account_number": "4000",
}


async def seed_complete(session: AsyncSession, rng: random.Random, index: int) -> dict[str, Any]:
  s = await seed_company(session)
  await session.execute(
    text("INSERT INTO company_settings (user_id, company_id, accounting_method) VALUES (:u, :c, :m)"),
    {"u": s.user_id, "c": s.company_id, "m": rng.choice(["cash", "accrual"])},
  )
  consent = uuid4()
  await session.execute(
    text("INSERT INTO provider_consents (id, company_id, name, provider, org_number, status) VALUES (:id, :c, 'Bokio', 'bokio', :org, :st)"),
    {"id": consent, "c": s.company_id, "org": rng.choice(["556000-0000", "556000-0000", ""]), "st": rng.choice([1] * 18 + [0, 2])},
  )
  await session.execute(text("INSERT INTO provider_consent_tokens (consent_id, provider, access_token) VALUES (:id, 'bokio', 'x')"), {"id": consent})
  account_key = (
    await session.execute(
      text("""
        SELECT COALESCE(NULLIF(regexp_replace(pc.org_number, '[^[:alnum:]]', '', 'g'), ''), NULLIF(t.provider_company_id, ''), pc.id::text)
          FROM provider_consents pc JOIN provider_consent_tokens t ON t.consent_id = pc.id WHERE pc.id = :id
      """),
      {"id": consent},
    )
  ).scalar_one()
  supplier = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name, supplier_type) VALUES (:id, :u, :c, 'Lev', 'swedish_business')"),
    {"id": supplier, "u": s.user_id, "c": s.company_id},
  )
  currency = "SEK" if rng.random() < 0.85 else "EUR"
  credit = rng.random() < 0.05
  status = "credited" if credit else rng.choice(["paid", "paid", "paid", "approved"])
  total = Decimal("1250")
  fabricated = rng.random() < 0.5
  mode = rng.choice(["complete"] * 6 + ["import", "import", "batch"])
  fresh = rng.random() < (0.7 if mode != "complete" else 0.3)
  created_at = datetime.now(UTC) - timedelta(minutes=rng.choice([1, 5])) if fresh else datetime(2026, 8, 1, tzinfo=UTC)
  paid_at = datetime(2026, 1, 2, tzinfo=UTC) if fabricated else rng.choice([None, datetime(2026, 1, 9, 10, tzinfo=UTC)])
  invoice = uuid4()
  header_done = rng.random() < 0.15
  # A reused source number the import stored as payment_reference, and one that matches neither.
  number, reference = (None, "1001") if index % 5 == 0 else (None, "999") if index % 17 == 3 else ("1001", None)
  await session.execute(
    text("""
      INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, received_date,
        status, currency, subtotal, subtotal_sek, vat_amount, vat_amount_sek, total, total_sek, paid_amount, remaining_amount, vat_treatment, paid_at,
        created_at, is_credit_note, payment_reference)
      VALUES (:id, :u, :c, :s, 1, :number, '2026-01-02', '2026-02-02', '2026-01-02', :st, :cur, :sub, :sub, :vat, :vat, :t, :t,
        :paid, :rem, 'standard_25', :pa, :ca, :credit, :reference)
    """),
    {
      "id": invoice,
      "u": s.user_id,
      "c": s.company_id,
      "s": supplier,
      "st": status,
      "cur": currency,
      "sub": Decimal(1000) if header_done else total,
      "vat": Decimal(250) if header_done else Decimal(0),
      "t": total,
      "paid": total if status == "paid" else Decimal(0),
      "rem": Decimal(0) if status == "paid" else total,
      "pa": paid_at if status == "paid" else None,
      "ca": created_at,
      "credit": credit,
      "number": number,
      "reference": reference,
    },
  )
  if rng.random() < 0.15:
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_items (supplier_invoice_id, sort_order, description, quantity, unit, unit_price, line_total, account_number, vat_rate, vat_amount)
        VALUES (:i, 0, 'Befintlig', 1, 'st', 1000, :lt, '4000', 0.25, 250)
      """),
      {"i": invoice, "lt": rng.choice([Decimal(1000), Decimal(900)])},
    )

  voucher_kind = rng.choice(["ap", "cash", "cash", "none", "draft", "vat26"])
  voucher_id = None
  source_number = 7
  if voucher_kind != "none":
    voucher_id = await insert_draft_journal_entry(session, s, voucher_number=index + 1, entry_date=date(2026, 2, 3), description="Bokio")
    await session.execute(
      text("UPDATE journal_entries SET source_voucher_series = 'V', source_voucher_number = :n WHERE id = :id"), {"n": source_number, "id": voucher_id}
    )
    if voucher_kind == "ap":
      lines = (Line("4000", debit_amount=1000), Line("2641", debit_amount=250), Line("2440", credit_amount=1250))
    elif voucher_kind == "vat26":
      lines = (Line("4000", debit_amount=1000), Line("2645", debit_amount=250), Line("1930", credit_amount=1250))
    else:
      lines = (Line("4000", debit_amount=1000), Line("2641", debit_amount=250), Line("1930", credit_amount=1250))
    await insert_lines(session, voucher_id, lines)
    if voucher_kind != "draft":
      await post(session, voucher_id)

  run = uuid4()
  lease = rng.choice(["held"] * 8 + ["expired", "other_run", "none"])
  if lease != "none":
    await session.execute(
      text("""
        INSERT INTO bokio_supplier_completion_work (company_id, user_id, consent_id, account_key, run_id, lease_until)
        VALUES (:c, :u, :consent, :k, :run, now() + CAST(CAST(:d AS text) AS interval))
      """),
      {
        "c": s.company_id,
        "u": s.user_id,
        "consent": consent,
        "k": account_key,
        "run": run if lease != "other_run" else uuid4(),
        "d": "-1 hour" if lease == "expired" else "1 hour",
      },
    )
  source_id = f"source-{index}"
  if rng.random() < 0.25:
    await session.execute(
      text("""
        INSERT INTO migration_source_records (company_id, user_id, provider, account_key, resource, source_id, target_id, source_metadata)
        VALUES (:c, :u, 'bokio', :k, 'supplierInvoices', :sid, :t, CAST(:m AS jsonb))
      """),
      {
        "c": s.company_id,
        "u": s.user_id,
        "k": account_key,
        "sid": rng.choice([source_id, source_id, "other-source"]),
        "t": rng.choice([invoice, invoice, uuid4()]),
        "m": rng.choice(['{"rule_version": 1}', "{}"]),
      },
    )
  uploads = rng.choice([[], ["up-a"], ["up-a", "up-b"], None])
  if uploads:
    docs = [uuid4(), uuid4()]
    for n, upload in enumerate(uploads):
      if rng.random() < 0.8:
        doc = docs[0] if rng.random() < 0.8 else docs[1]
        await session.execute(
          text("""
            INSERT INTO document_attachments (id, company_id, user_id, uploaded_by, storage_path, file_name, sha256_hash, mime_type, upload_source)
            VALUES (:id, :c, :u, :u, :p, 'a.pdf', repeat('a', 64), 'application/pdf', 'api') ON CONFLICT (id) DO NOTHING
          """),
          {"id": doc, "c": s.company_id, "u": s.user_id, "p": f"t/{doc}.pdf"},
        )
        await session.execute(
          text("""
            INSERT INTO migration_source_records (company_id, user_id, provider, account_key, resource, source_id, target_id)
            VALUES (:c, :u, 'bokio', :k, 'uploads', :sid, :t) ON CONFLICT DO NOTHING
          """),
          {"c": s.company_id, "u": s.user_id, "k": account_key, "sid": upload, "t": doc},
        )
      del n

  source: Any = {
    "id": source_id,
    "supplier_id": str(supplier),
    "invoice_number": "1001",
    "invoice_date": "2026-01-02",
    "total": 1250,
    "currency": currency,
    "is_credit_note": credit,
    "remaining_amount": rng.choice([0, 0, 0, 100]),
    "vat_source": rng.choice(["voucher", "voucher", "invoice_lines", "other"]),
    "voucher": {"series": "V", "number": rng.choice([source_number] * 9 + [8]), "date": "2026-02-03"},
  }
  if uploads is not None:
    source["upload_ids"] = uploads
  mutation = rng.random()
  if mutation < 0.05:
    source["total"] = 1251
  elif mutation < 0.08:
    source["id"] = ""
  elif mutation < 0.1:
    source = None

  plan: dict[str, Any] = {}
  if rng.random() < 0.7:
    plan["header"] = rng.choice(
      [{"subtotal": 1000, "vat_amount": 250}] * 6
      + [{"subtotal": 1000, "vat_amount": 249}, {"subtotal": -1, "vat_amount": 1251}, {"subtotal": "NaN", "vat_amount": 0}, {}]
    )
  if rng.random() < 0.6:
    item = dict(ITEM)
    broken = rng.random()
    if broken < 0.25:
      key = rng.choice(list(ITEM) + ["extra"])
      item[key] = rng.choice([None, -1, "x1", "NaN", 0, 5])
    plan["items"] = rng.choice([[item], [item], [item, {**ITEM, "line_total": 0, "vat_amount": 0, "sort_order": 1}], [], "x"])
  if voucher_id is not None and rng.random() < 0.85:
    plan["voucher_id"] = str(voucher_id)
    plan["voucher_kind"] = rng.choice(["cash_purchase", "cash_purchase", "other"])
  if rng.random() < 0.4:
    plan["clear_fabricated_date"] = rng.choice([True, False])
  if rng.random() < 0.15:
    plan["reason"] = "provider_evidence_deferred"

  if mode in ("import", "batch"):
    plan = {"origin": "import", **({"voucher_id": plan["voucher_id"]} if "voucher_id" in plan and rng.random() < 0.5 else {})}
  expected = (
    await session.execute(
      text("SELECT jsonb_build_object('updated_at', updated_at, 'total', total, 'supplier_id', supplier_id)::text FROM supplier_invoices WHERE id = :i"),
      {"i": invoice},
    )
  ).scalar_one()
  expected_value = json.loads(expected)
  if rng.random() < 0.05:
    expected_value["total"] = 1251

  roll = rng.random()
  if roll < 0.7:
    caller: tuple[str, UUID | None] = ("service", None)
  elif roll < 0.85:
    caller = ("signed_in", s.user_id)
  else:
    other_user = await insert_user(session)
    if rng.random() < 0.5:
      await insert_company_member(session, s.company_id, other_user, rng.choice(["viewer", "member"]))
    caller = ("signed_in", other_user)

  saved_receipt = rng.random() < 0.08
  return {
    "s": s,
    "consent": consent if rng.random() < 0.98 else uuid4(),
    "invoice": invoice,
    "run": run,
    "source": source,
    "expected": expected_value,
    "plan": plan,
    "dry": rng.choice([False, False, True, None]),
    "mode": mode,
    "caller": caller,
    "saved_receipt": saved_receipt,
  }


async def complete_snapshot(session: AsyncSession, case: dict[str, Any], result: Any) -> Any:
  s: Seeded = case["s"]
  invoice = await rows(
    session,
    """
    SELECT subtotal, subtotal_sek, vat_amount, vat_amount_sek, document_id, paid_at::text AS paid_at, status, paid_amount
      FROM supplier_invoices WHERE company_id = :c
    """,
    c=s.company_id,
  )
  items = await rows(
    session,
    """
    SELECT i.sort_order, i.description, i.quantity, i.unit, i.unit_price, i.line_total, i.account_number, i.vat_rate, i.vat_amount
      FROM supplier_invoice_items i JOIN supplier_invoices si ON si.id = i.supplier_invoice_id WHERE si.company_id = :c ORDER BY i.sort_order, i.description
    """,
    c=s.company_id,
  )
  payments = await rows(
    session,
    "SELECT payment_date::text AS payment_date, amount, currency, journal_entry_id, notes, user_id, link_basis, link_evidence FROM supplier_invoice_payments WHERE company_id = :c",
    c=s.company_id,
  )
  history = await rows(
    session,
    """
    SELECT correlation_id, aggregate_type, aggregate_id, event_type, payload - 'settlement' AS payload,
           CASE WHEN jsonb_typeof(payload->'settlement') = 'object' THEN (payload->'settlement') - 'payment_id' ELSE payload->'settlement' END AS settlement, payload_schema_version, actor
      FROM processing_history WHERE company_id = :c ORDER BY aggregate_id
    """,
    c=s.company_id,
  )
  provenance = await rows(
    session,
    "SELECT user_id, account_key, resource, source_id, target_id, source_metadata FROM migration_source_records WHERE company_id = :c ORDER BY resource, source_id",
    c=s.company_id,
  )
  receipts = await rows(
    session,
    """
    SELECT invoice_id, source_id, outcome, run_id, receipt - 'event_id' - 'settlement' AS receipt, CASE WHEN jsonb_typeof(receipt->'settlement') = 'object' THEN (receipt->'settlement') - 'payment_id' ELSE receipt->'settlement' END AS settlement,
           receipt ? 'event_id' AS has_event, next_attempt_at - now() > interval '1 hour' AS long_wait
      FROM bokio_supplier_completion_entries WHERE company_id = :c
    """,
    c=s.company_id,
  )
  return normalize(
    {
      "result": scrub(normalize(result), ("event_id", "payment_id")),
      "invoice": invoice,
      "items": items,
      "payments": payments,
      "history": history,
      "provenance": provenance,
      "receipts": receipts,
    }
  )


async def call_complete(session: AsyncSession, case: dict[str, Any], *, sql: bool) -> Any:
  s: Seeded = case["s"]
  invoice: UUID | None = case["invoice"]
  source = case["source"]
  expected = case["expected"]
  if case["mode"] == "batch":
    invoice, source, expected = None, [{"invoice_id": str(case["invoice"]), "source": case["source"]}], None
  if sql:
    return (
      await session.execute(
        text("""
          SELECT pg_temp.complete_bokio_supplier_invoice(CAST(:c AS uuid), CAST(:consent AS uuid), CAST(:i AS uuid), CAST(:run AS uuid),
                   CAST(:src AS jsonb), CAST(:exp AS jsonb), CAST(:plan AS jsonb), :dry)
        """),
        {
          "c": str(s.company_id),
          "consent": str(case["consent"]),
          "i": None if invoice is None else str(invoice),
          "run": str(case["run"]),
          "src": None if source is None else json.dumps(source),
          "exp": None if expected is None else json.dumps(expected),
          "plan": json.dumps(case["plan"]),
          "dry": case["dry"],
        },
      )
    ).scalar_one()
  return await complete_bokio_supplier_invoice(session, s.company_id, case["consent"], invoice, case["run"], source, expected, case["plan"], case["dry"])


async def test_complete_bokio_supplier_invoice_matches_accounted_sql_on_seeded_cases(session: AsyncSession) -> None:
  await install(session)
  rng = random.Random(SEED + 1)
  seen: dict[str, int] = {}
  for index in range(COMPLETE_CASES):
    case = await seed_complete(session, rng, index)
    snaps: list[Any] = []
    for side in ("sql", "python"):
      savepoint = await session.begin_nested()
      try:
        out: Any = None
        for _ in range(2 if case["saved_receipt"] else 1):
          await as_caller(session, case["caller"], case["s"].company_id, sql=side == "sql")
          out = await call_complete(session, case, sql=side == "sql")
        await set_session_context(session, DBContext())
        snaps.append(await complete_snapshot(session, case, out))
      except DBAPIError as err:
        snaps.append(raised(err))
      await savepoint.rollback()
      await set_session_context(session, DBContext())
    sql_snap, py_snap = snaps
    assert py_snap == sql_snap, f"complete case {index}: {case}"
    if isinstance(sql_snap, tuple):
      key = f"raised:{sql_snap[1]}"
    else:
      result = sql_snap["result"]
      key = "batch" if "receipts" in result else str(result.get("outcome"))
      if result.get("rows"):
        key += "+rows"
      if isinstance(result.get("settlement"), dict) and result["settlement"].get("ok"):
        key += "+settled"
      if key.startswith("completed") and index % 5 == 0:
        seen["completed+by reference"] = seen.get("completed+by reference", 0) + 1
    seen[key] = seen.get(key, 0) + 1

  for path in (
    "completed+rows+settled",
    "completed+by reference",
    "unresolved",
    "concurrent_change",
    "batch",
    "raised:BOKIO_COMPLETION_LEASE_LOST",
    "raised:BOKIO_ROWS_INVALID",
    "raised:BOKIO_HEADER_INVALID",
    "raised:BOKIO_VAT_NOT_CORROBORATED",
    "raised:BOKIO_SOURCE_IDENTITY_MISMATCH",
    "raised:FORBIDDEN",
  ):
    assert seen.get(path, 0) > 0, (path, sorted(seen.items()))
