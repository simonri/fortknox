"""The Stripe balance feed's test bench: a connected account over a fixed history, a clock, and what a run wrote.

Accounted's test mocked Supabase, the ingest and the cash account. Here the connection is a real row and small runs go through the real
ingest into `transactions`; `fast_ingest` swaps in the (company_id, external_id) index alone, for histories of thousands."""

from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from api.auth.dates import js_date_parse
from api.bookkeeping.rows import pg_row
from api.models.user import User
from api.stripe_payments import transaction_sync
from api.stripe_payments.repository import StripeRepository
from api.stripe_payments.transaction_sync import StripeTransactionSyncSummary, sync_stripe_balance_transactions
from api.tests.webshops.conftest import row
from api.tests.webshops.stripe_fakes import ACCOUNT, connect_account, install_stripe, stripe_object
from api.transactions import ingest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

CONNECTED_AT = "2026-07-01T00:00:00.000Z"
DAY = 86_400
CREATED = 1_783_425_600
"""2026-07-07T12:00:00Z"""


def ms(iso: str) -> int:
  parsed = js_date_parse(iso)
  assert parsed is not None
  return int(parsed)


def sec(iso: str) -> int:
  return ms(iso) // 1000


def iso(seconds: float) -> str:
  return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def charge(**overrides: Any) -> Any:
  source = {"id": "ch_1", "object": "charge", "payment_intent": "pi_1", "billing_details": {"name": "Anna Andersson"}}
  values = {"id": "txn_charge_1", "type": "charge", "amount": 50_000, "fee": 1_450, "currency": "sek", "created": CREATED, "source": source}
  return stripe_object({**values, "description": "Payment for invoice", **overrides})


def payout(**overrides: Any) -> Any:
  values = {"id": "txn_payout_1", "type": "payout", "amount": -48_550, "fee": 0, "currency": "sek", "created": CREATED + 3600}
  return stripe_object({**values, "description": "STRIPE PAYOUT", "source": {"id": "po_1", "object": "payout"}, **overrides})


def refund(txn_id: str, created: int) -> Any:
  return stripe_object({"id": txn_id, "type": "refund", "amount": -20_000, "fee": 0, "currency": "sek", "created": created})


def managed_sale(**overrides: Any) -> Any:
  """A Managed Payments sale as Stripe's docs describe it: 110 kr paid, of which 22 kr is the end customer's VAT that Stripe withholds
  inside `fee`, beside Stripe's own 3.85 kr processing fee and 3.85 kr Managed Payments fee."""
  values: dict[str, Any] = {
    "id": "txn_mp_1",
    "amount": 11_000,
    "fee": 2_970,
    "fee_details": [
      {"amount": 385, "currency": "sek", "type": "stripe_fee"},
      {"amount": 385, "currency": "sek", "type": "stripe_fee"},
      {"amount": 2_200, "currency": "sek", "type": "withheld_tax"},
    ],
    "source": {
      "id": "ch_mp_1",
      "object": "charge",
      "payment_intent": "pi_mp_1",
      "billing_details": {"name": "Lab AB", "address": {"country": "DE"}},
    },
  }
  return charge(**{**values, **overrides})


def charges(count: int, from_sec: int, to_sec: int, prefix: str) -> list[Any]:
  """`count` SEK charges without a fee, spread evenly over [from_sec, to_sec)."""
  step = (to_sec - from_sec) / count
  return [charge(id=f"{prefix}_{i}", created=from_sec + int(i * step), fee=0) for i in range(count)]


def permission_error(message: str = "") -> Exception:
  """The Python SDK's stripe.PermissionError, by the name is_revoked_connection_error reads."""
  return type("PermissionError", (Exception,), {"__module__": "stripe"})(message)


class Clock:
  def __init__(self, at: str) -> None:
    self.ms = ms(at)

  def __call__(self) -> int:
    return self.ms

  def set(self, at: str) -> None:
    self.ms = ms(at)


