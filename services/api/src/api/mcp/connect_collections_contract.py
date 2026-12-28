"""The collections family of the Connect wire contract (packages/connect-contract/src/index.ts, "Collections"): the operation
table with its request and response schemas.

Owner values (RULINGS 1) for invoicing.api.15's collections adapters: mcp.package.01 owns the package and takes this module over
with the rest of the contract. Pinned to the TS by tests/parity/invoicing/test_parity_collections_adapters.py.

Conventions of the contract: calendar dates are `YYYY-MM-DD`, timestamps ISO 8601 with an offset, and an amount the
installation sends is rounded to two decimals before sending. A personal identity number is in transit only and never logged.
"""

import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Annotated, Any, Literal, TypedDict

from api.common.js_json import js_number
from api.common.whatwg_url import url_hostname, url_parses, url_protocol
from api.common.zod import (
  OMIT,
  RefineCtx,
  SafeParseResult,
  ZBool,
  ZInt,
  ZMoney,
  ZodModel,
  ZString,
  ZTrue,
  email,
  gt,
  gte,
  js_trim,
  lte,
  max_len,
  min_len,
  refine,
  regex,
  safe_parse,
  transform,
  trim,
  zod_output,
  zod_refine,
)
from api.money import to_double

_DATE = (
  r"(?:(?:\d\d[2468][048]|\d\d[13579][26]|\d\d0[48]|[02468][048]00|[13579][26]00)-02-29|"
  + r"\d{4}-(?:(?:0[13578]|1[02])-(?:0[1-9]|[12]\d|3[01])|(?:0[469]|11)-(?:0[1-9]|[12]\d|30)|(?:02)-(?:0[1-9]|1\d|2[0-8])))"
)
_DOMAIN = re.compile(r"(?=.{1,253}\Z)([a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}")
_BASE64 = re.compile(r"(?:[0-9a-zA-Z+/]{4})*(?:[0-9a-zA-Z+/]{2}==|[0-9a-zA-Z+/]{3}=)?", re.ASCII)
_TWO_DECIMALS = re.compile(r"-?\d+(\.\d{1,2})?", re.ASCII)


def _is_https_url(value: str) -> bool:
  """A link the installation renders or opens: https with a domain host only, so a javascript:, data: or bare-IP target can
  never reach a page."""
  trimmed = js_trim(value)
  return url_parses(trimmed) and url_protocol(trimmed) == "https:" and _DOMAIN.fullmatch(url_hostname(trimmed) or "") is not None


def _is_http_url(value: str) -> bool:
  trimmed = js_trim(value)
  return re.match(r"https?://", trimmed, re.IGNORECASE) is not None and url_parses(trimmed)


def _url_value(value: str) -> str:
  """z.url() parses to the trimmed text without tabs and newlines."""
  return re.sub(r"[\t\n\r]", "", js_trim(value))


def _is_sent_amount(value: float) -> bool:
  """The number's shortest decimal form has at most two decimals, so float drift (0.1 + 0.2) is refused."""
  return _TWO_DECIMALS.fullmatch(js_number(value)) is not None


# Every write carries one: a row id (or a row id plus a suffix) of the installation's own database, so a retry after a timeout
# reuses it by construction.
type IdempotencyKey = Annotated[ZString, trim(), min_len(1), max_len(128)]
type IsoDay = Annotated[ZString, regex(f"^{_DATE}$", "Invalid ISO date")]
type IsoTimestamp = Annotated[
  ZString, regex(rf"^{_DATE}T(?:(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|([+-](?:[01]\d|2[0-3]):[0-5]\d)))$", "Invalid ISO datetime")
]
type CountryCode = Annotated[ZString, regex("^[A-Z]{2}$", "ISO 3166-1 alpha-2, upper case")]
type CurrencyCode = Annotated[ZString, regex("^[A-Z]{3}$", "ISO 4217, upper case")]
type HttpsUrl = Annotated[ZString, refine(_is_https_url, "Invalid URL", code="invalid_format"), transform(_url_value)]
type OrgNumber = Annotated[ZString, regex(r"^\d{10}$", "ten digits, no dash")]
type PersonalNumber = Annotated[ZString, regex(r"^\d{12}$", "twelve digits with the century, no dash")]
type SentAmount = Annotated[ZMoney, refine(_is_sent_amount, "amount must be rounded to two decimals before sending")]
type PositiveSentAmount = Annotated[SentAmount, gt(0)]
type Ref64 = Annotated[ZString, trim(), min_len(1), max_len(64)]
type Ref128 = Annotated[ZString, trim(), min_len(1), max_len(128)]
type Name200 = Annotated[ZString, trim(), min_len(1), max_len(200)]
type Text20 = Annotated[ZString, max_len(20)]
type Text30 = Annotated[ZString, max_len(30)]
type Text500 = Annotated[ZString, max_len(500)]
type Sha256 = Annotated[ZString, regex("^[0-9a-f]{64}$")]

