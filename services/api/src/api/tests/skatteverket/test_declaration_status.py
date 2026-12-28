"""Port of src/extensions/general/skatteverket/__tests__/declaration-status.test.ts: the read service behind the v1 route and the
MCP tool (issue #1663). The calls go through the real transport, so the audit rows and the filing record are read back."""

import json
from typing import Any

import pytest
from api.common.structured_errors import get_error_entry
from api.skatteverket.declaration_status import fetch_vat_declaration_status
from api.tests.fixtures.pg import insert_company_member, insert_user
from api.tests.salary.conftest import refuse
from api.tests.skatteverket.doors import REDOVISARE, Doors, no_answers
from api.tests.skatteverket.world import answer
from sqlalchemy import text

pytestmark = pytest.mark.asyncio


async def fetch(doors: Doors, period_type: Any = "monthly", period: int = 3, state: Any = "both") -> dict[str, Any]:
  return await fetch_vat_declaration_status(
    doors.session, doors.user_id, doors.company_id, {"periodType": period_type, "year": 2026, "period": period, "state": state}
  )


def failure(result: dict[str, Any]) -> tuple[Any, ...]:
  assert result["ok"] is False
  return result["code"], result["http_status"]


def asked(doors: Doors) -> list[str]:
  return [call.path.split("/v1", 1)[-1] for call in doors.skv.calls]


class TestBeforeSkatteverketIsAsked:
  async def test_the_integration_off_is_extension_disabled(self, doors: Doors) -> None:
    doors.world.configure(SKATTEVERKET_ENABLED="")
    assert failure(await fetch(doors)) == ("EXTENSION_DISABLED", 503)
    assert doors.skv.calls == []

  async def test_a_missing_org_number_is_a_validation_error(self, doors: Doors) -> None:
    await doors.session.execute(text("UPDATE company_settings SET org_number = NULL WHERE company_id = :c"), {"c": doors.company_id})
    await doors.session.execute(text("UPDATE companies SET org_number = NULL WHERE id = :c"), {"c": doors.company_id})
    assert failure(await fetch(doors)) == ("VALIDATION_ERROR", 400)
    assert doors.skv.calls == []

  async def test_an_org_number_that_does_not_fit_the_legal_form_is_a_validation_error(self, doors: Doors) -> None:
    for table, key in (("company_settings", "company_id"), ("companies", "id")):
      await doors.session.execute(text(f"UPDATE {table} SET org_number = '198001019999' WHERE {key} = :c"), {"c": doors.company_id})
    result = await fetch(doors)
    refusal = get_error_entry("FILING_IDENTITY_REFUSED")
    assert refusal is not None
    assert (*failure(result), result["error"]) == ("VALIDATION_ERROR", 400, refusal.message_sv)
    assert doors.skv.calls == []

  async def test_no_token_is_not_connected(self, doors: Doors) -> None:
    await doors.session.execute(text("DELETE FROM skatteverket_tokens WHERE company_id = :c"), {"c": doors.company_id})
    assert failure(await fetch(doors)) == ("SKATTEVERKET_NOT_CONNECTED", 401)
    assert doors.skv.calls == []

  async def test_a_token_that_needs_reconsent_says_the_connection_must_be_renewed(self, doors: Doors) -> None:
    await doors.session.execute(text("UPDATE skatteverket_tokens SET status = 'needs_reconsent' WHERE company_id = :c"), {"c": doors.company_id})
    result = await fetch(doors)
    assert failure(result) == ("SKATTEVERKET_NOT_CONNECTED", 401)
    assert "förnyas" in result["error"]


