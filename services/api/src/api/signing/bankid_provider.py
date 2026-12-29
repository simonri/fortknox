"""Core's side of the boundary to TIC for BankID signing (port of src/lib/signing/bankid-provider.ts).

Core never imports the TIC integration: the signing ceremony reaches TIC Identity only through the registry's `services`, the seam
api.integrations.skatteverket uses. The shared shapes live here, so the integration (which may import core) and core agree.

The services never raise across the seam: a provider failure is a result. They hide TIC's own rules from core: a completed sign session's
result is handed out at most twice (poll and collect combined), so pollBankIdSignature collects the signature in the same call that sees the
session complete, and answers `gone` when TIC will not hand it out again.

BankID is hosted-only: with the flag off (always off self-hosted) or the TIC integration not registered, resolve_bankid_signing answers None
and every signing door answers SIGNING_UNAVAILABLE."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from api.auth import bankid
from api.integrations.registry import extension_registry


@dataclass(frozen=True, slots=True)
class BankIdSignStartInput:
  # The signer's IP as the proxy forwarded it; BankID requires it.
  end_user_ip: str
  # simpleMarkdownV1, shown in the BankID app and bound by the signature.
  user_visible_data: str
  # Bound by the signature, not shown: the document hash and ids.
  user_non_visible_data: str
  user_agent: str | None = None
  # 12 digits; when set, only this person can sign the order.
  personal_number: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class BankIdSignStarted:
  session_id: str
  auto_start_token: str
  qr_start_token: str
  qr_start_secret: str
  expires_at: str


@dataclass(frozen=True, slots=True)
class CollectedBankIdSignature:
  """A completed signature, collected once. Carries a full personnummer: never log it."""

  personal_number: str = field(repr=False)
  given_name: str
  surname: str
  name: str
  completed_at: str
  # XML-DSig, base64; it carries the personnummer too.
  signature_xml: str = field(repr=False)
  # OCSP response, base64.
  ocsp_response: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class BankIdSignPoll:
  # gone: the session is unknown or expired, or TIC already handed its result out.
  status: Literal["pending", "complete", "failed", "cancelled", "gone"]
  # pending and failed.
  hint_code: str | None = None
  # pending.
  qr_start_token: str | None = None
  qr_start_secret: str | None = None
  # complete.
  signature: CollectedBankIdSignature | None = None


@dataclass(frozen=True, slots=True)
class BankIdSigningFailure:
  code: Literal["NOT_CONFIGURED", "RATE_LIMITED", "TIMEOUT", "PROVIDER_ERROR"]
  http_status: int | None = None


@dataclass(frozen=True, slots=True)
class BankIdSigningServices:
  """What the TIC integration puts on its `services` for signing, under the keys of SERVICE_KEYS."""

  start: Callable[[BankIdSignStartInput], Awaitable[BankIdSignStarted | BankIdSigningFailure]]
  poll: Callable[[str], Awaitable[BankIdSignPoll | BankIdSigningFailure]]
  cancel: Callable[[str], Awaitable[BankIdSigningFailure | None]]


SERVICE_KEYS: Final = ("startBankIdSignature", "pollBankIdSignature", "cancelBankIdSignature")


def resolve_bankid_signing() -> BankIdSigningServices | None:
  """The wired signing provider, or None when BankID signing is unavailable here."""
  if not bankid.is_bankid_enabled():
    return None
  extension = extension_registry.get("tic")
  services: dict[str, Any] = (extension.services if extension else None) or {}
  start, poll, cancel = (services.get(key) for key in SERVICE_KEYS)
  if not (callable(start) and callable(poll) and callable(cancel)):
    return None
  return BankIdSigningServices(start, poll, cancel)
