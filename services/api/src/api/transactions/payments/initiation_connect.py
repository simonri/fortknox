"""The Connect adapter for bank payments (port of src/lib/payments/initiation/connect.ts): the one PaymentInitiationProvider this
installation registers, and the only route to the payment initiation provider for hosted and self-hosted alike. Accounted Connect
holds the provider's credentials and client certificate and serves the payments family of the contract; this adapter speaks those
operations and nothing else.

  - Availability: a connector key registers the adapter for every company of the installation. Which company may pay (paid plan,
    pilot list) is the orders domain's question, answered in order_switched_on, never at the service.
  - Idempotency keys are derived here from the order's own identifiers (the end-to-end id, a basket's signing and payment ids), so
    the orders domain keeps calling the port exactly once per write and a retry at the service answers with the first result. A
    signing start and a cancel are the writes without replay, one key per call: a restarted signing must create a new
    authorisation at the bank (an unused one costs nothing), and a cancel's answer (too late, needs signing) holds only for the
    moment it was given, so a later cancel must ask the bank again (cancel_idempotency_key).
  - Every failure becomes a PaymentProviderError that says what the bank may hold (to_payment_provider_error): the service's
    OUTCOME_UNKNOWN, an unreachable service on a write and an in-flight idempotency row all hold the order; a refusal carries the
    provider's own code.
"""

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any
from uuid import UUID, uuid4

from api.common.js_json import to_js_value
from api.common.logger import create_logger
from api.common.port_stub import PortStub
from api.mcp import service as connector
from api.transactions.payments.initiation_provider import (
  PAYMENT_NOT_FOUND,
  BankSigningCapabilities,
  CompanyVerification,
  CreatedPayment,
  PaymentCancelResult,
  PaymentInstruction,
  PaymentPartyContext,
  PaymentProviderError,
  PaymentProviderId,
  ProviderPaymentState,
  SigningBasket,
  SigningChallenge,
  SigningMethod,
  SigningProgress,
  SigningRedirectReturn,
  SigningStep,
  SigningTarget,
  StartedSigning,
  VerificationStart,
  register_payment_initiation_provider_if_absent,
)

PAYMENTS_CONNECT_TIMEOUT_MS = 30_000
"""Connect's own client timeout is 20 s; wait long enough to hear its answer, its timeout included."""
PAYMENT_REFUSED = "PAYMENT_REFUSED"
"""The code of the PaymentProviderError for a refusal the service relayed without a provider code."""

_UNSIGNED_PROVIDER_STATUSES = frozenset({"RCVD", "PDNG"})
"""Open Payments statuses of a payment the bank holds unsigned: received or pending, the two the service maps to 'submitted'. Every
other status is signed, final or not known to be unsigned."""

_SECOND_SIGNATURE_VIA_API = "AUTHORISATION_PENDING_API"
"""Open Payments' message, with PATC, that the bank takes the second signature through the API (a new authorisation under the other
signatory's PSU-ID) rather than in its online bank: SEB (written answer, 2026-10-28)."""

_NON_DIGITS = re.compile(r"[^0-9]")
_LEADING_CODE = re.compile(r"\s*([A-Z][A-Z0-9_]{2,}):")

log = create_logger("payments/connect")


def refusal_provider_code(provider_code: str | None, detail: str | None, operation: connector.PaymentsOperation) -> str | None:
  """The provider code a refused createPayment is known by. Open Payments may answer with the generic FORMAT_ERROR first and the
  bank's reason after it ("FORMAT_ERROR: Invalid ocrRef; OCR_REF_INVALID: ..."); Connect relays the first code as providerCode and
  every message as detail, "CODE: text" joined by "; ". For a create the specific code wins, so the person is told what to fix.
  Every other operation keeps FORMAT_ERROR: the signing restart reads it."""
  if provider_code != "FORMAT_ERROR" or not detail or operation != "createPayment":
    return provider_code
  for part in detail.split(";"):
    found = _LEADING_CODE.match(part)
    if found and found[1] != provider_code:
      return found[1]
  return provider_code


def to_connector_party(ctx: PaymentPartyContext) -> dict[str, Any]:
  """The port's party as the contract carries it: digits only for the organisationsnummer and the personnummer. Every operation
  sends it, so the affiliated bank reaches every payment, basket, status, cancel and signing call from this one place."""
  signer = ctx["signerPersonalNumber"]
  party: dict[str, Any] = {
    "orgNumber": _NON_DIGITS.sub("", ctx["companyOrgNumber"]),
    "accountContext": ctx["accountContext"],
    "debtorBic": ctx["debtorBic"],
    "signerPersonalNumber": _NON_DIGITS.sub("", signer) if signer else None,
    "psuIpAddress": ctx["psuIpAddress"],
    "psuUserAgent": ctx["psuUserAgent"],
    "affiliatedAspspId": ctx.get("affiliatedAspspId"),
  }
  if ctx.get("redirectPreferred"):
    party["redirectPreferred"] = True
  if ctx.get("psuAuthoriserId"):
    party["psuAuthoriserId"] = ctx.get("psuAuthoriserId")
  return party


