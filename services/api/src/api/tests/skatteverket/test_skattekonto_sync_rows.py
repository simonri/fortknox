"""Ports of src/extensions/general/skatteverket/__tests__/skattekonto-sync-invalid-rows.test.ts, skattekonto-sync-many-rows.test.ts,
skattekonto-sync-repeated-key.test.ts, skattekonto-sync-takeover.test.ts (the file rows) and skattekonto-mappers.test.ts: the rows a sync
stores, keeps and takes over."""

import json
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.skatteverket import skattekonto_sync
from api.skatteverket.skattekonto_dedup import compute_dedup_key
from api.skatteverket.skattekonto_sync import SKATTEKONTO_SKIPPED_ROWS_KEY
from api.tests.banking.ingest_world import failing_statement, statements
from api.tests.skatteverket.skattekonto_books import SkattekontoBooks
from api.tests.skatteverket.syncing import SALDO, TRANSAKTIONER, Syncing, booked, upcoming, without
from api.tests.skatteverket.world import answer

pytestmark = pytest.mark.asyncio

SKIPPED = "skipped transaktioner rows missing required fields"
REPEATED = "skattekonto response repeated a transaction, one row kept per key"
STORED_ROWS = "SELECT dedup_key, status FROM skattekonto_transactions"

AVGIFT = booked(9001, "2026-07-13", -15710, "Arbetsgivaravgift juni 2026")
INBETALNING = booked(9002, "2026-07-14", 20000, "Inbetalning bokförd 260714")
MOMS = upcoming("2026-09-12", -8400, "Moms augusti 2026")

NO_AMOUNT = {**without(booked(9003, "2026-07-15", 0, "Överföring till Kronofogden"), "beloppSkatteverket"), "beloppKronofogden": -500}
"""The shape Skatteverket was seen to answer: a booked row without its amount."""

NULL_AMOUNT = {**upcoming("2026-09-12", 0, "Preliminär debitering"), "beloppSkatteverket": None}


def trace_of(*entries: tuple[str, dict[str, Any]], at: str = "2026-08-01T00:00:00.000Z") -> dict[str, Any]:
  """The trace an earlier sync left."""
  rows = [{"status": status, "missing": ["beloppSkatteverket"], "row": row, "firstSeenAt": at, "lastSeenAt": at} for status, row in entries]
  return {"updatedAt": at, "rows": rows}


