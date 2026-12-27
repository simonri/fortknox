"""Port of src/lib/collections/adapters/fake.ts: the deterministic fake collections provider. It runs in unit tests, in local
development that asked for it, and, in production, for sandbox companies only (their connection row has route 'fake'). It
never talks to anything and never runs for a real company.

Deterministic: a case's stage is a function of the time since it was opened (the case handle carries the opening time, the
start step and the amounts), plus what was done to it. What was done (actions, reported payments and credit notes) lives in a
FakeCollectionsStore, a per-process map by default: injected in tests, so the same inputs and the same store give the same
answers. Across processes a case falls back to its timeline, which only a sandbox can notice.

Timeline, in "fake minutes" (one real minute unless minute_ms says otherwise), from the moment the case was opened:
  start step reminder:    0 registered, 1 reminder, 5 awaiting_decision (approve_collection_notice: approval before every
                          collection notice is locked on in this version)
  start step collection:  0 registered, 1 collection
  delivered invoice:      invoice_sent until the `start` action
Actions follow the provider-neutral model: approve_step moves a waiting case to collection, pause/resume,
dispute/contest_dispute, withdraw closes it as withdrawn, already_paid closes it as paid, approve_legal_action moves it to
enforcement. Payments and credit notes lower the principal; a case whose principal reaches zero closes as paid or credited.

Connection: before onboarding (no handle) the connection is connecting/not_started; onboard answers awaiting_terms with a
handle, accept_terms awaiting_signature, and once a signature was started every read of the connection answers active. Reads
follow the same steps (kept in the store by handle), so a status poll never skips the terms or the signature; a handle this
process has not seen reads as active, the same fallback cases have. The ledger's own row is the record of where activation
stands; the fake only has to walk the steps.
"""

import base64
import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from api.common.observability.redact import iso_string
from api.invoices.collections_errors import COLLECTIONS_NOT_FOUND, CollectionsError
from api.invoices.collections_port import Answer, CollectionsCallContext, CollectionsRoute, Input
from api.mcp.connect_collections_contract import (
  COLLECTIONS_MAX_DOCUMENT_CHARS,
  CollectionsAction,
  CollectionsCloseReason,
  CollectionsDecisionKind,
  CollectionsOperation,
  CollectionsStage,
  safe_parse_collections,
)
from api.mcp.service import CONNECTOR_REQUEST_INVALID_CODE
from api.money import Number, from_double, js_math_round, round_ore, to_double

FAKE_TERMS_VERSION = "fake-2026-10"

FAKE_PROVIDER_PROFILE: dict[str, Any] = {
  "ref": "acme-inkasso",
  "displayName": "Acme Inkasso",
  "legalName": "Acme Inkasso AB (testleverantör)",
  "orgNumber": None,
  "country": "SE",
  "termsUrl": None,
  "termsVersion": FAKE_TERMS_VERSION,
  "privacyUrl": None,
  "dpaUrl": None,
  "dpaVersion": None,
  "portalUrl": None,
  "supportUrl": None,
  "termsSummarySv": "Testleverantör: inget avtal tecknas och inget skickas till någon kund.",
  "feeSummarySv": "Testleverantör: inga avgifter.",
}

FAKE_COLLECTIONS_FEATURES: dict[str, Any] = {
  "startSteps": ["reminder", "collection"],
  "withdrawFreeDays": 14,
  "currencies": ["SEK"],
  "debtorCountries": ["SE"],
  "privateDebtors": True,
  "minimumAmount": 0,
  "settlementIsVatInvoice": False,
  "stepApprovalAction": True,
}

FAKE_DELIVERY_FEATURES: dict[str, Any] = {
  "methods": ["post", "kivra", "einvoice_bank"],
  "payeeModes": ["creditor"],
  "followUp": "optional",
  "maxDocumentChars": COLLECTIONS_MAX_DOCUMENT_CHARS,
}

FAKE_COLLECTION_FEE = Decimal(180)
"""The fee the fake adds to the outstanding total once a collection notice went out."""

type FakeStep = Literal["reminder", "collection", "invoice"]
type FakeConnectionStep = Literal["awaiting_terms", "awaiting_signature", "active", "disconnected"]

_ZERO = Decimal(0)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class OverlayEntry:
  """Something done to a case at `at` (epoch ms), once per idempotency `key`. `ref` is the payment's or credit note's id."""

  kind: Literal["action", "payment", "revert", "credit"]
  key: str
  at: int
  action: CollectionsAction | None = None
  step: Literal["reminder", "collection"] | None = None
  ref: str = ""
  amount: Decimal = _ZERO
  ignored_amount: Decimal = _ZERO
  date: str = ""


