"""Ports of the refused-delete cases of src/lib/errors/__tests__: depreciation-voucher-delete-refusal.test.ts,
foreign-key-refusals.test.ts and foreign-key-refusal-agents.test.ts (issue #2831).

Each foreign key is ON DELETE RESTRICT or NO ACTION, so Postgres refuses the DELETE before anything is removed and the
route hands that raw error to get_error_message. Each refusal must say what the row is and what to do instead, never
the database's text. Over MCP and v1 the same refusal is a code to branch on, English an agent can act on and a
remediation naming the way back.
"""

import json
import re
from typing import Any

import pytest
import structlog
from api.common.error_messages import get_error_message
from api.common.errors import error_response, get_structured_error
from api.common.foreign_key_refusal import foreign_key_refusal

ROW_ID = "4bbade92-9d6c-43cd-b0ff-700d18c78a3c"


def refusal(constraint: str, parent: str, child: str) -> dict[str, Any]:
  """The error object the driver returns for a refused delete, verbatim shape."""
  return {
    "code": "23503",
    "message": f'update or delete on table "{parent}" violates foreign key constraint "{constraint}" on table "{child}"',
    "details": f'Key (id)=({ROW_ID}) is still referenced from table "{child}".',
    "hint": None,
  }


# ── depreciation-voucher-delete-refusal.test.ts ─────────────────────────────────────────────────────────────

REFUSAL = refusal("depreciation_schedules_journal_entry_id_fkey", "journal_entries", "depreciation_schedules")
SV = "Verifikatet bokför en avskrivning i anläggningsregistret och kan inte raderas. Gör en rättelse (storno) i stället."


class TestDeletingADepreciationVoucher:
  def test_names_the_register_and_the_way_out_as_the_voucher_delete_route_calls_it(self) -> None:
    assert get_error_message(REFUSAL, context="journal_entry", status_code=400) == SV

  def test_does_so_without_a_context_too(self) -> None:
    assert get_error_message(REFUSAL) == SV

  def test_has_an_english_message(self) -> None:
    en = get_error_message(REFUSAL, context="journal_entry", locale="en")
    assert re.search("depreciation", en, re.I)
    assert re.search("storno", en, re.I)

  def test_is_keyed_on_this_one_constraint(self) -> None:
    other = {
      **REFUSAL,
      "message": 'update or delete on table "journal_entries" violates foreign key constraint "salary_runs_salary_entry_id_fkey" on table "salary_runs"',
      "details": 'Key (id)=(x) is still referenced from table "salary_runs".',
    }
    msg = get_error_message(other, context="journal_entry", status_code=400)
    assert msg != SV
    assert msg != other["message"]

  def test_is_keyed_on_23503(self) -> None:
    assert get_error_message({**REFUSAL, "code": "23505"}, context="journal_entry") != SV

  def test_never_leaks_the_raw_constraint_name_or_a_row_id(self) -> None:
    msg = get_error_message(REFUSAL, context="journal_entry", status_code=400)
    assert not re.search(r"_fkey|foreign key|4bbade92", msg)


# ── foreign-key-refusals.test.ts ────────────────────────────────────────────────────────────────────────────

VOUCHER_ROUTE: dict[str, Any] = {"context": "journal_entry", "status_code": 400}
PAYROLL_VOUCHER_SV = "Verifikatet bokför en lönekörning och kan inte raderas. Använd Korrigera lönekörning (storno) på lönekörningen i stället."

