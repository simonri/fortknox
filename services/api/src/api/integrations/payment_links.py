"""Core-side bridge to an integration-provided invoice payment link service (port of
src/lib/extensions/payment-links.ts).

The send routes call this to auto-fill `invoices.payment_link_url` before the email/PDF render. Core never imports
integration code, so the provider is resolved through the registry: an integration that exposes
`services["createInvoicePaymentLink"]` (today: Stripe) becomes the provider. With zero integrations enabled this is a
no-op, keeping the integration-free core build and its tests untouched.

The provider decides the eligibility only it can know (active connection, capability, sandbox, live/test mode) and
returns None when it declines. This bridge handles the invoice-shaped eligibility that is true for ANY provider, and
never raises: a payment link is a convenience, an invoice send must not fail because a PSP is down.

The invoice is the invoices row as a dict (the TS Invoice object); `apply_payment_link_to_invoice` mutates it as the
TS mutated the object.
"""

from typing import Any, NotRequired, Protocol, TypedDict

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.credit_note_state import is_credit_note_document
from api.common.js_error import UNDEFINED, Undefined, database_error_fields
from api.integrations.registry import extension_registry

CREATE_INVOICE_PAYMENT_LINK_SERVICE = "createInvoicePaymentLink"


class ProvidedPaymentLink(TypedDict):
  url: str
  externalId: str


class PaymentLinkOk(TypedDict):
  ok: bool  # True
  url: str
  externalId: str


class PaymentLinkFailed(TypedDict):
  ok: bool  # False
  reason: str


type PaymentLinkOutcome = PaymentLinkOk | PaymentLinkFailed | None


class MinimalLog(Protocol):
  def warn(self, message: str, *args: Any) -> None: ...


class ApplyPaymentLinkOptions(TypedDict):
  # Invoice number to use for link creation when the caller holds a fresher value than the invoice object (the v1
  # route re-reads the number after atomic allocation). The invoice object itself is not touched. An explicit None
  # overrides too, as `invoiceNumber: null` did.
  invoiceNumber: NotRequired[str | None]
  # Route-specific prefix for the persist-failure warning message.
  logPrefix: NotRequired[str]
  # Extra structured context attached to the persist-failure warning.
  logContext: NotRequired[dict[str, Any]]


def _error_message(error: BaseException) -> str:
  return str(error.args[0]) if error.args else str(error)


def _db_error(error: BaseException) -> dict[str, Any]:
  """The supabase-js error object the TS logged and read `.message` from."""
  orig = getattr(error, "orig", None)
  return database_error_fields(error) or {"message": _error_message(orig if isinstance(orig, BaseException) else error)}


async def maybe_create_payment_link_for_invoice(
  session: AsyncSession,
  company_id: str,
  user_id: str,
  invoice: dict[str, Any],
  log: MinimalLog | None = None,
) -> PaymentLinkOutcome:
  # Provider-agnostic eligibility. A manually pasted link always wins; only real, non-credit invoices carry a payment
  # request; the per-invoice toggle opts out entirely.
  if invoice.get("payment_link_url"):
    return None
  if invoice.get("payment_link_auto") is False:
    return None
  if invoice.get("document_type") and invoice.get("document_type") != "invoice":
    return None
  if is_credit_note_document(invoice):
    return None

  provider = next(
    (ext for ext in extension_registry.get_all() if callable((ext.services or {}).get(CREATE_INVOICE_PAYMENT_LINK_SERVICE))),
    None,
  )
  if provider is None:
    return None

  # Company-wide opt-in from the invoice settings page. Checked here, after the provider lookup (so the
  # integration-free core build never queries), so every send path obeys it: dashboard, v1, MCP, recurring schedules.
  # Fail closed on a read error: the feature defaults to off and a link is a convenience, never worth blocking a send.
  try:
    async with session.begin_nested():
      enabled = (
        await session.execute(
          text("SELECT invoice_payment_links_enabled FROM company_settings WHERE company_id = CAST(:c AS uuid)"),
          {"c": str(company_id)},
        )
      ).scalar_one_or_none()
    if enabled is not True:
      return None
  except Exception:
    return None

  services = provider.services or {}
  try:
    result = await services[CREATE_INVOICE_PAYMENT_LINK_SERVICE](session, company_id, user_id, invoice)
    if isinstance(result, dict) and isinstance(result.get("url"), str) and isinstance(result.get("externalId"), str):
      return {"ok": True, "url": result["url"], "externalId": result["externalId"]}
    return None
  except Exception as err:
    reason = _error_message(err)
    if log is not None:
      log.warn(
        "payment link provider failed; sending without a link",
        {"provider": provider.id, "invoiceId": invoice.get("id"), "reason": reason},
      )
    return {"ok": False, "reason": reason}


async def apply_payment_link_to_invoice(
  session: AsyncSession,
  company_id: str,
  user_id: str,
  invoice: dict[str, Any],
  log: MinimalLog,
  opts: ApplyPaymentLinkOptions | None = None,
) -> dict[str, str | None]:
  """Full send-route flow: create a payment link (if a provider integration is enabled), persist it on the invoices
  row, and only then mirror it onto the in-memory invoice so the email button and PDF QR carry it.

  Shared by the dashboard and v1 send routes. Never raises and never blocks the send: any failure (provider error or
  persist error) is returned as `{"failure": ...}` for the caller to surface as a non-blocking warning. A link that
  was created but could not be persisted is deliberately NOT copied onto the invoice: a link rendered on the PDF but
  missing from the DB could never be matched back to this invoice when the payment event arrives."""
  options: ApplyPaymentLinkOptions = opts or {}
  invoice_number: str | None | Undefined = options["invoiceNumber"] if "invoiceNumber" in options else UNDEFINED
  link_invoice = {**invoice, "invoice_number": invoice_number} if invoice_number is not UNDEFINED else invoice

  outcome = await maybe_create_payment_link_for_invoice(session, company_id, user_id, link_invoice, log)
  if outcome is None:
    return {"failure": None}
  if not outcome["ok"]:
    return {"failure": outcome["reason"]}  # type: ignore[typeddict-item]

  url: str = outcome["url"]  # type: ignore[typeddict-item]
  external_id: str = outcome["externalId"]  # type: ignore[typeddict-item]
  try:
    async with session.begin_nested():
      await session.execute(
        text("UPDATE invoices SET payment_link_url = :url, stripe_payment_link_id = :ext WHERE id = CAST(:id AS uuid) AND company_id = CAST(:c AS uuid)"),
        {"url": url, "ext": external_id, "id": str(invoice.get("id")), "c": str(company_id)},
      )
  except SQLAlchemyError as e:
    persist_error = _db_error(e)
    log_context = options.get("logContext")
    log.warn(
      f"{options.get('logPrefix') or ''}payment link created but not persisted; sending without it",
      # An empty object is truthy in JS: only an absent context logs the bare error.
      {**log_context, "err": persist_error} if log_context is not None else persist_error,
    )
    return {"failure": persist_error["message"]}

  invoice["payment_link_url"] = url
  invoice["stripe_payment_link_id"] = external_id
  return {"failure": None}
