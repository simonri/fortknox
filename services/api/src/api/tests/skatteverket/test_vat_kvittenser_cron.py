"""Port of src/app/api/extensions/skatteverket/vat/kvittenser/cron/__tests__/route.test.ts: the cron, its filing record and its mail
against real rows, with Skatteverket's answers faked at the HTTP call. The 401 case has no counterpart (a cron is an actor,
there is no CRON_SECRET)."""

import json
from typing import Any
from uuid import UUID

import pytest
from api.skatteverket import jobs, vat_kvittens_cron
from api.tests.salary.conftest import refuse
from api.tests.skatteverket.world import Call, Clock, World, answer
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

INLAMNAT = "/inlamnat/"
KEY = "submission_202606"
LOCKED = {
  "status": "draft_locked",
  "redovisare": "165560000000",
  "redovisningsperiod": "202606",
  "periodType": "monthly",
  "year": 2026,
  "period": 6,
  "signeringsLank": "https://skv.test/sign/abc",
}
SIGNED = answer({"kvittensnummer": "KV-123", "tidpunkt": "2026-07-01T10:00:00Z"})
IDS = [f"{digit * 8}-0000-4000-8000-000000000000" for digit in "1357"]


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
  """A run on the schedule that opens no six-hour window, starting at the lowest id."""
  clock = Clock("2026-07-01T08:30:00+00:00")
  monkeypatch.setattr(vat_kvittens_cron, "now_ms", clock)
  monkeypatch.setattr(vat_kvittens_cron, "uuid4", lambda: UUID(int=0))
  return clock


async def drafted(world: World, *, org: str = "5560000000", row: int = 0, token: bool = True, **state: Any) -> str:
  """A company with a member's token and a locked draft, stored as every writer stores it: JSON text inside the jsonb."""
  company = await world.company(org)
  if token:
    await world.token(company)
  stored = {**LOCKED, "redovisare": f"16{org}", **state}
  await world.put_extension_value(company, KEY, json.dumps(stored), row_id=IDS[row])
  return company


async def state(world: World, company: str) -> dict[str, Any]:
  return dict(json.loads(await world.extension_value(company, KEY)))


async def deadline(world: World, company: str) -> tuple[Any, ...] | None:
  result = await world.session.execute(text("SELECT tax_deadline_type, tax_period, is_completed, status FROM deadlines WHERE company_id = :c"), {"c": company})
  row = result.first()
  return tuple(row) if row else None


class TestSigned:
  async def test_marks_the_filing_signed_records_it_and_mails(self, world: World) -> None:
    company = await drafted(world)
    world.skv.on(INLAMNAT, SIGNED)
    result = await jobs.run_vat_kvittenser()
    assert (result["signed"], result["errors"]) == (1, 0)
    assert result["results"] == [{"companyId": company, "period": "202606", "status": "signed"}]
    [audit] = await world.audit(company)
    assert (audit["endpoint"], audit["user_id"], audit["ag_registered_id"], audit["redovisningsperiod"]) == (
      "inlamnat",
      world.user.id,
      "165560000000",
      "202606",
    )
    stored = await state(world, company)
    assert (stored["status"], stored["kvittensnummer"], stored["tidpunkt"]) == ("signed", "KV-123", "2026-07-01T10:00:00Z")
    assert stored["signeringsLank"] == LOCKED["signeringsLank"]
    # The company had no deadline for the period: one is created.
    assert await deadline(world, company) == ("moms_monthly", "2026-06", True, "confirmed")
    [mail] = world.mail.sent
    assert (mail.to, mail.subject) == (f"{world.user.id}@example.com", "Momsdeklarationen för 202606 är inlämnad")
    assert "KV-123" in mail.html
    assert world.log.of("error") == []

  @pytest.mark.parametrize(("period_type", "period", "expected"), [("quarterly", 2, ("moms_quarterly", "2026-Q2")), ("yearly", 12, ("moms_yearly", "2026"))])
  async def test_the_other_cadences_record_through_the_same_store(self, world: World, period_type: str, period: int, expected: tuple[str, str]) -> None:
    company = await drafted(world, periodType=period_type, period=period)
    world.skv.on(INLAMNAT, SIGNED)
    await jobs.run_vat_kvittenser()
    row = await deadline(world, company)
    assert row is not None
    assert (row[0], row[1]) == expected
    assert row[2:] == (True, "confirmed")

  async def test_a_failing_filing_record_is_logged_and_the_mail_still_goes(self, world: World) -> None:
    company = await drafted(world)
    world.skv.on(INLAMNAT, SIGNED)
    await refuse(world.session, "deadlines", when="BEFORE INSERT")
    assert (await jobs.run_vat_kvittenser())["signed"] == 1
    assert len(world.mail.sent) == 1
    [(event, fields)] = world.log.of("error")
    assert (event, fields["companyId"]) == ("Failed to record filing on the moms deadline", company)
    assert "boom" in fields["message"]

  async def test_a_legacy_state_without_picker_params_flips_but_records_no_deadline(self, world: World) -> None:
    company = await drafted(world, periodType=None, year=None, period=None)
    world.skv.on(INLAMNAT, SIGNED)
    assert (await jobs.run_vat_kvittenser())["signed"] == 1
    assert await deadline(world, company) is None
    assert len(world.mail.sent) == 1

  async def test_a_system_read_serves_a_company_nobody_is_connected_for_and_mails_no_one(self, world: World) -> None:
    world.system_auth("on")
    company = await drafted(world, token=False)
    await world.connection(company, "165560000000")
    world.skv.on(INLAMNAT, SIGNED)
    assert (await jobs.run_vat_kvittenser())["signed"] == 1
    assert world.skv.calls[0].headers["Authorization"] == "Bearer stub-system-token"
    [audit] = await world.audit(company)
    assert (audit["user_id"], audit["auth_mode"]) == (None, "system")
    assert world.mail.sent == []