CASES: list[dict[str, Any]] = [
  {
    "constraint": "assets_disposal_journal_entry_id_fkey",
    "parent": "journal_entries",
    "child": "assets",
    "options": VOUCHER_ROUTE,
    "sv": "Verifikatet bokför en avyttring i anläggningsregistret och kan inte raderas. Gör en rättelse (storno) i stället.",
    "en": [r"disposal", r"storno"],
  },
  {
    "constraint": "accrual_schedule_installments_journal_entry_id_fkey",
    "parent": "journal_entries",
    "child": "accrual_schedule_installments",
    "options": VOUCHER_ROUTE,
    "sv": "Verifikatet löser upp en periodisering och kan inte raderas. Gör en rättelse (storno) i stället.",
    "en": [r"accrual", r"storno"],
  },
  {
    "constraint": "accrual_schedules_origin_journal_entry_id_fkey",
    "parent": "journal_entries",
    "child": "accrual_schedules",
    "options": VOUCHER_ROUTE,
    "sv": "Verifikatet bokför en faktura som periodiseras och kan inte raderas. Kreditera fakturan i stället, så avbryts periodiseringen.",
    "en": [r"accru", r"credit the invoice"],
  },
  *(
    {
      "constraint": f"salary_runs_{kind}_entry_id_fkey",
      "parent": "journal_entries",
      "child": "salary_runs",
      "options": VOUCHER_ROUTE,
      "sv": PAYROLL_VOUCHER_SV,
      "en": [r"payroll run", r"storno"],
    }
    for kind in ("salary", "avgifter", "vacation", "pension")
  ),
  {
    "constraint": "salary_payment_files_salary_run_id_fkey",
    "parent": "salary_runs",
    "child": "salary_payment_files",
    "options": {},
    "sv": "Lönekörningen kan inte raderas eftersom en betalfil har skapats för den, och betalfilen ska sparas i sju år. Ändra lönekörningen i stället.",
    "en": [r"payment file", r"seven years"],
  },
  {
    # crm#230: Arkiv's delete on a receipt that is still a bank transaction's underlag.
    "constraint": "transactions_document_id_fkey",
    "parent": "document_attachments",
    "child": "transactions",
    "options": {},
    "sv": "Underlaget är kopplat till en banktransaktion och kan inte tas bort. Koppla bort det från transaktionen först.",
    "en": [r"bank transaction", r"detach"],
  },
]


@pytest.mark.parametrize("c", CASES, ids=[c["constraint"] for c in CASES])
class TestRefusedDelete:
  def test_names_the_register_and_the_way_out_as_the_route_calls_it(self, c: dict[str, Any]) -> None:
    assert get_error_message(refusal(c["constraint"], c["parent"], c["child"]), **c["options"]) == c["sv"]

  def test_does_so_without_options_too(self, c: dict[str, Any]) -> None:
    assert get_error_message(refusal(c["constraint"], c["parent"], c["child"])) == c["sv"]

  def test_has_an_english_message(self, c: dict[str, Any]) -> None:
    en = get_error_message(refusal(c["constraint"], c["parent"], c["child"]), **c["options"], locale="en")
    assert en != c["sv"]
    for word in c["en"]:
      assert re.search(word, en, re.I)

  def test_never_leaks_the_raw_constraint_name_the_tables_or_the_row_id(self, c: dict[str, Any]) -> None:
    for locale in ("sv", "en"):
      msg = get_error_message(refusal(c["constraint"], c["parent"], c["child"]), **c["options"], locale=locale)
      assert not re.search(r"_fkey|foreign key|violates|4bbade92", msg)
      assert c["child"] not in msg

  def test_is_keyed_on_23503(self, c: dict[str, Any]) -> None:
    error = refusal(c["constraint"], c["parent"], c["child"])
    assert get_error_message({**error, "code": "23505"}, **c["options"]) != c["sv"]


# ── foreign-key-refusal-agents.test.ts ──────────────────────────────────────────────────────────────────────


def refused_delete(parent: str, constraint: str, child: str) -> dict[str, Any]:
  return {
    "code": "23503",
    "message": f'update or delete on table "{parent}" violates foreign key constraint "{constraint}" on table "{child}"',
    "details": f'Key (id)=(7d0c2c1e-5b1a-4a0e-9c2e-2f6a1b3c4d5e) is still referenced from table "{child}".',
    "hint": None,
  }


PAYROLL_VOUCHER = refused_delete("journal_entries", "salary_runs_salary_entry_id_fkey", "salary_runs")
ACCRUAL_ORIGIN = refused_delete("journal_entries", "accrual_schedules_origin_journal_entry_id_fkey", "accrual_schedules")
PAYMENT_FILE = refused_delete("salary_runs", "salary_payment_files_salary_run_id_fkey", "salary_payment_files")
UNMAPPED = refused_delete("customers", "recurring_invoice_schedules_customer_id_fkey", "recurring_invoice_schedules")
MISSING_PARENT = {
  "code": "23503",
  "message": 'insert or update on table "salary_payment_files" violates foreign key constraint "salary_payment_files_salary_run_id_fkey"',
  "details": 'Key (salary_run_id)=(00000000-0000-4000-8000-000000000000) is not present in table "salary_runs".',
  "hint": None,
}

