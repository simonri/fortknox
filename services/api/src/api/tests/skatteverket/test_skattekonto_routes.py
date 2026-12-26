"""Ports of src/extensions/general/skatteverket/__tests__/ skattekonto-company-read, skattekonto-ignore-route,
skattekonto-group-match-route, skattekonto-list-more-than-1000 and skattekonto-list-opening-balance.test.ts: the skattekonto page's
reads, the sync, matching and ignoring, on real rows and verifikat. The reconciliation's cover is handed in, as in the TS."""

from collections.abc import Callable
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.skatteverket import core_actions, skattekonto_ledger_guard, skattekonto_link, skattekonto_match, skattekonto_routes
from api.skatteverket.extension import skatteverket_extension
from api.skatteverket.skattekonto_sync import SkattekontoSyncResult
from api.tests.fixtures.pg import insert_company_member, insert_user, scalar
from api.tests.skatteverket.doors import Doors, make_request
from api.tests.skatteverket.skattekonto_books import SkattekontoBooks
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

ROWS = "/skattekonto/transaktioner"
IGNORE = f"{ROWS}/:id/ignore"
MATCH = f"{ROWS}/:id/match"
CANDIDATES = f"{ROWS}/:id/match-candidates"
GROUP = f"{ROWS}/group-match-candidates"


