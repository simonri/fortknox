# ruff: noqa: E501 (the operations' prose, verbatim)
"""Filing and year-end report reads (port of src/lib/operations/filing-reports.ts): INK2, NE-bilaga, the INK3 underlag, periodisk
sammanställning, kassaflödesanalys, behandlingshistorik, bokslutsbilagor, the KPI report, resultat per dimension and the audit trail.
The rules live in api.reports.filing_report_service, api.reports.kpi_report and api.bookkeeping.audit_service; the dashboard's /reports
routes call the same generators.

The files Skatteverket takes (INK2 and NE SRU zips, the periodisk sammanställning CSV, the momsdeklaration eSKD XML) are v1-only
routes: an MCP read answers the JSON and names the v1 path that serves the file, never the bytes.

Personal data: for an enskild firma the org number is the owner's personnummer. The JSON these operations answer masks it
(api.reports.owner_identity_mask); the SRU file keeps it, because the file is the filing.

No MCP binding, on purpose:
- reports.kpi and reports.dimension-pnl: gnubok_get_kpi_report and gnubok_get_dimension_pnl already exist (hand-written);
- audit-trail.list: the rows carry whole before/after row snapshots (company settings, parties, supplier bank details), which is more
  personal data than an agent transcript should hold by default.
"""

from collections.abc import Callable, Mapping
from typing import Annotated, Any, Literal

from pydantic import ConfigDict, Field

from api.accounts.bas_data.result_accounts import BUDGET_EXAMPLE_ACCOUNTS
from api.audit.schemas import AuditTrailAction
from api.auth.service import get_company_role
from api.bookkeeping.audit_service import AuditLogPageFilters, list_audit_log_page
from api.bookkeeping.result_account_ranges import RESULTATKONTO_FIRST, RESULTATKONTO_LAST
from api.common.invariants.zod import AccountNumberSchema, IsoDateSchema
from api.common.js_json import js_stringify
from api.common.zod import OMIT, RefineCtx, ZBool, ZCoerceInt, ZInt, ZNumber, ZodModel, ZString, gte, lte, min_len, regex, uuid, zod_refine
from api.operations.access import COMPANY_ADMIN_ROLES
from api.operations.books import books_context, books_outcome
from api.operations.types import Fields, Operation, OperationContext, OperationDocs, OperationHttpBinding, OperationMcpBinding, OperationOutcome
from api.reports import filing_report_service as reports
from api.reports.behandlingshistorik_types import BehandlingshistorikCategory
from api.reports.kpi_report import generate_kpi_report
from api.reports.owner_identity_mask import mask_owner_personnummer, redact_personnummer

type _Uuid = Annotated[ZString, uuid()]
type _Loose = dict[str, Any]
type _Filled = Annotated[ZString, min_len(1)]
type _DimNo = Annotated[ZString, regex(r"^[1-9]\d{0,3}$")]
type _ResultAccount = AccountNumberSchema
type _Rutor = dict[str, ZNumber | ZString]
type _Treatment = Literal["exempt", "taxable", "shared"]

_FromDate = Annotated[IsoDateSchema, Field(description="YYYY-MM-DD inside the period. Default: the period start.")]
_ToDate = Annotated[IsoDateSchema, Field(description="YYYY-MM-DD inside the period, not before from_date. Default: the period end.")]


# ── Inputs ───────────────────────────────────────────────────────────────────────────────────────────────────


class ReportPeriodInput(ZodModel):
  period_id: _Uuid = Field(description="The fiscal period (räkenskapsår) id, from GET /fiscal-periods.")


class PsPeriodInput(ZodModel):
  """PsPeriodInputSchema, also the input of the CSV route."""

  period_type: Literal["monthly", "quarterly"] = Field(description="monthly (varor above the threshold) or quarterly.")
  year: Annotated[ZCoerceInt, gte(2000), lte(2100)] = Field(description="Calendar year, 2000-2100.")
  period: Annotated[ZCoerceInt, gte(1), lte(12)] = Field(description="1-12 for monthly, 1-4 for quarterly.")

  @zod_refine
  def _a_quarter(self) -> None:
    ctx = RefineCtx()
    if self.period_type == "quarterly" and self.period > 4:
      ctx.add("For quarterly period_type, period must be 1-4.", ["period"])
    ctx.done()


class BehandlingshistorikInput(ReportPeriodInput):
  from_date: IsoDateSchema = Field(OMIT, description="YYYY-MM-DD inside the period. Omit for the whole period.")
  to_date: IsoDateSchema = Field(OMIT, description="YYYY-MM-DD inside the period, not before from_date.")
  category: BehandlingshistorikCategory = Field(OMIT, description="Only events of this category.")


class KpiInput(ReportPeriodInput):
  dim_no: _DimNo = Field(OMIT, description='SIE dimension number, e.g. "6" projekt, "1" kostnadsställe.')
  dim_code: _Filled = Field(OMIT, description='The dimension value code, e.g. "P001". Sent with dim_no.')

  @zod_refine
  def _dimension_and_value(self) -> None:
    ctx = RefineCtx()
    if ("dim_no" in self.model_fields_set) != ("dim_code" in self.model_fields_set):
      ctx.add("dim_no and dim_code must be provided together.", ["dim_code"])
    ctx.done()


class DimensionPnlInput(ReportPeriodInput):
  dim_no: _DimNo = Field("6", description='SIE dimension number. Default "6" (projekt).')
  from_date: _FromDate = OMIT
  to_date: _ToDate = OMIT


class DimensionCrossInput(ReportPeriodInput):
  dim_a: _DimNo = Field(description='The row dimension, an SIE dimension number: "1" kostnadsställe, "6" projekt, or a custom one.')
  dim_b: _DimNo = Field(description="The column dimension, a different SIE dimension number.")
  account_from: _ResultAccount = Field(OMIT, description="First account of the measure, 3000-8999, sent with account_to. Default: the whole result.")
  account_to: _ResultAccount = Field(OMIT, description="Last account of the measure (inclusive), 3000-8999.")
  from_date: _FromDate = OMIT
  to_date: _ToDate = OMIT

  @zod_refine
  def _axes(self) -> None:
    ctx = RefineCtx()
    if self.dim_a == self.dim_b:
      ctx.add("dim_a and dim_b must be two different dimensions.", ["dim_b"])
    if ("account_from" in self.model_fields_set) != ("account_to" in self.model_fields_set):
      ctx.add("account_from and account_to must be sent together.", ["account_to"])
    ctx.done()


class DimensionCrossLinesInput(DimensionCrossInput):
  code_a: _Filled = Field(OMIT, description='The value of dim_a; leave out for the "(Utan dimension)" row.')
  code_b: _Filled = Field(OMIT, description='The value of dim_b; leave out for the "(Utan dimension)" column.')
  after_date: IsoDateSchema = Field(OMIT, description="next.after_date from the previous page.")
  after_voucher: Annotated[ZCoerceInt, gte(0)] = Field(OMIT, description="next.after_voucher from the previous page.")
  after_line: _Uuid = Field(OMIT, description="next.after_line from the previous page.")
  limit: Annotated[ZCoerceInt, gte(1), lte(1000)] = Field(OMIT, description="Page size, 1-1000 (default 200).")


