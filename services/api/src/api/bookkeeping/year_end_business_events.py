"""The business events of the year-end close's verifikat, for the posting port (port of
src/lib/core/bookkeeping/year-end-business-events.ts): the bokslutsverifikation and the kontantmetod cut-off
(year_end.closing), the ingående balans (ledger.opening_balance), the omföring of föregående års resultat
(year_end.result_appropriated) and the stornos the close and the cut-off make of their own verifikat when a later step
fails (ledger.storno). Pure: built only while POSTING_EVENTS is shadow or strict, never while it is off.

Each closes, opens or carries a fiscal year, so the subject is that fiscal period: the year closed for the
bokslutsverifikation and each kontantmetod carry (whose verifikat name it as source_id), the year opened for the
ingående balans and the omföring. No party: a year-end act has no counterparty (a carry's invoice, and with it the
party, is named by the invoice's own link to the verifikat). No category: none of these says what money was spent on.
Amounts are SEK magnitudes: årets resultat moved to the closing account, the result carried by the omföring, the fordran
or skuld a carry puts on the balance sheet; the ingående balans carries balances, not an amount. A key the TS left
undefined is absent.
"""

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, NotRequired, TypedDict

from api.bookkeeping.link_basis import LinkBasisColumns, LinkScope, resolve_link_basis
from api.bookkeeping.mapping_version import mapping_version


class YearEndPostingContext(TypedDict):
  """What the door saw, resolved in its own request: its link basis (link_basis_columns, which reads the approval being
  committed). The kernel may not read the approval scope itself, so the doors hand it down, as a function the port calls
  only while it is on."""

  linkBasis: NotRequired[LinkBasisColumns | None]


def posting_evidence(link_basis: LinkBasisColumns | Mapping[str, Any] | None) -> dict[str, Any]:
  """postingEvidence: the evidence and pending operation of an event from the door's link basis."""
  basis = link_basis or {}
  link_evidence = basis.get("link_evidence")
  evidence = {"link_basis": basis.get("link_basis"), "link_evidence": link_evidence}
  return {
    "evidence": {key: value for key, value in evidence.items() if value is not None},
    "pendingOperationId": (link_evidence or {}).get("pending_operation_id"),
  }


def system_derived_link_basis(context: YearEndPostingContext | None) -> LinkBasisColumns:
  """systemDerivedLinkBasis: the basis of a verifikat the close makes on its own, a storno after a failed step.
  system_derived (nobody chose it), naming the door's approval as evidence when the close runs inside one."""
  basis = (context or {}).get("linkBasis")
  link_evidence = (basis["link_evidence"] if basis else None) or {}
  return resolve_link_basis("system_derived", None, LinkScope(pending_operation_id=link_evidence.get("pending_operation_id")))


def _year_end_event(
  kind: str, occurred_on: str, fiscal_period_id: str, link_basis: LinkBasisColumns | None, amount: Decimal | None = None, **extra: Any
) -> dict[str, Any]:
  return {
    "kind": kind,
    "category": None,
    "occurredOn": occurred_on,
    "subject": {"type": "fiscal_period", "id": fiscal_period_id},
    **({"currency": "SEK", "amount": amount, "amountSek": amount} if amount is not None else {}),
    **posting_evidence(link_basis),
    **extra,
    "jurisdiction": "SE",
  }


def year_end_closing_business_event(
  *, fiscal_period_id: str, period_end: str, net_result: Decimal, link_basis: LinkBasisColumns | None = None
) -> dict[str, Any]:
  """yearEndClosingBusinessEvent, the bokslutsverifikation (kind year_end.closing): every result account onto the form's
  closing account. `net_result` is årets resultat as the closing account receives it, signed (a loss is negative)."""
  return _year_end_event("year_end.closing", period_end, fiscal_period_id, link_basis, abs(net_result), mappingVersion=mapping_version("yearEndClosing"))


def opening_balance_business_event(*, event_id: str, fiscal_period_id: str, period_start: str, link_basis: LinkBasisColumns | None = None) -> dict[str, Any]:
  """openingBalanceBusinessEvent, the ingående balans (kind ledger.opening_balance), dated the opened year's first day.
  `event_id` is fixed by the caller so the per-account retry after a refused project split links to the event its first attempt
  recorded."""
  event = _year_end_event("ledger.opening_balance", period_start, fiscal_period_id, link_basis, mappingVersion=mapping_version("openingBalance"))
  return {"id": event_id, **event}


def result_appropriation_business_event(
  *, fiscal_period_id: str, period_start: str, amount: Decimal, link_basis: LinkBasisColumns | None = None
) -> dict[str, Any]:
  """resultAppropriationBusinessEvent, the omföring of föregående års resultat (kind year_end.result_appropriated), dated
  the opened year's first day."""
  return _year_end_event(
    "year_end.result_appropriated", period_start, fiscal_period_id, link_basis, amount, mappingVersion=mapping_version("resultAppropriation")
  )


def kontantmetod_cutoff_business_event(
  *,
  fiscal_period_id: str,
  occurred_on: str,
  amount: Decimal,
  tax_amounts: Sequence[Mapping[str, Any]],
  manual_lines: bool = False,
  link_basis: LinkBasisColumns | None = None,
) -> dict[str, Any]:
  """kontantmetodCutoffBusinessEvent, one kontantmetod carry verifikat (kind year_end.closing): the årsomföring of one
  invoice open at the year end, dated the year's last day (#3440, one verifikat per invoice, no vändning). Its amount is
  the fordran (1510) or skuld (2440) the carry puts on the balance sheet, moms included, and its tax amounts the moms the
  carry books: under bokslutsmetoden the moms on an invoice unpaid at the year end is declared in the year's last VAT
  period, once (the year-2 payment only clears 1510 / 2440). A manual carry (`manual_lines`: lines the accountant wrote)
  names no rule version."""
  return _year_end_event(
    "year_end.closing",
    occurred_on,
    fiscal_period_id,
    link_basis,
    amount,
    taxAmounts=[dict(tax) for tax in tax_amounts],
    mappingVersion=None if manual_lines else mapping_version("kontantmetodCutoff"),
  )


def year_end_storno_business_event(*, fiscal_period_id: str, occurred_on: str, link_basis: LinkBasisColumns) -> dict[str, Any]:
  """yearEndStornoBusinessEvent: a storno the close or the cut-off makes of its own verifikat after a later step failed
  (kind ledger.storno, linked with role reversal), dated the day it is made. No amount and no rule version: a storno
  mirrors its original's lines."""
  return _year_end_event("ledger.storno", occurred_on, fiscal_period_id, link_basis)
