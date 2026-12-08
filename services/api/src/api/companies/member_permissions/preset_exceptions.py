"""Where a role's preset (presets.py) and today's route gate disagree on purpose: the documented exceptions of the
preset equivalence test (tests/tenancy/test_permission_preset_equivalence.py), which compares every dashboard write
route's gate with the presets and fails when these lists and the routes drift apart (port of
src/lib/permissions/preset-exceptions.ts).

The permission shadow (shadow.py) reads the same lists at runtime: a disagreement between decide() and today's gate on
one of these routes, for one of the listed roles, is logged as expected, so only unexplained disagreements count toward
enforcement.

Route keys are '<METHOD> <path>' with path parameters written as :name, spelled as Accounted spells them (with the
`/api` prefix; a caller matching a Fortknox request passes `/api` + the Fortknox path).
"""

from dataclasses import dataclass
from typing import Literal

from api.common.shared_types import CompanyRole

INVOICER_OUTSIDE_ALLOWLIST: tuple[str, ...] = (
  "DELETE /api/invoices/:id/attachments/:documentId",
  "DELETE /api/invoices/:id/underlag/:documentId",
  "DELETE /api/invoices/recurring/:id",
  "PATCH /api/customers/:id/collections-exclusion",
  "PATCH /api/customers/:id/reminders-exclusion",
  "PATCH /api/invoices/autogiro/mandates/:id",
  "PATCH /api/invoices/recurring/:id",
  "PATCH /api/rot-rut/payout-requests/:id",
  "POST /api/customers/merge",
  "POST /api/customers/merge/undo",
  "POST /api/import/articles/execute",
  "POST /api/import/customers/execute",
  "POST /api/invoices/:id/attachments",
  "POST /api/invoices/:id/book",
  "POST /api/invoices/:id/cancel",
  "POST /api/invoices/:id/collection",
  "POST /api/invoices/:id/collection/actions",
  "POST /api/invoices/:id/collection/forwards",
  "POST /api/invoices/:id/collection/possible-payments",
  "POST /api/invoices/:id/customer-loss",
  "POST /api/invoices/:id/digital-mailbox/send",
  "POST /api/invoices/:id/link-to-voucher",
  "POST /api/invoices/:id/mark-paid",
  "POST /api/invoices/:id/peppol",
  "POST /api/invoices/:id/peppol/send",
  "POST /api/invoices/:id/refresh-exchange-rate",
  "POST /api/invoices/:id/resend",
  "POST /api/invoices/:id/send-payment-confirmation",
  "POST /api/invoices/:id/uncredit",
  "POST /api/invoices/:id/underlag",
  "POST /api/invoices/autogiro/debit-files",
  "POST /api/invoices/autogiro/debit-files/:id/withdraw",
  "POST /api/invoices/autogiro/mandates",
  "POST /api/invoices/autogiro/mandates/:id/cancel",
  "POST /api/invoices/autogiro/reports",
  "POST /api/invoices/autogiro/settle",
  "POST /api/invoices/bulk-book",
  "POST /api/invoices/late-payment-interest/invoices",
  "POST /api/invoices/recurring",
  "POST /api/invoices/recurring/:id/run",
  "POST /api/invoices/self-billed",
  "POST /api/parties/:id/setoffs",
  "POST /api/reminders/send",
  "POST /api/rot-rut/beslut/import",
  "POST /api/rot-rut/payout-file",
  "POST /api/rot-rut/payout-requests/:id/link-voucher",
  "POST /api/rot-rut/payout-requests/:id/reclaim",
  "POST /api/sales-orders/:id/deliver",
  "POST /api/webshop-orders/:id/create-invoice",
  "PUT /api/invoices/autogiro/settings",
)
"""The invoicer role is a route allowlist (INVOICER_ROUTES), narrower than the invoicing permission its preset holds:
these invoicing routes are refused to it today and stay refused by the allowlist, which with_route_context keeps
applying beside the permission."""

VIEWER_PASSES_UNGATED_ROUTE: tuple[str, ...] = ()
"""Dashboard write routes that check no role today (with_route_context without require_write), so a viewer reaches the
handler. The permission is the rule the door enforces from W2b on, as W0 already did for the Arkiv revert and finding
routes (require_write). Empty since W0b gated the last two (document extraction fields, party aliases)."""

