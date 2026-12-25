"""DB-level parity for link_supplier_invoice_to_voucher, attach_supplier_invoice_settlement_voucher and
unlink_supplier_invoice_from_voucher (PLAN §6.2: a
function that needs a database is compared against Accounted's own). The oracle is Accounted's plpgsql, run live:
accounted_supplier_voucher_settlement.sql holds their latest bodies and the SQL they call (supplier_invoice_settlement_
side and settlement_line, supplier_invoice_voucher_books_purchase, resolve_link_basis, link_business_events_to_draft,
coerce_dimensions_bag, commit_journal_entry) as pg_temp twins, generated verbatim by
docs/port/tools/parity/extract_supplier_voucher_settlement_sql.py.

Each seeded case runs the SQL in a savepoint, snapshots what it answered and wrote, rolls back, runs the Python port on
the same rows and compares: the result envelope (new ids aside), the invoice's paid state, every payment row of the
company, and the FX residual verifikat (header, lines, texts, amounts, dimensions, series and number). The cases cover
both accounting methods and the missing settings row, a registration verifikat, SEK and foreign invoices with rates
inside and outside the 10 % band and missing, labelled bank lines, rows other invoices already left on the voucher,
dimension bags, locked periods, partial payments, stated shares, purchases the owner paid (2018, 2893) and owner
deposits, refused shapes (refund, storno, draft) and attach's dry run.

Not compared, as recorded in DECISIONS (reconciliation.tests.01, purchasing.tests.01): account_id (the SQL left it
NULL, the engine resolves it) and the engine's account dimension rules (none seeded). The cases run on the service path
(no user in the session), as the twins read no JWT.
"""

import json
import random
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.supplier_invoices.voucher_settlement_rpc import (
  attach_supplier_invoice_settlement_voucher,
  link_supplier_invoice_to_voucher,
  unlink_supplier_invoice_from_voucher,
)
from api.tests.fixtures.pg import Line, Seeded, insert_document, insert_draft_journal_entry, insert_posted_journal_entry, insert_transaction, post, seed_company
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SQL = (Path(__file__).parent / "accounted_supplier_voucher_settlement.sql").read_text()
CASES = 400
SEED = 2854

DIMS = [None, None, {"1": "100"}, {"6": "P1", "1": " 200 "}, {"1": ""}, {"x": "1"}]


def money(value: float) -> Decimal:
  return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass
class Case:
  index: int
  op: str  # link | attach
  method: str | None
  registered: bool
  currency: str
  rate: Decimal | None
  total: Decimal
  status: str
  paid: Decimal
  dims: Any
  shape: str  # ap | cash | labelled | refund | storno | draft | owner | deposit
  sek_amount: Decimal
  labelled_amount: Decimal | None
  other_row: tuple[Decimal, str] | None
  period_locked: bool
  dry_run: bool | None
  share: Decimal | None
  link_basis: str | None


def generate(rng: random.Random, index: int) -> Case:
  op = "attach" if rng.random() < 0.3 else "link"
  currency = "SEK" if rng.random() < 0.7 or op == "attach" and rng.random() < 0.8 else rng.choice(["EUR", "USD"])
  rate = None if currency == "SEK" else rng.choice([Decimal(str(round(rng.uniform(9.5, 12.5), 4)))] * 6 + [None])
  total = money(rng.choice([rng.uniform(100, 5000), float(rng.randint(100, 5000))]))
  if op == "link":
    status = rng.choice(["registered", "approved", "overdue", "partially_paid", "paid"] if rng.random() < 0.15 else ["registered", "approved"])
  else:
    status = rng.choice(["paid", "paid", "partially_paid", "approved"])
  paid = money(float(total) * rng.choice([0.25, 0.5])) if status == "partially_paid" else (total if status == "paid" else Decimal(0))
  remaining = total - paid
  shape = rng.choice(["ap"] * 4 + ["cash"] * 4 + ["labelled", "refund", "storno", "draft", "owner", "owner", "deposit"])
  if currency == "SEK" or op == "attach":
    base = remaining if op == "link" else (total if status == "paid" else paid)
    sek = money(float(base) * rng.choice([1, 1, 1, 0.5, 1.2, 2]))
  else:
    sek = money(float(remaining) * float(rate or 10) * rng.choice([1, rng.uniform(0.85, 1.15), rng.uniform(0.85, 1.15), 0.5]))
  labelled = money(float(remaining) * rng.choice([1, 1, 0.5, 1.1])) if shape == "labelled" else None
  other = None
  if rng.random() < 0.2:
    other = (money(float(sek) * rng.choice([0.3, 0.5, 1])), "SEK" if rng.random() < 0.8 else "EUR")
  # A share is stated as the invoice's currency counts it: of the remainder, of the voucher, more than either, or nothing.
  share = None
  if op == "link" and rng.random() < 0.35:
    share = rng.choice(
      [money(float(remaining) * rng.choice([0.25, 0.5, 1, 1.1])), money(float(sek) * rng.choice([0.4, 1, 1.05])), Decimal("0.004"), Decimal(-5)]
    )
  return Case(
    index=index,
    op=op,
    method=rng.choice(["cash", "cash", "accrual", None]),
    registered=rng.random() < 0.25,
    currency=currency,
    rate=rate,
    total=total,
    status=status,
    paid=paid,
    dims=rng.choice(DIMS),
    shape=shape,
    sek_amount=sek if sek > 0 else Decimal("1.00"),
    labelled_amount=labelled,
    other_row=other,
    period_locked=rng.random() < 0.1,
    dry_run=rng.choice([False, False, False, True, None]) if op == "attach" else None,
    share=share,
    link_basis=rng.choice(["user_confirmed", "user_confirmed", "rule_counterparty", "import_carried_over", "agent_proposed_user_approved", None]),
  )


