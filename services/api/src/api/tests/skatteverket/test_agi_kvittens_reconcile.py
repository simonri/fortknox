"""Port of src/extensions/general/skatteverket/__tests__/agi-kvittens-reconcile.test.ts. The TS mocked the token, the read, the
deadline and the mail, and recorded which tables were written: here Skatteverket is faked at the HTTP call and `Filing.written`
reads back what the reconciliation left in the database."""

from dataclasses import dataclass
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from api.skatteverket import agi_kvittens_reconcile
from api.skatteverket.agi_kvittens_reconcile import (
  AgiOutcome,
  GatewayRefused,
  PendingAgiDeclaration,
  declaration_kvittens,
  newest_agi_kvittens,
  promote_agi_declaration,
  reconcile_agi_declaration,
)
from api.skatteverket.auth_error import SkatteverketAuthError
from api.tests.banking.enable_banking_harness import RecordingLog
from api.tests.banking.ingest_world import failing_statement
from api.tests.salary.conftest import refuse
from api.tests.skatteverket.world import World, answer
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

KVITTENSER = "/kvittenser"
SIGNED = {"uuidKvittens": "uuid-1", "signeradAv": "191212121212", "signeradTid": "2026-06-01T10:00:00Z"}
CACHE = "agi_submission_202605"
ORIGINAL = {"uuidKvittens": "k-original", "signeradAv": "191212121212", "signeradTid": "2026-06-10T09:00:00Z"}
CORRECTION = {"uuidKvittens": "k-correction", "signeradAv": "191212121212", "signeradTid": "2026-06-20T14:00:00Z"}


def moment(value: str) -> datetime:
  return datetime.fromisoformat(value)


@dataclass
class Filing:
  """May's declaration awaiting signature, with its run, its cached submission state and its deadline."""

  world: World
  monkeypatch: pytest.MonkeyPatch
  company_id: str
  run_id: str
  decl: PendingAgiDeclaration
  log: RecordingLog

  def at(self, now: str) -> None:
    self.monkeypatch.setattr(agi_kvittens_reconcile, "time", SimpleNamespace(time=lambda: moment(now).timestamp()))

  def lists(self, *kvittenser: dict[str, Any]) -> None:
    self.world.skv.on(KVITTENSER, answer({"kvittenser": list(kvittenser)}))

  async def run(self, status: str = "corrected", filed: str | None = None) -> str:
    return await self.world.insert(
      "salary_runs",
      company_id=self.company_id,
      user_id=self.world.user.id,
      period_year=2026,
      period_month=5,
      payment_date=date(2026, 5, 25),
      status=status,
      agi_submitted_at=moment(filed) if filed else None,
    )

  async def reconcile(self, by: Any = "cron", **options: Any) -> AgiOutcome | GatewayRefused:
    return await reconcile_agi_declaration(self.world.session, self.decl, reconciled_by=by, **options)

  async def promote(self, kvittens: dict[str, Any], **options: Any) -> AgiOutcome:
    """The interactive check's promotion: the user is looking at the panel, so nobody is mailed."""
    user = str(self.world.user.id)
    return await promote_agi_declaration(
      self.world.session, self.decl, kvittens, reconciled_by="interactive", submitted_by=user, notify_user_id=None, **options
    )

  async def one(self, sql: str) -> Any:
    return (await self.world.session.execute(text(sql), {"c": self.company_id, "d": self.decl.id, "r": self.run_id})).one()

  async def written(self) -> set[str]:
    """What moved: the kept receipts, the declaration, its run's stamp, the cached state and the deadline."""
    row = await self.one("""
      SELECT EXISTS (SELECT 1 FROM agi_kvittenser WHERE company_id = :c) AS agi_kvittenser,
        (SELECT status = 'submitted' FROM agi_declarations WHERE id = :d) AS agi_declarations,
        (SELECT agi_submitted_at IS NOT NULL FROM salary_runs WHERE id = :r) AS salary_runs,
        NOT EXISTS (SELECT 1 FROM extension_data WHERE company_id = :c AND key = 'agi_submission_202605') AS extension_data,
        (SELECT status = 'confirmed' FROM deadlines WHERE company_id = :c) AS deadlines
    """)
    return {table for table, moved in row._mapping.items() if moved}


FILED = {"agi_declarations", "salary_runs", "extension_data", "deadlines"}


