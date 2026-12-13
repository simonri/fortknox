"""Port of src/lib/bookkeeping/__tests__/engine-dimension-validation.test.ts (29 cases): the engine's wiring of
validateEntryDimensions (createDraftEntry, updateDraftEntry) and of the account dimension rules (default/fixed applied
at draft time, 'required' asserted at commit), with their source-type exemptions.

The cases exercise the engine together with ledger's dimension resolver and rules (dimension-resolver.ts,
dimension-rules.ts, dimension-errors.ts; ledger.api.08), against the real registry tables (company_settings
.dimensions_enabled, dimensions, dimension_values, account_dimension_rules) instead of the TS's table-keyed mock; a
"never queried" assertion reads the statements the session executed. The dissolution that a required rule must not
strand posts through commitAccrualInstallment at f55bc8614, which is engine.ts's bookkeeping.delta.20: behind the pin
until then.
"""

from typing import Any
from uuid import UUID

import pytest
from api.bookkeeping import engine, journal_rpc
from api.dimensions.service import DimensionValidationError, MandatoryDimensionMissingError
from api.tests.bookkeeping import test_accrual_installment_commit as accrual_doors
from api.tests.bookkeeping.engine_api05 import Statements, count_statements, seeded
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs
from api.tests.fixtures.pg import Line, Seeded, insert_draft_journal_entry, insert_lines
from api.tests.port_manifest import behind_pin
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INSTALLMENT_DOOR = behind_pin("files", "src/lib/bookkeeping/engine.ts", "the dissolution posts through commitAccrualInstallment")


@pytest.fixture(autouse=True)
def _owners(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_engine_owner_stubs(monkeypatch)


def make_input(s: Seeded, dimensions: dict[str, str] | None = None, **overrides: Any) -> dict[str, Any]:
  return {
    "fiscal_period_id": str(s.fiscal_period_id),
    "entry_date": "2026-06-15",
    "description": "Materialinköp",
    "source_type": "manual",
    # An explicit series keeps the series lookup from also reading company_settings.
    "voucher_series": "A",
    "lines": [
      {"account_number": "4010", "debit_amount": 100, "credit_amount": 0, "dimensions": dimensions},
      {"account_number": "1930", "debit_amount": 0, "credit_amount": 100, "dimensions": dimensions},
    ],
    **overrides,
  }


async def base(session: AsyncSession) -> Seeded:
  return await seeded(session, "1930", "4010", "1790", "5010")


async def dimension(session: AsyncSession, s: Seeded, sie_dim_no: int, name: str, *, active: bool = True) -> UUID:
  existing = await session.scalar(text("SELECT id FROM dimensions WHERE company_id = :c AND sie_dim_no = :n"), {"c": s.company_id, "n": sie_dim_no})
  if existing is not None:
    await session.execute(text("UPDATE dimensions SET name = :name, is_active = :a WHERE id = :id"), {"name": name, "a": active, "id": existing})
    return existing
  return await session.scalar(
    text("INSERT INTO dimensions (company_id, sie_dim_no, name, is_active) VALUES (:c, :n, :name, :a) RETURNING id"),
    {"c": s.company_id, "n": sie_dim_no, "name": name, "a": active},
  )


async def value(session: AsyncSession, s: Seeded, dimension_id: UUID, code: str, *, active: bool = True) -> UUID:
  return await session.scalar(
    text("INSERT INTO dimension_values (company_id, dimension_id, code, name, is_active) VALUES (:c, :d, :code, :code, :a) RETURNING id"),
    {"c": s.company_id, "d": dimension_id, "code": code, "a": active},
  )


async def registry(
  session: AsyncSession, s: Seeded, *, values: tuple[tuple[int, str, bool], ...] = ((1, "KS01", True), (6, "P001", True)), project_active: bool = True
) -> None:
  """DIMENSION_TABLES: the toggle on, Kostnadsställe (1) and Projekt (6), and the given values."""
  await session.execute(
    text(
      "INSERT INTO company_settings (company_id, user_id, dimensions_enabled) VALUES (:c, :u, true)"
      + " ON CONFLICT (company_id) DO UPDATE SET dimensions_enabled = true"
    ),
    {"c": s.company_id, "u": s.user_id},
  )
  dims = {1: await dimension(session, s, 1, "Kostnadsställe"), 6: await dimension(session, s, 6, "Projekt", active=project_active)}
  for dim_no, code, active in values:
    await value(session, s, dims[dim_no], code, active=active)


async def rule(session: AsyncSession, s: Seeded, rule_type: str, *, account: str = "4010", code: str | None = "P001") -> None:
  dim = await dimension(session, s, 6, "Projekt")
  value_id = None
  if code is not None:
    value_id = await session.scalar(text("SELECT id FROM dimension_values WHERE dimension_id = :d AND code = :code"), {"d": dim, "code": code}) or await value(
      session, s, dim, code
    )
  await session.execute(
    text("INSERT INTO account_dimension_rules (company_id, account_number, dimension_id, rule_type, value_id) VALUES (:c, :a, :d, :t, :v)"),
    {"c": s.company_id, "a": account, "d": dim, "t": rule_type, "v": value_id},
  )


async def stored_bags(session: AsyncSession, entry_id: str) -> list[dict[str, str]]:
  rows = await session.execute(text("SELECT dimensions FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY sort_order"), {"id": entry_id})
  return [r[0] for r in rows.all()]


def queried(statements: Statements, table: str) -> int:
  """Reads of `table` as the TS's from(table) counted them: the rule fetch's embedded joins are account_dimension_rules'."""
  return sum(1 for sql in statements.sql if f"FROM {table}" in sql)


async def entries(session: AsyncSession, s: Seeded) -> int:
  return await session.scalar(text("SELECT count(*) FROM journal_entries WHERE company_id = :c"), {"c": s.company_id})


# ── createDraftEntry: dimension validation wiring ───────────────────────────────────────────────────────────────────


async def test_never_fetches_company_settings_for_an_untagged_entry(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await base(session)
  statements = count_statements(monkeypatch, session)
  entry = await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s))
  assert entry["status"] == "draft"
  assert (queried(statements, "company_settings"), queried(statements, "dimensions "), queried(statements, "dimension_values")) == (0, 0, 0)


