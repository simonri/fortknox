"""DB-level parity for the kundreskontra population and the paid invoices' payment days (PLAN §6.2: a function that needs
a database is compared against Accounted's own). The oracle is Accounted's SQL, run live: accounted_reskontra_reads.sql
holds the bodies as pg_temp twins, generated verbatim by docs/port/tools/parity/extract_reskontra_reads_sql.py.

The books are the ones of tests/integrity/test_pg_reskontra_population_rpc.py plus seeded random invoices (statuses,
totals in thousandths, payment rows around the as-of date, paid_at without rows, write-offs, deductions).
"""

import json
import random
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from api.invoices.reskontra_reads import get_ar_ledger_invoices, get_paid_invoice_days
from api.tests.fixtures.pg import scalar
from api.tests.integrity.test_pg_reskontra_population_rpc import InvoiceSeed, insert_invoice, insert_payment, insert_write_off, seed_receivables
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SQL = (Path(__file__).parent / "accounted_reskontra_reads.sql").read_text()
DATES = (None, "2026-01-31", "2026-03-02", "2026-06-14", "2026-06-30", "2026-07-12", "2026-09-30")
RANGES = (("2026-01-01", "2027-01-01"), ("2026-03-01", "2026-03-02"), ("2026-06-30", "2026-07-02"))


def _same_form(value: Any) -> Any:
  """Numbers as Decimal, whichever way JSON or the driver spelled them, so 1000 and 1000.00 compare equal."""
  if isinstance(value, dict):
    return {k: _same_form(v) for k, v in value.items()}
  if isinstance(value, list):
    return [_same_form(v) for v in value]
  return Decimal(value) if isinstance(value, int) and not isinstance(value, bool) else value


async def _oracle(session: AsyncSession, call: str, **params: Any) -> Any:
  return _same_form(json.loads(await scalar(session, f"SELECT CAST(pg_temp.{call} AS text)", **params), parse_float=Decimal))


async def _random_invoices(session: AsyncSession, rng: random.Random, r: Any) -> None:
  days = ("2026-01-31", "2026-03-01", "2026-06-13", "2026-06-30", "2026-07-01", "2026-08-15")
  for n in range(200, 380):
    status = rng.choice(["sent", "overdue", "partially_paid", "paid", "paid", "paid", "credited", "written_off", "cancelled"])
    total = rng.choice([1000, "99.999", 250, -400 if status in ("sent", "paid", "credited") else 400])
    deduction = rng.choice([0, 0, 0, 100]) if str(total) in ("1000", "250") else 0
    invoice_id = r.id(n)
    await insert_invoice(
      session,
      r.books,
      InvoiceSeed(
        id=invoice_id,
        customer_id=rng.choice([r.cust_a, r.cust_b, None]),
        number=str(n),
        status=status,
        total=total,
        paid=rng.choice([total, total, 0]) if status == "paid" else 0,
        invoice_date=rng.choice(days[:4]),
        due_date="2026-12-31",
        paid_at=rng.choice([None, *(f"{day}T23:30:00Z" for day in days)]) if status == "paid" else None,
        deduction=deduction,
      ),
    )
    if status in ("paid", "partially_paid") and rng.random() < 0.6 and str(total) == "1000":
      for part, amount in enumerate(rng.choice([(1000,), (400, 600), ("333.333", "333.333", "333.334"), (100,)])):
        await insert_payment(session, r.books, r.id(1000 + n * 10 + part), invoice_id, rng.choice(days), amount)
    if status == "written_off":
      await insert_write_off(session, r.books, invoice_id, rng.choice(days[1:4]), rng.choice([None, "2026-06-20", "2026-07-20"]))


@pytest.mark.parametrize("seed", range(3))
async def test_the_reads_answer_what_accounteds_sql_answers(session: AsyncSession, seed: int) -> None:
  for statement in SQL.split("-- @@statement"):
    await (await session.connection()).exec_driver_sql(statement)
  r = await seed_receivables(session)
  await _random_invoices(session, random.Random(seed), r)
  company_id: UUID = r.books.s.company_id

  sizes = []
  for customer_id in (None, r.cust_a, str(await scalar(session, "SELECT customer_id FROM invoices WHERE id = :id", id=r.id(14)))):
    for as_of in DATES:
      expected = await _oracle(
        session,
        "get_ar_ledger_invoices(:c, CAST(CAST(:d AS text) AS date), CAST(CAST(:customer AS text) AS uuid))",
        c=company_id,
        d=as_of,
        customer=customer_id,
      )
      assert _same_form(await get_ar_ledger_invoices(session, company_id, as_of, customer_id)) == expected
      sizes.append(len(expected))
  assert min(sizes) > 0 and max(sizes) > 100

  for start, before in RANGES:
    expected = await _oracle(
      session, "get_paid_invoice_days(:c, CAST(CAST(:f AS text) AS date), CAST(CAST(:b AS text) AS date))", c=company_id, f=start, b=before
    )
    assert _same_form(await get_paid_invoice_days(session, company_id, start, before)) == expected
