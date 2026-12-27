"""Port of src/app/api/extensions/skatteverket/agi/kvittenser/cron/__tests__/route.test.ts: the cron, the reconciler and the
transport against real rows, with Skatteverket's answers faked at the HTTP call. The 401 case has no counterpart (a cron is
an actor, there is no CRON_SECRET)."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.companies.entitlement_keys import CAPABILITY
from api.skatteverket import agi_kvittens_cron, agi_kvittens_reconcile, jobs
from api.skatteverket.agi_kvittens_reconcile import PendingAgiDeclaration, promote_agi_declaration
from api.tests.salary.conftest import refuse
from api.tests.skatteverket.world import Call, Clock, World, ago, answer
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

KVITTENSER = "/kvittenser"
GENERIC = "Något gick fel. Försök igen, och kontakta support om det fortsätter."


def receipt(uuid_kvittens: str = "uuid-1", signed: str | None = None) -> dict[str, Any]:
  return {"uuidKvittens": uuid_kvittens, "signeradAv": "191212121212", "signeradTid": signed or ago(minutes=15)}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
  clock = Clock()
  monkeypatch.setattr(agi_kvittens_cron, "now_ms", clock)
  return clock


@pytest_asyncio.fixture
async def company(world: World, clock: Clock) -> str:
  """An AB with a member's own BankID token."""
  company_id = await world.company("556123-4567")
  await world.token(company_id)
  return company_id


async def pending(world: World, company_id: str, month: int = 5, run_id: str | None = None) -> str:
  return await world.insert(
    "agi_declarations",
    company_id=company_id,
    user_id=world.user.id,
    salary_run_id=run_id,
    period_year=2026,
    period_month=month,
    xml_content="<xml/>",
    individuppgifter="[]",
    status="pending_signature",
  )


async def declaration(world: World, declaration_id: str) -> dict[str, Any]:
  return dict((await world.session.execute(text("SELECT * FROM agi_declarations WHERE id = :id"), {"id": declaration_id})).mappings().one())


def summary(world: World) -> dict[str, Any]:
  return next(fields for event, fields in world.log.of("info") if event == "agi kvittens reconciliation run")


REFUSED_CLIENT = answer({"error": "Invalid client id or secret"}, 401)


