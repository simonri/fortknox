"""DB-level parity for the Fortnox number repair, its revert and the KPI supplier invoice read (PLAN §6.2: a function
that needs a database is compared against Accounted's own). The oracle is Accounted's SQL, run live:
accounted_supplier_number_rpcs.sql holds the bodies as pg_temp twins, generated verbatim by
docs/port/tools/parity/extract_supplier_number_rpcs_sql.py.

Each seeded company runs the SQL in a savepoint, snapshots what it answered and wrote, rolls back, runs the Python port
on the same rows and compares. The numbers are drawn from a small pool, so invoices hold, wait for, swap and reuse each
other's numbers; some are edited or taken between the repair and the revert.
"""

import json
import random
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.supplier_invoices.service import get_kpi_supplier_invoices, repair_fortnox_supplier_invoice_numbers, revert_fortnox_supplier_invoice_numbers
from api.tests.fixtures.pg import Seeded, seed_company
from api.tests.purchasing.test_db_parity_purchasing_gate_rpcs import normalize, raised, rows, scrub
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SQL = (Path(__file__).parent / "accounted_supplier_number_rpcs.sql").read_text()
CASES = 150
SEED = 1157
ACTOR = {"type": "user", "id": "u-1", "label": "parity"}
DAYS = (date(2026, 5, 1), date(2026, 5, 1), date(2026, 6, 1), date(2026, 7, 1))
NUMBERS = ("1", "2", "3", "4", "5", "01", "A-1", "a-1", "Å2")


async def install(session: AsyncSession) -> None:
  for statement in SQL.split("-- @@statement"):
    await (await session.connection()).exec_driver_sql(statement)


async def seed(session: AsyncSession, rng: random.Random) -> tuple[Seeded, list[dict[str, Any]]]:
  """A company's invoices, and a Fortnox record for most of them."""
  s = await seed_company(session)
  suppliers = [
    (await rows(session, "INSERT INTO suppliers (user_id, company_id, name) VALUES (:u, :c, :n) RETURNING id", u=s.user_id, c=s.company_id, n=f"Lev {n}"))[0][
      "id"
    ]
    for n in range(2)
  ]
  records: list[dict[str, Any]] = []
  live: set[tuple[UUID, str]] = set()
  for arrival, given in enumerate(rng.sample(NUMBERS, len(NUMBERS)) + ["7", "8"], start=1):
    supplier = rng.choice(suppliers)
    number = rng.choice([given] * 8 + [None, "EGET"])
    status = rng.choice(["registered"] * 6 + ["credited", "paid"])
    if number is not None and status != "credited":
      if (supplier, number) in live:
        continue
      live.add((supplier, number))
    invoice = {
      "day": rng.choice(DAYS),
      "total": rng.choice([1250, 1250, 99.5]),
      "credit": status == "credited" and rng.random() < 0.5,
      "reference": rng.choice([None, None, None, "", "7001234", *NUMBERS[:4]]),
    }
    found = await rows(
      session,
      """INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, fortnox_number, invoice_date, due_date,
                                        status, currency, subtotal, vat_amount, total, remaining_amount, is_credit_note, payment_reference)
         VALUES (:u, :c, :s, :a, :number, :fortnox, :day, '2026-08-30', :status, 'SEK', :total, 0, :total, :total, :credit, :reference) RETURNING id""",
      u=s.user_id,
      c=s.company_id,
      s=supplier,
      a=arrival,
      number=number,
      fortnox=rng.choice([None, given]),
      status=status,
      **invoice,
    )
    if rng.random() < 0.3:
      await seed_payment(session, rng, s, found[0]["id"], given)
    if rng.random() < 0.88:
      records.append(
        {
          "given_number": rng.choice([given, given, given, f" {given} ", int(given) if given in "12345" else given]),
          "invoice_number": rng.choice([*NUMBERS, *NUMBERS, "N-1", "N-1", "N-2", "  ", None]),
          "invoice_date": str(invoice["day"] if rng.random() < 0.93 else date(2026, 1, 1)),
          "total": rng.choice([invoice["total"], str(invoice["total"])]) if rng.random() < 0.95 else 1,
          "currency": "SEK",
          "is_credit_note": invoice["credit"],
          "source": "stored_payload",
        }
      )
  records += rng.choice([[], [{"given_number": "999", "invoice_number": "X"}], [{"given_number": ""}, records[0]] if records else []])
  rng.shuffle(records)
  return s, records


