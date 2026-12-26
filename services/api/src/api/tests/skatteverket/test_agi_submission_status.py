"""Port of src/extensions/general/skatteverket/__tests__/agi-submission-status.test.ts: the kvittens cron deletes the
`agi_submission_{period}` cache when it promotes the declaration, so the record comes from agi_declarations then (#1597)."""

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from api.skatteverket.agi_submission_status import agi_submission_from_declaration, parse_cached_agi_submission, read_agi_submission_status
from api.tests.banking.ingest_world import statements
from api.tests.skatteverket.agi_run import insert_agi_declaration
from api.tests.skatteverket.doors import Doors

pytestmark = pytest.mark.asyncio

PERIOD = "202606"
KEY = f"agi_submission_{PERIOD}"
NUMBER = "e2f1a4c0-kvittens"
SIGNER = "191212121212"
SIGNED_AT = datetime(2026, 7, 14, 8, 30, tzinfo=UTC)
RESPONSE = {
  "signeradAv": SIGNER,
  "signeradTid": "2026-07-14T08:30:00Z",
  "submittedAtEstimated": False,
  "uuidKvittens": NUMBER,
  "reconciledBy": "cron",
}
ESTIMATED = {"signeradAv": SIGNER, "signeradTid": None, "submittedAtEstimated": True}
SIGNED_ROW: dict[str, Any] = {"status": "submitted", "kvittensnummer": NUMBER, "submitted_at": SIGNED_AT, "response_data": RESPONSE}
UNSIGNED: dict[str, Any] = {"status": "pending_signature", "kvittensnummer": None, "submitted_at": None, "response_data": None}
SIGNED_RECORD = {
  "status": "signed",
  "kvittensnummer": NUMBER,
  "signeradAv": SIGNER,
  "signeradTid": "2026-07-14T08:30:00Z",
  "submittedAt": "2026-07-14T08:30:00+00:00",
  "submittedAtEstimated": False,
  "updatedAt": "2026-07-14T08:30:00+00:00",
  "source": "declaration",
}
CACHED = {"status": "awaiting_signing", "signeringslank": "https://skatteverket.se/sign/abc", "salaryRunId": "run-2", "updatedAt": "2026-07-20T09:00:00Z"}


async def declare(doors: Doors, row: dict[str, Any], month: int = 6) -> None:
  await insert_agi_declaration(doors, month=month, **{**row, "response_data": json.dumps(row["response_data"])})


async def receipts(doors: Doors) -> None:
  """The period's kept receipts: the original's and the correction's."""
  for number, signed in ((NUMBER, "2026-07-14T08:30:00Z"), ("kvittens-correction", "2026-08-02T09:00:00Z")):
    await doors.world.insert(
      "agi_kvittenser",
      company_id=doors.company_id,
      period_year=2026,
      period_month=6,
      uuid_kvittens=number,
      signerad_tid=datetime.fromisoformat(signed),
      receipt=json.dumps({"uuidKvittens": number, "signeradAv": SIGNER, "signeradTid": signed}),
      recorded_by="cron",
    )


async def read(doors: Doors, cached: Any = None, period: str = PERIOD) -> tuple[dict[str, Any] | None, list[str]]:
  """The record, and the tables it was read from."""
  async with statements(doors.session) as ran:
    record = await read_agi_submission_status(doors.session, doors.company_id, period, cached)
  return record, [table for statement in ran for table in ("agi_declarations", "agi_kvittenser") if f"FROM {table}" in statement]


class TestFromDeclaration:
  async def test_a_signed_record_with_number_signatory_and_signing_time(self) -> None:
    # Without salaryRunId: a correction run takes the period's row over.
    assert agi_submission_from_declaration({**SIGNED_ROW, "salary_run_id": "run-1"}) == SIGNED_RECORD

  async def test_flags_the_reconciliation_time_when_signerad_tid_is_absent(self) -> None:
    record = agi_submission_from_declaration({**SIGNED_ROW, "response_data": ESTIMATED})
    assert record == {**{key: value for key, value in SIGNED_RECORD.items() if key != "signeradTid"}, "submittedAtEstimated": True}

  async def test_a_missing_signerad_tid_is_an_estimate_even_without_the_flag(self) -> None:
    record = agi_submission_from_declaration({**SIGNED_ROW, "response_data": {"signeradAv": SIGNER, "signeradTid": None}})
    assert record is not None
    assert record["submittedAtEstimated"] is True

  async def test_none_without_a_receipt(self) -> None:
    assert agi_submission_from_declaration(None) is None
    assert agi_submission_from_declaration(UNSIGNED) is None
    assert agi_submission_from_declaration({**SIGNED_ROW, "status": "generated"}) is None


