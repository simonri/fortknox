"""DB-level parity for match_batch_allocate (PLAN §6.2: a function that needs a database is compared against
Accounted's own). The oracle is Accounted's plpgsql, run live: accounted_match_batch_allocate.sql holds its body at the
pin and the python_service SQL it calls (bank booking context, document_carried_sek, resolve_link_basis,
commit_journal_entry, ...) as pg_temp twins, generated verbatim by
docs/port/tools/parity/extract_match_batch_allocate_sql.py.

Each seeded case runs the SQL in a savepoint, snapshots what it answered and wrote, rolls back, runs the Python port on
the same rows and compares: the result envelope (ids aside), the verifikat header and lines (texts, amounts, currency,
dimensions, order, series and number, bank_booking_context, commit actor), every invoice it advanced, the payment rows
and the bank transaction with their link basis. A refusal must be the same refusal; an exception must be an exception in
both. The cases cover both sides, one to three invoices, öre bands either side of 1 kr, cross-currency rates inside and
outside the 10 % band, missing rates, invoices whose verifikat carries another figure (booked öresavrundning, another
rate), document dimension bags (shared, mixed, invalid), fee rows, rows from before, kontantmetoden with and without
cash lines, series settings, the settlement account topologies, closed and missing periods, every validation refusal,
booked, ignored and foreign bank rows, viewers, strangers, the service-role actor and the passed commit actor.

Not compared, as recorded in DECISIONS (reconciliation.tests.01): account_id (the SQL left it NULL, the engine resolves
it), the account dimension rules (none seeded; the engine applies them where the SQL did not), lines on an account
missing from the chart (the engine refuses one it cannot seed; the ledgers used here have chart rows) and sub-öre
amounts (the engine stores js_round2 of each line where the SQL kept the numeric as given; amounts here have at most two
decimals, as bank amounts do).
"""

import itertools
import json
import random
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.actor_context import CommitActor, run_with_actor
from api.common.db.context import DBContext, set_session_context
from api.reconciliation.match_batch_allocate import match_batch_allocate
from api.tests.fixtures.pg import Line, Seeded, insert_company_member, insert_posted_journal_entry, insert_user
from api.tests.reconciliation.bank_booking_fakes import bank_booking  # noqa: F401 - fixture
from api.tests.reconciliation.match_batch_rows import seed_tenant
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("bank_booking")]

SQL = (Path(__file__).parent / "accounted_match_batch_allocate.sql").read_text()
_numbers = itertools.count(1)
CASES = 700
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
  booked_sek: Decimal | None = None  # what its own verifikat left on 1510/2440; None: no verifikat
  part_payment: bool = False  # what is paid has its own verifikat and payment row, else only paid_amount says so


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
  method: str | None = None  # company_settings.accounting_method
  fees: Any = None
  debts: Any = None
  cash_lines: Any = None  # {document index: lines}, or a value that is no object
  row: str = "open"  # open | ignored | booked | stale_pointer
  actor: str | None = None  # p_actor_type


CHART = {
  "1510": "asset",
  "1511": "asset",
  "1930": "asset",
  "1931": "asset",
  "1932": "asset",
  "2440": "liability",
  "2441": "liability",
  "2611": "liability",
  "3001": "revenue",
  "3740": "revenue",
  "6570": "expense",
  "6999": "expense",
}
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
  for doc in docs:
    if rng.random() < 0.4:
      open_sek = (doc.remaining if doc.remaining is not None else doc.total) * (doc.rate or 1)
      doc.booked_sek = money(float(open_sek) * rng.choice([1, 1, 1.02, 0.95, 1.2])) if doc.currency != "SEK" else money(float(open_sek))
      if rng.random() < 0.6:
        doc.booked_sek = doc.booked_sek.to_integral_value(rounding=ROUND_HALF_UP)
    if doc.currency == "SEK" and doc.total != doc.total.to_integral_value() and rng.random() < 0.2:
      # A part payment left whole kronor open while the ledger still carries the issue's öre (20261127121500).
      doc.remaining = (doc.total / 2).to_integral_value(rounding=ROUND_HALF_UP)
      doc.booked_sek = doc.remaining + rng.choice([Decimal("0.5"), Decimal("-0.25")])
      doc.part_payment = True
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
  extend(rng, case)
  if isinstance(case.fees, list):
    total += sum((fee["amount"] for fee in case.fees if isinstance(fee.get("amount"), Decimal)), Decimal(0)) * (-1 if side == "customer" else 1)
  if isinstance(case.debts, list):
    total += sum((debt["amount"] for debt in case.debts if isinstance(debt, dict) and isinstance(debt.get("amount"), Decimal)), Decimal(0))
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


