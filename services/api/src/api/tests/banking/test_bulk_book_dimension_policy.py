"""Port of src/lib/transactions/__tests__/bulk-book-dimension-policy.test.ts (8): enforce_bulk_book_dimension_policy
(api.transactions.bulk_book, ported early by banking.api.02), the one dimension pre-check every bulk-book door runs
before the bulk_book_transactions RPC. Same layers, order and toggle semantics as the engine: default/fixed rules
applied, registry validation, then 'required' rules asserted.

The TS queued the account_dimension_rules, company_settings, dimensions and dimension_values answers; here they are
database rows, and "the tables queried" is the statements the session ran (a do_orm_execute listener). A failed rule
fetch is that read failing (the table renamed away).
"""

import re
from collections.abc import Iterator
from typing import Any
from uuid import UUID

import pytest
from api.dimensions.errors import DimensionValidationError, MandatoryDimensionMissingError
from api.tests.banking.categorize_fakes import set_settings
from api.transactions.bulk_book import enforce_bulk_book_dimension_policy
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LINES: list[dict[str, Any]] = [
  {"account_number": "4010", "debit_amount": 400, "credit_amount": 0, "currency": "SEK"},
  {"account_number": "1930", "debit_amount": 0, "credit_amount": 400, "currency": "SEK"},
]
_TABLES = ("account_dimension_rules", "company_settings", "dimension_values", "dimensions")


@pytest.fixture
def queried(session: AsyncSession) -> Iterator[list[str]]:
  """The tables each statement of the case reads, in order (the TS's supabase.from calls)."""
  seen: list[str] = []

  def record(state: Any) -> None:
    sql = str(state.statement)
    for table in _TABLES:
      if re.search(rf"\bFROM {table}\b", sql):
        seen.append(table)
        break

  event.listen(session.sync_session, "do_orm_execute", record)
  yield seen
  event.remove(session.sync_session, "do_orm_execute", record)


async def dimension(session: AsyncSession, company: UUID, sie_dim_no: int, name: str, *, active: bool = True) -> UUID:
  return (
    await session.execute(
      text("""
        INSERT INTO dimensions (company_id, sie_dim_no, name, resets_annually, is_system, sort_order, is_active)
        VALUES (:c, :n, :name, false, false, :n, :active) RETURNING id
      """),
      {"c": company, "n": sie_dim_no, "name": name, "active": active},
    )
  ).scalar_one()


async def value(session: AsyncSession, company: UUID, dim: UUID, code: str, *, active: bool = True) -> UUID:
  return (
    await session.execute(
      text("INSERT INTO dimension_values (company_id, dimension_id, code, name, is_active) VALUES (:c, :d, :code, :code, :active) RETURNING id"),
      {"c": company, "d": dim, "code": code, "active": active},
    )
  ).scalar_one()


async def registry(session: AsyncSession, company: UUID) -> UUID:
  """REGISTRY: Kostnadsställe (1) and Projekt (6), both active. Returns Projekt's id."""
  await dimension(session, company, 1, "Kostnadsställe")
  return await dimension(session, company, 6, "Projekt")


async def rule(session: AsyncSession, company: UUID, dim: UUID, rule_type: str, value_id: UUID | None = None) -> None:
  await session.execute(
    text("INSERT INTO account_dimension_rules (company_id, account_number, dimension_id, rule_type, value_id) VALUES (:c, '4010', :d, :t, :v)"),
    {"c": company, "d": dim, "t": rule_type, "v": value_id},
  )


class Log:
  def __init__(self) -> None:
    self.warnings: list[Any] = []

  def warning(self, *args: Any, **kwargs: Any) -> None:
    self.warnings.append((args, kwargs))


def tagged(bag: dict[str, str]) -> list[dict[str, Any]]:
  return [{**LINES[0], "dimensions": bag}, LINES[1]]