class TestPromotion:
  async def test_marks_the_declaration_signed_when_a_kvittens_exists(self, world: World, company: str) -> None:
    decl = await pending(world, company)
    await world.insert(
      "deadlines",
      company_id=company,
      user_id=world.user.id,
      title="AGI maj",
      due_date=datetime(2026, 6, 12, tzinfo=UTC).date(),
      deadline_type="tax",
      tax_deadline_type="arbetsgivardeklaration",
      tax_period="2026-05",
    )
    await world.put_extension_value(company, "agi_submission_202605", {"status": "draft"})
    signed = ago(minutes=15)
    world.skv.on(KVITTENSER, answer({"kvittenser": [receipt(signed=signed)]}))

    result = await jobs.run_agi_kvittenser()
    assert (result["signed"], result["errors"]) == (1, 0)
    # Tenant identifiers stay in the run's own log.
    assert result["results"] == [{"declarationId": decl, "period": "202605", "status": "signed"}]
    assert world.skv.calls[0].path.endswith("/arbetsgivare/165561234567/redovisningsperioder/202605/kvittenser")
    [audit] = await world.audit(company)
    assert (audit["endpoint"], audit["user_id"], audit["auth_mode"], audit["outcome"]) == ("kvittenser", world.user.id, "user", "ok")

    row = await declaration(world, decl)
    assert (row["status"], row["kvittensnummer"], row["submitted_by"]) == ("submitted", "uuid-1", world.user.id)
    assert row["submitted_at"] == datetime.fromisoformat(signed)
    assert (row["response_data"]["reconciledBy"], row["response_data"]["submittedAtEstimated"]) == ("cron", False)
    deadline = (await world.session.execute(text("SELECT is_completed, status FROM deadlines WHERE company_id = :c"), {"c": company})).one()
    assert tuple(deadline) == (True, "confirmed")
    assert await world.extension_value(company, "agi_submission_202605") is None
    [mail] = world.mail.sent
    assert (mail.to, mail.subject) == (f"{world.user.id}@example.com", "Arbetsgivardeklarationen för 202605 är inlämnad")
    assert "Kvittensnummer: uuid-1" in (mail.text or "")
    assert world.log.of("error") == []

  async def test_the_salary_run_is_stamped_and_a_correction_waits_for_its_own_kvittens(self, world: World, company: str) -> None:
    async def run(status: str) -> str:
      return await world.insert(
        "salary_runs",
        company_id=company,
        user_id=world.user.id,
        period_year=2026,
        period_month=5,
        payment_date=datetime(2026, 5, 25, tzinfo=UTC).date(),
        status=status,
      )

    original, correction = await run("corrected"), await run("booked")
    await world.session.execute(text("UPDATE salary_runs SET agi_submitted_at = now() - interval '2 days' WHERE id = :id"), {"id": original})
    decl = await pending(world, company, run_id=correction)
    first = receipt("uuid-original", ago(days=2, minutes=1))
    world.skv.on(KVITTENSER, answer({"kvittenser": [first]}))
    assert (await jobs.run_agi_kvittenser())["stillPending"] == 1
    assert (await declaration(world, decl))["status"] == "pending_signature"
    # The original's receipt is kept all the same.
    assert (await world.session.execute(text("SELECT uuid_kvittens, recorded_by FROM agi_kvittenser"))).all() == [("uuid-original", "cron")]

    own = receipt("uuid-correction")
    world.skv.on(KVITTENSER, answer({"kvittenser": [own, first]}))
    assert (await jobs.run_agi_kvittenser())["signed"] == 1
    assert (await declaration(world, decl))["kvittensnummer"] == "uuid-correction"
    stamped = (await world.session.execute(text("SELECT agi_submitted_at FROM salary_runs WHERE id = :id"), {"id": correction})).scalar_one()
    assert stamped == datetime.fromisoformat(own["signeradTid"])

  async def test_a_declaration_is_promoted_and_mailed_once(self, world: World, company: str) -> None:
    decl_id = await pending(world, company)
    decl = PendingAgiDeclaration(decl_id, company, None, 2026, 5)

    async def promote(signed: str) -> str:
      user = str(world.user.id)
      return (await promote_agi_declaration(world.session, decl, receipt(signed=signed), reconciled_by="cron", submitted_by=user, notify_user_id=user)).status

    # Signed weeks ago: recorded without the mail.
    assert await promote(ago(days=8)) == "signed"
    assert world.mail.sent == []
    assert await promote(ago(minutes=1)) == "already_claimed"
    assert world.mail.sent == []

  async def test_still_signed_and_mailed_when_the_deadline_fails(self, world: World, company: str, monkeypatch: pytest.MonkeyPatch) -> None:
    decl = await pending(world, company)
    world.skv.on(KVITTENSER, answer({"kvittenser": [receipt()]}))

    async def broken(*_args: Any) -> int:
      raise RuntimeError("deadline table unavailable")

    errors: list[Any] = []
    monkeypatch.setattr(agi_kvittens_reconcile, "complete_tax_deadline", broken)
    monkeypatch.setattr(agi_kvittens_reconcile.log, "error", lambda *args: errors.append(args))
    result = await jobs.run_agi_kvittenser()
    assert (result["signed"], result["errors"]) == (1, 0)
    assert (await declaration(world, decl))["status"] == "submitted"
    assert len(world.mail.sent) == 1
    # Nothing retries the deadline once the declaration is submitted: an error.
    assert [args[0] for args in errors] == ["completeTaxDeadline failed after successful filing"]

  async def test_still_signed_when_the_mail_fails_and_the_claim_is_released(self, world: World, company: str) -> None:
    await pending(world, company)
    world.skv.on(KVITTENSER, answer({"kvittenser": [receipt()]}))
    world.mail.error = RuntimeError("smtp down")
    result = await jobs.run_agi_kvittenser()
    assert (result["signed"], result["errors"]) == (1, 0)
    assert world.log.of("error") == []
    assert (await world.session.execute(text("SELECT count(*) FROM notification_log"))).scalar_one() == 0

  async def test_a_kvittens_that_cannot_be_kept_leaves_the_declaration_pending(self, world: World, company: str) -> None:
    decl = await pending(world, company)
    world.skv.on(KVITTENSER, answer({"kvittenser": [receipt()]}))
    await refuse(world.session, "agi_kvittenser", when="BEFORE INSERT")
    result = await jobs.run_agi_kvittenser()
    assert result["results"][0]["error"] == "Kunde inte spara kvittensen: boom"
    assert (await declaration(world, decl))["status"] == "pending_signature"
    assert summary(world)["failureKinds"] == {"recording_failed": 1}


