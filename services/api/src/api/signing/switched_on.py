"""Whether BankID document signing is switched on for a company, without a request round trip (port of src/lib/signing/switched-on.ts):
the SIGNING_ENABLED rollout and the BankID flag (always off self-hosted). For the sidebar's Signeringar entry and the Att göra rows of
documents to sign; the doors themselves ask signing_availability (requests.py), which also needs the provider wired and the company's
paid capability."""

from api.auth import bankid
from api.common.switches.signing_switch import signing_enabled_for


def signing_switched_on(company_id: str | None) -> bool:
  return signing_enabled_for(company_id) and bankid.is_bankid_enabled()
