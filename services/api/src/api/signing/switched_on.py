"""Stub of Accounted's src/lib/signing/switched-on.ts signingSwitchedOn (corporate.api.07), read by the dashboard's
nav rollouts (needed by web_shell.delta.01). PLAN 4.10."""

from api.common.port_stub import PortStub


def signing_switched_on(company_id: str | None) -> bool:
  """BankID document signing is switched on for the company (the rollout and the BankID flag)."""
  raise PortStub("src/lib/signing/switched-on.ts:signingSwitchedOn")