async def test_passes_tagged_lines_through_untouched_when_dimensions_enabled_is_false(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await base(session)
  statements = count_statements(monkeypatch, session)
  entry = await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s, {"6": "FRITEXT-PROJEKT"}))
  assert queried(statements, "company_settings") == 1
  assert queried(statements, "dimension_values") == 0
  bags = await stored_bags(session, entry["id"])
  assert bags[0] == {"6": "FRITEXT-PROJEKT"}


async def test_rejects_an_unknown_code_before_any_row_is_inserted(session: AsyncSession) -> None:
  s = await base(session)
  await registry(session, s, values=())
  with pytest.raises(DimensionValidationError):
    await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s, {"6": "P999"}))
  assert await entries(session, s) == 0


async def test_rejects_an_archived_value_with_the_swedish_reactivation_message(session: AsyncSession) -> None:
  s = await base(session)
  await registry(session, s, values=((6, "P001", False),))
  with pytest.raises(DimensionValidationError, match=r'"P001" i Projekt \(dimension 6\) är arkiverat: återaktivera värdet för att använda det\.'):
    await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s, {"6": "P001"}))


async def test_creates_the_draft_when_every_tagged_code_is_registered_and_active(session: AsyncSession) -> None:
  s = await base(session)
  await registry(session, s)
  entry = await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s, {"1": "KS01", "6": "P001"}))
  assert (await stored_bags(session, entry["id"]))[0] == {"1": "KS01", "6": "P001"}
  # The generated mirror columns follow the bag.
  line = (
    await session.execute(text("SELECT cost_center, project FROM journal_entry_lines WHERE journal_entry_id = :id AND sort_order = 0"), {"id": entry["id"]})
  ).one()
  assert tuple(line) == ("KS01", "P001")


# ── accrual dissolution exemption ───────────────────────────────────────────────────────────────────────────────────

ACCRUAL = {"source_type": "accrual", "source_id": "5c4ed01e-0000-4000-8000-000000000001"}


async def test_posts_a_dissolution_tagged_with_a_value_archived_since_the_origin_entry(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await base(session)
  await registry(session, s, values=((6, "P001", False),))
  statements = count_statements(monkeypatch, session)
  entry = await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s, {"6": "P001"}, **ACCRUAL))
  assert await stored_bags(session, entry["id"]) == [{"6": "P001"}, {"6": "P001"}]
  assert queried(statements, "dimension_values") == 0