COLLECTIONS_MAX_DOCUMENT_CHARS = 3_500_000


# ── The debtor, the document and the connection ──────────────────────────────────────────────────────────────


class PostalAddress(ZodModel):
  line1: Annotated[ZString, trim(), min_len(1), max_len(100)]
  line2: Annotated[ZString, max_len(100)] | None
  postalCode: Annotated[ZString, trim(), min_len(3), max_len(12)]
  city: Annotated[ZString, trim(), min_len(1), max_len(60)]
  countryCode: CountryCode


class CollectionsDebtor(ZodModel):
  kind: Literal["business", "private"]
  name: Name200
  # Required for a business debtor in SE.
  orgNumber: OrgNumber | None
  # A private debtor's identity number, sent whenever the installation has it. Optional on a handover: the provider then finds
  # the person by name and postal address.
  personalNumber: PersonalNumber | None
  vatNumber: Text20 | None
  customerNumber: Annotated[ZString, max_len(50)] | None
  # The installation's own customer id.
  accountingDebtorRef: Ref64
  email: Annotated[ZString, email(), max_len(254)] | None
  phone: Text30 | None
  address: PostalAddress


class CollectionsDocumentInput(ZodModel):
  filename: Annotated[ZString, trim(), min_len(1), max_len(255)]
  contentType: Literal["application/pdf"]
  base64: Annotated[
    ZString,
    refine(lambda v: _BASE64.fullmatch(v) is not None, "Invalid base64-encoded string", code="invalid_format"),
    min_len(1),
    max_len(COLLECTIONS_MAX_DOCUMENT_CHARS),
  ]
  # Lower-case hex sha256 of the decoded PDF bytes.
  sha256: Sha256


class CollectionsSettings(ZodModel):
  """Settings the installation writes. Both approvals are locked on: the provider asks before legal action and before every
  collection notice, so each one passes the installation's own "may already be paid" check first."""

  approveBeforeLegalAction: ZTrue
  approveBeforeCollectionNotice: ZTrue
  minimumAmount: Annotated[SentAmount, gte(0)]
  deliveryEnabled: ZBool


class CollectionsSettingsState(ZodModel):
  """Settings as the provider holds them now: a setting that was changed there shows up as such instead of failing the parse."""

  approveBeforeLegalAction: ZBool
  approveBeforeCollectionNotice: ZBool
  minimumAmount: Annotated[ZMoney, gte(0)]
  deliveryEnabled: ZBool


class ConnectionTerms(ZodModel):
  version: ZString
  url: HttpsUrl | None
  accepted: ZBool


type ConnectionState = Literal["connecting", "needs_setup", "active", "disconnected"]
type ConnectionSubStatus = Literal["not_started", "awaiting_terms", "awaiting_signature", "awaiting_kyc", "in_review", "rejected", "disabled"]


class CollectionsConnection(ZodModel):
  state: ConnectionState
  subStatus: ConnectionSubStatus | None
  # The provider's raw state, for support.
  providerStatus: ZString | None
  # Opaque and secret-free. The installation stores it and sends it as X-Connector-Connection; the service keeps a hash.
  connectionHandle: Annotated[ZString, min_len(1), max_len(256)] | None
  terms: ConnectionTerms | None
  # Who still has to sign, in transit only: the service never stores it.
  signers: list[ZString]
  settings: CollectionsSettingsState | None
  updatedAt: ZString


class CollectionsConnectionRequest(ZodModel):
  pass


class CreditorPayout(ZodModel):
  kind: Literal["bankgiro", "plusgiro", "bank_account"]
  number: Annotated[ZString, trim(), min_len(5), max_len(34)]