class AuditTrailInput(ZodModel):
  action: AuditTrailAction = Field(OMIT, description="Only this action (INSERT, UPDATE, DELETE, COMMIT, REVERSE, CORRECT, LOCK_PERIOD, CLOSE_PERIOD, ...).")
  table_name: _Filled = Field(OMIT, description="Only rows about this table, e.g. journal_entries.")
  record_id: _Filled = Field(OMIT, description="Only rows about this record id.")
  from_date: IsoDateSchema = Field(OMIT, description="created_at on or after this date (YYYY-MM-DD).")
  to_date: IsoDateSchema = Field(OMIT, description="created_at on or before this date's midnight (YYYY-MM-DD).")
  cursor: ZString = Field(OMIT, description="next_cursor from the previous page. Omit for the first page.")
  limit: Annotated[ZCoerceInt, gte(1), lte(200)] = Field(OMIT, description="Page size, 1-200 (default 50).")


# ── Answers ──────────────────────────────────────────────────────────────────────────────────────────────────


class _LooseModel(ZodModel):
  """An answer that may carry more than it documents (z.object(...).loose())."""

  model_config = ConfigDict(extra="allow")


class FiscalYearOutput(ZodModel):
  fiscal_period_id: _Uuid
  name: ZString
  start: ZString
  end: ZString
  isClosed: ZBool


class CompanyInfoOutput(ZodModel):
  companyName: ZString
  orgNumber: ZString | None
  entityType: ZString = Field(description="The legal form: what decides the 12-digit identity on the SRU files.")
  addressLine1: ZString | None
  postalCode: ZString | None
  city: ZString | None
  email: ZString | None


class SruFileOutput(ZodModel):
  download: ZString = Field(description="The v1 path (GET, reports:read) that returns the zip. Not served over MCP.")
  content_type: Literal["application/zip"]
  files: list[ZString]


_SruFile = Annotated[SruFileOutput, Field(description="Where to fetch INFO.SRU + BLANKETTER.SRU (ISO 8859-1, zipped) for upload at skatteverket.se.")]


class BreakdownAccountOutput(ZodModel):
  accountNumber: ZString
  accountName: ZString
  amount: ZNumber


class BreakdownOutput(ZodModel):
  accounts: list[BreakdownAccountOutput]
  total: ZNumber


class Ink2TotalsOutput(ZodModel):
  totalAssets: ZNumber
  totalEquityLiabilities: ZNumber
  operatingResult: ZNumber
  aretsResultat: ZNumber


class Ink2Output(_LooseModel):
  fiscalYear: FiscalYearOutput
  ink2: _Rutor
  ink2r: _Rutor
  ink2s: _Rutor
  breakdown: dict[str, BreakdownOutput]
  totals: Ink2TotalsOutput
  companyInfo: CompanyInfoOutput
  warnings: list[ZString]
  sru_file: _SruFile


class NeBilagaOutput(_LooseModel):
  fiscalYear: FiscalYearOutput
  rutor: dict[str, ZNumber]
  balans: dict[str, ZNumber]
  breakdown: dict[str, BreakdownOutput]
  companyInfo: CompanyInfoOutput
  warnings: list[ZString]
  sru_file: _SruFile


class Ink3AccountLineOutput(BreakdownAccountOutput):
  treatment: _Treatment | None


class Ink3FieldOutput(ZodModel):
  code: ZString = Field(description="SRU field code, e.g. 8651.")
  blankett: Literal["INK3R", "INK3S", "INK3SUF"]
  ruta: ZString | None = Field(description="The printed row, e.g. 6.2; null for an unnumbered box.")
  label: ZString = Field(description="Skatteverket's label, in Swedish.")
  column: Literal["bokforing", "skattepliktig"] | None = Field(
    description="INK3R income statement: bokforing = enligt redovisningen, skattepliktig = som ska tas upp/dras av."
  )
  sign: Literal["+", "-", "*"] | None
  datatyp: ZString
  value: ZNumber | ZBool | ZString | None = Field(description="What to type in: whole kronor, a ticked box, or text. The override when there is one.")
  computed: ZNumber | None = Field(description="What the books or the arithmetic give before any override.")
  source: Literal["books", "computed", "input", "override"]
  overridable: ZBool
  needsInput: ZBool = Field(description="True when the ruta waits for the user's figure (a shared or unclassified account).")
  needsInputReason: Literal["shared_account", "unclassified_account", "not_computable"] | None
  accounts: list[Ink3AccountLineOutput]


class Ink3FieldTableOutput(ZodModel):
  beskattningsperiod: ZString
  files: list[ZString]


class Ink3CompanyOutput(ZodModel):
  companyName: ZString
  orgNumber: ZString | None


class Ink3AccountOutput(ZodModel):
  accountNumber: ZString
  accountName: ZString
  ruta: ZString
  amount: ZNumber
  treatment: _Treatment | None


class Ink3TotalsOutput(ZodModel):
  totalAssets: ZNumber
  totalEquityLiabilities: ZNumber
  bookkeepingResult: ZNumber
  taxableResult: ZNumber
  taxableSurplus: ZNumber


class Ink3Output(_LooseModel):
  fiscalYear: FiscalYearOutput
  beskattningsperiod: ZString
  fieldTable: Ink3FieldTableOutput
  companyInfo: Ink3CompanyOutput
  allmannyttig: ZBool | None
  sufApplicable: ZBool
  fields: list[Ink3FieldOutput]  # type: ignore[assignment]
  filing: _Rutor
  accounts: list[Ink3AccountOutput]
  totals: Ink3TotalsOutput
  complete: ZBool
  warnings: list[ZString]


class PsPeriodOutput(_LooseModel):
  type: ZString
  year: ZNumber
  period: ZNumber


class PeriodiskSammanstallningOutput(_LooseModel):
  period: PsPeriodOutput
  rows: list[_Loose]
  warnings: list[_Loose]


class KassaflodesanalysOutput(_LooseModel):
  fiscal_period_id: ZString
  period_start: ZString
  period_end: ZString
  lopande: dict[str, ZNumber]
  investerings: dict[str, ZNumber]
  finansierings: dict[str, ZNumber]
  total_cash_flow: ZNumber
  unclassified_accounts: list[ZString]
  reconciliation: dict[str, ZNumber | ZBool]


class CompanyOutput(ZodModel):
  name: ZString
  org_number: ZString | None


class ReportPeriodOutput(ZodModel):
  fiscal_period_id: ZString
  name: ZString
  start: ZString
  end: ZString


class RangeOutput(ZodModel):
  from_: ZString = Field(alias="from")
  to: ZString


class WindowOutput(ZodModel):
  start: ZString
  end: ZString


class BehandlingshistorikOutput(_LooseModel):
  company: CompanyOutput
  period: ReportPeriodOutput
  range: RangeOutput
  mode: Literal["fiscal_year", "date_range"]
  generated_at: ZString
  app_version: ZString | None
  total_events: ZInt
  by_category: dict[str, ZNumber]
  events: list[_Loose]


class ChecklistOutput(ZodModel):
  items: list[_Loose]
  summary: dict[str, ZNumber]


class BokslutsbilagorOutput(_LooseModel):
  company: CompanyOutput
  period: ReportPeriodOutput
  generated_at: ZString
  app_version: ZString | None
  checklist: ChecklistOutput
  accounts: list[_Loose]
  summary: dict[str, ZNumber]


