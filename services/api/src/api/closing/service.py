"""Closing services. Stubs for the parts other modules need before closing is ported (PLAN 4.10)."""

from decimal import Decimal
from typing import Annotated, Any, Literal

from api.common.api_schemas.enums import K3ComponentSchema
from api.common.invariants.account_number import ACCOUNT_NUMBER_RE
from api.common.invariants.iso_date import ISO_DATE_RE
from api.common.port_stub import PortStub
from api.common.zod import OMIT, RefineCtx, ZBool, ZInt, ZMoney, ZNumber, ZodModel, ZString, gt, gte, lte, max_len, min_len, regex, trim, uuid, zod_refine

# src/lib/bokslut/assets/asset-service.ts:DEFAULT_ACCOUNTS_BY_CATEGORY (value stub, RULINGS 2026-11-15 ruling 1:
# copied verbatim for bookkeeping.api.03's template-accounts-exist check, pinned by
# tests/parity/bookkeeping/test_parity_owner_values.py). The default asset / accumulated-depreciation / expense
# accounts per asset category.
DEFAULT_ACCOUNTS_BY_CATEGORY: dict[str, dict[str, str]] = {
  "immaterial": {"asset": "1090", "accumulated": "1099", "expense": "7810"},
  "building": {"asset": "1110", "accumulated": "1119", "expense": "7821"},
  "land": {"asset": "1130", "accumulated": "1118", "expense": "7820"},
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


async def build_bokslut_checklist(session: Any, company_id: Any, user_id: Any, fiscal_period_id: str, *, readiness: Any = ..., accounts: Any = None) -> Any:
  """checklist.ts buildBokslutChecklist: the merged checklist, None for a period outside the company. `readiness=None`
  skips the readiness read (the PATCH ownership check). `accounts`: the reconciliation accounts when the caller has listed
  them, for the items the checklist answers itself."""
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


async def build_accruals_proposal(session: Any, company_id: Any, fiscal_period_id: str, *, employee_detail: bool = False) -> dict[str, Any]:
  """`employee_detail` is the TS's `options.employeeDetail`: the per-employee days x day value on the card."""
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


async def bolagsskatt_on_ledger(session: Any, company_id: Any, fiscal_period_id: str) -> Any:
  """Bolagsskatt on the ledger as it stands, no proposal pending (a number of kronor; 0 when nothing to book)."""
  raise PortStub("src/lib/bokslut/dispositions-proposal-builder.ts:bolagsskattOnLedger")


_BUILDER = "src/lib/bokslut/dispositions-proposal-builder.ts:"


async def load_disposition_state(session: Any, company_id: Any, period: dict[str, Any], form: Any = None) -> dict[str, Any]:
  """DispositionState of the period `{id, period_start, period_end, opening_balance_entry_id}`: fiscalPeriodId,
  fiscalYear, result {beforeDispositions, beforeTax}, taxAdjustments, bookedTax, existingFonder, buildingTaxAdjustment,
  periodStart, taxYears."""
  raise PortStub(_BUILDER + "loadDispositionState")


def fond_uppraekning(state: dict[str, Any], pending_returns: dict[str, Any] | None = None) -> dict[str, Any]:
  """INK2S 4.6d on the fonder as booked plus the pending återföringar: `{amount, reversed, rows, warnings}`."""
  raise PortStub(_BUILDER + "fondUppraekning")


def ateforing_dispositions(state: dict[str, Any], options: dict[str, Any] | None = None) -> dict[str, Any]:
  """The återföringar and the schablonintäkt (options: returns, schablonintaktRate): proposeAteforing's result
  (proposals, schablonintaktAmount, ...) plus `uppraekning`."""
  raise PortStub(_BUILDER + "ateforingDispositions")


def avsattning_disposition(state: dict[str, Any], options: dict[str, Any]) -> dict[str, Any] | None:
  """The avsättning to periodiseringsfond (options: pendingResultEffect, schablonintaktAmount, uppraekningAmount,
  desiredAmount), or None when this year's avsättning is already booked."""
  raise PortStub(_BUILDER + "avsattningDisposition")


def bolagsskatt_disposition(state: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
  """Bolagsskatt on the result after every disposition (options: pendingResultEffect, schablonintaktAmount,
  uppraekningAmount): a ProposedDisposition with its `computation`."""
  raise PortStub(_BUILDER + "bolagsskattDisposition")


_DEFERRED_TAX = "src/lib/bokslut/tax-provision/deferred-tax-service.ts:"


def closing_deficit_of(bolagsskatt: dict[str, Any] | None) -> Any:
  """The closing underskott of a bolagsskatt computation (its negative taxableResult), 0 when there is none."""
  raise PortStub(_DEFERRED_TAX + "closingDeficitOf")


async def post_deferred_tax(session: Any, company_id: Any, user_id: Any, period: dict[str, Any], options: dict[str, Any]) -> Any:
  """Post the K3 kap. 29 uppskjuten skatt (options: closingDeficit) through commit_deferred_tax: the journal entry,
  or None when there is nothing to book."""
  raise PortStub(_DEFERRED_TAX + "postDeferredTax")


async def build_development_fund_proposal(session: Any, company_id: Any, fiscal_period_id: str, form: Any) -> dict[str, Any] | None:
  """Fond för utvecklingsutgifter (K3): `{proposal, ...}` or None."""
  raise PortStub("src/lib/bokslut/development-fund.ts:buildDevelopmentFundProposal")


# src/lib/reports/tax-adjustments.ts MEMBERSHIP_FEE_ACCOUNT, re-exported by tax-adjustment-service.ts (value stub, RULINGS 1).
MEMBERSHIP_FEE_ACCOUNT = "3901"


async def load_tax_adjustment_snapshot(session: Any, company_id: Any, fiscal_period_id: str, entity_type: Any = None) -> dict[str, Any]:
  """{items, nonDeductibleExpenses, nonTaxableIncome, deficitCarryforward} (amounts as Decimal), at f55bc8614 also
  financialWriteDowns and dividends (the parts of the two totals filed on 4.3b and 4.5b) and, where the
  underskottsregister is on, lossRegister {row: {broughtForward, amountBlockReduction, groupBlockReduction, ...} | None,
  overridden}. Each item: {sourceKey, source, adjustmentType, description, accountNumber, amount, included}."""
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


# Statslåneräntan of 30 November the year before the closing calendar year, floored at 0,5 % (IL 30 kap 6a §), keyed by that
# closing year. The table starts at 2020: a 2019 closing can still be a brutet räkenskapsår under the old 72 % factor.
_SCHABLONINTAKT_RATE_BY_CLOSING_YEAR = {
  2020: Decimal("0.005"),
  2021: Decimal("0.005"),
  2022: Decimal("0.005"),
  2023: Decimal("0.0194"),
  2024: Decimal("0.0262"),
  2025: Decimal("0.0196"),
  2026: Decimal("0.0255"),
}


def get_schablonintakt_rate(fiscal_year: int) -> Decimal:
  """periodiseringsfond-service.ts getSchablonintaktRate (closing.api.08), its real body ported ahead by tax.api.01. Fails
  closed for unmapped years: a statutory rate must never be guessed."""
  rate = _SCHABLONINTAKT_RATE_BY_CLOSING_YEAR.get(fiscal_year)
  if rate is None:
    raise SchablonintaktRateNotConfiguredError(fiscal_year)
  return rate


def resolve_schablonintakt_rate(fiscal_year: int, existing: list[dict[str, Any]], override: Any = None) -> Any:
  """periodiseringsfond-service.ts resolveSchablonintaktRate (closing.api.08), its real body ported ahead by reports.api.04. The
  rate only matters when a fond carried a balance at beskattningsårets ingång (IL 30 kap 6a §), so a company without one never
  consults the table and never fails on an unmapped year. With opening fonder a missing year fails closed, unless the caller
  supplied a validated override."""
  if override is not None:
    return override
  if not any(fond["opening_balance"] > 0 for fond in existing):
    return 0
  return get_schablonintakt_rate(fiscal_year)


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


async def year_end_chain_entry_ids(session: Any, company_id: Any, fiscal_period_id: Any) -> list[Any]:
  """The `year_end_chain_entry_ids(p_company_id, p_fiscal_period_id)` RPC (db_objects: closing, python_service;
  migration 20261024140100, plpgsql STABLE): the ids (uuid, ordered, distinct) of the period's posted or reversed
  entries that 'exclude-all-year-end' leaves out. That is every year_end entry, every storno or rättelse of a reversed
  year_end entry (company-wide), and a result_closing_entry_ids entry booked outside the year-end run that books a
  result account outside 8990-8999, kept only when each such account it books is at zero for the year. The dimension
  report RPCs (api.dimensions.cross_report) leave this set out."""
  raise PortStub("function:year_end_chain_entry_ids")


# ── Stubs for assets.api.01 (the asset register routes under /assets) ──────────────────────────────────────────
# The register's request contracts (lib/bokslut/assets/asset-api.ts), its pure rules and its Supabase-bound service
# (asset-service.ts, k3-components.ts, k2-account-guard.ts, opening-depreciation.ts). The schemas, constants and
# error classes are value stubs (RULINGS 2026-11-15 ruling 1), pinned by
# tests/parity/assets/test_parity_asset_values.py; the functions raise PortStub until closing.api.03/04 port them.

_ASSETS = "src/lib/bokslut/assets/"

type AssetCategory = Literal["immaterial", "building", "land", "land_improvement", "machinery", "equipment", "vehicle", "computer", "other_tangible"]
type WritableDepreciationMethod = Literal["linear"]
type AssetAcquisitionType = Literal["purchase", "business_acquisition", "merger", "reclassification"]
type AssetDisposalType = Literal["sale", "scrap", "business_transfer"]
type AssetDisposalVatTreatment = Literal["standard_25", "reverse_charge", "export", "exempt"]

# asset-api.ts ASSET_CATEGORIES, DEPRECIATION_METHODS, ASSET_DISPOSAL_TYPES, ASSET_DISPOSAL_VAT_TREATMENTS.
ASSET_CATEGORIES: tuple[str, ...] = ("immaterial", "building", "land", "land_improvement", "machinery", "equipment", "vehicle", "computer", "other_tangible")
DEPRECIATION_METHODS: tuple[str, ...] = ("linear",)
ASSET_DISPOSAL_TYPES: tuple[str, ...] = ("sale", "scrap", "business_transfer")
ASSET_DISPOSAL_VAT_TREATMENTS: tuple[str, ...] = ("standard_25", "reverse_charge", "export", "exempt")
# acquisition-type.ts ASSET_ACQUISITION_TYPES.
ASSET_ACQUISITION_TYPES: tuple[str, ...] = ("purchase", "business_acquisition", "merger", "reclassification")

# asset-service.ts BAS_RANGES_BY_CATEGORY: the legitimate account span per category, [from, to] inclusive.
BAS_RANGES_BY_CATEGORY: dict[str, dict[str, tuple[str, str]]] = {
  "immaterial": {"asset": ("1010", "1099"), "accumulated": ("1010", "1099"), "expense": ("7810", "7819")},
  "building": {"asset": ("1100", "1199"), "accumulated": ("1100", "1199"), "expense": ("7820", "7829")},
  "land": {"asset": ("1130", "1149"), "accumulated": ("1100", "1199"), "expense": ("7820", "7829")},
  "land_improvement": {"asset": ("1150", "1159"), "accumulated": ("1150", "1159"), "expense": ("7820", "7829")},
  "machinery": {"asset": ("1210", "1219"), "accumulated": ("1210", "1219"), "expense": ("7830", "7839")},
  "equipment": {"asset": ("1220", "1229"), "accumulated": ("1220", "1229"), "expense": ("7830", "7839")},
  "vehicle": {"asset": ("1210", "1269"), "accumulated": ("1210", "1269"), "expense": ("7830", "7839")},
  "computer": {"asset": ("1210", "1269"), "accumulated": ("1210", "1269"), "expense": ("7830", "7839")},
  "other_tangible": {"asset": ("1280", "1299"), "accumulated": ("1280", "1299"), "expense": ("7830", "7839")},
}


def in_bas_range(account: str, range_: tuple[str, str]) -> bool:
  raise PortStub(_ASSETS + "asset-service.ts:inBasRange")


def default_accounts_for_category(category: str, framework: str | None, *, internally_generated: bool = False) -> dict[str, str]:
  """{asset, accumulated, expense}: the category default; 1010/1019/7810 for the company's own development
  (immaterial, `internally_generated`) under 'k3'."""
  raise PortStub(_ASSETS + "asset-service.ts:defaultAccountsForCategory")


def asset_delete_block_reason(asset: dict[str, Any], has_posted_depreciation_rows: bool) -> str | None:
  """'disposed' | 'depreciation_posted' | None: the one definition of "reached the books" (a posted component
  replacement or nedskrivning on `asset` counts as posted)."""
  raise PortStub(_ASSETS + "asset-service.ts:assetDeleteBlockReason")


def validate_components(asset: dict[str, Any]) -> dict[str, list[str]]:
  """{errors: [Swedish message]} for {acquisition_cost, acquisition_date?, k3_components} (amounts as the doubles Zod
  saw)."""
  raise PortStub(_ASSETS + "k3-components.ts:validateComponents")


def land_row_valid(row: dict[str, Any]) -> bool:
  """Whether the asset as it will be stored is a lawful land row: no salvage value, opening, start date or components
  on category 'land'; True for every other category."""
  raise PortStub(_ASSETS + "asset-service.ts:landRowValid")


def plan_component_patch(existing: dict[str, Any], body: dict[str, Any]) -> Any:
  """The ComponentPatchPlan update_asset() writes the components from (`body` is UpdateAssetSchema's parse output).
  Raises AssetComponentsInvalidError, ASSET_CORRECTION_BLOCKED, AssetOpeningDepreciationInvalidError."""
  raise PortStub(_ASSETS + "asset-service.ts:planComponentPatch")


def validate_opening_depreciation(value: dict[str, Any], today: str | None = None) -> list[dict[str, str]]:
  """[{kind, path, message}] for the candidate {acquisition_cost, acquisition_date, salvage_value?,
  opening_accumulated_depreciation?, opening_depreciation_date?, k3_components?}; `today` defaults to
  todayIsoStockholm()."""
  raise PortStub(_ASSETS + "opening-depreciation.ts:validateOpeningDepreciation")


def find_k2_excluded_account(account_numbers: list[str | None]) -> Any:
  """The first account the BAS reference flags k2_excluded (a BASReferenceAccount), or None."""
  raise PortStub(_ASSETS + "k2-account-guard.ts:findK2ExcludedAccount")


def k2_excluded_account_messages(account: Any, entity_type: str | None = None) -> dict[str, str]:
  """{message_sv, message_en} of the K2_EXCLUDED_ACCOUNT rejection."""
  raise PortStub(_ASSETS + "k2-account-guard.ts:k2ExcludedAccountMessages")


async def create_asset(session: Any, company_id: Any, user_id: Any, body: dict[str, Any]) -> dict[str, Any]:
  """The inserted asset row (`body` is CreateAssetSchema's parse output)."""
  raise PortStub(_ASSETS + "asset-service.ts:createAsset")


async def list_assets(session: Any, company_id: Any, *, active_only: bool = False) -> list[dict[str, Any]]:
  raise PortStub(_ASSETS + "asset-service.ts:listAssets")


async def get_asset(session: Any, company_id: Any, asset_id: str) -> dict[str, Any] | None:
  raise PortStub(_ASSETS + "asset-service.ts:getAsset")


async def has_posted_depreciation(session: Any, company_id: Any, asset_id: str) -> bool:
  raise PortStub(_ASSETS + "asset-service.ts:hasPostedDepreciation")


async def update_asset(session: Any, company_id: Any, asset_id: str, body: dict[str, Any], *, user_id: Any) -> dict[str, Any]:
  """The updated row. Raises AssetNotFoundError, ASSET_CORRECTION_BLOCKED, AssetOpeningDepreciationInvalidError,
  AssetComponentsInvalidError, AssetOwnDevelopmentAccountError."""
  raise PortStub(_ASSETS + "asset-service.ts:updateAsset")


async def delete_never_posted_asset(session: Any, company_id: Any, asset_id: str) -> dict[str, Any]:
  """The deleted row. Raises AssetNotFoundError, AssetDeleteBlockedError."""
  raise PortStub(_ASSETS + "asset-service.ts:deleteNeverPostedAsset")


async def dispose_asset(session: Any, company_id: Any, user_id: Any, asset_id: str, body: dict[str, Any]) -> dict[str, Any]:
  """{asset, disposal_entry, gain_or_loss} (DisposalResult)."""
  raise PortStub(_ASSETS + "asset-service.ts:disposeAsset")


class AssetNotFoundError(Exception):
  """asset-service.ts AssetNotFoundError (the TS class body)."""

  code = "ASSET_NOT_FOUND"


class AssetComponentsInvalidError(Exception):
  """asset-service.ts AssetComponentsInvalidError (the TS class body)."""

  code = "INVALID_K3_COMPONENTS"
  name = "AssetComponentsInvalidError"

  def __init__(self, errors: list[str]) -> None:
    super().__init__(" ".join(errors))
    self.errors = errors


class AssetOwnDevelopmentAccountError(Exception):
  """asset-service.ts AssetOwnDevelopmentAccountError (the TS class body)."""

  code = "OWN_DEVELOPMENT_ACCOUNT"
  name = "AssetOwnDevelopmentAccountError"

  def __init__(self) -> None:
    super().__init__(
      "Bara en tillgång på konto 1010-1019 (balanserade utgifter för utvecklingsarbeten) kan markeras som eget "
      + "utvecklingsarbete. Flytta den till konto 1010 först om det är eget utvecklingsarbete."
    )


class AssetDeleteBlockedError(Exception):
  """asset-service.ts AssetDeleteBlockedError (the TS class body)."""

  code = "ASSET_DELETE_BLOCKED"
  name = "AssetDeleteBlockedError"

  def __init__(self, reason: Literal["disposed", "depreciation_posted"]) -> None:
    super().__init__(
      "Cannot delete a disposed asset: the disposal voucher references it. Reverse the disposal with storno first."
      if reason == "disposed"
      else "Cannot delete an asset with posted depreciation: reverse the depreciation (storno) first, or dispose the asset."
    )
    self.reason = reason


class AssetOpeningDepreciationInvalidError(Exception):
  """opening-depreciation.ts AssetOpeningDepreciationInvalidError (the TS class body): `issues` are
  validate_opening_depreciation's."""

  code = "INVALID_OPENING_DEPRECIATION"
  name = "AssetOpeningDepreciationInvalidError"

  def __init__(self, issues: list[dict[str, str]]) -> None:
    super().__init__(" ".join(issue["message"] for issue in issues))
    self.issues = issues


def _plain(value: Any) -> Any:
  """A parsed (or partly parsed) object as the plain JS object a Zod refinement sees: the keys that are set."""
  if isinstance(value, ZodModel):
    return {name: _plain(getattr(value, name)) for name in type(value).model_fields if name in value.model_fields_set}
  if isinstance(value, list):
    return [_plain(v) for v in value]
  return value


type _IsoDate = Annotated[ZString, regex(ISO_DATE_RE)]
type _BasAccount = Annotated[ZString, regex(ACCOUNT_NUMBER_RE)]


class CreateAssetSchema(ZodModel):
  """asset-api.ts CreateAssetSchema (value stub; its refinement calls the BAS-range, k3-components and
  opening-depreciation rules above)."""

  name: Annotated[ZString, min_len(1)]
  category: AssetCategory
  acquisition_date: _IsoDate
  acquisition_type: AssetAcquisitionType = OMIT
  acquisition_cost: Annotated[ZMoney, gt(0)]
  salvage_value: Annotated[ZMoney, gte(0)] = OMIT
  # 0 only for land, which is never depreciated.
  useful_life_months: Annotated[ZInt, gte(0)]
  depreciation_start_date: _IsoDate | None = None
  internally_generated: ZBool = OMIT
  depreciation_method: WritableDepreciationMethod = OMIT
  restvarde_target: None = None
  bas_asset_account: _BasAccount = OMIT
  bas_accumulated_account: _BasAccount = OMIT
  bas_expense_account: _BasAccount = OMIT
  k3_components: list[K3ComponentSchema] | None = None
  opening_accumulated_depreciation: Annotated[ZMoney, gte(0)] = OMIT
  opening_depreciation_date: _IsoDate | None = None
  notes: ZString = OMIT

  @zod_refine
  def _refine(self) -> "CreateAssetSchema":
    ctx = RefineCtx()
    value = _plain(self)
    # validateBasOverrides
    category = value["category"]
    ranges = BAS_RANGES_BY_CATEGORY[category]
    for key, span in (("bas_asset_account", "asset"), ("bas_accumulated_account", "accumulated"), ("bas_expense_account", "expense")):
      account = value.get(key)
      if account and not in_bas_range(account, ranges[span]):
        ctx.add(f"Account must be in range {ranges[span][0]}-{ranges[span][1]} for {category}", [key])
    if value.get("bas_asset_account") and value.get("bas_accumulated_account") and value["bas_asset_account"] == value["bas_accumulated_account"]:
      ctx.add("Anskaffningskonto och ackumulerade-avskrivningar-konto måste vara olika konton.", ["bas_accumulated_account"])
    # validateK3Components
    if value.get("k3_components") is not None:
      components = {
        "acquisition_cost": value.get("acquisition_cost"),
        "acquisition_date": value.get("acquisition_date"),
        "k3_components": value["k3_components"],
      }
      for message in validate_components(components)["errors"]:
        ctx.add(message, ["k3_components"])
    # validateLifeAndStart
    life = value.get("useful_life_months")
    if category == "land":
      if life is not None and life != 0:
        ctx.add("Mark skrivs inte av: ange 0 månader.", ["useful_life_months"])
      if not land_row_valid(value):
        ctx.add("Mark har inget restvärde, inget redan avskrivet belopp, inget startdatum och inga komponenter.", ["category"])
    elif life == 0:
      ctx.add("Nyttjandeperioden måste vara minst 1 månad (0 gäller bara mark).", ["useful_life_months"])
    start, acquired = value.get("depreciation_start_date"), value.get("acquisition_date")
    if start and acquired and start < acquired:
      ctx.add("Avskrivningen kan inte börja före anskaffningsdatum.", ["depreciation_start_date"])
    if value.get("internally_generated") and category != "immaterial":
      ctx.add("Eget utvecklingsarbete är en immateriell tillgång.", ["internally_generated"])
    for issue in validate_opening_depreciation(value):
      ctx.add(issue["message"], [issue["path"]])
    ctx.done()
    return self


class UpdateAssetSchema(ZodModel):
  """asset-api.ts UpdateAssetSchema (value stub)."""

  name: Annotated[ZString, min_len(1)] = OMIT
  notes: ZString | None = None
  acquisition_type: AssetAcquisitionType = OMIT
  category: AssetCategory = OMIT
  acquisition_date: _IsoDate = OMIT
  acquisition_cost: Annotated[ZMoney, gt(0)] = OMIT
  salvage_value: Annotated[ZMoney, gte(0)] = OMIT
  useful_life_months: Annotated[ZInt, gte(0)] = OMIT
  depreciation_start_date: _IsoDate | None = None
  depreciation_method: WritableDepreciationMethod = OMIT
  restvarde_target: None = None
  bas_asset_account: _BasAccount = OMIT
  bas_accumulated_account: _BasAccount = OMIT
  bas_expense_account: _BasAccount = OMIT
  k3_components: list[K3ComponentSchema] | None = None
  opening_accumulated_depreciation: Annotated[ZMoney, gte(0)] = OMIT
  opening_depreciation_date: _IsoDate | None = None
  own_development: ZBool = OMIT


class DisposeAssetSchema(ZodModel):
  """asset-api.ts DisposeAssetSchema (value stub)."""

  disposal_type: AssetDisposalType
  disposed_at: _IsoDate
  disposed_proceeds: Annotated[ZMoney, gte(0)]
  proceeds_account: _BasAccount = OMIT
  fiscal_period_id: Annotated[ZString, uuid()]
  vat_treatment: AssetDisposalVatTreatment = OMIT
  jamkning_original_input_vat: Annotated[ZMoney, gte(0)] = OMIT
  jamkning_original_deduction_percent: Annotated[ZNumber, gte(0), lte(100)] = OMIT
  business_transfer_confirmed: ZBool = OMIT
  adjustment_document_confirmed: ZBool = OMIT

  @zod_refine
  def _refine(self) -> "DisposeAssetSchema":
    ctx = RefineCtx()
    value = _plain(self)
    if value["disposal_type"] == "scrap" and value["disposed_proceeds"] != 0:
      ctx.add("disposed_proceeds måste vara 0 vid utrangering.", ["disposed_proceeds"])
    if value["disposal_type"] == "sale" and value["disposed_proceeds"] > 0 and not value.get("vat_treatment"):
      ctx.add("vat_treatment krävs vid försäljning.", ["vat_treatment"])
    if value["disposal_type"] != "sale" and "vat_treatment" in value:
      ctx.add("vat_treatment får bara anges vid försäljning.", ["vat_treatment"])
    has_vat = "jamkning_original_input_vat" in value
    has_percent = "jamkning_original_deduction_percent" in value
    if has_vat != has_percent:
      ctx.add(
        "Ursprungsmoms och ursprunglig avdragsprocent måste anges tillsammans.",
        ["jamkning_original_deduction_percent"] if has_vat else ["jamkning_original_input_vat"],
      )
    ctx.done()
    return self


# asset-api.ts' component register and nedskrivning contracts (assets.api.02), over component-service.ts
# (api.closing.asset_components) and value-adjustment-service.ts (api.closing.asset_value_adjustments).
type _ComponentLife = Annotated[ZInt, gt(0, "Nyttjandeperioden måste vara ett positivt heltal månader.")]


class ComponentFieldsSchema(ZodModel):
  """asset-api.ts ComponentFieldsSchema: K3ComponentSchema without component_id (value stub)."""

  name: Annotated[ZString, min_len(1, "Komponentens namn krävs.")]
  cost: Annotated[ZMoney, gt(0, "Anskaffningsvärdet måste vara större än 0.")]
  # Months; None for a component that is not depreciated (mark, K3 17.13).
  useful_life_months: _ComponentLife | None
  salvage_value: Annotated[ZMoney, gte(0)] = OMIT
  acquisition_date: _IsoDate | None = None
  depreciation_start_date: _IsoDate | None = None
  opening_accumulated_depreciation: Annotated[ZMoney, gte(0)] = OMIT
  opening_depreciation_date: _IsoDate | None = None


class AddComponentSchema(ComponentFieldsSchema):
  """asset-api.ts AddComponentSchema (value stub)."""

  @zod_refine
  def _refine(self) -> "AddComponentSchema":
    ctx = RefineCtx()
    value = _plain(self)
    for message in validate_components({"acquisition_cost": value.get("cost"), "k3_components": [value]})["errors"]:
      ctx.add(message, ["cost"])
    ctx.done()
    return self


class UpdateComponentSchema(ZodModel):
  """asset-api.ts UpdateComponentSchema: ComponentFieldsSchema.partial() (value stub)."""

  name: Annotated[ZString, min_len(1, "Komponentens namn krävs.")] = OMIT
  cost: Annotated[ZMoney, gt(0, "Anskaffningsvärdet måste vara större än 0.")] = OMIT
  useful_life_months: _ComponentLife | None = None
  salvage_value: Annotated[ZMoney, gte(0)] = OMIT
  acquisition_date: _IsoDate | None = None
  depreciation_start_date: _IsoDate | None = None
  opening_accumulated_depreciation: Annotated[ZMoney, gte(0)] = OMIT
  opening_depreciation_date: _IsoDate | None = None


class ReplaceComponentSchema(ZodModel):
  """asset-api.ts ReplaceComponentSchema (value stub)."""

  # The derecognition date: the voucher date.
  replaced_at: _IsoDate
  # The open fiscal period containing replaced_at.
  fiscal_period_id: Annotated[ZString, uuid()]
  # The replacing component (K3 17.5), registered with no voucher; omitted or None derecognises only.
  new_component: ComponentFieldsSchema | None = None


class ValueAdjustmentSchema(ZodModel):
  """asset-api.ts ValueAdjustmentSchema (value stub)."""

  # Nedskrivning (K3 27.2) or its återföring (27.15; never for goodwill).
  kind: Literal["impairment", "impairment_reversal"]
  # The open fiscal year whose balansdag (last day) the recoverable amount is assessed on.
  fiscal_period_id: Annotated[ZString, uuid()]
  # Återvinningsvärde on the balansdag, for the asset as a whole (K3 27.5).
  recoverable_amount: Annotated[ZMoney, gte(0)]
  reason: Annotated[ZString, trim(), min_len(1), max_len(2000)]


def replacement_preview_view(preview: dict[str, Any]) -> dict[str, Any]:
  """asset-api.ts replacementPreviewView: the plan of api.closing.asset_components.preview_component_replacement as an
  approver sees it."""
  raise PortStub(_ASSETS + "asset-api.ts:replacementPreviewView")


def value_adjustment_preview_view(preview: dict[str, Any]) -> dict[str, Any]:
  """asset-api.ts valueAdjustmentPreviewView: the plan of api.closing.asset_value_adjustments.preview_value_adjustment
  as an approver sees it."""
  raise PortStub(_ASSETS + "asset-api.ts:valueAdjustmentPreviewView")


# src/lib/bokslut/assets/development-model.ts (closing.api.11): the K3 punkt 18.7 model for internally generated
# intangible assets, needed by GET/PATCH /company/accounting-policies (tenancy.api.05). The schema and the error are
# value stubs (RULINGS 1, pinned by tests/tenancy/test_owner_value_stubs.py); the reader and the writer raise PortStub.
DEVELOPMENT_MODELS: tuple[str, ...] = ("expense", "capitalise")
type DevelopmentModel = Literal["expense", "capitalise"]


class DevelopmentModelSchema(ZodModel):
  development_expenditure_model: Literal["expense", "capitalise"]


_DEVELOPMENT_MODEL_NOT_K3 = (
  "Modellen för internt upparbetade immateriella tillgångar väljs bara enligt K3 (punkt 18.7); enligt K2 kostnadsförs eget utvecklingsarbete alltid."
)
_DEVELOPMENT_MODEL_CAPITALISED = "Aktiverat eget utvecklingsarbete finns i anläggningsregistret. Ett byte till kostnadsföringsmodellen är ett byte av redovisningsprincip (K3 kap. 10) och görs inte här."  # noqa: E501


class DevelopmentModelRefusedError(Exception):
  """Why the model cannot be set: not a K3 company, or own development is on the books."""

  code = "DEVELOPMENT_MODEL_REFUSED"

  def __init__(self, reason: Literal["not_k3", "capitalised_assets"]) -> None:
    super().__init__(_DEVELOPMENT_MODEL_NOT_K3 if reason == "not_k3" else _DEVELOPMENT_MODEL_CAPITALISED)
    self.reason = reason


async def get_development_model(session: Any, company_id: Any) -> dict[str, Any]:
  """development-model.ts getDevelopmentModel: {model, framework}."""
  raise PortStub("src/lib/bokslut/assets/development-model.ts:getDevelopmentModel")


async def set_development_model(session: Any, company_id: Any, model: DevelopmentModel, *, dry_run: bool = False, user_id: Any = None) -> DevelopmentModel:
  """development-model.ts setDevelopmentModel: writes through set_development_expenditure_model (audited)."""
  raise PortStub("src/lib/bokslut/assets/development-model.ts:setDevelopmentModel")


async def propose_loss_carryforward(ctx: Any, fiscal_period_id: str) -> Any:
  """loss-carryforward/proposal.ts proposeLossCarryforward: what the app knows of a year's deficit, read only. `ctx` is
  an operations context; answers an OperationOutcome whose data holds fiscal_period, previous_fiscal_period (the year
  ending the day before, api.bookkeeping.period_service.resolve_previous_fiscal_period, or None), existing, candidates
  and result_before_deficit. Stub (PLAN 4.10), needed by bookkeeping.delta.24."""
  raise PortStub("src/lib/bokslut/loss-carryforward/proposal.ts:proposeLossCarryforward")


async def request_arsredovisning_signatures(ctx: Any, input_: dict[str, Any], *, dry_run: bool) -> Any:
  """src/lib/bokslut/arsredovisning/bankid-signing.ts requestArsredovisningSignatures (ctx = OperationContext): send a
  locked version to the board for BankID signing. `input_` is {fiscal_period_id, version_id, signers: [{signature_id,
  email, user_id, personal_number}], message, expires_in_days, send_email, created_via}. Stub (PLAN 4.10), needed by
  bookkeeping.api.13."""
  raise PortStub("src/lib/bokslut/arsredovisning/bankid-signing.ts:requestArsredovisningSignatures")
