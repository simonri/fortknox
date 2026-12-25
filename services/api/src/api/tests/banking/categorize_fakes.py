"""Harness for the categorize route ports (categorize/__tests__/route.test.ts and suggestion-band-currency.test.ts).

The TS mocked buildMappingResultFromCategory, createTransactionJournalEntry, saveUserMappingRule,
upsertCounterpartyTemplate, reverseOrphanedJournalEntry, checkPeriodLock, findUnresolvableAccounts,
detectBookingDuplicate and appendProcessingHistory; those seams are faked here (`Fakes`). Everything else runs
against the database. The invoicing helpers the invoice-match intercept reaches are owner stubs: their TS behavior is
faked while they are (fake_if_stubbed).
"""

import math
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.events.bus import event_bus
from api.invoices import service as invoices_service
from api.models.user import User
from api.money import round_ore_double
from api.payment_files import service as payment_files_service
from api.public_v1 import service as public_v1
from api.tests.banking.conftest import insert_transaction, replica
from api.tests.ledger.conftest import insert_entry, insert_period
from api.tests.ledger.owner_fakes import escape_like_pattern, fake_if_stubbed, resolve_vat_treatment_ruta
from api.transactions import booking_duplicate, categorize_core
from api.vat import service as vat_service
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

DEFAULT_MAPPING: dict[str, Any] = {
  "rule": None,
  "debit_account": "6200",
  "credit_account": "1930",
  "risk_level": "NONE",
  "confidence": 1,
  "requires_review": False,
  "default_private": False,
  "vat_lines": [{"account_number": "2641", "debit_amount": 62.5, "credit_amount": 0, "description": "Ingående moms"}],
  "description": "Test expense",
}


# ── TS behavior of the invoicing stubs (duplicate-payment-guard.ts, duplicate-guard-currency.ts, ocr-keys.ts) ──


def _normalize_ocr_reference(value: str | None) -> str:
  return re.sub(r"\D", "", value) if value else ""


def luhn_check_digit(digits: str) -> int:
  total = 0
  for i in range(len(digits) - 1, -1, -1):
    weight = 2 if (len(digits) - 1 - i) % 2 == 0 else 1
    product = int(digits[i]) * weight
    total += product - 9 if product > 9 else product
  return (10 - total % 10) % 10


def generate_ocr_reference(invoice_number: str) -> str:
  digits = re.sub(r"\D", "", invoice_number)
  if not digits or len(digits) > 24:
    return invoice_number
  return digits + str(luhn_check_digit(digits))


def _matches_normalized_reference(invoice_number: str | None, normalized: str) -> bool:
  if not normalized:
    return False
  bare = _normalize_ocr_reference(invoice_number or "")
  if not bare:
    return False
  keys = [bare]
  ocr = _normalize_ocr_reference(generate_ocr_reference(invoice_number or ""))
  if ocr and ocr != bare:
    keys.append(ocr)
  return normalized in keys


def _normalize_currency_code(code: str | None) -> str:
  return (code or "SEK").upper()


def _band(value: float, pct: float) -> tuple[float, float]:
  magnitude = abs(value)
  return round_ore_double(magnitude * (1 - pct)), round_ore_double(magnitude * (1 + pct))


def _plan_amount_sweeps(reference: dict[str, Any], pct: float) -> dict[str, Any]:
  sweeps: list[dict[str, Any]] = []
  if not re.fullmatch(r"[A-Z]{3}", reference["currency"]):
    return {"sweeps": sweeps, "crossCurrencyUnverifiable": True}
  low, high = _band(reference["amount"], pct)
  sweeps.append({"currency": reference["currency"], "low": low, "high": high})
  if reference["currency"] == "SEK":
    return {"sweeps": sweeps, "crossCurrencyUnverifiable": False}
  if reference["sek"] is None:
    return {"sweeps": sweeps, "crossCurrencyUnverifiable": True}
  low, high = _band(reference["sek"], pct)
  sweeps.append({"currency": "SEK", "low": low, "high": high})
  return {"sweeps": sweeps, "crossCurrencyUnverifiable": False}


def _within(value: float, reference: float, pct: float) -> bool:
  low, high = _band(reference, pct)
  return low <= abs(value) <= high


def _magnitudes_within_tolerance(reference: dict[str, Any], row: dict[str, Any], pct: float) -> bool:
  if reference["currency"] == row["currency"]:
    return _within(row["amount"], reference["amount"], pct)
  if reference["sek"] is None or row["sek"] is None:
    return False
  return _within(row["sek"], reference["sek"], pct)