@pytest_asyncio.fixture
async def filing(world: World, monkeypatch: pytest.MonkeyPatch) -> Filing:
  company_id = await world.company("556123-4567")
  await world.token(company_id)
  owner = {"company_id": company_id, "user_id": world.user.id}
  filing = Filing(world, monkeypatch, company_id, "", PendingAgiDeclaration("", company_id, None, 2026, 5), RecordingLog())
  monkeypatch.setattr(agi_kvittens_reconcile, "log", filing.log)
  filing.run_id = await filing.run("booked")
  declaration_id = await world.insert(
    "agi_declarations",
    **owner,
    salary_run_id=filing.run_id,
    period_year=2026,
    period_month=5,
    xml_content="<xml/>",
    individuppgifter="[]",
    status="pending_signature",
  )
  filing.decl = PendingAgiDeclaration(declaration_id, company_id, filing.run_id, 2026, 5)
  await world.insert(
    "deadlines", **owner, title="AGI maj", due_date=date(2026, 6, 12), deadline_type="tax", tax_deadline_type="arbetsgivardeklaration", tax_period="2026-05"
  )
  await world.put_extension_value(company_id, CACHE, {"status": "awaiting_signing"})
  # The kvittens is signed 2026-06-01T10:00Z and observed the next morning: a fresh receipt.
  filing.at("2026-06-02T08:00:00+00:00")
  filing.lists(SIGNED)
  return filing


async def taken_by_another_run(filing: Filing) -> None:
  await filing.world.session.execute(
    text("UPDATE agi_declarations SET status = 'submitted', kvittensnummer = 'uuid-first' WHERE id = :id"), {"id": filing.decl.id}
  )


class TestClaim:
  async def test_promotes_the_declaration_and_runs_all_side_effects(self, filing: Filing) -> None:
    assert await filing.reconcile() == AgiOutcome("signed", kvittensnummer="uuid-1")
    assert await filing.written() == {"agi_kvittenser", *FILED}
    assert len(filing.world.mail.sent) == 1

  @pytest.mark.parametrize("status", ["generated", "exported"])
  async def test_a_background_run_only_claims_a_declaration_awaiting_signature(self, filing: Filing, status: str) -> None:
    await filing.world.session.execute(text("UPDATE agi_declarations SET status = :s WHERE id = :id"), {"s": status, "id": filing.decl.id})
    assert await filing.reconcile() == AgiOutcome("already_claimed")
    assert await filing.written() == {"agi_kvittenser"}

  async def test_already_claimed_runs_no_side_effects(self, filing: Filing) -> None:
    await taken_by_another_run(filing)
    assert await filing.reconcile("post-connect") == AgiOutcome("already_claimed")
    # The receipt is kept; the declaration is as the other run left it, and nothing else moved.
    assert await filing.written() == {"agi_kvittenser", "agi_declarations"}
    assert (await filing.one("SELECT kvittensnummer FROM agi_declarations WHERE id = :d")).kvittensnummer == "uuid-first"
    assert filing.world.mail.sent == []

  async def test_a_failed_claim_is_an_error_without_side_effects(self, filing: Filing) -> None:
    await refuse(filing.world.session, "agi_declarations", when="BEFORE UPDATE", message="connection reset")
    assert await filing.reconcile() == AgiOutcome("error", "Kunde inte uppdatera deklarationen: connection reset")
    assert await filing.written() == {"agi_kvittenser"}
    assert filing.world.mail.sent == []

  async def test_still_signed_when_the_run_stamp_fails(self, filing: Filing) -> None:
    await refuse(filing.world.session, "salary_runs", when="BEFORE UPDATE", message="row locked")
    assert await filing.reconcile() == AgiOutcome("signed", kvittensnummer="uuid-1")
    assert await filing.written() == {"agi_kvittenser", *FILED} - {"salary_runs"}
    assert len(filing.world.mail.sent) == 1
    # Nothing revisits a submitted declaration: the missing stamp is an error (accounted#115).
    assert ["agi_submitted_at stamp failed" in event for event, _ in filing.log.calls["error"]] == [True]

  async def test_keeps_every_receipt_listed_and_a_reread_adds_none(self, filing: Filing) -> None:
    original = {"uuidKvittens": "uuid-0", "signeradAv": "191212121212", "signeradTid": "2026-05-12T09:00:00Z"}
    filing.lists(SIGNED, original, original)
    assert await filing.reconcile() == AgiOutcome("signed", kvittensnummer="uuid-1")
    assert await filing.reconcile("post-connect") == AgiOutcome("already_claimed")
    rows = await filing.world.session.execute(
      text("SELECT company_id::text, uuid_kvittens, signerad_tid, receipt, recorded_by FROM agi_kvittenser ORDER BY signerad_tid DESC")
    )
    assert rows.all() == [
      (filing.company_id, "uuid-1", moment(SIGNED["signeradTid"]), SIGNED, "cron"),
      (filing.company_id, "uuid-0", moment(original["signeradTid"]), original, "cron"),
    ]

  async def test_receipts_that_cannot_be_kept_leave_the_declaration_pending(self, filing: Filing) -> None:
    await refuse(filing.world.session, "agi_kvittenser", when="BEFORE INSERT", message="connection reset")
    assert await filing.reconcile() == AgiOutcome("error", "Kunde inte spara kvittensen: connection reset")
    assert await filing.written() == set()
    assert filing.world.mail.sent == []

  async def test_still_pending_without_a_kvittens(self, filing: Filing) -> None:
    filing.lists()
    assert await filing.reconcile() == AgiOutcome("still_pending")
    assert await filing.written() == set()


