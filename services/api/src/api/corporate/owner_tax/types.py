"""Owner tax and related parties in Bolaget (port of src/lib/bolaget/owner-tax/types.ts): the shared vocabulary of the owner
loan register (ABL 21 kap.) and the K10 underlag (IL 57 kap.). Pure data; every enum mirrors a CHECK of the schema."""

from typing import Final, Literal, get_args

from api.common.zod import compile_js_regex

# A loan, or security the company gave for the party's debt (ABL 21:3).
type LoanKind = Literal["loan", "security"]
LOAN_KINDS: Final[tuple[LoanKind, ...]] = get_args(LoanKind.__value__)
# lends: the company lends to (or secures for) the party; borrows: the party lends to the company.
type LoanDirection = Literal["lends", "borrows"]
LOAN_DIRECTIONS: Final[tuple[LoanDirection, ...]] = get_args(LoanDirection.__value__)
# What the registers cannot tell about the party. Holders, board members and the VD are read from the aktiebok and the
# roles; these name the rest of the ABL 21:1 circle: an insider in another company of the group, a spouse, cohabitant
# or relative of an insider (related_to_party_id), or a legal person an insider controls.
type LoanRelation = Literal["none", "group_insider", "related_person", "controlled_entity"]
LOAN_RELATIONS: Final[tuple[LoanRelation, ...]] = get_args(LoanRelation.__value__)
# The relations that name the insider they go through.
RELATIONS_WITH_INSIDER: Final[tuple[LoanRelation, ...]] = ("related_person", "controlled_entity")
# The låneförbud exception a loan is granted under: group_company (21:2 first para p. 1), business_loan (21:2 first
# para p. 2: used only in the borrower's business, on purely commercial grounds) or dispensation (Skatteverket, 21:8).
# The 1 % holding exception is read from the aktiebok.
type LoanException = Literal["none", "group_company", "business_loan", "dispensation"]
LOAN_EXCEPTIONS: Final[tuple[LoanException, ...]] = get_args(LoanException.__value__)
# The exceptions whose loans go on the special list kept ten years (ABL 21:10).
SPECIAL_LIST_EXCEPTIONS: Final[tuple[LoanException, ...]] = ("business_loan", "dispensation")
type LoanStatus = Literal["active", "repaid", "cancelled"]
LOAN_STATUSES: Final[tuple[LoanStatus, ...]] = get_args(LoanStatus.__value__)
# The BAS 2026 accounts an owner loan is booked on: 1360 Lån till delägare eller närstående (långfristig del) or 1685
# Kortfristiga fordringar hos delägare eller närstående when the company lends; 2393 Lån från närstående personer
# (långfristig del) or 2893 Skulder till närstående personer (kortfristig del) when it borrows. Any account of those
# groups is accepted (1360-1368, 1680-1689, 2390-2399, 2890-2899).
LOAN_ACCOUNT_RE: Final = r"^(136[0-8]|168[0-9]|239[0-9]|289[0-9])$"
DEFAULT_LOAN_ACCOUNTS: Final[dict[LoanDirection, dict[str, str]]] = {
  "lends": {"long": "1360", "short": "1685"},
  "borrows": {"long": "2393", "short": "2893"},
}
LOAN_RELATION_LABELS_SV: Final[dict[LoanRelation, str]] = {
  "none": "Enligt aktieboken och rollerna",
  "group_insider": "Aktieägare, styrelseledamot eller VD i annat koncernbolag",
  "related_person": "Närstående (make, sambo eller släkting)",
  "controlled_entity": "Juridisk person som kontrolleras av en insider",
}
LOAN_EXCEPTION_LABELS_SV: Final[dict[LoanException, str]] = {
  "none": "Inget undantag",
  "group_company": "Koncernföretag (21 kap. 2 § första stycket 1 ABL)",
  "business_loan": "Affärsmässigt lån till låntagarens rörelse (21 kap. 2 § första stycket 2 ABL)",
  "dispensation": "Dispens från Skatteverket (21 kap. 8 § ABL)",
}


def account_fits_direction(account: str, direction: LoanDirection) -> bool:
  """Whether the account is on the right side for the direction (an asset when the company lends)."""
  return compile_js_regex(LOAN_ACCOUNT_RE).search(account) is not None and (direction == "lends") == account.startswith("1")