class TestCredential:
  async def test_reads_on_the_member_token_never_on_the_lasombud_grant(self, world: World, company: str) -> None:
    world.system_auth("on")
    await world.connection(company, "165561234567", "granted", "unknown", "partial")
    await pending(world, company)
    world.skv.on(KVITTENSER, answer({"kvittenser": []}))
    assert (await jobs.run_agi_kvittenser())["results"][0]["status"] == "still_pending"
    [call] = world.skv.calls
    assert call.headers["Authorization"] == f"Bearer access-{company}"

  async def test_an_agi_refusal_never_revokes_the_skattekonto_grant(self, world: World, company: str) -> None:
    world.system_auth("on")
    await world.connection(company, "165561234567", "granted", "unknown", "partial")
    await pending(world, company)
    world.skv.on(KVITTENSER, answer("Behörighet saknas", 403))
    result = await jobs.run_agi_kvittenser()
    assert (result["processed"], result["results"][0]["status"]) == (1, "error")
    row = await world.connection_row(company)
    assert (row["lasombud_status"], row["last_probe_at"]) == ("granted", None)

  async def test_never_reads_on_the_connection_of_someone_who_left(self, world: World, company: str) -> None:
    await pending(world, company)
    await world.session.execute(text("DELETE FROM company_members WHERE company_id = :c"), {"c": company})
    assert (await jobs.run_agi_kvittenser())["results"][0]["status"] == "no_token"
    assert (world.skv.calls, world.mail.sent) == ([], [])

  async def test_a_company_without_a_connection_is_counted_not_raised(self, world: World, company: str) -> None:
    await pending(world, await world.company("556123-4568"))
    assert (await jobs.run_agi_kvittenser())["results"][0]["status"] == "no_token"
    assert (summary(world)["noToken"], summary(world)["errors"]) == (1, 0)
    assert world.log.of("error") == []

  async def test_a_company_that_is_not_entitled_is_skipped(self, world: World, company: str, monkeypatch: pytest.MonkeyPatch) -> None:
    await pending(world, company)
    asked: list[Any] = []

    async def not_entitled(_session: Any, company_id: Any, capability: str) -> bool:
      asked.append((company_id, capability))
      return False

    monkeypatch.setattr(agi_kvittens_cron, "has_capability", not_entitled)
    assert (await jobs.run_agi_kvittenser())["processed"] == 0
    assert (asked, world.skv.calls) == ([(company, CAPABILITY.skatteverket)], [])


class TestGatewayRefusal:
  async def test_stops_the_run_at_the_first_refusal_of_the_client(self, world: World, company: str) -> None:
    for month in (5, 6, 7):
      await pending(world, company, month)
    world.skv.on(KVITTENSER, REFUSED_CLIENT)
    result = await jobs.run_agi_kvittenser()
    # Asked once: the answer cannot differ per declaration.
    assert len(world.skv.calls) == 1
    assert (result["gatewayRefused"], result["processed"], result["errors"]) == (True, 3, 0)
    assert [set(entry) for entry in result["results"]] == [{"declarationId", "period", "status"}] * 3
    assert {(entry["period"], entry["status"]) for entry in result["results"]} == {(f"20260{m}", "gateway_refused") for m in (5, 6, 7)}
    # A standing state on the operator's side, and nothing wrong with the connection.
    assert world.log.of("error") == []
    [(event, fields)] = world.log.of("warning")
    assert "gateway refuses the APIGW client" in event
    assert fields == {"issue": "#2226", "route": "direct", "pending": 3}
    assert ((await world.token_row(company)) or {})["status"] == "active"
    assert summary(world)["gatewayRefused"] is True

  async def test_a_refusal_of_our_client_does_not_starve_a_company_on_the_connector(self, world: World, company: str) -> None:
    canary = await world.company("556123-4568")
    await world.token(canary)
    for owner, month in ((company, 5), (canary, 6), (company, 7)):
      await pending(world, owner, month)
    world.configure(CONNECTOR_KEY="gnubok_ck_test", CONNECT_SKV_CANARY_COMPANIES=canary)

    def respond(call: Call) -> Any:
      return answer({"kvittenser": []}) if "/skv/api/" in call.path or "X-Upstream-Authorization" in call.headers else REFUSED_CLIENT

    world.skv.on(KVITTENSER, respond)
    result = await jobs.run_agi_kvittenser()
    assert {entry["period"]: entry["status"] for entry in result["results"]} == {
      "202605": "gateway_refused",
      "202606": "still_pending",
      "202607": "gateway_refused",
    }
    assert len(world.skv.calls) == 2
    assert len(world.log.of("warning")) == 1
    assert result["gatewayRefused"] is True

  async def test_an_ordinary_run_reports_gateway_refused_false_and_a_404_is_nothing_on_file(self, world: World, company: str) -> None:
    await pending(world, company)
    world.skv.on(KVITTENSER, answer({"message": "Resource not found"}, 404))
    result = await jobs.run_agi_kvittenser()
    assert (result["gatewayRefused"], result["stillPending"]) == (False, 1)
    assert world.log.of("warning") == []
    assert [row["outcome"] for row in await world.audit(company)] == ["ok"]


