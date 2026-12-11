"""The legal-form registry (port of src/lib/company/forms/: types.ts, index.ts and the five se-*.ts profiles).

What the ledger knows about one legal form, one profile per form. Contract: docs/LEGAL-FORMS.md. A form is data (one
profile per form); a capability is the API (a field on the profile). Code asks what a company can do and never which
form it is. The fields describe what THIS PRODUCT does for the form, not what the law says in general:
`filings.income_return` is None for a form whose return is not modelled yet, even when the statute names one.

Readers go through api.companies.entity_type, which adds the runtime check for a corrupt string. Kept free of
api.common imports: api.common.invariants reads this package while it is still initializing.
"""

from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Literal

type EntityTypeCode = Literal["enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening", "bostadsrattsforening"]
type AccountingFramework = Literal["K1", "K2", "K3"]
type IncomeReturn = Literal["INK2", "NE", "INK3"] | None


@dataclass(frozen=True, slots=True)
class Identity:
  # Whether the company's org number is the owner's personnummer.
  org_id: Literal["personnummer", "organisationsnummer"]


@dataclass(frozen=True, slots=True)
class FiscalYear:
  # BFL 3 kap 1 §: a fysisk person is bound to the calendar year.
  calendar_only: bool


@dataclass(frozen=True, slots=True)
class Bookkeeping:
  default_method: Literal["cash", "accrual"]
  # Regelverk label for the 5 000 kr accrual threshold (K1: may stay unperiodised).
  simplified_regelverk: Literal["K1", "K2"]
  # Which column of a booking template the form reads: the base column is written for an enskild firma, `_ab`
  # overrides it for an aktiebolag.
  template_column: Literal["base", "ab"]
  # Ledger accounts the form may run its skattekonto on, the default first: 1630 for every form, 2012 (eget kapital)
  # as the alternative for an enskild firma. The company's choice is company_settings.skattekonto_account.
  skattekonto_accounts: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Settlement:
  withdrawal: str
  contribution: str


@dataclass(frozen=True, slots=True)
class Equity:
  # Account the year's net result is closed to.
  closing: str
  closing_name: str
  # Account the prior year's result is moved to at the next year start; None when the form closes straight into
  # equity.
  prior_year_carry: str | None
  # Account earlier years' results are balanced to once the annual meeting has decided (balanserat resultat).
  retained: str
  # Whether someone owns the company (egna uttag, aktieägare). A förening has members, not owners.
  has_owners: bool
  # Money settled with the owner or member: EF 2013/2018, AB 2893, förening 2890.
  settlement: Settlement
  # Bound equity is member capital (medlemsinsatser 2083, förlagsinsatser 2084) rather than aktiekapital 2081.
  member_capital: bool
  # ÅRL 4 kap. 2 § andra stycket: capitalised own development expenditure needs the same amount moved from free
  # equity to a fond för utvecklingsutgifter (2089). Aktiebolag and ekonomisk förening.
  development_fund: bool
  # Fond för yttre underhåll, a bundet post of its own moved only by omföring (K3 38.14-38.15, BRL 9 kap. 5 §): BAS
  # 2088 for a bostadsrättsförening, None for a form without one.
  maintenance_fund: str | None
  # The company keeps an aktiebok (ABL 5 kap.), with shareholders whose votes decide the verkliga huvudmän:
  # aktiebolag only.
  share_register: bool


@dataclass(frozen=True, slots=True)
class Filings:
  # The income return the product prepares for the form; None when none is modelled.
  income_return: IncomeReturn
  # Whether the year-end books the year's income tax as a liability (AB 2510/8910).
  books_current_tax: bool
  # Periodiseringsfond and överavskrivningar proposals in the year-end wizard.
  corporate_tax_dispositions: bool
  # Whether the product prepares an årsredovisning for the form.
  arsredovisning: bool
  # Frameworks the product offers the form.
  frameworks: tuple[AccountingFramework, ...]
  # Whether a Bolagsverket iXBRL taxonomy covers the form's årsredovisning (K2 AB only today).
  ixbrl: bool
  # Whether the product's K3 årsredovisning document is built for the form (the mindre aktiebolag's: ABL equity,
  # förvaltningsberättelse and disclosure matrix). False: a K3 report of the form stays a granskningsutkast, never
  # locked and never offered on paper.
  k3_document: bool
  # A revisor is required whatever the size (EFL 8 kap. 1 §); an AB may opt out below ABL 9 kap. 1 §.
  auditor_always_required: bool
  # The förenklat årsbokslut (BFL 6 kap. 3 § andra stycket, 6 §) the product prepares for the form, named by the BFN
  # allmänt råd whose uppställningsform it follows; None when none. BFNAR 2006:1 (enskild firma) can join later.
  forenklat_arsbokslut: Literal["BFNAR 2010:1"] | None
  # The provision that has the revisor make a hänvisning to the revisionsberättelse on the årsredovisning (the
  # revisorspåteckning), as the PDF cites it. None when no statute has the form's revisor make one: the PDF then cites
  # nothing rather than another form's law.
  revisorspateckning_lagrum: str | None
  # When the årsredovisning must hold a kassaflödesanalys (ÅRL 2 kap. 1 § andra stycket): 'always' for a
  # bostadsrättsförening, 'larger' for a form that needs one only as a större företag, None when the product prepares
  # no årsredovisning for the form.
  cash_flow_statement: Literal["always", "larger"] | None
  # The förvaltningsberättelse carries the bostadsrättsförening key ratios for four years (ÅRL 6 kap. 3 a §, K3
  # 38.3-38.11).
  housing_key_ratios: bool