class CollectionsCreditor(ZodModel):
  kind: Literal["company", "sole_trader"]
  name: Annotated[ZString, trim(), min_len(1), max_len(100)]
  orgNumber: OrgNumber
  # The owner's personnummer: a sole trader may send it or null, a company sends null.
  personalNumber: PersonalNumber | None
  vatRegistered: ZBool
  vatNumber: Text20 | None
  email: Annotated[ZString, email(), max_len(254)]
  phone: Text30 | None
  address: PostalAddress
  payout: CreditorPayout


class CollectionsKyc(ZodModel):
  """Know-your-customer answers. Each description is required when its flag is true."""

  businessDescription: Annotated[ZString, trim(), min_len(2), max_len(500)]
  invoicesAbroad: ZBool
  invoicesAbroadDescription: Text500 | None
  pep: ZBool
  pepDescription: Text500 | None
  sanctions: ZBool
  sanctionsDescription: Text500 | None


class OnboardingConsent(ZodModel):
  """Given in the installation before any company data leaves it."""

  termsVersion: Ref64
  dpaVersion: Annotated[ZString, max_len(64)] | None
  consentedByName: Name200
  consentedAt: IsoTimestamp


class CollectionsOnboardingRequest(ZodModel):
  idempotencyKey: IdempotencyKey
  consent: OnboardingConsent
  creditor: CollectionsCreditor
  kyc: CollectionsKyc
  settings: CollectionsSettings

  @zod_refine
  def _answers(self) -> "CollectionsOnboardingRequest":
    ctx = RefineCtx()
    if self.creditor.kind == "company" and self.creditor.personalNumber is not None:
      ctx.add("a company sends no personalNumber", ["creditor", "personalNumber"])
    for flag in ("invoicesAbroad", "pep", "sanctions"):
      description = f"{flag}Description"
      if getattr(self.kyc, flag) and not js_trim(getattr(self.kyc, description) or ""):
        ctx.add(f"{description} is required when {flag} is true", ["kyc", description])
    ctx.done()
    return self


class CollectionsCancelOnboardingRequest(ZodModel):
  idempotencyKey: IdempotencyKey


class CollectionsTermsAcceptRequest(ZodModel):
  idempotencyKey: IdempotencyKey
  termsVersion: Ref64
  acceptedByName: Name200
  acceptedAt: IsoTimestamp


class CollectionsSignatureStartRequest(ZodModel):
  idempotencyKey: IdempotencyKey
  signerEmail: Annotated[ZString, email(), max_len(254)]
  # True: the provider e-mails the signing link to the signer (signUrl comes back null).
  sendToSigner: ZBool
  # Where the provider sends the signer afterwards: a page of the installation.
  redirectUrl: Annotated[ZString, refine(_is_http_url, "Invalid URL", code="invalid_format"), transform(_url_value)]
  language: Literal["sv", "en"]


class CollectionsSignatureStart(ZodModel):
  signUrl: HttpsUrl | None
  signers: list[ZString]


class CollectionsSettingsUpdateRequest(CollectionsSettings):
  idempotencyKey: IdempotencyKey


class CollectionsDisconnectRequest(ZodModel):
  idempotencyKey: IdempotencyKey


# ── Cases ────────────────────────────────────────────────────────────────────────────────────────────────────

# Where a case is, in provider-neutral terms. `unknown` keeps a provider state no mapping knows yet.
type CollectionsStage = Literal[
  "registered",
  "invoice_sent",
  "reminder",
  "collection",
  "awaiting_decision",
  "enforcement",
  "payment_plan",
  "monitoring",
  "paused",
  "closed_paid",
  "closed_other",
  "unknown",
]
# What the provider waits for while the stage is `awaiting_decision`.
type CollectionsDecisionKind = Literal[
  "approve_reminder", "approve_collection_notice", "legal_action", "legal_action_not_recommended", "dispute", "debtor_says_paid", "other"
]
type CollectionsCloseReason = Literal["paid", "withdrawn", "credited", "insolvent", "bankrupt", "deceased", "moved_abroad", "error", "other"]
type CollectionsAction = Literal[
  # Start reminders on a delivered invoice; `step` says where.
  "start",
  "pause",
  "resume",
  "withdraw",
  "dispute",
  "contest_dispute",
  # Approve a waiting reminder or collection notice (decision kinds approve_*).
  "approve_step",
  # The creditor confirms the debtor's "already paid".
  "already_paid",
  # The creditor answers the debtor's "already paid" with "not paid".
  "confirm_not_paid",
  "approve_legal_action",
  "decline_legal_action",
]