class TestRowsMissingRequiredFields:
  async def test_skips_unusable_rows_stores_the_rest_and_reports_the_count(self, syncing: Syncing) -> None:
    syncing.answers(AVGIFT, NO_AMOUNT, INBETALNING, kommande=(MOMS, NULL_AMOUNT))
    result = await syncing.sync()
    assert (result.booked, result.upcoming, result.skipped) == (2, 1, 2)
    assert [(row["dedup_key"], row["belopp_skatteverket"]) for row in await syncing.rows()] == [
      ("id:9001", -15710),
      ("id:9002", 20000),
      (compute_dedup_key(MOMS), -8400),
    ]

    # The log carries no text and no amounts; the raw rows are kept in the company's own extension_data.
    [warning] = syncing.warnings(SKIPPED)
    assert (warning["companyId"], warning["skipped"], warning["traceTruncated"]) == (syncing.company_id, 2, False)
    assert warning["rows"] == [
      {"status": "booked", "missing": ["beloppSkatteverket"], "transaktionsidentitet": 9003, "transaktionsdatum": "2026-07-15"},
      {"status": "upcoming", "missing": ["beloppSkatteverket"], "transaktionsidentitet": None, "transaktionsdatum": "2026-09-12"},
    ]
    logged = json.dumps(syncing.records, ensure_ascii=False, default=str)
    assert "Överföring till Kronofogden" not in logged
    assert "Preliminär debitering" not in logged

    [trace] = syncing.traces
    assert [(entry["status"], entry["missing"], entry["row"]) for entry in trace["rows"]] == [
      ("booked", ["beloppSkatteverket"], NO_AMOUNT),
      ("upcoming", ["beloppSkatteverket"], NULL_AMOUNT),
    ]

  async def test_keeps_aged_out_entries_and_drops_those_whose_id_resolved(self, syncing: Syncing) -> None:
    """9003 now comes complete; the row without an id has left Skatteverket's window, and the trace is its only record."""
    await syncing.world.put_extension_value(syncing.company_id, SKATTEKONTO_SKIPPED_ROWS_KEY, trace_of(("booked", NO_AMOUNT), ("upcoming", NULL_AMOUNT)))
    syncing.answers({**NO_AMOUNT, "beloppSkatteverket": -500})
    assert (await syncing.sync()).skipped == 0
    # 9003 keeps its entry until its row is stored, then leaves.
    before, after = syncing.traces
    assert len(before["rows"]) == 2
    [entry] = after["rows"]
    assert (entry["status"], entry["firstSeenAt"], entry["row"]) == ("upcoming", "2026-08-01T00:00:00.000Z", NULL_AMOUNT)
    assert await syncing.value(SKATTEKONTO_SKIPPED_ROWS_KEY) == after

  async def test_a_row_skipped_again_keeps_when_it_was_first_seen(self, syncing: Syncing) -> None:
    await syncing.world.put_extension_value(syncing.company_id, SKATTEKONTO_SKIPPED_ROWS_KEY, trace_of(("booked", NO_AMOUNT)))
    syncing.answers(NO_AMOUNT)
    await syncing.sync()
    [entry] = syncing.traces[-1]["rows"]
    assert entry["firstSeenAt"] == "2026-08-01T00:00:00.000Z"
    assert entry["lastSeenAt"] > entry["firstSeenAt"]

  async def test_reports_the_full_count_and_flags_truncation_past_the_cap(self, syncing: Syncing) -> None:
    syncing.answers(*(without(booked(20000 + n, "2026-07-01", 0, f"Rad {n}"), "beloppSkatteverket") for n in range(60)))
    assert (await syncing.sync()).skipped == 60
    trace = syncing.traces[0]
    assert (len(trace["rows"]), trace["truncated"]) == (50, True)
    [warning] = syncing.warnings(SKIPPED)
    assert (warning["skipped"], warning["traceTruncated"]) == (60, True)

  async def test_skips_rows_without_a_date_or_a_text(self, syncing: Syncing) -> None:
    syncing.answers(
      {**without(AVGIFT, "transaktionsdatum"), "transaktionsidentitet": 9010}, {**INBETALNING, "transaktionsidentitet": 9011, "transaktionstext": ""}, AVGIFT
    )
    result = await syncing.sync()
    assert (result.booked, result.skipped) == (1, 2)
    assert set(await syncing.ids()) == {"id:9001"}
    assert [entry["missing"] for entry in syncing.traces[0]["rows"]] == [["transaktionsdatum"], ["transaktionstext"]]

  async def test_stores_nothing_when_every_row_is_unusable(self, syncing: Syncing) -> None:
    syncing.answers(NO_AMOUNT, kommande=(NULL_AMOUNT,))
    result = await syncing.sync()
    assert (result.booked, result.upcoming, result.skipped) == (0, 0, 2)
    assert await syncing.rows() == []

  async def test_a_valid_payload_warns_of_nothing_and_clears_the_trace(self, syncing: Syncing) -> None:
    syncing.answers(AVGIFT, kommande=(MOMS,))
    assert (await syncing.sync()).skipped == 0
    assert [r for r in syncing.records if r["level"] == "warn"] == []
    assert len(await syncing.rows()) == 2
    [trace] = syncing.traces
    assert trace["rows"] == []


