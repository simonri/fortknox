"""Capital events in Bolaget (port of src/lib/bolaget/capital/types.ts): the shared vocabulary of the dividend register (ABL
17-18 kap.), KU31 (SFL 24 kap.), aktieägartillskott (K2 15.5-15.6) and the changes of aktiekapital (ABL 12, 13 and 20
kap.). Pure data; every enum mirrors a CHECK of the schema."""

from typing import Final, Literal, get_args

# Who decided a dividend: only a bolagsstämma decides a vinstutdelning (ABL 18:1).
type DividendDecidedBy = Literal["arsstamma", "extra_stamma"]
DIVIDEND_DECIDED_BY: Final[tuple[DividendDecidedBy, ...]] = get_args(DividendDecidedBy.__value__)
# Who decided a capital change: the stämma, or the board under an authorisation (ABL 13:1).
type CapitalDecidedBy = Literal["arsstamma", "extra_stamma", "styrelse"]
CAPITAL_DECIDED_BY: Final[tuple[CapitalDecidedBy, ...]] = get_args(CapitalDecidedBy.__value__)
# Which day's aktiebok decides who receives a dividend. The default is the decision day: in a company outside
# Euroclear (a kupongbolag) the dividend is at the holders' disposal on the stämma day unless the stämma decided
# otherwise (Skatteverket, KU31 guidance). A later betalningsdag (ABL 18:3) or another stated day can be chosen.
type RecordDateBasis = Literal["decision_date", "payment_date", "other"]
RECORD_DATE_BASES: Final[tuple[RecordDateBasis, ...]] = get_args(RecordDateBasis.__value__)
type DividendStatus = Literal["decided", "booked", "paid", "cancelled"]
DIVIDEND_STATUSES: Final[tuple[DividendStatus, ...]] = get_args(DividendStatus.__value__)
# The equity account a dividend decision is booked from: 2098 before the year's result is moved to 2091, else 2091.
type DividendSourceAccount = Literal["2098", "2091"]
DIVIDEND_SOURCE_ACCOUNTS: Final[tuple[DividendSourceAccount, ...]] = get_args(DividendSourceAccount.__value__)
# Outtagen vinstutdelning: the liability from decision to payout.
DIVIDEND_LIABILITY_ACCOUNT: Final = "2898"
# Aktiekapital, Ej registrerat aktiekapital, Fri överkursfond, Erhållna aktieägartillskott (BAS 2026).
SHARE_CAPITAL_ACCOUNT: Final = "2081"
UNREGISTERED_SHARE_CAPITAL_ACCOUNT: Final = "2082"
SHARE_PREMIUM_ACCOUNT: Final = "2097"
CONTRIBUTION_ACCOUNT: Final = "2093"
# Kortfristiga fordringar hos delägare eller närstående: a tillskott promised, not yet paid.
CONTRIBUTION_RECEIVABLE_ACCOUNT: Final = "1685"
type CapitalChangeKind = Literal["nyemission", "fondemission", "minskning"]
CAPITAL_CHANGE_KINDS: Final[tuple[CapitalChangeKind, ...]] = get_args(CapitalChangeKind.__value__)
# The funds a fondemission may draw on (ABL 12:1): fritt eget kapital, reservfond, uppskrivningsfond, överkursfond.
type FondemissionSourceAccount = Literal["2091", "2097", "2086", "2085"]
FONDEMISSION_SOURCE_ACCOUNTS: Final[tuple[FondemissionSourceAccount, ...]] = get_args(FondemissionSourceAccount.__value__)
# The purposes of a minskning (ABL 20:1).
type MinskningPurpose = Literal["forlusttackning", "aterbetalning", "fri_fond"]
MINSKNING_PURPOSES: Final[tuple[MinskningPurpose, ...]] = get_args(MinskningPurpose.__value__)
type CapitalChangeStatus = Literal["decided", "registered", "cancelled"]
CAPITAL_CHANGE_STATUSES: Final[tuple[CapitalChangeStatus, ...]] = get_args(CapitalChangeStatus.__value__)
type ContributionKind = Literal["contribution", "repayment"]
CONTRIBUTION_KINDS: Final[tuple[ContributionKind, ...]] = get_args(ContributionKind.__value__)
DECIDED_BY_LABELS_SV: Final[dict[CapitalDecidedBy, str]] = {
  "arsstamma": "Årsstämma",
  "extra_stamma": "Extra bolagsstämma",
  "styrelse": "Styrelsen",
}
CAPITAL_CHANGE_LABELS_SV: Final[dict[CapitalChangeKind, str]] = {
  "nyemission": "Nyemission",
  "fondemission": "Fondemission",
  "minskning": "Minskning av aktiekapitalet",
}


def minskning_target_account(purpose: MinskningPurpose) -> Literal["2091", "2890"]:
  """Where a minskning goes: covering a loss or a free fund is fritt eget kapital (2091); a repayment is owed to the holders
  (2890) until paid."""
  return "2890" if purpose == "aterbetalning" else "2091"
