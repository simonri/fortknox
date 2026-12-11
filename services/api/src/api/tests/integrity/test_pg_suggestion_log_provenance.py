"""Port of tests/pg/suggestion-log-provenance.pg.test.ts: suggestion_log decision provenance (20261016003000). The
rules version, policy version, inputs hash, guards and confidence band a decision was made under are written in the
same insert as the rest of the row, checked for shape, and as unchangeable afterwards as every other column (the kept
suggestion_log_append_only).

The member's insert and read run under company_scope (the read through the ORM, the CompanyScoped hook, PLAN 4.2).
The member's UPDATE, refused for want of grants in Accounted ("permission denied"), runs as the member and meets the
append-only trigger: Fortknox has no database roles (PLAN 4.1 step 4).
"""

import json
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.companies.scoping import company_scope
from api.models.platform import SuggestionLog
from api.tests.fixtures.pg import Seeded, as_user, insert_transaction, refused, scalar, seed_company
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SUGGESTIONS = json.dumps(
  [{"source": "rule", "source_id": "rule:r1", "rank": 0, "proposal": {"debit_account": "5410", "credit_account": "1930"}, "confidence": 0.92}]
)
FINAL = json.dumps({"journal_entry_id": None, "account": "5410", "vat_treatment": "standard_25", "lines": []})
HASH = "a" * 64
POLICY = "direct-booking.1;assistant_sure=0.8;counterpart_seen=3;calibrator=none"
CHECKS = json.dumps([{"id": "already_booked", "result": "pass", "detail": None}, {"id": "duplicate", "result": "warn", "detail": "force:journal_entry:x"}])
PROVENANCE_COLUMNS = ("rule_version", "policy_version", "input_hash", "checks", "confidence_band", "pending_operation_id")


async def insert_decision(session: AsyncSession, company_id: UUID, transaction_id: UUID, resolved_by: UUID, **provenance: Any) -> UUID:
  acted_on = provenance.get("acted_on", 0)
  outcome = provenance.get("outcome") or ("manual" if acted_on is None else "accepted")
  return await scalar(
    session,
    """
      INSERT INTO suggestion_log
        (company_id, kind, transaction_id, suggestions, acted_on, final, outcome, actor_type, resolved_by,
         rule_version, policy_version, input_hash, checks, confidence_band, pending_operation_id)
      VALUES (:c, 'bank_line', :t, CAST(:s AS jsonb), :acted_on, CAST(:f AS jsonb), :outcome, 'user', :r,
              :rule_version, :policy_version, :input_hash, CAST(:checks AS jsonb), :confidence_band, :pending_operation_id)
      RETURNING id
    """,
    c=company_id,
    t=transaction_id,
    s=SUGGESTIONS,
    acted_on=acted_on,
    f=FINAL,
    outcome=outcome,
    r=resolved_by,
    **{column: provenance.get(column) for column in PROVENANCE_COLUMNS},
  )


async def provenance_of(session: AsyncSession, log_id: UUID) -> dict[str, Any]:
  columns = [getattr(SuggestionLog, column) for column in PROVENANCE_COLUMNS]
  return (await session.execute(select(*columns).where(SuggestionLog.id == log_id))).one()._asdict()


Full = Callable[..., Awaitable[UUID]]


@pytest_asyncio.fixture
async def seeded(session: AsyncSession) -> tuple[Seeded, UUID]:
  s = await seed_company(session)
  return s, await insert_transaction(session, s.company_id, s.user_id)


@pytest.fixture
def full(session: AsyncSession, seeded: tuple[Seeded, UUID]) -> Full:
  s, transaction_id = seeded

  async def insert(**overrides: Any) -> UUID:
    provenance: dict[str, Any] = {
      "rule_version": "bank-proposals.1+a38016f12abc",
      "policy_version": POLICY,
      "input_hash": HASH,
      "checks": CHECKS,
      "confidence_band": "direct",
      "pending_operation_id": uuid4(),
      **overrides,
    }
    return await insert_decision(session, s.company_id, transaction_id, s.user_id, **provenance)

  return insert


