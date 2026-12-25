"""Port of src/app/api/extensions/skatteverket/skattekonto/sync/cron/__tests__/route.test.ts: the cron and the sync it drives against real
rows, with Skatteverket's answers faked at the HTTP call. The 401 case has no counterpart (a cron is an actor, there is no CRON_SECRET)."""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.common.cron_context import CronContext
from api.events.bus import event_bus
from api.skatteverket import jobs, skattekonto_sync_cron
from api.skatteverket.skattekonto_sync import SkattekontoSyncResult
from api.skatteverket.system_auth import token_provider
from api.tests.fixtures.pg import Line, Seeded, insert_company_member, insert_fiscal_period, insert_posted_journal_entry, insert_user
from api.tests.skatteverket.world import World, ago, answer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORG = "5560000000"
SALDO = "/saldo"
TRANSAKTIONER = "/transaktioner"
LAST_SYNCED = "skattekonto_last_synced_at"
UNAVAILABLE = "skattekonto_unavailable"


def booked(skv_id: int | None, day: str, amount: float, words: str) -> dict[str, Any]:
  return {
    "transaktionsidentitet": skv_id,
    "transaktionsdatum": day,
    "ranteberakningsdatum": day,
    "transaktionstext": words,
    "beloppSkatteverket": amount,
    "beloppKronofogden": 0,
  }


def upcoming(day: str, amount: float, words: str) -> dict[str, Any]:
  return {**booked(None, day, amount, words), "forfallodatum": day}


def answers(world: World, *tidigare: dict[str, Any], kommande: tuple[dict[str, Any], ...] = (), saldo: float = 500) -> None:
  world.skv.on(SALDO, answer({"saldoSkatteverket": saldo, "saldoKronofogden": 0}))
  world.skv.on(TRANSAKTIONER, answer({"tidigareTransaktioner": list(tidigare), "kommandeTransaktioner": list(kommande)}))