async def seed_payment(session: AsyncSession, rng: random.Random, s: Seeded, invoice_id: UUID, given: str) -> None:
  batch = await rows(
    session,
    """INSERT INTO supplier_payment_batches (company_id, user_id, format, total_amount, item_count, msg_id, debtor_snapshot)
       VALUES (:c, :u, 'bg_lb', 1250, 1, :m, '{}') RETURNING id""",
    c=s.company_id,
    u=s.user_id,
    m=str(uuid4())[:30],
  )
  await session.execute(
    text("""
      INSERT INTO supplier_payment_batch_items
        (batch_id, company_id, supplier_invoice_id, amount, payment_date, payee_type, payee_bankgiro, payee_name, reference_type, reference)
      VALUES (:b, :c, :i, 1250, :d, 'bankgiro', '123-4567', 'Leverantör AB', :type, :reference)
    """),
    {
      "b": batch[0]["id"],
      "c": s.company_id,
      "i": invoice_id,
      "d": date(2026, 6, rng.randint(1, 28)),
      "type": rng.choice(["invoice_number", "invoice_number", "ocr"]),
      "reference": rng.choice([given, f" {given}", "X"]),
    },
  )


async def snapshot(session: AsyncSession, company_id: UUID) -> Any:
  invoices = await rows(
    session, "SELECT id, supplier_invoice_number, payment_reference, fortnox_number FROM supplier_invoices WHERE company_id = :c ORDER BY id", c=company_id
  )
  logged = await rows(
    session,
    """SELECT aggregate_id, aggregate_type, event_type, correlation_id, causation_id, payload, actor FROM processing_history
        WHERE company_id = :c AND event_type LIKE 'SupplierInvoiceNumber%' ORDER BY seq""",
    c=company_id,
  )
  return [normalize(invoices), normalize(logged)]


async def edit_between(session: AsyncSession, rng: random.Random, company_id: UUID) -> None:
  """What a user does after a repair: an edited number, and a new invoice that takes an old one."""
  for row in await rows(
    session,
    """SELECT id, supplier_id, fortnox_number FROM supplier_invoices
        WHERE company_id = :c AND fortnox_number IS DISTINCT FROM supplier_invoice_number ORDER BY id""",
    c=company_id,
  ):
    chance = rng.random()
    if chance < 0.15:
      await session.execute(text("UPDATE supplier_invoices SET payment_reference = 'ÄNDRAD' WHERE id = :id"), {"id": row["id"]})
    elif chance < 0.35 and row["fortnox_number"]:
      await session.execute(
        text("""
          INSERT INTO supplier_invoices (user_id, company_id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status, currency,
                                         subtotal, vat_amount, total, remaining_amount)
          SELECT user_id, company_id, supplier_id, arrival_number + 100, fortnox_number, '2026-08-01', '2026-08-30', 'registered', 'SEK', 1, 0, 1, 1
            FROM supplier_invoices WHERE id = :id
          ON CONFLICT DO NOTHING
        """),
        {"id": row["id"]},
      )