class TestSuggestionLogDecisionProvenance:
  async def test_lets_a_member_record_the_whole_provenance_in_the_insert_and_read_it_back(
    self, session: AsyncSession, seeded: tuple[Seeded, UUID]
  ) -> None:
    s, transaction_id = seeded
    operation_id = uuid4()
    async with company_scope(session, s.user_id, s.company_id):
      log_id = await insert_decision(
        session,
        s.company_id,
        transaction_id,
        s.user_id,
        rule_version="bank-proposals.1+a38016f12abc",
        policy_version=POLICY,
        input_hash=HASH,
        checks=CHECKS,
        confidence_band="review",
        pending_operation_id=operation_id,
      )
      row = await provenance_of(session, log_id)
    assert row == {
      "rule_version": "bank-proposals.1+a38016f12abc",
      "policy_version": POLICY,
      "input_hash": HASH,
      "checks": json.loads(CHECKS),
      "confidence_band": "review",
      "pending_operation_id": operation_id,
    }

  async def test_keeps_accepting_a_row_without_any_of_it_older_writers_and_dismissals(self, session: AsyncSession, seeded: tuple[Seeded, UUID]) -> None:
    s, transaction_id = seeded
    log_id = await insert_decision(session, s.company_id, transaction_id, s.user_id, acted_on=None)
    assert await provenance_of(session, log_id) == dict.fromkeys(PROVENANCE_COLUMNS)

  async def test_names_any_operation_no_foreign_key_ties_the_decision_to_the_pending_operations_row(self, full: Full) -> None:
    assert isinstance(await full(pending_operation_id=uuid4()), UUID)

  async def test_takes_an_inputs_hash_only_as_64_lowercase_hex_characters(self, session: AsyncSession, full: Full) -> None:
    for bad in ("A" * 64, "a" * 63, f"sha256:{'a' * 57}"):
      async with refused(session, "suggestion_log_input_hash"):
        await full(input_hash=bad)

  async def test_takes_checks_only_as_a_list_of_id_result_with_a_known_result(self, session: AsyncSession, full: Full) -> None:
    assert await full(checks="[]")
    for bad in ('{"id":"chart","result":"pass"}', '[{"result":"pass"}]', '[{"id":"chart","result":"maybe"}]', '[{"id":7,"result":"pass"}]', '["chart"]'):
      async with refused(session, "suggestion_log_checks"):
        await full(checks=bad)

  async def test_takes_a_confidence_band_only_from_the_vocabulary_for_an_acted_on_suggestion_under_a_policy(
    self, session: AsyncSession, full: Full
  ) -> None:
    for overrides in ({"confidence_band": "auto"}, {"confidence_band": "direct", "acted_on": None}, {"confidence_band": "direct", "policy_version": None}):
      async with refused(session, "suggestion_log_confidence_band"):
        await full(**overrides)
    # A policy without a band is fine (nothing was acted on).
    assert await full(confidence_band=None, acted_on=None)

  async def test_refuses_to_change_any_of_it_afterwards_even_for_the_table_owner(
    self, session: AsyncSession, seeded: tuple[Seeded, UUID], full: Full
  ) -> None:
    s, _ = seeded
    log_id = await full()
    for assignment in (
      "rule_version = 'bank-proposals.2'",
      "policy_version = NULL",
      f"input_hash = '{'b' * 64}'",
      "checks = '[]'::jsonb",
      "confidence_band = 'review'",
      "pending_operation_id = NULL",
    ):
      async with refused(session, "append-only"):
        await session.execute(text(f"UPDATE suggestion_log SET {assignment} WHERE id = :id"), {"id": log_id})
    async with as_user(session, s.user_id):
      async with refused(session, "append-only"):
        await session.execute(text("UPDATE suggestion_log SET confidence_band = 'review' WHERE id = :id"), {"id": log_id})
