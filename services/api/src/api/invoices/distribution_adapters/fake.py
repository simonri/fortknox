"""Port of src/lib/invoices/distribution/adapters/fake.ts: the deterministic fake delivery provider, for tests, local development
and sandbox companies (route 'fake'). Nothing is ever sent.

- methods: a debtor whose identifier ends in 0 is unreachable (reasonCode 'not_registered'); every other one is reachable.
- send: answers a delivery handle that carries the method and the time; with followUp it also answers the watching case (stage
  invoice_sent), which the collections fake then reads like any other case.
- status: scheduled, then sent after one timeline minute, then delivered after three.
A replayed send (same idempotency key) answers the same handle within a process.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from api.invoices.collections_adapters.fake import EPOCH, CaseHandle, encode_fake_case_ref, fake_case_at, from_base36, iso_from_ms, to_base36
from api.invoices.collections_errors import COLLECTIONS_NOT_FOUND, CollectionsError
from api.invoices.collections_port import Answer, CollectionsCallContext, CollectionsRoute, Input
from api.mcp.connect_delivery_contract import DeliveryMethod, DeliveryOperation, safe_parse_delivery
from api.mcp.service import CONNECTOR_REQUEST_INVALID_CODE
from api.money import from_double, to_double

_METHOD_CODES: dict[DeliveryMethod, str] = {"post": "p", "kivra": "k", "einvoice_bank": "e"}
_process_sent: dict[str, str] = {}


def _validate(operation: DeliveryOperation, body: Any) -> None:
  parsed = safe_parse_delivery(operation, "request", body)
  if parsed.success:
    return
  assert parsed.error is not None
  raise CollectionsError(
    f"Fake delivery {operation}: the request does not match the contract",
    code=CONNECTOR_REQUEST_INVALID_CODE,
    retryable=False,
    detail="; ".join(f"{'.'.join(str(p) for p in i.path)}: {i.message}" for i in parsed.error.issues[:3]),
  )


def encode_fake_delivery_ref(method: DeliveryMethod, sent_at: int, serial: int) -> str:
  return ".".join(["fake", _METHOD_CODES[method], to_base36(sent_at // 1000), to_base36(serial)])


def decode_fake_delivery_ref(ref: str) -> tuple[DeliveryMethod, int] | None:
  """The method and the send time (epoch ms) a handle carries, None for one the fake did not make."""
  prefix, code, sent_sec = [*ref.split("."), "", ""][:3]
  method = next((m for m, c in _METHOD_CODES.items() if c == code), None)
  seconds = from_base36(sent_sec)
  if prefix != "fake" or method is None or seconds is None:
    return None
  return method, seconds * 1000


class FakeDeliveryAdapter:
  """createFakeDeliveryAdapter. `now` is the clock, `minute_ms` the length of one timeline minute, `sent` the delivery handle
  each idempotency key got (the process's own by default)."""

  route: CollectionsRoute = "fake"

  def __init__(self, *, now: Callable[[], datetime] | None = None, minute_ms: int = 60_000, sent: dict[str, str] | None = None) -> None:
    self._clock = now or (lambda: datetime.now(UTC))
    self._minute_ms = minute_ms
    self._sent = _process_sent if sent is None else sent

  def _now(self) -> int:
    return (self._clock() - EPOCH) // timedelta(milliseconds=1)

  async def methods(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    _validate("methods", request)
    debtor = request["debtor"]
    identifier: str | None = debtor["orgNumber"] if debtor["kind"] == "business" else debtor["personalNumber"]
    reachable = not (identifier or "").endswith("0")
    return {
      "method": request["method"],
      "reachable": reachable,
      "reasonCode": None if reachable else "not_registered",
      "checkedAt": iso_from_ms(self._now()),
    }

  async def send(self, ctx: CollectionsCallContext, request: Input) -> Answer:
    _validate("send", request)
    now, key, invoice = self._now(), request["idempotencyKey"], request["invoice"]
    delivery_ref = self._sent.get(key)
    if delivery_ref is None:
      delivery_ref = encode_fake_delivery_ref(request["method"], now, len(self._sent) + 1)
      self._sent[key] = delivery_ref
    decoded = decode_fake_delivery_ref(delivery_ref)
    assert decoded is not None
    sent_at = decoded[1]
    watching_case = None
    if request["followUp"]:
      claim, remaining = (from_double(to_double(invoice[name])) for name in ("claimAmount", "claimRemaining"))
      handle = CaseHandle("invoice", sent_at, claim, remaining, invoice["ref"])
      watching_case = fake_case_at(encode_fake_case_ref(handle), handle, [], now, self._minute_ms)
    return {"deliveryRef": delivery_ref, "acceptedAt": iso_from_ms(sent_at), "scheduledFor": None, "case": watching_case}

  async def status(self, ctx: CollectionsCallContext, request: Input) -> list[Answer]:
    _validate("status", request)
    decoded = decode_fake_delivery_ref(request["deliveryRef"])
    if decoded is None:
      raise CollectionsError("Fake delivery: no such delivery", code=COLLECTIONS_NOT_FOUND, retryable=False)
    method, sent_at = decoded
    timeline = (("scheduled", sent_at), ("sent", sent_at + self._minute_ms), ("delivered", sent_at + 3 * self._minute_ms))
    now = self._now()
    return [{"state": state, "method": method, "occurredAt": iso_from_ms(at), "detail": None} for state, at in timeline if at <= now]
