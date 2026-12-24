"""Harness for the ingest pipeline port (src/lib/transactions/__tests__/ingest.test.ts).

The TS ran ingestTransactions over a queued Supabase mock and mocked the mapping engine, createTransactionJournalEntry,
getBestInvoiceMatch, fetchExchangeRate and loadOpenRotRutPayoutRequests. Here the pipeline runs against the migrated
database: a queued map row is a stored transactions row (booked = a journal_entry_id, written with FK enforcement
off), a queued cash_accounts row is a real cash account, and a queued `{ error }` on a write is a statement the
database refuses (a temporary trigger). The mocked collaborators are replaced on their modules by recorders that
answer what the case sets (vi.fn() answered undefined: None here). upsertCounterpartyTemplate ran against the mock
client, so it is a recorder too. The default cash account is read for real.
"""

import importlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping import counterparty_templates, mapping_engine, transaction_entries
from api.currency import riksbanken
from api.invoices import service as invoices_service
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import insert_bank_connection, insert_cash_account, insert_transaction, replica
from api.tests.port_manifest import behind_pin, pending_repin
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

INGEST_TS = "src/lib/transactions/ingest.ts"

# Where a collaborator's callers import it from: the function is replaced on each of these that has it.
CONSUMERS = (
  "api.transactions.ingest",
  "api.invoices.service",
  "api.invoices.customer_invoice_ingest_matcher",
  "api.invoices.rot_rut_ingest_matchers",
  "api.invoices.collections_ingest_matcher",
  "api.transactions.payments.order_ingest_matcher",
)


def ingest_head(reason: str) -> pytest.MarkDecorator:
  """A case whose rule comes with the rest of ingest.ts (the matchers, the split)."""
  return behind_pin("files", INGEST_TS, reason)


def seam(monkeypatch: pytest.MonkeyPatch, module: str, name: str, fake: Any) -> None:
  """Replace a collaborator where it is defined and where it is imported. One whose own chunk has not landed is let
  through while ingest.ts is behind the pin, and required once it is not."""
  required = INGEST_TS not in pending_repin("files")
  try:
    home = importlib.import_module(module)
  except ModuleNotFoundError:
    if required:
      raise
  else:
    monkeypatch.setattr(home, name, fake, raising=required)
  for consumer in CONSUMERS:
    if hasattr(importlib.import_module(consumer), name):
      monkeypatch.setattr(importlib.import_module(consumer), name, fake)


class Bag(dict[str, Any]):
  """A collaborator's answer, read as a dict or by attribute."""

  __getattr__ = dict.__getitem__


@dataclass
class IngestLog:
  """The pipeline's own log records (`api.transactions.ingest.log`)."""

  lines: list[dict[str, Any]]
  bound: dict[str, Any] = field(default_factory=dict)

  def bind(self, **context: Any) -> "IngestLog":
    return IngestLog(self.lines, {**self.bound, **context})

  def _add(self, level: str, msg: str, context: dict[str, Any]) -> None:
    self.lines.append({"level": level, "msg": msg, **self.bound, **context})

  def info(self, msg: str, **context: Any) -> None:
    self._add("info", msg, context)

  def warning(self, msg: str, **context: Any) -> None:
    self._add("warn", msg, context)

  def error(self, msg: str, **context: Any) -> None:
    self._add("error", msg, context)

  exception = error


def make_raw(**overrides: Any) -> dict[str, Any]:
  """makeRaw: a RawTransaction with the TS's defaults."""
  return {
    "date": "2024-06-15",
    "description": "Test transaction",
    "amount": -250.0,
    "currency": "SEK",
    "external_id": f"ext-{uuid4().hex[:6]}",
    "mcc_code": None,
    "merchant_name": None,
    "reference": None,
    "bank_connection_id": None,
    "import_source": "test",
    **overrides,
  }


