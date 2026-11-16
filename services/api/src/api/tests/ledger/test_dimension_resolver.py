"""src/lib/bookkeeping/__tests__/dimension-resolver.test.ts (a bookkeeping.api.02 row; its subject is ledger's, so ported
early by ledger.api.08).

validateEntryDimensions ran against a queued Supabase mock; here it runs against the migrated database: a queued
settings/registry/values result is the row a test inserts, the tables a case queried are read off the SQL sent (a
cursor spy), and a queued `{ error }` is a column the transaction renames away so the read fails."""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from uuid import UUID

import pytest
from api.dimensions.errors import DimensionValidationError
from api.dimensions.resolver import coerce_dimensions_bag, normalize_line_dimensions, validate_entry_dimensions
from api.models.user import User
from api.tests.ledger.conftest import insert_dimension, insert_dimension_value
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession


class TestNormalizeLineDimensions:
  def test_returns_empty_map_for_a_line_with_no_dimension_data(self) -> None:
    assert normalize_line_dimensions({}) == {}
    assert normalize_line_dimensions({"cost_center": None, "project": None}) == {}

  def test_maps_the_deprecated_aliases_to_sie_keys_1_and_6(self) -> None:
    assert normalize_line_dimensions({"cost_center": "KS01", "project": "P001"}) == {"1": "KS01", "6": "P001"}

  def test_passes_an_explicit_bag_through(self) -> None:
    assert normalize_line_dimensions({"dimensions": {"1": "KS01", "7": "ANST-4"}}) == {"1": "KS01", "7": "ANST-4"}

  def test_lets_the_explicit_bag_win_over_aliases_per_key(self) -> None:
    line = {"dimensions": {"1": "KS-BAG"}, "cost_center": "KS-ALIAS", "project": "P-ALIAS"}
    assert normalize_line_dimensions(line) == {"1": "KS-BAG", "6": "P-ALIAS"}

  def test_treats_an_explicit_empty_string_in_the_bag_as_clearing_that_dimension(self) -> None:
    assert normalize_line_dimensions({"dimensions": {"1": ""}, "cost_center": "KS-ALIAS"}) == {}

  def test_trims_whitespace_and_drops_blank_values(self) -> None:
    assert normalize_line_dimensions({"dimensions": {"6": "  P001  "}, "cost_center": "   "}) == {"6": "P001"}

  def test_drops_non_numeric_and_zero_negative_keys(self) -> None:
    assert normalize_line_dimensions({"dimensions": {"projekt": "X", "0": "Y", "6": "P001"}}) == {"6": "P001"}

  def test_canonicalizes_leading_zero_keys_so_the_generated_mirrors_derive(self) -> None:
    # The DB generates cost_center/project from keys '1'/'6': '01' must land on '1' or the mirror misses the value.
    assert normalize_line_dimensions({"dimensions": {"01": "KS01", "06": "P001"}}) == {"1": "KS01", "6": "P001"}

  def test_clearing_via_a_leading_zero_key_also_clears_the_alias_filled_1(self) -> None:
    assert normalize_line_dimensions({"dimensions": {"01": ""}, "cost_center": "KS-ALIAS"}) == {}

  def test_reversal_parity_empty_bag_plus_populated_aliases_equals_alias_only_input(self) -> None:
    # reverse_entry passes {dimensions: {}, cost_center, project} for legacy rows; storno passes the row directly.
    assert normalize_line_dimensions({"dimensions": {}, "cost_center": "KS01", "project": "P001"}) == normalize_line_dimensions(
      {"cost_center": "KS01", "project": "P001"}
    )


