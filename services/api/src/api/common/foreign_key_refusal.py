# ruff: noqa: E501 (Swedish and English messages are kept on one line, verbatim from the TS)
"""A delete the database refused because other rows still point at the one being deleted
(lib/errors/foreign-key-refusal.ts).

Postgres 23503 on "update or delete on table ...": a RESTRICT or NO ACTION foreign key. One definition for every
reader:
  - get_error_message (the dashboard): the Swedish sentence for a person.
  - get_structured_error (MCP tool errors) and error_response (v1 and the session API): a stable code an agent can
    branch on, an English sentence, and a remediation naming the way back (#2831).

The other 23503, "insert or update on table ...", means the row points at something that does not exist. That is not
a refusal of a delete, so it is not matched here and keeps its generic handling.

Every mapped constraint is a delete a user or an agent can start and the database refuses on purpose, before
anything is removed. A posted verifikat is corrected, never deleted (BFL 5 kap. 5 §), so each sentence names the
register's own way back:
  - depreciation_schedules_journal_entry_id_fkey: planenlig avskrivning.
  - assets_disposal_journal_entry_id_fkey: avyttring or utrangering.
  - accrual_schedule_installments_journal_entry_id_fkey: a periodisering's monthly upplösning.
  - accrual_schedules_origin_journal_entry_id_fkey: the invoice booking a periodisering starts from. Crediting the
    invoice cancels the schedule and reverses its upplösningar.
  - salary_runs_*_entry_id_fkey: the four verifikat a booked payroll run posts; the run's own storno (Korrigera
    lönekörning) reverses all of them together.
  - salary_payment_files_salary_run_id_fkey: a draft run whose payment file was generated. The file is
    räkenskapsinformation kept for seven years, so the run stays.
  - salary_absence_days_carried_to_run_fkey and salary_worked_days_carried_to_run_fkey: a draft that late days from
    an earlier, already paid period are carried to. Deleting it would leave the days deducted by no run, so the days
    go first.
  - transactions_document_id_fkey: a document that is still a bank transaction's underlag (ON DELETE RESTRICT). It
    is detached from the transaction first.
"""

import dataclasses
import re
from dataclasses import dataclass
from typing import Any, Literal

from api.common.error_entry import StructuredErrorRemediation
from api.common.js_error import UNDEFINED, Undefined, as_js, is_object, is_object_prototype_key, js_trim, prop

type ForeignKeyRefusalCode = Literal[
  "JOURNAL_ENTRY_DELETE_BLOCKED_BY_REGISTER",
  "SALARY_RUN_DELETE_BLOCKED_BY_PAYMENT_FILE",
  "SALARY_RUN_DELETE_BLOCKED_BY_LATE_DAYS",
  "DOCUMENT_DELETE_BLOCKED_BY_TRANSACTION",
  "RECORD_STILL_REFERENCED",
]

FOREIGN_KEY_REFUSAL_CODES: frozenset[str] = frozenset(
  {
    "JOURNAL_ENTRY_DELETE_BLOCKED_BY_REGISTER",
    "SALARY_RUN_DELETE_BLOCKED_BY_PAYMENT_FILE",
    "SALARY_RUN_DELETE_BLOCKED_BY_LATE_DAYS",
    "DOCUMENT_DELETE_BLOCKED_BY_TRANSACTION",
    "RECORD_STILL_REFERENCED",
  }
)

# Which register holds a refused row, for agents that branch further.
type ForeignKeyRefusalRegister = Literal[
  "depreciation", "disposal", "accrual_release", "accrual_origin", "payroll", "payment_file", "late_days", "bank_transaction"
]


@dataclass(frozen=True, slots=True)
class _MappedRefusal:
  code: ForeignKeyRefusalCode
  register: ForeignKeyRefusalRegister
  sv: str
  en: str
  remediation: StructuredErrorRemediation


@dataclass(frozen=True, slots=True)
class ForeignKeyRefusal:
  """The TS ForeignKeyRefusal. Every field but referenced_by is UNDEFINED for a constraint named after an
  Object.prototype key, as `MAPPED_REFUSALS[constraint]` reads them off the prototype member (PLAN §1 decision 1,
  ported quirk); readers treat UNDEFINED as the TS did (`??`, truthiness, a key JSON.stringify drops)."""

  code: ForeignKeyRefusalCode | Undefined
  # The table whose rows still point at the one being deleted.
  referenced_by: str | None
  register: ForeignKeyRefusalRegister | None | Undefined
  # The sentence for a person. None when unmapped: the caller's 23503 floor applies.
  message_sv: str | None | Undefined
  message_en: str | Undefined
  remediation: StructuredErrorRemediation | Undefined