class TestWhichDrafts:
  async def test_no_op_when_the_flag_is_off(self, world: World) -> None:
    await drafted(world)
    world.configure(SKATTEVERKET_ENABLED="false")
    assert (await jobs.run_vat_kvittenser())["processed"] == 0
    assert world.skv.calls == []

  async def test_finds_a_locked_draft_behind_more_than_two_hundred_settled_states(self, world: World) -> None:
    company = await drafted(world, row=3)
    await world.session.execute(
      text("""
        INSERT INTO extension_data (id, user_id, company_id, extension_id, key, value)
        SELECT ('00000000-0000-4000-8000-' || lpad(n::text, 12, '0'))::uuid, :u, :c, 'skatteverket', 'submission_x' || n,
          to_jsonb(replace(:state, 'draft_locked', CASE WHEN n % 2 = 0 THEN 'signed' ELSE 'draft_saved' END))
        FROM generate_series(1, 250) AS n
      """),
      {"u": world.user.id, "c": company, "state": json.dumps(LOCKED)},
    )
    world.skv.on(INLAMNAT, SIGNED)
    result = await jobs.run_vat_kvittenser()
    assert [entry["status"] for entry in result["results"]] == ["signed"]
    assert len(world.skv.calls) == 1

  async def test_skips_rows_that_are_not_locked_or_not_readable_and_agi_states(self, world: World) -> None:
    company = await drafted(world, status="draft_saved")
    await world.put_extension_value(company, "submission_202605", "{not json")
    await world.put_extension_value(company, "agi_submission_202606", json.dumps(LOCKED))
    assert (await jobs.run_vat_kvittenser())["processed"] == 0
    assert world.skv.calls == []

  async def test_a_404_is_still_pending_and_touches_nothing(self, world: World) -> None:
    company = await drafted(world)
    world.skv.on(INLAMNAT, answer("", 404))
    result = await jobs.run_vat_kvittenser()
    assert (result["stillPending"], result["signed"]) == (1, 0)
    assert (await state(world, company))["status"] == "draft_locked"
    assert (await deadline(world, company), world.mail.sent) == (None, [])

  async def test_a_draft_naming_another_companys_number_is_never_asked_about(self, world: World) -> None:
    await drafted(world, redovisare="165599999999")
    result = await jobs.run_vat_kvittenser()
    assert (result["signed"], result["results"][0]["error"]) == (0, "redovisare_mismatch")
    assert world.skv.calls == []

  async def test_the_read_names_the_companys_own_number_in_twelve_digits(self, world: World) -> None:
    await drafted(world, redovisare="556000-0000")
    world.skv.on(INLAMNAT, answer("", 404))
    await jobs.run_vat_kvittenser()
    assert world.skv.calls[0].path.endswith("/inlamnat/165560000000/202606")

  async def test_never_checks_on_the_connection_of_someone_who_left(self, world: World) -> None:
    company = await drafted(world)
    await world.session.execute(text("DELETE FROM company_members WHERE company_id = :c"), {"c": company})
    assert (await jobs.run_vat_kvittenser())["results"] == [{"companyId": company, "period": "202606", "status": "no_token"}]
    assert (world.skv.calls, world.mail.sent) == ([], [])

  async def test_starts_at_a_random_point_in_id_order_and_wraps_round(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    companies = [await drafted(world, org=f"55{n}0000000", row=n - 6) for n in (6, 7, 8)]
    monkeypatch.setattr(vat_kvittens_cron, "uuid4", lambda: UUID("22222222-0000-4000-8000-000000000000"))
    world.skv.on(INLAMNAT, answer("", 404))
    result = await jobs.run_vat_kvittenser()
    assert [entry["companyId"] for entry in result["results"]] == [companies[1], companies[2], companies[0]]

  async def test_starts_no_row_after_thirty_seconds(self, world: World, clock: Clock) -> None:
    await drafted(world)
    await drafted(world, org="5570000000", row=1)

    def slow(ms: int) -> Any:
      def respond(_call: Call) -> Any:
        clock.ms += ms
        return answer("", 404)

      return respond

    world.skv.on(INLAMNAT, slow(29_999))
    assert (await jobs.run_vat_kvittenser())["processed"] == 2
    world.skv.on(INLAMNAT, slow(30_001))
    assert (await jobs.run_vat_kvittenser())["processed"] == 1
    assert len(world.skv.calls) == 3


class TestStateWrite:
  async def test_a_state_changed_meanwhile_is_left_alone(self, world: World) -> None:
    company = await drafted(world)
    relocked = json.dumps({**LOCKED, "signeringsLank": "https://skv.test/sign/new"})

    async def user_locks_again(_call: Call) -> Any:
      await world.session.execute(
        text("UPDATE extension_data SET value = to_jsonb(CAST(:v AS text)) WHERE company_id = :c AND key = :k"), {"v": relocked, "c": company, "k": KEY}
      )
      return SIGNED

    world.skv.on(INLAMNAT, user_locks_again)
    result = await jobs.run_vat_kvittenser()
    assert (result["results"][0]["status"], result["signed"]) == ("state_changed", 0)
    assert await state(world, company) == json.loads(relocked)
    assert (await deadline(world, company), world.mail.sent, world.log.of("error")) == (None, [], [])

  async def test_a_failing_state_write_is_an_error_and_records_and_mails_nothing(self, world: World) -> None:
    company = await drafted(world)
    world.skv.on(INLAMNAT, SIGNED)
    await refuse(world.session, "extension_data", when="BEFORE UPDATE")
    result = await jobs.run_vat_kvittenser()
    assert (result["signed"], result["errors"]) == (0, 1)
    assert result["results"][0]["error"].startswith("Failed to persist signed state: ")
    assert (await deadline(world, company), world.mail.sent) == (None, [])
    assert [event for event, _ in world.log.of("error")] == ["Failed to persist signed state"]


async def two_companies(world: World) -> tuple[str, str]:
  return await drafted(world), await drafted(world, org="5570000000", row=1)


class TestFailures:
  async def test_flags_reconsent_codes_and_marks_the_connection(self, world: World) -> None:
    company = await drafted(world)
    world.skv.on(INLAMNAT, answer({"message": "expired"}, 401))
    result = await jobs.run_vat_kvittenser()
    assert (result["expired"], result["results"][0]["error"]) == (1, "SESSION_EXPIRED")
    assert ((await world.token_row(company)) or {})["status"] == "needs_reconsent"
    assert (await jobs.run_vat_kvittenser())["results"][0]["error"] == "needs_reconsent"
    assert len(world.skv.calls) == 1

  async def test_a_failing_reconsent_flag_does_not_abort_the_remaining_companies(self, world: World) -> None:
    first, second = await two_companies(world)
    world.skv.on(INLAMNAT, lambda call: answer({"message": "expired"}, 401) if "165560000000" in call.path else SIGNED)
    await refuse(world.session, "skatteverket_tokens", when="BEFORE UPDATE")
    result = await jobs.run_vat_kvittenser()
    assert [(entry["companyId"], entry["status"]) for entry in result["results"]] == [(first, "expired_token"), (second, "signed")]

  async def test_a_generic_failure_is_reported_by_name(self, world: World) -> None:
    company = await drafted(world)
    world.skv.on(INLAMNAT, RuntimeError("something odd"))
    result = await jobs.run_vat_kvittenser()
    assert result["results"][0]["error"] == "Något gick fel. Försök igen, och kontakta support om det fortsätter."
    assert world.log.of("error") == []
    assert world.log.of("warning")[-1] == (
      "vat kvittens: filings could not be checked at Skatteverket (kinds: RuntimeError)",
      {"skatteverketErrors": {}, "grantRefused": 0, "authErrors": {}, "thrown": {"RuntimeError": 1}, "companyIds": [company]},
    )

  async def test_failures_are_reported_once_per_run_with_counts(self, world: World) -> None:
    world.system_auth("on")
    companies = [await drafted(world, org=f"55{n}0000000", row=n - 6) for n in (6, 7, 8, 9)]
    # The second is read on the platform's certificate; the grant is still listed, so the refusal changes nothing.
    await world.connection(companies[1], "165570000000")
    listed = [{"huvudman": "165570000000", "roll": "momsdeklaration_ombud", "rollbeskrivning": "Moms", "giltigFrom": "2026-07-19"}]
    world.skv.on("/ombud/autentisieratOmbud", answer(listed))
    # The user revoked the last token at Skatteverket: a state, not a failure.
    answers = {"6": answer("upstream", 500), "7": answer("nej", 403), "8": answer("nej", 403), "9": answer("Token has been revoked", 401)}
    world.skv.on(INLAMNAT, lambda call: answers[call.path.split("/inlamnat/")[1][4]])
    result = await jobs.run_vat_kvittenser()
    assert [entry["status"] for entry in result["results"]] == ["error", "error", "expired_token", "expired_token"]
    assert world.log.of("error") == []
    assert world.log.of("warning")[-1] == (
      "vat kvittens: filings could not be checked at Skatteverket (kinds: ACCESS_DENIED, OMBUD_GRANT_MISSING, http_500)",
      {"skatteverketErrors": {"500": 1}, "grantRefused": 1, "authErrors": {"ACCESS_DENIED": 1}, "thrown": {}, "companyIds": companies[:3]},
    )

  async def test_raises_at_error_level_only_in_the_run_that_opens_a_window(self, world: World, clock: Clock) -> None:
    clock.set("2026-07-01T06:30:00+00:00")
    await drafted(world)
    world.skv.on(INLAMNAT, answer("bad request", 400))
    result = await jobs.run_vat_kvittenser()
    assert result["results"][0]["error"] == "400: bad request"
    [(event, fields)] = world.log.of("error")
    assert (event, fields["skatteverketErrors"]) == ("vat kvittens: filings could not be checked at Skatteverket (kinds: http_400)", {"400": 1})
    assert "bad request" not in str(fields)

  async def test_a_refused_moms_read_asks_the_register_about_the_grant(self, world: World) -> None:
    world.system_auth("on")
    first, second = await two_companies(world)
    await world.connection(first, "165560000000")
    world.skv.on("/ombud/autentisieratOmbud", answer([]))
    world.skv.on(INLAMNAT, lambda call: answer("nej", 403) if "165560000000" in call.path else SIGNED)
    result = await jobs.run_vat_kvittenser()
    assert (result["results"][0]["companyId"], result["results"][0]["error"]) == (first, "OMBUD_GRANT_MISSING")
    assert (result["results"][1]["companyId"], result["results"][1]["status"]) == (second, "signed")
    assert len(world.skv.to("/ombud/autentisieratOmbud")) == 1
    row = await world.connection_row(first)
    assert row["moms_ombud_status"] == "denied"

  async def test_a_failing_grant_check_does_not_abort_the_remaining_companies(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.system_auth("on")
    first, _second = await two_companies(world)
    await world.connection(first, "165560000000")

    async def broken(*_args: Any) -> str:
      raise RuntimeError("db outage")

    monkeypatch.setattr(vat_kvittens_cron, "record_grant_refusal", broken)
    world.skv.on(INLAMNAT, lambda call: answer("nej", 403) if "165560000000" in call.path else SIGNED)
    result = await jobs.run_vat_kvittenser()
    assert [entry["status"] for entry in result["results"]] == ["error", "signed"]
    assert world.log.of("warning")[0] == ("Failed to record the grant refusal", {"companyId": first, "period": "202606", "message": "db outage"})