@pytest.fixture(autouse=True)
def _skatteverket(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
  """Every company syncs on the test's one session, so they take turns with it."""
  turn = asyncio.Lock()

  @contextlib.asynccontextmanager
  async def in_turn() -> AsyncIterator[AsyncSession]:
    async with turn:
      yield world.session

  monkeypatch.setattr(jobs, "AsyncSessionMaker", in_turn)
  answers(world)


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  events: list[Any] = []

  async def emit(event: Any, *, session: Any) -> None:
    events.append(event)

  monkeypatch.setattr(event_bus, "emit", emit)
  return events


async def connected(world: World, org: str = ORG, **token: Any) -> str:
  company = await world.company(org)
  await world.token(company, **token)
  return company


async def on_the_grant(world: World, org: str = ORG) -> str:
  """A company read on the platform's credentials. Nobody's token, so the grant's verifier names the sync."""
  company = await world.company(org)
  await world.connection(company, f"16{org}")
  await world.session.execute(text("UPDATE skatteverket_company_connections SET created_by = :u WHERE company_id = :c"), {"u": world.user.id, "c": company})
  return company


async def stored_rows(world: World, company: str) -> list[tuple[Any, ...]]:
  result = await world.session.execute(
    text("SELECT dedup_key, status, belopp_skatteverket, source FROM skattekonto_transactions WHERE company_id = :c ORDER BY transaktionsdatum, dedup_key"),
    {"c": company},
  )
  return [tuple(row) for row in result]


class TestWorkList:
  async def test_syncs_an_entitled_company_after_fifty_ineligible_token_rows(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    for index in range(50):
      await world.token(await world.company(f"55{index // 10 + 2}{index % 10}000000"), expires_in_ms=1_000_000)
    entitled = await connected(world, expires_in_ms=9_000_000)
    asked: list[list[str]] = []

    async def only_the_last(_session: Any, company_ids: list[str], _key: str) -> set[str]:
      asked.append(company_ids)
      return {entitled}

    monkeypatch.setattr(skattekonto_sync_cron, "get_company_ids_with_capability", only_the_last)
    result = await jobs.run_skattekonto_sync_cron()
    assert (result["processed"], result["synced"], result["errors"]) == (1, 1, 0)
    assert [entry["companyId"] for entry in result["results"]] == [entitled]
    assert (len(asked[0]), len(world.skv.to(SALDO))) == (51, 1)

  async def test_never_syncs_on_the_connection_of_someone_who_left(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    left = await world.company("5570000000")
    gone = await insert_user(world.session)
    await insert_company_member(world.session, UUID(left), gone, "member")
    await world.token(left, user_id=gone, expires_in_ms=1_000_000)
    await world.session.execute(text("DELETE FROM company_members WHERE company_id = :c AND user_id = :u"), {"c": left, "u": gone})
    stayed = await connected(world, expires_in_ms=9_000_000)
    asked: list[list[str]] = []
    resolve = skattekonto_sync_cron.get_company_ids_with_capability

    async def spy(session: Any, company_ids: list[str], key: str) -> set[str]:
      asked.append(company_ids)
      return await resolve(session, company_ids, key)  # type: ignore[arg-type]

    monkeypatch.setattr(skattekonto_sync_cron, "get_company_ids_with_capability", spy)
    result = await jobs.run_skattekonto_sync_cron()
    assert [(entry["companyId"], entry["userId"], entry["source"], entry["status"]) for entry in result["results"]] == [
      (stayed, str(world.user.id), "user", "synced")
    ]
    # Left out of the work list itself: a row that never syncs would stay the stalest and head every run.
    assert asked == [[stayed]]

  async def test_a_membership_read_that_fails_fails_the_run(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await connected(world)

    async def boom(_session: Any, _rows: Any) -> Any:
      raise RuntimeError("boom")

    monkeypatch.setattr(skattekonto_sync_cron, "keep_rows_of_current_members", boom)
    with pytest.raises(RuntimeError, match="boom"):
      await jobs.run_skattekonto_sync_cron()
    assert world.skv.calls == []
    assert ("Failed to fetch tokens", {"message": "boom"}) in world.log.of("error")

  async def test_nothing_connected_or_switched_off(self, world: World) -> None:
    assert await jobs.run_skattekonto_sync_cron() == {"message": "No connected companies", "processed": 0}
    world.configure(SKATTEVERKET_ENABLED="false")
    assert await jobs.run_skattekonto_sync_cron() == {"message": "Skatteverket extension disabled", "processed": 0}

  async def test_a_company_without_a_skattekonto_no_longer_jumps_the_queue(self, world: World) -> None:
    no_account = await connected(world, "5570000000", expires_in_ms=1_000_000)
    stale = await connected(world, expires_in_ms=9_000_000)
    await world.put_extension_value(stale, LAST_SYNCED, ago(hours=5))
    await world.put_extension_value(no_account, UNAVAILABLE, {"reason": "no_account", "since": ago(hours=30), "checkedAt": ago(hours=4)})
    result = await jobs.run_skattekonto_sync_cron()
    # Never synced, but asked 4 h ago: behind the company synced 5 h ago.
    assert [entry["companyId"] for entry in result["results"]] == [stale, no_account]


class TestCadence:
  @pytest.mark.parametrize(("minutes", "status"), [(55, "synced"), (30, "skipped_cooldown")])
  async def test_the_hourly_schedule_is_never_blocked_by_the_previous_run(self, world: World, minutes: int, status: str) -> None:
    company = await connected(world)
    await world.put_extension_value(company, LAST_SYNCED, ago(minutes=minutes))
    result = await jobs.run_skattekonto_sync_cron()
    assert [entry["status"] for entry in result["results"]] == [status]
    assert bool(world.skv.calls) == (status == "synced")

  @pytest.mark.parametrize(("hours", "status"), [(1, "skipped_cooldown"), (3.5, "synced")])
  async def test_an_unavailable_company_is_asked_again_after_three_hours(self, world: World, hours: float, status: str) -> None:
    company = await connected(world)
    state = {"reason": "no_account", "since": "2026-10-20T10:00:00.000Z", "checkedAt": ago(hours=hours)}
    await world.put_extension_value(company, UNAVAILABLE, state)
    [entry] = (await jobs.run_skattekonto_sync_cron())["results"]
    assert (entry["status"], entry.get("error")) == (status, "no_account" if status == "skipped_cooldown" else None)
    # The sync that worked ends the state.
    assert await world.extension_value(company, UNAVAILABLE) == (state if status == "skipped_cooldown" else None)


class TestOutcomes:
  async def test_no_skattekonto_is_reported_as_unavailable_not_an_error(self, world: World) -> None:
    company = await connected(world)
    world.skv.on(SALDO, answer(status=404))
    result = await jobs.run_skattekonto_sync_cron()
    assert (result["processed"], result["unavailable"], result["errors"]) == (1, 1, 0)
    [entry] = result["results"]
    assert (entry["companyId"], entry["status"], entry["error"]) == (company, "unavailable", "no_account")
    assert world.log.of("error") == []
    assert (await world.extension_value(company, UNAVAILABLE))["reason"] == "no_account"

  async def test_a_token_row_gone_when_the_sync_reads_it_is_not_connected(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await connected(world)
    synced_recently = skattekonto_sync_cron._synced_recently

    async def another_job_took_the_row(session: Any, company_id: str) -> bool:
      await session.execute(text("DELETE FROM skatteverket_tokens WHERE company_id = :c"), {"c": company_id})
      return await synced_recently(session, company_id)

    monkeypatch.setattr(skattekonto_sync_cron, "_synced_recently", another_job_took_the_row)
    result = await jobs.run_skattekonto_sync_cron()
    assert (result["processed"], result["notConnected"], result["expired"], result["errors"]) == (1, 1, 0, 0)
    [entry] = result["results"]
    assert (entry["companyId"], entry["status"], entry["error"]) == (company, "not_connected", "NOT_CONNECTED")
    assert world.log.of("error") == []

  async def test_flags_a_dead_token_only_on_the_version_the_refresh_read(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    company = await connected(world, refresh_count=2)
    world.skv.on(SALDO, answer({"message": "expired"}, 401))
    flagged: list[tuple[Any, ...]] = []
    mark = skattekonto_sync_cron.mark_needs_reconsent

    async def spy(session: Any, user_id: Any, company_id: Any, code: Any, version: Any) -> None:
      flagged.append((user_id, company_id, code, version.refresh_count, version.row_id))
      # The AGI kvittens cron refreshed the row in the same minute.
      await session.execute(text("UPDATE skatteverket_tokens SET refresh_count = 3 WHERE company_id = :c"), {"c": company_id})
      await mark(session, user_id, company_id, code, version)

    monkeypatch.setattr(skattekonto_sync_cron, "mark_needs_reconsent", spy)
    row = await world.token_row(company)
    assert row
    result = await jobs.run_skattekonto_sync_cron()
    assert (result["processed"], result["expired"], result["errors"]) == (1, 1, 0)
    assert flagged == [(str(world.user.id), company, result["results"][0]["error"], 2, str(row["id"]))]
    after = await world.token_row(company)
    assert after
    assert after["status"] == "active"
    assert world.log.of("error") == []

  async def test_a_real_failure_is_still_an_error(self, world: World) -> None:
    await connected(world)
    world.skv.on(SALDO, answer(status=500))
    result = await jobs.run_skattekonto_sync_cron()
    assert (result["processed"], result["unavailable"], result["errors"]) == (1, 0, 1)
    [(message, fields)] = world.log.of("error")
    assert (message, fields["message"], fields["felkod"]) == ("Sync failed", "Skatteverket svarade med 500", None)


class TestSystemCredentials:
  async def test_a_credential_that_cannot_be_minted_is_one_error_per_run(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.system_auth("on")
    companies = {await on_the_grant(world), await on_the_grant(world, "5570000000")}

    async def rejected() -> str:
      raise token_provider.SystemAuthUnavailableError("certificate rejected")

    monkeypatch.setattr("api.skatteverket.api_client.get_system_access_token", rejected)
    result = await jobs.run_skattekonto_sync_cron()
    assert {entry["companyId"] for entry in result["results"]} == companies
    assert [(entry["status"], entry["error"]) for entry in result["results"]] == [
      ("system_auth_failed", "SYSTEM_AUTH_FAILED"),
      ("system_auth_failed", "skipped after first failure"),
    ]
    [(message, fields)] = world.log.of("error")
    assert message == "system token minting/authentication failed; skipping remaining system-mode entries this run"
    assert fields["message"] == "certificate rejected"

  @pytest.mark.parametrize(
    ("register", "status", "counts", "stored"),
    [
      (answer([]), "grant_withdrawn", (1, 0), "denied"),
      (answer([{"huvudman": f"16{ORG}", "roll": "lasombud", "rollbeskrivning": "Läsombud", "giltigFrom": "2026-07-19"}]), "grant_refused", (0, 1), "granted"),
      (answer(status=500), "grant_refused", (0, 1), "granted"),
    ],
    ids=["withdrawn", "active", "unverified"],
  )
  async def test_a_refused_system_read_asks_the_register(self, world: World, register: Any, status: str, counts: tuple[int, int], stored: str) -> None:
    world.system_auth("on")
    company = await on_the_grant(world)
    world.skv.on(SALDO, answer({"felkod": 6}, 403))
    world.skv.on("/ombud/autentisieratOmbud", register)
    result = await jobs.run_skattekonto_sync_cron()
    [entry] = result["results"]
    assert (entry["companyId"], entry["source"], entry["status"], entry["error"]) == (company, "system", status, "OMBUD_GRANT_MISSING")
    assert (result["processed"], result["errors"], result["grantWithdrawn"], result["grantRefused"]) == (1, 0, *counts)
    assert (await world.connection_row(company))["lasombud_status"] == stored

  async def test_a_verified_grant_syncs_without_naming_a_person_in_the_audit(self, world: World) -> None:
    world.system_auth("on")
    company = await on_the_grant(world)
    await world.token(company)
    [entry] = (await jobs.run_skattekonto_sync_cron())["results"]
    assert (entry["source"], entry["status"]) == ("system", "synced")
    assert {(row["auth_mode"], row["user_id"]) for row in await world.audit(company)} == {("system", None)}


class TestConcurrency:
  async def test_syncs_up_to_four_companies_at_once_in_work_list_order(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    companies = [await connected(world, f"55{n}0000000", expires_in_ms=1_000_000 * n) for n in range(2, 10)]
    companies.append(await connected(world, "5620000000", expires_in_ms=10_000_000))
    in_flight = most = 0

    async def slow(_ctx: Any, _auth: Any) -> SkattekontoSyncResult:
      nonlocal in_flight, most
      in_flight += 1
      most = max(most, in_flight)
      await asyncio.sleep(0.02)
      in_flight -= 1
      return SkattekontoSyncResult(0, 0, 0, 0, 0, "")  # type: ignore[arg-type]

    monkeypatch.setattr(skattekonto_sync_cron, "sync_skattekonto", slow)
    ctx = CronContext(request_id="cron_test", log=world.log)  # type: ignore[arg-type]
    result = await skattekonto_sync_cron.run_skattekonto_sync(world.open_session, ctx, db_lock=asyncio.Lock())
    assert (result["processed"], result["synced"], result["errors"]) == (9, 9, 0)
    assert most == 4
    assert [entry["companyId"] for entry in result["results"]] == companies

  async def test_no_sync_starts_after_the_time_budget(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    for org in (ORG, "5570000000"):
      await connected(world, org)
    clock = iter([0.0, 0.0])
    monkeypatch.setattr(skattekonto_sync_cron, "now_ms", lambda: next(clock, 60_000.0))
    result = await jobs.run_skattekonto_sync_cron()
    assert (result["processed"], result["synced"]) == (1, 1)
    assert ("time budget reached", {"companies": 1}) in world.log.of("info")


class TestSync:
  """What one sync leaves behind. The lib's own cases follow with skattekonto-sync.test.ts."""

  @staticmethod
  async def seeded(world: World, company: str) -> Seeded:
    period = await insert_fiscal_period(world.session, world.user.id, UUID(company))
    return Seeded(world.user.id, UUID(company), period)

  async def test_mirrors_the_account_and_proposes_the_verifikat_that_booked_it(self, world: World, emitted: list[Any]) -> None:
    company = await connected(world)
    seeded = await self.seeded(world, company)
    entry = await insert_posted_journal_entry(
      world.session, seeded, voucher_number=1, entry_date=date(2026, 3, 16), lines=(Line("1630", debit_amount="1500.50"), Line("1930", credit_amount="1500.50"))
    )
    answers(
      world,
      booked(11, "2026-03-17", 1500.5, "Inbetalning bokförd 260317"),
      {**booked(12, "2026-03-18", 1, "Utan belopp"), "beloppSkatteverket": None},
      kommande=(upcoming("2026-04-12", -900, "Preliminärskatt"),),
      saldo=1500.5,
    )
    [result] = (await jobs.run_skattekonto_sync_cron())["results"]
    assert (result["status"], result["booked"], result["upcoming"]) == ("synced", 1, 1)
    assert [row[1:] for row in await stored_rows(world, company)] == [("booked", 1500.5, "api"), ("upcoming", -900, "api")]
    proposed = await world.session.execute(
      text("SELECT suggested_journal_entry_id, journal_entry_id FROM skattekonto_transactions WHERE company_id = :c AND status = 'booked'"), {"c": company}
    )
    assert tuple(proposed.one()) == (entry, None)
    # Bounded at the bookkeeping start, which lies inside Skatteverket's own window.
    assert world.skv.to(TRANSAKTIONER)[0].query == {"datumFrom": "2026-01-01"}
    snapshot = await world.extension_value(company, "skattekonto_balance_snapshot")
    assert snapshot["saldo"] == {"saldoSkatteverket": 1500.5, "saldoKronofogden": 0}
    [skipped] = (await world.extension_value(company, "skattekonto_skipped_rows"))["rows"]
    assert (skipped["status"], skipped["missing"], skipped["row"]["transaktionsidentitet"]) == ("booked", ["beloppSkatteverket"], 12)
    latest = await world.extension_value(company, "skattekonto_reconciliation_latest")
    assert (latest["external_balance"], latest["ledger_balance"], latest["counts"]["proposed"]) == (1500.5, 1500.5, 1)
    assert [event.type for event in emitted] == ["skattekonto.synced", "skattekonto.transaction.upcoming"]
    assert emitted[0].payload.balance_skv == Decimal("1500.5")

  async def test_a_file_row_is_taken_over_a_settled_one_promoted_and_a_withdrawn_one_removed(self, world: World) -> None:
    company = await connected(world)
    gone, settles = upcoming("2026-05-12", -100, "Moms"), upcoming("2026-04-12", -900, "Preliminärskatt")
    answers(world, kommande=(gone, settles))
    await jobs.run_skattekonto_sync_cron()
    await world.session.execute(
      text("UPDATE skattekonto_transactions SET source = 'file_import', status = 'booked' WHERE company_id = :c AND belopp_skatteverket = -900"),
      {"c": company},
    )
    [row_id] = (
      await world.session.execute(text("SELECT id FROM skattekonto_transactions WHERE company_id = :c AND belopp_skatteverket = -900"), {"c": company})
    ).scalars()
    await world.put_extension_value(company, LAST_SYNCED, ago(hours=1))
    answers(world, booked(21, "2026-04-12", -900.0, "Preliminärskatt"))
    await jobs.run_skattekonto_sync_cron()
    assert await stored_rows(world, company) == [("id:21", "booked", -900, "api")]
    kept = await world.session.execute(text("SELECT id FROM skattekonto_transactions WHERE company_id = :c"), {"c": company})
    assert kept.scalar_one() == row_id

  async def test_proposes_combined_and_identical_rows_but_never_a_cancelled_verifikat(self, world: World) -> None:
    company = await connected(world)
    seeded = await self.seeded(world, company)

    async def verifikat(number: int, day: date, amount: int, words: str = "Skattekonto") -> UUID:
      """A movement out of the skattekonto when negative."""
      debit, credit = ("1630", "1930") if amount > 0 else ("1930", "1630")
      lines = (Line(debit, debit_amount=abs(amount)), Line(credit, credit_amount=abs(amount)))
      return await insert_posted_journal_entry(world.session, seeded, voucher_number=number, entry_date=day, description=words, lines=lines)

    # Tax and avgift in one verifikat, booked in the salary month: outside 14 days, inside the declaration month both rows name.
    agi = await verifikat(1, date(2026, 5, 25), -5000)
    interest = {await verifikat(2, date(2026, 6, 30), -1), await verifikat(3, date(2026, 6, 30), -1)}
    # An imported storno pair: neither half is a payment Skatteverket saw.
    await verifikat(4, date(2026, 6, 20), 700)
    await verifikat(5, date(2026, 6, 25), -700, "Korrigering av ver.nr. A4")
    answers(
      world,
      booked(1, "2026-06-12", -3000, "Avdragen skatt maj 2026"),
      booked(2, "2026-06-12", -2000, "Arbetsgivaravgift maj 2026"),
      booked(3, "2026-07-01", -1, "Kostnadsränta"),
      booked(4, "2026-07-01", -1, "Kostnadsränta"),
      booked(5, "2026-06-21", 700, "Inbetalning bokförd 260621"),
    )
    await jobs.run_skattekonto_sync_cron()
    result = await world.session.execute(
      text("SELECT suggested_journal_entry_id FROM skattekonto_transactions WHERE company_id = :c ORDER BY transaktionsidentitet"), {"c": company}
    )
    tax, avgift, first, second, payment = result.scalars()
    assert (tax, avgift, {first, second}, payment) == (agi, agi, interest, None)

  async def test_marks_the_agi_period_paid_and_stores_the_books_own_account(self, world: World) -> None:
    company = await world.company("8001010000", entity_type="enskild_firma")
    await world.token(company)
    seeded = await self.seeded(world, company)
    await insert_posted_journal_entry(
      world.session, seeded, voucher_number=1, entry_date=date(2026, 3, 16), lines=(Line("2012", debit_amount=100), Line("1930", credit_amount=100))
    )
    await world.insert(
      "agi_declarations",
      company_id=UUID(company),
      user_id=world.user.id,
      period_year=2026,
      period_month=5,
      total_tax=3000,
      total_avgifter=2000,
      xml_content="<x/>",
      individuppgifter="[]",
    )
    answers(world, booked(1, "2026-06-12", -3000, "Avdragen skatt maj 2026"), booked(2, "2026-06-13", -2000, "Arbetsgivaravgift maj 2026"), saldo=0)
    await jobs.run_skattekonto_sync_cron()
    paid = await world.session.execute(text("SELECT tax_paid_at FROM agi_declarations WHERE company_id = :c"), {"c": company})
    assert paid.scalar_one() == datetime(2026, 6, 13, tzinfo=UTC)
    account = await world.session.execute(text("SELECT skattekonto_account FROM company_settings WHERE company_id = :c"), {"c": company})
    assert account.scalar_one() == "2012"

  async def test_an_expired_connection_tells_the_tokens_owner(self, world: World, emitted: list[Any]) -> None:
    await connected(world)
    world.skv.on(SALDO, answer({"message": "expired"}, 401))
    await jobs.run_skattekonto_sync_cron()
    [event] = emitted
    assert (event.type, event.payload.reason, event.payload.user_id) == ("skattekonto.connection.expired", "SESSION_EXPIRED", str(world.user.id))