class TestCoerceDimensionsBag:
  """The boundary validator for staged payloads."""

  def test_returns_undefined_for_non_objects(self) -> None:
    assert coerce_dimensions_bag(None) is None
    assert coerce_dimensions_bag("P001") is None
    assert coerce_dimensions_bag(["6", "P001"]) is None

  def test_accepts_a_valid_bag_and_normalizes_values(self) -> None:
    assert coerce_dimensions_bag({"6": " P001 ", "1": "KS01"}) == {"6": "P001", "1": "KS01"}

  def test_rejects_the_whole_bag_on_any_invalid_entry_same_as_the_api_schema(self) -> None:
    # Numeric value (no silent coercion), invalid key, leading-zero key: what CreateJournalEntryLineSchema rejects.
    assert coerce_dimensions_bag({"6": 42}) is None
    assert coerce_dimensions_bag({"6": 42, "1": "KS01"}) is None
    assert coerce_dimensions_bag({"projekt": "P001", "6": "P001"}) is None
    assert coerce_dimensions_bag({"06": "P001"}) is None

  def test_enforces_the_same_length_and_charset_constraints_as_the_zod_line_schema(self) -> None:
    assert coerce_dimensions_bag({"6": "x" * 41}) is None
    assert coerce_dimensions_bag({"6": 'P"1'}) is None
    assert coerce_dimensions_bag({"6": "P{1}"}) is None
    assert coerce_dimensions_bag({"6": "x" * 40}) == {"6": "x" * 40}

  def test_returns_undefined_for_an_empty_or_whitespace_only_bag(self) -> None:
    assert coerce_dimensions_bag({}) is None


_FROM = re.compile(r"\bFROM\s+(?:public\.)?(\w+)", re.IGNORECASE)


@contextmanager
def queried_tables(session: AsyncSession, connection: Any) -> Iterator[list[str]]:
  """The table each SELECT the code sends reads first (the TS's `supabase.from(...)` calls, in order)."""
  tables: list[str] = []

  def spy(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool) -> None:
    if statement.lstrip().upper().startswith("SELECT") and (match := _FROM.search(statement)):
      tables.append(match.group(1))

  engine = connection.sync_connection.engine
  event.listen(engine, "before_cursor_execute", spy)
  try:
    yield tables
  finally:
    event.remove(engine, "before_cursor_execute", spy)


