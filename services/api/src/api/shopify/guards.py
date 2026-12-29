"""What the Shopify routes check before they reach a merchant's store."""

from uuid import UUID

from starlette.responses import Response

from api.integrations.types import ExtensionContext
from api.onboarding import service as onboarding_service

NOT_CONFIGURED_MESSAGE = "Shopify-integrationen är inte konfigurerad på den här installationen."


def company_ctx(ctx: ExtensionContext | None) -> ExtensionContext:
  if ctx is None:
    raise RuntimeError("Shopify routes run with a company context")
  return ctx


async def sandbox_refusal(ctx: ExtensionContext) -> Response | None:
  """Sandbox users and companies never reach external stores (same doctrine as the Stripe/WooCommerce connects)."""
  if ctx.is_anonymous:
    return onboarding_service.sandbox_blocked_response()
  return await onboarding_service.guard_sandbox(ctx.session, UUID(ctx.company_id))