LOG = structlog.get_logger()


def body_of(response: Any) -> dict[str, Any]:
  return json.loads(response.body)


class TestForeignKeyRefusal:
  def test_resolves_a_mapped_constraint_to_its_code_register_and_referencing_table(self) -> None:
    payroll = foreign_key_refusal(PAYROLL_VOUCHER)
    assert payroll is not None
    assert (payroll.code, payroll.register, payroll.referenced_by) == ("JOURNAL_ENTRY_DELETE_BLOCKED_BY_REGISTER", "payroll", "salary_runs")
    payment_file = foreign_key_refusal(PAYMENT_FILE)
    assert payment_file is not None
    assert (payment_file.code, payment_file.register, payment_file.referenced_by) == (
      "SALARY_RUN_DELETE_BLOCKED_BY_PAYMENT_FILE",
      "payment_file",
      "salary_payment_files",
    )

  @pytest.mark.parametrize(
    ("constraint", "table"),
    [("salary_absence_days_carried_to_run_fkey", "salary_absence_days"), ("salary_worked_days_carried_to_run_fkey", "salary_worked_days")],
  )
  def test_refuses_to_delete_a_draft_run_late_days_are_carried_to_for_both_registers_in_swedish_for_the_dashboard(
    self, constraint: str, table: str
  ) -> None:
    refused = refused_delete("salary_runs", constraint, table)
    found = foreign_key_refusal(refused)
    assert found is not None
    assert (found.code, found.register, found.referenced_by) == ("SALARY_RUN_DELETE_BLOCKED_BY_LATE_DAYS", "late_days", table)
    assert "sent kända dagar" in get_error_message(refused)

  def test_gives_an_unmapped_refused_delete_the_general_code_and_names_the_referencing_table(self) -> None:
    unmapped = foreign_key_refusal(UNMAPPED)
    assert unmapped is not None
    assert (unmapped.code, unmapped.register, unmapped.referenced_by, unmapped.message_sv) == (
      "RECORD_STILL_REFERENCED",
      None,
      "recurring_invoice_schedules",
      None,
    )

  def test_reads_the_error_nested_under_error(self) -> None:
    nested = foreign_key_refusal({"error": PAYMENT_FILE})
    assert nested is not None and nested.code == "SALARY_RUN_DELETE_BLOCKED_BY_PAYMENT_FILE"

  def test_leaves_an_insert_that_points_at_a_missing_row_alone(self) -> None:
    assert foreign_key_refusal(MISSING_PARENT) is None

  def test_leaves_every_other_database_error_alone(self) -> None:
    assert foreign_key_refusal({"code": "23505", "message": 'duplicate key value violates unique constraint "x_pkey"'}) is None
    assert foreign_key_refusal(Exception("boom")) is None
    assert foreign_key_refusal(None) is None


class TestMcpToolErrors:
  def test_a_payroll_voucher(self) -> None:
    structured = get_structured_error(PAYROLL_VOUCHER)
    assert structured.code == "JOURNAL_ENTRY_DELETE_BLOCKED_BY_REGISTER"
    assert structured.message_en == "This voucher posts a payroll run and cannot be deleted. Use Correct payroll run (storno) on the payroll run instead."
    assert structured.message_sv == PAYROLL_VOUCHER_SV
    assert structured.remediation is not None
    assert re.search(r"salary-runs/\{id\}/correct", structured.remediation["description"])
    assert structured.remediation["tool"] == "gnubok_correct_salary_run"
    assert structured.retryable is False

  def test_an_accrual_origin_names_the_credit_tools_instead_of_storno(self) -> None:
    structured = get_structured_error(ACCRUAL_ORIGIN)
    assert structured.code == "JOURNAL_ENTRY_DELETE_BLOCKED_BY_REGISTER"
    assert structured.remediation is not None
    assert structured.remediation["tool"] == "gnubok_credit_supplier_invoice"
    assert "gnubok_credit_invoice" in structured.remediation["description"]

  def test_a_payment_file_points_at_editing_the_draft_run(self) -> None:
    structured = get_structured_error(PAYMENT_FILE)
    assert structured.code == "SALARY_RUN_DELETE_BLOCKED_BY_PAYMENT_FILE"
    assert structured.remediation is not None and structured.remediation["tool"] == "gnubok_update_salary_run"
    assert structured.retryable is False

  def test_an_unmapped_refusal(self) -> None:
    structured = get_structured_error(UNMAPPED)
    assert structured.code == "RECORD_STILL_REFERENCED"
    assert "recurring_invoice_schedules" in structured.message_en
    assert "violates foreign key constraint" not in structured.message_en
    assert structured.message_sv == "Posten kan inte ändras eftersom den refereras av annan data."
    assert structured.retryable is False

  def test_a_missing_parent_insert_keeps_its_previous_handling(self) -> None:
    assert get_structured_error(MISSING_PARENT).code != "RECORD_STILL_REFERENCED"


