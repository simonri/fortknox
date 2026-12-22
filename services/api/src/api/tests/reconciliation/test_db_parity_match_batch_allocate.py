"""DB-level parity for match_batch_allocate (PLAN §6.2: a function that needs a database is compared against
Accounted's own). The oracle is Accounted's plpgsql, run live: accounted_match_batch_allocate.sql holds its latest body
and the SQL it calls (capture_bank_booking_context, lock_cash_account_booking_state, coerce_dimensions_bag,
commit_journal_entry) as pg_temp twins, generated verbatim by docs/port/tools/parity/extract_match_batch_allocate_sql.py.

Each seeded case runs the SQL in a savepoint, snapshots what it answered and wrote, rolls back, runs the Python port on
the same rows and compares: the result envelope (ids aside), the verifikat header and lines (texts, amounts, currency,
dimensions, order, series and number, bank_booking_context), every invoice it advanced, the payment rows and the bank
transaction. A refusal must be the same refusal; an exception must be an exception in both. The cases cover both
sides, one to three invoices, öre bands either side of 1 kr, cross-currency rates inside and outside the 10 % band,
missing rates, document dimension bags (shared, mixed, invalid), series settings, the settlement account topologies,
closed and missing periods, every validation refusal, viewers, strangers and the service-role actor.

Not compared, as recorded in DECISIONS (reconciliation.tests.01): account_id (the SQL left it NULL, the engine resolves
it), the account dimension rules (none seeded; the engine applies them where the SQL did not), lines on an account
missing from the chart (the engine refuses one it cannot seed; the cash-account ledgers 1931/1932 have chart rows here)
and sub-öre amounts (the engine stores js_round2 of each line where the SQL kept the numeric as given; amounts here
have at most two decimals, as bank amounts do).
"""

import json
import random
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.db.context import DBContext, set_session_context
from api.reconciliation.match_batch_allocate import match_batch_allocate
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_user
from api.tests.reconciliation.bank_booking_fakes import bank_booking  # noqa: F401 - fixture
from api.tests.reconciliation.match_batch_rows import seed_tenant
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("bank_booking")]

SQL = (Path(__file__).parent / "accounted_match_batch_allocate.sql").read_text()
CASES = 400
SEED = 3097


def money(value: float) -> Decimal:
  return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass
class Doc:
  total: Decimal
  currency: str = "SEK"
  rate: Decimal | None = None
  status: str = "open"
  number: str | None = None
  dims: Any = None
  remaining: Decimal | None = None


@dataclass
class Case:
  index: int
  side: str  # customer | supplier
  docs: list[Doc]
  allocations: list[dict[str, Any]] = field(default_factory=list)
  tx_amount: Decimal = Decimal(0)
  tx_currency: str = "SEK"
  tx_date: str = "2026-06-05"
  caller: str = "owner"  # owner | viewer | stranger | service | service_without_user | nobody
  series: Any = None
  cash: str = "none"  # none | one_enabled | two_enabled | own_row | own_row_other_currency
  period_closed: bool = False
  supplier_name: str = "Leverantör AB"


DIMS = [None, {"1": "100"}, {"1": "100"}, {"6": "P1", "1": " 200 "}, {"1": ""}, {"x": "1"}, {"1": 'a"b'}, {"2": "x" * 41}]