class TestTheAnswer:
  async def test_reads_both_views_on_another_members_token_in_the_callers_name(self, doors: Doors) -> None:
    """#1673: the declaration belongs to the company, so any member's active token serves; the audit names the caller."""
    session = doors.session
    await session.execute(text("DELETE FROM skatteverket_tokens WHERE company_id = :c"), {"c": doors.company_id})
    colleague = await insert_user(session)
    await insert_company_member(session, doors.company_id, colleague)
    await doors.world.token(doors.company_id, user_id=colleague)
    doors.skv.on("/inlamnat/", answer({"skatt": 12500}))
    doors.skv.on("/beslutat/", answer({"beslut": "FASTSTALLT"}))

    assert await fetch(doors, "quarterly", 1) == {
      "ok": True,
      "redovisare": REDOVISARE,
      "redovisningsperiod": "202603",
      "submitted": {"skatt": 12500},
      "decided": {"beslut": "FASTSTALLT"},
    }
    assert asked(doors) == [f"/inlamnat/{REDOVISARE}/202603", f"/beslutat/{REDOVISARE}/202603"]
    assert {call.headers["Authorization"] for call in doors.skv.calls} == {f"Bearer access-{doors.company_id}"}
    # One row per view, the transport's; the service writes none of its own.
    audited = await doors.world.audit(doors.company_id)
    assert await doors.endpoints() == [("beslutat", "ok"), ("inlamnat", "ok")]
    assert {(str(row["user_id"]), row["ag_registered_id"], row["redovisningsperiod"]) for row in audited} == {(doors.user_id, REDOVISARE, "202603")}

  async def test_a_404_is_nothing_on_file(self, doors: Doors) -> None:
    doors.skv.on("/202607", answer({}, 404))
    result = await fetch(doors, period=7)
    assert (result["ok"], result["redovisningsperiod"], result["submitted"], result["decided"]) == (True, "202607", None, None)
    assert await doors.endpoints() == [("beslutat", "ok"), ("inlamnat", "ok")]

  @pytest.mark.parametrize(("state", "view", "submitted", "decided"), [("submitted", "inlamnat", {"x": 1}, None), ("decided", "beslutat", None, {"x": 1})])
  async def test_one_state_asks_for_one_view(self, doors: Doors, state: str, view: str, submitted: Any, decided: Any) -> None:
    doors.skv.on(f"/{view}/", answer({"x": 1}))
    result = await fetch(doors, state=state)
    assert (result["ok"], result["submitted"], result["decided"]) == (True, submitted, decided)
    assert asked(doors) == [f"/{view}/{REDOVISARE}/202603"]

  async def test_a_broken_year_is_asked_for_by_the_month_it_ends(self, doors: Doors) -> None:
    doors.reports.year_end = "2026-06-30"
    doors.skv.on("/", answer({}, 404))
    assert (await fetch(doors, "yearly", 1))["redovisningsperiod"] == "202606"


class TestWhenSkatteverketFails:
  async def test_an_upstream_error_never_forwards_its_body(self, doors: Doors) -> None:
    doors.skv.on("/inlamnat/", answer({"fel": "internt"}, 500))
    result = await fetch(doors)
    assert failure(result) == ("SKATTEVERKET_API_ERROR", 502)
    assert "500" in result["error"]
    assert "internt" not in result["error"]

  async def test_a_2xx_that_is_no_json_is_an_error_and_audited_as_one(self, doors: Doors) -> None:
    doors.skv.on("/inlamnat/", answer(""))
    assert failure(await fetch(doors)) == ("SKATTEVERKET_API_ERROR", 502)
    assert await doors.endpoints() == [("inlamnat", "skv_error")]

  @pytest.mark.parametrize("platform", no_answers())
  async def test_no_answer_is_unavailable_and_worth_a_retry(self, doors: Doors, platform: Exception) -> None:
    """Thrown on, it reached an agent as UNKNOWN_ERROR and the v1 route as a 500."""
    doors.skv.on("/", platform)
    assert await fetch(doors) == {
      "ok": False,
      "code": "SKATTEVERKET_UNAVAILABLE",
      "http_status": 503,
      "error": "Skatteverket svarade inte i tid. Försök igen om en stund.",
    }
    entry = get_error_entry("SKATTEVERKET_UNAVAILABLE")
    assert entry is not None
    assert entry.retryable is True

  async def test_any_other_failure_is_raised_for_the_route(self, doors: Doors) -> None:
    doors.skv.on("/", ValueError("Unexpected token < in JSON"))
    with pytest.raises(ValueError, match="Unexpected token < in JSON"):
      await fetch(doors)

  async def test_a_refusal_carries_its_structured_code(self, doors: Doors) -> None:
    doors.skv.on("/", answer("Behörighet saknas", 403))
    assert failure(await fetch(doors)) == ("SKATTEVERKET_ACCESS_DENIED", 403)


def locked(redovisningsperiod: str = "202610", **extra: Any) -> str:
  state = {"status": "draft_locked", "redovisare": REDOVISARE, "redovisningsperiod": redovisningsperiod, "periodType": "monthly", "year": 2026, "period": 10}
  return json.dumps({**state, "signeringsLank": "https://skatteverket.se/sign", **extra})


async def filed(doors: Doors) -> list[tuple[str, str, str]]:
  """The company's filing records."""
  result = await doors.session.execute(
    text("SELECT tax_deadline_type, tax_period, status FROM deadlines WHERE company_id = :c AND is_completed"), {"c": doors.company_id}
  )
  return [(row.tax_deadline_type, row.tax_period, row.status) for row in result]