def payment_idempotency_key(end_to_end_id: str, attempt: int | None = None) -> str:
  """The idempotency key of a create: the end-to-end id, and the attempt number once a payment created for the order was cancelled
  at the bank (a replay of the first key would answer the cancelled payment, not make a new one)."""
  return f"pay:{end_to_end_id}:{attempt}" if attempt is not None and attempt > 1 else f"pay:{end_to_end_id}"


def basket_idempotency_key(provider_payment_ids: Sequence[str], signing_id: str | None = None) -> str:
  """The idempotency key of a basket: the sorted payment ids, hashed, under the signing it is made for. A signing makes its basket
  once, so a retry of that signing names the same basket; a new signing over the same payments (a restart after a signing that
  failed while the bank kept its payments) makes a new one. Keyed by the payments alone, that restart got the dead basket of the
  earlier signing replayed, or a CONNECTOR_IDEMPOTENCY_MISMATCH when the party differed (crm#1282)."""
  digest = hashlib.sha256(",".join(sorted(provider_payment_ids)).encode()).hexdigest()
  return f"basket:{signing_id}:{digest}" if signing_id else f"basket:{digest}"


def cancel_idempotency_key(provider_payment_id: str) -> str:
  """The idempotency key of one cancel: the payment id and a fresh suffix, so every cancel asks the bank. A key made of the payment
  id alone named every cancel of the payment one request (crm#1282): the service replayed the first answer to a later cancel with
  the same body, and refused one from another caller (another party: the browser, an agent, the status sync), without asking the
  bank, for the 30 days it keeps the key. Asking the bank to cancel twice cannot pay anything; the adapter calls the service once
  per cancel, so one call is one attempt."""
  return f"cancel:{provider_payment_id}:{uuid4()}"


def _payment_state(state: Mapping[str, Any]) -> ProviderPaymentState:
  """The port's state of a payment: the provider's messages, what they say about a second signature, and, for a refused payment,
  the first of them as the reason (Open Payments answers RJCT with the reason code as its message)."""
  messages: list[str] = state["messages"]
  mapped: ProviderPaymentState = {"providerStatus": state["providerStatus"], "status": state["status"], "messages": messages}
  if _SECOND_SIGNATURE_VIA_API in messages:
    mapped["secondSignatureViaApi"] = True
  if state["status"] in ("rejected", "failed") and messages and messages[0]:
    mapped["refusalCode"] = messages[0]
  return mapped


def is_unsigned_provider_status(provider_status: str | None) -> bool:
  """Whether the bank's status for a payment says it is not signed."""
  return provider_status is not None and provider_status.upper() in _UNSIGNED_PROVIDER_STATUSES


def to_payment_provider_error(error: BaseException, operation: connector.PaymentsOperation) -> PaymentProviderError:
  """What a failed Connect call leaves at the bank, in the port's terms. The operation decides for the codes that do not say it
  themselves: an unreachable service after a write may have forwarded it (held), after a read nothing happened (retry later)."""
  if isinstance(error, PaymentProviderError):
    return error
  write = operation in connector.PAYMENTS_WRITE_OPERATIONS
  if not isinstance(error, connector.ConnectorCallError):
    return PaymentProviderError(f"Connect payments.{operation}: {error}", "CONNECTOR_FAILED", False, None, write)
  message, code, status = str(error), error.code, error.status
  match code:
    case "CONNECTOR_PAYMENTS_OUTCOME_UNKNOWN":
      return PaymentProviderError(message, code, False, status, True)
    case connector.CONNECTOR_UNREACHABLE_CODE:
      return PaymentProviderError(message, code, not write, status, write)
    case "CONNECTOR_IDEMPOTENCY_IN_FLIGHT":
      # Another attempt holds the lease: whatever it did is at the bank, or will be. Never send again.
      return PaymentProviderError(message, code, False, status, True)
    case "CONNECTOR_PAYMENTS_NOT_FOUND":
      return PaymentProviderError(message, PAYMENT_NOT_FOUND, False, status)
    case "CONNECTOR_PAYMENTS_REFUSED":
      refusal = refusal_provider_code(error.provider_code, error.detail, operation)
      return PaymentProviderError(message, PAYMENT_REFUSED if refusal is None else refusal, False, status)
    case "CONNECTOR_PAYMENTS_PROVIDER_FAILED" | "CONNECTOR_RATE_LIMITED" | "CONNECTOR_BANK_THROTTLED":
      # Throttled is the bank's own 429 (BANK_REQUEST_LIMIT_EXCEEDED): it refused the request before doing anything with it, write
      # or read, and asks for a short wait. Retried on the next status run; the person is told the bank is busy.
      return PaymentProviderError(message, code, True, status)
  if re.fullmatch(r"HTTP_(5[0-9]{2}|429)", code):
    return PaymentProviderError(message, code, True, status)
  # Configuration, scope, key, contract and request errors: a person or an operator must act.
  return PaymentProviderError(message, code, False, status)