def extend(rng: random.Random, case: Case) -> None:
  """The optional parameters and the row's own state."""
  customer = case.side == "customer"
  case.actor = rng.choice([None, None, "user", "api_key", "mcp_oauth", "cron", "agent_chat"])
  case.row = rng.choice(["open"] * 30 + ["ignored", "booked", "stale_pointer"])
  if rng.random() < 0.02:
    case.tx_currency = "EUR"

  def extra(account: str, default_text: str) -> dict[str, Any]:
    row: dict[str, Any] = {"account": account, "amount": money(rng.uniform(0.5, 9))}
    roll = rng.random()
    if roll < 0.05:
      row["amount"] = rng.choice(["12", None, True, Decimal("0"), Decimal("-1"), Decimal("1.005")])
    elif roll < 0.10:
      row["account"] = rng.choice(["1930", "6999", None, "65700", "1511" if account != "1511" else "2441"])
    if rng.random() < 0.5:
      row["description"] = rng.choice([default_text, "  ", "", " Egen text ", "x" * 120, None])
    return row

  if rng.random() < 0.2:
    case.fees = [extra("6570", "Avgift") for _ in range(rng.choice([1, 1, 2, 5]))]
  elif rng.random() < 0.05:
    case.fees = rng.choice([[], {}, "x", [extra("6570", "Avgift") for _ in range(6)], [{"account": "6570", "amount": Decimal(99999)}]])
  if rng.random() < 0.2:
    case.debts = [extra("1511" if customer else "2441", "Gammal") for _ in range(rng.choice([1, 1, 2, 4]))]
  elif rng.random() < 0.05:
    case.debts = rng.choice([[], {}, [extra("1511" if customer else "2441", "Gammal") for _ in range(6)], ["x"]])

  if rng.random() < 0.25:
    case.method = "cash"
  elif rng.random() < 0.3:
    case.method = "accrual"
  if rng.random() < (0.75 if case.method == "cash" and customer else 0.03):
    case.cash_lines = {}
    for i, doc in enumerate(case.docs):
      if rng.random() < 0.9:
        doc.booked_sek, doc.currency, doc.rate, doc.remaining = None, "SEK", None, None
        doc.status = "open"
      amount = Decimal(str(next((a["amount"] for a in case.allocations if a["_doc"] == i), 0)))
      vat = money(float(doc.total) * 0.2)
      ore = amount - doc.total
      lines: list[Any] = [
        {"account_number": "3001", "debit_amount": 0, "credit_amount": doc.total - vat, "line_description": rng.choice(["Försäljning", " ", None])},
        {"account_number": "2611", "debit_amount": 0, "credit_amount": vat, "dimensions": rng.choice([None, {"1": "300"}, {"x": "1"}, {}])},
      ]
      if ore != 0:
        lines.append({"account_number": "3740", "debit_amount": max(-ore, Decimal(0)), "credit_amount": max(ore, Decimal(0))})
      roll = rng.random()
      if roll < 0.04:
        lines[0]["credit_amount"] += 1
      elif roll < 0.06:
        lines[1]["account_number"] = rng.choice(["6999", "26", None])
      elif roll < 0.08:
        lines[0]["debit_amount"] = rng.choice(["1", None, Decimal("1.5"), Decimal("-1")])
      elif roll < 0.10:
        lines = rng.choice([[], {"a": 1}, ["x"], lines * 26])
      if rng.random() < 0.97:
        case.cash_lines[i] = lines
    if rng.random() < 0.03:
      case.cash_lines = rng.choice([[], "x"])


async def posted(session: AsyncSession, case: Case, s: Seeded, lines: list[Line]) -> UUID | None:
  """A posted verifikat, or None in a closed period (which refuses one)."""
  if case.period_closed:
    return None
  return await insert_posted_journal_entry(session, s, voucher_number=next(_numbers), voucher_series="Z", lines=lines, entry_date=date(2026, 1, 1))