def make_mapping_result(**overrides: Any) -> dict[str, Any]:
  """makeMappingResult."""
  return {
    "rule": None,
    "debit_account": "5410",
    "credit_account": "1930",
    "risk_level": "low",
    "confidence": 0.9,
    "requires_review": False,
    "default_private": False,
    "vat_lines": [],
    "description": "Office supplies",
    **overrides,
  }


@dataclass
class IngestWorld:
  session: AsyncSession
  company: UUID
  user: User
  # What the mocked collaborators answer (an Exception is raised). The TS's `mockResolvedValue(...)`.
  mapping: Any = field(default_factory=lambda: make_mapping_result(confidence=0.5))
  journal_entry: Any = None
  invoice_match: Any = None
  # loadInvoiceMatchPool's answers, one a call; then the last again.
  invoice_pools: list[Any] = field(default_factory=lambda: [Bag(invoices=[])])
  payment_orders: list[dict[str, Any]] = field(default_factory=list)
  settle: Any = None
  auto_book: bool = False
  auto_book_split: Any = None
  rot_rut_pool: list[dict[str, Any]] = field(default_factory=list)
  rate: Any = None
  calls: dict[str, list[Any]] = field(default_factory=dict)

  def record(self, name: str, *args: Any) -> None:
    self.calls.setdefault(name, []).append(args)

  def called(self, name: str) -> list[Any]:
    return self.calls.get(name, [])

  async def stored(self, *, booked: bool = False, ledger: str | None = None, tx_date: str = "2024-06-15", amount: Any = -250, **columns: Any) -> UUID:
    """One stored transactions row of a map query. Columns the TS row left out are NULL (currency included). A booked
    row points at a verifikat id (FK off), or, with `ledger`, at a real posted verifikat whose bank leg is on that
    ledger account (the bank-anchor trigger checks it when the row is later bound to a cash account)."""
    values: dict[str, Any] = {"currency": None, "description": columns.get("original_description") or "", **columns}
    if ledger is not None:
      sek = abs(Decimal(str(amount)))
      bank_leg = (ledger, 0, sek) if Decimal(str(amount)) < 0 else (ledger, sek, 0)
      other = ("6200", sek, 0) if Decimal(str(amount)) < 0 else ("3001", 0, sek)
      values["journal_entry_id"] = await posted_entry(self.session, self.company, self.user, [other, bank_leg])
    elif booked and "journal_entry_id" not in values:
      values["journal_entry_id"] = uuid4()
    async with replica(self.session):
      return await insert_transaction(self.session, self.company, self.user.id, tx_date=date.fromisoformat(tx_date), amount=Decimal(str(amount)), **values)

  async def cash(self, ledger_account: str, iban: str | None = None, currency: str = "SEK", **columns: Any) -> str:
    """A cash_accounts row of the company (the TS's cashAccountRows entry)."""
    return str(await insert_cash_account(self.session, self.company, ledger_account=ledger_account, currency=currency, iban=iban, **columns))

  async def connection(self) -> str:
    return str(await insert_bank_connection(self.session, self.company, self.user.id))

  async def bank_route(self, ledger_account: str = "1930", *, aggregator: str = "enable_banking") -> dict[str, Any]:
    """A live bank connection (Enable Banking unless given) whose account entry is bound to an enabled cash account, and the checked
    route resolve_bank_ingest_route answers for it (the TS's `bankRoute` option)."""
    from api.transactions.ingest_route import resolve_bank_ingest_route

    connection = uuid4()
    accounts = [{"uid": "uid", "currency": "SEK", "enabled": True, "ledger_account": ledger_account}]
    await self.session.execute(
      text(
        """INSERT INTO bank_connections (id, user_id, company_id, bank_name, status, session_id, accounts_data, aggregator, bic)
           VALUES (:id, :u, :c, 'Testbanken', 'active', 'session', CAST(:a AS jsonb), :agg, :bic)"""
      ),
      {
        "id": connection,
        "u": self.user.id,
        "c": self.company,
        "a": json.dumps(accounts),
        "agg": aggregator,
        "bic": "SWEDSESS" if aggregator == "open_payments" else None,
      },
    )
    await insert_cash_account(
      self.session, self.company, ledger_account=ledger_account, external_uid="uid", bank_connection_id=connection, source="enable_banking"
    )
    return dict(await resolve_bank_ingest_route(self.session, self.company, connection, "uid", "SEK"))

  async def ingest(self, rows: list[dict[str, Any]], options: dict[str, Any] | None = None) -> dict[str, Any]:
    from api.transactions.ingest import ingest_transactions

    return dict(await ingest_transactions(self.session, self.company, self.user.id, rows, options))

  async def row(self, tx_id: Any) -> dict[str, Any]:
    found = (await self.session.execute(text("SELECT * FROM transactions WHERE id = CAST(:id AS uuid)"), {"id": str(tx_id)})).mappings().one()
    return dict(found)

  async def inserted(self, result: dict[str, Any]) -> list[dict[str, Any]]:
    """The rows this ingest inserted, in insert order (the TS's `inserts['transactions']`)."""
    return [await self.row(tx_id) for tx_id in result["transaction_ids"]]


