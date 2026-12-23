"""The three cases of src/app/api/bank/open-payments/__tests__/unended-consents-cron.test.ts that drive the real
runUnendedConsentCron through its cron (TestUnendedConsentsCron in test_open_payments_routes.py has the skipped answer;
the CRON_SECRET case has no counterpart, PLAN 4.5). The library is a stub of banking.api.12, so they wait for it.

The held connections, their companies and the revocation claims are committed rows of a scratch database, since the run
ends several consents at a time in sessions of its own. Only Connect is faked. What the TS mock threw, a write or a claim
that never reached the database, is thrown before the statement is sent, so it is no DBAPIError: the TS logs a write the
database refused and counts only a thrown one.
"""

import json
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import contextmanager
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.tests.banking.pg_world import scratch_engine_for
from api.tests.fixtures.pg import seed_company
from api.tests.fixtures.scratch import scratch_database
from api.transactions import jobs
from api.transactions.bank_feed_connect import UNSET, set_bank_feed_connect_for_tests
from api.transactions.bank_feed_errors import BANK_FEED_NOT_FOUND, BankFeedRefusedError, ConsentOverError, ProviderUnavailableError
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

pytestmark = [pytest.mark.asyncio, pytest.mark.needs_stub("api.transactions.bank_feed_cron.run_unended_consent_cron")]

ENDS = "1a000000-0000-4000-8000-000000000001"
REFUSED = "1a000000-0000-4000-8000-000000000002"
GONE = "1a000000-0000-4000-8000-000000000003"
ENDED_EARLIER = "1a000000-0000-4000-8000-000000000004"
UNKNOWN = "1a000000-0000-4000-8000-000000000005"
CLAIM_DOWN = "1a000000-0000-4000-8000-000000000006"
CLEAR_THROWS = "1a000000-0000-4000-8000-000000000007"
LIVE = "1a000000-0000-4000-8000-000000000008"
ENABLE_BANKING = "1a000000-0000-4000-8000-000000000009"

SELECTION = {"selection": {"listing_only": False}}


def bank_down() -> ProviderUnavailableError:
  return ProviderUnavailableError("bank down", code="CONNECTOR_AIS_PROVIDER_FAILED", status=502)


class Connect:
  """Connect answers the revoke per consent; anything not named is ended."""

  def __init__(self, answers: Mapping[str, Exception]) -> None:
    self.answers = answers
    self.asked: list[tuple[str, str]] = []

  async def revoke_consent(self, company_id: Any, input_: Mapping[str, Any]) -> dict[str, Any]:
    self.asked.append((str(company_id), input_["consentId"]))
    if refusal := self.answers.get(input_["consentId"]):
      raise refusal
    return {"revoked": True}


class World:
  def __init__(self, engine: AsyncEngine) -> None:
    self.engine = engine
    self.sessions = async_sessionmaker(engine, expire_on_commit=False)

  async def sql(self, statement: str, **params: Any) -> list[Any]:
    async with self.sessions() as session:
      result = await session.execute(text(statement), params)
      rows = list(result.all()) if result.returns_rows else []
      await session.commit()
    return rows

  async def company(self) -> tuple[UUID, UUID]:
    async with self.sessions() as session:
      seeded = await seed_company(session)
      await session.execute(
        text("""
          INSERT INTO company_settings (company_id, user_id, org_number) VALUES (:c, :u, '556000-0001')
          ON CONFLICT (company_id) DO UPDATE SET org_number = EXCLUDED.org_number
        """),
        {"c": seeded.company_id, "u": seeded.user_id},
      )
      await session.commit()
    return seeded.company_id, seeded.user_id

  async def held(self, connection_id: str, consent_id: str, *, aggregator: str = "open_payments", status: str = "revoked") -> str:
    """A removed connection of a company of its own, whose consent the bank did not end when it was removed."""
    company_id, user_id = await self.company()
    await self.sql(
      """
        INSERT INTO bank_connections (id, company_id, user_id, bank_name, status, aggregator, bic, psu_type, consent_attempt)
        VALUES (:id, :c, :u, 'Swedbank', :s, :a, 'SWEDSESS', 'business', CAST(:attempt AS jsonb))
      """,
      id=connection_id,
      c=company_id,
      u=user_id,
      s=status,
      a=aggregator,
      attempt=json.dumps({**SELECTION, "unended_consent_id": consent_id}),
    )
    return str(company_id)

  async def attempts(self) -> dict[str, Any]:
    return {str(row[0]): row[1] for row in await self.sql("SELECT id, consent_attempt FROM bank_connections")}

  async def claims(self) -> dict[str, tuple[str, str]]:
    return {row[0]: (row[1], row[2]) for row in await self.sql("SELECT session_id, provider, outcome FROM bank_session_revocations")}

  @contextmanager
  def unreachable(self, *failing: tuple[str, str]) -> Iterator[None]:
    """A statement naming one of the (sql, parameter) pairs throws before it is sent."""

    def refuse(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_: Any) -> None:
      sent = {str(value) for value in (parameters.values() if isinstance(parameters, dict) else parameters)}
      if any(sql in statement and value in sent for sql, value in failing):
        raise RuntimeError("write failed")

    event.listen(self.engine.sync_engine, "before_cursor_execute", refuse)
    try:
      yield
    finally:
      event.remove(self.engine.sync_engine, "before_cursor_execute", refuse)