async def seed(session: AsyncSession, case: Case) -> tuple[Seeded, UUID, UUID]:
  s = await seed_company(session)
  if case.method is not None:
    await session.execute(
      text("INSERT INTO company_settings (user_id, company_id, accounting_method) VALUES (:u, :c, :m)"), {"u": s.user_id, "c": s.company_id, "m": case.method}
    )
  # The residual's accounts: the purchasing tests fake the engine's on-demand BAS backfill to nothing (engine_fakes).
  await session.execute(
    text("""
      INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
      VALUES (:u, :c, '2440', 'Leverantörsskulder', 2, 'liability', 'credit', true),
             (:u, :c, '3960', 'Valutakursvinster', 3, 'revenue', 'credit', true),
             (:u, :c, '7960', 'Valutakursförluster', 7, 'expense', 'debit', true)
    """),
    {"u": s.user_id, "c": s.company_id},
  )
  number = 100_000 + case.index * 10

  registration = None
  if case.registered:
    registration = await insert_posted_journal_entry(
      session,
      s,
      voucher_number=number + 1,
      entry_date=date(2026, 4, 1),
      source_type="supplier_invoice_registered",
      lines=(Line("4010", debit_amount=1000), Line("2440", credit_amount=1000)),
    )

  supplier_id = uuid4()
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Leverantör AB')"), {"id": supplier_id, "u": s.user_id, "c": s.company_id}
  )
  invoice_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, received_date, status, currency,
         exchange_rate, subtotal, vat_amount, total, paid_amount, remaining_amount, is_credit_note, registration_journal_entry_id, default_dimensions)
      VALUES (:id, :u, :c, :s, :n, :number, DATE '2026-04-01', DATE '2026-05-01', DATE '2026-04-01', :status, :currency, :rate, :total, 0, :total,
              :paid, :remaining, false, :registration, COALESCE(CAST(:dims AS jsonb), '{}'::jsonb))
    """),
    {
      "id": invoice_id,
      "u": s.user_id,
      "c": s.company_id,
      "s": supplier_id,
      "n": case.index + 1,
      "number": f"LF-{case.index}",
      "status": case.status,
      "currency": case.currency,
      "rate": case.rate,
      "total": case.total,
      "paid": case.paid,
      "remaining": case.total - case.paid,
      "registration": registration,
      "dims": json.dumps(case.dims) if case.dims is not None else None,
    },
  )

  if case.index % 4 == 0:
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_items (supplier_invoice_id, sort_order, description, quantity, unit, unit_price, line_total, account_number, vat_rate)
        VALUES (:si, 0, 'Dator', 1, 'st', :total, :total, '1250', 0)
      """),
      {"si": invoice_id, "total": case.total},
    )

  amount = case.sek_amount
  vat = money(float(amount) * 0.2)
  if case.shape == "draft":
    voucher_id = await insert_draft_journal_entry(session, s, entry_date=date(2026, 5, 5))
  elif case.shape == "labelled":
    voucher_id = await insert_draft_journal_entry(session, s, entry_date=date(2026, 5, 5), voucher_number=number + 2)
    await session.execute(
      text("""
        INSERT INTO journal_entry_lines (journal_entry_id, account_number, debit_amount, credit_amount, currency, amount_in_currency, sort_order)
        VALUES (:je, '2440', :sek, 0, :cur, :aic, 0), (:je, '1930', 0, :sek, :cur, :aic, 1)
      """),
      {"je": voucher_id, "sek": amount, "cur": case.currency if case.currency != "SEK" else "EUR", "aic": case.labelled_amount},
    )
    await post(session, voucher_id)
  else:
    lines = {
      "ap": (Line("2440", debit_amount=amount), Line("1930", credit_amount=amount)),
      "cash": (Line("4010", debit_amount=amount - vat), Line("2641", debit_amount=vat), Line("1930", credit_amount=amount)),
      "refund": (Line("1930", debit_amount=amount), Line("4010", credit_amount=amount)),
      # The purchase paid by the owner, on a class 4 account or on an account only the invoice's own row names.
      "owner": (
        Line("4010" if case.index % 2 else "1250", debit_amount=amount - vat),
        Line("2641", debit_amount=vat),
        Line("2893" if case.index % 3 else "2018", credit_amount=amount),
      ),
      "deposit": (Line("1930", debit_amount=amount), Line("2893", credit_amount=amount)),
      "storno": (Line("2440", debit_amount=amount), Line("1930", credit_amount=amount)),
    }[case.shape]
    voucher_id = await insert_posted_journal_entry(
      session, s, voucher_number=number + 2, entry_date=date(2026, 5, 5), source_type="storno" if case.shape == "storno" else "manual", lines=lines
    )

  if case.other_row is not None:
    other_invoice = uuid4()
    await session.execute(
      text("""
        INSERT INTO supplier_invoices
          (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status, currency, subtotal, vat_amount,
           total, paid_amount, remaining_amount)
        VALUES (:id, :u, :c, :s, :n, 'OTHER', DATE '2026-04-01', DATE '2026-05-01', 'paid', :cur, :a, 0, :a, :a, 0)
      """),
      {"id": other_invoice, "u": s.user_id, "c": s.company_id, "s": supplier_id, "n": 900_000 + case.index, "cur": case.other_row[1], "a": case.other_row[0]},
    )
    await session.execute(
      text("""
        INSERT INTO supplier_invoice_payments (user_id, company_id, supplier_invoice_id, payment_date, amount, currency, journal_entry_id)
        VALUES (:u, :c, :si, DATE '2026-05-05', :a, :cur, :je)
      """),
      {"u": s.user_id, "c": s.company_id, "si": other_invoice, "a": case.other_row[0], "cur": case.other_row[1], "je": voucher_id},
    )

  if case.period_locked:
    await session.execute(text("UPDATE fiscal_periods SET locked_at = now() WHERE id = :id"), {"id": s.fiscal_period_id})
  return s, invoice_id, voucher_id


