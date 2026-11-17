"""Closing services. Stubs for the parts other modules need before closing is ported (PLAN 4.10)."""

from typing import Any

from api.common.port_stub import PortStub

# src/lib/bokslut/assets/asset-service.ts:DEFAULT_ACCOUNTS_BY_CATEGORY (value stub, RULINGS 2026-11-15 ruling 1:
# copied verbatim for bookkeeping.api.03's template-accounts-exist check, pinned by
# tests/parity/bookkeeping/test_parity_owner_values.py). The default asset / accumulated-depreciation / expense
# accounts per asset category.
DEFAULT_ACCOUNTS_BY_CATEGORY: dict[str, dict[str, str]] = {
  "immaterial": {"asset": "1010", "accumulated": "1019", "expense": "7810"},
  "building": {"asset": "1110", "accumulated": "1119", "expense": "7821"},
  "land_improvement": {"asset": "1150", "accumulated": "1159", "expense": "7824"},
  "machinery": {"asset": "1210", "accumulated": "1219", "expense": "7831"},
  "equipment": {"asset": "1220", "accumulated": "1229", "expense": "7832"},
  "vehicle": {"asset": "1226", "accumulated": "1229", "expense": "7832"},
  "computer": {"asset": "1224", "accumulated": "1229", "expense": "7832"},
  "other_tangible": {"asset": "1290", "accumulated": "1299", "expense": "7839"},
}


def run_preflight_checks(input_: Any, today_iso: str | None = None) -> Any:
  """The årsredovisning iXBRL preflight: `{ok, issues, errors, ...}` with each issue's `code` and `severity`."""
  raise PortStub("src/lib/bokslut/ixbrl/validate/rules.ts:runPreflightChecks")


def round_ore(x: Any) -> Any:
  """lib/bokslut/rounding.ts: the deprecated re-export of lib/money roundOre (with ORE_TOLERANCE)."""
  raise PortStub("src/lib/bokslut/rounding.ts:roundOre")


def calculate_egenavgifter(input_: dict[str, Any]) -> dict[str, Any]:
  """The enskild firma schablonavdrag for egenavgifter (NE R43): `{ne_ruta, amount, computation}`. `input_` keys are
  the TS EgenavgifterInput's in snake_case (surplus_before_egenavgifter, prior_year_schablonavdrag, ...)."""
  raise PortStub("src/lib/bokslut/enskild-firma/egenavgifter-calculator.ts:calculateEgenavgifter")


def propose_avsattning(input_: dict[str, Any]) -> dict[str, Any] | None:
  """The proposed periodiseringsfond avsättning (`{amount, computation, ...}`) or None. `input_` keys are the TS
  PfondAvsattningInput's in snake_case (skattemassigt_resultat_before_avsattning, desired_amount, ...)."""
  raise PortStub("src/lib/bokslut/reserves/periodiseringsfond-service.ts:proposeAvsattning")


async def calculate_bolagsskatt(session: Any, company_id: str, fiscal_period_id: str, input_: dict[str, Any] | None = None) -> dict[str, Any] | None:
  """The proposed bolagsskatt disposition (`{amount, computation, lines}`) or None. `input_` keys are the TS
  BolagsskattInput's in snake_case (result_before_tax_override, manual_adjustments, ...)."""
  raise PortStub("src/lib/bokslut/tax-provision/bolagsskatt-calculator.ts:calculateBolagsskatt")


# ── Stubs for bookkeeping.api.01 (the year-end routes under /bookkeeping/fiscal-periods/{id}) ─────────────────
# Each carries the TS signature; `ctx` is an operations context (session, company_id, user_id, log) and an outcome
# has OperationOutcome's shape (ok, data, dry_run, preview, code, details, error, message_sv).

_AR = "src/lib/bokslut/arsredovisning/"