class TestEnforceBulkBookDimensionPolicy:
  async def test_costs_one_rules_query_and_returns_the_same_lines_for_an_untagged_rule_less_booking(
    self, session: AsyncSession, company: UUID, queried: list[str]
  ) -> None:
    out = await enforce_bulk_book_dimension_policy(session, company, LINES)
    assert out is LINES
    assert queried == ["account_dimension_rules"]

  async def test_applies_a_default_rule_and_validates_the_resulting_tag_against_the_registry(
    self, session: AsyncSession, company: UUID, queried: list[str]
  ) -> None:
    projekt = await registry(session, company)
    await rule(session, company, projekt, "default", await value(session, company, projekt, "P001"))
    await set_settings(session, company, dimensions_enabled=True)
    queried.clear()
    out = await enforce_bulk_book_dimension_policy(session, company, LINES)
    assert out[0]["dimensions"] == {"6": "P001"}
    assert out[0]["currency"] == "SEK"
    assert out[1] is LINES[1]
    assert queried == ["account_dimension_rules", "company_settings", "dimensions", "dimension_values"]

  async def test_refuses_an_archived_code_before_the_rpc_registry_validation_toggle_on(self, session: AsyncSession, company: UUID) -> None:
    projekt = await registry(session, company)
    await value(session, company, projekt, "P001", active=False)
    await set_settings(session, company, dimensions_enabled=True)
    with pytest.raises(DimensionValidationError):
      await enforce_bulk_book_dimension_policy(session, company, tagged({"6": "P001"}))

  async def test_refuses_a_code_of_an_archived_dimension(self, session: AsyncSession, company: UUID) -> None:
    await dimension(session, company, 21, "Kostnadsbärare", active=False)
    await set_settings(session, company, dimensions_enabled=True)
    with pytest.raises(DimensionValidationError) as raised:
      await enforce_bulk_book_dimension_policy(session, company, tagged({"21": "KB1"}))
    assert raised.value.code == "DIMENSION_VALIDATION_FAILED"
    assert [(i["sie_dim_no"], i["code"], i["reason"]) for i in raised.value.issues] == [("21", "KB1", "archived_dimension")]

  async def test_keeps_free_text_tags_while_dimensions_enabled_is_off(self, session: AsyncSession, company: UUID, queried: list[str]) -> None:
    await set_settings(session, company, dimensions_enabled=False)
    queried.clear()
    lines = tagged({"6": "FRITEXT"})
    assert await enforce_bulk_book_dimension_policy(session, company, lines) is lines
    assert queried == ["account_dimension_rules", "company_settings"]

  async def test_asserts_a_required_rule_on_the_lines(self, session: AsyncSession, company: UUID) -> None:
    projekt = await registry(session, company)
    await rule(session, company, projekt, "required")
    with pytest.raises(MandatoryDimensionMissingError):
      await enforce_bulk_book_dimension_policy(session, company, LINES)

  async def test_satisfies_a_required_rule_with_a_default_rule_on_the_same_account(
    self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The TS queued both rules for 4010 / Projekt; the table's unique (company, account, dimension) key cannot hold
    # them both, so the rule fetch answers them as queued.
    from api.dimensions import rules as dimension_rules

    async def both(session: Any, company_id: Any) -> list[dict[str, Any]]:
      base = {"account_number": "4010", "sie_dim_no": "6", "dimension_name": "Projekt"}
      return [{**base, "rule_type": "required", "value_code": None}, {**base, "rule_type": "default", "value_code": "P001"}]

    monkeypatch.setattr(dimension_rules, "fetch_active_dimension_rules", both)
    await set_settings(session, company, dimensions_enabled=False)
    out = await enforce_bulk_book_dimension_policy(session, company, LINES)
    assert out[0]["dimensions"] == {"6": "P001"}

  async def test_fails_open_on_a_failed_rule_fetch_but_still_validates_the_registry(self, session: AsyncSession, company: UUID) -> None:
    await registry(session, company)
    await set_settings(session, company, dimensions_enabled=True)
    await session.execute(text("ALTER TABLE account_dimension_rules RENAME TO account_dimension_rules_gone"))
    log = Log()
    with pytest.raises(DimensionValidationError):
      await enforce_bulk_book_dimension_policy(session, company, tagged({"6": "P999"}), log)
    assert len(log.warnings) == 1
