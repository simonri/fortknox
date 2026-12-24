"""Port of src/lib/invoices/__tests__/peppol-registration.test.ts (46): Peppol receiving registration (invoicing.api.09,
at head by invoicing.delta.10).

The TS queued Supabase answers and read back the insert and update payloads. Here peppol_registrations rows are real:
what the TS saw written is the row as stored. Where the TS answered a read with nothing while a write then collided
(the concurrent attempt), the read is patched to miss, and the live-row count past the cap is real rows of other
companies.
"""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from api.invoices import peppol_registration
from api.invoices.peppol_bis_billing import PEPPOL_BIS_BILLING_INVOICE_DOCUMENT_TYPE_ID
from api.invoices.peppol_registration import (
  PEPPOL_BIS_BILLING_CREDIT_NOTE_DOCUMENT_TYPE_ID,
  PEPPOL_PENDING_STALE_MS,
  PEPPOL_PUBLISHED_ELSEWHERE_MAX_ATTEMPTS,
  PEPPOL_PUBLISHED_ELSEWHERE_RETRY_MS,
  PEPPOL_RECEIVING_DOCUMENT_TYPES,
  PeppolParticipantEligibility,
  PeppolParticipantPreparation,
  PeppolRegistrationResult,
  RegisterGrantedPeppolSummary,
  WithdrawRevokedPeppolSummary,
  can_retry_peppol_registration,
  deregister_company_from_peppol_receiving,
  describe_peppol_participant_eligibility,
  is_published_elsewhere_retry_due,
  is_stale_peppol_pending,
  is_withdrawn_before_access_returned,
  prepare_peppol_participant,
  register_company_for_peppol_receiving,
  register_granted_peppol_receivers,
  withdraw_revoked_peppol_registrations,
)
from api.invoices.peppol_transport import (
  PeppolBusinessCard,
  PeppolParticipant,
  PeppolRecipientRegistration,
  PeppolRecipientRegistrationInput,
  PeppolTransportError,
)
from api.models.user import User
from api.settings import settings as app_settings
from api.tests.fixtures.pg import insert_company
from api.tests.invoicing.peppol_rows import insert_registration, registration_rows
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

SETTINGS: dict[str, Any] = {
  "org_number": "559538-6219",
  "company_name": "Arcim Technology AB",
  "vat_number": "SE559538621901",
  "city": "Stockholm",
  "country": "SE",
}


class Transport:
  provider = "qvalia"
  tenant_id = "SE5595386219"

  def __init__(self, *, register_error: Exception | None = None, unregister_error: Exception | None = None, receives: bool = True) -> None:
    self.register_error = register_error
    self.unregister_error = unregister_error
    # Per participant identifier, for the passes that call the transport for several companies.
    self.register_errors: dict[str, Exception] = {}
    self.unregister_errors: dict[str, Exception] = {}
    self.registered: list[PeppolRecipientRegistrationInput] = []
    self.unregistered: list[PeppolParticipant] = []
    if not receives:
      self.register_recipient = None  # type: ignore[assignment]
      self.unregister_recipient = None  # type: ignore[assignment]

  async def register_recipient(self, input: PeppolRecipientRegistrationInput) -> PeppolRecipientRegistration:  # noqa: A002
    self.registered.append(input)
    error = self.register_errors.get(input.participant.identifier, self.register_error)
    if error is not None:
      raise error
    return PeppolRecipientRegistration(
      status="registered", participant=PeppolParticipant("0007", "5595386219"), provider_account_reference="SE5595386219", raw={}
    )

  async def unregister_recipient(self, participant: PeppolParticipant) -> None:
    self.unregistered.append(participant)
    error = self.unregister_errors.get(participant.identifier, self.unregister_error)
    if error is not None:
      raise error


ELSEWHERE = "CONNECTOR_PEPPOL_PARTICIPANT_PUBLISHED_ELSEWHERE"


def transport_failure(code: str | None, retryable: bool, detail: str | None = "hosted detail") -> PeppolTransportError:
  return PeppolTransportError("Connector: hosted refusal", retryable=retryable, code=code, detail=detail)


async def register(session: AsyncSession, company: UUID, user: User, transport: Transport, **overrides: Any) -> PeppolRegistrationResult:
  return await register_company_for_peppol_receiving(session, company, user.id, transport, {**SETTINGS, **overrides})  # type: ignore[arg-type]


async def only_row(session: AsyncSession, company: UUID) -> dict[str, Any]:
  rows = await registration_rows(session, company)
  assert len(rows) == 1
  return rows[0]


def stale_at() -> datetime:
  return datetime.now(UTC) - timedelta(milliseconds=PEPPOL_PENDING_STALE_MS) - timedelta(minutes=1)


