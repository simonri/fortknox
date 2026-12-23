"""Port of the "projectBusinessEvent (history, no backfill)" cases of
src/lib/posting/__tests__/evidence-and-projection.test.ts; its evidence cases are in test_business_event_evidence.py."""

from datetime import date
from typing import Any, get_args
from uuid import UUID

import pytest
from api.bookkeeping.business_event_projection import IMPORTED_SOURCE_TYPES, SUBJECT_TYPE_BY_SOURCE_TYPE, project_business_event
from api.bookkeeping.posting_kinds import KIND_BY_SOURCE_TYPE
from api.common.handles.registry import HandleType

DOC = "0e9c41d2-a1b0-4c6f-9a3e-5b7d8c9f0a1b"
JOB = "6a6a6a6a-6a6a-46a6-86a6-6a6a6a6a6a6a"


def projected(source_type: str, source_id: str | None = None, entry_date: str = "2025-05-01", **extra: Any) -> dict[str, Any]:
  return dict(project_business_event({"id": "je-1", "source_type": source_type, "source_id": source_id, "entry_date": entry_date, **extra}))


class TestProjectBusinessEvent:
  def test_answers_the_kind_role_date_and_subject_from_what_the_verifikat_states(self) -> None:
    assert projected("bank_transaction", DOC, "2025-03-14") == {
      "source": "projection",
      "journal_entry_id": "je-1",
      "kind": "bank.categorized",
      "role": "produced",
      "occurred_on": "2025-03-14",
      "subject": {"type": "transaction", "id": DOC},
    }
    assert projected("supplier_invoice_paid", DOC)["subject"] == {"type": "supplier_invoice", "id": DOC}
    credited = projected("credit_note", DOC)
    assert (credited["kind"], credited["subject"]) == ("sale.credited", {"type": "invoice", "id": DOC})

  @pytest.mark.parametrize(("source_type", "source_id", "role"), [("storno", DOC, "reversal"), ("correction", None, "correction")])
  def test_gives_a_storno_the_reversal_role_and_no_subject_its_source_id_is_its_originals(self, source_type: str, source_id: str | None, role: str) -> None:
    event = projected(source_type, source_id)
    assert (event["kind"], event["role"], event["subject"]) == (f"ledger.{source_type}", role, None)

  def test_names_the_import_job_of_an_imported_verifikat_and_of_the_ib_the_import_booked_from_its_import_batch(self) -> None:
    job = {"type": "sie_import", "id": JOB}
    imported = projected("import", import_batch_id=JOB)
    assert (imported["kind"], imported["role"], imported["subject"]) == ("ledger.history_import", "produced", job)
    ib = projected("opening_balance", import_batch_id=JOB)
    assert (ib["kind"], ib["subject"]) == ("ledger.opening_balance", job)
    # An IB typed by hand has no import batch; an undo's storno is a storno.
    typed = projected("opening_balance")
    assert (typed["kind"], typed["subject"]) == ("ledger.opening_balance", None)
    undone = projected("storno", import_batch_id=JOB)
    assert (undone["kind"], undone["role"], undone["subject"]) == ("ledger.storno", "reversal", None)

  def test_projects_a_manual_voucher_as_ledger_manual_and_an_unknown_source_type_as_no_kind(self) -> None:
    manual, unknown = projected("manual"), projected("from_the_future", DOC)
    assert (manual["kind"], manual["subject"]) == ("ledger.manual", None)
    assert (unknown["kind"], unknown["subject"]) == (None, None)

  def test_reads_a_database_row_as_it_is(self) -> None:
    event = project_business_event({"id": UUID(JOB), "source_type": "expense_claim", "source_id": UUID(DOC), "entry_date": date(2025, 3, 14)})
    assert (event["journal_entry_id"], event["occurred_on"], event["subject"]) == (JOB, "2025-03-14", {"type": "expense_claim", "id": DOC})

  def test_names_only_source_types_and_handles_that_exist(self) -> None:
    assert set(SUBJECT_TYPE_BY_SOURCE_TYPE) | IMPORTED_SOURCE_TYPES <= set(KIND_BY_SOURCE_TYPE)
    assert set(SUBJECT_TYPE_BY_SOURCE_TYPE.values()) | {"sie_import"} <= set(get_args(getattr(HandleType, "__value__", HandleType)))
