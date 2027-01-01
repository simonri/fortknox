"""Grants (port of src/lib/grants/types.ts): dated company rules that let an agent book a known counterparty's bank lines, or a known
supplier's invoices from the inbox, without waiting for a person, within limits, reviewed after.

A grant is a versioned rule (company_grants): the operation it covers, the counterparty, the booking pattern the company approved, the
limits (SEK per posting, optionally per month), who may use it, and who accepted it when. It is created only by an approved create_grant
operation and revoked only by an approved revoke_grant, so each change has a receipt, an audit row and a dated line in
behandlingshistorik (BFNAR 2013:2 p. 9.16). The refusal reasons come with the grant door (agent.api.17).
"""

import re
from dataclasses import dataclass
from typing import Annotated, Final, Literal

from pydantic import ConfigDict, Field, RootModel

from api.common.zod import OMIT, RefineCtx, ZInt, ZMoney, ZodModel, ZString, gt, gte, lte, max_len, min_len, refine, regex, uuid, zod_refine

GRANT_OPERATION_TYPES: Final = ("categorize_transaction", "create_supplier_invoice_from_inbox")
"""The operations a grant can cover today."""

SUPPLIER_INVOICE_GRANT_OPERATION: Final = "create_supplier_invoice_from_inbox"

GRANT_POLICY_REVISION: Final = 1
"""Bump when the rule a grant decision is made under changes on purpose (the claim gate's checks)."""

_GRANT_POLICY = re.compile(r"grant\.[0-9]+;grant_id=([0-9a-f-]{36});grant_version=([0-9]+)", re.IGNORECASE | re.ASCII)


@dataclass(frozen=True, slots=True)
class GrantPolicyVersion:
  grant_id: str
  grant_version: int


def grant_policy_version(grant: GrantPolicyVersion) -> str:
  """grantPolicyVersion: the receipt's policy_version for a posting a grant let through."""
  return f"grant.{GRANT_POLICY_REVISION};grant_id={grant.grant_id};grant_version={grant.grant_version}"


def parse_grant_policy_version(policy: str | None) -> GrantPolicyVersion | None:
  """parseGrantPolicyVersion: the grant a receipt's policy_version names, None for any other policy."""
  match = _GRANT_POLICY.fullmatch(policy or "")
  return GrantPolicyVersion(match[1].lower(), int(match[2])) if match else None


class _Strict(ZodModel):
  model_config = ConfigDict(extra="forbid")


type _Account = Annotated[ZString, regex(r"^\d{4}$")]
type _Uuid = Annotated[ZString, uuid()]


class _AnyCredential(_Strict):
  kind: Literal["any"]


class _ApiKeyCredential(_Strict):
  kind: Literal["api_key"]
  api_key_id: _Uuid


class _ServiceAccountCredential(_Strict):
  kind: Literal["service_account"]
  service_account_id: _Uuid


type GrantCredential = Annotated[_AnyCredential | _ApiKeyCredential | _ServiceAccountCredential, Field(discriminator="kind")]
"""Who may use a grant."""


class GrantPatternSchema(_Strict):
  """The booking pattern a grant permits: exactly this, nothing near it."""

  direction: Literal["out", "in"]
  category: Annotated[ZString, regex(r"^(expense|income)_[a-z_]+$"), refine(lambda c: c != "expense_representation", "representation is never granted")]
  vat_treatment: Annotated[ZString, regex(r"^[a-z0-9_]{1,40}$")] | None
  reverse_charge_kind: Annotated[ZString, regex(r"^[a-z_]{1,40}$")] | None
  account_number: _Account
  line_accounts: Annotated[list[_Account], min_len(2), max_len(8)]

  @zod_refine
  def _books_its_account(self) -> None:
    ctx = RefineCtx()
    if self.account_number not in self.line_accounts:
      ctx.add("line_accounts must include account_number")
    ctx.done()