async def set_dimensions_enabled(session: AsyncSession, company_id: UUID, user: User, enabled: bool) -> None:
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, dimensions_enabled) VALUES (:c, :u, :e)
      ON CONFLICT (company_id) DO UPDATE SET dimensions_enabled = EXCLUDED.dimensions_enabled
    """),
    {"c": company_id, "u": user.id, "e": enabled},
  )


async def no_settings_row(session: AsyncSession, company_id: UUID) -> None:
  await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company_id})


@pytest.mark.asyncio
class TestValidateEntryDimensions:
  """Soft registry validation (PR3)."""

  async def _registry(self, session: AsyncSession, company: UUID) -> dict[str, UUID]:
    return {
      "ks": await insert_dimension(session, company, 1, "Kostnadsställe"),
      "proj": await insert_dimension(session, company, 6, "Projekt", resets_annually=False),
    }

  async def _run(self, session: AsyncSession, company: UUID, lines: list[dict[str, Any]]) -> tuple[DimensionValidationError | None, list[str]]:
    connection = await session.connection()
    with queried_tables(session, connection) as tables:
      try:
        await validate_entry_dimensions(session, company, lines)
      except DimensionValidationError as error:
        return error, tables
    return None, tables

  async def test_makes_zero_queries_when_no_line_carries_a_dimension(self, session: AsyncSession, company: UUID) -> None:
    error, tables = await self._run(session, company, [{"dimensions": {}}, {"cost_center": None, "project": None}, {}])
    assert error is None
    assert tables == []

  async def test_passes_through_without_registry_queries_when_dimensions_enabled_is_false(self, session: AsyncSession, company: UUID, user: User) -> None:
    await set_dimensions_enabled(session, company, user, False)
    error, tables = await self._run(session, company, [{"dimensions": {"6": "HELT-OKÄND"}}])
    assert error is None
    assert tables == ["company_settings"]

  async def test_passes_through_when_the_company_has_no_settings_row(self, session: AsyncSession, company: UUID) -> None:
    await no_settings_row(session, company)
    error, tables = await self._run(session, company, [{"dimensions": {"6": "P001"}}])
    assert error is None
    assert tables == ["company_settings"]

  async def test_fails_open_when_the_settings_query_errors(self, session: AsyncSession, company: UUID, user: User) -> None:
    await set_dimensions_enabled(session, company, user, True)
    await session.execute(text("ALTER TABLE company_settings RENAME COLUMN dimensions_enabled TO dimensions_enabled_gone"))
    error, _ = await self._run(session, company, [{"dimensions": {"6": "P001"}}])
    assert error is None

  async def test_rejects_an_unknown_dimension_number_when_enabled(self, session: AsyncSession, company: UUID, user: User) -> None:
    await set_dimensions_enabled(session, company, user, True)
    error, tables = await self._run(session, company, [{"dimensions": {"9": "X"}}])
    assert isinstance(error, DimensionValidationError)
    assert error.code == "DIMENSION_VALIDATION_FAILED"
    assert error.issues == [{"sie_dim_no": "9", "code": None, "reason": "unknown_dimension"}]
    assert str(error) == "Okänd dimension 9. Skapa dimensionen i registret först."
    # All dims unknown: the values query is skipped entirely.
    assert tables == ["company_settings", "dimensions"]

  async def test_rejects_a_code_with_no_dimension_values_row(self, session: AsyncSession, company: UUID, user: User) -> None:
    await set_dimensions_enabled(session, company, user, True)
    await self._registry(session, company)
    error, _ = await self._run(session, company, [{"dimensions": {"6": "X"}}])
    assert error is not None
    assert error.issues == [{"sie_dim_no": "6", "code": "X", "reason": "unknown_value", "dimension_name": "Projekt"}]
    assert str(error) == 'Okänt värde "X" i Projekt (dimension 6). Skapa värdet i registret först.'

  async def test_names_a_custom_dimension_by_its_registry_name_never_as_kostnadsstalle_projekt(self, session: AsyncSession, company: UUID, user: User) -> None:
    await set_dimensions_enabled(session, company, user, True)
    kb = await insert_dimension(session, company, 21, "Kostnadsbärare")
    await insert_dimension_value(session, company, kb, "KB-GAMMAL", is_active=False)
    error, _ = await self._run(session, company, [{"dimensions": {"21": "KB7"}}, {"dimensions": {"21": "KB-GAMMAL"}}])
    assert error is not None
    assert error.issues == [
      {"sie_dim_no": "21", "code": "KB7", "reason": "unknown_value", "dimension_name": "Kostnadsbärare"},
      {"sie_dim_no": "21", "code": "KB-GAMMAL", "reason": "archived_value", "dimension_name": "Kostnadsbärare"},
    ]
    assert str(error) == (
      'Okänt värde "KB7" i Kostnadsbärare (dimension 21). Skapa värdet i registret först. '
      + '"KB-GAMMAL" i Kostnadsbärare (dimension 21) är arkiverat: återaktivera värdet för att använda det.'
    )
    assert not re.search(r"kostnadsställe/projekt", str(error), re.IGNORECASE)

  async def test_rejects_an_archived_value(self, session: AsyncSession, company: UUID, user: User) -> None:
    await set_dimensions_enabled(session, company, user, True)
    dims = await self._registry(session, company)
    await insert_dimension_value(session, company, dims["proj"], "X", is_active=False)
    error, _ = await self._run(session, company, [{"dimensions": {"6": "X"}}])
    assert error is not None
    assert [(i["sie_dim_no"], i["code"], i["reason"]) for i in error.issues] == [("6", "X", "archived_value")]
    assert str(error) == '"X" i Projekt (dimension 6) är arkiverat: återaktivera värdet för att använda det.'

  async def test_rejects_every_code_of_an_archived_dimension_without_a_value_lookup(self, session: AsyncSession, company: UUID, user: User) -> None:
    await set_dimensions_enabled(session, company, user, True)
    kb = await insert_dimension(session, company, 21, "Kostnadsbärare", is_active=False)
    await insert_dimension_value(session, company, kb, "KB1")
    error, tables = await self._run(session, company, [{"dimensions": {"21": "KB1"}}, {"dimensions": {"21": "KB2"}}])
    assert isinstance(error, DimensionValidationError)
    assert error.issues == [
      {"sie_dim_no": "21", "code": "KB1", "reason": "archived_dimension", "dimension_name": "Kostnadsbärare"},
      {"sie_dim_no": "21", "code": "KB2", "reason": "archived_dimension", "dimension_name": "Kostnadsbärare"},
    ]
    assert str(error).startswith('"KB1" i Kostnadsbärare (dimension 21): dimensionen är arkiverad. Återaktivera dimensionen för att använda värdet.')
    # The archived dimension was the only one referenced: no value query.
    assert tables == ["company_settings", "dimensions"]

  async def test_judges_an_archived_dimension_apart_from_the_active_ones_in_the_same_entry(self, session: AsyncSession, company: UUID, user: User) -> None:
    await set_dimensions_enabled(session, company, user, True)
    proj = await insert_dimension(session, company, 6, "Projekt", resets_annually=False)
    await insert_dimension(session, company, 21, "Kostnadsbärare", is_active=False)
    await insert_dimension_value(session, company, proj, "P001")
    connection = await session.connection()
    sent: list[tuple[str, Any]] = []

    def spy(conn: Any, cursor: Any, statement: str, parameters: Any, context: Any, executemany: bool) -> None:
      if "FROM dimension_values" in statement:
        sent.append((statement, parameters))

    event.listen(connection.sync_connection.engine, "before_cursor_execute", spy)
    try:
      error, _ = await self._run(session, company, [{"dimensions": {"6": "P001", "21": "KB1"}}])
    finally:
      event.remove(connection.sync_connection.engine, "before_cursor_execute", spy)
    assert error is not None
    assert [(i["sie_dim_no"], i["code"], i["reason"]) for i in error.issues] == [("21", "KB1", "archived_dimension")]
    # Only the active dimension's values are looked up.
    ((_, params),) = sent
    values = params.values() if isinstance(params, dict) else params
    assert [str(p) for p in values if isinstance(p, UUID) and p != company] == [str(proj)]

  async def test_accepts_valid_active_codes_three_queries_total_never_per_line(self, session: AsyncSession, company: UUID, user: User) -> None:
    await set_dimensions_enabled(session, company, user, True)
    dims = await self._registry(session, company)
    await insert_dimension_value(session, company, dims["ks"], "KS01")
    await insert_dimension_value(session, company, dims["proj"], "P001")
    error, tables = await self._run(
      session,
      company,
      [
        {"dimensions": {"1": "KS01", "6": "P001"}},
        {"dimensions": {"6": "P001"}},
        {"cost_center": "KS01"},  # the deprecated alias participates too
        {},  # an untagged line adds nothing
      ],
    )
    assert error is None
    assert tables == ["company_settings", "dimensions", "dimension_values"]

  async def test_does_not_false_pass_when_the_same_code_exists_under_a_different_dimension(self, session: AsyncSession, company: UUID, user: User) -> None:
    # "100" is a registered kostnadsställe but the line tags it as projekt: lookups key on (dimension_id, code).
    await set_dimensions_enabled(session, company, user, True)
    dims = await self._registry(session, company)
    await insert_dimension_value(session, company, dims["ks"], "100")
    error, _ = await self._run(session, company, [{"dimensions": {"6": "100"}}])
    assert error is not None
    assert [(i["sie_dim_no"], i["code"], i["reason"]) for i in error.issues] == [("6", "100", "unknown_value")]

  async def test_collects_every_offending_code_into_one_rejection(self, session: AsyncSession, company: UUID, user: User) -> None:
    await set_dimensions_enabled(session, company, user, True)
    dims = await self._registry(session, company)
    await insert_dimension_value(session, company, dims["ks"], "KS-GAMMAL", is_active=False)
    error, _ = await self._run(session, company, [{"dimensions": {"9": "X"}}, {"dimensions": {"1": "KS-GAMMAL"}}, {"dimensions": {"6": "P999"}}])
    assert error is not None
    assert [(i["sie_dim_no"], i["code"], i["reason"]) for i in error.issues] == [
      ("9", None, "unknown_dimension"),
      ("1", "KS-GAMMAL", "archived_value"),
      ("6", "P999", "unknown_value"),
    ]

  async def test_fails_open_when_a_registry_query_errors(self, session: AsyncSession, company: UUID, user: User) -> None:
    await set_dimensions_enabled(session, company, user, True)
    await self._registry(session, company)
    await session.execute(text("ALTER TABLE dimensions RENAME COLUMN name TO name_gone"))
    error, _ = await self._run(session, company, [{"dimensions": {"6": "P001"}}])
    assert error is None