class TestFailures:
  async def test_every_other_access_denied_stays_in_the_error_path(self, world: World, company: str) -> None:
    decl = await pending(world, company)
    world.skv.on(KVITTENSER, answer("nej", 403))
    result = await jobs.run_agi_kvittenser()
    assert (result["processed"], result["errors"]) == (1, 1)
    # The code, never the generic sentence.
    assert result["results"] == [{"declarationId": decl, "period": "202605", "status": "error", "error": "ACCESS_DENIED"}]
    assert world.log.of("error") == []
    (failed, first), (report, second) = world.log.of("warning")
    assert (failed, first["declarationId"], first["companyId"]) == ("Reconciliation failed", decl, company)
    assert first["message"].startswith("Åtkomst nekad av Skatteverket (403)")
    assert (report, second["failureKinds"]) == ("agi kvittens: declarations could not be reconciled (kinds: ACCESS_DENIED)", {"ACCESS_DENIED": 1})
    assert ((await world.token_row(company)) or {})["status"] == "active"
    assert (summary(world)["errors"], summary(world)["failureKinds"]) == (1, {"ACCESS_DENIED": 1})

  async def test_flags_reconsent_codes_and_marks_the_connection(self, world: World, company: str) -> None:
    await pending(world, company)
    world.skv.on(KVITTENSER, answer({"message": "expired"}, 401))
    result = await jobs.run_agi_kvittenser()
    assert (result["expired"], result["results"][0]["status"], result["results"][0]["error"]) == (1, "expired_token", "SESSION_EXPIRED")
    token = await world.token_row(company)
    assert token
    assert token["status"] == "needs_reconsent"
    assert (world.log.of("error"), world.log.of("warning")) == ([], [])
    # The next run passes it over without a call.
    result = await jobs.run_agi_kvittenser()
    assert result["results"][0]["error"] == "needs_reconsent"
    assert len(world.skv.calls) == 1

  async def test_a_token_row_gone_mid_read_is_the_next_runs_business(self, world: World, company: str, monkeypatch: pytest.MonkeyPatch) -> None:
    await pending(world, company)
    real = agi_kvittens_reconcile.company_redovisare

    async def removes_the_token(session: Any, company_id: str) -> str | None:
      await session.execute(text("DELETE FROM skatteverket_tokens"))
      return await real(session, company_id)

    monkeypatch.setattr(agi_kvittens_reconcile, "company_redovisare", removes_the_token)
    result = await jobs.run_agi_kvittenser()
    assert (result["results"][0]["status"], result["results"][0]["error"], result["errors"]) == ("expired_token", "NOT_CONNECTED", 0)
    assert world.log.of("error") == []

  async def test_a_revoked_token_is_expired_and_its_row_is_gone(self, world: World, company: str) -> None:
    await pending(world, company)
    world.skv.on(KVITTENSER, answer("Token has been revoked", 401))
    result = await jobs.run_agi_kvittenser()
    assert (result["expired"], result["results"][0]["error"]) == (1, "TOKEN_REVOKED")
    assert await world.token_row(company) is None
    assert world.log.of("error") == []

  async def test_other_codes_are_reported_by_code_at_error_level_once_per_six_hours(self, world: World, company: str, clock: Clock) -> None:
    decl = await pending(world, company)
    world.skv.on(KVITTENSER, answer("Behörighet saknas", 403))
    report = (
      "agi kvittens: declarations could not be reconciled (kinds: BEHORIGHET_SAKNAS)",
      {
        "count": 1,
        "failureKinds": {"BEHORIGHET_SAKNAS": 1},
        "declarations": [{"declarationId": decl, "companyId": company, "code": "BEHORIGHET_SAKNAS"}],
      },
    )
    result = await jobs.run_agi_kvittenser()
    assert result["results"][0]["error"].startswith("Du har inte behörighet att agera")
    # 10:15 opens no six-hour window.
    assert world.log.of("error") == []
    assert world.log.of("warning")[-1] == report
    clock.set("2026-06-01T18:00:03+00:00")
    await jobs.run_agi_kvittenser()
    assert world.log.of("error") == [report]

  async def test_refused_reads_are_one_line_with_the_status_never_the_text(self, world: World, company: str, clock: Clock) -> None:
    ids = {await pending(world, company), await pending(world, company, 6)}
    world.skv.on(KVITTENSER, answer({"meddelandeTillAnvandare": "Fel för arbetsgivare 191212121212"}, 500))
    result = await jobs.run_agi_kvittenser()
    assert (result["errors"], result["results"][0]["error"]) == (2, "Fel för arbetsgivare 191212121212")
    assert world.log.of("error") == []
    [(event, fields)] = world.log.of("warning")
    assert event == "agi kvittens: declarations could not be reconciled (kinds: http_500)"
    assert {entry["declarationId"] for entry in fields["declarations"]} == ids
    assert all(entry["httpStatus"] == 500 for entry in fields["declarations"])
    assert "191212121212" not in str(world.log.lines)
    clock.set("2026-06-01T12:00:04+00:00")
    await jobs.run_agi_kvittenser()
    assert [event for event, _ in world.log.of("error")] == [event]

  async def test_a_generic_failure_is_reported_by_its_name(self, world: World, company: str) -> None:
    decl = await pending(world, company)
    world.skv.on(KVITTENSER, RuntimeError("something odd"))
    result = await jobs.run_agi_kvittenser()
    assert result["results"][0]["error"] == GENERIC
    assert world.log.of("error") == []
    assert world.log.of("warning")[-1][1] == {
      "count": 1,
      "failureKinds": {"RuntimeError": 1},
      "declarations": [{"declarationId": decl, "companyId": company, "code": "RuntimeError"}],
    }

  async def test_names_every_kind_in_the_message(self, world: World, company: str, clock: Clock) -> None:
    clock.set("2026-06-01T06:05:00+00:00")
    await pending(world, company)
    await pending(world, company, 6)
    answers: list[Any] = [KeyError("kvittenser is undefined"), answer("nej", 403)]

    def respond(_call: Call) -> Any:
      reply = answers.pop(0)
      if isinstance(reply, Exception):
        raise reply
      return reply

    world.skv.on(KVITTENSER, respond)
    await jobs.run_agi_kvittenser()
    [(event, fields)] = world.log.of("error")
    assert event == "agi kvittens: declarations could not be reconciled (kinds: ACCESS_DENIED, KeyError)"
    assert "is undefined" not in str(fields)