class TestErrorResponse:
  def test_a_mapped_refusal_is_a_409_with_its_code_both_sentences_the_remediation_and_what_holds_the_row(self) -> None:
    res = error_response(PAYROLL_VOUCHER, LOG, request_id="req-1")
    assert res.status_code == 409
    error = body_of(res)["error"]
    assert error["code"] == "JOURNAL_ENTRY_DELETE_BLOCKED_BY_REGISTER"
    assert error["message"] == PAYROLL_VOUCHER_SV
    assert error["message_en"] == "This voucher posts a payroll run and cannot be deleted. Use Correct payroll run (storno) on the payroll run instead."
    assert error["details"] == {"pgCode": "23503", "referenced_by": "salary_runs", "register": "payroll"}
    assert "Do not reverse one of them on its own" in error["remediation"]["description"]

  def test_an_unmapped_refusal_is_a_409_record_still_referenced(self) -> None:
    res = error_response(UNMAPPED, LOG)
    assert res.status_code == 409
    body = body_of(res)
    assert body["error"]["code"] == "RECORD_STILL_REFERENCED"
    assert body["error"]["details"]["referenced_by"] == "recurring_invoice_schedules"
    assert "violates foreign key constraint" not in json.dumps(body)

  def test_other_database_errors_keep_their_mapping(self) -> None:
    res = error_response({"code": "23505", "message": 'duplicate key value violates unique constraint "x_pkey"'}, LOG)
    assert res.status_code == 400
    assert body_of(res)["error"]["code"] == "VALIDATION_ERROR"

  def test_the_dashboard_shows_the_envelope_its_own_sentence_in_either_language(self) -> None:
    body = body_of(error_response(ACCRUAL_ORIGIN, LOG))
    assert (
      get_error_message(body)
      == "Verifikatet bokför en faktura som periodiseras och kan inte raderas. Kreditera fakturan i stället, så avbryts periodiseringen."
    )
    assert (
      get_error_message(body, locale="en")
      == "This voucher books an invoice that is being accrued and cannot be deleted. Credit the invoice instead, which cancels the accrual."
    )


@pytest.mark.asyncio
async def test_a_real_refused_delete_from_postgres_is_the_409(session) -> None:
  """The driver's own error for a RESTRICT foreign key (not a literal) takes the same path: SQLSTATE 23503 and the
  server's sentence reach foreign_key_refusal through the driver adapter."""
  from sqlalchemy import text
  from sqlalchemy.exc import DBAPIError

  await session.execute(text("CREATE TEMP TABLE fk_parent (id int PRIMARY KEY)"))
  await session.execute(text("CREATE TEMP TABLE fk_child (id int, parent_id int CONSTRAINT fk_child_parent_id_fkey REFERENCES fk_parent ON DELETE RESTRICT)"))
  await session.execute(text("INSERT INTO fk_parent VALUES (1)"))
  await session.execute(text("INSERT INTO fk_child VALUES (1, 1)"))
  with pytest.raises(DBAPIError) as raised:
    async with session.begin_nested():
      await session.execute(text("DELETE FROM fk_parent WHERE id = 1"))
  res = error_response(raised.value, LOG, request_id="req-pg")
  assert res.status_code == 409
  error = body_of(res)["error"]
  assert error["code"] == "RECORD_STILL_REFERENCED"
  assert error["details"] == {"pgCode": "23503", "referenced_by": "fk_child"}
  assert get_structured_error(raised.value).code == "RECORD_STILL_REFERENCED"
  assert get_error_message(raised.value) == "Posten kan inte ändras eftersom den refereras av annan data."
