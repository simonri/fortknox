"""Harness for the categorize-core ports (src/lib/transactions/__tests__/categorize-core.*.test.ts).

The TS mocked createTransactionJournalEntry, reverseOrphanedJournalEntry, detectBookingDuplicate,
upsertCounterpartyTemplate, appendProcessingHistory and checkPeriodLock (and, in some files,
buildMappingResultFromCategory and propagateUnderlagForBookedTransaction), and queued every other Supabase answer.
Here those seams are faked on api.transactions.categorize_core (`Core`); the transaction, settings, cash accounts,
chart rows, periods and inbox items are database rows the case inserts. The mocked engine answered `{ id: 'je-1' }`:
here it answers a real posted verifikat on the mapping's own legs, since the CAS UPDATE links it.
"""

from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.service import TransactionMissingSekValueError
from api.events.bus import event_bus
from api.models.user import User
from api.public_v1 import service as public_v1
from api.tests.banking.categorize_fakes import install_invoicing_fakes, posted_entry, set_settings
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.port_manifest import behind_pin
from api.transactions import booking_duplicate
from api.transactions import categorize_core as core_module
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["Core", "behind_categorize_core", "core", "missing_sek_value_error", "race", "set_settings", "tx"]


def behind_categorize_core(reason: str) -> pytest.MarkDecorator:
  """A case of the pin whose subject lands with the rest of categorize-core.ts (banking.delta.17)."""
  return behind_pin("files", "src/lib/transactions/categorize-core.ts", reason)


def missing_sek_value_error() -> TransactionMissingSekValueError:
  """new TransactionMissingSekValueError(...): the class is bookkeeping's stub, whose constructor raises PortStub until
  bookkeeping.delta.20 lands, so the instance is made past it."""
  return TransactionMissingSekValueError.__new__(TransactionMissingSekValueError)


