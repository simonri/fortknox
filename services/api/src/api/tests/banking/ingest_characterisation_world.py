"""Harness for the ingest characterisation port (src/lib/transactions/__tests__/ingest-characterisation.test.ts).

The TS ran each batch over a recording database (fakeDb) and compared the IngestResult, the ordered trace of writes and
collaborator calls, the reads, the batch loaders and the ingest log with a snapshot. Here the batch runs against the
migrated database inside a savepoint that is rolled back, so a case can run it again with the package gate on:

- The snapshot (snapshots/ingest_characterisation.json) names rows (`st:op-reread-ocr`, `inv-ocr`). `Names` gives each
  name an id that sorts in the order the fixture lists the rows, and turns ids back into names in what is recorded.
- Writes to transactions and payment_match_log are recorded by a BEFORE trigger that RAISEs a NOTICE, so a refused write
  and one inside a rolled-back savepoint are recorded too, in the order they were sent, among the collaborators' calls.
- The collaborators the TS mocked are replaced where they are defined and in the matcher modules that import them.
- The foreign keys of the hints are dropped: what they point at is a collaborator's answer, or left out by the case.
- The TS's `reads` are PostgREST builder calls. What holds across both is which tables a batch reads.
"""

import asyncio
import importlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import counterparty_templates, mapping_engine, transaction_entries
from api.currency import riksbanken
from api.models.base import Model
from api.models.user import User
from api.tests.banking.categorize_fakes import posted_entry
from api.tests.banking.conftest import insert_cash_account, replica
from api.tests.port_manifest import pending_repin
from api.transactions import ingest as ingest_module
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

INGEST_TS = "src/lib/transactions/ingest.ts"
SNAPSHOTS: dict[str, dict[str, Any]] = json.loads((Path(__file__).parent / "snapshots" / "ingest_characterisation.json").read_text())

COMPANY, USER, CONNECTION = "company-ch", "user-ch", "conn-op"
# The ids of ARCIM (lib/payments/orders/__tests__/fixtures.ts) the snapshot carries.
CASH_ACCOUNT = "e0d50000-0000-4000-8000-000000000001"
ARCIM_ORDER, ARCIM_INVOICE = "40e40000-0000-4000-8000-000000000002", "80970000-0000-4000-8000-000000000003"

# Where a collaborator's callers import it from: the function is replaced on each of these that has it.
CONSUMERS = (
  "api.transactions.ingest",
  "api.invoices.service",
  "api.invoices.customer_invoice_ingest_matcher",
  "api.invoices.rot_rut_ingest_matchers",
  "api.invoices.collections_ingest_matcher",
  "api.transactions.payments.order_ingest_matcher",
)


class Bag(dict[str, Any]):
  """A collaborator's answer, read as a dict or by attribute."""

  __getattr__ = dict.__getitem__


def arg(source: Any, name: str) -> Any:
  """A TS-named field of an input object, whichever spelling the port gave it."""
  snake = re.sub(r"[A-Z]", lambda m: f"_{m[0].lower()}", name)
  for key in (name, snake):
    if isinstance(source, Mapping):
      if key in source:
        return source[key]
    elif hasattr(source, key):
      return getattr(source, key)
  return None


