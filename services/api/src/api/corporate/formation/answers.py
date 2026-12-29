"""The founder's answers for a new aktiebolag with cash share capital (port of src/lib/formation/answers.ts): the values
verksamt.se's "Registrera aktiebolag med pengar" asks for, plus the few Skatteverket and bank choices that shape the
package. Stored as jsonb on `company_formations.answers`, in the TS's own key names; personnummer are sealed before they
are stored (see `store.py`), so this schema validates the plain shape the browser sends and the server seals.

`Answers` and `Party` are the parsed values as plain JSON objects (`parse_answers`)."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Annotated, Any, Final, Literal, get_args

from pydantic import BeforeValidator, Field

from api.common.zod import OMIT, ZBool, ZInt, ZodModel, ZString, gte, js_trim, length, lte, max_len, min_len, parse, regex, trim, zod_output
from api.money import round_ore

MIN_SHARE_CAPITAL: Final = 25_000
# verksamt.se's own default for a simple filing: 500 shares at 50 kr.
DEFAULT_SHARE_COUNT: Final = 500
MAX_FOUNDERS: Final = 3
MAX_NAME_PROPOSALS: Final = 4

type BankId = Literal["seb", "swedbank", "handelsbanken", "nordea", "danske", "lunar", "svea", "other"]
BANKS: Final[tuple[BankId, ...]] = get_args(BankId.__value__)
type RoleKey = Literal["ledamot", "suppleant", "ordforande", "vd"]
ROLE_KEYS: Final[tuple[RoleKey, ...]] = get_args(RoleKey.__value__)
type SignatoryRule = Literal["board", "board_or_each", "board_or_two"]
SIGNATORY_RULES: Final[tuple[SignatoryRule, ...]] = get_args(SignatoryRule.__value__)

type Answers = dict[str, Any]
type Party = dict[str, Any]

type _Text40 = Annotated[ZString, trim(), max_len(40)]
type _Text80 = Annotated[ZString, trim(), max_len(80)]
type _Text120 = Annotated[ZString, trim(), max_len(120)]
type _Text160 = Annotated[ZString, trim(), max_len(160)]
type _Text200 = Annotated[ZString, trim(), max_len(200)]
type _PartyId = Annotated[ZString, min_len(1), max_len(40)]
type _Shares = Annotated[ZInt, gte(0), lte(100_000_000)]


def _null() -> Any:
  """`.nullable().default(null)`: a default the parsed answers carry, unlike an optional key's (OMIT)."""
  return None


class PersonSchema(ZodModel):
  id: _PartyId
  type: Literal["person"]
  name: _Text120
  # What the founder typed (10 or 12 digits). The server never stores it: it seals a valid number into
  # `personnummerSealed` and answers the browser with this field empty and `personnummerLast4` set.
  personnummer: Annotated[ZString, trim(), max_len(20)] = ""
  # The last four digits of the sealed number, for display.
  personnummerLast4: Annotated[ZString, length(4), regex(r"^\d+$")] = OMIT
  # AES-GCM sealed 12-digit personnummer. Server-side only, stripped before any answer leaves it.
  personnummerSealed: Annotated[ZString, max_len(400)] = OMIT
  email: _Text200 = ""
  # Shares this person subscribes for; 0 = not a founder.
  shares: _Shares = 0
  roles: Annotated[list[RoleKey], max_len(4)] = Field(default_factory=list)


class CompanyFounderSchema(ZodModel):
  id: _PartyId
  type: Literal["company"]
  name: _Text200
  orgNumber: Annotated[ZString, trim(), max_len(20)]
  # Names of the people who sign for that company.
  signatories: Annotated[list[_Text120], max_len(4)] = Field(default_factory=list)
  shares: _Shares = 0
  # People who ultimately control that company, for the beneficial-owner report.
  controlledBy: Annotated[list[_Text120], max_len(4)] = Field(default_factory=list)


type PartySchema = Annotated[PersonSchema | CompanyFounderSchema, Field(discriminator="type")]


