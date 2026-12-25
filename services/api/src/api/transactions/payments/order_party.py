"""Who pays and who signs (port of src/lib/payments/orders/party.ts): the PaymentPartyContext every provider call needs.

The signer's personnummer comes from api.auth.bankid_signer and is never stored on the order or logged. A call to payments that
already exist at the bank sends the number they were created with (payment_batch_psus, api.auth.resource_psu): several banks require the
same PSU-ID on every later call to a payment, its status in a decoupled flow included.
"""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from api.auth.bankid_signer import normalize_signer_personal_number, signer_personal_number_on_file
from api.auth.resource_psu import stored_batch_psu, stored_batch_signer
from api.companies.org_number import company_org_number
from api.invoices.service import OperationOutcome
from api.transactions.bank_feed_psu_authoriser import psu_authoriser_id_for
from api.transactions.operation_context import OperationContext
from api.transactions.payments.initiation_provider import PaymentPartyContext
from api.transactions.payments.order_debtor import payment_account_context


def _refused(code: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
  return {"ok": False, "outcome": OperationOutcome(ok=False, code=code, details=details)}


async def build_party_context(
  ctx: OperationContext,
  order: Mapping[str, Any],
  signer: Mapping[str, Any],
  *,
  require_signer: bool = False,
  batch_id: UUID | str | None = None,
  unattended: bool = False,
) -> dict[str, Any]:
  """buildPartyContext over an order's debtor_snapshot: `{ok: True, ctx, storedPsu}`, or `{ok: False, outcome}`.

  `signer` is a SignerInput: `personalNumber` typed in the signing dialog (used when the person has no BankID login on file),
  `ipAddress` and `userAgent`; `lookupOnFile`, whether the number on file for the context's user may stand in when none was typed,
  and be remembered for them after a signing start: True (the default) for a session, where the person signs for themselves, False on
  the payment signing link (order_signing_link_route), where the context's user is the sender, whose number must never name the
  firmatecknare's BankID; and `psuAuthoriserId`, typed for Nordea Corporate Netbank, sent with a Nordea signing only, never stored.

  `batch_id` is the signing whose payments the call reaches: the PSU-ID they were created with leads, before the typed number or the
  one on file. `unattended`: no person's request is behind the call (an agent's cancel), so the IP address the signing was started
  from stands in for the person's, as on the status sync's reads. Never a guessed address."""
  org_number = await company_org_number(ctx.session, ctx.company_id)
  if not org_number:
    return _refused("PAYMENT_ORG_NUMBER_MISSING", {"field": "org_number", "reason": "missing"})

  typed = normalize_signer_personal_number(signer["personalNumber"])
  if signer["personalNumber"] and not typed:
    return _refused("PAYMENT_SIGNER_PERSONAL_NUMBER_REQUIRED", {"reason": "invalid"})
  stored: str | None = None
  kept_ip: str | None = None
  if batch_id and unattended:
    kept = await stored_batch_signer(ctx.session, batch_id)
    stored, kept_ip = kept.psu_id, kept.ip_address
  elif batch_id:
    stored = await stored_batch_psu(ctx.session, batch_id)
  personal_number = stored or typed
  if personal_number is None and signer.get("lookupOnFile") is not False:
    personal_number = await signer_personal_number_on_file(ctx.session, ctx.user_id)
  if require_signer and not personal_number:
    return _refused("PAYMENT_SIGNER_PERSONAL_NUMBER_REQUIRED")
  debtor = order["debtor_snapshot"]
  authoriser = psu_authoriser_id_for(debtor["bic"], signer.get("psuAuthoriserId"))
  if not authoriser["ok"]:
    return _refused("VALIDATION_ERROR", {"field": "psu_authoriser_id", "reason": "invalid"})

  party: PaymentPartyContext = {
    "companyId": ctx.company_id,
    "companyOrgNumber": org_number,
    "accountContext": payment_account_context(debtor.get("psu_type")),
    "debtorBic": debtor["bic"],
    "affiliatedAspspId": debtor.get("affiliated_aspsp_id"),
    "signerPersonalNumber": personal_number,
    "psuIpAddress": signer["ipAddress"] if signer["ipAddress"] is not None else kept_ip,
    "psuUserAgent": signer["userAgent"],
  }
  if authoriser["value"]:
    party["psuAuthoriserId"] = authoriser["value"]
  return {"ok": True, "ctx": party, "storedPsu": stored is not None}