# caseAction values that begin new work (the rest serve an open case).
COLLECTIONS_START_ACTIONS: tuple[CollectionsAction, ...] = ("start", "approve_step")


class CollectionsInvoice(ZodModel):
  """The invoice behind a case or a delivery."""

  # The installation's own invoice id.
  ref: Ref64
  number: Annotated[ZString, trim(), min_len(1), max_len(50)]
  issueDate: IsoDay
  dueDate: IsoDay
  currency: Literal["SEK"]
  # What the customer was asked to pay: the printed amount due (the customer's share after ROT/RUT, after rounding).
  claimAmount: PositiveSentAmount
  # The VAT inside claimAmount, pro rata.
  claimVatAmount: Annotated[SentAmount, gte(0)]
  # The customer's share still unpaid.
  claimRemaining: PositiveSentAmount
  # The customer's reference ("Er referens").
  reference: Annotated[ZString, max_len(100)] | None


def check_invoice(invoice: CollectionsInvoice, ctx: RefineCtx) -> None:
  """checkInvoice: the refinements a handover and a delivery share, on the body's `invoice`."""
  if invoice.dueDate < invoice.issueDate:
    ctx.add("dueDate is before issueDate", ["invoice", "dueDate"])
  if invoice.claimVatAmount > invoice.claimAmount:
    ctx.add("claimVatAmount exceeds claimAmount", ["invoice", "claimVatAmount"])
  if invoice.claimRemaining > invoice.claimAmount:
    ctx.add("claimRemaining exceeds claimAmount", ["invoice", "claimRemaining"])


class CollectionsLateInterest(ZodModel):
  """A contractual late interest rate. Sent only when the debtor agreed to it before the invoice was issued; null leaves the
  statutory rate to the provider. Never for a private debtor."""

  annualPercent: Annotated[ZMoney, gte(0), lte(100)]
  # Interest runs from this date, never before the due date.
  fromDate: IsoDay
  # When the debtor agreed to the rate; only invoices issued on or after it may carry it.
  agreedSince: IsoDay


class CollectionsPriorPayment(ZodModel):
  paymentRef: Ref64
  date: IsoDay
  amount: PositiveSentAmount


class CollectionsPriorCredit(ZodModel):
  creditRef: Ref64
  date: IsoDay
  amount: PositiveSentAmount


class CollectionsOpenCaseRequest(ZodModel):
  # The installation's case row id; also the case reference at the provider.
  idempotencyKey: IdempotencyKey
  invoice: CollectionsInvoice
  # Where the handover starts. A delivered invoice is started with the `start` action instead.
  startStep: Literal["reminder", "collection"]
  # Grace before the first letter, if any.
  nextActionDate: IsoDay | None
  # Whether a reminder fee was agreed for this invoice.
  reminderFeeAgreed: ZBool
  lateInterest: CollectionsLateInterest | None
  # Payments the installation already recorded on the invoice, and credit notes already issued against it.
  priorPayments: list[CollectionsPriorPayment]
  priorCredits: list[CollectionsPriorCredit]
  debtor: CollectionsDebtor
  document: CollectionsDocumentInput

  @zod_refine
  def _handover(self) -> "CollectionsOpenCaseRequest":
    ctx = RefineCtx()
    invoice, debtor, interest = self.invoice, self.debtor, self.lateInterest
    check_invoice(invoice, ctx)
    if debtor.address.countryCode == "SE" and debtor.kind == "business" and debtor.orgNumber is None:
      ctx.add("a business debtor in SE needs orgNumber", ["debtor", "orgNumber"])
    if interest is not None:
      if debtor.kind == "private":
        ctx.add("no contractual late interest for a private debtor", ["lateInterest"])
      if interest.agreedSince > invoice.issueDate:
        ctx.add("the rate was agreed after the invoice was issued", ["lateInterest", "agreedSince"])
      if interest.fromDate < invoice.dueDate:
        ctx.add("late interest cannot run before the due date", ["lateInterest", "fromDate"])
    ctx.done()
    return self


