"""Port of src/extensions/general/skatteverket/__tests__/agi-kvittenser-route.test.ts. The TS mocked the promotion and the database:
here the promotion the cron shares runs, and the declaration, the kept receipts and the stored state are read back."""

from datetime import UTC, datetime
from typing import Any

import pytest
from api.skatteverket import agi_routes
from api.skatteverket.agi_kvittens_reconcile import AgiOutcome
from api.tests.banking.ingest_world import failing_statement
from api.tests.skatteverket.agi_run import insert_agi_declaration, insert_salary_run
from api.tests.skatteverket.doors import REDOVISARE, Doors
from api.tests.skatteverket.world import answer
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

QUERY = {"arbetsgivare": REDOVISARE, "period": "202609"}
KVITTENS = {
  "arbetsgivare": REDOVISARE,
  "period": "202609",
  "uuidKvittens": "uuid-1",
  "signeradAv": "191212121212",
  "signeradTid": "2026-09-21T08:05:00Z",
  "underlag": {
    "arbetsgivarregistrerad": REDOVISARE,
    "redovisningsperiod": "202609",
    "antalIu": 2,
    "antalIuTillagda": 0,
    "antalIuBorttagna": 0,
  },
}
KEY = "agi_submission_202609"


async def poll(doors: Doors, *kvittenser: dict[str, Any]) -> tuple[int, Any]:
  doors.skv.on("/kvittenser", answer({"kvittenser": list(kvittenser)}))
  return await doors.call("GET", "/agi/kvittenser", query=QUERY)


async def filed(doors: Doors, declaration_id: str) -> tuple[str, str | None]:
  row = (await doors.session.execute(text("SELECT status, kvittensnummer FROM agi_declarations WHERE id = :id"), {"id": declaration_id})).one()
  return row.status, row.kvittensnummer


async def kept(doors: Doors) -> list[tuple[str, str]]:
  rows = await doors.session.execute(
    text("SELECT uuid_kvittens, recorded_by FROM agi_kvittenser WHERE company_id = :c ORDER BY signerad_tid"), {"c": doors.company_id}
  )
  return [(row.uuid_kvittens, row.recorded_by) for row in rows]


