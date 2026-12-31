# ruff: noqa: E501
"""The refusal of a send through Kivra or Billo while the company's sending there is not active (port of
src/lib/digital-mailboxes/sending-not-active.ts): DIGITAL_MAILBOX_SENDING_NOT_ACTIVE, saying where it stands (details.state) and what
that leaves to do.

  - off: nobody switched sending on, or it was switched off. A company admin switches it on under Inställningar › Kopplingar.
  - pending: sending is switched on and waits for the provider to accept Fortknox's access request (the company already sends through it
    via another service). Nothing to do but wait: the cron asks the provider and switches sending on when it accepts.
  - rejected: the provider declined the request. Switching sending on again asks once more; otherwise Fortknox helps.

The invoice send and the payslip send refuse with the same answer."""

from typing import Any

from api.notifications.digital_mailboxes.connections import sender_request_of
from api.notifications.digital_mailboxes.sending_status import DIGITAL_MAILBOX_PROVIDER_NAMES, sending_state_of
from api.notifications.digital_mailboxes.types import DigitalMailboxProviderId

_SWITCH_SV = "Utskick av fakturor och lönebesked"


def _switch_path(name: str) -> str:
  """Where the switch is, in the app's own words."""
  return f"Inställningar › Kopplingar › {name} › {_SWITCH_SV}"


def _pending(name: str) -> dict[str, Any]:
  return {
    "messageSv": f"Utskick via {name} är påslaget men väntar på att {name} godkänner det: företaget skickar redan via {name} genom en annan tjänst, och vi har bett om att Fortknox också får skicka. Utskicken startar av sig själva när {name} har godkänt, det brukar gå fort under kontorstid. Skicka med e-post så länge.",
    "messageEn": f"Sending through {name} is switched on and waits for {name} to approve it: the company already sends through {name} via another service, and we have asked for Fortknox to send too. Sending starts by itself once {name} approves, usually quickly during office hours. Send by email meanwhile.",
    "remediation": {
      "description": f"details.state pending: sending is switched on and waits for {name} to accept Fortknox's access request (the company already sends through {name} via another service). Nothing to do but wait: Fortknox asks the provider on a schedule and switches sending on when it accepts. Do not retry in a loop; send by email meanwhile (channel email) if it cannot wait."
    },
  }


def _rejected(name: str) -> dict[str, Any]:
  return {
    "messageSv": f"{name} nekade att Fortknox skickar för företaget, eftersom företaget redan skickar via {name} genom en annan tjänst. Slå på utskicken igen under {_switch_path(name)} för att fråga på nytt, eller kontakta oss så hjälper vi till. Skicka med e-post så länge.",
    "messageEn": f"{name} declined to let Fortknox send for the company, since the company already sends through {name} via another service. Switch sending on again under {_switch_path(name)} to ask once more, or contact us and we will help. Send by email meanwhile.",
    "remediation": {
      "description": f"details.state rejected: {name} declined Fortknox's access request. A company admin can switch \"{_SWITCH_SV}\" on again under Settings, Connections (/settings/connections), which asks {name} once more, or contact Fortknox for help; an agent or API key cannot. Until then send by email: channel email, the default."
    },
  }


def _off(name: str) -> dict[str, Any]:
  return {
    "messageSv": f"Utskick via {name} är inte påslaget för företaget. En administratör slår på det under {_switch_path(name)}. Skicka med e-post så länge.",
    "messageEn": f"Sending through {name} is not switched on for the company. An admin switches it on under {_switch_path(name)}. Send by email meanwhile.",
    "remediation": {
      "description": f'details.state off: sending through {name} is not switched on. A company admin switches on "{_SWITCH_SV}" for {name} under Settings, Connections (/settings/connections); an agent or API key cannot. Until then send by email: channel email, the default.'
    },
  }


def is_active_sender(connection: dict[str, Any] | None) -> bool:
  """Whether the company sends through the provider: sending switched on, with the sender (tenant) the provider gave. Everything that
  sends asks this."""
  return connection is not None and connection["send_state"] == "active" and bool(connection["tenant_ref"])


def sending_not_active_refusal(provider: DigitalMailboxProviderId, connection: dict[str, Any] | None) -> dict[str, Any]:
  """`{code, details: {state}, messageSv, messageEn, remediation}` while the company does not send through `provider` (is_active_sender
  is false). An active row without its tenant cannot send either and reads as off: switching sending on again registers the sender."""
  request = sender_request_of(connection)
  state = sending_state_of({"send_state": connection["send_state"], "send_request": request["status"] if request else None} if connection else None)
  if state == "active":
    state = "off"
  texts = {"off": _off, "pending": _pending, "rejected": _rejected}[state]
  return {"code": "DIGITAL_MAILBOX_SENDING_NOT_ACTIVE", "details": {"state": state}, **texts(DIGITAL_MAILBOX_PROVIDER_NAMES[provider])}