class TestCompanyRead:
  """The company's connection, not the caller's (#1673)."""

  @pytest.fixture(autouse=True)
  def synced(self, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The auth each sync ran on."""
    auths: list[Any] = []

    async def sync(_ctx: Any, auth: Any, **_: Any) -> dict[str, Any]:
      auths.append(auth)
      return SkattekontoSyncResult(1, 0, 0, Decimal("1234.5"), Decimal(0), "2026-08-18T12:00:00.000Z")

    monkeypatch.setattr(core_actions, "sync_skattekonto", sync)
    return auths

  @pytest_asyncio.fixture
  async def colleague(self, doors: Doors) -> UUID:
    user_id = await insert_user(doors.session)
    await insert_company_member(doors.session, UUID(doors.company_id), user_id, "member")
    snapshot = {"saldo": {"saldoSkatteverket": 1234.5, "saldoKronofogden": 0}, "fetchedAt": 1_700_000_000_000}
    await doors.world.put_extension_value(doors.company_id, "skattekonto_balance_snapshot", snapshot)
    await doors.world.put_extension_value(doors.company_id, "skattekonto_last_synced_at", "2026-08-18T06:00:00.000Z")
    return user_id

  async def disconnect(self, doors: Doors) -> None:
    await doors.session.execute(text("DELETE FROM skatteverket_tokens WHERE company_id = :c"), {"c": doors.company_id})

  async def flag(self, doors: Doors) -> None:
    await doors.session.execute(text("UPDATE skatteverket_tokens SET status = 'needs_reconsent' WHERE company_id = :c"), {"c": doors.company_id})

  async def test_one_member_connects_and_both_read_the_snapshot(self, doors: Doors, colleague: UUID) -> None:
    expected = {
      "data": {"saldoSkatteverket": 1234.5, "saldoKronofogden": 0},
      "fetchedAt": "2023-11-14T22:13:20.000Z",
      "lastSyncedAt": "2026-08-18T06:00:00.000Z",
    }
    assert await doors.call("GET", "/skattekonto/saldo") == (200, expected)
    assert await doors.call("GET", "/skattekonto/saldo", user_id=colleague) == (200, expected)

  async def test_both_members_connect_and_both_read(self, doors: Doors, colleague: UUID) -> None:
    await doors.world.token(doors.company_id, user_id=colleague)
    assert (await doors.call("GET", "/skattekonto/saldo"))[0] == 200
    assert (await doors.call("GET", "/skattekonto/saldo", user_id=colleague))[0] == 200

  async def test_no_member_has_connected(self, doors: Doors, colleague: UUID) -> None:
    await self.disconnect(doors)
    status, body = await doors.call("GET", "/skattekonto/saldo", user_id=colleague)
    assert (status, body["code"]) == (401, "NOT_CONNECTED")

  async def test_a_connection_needing_a_new_consent_keeps_its_stale_snapshot(self, doors: Doors, colleague: UUID) -> None:
    await self.flag(doors)
    status, body = await doors.call("GET", "/skattekonto/saldo", user_id=colleague)
    assert (status, body["data"]["saldoSkatteverket"]) == (200, 1234.5)

  async def test_connected_but_never_synced_answers_nulls(self, doors: Doors) -> None:
    assert await doors.call("GET", "/skattekonto/saldo") == (200, {"data": None, "fetchedAt": None, "lastSyncedAt": None})

  async def test_a_member_syncs_on_the_colleagues_token(self, doors: Doors, colleague: UUID, synced: list[Any]) -> None:
    status, body = await doors.call("POST", "/skattekonto/sync", user_id=colleague)
    assert (status, body["data"]["booked"]) == (200, 1)
    [auth] = synced
    assert (auth.mode, auth.user_id, auth.company_id) == ("user", doors.user_id, doors.company_id)

  async def test_when_both_connected_each_syncs_on_their_own_token(self, doors: Doors, colleague: UUID, synced: list[Any]) -> None:
    await doors.world.token(doors.company_id, user_id=colleague)
    await doors.call("POST", "/skattekonto/sync")
    await doors.call("POST", "/skattekonto/sync", user_id=colleague)
    assert [auth.user_id for auth in synced] == [doors.user_id, str(colleague)]

  async def test_nobody_connected_syncs_nothing(self, doors: Doors, colleague: UUID, synced: list[Any]) -> None:
    await self.disconnect(doors)
    status, body = await doors.call("POST", "/skattekonto/sync", user_id=colleague)
    assert (status, body["code"], synced) == (401, "NOT_CONNECTED", [])

  async def test_the_connection_of_a_member_who_left_serves_no_sync(self, doors: Doors, colleague: UUID, synced: list[Any]) -> None:
    await self.disconnect(doors)
    left = await insert_user(doors.session)
    await doors.world.token(doors.company_id, user_id=left)
    status, body = await doors.call("POST", "/skattekonto/sync", user_id=colleague)
    assert (status, body["code"], synced) == (401, "NOT_CONNECTED", [])

  async def test_only_dead_rows_ask_for_a_reconnect(self, doors: Doors, colleague: UUID, synced: list[Any]) -> None:
    await self.flag(doors)
    status, body = await doors.call("POST", "/skattekonto/sync", user_id=colleague)
    assert (status, body["code"], synced) == (401, "SESSION_EXPIRED", [])


async def list_rows(doors: Doors, **query: str) -> dict[str, Any]:
  status, body = await doors.call("GET", ROWS, query=query)
  assert status == 200, body
  return body["data"]


class TestList:
  async def test_counts_every_row_past_1000(self, books: SkattekontoBooks) -> None:
    await books.session.execute(
      text("""
        INSERT INTO skattekonto_transactions (company_id, dedup_key, transaktionsdatum, transaktionstext, belopp_skatteverket, status, is_ignored)
        SELECT :c, 'row-' || i, '2026-09-12', 'Debiterad preliminärskatt', -1000, 'booked', true FROM generate_series(1, 1001) i
      """),
      {"c": books.seeded.company_id},
    )
    data = await list_rows(books.doors, include_ignored="1")
    assert data["ignored_count"] == 1001
    ids = [row["id"] for row in data["ignored"]]
    assert ids == sorted(ids)

  async def test_reports_the_date_of_the_latest_ib_and_still_lists_every_row(self, books: SkattekontoBooks) -> None:
    carried, still_open = await books.row(12, on="2025-12-26"), await books.row(12, on="2026-11-03")
    await books.verifikat(("1630", 5000, 0), ("2099", 0, 5000), on="2026-01-01", source_type="opening_balance")
    data = await list_rows(books.doors)
    assert data["opening_balance_date"] == "2026-01-01"
    assert data["skattekonto_account"] == "1630"
    assert [row["id"] for row in data["booked"]] == [still_open, carried]

  async def test_reports_null_without_an_ib(self, books: SkattekontoBooks) -> None:
    await books.row(12, on="2026-11-03")
    assert (await list_rows(books.doors))["opening_balance_date"] is None

  async def test_reads_no_ib_without_a_carried_out_row(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*_: Any, **__: Any) -> str:
      raise AssertionError("read")

    monkeypatch.setattr(skattekonto_routes, "_opening_balance_date", never)
    assert (await list_rows(books.doors))["opening_balance_date"] is None

  async def test_an_unreadable_ib_shows_every_row_as_work(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    async def unreadable(*_: Any, **__: Any) -> str:
      raise RuntimeError("timeout")

    monkeypatch.setattr(skattekonto_routes, "read_skattekonto_opening_date", unreadable)
    await books.row(12)
    data = await list_rows(books.doors)
    assert (data["opening_balance_date"], len(data["booked"])) == (None, 1)

  async def test_sorts_the_rows_into_the_pages_buckets(self, books: SkattekontoBooks) -> None:
    booked = await books.row(12)
    overdue = await books.row(-900, on="2026-01-12", status="upcoming", forfallodatum=date(2026, 1, 12))
    upcoming = await books.row(-900, on="2099-01-12", status="upcoming", forfallodatum=date(2099, 1, 12))
    await books.row(7, is_ignored=True)
    data = await list_rows(books.doors)
    assert [[row["id"] for row in data[bucket]] for bucket in ("booked", "overdue", "upcoming")] == [[booked], [overdue], [upcoming]]
    assert data["ignored_count"] == 1
    assert "ignored" not in data

  async def test_from_leaves_out_older_rows(self, books: SkattekontoBooks) -> None:
    await books.row(12, on="2026-03-31")
    kept = await books.row(12, on="2026-04-01")
    assert [row["id"] for row in (await list_rows(books.doors, **{"from": "2026-04-01"}))["booked"]] == [kept]

  async def test_an_open_row_carries_its_match_and_what_bokfor_would_do(self, books: SkattekontoBooks) -> None:
    await books.row(12)
    entry_id = await books.verifikat(("1630", 12, 0), ("8314", 0, 12), description="Ränta april")
    [row] = (await list_rows(books.doors))["booked"]
    assert row["match_suggestion"] == {
      "journal_entry_id": entry_id,
      "voucher_number": 1,
      "voucher_series": "B",
      "entry_date": "2026-04-04",
      "description": "Ränta april",
      "status": "posted",
      "matched_amount": 12,
      "matched_side": "debit",
      "matched_via_agi_period": False,
      "matched_via_entry_total": False,
    }
    assert (row["booking_suggestion"]["account"], row["belopp_skatteverket"]) == ("8314", 12)

  async def test_two_refunds_are_never_both_shown_clearing_one_receivable(self, books: SkattekontoBooks) -> None:
    await books.verifikat(("1650", "4749.90", 0), ("2650", 0, "4749.90"), on="2026-06-30")
    await books.row(4750, "Moms juli 2026", on="2026-08-26")
    await books.row(4750, "Moms juli 2026", on="2026-08-26")
    first, second = [row["booking_suggestion"] for row in (await list_rows(books.doors))["booked"]]
    assert (first["account"], first["ore_rounding"]) == ("1650", 0.1)
    assert (second["account"], "ore_rounding" in second) == ("2650", False)


class TestIgnore:
  """A row mirrors Skatteverket's: ignored, never deleted, and always possible to bring back."""

  async def ignored(self, books: SkattekontoBooks, row_id: str) -> bool:
    return await scalar(books.session, "SELECT is_ignored FROM skattekonto_transactions WHERE id = CAST(:id AS uuid)", id=row_id)

  async def test_returns_400_without_a_transaction_id(self, doors: Doors) -> None:
    assert await doors.raw_call("PATCH", IGNORE, b'{"is_ignored": true}', with_id=False) == (400, {"error": "Saknar transaktions-id"})

  async def test_rejects_invalid_json(self, doors: Doors) -> None:
    assert (await doors.raw_call("PATCH", IGNORE, b"not json{"))[0] == 400

  async def test_rejects_a_non_boolean(self, doors: Doors) -> None:
    status, body = await doors.call("PATCH", f"{ROWS}/{uuid4()}/ignore", {"is_ignored": "yes"}, route=IGNORE)
    assert (status, body["error"]) == (400, "is_ignored måste vara true eller false")

  async def test_returns_404_for_another_companys_row(self, books: SkattekontoBooks) -> None:
    other = await books.doors.world.company("5560000019")
    row_id = await books.doors.world.insert(
      "skattekonto_transactions",
      company_id=UUID(other),
      dedup_key="x",
      transaktionsdatum=date(2026, 4, 4),
      transaktionstext="x",
      belopp_skatteverket=1,
      status="booked",
    )
    assert (await books.doors.call("PATCH", f"{ROWS}/{row_id}/ignore", {"is_ignored": True}, route=IGNORE))[0] == 404
    assert not await self.ignored(books, row_id)

  async def test_refuses_to_ignore_a_booked_row(self, books: SkattekontoBooks) -> None:
    entry_id = await books.verifikat(("1630", 12, 0), ("8314", 0, 12))
    row_id = await books.row(12, journal_entry_id=UUID(entry_id))
    assert (await books.doors.call("PATCH", f"{ROWS}/{row_id}/ignore", {"is_ignored": True}, route=IGNORE))[0] == 409
    assert not await self.ignored(books, row_id)

  async def test_ignores_an_unbooked_row_and_drops_its_proposal(self, books: SkattekontoBooks) -> None:
    entry_id = await books.verifikat(("1630", 12, 0), ("8314", 0, 12))
    row_id = await books.row(12, suggested_journal_entry_id=UUID(entry_id))
    answer = await books.doors.call("PATCH", f"{ROWS}/{row_id}/ignore", {"is_ignored": True}, route=IGNORE)
    assert answer == (200, {"data": {"ok": True, "is_ignored": True}})
    assert await self.ignored(books, row_id)
    sql = "SELECT suggested_journal_entry_id FROM skattekonto_transactions WHERE id = CAST(:id AS uuid)"
    assert await scalar(books.session, sql, id=row_id) is None

  async def test_returns_409_when_a_concurrent_booking_wins_the_race(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    entry_id = await books.verifikat(("1630", 12, 0), ("8314", 0, 12))
    row_id = await books.row(12)
    read = skattekonto_link._read_rows

    async def then_booked(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
      rows = await read(*args, **kwargs)
      await books.session.execute(
        text("UPDATE skattekonto_transactions SET journal_entry_id = CAST(:e AS uuid) WHERE id = CAST(:id AS uuid)"), {"e": entry_id, "id": row_id}
      )
      return rows

    monkeypatch.setattr(skattekonto_link, "_read_rows", then_booked)
    assert (await books.doors.call("PATCH", f"{ROWS}/{row_id}/ignore", {"is_ignored": True}, route=IGNORE))[0] == 409
    assert not await self.ignored(books, row_id)

  async def test_restores_a_row(self, books: SkattekontoBooks) -> None:
    row_id = await books.row(12, is_ignored=True)
    answer = await books.doors.call("PATCH", f"{ROWS}/{row_id}/ignore", {"is_ignored": False}, route=IGNORE)
    assert answer == (200, {"data": {"ok": True, "is_ignored": False}})
    assert not await self.ignored(books, row_id)


type Bridge = Callable[..., None]


@pytest.fixture
def bridge(monkeypatch: pytest.MonkeyPatch) -> Bridge:
  """Hand in the reconciliation's cover: these rows are inside an unlinked year-end verifikat on 1630. An error fails the read."""

  def cover_for(*ids: str, error: Exception | None = None) -> None:
    entry = {
      "journal_entry_id": "je-year-end",
      "voucher_number": 1,
      "voucher_series": "B",
      "entry_date": "2026-12-31",
      "description": "Skattekonto 2026",
      "status": "posted",
      "open_amount": Decimal("37887.25"),
    }
    cover = {
      "account_number": "1630",
      "through_date": "2026-12-31",
      "kind": "ledger_agrees",
      "event_ids": list(ids),
      "event_count": len(ids),
      "event_total": Decimal(600),
      "entries": [entry],
    }

    async def status(*_: Any, **__: Any) -> Any:
      if error:
        raise error
      return type("Status", (), {"ledger_read_failed": False, "cover": cover, "planned_holds": {}, "status": {"account_number": "1630"}})()

    monkeypatch.setattr(skattekonto_ledger_guard, "get_skattekonto_reconciliation_status", status)

  return cover_for


class TestGroupMatchCandidates:
  async def ask(self, books: SkattekontoBooks, *ids: str) -> tuple[int, Any]:
    return await books.doors.call("POST", GROUP, {"transaction_ids": list(ids)})

  async def test_needs_a_company_context(self) -> None:
    """The TS answered 500 itself; the dispatcher always hands a context here."""
    route = next(route for route in skatteverket_extension.api_routes or [] if route.path == GROUP)
    with pytest.raises(RuntimeError, match="company context"):
      await route.handler(make_request("POST", GROUP, {"transaction_ids": [str(uuid4()), str(uuid4())]}), None)

  async def test_rejects_invalid_json(self, doors: Doors) -> None:
    assert await doors.raw_call("POST", GROUP, b"not json{") == (400, {"error": "Ogiltig JSON i förfrågan."})

  @pytest.mark.parametrize(
    "body",
    [
      pytest.param({}, id="missing transaction_ids"),
      pytest.param({"transaction_ids": [str(uuid4())]}, id="one id"),
      pytest.param({"transaction_ids": [str(uuid4()) for _ in range(51)]}, id="more than 50 ids"),
      pytest.param({"transaction_ids": [1, 2]}, id="non-string ids"),
      pytest.param({"transaction_ids": ["a", "b"]}, id="ids that are not uuids"),
    ],
  )
  async def test_rejects(self, doors: Doors, body: dict[str, Any]) -> None:
    status, answer = await doors.call("POST", GROUP, body)
    assert (status, answer["error"]) == (400, "Ogiltiga parametrar: transaction_ids måste vara en lista med 2-50 transaktions-id.")

  async def test_returns_404_when_a_row_does_not_exist(self, books: SkattekontoBooks) -> None:
    status, body = await self.ask(books, await books.row(1000), str(uuid4()))
    assert (status, body["code"]) == (404, "TRANSACTION_NOT_FOUND")

  async def test_returns_409_when_a_row_is_already_linked(self, books: SkattekontoBooks) -> None:
    entry_id = await books.verifikat(("8423", 400, 0), ("1630", 0, 400))
    status, body = await self.ask(books, await books.row(1000), await books.row(-400, journal_entry_id=UUID(entry_id)))
    assert (status, body["code"]) == (409, "ALREADY_BOOKED")

  async def test_returns_409_when_a_row_is_ignored(self, books: SkattekontoBooks) -> None:
    status, body = await self.ask(books, await books.row(1000), await books.row(-400, is_ignored=True))
    assert (status, body["code"]) == (409, "ROW_IGNORED")

  async def test_returns_422_when_a_row_is_still_kommande(self, books: SkattekontoBooks) -> None:
    status, body = await self.ask(books, await books.row(1000), await books.row(-400, status="upcoming"))
    assert (status, body["code"]) == (422, "INVALID_CANDIDATE")

  async def test_returns_500_when_the_ledger_read_fails(self, books: SkattekontoBooks, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(*_: Any, **__: Any) -> Any:
      raise RuntimeError("timeout")

    monkeypatch.setattr(skattekonto_match, "fetch_entry_lines", fails)
    assert (await self.ask(books, await books.row(1000), await books.row(-400)))[0] == 500

  async def test_lists_the_voucher_the_selected_rows_settle_together(self, books: SkattekontoBooks) -> None:
    rows = await books.row(1000), await books.row(-400, "Korrigerad intäktsränta", on="2026-03-28")
    entry_id = await books.verifikat(("1630", 600, 0), ("8314", 0, 600), number=40)
    await books.verifikat(("1630", 1000, 0), ("8314", 0, 1000))
    status, body = await self.ask(books, *rows)
    [candidate] = body["data"]["candidates"]
    expected = {"journal_entry_id": entry_id, "voucher_number": 40, "matched_amount": 600, "matched_side": "debit"}
    assert (status, candidate | expected) == (200, candidate)
    assert "ledger_cover" not in body["data"]

  async def test_says_when_a_summarised_verifikat_holds_every_ticked_row(self, books: SkattekontoBooks, bridge: Bridge) -> None:
    rows = await books.row(1000), await books.row(-400)
    bridge(*rows, "another-row")
    status, body = await self.ask(books, *rows)
    assert (status, body["data"]["candidates"]) == (200, [])
    cover = body["data"]["ledger_cover"]
    assert (cover["through_date"], cover["kind"], cover["event_count"], cover["entry_count"]) == ("2026-12-31", "ledger_agrees", 3, 1)
    assert (cover["entries"][0]["journal_entry_id"], cover["entries"][0]["open_amount"]) == ("je-year-end", 37887.25)

  async def test_says_nothing_when_the_cover_misses_a_row_or_cannot_be_read(self, books: SkattekontoBooks, bridge: Bridge) -> None:
    rows = await books.row(1000), await books.row(-400)
    bridge(rows[0])
    assert await self.ask(books, *rows) == (200, {"data": {"candidates": []}})
    bridge(*rows, error=RuntimeError("timeout"))
    assert await self.ask(books, *rows) == (200, {"data": {"candidates": []}})


class TestMatchCandidates:
  async def ask(self, books: SkattekontoBooks, row_id: str) -> tuple[int, Any]:
    return await books.doors.call("GET", f"{ROWS}/{row_id}/match-candidates", route=CANDIDATES)

  async def test_a_row_with_no_candidate_and_no_cover(self, books: SkattekontoBooks) -> None:
    assert await self.ask(books, await books.row(-8000)) == (200, {"data": {"candidates": []}})

  async def test_a_row_a_summarised_verifikat_holds_carries_the_cover(self, books: SkattekontoBooks, bridge: Bridge) -> None:
    row_id = await books.row(-8000)
    bridge(row_id, "another-row")
    status, body = await self.ask(books, row_id)
    assert (status, body["data"]["candidates"], body["data"]["ledger_cover"]["event_count"]) == (200, [], 2)

  async def test_a_missing_row_and_a_linked_one(self, books: SkattekontoBooks) -> None:
    entry_id = await books.verifikat(("1630", 12, 0), ("8314", 0, 12))
    assert (await self.ask(books, str(uuid4())))[0] == 404
    assert (await self.ask(books, await books.row(12, journal_entry_id=UUID(entry_id))))[0] == 409

  async def test_offers_a_verifikat_that_settles_the_row_with_its_neighbour_and_links_both(self, books: SkattekontoBooks) -> None:
    """Avdragen skatt and arbetsgivaravgift posted a day apart against one verifikat (crm#128, crm#1147)."""
    tax, fee = await books.row(-3000, "Avdragen skatt", on="2026-04-12"), await books.row(-2100, "Arbetsgivaravgift", on="2026-04-13")
    entry_id = await books.verifikat(("2710", 3000, 0), ("2731", 2100, 0), ("1630", 0, 5100), on="2026-04-12")
    [candidate] = (await self.ask(books, tax))[1]["data"]["candidates"]
    assert (candidate["journal_entry_id"], candidate["combined_total"]) == (entry_id, 5100)
    companion = {"id": fee, "transaktionsdatum": "2026-04-13", "transaktionstext": "Arbetsgivaravgift", "belopp_skatteverket": -2100}
    assert candidate["combined_with"] == [companion]
    body = {"journal_entry_id": entry_id, "also_transaction_ids": [fee]}
    assert await books.doors.call("POST", f"{ROWS}/{tax}/match", body, route=MATCH) == (200, {"data": {"ok": True}})
    assert [await books.linked(row_id) for row_id in (tax, fee)] == [entry_id, entry_id]

  async def test_never_offers_a_fully_linked_voucher_for_the_next_months_identical_rows(self, books: SkattekontoBooks) -> None:
    """With them the sum is one of the voucher's lines, and it has nothing left for them."""
    entry_id = await books.verifikat(("2710", 5100, 0), ("1630", 0, 10200), ("1630", 5100, 0), on="2026-04-12")
    for belopp in (-3000, -2100):
      await books.row(belopp, on="2026-04-12", journal_entry_id=UUID(entry_id))
    row_id = await books.row(-3000, on="2026-04-20")
    await books.row(-2100, on="2026-04-20")
    assert (await self.ask(books, row_id))[1]["data"]["candidates"] == []


class TestMatch:
  @pytest.mark.parametrize(
    ("body", "error"),
    [
      ({}, "Saknar journal_entry_id"),
      ({"journal_entry_id": 7}, "Saknar journal_entry_id"),
      ({"journal_entry_id": "x", "also_transaction_ids": "y"}, "also_transaction_ids måste vara en lista med högst 49 transaktions-id."),
      ({"journal_entry_id": "x", "also_transaction_ids": ["y"] * 50}, "also_transaction_ids måste vara en lista med högst 49 transaktions-id."),
      ({"journal_entry_id": "x", "also_transaction_ids": [""]}, "also_transaction_ids måste vara en lista med högst 49 transaktions-id."),
    ],
  )
  async def test_rejects(self, doors: Doors, body: dict[str, Any], error: str) -> None:
    assert await doors.call("POST", f"{ROWS}/{uuid4()}/match", body, route=MATCH) == (400, {"error": error})

  async def test_refusals(self, books: SkattekontoBooks) -> None:
    settled = await books.verifikat(("1630", 12, 0), ("8314", 0, 12))
    other = await books.verifikat(("1630", 99, 0), ("8314", 0, 99))
    linked = await books.row(12, journal_entry_id=UUID(settled))
    row_id, ignored = await books.row(12), await books.row(12, is_ignored=True)

    async def refusal(row: str, entry: str, also: list[str] | None = None) -> tuple[int, str]:
      body = {"journal_entry_id": entry} | ({"also_transaction_ids": also} if also else {})
      status, answer = await books.doors.call("POST", f"{ROWS}/{row}/match", body, route=MATCH)
      return status, answer["code"]

    assert await refusal(str(uuid4()), settled) == (404, "TRANSACTION_NOT_FOUND")
    assert await refusal(linked, settled) == (409, "ALREADY_BOOKED")
    assert await refusal(ignored, settled) == (409, "ROW_IGNORED")
    assert await refusal(row_id, str(uuid4())) == (404, "ENTRY_NOT_FOUND")
    assert await refusal(row_id, settled) == (409, "ENTRY_ALREADY_LINKED")
    assert await refusal(row_id, other) == (422, "INVALID_CANDIDATE")
    assert await refusal(row_id, other, [ignored]) == (409, "ROW_IGNORED")
    assert await books.linked(row_id) is None

  async def test_links_the_row(self, books: SkattekontoBooks) -> None:
    entry_id, row_id = await books.verifikat(("1630", 12, 0), ("8314", 0, 12)), await books.row(12)
    assert (await books.doors.call("POST", f"{ROWS}/{row_id}/match", {"journal_entry_id": entry_id}, route=MATCH))[0] == 200
    assert await books.linked(row_id) == entry_id