def signing_step_from(sca_status: str | None) -> SigningStep | None:
  """The bank's SCA status (Open Payments' scaStatus) as the step the person is at."""
  match sca_status:
    case "authenticationStarted" | "psuIdentified" | "psuAuthenticated":
      return "identify"
    case "authoriseCreditorAccountStarted":
      return "approve_payee"
    case "scaMethodSelected" | "started":
      return "sign"
  return None


def _to_challenge(challenge: Mapping[str, Any] | None) -> SigningChallenge | None:
  if challenge is None:
    return None
  return {
    "approach": challenge["approach"],
    "autostartToken": challenge["autostartToken"],
    "qrData": challenge["qrData"],
    "qrImage": challenge.get("qrImage"),
    "redirectUrl": challenge["redirectUrl"],
  }


def _operator_must_act(error: BaseException, failure: PaymentProviderError) -> bool:
  """A failed call no retry fixes that is not the bank's answer: a configuration, scope, key, contract or request error, or an
  exception on our side of the service. A person or an operator must act, so it is logged at error here, whatever the door
  answers: a door answers a final failure as PAYMENT_PROVIDER_REFUSED, a 4xx, which is right for the bank's own refusal and its
  not-found, and would leave an outage of the integration at warn."""
  if failure.retryable or failure.outcome_unknown:
    return False
  return not (isinstance(error, connector.ConnectorCallError) and error.code in ("CONNECTOR_PAYMENTS_REFUSED", "CONNECTOR_PAYMENTS_NOT_FOUND"))


@dataclass(frozen=True, slots=True)
class ConnectPaymentsProviderDeps:
  fetch: Any = None
  timeout_ms: float = PAYMENTS_CONNECT_TIMEOUT_MS