def install(world: IngestWorld, monkeypatch: pytest.MonkeyPatch) -> None:
  def answer(value: Any) -> Any:
    if isinstance(value, BaseException):
      raise value
    return value

  async def evaluate_mapping_rules(_session: Any, company_id: Any, tx: Any, entity_type: Any, settlement: Any = None, *_rest: Any, **_options: Any) -> Any:
    world.record("evaluate_mapping_rules", company_id, tx, entity_type, settlement)
    return answer(world.mapping)

  async def create_transaction_journal_entry(_session: Any, company_id: Any, user_id: Any, tx: Any, mapping_result: Any, *_rest: Any, **options: Any) -> Any:
    world.record("create_transaction_journal_entry", company_id, user_id, tx, mapping_result, options)
    return answer(world.journal_entry)

  async def get_best_invoice_match(_session: Any, company_id: Any, tx: Any, min_confidence: float = 0.8) -> Any:
    world.record("get_best_invoice_match", company_id, tx, min_confidence)
    return answer(world.invoice_match)

  async def load_invoice_match_pool(_session: Any, company_id: Any, *_rest: Any) -> Any:
    world.record("load_invoice_match_pool", company_id)
    return answer(world.invoice_pools.pop(0) if len(world.invoice_pools) > 1 else world.invoice_pools[0])

  def best_invoice_match(tx: Any, pool: Any, min_confidence: float) -> Any:
    world.record("best_invoice_match", tx, pool, min_confidence)
    return Bag(answer(world.invoice_match)) if world.invoice_match else None

  async def load_open_payment_orders(_session: Any, company_id: Any, *_rest: Any) -> list[Any]:
    world.record("load_open_payment_orders", company_id)
    return [Bag(o) for o in world.payment_orders]

  async def settle_order_with_debit(_session: Any, args: Any = None, **kwargs: Any) -> Any:
    world.record("settle_order_with_debit", args if args is not None else kwargs)
    return Bag(answer(world.settle))

  async def fetch_exchange_rate(currency: Any, day: Any = None, _session: Any = None) -> Any:
    world.record("fetch_exchange_rate", currency, day)
    return answer(world.rate)

  async def load_open_rot_rut_payout_requests(_session: Any, company_id: Any) -> Any:
    world.record("load_open_rot_rut_payout_requests", company_id)
    return list(world.rot_rut_pool)

  async def upsert_counterparty_template(_session: Any, company_id: Any, tx: Any, mapping_result: Any, source: Any) -> None:
    world.record("upsert_counterparty_template", company_id, tx, mapping_result, source)

  monkeypatch.setattr(mapping_engine, "evaluate_mapping_rules", evaluate_mapping_rules)
  monkeypatch.setattr(transaction_entries, "create_transaction_journal_entry", create_transaction_journal_entry)
  monkeypatch.setattr(invoices_service, "get_best_invoice_match", get_best_invoice_match)
  seam(monkeypatch, "api.invoices.invoice_matching", "load_invoice_match_pool", load_invoice_match_pool)
  seam(monkeypatch, "api.invoices.invoice_matching", "best_invoice_match", best_invoice_match)
  seam(monkeypatch, "api.transactions.payments.order_auto_settle", "load_open_payment_orders", load_open_payment_orders)
  seam(monkeypatch, "api.transactions.payments.order_auto_settle", "settle_order_with_debit", settle_order_with_debit)
  monkeypatch.setattr(riksbanken, "fetch_exchange_rate", fetch_exchange_rate)
  seam(monkeypatch, "api.invoices.rot_rut_payout_candidates", "load_open_rot_rut_payout_requests", load_open_rot_rut_payout_requests)
  monkeypatch.setattr(counterparty_templates, "upsert_counterparty_template", upsert_counterparty_template)