class TestManyRows:
  """The TS read the stored rows back in URL-sized slices; one statement reads them here, and what the slices protected must hold."""

  COUNT = 450
  FORECAST = upcoming("2026-12-12", -2100, "Debiterad preliminärskatt")

  def window(self) -> list[dict[str, Any]]:
    return [booked(1_000_000_000 + n, f"2026-{1 + n % 10:02}-{1 + n % 28:02}", 1000 + n, f"Inbetalning bokförd {n}") for n in range(1, self.COUNT + 1)]

  async def test_leaves_the_row_a_file_stored_as_booked_alone(self, syncing: Syncing) -> None:
    syncing.answers(*self.window())
    await syncing.sync()
    ids = await syncing.ids()
    assert len(ids) == self.COUNT
    file_row = await syncing.stored(str(uuid4()), self.FORECAST, compute_dedup_key(self.FORECAST))

    syncing.answers(*self.window(), kommande=(self.FORECAST,))
    assert (await syncing.sync()).booked == self.COUNT
    assert await syncing.ids() == {**ids, compute_dedup_key(self.FORECAST): file_row}
    [kept] = [row for row in await syncing.rows() if str(row["id"]) == file_row]
    assert (kept["status"], kept["source"]) == ("booked", "file_import")
    assert syncing.announced == []

  async def test_fails_storing_nothing_when_the_stored_rows_cannot_be_read(self, syncing: Syncing) -> None:
    syncing.answers(*self.window()[:3], kommande=(self.FORECAST,))
    async with failing_statement(syncing.session, STORED_ROWS, "canceling statement due to statement timeout"):
      with pytest.raises(RuntimeError, match="Kunde inte läsa sparade skattekonto-transaktioner: canceling statement"):
        await syncing.sync()
    assert await syncing.rows() == []
    assert syncing.doors.emit.events == []

  async def test_a_failed_sync_keeps_the_only_record_of_a_now_complete_row(self, syncing: Syncing) -> None:
    [complete] = self.window()[:1]
    await syncing.world.put_extension_value(syncing.company_id, SKATTEKONTO_SKIPPED_ROWS_KEY, trace_of(("booked", {**complete, "beloppSkatteverket": None})))
    syncing.answers(complete)
    async with failing_statement(syncing.session, STORED_ROWS):
      with pytest.raises(RuntimeError, match="Kunde inte läsa sparade skattekonto-transaktioner"):
        await syncing.sync()
    [entry] = (await syncing.value(SKATTEKONTO_SKIPPED_ROWS_KEY))["rows"]
    assert entry["row"]["transaktionsidentitet"] == complete["transaktionsidentitet"]
    assert await syncing.rows() == []


class TestRepeatedKey:
  """Postgres refuses an upsert that proposes one key twice, so each key may reach it once."""

  SKATT = booked(4711, "2026-11-12", -10500, "Avdragen skatt okt 2026")

  @staticmethod
  def dropped(status: str) -> list[dict[str, Any]]:
    """The row left out, without its text or amounts."""
    return [{"transaktionsidentitet": 4711, "transaktionsdatum": "2026-11-12", "droppedStatus": status, "keptStatus": "booked", "amountDiffers": True}]

  async def test_a_transaction_both_booked_and_upcoming_is_stored_as_the_booked_row(self, syncing: Syncing) -> None:
    syncing.answers(self.SKATT, kommande=({**self.SKATT, "forfallodatum": "2026-11-12", "beloppSkatteverket": -10450},))
    result = await syncing.sync()
    assert (result.booked, result.upcoming) == (1, 0)
    [row] = await syncing.rows()
    assert (row["dedup_key"], row["status"], row["belopp_skatteverket"]) == ("id:4711", "booked", -10500)
    [warning] = syncing.warnings(REPEATED)
    assert (warning["companyId"], warning["rows"]) == (syncing.company_id, self.dropped("upcoming"))
    assert syncing.announced == []

  async def test_two_identical_upcoming_rows_are_stored_and_announced_once(self, syncing: Syncing) -> None:
    forecast = upcoming("2026-12-14", -2100, "Debiterad preliminärskatt")
    syncing.answers(kommande=(forecast, dict(forecast)))
    await syncing.sync()
    [row] = await syncing.rows()
    assert (row["dedup_key"], row["status"]) == (compute_dedup_key(forecast), "upcoming")
    [announced] = syncing.announced
    assert (announced.forfallodatum, announced.belopp_skatteverket) == ("2026-12-14", Decimal(-2100))

  async def test_keeps_the_first_of_two_booked_rows_with_the_same_id(self, syncing: Syncing, monkeypatch: pytest.MonkeyPatch) -> None:
    settled: list[Any] = []
    settle = skattekonto_sync.settle_agi_tax_payments

    async def spy(session: Any, company_id: Any, rows: Any, saldo: Any) -> Any:
      settled.append(rows)
      return await settle(session, company_id, rows, saldo)

    monkeypatch.setattr(skattekonto_sync, "settle_agi_tax_payments", spy)
    syncing.answers(self.SKATT, {**self.SKATT, "beloppSkatteverket": -10600})
    await syncing.sync()
    [row] = await syncing.rows()
    assert (row["dedup_key"], row["status"], row["belopp_skatteverket"]) == ("id:4711", "booked", -10500)
    assert syncing.warnings(REPEATED)[0]["rows"] == self.dropped("booked")
    # The AGI settlement sees it once too: a repeated draw would not match the declaration.
    assert [[(r["dedup_key"], r["belopp_skatteverket"]) for r in rows] for rows in settled] == [[("id:4711", -10500)]]

  async def test_takes_over_one_file_row_per_transaction_when_an_id_is_repeated(self, syncing: Syncing) -> None:
    """The repeat must not use up the second file row, or 4712 would be stored beside it."""
    first, second = booked(4711, "2026-11-12", 5000, "Inbetalning bokförd 261112"), booked(4712, "2026-11-12", 5000, "Inbetalning bokförd 261112")
    file_a = await syncing.stored("aaaaaaaa-0000-4000-8000-000000000001", first, "h:first")
    file_b = await syncing.stored("bbbbbbbb-0000-4000-8000-000000000001", first, "h:second")
    syncing.answers(first, dict(first), second)
    await syncing.sync()
    assert await syncing.ids() == {"id:4711": file_a, "id:4712": file_b}