async def build_canonical_annual_report(session: Any, company_id: Any, fiscal_period_id: str, *, stage: str, include_ixbrl: bool) -> Any:
  """model.ts buildCanonicalAnnualReport: {report, profile, disclosures, eligibility, validation, entity_type}. Raises
  'Fiscal period not found' for a missing or foreign period."""
  raise PortStub(_AR + "model.ts:buildCanonicalAnnualReport")


def get_annual_report_capabilities(entity_type: Any, accounting_framework: Any, eligibility: Any) -> Any:
  """capabilities.ts getAnnualReportCapabilities."""
  raise PortStub(_AR + "capabilities.ts:getAnnualReportCapabilities")


def compliance_response_data(model: Any) -> Any:
  """workflow-service.ts complianceResponseData: the compliance GET body's `data`."""
  raise PortStub(_AR + "workflow-service.ts:complianceResponseData")


def compliance_update_schema() -> Any:
  """workflow-schemas.ts ComplianceUpdateSchema (the PATCH body)."""
  raise PortStub(_AR + "workflow-schemas.ts:ComplianceUpdateSchema")


def narrative_update_schema() -> Any:
  """workflow-schemas.ts NarrativeUpdateSchema (the narrative POST body)."""
  raise PortStub(_AR + "workflow-schemas.ts:NarrativeUpdateSchema")


def signature_transition_schema() -> Any:
  """workflow-schemas.ts SignatureTransitionSchema (the signature PATCH body)."""
  raise PortStub(_AR + "workflow-schemas.ts:SignatureTransitionSchema")


def signatory_create_schema() -> Any:
  """workflow-schemas.ts SignatoryCreateSchema (the signatures POST body)."""
  raise PortStub(_AR + "workflow-schemas.ts:SignatoryCreateSchema")


def version_create_schema() -> Any:
  """workflow-schemas.ts VersionCreateSchema (the versions POST body)."""
  raise PortStub(_AR + "workflow-schemas.ts:VersionCreateSchema")


async def update_arsredovisning_compliance(ctx: Any, fiscal_period_id: str, body: Any, *, dry_run: bool = False) -> Any:
  raise PortStub(_AR + "workflow-service.ts:updateArsredovisningCompliance")


async def update_arsredovisning_narrative(ctx: Any, fiscal_period_id: str, body: Any, *, dry_run: bool = False) -> Any:
  raise PortStub(_AR + "workflow-service.ts:updateArsredovisningNarrative")


async def record_arsredovisning_signature(ctx: Any, fiscal_period_id: str, signature_id: str, body: Any, *, dry_run: bool = False) -> Any:
  raise PortStub(_AR + "workflow-service.ts:recordArsredovisningSignature")


async def remove_arsredovisning_signatory(ctx: Any, fiscal_period_id: str, signature_id: str, *, dry_run: bool = False) -> Any:
  raise PortStub(_AR + "workflow-service.ts:removeArsredovisningSignatory")


async def add_arsredovisning_signatory(ctx: Any, fiscal_period_id: str, body: Any, *, dry_run: bool = False) -> Any:
  raise PortStub(_AR + "workflow-service.ts:addArsredovisningSignatory")


async def create_arsredovisning_version(ctx: Any, fiscal_period_id: str, body: Any, *, dry_run: bool = False) -> Any:
  """Success data is the frozen version (the route answers 201)."""
  raise PortStub(_AR + "workflow-service.ts:createArsredovisningVersion")


async def get_arsredovisning_ixbrl_file(ctx: Any, input_: dict[str, Any], *, lease_live_read: bool = True) -> Any:
  """file-service.ts getArsredovisningIxbrlFile: outcome whose data is {bytes, contentType, filename, warningCount,
  versionId?}. `input_`: fiscal_period_id, version_id?, proposed_dividend?."""
  raise PortStub(_AR + "file-service.ts:getArsredovisningIxbrlFile")


async def validate_arsredovisning_ixbrl(ctx: Any, input_: dict[str, Any]) -> Any:
  raise PortStub(_AR + "file-service.ts:validateArsredovisningIxbrl")