async def seed(session: AsyncSession, case: Case) -> tuple[Seeded, UUID, list[UUID], UUID | None]:
  s = await seed_tenant(session, is_closed=case.period_closed)
  company, user = s.company_id, s.user_id
  if case.series is not None or case.method is not None:
    await session.execute(
      text("""INSERT INTO company_settings (user_id, company_id, default_voucher_series_per_source_type, accounting_method)
              VALUES (:u, :c, CAST(:m AS jsonb), COALESCE(:method, 'accrual'))"""),
      {"u": user, "c": company, "m": json.dumps(case.series or {}), "method": case.method},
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
  for number, kind in CHART.items():
    await session.execute(
      text("""INSERT INTO chart_of_accounts (user_id, company_id, account_number, account_name, account_class, account_type, normal_balance, is_active)
              VALUES (:u, :c, :n, 'Parity', :cls, :t, 'debit', :active)"""),
      {"u": user, "c": company, "n": number, "cls": int(number[0]), "t": kind, "active": number != "6999"},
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
          "num": doc.number + (str(i) if i else "") if doc.number is not None else f"F-{case.index}-{i}",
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
  for doc_id, doc in zip(ids, case.docs, strict=True):
    if doc.booked_sek is None or doc.booked_sek <= 0 or doc.status == "draft":  # invoices_draft_has_no_verifikat
      continue
    paid = doc.total - doc.remaining if doc.part_payment and doc.remaining is not None else Decimal(0)
    booked = doc.booked_sek + paid
    if case.side == "customer":
      lines = [Line("1510", debit_amount=booked), Line("3001", credit_amount=booked)]
      link = "UPDATE invoices SET journal_entry_id = :je WHERE id = :id"
    else:
      lines = [Line("6570", debit_amount=booked), Line("2440", credit_amount=booked)]
      link = "UPDATE supplier_invoices SET registration_journal_entry_id = :je WHERE id = :id"
    await session.execute(text(link), {"je": await posted(session, case, s, lines), "id": doc_id})
    if paid > 0 and not case.period_closed:
      debit, credit = ("1930", "1510") if case.side == "customer" else ("2440", "1930")
      payments, fk = ("invoice_payments", "invoice_id") if case.side == "customer" else ("supplier_invoice_payments", "supplier_invoice_id")
      voucher = await posted(session, case, s, [Line(debit, debit_amount=paid), Line(credit, credit_amount=paid)])
      await session.execute(
        text(f"""INSERT INTO {payments} (user_id, company_id, {fk}, payment_date, amount, currency, journal_entry_id)
                 VALUES (:u, :c, :id, '2026-01-01', :amount, 'SEK', :je)"""),
        {"u": user, "c": company, "id": doc_id, "amount": paid, "je": voucher},
      )
  pointer: UUID | None = None
  # The anchor triggers refuse a pointer on a row whose cash account has another currency.
  anchorable = case.cash != "own_row_other_currency" and not (case.cash == "own_row" and case.tx_currency != "SEK")
  if case.row in ("booked", "stale_pointer") and anchorable and not case.period_closed:
    # assert_bank_anchor_journal: a pointer's verifikat books the row's settlement account in the row's direction.
    banks, five = ("1930", "1931", "1932"), Decimal(5)
    if case.tx_amount < 0:
      pointer = await posted(session, case, s, [Line("6570", debit_amount=3 * five), *(Line(bank, credit_amount=five) for bank in banks)])
    else:
      pointer = await posted(session, case, s, [Line("6570", credit_amount=3 * five), *(Line(bank, debit_amount=five) for bank in banks)])
  tx_id = uuid4()
  await session.execute(
    text("""
      INSERT INTO transactions (id, user_id, company_id, date, description, amount, currency, category, cash_account_id, is_ignored, journal_entry_id)
      VALUES (:id, :u, :c, CAST(CAST(:d AS text) AS date), 'Parity', :amount, :cur, 'uncategorized', :cash, :ignored, :pointer)
    """),
    {
      "id": tx_id,
      "u": user,
      "c": company,
      "d": case.tx_date,
      "amount": case.tx_amount,
      "cur": case.tx_currency,
      "cash": cash_id if case.cash in ("own_row", "own_row_other_currency") else None,
      "ignored": case.row == "ignored",
      "pointer": pointer,
    },
  )
  if case.row == "stale_pointer" and pointer is not None:
    # A verifikat no longer posted: the storno flips the status under the engine's flag.
    await session.execute(text("UPDATE journal_entries SET status = 'reversed' WHERE id = :id"), {"id": pointer})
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
  """Ids aside."""
  if isinstance(result, dict):
    return {k: ("<id>" if k in ("journal_entry_id", "payment_id") and v is not None else scrub(v)) for k, v in result.items()}
  if isinstance(result, list):
    return [scrub(v) for v in result]
  return result


async def snapshot(session: AsyncSession, case: Case, s: Seeded, tx_id: UUID, ids: list[UUID], result: Any) -> dict[str, Any]:
  rows = lambda sql, **p: session.execute(text(sql), p)  # noqa: E731
  tx = (await rows("SELECT * FROM transactions WHERE id = :id", id=tx_id)).mappings().one()
  snap: dict[str, Any] = {
    "result": scrub(normalize(result)),
    "tx": {
      "booked": tx["journal_entry_id"] is not None,
      "is_business": tx["is_business"],
      "invoice_id": tx["invoice_id"],
      "supplier_invoice_id": tx["supplier_invoice_id"],
      "link_basis": tx["link_basis"],
      "link_evidence": tx["link_evidence"],
      "reconciliation_method": tx["reconciliation_method"],
    },
  }
  je_id = tx["journal_entry_id"]
  if je_id is not None and result.get("ok"):
    header = (
      (
        await rows(
          """SELECT user_id, entry_date, description, source_type, status, voucher_series, voucher_number, bank_booking_context,
                    committed_actor_type, committed_actor_label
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
        f"""SELECT {fk} AS doc, user_id, payment_date, amount, currency, exchange_rate, payment_exchange_rate, transaction_id, link_basis, link_evidence,
                   journal_entry_id IS NOT NULL AS has_je
              FROM {payments} WHERE {fk} = ANY(:ids) ORDER BY {fk}, transaction_id NULLS FIRST""",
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


def jsonb(value: Any) -> str | None:
  return None if value is None else json.dumps(value, default=float)


async def run_sql(session: AsyncSession, case: Case, tx_id: UUID, allocations: list[dict[str, Any]], cash: Any, company_id: UUID, user_id: UUID | None) -> Any:
  return (
    await session.execute(
      text("""SELECT pg_temp.match_batch_allocate(CAST(:tx AS uuid), CAST(:a AS jsonb), CAST(:c AS uuid), CAST(:u AS uuid), :actor, :label,
                CAST(:fees AS jsonb), CAST(:cash AS jsonb), CAST(:debts AS jsonb))"""),
      {
        "tx": str(tx_id),
        "a": json.dumps(allocations),
        "c": str(company_id),
        "u": None if user_id is None else str(user_id),
        "actor": case.actor,
        "label": None if case.actor is None else "Parity",
        "fees": jsonb(case.fees),
        "cash": jsonb(cash),
        "debts": jsonb(case.debts),
      },
    )
  ).scalar_one()


async def run_port(session: AsyncSession, case: Case, tx_id: UUID, allocations: list[dict[str, Any]], cash: Any, company_id: UUID, user_id: UUID | None) -> Any:
  async def call() -> Any:
    return await match_batch_allocate(session, tx_id, allocations, company_id, user_id, fee_lines=case.fees, cash_lines=cash, debt_lines=case.debts)

  if case.actor is None:
    return await call()
  return await run_with_actor(CommitActor(case.actor, "Parity"), call)  # type: ignore[arg-type]


async def test_match_batch_allocate_matches_accounted_sql_on_seeded_cases(session: AsyncSession) -> None:
  for statement in SQL.split("-- @@statement"):
    await (await session.connection()).exec_driver_sql(statement)

  rng = random.Random(SEED)
  seen: dict[str, int] = {}
  for index in range(CASES):
    case = generate(rng, index)
    s, tx_id, ids, _ = await seed(session, case)
    allocations = allocations_for(case, ids)
    cash = {str(ids[i]): lines for i, lines in case.cash_lines.items()} if isinstance(case.cash_lines, dict) else case.cash_lines
    user_id = await as_caller(session, case, s)

    sql_snap: dict[str, Any] | None = None
    outcome_sql: Any = None
    savepoint = await session.begin_nested()
    try:
      outcome_sql = await run_sql(session, case, tx_id, allocations, cash, s.company_id, user_id)
      sql_snap = await snapshot(session, case, s, tx_id, ids, outcome_sql)
    except DBAPIError as err:
      cause = err.orig.__cause__ if err.orig is not None else None
      outcome_sql = ("raised", getattr(cause, "sqlstate", None))
    await savepoint.rollback()

    py_snap: dict[str, Any] | None = None
    outcome_py: Any = None
    savepoint = await session.begin_nested()
    try:
      outcome_py = await run_port(session, case, tx_id, allocations, cash, s.company_id, user_id)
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
    if key == "ok":
      for name in ("fees", "debts"):
        if sql_snap["result"][f"total_{name}"] > 0:
          seen[f"ok_{case.side}_{name}"] = seen.get(f"ok_{case.side}_{name}", 0) + 1
      if sql_snap["result"]["cash_method"]:
        seen["ok_cash"] = seen.get("ok_cash", 0) + 1
      if any(doc.booked_sek is not None for doc in case.docs):
        seen["ok_registered"] = seen.get("ok_registered", 0) + 1

  # The seeds reach the booking path and a spread of refusals (a regenerated seed that stops doing so fails here).
  assert seen.get("ok", 0) >= 100, seen
  assert seen.get("raised", 0) >= 20, seen
  for booked in ("ok_registered", "ok_cash", "ok_customer_fees", "ok_supplier_fees", "ok_customer_debts", "ok_supplier_debts"):
    assert seen.get(booked, 0) >= 5, (booked, seen)
  assert len(seen) >= 35, seen
