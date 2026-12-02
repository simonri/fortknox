"""Stub of src/lib/auth/invoicer-role.ts (auth) until auth ports it."""

from api.common.port_stub import PortStub


def is_invoicer_role(role: str | None) -> bool:
  """Whether the role is the invoicing-only role."""
  raise PortStub("src/lib/auth/invoicer-role.ts:isInvoicerRole")
