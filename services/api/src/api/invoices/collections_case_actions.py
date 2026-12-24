"""Hand an invoice over to the collections provider, and act on its case (src/lib/collections/case-actions.ts,
invoicing.api.16).

Stubs (PLAN 4.10), needed by the invoice collection routes (invoicing.api.15). Answers and rows are mappings with the TypeScript's keys. `deps` is
collections_case_routes.web_case_service_deps' answer.
"""

from typing import Any

from api.common.port_stub import PortStub


async def hand_over_invoice(deps: Any, params: dict[str, Any]) -> dict[str, Any]:
  """handOverInvoice({invoiceId, startStep, expectedRemaining, attestations, dismissedTransactionIds}): `{ok: True, case,
  registered?}`, `{ok: True, dryRun: True, preview}`, or a CollectionsRefusal `{ok: False, code, status, details?, upstream?}`."""
  raise PortStub("src/lib/collections/case-actions.ts:handOverInvoice")


async def run_case_action(deps: Any, params: dict[str, Any]) -> dict[str, Any]:
  """runCaseAction({invoiceId, action, step, message, until, attestations, dismissedTransactionIds, feeAcknowledged}): as
  hand_over_invoice, without `registered`."""
  raise PortStub("src/lib/collections/case-actions.ts:runCaseAction")