class KpiOutput(_LooseModel):
  netResult: ZNumber
  cashPosition: ZNumber
  outstandingReceivables: ZNumber
  overdueReceivables: ZNumber
  vatLiability: ZNumber
  totalRevenue: ZNumber
  totalExpenses: ZNumber
  grossMargin: ZNumber | None
  expenseRatio: ZNumber | None
  avgPaymentDays: ZNumber | None
  periodComplete: ZBool
  months: list[_Loose]
  period: WindowOutput


class DimensionOutput(ZodModel):
  sie_dim_no: ZString
  name: ZString


class DimensionPnlOutput(_LooseModel):
  dimension: DimensionOutput
  columns: list[_Loose]
  groups: list[_Loose]
  net_per_column: list[ZNumber]
  net_total: ZNumber
  period: WindowOutput


class AccountRangeOutput(ZodModel):
  from_: ZString = Field(alias="from")
  to: ZString


class DimensionValueOutput(ZodModel):
  code: ZString | None
  name: ZString | None


class DimensionCrossOutput(_LooseModel):
  dim_a: DimensionOutput
  dim_b: DimensionOutput
  accounts: AccountRangeOutput
  rows: list[DimensionValueOutput]
  columns: list[DimensionValueOutput]
  cells: list[list[ZNumber]]
  row_totals: list[ZNumber]
  column_totals: list[ZNumber]
  total: ZNumber
  period: WindowOutput


class NextLineOutput(ZodModel):
  after_date: ZString
  after_voucher: ZNumber
  after_line: ZString


class DimensionCrossLinesOutput(_LooseModel):
  lines: list[_Loose]
  has_more: ZBool
  next: NextLineOutput | None


class AuditEntryOutput(_LooseModel):
  id: ZString
  action: ZString
  table_name: ZString | None
  record_id: ZString | None
  user_id: ZString | None
  actor_type: ZString | None
  actor_label: ZString | None
  description: ZString | None
  old_state: _Loose | None
  new_state: _Loose | None
  changed_fields: list[ZString] = Field(OMIT, description="For callers who are not owner or admin: the column names that changed, in place of the snapshots.")
  created_at: ZString


class AuditTrailOutput(ZodModel):
  entries: list[AuditEntryOutput]
  next_cursor: ZString | None
  snapshots_included: ZBool = Field(description="false unless the caller is an owner or admin of the company: old_state/new_state are then null.")


# ── Qualified identifiers: no door answers a bare `id`, since an agent cannot tell which entity it names ─────


def _rename_id(row: Mapping[str, Any], key: str) -> Fields:
  return {key: row["id"], **{name: value for name, value in row.items() if name != "id"}}


def _qualify_fiscal_year(declaration: Mapping[str, Any]) -> Fields:
  return {**declaration, "fiscalYear": _rename_id(declaration["fiscalYear"], "fiscal_period_id")}


def _qualify_period(report: Mapping[str, Any]) -> Fields:
  return {**report, "period": _rename_id(report["period"], "fiscal_period_id")}


def _sru_file_ref(ctx: OperationContext, report: Literal["ink2", "ne-bilaga"], period_id: str) -> Fields:
  return {
    "download": f"/api/v1/companies/{ctx.company_id}/reports/{report}/sru?period_id={period_id}",
    "content_type": "application/zip",
    "files": ["INFO.SRU", "BLANKETTER.SRU"],
  }


async def _masked_report(ctx: OperationContext, outcome: reports.OperationOutcome, public: Callable[[Mapping[str, Any]], Fields]) -> OperationOutcome:
  """The report with the enskild firma owner's personnummer masked, when the company is one."""
  if not outcome.ok:
    return books_outcome(outcome)
  report = outcome.data
  org_number = report["company"]["org_number"]
  if org_number and await reports.company_uses_personnummer(books_context(ctx)):
    redacted = redact_personnummer(report, org_number)
    report = {**redacted, "company": {**redacted["company"], "org_number": mask_owner_personnummer(org_number)}}
  return books_outcome(outcome, lambda _data: public(report))


# ── What each runs ───────────────────────────────────────────────────────────────────────────────────────────