async def test_posts_a_dissolution_tagged_with_a_code_that_is_not_in_the_registry(session: AsyncSession) -> None:
  s = await base(session)
  await registry(session, s, values=())
  entry = await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s, {"6": "P999"}, **ACCRUAL))
  assert (await stored_bags(session, entry["id"]))[0] == {"6": "P999"}


async def test_still_rejects_the_same_archived_value_on_an_operational_source(session: AsyncSession) -> None:
  s = await base(session)
  await registry(session, s, values=((6, "P001", False),))
  with pytest.raises(DimensionValidationError):
    await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s, {"6": "P001"}))
  with pytest.raises(DimensionValidationError):
    await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s, {"6": "P001"}, source_type="supplier_invoice_registered"))


# ── replayed bags (year-end IB carry, #3313) ────────────────────────────────────────────────────────────────────────


async def test_posts_an_ib_line_tagged_with_a_project_archived_during_the_year_keeping_the_tag(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await base(session)
  await registry(session, s, values=((6, "P001", False),))
  statements = count_statements(monkeypatch, session)
  entry = await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s, {"6": "P001"}, source_type="opening_balance"), replay_dimensions=True)
  assert (await stored_bags(session, entry["id"]))[0] == {"6": "P001"}
  assert queried(statements, "dimension_values") == 0


async def test_still_validates_an_opening_balance_entry_that_does_not_replay(session: AsyncSession) -> None:
  s = await base(session)
  await registry(session, s, values=((6, "P001", False),))
  with pytest.raises(DimensionValidationError):
    await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s, {"6": "P001"}, source_type="opening_balance"))


# ── updateDraftEntry: dimension validation wiring ───────────────────────────────────────────────────────────────────


async def stored_draft(session: AsyncSession, s: Seeded, source_type: str = "manual") -> str:
  draft = await insert_draft_journal_entry(session, s)
  await session.execute(text("UPDATE journal_entries SET source_type = :t WHERE id = :id"), {"t": source_type, "id": draft})
  await insert_lines(session, draft, (Line("5010", debit_amount=50), Line("1930", credit_amount=50)))
  return str(draft)


async def test_update_rejects_an_unknown_code_before_the_header_or_lines_are_touched(session: AsyncSession) -> None:
  s = await base(session)
  await registry(session, s, values=())
  draft = await stored_draft(session, s)
  with pytest.raises(DimensionValidationError):
    await engine.update_draft_entry(session, s.company_id, s.user_id, draft, make_input(s, {"6": "P999"}))
  header = (await session.execute(text("SELECT description FROM journal_entries WHERE id = :id"), {"id": draft})).scalar_one()
  assert header == "Test entry"
  assert [
    r[0]
    for r in (
      await session.execute(text("SELECT account_number FROM journal_entry_lines WHERE journal_entry_id = :id ORDER BY sort_order"), {"id": draft})
    ).all()
  ] == [
    "5010",
    "1930",
  ]


async def test_update_updates_an_untagged_draft_without_ever_fetching_company_settings(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await base(session)
  draft = await stored_draft(session, s)
  statements = count_statements(monkeypatch, session)
  entry = await engine.update_draft_entry(session, s.company_id, s.user_id, draft, make_input(s))
  assert entry["id"] == draft
  assert queried(statements, "company_settings") == 0


async def test_update_updates_a_draft_with_valid_registered_codes(session: AsyncSession) -> None:
  s = await base(session)
  await registry(session, s)
  draft = await stored_draft(session, s)
  await engine.update_draft_entry(session, s.company_id, s.user_id, draft, make_input(s, {"6": "P001"}))
  assert (await stored_bags(session, draft))[0] == {"6": "P001"}


# ── createDraftEntry: account dimension rules (PR10) ───────────────────────────────────────────────────────────────


async def test_applies_a_default_rule_onto_the_inserted_line_bag_when_the_key_is_absent(session: AsyncSession) -> None:
  s = await base(session)
  await rule(session, s, "default")
  entry = await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s))
  assert await stored_bags(session, entry["id"]) == [{"6": "P001"}, {}]