@dataclass(frozen=True, slots=True)
class Glossary:
  """Swedish nouns that differ by law, for labels that name the thing on its own. Sentences stay form-neutral."""

  # Definite form: "bolaget", "föreningen", "firman".
  entity: str
  # Indefinite singular, capitalised as a label: "Ägare", "Medlem".
  owner: str
  # The annual meeting, or None when the form has none.
  meeting: str | None


@dataclass(frozen=True, slots=True)
class LegalFormProfile:
  # ISO 3166-1 alpha-2. Fixed until a second country exists.
  jurisdiction: Literal["SE"]
  # DB value and v1 API value. Never renamed.
  code: EntityTypeCode
  # Statutory Swedish name, shown as-is in both locales.
  label: str
  identity: Identity
  fiscal_year: FiscalYear
  bookkeeping: Bookkeeping
  equity: Equity
  filings: Filings
  glossary: Glossary
  # Accounted's `NEXT_PUBLIC_*` variable that gates creation while the form is in beta; None when the form is open to
  # everyone. The read lives in api.companies.entity_type.
  creation_flag: str | None = None


@dataclass(frozen=True, slots=True)
class PlannedLegalForm:
  """A form we are asked for and have scoped but cannot create yet: a "kommer snart" stop in the onboarding picker."""

  jurisdiction: Literal["SE"]
  # Future EntityType value; not a member of the union until it ships.
  code: str
  label: str
  # Public tracker or PR, when there is one.
  reference: str | None = None


# Enskild firma: a fysisk person who runs a business under their own personnummer.
SE_ENSKILD_FIRMA = LegalFormProfile(
  jurisdiction="SE",
  code="enskild_firma",
  label="Enskild firma",
  identity=Identity(org_id="personnummer"),
  fiscal_year=FiscalYear(calendar_only=True),
  # BFNAR 2006:1 (K1, förenklat årsbokslut).
  bookkeeping=Bookkeeping(
    default_method="cash",
    simplified_regelverk="K1",
    template_column="base",
    # 1630 by default (full BAS 2026); 2012 Avräkning för skatter och avgifter (skattekonto) in eget kapital when the
    # firm runs it there (BAS K1 chart, Fortnox, Björn Lundén): the firm shares its skattekonto with the owner (PH 175).
    skattekonto_accounts=("1630", "2012"),
  ),
  equity=Equity(
    closing="2010",
    closing_name="Eget kapital",
    prior_year_carry=None,
    retained="2010",
    has_owners=True,
    settlement=Settlement(withdrawal="2013", contribution="2018"),
    member_capital=False,
    development_fund=False,
    maintenance_fund=None,
    share_register=False,
  ),
  filings=Filings(
    income_return="NE",
    books_current_tax=False,
    corporate_tax_dispositions=False,
    arsredovisning=False,
    frameworks=("K1",),
    ixbrl=False,
    k3_document=False,
    auditor_always_required=False,
    forenklat_arsbokslut=None,
    revisorspateckning_lagrum=None,
    cash_flow_statement=None,
    housing_key_ratios=False,
  ),
  glossary=Glossary(entity="firman", owner="Ägare", meeting=None),
)

