"""The scene the propose-*.test.ts suites of src/lib/transactions/__tests__ share, for propose_for_transactions
(api.transactions.propose): the bank rows, mapping rules, settings, stored reads and switched-off counterparty rules are
database rows; the counterparty matcher, the clearing proposers and the books' answer about earlier bookings
(booking_precedents) say what a case says and record what they were asked, as the TS mocked them."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.bookkeeping import counterparty_templates
from api.bookkeeping.rows import pg_row
from api.bookkeeping.service import CounterpartyTemplateMatch
from api.common.composition import clearing_proposals as clearing_composition
from api.models.user import User
from api.settings import settings
from api.tests.banking import assistant_fakes
from api.tests.banking.categorize_fakes import set_settings
from api.tests.banking.conftest import insert_document, insert_transaction, replica
from api.tests.bookkeeping.counterparty_db import insert_template
from api.tests.bookkeeping.mapping_fakes import insert_rule
from api.transactions import booking_precedent
from api.transactions.clearing_proposals import ClearingProposer
from api.transactions.propose import Proposed, propose_for_transactions
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_RULE: dict[str, Any] = {
  "rule_name": "Learned: Nordverk",
  "rule_type": "merchant_name",
  "priority": 10,
  "merchant_pattern": "Nordverk",
  "debit_account": "5410",
  "risk_level": "NONE",
  "confidence_score": 0.95,
  "source": "auto",
}
DESCRIBED: dict[str, Any] = {
  "rule_name": "Described: Nordverk",
  "priority": 5,
  "debit_account": "6110",
  "confidence_score": 0.98,
  "source": "user_description",
  "user_description": "kontorsmaterial",
  "template_id": "office_supplies_general",
}


@dataclass
class ProposeWorld:
  session: AsyncSession
  company: UUID
  user: User
  monkeypatch: pytest.MonkeyPatch
  matches: dict[str, CounterpartyTemplateMatch] = field(default_factory=dict)
  clearings: Any = field(default_factory=dict)
  # The rows each clearing proposer was asked about.
  cleared: list[list[str]] = field(default_factory=list)
  # The books' earlier bookings per counterparty text, or the error their read fails with.
  booked: Any = field(default_factory=dict)
  # The names of each booking_precedents call.
  asked: list[list[str]] = field(default_factory=list)

  async def row(self, words: str, amount: Any = -500, **columns: Any) -> dict[str, Any]:
    values = {"merchant_name": words, "original_description": words, "description": words, **columns}
    async with replica(self.session):
      tx_id = await insert_transaction(self.session, self.company, self.user.id, amount=Decimal(str(amount)), tx_date=date(2026, 6, 15), **values)
    return pg_row((await self.session.execute(text("SELECT * FROM transactions WHERE id = :id"), {"id": tx_id})).mappings().one())

  async def rule(self, *, system: bool = False, **overrides: Any) -> str:
    """A mapping_rules row: the company's auto-learned one ("Learned: Nordverk") unless overridden, or a system default."""
    return str(await insert_rule(self.session, None if system else self.company, **{**_RULE, **overrides}))

  async def sure_read(self, tx: Mapping[str, Any]) -> None:
    """A sure read of the row's receipt: books by one click when it stands first."""
    await self.session.execute(
      text("""
        INSERT INTO transaction_assistant_reads
          (company_id, transaction_id, underlag_key, has_underlag, account, category, vat_treatment, confidence, model_confidence, agreement, reasoning, model)
        VALUES (:c, CAST(:t AS uuid), :key, true, '6250', 'expense_other', 'standard_25', 0.9, 'high', 1, 'Porto.', 'm')
      """),
      {"c": self.company, "t": tx["id"], "key": tx["document_id"]},
    )

  async def switched_off(self, name: str, **overrides: Any) -> None:
    """A counterparty rule the company paused after it was learned on money out."""
    values = {"debit_account": "5410", "credit_account": "1930", **overrides}
    template = await insert_template(self.session, self.company, counterparty_name=name, counterparty_aliases=[name], is_active=False, **values)
    await self.session.execute(
      text("UPDATE categorization_templates SET mode = 'paused', paused_at = '2026-11-01T00:00:00Z' WHERE id = CAST(:id AS uuid)"), {"id": template["id"]}
    )

  async def resume_rules(self) -> None:
    """No counterparty rule of the company is switched off any more."""
    await self.session.execute(text("DELETE FROM categorization_templates WHERE company_id = :c"), {"c": self.company})

  async def document(self) -> UUID:
    async with replica(self.session):
      return await insert_document(self.session, self.company, self.user.id)

  def fail_switched_off_reads(self) -> None:
    """The reads of the switched-off counterparty rules, by the row and by name, fail."""

    async def failed(*_args: Any) -> Any:
      raise RuntimeError("read failed")

    for name in ("find_switched_off_counterparty_rules", "read_switched_off_rules_by_name"):
      self.monkeypatch.setattr(counterparty_templates, name, failed, raising=False)

  def count_reads(self, name: str) -> list[Any]:
    """The calls of one counterparty_templates read, which still runs."""
    real, calls = getattr(counterparty_templates, name, None), []

    async def counted(*args: Any) -> Any:
      calls.append(args)
      assert real is not None
      return await real(*args)

    self.monkeypatch.setattr(counterparty_templates, name, counted, raising=False)
    return calls

  def precedents_for(self, *companies: Any) -> None:
    """BOOKING_PRECEDENT_COMPANY_IDS."""
    self.monkeypatch.setattr(settings, "BOOKING_PRECEDENT_COMPANY_IDS", ",".join(str(c) for c in companies))

  def match(self, tx: Mapping[str, Any], template: dict[str, Any], confidence: float = 0.67) -> None:
    self.matches[str(tx["id"])] = CounterpartyTemplateMatch(template=template, match_method="exact_normalized", confidence=confidence)

  async def propose(self, *rows: Mapping[str, Any]) -> Proposed:
    return await propose_for_transactions(self.session, self.company, rows)

  async def of(self, tx: Mapping[str, Any]) -> list[dict[str, Any]]:
    return (await self.propose(tx))["proposals"].get(str(tx["id"])) or []


def shape(proposals: Sequence[Mapping[str, Any]]) -> list[tuple[str, str]]:
  return [(p["source"], p["template_id"]) for p in proposals]


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> ProposeWorld:
  w = ProposeWorld(session, company, user, monkeypatch)
  assistant_fakes.install(monkeypatch)
  await set_settings(session, company, entity_type="aktiebolag", direct_booking_enabled=True)
  await session.execute(text("DELETE FROM mapping_rules WHERE company_id IS NULL"))

  async def matches(_session: Any, _company: Any, _transactions: Any) -> Any:
    return w.matches

  async def clear(_session: Any, _company: Any, asked: Any, _bank: Any) -> Any:
    w.cleared.append([r["id"] for r in asked])
    if isinstance(w.clearings, Exception):
      raise w.clearings
    return w.clearings

  async def precedents(_session: Any, _company: Any, names: list[str], _from: Any, _per: int | None = 20) -> dict[str, Any]:
    w.asked.append(list(names))
    if isinstance(w.booked, Exception):
      raise w.booked
    return {"names": {n: n.lower() for n in names}, "bookings": {n.lower(): w.booked[n] for n in names if n in w.booked}}

  monkeypatch.setattr(counterparty_templates, "find_counterparty_templates_batch", matches)
  monkeypatch.setattr(clearing_composition, "CLEARING_PROPOSERS", (ClearingProposer(id="fake", module="pos", propose=clear),))
  monkeypatch.setattr(booking_precedent, "booking_precedents", precedents)
  return w