class CollectionsEvent(ZodModel):
  eventRef: Annotated[ZString, max_len(128)]
  occurredAt: ZString
  kind: Literal["stage", "letter", "sms", "call", "payment", "note", "decision", "other"]
  direction: Literal["to_debtor", "from_debtor", "internal"] | None
  # The provider's own Swedish label.
  label: Annotated[ZString, max_len(300)]
  amount: ZMoney | None


class CollectionsCollectedPayment(ZodModel):
  """A payment the debtor made to the provider."""

  paymentRef: Annotated[ZString, max_len(128)]
  paidAt: IsoDay
  total: ZMoney
  # The gross reduction of the open capital, credited to the creditor in full.
  capitalPaid: ZMoney
  # Interest or fees passed on to the creditor.
  toCreditorOther: ZMoney
  # Fees and interest the provider keeps.
  toAgency: ZMoney


class CollectionsReportedPayment(ZodModel):
  """A payment the installation reported, as the provider sees it (acknowledges a forward)."""

  paymentRef: Annotated[ZString, max_len(64)]
  amount: ZMoney
  matchedAmount: ZMoney
  date: IsoDay


class CollectionsCaseDocumentRef(ZodModel):
  documentRef: ZString
  type: Literal["closing_letter", "enforcement_decision", "letter_to_debtor", "other"]
  createdAt: ZString
  filename: ZString


class CollectionsCase(ZodModel):
  caseRef: Annotated[ZString, max_len(128)]
  caseNumber: Annotated[ZString, max_len(64)] | None
  # The installation's own invoice id.
  invoiceRef: Annotated[ZString, max_len(64)]
  stage: CollectionsStage
  # False only for the closed stages.
  isOpen: ZBool
  closeReason: CollectionsCloseReason | None
  # Non-null only while the stage is `awaiting_decision`.
  decisionKind: CollectionsDecisionKind | None
  providerState: ZString
  providerStateLabel: ZString
  outstandingPrincipal: ZMoney
  outstandingTotal: ZMoney
  currency: CurrencyCode
  nextActionDate: IsoDay | None
  nextActionLabel: ZString | None
  # The actions the case offers right now.
  actions: list[CollectionsAction]
  # Set when the provider merged this case into another.
  parentCaseRef: ZString | None
  events: list[CollectionsEvent]
  collectedPayments: list[CollectionsCollectedPayment]
  reportedPayments: list[CollectionsReportedPayment]
  documents: list[CollectionsCaseDocumentRef]
  updatedAt: ZString
  # The provider payload through an allowlist: no personal identity number, birth date, address or contact details.
  raw: dict[str, Any]


class CollectionsOpenCaseReceipt(ZodModel):
  acceptedAt: ZString
  case: CollectionsCase


class CollectionsCaseRef(ZodModel):
  caseRef: Ref128


class CollectionsCaseActionRequest(ZodModel):
  idempotencyKey: IdempotencyKey
  caseRef: Ref128
  action: CollectionsAction
  # Required for `start`, null for every other action.
  step: Literal["reminder", "collection"] | None
  message: Annotated[ZString, max_len(2000)] | None
  until: IsoDay | None

  @zod_refine
  def _start_names_its_step(self) -> "CollectionsCaseActionRequest":
    ctx = RefineCtx()
    if self.action == "start" and self.step is None:
      ctx.add("start needs a step", ["step"])
    if self.action != "start" and self.step is not None:
      ctx.add("only start takes a step", ["step"])
    ctx.done()
    return self


class CollectionsCaseDocumentRequest(ZodModel):
  caseRef: Ref128
  documentRef: Ref128


# ── Money the installation reports ───────────────────────────────────────────────────────────────────────────


class CollectionsDirectPaymentRequest(ZodModel):
  """A payment the debtor made directly to the creditor. Undoing one is the same shape and paymentRef under its own
  idempotencyKey."""

  idempotencyKey: IdempotencyKey
  caseRef: Ref128
  # The installation's own payment row id: the same id later reverts it.
  paymentRef: Ref64
  date: IsoDay
  amount: PositiveSentAmount
  description: Annotated[ZString, max_len(200)] | None