class TestPreparePeppolParticipant:
  def test_derives_0007_plus_organisation_number_and_the_business_card(self) -> None:
    assert prepare_peppol_participant(SETTINGS) == PeppolParticipantPreparation(
      ok=True,
      participant=PeppolParticipant("0007", "5595386219"),
      business_card=PeppolBusinessCard(
        company_name="Arcim Technology AB",
        country_code="SE",
        geographical_information="Stockholm",
        vat_number="SE559538621901",
        org_number="5595386219",
      ),
    )
    prepared = prepare_peppol_participant({**SETTINGS, "org_number": "16559538-6219"})
    assert prepared.ok is True
    assert prepared.participant is not None and prepared.participant.identifier == "5595386219"

  def test_refuses_missing_numbers_personnummer_and_missing_names(self) -> None:
    def refused(code: str) -> PeppolParticipantPreparation:
      return PeppolParticipantPreparation(ok=False, code=code)  # type: ignore[arg-type]

    assert prepare_peppol_participant({**SETTINGS, "org_number": None}) == refused("PEPPOL_REGISTRATION_ORG_NUMBER_REQUIRED")
    assert prepare_peppol_participant({**SETTINGS, "org_number": "198001011234"}) == refused("PEPPOL_REGISTRATION_PERSONAL_NUMBER")
    assert prepare_peppol_participant({**SETTINGS, "org_number": "20050101-1234"}) == refused("PEPPOL_REGISTRATION_PERSONAL_NUMBER")
    assert prepare_peppol_participant({**SETTINGS, "org_number": "555953862191"}) == refused("PEPPOL_REGISTRATION_ORG_NUMBER_REQUIRED")
    assert prepare_peppol_participant({**SETTINGS, "org_number": "8001011234"}) == refused("PEPPOL_REGISTRATION_PERSONAL_NUMBER")
    assert prepare_peppol_participant({**SETTINGS, "company_name": " "}) == refused("PEPPOL_REGISTRATION_COMPANY_NAME_REQUIRED")

  def test_refuses_a_form_whose_org_number_is_the_owners_personnummer_whatever_the_stored_number_looks_like(self) -> None:
    personal = PeppolParticipantPreparation(ok=False, code="PEPPOL_REGISTRATION_PERSONAL_NUMBER")
    assert prepare_peppol_participant({**SETTINGS, "entity_type": "enskild_firma"}) == personal
    assert prepare_peppol_participant({**SETTINGS, "org_number": "198001011234", "entity_type": "enskild_firma"}) == personal
    assert prepare_peppol_participant({**SETTINGS, "entity_type": "aktiebolag"}).ok is True
    assert prepare_peppol_participant({**SETTINGS, "entity_type": "ideell_forening", "org_number": "802400-1234"}).ok is True

  def test_describes_eligibility_as_ok_code_for_the_settings_page(self) -> None:
    assert describe_peppol_participant_eligibility(SETTINGS) == PeppolParticipantEligibility(ok=True, code=None)
    assert describe_peppol_participant_eligibility({**SETTINGS, "org_number": "8001011234"}) == PeppolParticipantEligibility(
      ok=False, code="PEPPOL_REGISTRATION_PERSONAL_NUMBER"
    )