def normalize(value: Any) -> Any:
  """JSON values with every number a Decimal, ids and dates as their JSON text. A jsonb read back as text is parsed."""
  if isinstance(value, str) and value[:1] in ("{", "["):
    value = json.loads(value, parse_float=Decimal, parse_int=Decimal)
  if isinstance(value, dict):
    return {k: normalize(v) for k, v in value.items()}
  if isinstance(value, list | tuple):
    return [normalize(v) for v in value]
  if isinstance(value, bool) or value is None:
    return value
  if isinstance(value, int | float | Decimal):
    return Decimal(str(value)).normalize() if Decimal(str(value)) != 0 else Decimal(0)
  return str(value)


def scrub(result: Any) -> Any:
  if isinstance(result, dict):
    return {k: ("<id>" if k in ("payment_id", "fx_journal_entry_id") and v is not None else scrub(v)) for k, v in result.items()}
  return result


async def snapshot(session: AsyncSession, s: Seeded, invoice_id: UUID, voucher_id: UUID, result: Any) -> dict[str, Any]:
  invoice = (
    (
      await session.execute(
        text("SELECT status, paid_amount, remaining_amount, paid_at::text AS paid_at FROM supplier_invoices WHERE id = :id"), {"id": invoice_id}
      )
    )
    .mappings()
    .one()
  )
  payments = (
    (
      await session.execute(
        text("""
          SELECT supplier_invoice_id = :si AS this_invoice, payment_date::text AS payment_date, amount, currency, payment_exchange_rate,
                 journal_entry_id = :je AS on_voucher, transaction_id, notes, user_id, link_basis, link_evidence
            FROM supplier_invoice_payments WHERE company_id = :c ORDER BY (supplier_invoice_id = :si), amount
        """),
        {"si": invoice_id, "je": voucher_id, "c": s.company_id},
      )
    )
    .mappings()
    .all()
  )
  fx_entries = (
    (
      await session.execute(
        text("""
          SELECT id, user_id, entry_date::text AS entry_date, description, source_type, status, voucher_series, voucher_number, fiscal_period_id
            FROM journal_entries WHERE company_id = :c AND source_type = 'supplier_invoice_paid' ORDER BY created_at
        """),
        {"c": s.company_id},
      )
    )
    .mappings()
    .all()
  )
  entries = []
  for entry in fx_entries:
    lines = (
      (
        await session.execute(
          text("""
            SELECT account_number, debit_amount, credit_amount, currency, amount_in_currency, line_description, dimensions, sort_order
              FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY sort_order
          """),
          {"id": entry["id"]},
        )
      )
      .mappings()
      .all()
    )
    entries.append({**{k: v for k, v in entry.items() if k != "id"}, "lines": [dict(line) for line in lines]})
  return normalize({"result": scrub(normalize(result)), "invoice": dict(invoice), "payments": [dict(p) for p in payments], "fx_entries": entries})


