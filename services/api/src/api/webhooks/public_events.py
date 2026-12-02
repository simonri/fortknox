# ruff: noqa: E501 (the catalogue's descriptions are kept whole, as in the TS)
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
      _E(
        "invoice.sent",
        "invoice marked sent (email delivered or external). `invoice` carries `payment_reference`, the reference its PDF asks the payer to quote, and `payment_reference_type` (`ocr`: the digits of the invoice number and a Luhn check digit; `invoice_number`: the number as it is), as `GET /invoices/{id}` answers them; both `null` on a document that asks for no payment under a reference",
      ),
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
    title="Dimensions",
    note="projects, cost centres and other dimension values (SIE #OBJEKT); every door fires them: the app, the API, MCP and imports. Deleting a value no line uses is not announced",
    events=(
      _E(
        "dimension_value.created",
        "a value was created under a dimension (sie_dim_no 6 is Projekt, 1 Kostnadsställe). Carries `dimensionValue` (`id`, `dimension_id`, `sie_dim_no`, `dimension_name`, `code`, `name`, `is_active`, `start_date`, `end_date`; `is_active` false means archived, as for a code registered from history)",
      ),
      _E("dimension_value.renamed", "a value got a new name; `previousName` holds the old one. The code never changes"),
      _E("dimension_value.archived", "a value was archived (`is_active` false): kept on history, refused on new lines"),
      _E("dimension_value.unarchived", "an archived value was made active again"),
    ),
  ),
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
      _E(
        "period.lock_date_changed",
        'the company-wide lock date ("Bokföring låst t.o.m.", nothing on or before it can be booked or changed) was set, moved or removed. Carries `previousLockDate` and `lockDate` (YYYY-MM-DD, `null` when there is none), `direction` (`forward` or `backward`; removing the lock is `backward`), `via` (`app`, `api`, `approval` of a staged change, or `auto_lock` when the nightly automatic lock of `auto_lock_period_days` moved it forward) and `reopenedFiledVatPeriods` (the filed momsdeklaration periods a backward move reopened, each with `tax_period`, `period_start`, `period_end`, `filed_on`; empty otherwise). Fires only when the stored date changes',
      ),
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
  PublicWebhookEventGroup(
    title="Signing",
    events=(
      _E("signing.signer_signed", "one signer signed a signing request with BankID"),
      _E("signing.declined", "a signer declined; the request is closed"),
      _E(
        "signing.completed",
        "everyone signed; signed_document_id and evidence_document_id are the signed PDF and the evidence package in the archive (null if the seal is still running: read the request)",
      ),
    ),
  ),
  PublicWebhookEventGroup(
    title="Questions",
    note="the company's question list; requires `agent:read` scope alongside `webhooks:manage`. A payload names the question and its state, never the text of the question, its options, its evidence or an answer: read those with `accounted_list_questions`",
    events=(
      _E("company_question.filed", "a question was put on the list. Carries `questionId`, `status` (`open`) and `createdAt` (when it was filed)"),
      _E(
        "company_question.answered",
        "an open question was answered. Carries `questionId`, `status` (`answered`), `answeredVia` (the door the answer came through: `app`, `whatsapp`, or for an MCP connection the label of the connected client; `null` when none was recorded) and `answeredAt`",
      ),
      _E(
        "company_question.closed",
        "an open question was closed without an answer. Carries `questionId`, `status` (`closed`), `closeReason` (`dont_know`, `not_relevant`, `settled` or `withdrawn`), `answeredVia` (the door the close came through) and `answeredAt` (when it was closed)",
      ),
      _E(
        "company_question.reopened",
        "an answer or a close was undone and the question is open again. Carries `questionId`, `status` (`open`) and `createdAt` (when it was first filed)",
      ),
      _E(
        "company_question.prepared",
        "a staged operation was linked to a question that is answered, or closed as settled: the operation was staged because of the answer. Carries `questionId` and `operationId` (the pending operation, as `GET /pending-operations/{id}` reads it). Sent once per question and operation",
      ),
    ),
  ),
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