class TestTakeover:
  """A statement file's rows carry no id. Connecting the API after an import must adopt them, not double them."""

  FILE_KEY = compute_dedup_key({**AVGIFT, "transaktionsidentitet": None})

  async def test_adopts_the_matching_row_in_place_with_its_link(self, syncing: Syncing, books: SkattekontoBooks) -> None:
    entry = await books.verifikat(("2731", 15710, 0), ("1630", 0, 15710), on="2026-07-13")
    file_row = await syncing.stored(str(uuid4()), AVGIFT, self.FILE_KEY, journal_entry_id=UUID(entry))
    syncing.answers(AVGIFT)
    await syncing.sync()
    [row] = await syncing.rows()
    assert (str(row["id"]), row["dedup_key"], row["transaktionsidentitet"], row["source"]) == (file_row, "id:9001", 9001, "api")
    assert str(row["journal_entry_id"]) == entry

  async def test_prefers_the_booked_candidate_even_when_it_is_last(self, syncing: Syncing) -> None:
    for letter in ("a", "b"):
      await syncing.stored(f"{letter * 8}-0000-4000-8000-000000000001", AVGIFT, f"h:stale {letter}", status="upcoming")
    file_row = await syncing.stored("cccccccc-0000-4000-8000-000000000001", AVGIFT, "h:booked")
    syncing.answers(AVGIFT)
    await syncing.sync()
    assert (await syncing.ids())["id:9001"] == file_row

  async def test_looks_for_no_candidates_when_the_ids_are_stored(self, syncing: Syncing) -> None:
    syncing.answers(AVGIFT)
    async with statements(syncing.session) as first:
      await syncing.sync()
    stored = await syncing.ids()
    async with statements(syncing.session) as second:
      await syncing.sync()
    assert [any("LIKE 'h:%'" in statement for statement in sent) for sent in (first, second)] == [True, False]
    assert await syncing.ids() == stored

  async def test_never_flips_a_booked_row_back_to_upcoming(self, syncing: Syncing) -> None:
    file_row = await syncing.stored(str(uuid4()), AVGIFT, self.FILE_KEY)
    syncing.answers(kommande=({**AVGIFT, "transaktionsidentitet": None, "forfallodatum": "2026-07-14"},))
    await syncing.sync()
    [row] = await syncing.rows()
    assert (str(row["id"]), row["status"], row["forfallodatum"]) == (file_row, "booked", None)
    assert syncing.announced == []