@dataclass(slots=True)
class FakeCollectionsStore:
  """What was done to fake cases (keyed by case handle) and connections (keyed by connection handle), and the case each
  open_case idempotency key opened."""

  cases: dict[str, list[OverlayEntry]] = field(default_factory=dict)
  opened: dict[str, str] = field(default_factory=dict)
  connections: dict[str, FakeConnectionStep] = field(default_factory=dict)


_process_store = FakeCollectionsStore()

_HANDLE_PREFIX = "fake"
_STEP_CODES: dict[FakeStep, str] = {"reminder": "r", "collection": "c", "invoice": "i"}
_BASE36 = "0123456789abcdefghijklmnopqrstuvwxyz"
_INT36 = re.compile(r"[+-]?[0-9a-z]+", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True, slots=True)
class CaseHandle:
  step: FakeStep
  opened_at: int
  claim_amount: Decimal
  claim_remaining: Decimal
  invoice_ref: str


def iso_from_ms(ms: int) -> str:
  return iso_string(EPOCH + timedelta(milliseconds=ms))


def to_base36(value: int) -> str:
  digits, rest = "", abs(value)
  while rest:
    rest, digit = divmod(rest, 36)
    digits = _BASE36[digit] + digits
  return ("-" if value < 0 else "") + (digits or "0")


def from_base36(text: str) -> int | None:
  """parseInt(text, 36): the leading base-36 digits, None for NaN."""
  match = _INT36.match(text)
  return int(match.group(), 36) if match else None


def _ore(amount: Number) -> int:
  return int(js_math_round(to_double(amount) * 100))


def _amount(value: Any) -> Decimal:
  return from_double(to_double(value))