async def test_fixed_rule_overwrites_the_caller_supplied_bag_value(session: AsyncSession) -> None:
  s = await base(session)
  await rule(session, s, "fixed", code="PLOCK")
  entry = await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s, {"6": "CALLER"}))
  assert await stored_bags(session, entry["id"]) == [{"6": "PLOCK"}, {"6": "CALLER"}]


# ── commitEntry: mandatory dimension enforcement (PR10) ────────────────────────────────────────────────────────────


async def draft_with(session: AsyncSession, s: Seeded, lines: tuple[Line, ...], source_type: str = "manual") -> str:
  draft = await insert_draft_journal_entry(session, s, source_type=source_type)
  await insert_lines(session, draft, lines)
  return str(draft)


async def test_commit_rejects_an_untagged_line_before_the_commit_rpc_fires(session: AsyncSession) -> None:
  s = await base(session)
  await rule(session, s, "required", code=None)
  draft = await draft_with(session, s, (Line("4010", debit_amount=100), Line("1930", credit_amount=100)))
  with pytest.raises(MandatoryDimensionMissingError, match="Konto 4010 kräver Projekt: välj ett värde innan bokföring."):
    await engine.commit_entry(session, s.company_id, s.user_id, draft)
  assert (await session.execute(text("SELECT status FROM journal_entries WHERE id = :id"), {"id": draft})).scalar_one() == "draft"


async def test_commit_commits_when_every_required_dimension_is_satisfied_on_the_stored_lines(session: AsyncSession) -> None:
  s = await base(session)
  await rule(session, s, "required", code=None)
  draft = await draft_with(session, s, (Line("4010", debit_amount=100, dimensions={"6": "P001"}), Line("1930", credit_amount=100)))
  assert (await engine.commit_entry(session, s.company_id, s.user_id, draft))["status"] == "posted"


