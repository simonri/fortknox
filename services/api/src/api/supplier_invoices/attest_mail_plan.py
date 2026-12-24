"""The rules of the batched attest mail, pure: port of src/lib/supplier-invoices/attest-mail-plan.ts (ported early by
purchasing.api.07). Who is asked about which invoices, when a company's round of registrations is complete, when an
attester is reminded, and when the registrant is told that an invoice passed its due date without attest or that nobody
can attest it. The jobs that load the rows and send the mails are attest_mail_run.py.

One standing per invoice decides everything (attest_mail_standing): an invoice the policy no longer governs, that left
attest (attested, paid, credited) or that is satisfied is closed; one whose latest decision is a rejection waits on the
registrant, not on the attester, so nobody is asked or reminded about it again by mail; one nobody can attest under the
current rules is blocked; the rest wait on the attesters attest_progress names, at the step the invoice is at (the
förattestants first), and on the substitutes standing in for them today. The attest service and the worklist read the
same attest_progress, so a mail never asks someone the service would refuse.

Invoices and states are mappings; times are aware datetimes, days ISO texts.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

from api.common.dates import add_days_iso, days_between_iso, is_past_due
from api.supplier_invoices.attest_policy import AttestLimits, attest_askees, attest_progress, invoice_needs_attest
from api.supplier_invoices.lifecycle import can_approve_supplier_invoice

ATTEST_ROUND_QUIET = timedelta(minutes=15)
"""A round is complete once the company has registered nothing new for this long."""
ATTEST_ROUND_MAX_WAIT = timedelta(hours=2)
"""A company that keeps registering is still mailed once its oldest queued invoice has waited this long."""


@dataclass(frozen=True, slots=True)
class AttestMailCompany:
  """The company facts the rules read, loaded once per company. `attesters`: members whose attest can count, the only
  ones the mails ask; `attestations`: every decision on the invoices, by invoice id; `opted_out`: attesters who switched
  the attest mail off."""

  policy: Mapping[str, Any]
  accounting_method: str | None
  attesters: Collection[str]
  limits: AttestLimits
  attestations: Mapping[str, Sequence[Mapping[str, Any]]]
  opted_out: Collection[str] = frozenset()


@dataclass(frozen=True, slots=True)
class AttestMailStanding:
  kind: Literal["closed", "rejected", "blocked", "waiting"]
  attesters: tuple[str, ...] = ()


def _latest_is_rejection(attestations: Sequence[Mapping[str, Any]]) -> bool:
  latest = max(attestations, key=lambda row: row["decided_at"], default=None)
  return latest is not None and latest["decision"] == "rejected"


def attest_mail_standing(company: AttestMailCompany, invoice: Mapping[str, Any]) -> AttestMailStanding:
  """Where an invoice stands for the mails: see the module docstring."""
  if not can_approve_supplier_invoice(invoice) or not invoice_needs_attest(company.policy, company.accounting_method, invoice):
    return AttestMailStanding("closed")
  attestations = company.attestations.get(invoice["id"], ())
  if _latest_is_rejection(attestations):
    return AttestMailStanding("rejected")
  progress = attest_progress(company.policy, company.accounting_method, invoice, attestations, company.attesters, company.limits)
  if progress["satisfied"]:
    return AttestMailStanding("closed")
  if progress["blocked"]:
    return AttestMailStanding("blocked")
  askees = attest_askees(progress)
  return AttestMailStanding("waiting", tuple(askees)) if askees else AttestMailStanding("closed")


def attest_round_ready(queued_at: Sequence[datetime], now: datetime) -> bool:
  """True when the company's round of registrations is complete: nothing new queued for 15 minutes, or the oldest queued
  invoice has waited 2 hours (a company that registers all day still hears within the hour or two)."""
  if not queued_at:
    return False
  return max(queued_at) <= now - ATTEST_ROUND_QUIET or min(queued_at) <= now - ATTEST_ROUND_MAX_WAIT


type _Waiting = tuple[Mapping[str, Any], tuple[str, ...]]


def _group_by_attester(company: AttestMailCompany, entries: Sequence[_Waiting]) -> dict[str, list[str]]:
  """The invoices by attester, each list soonest due first (then by id, so the order is stable), without those who
  switched the mail off."""
  out: dict[str, list[str]] = {}
  for invoice, attesters in sorted(entries, key=lambda entry: (entry[0]["due_date"], entry[0]["id"])):
    for attester in attesters:
      if attester not in company.opted_out:
        out.setdefault(attester, []).append(invoice["id"])
  return out


@dataclass(frozen=True, slots=True)
class AttestRequestPlan:
  """`asks`: the request mail per attester, the invoices waiting on them, soonest due first. `blocked`: invoices nobody
  can attest under the current rules; the registrant is told."""

  asks: dict[str, list[str]]
  blocked: list[str]


def plan_attest_requests(company: AttestMailCompany, invoices: Sequence[Mapping[str, Any]]) -> AttestRequestPlan:
  """The request mails of one company's round: one per attester, listing every queued invoice waiting on them."""
  waiting: list[_Waiting] = []
  blocked: list[str] = []
  for invoice in invoices:
    standing = attest_mail_standing(company, invoice)
    if standing.kind == "waiting":
      waiting.append((invoice, standing.attesters))
    elif standing.kind == "blocked":
      blocked.append(invoice["id"])
  return AttestRequestPlan(asks=_group_by_attester(company, waiting), blocked=blocked)