class AddressSchema(ZodModel):
  co: _Text120 = ""
  street: _Text160 = ""
  postalCode: Annotated[ZString, trim(), max_len(10)] = ""
  city: _Text80 = ""


class ContactSchema(ZodModel):
  name: _Text120 = ""
  email: _Text200 = ""
  phone: _Text40 = ""


class CapitalSchema(ZodModel):
  amount: Annotated[ZInt, gte(0), lte(1_000_000_000)] = MIN_SHARE_CAPITAL
  shares: Annotated[ZInt, gte(1), lte(100_000_000)] = DEFAULT_SHARE_COUNT


class AuditorSchema(ZodModel):
  has: ZBool = False
  name: _Text160 = ""


class TaxSchema(ZodModel):
  expectedTurnover: Annotated[ZInt, gte(0), lte(1_000_000_000)] | None = Field(default_factory=_null)
  expectedProfit: Annotated[ZInt, gte(-1_000_000_000), lte(1_000_000_000)] | None = Field(default_factory=_null)
  ownerSalary: Literal["now", "later", "no"] = "later"
  vatPeriod: Literal["quarter", "month", "year"] = "quarter"


class FormationAnswersSchema(ZodModel):
  # Python's True equals 1; z.literal(1) refuses it.
  version: Annotated[Literal[1], BeforeValidator(lambda value: None if value is True else value)] = 1
  names: Annotated[list[_Text120], max_len(MAX_NAME_PROPOSALS)] = Field(default_factory=lambda: [""])
  # The rest of the sentence after "Aktiebolaget ska bedriva".
  description: Annotated[ZString, trim(), max_len(1000)] = ""
  # The municipality (kommun) where the board has its seat.
  seat: _Text80 = ""
  address: AddressSchema = Field(default_factory=AddressSchema)
  companyEmail: _Text200 = ""
  contact: ContactSchema = Field(default_factory=ContactSchema)
  capital: CapitalSchema = Field(default_factory=CapitalSchema)
  parties: Annotated[list[PartySchema], max_len(12)] = Field(default_factory=list)
  signatoryRule: SignatoryRule = "board"
  auditor: AuditorSchema = Field(default_factory=AuditorSchema)
  # First month of the fiscal year, 1 = January (calendar year).
  fiscalYearStartMonth: Annotated[ZInt, gte(1), lte(12)] = 1
  # Run the first fiscal year to the second year-end (up to 18 months) instead of the first.
  extendFirstYear: ZBool = False
  noticeByEmail: ZBool = True
  bank: BankId | None = Field(default_factory=_null)
  tax: TaxSchema = Field(default_factory=TaxSchema)


def parse_answers(raw: Any) -> Answers:
  """formationAnswersSchema.parse(raw); raises ZodValidationError."""
  return dict(zod_output(parse(FormationAnswersSchema, raw)))


def empty_answers() -> Answers:
  return parse_answers({})


def persons(a: Answers) -> list[Party]:
  return [p for p in a["parties"] if p["type"] == "person"]


def founders(a: Answers) -> list[Party]:
  return [p for p in a["parties"] if p["shares"] > 0]


def has_role(p: Mapping[str, Any], role: RoleKey) -> bool:
  return p["type"] == "person" and role in p["roles"]


def board_members(a: Answers) -> list[Party]:
  return [p for p in persons(a) if "ledamot" in p["roles"]]


def deputies(a: Answers) -> list[Party]:
  return [p for p in persons(a) if "suppleant" in p["roles"]]


def primary_name(a: Answers) -> str:
  """The proposed name, or a neutral placeholder before one is given."""
  return next((js_trim(n) for n in a["names"] if js_trim(n)), "Aktiebolaget")


def quota_value(a: Answers) -> Decimal:
  """Quota value per share in kronor (aktiekapital / antal aktier), öre precision."""
  capital = a["capital"]
  if capital["shares"] <= 0:
    return Decimal(0)
  # The TS's double division, whose shortest digits roundOre rounds.
  return round_ore(capital["amount"] / capital["shares"])
