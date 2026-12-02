"""The public webhook event catalogue (port of src/lib/webhooks/public-events.ts): the single source of truth for which
CoreEventType values the v1 webhook surface delivers.

Everything that enumerates webhook events derives from this module: the fan-out handler (api.webhooks.handler)
subscribes to every entry, the v1 create schema builds its `event_type` enum from it (public_api), and the docs page
renders its "Event types" section from the groups below.

Restricted to the resource-state-change events useful to external integrations; MCP telemetry and internal-only
flows are deliberately excluded. Adding an event type here is a public-API change (changelog entry). This module stays
a leaf.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class PublicWebhookEventEntry:
  type: str
  description: str | None = None
  """Short docs prose, rendered after the event name on the docs page."""


@dataclass(frozen=True, slots=True)
class PublicWebhookEventGroup:
  title: str
  """Docs section heading, e.g. "Invoicing"."""
  events: tuple[PublicWebhookEventEntry, ...]
  note: str | None = None
  """Optional note rendered next to the heading (e.g. an extra scope requirement)."""


_E = PublicWebhookEventEntry

PUBLIC_WEBHOOK_EVENT_GROUPS: tuple[PublicWebhookEventGroup, ...] = (
  PublicWebhookEventGroup(
    title="Invoicing",
    events=(
      _E("invoice.created", "draft invoice created"),
      _E("invoice.sent", "invoice marked sent (email delivered or external)"),
      _E(
        "invoice.paid",
        "invoice fully paid, whichever way it was settled (mark-paid, bank match, voucher link); never on a partial payment",
      ),
      _E("credit_note.created", "credit note issued"),
    ),
  ),
  PublicWebhookEventGroup(
    title="AP / suppliers",
    events=(
      _E("supplier.created"),
      _E("supplier_invoice.registered"),
      _E("supplier_invoice.approved"),
      _E("supplier_invoice.paid", "supplier invoice fully paid, whichever way it was settled; never on a partial payment"),
      _E("supplier_invoice.credited"),
      _E("supplier_invoice.uncredited", "credit reversal"),
    ),
  ),
  PublicWebhookEventGroup(title="Customers", events=(_E("customer.created"),)),
  PublicWebhookEventGroup(
    title="Bookkeeping",
    events=(
      _E("journal_entry.committed", "voucher posted (immutable from this point)"),
      _E("journal_entry.reversed", "storno entry posted"),
      _E("journal_entry.corrected", "rättelse via `correctEntry` (BFL 5 kap 5 §)"),
    ),
  ),
  PublicWebhookEventGroup(
    title="Transactions",
    events=(
      _E("transaction.categorized", "bank transaction assigned an account + tax code"),
      _E("transaction.reconciled", "transaction matched to a posted entry"),
    ),
  ),
  PublicWebhookEventGroup(
    title="Reconciliation",
    events=(
      _E("reconciliation.matched", "an outside item (bank row or skattekonto row) linked to a journal entry"),
      _E("reconciliation.unmatched", "a reconciliation link removed"),
      _E("reconciliation.signed_off", "an account signed off as reconciled through a date"),
      _E("reconciliation.reopened", "a sign-off reopened"),
    ),
  ),
  PublicWebhookEventGroup(
    title="Periods",
    events=(
      _E("period.locked", "fiscal period closed for writes"),
      _E("period.unlocked", "fiscal period reopened"),
      _E("period.year_closed", "full year-end procedure complete"),
    ),
  ),
  PublicWebhookEventGroup(
    title="Payroll",
    note="requires `payroll:read` scope alongside `webhooks:manage`",
    events=(
      _E("salary_run.created"),
      _E("salary_run.approved"),
      _E("salary_run.booked", "journal entries posted"),
      _E("agi.generated", "AGI XML produced"),
    ),
  ),
  PublicWebhookEventGroup(title="Documents", events=(_E("document.uploaded"),)),
)

PUBLIC_WEBHOOK_EVENTS: tuple[str, ...] = tuple(event.type for group in PUBLIC_WEBHOOK_EVENT_GROUPS for event in group.events)
"""Flat, ordered list of every deliverable event type."""

type ScopedEventFamilyScope = Literal["payroll:read", "agent:read"]


@dataclass(frozen=True, slots=True)
class ScopedEventFamily:
  """An event family that is read from outside only with a scope of its own, on top of the surface's scope
  (`webhooks:manage` or `events:read`)."""

  scope: ScopedEventFamilyScope
  """The scope the caller needs in addition to the surface's own."""
  prefixes: tuple[str, ...]
  """An event type belongs to the family when it starts with one of these."""


SCOPED_EVENT_FAMILIES: tuple[ScopedEventFamily, ...] = (
  ScopedEventFamily(scope="payroll:read", prefixes=("salary_run.", "agi.")),
  ScopedEventFamily(scope="agent:read", prefixes=("company_question.",)),
)
"""The scoped families, asked by every door that hands an event out: pushed (webhook create, update and delivery retry)
or polled (GET /events). salary_run.* and agi.* describe lönesummor and skatteavdrag, so they need `payroll:read`;
company_question.* announce the question list, which is read with `agent:read`. A new family is a line here; no door
keeps a list of its own."""


@dataclass(frozen=True, slots=True)
class RefusedEventFamily:
  scope: ScopedEventFamilyScope
  event_types: list[str]


def is_event_of_family(family: ScopedEventFamily, event_type: str) -> bool:
  return event_type.startswith(family.prefixes)


def closed_event_families(holds_scope: Callable[[ScopedEventFamilyScope], bool]) -> list[ScopedEventFamily]:
  """The families whose scope the caller does not hold."""
  return [family for family in SCOPED_EVENT_FAMILIES if not holds_scope(family.scope)]


def refused_event_family(event_types: Sequence[str], holds_scope: Callable[[ScopedEventFamilyScope], bool]) -> RefusedEventFamily | None:
  """The first family that has a type among `event_types` and whose scope the caller does not hold, with those types;
  None when the caller may read every listed type."""
  for family in closed_event_families(holds_scope):
    refused = [event_type for event_type in event_types if is_event_of_family(family, event_type)]
    if refused:
      return RefusedEventFamily(scope=family.scope, event_types=refused)
  return None