async def run_sql(session: AsyncSession, case: Case, s: Seeded, invoice_id: UUID, voucher_id: UUID) -> Any:
  params: dict[str, Any] = {"si": str(invoice_id), "je": str(voucher_id), "u": str(s.user_id), "c": str(s.company_id)}
  if case.op == "link":
    sql = """
      SELECT pg_temp.link_supplier_invoice_to_voucher(
        CAST(:si AS uuid), CAST(:je AS uuid), CAST(:u AS uuid), CAST(:c AS uuid), NULL, CAST(:share AS numeric), p_link_basis => :basis)
    """
    params["share"] = case.share
  else:
    sql = (
      "SELECT pg_temp.attach_supplier_invoice_settlement_voucher(CAST(:si AS uuid), CAST(:je AS uuid), CAST(:u AS uuid), CAST(:c AS uuid), NULL, :dry, :basis)"
    )
    params["dry"] = case.dry_run
  params["basis"] = case.link_basis
  return (await session.execute(text(sql), params)).scalar_one()


async def run_python(session: AsyncSession, case: Case, s: Seeded, invoice_id: UUID, voucher_id: UUID) -> Any:
  if case.op == "link":
    return await link_supplier_invoice_to_voucher(session, invoice_id, voucher_id, s.user_id, s.company_id, None, case.share, link_basis=case.link_basis)
  return await attach_supplier_invoice_settlement_voucher(session, invoice_id, voucher_id, s.user_id, s.company_id, None, case.dry_run, case.link_basis)


async def test_supplier_voucher_settlement_matches_accounted_sql_on_seeded_cases(session: AsyncSession) -> None:
  for statement in SQL.split("-- @@statement"):
    await (await session.connection()).exec_driver_sql(statement)

  rng = random.Random(SEED)
  seen: dict[str, int] = {}
  for index in range(CASES):
    case = generate(rng, index)
    s, invoice_id, voucher_id = await seed(session, case)

    snaps: list[Any] = []
    for runner in (run_sql, run_python):
      savepoint = await session.begin_nested()
      try:
        outcome = await runner(session, case, s, invoice_id, voucher_id)
        snaps.append(await snapshot(session, s, invoice_id, voucher_id, outcome))
      except DBAPIError as err:
        cause = err.orig.__cause__ if err.orig is not None else None
        snaps.append(("raised", getattr(cause, "sqlstate", None)))
      await savepoint.rollback()

    sql_snap, py_snap = snaps
    assert py_snap == sql_snap, f"case {index}: {case}"
    key = sql_snap[0] if isinstance(sql_snap, tuple) else (f"{case.op}:ok" if sql_snap["result"].get("ok") else f"{case.op}:{sql_snap['result']['code']}")
    if not isinstance(sql_snap, tuple) and sql_snap["fx_entries"]:
      key += "+fx"
    seen[key] = seen.get(key, 0) + 1
    if key == "link:ok":
      for extra in (["share"] if case.share is not None else []) + (["owner"] if case.shape == "owner" else []):
        seen[f"{key}+{extra}"] = seen.get(f"{key}+{extra}", 0) + 1

  # The generator must reach the paths that matter, or the comparison proves little.
  for path in (
    "link:ok",
    "link:ok+fx",
    "link:ok+share",
    "link:ok+owner",
    "attach:ok",
    "link:LINK_SI_VOUCHER_NO_AP_DEBIT",
    "link:LINK_SI_VOUCHER_NO_BANK_CREDIT",
    "link:LINK_SI_VOUCHER_CURRENCY_MISMATCH",
    "link:LINK_SI_VOUCHER_FULLY_ALLOCATED",
    "link:LINK_SI_VOUCHER_AMOUNT_INVALID",
    "link:LINK_SI_VOUCHER_AMOUNT_EXCEEDS_REMAINING",
    "link:LINK_SI_VOUCHER_AMOUNT_EXCEEDS_VOUCHER",
  ):
    assert seen.get(path, 0) > 0, (path, seen)