async def test_commit_skips_the_line_fetch_entirely_when_the_company_has_zero_rules(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await base(session)
  draft = await draft_with(session, s, (Line("4010", debit_amount=100), Line("1930", credit_amount=100)))
  statements = count_statements(monkeypatch, session)
  assert (await engine.commit_entry(session, s.company_id, s.user_id, draft))["status"] == "posted"
  assert queried(statements, "account_dimension_rules") >= 1
  assert not any("JOIN journal_entries e ON e.id = l.journal_entry_id" in sql for sql in statements.sql)


async def test_commit_skips_the_line_fetch_when_the_only_rules_are_default_or_fixed(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await base(session)
  await rule(session, s, "default")
  await rule(session, s, "fixed", account="5010")
  draft = await draft_with(session, s, (Line("4010", debit_amount=100), Line("1930", credit_amount=100)))
  statements = count_statements(monkeypatch, session)
  await engine.commit_entry(session, s.company_id, s.user_id, draft)
  assert not any("JOIN journal_entries e ON e.id = l.journal_entry_id" in sql for sql in statements.sql)


async def test_commit_exempts_system_source_types_an_untagged_sie_import_entry_commits_despite_a_required_rule(session: AsyncSession) -> None:
  s = await base(session)
  await rule(session, s, "required", code=None)
  draft = await draft_with(session, s, (Line("4010", debit_amount=100), Line("1930", credit_amount=100)), source_type="system")
  assert (await engine.commit_entry(session, s.company_id, s.user_id, draft))["status"] == "posted"


async def test_commit_still_enforces_on_operational_source_types_carried_by_the_join(session: AsyncSession) -> None:
  s = await base(session)
  await rule(session, s, "required", code=None)
  draft = await draft_with(session, s, (Line("4010", debit_amount=100), Line("1930", credit_amount=100)))
  with pytest.raises(MandatoryDimensionMissingError):
    await engine.commit_entry(session, s.company_id, s.user_id, draft)


# ── system-source and accrual exemptions from the rules ────────────────────────────────────────────────────────────


async def test_never_applies_default_or_fixed_rules_onto_an_opening_balance_entry(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await base(session)
  await rule(session, s, "fixed", code="PLOCK")
  statements = count_statements(monkeypatch, session)
  entry = await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s, source_type="opening_balance"))
  assert queried(statements, "account_dimension_rules") == 0
  assert (await stored_bags(session, entry["id"]))[0] == {}


@INSTALLMENT_DOOR
async def test_commits_an_untagged_dissolution_despite_a_required_rule_added_after_the_schedule(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  """A dissolution is posted only by its schedule's door, and the required rule must not bite. The TS forced the door's
  fallback (commit_accrual_installment not deployed, PGRST202: outcome posted_unclaimed, through commit_journal_entry).
  Fortknox ports that RPC as a Python service (disposition python_service), so it is always there and the fallback
  cannot occur: the door's one path posts and claims the month, still numbering through commit_journal_entry."""
  s = await seeded(session, *accrual_doors.ACCOUNTS)
  await rule(session, s, "required", account="6310", code=None)
  schedule_id, (month,) = await accrual_doors.schedule(session, s, ["2026-03-01"])
  draft = await accrual_doors.draft(session, s, schedule_id)
  committed: list[Any] = []
  commit = journal_rpc.commit_journal_entry

  async def recording(*args: Any, **kwargs: Any) -> Any:
    committed.append(args[2])
    return await commit(*args, **kwargs)

  monkeypatch.setattr(journal_rpc, "commit_journal_entry", recording)

  result = await engine.commit_accrual_installment(session, s.company_id, s.user_id, draft, str(month))

  assert result["outcome"] == "posted"
  assert (result["entry"]["id"], result["entry"]["status"]) == (draft["id"], "posted")
  assert committed == [draft["id"]]


async def test_never_re_tags_one_side_of_a_dissolution_with_a_fixed_rule(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await base(session)
  await rule(session, s, "fixed", code="PLOCK")
  statements = count_statements(monkeypatch, session)
  entry = await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s, **ACCRUAL))
  assert queried(statements, "account_dimension_rules") == 0
  assert await stored_bags(session, entry["id"]) == [{}, {}]


# ── updateDraftEntry: the policy follows the STORED source type ─────────────────────────────────────────────────────


async def test_update_updates_a_stored_accrual_draft_tagged_with_an_archived_value(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await base(session)
  await registry(session, s, values=((6, "P001", False),))
  draft = await stored_draft(session, s, "accrual")
  statements = count_statements(monkeypatch, session)
  # The v1 update operation passes a 'manual' placeholder: the stored source type decides.
  await engine.update_draft_entry(session, s.company_id, s.user_id, draft, make_input(s, {"6": "P001"}))
  assert queried(statements, "dimension_values") == 0
  assert (await stored_bags(session, draft))[0] == {"6": "P001"}


async def test_update_never_applies_rules_to_a_stored_rule_exempt_draft(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  s = await base(session)
  await rule(session, s, "fixed", code="PLOCK")
  draft = await stored_draft(session, s, "system")
  statements = count_statements(monkeypatch, session)
  await engine.update_draft_entry(session, s.company_id, s.user_id, draft, make_input(s))
  assert queried(statements, "account_dimension_rules") == 0
  assert (await stored_bags(session, draft))[0] == {}


async def test_update_still_applies_rules_and_validation_to_a_stored_manual_draft(session: AsyncSession) -> None:
  s = await base(session)
  await registry(session, s)
  await rule(session, s, "default")
  draft = await stored_draft(session, s, "manual")
  await engine.update_draft_entry(session, s.company_id, s.user_id, draft, make_input(s))
  assert await stored_bags(session, draft) == [{"6": "P001"}, {}]


# ── archived dimension ──────────────────────────────────────────────────────────────────────────────────────────────


async def test_rejects_an_active_code_of_an_archived_dimension_before_any_row_is_inserted(session: AsyncSession) -> None:
  s = await base(session)
  await registry(session, s, project_active=False)
  with pytest.raises(
    DimensionValidationError, match=r'"P001" i Projekt \(dimension 6\): dimensionen är arkiverad\. Återaktivera dimensionen för att använda värdet\.'
  ):
    await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s, {"6": "P001"}))
  assert await entries(session, s) == 0


async def test_still_posts_an_accrual_dissolution_that_replays_a_tag_of_the_archived_dimension(session: AsyncSession) -> None:
  s = await base(session)
  await registry(session, s, project_active=False)
  entry = await engine.create_draft_entry(session, s.company_id, s.user_id, make_input(s, {"6": "P001"}, **ACCRUAL))
  assert (await stored_bags(session, entry["id"]))[0] == {"6": "P001"}