def encode_fake_case_ref(handle: CaseHandle) -> str:
  """`fake.<step>.<opened s base36>.<claim öre base36>.<remaining öre base36>.<invoice ref>`, at most 128 characters."""
  return ".".join(
    [
      _HANDLE_PREFIX,
      _STEP_CODES[handle.step],
      to_base36(handle.opened_at // 1000),
      to_base36(_ore(handle.claim_amount)),
      to_base36(_ore(handle.claim_remaining)),
      handle.invoice_ref,
    ]
  )


def decode_fake_case_ref(case_ref: str) -> CaseHandle | None:
  parts = case_ref.split(".")
  if len(parts) < 6 or parts[0] != _HANDLE_PREFIX:
    return None
  step = next((s for s, code in _STEP_CODES.items() if code == parts[1]), None)
  opened, claim, remaining = (from_base36(p) for p in parts[2:5])
  if step is None or opened is None or claim is None or remaining is None:
    return None
  return CaseHandle(step, opened * 1000, from_double(claim / 100), from_double(remaining / 100), ".".join(parts[5:]))


def _fnv1a(text: str) -> int:
  units = text.encode("utf-16-le", errors="surrogatepass")
  value = 0x811C9DC5
  for i in range(0, len(units), 2):
    value = ((value ^ int.from_bytes(units[i : i + 2], "little")) * 0x01000193) & 0xFFFFFFFF
  return value


def validate_fake_request(operation: CollectionsOperation, body: Any) -> None:
  """Refuse what Connect would refuse: the fake validates against the same contract."""
  parsed = safe_parse_collections(operation, "request", body)
  if parsed.success:
    return
  assert parsed.error is not None
  raise CollectionsError(
    f"Fake collections {operation}: the request does not match the contract",
    code=CONNECTOR_REQUEST_INVALID_CODE,
    retryable=False,
    detail="; ".join(f"{'.'.join(str(p) for p in i.path)}: {i.message}" for i in parsed.error.issues[:3]),
  )


def _not_found(what: str) -> CollectionsError:
  return CollectionsError(f"Fake collections: no such {what}", code=COLLECTIONS_NOT_FOUND, retryable=False)


_STAGE_LABELS_SV: dict[CollectionsStage, str] = {
  "registered": "Registrerad",
  "invoice_sent": "Faktura skickad",
  "reminder": "Påminnelse skickad",
  "collection": "Inkassokrav skickat",
  "awaiting_decision": "Väntar på beslut",
  "enforcement": "Hos Kronofogden",
  "payment_plan": "Avbetalningsplan",
  "monitoring": "Bevakning",
  "paused": "Pausad",
  "closed_paid": "Betald",
  "closed_other": "Avslutad",
  "unknown": "Okänt läge",
}


class _CaseState:
  """A case being replayed: the timeline's transitions and the store's entries applied to it in time order."""

  def __init__(self, handle: CaseHandle) -> None:
    self.handle = handle
    self.stage: CollectionsStage = "invoice_sent" if handle.step == "invoice" else "registered"
    self.decision_kind: CollectionsDecisionKind | None = None
    self.close_reason: CollectionsCloseReason | None = None
    # The stage (and pending decision) a pause or a dispute returns to.
    self.resume_to: CollectionsStage = "registered"
    self.resume_decision: CollectionsDecisionKind | None = None
    self.disputed = False
    self.collection_notice_sent = False
    self.events: list[dict[str, Any]] = []
    self.last_event_at = handle.opened_at
    self.payments: dict[str, dict[str, Any]] = {}
    self.credits = _ZERO

  @property
  def is_open(self) -> bool:
    return self.stage not in ("closed_paid", "closed_other")

  def principal(self) -> Decimal:
    return round_ore(self.handle.claim_remaining - sum((p["amount"] for p in self.payments.values()), _ZERO) - self.credits)

  def record(self, at: int, kind: str, label: str, amount: Decimal | None = None) -> None:
    self.last_event_at = max(self.last_event_at, at)
    self.events.append(
      {
        "eventRef": f"fake:{to_base36(at // 1000)}:{len(self.events) + 1}",
        "occurredAt": iso_from_ms(at),
        "kind": kind,
        "direction": "to_debtor" if kind == "letter" else "internal",
        "label": label,
        "amount": amount,
      }
    )

  def move_to(self, at: int, stage: CollectionsStage, decision_kind: CollectionsDecisionKind | None = None, *, letter: bool = True) -> None:
    """Move to a stage; a letter goes out only when a reminder or collection step is newly taken, not on a resume."""
    self.stage = stage
    self.decision_kind = decision_kind if stage == "awaiting_decision" else None
    if stage == "collection":
      self.collection_notice_sent = True
    self.record(at, "letter" if letter and stage in ("reminder", "collection") else "stage", _STAGE_LABELS_SV[stage])

  def advance(self, at: int, expected: CollectionsStage, stage: CollectionsStage, decision_kind: CollectionsDecisionKind | None = None) -> None:
    """A timeline transition only fires from the stage it expects, so an action taken earlier wins."""
    if self.stage == expected:
      self.move_to(at, stage, decision_kind)

  def close(self, at: int, stage: Literal["closed_paid", "closed_other"], reason: CollectionsCloseReason) -> None:
    self.close_reason = reason
    self.move_to(at, stage)

  def apply(self, entry: OverlayEntry) -> None:
    # A revert can reopen a case closed as paid by payments; nothing else acts on a closed case.
    if not self.is_open and (entry.kind != "revert" or self.close_reason != "paid"):
      return
    match entry.kind:
      case "payment":
        self.payments[entry.ref] = {"paymentRef": entry.ref, "amount": entry.amount, "matchedAmount": entry.amount, "date": entry.date}
        self.record(entry.at, "payment", "Betalning registrerad", entry.amount)
        if self.principal() <= 0:
          self.close(entry.at, "closed_paid", "paid")
      case "revert":
        reverted = self.payments.pop(entry.ref, None)
        if reverted is None:
          return
        self.record(entry.at, "payment", "Betalning återförd", -reverted["amount"])
        if self.stage == "closed_paid" and self.principal() > 0:
          self.close_reason = None
          self.move_to(entry.at, "collection" if self.collection_notice_sent else "reminder", letter=False)
      case "credit":
        self.credits = round_ore(self.credits + entry.amount)
        self.record(entry.at, "payment", "Kreditfaktura registrerad", entry.amount)
        if self.principal() <= 0:
          self.close(entry.at, "closed_other", "credited")
      case "action":
        self.act(entry)

  def act(self, entry: OverlayEntry) -> None:
    at = entry.at
    match entry.action:
      case "start":
        self.move_to(at, "collection" if entry.step == "collection" else "reminder")
      case "approve_step":
        self.move_to(at, "collection")
      case "pause" | "dispute":
        self.resume_to, self.resume_decision = self.stage, self.decision_kind
        self.disputed = entry.action == "dispute"
        self.move_to(at, "paused")
      case "resume" | "contest_dispute" | "confirm_not_paid":
        self.disputed = False
        self.move_to(at, self.resume_to, self.resume_decision, letter=False)
      case "withdraw":
        self.close(at, "closed_other", "withdrawn")
      case "already_paid":
        self.close(at, "closed_paid", "paid")
      case "approve_legal_action":
        self.move_to(at, "enforcement")
      case "decline_legal_action":
        self.close(at, "closed_other", "other")

  def actions(self) -> list[CollectionsAction]:
    match self.stage:
      case "invoice_sent":
        return ["start", "withdraw"]
      case "registered":
        return ["pause", "withdraw"]
      case "reminder" | "collection":
        return ["pause", "withdraw", "dispute"]
      case "awaiting_decision":
        if self.decision_kind in ("approve_collection_notice", "approve_reminder"):
          return ["approve_step", "pause", "withdraw"]
        if self.decision_kind == "legal_action":
          return ["approve_legal_action", "decline_legal_action", "withdraw"]
        if self.decision_kind == "debtor_says_paid":
          return ["already_paid", "confirm_not_paid"]
        return ["withdraw"]
      case "paused":
        return ["contest_dispute", "withdraw"] if self.disputed else ["resume", "withdraw"]
      case "enforcement":
        return ["withdraw"]
      case _:
        return []


def fake_case_at(case_ref: str, handle: CaseHandle, overlay: Sequence[OverlayEntry], now: int, minute_ms: int) -> Answer:
  """The case as the fake provider sees it at `now` (epoch ms): the timeline's transitions and the store's entries, applied in
  time order."""
  state = _CaseState(handle)

  first, fifth = handle.opened_at + minute_ms, handle.opened_at + 5 * minute_ms
  steps: list[tuple[int, Callable[[], None]]] = []
  if handle.step == "reminder":
    steps.append((first, lambda: state.advance(first, "registered", "reminder")))
    steps.append((fifth, lambda: state.advance(fifth, "reminder", "awaiting_decision", "approve_collection_notice")))
  elif handle.step == "collection":
    steps.append((first, lambda: state.advance(first, "registered", "collection")))
  steps.extend((entry.at, lambda entry=entry: state.apply(entry)) for entry in overlay)

  # Stable order: time, then the timeline before the store at the same instant.
  for at, apply in sorted(steps, key=lambda step: step[0]):
    if at <= now:
      apply()

  outstanding_principal = max(_ZERO, state.principal()) if state.is_open else _ZERO
  fee = FAKE_COLLECTION_FEE if state.is_open and state.collection_notice_sent else _ZERO
  return {
    "caseRef": case_ref,
    "caseNumber": f"F-{_fnv1a(case_ref) % 1_000_000:06d}",
    "invoiceRef": handle.invoice_ref,
    "stage": state.stage,
    "isOpen": state.is_open,
    "closeReason": None if state.is_open else state.close_reason,
    "decisionKind": state.decision_kind,
    "providerState": f"fake_{state.stage}",
    "providerStateLabel": _STAGE_LABELS_SV[state.stage],
    "outstandingPrincipal": outstanding_principal,
    "outstandingTotal": round_ore(outstanding_principal + fee),
    "currency": "SEK",
    "nextActionDate": None,
    "nextActionLabel": None,
    "actions": state.actions(),
    "parentCaseRef": None,
    "events": state.events,
    "collectedPayments": [],
    "reportedPayments": list(state.payments.values()),
    "documents": [],
    "updatedAt": iso_from_ms(min(now, state.last_event_at)),
    "raw": {"fake": True},
  }


def fake_pdf_document(filename: str) -> Answer:
  """A one-page placeholder PDF the fake answers document reads with."""
  pdf = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    + b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n"
  )
  return {
    "filename": filename,
    "contentType": "application/pdf",
    "base64": base64.b64encode(pdf).decode("ascii"),
    "sha256": hashlib.sha256(pdf).hexdigest(),
  }