_STORNO: StructuredErrorRemediation = {
  "description": "A posted verifikat that a register points at is corrected, never deleted (BFL 5 kap. 5 §). Reverse it with storno (gnubok_reverse_journal_entry), or correct it inline with gnubok_correct_entry while the period is open and unlocked.",
  "tool": "gnubok_reverse_journal_entry",
}

_DEPRECIATION_VOUCHER = _MappedRefusal(
  "JOURNAL_ENTRY_DELETE_BLOCKED_BY_REGISTER",
  "depreciation",
  "Verifikatet bokför en avskrivning i anläggningsregistret och kan inte raderas. Gör en rättelse (storno) i stället.",
  "This voucher posts a depreciation in the fixed asset register and cannot be deleted. Make a correction (storno) instead.",
  _STORNO,
)
_DISPOSAL_VOUCHER = _MappedRefusal(
  "JOURNAL_ENTRY_DELETE_BLOCKED_BY_REGISTER",
  "disposal",
  "Verifikatet bokför en avyttring i anläggningsregistret och kan inte raderas. Gör en rättelse (storno) i stället.",
  "This voucher posts a disposal in the fixed asset register and cannot be deleted. Make a correction (storno) instead.",
  _STORNO,
)
_ACCRUAL_RELEASE_VOUCHER = _MappedRefusal(
  "JOURNAL_ENTRY_DELETE_BLOCKED_BY_REGISTER",
  "accrual_release",
  "Verifikatet löser upp en periodisering och kan inte raderas. Gör en rättelse (storno) i stället.",
  "This voucher releases an accrual and cannot be deleted. Make a correction (storno) instead.",
  _STORNO,
)
_ACCRUAL_ORIGIN_VOUCHER = _MappedRefusal(
  "JOURNAL_ENTRY_DELETE_BLOCKED_BY_REGISTER",
  "accrual_origin",
  "Verifikatet bokför en faktura som periodiseras och kan inte raderas. Kreditera fakturan i stället, så avbryts periodiseringen.",
  "This voucher books an invoice that is being accrued and cannot be deleted. Credit the invoice instead, which cancels the accrual.",
  {
    "description": "Credit the invoice this voucher books (gnubok_credit_supplier_invoice for a supplier invoice, gnubok_credit_invoice for a customer invoice). Crediting cancels the accrual schedule and reverses its posted releases.",
    "tool": "gnubok_credit_supplier_invoice",
  },
)
_PAYROLL_VOUCHER = _MappedRefusal(
  "JOURNAL_ENTRY_DELETE_BLOCKED_BY_REGISTER",
  "payroll",
  "Verifikatet bokför en lönekörning och kan inte raderas. Använd Korrigera lönekörning (storno) på lönekörningen i stället.",
  "This voucher posts a payroll run and cannot be deleted. Use Correct payroll run (storno) on the payroll run instead.",
  {
    "description": "Correct the payroll run as a whole: gnubok_correct_salary_run, or POST /api/v1/companies/{companyId}/salary-runs/{id}/correct (Korrigera lönekörning in the dashboard), reverses all of the run's verifikat together. Do not reverse one of them on its own.",
    "tool": "gnubok_correct_salary_run",
  },
)
_PAYROLL_RUN_WITH_PAYMENT_FILE = _MappedRefusal(
  "SALARY_RUN_DELETE_BLOCKED_BY_PAYMENT_FILE",
  "payment_file",
  "Lönekörningen kan inte raderas eftersom en betalfil har skapats för den, och betalfilen ska sparas i sju år. Ändra lönekörningen i stället.",
  "This payroll run cannot be deleted because a payment file was generated for it, and that file must be kept for seven years. Edit the payroll run instead.",
  {
    "description": "A generated payment file is kept for seven years, so the run it belongs to stays. Edit the draft run instead (gnubok_set_run_salary, gnubok_update_salary_run), or leave it unbooked.",
    "tool": "gnubok_update_salary_run",
  },
)
_PAYROLL_RUN_WITH_LATE_DAYS = _MappedRefusal(
  "SALARY_RUN_DELETE_BLOCKED_BY_LATE_DAYS",
  "late_days",
  "Lönekörningen kan inte raderas eftersom sent kända dagar från en tidigare, redan utbetald eller deklarerad period ska dras i den. Ta bort de dagarna först, eller låt körningen vara kvar.",
  "This payroll run cannot be deleted because late days from an earlier, already paid or declared period are carried to it. Remove those days first, or keep the run.",
  {
    "description": "Absence days from an earlier, already paid or declared period are carried to this draft run (carried_to_run_id) and would be deducted by no run without it. Delete those days first (gnubok_delete_absence; list them with gnubok_list_absence), then delete the run, or keep it.",
    "tool": "gnubok_delete_absence",
  },
)
# The same refusal when worked hours are what is carried to the run.
_PAYROLL_RUN_WITH_LATE_HOURS = dataclasses.replace(
  _PAYROLL_RUN_WITH_LATE_DAYS,
  remediation={
    "description": "Worked hours from an earlier, already paid or declared period are carried to this draft run (carried_to_run_id) and would be paid by no run without it. Delete those hours first (gnubok_delete_worked_days; list them with gnubok_list_worked_days), then delete the run, or keep it.",
    "tool": "gnubok_delete_worked_days",
  },
)
_DOCUMENT_ON_TRANSACTION = _MappedRefusal(
  "DOCUMENT_DELETE_BLOCKED_BY_TRANSACTION",
  "bank_transaction",
  "Underlaget är kopplat till en banktransaktion och kan inte tas bort. Koppla bort det från transaktionen först.",
  "The document is attached to a bank transaction and cannot be deleted. Detach it from the transaction first.",
  {
    "description": "The document is the underlag of a bank transaction (transactions.document_id). Detach it from the transaction first (POST /api/v1/companies/{companyId}/transactions/{id}/detach-document), then delete it. A document linked to a verifikat is never deleted.",
  },
)