class AccountFake:
  """Stripe's balance-transaction list over a fixed history (the transactions created in the window, newest first, one page after
  `starting_after`), its payouts, Checkout Sessions and PaymentIntents."""

  def __init__(self) -> None:
    self.histories: dict[str, list[Any]] = {}
    self.on_page: Callable[[], None] = lambda: None
    self.list_error: Exception | None = None
    self.payouts: Any = []
    self.sessions: Any = []
    self.intent: Callable[[str], bool] = lambda _id: False
    self.lists: list[tuple[dict[str, Any], dict[str, Any]]] = []
    self.payout_calls: list[tuple[dict[str, Any], dict[str, Any]]] = []
    self.session_calls: list[tuple[dict[str, Any], dict[str, Any]]] = []
    self.intent_calls: list[tuple[str, dict[str, Any]]] = []
    self._windows: dict[tuple[Any, ...], list[Any]] = {}
    self.balance_transactions = SimpleNamespace(list=self._list)
    self.payouts_service = SimpleNamespace(list=self._payouts)
    self.checkout = SimpleNamespace(sessions=SimpleNamespace(list=self._sessions))
    self.payment_intents = SimpleNamespace(retrieve=self._intent)

  def holds(self, *history: Any, account: str = ACCOUNT) -> None:
    self.histories[account] = sorted(history, key=lambda t: (t.created, t.id), reverse=True)
    self._windows.clear()

  def _list(self, params: dict[str, Any], options: dict[str, Any]) -> Any:
    self.on_page()
    self.lists.append((params, options))
    if self.list_error is not None:
      raise self.list_error
    gte, lt = params["created"]["gte"], params["created"]["lt"]
    key = (options["stripe_account"], gte, lt)
    if key not in self._windows:
      self._windows[key] = [t for t in self.histories.get(options["stripe_account"], []) if gte <= t.created < lt]
    window = self._windows[key]
    after = params.get("starting_after")
    start = 0 if after is None else next(i for i, t in enumerate(window) if t.id == after) + 1
    data = window[start : start + params["limit"]]
    return SimpleNamespace(data=data, has_more=start + len(data) < len(window))

  def _payouts(self, params: dict[str, Any], options: dict[str, Any]) -> Any:
    self.payout_calls.append((params, options))
    if isinstance(self.payouts, Exception):
      raise self.payouts
    data = self.payouts(params) if callable(self.payouts) else self.payouts
    return SimpleNamespace(data=[SimpleNamespace(id=f"po_{i}", currency="sek", created=created) for i, created in enumerate(data)])

  def _sessions(self, params: dict[str, Any], options: dict[str, Any]) -> Any:
    self.session_calls.append((params, options))
    if isinstance(self.sessions, Exception):
      raise self.sessions
    return SimpleNamespace(data=[SimpleNamespace(id=f"cs_{i}", managed_payments=SimpleNamespace(enabled=used)) for i, used in enumerate(self.sessions)])

  def _intent(self, intent_id: str, _params: dict[str, Any], options: dict[str, Any]) -> Any:
    self.intent_calls.append((intent_id, options))
    return SimpleNamespace(id=intent_id, managed_payments=SimpleNamespace(enabled=True) if self.intent(intent_id) else None)

  @property
  def windows(self) -> list[tuple[int, int]]:
    """The windows listed, in order, as (gte, lt)."""
    return [(p["created"]["gte"], p["created"]["lt"]) for p, _ in self.lists if "starting_after" not in p]


class FeedLog:
  def __init__(self) -> None:
    self.records: list[tuple[str, str, dict[str, Any]]] = []

  def __getattr__(self, level: str) -> Callable[..., None]:
    def record(message: str, **fields: Any) -> None:
      self.records.append((level, message, fields))

    return record

  def of(self, level: str, message: str | None = None) -> list[dict[str, Any]]:
    return [fields for recorded, text_, fields in self.records if recorded == level and message in (None, text_)]


