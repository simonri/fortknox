"""Payment initiation: the port between the payment orders (payment_orders) and a bank API provider (port of
src/lib/payments/initiation/provider.ts).

Core owns the orders, their lifecycle and every accounting consequence. A provider only moves the instruction to the bank and
reports back in these domain terms. The one adapter is the Connect adapter for Open Payments (initiation_connect), registered by
api.common.init; with no provider registered paying through the bank is simply unavailable.

Things every provider must respect:
  - No provider call is repeated to "make sure": a payment API may have no idempotency (Open Payments creates a second payment for
    a repeated request), so callers claim the order in the database first and call once.
  - A failed write says what the bank may hold (PaymentProviderError): a definitive refusal, a failure before the request reached
    the bank, or an unknown outcome (outcome_unknown), after which the caller holds the order until the bank's debit or a person
    resolves it.
  - Amounts are passed as numbers in the order's currency and formatted by the provider for its wire format.
  - A signing that reports failure is authoritative over a payment status that looks accepted.
  - A cancel counts only when the bank confirmed it (PaymentCancelResult).
  - A payment the bank does not know is reported as a PaymentProviderError with code PAYMENT_NOT_FOUND, never as any other failure.

The values are the TS's camelCase objects as dicts; an optional key is left out when the TS left it out. Accounted waited for
lib/init in the getters and marked the error class across module copies: a Python process holds one copy, initialised at start.
"""

from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Literal, NotRequired, Protocol, TypedDict
from uuid import UUID

from api.transactions.payments.order_status import PaymentOrderStatus

type PaymentProviderId = Literal["open_payments"]
type SigningMethod = Literal["same_device", "qr", "redirect"]


class PaymentPartyContext(TypedDict):
  """Who is paying, from where, and the person who will sign."""

  companyId: UUID | str
  companyOrgNumber: str
  """The company's organisationsnummer (10 digits)."""
  accountContext: Literal["corporate", "private"]
  """Business account (corporate) or personal account (private) at the bank: from the connection's psu_type."""
  debtorBic: str
  """BIC of the bank the money leaves from."""
  affiliatedAspspId: str | None
  """The sparbank (or Ölands Bank) behind a shared BIC, from the paying account's connection; None for every other bank."""
  redirectPreferred: NotRequired[bool]
  """Ask the bank for its own page over decoupled BankID when it offers both; set when the bank signs only there."""
  signerPersonalNumber: str | None
  """The signer's personnummer (12 digits), when known. Banks use it to address the BankID."""
  psuIpAddress: str | None
  psuUserAgent: str | None
  """The signer's IP address and user agent, forwarded to the bank for its fraud checks."""
  psuAuthoriserId: NotRequired[str | None]
  """The signer's Nordea Corporate Netbank logon id, when typed: sent on the signing calls only. Never stored."""


class BankgiroPayee(TypedDict):
  type: Literal["bankgiro"]
  bankgiro: str
  name: str


class PlusgiroPayee(TypedDict):
  type: Literal["plusgiro"]
  plusgiro: str
  name: str


class BankAccountPayee(TypedDict):
  type: Literal["bank_account"]
  clearing: str
  account: str
  name: str


class IbanPayee(TypedDict):
  type: Literal["iban"]
  iban: str
  bic: str | None
  name: str


type PayeeInstruction = BankgiroPayee | PlusgiroPayee | BankAccountPayee | IbanPayee


class DebtorAccount(TypedDict):
  iban: str | None
  bban: str | None
  currency: str


class PaymentReference(TypedDict):
  type: Literal["ocr", "message"]
  value: str


class PaymentInstruction(TypedDict):
  endToEndId: str
  """Our id for the payment at the bank; the debit on the statement carries it."""
  attempt: NotRequired[int]
  """Which create of this order this is: 1 (or absent) for the first, one more after every confirmed cancel of a payment created
  for it. The adapter keys the create by the end-to-end id and this number, so a new payment is made instead of the cancelled one
  being answered again."""
  amount: Decimal
  currency: str
  requestedExecutionDate: str
  """YYYY-MM-DD."""
  debtor: DebtorAccount
  payee: PayeeInstruction
  reference: PaymentReference