class CollectionsCreditNoteRequest(ZodModel):
  idempotencyKey: IdempotencyKey
  caseRef: Ref128
  creditRef: Ref64
  date: IsoDay
  amount: PositiveSentAmount


class CollectionsPaymentReceipt(ZodModel):
  accepted: ZBool
  providerRef: ZString | None
  # The part the provider ignored (for example a payment above the remaining capital).
  ignoredAmount: ZMoney


# ── The change log ───────────────────────────────────────────────────────────────────────────────────────────

# A change-log position: a decimal sequence number, so the caller can re-read with an overlap.
type ChangeSeq = Annotated[ZString, regex(r"^\d{1,20}$", "decimal sequence number")]


class CollectionsChangesRequest(ZodModel):
  # Serve changes after this sequence number; null: from the oldest kept.
  after: ChangeSeq | None
  limit: Annotated[ZInt, gte(1), lte(500)] = OMIT


class CollectionsChange(ZodModel):
  seq: ChangeSeq
  # The X-Connector-Company value the change belongs to.
  companyRef: ZString
  kind: Literal["case", "delivery", "settlement"]
  # case and delivery: the installation's own id. settlement: the provider's opaque settlement handle.
  ref: ZString
  changedAt: ZString


class CollectionsChanges(ZodModel):
  """The change log, key-wide. The service serves only changes older than a short commit-lag window, so the caller re-reads
  with an overlap and dedupes."""

  changes: list[CollectionsChange]
  # Pass as `after` for the next page; null when there is no more.
  next: ChangeSeq | None


# ── Settlements (the provider's payouts) ─────────────────────────────────────────────────────────────────────


class CollectionsSettlementLine(ZodModel):
  """One line of a payout. Each kind maps to accounts on the installation; `unknown` always needs a person."""

  kind: Literal[
    "principal",
    "interest_to_creditor",
    "fee_to_creditor",
    "cost_refund_to_creditor",
    "agency_commission",
    "agency_fee_vat",
    "fee_charged_to_creditor",
    "court_fee",
    "supplier_invoice_setoff",
    "excess_direct_payment",
    "informational",
    "unknown",
  ]
  # False: shown for information, not part of the amount paid out.
  inPayout: ZBool
  amount: ZMoney
  taxAmount: ZMoney
  recipient: Literal["creditor", "agency", "tax_authority", "enforcement_authority", "partner"]
  caseRef: ZString | None
  # The installation's own invoice id, when the line belongs to one.
  invoiceRef: ZString | None
  # For merged cases: the original invoices the line covers.
  originalInvoiceRefs: list[ZString]
  providerType: ZString
  description: ZString | None


class CollectionsSettlementSummary(ZodModel):
  settlementRef: ZString
  paymentDate: IsoDay
  amount: ZMoney
  currency: CurrencyCode
  # False: the provider marks the settlement as not valid; it is never booked automatically.
  statusOk: ZBool


class CollectionsSettlement(CollectionsSettlementSummary):
  settlementDate: IsoDay | None
  statusCode: ZString
  bankReference: ZString | None
  lines: list[CollectionsSettlementLine]
  # Allowlisted provider payload; the embedded debtor object is stripped.
  raw: dict[str, Any]


class CollectionsSettlementsRequest(ZodModel):
  since: IsoDay


class CollectionsSettlementRef(ZodModel):
  settlementRef: Ref128


class CollectionsSettlementBookedRequest(ZodModel):
  idempotencyKey: IdempotencyKey
  settlementRef: Ref128
  # The installation's own voucher id for the booking.
  internalRef: Ref64


class CollectionsDocument(ZodModel):
  """A document the service returns (case letter, settlement specification)."""

  filename: ZString
  contentType: ZString
  base64: ZString
  # Lower-case hex sha256 of the decoded bytes.
  sha256: Sha256


# ── The operation table ──────────────────────────────────────────────────────────────────────────────────────

type CollectionsOperation = Literal[
  "connection",
  "onboard",
  "cancelOnboarding",
  "acceptTerms",
  "startSignature",
  "updateSettings",
  "disconnect",
  "openCase",
  "getCase",
  "caseAction",
  "caseDocument",
  "registerPayment",
  "revertPayment",
  "registerCreditNote",
  "changes",
  "settlements",
  "settlement",
  "settlementDocument",
  "settlementBooked",
]