async def _ink2(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  period_id = input_["period_id"]
  outcome = await reports.get_ink2_declaration(books_context(ctx), period_id)
  return books_outcome(outcome, lambda declaration: {**_qualify_fiscal_year(declaration), "sru_file": _sru_file_ref(ctx, "ink2", period_id)})


async def _ne_bilaga(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  period_id = input_["period_id"]

  def public(declaration: Mapping[str, Any]) -> Fields:
    personnummer = declaration["companyInfo"]["orgNumber"]
    masked = redact_personnummer(declaration, personnummer)
    return {
      **_qualify_fiscal_year(masked),
      "companyInfo": {**masked["companyInfo"], "orgNumber": mask_owner_personnummer(personnummer)},
      "sru_file": _sru_file_ref(ctx, "ne-bilaga", period_id),
    }

  return books_outcome(await reports.get_ne_declaration(books_context(ctx), period_id), public)


async def _ink3(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(await reports.get_ink3_underlag(books_context(ctx), input_["period_id"]), _qualify_fiscal_year)


async def _periodisk_sammanstallning(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(await reports.get_periodisk_sammanstallning(books_context(ctx), input_))


async def _kassaflodesanalys(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(await reports.get_kassaflodesanalys(books_context(ctx), input_["period_id"]))


async def _behandlingshistorik(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await reports.get_behandlingshistorik(books_context(ctx), input_)
  return await _masked_report(ctx, outcome, lambda report: {**_qualify_period(report), "events": [_rename_id(event, "event_id") for event in report["events"]]})


def _public_bilaga(account: Mapping[str, Any]) -> Fields:
  return {
    **account,
    "signoff": _rename_id(account["signoff"], "signoff_id") if account["signoff"] else None,
    "attachments": [_rename_id(attachment, "attachment_id") for attachment in account["attachments"]],
  }


async def _bokslutsbilagor(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  outcome = await reports.get_bokslutsbilagor(books_context(ctx), input_["period_id"])
  return await _masked_report(ctx, outcome, lambda report: {**_qualify_period(report), "accounts": [_public_bilaga(account) for account in report["accounts"]]})


async def _kpi(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  dimensions = {input_["dim_no"]: input_["dim_code"]} if "dim_no" in input_ else None
  return books_outcome(await generate_kpi_report(books_context(ctx), input_["period_id"], dimensions=dimensions))


async def _dimension_pnl(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(await reports.get_dimension_pnl(books_context(ctx), input_))


async def _dimension_cross(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(await reports.get_dimension_cross(books_context(ctx), input_))


async def _dimension_cross_lines(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  return books_outcome(await reports.get_dimension_cross_lines(books_context(ctx), input_))


def _changed_only(entry: Mapping[str, Any]) -> Fields:
  before, after = entry["old_state"] or {}, entry["new_state"] or {}

  def written(state: Mapping[str, Any], key: str) -> str | None:
    return js_stringify(state[key]) if key in state else None

  changed = sorted(key for key in before.keys() | after.keys() if written(before, key) != written(after, key))
  return {**entry, "old_state": None, "new_state": None, "changed_fields": changed}


async def _trail_list(ctx: OperationContext, input_: Fields, *, dry_run: bool) -> OperationOutcome:
  """Whole row snapshots can hold personal data and bank details, and reports:read is a default scope: only an owner or admin reads
  them over the API. Everyone else sees what happened and which columns changed."""
  outcome = await list_audit_log_page(books_context(ctx), AuditLogPageFilters(**input_))
  if not outcome.ok:
    return books_outcome(outcome)
  role = await get_company_role(ctx.session, ctx.user_id, company_id=ctx.company_id)
  if role.ok and role.role in COMPANY_ADMIN_ROLES:
    return books_outcome(outcome, lambda page: {**page, "snapshots_included": True})
  return books_outcome(outcome, lambda page: {**page, "entries": [_changed_only(entry) for entry in page["entries"]], "snapshots_included": False})


_META = {"request_id": "req_…", "api_version": "2026-05-12"}

_DIMENSION_CROSS_PITFALLS = (
  "dim_a and dim_b must be two different dimensions; both are tags on the same line. A property of a dimension value (a home's region kept on the home) is not a tag and is not read.",
  "Amounts are credit minus debit, as in the resultatrapport: revenue positive, costs negative.",
  'Lines without a tag on a dimension land in its "(Utan dimension)" row or column (code null); the untagged x untagged cell is the remainder of the resultatrapport, so the cells sum to total.',
  "What the bokslut run posts (source year_end) and the IB verifikat are left out, as in the resultatrapport.",
)
REPORTS_INK2 = Operation(
  id="reports.ink2",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="INK2 inkomstdeklaration (aktiebolag): INK2, INK2R and INK2S fields for a räkenskapsår.",
    description="Computes the aktiebolag income tax return from the books, keyed by SRU field code: ink2 (page 1: 7104 överskott / 7114 underskott, 7132/7133 underlag för särskild löneskatt på pensionskostnader from 7410-7419), ink2r (räkenskapsschema: balance sheet and income statement, the balance sheet from the closed books and the income statement before the resultatavslut) and ink2s (skattemässiga justeringar, including the adjustments saved in the year-end flow), with the per-code account breakdown, totals and warnings. The SRU files for upload at skatteverket.se are served by GET /reports/ink2/sru; sru_file names that path. Read-only.",
    use_when="Preparing or checking the aktiebolag income tax return after bokslut, or reconciling INK2R figures against the årsredovisning.",
    do_not_use_for="Enskild firma (GET /reports/ne-bilaga), the årsredovisning itself, or submitting to Skatteverket (upload the SRU files at skatteverket.se; nothing is sent from here).",
    pitfalls=(
      "Only for aktiebolag: another legal form answers 400 TAX_DECL_INK2_WRONG_LEGAL_FORM.",
      "Amounts are whole kronor as Skatteverket takes them; codes with no amount are 0.",
      "Run it after the year-end closing: before bokslut the tax (8910) and bokslutsdispositioner are missing, and warnings say so.",
      "ink2s is not the whole INK2S. Computed: 7650/7750 (4.1/4.2), 7651 (4.3a), 7652 (4.3b, write-downs of financial assets), 7653 (4.3c), 7753 (4.5b, dividends) and 7754 (4.5c) from the year-end adjustments, 7673 (4.6d, the 6 % or 4 % uppräkning on periodiseringsfonder set aside before 2021 and återförda this year, oldest first; 0 with a warning when a fond names no year or its year cannot be told), 7654 (4.6a, schablonintäkt on the opening periodiseringsfonder: statslåneräntan of 30 November the year before the calendar year the räkenskapsår ends in, at least 0.5 %, times whole months / 12, so brutet, short and long years are covered; a year that starts or ends mid-month, or whose rate is not published yet, gets 0 with a warning naming the opening fonder), 7666/7765 (4.9), 7763 (4.14a) and 7670/7770 (4.15/4.16). 7763 is the deficit saved in the year-end flow or the underskottsregister, never read from last year's return: 0 means none was entered, not that none exists. Every other INK2S row and the upplysningar about the årsredovisning (8040/8041 uppdragstagare, 8044/8045 revision) are neither computed nor in the SRU file; they are entered in Skatteverket's e-tjänst.",
      "A period id from another company answers 404 FISCAL_PERIOD_NOT_FOUND.",
    ),
    example={
      "request": {"period_id": "7c2b…"},
      "response": {
        "data": {
          "fiscalYear": {"fiscal_period_id": "7c2b…", "name": "2025", "start": "2025-01-01", "end": "2025-12-31", "isClosed": True},
          "ink2": {"7011": "20250101", "7012": "20251231", "7104": 184200, "7114": 0},
          "ink2r": {"7251": 250000, "7410": 1200000},
          "ink2s": {"7650": 146000, "7651": 38200, "7670": 184200},
          "totals": {"totalAssets": 910000, "totalEquityLiabilities": 910000, "operatingResult": 190000, "aretsResultat": 146000},
          "warnings": [],
          "sru_file": {
            "download": "/api/v1/companies/…/reports/ink2/sru?period_id=7c2b…",
            "content_type": "application/zip",
            "files": ["INFO.SRU", "BLANKETTER.SRU"],
          },
        },
        "meta": _META,
      },
    },
  ),
  input=ReportPeriodInput,
  output=Ink2Output,
  error_codes=(
    "FISCAL_PERIOD_NOT_FOUND",
    "TAX_DECL_INK2_WRONG_LEGAL_FORM",
    "TAX_DECL_GENERATION_FAILED",
  ),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/reports/ink2"),
  mcp=OperationMcpBinding(
    name="gnubok_get_ink2_declaration",
    title="INK2 Declaration (Inkomstdeklaration 2)",
    description="Aktiebolag income tax return for a räkenskapsår: INK2, INK2R (räkenskapsschema) and INK2S (skattemässiga justeringar) by SRU code, with account breakdown and warnings. The SRU files are a v1 download (sru_file.download).",
    keywords=(
      "ink2",
      "inkomstdeklaration",
      "deklaration aktiebolag",
      "ink2r",
      "ink2s",
      "sru",
      "skattemässiga justeringar",
    ),
  ),
  run=_ink2,
)

REPORTS_NE_BILAGA = Operation(
  id="reports.ne-bilaga",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="NE-bilaga (enskild firma): balansräkning B1-B16 and rutor R1-R11 for a räkenskapsår.",
    description="Computes the NE-bilaga rutor R1-R11 from the books before the resultatavslut (försäljning, momsfria intäkter, varuinköp, övriga kostnader, lönekostnader, räntor, avskrivningar, årets resultat) and the balansräkning B1-B16 at the year's end (balans, per BAS kopplingstabell NE_EJ_K1; B10 eget kapital is tillgångar minus skulder), with the per-ruta account breakdown and warnings. The owner's personnummer (the enskild firma's org number) is masked in this JSON; the SRU files, served by GET /reports/ne-bilaga/sru, carry it in full and hold B1-B16, R1-R11 and sida 2 R12-R14 (R13 and R14 are the tax adjustments, as in sida2). Read-only.",
    use_when="Preparing or checking the enskild firma's NE-bilaga after bokslut.",
    do_not_use_for="Aktiebolag (GET /reports/ink2), the egenavgifter / räntefördelning / periodiseringsfond adjustments (MCP gnubok_preview_ef_declaration), or submitting (the owner imports blanketter.sru in Skatteverket's Inkomstdeklaration 1 e-tjänst, Bilagor, Enskild näringsverksamhet (NE), and completes sida 2 there).",
    pitfalls=(
      "Only for enskild firma: another legal form answers 400 TAX_DECL_NE_WRONG_LEGAL_FORM.",
      "companyInfo.orgNumber is masked (last four digits XXXX): take the full number from the SRU file or the company settings, never from this JSON.",
      "R11 (årets resultat) is the booked result; the declaration-only adjustments (egenavgifter, räntefördelning, periodiseringsfond, expansionsfond) are not in it.",
    ),
    example={
      "request": {"period_id": "7c2b…"},
      "response": {
        "data": {
          "fiscalYear": {"fiscal_period_id": "7c2b…", "name": "2025", "start": "2025-01-01", "end": "2025-12-31", "isClosed": True},
          "rutor": {"R1": 480000, "R2": 0, "R3": 0, "R4": 0, "R5": 120000, "R6": 95000, "R7": 0, "R8": 0, "R9": 0, "R10": 12000, "R11": 253000},
          "balans": {"B4": 36000, "B7": 40000, "B9": 210000, "B10": 238000, "B16": 48000},
          "companyInfo": {
            "companyName": "Anna Svensson Konsult",
            "orgNumber": "19800101-XXXX",
            "entityType": "enskild_firma",
            "addressLine1": None,
            "postalCode": None,
            "city": None,
            "email": None,
          },
          "warnings": [],
          "sru_file": {
            "download": "/api/v1/companies/…/reports/ne-bilaga/sru?period_id=7c2b…",
            "content_type": "application/zip",
            "files": ["INFO.SRU", "BLANKETTER.SRU"],
          },
        },
        "meta": _META,
      },
    },
  ),
  input=ReportPeriodInput,
  output=NeBilagaOutput,
  error_codes=(
    "FISCAL_PERIOD_NOT_FOUND",
    "TAX_DECL_NE_WRONG_LEGAL_FORM",
    "TAX_DECL_GENERATION_FAILED",
  ),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/reports/ne-bilaga"),
  mcp=OperationMcpBinding(
    name="gnubok_get_ne_bilaga",
    title="NE-bilaga (Enskild Firma)",
    description="Enskild firma NE-bilaga for a räkenskapsår: balansräkning B1-B16 and rutor R1-R11, with account breakdown and warnings. The owner's personnummer is masked. The SRU files are a v1 download (sru_file.download).",
    keywords=(
      "ne-bilaga",
      "ne bilaga",
      "enskild firma deklaration",
      "näringsverksamhet",
      "sru",
    ),
  ),
  run=_ne_bilaga,
)

REPORTS_INK3 = Operation(
  id="reports.ink3",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="INK3 underlag (ideell förening): INK3R, INK3S and INK3SUF values per ruta for a räkenskapsår.",
    description="The figures an ideell förening types into Skatteverket's e-tjänst Inkomstdeklaration 2, 3 och 4, by field code: INK3R (balance sheet from the closed books; income statement in two columns, enligt redovisningen from the books before the resultatavslut and som ska tas upp/dras av from the company's per-account treatment), INK3S (7.1/7.2, 7.5a and 7.9/7.10 computed, the rest entered) and INK3SUF (entered; part of filing only when the company states the förening is allmännyttig). Overrides the company saved replace the computed figure. filing holds every field with a value. Field codes from Skatteverket's 2026P4 edition, which covers beskattningsperiod 2026P4 to 2027P3. Read-only: nothing is filed and no SRU file exists; the user signs the first page in the e-tjänst.",
    use_when="Preparing or checking an ideell förening's INK3 after bokslut, or answering what goes in a ruta.",
    do_not_use_for="Aktiebolag or ekonomisk förening (GET /reports/ink2), enskild firma (GET /reports/ne-bilaga), deciding whether the förening is allmännyttig (the company states it), or submitting anything to Skatteverket.",
    pitfalls=(
      "Only for ideell förening: another legal form answers 400 TAX_DECL_INK3_WRONG_LEGAL_FORM.",
      "Only räkenskapsår in a covered beskattningsperiod (2026P4 to 2027P3: ending 2026-09-01 to 2027-08-31); others answer 422 TAX_DECL_INK3_PERIOD_NOT_SUPPORTED.",
      "A field with needsInput true has no final figure yet: a shared or unclassified account feeds it. The treatments and overrides are set in the app, not over v1 or MCP.",
      "allmannyttig null means the company has not stated it; INK3SUF is left out of filing until it says yes.",
      "Amounts are whole kronor with öre dropped.",
    ),
    example={
      "request": {"period_id": "7c2b…"},
      "response": {
        "data": {
          "fiscalYear": {"fiscal_period_id": "7c2b…", "name": "2026", "start": "2026-01-01", "end": "2026-12-31", "isClosed": True},
          "beskattningsperiod": "2026P4",
          "allmannyttig": True,
          "sufApplicable": True,
          "filing": {"8650": 42000, "8653": 120000, "8663": 18000, "8673": 120000, "8685": 9000, "8686": 9000, "8695": 9000, "8822": "X"},
          "totals": {"totalAssets": 310000, "totalEquityLiabilities": 310000, "bookkeepingResult": 18000, "taxableResult": 9000, "taxableSurplus": 9000},
          "complete": True,
          "warnings": [],
        },
        "meta": _META,
      },
    },
  ),
  input=ReportPeriodInput,
  output=Ink3Output,
  error_codes=(
    "FISCAL_PERIOD_NOT_FOUND",
    "TAX_DECL_INK3_WRONG_LEGAL_FORM",
    "TAX_DECL_INK3_PERIOD_NOT_SUPPORTED",
    "TAX_DECL_GENERATION_FAILED",
  ),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/reports/ink3"),
  mcp=OperationMcpBinding(
    name="gnubok_get_ink3_underlag",
    title="INK3 Underlag (Inkomstdeklaration 3, ideell förening)",
    description="Ideell förening INK3 underlag for a räkenskapsår: INK3R (both columns), INK3S and INK3SUF by field code, to type into Skatteverket's e-tjänst. Read-only; nothing is filed. Rutor with needsInput wait for the user's figure.",
    keywords=(
      "ink3",
      "inkomstdeklaration 3",
      "ideell förening",
      "förening deklaration",
      "ink3r",
      "ink3s",
      "ink3suf",
      "särskild uppgift",
    ),
  ),
  run=_ink3,
)

REPORTS_KASSAFLODESANALYS = Operation(
  id="reports.kassaflodesanalys",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Kassaflödesanalys (cash flow statement, indirect method) for a räkenskapsår.",
    description="Derives the cash flow statement from the trial balance, with every account in exactly one line: löpande verksamhet (result after financial items, avskrivningar and other non-cash items, changes in receivables, inventory and short-term liabilities, tax paid, koncernbidrag), investeringsverksamhet (acquisitions, disposals at their proceeds, kortfristiga placeringar) and finansieringsverksamhet, reconciled against the actual change in cash (19xx). `statement` holds the same year laid out to K3 chapter 7 (from rörelseresultat; interest and dividends received and paid as separate cash lines; investments per kind and loans gross; the exchange difference on likvida medel apart) with the previous year as `statement.previous`. Bokslut entries are included, only the resultatavslut is left out. Read-only.",
    use_when="Preparing the årsredovisning for a K3 company (or a larger K2 one that includes it), or analysing where the year's cash went.",
    do_not_use_for="Liquidity forecasts or bank balances (GET /reports/trial-balance for 19xx).",
    pitfalls=(
      "lopande.ovriga_poster is the change on accounts outside every BAS range the analysis classifies, named in unclassified_accounts. reconciliation.is_reconciled false means the period's postings do not balance.",
      "A year whose income tax cannot be separated from other taxes answers 422 CASH_FLOW_TAX_ALLOCATION_REQUIRED.",
      "statement.current.amounts is keyed by line (rorelseresultat, erlagd_ranta, upptagna_lan, ...); statement.previous is null when there is no earlier year with activity, and statement.previous_status says why.",
    ),
    example={
      "request": {"period_id": "7c2b…"},
      "response": {
        "data": {
          "fiscal_period_id": "7c2b…",
          "period_start": "2025-01-01",
          "period_end": "2025-12-31",
          "lopande": {"total": 212000},
          "investerings": {"total": -45000},
          "finansierings": {"total": -50000},
          "total_cash_flow": 117000,
          "unclassified_accounts": [],
          "reconciliation": {"is_reconciled": True, "mismatch_amount": 0},
        },
        "meta": _META,
      },
    },
  ),
  input=ReportPeriodInput,
  output=KassaflodesanalysOutput,
  error_codes=(
    "FISCAL_PERIOD_NOT_FOUND",
    "CASH_FLOW_TAX_ALLOCATION_REQUIRED",
    "REPORT_GENERATION_FAILED",
  ),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/reports/kassaflodesanalys"),
  mcp=OperationMcpBinding(
    name="gnubok_get_cash_flow_statement",
    title="Cash Flow Statement (Kassaflödesanalys)",
    description="Kassaflödesanalys for a räkenskapsår (indirect method): löpande, investerings- and finansieringsverksamhet, with a reconciliation against the actual change in liquid funds.",
    keywords=(
      "kassaflödesanalys",
      "kassaflöde",
      "cash flow",
      "finansieringsanalys",
    ),
  ),
  run=_kassaflodesanalys,
)

REPORTS_BOKSLUTSBILAGOR = Operation(
  id="reports.bokslutsbilagor",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Bokslutsbilagor: every balance account at the balansdag with its specification, sign-off and underlag.",
    description="The bokslutsbilagor pärm for one räkenskapsår: each balance account as of the balansdag with its balance, specification or stated balance, who signed it off and when, the attached underlag files with their SHA-256, and the year-end checklist with its state. For an enskild firma the owner's personnummer is masked. Read-only.",
    use_when="Checking which balance accounts are specified and signed off before bokslut, or handing the specification to an auditor.",
    do_not_use_for="The balance sheet figures alone (GET /reports/balance-sheet) or the account reconciliation work itself.",
    pitfalls=(
      "summary.unsigned counts accounts nobody has signed off; signed_other_date were signed against another date than the balansdag.",
      "The PDF of the pärm is in the dashboard; this is the same report as JSON.",
    ),
    example={
      "request": {"period_id": "7c2b…"},
      "response": {
        "data": {
          "company": {"name": "Testbolaget AB", "org_number": "5566778899"},
          "period": {"fiscal_period_id": "7c2b…", "name": "2025", "start": "2025-01-01", "end": "2025-12-31"},
          "summary": {"accounts": 14, "signed_on_balansdag": 12, "signed_other_date": 0, "unsigned": 2, "attachments": 9},
        },
        "meta": _META,
      },
    },
  ),
  input=ReportPeriodInput,
  output=BokslutsbilagorOutput,
  error_codes=(
    "FISCAL_PERIOD_NOT_FOUND",
    "REPORT_GENERATION_FAILED",
  ),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/reports/bokslutsbilagor"),
  mcp=OperationMcpBinding(
    name="gnubok_get_bokslutsbilagor",
    title="Bokslutsbilagor (Balance Specifications)",
    description="Bokslutsbilagor for a räkenskapsår: each balance account at the balansdag with specification, sign-off and underlag hashes, plus the year-end checklist. Use to see what is still unsigned before bokslut.",
    keywords=(
      "bokslutsbilagor",
      "bokslutspärm",
      "avstämningar",
      "balansspecifikation",
      "kontospecifikation",
    ),
  ),
  run=_bokslutsbilagor,
)

REPORTS_PERIODISK_SAMMANSTALLNING = Operation(
  id="reports.periodisk-sammanstallning",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Periodisk sammanställning (EU sales list): per-customer EU sales of goods, services and triangulation.",
    description="Builds the periodisk sammanställning for a month or quarter: one row per EU customer VAT number with varor, tjänster and trepartshandel amounts, plus warnings (missing or invalid VAT numbers, Swedish customers, credit notes), reconciled against the momsdeklaration (rutor 35, 38, 39) for the same dates. The SKV 574008 CSV for upload is served by GET /reports/periodisk-sammanstallning/csv. Read-only.",
    use_when="Before filing the periodisk sammanställning, or checking EU sales per customer against the momsdeklaration.",
    do_not_use_for="The momsdeklaration itself (GET /reports/vat-declaration) or domestic sales.",
    pitfalls=(
      "Warnings with level error block the CSV download (PS_REPORT_CSV_BLOCKED_BY_ERRORS): fix them first.",
      "Amounts are whole kronor, as the CSV takes them.",
      "The CSV also needs the tax contact (name, phone, email) on the company settings.",
    ),
    example={
      "request": {"period_type": "quarterly", "year": 2026, "period": 2},
      "response": {
        "data": {
          "period": {"type": "quarterly", "year": 2026, "period": 2, "start": "2026-04-01", "end": "2026-06-30", "label": "Kvartal 2 2026"},
          "rows": [
            {
              "country": "DE",
              "vatNumber": "123456789",
              "services": 42000,
              "goods": 0,
              "triangulation": 0,
              "customerId": "4f1a…",
              "customerName": "Beispiel GmbH",
              "hasBlockingIssue": False,
            }
          ],
          "warnings": [],
          "totals": {"services": 42000, "goods": 0, "triangulation": 0, "grand": 42000, "rowCount": 1},
        },
        "meta": _META,
      },
    },
  ),
  input=PsPeriodInput,
  output=PeriodiskSammanstallningOutput,
  error_codes=("PS_REPORT_GENERATION_FAILED",),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/reports/periodisk-sammanstallning"),
  mcp=OperationMcpBinding(
    name="gnubok_get_periodisk_sammanstallning",
    title="Periodisk Sammanställning (EU Sales List)",
    description="EU sales list for a month or quarter: per customer VAT number, varor, tjänster and trepartshandel, with blocking warnings and the reconciliation against the momsdeklaration. The SKV CSV is a v1 download.",
    keywords=(
      "periodisk sammanställning",
      "eu-försäljning",
      "eu sales list",
      "skv 5740",
      "omvänd skattskyldighet eu",
    ),
  ),
  run=_periodisk_sammanstallning,
)

REPORTS_BEHANDLINGSHISTORIK = Operation(
  id="reports.behandlingshistorik",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Behandlingshistorik (BFL 5 kap. 11 §): who changed what in the books, and when, for a räkenskapsår.",
    description="The processing history the system documentation must include (BFNAR 2013:2 p. 9.16): verifikationer posted, corrected and reversed, chart of accounts and settings changes, period locks and closings, imports, access changes and program versions, and decisions on bank lines and underlag (category beslut: the suggestions on offer, the one booked, who decided and which agent proposed it), each with time, actor (user, API key, MCP connection, cron) and detail lines. Filter by from_date / to_date inside the period and by one category, as the dashboard report. For an enskild firma the owner's personnummer is masked. Read-only.",
    use_when="An auditor or Skatteverket asks how the books were processed, or you need to know who posted or changed something.",
    do_not_use_for="The raw row-level audit log (GET /audit-trail) or the verifikationslista (GET /reports/journal-register).",
    pitfalls=(
      "from_date and to_date must lie inside the fiscal period (400 VALIDATION_ERROR otherwise).",
      "Bursts of identical changes are collapsed into one event with count > 1.",
      "The statutory PDF, CSV and Excel exports are in the dashboard; this is the same report as JSON.",
    ),
    example={
      "request": {"period_id": "7c2b…", "category": "verifikation"},
      "response": {
        "data": {
          "company": {"name": "Testbolaget AB", "org_number": "5566778899"},
          "period": {"fiscal_period_id": "7c2b…", "name": "2026", "start": "2026-01-01", "end": "2026-12-31"},
          "range": {"from": "2026-01-01", "to": "2026-12-31"},
          "mode": "fiscal_year",
          "total_events": 1,
          "events": [
            {
              "event_id": "entry:9a0b…",
              "occurred_at": "2026-03-02T09:14:00Z",
              "category": "verifikation",
              "code": "journal_entry.committed",
              "event": "Verifikation bokförd",
              "object": "A12",
              "actor": {"type": "api_key", "user_id": None, "label": "Integration"},
              "details": [],
              "source": "journal_entries",
              "count": 1,
            }
          ],
        },
        "meta": _META,
      },
    },
  ),
  input=BehandlingshistorikInput,
  output=BehandlingshistorikOutput,
  error_codes=(
    "FISCAL_PERIOD_NOT_FOUND",
    "VALIDATION_ERROR",
    "REPORT_GENERATION_FAILED",
  ),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/reports/behandlingshistorik"),
  mcp=OperationMcpBinding(
    name="gnubok_get_behandlingshistorik",
    title="Behandlingshistorik (Processing History)",
    description="Behandlingshistorik for a räkenskapsår (BFL 5 kap. 11 §): posted, corrected and reversed verifikationer, settings and kontoplan changes, locks, imports and access, with actor and time. Filter by date range and category.",
    keywords=(
      "behandlingshistorik",
      "ändringshistorik",
      "vem bokförde",
      "systemdokumentation",
      "revision",
    ),
  ),
  run=_behandlingshistorik,
)

REPORTS_KPI = Operation(
  id="reports.kpi",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Business KPIs (nyckeltal) for a fiscal period, as the dashboard shows them.",
    description="Net result, cash position, outstanding and overdue receivables, VAT liability, revenue and expenses, gross margin, expense ratio, average payment days, the monthly trend, the expense composition by BAS class 4-7, the five largest expense accounts and the largest suppliers in SEK. The company's KPI preferences (account overrides for cash and VAT) apply. dim_no + dim_code filter the P&L-side figures to one cost centre or project; balance-side figures stay company-wide. Read-only.",
    use_when="A dashboard or monthly summary needs the same nyckeltal the Fortknox overview shows.",
    do_not_use_for="The full income statement or balance sheet (GET /reports/income-statement, /reports/balance-sheet).",
    pitfalls=(
      "With a dimension filter, cashPosition, receivables, vatLiability and topSuppliers are still company-wide: do not present them as the dimension's.",
      "topSuppliersUnconvertedFxCount counts foreign-currency invoices left out of topSuppliers for lack of a SEK amount.",
      "vatLiability is the moms on the 26xx accounts that no momsredovisning has moved to 2650 or 1650 yet, not ruta 49: moms a booked momsredovisning moved is no longer in it. The declared figure is the vat_payable measure.",
      "dim_no and dim_code must be sent together.",
    ),
    example={
      "request": {"period_id": "7c2b…"},
      "response": {
        "data": {
          "netResult": 184200,
          "cashPosition": 312000,
          "outstandingReceivables": 45000,
          "overdueReceivables": 5000,
          "vatLiability": 18750,
          "totalRevenue": 980000,
          "totalExpenses": 795800,
          "grossMargin": 0.62,
          "expenseRatio": 0.81,
          "avgPaymentDays": 24,
          "periodComplete": False,
          "period": {"start": "2026-01-01", "end": "2026-12-31"},
        },
        "meta": _META,
      },
    },
  ),
  input=KpiInput,
  output=KpiOutput,
  error_codes=(
    "FISCAL_PERIOD_NOT_FOUND",
    "REPORT_GENERATION_FAILED",
  ),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/reports/kpi"),
  run=_kpi,
)

REPORTS_DIMENSION_PNL = Operation(
  id="reports.dimension-pnl",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Resultat per projekt or kostnadsställe: the income statement with one column per dimension value.",
    description="A value-as-column P&L matrix over one SIE dimension (dim_no 6 projekt by default, 1 kostnadsställe, or a custom dimension): each result account's amount per dimension value, an \"(Utan dimension)\" column for untagged amounts, and a Totalt column that equals the resultatrapport for the same window. The window is from_date to to_date (defaults: the period start and end), so one quarter per project is one call. Read-only.",
    use_when="Following up profitability per project or cost centre, for the year or for one quarter or month.",
    do_not_use_for="One value only (GET /reports/income-statement with dim_no and dim_code) or balance accounts (dimensions are P&L-side).",
    pitfalls=(
      "from_date and to_date must lie inside the period. Amounts are the activity inside that window, not balances accumulated from the period start.",
      'Amounts booked without a tag on the dimension land in "(Utan dimension)", not spread over the values.',
      "What the bokslut run posts (source year_end: tax, bokslut depreciation, dispositions, resultatavslut) is left out, tagged or not, exactly as in the resultatrapport.",
    ),
    example={
      "request": {"period_id": "7c2b…", "dim_no": "6", "from_date": "2026-07-01", "to_date": "2026-09-30"},
      "response": {
        "data": {
          "dimension": {"sie_dim_no": "6", "name": "Projekt"},
          "columns": [{"code": "P001", "name": "Projekt Alfa"}],
          "net_total": 184200,
          "period": {"start": "2026-07-01", "end": "2026-09-30"},
        },
        "meta": _META,
      },
    },
  ),
  input=DimensionPnlInput,
  output=DimensionPnlOutput,
  error_codes=(
    "FISCAL_PERIOD_NOT_FOUND",
    "VALIDATION_ERROR",
    "REPORT_GENERATION_FAILED",
  ),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/reports/dimension-pnl"),
  run=_dimension_pnl,
)

REPORTS_DIMENSION_CROSS = Operation(
  id="reports.dimension-cross",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="Result across two dimensions: one dimension's values as rows, another's as columns, one amount per cell.",
    description="A matrix over two SIE dimensions tagged on the same journal lines: rows are dim_a's values, columns dim_b's, each cell the result (or the accounts account_from to account_to) of the lines carrying both tags, with row and column totals. \"(Utan dimension)\" rows and columns (code null) hold the lines without that tag, and total equals the resultatrapport for the same window and accounts. Read the lines behind a cell with GET /reports/dimension-cross/lines. Read-only.",
    use_when="Following up result per region and channel, per project and cost centre, or any two dimensions the books tag, for the year or one quarter or month.",
    do_not_use_for="One dimension (GET /reports/dimension-pnl, accounts as rows) or one value only (GET /reports/income-statement with dim_no and dim_code).",
    pitfalls=_DIMENSION_CROSS_PITFALLS,
    example={
      "request": {"period_id": "7c2b…", "dim_a": "1", "dim_b": "6"},
      "response": {
        "data": {
          "dim_a": {"sie_dim_no": "1", "name": "Kostnadsställe"},
          "dim_b": {"sie_dim_no": "6", "name": "Projekt"},
          "accounts": {"from": RESULTATKONTO_FIRST, "to": RESULTATKONTO_LAST},
          "rows": [{"code": "NORR", "name": "Region Norr"}, {"code": None, "name": None}],
          "columns": [{"code": "WEB", "name": "Webb"}, {"code": None, "name": None}],
          "cells": [[120000, 15000], [0, -40000]],
          "row_totals": [135000, -40000],
          "column_totals": [120000, -25000],
          "total": 95000,
          "period": {"start": "2026-01-01", "end": "2026-12-31"},
        },
        "meta": _META,
      },
    },
  ),
  input=DimensionCrossInput,
  output=DimensionCrossOutput,
  error_codes=(
    "FISCAL_PERIOD_NOT_FOUND",
    "VALIDATION_ERROR",
    "REPORT_NOT_READY",
    "REPORT_GENERATION_FAILED",
  ),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/reports/dimension-cross"),
  mcp=OperationMcpBinding(
    name="gnubok_get_dimension_cross",
    title="Result Across Two Dimensions",
    description="Result per value of one dimension (rows) and another (columns) tagged on the same lines, e.g. region x channel or project x cost centre, with totals equal to the resultatrapport. Optional account range and date window.",
    keywords=(
      "två dimensioner",
      "korstabell",
      "pivot",
      "resultat per region och kanal",
      "projekt och kostnadsställe",
      "dimensioner",
      "cross tab",
      "matrix",
    ),
  ),
  run=_dimension_cross,
)

REPORTS_DIMENSION_CROSS_LINES = Operation(
  id="reports.dimension-cross-lines",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="The journal lines behind one cell of the two-dimension result, a page at a time.",
    description='The lines one cell of GET /reports/dimension-cross sums: same period, window, accounts and entry set, the lines whose dim_a tag is code_a and dim_b tag is code_b (codes compared trimmed; leave a code out for the "(Utan dimension)" row or column). In date and voucher order, at most limit (default 200, at most 1000); pass next.after_date, next.after_voucher and next.after_line back for the next page. Each line names its verifikat (journal_entry_id, voucher_series, voucher_number). Read-only.',
    use_when="Checking what makes up one cell of the two-dimension report.",
    do_not_use_for="All lines of an account (GET /reports/general-ledger).",
    pitfalls=(
      "Send the same dim_a, dim_b, account range and window as the report, or the lines will not add up to the cell.",
      'A code left out means "no tag on that dimension", not "any value".',
    ),
    example={
      "request": {"period_id": "7c2b…", "dim_a": "1", "code_a": "NORR", "dim_b": "6", "code_b": "WEB", "limit": 1},
      "response": {
        "data": {
          "lines": [
            {
              "line_id": "5d1e…",
              "journal_entry_id": "9a0b…",
              "entry_date": "2026-03-02",
              "voucher_series": "A",
              "voucher_number": 12,
              "description": "Bokning 1042",
              "line_description": None,
              "account_number": BUDGET_EXAMPLE_ACCOUNTS["sales"],
              "debit_amount": 0,
              "credit_amount": 4800,
              "dimensions": {"1": "NORR", "6": "WEB"},
            }
          ],
          "has_more": True,
          "next": {"after_date": "2026-03-02", "after_voucher": 12, "after_line": "5d1e…"},
        },
        "meta": _META,
      },
    },
  ),
  input=DimensionCrossLinesInput,
  output=DimensionCrossLinesOutput,
  error_codes=(
    "FISCAL_PERIOD_NOT_FOUND",
    "VALIDATION_ERROR",
    "REPORT_NOT_READY",
    "REPORT_GENERATION_FAILED",
  ),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/reports/dimension-cross/lines"),
  mcp=OperationMcpBinding(
    name="gnubok_get_dimension_cross_lines",
    title="Two-Dimension Result Lines",
    description="The journal lines behind one cell of gnubok_get_dimension_cross (code_a, code_b; leave one out for its untagged row or column), paged, each with its verifikat.",
    keywords=(
      "två dimensioner",
      "verifikat bakom",
      "rader",
      "drill-down",
      "korstabell",
    ),
  ),
  run=_dimension_cross_lines,
)