async def test_the_repair_and_its_revert_answer_and_write_as_the_sql(session: AsyncSession) -> None:
  await install(session)
  rng = random.Random(SEED)
  repaired: Counter[str] = Counter()
  reverted: Counter[str] = Counter()
  for case in range(CASES):
    s, records = await seed(session, rng)
    edits = rng.randrange(10**9)
    run_id = uuid4()

    async def answers(sql: bool, s: Seeded = s, records: list[dict[str, Any]] = records, edits: int = edits, run_id: UUID = run_id) -> list[Any]:
      out: list[Any] = []
      for dry_run in (True, False):
        if sql:
          params = {"c": s.company_id, "r": json.dumps(records), "a": json.dumps(ACTOR), "d": dry_run, "run": run_id}
          found = await session.execute(
            text("SELECT pg_temp.repair_fortnox_supplier_invoice_numbers(:c, CAST(:r AS jsonb), CAST(:a AS jsonb), :d, :run)"), params
          )
          out.append(normalize(found.scalar_one()))
        else:
          out.append(normalize(await repair_fortnox_supplier_invoice_numbers(session, s.company_id, records, ACTOR, dry_run, run_id)))
        out.append(await snapshot(session, s.company_id))
      await edit_between(session, random.Random(edits), s.company_id)
      for dry_run in (True, False):
        if sql:
          found = await session.execute(
            text("SELECT pg_temp.revert_fortnox_supplier_invoice_numbers(:c, :run, CAST(:a AS jsonb), :d)"),
            {"c": s.company_id, "run": run_id, "a": json.dumps(ACTOR), "d": dry_run},
          )
          out.append(normalize(found.scalar_one()))
        else:
          out.append(normalize(await revert_fortnox_supplier_invoice_numbers(session, s.company_id, run_id, ACTOR, dry_run)))
        invoices, logged = await snapshot(session, s.company_id)
        # The invoice edit_between adds has another id in each run.
        out.append([[row for row in invoices if row["fortnox_number"]], logged])
      return [scrub(value, ("reverted_event_id", "causation_id")) for value in out]

    async with session.begin_nested() as savepoint:
      expected = await answers(sql=True)
      await savepoint.rollback()
    async with session.begin_nested() as savepoint:
      actual = await answers(sql=False)
      await savepoint.rollback()

    assert actual[6]["correlation_id"] != str(run_id)
    assert without_run(actual) == without_run(expected), f"case {case}"
    repaired.update(row["outcome"] for row in actual[0]["rows"])
    reverted.update(row["outcome"] for row in actual[4]["rows"])

  outcomes = "corrected reused_number number_taken already_correct no_supplier_number changed_by_user header_mismatch not_found invalid_row".split()
  assert all(repaired[outcome] >= 5 for outcome in outcomes), repaired
  assert all(reverted[outcome] >= 5 for outcome in ("reverted", "changed_since", "number_taken")), reverted


def without_run(answers: list[Any]) -> Any:
  """The answers with the id a written revert gives its own run taken out."""
  return json.loads(json.dumps(answers, default=str).replace(answers[6]["correlation_id"], "<run>"))


async def test_a_refusal_carries_the_sqls_message_and_sqlstate(session: AsyncSession) -> None:
  await install(session)
  s = await seed_company(session)
  repair = "SELECT pg_temp.repair_fortnox_supplier_invoice_numbers(CAST(:c AS uuid), CAST(:r AS jsonb), CAST(:a AS jsonb), :d)"
  revert = "SELECT pg_temp.revert_fortnox_supplier_invoice_numbers(CAST(:c AS uuid), CAST(:r AS uuid), CAST(:a AS jsonb), :d)"
  run_id = uuid4()
  cases: list[tuple[str, UUID | None, Any, dict[str, Any] | None, bool]] = [
    (repair, None, [], None, True),
    (repair, s.company_id, {}, None, True),
    (repair, s.company_id, None, None, True),
    (repair, s.company_id, [], None, False),
    (repair, s.company_id, [], {"type": "user"}, False),
    (repair, s.company_id, [], {"type": "", "id": "1"}, False),
    (repair, s.company_id, [{"given_number": "1", "total": "tolv"}], None, True),
    (revert, None, run_id, None, True),
    (revert, s.company_id, None, None, True),
    (revert, s.company_id, run_id, {"id": "1"}, False),
  ]
  for sql, company_id, asked, actor, dry_run in cases:
    sent = asked if sql is revert or asked is None else json.dumps(asked)
    params = {"c": company_id, "r": sent, "a": json.dumps(actor) if actor is not None else None, "d": dry_run}
    with pytest.raises(DBAPIError) as expected:
      async with session.begin_nested():
        await session.execute(text(sql), params)
    port = repair_fortnox_supplier_invoice_numbers if sql is repair else revert_fortnox_supplier_invoice_numbers
    with pytest.raises(DBAPIError) as actual:
      async with session.begin_nested():
        await port(session, company_id, asked, actor, dry_run)
    assert raised(actual.value)[2] == raised(expected.value)[2], (company_id, asked, actor)
    assert raised(expected.value)[1] in str(actual.value)


async def test_the_kpi_read_answers_as_the_sql(session: AsyncSession) -> None:
  await install(session)
  rng = random.Random(SEED)
  seen = 0
  for _ in range(20):
    s, _records = await seed(session, rng)
    window = {"c": s.company_id, "f": date(2026, 5, 1), "t": rng.choice([date(2026, 6, 1), date(2026, 5, 31), date(2026, 12, 31)])}
    expected = (await session.execute(text("SELECT pg_temp.get_kpi_supplier_invoices(:c, :f, :t)"), window)).scalar_one()
    actual = await get_kpi_supplier_invoices(session, s.company_id, str(window["f"]), str(window["t"]))
    assert normalize(actual) == normalize(expected)
    seen += len(actual)
  assert seen > 40