def connect_answering(answers: Mapping[str, Exception] | None = None) -> Connect:
  connect = Connect(answers or {})
  set_bank_feed_connect_for_tests(connect)  # type: ignore[arg-type]
  return connect


@pytest.fixture
def scratch_url(worker_id: str) -> Iterator[str]:
  # One per case: a run reads the held rows of every company.
  with scratch_database(worker_id, "unended_consents") as url:
    yield url


@pytest_asyncio.fixture
async def world(scratch_url: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
  async with scratch_engine_for(scratch_url, "test_unended_consents") as engine:
    world = World(engine)
    monkeypatch.setattr(jobs, "AsyncSessionMaker", world.sessions)
    yield world
  set_bank_feed_connect_for_tests(UNSET)


class TestUnendedConsentsCronRun:
  async def test_ends_one_keeps_a_refused_one_and_clears_one_the_provider_says_is_already_gone(self, world: World) -> None:
    connect = connect_answering(
      {
        "consent-b": bank_down(),
        "consent-c": ConsentOverError("consent expired", status=410),
        "consent-e": BankFeedRefusedError("consent unknown", code=BANK_FEED_NOT_FOUND, status=404),
      }
    )
    company_1 = await world.held(ENDS, "consent-a")
    company_2 = await world.held(REFUSED, "consent-b")
    company_3 = await world.held(GONE, "consent-c")
    await world.held(ENDED_EARLIER, "consent-d")
    company_5 = await world.held(UNKNOWN, "consent-e")
    # Neither a removed Open Payments connection: the read leaves both out.
    await world.held(LIVE, "consent-live", status="active")
    await world.held(ENABLE_BANKING, "consent-eb", aggregator="enable_banking")
    await world.sql(
      """
        INSERT INTO bank_session_revocations (provider, session_id, outcome, claim_token, lease_until, attempts, completed_at)
        VALUES ('openpayments', 'consent-d', 'succeeded', gen_random_uuid(), now(), 1, now())
      """
    )

    assert await jobs.run_open_payments_unended_consents() == {
      "skipped": False,
      "held": 5,
      "attempted": 5,
      "ended": 1,
      "alreadyEnded": 3,
      "kept": 1,
      "busy": 0,
      "errored": 0,
      "deferred": 0,
    }

    # Asked under each row's own company; one ended earlier is not asked again.
    assert sorted(connect.asked, key=lambda asked: asked[1]) == [
      (company_1, "consent-a"),
      (company_2, "consent-b"),
      (company_3, "consent-c"),
      (company_5, "consent-e"),
    ]
    # The claim records the refusal as on the connect path; ended and gone ones as ended.
    assert await world.claims() == {
      "consent-a": ("openpayments", "succeeded"),
      "consent-b": ("openpayments", "failed"),
      "consent-c": ("openpayments", "succeeded"),
      "consent-d": ("openpayments", "succeeded"),
      "consent-e": ("openpayments", "succeeded"),
    }
    # Cleared from every row but the refused one, the rest of the attempt kept.
    assert await world.attempts() == {
      **dict.fromkeys((ENDS, GONE, ENDED_EARLIER, UNKNOWN), SELECTION),
      REFUSED: {**SELECTION, "unended_consent_id": "consent-b"},
      LIVE: {**SELECTION, "unended_consent_id": "consent-live"},
      ENABLE_BANKING: {**SELECTION, "unended_consent_id": "consent-eb"},
    }

  async def test_asks_the_next_run_again_for_a_consent_it_kept_and_clears_it_once_the_bank_ends_it(self, world: World) -> None:
    connect_answering({"consent-b": bank_down()})
    await world.held(REFUSED, "consent-b")
    first = await jobs.run_open_payments_unended_consents()
    assert (first["kept"], first["ended"]) == (1, 0)
    assert await world.attempts() == {REFUSED: {**SELECTION, "unended_consent_id": "consent-b"}}

    connect_answering()
    following = await jobs.run_open_payments_unended_consents()
    assert (following["kept"], following["ended"]) == (0, 1)
    assert await world.attempts() == {REFUSED: SELECTION}

  async def test_one_failing_row_does_not_stop_the_others(self, world: World) -> None:
    connect = connect_answering()
    await world.held(CLAIM_DOWN, "consent-f")
    await world.held(CLEAR_THROWS, "consent-g")
    company = await world.held(ENDS, "consent-a")

    with world.unreachable(("lock_bank_provider_session", "consent-f"), ("UPDATE bank_connections", CLEAR_THROWS)):
      summary = await jobs.run_open_payments_unended_consents()

    # The claim that cannot be read keeps its consent; the clear that throws is counted; the last row still ends.
    assert summary == {
      "skipped": False,
      "held": 3,
      "attempted": 3,
      "ended": 1,
      "alreadyEnded": 0,
      "kept": 1,
      "busy": 0,
      "errored": 1,
      "deferred": 0,
    }
    assert "consent-f" not in {consent for _, consent in connect.asked}
    assert (company, "consent-a") in connect.asked
    attempts = await world.attempts()
    assert attempts[ENDS] == SELECTION
    assert attempts[CLAIM_DOWN] == {**SELECTION, "unended_consent_id": "consent-f"}
