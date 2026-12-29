"""SIE import job schemas at the top of lib/api/schemas.ts."""

from typing import Annotated, Literal

from pydantic import AfterValidator

from api.common.api_schemas._shared import AccountNumber, Uuid, literal_or
from api.common.invariants.account_number import ACCOUNT_NUMBER_MESSAGE, ACCOUNT_NUMBER_RE
from api.common.js_json import js_stringify
from api.common.zod import OMIT, RefineCtx, ZBool, ZNumber, ZodModel, ZString, gte, lte, max_len, min_len, regex, trim, zod_output
from api.vat.service import AccountVatTreatment


class _SieAccount(ZodModel):
  number: AccountNumber
  name: Annotated[ZString, max_len(500)]


class SIECreateAccountsSchema(ZodModel):
  accounts: Annotated[list[_SieAccount], min_len(1), max_len(10_000)]


type _Series = Annotated[ZString, trim(), min_len(1), max_len(16)]


class SIEJobOptionsSchema(ZodModel):
  createFiscalPeriod: ZBool = True
  importOpeningBalances: ZBool = True
  importTransactions: ZBool = True
  voucherSeries: _Series = OMIT
  openingBalanceSeries: _Series = OMIT
  updateAccountNames: ZBool = True
  markImportedNoDocRequired: ZBool = False
  # Create only the accounts the file uses (#63). Optional, not defaulted: a job submitted without it keeps its input.
  onlyUsedAccounts: ZBool = OMIT
  # 'append' adds only the file's vouchers the year's import does not hold, as their own batch (issue #108).
  onExistingPeriod: Literal["block", "replace", "append"] = "block"
  supersedesImportId: Uuid = OMIT
  # Append only: also book the vouchers that match a posted entry's date and lines but carry no source number.
  includePossibleDuplicates: ZBool = OMIT
  # Append only: a source series the year does not use yet, booked in another series instead ({"K": "A"}).
  seriesMap: dict[_Series, _Series] = OMIT
  # The file's #ORGNR is not the company's and the user said import anyway (a submit-time gate only).
  confirmOrgNumberMismatch: ZBool = OMIT


class SIEImportFlagsSchema(ZodModel):
  """The import's what-to-bring flags as the job reads them (SIEJobOptionsSchema.pick): an omitted flag takes the
  job's own default."""

  createFiscalPeriod: ZBool = True
  importOpeningBalances: ZBool = True
  importTransactions: ZBool = True
  updateAccountNames: ZBool = True


class SIEAppendPlanOptionsSchema(ZodModel):
  """The options the append plan reads (SIEJobOptionsSchema.pick); every other import option is the job's."""

  includePossibleDuplicates: ZBool = OMIT
  voucherSeries: _Series = OMIT
  seriesMap: dict[_Series, _Series] = OMIT


_account_number_check = regex(ACCOUNT_NUMBER_RE, ACCOUNT_NUMBER_MESSAGE).func


class SIEJobMappingSchema(ZodModel):
  sourceAccount: Annotated[ZString, min_len(1), max_len(40)]
  sourceName: Annotated[ZString, max_len(500)]
  # The chart and worker's account-number rule (custom accounts too), or '' for an unmapped account.
  targetAccount: Annotated[ZString, AfterValidator(literal_or(_account_number_check))]
  targetName: Annotated[ZString, max_len(500)]
  confidence: Annotated[ZNumber, gte(0), lte(1)]
  matchType: Literal["exact", "name", "class", "manual", "bas_range"]
  isOverride: ZBool = False
  defaultVatTreatment: AccountVatTreatment | None = None
  defaultVatRate: Annotated[ZNumber, gte(0), lte(100)] | None = None
  vatTreatmentSuggested: ZBool = OMIT
  vatTreatmentReviewed: ZBool = OMIT
  requiresVatTreatmentReview: ZBool = OMIT


def _dedupe_mappings(mappings: list[SIEJobMappingSchema]) -> list[SIEJobMappingSchema]:
  """Conflicting definitions of one #KONTO are refused; identical repeats collapse to one (a JS Map: the first
  position, the last value)."""
  ctx = RefineCtx()
  sources: dict[str, str] = {}
  for index, mapping in enumerate(mappings):
    serialized = js_stringify(zod_output(mapping))
    previous = sources.get(mapping.sourceAccount)
    if previous is not None and previous != serialized:
      ctx.add(f"Konto {mapping.sourceAccount} har motstridiga kontomappningar.", [index, "sourceAccount"])
    sources[mapping.sourceAccount] = serialized
  ctx.done()
  unique: dict[str, SIEJobMappingSchema] = {}
  for mapping in mappings:
    unique[mapping.sourceAccount] = mapping
  return list(unique.values())


type SIEJobMappingsSchema = Annotated[list[SIEJobMappingSchema], max_len(10_000), AfterValidator(_dedupe_mappings)]


class SIEJobActionSchema(ZodModel):
  action: Literal["resume", "undo"]
