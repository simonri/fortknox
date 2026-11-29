"""Ports of src/lib/invoices/__tests__/peppol-access.test.ts (7), peppol-transport.test.ts (5) and
peppol-delivery.test.ts (1): the Peppol gate, the transport registry and the delivery fingerprint, ported early by
invoicing.api.01 for GET /invoices/{id}/peppol/deliveries.

The TS queued the access row and the send count on a mocked service client. Here the access row and the deliveries
are real rows; an upsert the TS inspected is read back from peppol_access.
"""

from typing import Any
from uuid import UUID

import pytest
from api.invoices import peppol_access, peppol_transport
from api.invoices.peppol_access import check_peppol_send_permission, request_peppol_access, set_peppol_access, summarize_peppol_access
from api.invoices.peppol_delivery import sha256_hex
from api.invoices.peppol_transport import get_peppol_transport, get_peppol_transport_availability, register_peppol_transport
from api.models.user import User
from api.settings import settings
from api.tests.fixtures.pg import insert_fiscal_period
from api.tests.invoicing.conftest import insert_invoice
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


def row(**overrides: Any) -> dict[str, Any]:
  return {
    "company_id": "company-1",
    "status": "enabled",
    "max_sends": 50,
    "receive_enabled": False,
    "requested_at": "2026-08-21T15:00:00.000Z",
    "requested_by": "user-1",
    "request_note": None,
    "enabled_at": "2026-08-21T16:00:00.000Z",
    "enabled_by": "jakob",
    "disabled_at": None,
    "note": None,
    "created_at": "2026-08-21T15:00:00.000Z",
    "updated_at": "2026-08-21T16:00:00.000Z",
    **overrides,
  }


# ── peppol-access.ts ──


class TestSummarizePeppolAccess:
  def test_is_locked_without_a_row_and_reports_sends_only_when_enabled(self) -> None:
    assert summarize_peppol_access(None, 0).items() >= {"status": "none", "send_enabled": False, "receive_enabled": False, "remaining_sends": None}.items()
    assert summarize_peppol_access(row(status="requested"), 0).items() >= {"status": "requested", "send_enabled": False}.items()
    assert summarize_peppol_access(row(), 12).items() >= {"send_enabled": True, "max_sends": 50, "sent_count": 12, "remaining_sends": 38}.items()
    assert summarize_peppol_access(row(max_sends=None), 12).items() >= {"max_sends": None, "remaining_sends": None}.items()
    assert summarize_peppol_access(row(receive_enabled=True), 0)["receive_enabled"] is True
    assert summarize_peppol_access(row(status="disabled", receive_enabled=True, disabled_at="x"), 0)["receive_enabled"] is False


async def stored_access(session: AsyncSession, company: UUID) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT * FROM peppol_access WHERE company_id = :c"), {"c": company})).mappings().one())


async def insert_sends(session: AsyncSession, company: UUID, user: User, n: int) -> None:
  await insert_fiscal_period(session, user.id, company)
  for i in range(n):
    invoice = await insert_invoice(session, company, user.id, status="sent", invoice_number=f"F{i + 1:03d}")
    await session.execute(
      text("""
        INSERT INTO peppol_deliveries (company_id, user_id, invoice_id, recipient_scheme, recipient_identifier, customization_id, profile_id,
                                       filename, xml_payload, xml_sha256, provider, provider_submission_id, status, retention_expires_at)
        VALUES (:c, :u, :i, '0007', '5560000000', 'urn:cen.eu:en16931:2017', 'urn:fdc:peppol.eu:2017:poacc:billing:01:1.0',
                'invoice.xml', '<Invoice/>', encode(sha256(convert_to('<Invoice/>', 'UTF8')), 'hex'), 'qvalia', :s, 'submission_accepted',
                (SELECT p.retention_expires_at FROM fiscal_periods p WHERE p.company_id = :c ORDER BY p.period_end DESC LIMIT 1))
      """),
      {"c": company, "u": user.id, "i": invoice, "s": f"sub-{i}"},
    )


