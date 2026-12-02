"""Port of src/lib/webhooks/__tests__/verification.test.ts: the endpoint ownership handshake (ADA CASA 7.1.2).

The TS recorded the PostgREST chains of a Supabase stub; here the writes go to real webhooks rows and the assertions
read the rows back (the conditional-update filters are exercised by changing the row under the attempt).
"""

import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.bookkeeping.actor_context import CommitActor
from api.tests.events.conftest import Tenant, insert_webhook
from api.webhooks.pinned_fetch import PinnedFetchInit, PinnedOk, PinnedRedirectBlocked, PinnedTimeout, PinnedTransportError, PinnedUnsafeUrl
from api.webhooks.signing import SignatureVerified, verify_signature_header
from api.webhooks.verification import (
  MANUAL_VERIFY_COOLDOWN_SECONDS,
  MAX_AUTOMATIC_ATTEMPTS,
  VERIFICATION_BACKOFF_SECONDS,
  VERIFICATION_EVENT_TYPE,
  ApiKeyActor,
  CronActor,
  ManualVerificationResult,
  OutcomeFailed,
  OutcomeSuperseded,
  OutcomeVerified,
  VerdictFailed,
  VerdictOk,
  VerifiableWebhook,
  attempt_webhook_verification,
  build_verification_request,
  evaluate_verification_response,
  generate_challenge,
  next_automatic_attempt_at,
  run_due_verifications,
  verification_allows_delivery,
  verify_webhook_now,
  webhook_verification_status,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

NOW = datetime(2026, 10, 1, 10, 0, tzinfo=UTC)
SECRET = "whsec_test_secret"
WEBHOOK_ID = "22222222-2222-4222-8222-222222222222"
URL = "https://receiver.example.com/hook"
CI_KEY = CommitActor(type="api_key", label="CI key")


def ok(status: int, body: str, truncated: bool = False) -> PinnedOk:
  return PinnedOk(status=status, headers={"content-type": "application/json"}, body=body, body_truncated=truncated, pinned_address="203.0.113.10")


class Receiver:
  """A pinned fetch double; by default it implements the contract (echo data.object.challenge)."""

  def __init__(self, status: int = 200, result: Any = None) -> None:
    self.calls: list[tuple[str, PinnedFetchInit]] = []
    self.status = status
    self.result = result

  async def __call__(self, url: str, init: PinnedFetchInit) -> Any:
    self.calls.append((url, init))
    if self.result is not None:
      return self.result
    sent = json.loads(init.body)
    return ok(self.status, json.dumps({"challenge": sent["data"]["object"]["challenge"]}))


async def make_webhook(session: AsyncSession, tenant: Tenant, **kw: Any) -> VerifiableWebhook:
  webhook_id = await insert_webhook(session, tenant.company_id, url=kw.pop("url", URL), secret=SECRET, verified=False, **kw)
  # An unverified endpoint the cron considers due.
  await session.execute(text("UPDATE webhooks SET verification_next_attempt_at = :now WHERE id = :id"), {"now": NOW - timedelta(minutes=1), "id": webhook_id})
  return VerifiableWebhook(
    id=webhook_id,
    company_id=tenant.company_id,
    webhook_url=URL,
    secret=SECRET,
    api_version_pinned="2026-05-12",
    verification_attempts=0,
    verification_grace_ends_at=None,
  )


async def webhook_row(session: AsyncSession, webhook_id: UUID) -> Any:
  return (await session.execute(text("SELECT * FROM webhooks WHERE id = :id"), {"id": webhook_id})).one()


async def audit_rows(session: AsyncSession, webhook_id: UUID) -> list[Any]:
  return (
    await session.execute(text("SELECT * FROM audit_log WHERE table_name = 'webhooks' AND record_id = :id AND actor_type <> 'user'"), {"id": webhook_id})
  ).all()


class TestStatusAndGate:
  def test_derives_the_four_states_from_the_timestamps(self) -> None:
    assert webhook_verification_status({"verified_at": NOW, "verification_grace_ends_at": None}, NOW) == "verified"
    assert webhook_verification_status({"verified_at": None, "verification_grace_ends_at": None}, NOW) == "pending"
    assert webhook_verification_status({"verified_at": None, "verification_grace_ends_at": "2026-10-15T00:00:00Z"}, NOW) == "grace_period"
    assert webhook_verification_status({"verified_at": None, "verification_grace_ends_at": "2026-09-30T00:00:00Z"}, NOW) == "paused"

  def test_lets_events_through_only_for_verified_endpoints_and_legacy_ones_inside_their_window(self) -> None:
    assert verification_allows_delivery({"verified_at": NOW, "verification_grace_ends_at": None}, NOW) is True
    assert verification_allows_delivery({"verified_at": None, "verification_grace_ends_at": "2026-10-15T00:00:00Z"}, NOW) is True
    # A brand-new endpoint gets nothing before it passes.
    assert verification_allows_delivery({"verified_at": None, "verification_grace_ends_at": None}, NOW) is False
    # The window closes on time, with no job flipping state.
    assert verification_allows_delivery({"verified_at": None, "verification_grace_ends_at": NOW}, NOW) is False


class TestNextAutomaticAttemptAt:
  def test_follows_1m_5m_30m_2h_12h_then_daily(self) -> None:
    delays = [(n - NOW).total_seconds() if (n := next_automatic_attempt_at(a, NOW, None)) else None for a in range(1, 8)]
    assert delays == [60, 300, 1800, 7200, 43200, 86400, 86400]
    assert VERIFICATION_BACKOFF_SECONDS[-1] == 86400

  def test_stops_after_the_automatic_budget_when_no_grace_window_is_running(self) -> None:
    assert next_automatic_attempt_at(MAX_AUTOMATIC_ATTEMPTS, NOW, None) is None
    assert next_automatic_attempt_at(MAX_AUTOMATIC_ATTEMPTS, NOW, "2026-09-01T00:00:00Z") is None

  def test_keeps_trying_daily_while_a_grace_window_is_open(self) -> None:
    assert next_automatic_attempt_at(25, NOW, "2026-10-20T00:00:00Z") == NOW + timedelta(days=1)


class TestBuildVerificationRequest:
  def test_signs_a_webhook_verification_envelope_with_the_webhook_secret(self) -> None:
    challenge = generate_challenge()
    attempt = "33333333-3333-4333-8333-333333333333"
    request = build_verification_request(webhook_id=WEBHOOK_ID, api_version="2026-05-12", secret=SECRET, challenge=challenge, attempt_id=attempt, now=NOW)
    created = int(NOW.timestamp())
    assert json.loads(request.body) == {
      "id": attempt,
      "type": VERIFICATION_EVENT_TYPE,
      "api_version": "2026-05-12",
      "created": created,
      "data": {"object": {"webhook_id": WEBHOOK_ID, "challenge": challenge}},
      "previous_attributes": None,
    }
    # JSON.stringify's layout: no spaces, insertion order.
    assert request.body.startswith('{"id":"33333333')
    assert request.headers["X-Gnubok-Event"] == "webhook.verification"
    assert request.headers["X-Gnubok-Delivery"] == attempt
    verified = verify_signature_header(header=request.headers["X-Gnubok-Signature"], raw_body=request.body, secret=SECRET, now_seconds=created)
    assert verified == SignatureVerified(timestamp=created)

  def test_draws_a_fresh_256_bit_challenge_every_time(self) -> None:
    a, b = generate_challenge(), generate_challenge()
    assert a != b
    assert len(base64.urlsafe_b64decode(a + "=")) == 32


class TestEvaluateVerificationResponse:
  challenge = "c" * 43

  def test_accepts_any_2xx_whose_json_body_echoes_the_challenge_at_the_top_level(self) -> None:
    assert evaluate_verification_response(ok(200, json.dumps({"challenge": self.challenge})), self.challenge) == VerdictOk()
    assert evaluate_verification_response(ok(201, json.dumps({"challenge": self.challenge, "extra": 1})), self.challenge) == VerdictOk()

  def test_refuses_a_wrong_echo(self) -> None:
    assert evaluate_verification_response(ok(200, json.dumps({"challenge": "nope"})), self.challenge) == VerdictFailed("challenge_mismatch")

  def test_refuses_a_generic_acknowledgement_and_a_verbatim_echo_of_the_request_body(self) -> None:
    assert evaluate_verification_response(ok(200, json.dumps({"ok": True})), self.challenge).reason == "challenge_missing"  # type: ignore[union-attr]
    request_body = json.dumps({"type": "webhook.verification", "data": {"object": {"webhook_id": WEBHOOK_ID, "challenge": self.challenge}}})
    assert evaluate_verification_response(ok(200, request_body), self.challenge).reason == "challenge_missing"  # type: ignore[union-attr]
    assert evaluate_verification_response(ok(200, self.challenge), self.challenge).reason == "response_not_json"  # type: ignore[union-attr]

  def test_refuses_non_2xx_answers_even_when_they_carry_the_challenge(self) -> None:
    assert evaluate_verification_response(ok(404, json.dumps({"challenge": self.challenge})), self.challenge) == VerdictFailed("http_404")
    assert evaluate_verification_response(ok(500, json.dumps({"challenge": self.challenge})), self.challenge).reason == "http_500"  # type: ignore[union-attr]

  def test_refuses_timeouts_redirects_transport_errors_unsafe_urls_and_oversized_bodies(self) -> None:
    c = self.challenge
    assert evaluate_verification_response(PinnedTimeout(detail="x", pinned_address="203.0.113.10"), c) == VerdictFailed("timeout")
    assert evaluate_verification_response(PinnedRedirectBlocked(status=302, detail="x", pinned_address="203.0.113.10"), c).reason == "redirect_blocked"  # type: ignore[union-attr]
    assert evaluate_verification_response(PinnedTransportError(detail="ECONNRESET", pinned_address=None), c) == VerdictFailed("transport_error", "ECONNRESET")
    assert evaluate_verification_response(PinnedUnsafeUrl(reason="private_address", detail="10.0.0.1"), c).reason == "url_unsafe:private_address"  # type: ignore[union-attr]
    assert evaluate_verification_response(ok(200, '{"challenge":"', truncated=True), c).reason == "response_too_large"  # type: ignore[union-attr]


class TestAttemptWebhookVerification:
  @pytest.mark.asyncio
  async def test_verifies_on_a_correct_echo_and_audits_it(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook = await make_webhook(session, tenant)
    receiver = Receiver()
    outcome = await attempt_webhook_verification(session, webhook, CronActor(), now=NOW, pinned_fetch_impl=receiver)
    assert outcome == OutcomeVerified(verified_at=NOW)
    [(url, init)] = receiver.calls
    assert url == URL and init.headers["X-Gnubok-Event"] == "webhook.verification" and init.timeout_ms == 10_000
    row = await webhook_row(session, webhook.id)
    assert (row.verified_at, row.verification_attempts, row.verification_last_error, row.verification_next_attempt_at) == (NOW, 1, None, None)
    [audit] = await audit_rows(session, webhook.id)
    assert (audit.company_id, audit.table_name, audit.record_id, audit.actor_type, audit.actor_label) == (
      tenant.company_id,
      "webhooks",
      webhook.id,
      "cron",
      "webhook-verification",
    )

  @pytest.mark.asyncio
  async def test_audit_row_holds_the_same_instant_as_the_stored_verified_at(self, session: AsyncSession, tenant: Tenant) -> None:
    # TS writes verified_at and the audit row's new_state.verified_at from the one now.toISOString(): a sub-millisecond
    # `now` is floored, as a JS Date holds it, so the column and the audit row agree.
    webhook = await make_webhook(session, tenant)
    now = NOW + timedelta(microseconds=123_456)
    outcome = await attempt_webhook_verification(session, webhook, CronActor(), now=now, pinned_fetch_impl=Receiver())
    assert outcome == OutcomeVerified(verified_at=NOW + timedelta(milliseconds=123))
    row = await webhook_row(session, webhook.id)
    [audit] = await audit_rows(session, webhook.id)
    assert audit.new_state == {"webhook_url": URL, "verified_at": "2026-10-01T10:00:00.123Z"}
    assert row.verified_at == datetime.fromisoformat(audit.new_state["verified_at"]) == row.verification_last_attempt_at

  @pytest.mark.asyncio
  async def test_records_a_failure_and_schedules_the_next_automatic_attempt(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook = await make_webhook(session, tenant)
    await session.execute(text("UPDATE webhooks SET verification_attempts = 2 WHERE id = :id"), {"id": webhook.id})
    webhook = _with_attempts(webhook, 2)
    outcome = await attempt_webhook_verification(
      session, webhook, CronActor(), now=NOW, pinned_fetch_impl=Receiver(result=ok(200, json.dumps({"challenge": "wrong"})))
    )
    assert outcome == OutcomeFailed(reason="challenge_mismatch", error="challenge_mismatch", next_attempt_at=NOW + timedelta(seconds=1800))
    row = await webhook_row(session, webhook.id)
    assert (row.verification_attempts, row.verification_last_error, row.verification_last_attempt_at, row.verified_at) == (3, "challenge_mismatch", NOW, None)
    assert await audit_rows(session, webhook.id) == []

  @pytest.mark.asyncio
  async def test_records_nothing_and_reports_superseded_when_the_url_changed_mid_attempt(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook = await make_webhook(session, tenant)
    receiver = Receiver()

    async def change_url_then_answer(url: str, init: PinnedFetchInit) -> Any:
      await session.execute(text("UPDATE webhooks SET webhook_url = 'https://new.example.com/h' WHERE id = :id"), {"id": webhook.id})
      return await receiver(url, init)

    outcome = await attempt_webhook_verification(
      session, webhook, ApiKeyActor(user_id=tenant.user_id, api_key_id=None, credential=CI_KEY), now=NOW, pinned_fetch_impl=change_url_then_answer
    )
    assert outcome == OutcomeSuperseded()
    assert (await webhook_row(session, webhook.id)).verified_at is None
    assert await audit_rows(session, webhook.id) == []

  @pytest.mark.asyncio
  async def test_treats_a_404_or_a_timeout_as_a_failed_attempt(self, session: AsyncSession, tenant: Tenant) -> None:
    for result in (ok(404, "not found"), PinnedTimeout(detail="timed out", pinned_address="203.0.113.10")):
      webhook = await make_webhook(session, tenant)
      outcome = await attempt_webhook_verification(session, webhook, CronActor(), now=NOW, pinned_fetch_impl=Receiver(result=result))
      assert outcome.kind == "failed"


def _with_attempts(webhook: VerifiableWebhook, attempts: int) -> VerifiableWebhook:
  from dataclasses import replace

  return replace(webhook, verification_attempts=attempts)


class TestRunDueVerifications:
  @pytest.mark.asyncio
  async def test_claims_each_due_row_with_a_lease_and_skips_rows_another_run_claimed(
    self, session: AsyncSession, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    ours = await make_webhook(session, tenant)
    other = await make_webhook(session, tenant, url="https://other.example.com/h")
    # Both rows are due; the other one is claimed by a concurrent run between this run's select and its claim.
    original_execute = session.execute
    claimed_by_other = False

    async def execute(statement: Any, params: Any = None, **kw: Any) -> Any:
      nonlocal claimed_by_other
      if not claimed_by_other and "verification_next_attempt_at = :lease" in str(statement):
        claimed_by_other = True
        await original_execute(
          text("UPDATE webhooks SET verification_next_attempt_at = :later WHERE id = :id"), {"later": NOW + timedelta(minutes=5), "id": other.id}
        )
      return await original_execute(statement, params, **kw)

    monkeypatch.setattr(session, "execute", execute)
    receiver = Receiver()
    summary = await run_due_verifications(session, now=NOW, pinned_fetch_impl=receiver)
    monkeypatch.undo()

    assert summary.to_dict() == {"picked": 2, "verified": 1, "failed": 0, "skipped": 1}
    assert [url for url, _ in receiver.calls] == [URL]
    row = await webhook_row(session, ours.id)
    assert row.verified_at == NOW
    # The claim stamped the attempt; the lease was then cleared by the verification.
    assert row.verification_last_attempt_at == NOW

  @pytest.mark.asyncio
  async def test_claim_moves_next_attempt_onto_a_five_minute_lease(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook = await make_webhook(session, tenant)

    async def hang_up(url: str, init: PinnedFetchInit) -> Any:
      row = await webhook_row(session, webhook.id)
      assert row.verification_next_attempt_at == NOW + timedelta(seconds=300)
      raise RuntimeError("worker died mid-attempt")

    summary = await run_due_verifications(session, now=NOW, pinned_fetch_impl=hang_up)
    assert summary.to_dict() == {"picked": 1, "verified": 0, "failed": 1, "skipped": 0}
    # The lease stays, so the next tick after it expires retries.
    assert (await webhook_row(session, webhook.id)).verification_next_attempt_at == NOW + timedelta(seconds=300)

  @pytest.mark.asyncio
  async def test_stores_timestamps_at_millisecond_precision(self, session: AsyncSession, tenant: Tenant) -> None:
    # The cron calls run_due_verifications without `now` (jobs.py): the default clock is a JS Date's, whole
    # milliseconds, for the claim, the lease and the recorded outcome alike.
    verified = await make_webhook(session, tenant)
    failing = await make_webhook(session, tenant, url="https://other.example.com/hook")
    leased: list[Any] = []

    async def receiver(url: str, init: PinnedFetchInit) -> Any:
      if url == URL:
        return await Receiver()(url, init)
      leased.append(await webhook_row(session, failing.id))
      return ok(500, "")

    await session.execute(
      text("UPDATE webhooks SET verification_next_attempt_at = now() - interval '1 minute' WHERE id IN (:a, :b)"), {"a": verified.id, "b": failing.id}
    )
    summary = await run_due_verifications(session, pinned_fetch_impl=receiver)
    assert (summary.verified, summary.failed) == (1, 1)
    [lease_row] = leased
    v = await webhook_row(session, verified.id)
    f = await webhook_row(session, failing.id)
    stamps = [lease_row.verification_next_attempt_at, lease_row.verification_last_attempt_at, v.verified_at, v.verification_last_attempt_at]
    stamps += [f.verification_last_attempt_at, f.verification_next_attempt_at]
    assert all(t is not None and t.microsecond % 1000 == 0 for t in stamps), stamps

  @pytest.mark.asyncio
  async def test_does_nothing_when_no_handshake_is_due(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook = await make_webhook(session, tenant)
    await session.execute(
      text("UPDATE webhooks SET verification_next_attempt_at = :later WHERE id = :id"), {"later": NOW + timedelta(hours=1), "id": webhook.id}
    )
    await session.execute(text("UPDATE webhooks SET verification_next_attempt_at = :later WHERE verified_at IS NULL"), {"later": NOW + timedelta(hours=1)})
    receiver = Receiver()
    summary = await run_due_verifications(session, now=NOW, pinned_fetch_impl=receiver)
    assert summary.to_dict() == {"picked": 0, "verified": 0, "failed": 0, "skipped": 0}
    assert receiver.calls == []


class TestVerifyWebhookNow:
  async def call(self, session: AsyncSession, tenant: Tenant, webhook_id: UUID, receiver: Any) -> ManualVerificationResult:
    return await verify_webhook_now(
      session,
      company_id=tenant.company_id,
      webhook_id=webhook_id,
      user_id=tenant.user_id,
      api_key_id=None,
      credential=CI_KEY,
      now=NOW,
      pinned_fetch_impl=receiver,
    )

  @pytest.mark.asyncio
  async def test_reports_not_found_and_disabled_without_contacting_anything(self, session: AsyncSession, tenant: Tenant) -> None:
    receiver = Receiver()
    assert (await self.call(session, tenant, uuid4(), receiver)).kind == "not_found"
    webhook = await make_webhook(session, tenant, active=False)
    assert (await self.call(session, tenant, webhook.id, receiver)).kind == "disabled"
    assert receiver.calls == []

  @pytest.mark.asyncio
  async def test_answers_an_already_verified_webhook_without_contacting_it(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook_id = await insert_webhook(session, tenant.company_id, verified=True)
    receiver = Receiver()
    assert (await self.call(session, tenant, webhook_id, receiver)).kind == "already_verified"
    assert receiver.calls == []

  @pytest.mark.asyncio
  async def test_refuses_a_repeat_inside_the_cooldown_with_the_seconds_left(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook = await make_webhook(session, tenant)
    await session.execute(text("UPDATE webhooks SET verification_last_attempt_at = :t WHERE id = :id"), {"t": NOW - timedelta(seconds=3), "id": webhook.id})
    receiver = Receiver()
    assert await self.call(session, tenant, webhook.id, receiver) == ManualVerificationResult(
      "cooldown", retry_after_seconds=MANUAL_VERIFY_COOLDOWN_SECONDS - 3
    )
    assert receiver.calls == []

  @pytest.mark.asyncio
  async def test_measures_the_cooldown_in_whole_milliseconds(self, session: AsyncSession, tenant: Tenant) -> None:
    # TS: now.getTime() - new Date(last).getTime(). A stored last attempt 900 microseconds past a millisecond reads as
    # that millisecond, so exactly ten seconds later the cooldown is over (microsecond arithmetic would say 9.9991 s).
    # The compare-and-set still matches on the exact stored value.
    webhook = await make_webhook(session, tenant)
    last = NOW - timedelta(seconds=MANUAL_VERIFY_COOLDOWN_SECONDS) + timedelta(microseconds=900)
    await session.execute(text("UPDATE webhooks SET verification_last_attempt_at = :t WHERE id = :id"), {"t": last, "id": webhook.id})
    receiver = Receiver()
    assert (await self.call(session, tenant, webhook.id, receiver)).kind == "verified"
    assert len(receiver.calls) == 1
    row = await webhook_row(session, webhook.id)
    assert row.verified_at == row.verification_last_attempt_at == NOW

  @pytest.mark.asyncio
  async def test_rounds_the_seconds_left_up_from_whole_milliseconds(self, session: AsyncSession, tenant: Tenant) -> None:
    # sinceLast = 1000 ms (not 999.1): ceil((10000 - 1000) / 1000) = 9.
    webhook = await make_webhook(session, tenant)
    last = NOW - timedelta(seconds=1) + timedelta(microseconds=900)
    await session.execute(text("UPDATE webhooks SET verification_last_attempt_at = :t WHERE id = :id"), {"t": last, "id": webhook.id})
    receiver = Receiver()
    assert await self.call(session, tenant, webhook.id, receiver) == ManualVerificationResult("cooldown", retry_after_seconds=9)
    assert receiver.calls == []

  @pytest.mark.asyncio
  async def test_backs_off_when_a_concurrent_attempt_claimed_the_row_first(
    self, session: AsyncSession, tenant: Tenant, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    webhook = await make_webhook(session, tenant)
    last = datetime(2026, 9, 30, 8, 0, 0, 123456, tzinfo=UTC)
    await session.execute(text("UPDATE webhooks SET verification_last_attempt_at = :t WHERE id = :id"), {"t": last, "id": webhook.id})
    original_execute = session.execute
    raced = False

    async def execute(statement: Any, params: Any = None, **kw: Any) -> Any:
      nonlocal raced
      if not raced and "verification_last_attempt_at = :last" in str(statement):
        raced = True
        # A concurrent call moved the timestamp a microsecond: the compare-and-set on the exact value read misses.
        await original_execute(
          text("UPDATE webhooks SET verification_last_attempt_at = :t WHERE id = :id"), {"t": last + timedelta(microseconds=1), "id": webhook.id}
        )
      return await original_execute(statement, params, **kw)

    monkeypatch.setattr(session, "execute", execute)
    receiver = Receiver()
    result = await self.call(session, tenant, webhook.id, receiver)
    monkeypatch.undo()
    assert result.kind == "cooldown" and raced
    assert receiver.calls == []

  @pytest.mark.asyncio
  async def test_verifies_on_a_correct_echo_and_attributes_the_audit_row_to_the_api_key(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook = await make_webhook(session, tenant)
    api_key_id = uuid4()
    result = await verify_webhook_now(
      session,
      company_id=tenant.company_id,
      webhook_id=webhook.id,
      user_id=tenant.user_id,
      api_key_id=api_key_id,
      credential=CI_KEY,
      now=NOW,
      pinned_fetch_impl=Receiver(),
    )
    assert result.kind == "verified"
    [audit] = await audit_rows(session, webhook.id)
    assert (audit.user_id, audit.actor_id, audit.actor_type, audit.actor_label) == (tenant.user_id, api_key_id, "api_key", "CI key")

  @pytest.mark.asyncio
  async def test_names_an_oauth_connector_or_a_service_account_as_what_it_is(self, session: AsyncSession, tenant: Tenant) -> None:
    # 'service_account' is head's CommitActor type; Fortknox's CommitActorType gains it with the bookkeeping delta.
    for credential in (CommitActor(type="mcp_oauth", label="Claude (Anthropic)"), CommitActor(type="service_account", label="Lönekörning")):  # type: ignore[arg-type]
      webhook = await make_webhook(session, tenant)
      await verify_webhook_now(
        session,
        company_id=tenant.company_id,
        webhook_id=webhook.id,
        user_id=tenant.user_id,
        api_key_id=uuid4(),
        credential=credential,
        now=NOW,
        pinned_fetch_impl=Receiver(),
      )
      [audit] = await audit_rows(session, webhook.id)
      assert (audit.actor_type, audit.actor_label) == (credential.type, credential.label)

  @pytest.mark.asyncio
  async def test_returns_the_failure_reason_on_a_wrong_answer(self, session: AsyncSession, tenant: Tenant) -> None:
    webhook = await make_webhook(session, tenant)
    result = await self.call(session, tenant, webhook.id, Receiver(result=ok(404, "nope")))
    assert result == ManualVerificationResult("failed", reason="http_404", error="http_404")