_MAPPED_REFUSALS: dict[str, _MappedRefusal] = {
  "depreciation_schedules_journal_entry_id_fkey": _DEPRECIATION_VOUCHER,
  "assets_disposal_journal_entry_id_fkey": _DISPOSAL_VOUCHER,
  "accrual_schedule_installments_journal_entry_id_fkey": _ACCRUAL_RELEASE_VOUCHER,
  "accrual_schedules_origin_journal_entry_id_fkey": _ACCRUAL_ORIGIN_VOUCHER,
  "salary_runs_salary_entry_id_fkey": _PAYROLL_VOUCHER,
  "salary_runs_avgifter_entry_id_fkey": _PAYROLL_VOUCHER,
  "salary_runs_vacation_entry_id_fkey": _PAYROLL_VOUCHER,
  "salary_runs_pension_entry_id_fkey": _PAYROLL_VOUCHER,
  "salary_payment_files_salary_run_id_fkey": _PAYROLL_RUN_WITH_PAYMENT_FILE,
  "salary_absence_days_carried_to_run_fkey": _PAYROLL_RUN_WITH_LATE_DAYS,
  "salary_worked_days_carried_to_run_fkey": _PAYROLL_RUN_WITH_LATE_HOURS,
  "transactions_document_id_fkey": _DOCUMENT_ON_TRANSACTION,
}

_STILL_REFERENCED_REMEDIATION: StructuredErrorRemediation = {
  "description": "Other records still point at this one; details.referenced_by names their table. Remove or re-point those records first, or keep this one (archive or deactivate it where the resource supports that). Retrying the same delete will not help.",
}

_REFUSED_DELETE_RE = re.compile(r'update or delete on table "[^"]+" violates foreign key constraint "([^"]+)" on table "([^"]+)"')


def _database_error(err: Any) -> tuple[str, str] | None:
  """The (code, message) pair a Postgres error carries, directly or nested under `error`."""
  err = as_js(err)
  if not is_object(err):
    return None
  code, message = prop(err, "code"), prop(err, "message")
  if isinstance(code, str) and isinstance(message, str):
    return code, message
  inner = as_js(prop(err, "error"))
  if is_object(inner):
    code, message = prop(inner, "code"), prop(inner, "message")
    if isinstance(code, str) and isinstance(message, str):
      return code, message
  return None


def foreign_key_refusal(err: Any) -> ForeignKeyRefusal | None:
  """The refusal a database error describes, or None when it is not a refused delete. Accepts the error as the
  driver raised it, as a `{code, message}` object, or nested under `error`."""
  db = _database_error(err)
  if db is None or db[0] != "23503":
    return None
  match = _REFUSED_DELETE_RE.match(js_trim(db[1]))
  if match is None:
    return None
  constraint, referenced_by = match.group(1), match.group(2)
  # `MAPPED_REFUSALS[constraint]` on a constraint named after an Object.prototype key ('constructor', 'toString', ...)
  # is the truthy prototype member, and every field read off it is undefined (PLAN §1 decision 1, ported quirk;
  # DECISIONS 2026-11-15, pinned against Node by test_parity_errors_prototype_keys.py).
  if is_object_prototype_key(constraint):
    return ForeignKeyRefusal(UNDEFINED, referenced_by, UNDEFINED, UNDEFINED, UNDEFINED, UNDEFINED)
  mapped = _MAPPED_REFUSALS.get(constraint)
  if mapped is not None:
    return ForeignKeyRefusal(mapped.code, referenced_by, mapped.register, mapped.sv, mapped.en, mapped.remediation)
  return ForeignKeyRefusal(
    "RECORD_STILL_REFERENCED",
    referenced_by,
    None,
    None,
    f"This record cannot be deleted because other records still refer to it (table {referenced_by}).",
    _STILL_REFERENCED_REMEDIATION,
  )