# Aktiebolag: a juridisk person owned by shareholders, taxed through INK2.
SE_AKTIEBOLAG = LegalFormProfile(
  jurisdiction="SE",
  code="aktiebolag",
  label="Aktiebolag",
  identity=Identity(org_id="organisationsnummer"),
  fiscal_year=FiscalYear(calendar_only=False),
  # BFNAR 2016:10 (K2) is the simplified ruleset an AB prepares under.
  bookkeeping=Bookkeeping(default_method="accrual", simplified_regelverk="K2", template_column="ab", skattekonto_accounts=("1630",)),
  equity=Equity(
    closing="2099",
    closing_name="Årets resultat",
    prior_year_carry="2098",
    retained="2091",
    has_owners=True,
    settlement=Settlement(withdrawal="2893", contribution="2893"),
    member_capital=False,
    development_fund=True,
    maintenance_fund=None,
    share_register=True,
  ),
  filings=Filings(
    income_return="INK2",
    books_current_tax=True,
    corporate_tax_dispositions=True,
    arsredovisning=True,
    frameworks=("K2", "K3"),
    ixbrl=True,
    k3_document=True,
    auditor_always_required=False,
    forenklat_arsbokslut=None,
    revisorspateckning_lagrum="ABL 9 kap. 28 §",
    cash_flow_statement="larger",
    housing_key_ratios=False,
  ),
  glossary=Glossary(entity="bolaget", owner="Ägare", meeting="årsstämma"),
)

# Ideell förening: a juridisk person with members and no owners. Result closes to 2069 and is carried to 2068 at the
# next year start (the AB 2099/2098 pair on the BAS 2060-2069 group). Money settled with a member is a plain
# short-term liability on 2890. The return is INK3, prepared as an underlag (lib/reports/ink3, #47): the figures to
# type into Skatteverket's e-tjänst, no SRU file. Årsredovisning is not modelled (#2072 step 2). The year-end document
# is the förenklat årsbokslut in the BFNAR 2010:1 bilaga 2 layout.
SE_IDEELL_FORENING = LegalFormProfile(
  jurisdiction="SE",
  code="ideell_forening",
  label="Ideell förening",
  creation_flag="NEXT_PUBLIC_IDEELL_FORENING_ENABLED",
  identity=Identity(org_id="organisationsnummer"),
  fiscal_year=FiscalYear(calendar_only=False),
  # BFNAR 2010:1 (K1 for ideella föreningar).
  bookkeeping=Bookkeeping(default_method="accrual", simplified_regelverk="K1", template_column="base", skattekonto_accounts=("1630",)),
  equity=Equity(
    closing="2069",
    closing_name="Årets resultat",
    prior_year_carry="2068",
    retained="2067",
    has_owners=False,
    settlement=Settlement(withdrawal="2890", contribution="2890"),
    member_capital=False,
    development_fund=False,
    maintenance_fund=None,
    share_register=False,
  ),
  filings=Filings(
    income_return="INK3",
    books_current_tax=False,
    corporate_tax_dispositions=False,
    arsredovisning=False,
    frameworks=("K1",),
    ixbrl=False,
    k3_document=False,
    auditor_always_required=False,
    forenklat_arsbokslut="BFNAR 2010:1",
    revisorspateckning_lagrum=None,
    cash_flow_statement=None,
    housing_key_ratios=False,
  ),
  glossary=Glossary(entity="föreningen", owner="Medlem", meeting="årsmöte"),
)

# Ekonomisk förening: a juridisk person with members, not owners, taxed through INK2 like an aktiebolag (IL 65 kap.
# 10 §). Result closes to 2099 and carries to 2098. Bound equity is member capital (EFL 10-11 kap.) and money settled
# with a member is a plain liability on 2890. Every ekonomisk förening prepares an årsredovisning (BFL 6 kap. 1 §) and
# must have a revisor whatever its size (EFL 8 kap. 1 §). K3 is permitted by law but not offered yet.
SE_EKONOMISK_FORENING = LegalFormProfile(
  jurisdiction="SE",
  code="ekonomisk_forening",
  label="Ekonomisk förening",
  creation_flag="NEXT_PUBLIC_EKONOMISK_FORENING_ENABLED",
  identity=Identity(org_id="organisationsnummer"),
  fiscal_year=FiscalYear(calendar_only=False),
  # A juridisk person with employees books like an aktiebolag; owner accounts in that column become 2890.
  bookkeeping=Bookkeeping(default_method="accrual", simplified_regelverk="K2", template_column="ab", skattekonto_accounts=("1630",)),
  equity=Equity(
    closing="2099",
    closing_name="Årets resultat",
    prior_year_carry="2098",
    retained="2091",
    has_owners=False,
    settlement=Settlement(withdrawal="2890", contribution="2890"),
    member_capital=True,
    development_fund=True,
    maintenance_fund=None,
    share_register=False,
  ),
  filings=Filings(
    income_return="INK2",
    books_current_tax=True,
    corporate_tax_dispositions=True,
    arsredovisning=True,
    frameworks=("K2",),
    ixbrl=False,
    # The K3 document's equity specification follows the aktiebolag's.
    k3_document=False,
    auditor_always_required=True,
    forenklat_arsbokslut=None,
    revisorspateckning_lagrum="8 kap. 32 § lagen om ekonomiska föreningar",
    cash_flow_statement="larger",
    housing_key_ratios=False,
  ),
  glossary=Glossary(entity="föreningen", owner="Medlem", meeting="föreningsstämma"),
)