EXTENSION_ROUTE_WITHOUT_ROLE_GATE: tuple[str, ...] = ()
"""Extension routes the dispatcher declares no role gate for and whose handler checks none, so a viewer reaches the
handler. The permission is the rule the door enforces from W2b on; whether the database refused the viewer's write
before depends on each table's RLS (current_user_can_write) and on whether the effect lands outside the database at all.
Empty since W0b: the dispatcher refuses viewers on every write method unless the route declares viewerMay."""

OWNER_ONLY: tuple[str, ...] = (
  "POST /api/billing/payment-packs",
  "POST /api/company/:id/delete",
  "POST /api/company/:id/migration-reset",
  "PATCH /api/company/members/:id",
)
"""Owner-only today; no preset tells the owner from an admin, who holds every permission."""

OWN_AGENT_KEYS: tuple[str, ...] = (
  "DELETE /api/settings/api-keys/:id",
  "PATCH /api/settings/api-keys/:id",
)
"""Managing one's own agent keys: require_write today and outside the invoicer allowlist, though viewer and invoicer
both connect agents on the consent page (cap_scopes_for_role caps the scopes). agents.connect lets them pause, narrow
or revoke what they connected; a colleague's key still needs an owner or admin in the handler."""

VIEWER_ATTESTS_BY_POLICY: tuple[str, ...] = (
  "POST /api/supplier-invoices/:id/approve",
  "POST /api/supplier-invoices/:id/reject",
  "POST /api/supplier-invoices/attest-policy/substitutes",
  "DELETE /api/supplier-invoices/attest-policy/substitutes/:id",
)
"""Attest (Attestera, Neka) of a supplier invoice: a viewer whom the company's attest policy names attests the invoices
it governs (crm#1569), so these routes check no role and the attest service and the database decide (deciderRefusal,
supplier_invoice_attest_ruling). The viewer's preset holds no write, and no preset can say "only where the policy
names you": when the door enforces permissions, these stay the service's. The same holds for naming one's own
substitute while away (#192): any member, a viewer attester too, for themselves; an owner or admin for anyone (the
attest service and the RLS policies of company_attest_substitutes)."""

type PresetException = Literal[
  "INVOICER_OUTSIDE_ALLOWLIST",
  "VIEWER_PASSES_UNGATED_ROUTE",
  "EXTENSION_ROUTE_WITHOUT_ROLE_GATE",
  "OWNER_ONLY",
  "OWN_AGENT_KEYS",
  "VIEWER_ATTESTS_BY_POLICY",
]


@dataclass(frozen=True, slots=True)
class PresetExceptionList:
  id: PresetException
  routes: tuple[str, ...]
  roles: tuple[CompanyRole, ...]


# In the TS's order: preset_exception_for answers the first list that matches.
PRESET_EXCEPTIONS: tuple[PresetExceptionList, ...] = (
  PresetExceptionList("INVOICER_OUTSIDE_ALLOWLIST", INVOICER_OUTSIDE_ALLOWLIST, ("invoicer",)),
  PresetExceptionList("VIEWER_PASSES_UNGATED_ROUTE", VIEWER_PASSES_UNGATED_ROUTE, ("viewer",)),
  PresetExceptionList("EXTENSION_ROUTE_WITHOUT_ROLE_GATE", EXTENSION_ROUTE_WITHOUT_ROLE_GATE, ("viewer",)),
  PresetExceptionList("OWNER_ONLY", OWNER_ONLY, ("admin",)),
  PresetExceptionList("VIEWER_ATTESTS_BY_POLICY", VIEWER_ATTESTS_BY_POLICY, ("viewer",)),
  PresetExceptionList("OWN_AGENT_KEYS", OWN_AGENT_KEYS, ("viewer", "invoicer")),
)


def _route_key_matches(key: str, method: str, segments: list[str]) -> bool:
  """Does a route key ('POST /api/x/:id') match a concrete request? A :param matches any one segment."""
  space = key.find(" ")
  if key[:space] != method:
    return False
  pattern = [s for s in key[space + 1 :].split("/") if s]
  if len(pattern) != len(segments):
    return False
  return all(want.startswith(":") or want == segments[i] for i, want in enumerate(pattern))


def preset_exception_for(method: str, pathname: str, role: str) -> PresetException | None:
  """The documented exception a request falls under for the role, or None. Takes the concrete method and path; a route
  key's :param matches any one segment."""
  upper = method.upper()
  segments = [s for s in pathname.split("/") if s]
  for exception in PRESET_EXCEPTIONS:
    if role not in exception.roles:
      continue
    if any(_route_key_matches(key, upper, segments) for key in exception.routes):
      return exception.id
  return None