class TestKvittenser:
  async def test_400_without_arbetsgivare_and_period(self, doors: Doors) -> None:
    assert (await doors.call("GET", "/agi/kvittenser"))[0] == 400
    assert doors.skv.calls == []

  async def test_the_gateway_refusal_is_kvittens_unavailable_with_a_message_for_the_person_filing(self, doors: Doors) -> None:
    declaration = await insert_agi_declaration(doors, month=9, status="pending_signature")
    doors.skv.on("/kvittenser", answer({"error": "Invalid client id or secret"}, 401))
    status, body = await doors.call("GET", "/agi/kvittenser", query=QUERY)
    assert (status, body["code"]) == (403, "KVITTENS_UNAVAILABLE")
    assert "e-tjänst Arbetsgivardeklaration" in body["error"]
    assert not any(word in body["error"] for word in ("APIGW", "SKATTEVERKET_", "Utvecklarportalen"))
    assert await filed(doors, declaration) == ("pending_signature", None)
    assert await doors.state(KEY) is None

  async def test_leaves_every_other_auth_error_on_the_existing_mapping(self, doors: Doors) -> None:
    await doors.world.token(doors.company_id, expires_in_ms=-3_600_000, refresh_count=10)
    status, body = await doors.call("GET", "/agi/kvittenser", query=QUERY)
    assert (status, body["code"]) == (401, "REFRESH_EXHAUSTED")

  async def test_changes_nothing_while_the_period_has_no_kvittens(self, doors: Doors) -> None:
    declaration = await insert_agi_declaration(doors, month=9, status="pending_signature")
    assert await poll(doors) == (200, {"data": {"kvittenser": [], "declarationKvittens": None}})
    assert await filed(doors, declaration) == ("pending_signature", None)
    assert await doors.state(KEY) is None

  async def test_promotes_a_declaration_awaiting_signature_through_the_shared_claim(self, doors: Doors) -> None:
    run = await insert_salary_run(doors, month=9)
    declaration = await insert_agi_declaration(doors, month=9, run_id=run, status="pending_signature")
    await doors.world.put_extension_value(doors.company_id, KEY, "{}")
    status, body = await poll(doors, KVITTENS)
    assert (status, body["data"]["declarationKvittens"]) == (200, "uuid-1")
    assert await filed(doors, declaration) == ("submitted", "uuid-1")
    row = (await doors.session.execute(text("SELECT submitted_by, response_data FROM agi_declarations WHERE id = :id"), {"id": declaration})).one()
    assert (str(row.submitted_by), row.response_data["reconciledBy"]) == (doors.user_id, "interactive")
    # The promotion deleted the in-flight cache and the route does not re-create it; the panel shows the receipt, so no mail.
    assert await doors.state(KEY) is None
    assert doors.world.mail.sent == []

  async def test_still_answers_200_when_the_cron_won_the_claim(self, doors: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
    declaration = await insert_agi_declaration(doors, month=9, status="pending_signature")

    async def lost(*_: Any, **__: Any) -> AgiOutcome:
      return AgiOutcome("already_claimed")

    monkeypatch.setattr(agi_routes, "promote_agi_declaration", lost)
    status, body = await poll(doors, KVITTENS)
    assert (status, body["data"]["kvittenser"][0]["uuidKvittens"]) == (200, "uuid-1")
    assert await filed(doors, declaration) == ("pending_signature", None)

  async def test_a_period_that_already_carries_a_receipt_moves_to_the_newest(self, doors: Doors) -> None:
    run = await insert_salary_run(doors, month=9)
    declaration = await insert_agi_declaration(doors, month=9, run_id=run, status="submitted", kvittensnummer="uuid-0")
    assert (await poll(doors, KVITTENS))[0] == 200
    assert await filed(doors, declaration) == ("submitted", "uuid-1")
    state = await doors.state(KEY)
    assert (state["status"], state["kvittensnummer"], state["signeradAv"]) == ("signed", "uuid-1", "191212121212")
    stamped = (await doors.session.execute(text("SELECT agi_submitted_at FROM salary_runs WHERE id = :id"), {"id": run})).scalar_one()
    assert stamped == datetime(2026, 9, 21, 8, 5, tzinfo=UTC)

  async def test_keeps_every_receipt_listed_for_the_period(self, doors: Doors) -> None:
    original = {**KVITTENS, "uuidKvittens": "uuid-original", "signeradTid": "2026-09-12T07:00:00Z"}
    declaration = await insert_agi_declaration(doors, month=9, status="submitted")
    assert (await poll(doors, KVITTENS, original))[0] == 200
    assert (await poll(doors, KVITTENS, original))[0] == 200
    assert await kept(doors) == [("uuid-original", "interactive"), ("uuid-1", "interactive")]
    assert await filed(doors, declaration) == ("submitted", "uuid-1")

  async def test_leaves_a_filed_declarations_receipt_when_the_receipts_could_not_be_kept(self, doors: Doors) -> None:
    declaration = await insert_agi_declaration(doors, month=9, status="submitted", kvittensnummer="uuid-0")
    async with failing_statement(doors.session, "INSERT INTO agi_kvittenser"):
      assert (await poll(doors, KVITTENS))[0] == 200
    assert await filed(doors, declaration) == ("submitted", "uuid-0")
    assert "kvittenser read but not recorded" in [message for message, _ in doors.log.calls["warn"]]


ORIGINAL = {**KVITTENS, "uuidKvittens": "uuid-original", "signeradTid": "2026-10-09T08:00:00Z"}
CORRECTION = {**KVITTENS, "uuidKvittens": "uuid-correction", "signeradTid": "2026-10-12T09:30:00Z"}


async def correction(doors: Doors, status: str = "pending_signature") -> str:
  """The correction run's declaration, with the run it corrects filed when ORIGINAL was signed."""
  original = await insert_salary_run(doors, month=9, status="corrected")
  await doors.session.execute(text("UPDATE salary_runs SET agi_submitted_at = '2026-10-09T08:00:00Z' WHERE id = :id"), {"id": original})
  return await insert_agi_declaration(doors, month=9, run_id=await insert_salary_run(doors, month=9), status=status)


class TestCorrectionIsSignedOnlyByItsOwnKvittens:
  async def test_keeps_the_receipt_but_promotes_nothing_while_only_the_original_is_listed(self, doors: Doors) -> None:
    declaration = await correction(doors)
    status, body = await poll(doors, ORIGINAL)
    assert status == 200
    assert await kept(doors) == [("uuid-original", "interactive")]
    assert await filed(doors, declaration) == ("pending_signature", None)
    assert await doors.state(KEY) is None
    assert body["data"] == {"kvittenser": [ORIGINAL], "declarationKvittens": None}

  async def test_promotes_the_correction_on_its_own_kvittens_whatever_the_order(self, doors: Doors) -> None:
    declaration = await correction(doors)
    _, body = await poll(doors, ORIGINAL, CORRECTION)
    assert body["data"]["declarationKvittens"] == "uuid-correction"
    assert await filed(doors, declaration) == ("submitted", "uuid-correction")

  async def test_never_writes_the_originals_receipt_onto_a_rejected_correction(self, doors: Doors) -> None:
    declaration = await correction(doors, "rejected")
    assert (await poll(doors, ORIGINAL))[0] == 200
    assert await filed(doors, declaration) == ("rejected", None)
    assert await doors.state(KEY) is None
