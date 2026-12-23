"""The business events of the ledger's own doors, for the posting port (port of
src/lib/bookkeeping/ledger-business-events.ts): a voucher a person, an agent or an API client writes by hand
(ledger.manual, or the kind its source type names), the storno of a posted verifikat (ledger.storno, linked with role
reversal), the corrected verifikat of a rättelse (ledger.correction, role correction), and the sandbox seed's demo
verifikat (ledger.system). Pure: built only while POSTING_EVENTS is shadow or strict, never while it is off.

No party and no amount: a voucher's rows are the record, the event does not read accounts (an account is never read as a
category or a party), and a draft's rows may still change before it is posted. No rule version: a person, an agent or a
client wrote the rows, no rule did; a correction whose added rows come from a rule names it (the momsdeklaration's basis
fix). Each door hands down its own link basis, resolved in its request: user_created for a person's own voucher, storno or
correction, which a machine credential turns into client_asserted and an approval into agent_proposed_user_approved.
A key the TS left undefined is absent from `evidence`.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from api.bookkeeping.link_basis import LinkBasisColumns
from api.bookkeeping.posting_kinds import kind_for_source_type


def _present(evidence: Mapping[str, Any]) -> dict[str, Any]:
  return {key: value for key, value in evidence.items() if value is not None}


def _event(
  kind: str,
  occurred_on: str,
  link_basis: LinkBasisColumns | None,
  *,
  evidence: Mapping[str, Any] | None = None,
  journal_entry_id: str | None = None,
  mapping_version: str | None = None,
) -> dict[str, Any]:
  """The draft with the evidence and pending operation of the door's link basis."""
  link_evidence = link_basis["link_evidence"] if link_basis else None
  return {
    "kind": kind,
    "category": None,
    "occurredOn": occurred_on,
    **({"subject": {"type": "journal_entry", "id": journal_entry_id}} if journal_entry_id is not None else {}),
    "evidence": _present({**(evidence or {}), "link_basis": link_basis["link_basis"] if link_basis else None, "link_evidence": link_evidence}),
    "pendingOperationId": (link_evidence or {}).get("pending_operation_id"),
    "mappingVersion": mapping_version,
    "jurisdiction": "SE",
  }


def manual_voucher_business_event(
  *,
  entry_date: str,
  source_type: str | None = None,
  link_basis: LinkBasisColumns | None = None,
  inbox_item_id: str | None = None,
  document_id: str | None = None,
) -> dict[str, Any]:
  """manualVoucherBusinessEvent: a voucher written by hand (the dashboard form, the v1 voucher API, the staged
  create_voucher), dated its verifikat's date. Its kind is the one its source type names, which is ledger.manual unless the
  door lets the writer label it: the momsredovisning booked from its template (vat.settled), an integration's own business
  voucher on the v1 API (a webshop order is sale.webshop_order), an IB staged as one (ledger.opening_balance). The event
  and the read-side projection of the same verifikat then say the same thing. No subject: the verifikat is the door's own
  record, named by the link. `inbox_item_id` and `document_id`: the inbox item a staged voucher books, and its underlag."""
  kind = kind_for_source_type("manual" if source_type is None else source_type) or "ledger.manual"
  return _event(kind, entry_date, link_basis, evidence={"inbox_item_id": inbox_item_id, "document_id": document_id})


def voucher_storno_business_event(*, entry_id: str, occurred_on: str, link_basis: LinkBasisColumns | None = None) -> dict[str, Any]:
  """voucherStornoBusinessEvent: the storno of a posted verifikat (ledger.storno, role reversal), dated the day it is made:
  the subject is the verifikat reversed. No amount and no rule version: a storno mirrors its original's lines."""
  return _event("ledger.storno", occurred_on, link_basis, journal_entry_id=entry_id)


def voucher_correction_business_event(
  *, entry_id: str, occurred_on: str, link_basis: LinkBasisColumns | None = None, mapping_version: str | None = None
) -> dict[str, Any]:
  """voucherCorrectionBusinessEvent: the corrected verifikat of a rättelse (ledger.correction, role correction), dated the
  day it is made like its storno: the subject is the verifikat corrected, so the storno and the correction of one rättelse
  name the same original. A move to another date is a correction too. `mapping_version`: the rule that produced the added
  rows, when one did (the basis fix)."""
  return _event("ledger.correction", occurred_on, link_basis, journal_entry_id=entry_id, mapping_version=mapping_version)


@dataclass(frozen=True, slots=True)
class CorrectionBusinessEvents:
  storno_event: Callable[[], dict[str, Any]]
  correction_event: Callable[[], dict[str, Any]]


def correction_business_events(
  *,
  entry_id: str,
  occurred_on: Callable[[], str],
  link_basis: Callable[[], LinkBasisColumns | None],
  mapping_version: Callable[[], str | None] | None = None,
) -> CorrectionBusinessEvents:
  """correctionBusinessEvents: the two events of one rättelse, for the posting port's correct_journal_entry: each built
  only while the port is on, from the door's link basis resolved at that moment."""
  return CorrectionBusinessEvents(
    storno_event=lambda: voucher_storno_business_event(entry_id=entry_id, occurred_on=occurred_on(), link_basis=link_basis()),
    correction_event=lambda: voucher_correction_business_event(
      entry_id=entry_id, occurred_on=occurred_on(), link_basis=link_basis(), mapping_version=mapping_version() if mapping_version else None
    ),
  )


def sandbox_seed_business_event(*, entry_date: str, link_basis: LinkBasisColumns) -> dict[str, Any]:
  """sandboxSeedBusinessEvent: a verifikat the sandbox seed books for an anonymous visitor's demo company (ledger.system,
  whatever its source type), dated its verifikat's date: nobody did the business act, so system_derived. No subject, party
  or amount."""
  return _event("ledger.system", entry_date, link_basis)