class ProviderPaymentState(TypedDict):
  providerStatus: str
  """The provider's own status code, kept verbatim on the order."""
  status: PaymentOrderStatus
  messages: list[str]
  """Provider messages worth showing or logging (codes, not prose)."""
  secondSignatureViaApi: NotRequired[bool]
  """The bank waits for another signatory (awaiting_second_signer) and takes that signature through the API, as a new
  authorisation under their own PSU-ID, not in its online bank. Absent when the bank does not say so."""
  refusalCode: NotRequired[str]
  """Why the bank refused the payment, as a code (PSU_RIGHTS_MISSING), when the status is rejected or failed and the provider
  said. Kept on the order as provider_error_code. Absent otherwise."""


class CreatedPayment(ProviderPaymentState):
  providerPaymentId: str
  product: str
  """The provider's payment product the instruction was sent as (e.g. swedish-giro)."""


class SigningChallenge(TypedDict):
  """What a person needs to sign with BankID right now."""

  approach: Literal["decoupled", "redirect"]
  """The bank decides: signing in the app on this device / from a QR (decoupled), or on the bank's page (redirect)."""
  autostartToken: str | None
  qrData: str | None
  """Animated QR: the data changes on every poll and must be re-rendered."""
  qrImage: str | None
  """The QR as a finished image (a data: URL) when the bank hands over no data to draw it from."""
  redirectUrl: str | None


type SigningState = Literal["pending", "finalised", "failed"]

type SigningStep = Literal["identify", "approve_payee", "sign"]
"""Where a signing in several BankID steps stands. A Swedish bank may chain them, each with its own QR and a short life: identify
the person, approve a payee it has not paid before, then sign the payment. None when the bank does not say."""


class SigningProgress(TypedDict):
  state: SigningState
  challenge: SigningChallenge | None
  failureCode: str | None
  """Provider code when the signing failed (e.g. a cancelled or expired BankID)."""
  step: SigningStep | None


class PaymentSigningTarget(TypedDict):
  kind: Literal["payment"]
  providerPaymentId: str
  product: str


class BasketSigningTarget(TypedDict):
  kind: Literal["basket"]
  providerBasketId: str


type SigningTarget = PaymentSigningTarget | BasketSigningTarget


class StartedSigning(SigningProgress):
  providerAuthorisationId: str
  method: SigningMethod
  """The method the bank actually offered: it may impose its own page (redirect) on a decoupled start."""


class SigningRedirectReturn(TypedDict):
  """Where a signing on the bank's own page comes back: the installation's page (https, on its own origin) and an opaque state
  echoed back as `state`. Required with method 'redirect', absent otherwise."""

  returnUrl: str
  returnState: str


class BasketCapability(TypedDict):
  supported: bool
  maxPayments: int | None


class BankSigningCapabilities(TypedDict):
  """How the debtor's bank lets a person sign, asked before anything is created so a signing that cannot happen is refused up
  front, never half-done."""

  decoupled: bool
  """BankID in our app: a QR code, or the app on this device."""
  redirect: bool
  """Signing on the bank's own page: the browser goes there and comes back to the return URL."""
  basket: BasketCapability
  """Several payments under one BankID, and how many at most (None = no stated limit)."""


type PaymentCancelOutcome = Literal["cancelled", "needs_authorisation", "too_late", "not_cancelled"]
"""The bank's answer to a cancel. Only 'cancelled' means the payment is gone: the bank confirmed it (a 204, or its own status read
showing the payment cancelled). Every other answer leaves the payment where it was, as far as anyone knows:
  - needs_authorisation: the bank wants the cancel signed, which is not offered here (the person cancels in the online bank; a
    payment the bank reports unsigned is released here instead);
  - too_late: the bank does not allow a cancel now: executed already, past its cut-off, or (with `unsigned`) not signed while a
    signing of it is still open at the bank (crm#1282);
  - not_cancelled: anything else."""


class PaymentCancelResult(TypedDict):
  outcome: PaymentCancelOutcome
  providerStatus: str | None
  """The provider's status code for the payment after the answer, when it gave one."""
  unsigned: NotRequired[bool]
  """The bank reports the payment received and not signed (its status maps to 'submitted'): nothing is paid unless someone signs
  it. Absent or False when the status says otherwise or the bank gave none."""


PAYMENT_NOT_FOUND = "PAYMENT_NOT_FOUND"
"""The code of the PaymentProviderError for a payment id the bank does not know."""


class CompanyVerification(TypedDict):
  status: Literal["valid", "invalid", "unknown"]
  validUntil: str | None


class SigningBasket(TypedDict):
  providerBasketId: str


class VerificationStart(TypedDict):
  url: str


