"""Stubs of the invoicing rollouts the dashboard layout reads (needed by web_shell.delta.01). PLAN 4.10."""

from api.common.port_stub import PortStub


def is_autogiro_enabled(company_id: str | None) -> bool:
  """src/lib/invoices/autogiro/flag.ts isAutogiroEnabled (invoicing.api.20): AUTOGIRO_COMPANY_IDS."""
  raise PortStub("src/lib/invoices/autogiro/flag.ts:isAutogiroEnabled")


def is_send_order_setup_enabled(user_id: str | None) -> bool:
  """src/lib/invoices/send-order-rollout.ts isSendOrderSetupEnabled (invoicing.api.26): the send order on Utskick, for
  the listed users."""
  raise PortStub("src/lib/invoices/send-order-rollout.ts:isSendOrderSetupEnabled")
