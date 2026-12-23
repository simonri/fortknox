"""What correct_entry (storno_service) does with each journal_entries column on the rättelse, the verifikat that replaces
the corrected one (port of src/lib/core/bookkeeping/correction-column-policy.ts, bookkeeping.api.16; ported early by
bookkeeping.delta.28).

A rättelse is the same affärshändelse booked right, so what the user said about the event follows it. The header used to
be built by listing the columns to copy, so the note was lost on every correction without anyone deciding it
(crm#1078). Copying the original row would fail the other way: import identity, commit provenance and the bank booking
context describe the ORIGINAL verifikat. Here each column is carried or left behind on purpose; tests hold the table
against correct_entry's insert and against the real table. The storno is not in it: it is not the affärshändelse but its
cancellation, so it carries nothing the user said about the event.
"""

from typing import Literal

type CorrectionColumnPolicy = Literal["carried", "written", "database", "left"]
"""carried: copied from the corrected verifikat as it is. written: set by correct_entry (some values come from the
original). database: generated for the new row by a column default, a trigger or commit_journal_entry. left: deliberately
not carried, so the new row gets NULL or the column default; the reason is on the line."""

CORRECTION_COLUMN_POLICY: dict[str, CorrectionColumnPolicy] = {
  # What the user said about the affärshändelse.
  "notes": "carried",
  # The new verifikat itself.
  "company_id": "written",
  "user_id": "written",  # who made the correction, not who booked the original
  "fiscal_period_id": "written",  # the original's, unless the correction moves it (recordate_entry)
  "voucher_number": "written",  # 0 on the draft; commit_journal_entry draws the next number in the series
  "voucher_series": "written",  # the original's series
  "entry_date": "written",  # the original's, unless the correction moves it
  "description": "written",  # the caller's text, else "Rättelse: <original>"
  "source_type": "written",  # always 'correction'
  "correction_of_id": "written",  # the link back to the corrected verifikat
  "status": "written",  # draft, then posted
  "id": "database",
  "created_at": "database",
  "updated_at": "database",
  "committed_at": "database",  # set_committed_at, when this verifikat is posted
  "committed_by": "database",  # stamp_journal_entry_committed_by
  # WHO and HOW of THIS commit, never the original's: commit_journal_entry stamps them from the correcting actor.
  "commit_method": "database",
  "committed_actor_type": "database",
  "committed_actor_label": "database",
  # The principal the database verified for THIS commit: stamp_journal_entry_verified_principal.
  "committed_auth_role": "database",
  "committed_auth_uid": "database",
  "reverses_id": "left",  # only a storno reverses
  "reversed_by_id": "left",  # each verifikat's own link to its storno
  "source_id": "left",  # polymorphic on source_type, which is 'correction' here; readers follow correction_of_id
  "attachment_urls": "left",  # legacy column nothing writes; underlag moves through relink_documents_to_correction
  "rubric_version": "left",  # categorisation provenance of the original booking
  "source_voucher_series": "left",  # the imported voucher's identity in its source system
  "source_voucher_number": "left",
  "created_via": "left",  # how the ORIGINAL was created; a remnant of the removed AI subsystem
  "source_proposal_id": "left",  # remnant of the removed AI subsystem
  "import_batch_id": "left",  # SIE import identity: a copy would put the correction inside the import batch
  "source_ordinal": "left",
  "source_content_hash": "left",
  "bank_booking_context": "left",  # the bank rows the ORIGINAL lines were built from; the rows follow through the relink
}
