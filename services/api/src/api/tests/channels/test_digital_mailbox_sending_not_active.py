"""Port of src/lib/digital-mailboxes/__tests__/sending-not-active.test.ts: a send refused while the company's sending is not active names
where it stands (details.state) and what that leaves to do."""

from typing import Any

import pytest
from api.notifications.digital_mailboxes import is_active_sender, sending_not_active_refusal
from api.notifications.digital_mailboxes.sending_status import sending_state_of


def requested(status: str) -> dict[str, Any]:
  request = {"ref": "req-1", "status": status, "requested_at": "2026-11-20T10:00:00Z", "requested_by": "user-1"}
  return {"send_state": "off", "provider_meta": {"sender_request": request}}


def test_an_active_sender_is_sending_switched_on_with_its_tenant() -> None:
  assert is_active_sender({"send_state": "active", "tenant_ref": "tk1"}) is True
  assert is_active_sender({"send_state": "active", "tenant_ref": None}) is False
  assert is_active_sender({"send_state": "off", "tenant_ref": "tk1"}) is False
  assert is_active_sender(None) is False


class TestSendingNotActiveRefusal:
  @pytest.mark.parametrize("connection", [None, {"send_state": "off", "provider_meta": {}}, {"send_state": "ended", "provider_meta": {}}])
  def test_off_never_switched_on_an_admin_switches_it_on_under_kopplingar(self, connection: dict[str, Any] | None) -> None:
    refusal = sending_not_active_refusal("kivra", connection)
    assert (refusal["code"], refusal["details"]) == ("DIGITAL_MAILBOX_SENDING_NOT_ACTIVE", {"state": "off"})
    assert refusal["messageSv"] == (
      "Utskick via Kivra är inte påslaget för företaget. En administratör slår på det under Inställningar › Kopplingar › Kivra › "
      + "Utskick av fakturor och lönebesked. Skicka med e-post så länge."
    )
    assert refusal["messageEn"].startswith("Sending through Kivra is not switched on for the company.")
    assert refusal["remediation"]["description"].startswith("details.state off:")
    assert "/settings/connections" in refusal["remediation"]["description"]

  def test_pending_switched_on_and_waiting_for_kivras_approval_nothing_to_do_but_wait(self) -> None:
    refusal = sending_not_active_refusal("kivra", requested("pending"))
    assert refusal["details"] == {"state": "pending"}
    assert refusal["messageSv"].startswith("Utskick via Kivra är påslaget men väntar på att Kivra godkänner det")
    assert "startar av sig själva" in refusal["messageSv"]
    assert refusal["messageEn"].startswith("Sending through Kivra is switched on and waits for Kivra to approve it")
    assert "Nothing to do but wait" in refusal["remediation"]["description"]
    assert "/settings/connections" not in refusal["remediation"]["description"]

  def test_rejected_kivra_declined_switch_sending_on_again_to_ask_once_more_or_contact_us(self) -> None:
    refusal = sending_not_active_refusal("kivra", requested("rejected"))
    assert refusal["details"] == {"state": "rejected"}
    assert refusal["messageSv"].startswith("Kivra nekade att Fortknox skickar för företaget")
    assert "Slå på utskicken igen under Inställningar › Kopplingar › Kivra" in refusal["messageSv"]
    assert "kontakta oss" in refusal["messageSv"]
    assert refusal["messageEn"].startswith("Kivra declined to let Fortknox send for the company")
    assert refusal["remediation"]["description"].startswith("details.state rejected:")

  def test_names_the_provider_it_was_asked_about(self) -> None:
    assert "Utskick via Billo" in sending_not_active_refusal("billo", None)["messageSv"]

  def test_reads_a_row_switched_on_without_its_tenant_as_off_it_cannot_send(self) -> None:
    assert sending_not_active_refusal("kivra", {"send_state": "active", "provider_meta": {}})["details"] == {"state": "off"}


def test_the_sending_state_reads_active_before_any_access_request_the_request_otherwise_and_off_without_either() -> None:
  assert sending_state_of({"send_state": "active", "send_request": "pending"}) == "active"
  assert sending_state_of({"send_state": "off", "send_request": "pending"}) == "pending"
  assert sending_state_of({"send_state": "off", "send_request": "rejected"}) == "rejected"
  assert sending_state_of({"send_state": "ended", "send_request": None}) == "off"
  assert sending_state_of(None) == "off"