def generate(rng: random.Random, index: int) -> Case:
  side = rng.choice(["customer", "supplier"])
  n = rng.choice([1, 1, 1, 2, 2, 3])
  docs: list[Doc] = []
  for _ in range(n):
    total = money(rng.choice([rng.uniform(10, 5000), float(rng.randint(10, 5000)), rng.randint(10, 500) + 0.5]))
    doc = Doc(total=total)
    if rng.random() < 0.25:
      doc.currency = rng.choice(["EUR", "USD"])
      doc.rate = rng.choice(
        [Decimal(str(round(rng.uniform(9.5, 12.5), 4))), Decimal("10"), None] if rng.random() < 0.15 else [Decimal(str(round(rng.uniform(9.5, 12.5), 4)))]
      )
    if rng.random() < 0.06:
      doc.status = rng.choice(["paid", "draft", "cancelled"] if side == "customer" else ["paid", "draft"])
    doc.number = rng.choice([None, "", f"N-{rng.randint(1, 999)}", "X" * 40]) if rng.random() < 0.3 else f"F-{rng.randint(1, 99999)}"
    doc.dims = rng.choice(DIMS)
    if rng.random() < 0.15:
      doc.remaining = money(float(total) * rng.choice([0.5, 0.25, 1]))
    docs.append(doc)
  case = Case(index=index, side=side, docs=docs)
  case.supplier_name = rng.choice(["Leverantör AB", "Leverantör AB", "- Bindestreck -", " "])

  sign = Decimal(1) if side == "customer" else Decimal(-1)
  total = Decimal(0)
  for i, doc in enumerate(docs):
    open_amount = doc.remaining if doc.remaining is not None else doc.total
    if doc.currency == "SEK":
      delta = Decimal(str(rng.choice([0, 0, 0, 0.4, -0.4, 0.99, -0.99, 1, -1, 0.5, -0.5, 0.01, 5])))
      if rng.random() < 0.1:
        delta = -money(float(open_amount) / 2)
      amount = open_amount + delta
      if rng.random() < 0.3:
        amount = amount.to_integral_value(rounding=ROUND_HALF_UP)
    else:
      rate = doc.rate if doc.rate and doc.rate > 0 else Decimal(10)
      amount = money(float(open_amount * rate) * rng.uniform(0.85, 1.15))
    if rng.random() < 0.03:
      amount = Decimal(rng.choice([0, -5]))
    alloc: dict[str, Any] = {"kind": "customer_invoice" if side == "customer" else "supplier_invoice", "amount": float(amount)}
    alloc["_doc"] = i
    case.allocations.append(alloc)
    total += amount
  if rng.random() < 0.04:
    case.allocations.append(dict(case.allocations[0]))  # duplicate
  if rng.random() < 0.04:
    case.allocations[0]["kind"] = "customer_invoice" if side == "supplier" else "supplier_invoice"  # mixed / wrong id key
  if rng.random() < 0.03:
    case.allocations[-1]["kind"] = "bogus"
  case.tx_amount = sign * total
  roll = rng.random()
  if roll < 0.05:
    case.tx_amount += sign * Decimal("1")
  elif roll < 0.10:
    case.tx_amount -= sign * Decimal("1")
  elif roll < 0.14:
    case.tx_amount = -case.tx_amount
  elif roll < 0.16:
    case.tx_amount = Decimal(0)
  elif roll < 0.22:
    case.tx_amount += sign * Decimal("0.01")
  case.tx_date = rng.choice(["2026-06-05"] * 8 + ["2026-01-01", "2026-12-31", "2025-12-31"])
  case.period_closed = rng.random() < 0.04
  case.caller = rng.choice(["owner"] * 12 + ["viewer", "stranger", "service", "service_without_user", "nobody"])
  case.series = rng.choice([None, None, None, {"invoice_paid": "B", "supplier_invoice_paid": "C"}, {"invoice_paid": "bb"}, {"supplier_invoice_paid": "1"}])
  case.cash = rng.choice(["none", "none", "one_enabled", "two_enabled", "own_row", "own_row_other_currency"])
  return case