def _terms(accepted: bool, version: str = FAKE_TERMS_VERSION) -> dict[str, Any]:
  return {"version": version, "url": None, "accepted": accepted}


_CONNECTION_STEPS: tuple[FakeConnectionStep, ...] = ("awaiting_terms", "awaiting_signature", "active")


def _connection_base(step: FakeConnectionStep | None) -> dict[str, Any]:
  match step:
    case None:
      return {"state": "connecting", "subStatus": "not_started", "providerStatus": None, "terms": None}
    case "awaiting_terms" | "awaiting_signature":
      return {"state": "connecting", "subStatus": step, "providerStatus": f"fake_{step}", "terms": _terms(step == "awaiting_signature")}
    case "disconnected":
      return {"state": "disconnected", "subStatus": None, "providerStatus": "fake_disconnected", "terms": None}
    case "active":
      return {"state": "active", "subStatus": None, "providerStatus": "fake_active", "terms": _terms(True)}


class FakeCollectionsAdapter:
  """createFakeCollectionsAdapter. `now` is the clock, `minute_ms` the length of one timeline minute (tests shrink or stretch
  it), `store` what was done so far (the process's own by default)."""

  route: CollectionsRoute = "fake"

  def __init__(self, *, now: Callable[[], datetime] | None = None, minute_ms: int = 60_000, store: FakeCollectionsStore | None = None) -> None:
    self._clock = now or (lambda: datetime.now(UTC))
    self._minute_ms = minute_ms
    self._store = _process_store if store is None else store

  def _now(self) -> int:
    return (self._clock() - EPOCH) // timedelta(milliseconds=1)

  def _connection(self, ctx: CollectionsCallContext, **patch: Any) -> Answer:
    """The connection as its stored step says (active for a handle this process has not seen), then the patch."""
    step = None if ctx.connection_handle is None else self._store.connections.get(ctx.connection_handle, "active")
    return {
      **_connection_base(step),
      "connectionHandle": ctx.connection_handle,
      "signers": [],
      "settings": None,
      "updatedAt": iso_from_ms(self._now()),
      **patch,
    }

  def _advance_connection(self, handle: str | None, to: FakeConnectionStep) -> None:
    """Move a connection's stored step forward; a replay of an earlier step never moves it back."""
    if not handle:
      return
    current = self._store.connections.get(handle)
    if to != "disconnected":
      # A cancelled or ended connection starts over at onboarding (a new activation reuses the handle).
      if current == "disconnected" and to != "awaiting_terms":
        return
      if current in _CONNECTION_STEPS and _CONNECTION_STEPS.index(current) >= _CONNECTION_STEPS.index(to):
        return
    self._store.connections[handle] = to

  def _case_handle(self, case_ref: str) -> CaseHandle:
    handle = decode_fake_case_ref(case_ref)
    if handle is None:
      raise _not_found("case")
    return handle

  def _read_case(self, case_ref: str) -> Answer:
    return fake_case_at(case_ref, self._case_handle(case_ref), self._store.cases.get(case_ref, []), self._now(), self._minute_ms)

  def _recorded(self, case_ref: str, key: str) -> OverlayEntry | None:
    return next((e for e in self._store.cases.get(case_ref, []) if e.key == key), None)

  def _append(self, case_ref: str, entry: OverlayEntry) -> None:
    """Append an entry once per idempotency key; a replay changes nothing."""
    if self._recorded(case_ref, entry.key) is None:
      self._store.cases.setdefault(case_ref, []).append(entry)

  async def connection(self, ctx: CollectionsCallContext) -> Answer:
    return self._connection(ctx)

  async def onboard(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    validate_fake_request("onboard", request)
    handle = ctx.connection_handle if ctx.connection_handle is not None else f"{_HANDLE_PREFIX}-connection-{ctx.company_id}"
    self._advance_connection(handle, "awaiting_terms")
    return self._connection(
      replace(ctx, connection_handle=handle),
      state="connecting",
      subStatus="awaiting_terms",
      providerStatus="fake_awaiting_terms",
      terms=_terms(False),
      settings=dict(request["settings"]),
    )

  async def cancel_onboarding(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    validate_fake_request("cancelOnboarding", request)
    self._advance_connection(ctx.connection_handle, "disconnected")
    return self._connection(ctx, state="disconnected", subStatus=None, providerStatus="fake_cancelled")

  async def accept_terms(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    validate_fake_request("acceptTerms", request)
    self._advance_connection(ctx.connection_handle, "awaiting_signature")
    return self._connection(
      ctx,
      state="connecting",
      subStatus="awaiting_signature",
      providerStatus="fake_awaiting_signature",
      terms=_terms(True, request["termsVersion"]),
    )

  async def start_signature(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    validate_fake_request("startSignature", request)
    # Nothing to sign: once the terms are accepted, the next read of the connection answers active.
    if ctx.connection_handle and self._store.connections.get(ctx.connection_handle) == "awaiting_signature":
      self._advance_connection(ctx.connection_handle, "active")
    return {"signUrl": None, "signers": []}

  async def update_settings(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    validate_fake_request("updateSettings", request)
    return self._connection(ctx, settings={k: v for k, v in request.items() if k != "idempotencyKey"})

  async def disconnect(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    validate_fake_request("disconnect", request)
    self._advance_connection(ctx.connection_handle, "disconnected")
    return self._connection(ctx, state="disconnected", subStatus=None, providerStatus="fake_disconnected")

  async def open_case(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    validate_fake_request("openCase", request)
    invoice: Mapping[str, Any] = request["invoice"]
    case_ref = self._store.opened.get(request["idempotencyKey"])
    if case_ref is None:
      case_ref = encode_fake_case_ref(
        CaseHandle(request["startStep"], self._now(), _amount(invoice["claimAmount"]), _amount(invoice["claimRemaining"]), invoice["ref"])
      )
      self._store.opened[request["idempotencyKey"]] = case_ref
    return {"acceptedAt": iso_from_ms(self._case_handle(case_ref).opened_at), "case": self._read_case(case_ref)}

  async def get_case(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    validate_fake_request("getCase", request)
    return self._read_case(request["caseRef"])

  async def case_action(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    validate_fake_request("caseAction", request)
    case_ref, key, action = request["caseRef"], request["idempotencyKey"], request["action"]
    current = self._read_case(case_ref)
    if self._recorded(case_ref, key) is None and action not in current["actions"]:
      raise CollectionsError(
        f"Fake collections: {action} is not offered in stage {current['stage']}", code="CONNECTOR_COLLECTIONS_ACTION_UNAVAILABLE", retryable=False
      )
    self._append(case_ref, OverlayEntry("action", key, self._now(), action=action, step=request["step"]))
    return self._read_case(case_ref)

  async def case_document(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    validate_fake_request("caseDocument", request)
    self._case_handle(request["caseRef"])
    return fake_pdf_document(f"{request['documentRef']}.pdf")

  async def register_payment(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    validate_fake_request("registerPayment", request)
    case_ref, key, payment_ref = request["caseRef"], request["idempotencyKey"], request["paymentRef"]
    # A replay answers the first receipt, as Connect does. Recomputing it after the payment was applied would report the whole
    # amount as ignored once the first call had paid the case off.
    recorded = self._recorded(case_ref, key)
    if recorded is not None and recorded.kind == "payment":
      return {"accepted": True, "providerRef": f"fake-payment-{recorded.ref}", "ignoredAmount": recorded.ignored_amount}
    amount = _amount(request["amount"])
    ignored = round_ore(max(_ZERO, amount - self._read_case(case_ref)["outstandingPrincipal"]))
    self._append(
      case_ref,
      OverlayEntry("payment", key, self._now(), ref=payment_ref, amount=round_ore(amount - ignored), ignored_amount=ignored, date=request["date"]),
    )
    return {"accepted": True, "providerRef": f"fake-payment-{payment_ref}", "ignoredAmount": ignored}

  async def revert_payment(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    validate_fake_request("revertPayment", request)
    self._case_handle(request["caseRef"])
    self._append(request["caseRef"], OverlayEntry("revert", request["idempotencyKey"], self._now(), ref=request["paymentRef"]))
    return {"accepted": True, "providerRef": f"fake-revert-{request['paymentRef']}", "ignoredAmount": _ZERO}

  async def register_credit_note(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    validate_fake_request("registerCreditNote", request)
    self._case_handle(request["caseRef"])
    self._append(
      request["caseRef"],
      OverlayEntry("credit", request["idempotencyKey"], self._now(), ref=request["creditRef"], amount=_amount(request["amount"]), date=request["date"]),
    )
    return {"accepted": True, "providerRef": f"fake-credit-{request['creditRef']}", "ignoredAmount": _ZERO}

  async def changes(self, request: Input) -> Answer:
    validate_fake_request("changes", request)
    # No feed: the ledger re-reads fake cases itself (on-demand refresh and the daily safety net).
    return {"changes": [], "next": None}

  async def settlements(self, ctx: CollectionsCallContext, request: Input) -> list[Answer]:
    validate_fake_request("settlements", request)
    # The fake debtor never pays the agency, so there is never a payout.
    return []

  async def settlement(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    raise _not_found("settlement")

  async def settlement_document(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    raise _not_found("settlement")

  async def mark_settlement_booked(self, ctx: CollectionsCallContext, request: Input) -> None:
    raise _not_found("settlement")