class TestSkatteverketsExamplePayloads:
  """Skatteverket's official Skattekonto v2.1.0 example answers."""

  HEAD = {"nastaAvstamningsdatum": "2019-06-01", "senastUppdaterad": "2019-05-06T03:04:05Z", "ocrNummer": "1948040320946"}
  SALDO = {**HEAD, "informationstext": [], "saldoSkatteverket": -14487, "saldoKronofogden": -145409, "rantaSkatteverket": -12, "rantaKronofogden": -10}

  async def test_the_saldo_is_answered_and_kept_whole(self, syncing: Syncing) -> None:
    syncing.world.skv.on(SALDO, answer(self.SALDO))
    result = await syncing.sync()
    assert (result.saldo_skatteverket, result.saldo_kronofogden) == (-14487, -145409)
    assert (await syncing.value("skattekonto_balance_snapshot"))["saldo"] == self.SALDO

  async def test_the_transactions_are_stored(self, syncing: Syncing) -> None:
    def tidigare(skv_id: int, interest_from: str, words: str, amount: int) -> dict[str, Any]:
      return without({**booked(skv_id, "2019-04-16", amount, words), "ranteberakningsdatum": interest_from}, "beloppKronofogden")

    earlier = [
      tidigare(746876987, "2019-04-13", "Inbetalning bokförd 190412", 1292),
      tidigare(746876988, "2019-04-13", "Debiterad preliminärskatt", -1292),
      tidigare(746876989, "2019-04-12", "Inbetalning bokförd 190411", 5402),
      tidigare(746876990, "2019-04-13", "Avdragen skatt mars 2019", -3000),
      tidigare(746876991, "2019-04-13", "Arbetsgivaravgift mars 2019", -2402),
    ]
    kommande = {
      "transaktionsdatum": "2019-03-13",
      "forfallodatum": "2019-05-13",
      "ranteberakningsdatum": "2019-05-14",
      "transaktionstext": "Debiterad prelimniärskatt",
      "beloppSkatteverket": -1292,
    }
    body = {**self.HEAD, "informationstext": ["Test av informationstext"], "datumFrom": "2017-10-28"}
    syncing.world.skv.on(TRANSAKTIONER, answer({**body, "tidigareTransaktioner": earlier, "kommandeTransaktioner": [kommande]}))
    result = await syncing.sync()
    assert (result.booked, result.upcoming, result.skipped) == (5, 1, 0)
    forecast, *settled = await syncing.rows()
    assert (forecast["status"], forecast["forfallodatum"].isoformat(), forecast["transaktionsidentitet"]) == ("upcoming", "2019-05-13", None)
    assert [
      (row["transaktionsidentitet"], row["ranteberakningsdatum"].isoformat(), row["transaktionstext"], row["belopp_skatteverket"]) for row in settled
    ] == [(tx["transaktionsidentitet"], tx["ranteberakningsdatum"], tx["transaktionstext"], tx["beloppSkatteverket"]) for tx in earlier]


class TestComputeDedupKey:
  CONTENT = {"transaktionsdatum": "2019-05-13", "beloppSkatteverket": -1292, "transaktionstext": "Debiterad preliminärskatt"}

  async def test_uses_the_transaktionsidentitet_when_there_is_one(self) -> None:
    assert compute_dedup_key({**self.CONTENT, "transaktionsidentitet": 746876987}) == "id:746876987"

  async def test_falls_back_to_a_hash_of_the_content(self) -> None:
    # sha256 of 2019-05-13|-1292|Debiterad preliminärskatt, recorded from Node.
    assert compute_dedup_key({**self.CONTENT, "transaktionsidentitet": None}) == "h:58408661e5dcbbec655e57d0c9257e40c13e29127bbb678392eae10d6acb6f85"

  async def test_the_same_content_has_the_same_key_and_other_content_another(self) -> None:
    assert compute_dedup_key(dict(self.CONTENT)) == compute_dedup_key(dict(self.CONTENT))
    assert compute_dedup_key({**self.CONTENT, "transaktionstext": "A"}) != compute_dedup_key({**self.CONTENT, "transaktionstext": "B"})

  async def test_a_missing_transaktionsidentitet_is_the_same_as_null(self) -> None:
    assert compute_dedup_key(self.CONTENT) == compute_dedup_key({**self.CONTENT, "transaktionsidentitet": None})
