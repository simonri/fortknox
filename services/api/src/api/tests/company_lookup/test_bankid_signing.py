"""The TIC side of the signing seam (port of src/extensions/general/tic/__tests__/bankid-signing.test.ts): results instead of raises, and the
signature collected in the same call that sees the session complete, because TIC hands a completed result out at most twice (#2471)."""

from typing import Any

import pytest
from api.auth import bankid
from api.company_lookup.tic import bankid_client
from api.company_lookup.tic.bankid_signing import cancel_bankid_signature, poll_bankid_signature, start_bankid_signature
from api.company_lookup.tic.tic_types import TICAPIError
from api.signing.bankid_provider import (
  BankIdSigningFailure,
  BankIdSigningServices,
  BankIdSignPoll,
  BankIdSignStarted,
  BankIdSignStartInput,
  CollectedBankIdSignature,
  resolve_bankid_signing,
)
from api.tests.banking.bank_feed_fakes import AsyncSpy

pytestmark = pytest.mark.asyncio

USER = {"personalNumber": "199001011234", "givenName": "Anna Maria", "surname": "Andersson", "name": "Anna Maria Andersson"}
SIGNATURE = {"value": "PD94bWwg", "ocspResponse": "MIIHfgoB"}
COMPLETED_AT = "2026-10-24T10:00:00Z"
COMPLETE = {"sessionId": "s1", "status": "complete", "user": USER, "completedAt": COMPLETED_AT}
SIGNED = BankIdSignPoll(
  "complete",
  signature=CollectedBankIdSignature(
    personal_number="199001011234",
    given_name="Anna Maria",
    surname="Andersson",
    name="Anna Maria Andersson",
    completed_at=COMPLETED_AT,
    signature_xml="PD94bWwg",
    ocsp_response="MIIHfgoB",
  ),
)
GONE = BankIdSignPoll("gone")
STARTED = {
  "sessionId": "s1",
  "autoStartToken": "auto",
  "qrStartToken": "qr",
  "qrStartSecret": "secret",
  "sessionExpiresAt": "2026-10-24T10:05:00Z",
}


class Tic:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.start, self.poll, self.collect, self.cancel = AsyncSpy(STARTED), AsyncSpy(), AsyncSpy(), AsyncSpy()
    monkeypatch.setattr(bankid_client, "start_bankid_sign", self.start)
    monkeypatch.setattr(bankid_client, "poll_bankid_session", self.poll)
    monkeypatch.setattr(bankid_client, "collect_bankid_result", self.collect)
    monkeypatch.setattr(bankid_client, "cancel_bankid_session", self.cancel)


@pytest.fixture
def tic(monkeypatch: pytest.MonkeyPatch) -> Tic:
  return Tic(monkeypatch)


class TestStart:
  async def test_starts_a_sign_session_in_simple_markdown_and_answers_the_tokens(self, tic: Tic) -> None:
    started = await start_bankid_signature(BankIdSignStartInput("10.0.0.1", "Jag signerar *Avtal*", '{"v":1}', personal_number="199001011234"))
    assert tic.start.last == (
      {
        "endUserIp": "10.0.0.1",
        "userVisibleData": "Jag signerar *Avtal*",
        "userVisibleDataFormat": "simpleMarkdownV1",
        "userNonVisibleData": '{"v":1}',
        "personalNumber": "199001011234",
      },
    )
    assert started == BankIdSignStarted("s1", "auto", "qr", "secret", "2026-10-24T10:05:00Z")

  async def test_leaves_the_lock_out_when_there_is_none(self, tic: Tic) -> None:
    await start_bankid_signature(BankIdSignStartInput("10.0.0.1", "x", "y", user_agent="Firefox"))
    [request] = tic.start.last
    assert "personalNumber" not in request
    assert request["userAgent"] == "Firefox"

  @pytest.mark.parametrize(
    ("error", "failure"),
    [
      (TICAPIError("no key", None, "NOT_CONFIGURED"), BankIdSigningFailure("NOT_CONFIGURED")),
      (TICAPIError("slow down", 429, "RATE_LIMIT_EXCEEDED"), BankIdSigningFailure("RATE_LIMITED", 429)),
      (TICAPIError("boom", 500), BankIdSigningFailure("PROVIDER_ERROR", 500)),
      (RuntimeError("network"), BankIdSigningFailure("PROVIDER_ERROR")),
    ],
  )
  async def test_maps_provider_errors_to_results(self, tic: Tic, error: Exception, failure: BankIdSigningFailure) -> None:
    tic.start.answer = error
    assert await start_bankid_signature(BankIdSignStartInput("i", "x", "y")) == failure