class CollectionsOperationDef(TypedDict):
  method: Literal["GET", "POST", "PUT", "DELETE"]
  path: str
  company: bool
  request: Any
  response: Any


def _op(method: Literal["POST", "PUT", "DELETE"], path: str, request: Any, response: Any, *, company: bool = True) -> CollectionsOperationDef:
  return {"method": method, "path": path, "company": company, "request": request, "response": response}


# Method, path under /api/connect/collections, whether the company header is required, and the request and response schemas.
COLLECTIONS_OPERATIONS: dict[CollectionsOperation, CollectionsOperationDef] = {
  "connection": _op("POST", "/connection", CollectionsConnectionRequest, CollectionsConnection),
  "onboard": _op("POST", "/onboarding", CollectionsOnboardingRequest, CollectionsConnection),
  "cancelOnboarding": _op("POST", "/onboarding/cancel", CollectionsCancelOnboardingRequest, CollectionsConnection),
  "acceptTerms": _op("POST", "/onboarding/terms", CollectionsTermsAcceptRequest, CollectionsConnection),
  "startSignature": _op("POST", "/onboarding/signature", CollectionsSignatureStartRequest, CollectionsSignatureStart),
  "updateSettings": _op("PUT", "/settings", CollectionsSettingsUpdateRequest, CollectionsConnection),
  "disconnect": _op("DELETE", "/connection", CollectionsDisconnectRequest, CollectionsConnection),
  "openCase": _op("POST", "/cases", CollectionsOpenCaseRequest, CollectionsOpenCaseReceipt),
  "getCase": _op("POST", "/cases/get", CollectionsCaseRef, CollectionsCase),
  "caseAction": _op("POST", "/cases/action", CollectionsCaseActionRequest, CollectionsCase),
  "caseDocument": _op("POST", "/cases/document", CollectionsCaseDocumentRequest, CollectionsDocument),
  "registerPayment": _op("POST", "/payments", CollectionsDirectPaymentRequest, CollectionsPaymentReceipt),
  "revertPayment": _op("POST", "/payments/revert", CollectionsDirectPaymentRequest, CollectionsPaymentReceipt),
  "registerCreditNote": _op("POST", "/credit-notes", CollectionsCreditNoteRequest, CollectionsPaymentReceipt),
  "changes": _op("POST", "/changes", CollectionsChangesRequest, CollectionsChanges, company=False),
  "settlements": _op("POST", "/settlements/list", CollectionsSettlementsRequest, list[CollectionsSettlementSummary]),
  "settlement": _op("POST", "/settlements/get", CollectionsSettlementRef, CollectionsSettlement),
  "settlementDocument": _op("POST", "/settlements/document", CollectionsSettlementRef, CollectionsDocument),
  "settlementBooked": _op("POST", "/settlements/booked", CollectionsSettlementBookedRequest, None),
}

# Operations that begin new work. With caseAction, the action decides (COLLECTIONS_START_ACTIONS). Every other operation,
# cancelOnboarding included, serves an open case or stops work and is always served.
COLLECTIONS_START_OPERATIONS: tuple[CollectionsOperation, ...] = ("onboard", "acceptTerms", "startSignature", "openCase")


def on_the_wire(value: Any) -> Any:
  """The JSON numbers of a body whose amounts are Decimal."""
  if isinstance(value, Decimal):
    return to_double(value)
  if isinstance(value, Mapping):
    return {k: on_the_wire(v) for k, v in value.items()}
  if isinstance(value, list | tuple):
    return [on_the_wire(v) for v in value]
  return value


def safe_parse_collections(operation: CollectionsOperation, side: Literal["request", "response"], body: Any) -> SafeParseResult[Any]:
  """`COLLECTIONS_OPERATIONS[operation][side].safeParse(body)`: the parsed body as a mapping with the wire's keys (unknown keys
  stripped, amounts as Decimal), or the contract's issues."""
  result = safe_parse(COLLECTIONS_OPERATIONS[operation][side], on_the_wire(body))
  return SafeParseResult(success=True, data=zod_output(result.data)) if result.success else result