UNLINK_CASES = 150

UNLINK_CODES = (
  "NOT_A_LINK",
  "SETOFF",
  "SETTLEMENT_EVIDENCE",
  "PAYMENT_VOUCHER",
  "FOREIGN_CURRENCY",
  "INVOICE_NOT_SETTLED",
  "CUTOFF_ALREADY_POSTED",
  "NOT_FOUND",
)


async def seed_unlink(session: AsyncSession, rng: random.Random, index: int) -> tuple[Seeded, UUID, UUID, UUID]:
  """An invoice holding a payment row on a posted verifikat, sometimes with one twist that makes it no plain link."""
  s = await seed_company(session)
  twist = rng.choice([None] * 6 + ["bank", "no_voucher", "setoff", "evidence", "payment", "own_payment", "fx", "rate", "status", "cutoff", "other_invoice"])
  supplier_id, invoice_id, payment_id = uuid4(), uuid4(), uuid4()
  total = money(rng.uniform(100, 5000))
  amount = money(float(total) * rng.choice([1, 1, 0.5, 0.3, 1.1]))
  # The stored figures may disagree with the row: the undo clamps at zero paid and at the invoice's total.
  paid = money(float(amount) + rng.choice([0, 0, 0, float(total) * 0.2, -10]))
  source_type = {"setoff": "counterparty_setoff", "payment": rng.choice(["supplier_invoice_paid", "supplier_invoice_cash_payment"])}.get(twist or "", "manual")
  voucher_id = await insert_posted_journal_entry(
    session,
    s,
    voucher_number=index + 1,
    entry_date=date(2026, 5, 5),
    source_type=source_type,
    source_id=uuid4() if source_type != "manual" else None,
    lines=(Line("2440", debit_amount=amount), Line("1930", credit_amount=amount)),
  )
  document_id = await insert_document(session, s, voucher_id if rng.random() < 0.5 else None) if rng.random() < 0.4 else None
  currency = "EUR" if twist == "fx" else "SEK"
  await session.execute(
    text("INSERT INTO suppliers (id, user_id, company_id, name) VALUES (:id, :u, :c, 'Leverantör AB')"), {"id": supplier_id, "u": s.user_id, "c": s.company_id}
  )
  await session.execute(
    text("""
      INSERT INTO supplier_invoices
        (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status, currency, subtotal, vat_amount,
         total, paid_amount, remaining_amount, approved_at, paid_at, document_id, payment_journal_entry_id)
      VALUES (:id, :u, :c, :s, :n, :number, DATE '2026-04-01', :due, :status, :cur, :total, 0, :total, :paid, :remaining,
              CASE WHEN :approved THEN now() END, now(), :document, :own_payment)
    """),
    {
      "id": invoice_id,
      "u": s.user_id,
      "c": s.company_id,
      "s": supplier_id,
      "n": index + 1,
      "number": f"LF-{index}",
      "due": rng.choice([date(2026, 5, 1), date(2099, 1, 1)]),
      "status": "credited" if twist == "status" else rng.choice(["paid", "partially_paid"]),
      "cur": currency,
      "total": total,
      "paid": max(paid, Decimal(0)),
      "remaining": max(total - paid, Decimal(0)),
      "approved": rng.random() < 0.5,
      "document": document_id,
      "own_payment": voucher_id if twist == "own_payment" else None,
    },
  )
  transaction_id = await insert_transaction(session, s.company_id, s.user_id, amount=-amount, journal_entry_id=voucher_id)
  if rng.random() < 0.5:
    await session.execute(text("UPDATE transactions SET supplier_invoice_id = :si WHERE id = :id"), {"si": invoice_id, "id": transaction_id})
  await session.execute(
    text("""
      INSERT INTO supplier_invoice_payments
        (id, user_id, company_id, supplier_invoice_id, payment_date, amount, currency, payment_exchange_rate, journal_entry_id, transaction_id, notes)
      VALUES (:id, :u, :c, :si, DATE '2026-05-05', :a, :cur, :rate, :je, :tx, :notes)
    """),
    {
      "id": payment_id,
      "u": s.user_id,
      "c": s.company_id,
      "si": invoice_id,
      "a": amount,
      "cur": currency,
      "rate": Decimal(11) if twist == "rate" else None,
      "je": None if twist == "no_voucher" else voucher_id,
      "tx": transaction_id if twist == "bank" else None,
      "notes": "settlement-evidence: import" if twist == "evidence" else rng.choice([None, "En anteckning"]),
    },
  )
  if twist == "cutoff":
    cutoff_id = await insert_posted_journal_entry(session, s, voucher_number=900_000 + index, entry_date=date(2026, 12, 31), source_type="year_end")
    await session.execute(
      text("INSERT INTO kontantmetod_cutoff_entries (company_id, fiscal_period_id, kind, journal_entry_id) VALUES (:c, :fp, 'payable', :je)"),
      {"c": s.company_id, "fp": s.fiscal_period_id, "je": cutoff_id},
    )
  return s, uuid4() if twist == "other_invoice" else invoice_id, voucher_id, payment_id