class PaymentInitiationProvider(Protocol):
  @property
  def id(self) -> PaymentProviderId: ...

  def is_available_for(self, company_id: UUID | str) -> bool:
    """Credentials present and the company allowed to use this provider."""
    ...

  async def create_payment(self, ctx: PaymentPartyContext, instruction: PaymentInstruction) -> CreatedPayment: ...

  async def get_payment_state(self, ctx: PaymentPartyContext, provider_payment_id: str, product: str) -> ProviderPaymentState: ...

  async def create_signing_basket(self, ctx: PaymentPartyContext, provider_payment_ids: Sequence[str], signing_id: str | None = None) -> SigningBasket:
    """One BankID for several payments. Only for providers/banks that support baskets. `signing_id` names the signing
    (payment_order_batches.id) the basket is made for: a new signing over the same payments is a new basket."""
    ...

  async def start_signing(
    self, ctx: PaymentPartyContext, target: SigningTarget, method: SigningMethod, redirect: SigningRedirectReturn | None = None
  ) -> StartedSigning:
    """Start BankID: in our screen (same_device, qr) or on the bank's own page (redirect, with where to come back)."""
    ...

  async def poll_signing(self, ctx: PaymentPartyContext, target: SigningTarget, provider_authorisation_id: str, method: SigningMethod) -> SigningProgress: ...

  async def cancel_payment(self, ctx: PaymentPartyContext, provider_payment_id: str, product: str) -> PaymentCancelResult:
    """Ask the bank to cancel a payment it has not executed. Only outcome 'cancelled' is a confirmed cancel."""
    ...

  async def get_bank_capabilities(self, ctx: PaymentPartyContext) -> BankSigningCapabilities:
    """How the debtor's bank (ctx debtorBic) signs: asked before any payment is created."""
    ...

  async def get_company_verification(self, ctx: PaymentPartyContext) -> CompanyVerification:
    """Know-your-customer status of the company at the provider; payments are refused until valid."""
    ...

  async def start_company_verification(self, ctx: PaymentPartyContext) -> VerificationStart:
    """A link where the company completes the provider's verification."""
    ...


class PaymentProviderError(Exception):
  """A provider failure, and what the bank may hold because of it:
  - outcome_unknown: the request may have reached the bank (a timeout, a network error after sending, a 5xx). A write is never
    repeated; the order is held until the bank's id, its debit or a person resolves it.
  - retryable (and not outcome_unknown): it failed before the bank had anything (connection refused, a rate limit); trying again
    later is safe.
  - neither: a definitive refusal. The bank holds nothing, and the same instruction would be refused again."""

  def __init__(self, message: str, code: str, retryable: bool, http_status: int | None = None, outcome_unknown: bool = False) -> None:
    super().__init__(message)
    self.code = code
    self.retryable = retryable
    self.http_status = http_status
    self.outcome_unknown = outcome_unknown


type ProviderWriteOutcome = Literal["refused", "not_sent", "unknown"]


def provider_write_outcome(error: object) -> ProviderWriteOutcome:
  """What a failed write at the bank leaves behind. Anything that is not a PaymentProviderError is unknown."""
  if not isinstance(error, PaymentProviderError) or error.outcome_unknown:
    return "unknown"
  return "not_sent" if error.retryable else "refused"


_providers: dict[PaymentProviderId, PaymentInitiationProvider] = {}


def register_payment_initiation_provider(provider: PaymentInitiationProvider) -> None:
  _providers[provider.id] = provider


def register_payment_initiation_provider_if_absent(id_: PaymentProviderId, create: Callable[[], PaymentInitiationProvider | None]) -> bool:
  """Register what `create` builds unless `id_` already has a provider (a test's fake, an earlier init). Whether it registered
  one."""
  if id_ in _providers:
    return False
  provider = create()
  if provider is None:
    return False
  register_payment_initiation_provider(provider)
  return True


async def get_payment_initiation_provider(company_id: UUID | str) -> PaymentInitiationProvider | None:
  """The provider for a company, or None when paying through the bank is unavailable."""
  return next((provider for provider in _providers.values() if provider.is_available_for(company_id)), None)


async def get_payment_initiation_provider_by_id(id_: PaymentProviderId) -> PaymentInitiationProvider | None:
  return _providers.get(id_)


async def has_payment_initiation_providers() -> bool:
  """Whether this installation has any payments provider at all; False means every payments door is dark."""
  return len(_providers) > 0


def reset_payment_initiation_providers() -> None:
  """Tests only."""
  _providers.clear()