async def get_arsredovisning_pdf_file(ctx: Any, input_: dict[str, Any], *, lease_live_read: bool = True) -> Any:
  """file-service.ts getArsredovisningPdfFile: outcome whose data is {bytes, contentType, filename, versionId?}."""
  raise PortStub(_AR + "file-service.ts:getArsredovisningPdfFile")


async def get_narrative(session: Any, company_id: Any, fiscal_period_id: str) -> Any:
  raise PortStub(_AR + "narrative-service.ts:getNarrative")


async def list_signature_requests(session: Any, company_id: Any, fiscal_period_id: str) -> Any:
  raise PortStub(_AR + "signature-service.ts:listSignatureRequests")


async def list_annual_report_versions(session: Any, company_id: Any, fiscal_period_id: str) -> Any:
  raise PortStub(_AR + "version-service.ts:listAnnualReportVersions")


class BokslutChecklistError(Exception):
  """checklist.ts BokslutChecklistError: a refused checklist write with its code (UNKNOWN_ITEM | INVALID_STATE |
  NOTE_TOO_LONG). The class body is the TS's (a value the route dispatches on, RULINGS 2026-11-15 ruling 1)."""

  name = "BokslutChecklistError"

  def __init__(self, message: str, code: str) -> None:
    super().__init__(message)
    self.code = code


async def build_bokslut_checklist(session: Any, company_id: Any, user_id: Any, fiscal_period_id: str, *, readiness: Any = ...) -> Any:
  """checklist.ts buildBokslutChecklist: the merged checklist, None for a period outside the company. `readiness=None`
  skips the readiness read (the PATCH ownership check)."""
  raise PortStub("src/lib/bokslut/checklist.ts:buildBokslutChecklist")


async def set_checklist_item(session: Any, company_id: Any, user_id: Any, fiscal_period_id: str, input_: dict[str, Any]) -> Any:
  raise PortStub("src/lib/bokslut/checklist.ts:setChecklistItem")


async def build_bokslut_readiness_report(session: Any, company_id: Any, user_id: Any, fiscal_period_id: str) -> Any:
  raise PortStub("src/lib/bokslut/readiness-aggregator.ts:buildBokslutReadinessReport")


class TaxDepreciationValidationError(Exception):
  """tax-depreciation-service.ts TaxDepreciationValidationError (an empty Error subclass; the TS body)."""


class TaxDepreciationPeriodLockedError(Exception):
  """tax-depreciation-service.ts TaxDepreciationPeriodLockedError (an empty Error subclass; the TS body)."""


async def propose_annual_postings(session: Any, company_id: Any, fiscal_period_id: str) -> dict[str, Any]:
  raise PortStub("src/lib/bokslut/assets/depreciation-engine.ts:proposeAnnualPostings")


async def commit_annual_postings(session: Any, company_id: Any, user_id: Any, fiscal_period_id: str, *, asset_ids: list[str] | None = None) -> Any:
  raise PortStub("src/lib/bokslut/assets/depreciation-engine.ts:commitAnnualPostings")


async def load_tax_depreciation_view(session: Any, company_id: Any, fiscal_period_id: str) -> Any:
  raise PortStub("src/lib/bokslut/assets/tax-depreciation-service.ts:loadTaxDepreciationView")


async def preview_tax_depreciation_election(session: Any, company_id: Any, fiscal_period_id: str, election: dict[str, Any]) -> Any:
  """`election`: method, selected_rule, opening_tax_value."""
  raise PortStub("src/lib/bokslut/assets/tax-depreciation-service.ts:previewTaxDepreciationElection")


async def save_tax_depreciation_election(session: Any, company_id: Any, user_id: Any, fiscal_period_id: str, election: dict[str, Any]) -> Any:
  """`election`: method, selected_rule, opening_tax_value, elected_deduction, book_conformity_confirmed."""
  raise PortStub("src/lib/bokslut/assets/tax-depreciation-service.ts:saveTaxDepreciationElection")