# Bostadsrättsförening (port of se-bostadsrattsforening.ts): an ekonomisk förening whose purpose is to grant its members
# bostadsrätt (BRL 1 kap. 2 §), so the profile starts from the ekonomisk förening's and states only what differs.
# Members, not owners; the result closes to 2099 and carries to 2098; bundet eget kapital is the members' insatser
# (2083) and the fond för yttre underhåll (2088), its own post moved only by omföring (K3 38.14-38.15).
#
# K3 is the only framework for financial years starting after 2025-12-31 (BFNAR 2025:2, 1.1A e; K3 kapitel 38). The
# årsredovisning always holds a kassaflödesanalys (ÅRL 2 kap. 1 § andra stycket) and the key ratios of ÅRL 6 kap. 3 a §
# for four years; a revisor is required as in every ekonomisk förening; filing is on paper.
#
# What the product does not model yet, and so answers conservatively:
# - The income return. A privatbostadsföretag (äkta förening, IL 2 kap. 17 §) is not taxed on its property income (IL
#   39 kap. 25 §), so the INK2 the product builds from the whole result would be wrong: `income_return` is None and the
#   year-end books no tax and proposes no periodiseringsfond. An oäkta förening is taxed like an ekonomisk förening;
#   that branch waits for the äkta/oäkta profile.
# - Upplåtelseavgifter have no BAS account and are not seeded.
#
# Behind NEXT_PUBLIC_BOSTADSRATTSFORENING_ENABLED (FORTKNOX_BOSTADSRATTSFORENING_ENABLED, default off) until the
# surfaces in docs/LEGAL-FORMS.md "What supported means" are green.
SE_BOSTADSRATTSFORENING = replace(
  SE_EKONOMISK_FORENING,
  code="bostadsrattsforening",
  label="Bostadsrättsförening",
  creation_flag="NEXT_PUBLIC_BOSTADSRATTSFORENING_ENABLED",
  equity=replace(SE_EKONOMISK_FORENING.equity, maintenance_fund="2088"),
  filings=replace(
    SE_EKONOMISK_FORENING.filings,
    income_return=None,
    books_current_tax=False,
    corporate_tax_dispositions=False,
    frameworks=("K3",),
    # K3 kapitel 38 (the key ratios, the disclosures, a kassaflödesanalys every year) is not in the K3 document yet.
    k3_document=False,
    cash_flow_statement="always",
    housing_key_ratios=True,
  ),
)

# The registry, keyed by EntityType in ENTITY_TYPES order. Readers go through api.companies.entity_type.
LEGAL_FORMS: MappingProxyType[str, LegalFormProfile] = MappingProxyType(
  {
    "enskild_firma": SE_ENSKILD_FIRMA,
    "aktiebolag": SE_AKTIEBOLAG,
    "ideell_forening": SE_IDEELL_FORENING,
    "ekonomisk_forening": SE_EKONOMISK_FORENING,
    "bostadsrattsforening": SE_BOSTADSRATTSFORENING,
  }
)

# Forms people ask for that are scoped but not creatable: the onboarding picker shows these as a "kommer snart" stop.
PLANNED_LEGAL_FORMS: tuple[PlannedLegalForm, ...] = (
  PlannedLegalForm(jurisdiction="SE", code="samfallighetsforening", label="Samfällighetsförening"),
  PlannedLegalForm(jurisdiction="SE", code="stiftelse", label="Stiftelse", reference="#2072"),
  # A handelsbolag (a kommanditbolag is a kind of one) files INK4, not INK2, and its equity and bokslut differ from an
  # aktiebolag's (PH 207).
  PlannedLegalForm(jurisdiction="SE", code="handelsbolag", label="Handelsbolag"),
  PlannedLegalForm(jurisdiction="SE", code="kommanditbolag", label="Kommanditbolag"),
)