AUDIT_TRAIL_LIST = Operation(
  id="audit-trail.list",
  kind="read",
  scope="reports:read",
  risk="low",
  reversible=False,
  docs=OperationDocs(
    summary="The audit log: every trigger-recorded change to the books and their settings, newest first.",
    description="Rows the database triggers write on every insert, update and delete of bookkeeping tables (verifikationer and their lines, kontoplan, fiscal periods, settings, suppliers, imports, ...) and on commits, reversals, corrections and locks: action, table, record id, actor (user, API key, MCP connection, cron), description and the old and new row state. Filter by action, table_name, record_id and a created_at window. Cursor pagination: pass next_cursor back as cursor; next_cursor is null on the last page. Read-only: nothing can write the log except the triggers.",
    use_when="Tracing exactly how one record changed (record_id), or exporting the raw log for an auditor.",
    do_not_use_for="The readable processing history for a räkenskapsår (GET /reports/behandlingshistorik).",
    pitfalls=(
      "old_state / new_state are whole row snapshots and can hold personal data (a sole trader's org number is the owner's personnummer, supplier bank details): only an owner or admin of the company receives them (snapshots_included true). Other callers get old_state/new_state null and changed_fields, the column names that changed.",
      "from_date / to_date compare against the created_at timestamp: to_date=2026-01-31 stops at 2026-01-31T00:00:00Z. Pass the next day to include all of the 31st.",
      "The page is in data.entries with data.next_cursor; a cursor that no longer decodes starts from the first page.",
    ),
    example={
      "request": {"table_name": "journal_entries", "limit": 1},
      "response": {
        "data": {
          "entries": [
            {
              "id": "0d5e…",
              "action": "COMMIT",
              "table_name": "journal_entries",
              "record_id": "9a0b…",
              "actor_type": "api_key",
              "actor_label": "Integration",
              "description": "Verifikation A12 bokförd",
              "old_state": None,
              "new_state": {"status": "posted"},
              "created_at": "2026-03-02T09:14:00Z",
            }
          ],
          "next_cursor": "eyJ0cyI6…",
        },
        "meta": _META,
      },
    },
  ),
  input=AuditTrailInput,
  output=AuditTrailOutput,
  error_codes=("REPORT_GENERATION_FAILED",),
  http=OperationHttpBinding(method="GET", path="/api/v1/companies/:companyId/audit-trail"),
  run=_trail_list,
)


FILING_REPORT_OPERATIONS: tuple[Operation, ...] = (
  REPORTS_INK2,
  REPORTS_NE_BILAGA,
  REPORTS_INK3,
  REPORTS_KASSAFLODESANALYS,
  REPORTS_BOKSLUTSBILAGOR,
  REPORTS_PERIODISK_SAMMANSTALLNING,
  REPORTS_BEHANDLINGSHISTORIK,
  REPORTS_KPI,
  REPORTS_DIMENSION_PNL,
  REPORTS_DIMENSION_CROSS,
  REPORTS_DIMENSION_CROSS_LINES,
  AUDIT_TRAIL_LIST,
)