async def unlink_snapshot(session: AsyncSession, s: Seeded, result: Any) -> dict[str, Any]:
  wrote = {
    "invoices": "SELECT id, status, paid_amount, remaining_amount, paid_at::text FROM supplier_invoices WHERE company_id = :c",
    "payments": "SELECT id FROM supplier_invoice_payments WHERE company_id = :c",
    "tags": "SELECT id, supplier_invoice_id, journal_entry_id FROM transactions WHERE company_id = :c",
    "audit": """
      SELECT user_id, action, table_name, record_id, actor_id, old_state, new_state, description, actor_type, actor_label
        FROM audit_log WHERE company_id = :c AND table_name = 'supplier_invoice_payments'
    """,
  }
  rows = {name: [dict(r) for r in (await session.execute(text(sql), {"c": s.company_id})).mappings()] for name, sql in wrote.items()}
  return normalize({"result": result, **rows})


async def test_unlink_matches_accounted_sql_on_seeded_cases(session: AsyncSession) -> None:
  for statement in SQL.split("-- @@statement"):
    await (await session.connection()).exec_driver_sql(statement)

  rng = random.Random(SEED)
  seen: set[str] = set()
  for index in range(UNLINK_CASES):
    s, invoice_id, _, payment_id = await seed_unlink(session, rng, index)

    savepoint = await session.begin_nested()
    answered = await session.execute(
      text("SELECT pg_temp.unlink_supplier_invoice_from_voucher(:c, :u, :si, :p)"), {"c": s.company_id, "u": s.user_id, "si": invoice_id, "p": payment_id}
    )
    expected = await unlink_snapshot(session, s, answered.scalar_one())
    await savepoint.rollback()

    savepoint = await session.begin_nested()
    result = await unlink_supplier_invoice_from_voucher(session, s.company_id, s.user_id, invoice_id, payment_id)
    assert await unlink_snapshot(session, s, result) == expected, f"case {index}"
    await savepoint.rollback()

    answer = expected["result"]
    seen.add(f"ok:{answer['invoice_status']}" if answer["ok"] else answer["code"].removeprefix("UNLINK_SI_VOUCHER_"))
    if answer["ok"]:
      seen |= {name for name in ("document_on_voucher", "cleared_transaction_tags") if answer[name]}

  statuses = {f"ok:{status}" for status in ("registered", "approved", "overdue", "partially_paid")}
  assert {*UNLINK_CODES, *statuses, "document_on_voucher", "cleared_transaction_tags"} <= seen