class TestBatch:
  async def test_starts_at_a_random_point_in_id_order_and_wraps_round(self, world: World, company: str, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = sorted([await pending(world, company, month) for month in (1, 2, 3, 4)])
    world.skv.on(KVITTENSER, answer({"kvittenser": []}))
    monkeypatch.setattr(agi_kvittens_cron, "uuid4", lambda: UUID(ids[1]))
    result = await jobs.run_agi_kvittenser()
    assert [entry["declarationId"] for entry in result["results"]] == [ids[2], ids[3], ids[0], ids[1]]
    monkeypatch.setattr(agi_kvittens_cron, "PENDING_BATCH", 3)
    result = await jobs.run_agi_kvittenser()
    assert [entry["declarationId"] for entry in result["results"]] == [ids[2], ids[3], ids[0]]

  async def test_starts_no_declaration_after_thirty_seconds(self, world: World, company: str, clock: Clock) -> None:
    for month in (5, 6):
      await pending(world, company, month)

    def slow(ms: int) -> Any:
      def respond(_call: Call) -> Any:
        clock.ms += ms
        return answer({"kvittenser": []})

      return respond

    world.skv.on(KVITTENSER, slow(29_999))
    assert (await jobs.run_agi_kvittenser())["processed"] == 2
    world.skv.on(KVITTENSER, slow(30_001))
    assert (await jobs.run_agi_kvittenser())["processed"] == 1
    assert len(world.skv.calls) == 3