def spy_plain_insert(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
  """The TS's `inserts['transactions']`: every payload the plain insert path wrote."""
  from api.transactions import ingest

  calls: list[dict[str, Any]] = []
  real = ingest._insert_transaction

  async def spy(session: AsyncSession, payload: Any) -> dict[str, Any]:
    calls.append(payload)
    return await real(session, payload)

  monkeypatch.setattr(ingest, "_insert_transaction", spy)
  return calls


def _engine(session: AsyncSession) -> Any:
  return session.bind.sync_engine if hasattr(session.bind, "sync_engine") else session.get_bind().sync_engine  # type: ignore[union-attr]


@asynccontextmanager
async def refuse_insert(session: AsyncSession, message: str, errcode: str = "23514", when: str | None = None) -> AsyncIterator[None]:
  """The TS's queued insert `{ error }`: a BEFORE INSERT trigger on transactions raising `message` with `errcode`,
  for the rows matching `when` (a condition on NEW) or every row."""
  fn = f"refuse_{uuid4().hex[:12]}"
  quoted = message.replace("'", "''")
  await session.execute(
    text(f"CREATE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION '{quoted}' USING ERRCODE = '{errcode}'; END $$")
  )
  condition = f" WHEN ({when})" if when else ""
  await session.execute(text(f"CREATE TRIGGER {fn} BEFORE INSERT ON transactions FOR EACH ROW{condition} EXECUTE FUNCTION {fn}()"))
  try:
    yield
  finally:
    await session.execute(text(f"DROP TRIGGER IF EXISTS {fn} ON transactions"))
    await session.execute(text(f"DROP FUNCTION IF EXISTS {fn}()"))


@asynccontextmanager
async def failing_statement(session: AsyncSession, needle: str, message: str = "boom", errcode: str = "P0001") -> AsyncIterator[None]:
  """The TS's queued read `{ error: { message } }`: every statement containing `needle` is wrapped in a filter on an
  IMMUTABLE function that raises `message`, which the planner folds (and so raises) before reading a row. The caller
  sees a real driver error for that read alone."""
  fn = f"refuse_read_{uuid4().hex[:12]}"
  quoted = message.replace("'", "''")
  await session.execute(
    text(f"CREATE FUNCTION {fn}() RETURNS boolean IMMUTABLE LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION '{quoted}' USING ERRCODE = '{errcode}'; END $$")
  )
  engine = _engine(session)

  def rewrite(_conn: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _many: bool) -> tuple[str, Any]:
    if needle in statement:
      return f"SELECT * FROM ({statement}) AS refused WHERE {fn}()", parameters
    return statement, parameters

  event.listen(engine, "before_cursor_execute", rewrite, retval=True)
  try:
    yield
  finally:
    event.remove(engine, "before_cursor_execute", rewrite)
    await session.execute(text(f"DROP FUNCTION IF EXISTS {fn}()"))


@asynccontextmanager
async def statements(session: AsyncSession) -> AsyncIterator[list[str]]:
  """Every SQL statement the session sends while the block runs."""
  seen: list[str] = []
  engine = _engine(session)

  def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
    seen.append(statement)

  event.listen(engine, "before_cursor_execute", record)
  try:
    yield seen
  finally:
    event.remove(engine, "before_cursor_execute", record)