class Names:
  def __init__(self) -> None:
    self._ids: dict[str, str] = {}
    self._names: dict[str, str] = {}

  def id(self, name: str) -> str:
    if name not in self._ids:
      self.register(name, f"{len(self._ids) + 1:08x}-0000-4000-8000-000000000000")
    return self._ids[name]

  def register(self, name: str, value: Any) -> None:
    self._ids[name] = str(value)
    self._names[str(value)] = name

  def named(self, value: Any) -> Any:
    if isinstance(value, Mapping):
      return {k: self.named(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
      return [self.named(v) for v in value]
    if isinstance(value, str | UUID):
      return self._names.get(str(value), str(value))
    return value


@dataclass
class Setup:
  """The scenario the collaborators answer from, the stored rows and the batch."""

  invoices: list[dict[str, Any]]
  payment_orders: list[dict[str, Any]]
  settle: dict[str, dict[str, Any] | str]
  rot_rut: list[dict[str, Any]]
  split: dict[str, dict[str, Any] | str]
  mapping: dict[str, dict[str, Any]]
  supplier_invoices: list[dict[str, Any]]
  transactions: list[dict[str, Any]]
  rows: list[dict[str, Any]]
  invoice_pool_fails: bool = False
  # Rows the package gate cases add.
  switched_off: tuple[str, ...] = ()
  pending_payout_requests: tuple[str, ...] = ()
  company_profile: str | None = None


@dataclass
class Recording:
  result: dict[str, Any]
  trace: list[dict[str, Any]]
  reads: list[str]
  loads: dict[str, int]
  logs: list[dict[str, Any]]

  def calls(self, name: str) -> list[dict[str, Any]]:
    return [t for t in self.trace if t.get("call") == name]

  def updates(self, column: str) -> list[dict[str, Any]]:
    return [t for t in self.trace if t.get("write") == "update" and column in t["payload"]]


@dataclass
class _Log:
  lines: list[dict[str, Any]]
  bound: dict[str, Any] = field(default_factory=dict)

  def bind(self, **context: Any) -> "_Log":
    return _Log(self.lines, {**self.bound, **context})

  def _add(self, level: str, msg: str, context: dict[str, Any]) -> None:
    self.lines.append({"level": level, "msg": msg, **self.bound, **context})

  def info(self, msg: str, **context: Any) -> None:
    self._add("info", msg, context)

  def warning(self, msg: str, **context: Any) -> None:
    self._add("warn", msg, context)

  def error(self, msg: str, **context: Any) -> None:
    self._add("error", msg, context)


_TRACE_WRITES = """
CREATE FUNCTION pg_temp.trace_write() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE NOTICE 'trace:%', jsonb_build_object('write', lower(TG_OP), 'table', TG_TABLE_NAME, 'id', NEW.id, 'payload', (
    SELECT jsonb_object_agg(n.key, n.value) FROM jsonb_each(to_jsonb(NEW)) n
     WHERE TG_OP = 'INSERT' OR (n.key <> 'updated_at' AND n.value IS DISTINCT FROM to_jsonb(OLD) -> n.key)));
  RETURN NEW;
END $$
"""

# failingWrites: the two hints the database refuses.
_REFUSE_HINTS = """
CREATE FUNCTION pg_temp.refuse_hint() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.potential_rot_rut_payout_request_id = '{begaran}'::uuid OR NEW.potential_supplier_invoice_id = '{supplier_invoice}'::uuid THEN
    RAISE EXCEPTION 'hint refused';
  END IF;
  RETURN NEW;
END $$
"""


class CharacterisationWorld:
  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session = session
    self.company = company
    self.user = user
    self.monkeypatch = monkeypatch
    self.names = Names()
    self.setup: Setup
    self.trace: list[dict[str, Any]] = []
    self.loads: dict[str, int] = {}
    self.reads: list[str] = []
    self.paused = False
    self.started = ""
    self._install()

  # ── the collaborators ──

  def _seam(self, module: str, name: str, fake: Callable[..., Any]) -> None:
    try:
      home = importlib.import_module(module)
    except ModuleNotFoundError:
      # A collaborator whose own chunk has not landed; required once ingest.ts is at the pin.
      if INGEST_TS not in pending_repin("files"):
        raise
    else:
      self.monkeypatch.setattr(home, name, fake, raising=INGEST_TS not in pending_repin("files"))
    for consumer in CONSUMERS:
      if hasattr(importlib.import_module(consumer), name):
        self.monkeypatch.setattr(importlib.import_module(consumer), name, fake)

  def _call(self, name: str, **context: Any) -> None:
    self.trace.append(self.names.named({"call": name, **context}))

  def _count(self, loader: str) -> None:
    self.loads[loader] = self.loads.get(loader, 0) + 1

  def _install(self) -> None:
    async def load_invoice_match_pool(*_args: Any, **_kwargs: Any) -> Bag:
      self._call("loadInvoiceMatchPool")
      if self.setup.invoice_pool_fails:
        raise RuntimeError("invoice pool read failed")
      return Bag(invoices=[{**inv, "id": self.names.id(inv["id"])} for inv in self.setup.invoices])

    def best_invoice_match(tx: Mapping[str, Any], pool: Any, min_confidence: float) -> Bag | None:
      self._call("bestInvoiceMatch", tx=tx["id"], minConfidence=float(min_confidence))
      if tx["description"] == "KASTA":
        raise RuntimeError("scorer failed")
      invoices = arg(pool, "invoices")
      by_ref = next((inv for inv in invoices if tx["reference"] and inv["ocr"] == tx["reference"]), None)
      by_amount = next((inv for inv in invoices if inv["total"] == float(tx["amount"])), None)
      if by_ref:
        match = Bag(invoice=by_ref, confidence=0.99, matchReason="OCR")
      elif by_amount:
        match = Bag(invoice=by_amount, confidence=0.8, matchReason="amount")
      else:
        return None
      return match if match["confidence"] >= min_confidence else None

    async def load_open_rot_rut_payout_requests(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
      self._count("loadOpenRotRutPayoutRequests")
      return [{**r, "id": self.names.id(r["id"])} for r in self.setup.rot_rut]

    async def load_open_payment_orders(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
      self._count("loadOpenPaymentOrders")
      ids = ("id", "company_id", "user_id", "supplier_invoice_id", "cash_account_id")
      return [{**o, **{k: self.names.id(o[k]) for k in ids}} for o in self.setup.payment_orders]

    async def settle_order_with_debit(_session: Any, args: Any = None, **kwargs: Any) -> Bag:
      call = args if args is not None else kwargs
      order, tx = str(arg(arg(call, "order"), "id")), str(arg(arg(call, "transaction"), "id"))
      self._call("settleOrderWithDebit", order=order, tx=tx, confidence=float(arg(call, "confidence")), basis=arg(call, "basis"))
      answer = self.setup.settle[self.names.named(order)]
      if isinstance(answer, str):
        raise RuntimeError("settle threw")
      if answer["ok"]:
        return Bag(ok=True, journalEntryId=self.names.id(f"je:{self.names.named(tx)}"), orderLinked=True, linkedBy="trigger")
      return Bag(code=None, **answer) if "code" not in answer else Bag(answer)

    async def apply_transaction_split(_session: Any, input_: Any = None, **kwargs: Any) -> Bag:
      call = input_ if input_ is not None else kwargs
      tx, pools = arg(call, "tx"), arg(call, "pools")
      ids = lambda rows: [arg(row, "id") for row in rows]  # noqa: E731
      self._call(
        "applyTransactionSplit",
        tx=arg(tx, "id"),
        parts=len(arg(call, "parts")),
        pools=None
        if pools is None
        else {
          "customerInvoices": ids(arg(pools, "customerInvoices")),
          "supplierInvoices": ids(arg(pools, "supplierInvoices")),
          "excludeInvoiceIds": sorted(self.names.named(arg(pools, "excludeInvoiceIds") or [])),
        },
      )
      answer = self.setup.split.get(arg(tx, "external_id") or "", {"complete": False, "suggestions": None})
      if isinstance(answer, str):
        raise RuntimeError("parts write refused")
      suggestions = answer["suggestions"]
      if suggestions is not None:
        suggestions = [Bag({k: self.names.id(v) if v else None for k, v in s.items()}) for s in suggestions]
      return Bag(complete=answer["complete"], suggestions=suggestions)

    async def evaluate_mapping_rules(
      _session: Any, _company_id: Any, tx: Mapping[str, Any], entity_type: str, settlement_account: Any = None
    ) -> dict[str, Any]:
      self._call("evaluateMappingRules", tx=tx["id"], entityType=str(entity_type), settlementAccount=settlement_account)
      rule = self.setup.mapping.get(tx["description"], {"confidence": 0.5})
      return {
        "rule": None,
        "debit_account": "6990",
        "credit_account": "1930",
        "risk_level": "low",
        "confidence": rule["confidence"],
        "requires_review": rule.get("requires_review", False),
        "default_private": False,
        "vat_lines": [],
        "description": tx["description"],
      }

    async def create_transaction_journal_entry(_session: Any, _company_id: Any, _user_id: Any, tx: Mapping[str, Any], *_rest: Any, **_kwargs: Any) -> Bag:
      self._call("createTransactionJournalEntry", tx=tx["id"])
      self.paused = True
      try:
        # The TS answered an id only; the bank-anchor guard reads the verifikat the row is linked to.
        cost = abs(tx["amount"])
        entry = await posted_entry(self.session, self.company, self.user, [("6990", cost, 0), ("1930", 0, cost)])
      finally:
        self.paused = False
      self.names.register(f"je:{self.names.named(tx['id'])}", entry)
      return Bag(id=str(entry))

    async def upsert_counterparty_template(
      _session: Any, _company_id: Any, tx: Mapping[str, Any], _mapping: Any, source: str, *_rest: Any, **_kwargs: Any
    ) -> None:
      self._call("upsertCounterpartyTemplate", tx=tx["id"], source=source)

    def schedule_collection_sweep(company_id: Any, ids: Any, *_rest: Any, **_kwargs: Any) -> None:
      self._call("scheduleCollectionSweep", companyId=company_id, ids=list(ids))

    async def no_rate(*_args: Any, **_kwargs: Any) -> None:
      return None

    self._seam("api.invoices.invoice_matching", "load_invoice_match_pool", load_invoice_match_pool)
    self._seam("api.invoices.invoice_matching", "best_invoice_match", best_invoice_match)
    self._seam("api.invoices.rot_rut_payout_candidates", "load_open_rot_rut_payout_requests", load_open_rot_rut_payout_requests)
    self._seam("api.transactions.payments.order_auto_settle", "load_open_payment_orders", load_open_payment_orders)
    self._seam("api.transactions.payments.order_auto_settle", "settle_order_with_debit", settle_order_with_debit)
    self._seam("api.transactions.parts_apply", "apply_transaction_split", apply_transaction_split)
    self._seam("api.invoices.collections_sweep_hook", "schedule_collection_sweep", schedule_collection_sweep)
    self.monkeypatch.setattr(mapping_engine, "evaluate_mapping_rules", evaluate_mapping_rules)
    self.monkeypatch.setattr(transaction_entries, "create_transaction_journal_entry", create_transaction_journal_entry)
    self.monkeypatch.setattr(counterparty_templates, "upsert_counterparty_template", upsert_counterparty_template)
    self.monkeypatch.setattr(riksbanken, "fetch_exchange_rate", no_rate)

  # ── the database ──

  async def _insert(self, table: str, **values: Any) -> None:
    columns, params = ", ".join(values), ", ".join(f":{k}" for k in values)
    await self.session.execute(text(f"INSERT INTO {table} ({columns}) VALUES ({params})"), values)

  async def _seed(self) -> None:
    s, n = self.setup, self.names
    n.register(COMPANY, self.company)
    n.register(USER, self.user.id)
    owner = {"company_id": self.company, "user_id": self.user.id}
    for hint in ("invoice_id", "supplier_invoice_id", "rot_rut_payout_request_id"):
      await self.session.execute(text(f"ALTER TABLE transactions DROP CONSTRAINT transactions_potential_{hint}_fkey"))
    await self.session.execute(
      text("""
        DO $$ DECLARE c record; BEGIN
          FOR c IN SELECT conname FROM pg_constraint WHERE conrelid = 'payment_match_log'::regclass AND contype = 'f' LOOP
            EXECUTE format('ALTER TABLE payment_match_log DROP CONSTRAINT %I', c.conname);
          END LOOP;
        END $$
      """)
    )
    if s.company_profile:
      await self.session.execute(text("UPDATE companies SET profile_id = :p, profile_version = 1 WHERE id = :c"), {"p": s.company_profile, "c": self.company})
    for package in s.switched_off:
      await self._insert("company_capability_config", company_id=self.company, capability_key=f"package:{package}", enabled=False)
    await self._insert("bank_connections", id=n.id(CONNECTION), **owner, bank_name="Testbanken", status="active", provider="open_payments")
    await insert_cash_account(self.session, self.company, id=n.id(CASH_ACCOUNT), bank_connection_id=n.id(CONNECTION), is_primary=True)
    entries = {t["journal_entry_id"]: t["amount"] for t in s.transactions if t.get("journal_entry_id")}
    for name, amount in entries.items():
      n.register(name, await posted_entry(self.session, self.company, self.user, [("6990", -amount, 0), ("1930", 0, -amount)]))
    async with replica(self.session):
      for request in s.pending_payout_requests:
        await self._insert(
          "rot_rut_payout_requests", id=n.id(request), **owner, name=request, deduction_type="rot", status="submitted", requested_total=100, file_name="b.xml"
        )
      for i, invoice in enumerate(s.supplier_invoices):
        supplier = n.id(f"sup:{invoice['id']}")
        await self._insert("suppliers", id=supplier, **owner, name=invoice["supplier"], supplier_type="swedish_business", org_number="5599887766")
        columns = {k: v for k, v in invoice.items() if k != "supplier"}
        await self._insert(
          "supplier_invoices",
          **{**columns, **owner, "id": n.id(invoice["id"]), "supplier_id": supplier, "arrival_number": i + 1, "supplier_invoice_number": "LF-001"},
        )
      for tx in s.transactions:
        ids = {k: n.id(tx[k]) for k in ("id", "journal_entry_id", "potential_invoice_id", "potential_supplier_invoice_id") if tx.get(k)}
        await self._insert("transactions", **{**tx, **owner, **ids, "bank_connection_id": n.id(CONNECTION), "cash_account_id": n.id(CASH_ACCOUNT)})
    await self.session.execute(text(_TRACE_WRITES))
    await self.session.execute(text(_REFUSE_HINTS.format(begaran=n.id("rr-4"), supplier_invoice=n.id("si-po2"))))
    for table in ("transactions", "payment_match_log"):
      await self.session.execute(text(f"CREATE TRIGGER aaa_trace_write BEFORE INSERT OR UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION pg_temp.trace_write()"))
    await self.session.execute(text("CREATE TRIGGER aab_refuse_hint BEFORE UPDATE ON transactions FOR EACH ROW EXECUTE FUNCTION pg_temp.refuse_hint()"))

  def _on_notice(self, _connection: Any, message: Any) -> None:
    if not (message.message or "").startswith("trace:"):
      return
    write = json.loads(message.message.removeprefix("trace:"))
    if write["write"] == "insert" and write["table"] == "transactions":
      self.names.register(f"tx:{write['payload']['external_id']}", write["id"])
    if write["table"] == "payment_match_log":
      del write["id"], write["payload"]["id"]
    if (write["payload"].get("enriched_at") or "") >= self.started:
      # Stamped now: the snapshot's frozen clock.
      write["payload"]["enriched_at"] = "2026-10-16T09:00:00.000Z"
    self.trace.append(self.names.named(write))

  def _on_statement(self, _conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
    if self.paused or not re.match(r"\s*(SELECT|WITH)\b", statement):
      return
    self.reads += [t for t in re.findall(r"\b(?:FROM|JOIN)\s+(?:public\.)?(\w+)", statement) if t in Model.metadata.tables]

  async def record(self, setup: Setup, options: dict[str, Any]) -> Recording:
    self.setup = setup
    self.trace, self.loads, self.reads = [], {}, []
    self.started = datetime.now(UTC).date().isoformat()
    log = _Log([])
    self.monkeypatch.setattr(ingest_module, "log", log)
    connection = await self.session.connection()
    driver = (await connection.get_raw_connection()).driver_connection
    assert driver is not None
    engine = connection.sync_connection.engine  # type: ignore[union-attr]
    savepoint = await self.session.begin_nested()
    try:
      await self._seed()
      rows = [{**raw, "bank_connection_id": self.names.id(CONNECTION)} for raw in setup.rows]
      driver.add_log_listener(self._on_notice)
      event.listen(engine, "before_cursor_execute", self._on_statement)
      try:
        result = await ingest_module.ingest_transactions(self.session, self.company, self.user.id, rows, options)
        await asyncio.sleep(0)
      finally:
        event.remove(engine, "before_cursor_execute", self._on_statement)
        driver.remove_log_listener(self._on_notice)
    finally:
      await savepoint.rollback()
    named = self.names.named
    return Recording(result=named(dict(result)), trace=self.trace, reads=self.reads, loads=self.loads, logs=named(log.lines))


# ── comparing with the snapshot ──


def _held(payload: Mapping[str, Any] | None) -> dict[str, Any]:
  """A written payload's columns that say something: the database gives an unset column its default, the TS wrote null."""
  return {k: v for k, v in (payload or {}).items() if v is not None and v is not False}


def expected_recording(snapshot: str) -> dict[str, Any]:
  recorded = SNAPSHOTS[f"{snapshot} 1"]
  trace = []
  for entry in recorded["trace"]:
    if "write" not in entry:
      trace.append(entry)
      continue
    row = re.search(r'eq id "([^"]+)"', entry["where"])
    trace.append({"write": entry["write"], "table": entry["table"], "row": row[1] if row else None, "payload": _held(entry["payload"])})
  return {
    "result": recorded["result"],
    "trace": trace,
    "loads": recorded["loads"],
    "logs": [{k: v for k, v in line.items() if k != "module"} for line in recorded["logs"]],
    "reads": {read.split(":")[0] for read in recorded["reads"]},
  }


def comparable(recording: Recording, snapshot: str) -> dict[str, Any]:
  """The recording in expected_recording's shape. An inserted row is compared on the columns the TS wrote."""
  columns = {
    table: {k for e in SNAPSHOTS[f"{snapshot} 1"]["trace"] if e.get("write") == "insert" and e["table"] == table for k in e["payload"]}
    for table in ("transactions", "payment_match_log")
  }
  trace = []
  for entry in recording.trace:
    if "write" not in entry:
      trace.append(entry)
      continue
    insert = entry["write"] == "insert"
    payload = _held({k: v for k, v in entry["payload"].items() if not insert or k in columns[entry["table"]]})
    trace.append({"write": entry["write"], "table": entry["table"], "row": None if insert else entry["id"], "payload": payload})
  return {"result": recording.result, "trace": trace, "loads": recording.loads, "logs": recording.logs, "reads": set(recording.reads)}