def _invoice_amount_sek(amount: Any, currency: str, total: Any = None, total_sek: Any = None, exchange_rate: Any = None) -> float | None:
  value = float(amount)
  if not math.isfinite(value):
    return None
  if currency == "SEK":
    return round_ore_double(abs(value))
  t = None if total is None else float(total)
  ts = None if total_sek is None else float(total_sek)
  if t and ts:
    return round_ore_double(abs(value / t * ts))
  rate = None if exchange_rate is None else float(exchange_rate)
  if rate is not None and rate > 0:
    return round_ore_double(abs(value) * rate)
  return None


def install_invoicing_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
  # src/lib/vat/account-vat-treatment.ts isAccountVatTreatment (reached by reconcileRcBasisWithCostAccount)
  fake_if_stubbed(monkeypatch, vat_service, "resolve_vat_treatment_ruta", resolve_vat_treatment_ruta)
  fake_if_stubbed(monkeypatch, vat_service, "is_account_vat_treatment", lambda value: isinstance(value, str) and value in vat_service.ACCOUNT_VAT_TREATMENTS)
  fake_if_stubbed(monkeypatch, invoices_service, "duplicate_amount_tolerance_pct", lambda: 0.02)
  fake_if_stubbed(monkeypatch, invoices_service, "duplicate_date_window_days", lambda: 60)
  fake_if_stubbed(monkeypatch, invoices_service, "normalize_ocr_reference", _normalize_ocr_reference)
  fake_if_stubbed(monkeypatch, invoices_service, "matches_normalized_reference", _matches_normalized_reference)
  fake_if_stubbed(monkeypatch, invoices_service, "normalize_currency_code", _normalize_currency_code)
  fake_if_stubbed(monkeypatch, invoices_service, "plan_amount_sweeps", _plan_amount_sweeps)
  fake_if_stubbed(monkeypatch, invoices_service, "magnitudes_within_tolerance", _magnitudes_within_tolerance)
  fake_if_stubbed(monkeypatch, invoices_service, "invoice_amount_sek", _invoice_amount_sek)
  fake_if_stubbed(monkeypatch, invoices_service, "escape_like_pattern", escape_like_pattern)
  # Purchasing's luhn.ts generateOcrReference, which the ported ocr-keys.ts reaches (invoicing.api.01).
  fake_if_stubbed(monkeypatch, payment_files_service, "generate_ocr_reference", generate_ocr_reference)