SUPPLIER_INVOICE_VAT_TREATMENTS: Final = ("standard_25", "reduced_12", "reduced_6", "reverse_charge", "export", "exempt")
SUPPLIER_REVERSE_CHARGE_KINDS: Final = ("eu_services", "non_eu_services", "domestic_services")
GRANT_ITEM_LINE: Final = r"^(\d{4}):(0|6|12|25)$"
"""One invoice line's booking: '<account>:<VAT %>', e.g. '6212:25'."""


class SupplierInvoiceGrantPatternSchema(_Strict):
  """The booking pattern a supplier-invoice grant permits. Which accounts a line may use, and that the verifikat credits the supplier debt,
  are create_company_grant's to decide."""

  vat_treatment: Literal["standard_25", "reduced_12", "reduced_6", "reverse_charge", "export", "exempt"]
  reverse_charge_kind: Literal["eu_services", "non_eu_services", "domestic_services"] | None
  item_lines: Annotated[list[Annotated[ZString, regex(GRANT_ITEM_LINE)]], min_len(1), max_len(12)]
  line_accounts: Annotated[list[_Account], min_len(2), max_len(16)]

  @zod_refine
  def _agrees_with_itself(self) -> None:
    ctx = RefineCtx()
    if (self.reverse_charge_kind is not None) != (self.vat_treatment == "reverse_charge"):
      ctx.add("a reverse-charge kind exactly under reverse charge", ["reverse_charge_kind"])
    if not all(line.split(":")[0] in self.line_accounts for line in self.item_lines):
      ctx.add("line_accounts must include every line account", ["line_accounts"])
    ctx.done()


class _GrantEvidence(ZodModel):
  booking_count: Annotated[ZInt, gte(0)] = OMIT
  max_amount_sek: Annotated[ZMoney, gte(0)] | None = OMIT
  last_booked: ZString | None = OMIT


class _GrantLimits(_Strict):
  amount_limit_sek: Annotated[ZMoney, gt(0), lte(10_000_000)]
  monthly_limit_sek: Annotated[ZMoney, gt(0), lte(100_000_000)] | None = None
  credential: GrantCredential
  evidence: _GrantEvidence = OMIT
  # suggestion: the grant-suggestion detector proposed it.
  source: Literal["suggestion"] = OMIT
  # Set by stage_company_suggestion on every suggestion.
  suggestion_key: ZString = OMIT

  @zod_refine
  def _monthly_at_least_the_limit(self) -> None:
    ctx = RefineCtx()
    if self.monthly_limit_sek is not None and self.monthly_limit_sek < self.amount_limit_sek:
      ctx.add("monthly_limit_sek must be at least amount_limit_sek", ["monthly_limit_sek"])
    ctx.done()


class CategorizeGrantParamsSchema(_GrantLimits):
  """create_grant for a bank line booked by category."""

  operation_type: Literal["categorize_transaction"]
  counterparty_key: Annotated[ZString, min_len(2), max_len(200)]
  counterparty_label: Annotated[ZString, min_len(1), max_len(200)]
  pattern: GrantPatternSchema


class SupplierInvoiceGrantParamsSchema(_GrantLimits):
  """create_grant for a known supplier's invoices from the inbox."""

  operation_type: Literal["create_supplier_invoice_from_inbox"]
  supplier_id: _Uuid
  counterparty_label: Annotated[ZString, min_len(1), max_len(200)]
  pattern: SupplierInvoiceGrantPatternSchema


class CreateGrantParamsSchema(RootModel[Annotated[CategorizeGrantParamsSchema | SupplierInvoiceGrantParamsSchema, Field(discriminator="operation_type")]]):
  """pending_operations.params of create_grant: one of the two shapes, by operation_type."""


class RevokeGrantParamsSchema(_Strict):
  """pending_operations.params of revoke_grant."""

  grant_id: _Uuid
  # The rule as the person saw it when they asked to revoke it (for the approval card).
  counterparty_label: Annotated[ZString, max_len(200)] = OMIT