def iso(ms: float) -> str:
  return datetime.fromtimestamp(ms / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class TestIsStalePeppolPending:
  def test_flags_only_pending_rows_older_than_the_stale_window(self) -> None:
    now = datetime(2026, 9, 10, 12, tzinfo=UTC).timestamp() * 1000
    fresh = iso(now - PEPPOL_PENDING_STALE_MS + 1000)
    old = iso(now - PEPPOL_PENDING_STALE_MS - 1000)
    assert is_stale_peppol_pending({"status": "pending", "updated_at": fresh}, now) is False
    assert is_stale_peppol_pending({"status": "pending", "updated_at": old}, now) is True
    assert is_stale_peppol_pending({"status": "registered", "updated_at": old}, now) is False
    assert is_stale_peppol_pending({"status": "pending", "updated_at": "not a date"}, now) is False


class TestCanRetryPeppolRegistration:
  NOW = datetime(2026, 9, 10, 12, tzinfo=UTC).timestamp() * 1000

  def row(self, status: str, last_error_code: str | None, updated_at: str | None = None) -> dict[str, Any]:
    return {"status": status, "last_error_code": last_error_code, "updated_at": updated_at or iso(self.NOW - 1000)}

  def test_offers_a_retry_for_failed_attempts_and_failed_withdrawals_whose_code_is_retryable(self) -> None:
    stale = iso(self.NOW - PEPPOL_PENDING_STALE_MS - 1000)
    assert can_retry_peppol_registration(self.row("failed", "PEPPOL_REGISTRATION_FAILED"), self.NOW) is True
    assert can_retry_peppol_registration(self.row("failed", "CONNECTOR_RATE_LIMITED"), self.NOW) is True
    assert can_retry_peppol_registration(self.row("failed", None), self.NOW) is True
    assert can_retry_peppol_registration(self.row("failed", "NOT_IN_REGISTRY"), self.NOW) is True
    assert can_retry_peppol_registration(self.row("pending", None, stale), self.NOW) is True
    assert can_retry_peppol_registration(self.row("registered", "CONNECTOR_UPSTREAM_ERROR"), self.NOW) is True

  def test_offers_a_retry_when_the_id_was_published_at_another_access_point(self) -> None:
    # It clears once that one withdraws it (crm#1556).
    assert can_retry_peppol_registration(self.row("failed", ELSEWHERE), self.NOW) is True

  def test_never_offers_a_retry_next_to_a_permanent_verdict_or_on_a_healthy_row(self) -> None:
    assert can_retry_peppol_registration(self.row("failed", "PEPPOL_REGISTRATION_REJECTED"), self.NOW) is False
    assert can_retry_peppol_registration(self.row("failed", "CONNECTOR_PEPPOL_PARTICIPANT_TAKEN"), self.NOW) is False
    assert can_retry_peppol_registration(self.row("failed", "PEPPOL_REGISTRATION_CAP_REACHED"), self.NOW) is False
    assert can_retry_peppol_registration(self.row("registered", None), self.NOW) is False
    assert can_retry_peppol_registration(self.row("pending", None), self.NOW) is False
    assert can_retry_peppol_registration(self.row("deregistered", "CONNECTOR_NOT_OWNED"), self.NOW) is False


def test_advertises_invoice_and_credit_note_for_bis_billing_3() -> None:
  assert [t.document_type_id for t in PEPPOL_RECEIVING_DOCUMENT_TYPES] == [
    PEPPOL_BIS_BILLING_INVOICE_DOCUMENT_TYPE_ID,
    PEPPOL_BIS_BILLING_CREDIT_NOTE_DOCUMENT_TYPE_ID,
  ]


@pytest.mark.asyncio
class TestRegisterCompanyForPeppolReceiving:
  async def test_writes_pending_publishes_through_the_transport_then_finalizes_as_registered(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    transport = Transport()
    pending_rows: list[dict[str, Any]] = []
    real_register = transport.register_recipient

    async def register_recipient(input: PeppolRecipientRegistrationInput) -> PeppolRecipientRegistration:  # noqa: A002
      pending_rows.extend(await registration_rows(session, company))
      return await real_register(input)

    monkeypatch.setattr(transport, "register_recipient", register_recipient)

    result = await register(session, company, user, transport)

    stored = await only_row(session, company)
    assert result.ok is True
    assert result.registration is not None and result.registration["id"] == str(stored["id"])
    assert transport.registered == [
      PeppolRecipientRegistrationInput(
        participant=PeppolParticipant("0007", "5595386219"),
        business_card=PeppolBusinessCard("Arcim Technology AB", "SE", "Stockholm", "SE559538621901", "5595386219"),
        document_types=list(PEPPOL_RECEIVING_DOCUMENT_TYPES),
        tenant_reference=str(company),
      )
    ]
    # The row was pending while the network call ran.
    assert [(r["status"], r["participant_identifier"], r["company_id"]) for r in pending_rows] == [("pending", "5595386219", company)]
    assert (stored["status"], stored["provider_account_reference"], stored["last_error"], stored["last_error_code"]) == (
      "registered",
      "SE5595386219",
      None,
      None,
    )
    assert stored["business_card"]["companyName"] == "Arcim Technology AB"
    assert stored["document_types"] == [{"processId": t.process_id, "documentTypeId": t.document_type_id} for t in PEPPOL_RECEIVING_DOCUMENT_TYPES]

  async def test_persists_the_failed_verdict_for_a_retryable_upstream_error_and_reports_the_hosted_detail_and_code(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    transport = Transport(register_error=transport_failure("CONNECTOR_UPSTREAM_ERROR", True, "Something went wrong with the request"))
    assert await register(session, company, user, transport) == PeppolRegistrationResult(
      ok=False, code="PEPPOL_REGISTRATION_FAILED", detail="Something went wrong with the request", reason="CONNECTOR_UPSTREAM_ERROR"
    )
    failed = await only_row(session, company)
    # UPSTREAM_ERROR wraps whatever the access point said: the verdict is stored, not the wrapper.
    assert (failed["status"], failed["last_error_code"]) == ("failed", "PEPPOL_REGISTRATION_FAILED")
    # The raw text is kept for ops but is never the contract: only its presence is pinned.
    assert isinstance(failed["last_error"], str)

  async def test_persists_rejected_for_a_permanent_refusal_wrapped_in_connector_upstream_error(self, session: AsyncSession, company: UUID, user: User) -> None:
    transport = Transport(register_error=transport_failure("CONNECTOR_UPSTREAM_ERROR", False, "participant refused"))
    assert await register(session, company, user, transport) == PeppolRegistrationResult(
      ok=False, code="PEPPOL_REGISTRATION_REJECTED", detail="participant refused", reason="CONNECTOR_UPSTREAM_ERROR"
    )
    failed = await only_row(session, company)
    assert (failed["status"], failed["last_error_code"]) == ("failed", "PEPPOL_REGISTRATION_REJECTED")

  async def test_persists_the_verdict_for_a_hosted_code_the_registry_does_not_know(self, session: AsyncSession, company: UUID, user: User) -> None:
    transport = Transport(register_error=transport_failure("CONNECTOR_SOMETHING_NEW", True, None))
    result = await register(session, company, user, transport)
    assert (result.ok, result.code, result.reason) == (False, "PEPPOL_REGISTRATION_FAILED", "CONNECTOR_SOMETHING_NEW")
    assert (await only_row(session, company))["last_error_code"] == "PEPPOL_REGISTRATION_FAILED"

  @pytest.mark.parametrize(
    "code",
    [
      "CONNECTOR_PEPPOL_PARTICIPANT_NOT_ALLOWED",
      "CONNECTOR_PEPPOL_PARTICIPANT_TAKEN",
      "CONNECTOR_PEPPOL_PARTICIPANT_PUBLISHED_ELSEWHERE",
      "CONNECTOR_QUOTA_EXCEEDED",
    ],
  )
  async def test_maps_the_permanent_hosted_code_to_rejected_even_when_the_envelope_says_retryable(
    self, session: AsyncSession, company: UUID, user: User, code: str
  ) -> None:
    transport = Transport(register_error=transport_failure(code, True))
    assert await register(session, company, user, transport) == PeppolRegistrationResult(
      ok=False, code="PEPPOL_REGISTRATION_REJECTED", detail="hosted detail", reason=code
    )
    failed = await only_row(session, company)
    assert (failed["status"], failed["last_error_code"]) == ("failed", code)

  @pytest.mark.parametrize(
    "code",
    [
      "CONNECTOR_PEPPOL_REGISTRATION_IN_PROGRESS",
      "CONNECTOR_RATE_LIMITED",
      "CONNECTOR_UPSTREAM_UNCONFIGURED",
      "CONNECTOR_LEDGER_FAILED",
      "CONNECTOR_UNREACHABLE",
      "HTTP_404",
    ],
  )
  async def test_maps_the_transient_hosted_code_to_failed_even_when_the_envelope_says_not_retryable(
    self, session: AsyncSession, company: UUID, user: User, code: str
  ) -> None:
    transport = Transport(register_error=transport_failure(code, False, None))
    assert await register(session, company, user, transport) == PeppolRegistrationResult(ok=False, code="PEPPOL_REGISTRATION_FAILED", detail=None, reason=code)
    # Registry-known transient codes are stored as themselves; a bare HTTP status and codes without registry text
    # store the verdict.
    stored_as_itself = {"CONNECTOR_PEPPOL_REGISTRATION_IN_PROGRESS", "CONNECTOR_RATE_LIMITED", "CONNECTOR_UNREACHABLE"}
    failed = await only_row(session, company)
    assert (failed["status"], failed["last_error_code"]) == ("failed", code if code in stored_as_itself else "PEPPOL_REGISTRATION_FAILED")

  async def test_maps_a_non_retryable_transport_error_without_a_known_code_to_rejected(self, session: AsyncSession, company: UUID, user: User) -> None:
    transport = Transport(register_error=transport_failure("HTTP_400", False, None))
    assert await register(session, company, user, transport) == PeppolRegistrationResult(
      ok=False, code="PEPPOL_REGISTRATION_REJECTED", detail=None, reason="HTTP_400"
    )
    failed = await only_row(session, company)
    assert (failed["status"], failed["last_error_code"]) == ("failed", "PEPPOL_REGISTRATION_REJECTED")

  async def test_answers_in_progress_instead_of_raising_when_a_concurrent_attempt_already_holds_the_live_row(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    # The other request inserted its pending row after this one read the registrations.
    held = await insert_registration(session, company, user.id, status="pending")

    async def read_before_the_other_insert(*args: Any) -> None:
      return None

    monkeypatch.setattr(peppol_registration, "get_peppol_registration", read_before_the_other_insert)
    transport = Transport()

    assert await register(session, company, user, transport) == PeppolRegistrationResult(
      ok=False, code="PEPPOL_REGISTRATION_FAILED", detail=None, reason="CONNECTOR_PEPPOL_REGISTRATION_IN_PROGRESS"
    )
    assert transport.registered == []
    stored = await only_row(session, company)
    assert (stored["id"], stored["status"], stored["updated_at"]) == (held["id"], "pending", held["updated_at"])

  @pytest.mark.parametrize("code", ["PEPPOL_REGISTRATION_CAP_REACHED", "PEPPOL_RECEIVING_UNSUPPORTED"])
  async def test_passes_the_hosted_code_through_as_its_own_result_code(self, session: AsyncSession, company: UUID, user: User, code: str) -> None:
    transport = Transport(register_error=transport_failure(code, False))
    assert await register(session, company, user, transport) == PeppolRegistrationResult(ok=False, code=code)
    failed = await only_row(session, company)
    assert (failed["status"], failed["last_error_code"]) == ("failed", code)

  async def test_records_a_non_transport_failure_under_the_result_code(self, session: AsyncSession, company: UUID, user: User) -> None:
    transport = Transport(register_error=RuntimeError("boom"))
    assert await register(session, company, user, transport) == PeppolRegistrationResult(
      ok=False, code="PEPPOL_REGISTRATION_FAILED", detail=None, reason="PEPPOL_REGISTRATION_FAILED"
    )
    failed = await only_row(session, company)
    assert (failed["status"], failed["last_error"], failed["last_error_code"]) == ("failed", "boom", "PEPPOL_REGISTRATION_FAILED")

  async def test_retries_after_a_failed_row_by_inserting_a_new_one(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_registration(session, company, user.id, status="failed", last_error_code="CONNECTOR_UPSTREAM_ERROR")
    transport = Transport()
    result = await register(session, company, user, transport)
    assert result.ok is True
    assert sorted(r["status"] for r in await registration_rows(session, company)) == ["failed", "registered"]
    assert len(transport.registered) == 1

  async def test_reuses_a_fresh_pending_row_without_inserting(self, session: AsyncSession, company: UUID, user: User) -> None:
    pending = await insert_registration(session, company, user.id, status="pending")
    result = await register(session, company, user, Transport())
    assert result.ok is True
    stored = await only_row(session, company)
    assert (stored["id"], stored["status"]) == (pending["id"], "registered")

  async def test_retires_a_stale_pending_row_as_failed_and_runs_a_fresh_attempt(self, session: AsyncSession, company: UUID, user: User) -> None:
    stale = await insert_registration(session, company, user.id, status="pending", updated_at=stale_at())
    result = await register(session, company, user, Transport())
    rows = await registration_rows(session, company)
    retired = next(r for r in rows if r["id"] == stale["id"])
    fresh = next(r for r in rows if r["id"] != stale["id"])
    assert result == PeppolRegistrationResult(ok=True, registration=result.registration)
    assert result.registration is not None and result.registration["id"] == str(fresh["id"])
    assert (retired["status"], retired["last_error_code"]) == ("failed", "PEPPOL_REGISTRATION_FAILED")
    assert len(rows) == 2
    assert fresh["status"] == "registered"

  async def test_checks_the_cap_before_touching_a_stale_pending_row_and_does_not_count_that_row_against_its_own_company(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(app_settings, "PEPPOL_RECEIVING_MAX_REGISTRATIONS", "10")
    stale = await insert_registration(session, company, user.id, status="pending", updated_at=stale_at())
    others = [await self._live_elsewhere(session, user, i) for i in range(10)]
    transport = Transport()
    # Others already past the cap (11 live with this company's stale row).
    assert await register(session, company, user, transport) == PeppolRegistrationResult(ok=False, code="PEPPOL_REGISTRATION_CAP_REACHED")
    assert (await only_row(session, company))["status"] == "pending"  # the stale row is left as it was
    assert transport.registered == []

    # At the cap, but one of them is this company's stale row.
    await session.execute(text("UPDATE peppol_registrations SET status = 'failed' WHERE id = :id"), {"id": others[0]})
    assert (await register(session, company, user, transport)).ok is True
    retired = next(r for r in await registration_rows(session, company) if r["id"] == stale["id"])
    assert retired["status"] == "failed"

  async def test_refuses_the_registration_past_the_contracted_cap_and_lets_an_already_registered_company_through(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(app_settings, "PEPPOL_RECEIVING_MAX_REGISTRATIONS", "10")
    for i in range(10):
      await self._live_elsewhere(session, user, i)
    transport = Transport()
    assert await register(session, company, user, transport) == PeppolRegistrationResult(ok=False, code="PEPPOL_REGISTRATION_CAP_REACHED")
    assert transport.registered == []

    # A company that already holds a live row re-registers without consuming a slot.
    await insert_registration(session, company, user.id)
    assert (await register(session, company, user, transport)).ok is True

  async def test_stops_before_the_network_on_a_personnummer_and_on_a_send_only_transport(self, session: AsyncSession, company: UUID, user: User) -> None:
    transport = Transport()
    assert await register(session, company, user, transport, org_number="8001011234") == PeppolRegistrationResult(
      ok=False, code="PEPPOL_REGISTRATION_PERSONAL_NUMBER"
    )
    assert transport.registered == []
    assert await register(session, company, user, Transport(receives=False)) == PeppolRegistrationResult(ok=False, code="PEPPOL_RECEIVING_UNSUPPORTED")

  @staticmethod
  async def _live_elsewhere(session: AsyncSession, user: User, index: int) -> UUID:
    other = await insert_company(session, user.id, name=f"Other {index} AB")
    row = await insert_registration(session, other, user.id, participant_identifier=f"55600000{index:02d}")
    return row["id"]


@pytest.mark.asyncio
class TestDeregisterCompanyFromPeppolReceiving:
  async def test_withdraws_the_live_identifier_and_marks_the_row_deregistered(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_registration(session, company, user.id)
    transport = Transport()
    result = await deregister_company_from_peppol_receiving(session, company, transport)  # type: ignore[arg-type]
    assert result.ok is True
    assert transport.unregistered == [PeppolParticipant("0007", "5595386219")]
    stored = await only_row(session, company)
    assert (stored["status"], stored["last_error"], stored["last_error_code"]) == ("deregistered", None, None)
    assert stored["deregistered_at"] is not None

  async def test_reports_not_found_when_nothing_is_live(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_registration(session, company, user.id, status="deregistered")
    assert await deregister_company_from_peppol_receiving(session, company, Transport()) == PeppolRegistrationResult(  # type: ignore[arg-type]
      ok=False, code="PEPPOL_REGISTRATION_NOT_FOUND"
    )

  async def test_closes_the_local_row_when_the_hosted_side_answers_connector_not_owned(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_registration(session, company, user.id)
    transport = Transport(unregister_error=transport_failure("CONNECTOR_NOT_OWNED", False, "not registered by this key"))
    result = await deregister_company_from_peppol_receiving(session, company, transport)  # type: ignore[arg-type]
    stored = await only_row(session, company)
    assert result.ok is True
    assert result.registration is not None and result.registration["status"] == "deregistered"
    assert (stored["status"], stored["last_error_code"]) == ("deregistered", "CONNECTOR_NOT_OWNED")
    assert stored["deregistered_at"] is not None

  async def test_keeps_the_row_live_on_a_bare_http_404_the_connector_url_did_not_reach_the_hosted_route(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_registration(session, company, user.id)
    transport = Transport(unregister_error=transport_failure("HTTP_404", False, None))
    assert await deregister_company_from_peppol_receiving(session, company, transport) == PeppolRegistrationResult(  # type: ignore[arg-type]
      ok=False, code="PEPPOL_REGISTRATION_FAILED", detail=None, reason="HTTP_404"
    )
    stored = await only_row(session, company)
    assert (stored["status"], stored["last_error_code"]) == ("registered", "PEPPOL_REGISTRATION_FAILED")
    assert isinstance(stored["last_error"], str)

  async def test_keeps_the_row_live_with_the_code_on_it_when_the_hosted_side_fails_rejected_or_failed_by_retryability(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    await insert_registration(session, company, user.id)
    transport = Transport(unregister_error=transport_failure("CONNECTOR_UPSTREAM_ERROR", True, "smp down"))
    assert await deregister_company_from_peppol_receiving(session, company, transport) == PeppolRegistrationResult(  # type: ignore[arg-type]
      ok=False, code="PEPPOL_REGISTRATION_FAILED", detail="smp down", reason="CONNECTOR_UPSTREAM_ERROR"
    )
    stored = await only_row(session, company)
    assert (stored["status"], stored["last_error_code"]) == ("registered", "PEPPOL_REGISTRATION_FAILED")

    transport = Transport(unregister_error=transport_failure("CONNECTOR_PEPPOL_PARTICIPANT_NOT_ALLOWED", False))
    assert await deregister_company_from_peppol_receiving(session, company, transport) == PeppolRegistrationResult(  # type: ignore[arg-type]
      ok=False, code="PEPPOL_REGISTRATION_REJECTED", detail="hosted detail", reason="CONNECTOR_PEPPOL_PARTICIPANT_NOT_ALLOWED"
    )
    assert (await only_row(session, company))["last_error_code"] == "CONNECTOR_PEPPOL_PARTICIPANT_NOT_ALLOWED"


async def make_company(session: AsyncSession, user: User, org_number: str | None = None, *, settings: bool = True, **columns: Any) -> UUID:
  """A company with the settings the passes read (none with `settings` False)."""
  company_id = await insert_company(session, user.id, name=f"Peppol {org_number} AB")
  await session.execute(text("DELETE FROM company_settings WHERE company_id = :c"), {"c": company_id})
  if settings:
    values = {"entity_type": "aktiebolag", "is_sandbox": False, "company_name": "Arcim Technology AB", "org_number": org_number, "country": "SE", **columns}
    names = ", ".join(values)
    params = ", ".join(f":{name}" for name in values)
    await session.execute(
      text(f"INSERT INTO company_settings (company_id, user_id, {names}) VALUES (:c, :u, {params})"), {"c": company_id, "u": user.id, **values}
    )
  return company_id


async def grant(session: AsyncSession, company_id: UUID, order: int = 0, **columns: Any) -> None:
  """A peppol_access row allowing receiving; `order` places its request in the queue."""
  values = {
    "status": "enabled",
    "receive_enabled": True,
    "requested_at": datetime(2026, 9, 1, tzinfo=UTC) + timedelta(hours=order),
    "requested_by": None,
    "enabled_at": datetime(2026, 9, 2, tzinfo=UTC),
    **columns,
  }
  if values["status"] == "disabled":
    values["disabled_at"] = datetime(2026, 9, 3, tzinfo=UTC)
  names = ", ".join(values)
  params = ", ".join(f":{name}" for name in values)
  await session.execute(text(f"INSERT INTO peppol_access (company_id, {names}) VALUES (:c, {params})"), {"c": company_id, **values})


async def refuse_reads(session: AsyncSession, table: str) -> None:
  """The table's reads fail, as the TS's queued `{ error: { message: 'boom' } }`, until the test's rollback."""
  await session.execute(text(f"ALTER TABLE {table} RENAME TO {table}_away"))


@pytest.mark.asyncio
class TestWithdrawRevokedPeppolRegistrations:
  async def test_withdraws_companies_whose_access_is_disabled_or_has_receiving_off_and_nobody_else(self, session: AsyncSession, user: User) -> None:
    companies: dict[str, UUID] = {}
    for name, identifier in (("disabled", "5522334456"), ("receive-off", "5595386219"), ("receiving", "5533445564"), ("no-access", "5560160680")):
      companies[name] = await make_company(session, user, identifier)
      await insert_registration(session, companies[name], user.id, participant_identifier=identifier)
    await grant(session, companies["disabled"], status="disabled")
    await grant(session, companies["receive-off"], receive_enabled=False)
    await grant(session, companies["receiving"])
    transport = Transport()
    checkpoints: list[int] = []

    async def checkpoint() -> None:
      checkpoints.append(len(transport.unregistered))

    summary = await withdraw_revoked_peppol_registrations(session, transport, checkpoint=checkpoint)  # type: ignore[arg-type]

    assert sorted(summary.withdrawn) == sorted([str(companies["disabled"]), str(companies["receive-off"])])
    assert summary.failed == []
    assert {p.identifier for p in transport.unregistered} == {"5522334456", "5595386219"}
    assert {name: (await only_row(session, company_id))["status"] for name, company_id in companies.items()} == {
      "disabled": "deregistered",
      "receive-off": "deregistered",
      "receiving": "registered",
      "no-access": "registered",
    }
    # Fortknox's own: each company's outcome is committed before the next call to the access point.
    assert checkpoints == [1, 2]

  async def test_records_a_failed_withdrawal_and_goes_on_with_the_next_company(self, session: AsyncSession, user: User) -> None:
    a, b = await make_company(session, user, "5560000001"), await make_company(session, user, "5560000002")
    for company_id, identifier in ((a, "5560000001"), (b, "5560000002")):
      await insert_registration(session, company_id, user.id, participant_identifier=identifier)
      await grant(session, company_id, status="disabled", receive_enabled=False)
    transport = Transport()
    transport.unregister_errors["5560000001"] = transport_failure("CONNECTOR_UPSTREAM_ERROR", True, "smp down")
    summary = await withdraw_revoked_peppol_registrations(session, transport)  # type: ignore[arg-type]
    assert summary == WithdrawRevokedPeppolSummary(withdrawn=[str(b)], failed=[{"companyId": str(a), "reason": "CONNECTOR_UPSTREAM_ERROR"}])

  async def test_does_nothing_without_live_registrations_or_on_a_send_only_transport(self, session: AsyncSession, company: UUID, user: User) -> None:
    await grant(session, company, status="disabled")
    await insert_registration(session, company, user.id, status="deregistered")
    transport = Transport()
    assert await withdraw_revoked_peppol_registrations(session, transport) == WithdrawRevokedPeppolSummary()  # type: ignore[arg-type]
    assert transport.unregistered == []
    await insert_registration(session, company, user.id)
    assert await withdraw_revoked_peppol_registrations(session, Transport(receives=False)) == WithdrawRevokedPeppolSummary()  # type: ignore[arg-type]

  async def test_raises_when_the_access_rows_cannot_be_read(self, session: AsyncSession, company: UUID, user: User) -> None:
    await insert_registration(session, company, user.id)
    await refuse_reads(session, "peppol_access")
    with pytest.raises(RuntimeError, match="Failed to read Peppol access: "):
      await withdraw_revoked_peppol_registrations(session, Transport())  # type: ignore[arg-type]


NOW = datetime(2026, 11, 3, 12, tzinfo=UTC)
NOW_MS = NOW.timestamp() * 1000
DAY_MS = PEPPOL_PUBLISHED_ELSEWHERE_RETRY_MS


def ago(ms: float) -> datetime:
  return NOW - timedelta(milliseconds=ms)


def attempt(status: str, updated_at: datetime | str, last_error_code: str | None = None) -> dict[str, Any]:
  return {"status": status, "updated_at": updated_at if isinstance(updated_at, str) else iso(updated_at.timestamp() * 1000), "last_error_code": last_error_code}


class TestIsPublishedElsewhereRetryDue:
  def test_is_due_a_day_after_the_latest_attempt_was_published_elsewhere_and_not_before(self) -> None:
    assert is_published_elsewhere_retry_due([attempt("failed", ago(DAY_MS), ELSEWHERE)], NOW_MS) is True
    assert is_published_elsewhere_retry_due([attempt("failed", ago(60 * 60 * 1000), ELSEWHERE)], NOW_MS) is False

  def test_stops_after_the_capped_number_of_such_attempts(self) -> None:
    at_cap = [attempt("failed", ago(DAY_MS), ELSEWHERE)] * PEPPOL_PUBLISHED_ELSEWHERE_MAX_ATTEMPTS
    assert is_published_elsewhere_retry_due(at_cap[1:], NOW_MS) is True
    assert is_published_elsewhere_retry_due(at_cap, NOW_MS) is False

  def test_looks_at_the_latest_attempt_only_ignores_a_crashed_pending_row_and_never_retries_past_a_live_row(self) -> None:
    elsewhere = attempt("failed", ago(DAY_MS), ELSEWHERE)
    older = attempt("failed", ago(2 * DAY_MS), ELSEWHERE)
    assert is_published_elsewhere_retry_due([older, attempt("failed", ago(DAY_MS), "CONNECTOR_PEPPOL_PARTICIPANT_TAKEN")], NOW_MS) is False
    assert is_published_elsewhere_retry_due([elsewhere, attempt("pending", ago(PEPPOL_PENDING_STALE_MS + 60_000))], NOW_MS) is True
    assert is_published_elsewhere_retry_due([elsewhere, attempt("pending", ago(1000))], NOW_MS) is False
    assert is_published_elsewhere_retry_due([attempt("deregistered", ago(DAY_MS))], NOW_MS) is False
    assert is_published_elsewhere_retry_due([], NOW_MS) is False


class TestIsWithdrawnBeforeAccessReturned:
  WITHDRAWN = attempt("deregistered", "2026-11-01T00:00:00.000Z")

  def test_republishes_an_id_withdrawn_when_the_plan_ended_once_access_is_back(self) -> None:
    assert is_withdrawn_before_access_returned([self.WITHDRAWN], "2026-11-20T00:00:00.000Z") is True

  def test_never_undoes_a_withdrawal_made_while_access_was_on_or_with_no_access_time(self) -> None:
    assert is_withdrawn_before_access_returned([self.WITHDRAWN], "2026-10-01T00:00:00.000Z") is False
    assert is_withdrawn_before_access_returned([self.WITHDRAWN], None) is False

  def test_leaves_a_live_or_failed_latest_attempt_to_the_other_rules(self) -> None:
    live = attempt("registered", "2026-10-01T00:00:00.000Z")
    failed = attempt("failed", "2026-11-02T00:00:00.000Z", "X")
    assert is_withdrawn_before_access_returned([self.WITHDRAWN, live], "2026-11-20T00:00:00.000Z") is False
    assert is_withdrawn_before_access_returned([self.WITHDRAWN, failed], "2026-11-20T00:00:00.000Z") is False


@pytest.mark.asyncio
class TestRegisterGrantedPeppolReceivers:
  async def test_publishes_granted_companies_with_no_registration_history_retries_a_crashed_attempt_and_leaves_the_rest_alone(
    self, session: AsyncSession, user: User
  ) -> None:
    names = ("new", "registered", "failed", "withdrawn", "crashed", "returned", "not-receiving", "not-enabled")
    companies = {name: await make_company(session, user, f"556000010{i}") for i, name in enumerate(names)}
    for i, name in enumerate(names):
      await grant(
        session,
        companies[name],
        i,
        requested_by=user.id if name == "new" else None,
        receive_enabled=name != "not-receiving",
        status="disabled" if name == "not-enabled" else "enabled",
        # Access that was switched on again after the withdrawal below.
        enabled_at=datetime(2026, 10, 20, tzinfo=UTC) if name == "returned" else datetime(2026, 9, 2, tzinfo=UTC),
      )
    october = datetime(2026, 10, 1, tzinfo=UTC)
    await insert_registration(session, companies["registered"], None, participant_identifier="5560000101", updated_at=october)
    await insert_registration(session, companies["failed"], None, status="failed", updated_at=october)
    await insert_registration(session, companies["withdrawn"], None, status="deregistered", updated_at=october)
    await insert_registration(session, companies["returned"], None, status="deregistered", updated_at=october)
    await insert_registration(session, companies["crashed"], None, status="pending", participant_identifier="5560000104", updated_at=stale_at())
    transport = Transport()

    summary = await register_granted_peppol_receivers(session, transport)  # type: ignore[arg-type]

    assert summary == RegisterGrantedPeppolSummary(registered=[str(companies[name]) for name in ("new", "crashed", "returned")])
    assert [(r.participant.identifier, r.tenant_reference) for r in transport.registered] == [
      ("5560000100", str(companies["new"])),
      ("5560000104", str(companies["crashed"])),
      ("5560000105", str(companies["returned"])),
    ]
    new_row = await only_row(session, companies["new"])
    assert (new_row["user_id"], new_row["status"]) == (user.id, "registered")
    crashed = await registration_rows(session, companies["crashed"])
    assert sorted((row["status"], row["user_id"]) for row in crashed) == [("failed", None), ("registered", None)]

  async def test_stops_at_the_per_run_limit_oldest_request_first_and_does_not_count_skipped_companies_against_it(
    self, session: AsyncSession, user: User
  ) -> None:
    sandbox = await make_company(session, user, "5560000001", is_sandbox=True)
    personnummer = await make_company(session, user, "8001011234", entity_type="enskild_firma")
    no_settings = await make_company(session, user, settings=False)
    first = await make_company(session, user, "5560000002")
    second = await make_company(session, user, "5560000003")
    # A request without a time comes last, whichever row was written first.
    await grant(session, second, requested_at=None)
    for i, company_id in enumerate((sandbox, personnummer, no_settings, first)):
      await grant(session, company_id, i)
    transport = Transport()

    summary = await register_granted_peppol_receivers(session, transport, limit=1)  # type: ignore[arg-type]

    assert summary == RegisterGrantedPeppolSummary(
      registered=[str(first)],
      skipped=[
        {"companyId": str(sandbox), "reason": "PEPPOL_SANDBOX_NOT_ALLOWED"},
        {"companyId": str(personnummer), "reason": "PEPPOL_REGISTRATION_PERSONAL_NUMBER"},
        {"companyId": str(no_settings), "reason": "INVOICE_SEND_COMPANY_SETTINGS_MISSING"},
      ],
    )
    assert len(transport.registered) == 1

  async def test_records_a_refusal_with_the_transport_code_and_goes_on(self, session: AsyncSession, user: User) -> None:
    elsewhere, fine = await make_company(session, user, "5560000001"), await make_company(session, user, "5560000002")
    await grant(session, elsewhere, 0)
    await grant(session, fine, 1)
    transport = Transport()
    transport.register_errors["5560000001"] = transport_failure(ELSEWHERE, False)
    summary = await register_granted_peppol_receivers(session, transport)  # type: ignore[arg-type]
    assert summary == RegisterGrantedPeppolSummary(registered=[str(fine)], failed=[{"companyId": str(elsewhere), "reason": ELSEWHERE}])

  async def test_stops_at_the_contracted_cap(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_settings, "PEPPOL_RECEIVING_MAX_REGISTRATIONS", "2")
    for i in range(2):
      await insert_registration(session, await make_company(session, user, f"555000000{i}"), None, participant_identifier=f"555000000{i}")
    a, b = await make_company(session, user, "5560000001"), await make_company(session, user, "5560000002")
    await grant(session, a, 0)
    await grant(session, b, 1)
    transport = Transport()
    summary = await register_granted_peppol_receivers(session, transport)  # type: ignore[arg-type]
    assert summary == RegisterGrantedPeppolSummary(failed=[{"companyId": str(a), "reason": "PEPPOL_REGISTRATION_CAP_REACHED"}])
    assert transport.registered == []

  async def test_retries_a_company_published_elsewhere_a_day_later_after_the_never_attempted_ones_and_does_not_page_when_it_is_still_there(
    self, session: AsyncSession, user: User
  ) -> None:
    # crm#1556
    names = ("waiting", "moved", "too-soon", "gave-up", "new")
    companies = {name: await make_company(session, user, f"556000020{i}") for i, name in enumerate(names)}
    for i, name in enumerate(names):
      await grant(session, companies[name], i)
    attempts = {"moved": [3 * DAY_MS], "waiting": [DAY_MS + 60_000], "too-soon": [DAY_MS - 60_000]}
    attempts["gave-up"] = [2 * DAY_MS] * PEPPOL_PUBLISHED_ELSEWHERE_MAX_ATTEMPTS
    for name, ages in attempts.items():
      for age in ages:
        await insert_registration(session, companies[name], None, status="failed", updated_at=ago(age), last_error_code=ELSEWHERE)
    transport = Transport()
    transport.register_errors["5560000200"] = transport_failure(ELSEWHERE, False)

    summary = await register_granted_peppol_receivers(session, transport, now=NOW_MS)  # type: ignore[arg-type]

    # The never-attempted company first, then the oldest attempt; the old operator still holds the last one.
    assert [r.tenant_reference for r in transport.registered] == [str(companies[name]) for name in ("new", "moved", "waiting")]
    assert summary == RegisterGrantedPeppolSummary(
      registered=[str(companies["new"]), str(companies["moved"])], skipped=[{"companyId": str(companies["waiting"]), "reason": ELSEWHERE}]
    )
    waiting = await registration_rows(session, companies["waiting"])
    assert [(row["status"], row["last_error_code"]) for row in waiting] == [("failed", ELSEWHERE)] * 2

  async def test_counts_a_retry_against_the_per_run_limit(self, session: AsyncSession, user: User) -> None:
    moved, new = await make_company(session, user, "5560000001"), await make_company(session, user, "5560000004")
    await grant(session, moved, 0)
    await grant(session, new, 1)
    await insert_registration(session, moved, None, status="failed", updated_at=ago(2 * DAY_MS), last_error_code=ELSEWHERE)
    transport = Transport()
    summary = await register_granted_peppol_receivers(session, transport, now=NOW_MS, limit=1)  # type: ignore[arg-type]
    assert summary == RegisterGrantedPeppolSummary(registered=[str(new)])
    assert len(transport.registered) == 1

  async def test_does_nothing_on_a_send_only_transport_or_without_grants_and_raises_when_the_history_cannot_be_read(
    self, session: AsyncSession, user: User
  ) -> None:
    transport = Transport()
    assert await register_granted_peppol_receivers(session, transport) == RegisterGrantedPeppolSummary()  # type: ignore[arg-type]
    company_id = await make_company(session, user, "5560000001")
    await grant(session, company_id)
    assert await register_granted_peppol_receivers(session, Transport(receives=False)) == RegisterGrantedPeppolSummary()  # type: ignore[arg-type]
    assert await registration_rows(session, company_id) == []
    await refuse_reads(session, "peppol_registrations")
    with pytest.raises(RuntimeError, match="Failed to read Peppol registrations: "):
      await register_granted_peppol_receivers(session, transport)  # type: ignore[arg-type]
    assert transport.registered == []