class TestParseCached:
  async def test_parses_the_stored_json_string_and_tolerates_garbage(self) -> None:
    assert parse_cached_agi_submission('{"status": "awaiting_signing"}') == {"status": "awaiting_signing"}
    assert parse_cached_agi_submission("{}") == {}
    assert [parse_cached_agi_submission(value) for value in ("{not json", None, "")] == [None, None, None]


class TestRead:
  async def test_cache_deleted_serves_the_receipt_of_the_company_and_period(self, doors: Doors) -> None:
    await declare(doors, SIGNED_ROW)
    await declare(doors, {**SIGNED_ROW, "kvittensnummer": "another month"}, month=7)
    assert await read(doors) == (SIGNED_RECORD, ["agi_declarations", "agi_kvittenser"])
    other = await doors.world.company("556123-4568")
    assert await read_agi_submission_status(doors.session, other, PERIOD, None) is None

  async def test_cache_present_never_reads_the_declaration(self, doors: Doors) -> None:
    await declare(doors, SIGNED_ROW)
    assert await read(doors, json.dumps(CACHED)) == ({**CACHED, "source": "cache"}, ["agi_kvittenser"])
    assert (await read(doors, "{}"))[0] == {"source": "cache"}

  async def test_carries_the_recorded_receipts_newest_signing_first(self, doors: Doors) -> None:
    await declare(doors, {**SIGNED_ROW, "kvittensnummer": "kvittens-correction"})
    await receipts(doors)
    record, _ = await read(doors)
    assert record is not None
    assert record["kvittensnummer"] == "kvittens-correction"
    assert record["receipts"] == [
      {"kvittensnummer": "kvittens-correction", "signeradAv": SIGNER, "signeradTid": "2026-08-02T09:00:00Z"},
      {"kvittensnummer": NUMBER, "signeradAv": SIGNER, "signeradTid": "2026-07-14T08:30:00Z"},
    ]

  async def test_the_receipts_alone_when_the_period_record_carries_none(self, doors: Doors) -> None:
    await declare(doors, UNSIGNED)
    await receipts(doors)
    record, _ = await read(doors)
    assert record is not None
    assert list(record) == ["receipts"]
    assert [receipt["kvittensnummer"] for receipt in record["receipts"]] == ["kvittens-correction", NUMBER]

  async def test_a_malformed_period_reads_nothing(self, doors: Doors) -> None:
    await declare(doors, SIGNED_ROW)
    assert await read(doors, period="2026-06") == (None, [])

  async def test_none_while_awaiting_signature(self, doors: Doors) -> None:
    await declare(doors, UNSIGNED)
    assert (await read(doors))[0] is None


class TestStatusRoute:
  """The 400 without a period is in test_agi_step_routes.py."""

  async def status(self, doors: Doors) -> Any:
    status, body = await doors.call("GET", "/agi/status", query={"period": PERIOD})
    assert status == 200
    return body["data"]

  async def test_cache_deleted_and_signed(self, doors: Doors) -> None:
    await declare(doors, SIGNED_ROW)
    assert await self.status(doors) == SIGNED_RECORD

  async def test_cache_deleted_and_the_signing_time_estimated(self, doors: Doors) -> None:
    await declare(doors, {**SIGNED_ROW, "response_data": ESTIMATED})
    data = await self.status(doors)
    assert (data["status"], data["kvittensnummer"], data["signeradAv"]) == ("signed", NUMBER, SIGNER)
    assert (data["submittedAt"], data["submittedAtEstimated"]) == ("2026-07-14T08:30:00+00:00", True)
    assert "signeradTid" not in data

  async def test_the_cached_in_flight_record_still_wins(self, doors: Doors) -> None:
    await declare(doors, SIGNED_ROW)
    await doors.world.put_extension_value(doors.company_id, KEY, json.dumps(CACHED))
    assert await self.status(doors) == {**CACHED, "source": "cache"}

  async def test_null_when_nothing_was_filed(self, doors: Doors) -> None:
    assert await self.status(doors) is None