_ACCRUALS = "src/lib/bokslut/accruals/accrual-detector.ts:"


async def build_accruals_proposal(session: Any, company_id: Any, fiscal_period_id: str) -> dict[str, Any]:
  raise PortStub(_ACCRUALS + "buildAccrualsProposal")


async def detect_periodisering(session: Any, company_id: Any, fiscal_period_id: str, *, entity_type: Any) -> list[Any]:
  raise PortStub("src/lib/bokslut/accruals/auto-detect.ts:detectPeriodisering")


async def propose_vacation_liability_change(session: Any, company_id: Any, fiscal_period_id: str, *, closing_date: str) -> Any:
  """An AccrualProposal {label, lines, reverses_on, ...} or None."""
  raise PortStub(_ACCRUALS + "proposeVacationLiabilityChange")


def propose_audit_fee(input_: dict[str, Any]) -> Any:
  """input: amount, closing_date, liability_account."""
  raise PortStub(_ACCRUALS + "proposeAuditFee")


def propose_manual_prepaid(input_: dict[str, Any]) -> Any:
  """input: amount, expense_account, prepaid_account, description, closing_date."""
  raise PortStub(_ACCRUALS + "proposeManualPrepaid")


def propose_manual_accrued(input_: dict[str, Any]) -> Any:
  """input: amount, expense_account, accrued_account, description, closing_date."""
  raise PortStub(_ACCRUALS + "proposeManualAccrued")


def propose_revenue_deferral(input_: dict[str, Any]) -> Any:
  """input: amount, revenue_account, deferred_account, description, closing_date."""
  raise PortStub(_ACCRUALS + "proposeRevenueDeferral")


def propose_accrued_interest(input_: dict[str, Any]) -> Any:
  """input: amount, expense_account, accrued_account, description, closing_date."""
  raise PortStub(_ACCRUALS + "proposeAccruedInterest")


def propose_accrued_utility(input_: dict[str, Any]) -> Any:
  """input: amount, expense_account, accrued_account, description, closing_date."""
  raise PortStub(_ACCRUALS + "proposeAccruedUtility")


async def build_dispositions_proposal(session: Any, company_id: Any, fiscal_period_id: str) -> Any:
  raise PortStub("src/lib/bokslut/dispositions-proposal-builder.ts:buildDispositionsProposal")


async def load_tax_adjustment_snapshot(session: Any, company_id: Any, fiscal_period_id: str) -> dict[str, Any]:
  """{items, nonDeductibleExpenses, nonTaxableIncome, deficitCarryforward} (amounts as Decimal)."""
  raise PortStub("src/lib/bokslut/tax-provision/tax-adjustment-service.ts:loadTaxAdjustmentSnapshot")


async def save_tax_adjustments(session: Any, company_id: Any, fiscal_period_id: str, user_id: Any, input_: dict[str, Any]) -> None:
  """Raises with 'locked for tax adjustments' when the period no longer takes them."""
  raise PortStub("src/lib/bokslut/tax-provision/tax-adjustment-service.ts:saveTaxAdjustments")


async def get_booked_bolagsskatt(session: Any, company_id: Any, fiscal_period_id: str) -> Any:
  raise PortStub("src/lib/bokslut/tax-provision/bolagsskatt-calculator.ts:getBookedBolagsskatt")


async def sum_posted_year_end_dispositions(session: Any, company_id: Any, fiscal_period_id: str) -> dict[str, Any]:
  """{total, slpPortion, taxProvisionPortion}: the signed effect of the posted year_end dispositions."""
  raise PortStub("src/lib/bokslut/tax-provision/bolagsskatt-calculator.ts:sumPostedYearEndDispositions")


async def calculate_sarskild_loneskatt(session: Any, company_id: Any, fiscal_period_id: str, input_: dict[str, Any]) -> Any:
  raise PortStub("src/lib/bokslut/tax-provision/sarskild-loneskatt-calculator.ts:calculateSarskildLoneskatt")