@dataclass
class Core:
  session: AsyncSession
  company: UUID
  user: User
  # createTransactionJournalEntry: "posted" (a real posted verifikat), None (the engine's null), or an exception.
  entry: Any = "posted"
  created: list[dict[str, Any]] = field(default_factory=list)
  # buildMappingResultFromCategory: None runs the real builder; a dict (or a callable answering one) fakes it.
  mapping: Any = None
  mapping_calls: list[tuple[Any, ...]] = field(default_factory=list)
  reversed: list[tuple[Any, ...]] = field(default_factory=list)
  upserts: list[Any] = field(default_factory=list)
  # The keywords of each upsert (booked_on_template_id, vat_registered at the f55bc8614 pin).
  upsert_options: list[dict[str, Any]] = field(default_factory=list)
  # detectBookingDuplicate: a candidate dict, None, or a callable (target, exclude) -> candidate.
  duplicate: Any = None
  detect_calls: list[tuple[Any, Any]] = field(default_factory=list)
  history: list[Any] = field(default_factory=list)
  period_lock: dict[str, Any] = field(default_factory=lambda: {"locked": False, "reason": "no_fiscal_period"})
  period_lock_calls: list[tuple[Any, ...]] = field(default_factory=list)
  emitted: list[Any] = field(default_factory=list)
  propagated: list[tuple[Any, ...]] | None = None
  journal_entry_ids: list[str] = field(default_factory=list)
  # snapshotSuggestions' answer, and recordDecisions' calls (snapshot, decisions, user_id).
  suggestion_snapshot: dict[str, Any] = field(default_factory=dict)
  recorded: list[tuple[Any, ...]] = field(default_factory=list)
  rules: list[tuple[Any, ...]] = field(default_factory=list)


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> Core:
  c = Core(session=session, company=company, user=user, suggestion_snapshot={"companyId": str(company), "byTransaction": {}})
  install_invoicing_fakes(monkeypatch)
  real_mapping = core_module.build_mapping_result_from_category

  def mapping(*args: Any) -> Any:
    c.mapping_calls.append(args)
    if c.mapping is None:
      return real_mapping(*args)
    return dict(c.mapping(*args) if callable(c.mapping) else c.mapping)

  async def create(_session: Any, company_id: Any, user_id: Any, transaction: Any, mapping_result: Any, notes: Any = None, options: Any = None) -> Any:
    c.created.append({"company_id": company_id, "user_id": user_id, "transaction": transaction, "mapping": mapping_result, "notes": notes, "options": options})
    if isinstance(c.entry, BaseException):
      raise c.entry
    if c.entry == "posted":
      # The verifikat books the mapping's own legs, so the bank-anchor trigger accepts the link.
      signed = float(transaction["amount"])
      amount = abs(signed) or 1
      legs = [mapping_result["debit_account"], mapping_result["credit_account"]]
      bank = next((a for a in (legs[1], legs[0]) if a.startswith("19")), "1930")
      other = next((a for a in legs if a != bank), "3001")
      lines = [(bank, amount, 0), (other, 0, amount)] if signed > 0 else [(other, amount, 0), (bank, 0, amount)]
      je = str(await posted_entry(session, company, user, lines))
      c.journal_entry_ids.append(je)
      return {"id": je, "entry_date": transaction["date"], "lines": []}
    return c.entry

  async def reverse(*args: Any) -> None:
    c.reversed.append(args[1:])

  async def upsert(*args: Any, **options: Any) -> None:
    c.upserts.append(args[1:])
    c.upsert_options.append(options)

  async def detect(_session: Any, _company: Any, target: Any, exclude: Any = None) -> Any:
    c.detect_calls.append((target, exclude))
    return c.duplicate(target, exclude) if callable(c.duplicate) else c.duplicate

  async def history(_session: Any, evt: Any) -> UUID:
    c.history.append(evt)
    return uuid4()

  async def period_lock(*args: Any) -> dict[str, Any]:
    c.period_lock_calls.append(args[1:])
    return c.period_lock

  async def emit(evt: Any, **_kw: Any) -> None:
    c.emitted.append(evt)

  async def snapshot(*_args: Any) -> dict[str, Any]:
    return c.suggestion_snapshot

  async def record(_session: Any, *args: Any) -> None:
    c.recorded.append(args)

  async def save_rule(_session: Any, *args: Any) -> None:
    c.rules.append(args)

  async def all_resolvable(*_args: Any) -> list[str]:
    return []

  monkeypatch.setattr(core_module, "build_mapping_result_from_category", mapping)
  monkeypatch.setattr(core_module, "create_transaction_journal_entry", create)
  monkeypatch.setattr(core_module, "reverse_orphaned_journal_entry", reverse)
  monkeypatch.setattr(core_module, "upsert_counterparty_template", upsert)
  monkeypatch.setattr(booking_duplicate, "detect_booking_duplicate", detect)
  monkeypatch.setattr(booking_duplicate, "append_processing_history_with_session", history)
  monkeypatch.setattr(public_v1, "check_period_lock", period_lock)
  fake_if_stubbed(monkeypatch, public_v1, "check_period_lock", period_lock)
  monkeypatch.setattr(event_bus, "emit", emit)
  # The seams banking.delta.17 is assumed to add: the suggestion log, the merchant rule and the chart check.
  monkeypatch.setattr(core_module, "snapshot_suggestions", snapshot, raising=False)
  monkeypatch.setattr(core_module, "record_decisions", record, raising=False)
  monkeypatch.setattr(core_module, "save_user_mapping_rule", save_rule, raising=False)
  monkeypatch.setattr(core_module, "find_unresolvable_accounts", all_resolvable, raising=False)
  return c


def mute_propagation(monkeypatch: pytest.MonkeyPatch, c: Core) -> None:
  """propagateUnderlagForBookedTransaction mocked to resolve (the files that vi.mock it)."""
  c.propagated = []

  async def propagate(*args: Any) -> None:
    assert c.propagated is not None
    c.propagated.append(args[1:])

  monkeypatch.setattr(core_module, "propagate_underlag_for_booked_transaction", propagate)


async def race(c: Core, monkeypatch: pytest.MonkeyPatch, tx_id: str) -> UUID:
  """A concurrent categorization: after our read, another request links the row to its own posted verifikat."""
  winner = await posted_entry(c.session, c.company, c.user, [("2013", 479, 0), ("1930", 0, 479)])
  faked_create = core_module.create_transaction_journal_entry

  async def create_then_lose(*args: Any, **kwargs: Any) -> Any:
    entry = await faked_create(*args, **kwargs)
    async with replica(c.session):
      await c.session.execute(text("UPDATE transactions SET journal_entry_id = :je WHERE id = :id"), {"je": winner, "id": UUID(tx_id)})
    return entry

  monkeypatch.setattr(core_module, "create_transaction_journal_entry", create_then_lose)
  return winner


async def tx(session: AsyncSession, company: UUID, user: User, *, amount: Any = -1616, tx_date: date = date(2026, 6, 1), **columns: Any) -> str:
  """A transactions row (FK enforcement off: a pointer at a verifikat the case does not build)."""
  async with replica(session):
    return str(await insert_transaction(session, company, user.id, amount=amount, tx_date=tx_date, **columns))
