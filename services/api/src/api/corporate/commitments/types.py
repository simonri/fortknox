"""Commitments and holdings (port of src/lib/commitments/types.ts): what the company has promised and what it holds that the
ledger alone does not show. Agreements with their expected payments and dates, ställda säkerheter and
eventualförpliktelser (ÅRL 5 kap. 14-16 §§), and the group structure. Descriptive things stay documents-first: a thin row
(what, counterparty, dates, document link) so lists and deadlines work; nothing is read out of a document here."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Final, Literal, TypedDict, get_args

# Every agreement kind: the ten the Arkiv pipeline derives, plus four that are only registered by hand.
type ManualAgreementKind = Literal[
  "rental",
  "lease",
  "loan",
  "subscription",
  "insurance",
  "employment",
  "shareholder",
  "investment",
  "customer",
  "permit",
  "ip_right",
  "domain",
  "guarantee",
  "other",
]
AGREEMENT_KINDS: Final[tuple[ManualAgreementKind, ...]] = get_args(ManualAgreementKind.__value__)
type AgreementPeriod = Literal["monthly", "quarterly", "yearly", "one_time"]
AGREEMENT_PERIODS: Final[tuple[AgreementPeriod, ...]] = get_args(AgreementPeriod.__value__)
type AgreementStatus = Literal["active", "ended"]
AGREEMENT_STATUSES: Final[tuple[AgreementStatus, ...]] = get_args(AgreementStatus.__value__)
# Kinds whose money arrives rather than leaves: a customer's fee, an investment.
INCOMING_AGREEMENT_KINDS: Final[tuple[ManualAgreementKind, ...]] = ("customer", "investment")
# Ställda säkerheter by K2 type (punkt 18.13-18.14), then eventualförpliktelser (18.15-18.19).
type SecurityKind = Literal[
  "foretagsinteckning", "fastighetsinteckning", "aganderattsforbehall", "belanad_fordran", "other_security", "borgen", "other_contingency"
]
SECURITY_KINDS: Final[tuple[SecurityKind, ...]] = get_args(SecurityKind.__value__)
# The kinds that are ställda säkerheter; the rest are eventualförpliktelser.
PLEDGED_SECURITY_KINDS: Final[tuple[SecurityKind, ...]] = (
  "foretagsinteckning",
  "fastighetsinteckning",
  "aganderattsforbehall",
  "belanad_fordran",
  "other_security",
)
type GroupRelation = Literal["parent", "subsidiary", "associate"]
GROUP_RELATIONS: Final[tuple[GroupRelation, ...]] = get_args(GroupRelation.__value__)


class AgreementNextPayment(TypedDict):
  due_on: str
  amount: Decimal
  currency: str
  status: Literal["expected", "matched", "missed", "waived"]
  direction: Literal["out", "in"]


class AgreementDeadline(TypedDict):
  due_date: str
  title: str


class AgreementView(TypedDict):
  """An agreement as every door answers it."""

  agreement_id: str
  kind: str
  origin: Literal["derived", "manual"]
  title: str
  status: AgreementStatus
  counterparty_party_id: str | None
  counterparty_name: str | None
  starts_on: str | None
  ends_on: str | None
  notice_months: int | None
  renewal_terms: str | None
  amount: Decimal | None
  currency: str
  period: AgreementPeriod | None
  first_due_on: str | None
  principal: Decimal | None
  interest_rate: Decimal | None
  document_id: str | None
  source_document_id: str | None
  notes: str | None
  next_payment: AgreementNextPayment | None
  notice_deadline: AgreementDeadline | None
  end_deadline: AgreementDeadline | None


class ObligationView(TypedDict):
  obligation_id: str
  agreement_id: str
  agreement_title: str
  kind: str
  due_on: str
  amount: Decimal
  currency: str
  direction: Literal["out", "in"]
  status: Literal["expected", "matched", "missed", "waived"]
  amount_is_estimate: bool
  transaction_id: str | None


class SecurityView(TypedDict):
  security_id: str
  kind: SecurityKind
  pledged: bool
  description: str
  amount: Decimal
  in_favour_of_party_id: str | None
  in_favour_of_name: str | None
  for_group_company: bool
  agreement_id: str | None
  valid_from: str | None
  valid_to: str | None
  document_id: str | None
  notes: str | None


class GroupLinkView(TypedDict):
  group_link_id: str
  relation: GroupRelation
  counterparty_name: str
  counterparty_org_number: str | None
  counterparty_registered_office: str | None
  party_id: str | None
  ownership_percent: Decimal | None
  voting_percent: Decimal | None
  valid_from: str | None
  valid_to: str | None
  bas_account: str | None
  linked_company_id: str | None
  notes: str | None


def is_pledged_security(kind: SecurityKind) -> bool:
  return kind in PLEDGED_SECURITY_KINDS


def active_on(row: Mapping[str, Any], day: str) -> bool:
  """Whether a dated row ({valid_from, valid_to}) holds on a day: from and to inclusive, an open end runs on."""
  return (row["valid_from"] is None or row["valid_from"] <= day) and (row["valid_to"] is None or row["valid_to"] >= day)
