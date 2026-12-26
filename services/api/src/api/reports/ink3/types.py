"""The shapes of the INK3 underlag, as the wire carries them (port of src/lib/reports/ink3/types.ts)."""

from typing import Literal, TypedDict

from api.reports.ink3.field_table import Ink3Blankett, Ink3Column, Ink3Datatyp

# How the company says an income or cost account relates to the taxable activity (split per account): exempt accounts stay out of
# the "som ska tas upp/dras av" column, taxable accounts go in whole, and shared accounts need the user's own figure on the ruta.
Ink3Treatment = Literal["exempt", "taxable", "shared"]
INK3_TREATMENTS: tuple[Ink3Treatment, ...] = ("exempt", "taxable", "shared")

# Whole kronor, a ticked box, or short text.
Ink3FieldValue = int | float | bool | str

# books: read from the ledger. computed: arithmetic on other fields, or the periodiseringsfond schablonintäkt (7.5a). input:
# entered by the user (the rest of INK3S, all of INK3SUF). override: the user's figure in place of a books or computed value.
Ink3FieldSource = Literal["books", "computed", "input", "override"]

# shared_account: only the user knows the taxable part. unclassified_account: an account with a balance has no treatment yet.
# not_computable: e.g. no schablonintäkt rate for the year.
Ink3NeedsInputReason = Literal["shared_account", "unclassified_account", "not_computable"]


class Ink3AccountLine(TypedDict):
  accountNumber: str
  accountName: str
  # Whole kronor, in the field's own sign (a cost is positive in a minus box).
  amount: int
  # Set on the INK3R income statement lines only.
  treatment: Ink3Treatment | None


class Ink3Field(TypedDict):
  code: str
  blankett: Ink3Blankett
  ruta: str | None
  label: str
  column: Ink3Column | None
  sign: Literal["+", "-", "*"] | None
  datatyp: Ink3Datatyp
  # What to type into the e-tjänst: the override when there is one. None for an empty input.
  value: Ink3FieldValue | None
  # What the books or the arithmetic give before any override; None for a pure input.
  computed: int | None
  source: Ink3FieldSource
  # False only for the sums, which follow their parts.
  overridable: bool
  needsInput: bool
  needsInputReason: Ink3NeedsInputReason | None
  accounts: list[Ink3AccountLine]


class Ink3ClassifiableAccount(TypedDict):
  """An income or cost account the company classifies for the taxable column."""

  accountNumber: str
  accountName: str
  # The INK3R ruta the account's balance lands on, e.g. '6.4'.
  ruta: str
  # Whole kronor, positive in the account's own box.
  amount: int
  treatment: Ink3Treatment | None


class Ink3Totals(TypedDict):
  totalAssets: int
  totalEquityLiabilities: int
  # 6.20: årets resultat enligt bokföringen (vinst positive).
  bookkeepingResult: int | float
  # 6.21: justerat resultat (vinst positive).
  taxableResult: int | float
  # 7.9 minus 7.10: överskott positive, underskott negative.
  taxableSurplus: int | float


class Ink3Result(TypedDict):
  # Every field of the pinned table, in Skatteverket's order (INK3R, INK3S, INK3SUF).
  fields: list[Ink3Field]
  # Field code to the value to file, for every field with something in it: non-zero amounts, ticked boxes ('X') and text. INK3SUF
  # only when it applies. The shape an SRU bilaga would serialise.
  filing: dict[str, int | float | str]
  # Income and cost accounts with a balance in the taxable column's rutor.
  accounts: list[Ink3ClassifiableAccount]
  totals: Ink3Totals
  # True when the allmännyttig statement is made and no field waits for input.
  complete: bool
  # INK3SUF belongs in the underlag only when the user states the förening is allmännyttig.
  sufApplicable: bool
  warnings: list[str]


class Ink3FiscalYear(TypedDict):
  id: str
  name: str
  start: str
  end: str
  isClosed: bool


class Ink3FieldTableRef(TypedDict):
  # The SKV269 edition whose field codes the figures follow.
  beskattningsperiod: str
  files: list[str]


class Ink3CompanyInfo(TypedDict):
  companyName: str
  orgNumber: str | None


class Ink3Underlag(Ink3Result):
  fiscalYear: Ink3FiscalYear
  # The beskattningsperiod the räkenskapsår belongs to, e.g. '2027P1'.
  beskattningsperiod: str
  fieldTable: Ink3FieldTableRef
  companyInfo: Ink3CompanyInfo
  # The user's own statement; None until stated. The product never decides it.
  allmannyttig: bool | None


class Ink3Inputs(TypedDict):
  """What the company has entered for one räkenskapsår (table ink3_underlag_inputs)."""

  allmannyttig: bool | None
  accountTreatments: dict[str, Ink3Treatment]
  fieldOverrides: dict[str, Ink3FieldValue]
