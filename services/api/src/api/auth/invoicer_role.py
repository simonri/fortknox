"""Stub of Accounted's src/lib/auth/invoicer-role.ts isInvoicerRole (auth.api.04), read by the dashboard context
(needed by web_shell.delta.01). PLAN 4.10."""

from api.common.port_stub import PortStub


def is_invoicer_role(role: str | None) -> bool:
  """The invoicing-only membership role ('invoicer')."""
  raise PortStub("src/lib/auth/invoicer-role.ts:isInvoicerRole")