class Feed:
  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch, at: str) -> None:
    self.session, self.company, self.user, self.monkeypatch = session, company, user, monkeypatch
    self.clock, self.stripe, self.log = Clock(at), AccountFake(), FeedLog()
    client = install_stripe(monkeypatch)
    for name in ("balance_transactions", "checkout", "payment_intents"):
      setattr(client, name, getattr(self.stripe, name))
    client.payouts = self.stripe.payouts_service  # type: ignore[attr-defined]
    monkeypatch.setattr(transaction_sync, "_now_ms", lambda: float(self.clock()))

    self.ingested: list[list[dict[str, Any]]] = []
    """The rows of every ingest call."""
    self.ingest_options: list[dict[str, Any]] = []
    self.stored: dict[str, None] = {}
    """What `fast_ingest` holds, in the order it came."""
    self.ingest_answer: dict[str, Any] | None = None
    self.ingest_takes_ms = 0
    self._fast = False
    real_ingest = ingest.ingest_transactions

    async def recorded(session_: AsyncSession, company_id: Any, user_id: Any, rows: list[dict[str, Any]], options: dict[str, Any]) -> Any:
      self.ingested.append(rows)
      self.ingest_options.append(options)
      self.clock.ms += self.ingest_takes_ms
      if self.ingest_answer is not None:
        return self.ingest_answer
      if not self._fast:
        return await real_ingest(session_, company_id, user_id, rows, options)
      new = [r["external_id"] for r in rows if r["external_id"] not in self.stored]
      self.stored.update(dict.fromkeys(new))
      return {"imported": len(new), "duplicates": len(rows) - len(new), "errors": 0}

    monkeypatch.setattr(ingest, "ingest_transactions", recorded)

    self.writes: list[dict[str, Any]] = []
    """The columns of every update of a connection, with its id."""
    real_update = StripeRepository.update_connection

    async def update(repository: StripeRepository, connection_id: str, **columns: Any) -> Any:
      self.writes.append({"id": connection_id, **columns})
      return await real_update(repository, connection_id, **columns)

    monkeypatch.setattr(StripeRepository, "update_connection", update)

  def fast_ingest(self, *already_stored: Any) -> None:
    self._fast = True
    self.stored.update(dict.fromkeys(f"stripe_{ACCOUNT}_{txn.id}" for txn in already_stored))

  def page_takes(self, milliseconds: int) -> None:
    def tick() -> None:
      self.clock.ms += milliseconds

    self.stripe.on_page = tick

  async def connection(self, cursor: str | None = None, *, connected_at: str = CONNECTED_AT, **columns: Any) -> dict[str, Any]:
    """The company's connected account, its cursor at `cursor`, as the sync gets it."""
    stamp = datetime.fromisoformat(connected_at)
    values = {"connected_at": stamp, "created_at": stamp, "updated_at": stamp, "transaction_sync_enabled": True, **columns}
    values["last_balance_txn_synced_at"] = None if cursor is None else datetime.fromisoformat(cursor)
    return await self.reload(await connect_account(self.session, self.company, self.user.id, **values))

  async def reload(self, connection_id: Any) -> dict[str, Any]:
    return pg_row(await row(self.session, "stripe_connections", UUID(str(connection_id))))

  async def sync(self, connection: dict[str, Any], budget_ms: int | None = None, *, fair_share: bool = False) -> StripeTransactionSyncSummary:
    deadline = None if budget_ms is None else self.clock() + budget_ms
    return await sync_stripe_balance_transactions(self.session, connection, self.log, deadline, fair_share=fair_share)  # type: ignore[arg-type]

  async def transactions(self) -> list[dict[str, Any]]:
    """The inbox rows of the company, oldest first."""
    rows = await self.session.execute(
      text(
        """SELECT t.*, a.ledger_account FROM transactions t LEFT JOIN cash_accounts a ON a.id = t.cash_account_id
        WHERE t.company_id = :c ORDER BY t.date, t.external_id"""
      ),
      {"c": self.company},
    )
    return [dict(r) for r in rows.mappings()]

  async def in_chart(self) -> bool:
    query = text("SELECT 1 FROM chart_of_accounts WHERE company_id = :c AND account_number = '1686'")
    return (await self.session.execute(query, {"c": self.company})).first() is not None

  @property
  def cursor_writes(self) -> list[str]:
    """Every cursor value written, in order."""
    return [iso(w["last_balance_txn_synced_at"].timestamp()) for w in self.writes if "last_balance_txn_synced_at" in w]

  @property
  def ingested_ids(self) -> list[list[str]]:
    """The external ids of each ingest call without their stripe_acct_1_ start, fee rows left out."""
    prefix = f"stripe_{ACCOUNT}_"
    return [[i.removeprefix(prefix) for r in rows if not (i := r["external_id"]).endswith("_fee")] for rows in self.ingested]

  @property
  def rows(self) -> list[dict[str, Any]]:
    return [r for rows in self.ingested for r in rows]

  def missing(self, txns: Iterable[Any]) -> list[str]:
    return [txn.id for txn in txns if f"stripe_{ACCOUNT}_{txn.id}" not in self.stored]


def amounts(rows: Sequence[dict[str, Any]]) -> list[tuple[str, Decimal]]:
  return [(r["external_id"].removeprefix(f"stripe_{ACCOUNT}_"), r["amount"]) for r in rows]
