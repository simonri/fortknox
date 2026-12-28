"""The delivery family of the Connect wire contract (packages/connect-contract/src/index.ts, "Delivery"): sending an invoice the
installation issued, as its own PDF, by post, to a digital mailbox or as an e-invoice in the debtor's internet bank. Same
conventions as the collections family (amounts, dates, idempotency, headers, personal data in transit only). The payee is always
the creditor in this version: the installation's PDF, bankgiro and OCR.

Owner values (RULINGS 1) for invoicing.api.23's delivery adapters: mcp.package.01 owns the package and takes this module over
with the rest of the contract. Pinned to the TS by tests/parity/invoicing/test_parity_delivery_adapters.py.
"""

from typing import Annotated, Any, Literal, TypedDict

from api.common.zod import RefineCtx, SafeParseResult, ZBool, ZodModel, ZString, min_len, safe_parse, zod_output, zod_refine
from api.mcp.connect_collections_contract import (
  CollectionsCase,
  CollectionsDebtor,
  CollectionsDocumentInput,
  CollectionsInvoice,
  IdempotencyKey,
  OrgNumber,
  PersonalNumber,
  Ref128,
  check_invoice,
  on_the_wire,
)

type DeliveryMethod = Literal["post", "kivra", "einvoice_bank"]


class DeliveryLookupDebtor(ZodModel):
  """Identifiers only: a lookup never carries a name or an address."""

  kind: Literal["business", "private"]
  orgNumber: OrgNumber | None
  personalNumber: PersonalNumber | None


class DeliveryMethodsRequest(ZodModel):
  # Post needs no lookup.
  method: Literal["kivra", "einvoice_bank"]
  debtor: DeliveryLookupDebtor

  @zod_refine
  def _identified(self) -> "DeliveryMethodsRequest":
    ctx = RefineCtx()
    if self.debtor.kind == "business" and self.debtor.orgNumber is None:
      ctx.add("a business lookup needs orgNumber", ["debtor", "orgNumber"])
    if self.debtor.kind == "private" and self.debtor.personalNumber is None:
      ctx.add("a private lookup needs personalNumber", ["debtor", "personalNumber"])
    ctx.done()
    return self


class DeliveryMethods(ZodModel):
  method: DeliveryMethod
  reachable: ZBool
  reasonCode: ZString | None
  checkedAt: ZString


class DeliveryFollowUp(ZodModel):
  """Register the delivered invoice for later follow-up; only when the catalogue says followUp = 'optional'."""

  # The installation's case row id of the case that watches the invoice.
  caseIdempotencyKey: IdempotencyKey
  reminderFeeAgreed: ZBool


class DeliverySendRequest(ZodModel):
  # The installation's delivery row id.
  idempotencyKey: IdempotencyKey
  method: DeliveryMethod
  invoice: CollectionsInvoice
  debtor: CollectionsDebtor
  document: CollectionsDocumentInput
  followUp: DeliveryFollowUp | None

  @zod_refine
  def _deliverable(self) -> "DeliverySendRequest":
    ctx = RefineCtx()
    check_invoice(self.invoice, ctx)
    debtor = self.debtor
    if self.method == "post":
      # Post needs a name and a full address. A Swedish business still sends its org number, but a private person's identity
      # number is not needed for a letter, so it is never required here (data minimisation).
      if debtor.address.countryCode == "SE" and debtor.kind == "business" and debtor.orgNumber is None:
        ctx.add("a business debtor in SE needs orgNumber", ["debtor", "orgNumber"])
    else:
      if debtor.kind == "business" and debtor.orgNumber is None:
        ctx.add(f"{self.method} needs the debtor's orgNumber", ["debtor", "orgNumber"])
      if debtor.kind == "private" and debtor.personalNumber is None:
        ctx.add(f"{self.method} needs the debtor's personalNumber", ["debtor", "personalNumber"])
    ctx.done()
    return self


class DeliveryReceipt(ZodModel):
  # The provider's opaque delivery handle; status reads use it.
  deliveryRef: Annotated[ZString, min_len(1)]
  acceptedAt: ZString
  scheduledFor: ZString | None
  # Non-null when followUp was sent (stage invoice_sent).
  case: CollectionsCase | None


class DeliveryStatusRequest(ZodModel):
  deliveryRef: Ref128


class DeliveryStatus(ZodModel):
  state: Literal["scheduled", "sent", "delivered", "failed", "returned"]
  method: DeliveryMethod
  occurredAt: ZString
  detail: ZString | None


type DeliveryOperation = Literal["methods", "send", "status"]


class DeliveryOperationDef(TypedDict):
  method: Literal["POST"]
  path: str
  company: bool
  request: Any
  response: Any


# Method, path under /api/connect/delivery, whether the company header is required, and the request and response schemas.
DELIVERY_OPERATIONS: dict[DeliveryOperation, DeliveryOperationDef] = {
  "methods": {"method": "POST", "path": "/methods", "company": True, "request": DeliveryMethodsRequest, "response": DeliveryMethods},
  "send": {"method": "POST", "path": "/send", "company": True, "request": DeliverySendRequest, "response": DeliveryReceipt},
  "status": {"method": "POST", "path": "/status", "company": True, "request": DeliveryStatusRequest, "response": list[DeliveryStatus]},
}

# Delivery operations that begin new work; `status` serves a delivery already made.
DELIVERY_START_OPERATIONS: tuple[DeliveryOperation, ...] = ("methods", "send")


def safe_parse_delivery(operation: DeliveryOperation, side: Literal["request", "response"], body: Any) -> SafeParseResult[Any]:
  """`DELIVERY_OPERATIONS[operation][side].safeParse(body)`, as safe_parse_collections answers it."""
  result = safe_parse(DELIVERY_OPERATIONS[operation][side], on_the_wire(body))
  return SafeParseResult(success=True, data=zod_output(result.data)) if result.success else result
