"""The TIC side of BankID signing (port of src/extensions/general/tic/lib/bankid-signing.ts): the services the core signing ceremony resolves
through the extension registry (contract and rules: api.signing.bankid_provider).

Each call answers a result instead of raising, and keeps TIC's handout rule here: the poll that sees a sign session complete collects the
signature at once (or takes it from the poll itself), because TIC hands a completed result out at most twice (#2471). A session TIC no
longer knows, or whose result it already handed out, answers `gone`."""

from collections.abc import Awaitable, Callable
from typing import Any, Final

from api.company_lookup.tic import bankid_client
from api.company_lookup.tic.bankid_types import BankIdSignatureData, BankIdSignRequest, BankIdUser
from api.company_lookup.tic.tic_types import TICAPIError
from api.signing.bankid_provider import SERVICE_KEYS, BankIdSigningFailure, BankIdSignPoll, BankIdSignStarted, BankIdSignStartInput, CollectedBankIdSignature


def _failure(error: Exception) -> BankIdSigningFailure:
  if not isinstance(error, TICAPIError):
    return BankIdSigningFailure("PROVIDER_ERROR")
  if error.code == "NOT_CONFIGURED":
    return BankIdSigningFailure("NOT_CONFIGURED")
  if error.code == "RATE_LIMIT_EXCEEDED":
    return BankIdSigningFailure("RATE_LIMITED", 429)
  if error.code == "TIMEOUT":
    return BankIdSigningFailure("TIMEOUT")
  return BankIdSigningFailure("PROVIDER_ERROR", error.status_code)


def _is_gone(error: Exception) -> bool:
  """A 404 or 410 from TIC: the session no longer exists there."""
  return isinstance(error, TICAPIError) and error.status_code in (404, 410)


def _collected(user: BankIdUser | None, signature: BankIdSignatureData | None, completed_at: str | None) -> CollectedBankIdSignature | None:
  if not user or not user.get("personalNumber") or not signature or not signature.get("value") or not signature.get("ocspResponse") or not completed_at:
    return None
  return CollectedBankIdSignature(
    personal_number=user["personalNumber"],
    given_name=user.get("givenName", ""),
    surname=user.get("surname", ""),
    name=user.get("name", ""),
    completed_at=completed_at,
    signature_xml=signature["value"],
    ocsp_response=signature["ocspResponse"],
  )


async def start_bankid_signature(start: BankIdSignStartInput) -> BankIdSignStarted | BankIdSigningFailure:
  request: BankIdSignRequest = {
    "endUserIp": start.end_user_ip,
    "userVisibleData": start.user_visible_data,
    "userVisibleDataFormat": "simpleMarkdownV1",
    "userNonVisibleData": start.user_non_visible_data,
  }
  if start.user_agent:
    request["userAgent"] = start.user_agent
  if start.personal_number:
    request["personalNumber"] = start.personal_number
  try:
    session = await bankid_client.start_bankid_sign(request)
    return BankIdSignStarted(
      session_id=session["sessionId"],
      auto_start_token=session["autoStartToken"],
      qr_start_token=session["qrStartToken"],
      qr_start_secret=session["qrStartSecret"],
      expires_at=session["sessionExpiresAt"],
    )
  except Exception as error:
    return _failure(error)


async def _poll(session_id: str) -> BankIdSignPoll:
  poll = await bankid_client.poll_bankid_session(session_id)
  # A 410 answers TIC's error body verbatim, without a status.
  status = poll.get("status")
  if status == "pending":
    return BankIdSignPoll("pending", poll.get("hintCode"), poll.get("qrStartToken"), poll.get("qrStartSecret"))
  if status == "failed":
    return BankIdSignPoll("failed", poll.get("hintCode"))
  if status == "cancelled":
    return BankIdSignPoll("cancelled")
  if status != "complete":
    return BankIdSignPoll("gone")

  signature = _collected(poll.get("user"), poll.get("signature"), poll.get("completedAt"))
  if signature is None:
    collect = await bankid_client.collect_bankid_result(session_id)
    if collect.get("status") == "complete":
      signature = _collected(collect.get("user") or poll.get("user"), collect.get("signature"), collect.get("completedAt") or poll.get("completedAt"))
  return BankIdSignPoll("complete", signature=signature) if signature else BankIdSignPoll("gone")


async def poll_bankid_signature(session_id: str) -> BankIdSignPoll | BankIdSigningFailure:
  try:
    return await _poll(session_id)
  except Exception as error:
    return BankIdSignPoll("gone") if _is_gone(error) else _failure(error)


async def cancel_bankid_signature(session_id: str) -> BankIdSigningFailure | None:
  try:
    await bankid_client.cancel_bankid_session(session_id)
  except Exception as error:
    # Cancelling a session TIC already dropped is done.
    return None if _is_gone(error) else _failure(error)
  return None


BANKID_SIGNING_SERVICES: Final[dict[str, Callable[..., Awaitable[Any]]]] = dict(
  zip(SERVICE_KEYS, (start_bankid_signature, poll_bankid_signature, cancel_bankid_signature), strict=True)
)