_FOND = "src/lib/bokslut/reserves/periodiseringsfond-service.ts:"


def get_periodiseringsfond_cohort_account(fiscal_year: int) -> str:
  raise PortStub(_FOND + "getPeriodiseringsfondCohortAccount")


async def list_existing_periodiseringsfonder(
  session: Any, company_id: Any, period_end: str, period_start: str, opening_balance_entry_id: str | None
) -> list[dict[str, Any]]:
  """[{account_number, balance, opening_balance, ...}] per cohort."""
  raise PortStub(_FOND + "listExistingPeriodiseringsfonder")


def propose_ateforing(existing: list[dict[str, Any]], input_: dict[str, Any]) -> dict[str, Any]:
  """{proposals: [ProposedDisposition]}; input: returns, schablonintakt_rate."""
  raise PortStub(_FOND + "proposeAteforing")


def resolve_schablonintakt_rate(fiscal_year: int, existing: list[dict[str, Any]], override: Any = None) -> Any:
  """The schablonintäkt rate (IL 30 kap 6a §); raises a typed Swedish error for a missing SLR year."""
  raise PortStub(_FOND + "resolveSchablonintaktRate")


def propose_overavskrivningar(input_: dict[str, Any]) -> Any:
  raise PortStub("src/lib/bokslut/reserves/overavskrivningar-service.ts:proposeOveravskrivningar")


async def calculate_overavskrivningar(input_: dict[str, Any]) -> dict[str, Any]:
  """{status, proposal, warning, currentReserve, ...}; input: session, company_id, fiscal_period."""
  raise PortStub("src/lib/bokslut/reserves/overavskrivningar-calculator.ts:calculateOveravskrivningar")


class SchablonintaktRateNotConfiguredError(Exception):
  """periodiseringsfond-service.ts SchablonintaktRateNotConfiguredError: the closing year has no SLR in the table.
  Carries the registry code, so the error envelope answers its Swedish message. The class body is the TS's (a value
  the year-end routes surface, RULINGS 2026-11-15 ruling 1)."""

  code = "SCHABLONINTAKT_RATE_NOT_CONFIGURED"
  name = "SchablonintaktRateNotConfiguredError"

  def __init__(self, fiscal_year: int) -> None:
    super().__init__(
      f"Schablonintäkt rate for fiscal year {fiscal_year} is not configured. "
      + "Add the SLR (30 Nov of the preceding year, floor 0.5 %) to "
      + "SCHABLONINTAKT_RATE_BY_CLOSING_YEAR in periodiseringsfond-service.ts."
    )
    self.fiscal_year = fiscal_year


async def compute_object_closing_balances(session: Any, company_id: Any, fiscal_period_id: Any, dim_nos: list[str]) -> list[dict[str, Any]]:
  """The `compute_object_closing_balances(p_company_id, p_fiscal_period_id, p_dim_nos)` RPC (db_objects: closing,
  python_service): the closed year's closing balance per (balance-sheet account, bag projected onto `dim_nos`), rows
  {account_number, dimensions, net}. Raises on a database error."""
  raise PortStub("function:compute_object_closing_balances")


async def result_closing_entry_ids(session: Any, company_id: Any, fiscal_period_id: Any) -> list[Any]:
  """The `result_closing_entry_ids(p_company_id, p_fiscal_period_id)` RPC (db_objects: closing, python_service;
  migration 20260924202408, SQL STABLE SECURITY INVOKER): the ids (uuid, ordered) of the period's posted entries that
  moved its result into equity. That is fiscal_periods.closing_entry_id while posted, plus every other posted,
  non-storno entry dated on period_end whose lines are all on result accounts (3-8) or on 2099/2019/2069, with at least
  one line on each. A signed-in non-member of the company gets an empty list. bookkeeping's
  get_trial_balance_aggregates drops this set in 'exclude-final'."""
  raise PortStub("function:result_closing_entry_ids")