@pytest.mark.asyncio
class TestCheckPeppolSendPermission:
  async def test_refuses_a_company_without_a_grant_before_counting_anything(
    self, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    counted: list[Any] = []

    async def spy(*args: Any) -> int:
      counted.append(args)
      return 0

    monkeypatch.setattr(peppol_access, "count_peppol_sends", spy)
    result = await check_peppol_send_permission(session, company)
    assert (result["ok"], result["code"]) == (False, "PEPPOL_ACCESS_REQUIRED")
    assert counted == []

  async def test_refuses_a_requested_or_disabled_company(self, session: AsyncSession, company: UUID, user: User) -> None:
    await request_peppol_access(session, company, user.id, None)
    assert (await check_peppol_send_permission(session, company))["code"] == "PEPPOL_ACCESS_REQUIRED"
    await set_peppol_access(session, company, status="disabled", by="jakob")
    assert (await check_peppol_send_permission(session, company))["code"] == "PEPPOL_ACCESS_REQUIRED"

  async def test_allows_an_enabled_company_under_its_cap_and_refuses_at_the_cap(self, session: AsyncSession, company: UUID, user: User) -> None:
    await set_peppol_access(session, company, status="enabled", max_sends=3, by="jakob")
    await insert_sends(session, company, user, 2)
    assert await check_peppol_send_permission(session, company) == {"ok": True, "remaining": 1}

    await set_peppol_access(session, company, status="enabled", max_sends=2, by="jakob")
    result = await check_peppol_send_permission(session, company)
    assert (result["ok"], result["code"]) == (False, "PEPPOL_SEND_LIMIT_REACHED")

  async def test_treats_a_null_cap_as_unlimited(self, session: AsyncSession, company: UUID, user: User) -> None:
    await set_peppol_access(session, company, status="enabled", max_sends=None, by="jakob")
    await insert_sends(session, company, user, 3)
    assert await check_peppol_send_permission(session, company) == {"ok": True, "remaining": None}


@pytest.mark.asyncio
class TestRequestAndSetPeppolAccess:
  async def test_creates_a_request_is_idempotent_on_a_second_ask_and_refuses_when_already_enabled(
    self, session: AsyncSession, company: UUID, user: User
  ) -> None:
    first = await request_peppol_access(session, company, user.id, "offentlig sektor")
    assert (first["ok"], first["created"]) == (True, True)
    stored = await stored_access(session, company)
    assert (stored["status"], stored["requested_by"], stored["request_note"]) == ("requested", user.id, "offentlig sektor")
    requested_at = stored["requested_at"]

    second = await request_peppol_access(session, company, user.id, None)
    assert (second["ok"], second["created"]) == (True, False)
    assert (await stored_access(session, company))["requested_at"] == requested_at

    await set_peppol_access(session, company, status="enabled", by="jakob")
    assert await request_peppol_access(session, company, user.id, None) == {"ok": False, "code": "PEPPOL_ACCESS_ALREADY_ENABLED"}

  async def test_grants_with_a_cap_and_receiving_flag_and_disables_without_touching_the_cap(self, session: AsyncSession, company: UUID) -> None:
    granted = await set_peppol_access(session, company, status="enabled", max_sends=25, receive_enabled=True, by="jakob")
    assert (granted["status"], granted["max_sends"], granted["receive_enabled"], granted["enabled_by"], granted["disabled_at"]) == (
      "enabled",
      25,
      True,
      "jakob",
      None,
    )
    assert isinstance(granted["enabled_at"], str)

    disabled = await set_peppol_access(session, company, status="disabled", by="jakob")
    assert disabled["status"] == "disabled"
    assert disabled["max_sends"] == 25
    assert isinstance(disabled["disabled_at"], str)


# ── peppol-transport.ts ──


class FakeTransport:
  def __init__(self, provider: str) -> None:
    self.provider = provider
    self.tenant_id = provider


class TestPeppolTransportRegistry:
  @pytest.fixture(autouse=True)
  def _clean(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(peppol_transport, "_transports", {})
    monkeypatch.setattr(settings, "PEPPOL_TRANSPORT_PROVIDER", "")

  def test_defaults_to_the_connector_transport_when_that_is_the_only_registered_adapter_and_no_provider_is_selected(
    self, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    register_peppol_transport(FakeTransport("connector"))  # type: ignore[arg-type]
    assert get_peppol_transport_availability() == {"available": True, "provider": "connector"}
    monkeypatch.setattr(settings, "PEPPOL_TRANSPORT_PROVIDER", "qvalia")
    assert get_peppol_transport_availability() == {"available": False, "provider": None, "reason": "provider_adapter_unavailable"}

  def test_stays_truthfully_unavailable_until_a_provider_is_selected(self) -> None:
    assert get_peppol_transport_availability() == {"available": False, "provider": None, "reason": "provider_selection_required"}

  def test_does_not_claim_availability_for_a_configured_but_absent_adapter(self, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "PEPPOL_TRANSPORT_PROVIDER", "storecove")
    assert get_peppol_transport_availability() == {"available": False, "provider": None, "reason": "provider_adapter_unavailable"}

  def test_registers_and_removes_an_explicit_adapter_without_a_core_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeTransport("Storecove")
    unregister = register_peppol_transport(transport)  # type: ignore[arg-type]
    monkeypatch.setattr(settings, "PEPPOL_TRANSPORT_PROVIDER", "storecove")
    assert get_peppol_transport("STORECOVE") is transport
    assert get_peppol_transport_availability() == {"available": True, "provider": "storecove"}
    unregister()
    assert get_peppol_transport("storecove") is None

  def test_rejects_duplicate_provider_registrations(self) -> None:
    register_peppol_transport(FakeTransport("qvalia"))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Peppol transport already registered: qvalia"):
      register_peppol_transport(FakeTransport("QVALIA"))  # type: ignore[arg-type]


# ── peppol-delivery.ts ──


class TestSha256Hex:
  def test_produces_a_stable_lowercase_fingerprint_for_the_exact_xml_bytes(self) -> None:
    assert sha256_hex("<Invoice>åäö</Invoice>") == "ab1c7c9e3a2780e73140e40a0af1a1d355026e3b754049bc6b0e8d03490b4d65"