class TestGatewayRefusal:
  async def test_gateway_refused_touches_nothing(self, filing: Filing) -> None:
    filing.world.skv.on(KVITTENSER, answer({"error": "Invalid client id or secret"}, 401))
    assert await filing.reconcile() == GatewayRefused("direct", asked=True)
    assert await filing.written() == set()
    assert filing.world.mail.sent == []

  async def test_a_route_already_seen_refused_is_not_asked_again(self, filing: Filing) -> None:
    assert await filing.reconcile(refused_routes={"direct"}) == GatewayRefused("direct", asked=False)
    assert filing.world.skv.calls == []
    assert await filing.written() == set()

  async def test_still_asks_when_only_the_other_route_was_refused(self, filing: Filing) -> None:
    assert await filing.reconcile(refused_routes={"connector"}) == AgiOutcome("signed", kvittensnummer="uuid-1")
    assert len(filing.world.skv.calls) == 1

  @pytest.mark.parametrize(("reply", "code"), [(answer("expired", 401), "SESSION_EXPIRED"), (answer("Nekad", 403), "ACCESS_DENIED")])
  async def test_every_other_auth_error_reaches_the_caller(self, filing: Filing, reply: Any, code: str) -> None:
    filing.world.skv.on(KVITTENSER, reply)
    with pytest.raises(SkatteverketAuthError) as raised:
      await filing.reconcile()
    assert raised.value.code == code


class TestLateKvittens:
  async def test_signed_in_june_and_seen_in_september_heals_completely_without_a_mail(self, filing: Filing) -> None:
    filing.at("2026-09-21T14:30:00+00:00")
    assert await filing.reconcile("post-connect") == AgiOutcome("signed", kvittensnummer="uuid-1")
    assert await filing.written() == {"agi_kvittenser", *FILED}
    assert filing.world.mail.sent == []

  async def test_still_notifies_inside_the_week(self, filing: Filing) -> None:
    filing.at("2026-06-07T10:00:00+00:00")
    await filing.reconcile()
    assert len(filing.world.mail.sent) == 1

  async def test_an_unknown_signing_time_is_not_a_stale_one(self, filing: Filing) -> None:
    filing.at("2026-09-21T14:30:00+00:00")
    filing.lists({"uuidKvittens": "uuid-1", "signeradAv": "191212121212"})
    before = datetime.now(UTC)
    await filing.reconcile()
    assert len(filing.world.mail.sent) == 1
    # The reconciliation's own time, marked as the estimate it is.
    row = await filing.one("SELECT submitted_at, response_data FROM agi_declarations WHERE id = :d")
    assert before <= row.submitted_at <= datetime.now(UTC)
    assert (row.response_data["signeradTid"], row.response_data["submittedAtEstimated"]) == (None, True)

  async def test_a_second_observer_runs_no_side_effect_again(self, filing: Filing) -> None:
    filing.at("2026-09-21T14:30:00+00:00")
    await filing.reconcile("post-connect")
    # Put back what the first run cleared and confirmed: the second must leave both alone.
    await filing.world.put_extension_value(filing.company_id, CACHE, {"status": "awaiting_signing"})
    await filing.world.session.execute(
      text("UPDATE deadlines SET status = 'submitted', is_completed = false, completed_at = NULL WHERE company_id = :c"), {"c": filing.company_id}
    )
    assert await filing.reconcile() == AgiOutcome("already_claimed")
    assert await filing.written() == {"agi_kvittenser", "agi_declarations", "salary_runs"}


class TestInteractivePromotion:
  @pytest.mark.parametrize("status", ["pending_signature", "generated", "exported"])
  async def test_runs_the_side_effects_but_mails_nobody(self, filing: Filing, status: str) -> None:
    notified: list[Any] = []

    async def notify(_session: Any, notification: Any) -> None:
      notified.append(notification)

    filing.monkeypatch.setattr(agi_kvittens_reconcile, "send_kvittens_notification", notify)
    await filing.world.session.execute(text("UPDATE agi_declarations SET status = :s WHERE id = :id"), {"s": status, "id": filing.decl.id})
    outcome = await filing.promote(SIGNED, from_statuses=("pending_signature", "generated", "exported"))
    assert outcome == AgiOutcome("signed", kvittensnummer="uuid-1")
    assert await filing.written() == FILED
    assert notified == []

  async def test_loses_the_claim_quietly_when_the_cron_was_first(self, filing: Filing) -> None:
    await taken_by_another_run(filing)
    assert await filing.promote(SIGNED) == AgiOutcome("already_claimed")
    assert await filing.written() == {"agi_declarations"}

  async def test_refuses_a_kvittens_without_a_number(self, filing: Filing) -> None:
    assert (await filing.promote({**SIGNED, "uuidKvittens": None})).status == "error"
    assert await filing.written() == set()


