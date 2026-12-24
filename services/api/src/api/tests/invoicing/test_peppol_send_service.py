"""Port of src/lib/invoices/__tests__/peppol-send-service.test.ts (4 cases, the it.each's 2 rows counted once):
peppol_after_issue_messages. Plus the port's own cases for what the TS covered only through the v1 and MCP doors
(public_api's peppol-invoice-ops tests): get_invoice_peppol_readiness and the send's dry run, over the rows the send
route's tests use."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
import structlog
from api.billing import service as billing_service
from api.common.structured_errors import get_error_entry
from api.invoices import peppol_transport
from api.invoices.peppol_send_service import get_invoice_peppol_readiness, peppol_after_issue_messages, send_invoice_via_peppol
from api.invoices.service import PeppolOperationContext
from api.models.user import User
from api.settings import settings
from api.tests.invoicing.conftest import invoice_row
from api.tests.invoicing.peppol_rows import insert_delivery
from api.tests.invoicing.test_peppol_send_route import INVOICE_ID, FakeTransport, attach, grant_access, ready, seed_company, seed_invoice
from sqlalchemy.ext.asyncio import AsyncSession

# ── peppol-send-service.test.ts ──────────────────────────────────────────────────────────────────────────────────


class TestPeppolAfterIssueMessages:
  @pytest.mark.parametrize("code", ["PEPPOL_SUBMISSION_REJECTED_AFTER_ISSUE", "PEPPOL_SUBMISSION_FAILED_AFTER_ISSUE"])
  def test_without_a_verifikat_or_a_reason_is_the_registry_text_which_holds_for_every_case(self, code: str) -> None:
    entry = get_error_entry(code)
    assert entry is not None
    assert peppol_after_issue_messages(code, {"invoice_status": "sent", "journal_entry_id": None, "reason": None}) == {
      "messageSv": entry.message_sv,
      "messageEn": entry.message_en,
    }
    # The composed sentence wins over the static one (thrown_message_sv).
    assert entry.thrown_message_sv is True

  def test_says_booked_only_when_the_invoice_has_its_verifikat(self) -> None:
    assert peppol_after_issue_messages("PEPPOL_SUBMISSION_FAILED_AFTER_ISSUE", {"journal_entry_id": "je-1"}) == {
      "messageSv": "Fakturan är utfärdad och bokförd, men kunde inte skickas via Peppol just nu. Försök igen om en stund, eller skicka PDF:en via e-post.",
      "messageEn": "The invoice is issued and booked, but could not be sent via Peppol right now. Try again shortly, or send the PDF by email.",
    }

  def test_carries_the_access_points_reason_on_a_refusal_as_one_clause(self) -> None:
    messages = peppol_after_issue_messages(
      "PEPPOL_SUBMISSION_REJECTED_AFTER_ISSUE", {"journal_entry_id": "je-1", "reason": "  Duplicate Invoice,\n F-1 request rejected!  "}
    )
    assert messages is not None
    assert messages["messageSv"] == (
      "Fakturan är utfärdad och bokförd, men Peppol-operatören tog inte emot den: Duplicate Invoice, F-1 request rejected. "
      + "Rätta och skicka igen, eller skicka PDF:en via e-post."
    )
    assert messages["messageEn"] == (
      "The invoice is issued and booked, but the Peppol access point did not accept it: Duplicate Invoice, F-1 request rejected. "
      + "Correct it and send again, or send the PDF by email."
    )

  def test_answers_nothing_for_any_other_code(self) -> None:
    assert peppol_after_issue_messages("PEPPOL_SUBMISSION_REJECTED", {"journal_entry_id": "je-1"}) is None
    assert peppol_after_issue_messages("PEPPOL_DUPLICATE_INVOICE_NUMBER", None) is None


# ── readiness and the dry run (port-only) ────────────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _no_transport(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "PEPPOL_TRANSPORT_PROVIDER", "")
  monkeypatch.setattr(peppol_transport, "_transports", {})


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> FakeTransport:
  fake = FakeTransport()
  monkeypatch.setattr(settings, "PEPPOL_TRANSPORT_PROVIDER", "qvalia")
  peppol_transport.register_peppol_transport(fake)
  return fake


def _ctx(session: AsyncSession, company: UUID, user: User) -> PeppolOperationContext:
  return PeppolOperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger("test"))


def _codes(data: dict[str, Any]) -> list[str]:
  return [b["code"] for b in data["blockers"]]


@pytest.mark.asyncio
class TestGetInvoicePeppolReadiness:
  async def test_an_issued_invoice_with_access_and_an_access_point_is_ready(
    self, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    await ready(session, company, user)
    outcome = await get_invoice_peppol_readiness(_ctx(session, company, user), str(INVOICE_ID))
    assert outcome.ok
    data = outcome.data
    assert (data["ready"], data["blockers"], data["will_issue_invoice"]) == (True, [], False)
    assert (data["sender"], data["recipient"]) == ({"scheme": "0007", "identifier": "5560160680"}, {"scheme": "0007", "identifier": "5566778899"})
    assert data["transport"] == {"available": True, "provider": "qvalia", "reason": None}
    assert data["access"] == {"status": "enabled", "send_enabled": True, "max_sends": 50, "sent_count": 0, "remaining_sends": 50}

  async def test_lists_every_failing_gate_where_the_send_stops_at_the_first(self, session: AsyncSession, company: UUID, user: User) -> None:
    await seed_company(session, company, user, sandbox=True)
    await seed_invoice(session, company, user, status="cancelled", your_reference=None)
    outcome = await get_invoice_peppol_readiness(_ctx(session, company, user), str(INVOICE_ID))
    data = outcome.data
    assert data["ready"] is False
    assert _codes(data) == [
      "PEPPOL_TRANSPORT_UNAVAILABLE",
      "PEPPOL_SANDBOX_NOT_ALLOWED",
      "PEPPOL_ACCESS_REQUIRED",
      "PEPPOL_SEND_INVALID_STATUS",
      "CANCELLED_INVOICE_UNSUPPORTED",
      "BUYER_REFERENCE_REQUIRED",
    ]
    assert data["blockers"][0]["field"] == "provider_selection_required"
    assert data["blockers"][1]["message_en"] == "Peppol sending is not available in the demo company. Create a real account to send e-invoices."
    assert data["transport"] == {"available": False, "provider": None, "reason": "provider_selection_required"}
    assert (data["sender"], data["recipient"]) == (None, None)

  async def test_a_numberless_draft_is_checked_with_a_placeholder_number_and_will_be_issued(
    self, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    await ready(session, company, user, status="draft", invoice_number=None)
    data = (await get_invoice_peppol_readiness(_ctx(session, company, user), str(INVOICE_ID))).data
    assert (data["ready"], data["will_issue_invoice"], data["invoice_number"]) == (True, True, None)
    assert data["recipient"] == {"scheme": "0007", "identifier": "5566778899"}

  async def test_an_exhausted_cap_is_a_blocker(self, session: AsyncSession, company: UUID, user: User, transport: FakeTransport) -> None:
    await seed_company(session, company, user)
    await grant_access(session, company, user, max_sends=1, sent=1)
    await seed_invoice(session, company, user)
    assert _codes((await get_invoice_peppol_readiness(_ctx(session, company, user), str(INVOICE_ID))).data) == ["PEPPOL_SEND_LIMIT_REACHED"]

  async def test_an_unknown_invoice_is_not_found(self, session: AsyncSession, company: UUID, user: User) -> None:
    outcome = await get_invoice_peppol_readiness(_ctx(session, company, user), str(INVOICE_ID))
    assert (outcome.ok, outcome.code) == (False, "INVOICE_NOT_FOUND")


@pytest.mark.asyncio
class TestSendDryRun:
  async def test_runs_the_gates_as_reads_and_writes_nothing(self, session: AsyncSession, company: UUID, user: User, transport: FakeTransport) -> None:
    await ready(session, company, user, status="draft", invoice_number=None)
    outcome = await send_invoice_via_peppol(_ctx(session, company, user), str(INVOICE_ID), dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    preview = outcome.preview
    assert preview["invoice"]["invoice_number"] == "(allocated atomically on commit)"
    assert (preview["will_issue_invoice"], preview["network_submitted"], preview["recipient_lookup"]) == (True, False, "on_commit")
    assert (preview["transport_provider"], preview["remaining_sends"]) == ("qvalia", 50)
    assert preview["recipient"] == {"scheme": "0007", "identifier": "5566778899"}
    # No number taken, nothing issued, nothing sent.
    invoice = await invoice_row(session, INVOICE_ID)
    assert (invoice["invoice_number"], invoice["status"]) == (None, "draft")
    assert (transport.lookups, transport.submissions) == ([], [])


REFUSAL = {
  "ok": False,
  "code": "USAGE_LIMIT_REACHED",
  "details": {"kind": "peppol_send", "used": 10},
  "messageSv": "Månadens 10 skickade e-fakturor är använda.",
}


@pytest.mark.asyncio
class TestUsageGate:
  @pytest.fixture(autouse=True)
  def _at_the_included_amount(self, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refusal(_session: Any, _company_id: Any, kind: str) -> Any:
      assert kind == "peppol_send"
      return REFUSAL

    monkeypatch.setattr(billing_service, "usage_gate_refusal", refusal)

  async def test_a_new_send_waits_with_the_gates_own_code_details_and_message(
    self, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    await ready(session, company, user)
    outcome = await send_invoice_via_peppol(_ctx(session, company, user), str(INVOICE_ID))
    assert (outcome.ok, outcome.code, outcome.details, outcome.message_sv) == (False, REFUSAL["code"], REFUSAL["details"], REFUSAL["messageSv"])
    assert (transport.lookups, transport.submissions) == ([], [])

  async def test_a_staged_delivery_the_network_never_got_is_still_a_new_send(
    self, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    await ready(session, company, user)
    await insert_delivery(session, company, user.id, invoice_id=INVOICE_ID, submitted_at=None)
    assert (await send_invoice_via_peppol(_ctx(session, company, user), str(INVOICE_ID))).code == "USAGE_LIMIT_REACHED"

  async def test_an_invoice_the_network_already_has_goes_again(self, session: AsyncSession, company: UUID, user: User, transport: FakeTransport) -> None:
    await ready(session, company, user)
    await insert_delivery(session, company, user.id, invoice_id=INVOICE_ID, submitted_at=datetime(2026, 8, 20, 10, 0, tzinfo=UTC))
    assert (await send_invoice_via_peppol(_ctx(session, company, user), str(INVOICE_ID), dry_run=True)).ok


@pytest.mark.asyncio
class TestReadinessAttachments:
  async def test_a_file_the_e_faktura_cannot_carry_is_a_blocker_judged_on_the_stored_metadata(
    self, session: AsyncSession, company: UUID, user: User, transport: FakeTransport
  ) -> None:
    await ready(session, company, user, status="draft", invoice_number=None)
    await attach(session, company, user, "Tidrapport.pdf", b"%PDF-1.7 tidrapport")
    ctx = _ctx(session, company, user)
    assert (await get_invoice_peppol_readiness(ctx, str(INVOICE_ID))).data["blockers"] == []
    await attach(session, company, user, "kvitto.png", b"\x89PNG\r\n\x1a\n" + bytes(16), "image/png")
    [blocker] = (await get_invoice_peppol_readiness(ctx, str(INVOICE_ID))).data["blockers"]
    # Both links carry the transaction's created_at, so the id decides which comes first.
    assert (blocker["code"], blocker["field"] in ("attachments[0]", "attachments[1]")) == ("PEPPOL_ATTACHMENT_NOT_PDF", True)
    assert "kvitto.png är ingen PDF" in blocker["message_sv"]
    assert "kvitto.png is not a PDF" in blocker["message_en"]