OCTOBER = ("moms_monthly", "2026-10", "confirmed")


class TestRecordsALockedSubmissionOnFile:
  """crm#1607: signed with BankID and read here, the filing record still waited for the two-hourly cron."""

  async def lock(self, doors: Doors, state: str, redovisningsperiod: str = "202610") -> None:
    await doors.world.put_extension_value(doors.company_id, f"submission_{redovisningsperiod}", state)

  async def test_a_submitted_declaration_confirms_the_period_at_once(self, doors: Doors) -> None:
    await self.lock(doors, locked())
    doors.skv.on("/inlamnat/", answer({"kvittensnummer": "K-1", "tidpunkt": "2026-11-02T11:55:43"}))
    result = await fetch(doors, period=10, state="submitted")
    assert (result["ok"], result["submitted"]["kvittensnummer"]) == (True, "K-1")
    assert await filed(doors) == [OCTOBER]

  async def test_a_locked_correction_keeps_its_signing_link(self, doors: Doors) -> None:
    """An ändringsdeklaration over a filed period is not signed yet: the state's flip and the mail are the cron's."""
    await self.lock(doors, locked())
    doors.skv.on("/inlamnat/", answer({"kvittensnummer": "K-original"}))
    doors.skv.on("/beslutat/", answer({"beslut": "FASTSTALLT"}))
    await fetch(doors, period=10)
    assert await filed(doors) == [OCTOBER]
    assert await doors.state("submission_202610") == json.loads(locked())
    assert doors.world.mail.sent == []

  async def test_a_beslut_alone_confirms_it(self, doors: Doors) -> None:
    await self.lock(doors, locked())
    doors.skv.on("/beslutat/", answer({"beslut": "X"}))
    await fetch(doors, period=10, state="decided")
    assert await filed(doors) == [OCTOBER]

  async def test_the_cadence_is_the_one_filed_and_not_the_one_asked(self, doors: Doors) -> None:
    """Quarterly 1 shares 202603 with monthly 3."""
    await self.lock(doors, locked("202603", period=3), "202603")
    doors.skv.on("/inlamnat/", answer({"skatt": 1}))
    await fetch(doors, "quarterly", 1, "submitted")
    assert await filed(doors) == [("moms_monthly", "2026-03", "confirmed")]

  async def test_a_year_is_recorded_as_period_1(self, doors: Doors, monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: list[Any] = []

    async def record(_session: Any, company_id: str, period: Any) -> None:
      recorded.append((company_id, period))

    monkeypatch.setattr("api.skatteverket.declaration_status.record_vat_filing_confirmed", record)
    doors.reports.year_end = "2026-06-30"
    await self.lock(doors, locked("202606", periodType="yearly", period=6), "202606")
    doors.skv.on("/inlamnat/", answer({"skatt": 1}))
    await fetch(doors, "yearly", 1, "submitted")
    assert recorded == [(doors.company_id, {"periodType": "yearly", "year": 2026, "period": 1})]

  @pytest.mark.parametrize(
    "stored",
    [
      pytest.param(None, id="filed outside the app"),
      pytest.param(locked(status="draft_saved"), id="a draft not yet locked"),
      pytest.param(locked(status="signed"), id="already signed"),
      pytest.param(json.dumps({"status": "draft_locked"}), id="the older routes' state without a period"),
    ],
  )
  async def test_another_state_records_nothing(self, doors: Doors, stored: str | None) -> None:
    if stored is not None:
      await self.lock(doors, stored)
    doors.skv.on("/inlamnat/", answer({"skatt": 1}))
    assert (await fetch(doors, period=10, state="submitted"))["ok"] is True
    assert await filed(doors) == []

  @pytest.mark.parametrize("status", [404, 500], ids=["nothing on file", "an upstream failure"])
  async def test_without_a_declaration_nothing_is_recorded(self, doors: Doors, status: int) -> None:
    await self.lock(doors, locked())
    doors.skv.on("/", answer({}, status))
    await fetch(doors, period=10)
    assert await filed(doors) == []

  async def test_a_failed_record_never_fails_the_answer(self, doors: Doors) -> None:
    await self.lock(doors, locked())
    await refuse(doors.session, "deadlines")
    doors.skv.on("/inlamnat/", answer({"skatt": 1}))
    result = await fetch(doors, period=10, state="submitted")
    assert (result["ok"], result["submitted"]) == (True, {"skatt": 1})
    assert await filed(doors) == []