class TestPoll:
  async def test_answers_pending_with_the_refreshed_qr_tokens(self, tic: Tic) -> None:
    tic.poll.answer = {"sessionId": "s1", "status": "pending", "hintCode": "outstandingTransaction", "qrStartToken": "q2", "qrStartSecret": "s2"}
    assert await poll_bankid_signature("s1") == BankIdSignPoll("pending", "outstandingTransaction", "q2", "s2")
    assert tic.collect.calls == []

  async def test_collects_the_signature_in_the_same_call_that_sees_the_session_complete(self, tic: Tic) -> None:
    tic.poll.answer = COMPLETE
    tic.collect.answer = {**COMPLETE, "signature": SIGNATURE}
    assert await poll_bankid_signature("s1") == SIGNED
    assert tic.collect.calls == [(("s1",), {})]

  async def test_takes_the_signature_from_the_poll_when_it_carries_one_without_a_second_handout(self, tic: Tic) -> None:
    tic.poll.answer = {**COMPLETE, "signature": SIGNATURE}
    assert await poll_bankid_signature("s1") == SIGNED
    assert tic.collect.calls == []

  async def test_a_collect_without_the_person_takes_them_from_the_poll(self, tic: Tic) -> None:
    tic.poll.answer = COMPLETE
    tic.collect.answer = {"sessionId": "s1", "status": "complete", "signature": SIGNATURE}
    assert await poll_bankid_signature("s1") == SIGNED

  @pytest.mark.parametrize("collect", [COMPLETE, {"sessionId": "s1", "status": "collected"}])
  async def test_answers_gone_when_the_collect_carries_no_signature_or_it_was_already_handed_out(self, tic: Tic, collect: dict[str, Any]) -> None:
    tic.poll.answer = COMPLETE
    tic.collect.answer = collect
    assert await poll_bankid_signature("s1") == GONE

  @pytest.mark.parametrize("poll", [{"sessionId": "s1", "status": "collected"}, {"error": "session_expired"}, TICAPIError("not found", 404)])
  async def test_answers_gone_for_a_collected_poll_a_410_body_and_a_404(self, tic: Tic, poll: Any) -> None:
    tic.poll.answer = poll
    assert await poll_bankid_signature("s1") == GONE

  @pytest.mark.parametrize(
    ("poll", "answer"),
    [
      ({"sessionId": "s1", "status": "failed", "hintCode": "userCancel"}, BankIdSignPoll("failed", "userCancel")),
      ({"sessionId": "s1", "status": "cancelled"}, BankIdSignPoll("cancelled")),
      (TICAPIError("timeout", None, "TIMEOUT"), BankIdSigningFailure("TIMEOUT")),
    ],
  )
  async def test_answers_failed_and_cancelled_as_statuses_and_other_errors_as_failures(self, tic: Tic, poll: Any, answer: Any) -> None:
    tic.poll.answer = poll
    assert await poll_bankid_signature("s1") == answer


class TestCancel:
  @pytest.mark.parametrize(
    ("tics", "answer"), [(None, None), (TICAPIError("gone", 410), None), (TICAPIError("boom", 502), BankIdSigningFailure("PROVIDER_ERROR", 502))]
  )
  async def test_cancels_and_treats_a_session_tic_already_dropped_as_cancelled(self, tic: Tic, tics: Any, answer: Any) -> None:
    tic.cancel.answer = tics
    assert await cancel_bankid_signature("s1") == answer
    assert tic.cancel.calls == [(("s1",), {})]


@pytest.mark.usefixtures("tic_registered")
async def test_core_finds_the_signing_services_through_the_registry(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(bankid, "is_bankid_enabled", lambda: True)
  assert resolve_bankid_signing() == BankIdSigningServices(start_bankid_signature, poll_bankid_signature, cancel_bankid_signature)