async def seed(session: AsyncSession, case: Case) -> tuple[Seeded, UUID, list[UUID], UUID | None]:
  s = await seed_tenant(session, is_closed=case.period_closed)
  company, user = s.company_id, s.user_id
  if case.series is not None:
    await session.execute(
      text("INSERT INTO company_settings (user_id, company_id, default_voucher_series_per_source_type) VALUES (:u, :c, CAST(:m AS jsonb))"),
      {"u": user, "c": company, "m": json.dumps(case.series)},
    )
  cash_id: UUID | None = None
  if case.cash in ("one_enabled", "own_row", "own_row_other_currency"):
    cash_id = uuid4()
    await session.execute(
      text("INSERT INTO cash_accounts (id, company_id, ledger_account, currency, source, enabled) VALUES (:id, :c, '1931', :cur, 'manual', true)"),
      {"id": cash_id, "c": company, "cur": "EUR" if case.cash == "own_row_other_currency" else "SEK"},
    )
  if case.cash == "two_enabled":
    for ledger in ("1931", "1932"):
      await session.execute(
        text("INSERT INTO cash_accounts (company_id, ledger_account, currency, source, enabled) VALUES (:c, :l, 'SEK', 'manual', true)"),
        {"c": company, "l": ledger},
      )
  # The engine books only on accounts in the chart (seeding standard BAS ones); a cash account's ledger has its row, as
  # Accounted's preview-parity seed gave it.
  for ledger in ("1931", "1932"):
    await session.execute(
      text("""INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance)
              VALUES (:u, :c, :n, 'Parity bank', 1, 'asset', 'debit')"""),
      {"u": user, "c": company, "n": ledger},
    )
  party = uuid4()
  if case.side == "customer":
    await session.execute(
      text("INSERT INTO customers (id, user_id, company_id, name, customer_type, country) VALUES (:id, :u, :c, 'Kund AB', 'swedish_business', 'SE')"),
      {"id": party, "u": user, "c": company},
    )
  else:
    await session.execute(
      text("INSERT INTO suppliers (id, user_id, company_id, name, supplier_type, country) VALUES (:id, :u, :c, :name, 'swedish_business', 'SE')"),
      {"id": party, "u": user, "c": company, "name": case.supplier_name},
    )
  ids: list[UUID] = []
  for i, doc in enumerate(case.docs):
    doc_id = uuid4()
    ids.append(doc_id)
    remaining = doc.remaining if doc.remaining is not None else doc.total
    paid = doc.total - remaining
    dims = json.dumps({} if doc.dims is None else doc.dims)
    if case.side == "customer":
      status = {"open": "sent", "paid": "paid", "draft": "draft", "cancelled": "cancelled"}[doc.status]
      if doc.status == "open" and paid > 0:
        status = "partially_paid"
      await session.execute(
        text("""
          INSERT INTO invoices (id, user_id, company_id, customer_id, invoice_number, invoice_date, due_date, status, currency, exchange_rate,
            subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment, default_dimensions)
          VALUES (:id, :u, :c, :p, :num, '2026-01-01', '2026-02-01', :status, :cur, :rate, :total, 0, :total, :paid, :remaining, 'standard_25',
                  CAST(:dims AS jsonb))
        """),
        {
          "id": doc_id,
          "u": user,
          "c": company,
          "p": party,
          "num": doc.number if doc.number is not None else f"F-{case.index}-{i}",
          "status": status,
          "cur": doc.currency,
          "rate": doc.rate,
          "total": doc.total,
          "paid": paid,
          "remaining": remaining,
          "dims": dims,
        },
      )
    else:
      status = {"open": "approved", "paid": "paid", "draft": "disputed"}[doc.status]
      if doc.status == "open" and paid > 0:
        status = "partially_paid"
      await session.execute(
        text("""
          INSERT INTO supplier_invoices (id, user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date,
            received_date, status, currency, exchange_rate, subtotal, vat_amount, total, paid_amount, remaining_amount, vat_treatment, reverse_charge,
            is_credit_note, default_dimensions)
          VALUES (:id, :u, :c, :p, :arrival, :num, '2026-01-01', '2026-02-01', '2026-01-01', :status, :cur, :rate, :total, 0, :total, :paid,
                  :remaining, 'standard_25', false, false, CAST(:dims AS jsonb))
        """),
        {
          "id": doc_id,
          "u": user,
          "c": company,
          "p": party,
          "arrival": i + 1,
          # supplier_invoices_number_not_blank: a blank number is NULL.
          "num": (doc.number + (str(i) if i else "")) or None if doc.number is not None else f"LF-{case.index}-{i}",
          "status": status,
          "cur": doc.currency,
          "rate": doc.rate,
          "total": doc.total,
          "paid": paid,
          "remaining": remaining,
          "dims": dims,
        },
      )
  tx_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions (id, user_id, company_id, date, description, amount, currency, category, cash_account_id)
      VALUES (:id, :u, :c, CAST(CAST(:d AS text) AS date), 'Parity', :amount, :cur, 'uncategorized', :cash)
    """),
    {
      "id": tx_id,
      "u": user,
      "c": company,
      "d": case.tx_date,
      "amount": case.tx_amount,
      "cur": case.tx_currency,
      "cash": cash_id if case.cash in ("own_row", "own_row_other_currency") else None,
    },
  )
  return s, tx_id, ids, cash_id


def allocations_for(case: Case, ids: list[UUID]) -> list[dict[str, Any]]:
  out = []
  for alloc in case.allocations:
    doc_id = str(ids[alloc["_doc"]])
    item = {"kind": alloc["kind"], "amount": alloc["amount"]}
    if case.side == "customer":
      item["invoice_id"] = doc_id
    else:
      item["supplier_invoice_id"] = doc_id
    out.append(item)
  return out


def normalize(value: Any) -> Any:
  """JSON values with every number a Decimal (jsonb numeric and the port's Decimal compare by value), ids and dates as
  their JSON text. A jsonb read back as text is parsed first."""
  if isinstance(value, str) and value[:1] in ("{", "["):
    value = json.loads(value, parse_float=Decimal, parse_int=Decimal)
  if isinstance(value, dict):
    return {k: normalize(v) for k, v in value.items()}
  if isinstance(value, list | tuple):
    return [normalize(v) for v in value]
  if isinstance(value, bool) or value is None:
    return value
  if isinstance(value, int | float):
    return Decimal(str(value))
  if isinstance(value, Decimal | str):
    return value
  return str(value)


def scrub(result: Any) -> Any:
  """Ids aside, and without the fee totals: the port has the fee rows of 20261028231700, the SQL here is the body before
  them (both always 0: no case passes fees). reconciliation.delta.06 regenerates the SQL at the pin and drops this."""
  if isinstance(result, dict):
    assert all(result.get(k, 0) == 0 for k in ("fees", "total_fees"))
    return {
      k: ("<id>" if k in ("journal_entry_id", "payment_id") and v is not None else scrub(v)) for k, v in result.items() if k not in ("fees", "total_fees")
    }
  if isinstance(result, list):
    return [scrub(v) for v in result]
  return result


async def snapshot(session: AsyncSession, case: Case, s: Seeded, tx_id: UUID, ids: list[UUID], result: Any) -> dict[str, Any]:
  rows = lambda sql, **p: session.execute(text(sql), p)  # noqa: E731
  tx = (await rows("SELECT journal_entry_id, is_business, invoice_id, supplier_invoice_id FROM transactions WHERE id = :id", id=tx_id)).mappings().one()
  snap: dict[str, Any] = {
    "result": scrub(normalize(result)),
    "tx": {
      "booked": tx["journal_entry_id"] is not None,
      "is_business": tx["is_business"],
      "invoice_id": tx["invoice_id"],
      "supplier_invoice_id": tx["supplier_invoice_id"],
    },
  }
  je_id = tx["journal_entry_id"]
  if je_id is not None:
    header = (
      (
        await rows(
          """SELECT user_id, entry_date, description, source_type, status, voucher_series, voucher_number, bank_booking_context
               FROM journal_entries WHERE id = :id""",
          id=je_id,
        )
      )
      .mappings()
      .one()
    )
    snap["header"] = {**dict(header), "bank_booking_context": normalize(header["bank_booking_context"])}
    lines = (
      await rows(
        """SELECT account_number, debit_amount, credit_amount, currency, line_description, dimensions, sort_order
             FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY sort_order""",
        id=je_id,
      )
    ).mappings()
    snap["lines"] = [{**dict(r), "dimensions": normalize(r["dimensions"])} for r in lines]
  table, payments = ("invoices", "invoice_payments") if case.side == "customer" else ("supplier_invoices", "supplier_invoice_payments")
  fk = "invoice_id" if case.side == "customer" else "supplier_invoice_id"
  extra = "" if case.side == "customer" else ", payment_journal_entry_id IS NOT NULL AS has_payment_je"
  snap["docs"] = [
    dict(r)
    for r in (await rows(f"SELECT status, paid_amount, remaining_amount, paid_at{extra} FROM {table} WHERE id = ANY(:ids) ORDER BY id", ids=ids)).mappings()
  ]
  snap["payments"] = [
    dict(r)
    for r in (
      await rows(
        f"""SELECT {fk} AS doc, user_id, payment_date, amount, currency, exchange_rate, payment_exchange_rate, transaction_id,
                   journal_entry_id IS NOT NULL AS has_je
              FROM {payments} WHERE {fk} = ANY(:ids) ORDER BY {fk}""",
        ids=ids,
      )
    ).mappings()
  ]
  return snap


async def as_caller(session: AsyncSession, case: Case, s: Seeded) -> UUID | None:
  """Play the case's caller for both sides: app.user_id for auth.uid(), parity.role for auth.role(). Returns the
  p_user_id to pass."""
  user: UUID | None = s.user_id
  role = "authenticated"
  if case.caller == "viewer":
    user = await insert_user(session)
    await insert_company_member(session, s.company_id, user, "viewer")
  elif case.caller == "stranger":
    user = await insert_user(session)
  if case.caller in ("service", "service_without_user"):
    await set_session_context(session, DBContext(actor_type="system", actor_label="parity"))
    role = "service_role"
  elif case.caller == "nobody":
    await set_session_context(session, DBContext())
    role = ""
  else:
    await set_session_context(session, DBContext(user_id=user, company_id=s.company_id, actor_type="user"))
  await session.execute(text("SELECT set_config('parity.role', :r, true)"), {"r": role})
  if case.caller == "service":
    return s.user_id
  return s.user_id if case.caller in ("stranger", "nobody") else None


async def run_sql(session: AsyncSession, tx_id: UUID, allocations: list[dict[str, Any]], company_id: UUID, user_id: UUID | None) -> Any:
  return (
    await session.execute(
      text("SELECT pg_temp.match_batch_allocate(CAST(:tx AS uuid), CAST(:a AS jsonb), CAST(:c AS uuid), CAST(:u AS uuid))"),
      {"tx": str(tx_id), "a": json.dumps(allocations), "c": str(company_id), "u": None if user_id is None else str(user_id)},
    )
  ).scalar_one()


async def test_match_batch_allocate_matches_accounted_sql_on_seeded_cases(session: AsyncSession) -> None:
  for statement in SQL.split("-- @@statement"):
    await (await session.connection()).exec_driver_sql(statement)

  rng = random.Random(SEED)
  seen: dict[str, int] = {}
  for index in range(CASES):
    case = generate(rng, index)
    s, tx_id, ids, _ = await seed(session, case)
    allocations = allocations_for(case, ids)
    user_id = await as_caller(session, case, s)

    sql_snap: dict[str, Any] | None = None
    outcome_sql: Any = None
    savepoint = await session.begin_nested()
    try:
      outcome_sql = await run_sql(session, tx_id, allocations, s.company_id, user_id)
      sql_snap = await snapshot(session, case, s, tx_id, ids, outcome_sql)
    except DBAPIError as err:
      cause = err.orig.__cause__ if err.orig is not None else None
      outcome_sql = ("raised", getattr(cause, "sqlstate", None))
    await savepoint.rollback()

    py_snap: dict[str, Any] | None = None
    outcome_py: Any = None
    savepoint = await session.begin_nested()
    try:
      outcome_py = await match_batch_allocate(session, tx_id, allocations, s.company_id, user_id)
      py_snap = await snapshot(session, case, s, tx_id, ids, outcome_py)
    except DBAPIError as err:
      cause = err.orig.__cause__ if err.orig is not None else None
      outcome_py = ("raised", getattr(cause, "sqlstate", None))
    except Exception as err:
      outcome_py = ("raised", getattr(err, "sqlstate", None) or getattr(err, "code", None))
    await savepoint.rollback()
    await set_session_context(session, DBContext())

    label = f"case {index}: {case}"
    if sql_snap is None:
      assert py_snap is None, f"{label}: SQL raised {outcome_sql}, the port answered {outcome_py}"
      assert outcome_py == outcome_sql, f"{label}: {outcome_sql} vs {outcome_py}"
      seen["raised"] = seen.get("raised", 0) + 1
      continue
    assert py_snap is not None, f"{label}: SQL answered {outcome_sql}, the port raised {outcome_py}"
    assert py_snap == sql_snap, label
    key = "ok" if sql_snap["result"].get("ok") else sql_snap["result"]["code"]
    seen[key] = seen.get(key, 0) + 1

  # The seeds reach the booking path and a spread of refusals (a regenerated seed that stops doing so fails here).
  assert seen.get("ok", 0) >= 80, seen
  assert seen.get("raised", 0) >= 20, seen
  assert len(seen) >= 15, seen