class TestCorrection:
  """Skatteverket lists every kvittens of the period: until the correction is signed that is only the original's, which must
  never be claimed for the correction."""

  @pytest_asyncio.fixture(autouse=True)
  async def _observed(self, filing: Filing) -> None:
    filing.at("2026-06-20T14:05:00+00:00")

  async def test_stays_pending_while_only_the_originals_kvittens_is_listed(self, filing: Filing) -> None:
    await filing.run(filed=ORIGINAL["signeradTid"])
    filing.lists(ORIGINAL)
    assert await filing.reconcile() == AgiOutcome("still_pending")
    assert await filing.written() == {"agi_kvittenser"}
    assert filing.world.mail.sent == []

  @pytest.mark.parametrize("kvittenser", [(ORIGINAL, CORRECTION), (CORRECTION, ORIGINAL)], ids=["oldest first", "newest first"])
  async def test_is_promoted_on_its_own_kvittens_once_signed(self, filing: Filing, kvittenser: tuple[dict[str, Any], ...]) -> None:
    original_run = await filing.run(filed=ORIGINAL["signeradTid"])
    filing.lists(*kvittenser)
    assert await filing.reconcile() == AgiOutcome("signed", kvittensnummer="k-correction")
    row = await filing.one("SELECT status, kvittensnummer, submitted_at FROM agi_declarations WHERE id = :d")
    assert tuple(row) == ("submitted", "k-correction", moment(CORRECTION["signeradTid"]))
    # The correction run gets the correction's signing moment; the original keeps its own.
    stamps = await filing.world.session.execute(text("SELECT id::text, agi_submitted_at FROM salary_runs WHERE company_id = :c"), {"c": filing.company_id})
    assert set(stamps.all()) == {
      (filing.run_id, moment(CORRECTION["signeradTid"])),
      (original_run, moment(ORIGINAL["signeradTid"])),
    }

  async def test_a_month_without_another_filing_takes_the_newest(self, filing: Filing) -> None:
    older = {"uuidKvittens": "k-older", "signeradTid": "2026-06-01T08:00:00Z"}
    newer = {"uuidKvittens": "k-newer", "signeradTid": "2026-06-02T08:00:00Z"}
    await filing.run()
    assert await declaration_kvittens(filing.world.session, filing.company_id, filing.run_id, [older, newer]) == newer

  @pytest.mark.parametrize(
    ("read", "message"),
    [
      ("SELECT period_year, period_month FROM salary_runs", "Kunde inte läsa lönekörningen: connection reset"),
      ("SELECT max(agi_submitted_at) FROM salary_runs", "Kunde inte läsa månadens tidigare inlämningar: connection reset"),
    ],
  )
  async def test_an_error_not_still_pending_when_the_months_runs_cannot_be_read(self, filing: Filing, read: str, message: str) -> None:
    filing.lists(ORIGINAL, CORRECTION)
    async with failing_statement(filing.world.session, read, "connection reset"):
      assert await filing.reconcile() == AgiOutcome("error", message)
    assert await filing.written() == {"agi_kvittenser"}

  async def test_refuses_an_untimed_kvittens_when_the_month_has_an_earlier_filing(self, filing: Filing) -> None:
    await filing.run(filed=ORIGINAL["signeradTid"])
    assert await declaration_kvittens(filing.world.session, filing.company_id, filing.run_id, [{"uuidKvittens": "k-untimed"}]) is None


class TestNewest:
  async def test_the_latest_signing_time_skipping_the_unnumbered_else_list_order(self) -> None:
    a = {"uuidKvittens": "a", "signeradTid": "2026-06-01T08:00:00Z"}
    b = {"uuidKvittens": "b", "signeradTid": "2026-06-03T08:00:00Z"}
    unnumbered = {"signeradTid": "2026-06-09T08:00:00Z"}
    untimed = {"uuidKvittens": "c"}
    assert newest_agi_kvittens([a, unnumbered, b]) is b
    assert newest_agi_kvittens([untimed, a]) is a
    assert newest_agi_kvittens([untimed, {"uuidKvittens": "d"}]) is untimed
    assert newest_agi_kvittens([unnumbered]) is None
    assert newest_agi_kvittens(None) is None