class ConnectPaymentsProvider:
  """createConnectPaymentsProvider."""

  id: PaymentProviderId = "open_payments"

  def __init__(self, upstream: dict[str, str], deps: ConnectPaymentsProviderDeps | None = None) -> None:
    self._upstream = upstream
    self._deps = deps or ConnectPaymentsProviderDeps()

  async def _call(self, operation: connector.PaymentsOperation, company_id: UUID | str, body: Mapping[str, Any]) -> Any:
    try:
      return await connector.call_connector_operation(
        upstream=self._upstream,
        operation=f"payments.{operation}",
        definition=connector.PAYMENTS_OPERATIONS[operation],
        body=body,
        company_id=str(company_id),
        timeout_ms=self._deps.timeout_ms,
        fetch=self._deps.fetch,
      )
    except Exception as error:
      failure = to_payment_provider_error(error, operation)
      if _operator_must_act(error, failure):
        log.error(  # noqa: TRY400
          "payments connector call failed; a person or an operator must act",
          {"alert": True, "companyId": str(company_id), "operation": operation, "code": failure.code, "status": failure.http_status},
        )
      raise failure from error

  def is_available_for(self, company_id: UUID | str) -> bool:
    """One adapter for the whole installation: the paid plan and the pilot list are checked by the orders domain
    (order_switched_on), and an order that already exists must stay pollable and cancellable whatever the plan."""
    return True

  async def create_payment(self, ctx: PaymentPartyContext, instruction: PaymentInstruction) -> CreatedPayment:
    # The attempt number keys the create; the wire instruction is the contract's alone.
    wire = {key: value for key, value in instruction.items() if key != "attempt"}
    created = await self._call(
      "createPayment",
      ctx["companyId"],
      {
        "idempotencyKey": payment_idempotency_key(instruction["endToEndId"], instruction.get("attempt")),
        "party": to_connector_party(ctx),
        "instruction": to_js_value(wire),
      },
    )
    return {"providerPaymentId": created["providerPaymentId"], "product": created["product"], **_payment_state(created)}

  async def get_payment_state(self, ctx: PaymentPartyContext, provider_payment_id: str, product: str) -> ProviderPaymentState:
    return _payment_state(
      await self._call("paymentStatus", ctx["companyId"], {"party": to_connector_party(ctx), "providerPaymentId": provider_payment_id, "product": product})
    )

  async def create_signing_basket(self, ctx: PaymentPartyContext, provider_payment_ids: Sequence[str], signing_id: str | None = None) -> SigningBasket:
    basket = await self._call(
      "createBasket",
      ctx["companyId"],
      {
        "idempotencyKey": basket_idempotency_key(provider_payment_ids, signing_id),
        "party": to_connector_party(ctx),
        "providerPaymentIds": list(provider_payment_ids),
      },
    )
    return {"providerBasketId": basket["providerBasketId"]}

  async def start_signing(
    self, ctx: PaymentPartyContext, target: SigningTarget, method: SigningMethod, redirect: SigningRedirectReturn | None = None
  ) -> StartedSigning:
    target_id = target["providerPaymentId"] if target["kind"] == "payment" else target["providerBasketId"]
    body: dict[str, Any] = {
      "idempotencyKey": f"sign:{target_id}:{method}:{uuid4()}",
      "party": to_connector_party(ctx),
      "target": target,
      "method": method,
    }
    # Required by the contract with method 'redirect', absent otherwise.
    if method == "redirect" and redirect:
      body |= {"returnUrl": redirect["returnUrl"], "returnState": redirect["returnState"]}
    started = await self._call("startSigning", ctx["companyId"], body)
    return {
      "providerAuthorisationId": started["providerAuthorisationId"],
      "method": started["method"],
      "state": started["state"],
      "challenge": _to_challenge(started["challenge"]),
      "failureCode": started["failureCode"],
      "step": signing_step_from(started.get("scaStatus")),
    }

  async def poll_signing(self, ctx: PaymentPartyContext, target: SigningTarget, provider_authorisation_id: str, method: SigningMethod) -> SigningProgress:
    progress = await self._call(
      "pollSigning",
      ctx["companyId"],
      {"party": to_connector_party(ctx), "target": target, "providerAuthorisationId": provider_authorisation_id, "method": method},
    )
    return {
      "state": progress["state"],
      "challenge": _to_challenge(progress["challenge"]),
      "failureCode": progress["failureCode"],
      "step": signing_step_from(progress.get("scaStatus")),
    }

  async def cancel_payment(self, ctx: PaymentPartyContext, provider_payment_id: str, product: str) -> PaymentCancelResult:
    result = await self._call(
      "cancelPayment",
      ctx["companyId"],
      {
        "idempotencyKey": cancel_idempotency_key(provider_payment_id),
        "party": to_connector_party(ctx),
        "providerPaymentId": provider_payment_id,
        "product": product,
      },
    )
    return {
      "outcome": result["outcome"],
      "providerStatus": result["providerStatus"],
      "unsigned": is_unsigned_provider_status(result["providerStatus"]),
    }

  async def get_bank_capabilities(self, ctx: PaymentPartyContext) -> BankSigningCapabilities:
    bank = await self._call("bank", ctx["companyId"], {"bic": ctx["debtorBic"]})
    return {
      "decoupled": bank["decoupled"],
      "redirect": bank["redirect"],
      "basket": {"supported": bank["basket"]["supported"], "maxPayments": bank["basket"]["maxPayments"]},
    }

  async def get_company_verification(self, ctx: PaymentPartyContext) -> CompanyVerification:
    verification = await self._call("verification", ctx["companyId"], {"orgNumber": to_connector_party(ctx)["orgNumber"]})
    return {"status": verification["status"], "validUntil": verification["validUntil"]}

  async def start_company_verification(self, ctx: PaymentPartyContext) -> VerificationStart:
    started = await self._call("startVerification", ctx["companyId"], {"orgNumber": to_connector_party(ctx)["orgNumber"], "countryCode": "SE"})
    return {"url": started["url"]}


class _Unset(Enum):
  UNSET = 0


def _payments_connector_mode() -> dict[str, str] | None:
  try:
    return connector.payments_connector_mode()
  except PortStub:
    # mcp's connector routing is not ported yet: no connector key can be configured, so there is no adapter.
    return None


def register_connect_payments_provider(*, upstream: dict[str, str] | None | _Unset = _Unset.UNSET, deps: ConnectPaymentsProviderDeps | None = None) -> bool:
  """Register the Connect adapter when this installation has a connector key. Idempotent: an adapter registered earlier (a test's
  fake, say) is kept. Whether this call registered one."""

  def create() -> ConnectPaymentsProvider | None:
    resolved = _payments_connector_mode() if isinstance(upstream, _Unset) else upstream
    return ConnectPaymentsProvider(resolved, deps) if resolved else None

  return register_payment_initiation_provider_if_absent("open_payments", create)