type AttestReminderSlot = Literal["early", "last"]


def attest_reminder_slot(due_date: str, today: str, state: Mapping[str, Any], asked_on: str | None) -> AttestReminderSlot | None:
  """The reminder an invoice is due today, if any: the early one 3 days before the due date and the last one the day
  before. A slot fires on its day, or the day after when the daily job missed it, and only for an attester asked before
  that day: a request mailed on or after a slot's day already says what the reminder would. Each at most once."""
  if not state["asked_at"] or not asked_on:
    return None

  def fires(slot_day: str) -> bool:
    return asked_on < slot_day and 0 <= days_between_iso(slot_day, today) <= 1

  if not state["reminded_early_at"] and fires(add_days_iso(due_date, -3)):
    return "early"
  if not state["reminded_last_at"] and fires(add_days_iso(due_date, -1)):
    return "last"
  return None


@dataclass(slots=True)
class AttestFollowUpPlan:
  """`reminders`: the reminder mail per attester, the invoices due soon and still waiting on them. `early` / `last`: the
  invoices whose reminder slot is used up today, whether or not anyone could be mailed. `overdue`: past a due date that
  passed after the ask, still waiting, not told yet; `blocked`: nobody can attest them, not told yet: the registrant is
  told once about each."""

  reminders: dict[str, list[str]] = field(default_factory=dict)
  early: list[str] = field(default_factory=list)
  last: list[str] = field(default_factory=list)
  overdue: list[str] = field(default_factory=list)
  blocked: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class AttestFollowUpRow:
  """An invoice asked for, with what the jobs have already sent about it (a supplier_invoice_attest_mail_state row) and
  the Swedish day it was asked on."""

  invoice: Mapping[str, Any]
  state: Mapping[str, Any]
  asked_on: str | None


def plan_attest_follow_ups(company: AttestMailCompany, rows: Sequence[AttestFollowUpRow], today: str) -> AttestFollowUpPlan:
  """The daily follow-up of one company's invoices that were asked for: reminders to the attesters before the due date,
  and the registrant told once when an invoice passes its due date without attest or nobody can attest it any more."""
  plan = AttestFollowUpPlan()
  reminding: list[_Waiting] = []
  for row in rows:
    invoice, state = row.invoice, row.state
    if not state["asked_at"]:
      continue
    standing = attest_mail_standing(company, invoice)
    if standing.kind == "blocked" and not state["blocked_told_at"]:
      plan.blocked.append(invoice["id"])
    if standing.kind != "waiting":
      continue
    if is_past_due(invoice["due_date"], today):
      # Only a due date that passed after the attester was asked is news: an invoice registered already overdue was asked
      # for as such.
      if not state["overdue_told_at"] and row.asked_on is not None and invoice["due_date"] >= row.asked_on:
        plan.overdue.append(invoice["id"])
      continue
    slot = attest_reminder_slot(invoice["due_date"], today, state, row.asked_on)
    if slot is None:
      continue
    (plan.early if slot == "early" else plan.last).append(invoice["id"])
    reminding.append((invoice, standing.attesters))
  plan.reminders = _group_by_attester(company, reminding)
  return plan