@dataclass
class Fakes:
  mapping: Any = None
  mapping_calls: list[tuple[Any, ...]] = field(default_factory=list)
  entry: Any = "posted"
  created: list[dict[str, Any]] = field(default_factory=list)
  saved_rules: list[tuple[Any, ...]] = field(default_factory=list)
  reversed: list[tuple[Any, ...]] = field(default_factory=list)
  period_lock: dict[str, Any] = field(default_factory=lambda: {"locked": False, "reason": "no_fiscal_period"})
  missing: list[str] = field(default_factory=list)
  duplicate: Any = None
  history: list[Any] = field(default_factory=list)
  emitted: list[Any] = field(default_factory=list)
  real_mapping: bool = False
  upserts: list[tuple[Any, ...]] = field(default_factory=list)
  # snapshotSuggestions' answer, its calls, and recordDecisions' calls (snapshot, decisions, user_id).
  suggestion_snapshot: dict[str, Any] = field(default_factory=dict)
  snapshots: list[list[str]] = field(default_factory=list)
  recorded: list[tuple[Any, ...]] = field(default_factory=list)
  # linkOtherAccountRows' calls (company_id, user_id, voucher, booked accounts).
  linked_other: list[tuple[Any, ...]] = field(default_factory=list)
  # Awaited inside the faked engine, before it answers.
  on_create: Any = None
  session: Any = None
  company: Any = None
  user: Any = None


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch, session: AsyncSession, company: UUID, user: User) -> Fakes:
  f = Fakes(session=session, company=company, user=user)
  install_invoicing_fakes(monkeypatch)
  real_category = categorize_core.build_mapping_result_from_category

  def build(*args: Any) -> Any:
    f.mapping_calls.append(args)
    if f.real_mapping:
      return real_category(*args)
    return dict(f.mapping or DEFAULT_MAPPING)

  async def create(_session: Any, company_id: Any, user_id: Any, transaction: Any, mapping: Any, _notes: Any = None, options: Any = None) -> Any:
    f.created.append({"transaction": transaction, "mapping": mapping, "options": options})
    if f.on_create:
      await f.on_create()
    if isinstance(f.entry, BaseException):
      raise f.entry
    if f.entry == "posted":
      # The verifikat books the mapping's own legs, so the bank-anchor trigger accepts the link.
      signed = float(transaction["amount"])
      amount = abs(signed) or 1
      legs = [mapping["debit_account"], mapping["credit_account"]]
      bank = next((a for a in (legs[1], legs[0]) if a.startswith("19")), "1930")
      other = next((a for a in legs if a != bank), "3001")
      lines = [(bank, amount, 0), (other, 0, amount)] if signed > 0 else [(other, amount, 0), (bank, 0, amount)]
      entry_id = str(await posted_entry(session, company, user, lines))
      return {
        "id": entry_id,
        "entry_date": str(transaction["date"]),
        "lines": [{"account_number": a, "debit_amount": d, "credit_amount": c} for a, d, c in lines],
      }
    return {"entry_date": str(transaction["date"]), "lines": [], **f.entry} if f.entry else f.entry

  async def save_rule(*args: Any) -> None:
    f.saved_rules.append(args[1:])

  async def upsert(*args: Any, **_options: Any) -> None:
    f.upserts.append(args[1:])

  async def reverse(*args: Any) -> None:
    f.reversed.append(args[1:])

  async def period_lock(*_args: Any) -> dict[str, Any]:
    return f.period_lock

  async def missing(*_args: Any) -> list[str]:
    return list(f.missing)

  async def detect(*_args: Any, **_kw: Any) -> Any:
    return f.duplicate

  async def history(_session: Any, event: Any) -> UUID:
    f.history.append(event)
    return uuid4()

  async def emit(evt: Any, **_kw: Any) -> None:
    f.emitted.append(evt)

  async def snapshot(_session: Any, company_id: Any, ids: Any) -> dict[str, Any]:
    f.snapshots.append(list(ids))
    return {"companyId": company_id, "byTransaction": {}, **f.suggestion_snapshot}

  async def record(*args: Any) -> None:
    f.recorded.append(args[1:])

  async def link_other(*args: Any) -> dict[str, int]:
    f.linked_other.append(args[1:5])
    return {"linked": 0, "suggested": 0}

  monkeypatch.setattr(categorize_core, "build_mapping_result_from_category", build)
  monkeypatch.setattr(categorize_core, "create_transaction_journal_entry", create)
  monkeypatch.setattr(categorize_core, "save_user_mapping_rule", save_rule)
  monkeypatch.setattr(categorize_core, "upsert_counterparty_template", upsert)
  monkeypatch.setattr(categorize_core, "reverse_orphaned_journal_entry", reverse)
  monkeypatch.setattr(public_v1, "check_period_lock", period_lock)
  monkeypatch.setattr(categorize_core, "find_unresolvable_accounts", missing)
  monkeypatch.setattr(booking_duplicate, "detect_booking_duplicate", detect)
  monkeypatch.setattr(booking_duplicate, "append_processing_history_with_session", history)
  monkeypatch.setattr(event_bus, "emit", emit)
  monkeypatch.setattr(categorize_core, "snapshot_suggestions", snapshot)
  monkeypatch.setattr(categorize_core, "record_decisions", record)
  monkeypatch.setattr(categorize_core, "link_other_account_rows", link_other)
  return f


async def posted_entry(session: AsyncSession, company: UUID, user: User, lines: Any = None) -> UUID:
  """A posted verifikat (2020, outside every case's dates) for the faked engine to answer."""
  period = (await session.execute(text("SELECT id FROM fiscal_periods WHERE company_id = :c AND period_start = '2020-01-01'"), {"c": company})).scalar()
  period = period or await insert_period(session, company, user.id, start=date(2020, 1, 1), end=date(2020, 12, 31))
  entry, _ = await insert_entry(session, company, user.id, period, lines or [("6200", 500, 0), ("1930", 0, 500)], entry_date=date(2020, 6, 15))
  return entry


async def set_settings(session: AsyncSession, company: UUID, **values: Any) -> None:
  """The company_settings row the route reads (created when the company has none yet)."""
  cols = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  sets = ", ".join(f"{k} = EXCLUDED.{k}" for k in values)
  await session.execute(
    text(f"INSERT INTO company_settings (company_id, {cols}) VALUES (:c, {params}) ON CONFLICT (company_id) DO UPDATE SET {sets}"), {"c": company, **values}
  )
  if "entity_type" in values:  # the canonical column the hint falls back to
    await session.execute(text("UPDATE companies SET entity_type = :e WHERE id = :c"), {"e": values["entity_type"], "c": company})


async def tx(session: AsyncSession, company: UUID, user: User, *, amount: Any = -500, tx_date: date = date(2026, 5, 10), **columns: Any) -> UUID:
  async with replica(session):
    return await insert_transaction(session, company, user.id, amount=amount, tx_date=tx_date, **columns)


async def insert_row(session: AsyncSession, table: str, **values: Any) -> UUID:
  """A row written with FK and trigger enforcement off (a queued Supabase row the case does not need to build)."""
  values = {"id": values.pop("id", None) or uuid4(), **values}
  cols = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  async with replica(session):
    await session.execute(text(f"INSERT INTO {table} ({cols}) VALUES ({params})"), values)
  return values["id"]
