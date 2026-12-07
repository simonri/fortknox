"""Port of src/lib/errors/__tests__/period-lock-refusal.test.ts.

The database's lock refusals are plain text (triggers are never edited), so they are read in one table
(api.common.database_refusal, ported early by platform.delta.04). Routes and services ask is_period_lock_refusal /
is_lock_date_refusal instead of matching the sentences themselves, and classify_error answers PERIOD_LOCKED for every
one of them, except a document on a verifikat in a locked year: DOC_UPLOAD_PERIOD_LOCKED. Those readers are
get-structured-error.ts at the pin (platform.delta.05) and the registry entries structured-errors.ts (platform.delta.06),
so their cases are behind_pin; the table itself runs now.

The last describe read the lock sentences from Accounted's migrations. Fortknox runs those posting functions in
Python (journal_rpc.py and their owners' services), so it reads the sentences each `commit_*` /
`split_asset_at_k3_transition` port raises from its source.
"""

import ast
import json
import re
from pathlib import Path
from typing import Any

import pytest
import structlog
from api.common import errors
from api.common.database_refusal import database_refusal
from api.common.error_messages import get_error_message
from api.common.errors import error_response, get_structured_error
from api.common.js_error import error_with
from api.common.structured_errors import get_error_entry
from api.tests.platform.errors_at_pin import at_pin, errors_at_pin, pin_value

PERIOD = {"code": "P0001", "message": 'Cannot write to locked/closed fiscal period "2025" (is_closed=t, locked_at=2026-01-31)'}
LOCK_DATE = Exception("Bokföringen är låst t.o.m. 2025-12-31. Ändringar före detta datum kan inte göras.")
TAX_ADJUSTMENTS = {"code": "P0001", "message": "Fiscal period is locked for tax adjustments"}
TAX_ELECTIONS = {"code": "P0001", "message": "Fiscal period is locked for tax depreciation elections"}

# enforce_period_lock_documents (migration 017), as each document door's service wraps it.
DOCUMENT_TRIGGER = "Cannot attach documents to entries in a locked/closed fiscal period"
DOCUMENT_REFUSALS: list[Any] = [
  {"code": "P0001", "message": DOCUMENT_TRIGGER},
  error_with(f"Failed to create document record: {DOCUMENT_TRIGGER}", code="P0001"),
  Exception(f"Failed to create document record: {DOCUMENT_TRIGGER}"),
  Exception(f"Failed to link document: {DOCUMENT_TRIGGER}"),
  Exception(f"Failed to create new version: {DOCUMENT_TRIGGER}"),
]

LOG = structlog.get_logger()


def _field(value: Any, name: str) -> Any:
  return value[name] if isinstance(value, dict) else getattr(value, name)


def _entry(code: str) -> Any:
  found = get_error_entry(code)
  assert found is not None
  return found


class TestTheDatabaseRefusalTable:
  """databaseRefusal itself, ported early: every lock sentence reads as a lock, the document trigger first."""

  @pytest.mark.parametrize("message", [PERIOD["message"], str(LOCK_DATE), TAX_ADJUSTMENTS["message"], TAX_ELECTIONS["message"]])
  def test_reads_each_lock_sentence_as_period_locked(self, message: str) -> None:
    found = database_refusal(message)
    assert found is not None and found.code == "PERIOD_LOCKED"

  def test_reads_the_document_trigger_as_doc_upload_period_locked_before_the_generic_lock(self) -> None:
    found = database_refusal(f"Failed to link document: {DOCUMENT_TRIGGER}")
    assert found is not None and found.code == "DOC_UPLOAD_PERIOD_LOCKED"

  def test_tells_the_lock_date_apart(self) -> None:
    assert database_refusal(str(LOCK_DATE)).lock_date is True  # type: ignore[union-attr]
    assert database_refusal("Bookkeeping is locked through 2025-12-31").lock_date is True  # type: ignore[union-attr]
    assert database_refusal(PERIOD["message"]).lock_date is False  # type: ignore[union-attr]

  def test_is_none_for_any_other_failure(self) -> None:
    assert database_refusal("duplicate key value violates unique constraint") is None
    assert database_refusal("permission denied") is None


LOCKS = [
  pytest.param(e, id=i) for i, e in (("period", PERIOD), ("lock_date", LOCK_DATE), ("tax_adjustments", TAX_ADJUSTMENTS), ("tax_elections", TAX_ELECTIONS))
]


@at_pin("classifyError, isPeriodLockRefusal and isLockDateRefusal")
class TestDatabaseLockRefusals:
  @pytest.mark.parametrize("error", LOCKS)
  def test_classifies_as_period_locked(self, error: Any) -> None:
    assert _field(pin_value(errors, "classify_error")(error), "code") == "PERIOD_LOCKED"
    assert pin_value(errors, "is_period_lock_refusal")(error) is True

  def test_reads_a_bare_message_as_well_as_an_error(self) -> None:
    is_period_lock_refusal = pin_value(errors, "is_period_lock_refusal")
    assert is_period_lock_refusal(PERIOD["message"]) is True
    assert is_period_lock_refusal(DOCUMENT_TRIGGER) is True
    assert is_period_lock_refusal(None) is False

  def test_tells_the_company_lock_date_apart_from_a_period_lock(self) -> None:
    is_lock_date_refusal = pin_value(errors, "is_lock_date_refusal")
    assert is_lock_date_refusal(LOCK_DATE) is True
    assert is_lock_date_refusal(PERIOD) is False
    assert is_lock_date_refusal(TAX_ADJUSTMENTS) is False
    assert is_lock_date_refusal(DOCUMENT_REFUSALS[0]) is False

  def test_is_false_for_any_other_failure(self) -> None:
    is_period_lock_refusal = pin_value(errors, "is_period_lock_refusal")
    assert is_period_lock_refusal(Exception("duplicate key value violates unique constraint")) is False
    assert is_period_lock_refusal({"code": "42501", "message": "permission denied"}) is False


class TestADocumentOnAVerifikatInALockedOrClosedYear:
  @pytest.mark.parametrize("error", [pytest.param(e, id=str(i)) for i, e in enumerate(DOCUMENT_REFUSALS)])
  @at_pin("DOC_UPLOAD_PERIOD_LOCKED at every door")
  def test_is_doc_upload_period_locked_at_every_door(self, error: Any) -> None:
    answer = _entry("DOC_UPLOAD_PERIOD_LOCKED")
    assert pin_value(errors, "is_period_lock_refusal")(error) is True
    classified = pin_value(errors, "classify_error")(error)
    assert (_field(classified, "code"), _field(classified, "transient")) == ("DOC_UPLOAD_PERIOD_LOCKED", False)

    # REST (and v1 through it): a 400 with the registry's sentences and next step.
    res = error_response(error, LOG, request_id="req-1")
    assert res.status_code == 400
    body = json.loads(bytes(res.body))
    assert body["error"]["code"] == "DOC_UPLOAD_PERIOD_LOCKED"
    assert body["error"]["message"] == answer.message_sv
    assert body["error"]["message_en"] == answer.message_en
    assert body["error"]["remediation"] == answer.remediation

    # MCP: the same code and Swedish sentence, never retryable.
    structured = get_structured_error(error)
    assert (structured.code, structured.message_sv, structured.retryable) == ("DOC_UPLOAD_PERIOD_LOCKED", answer.message_sv, False)

    # The UI's reading of a raw error: the same sentence, not the one about creating a verifikat that the generic lock
    # pattern gives.
    assert get_error_message(error) == answer.message_sv

  @at_pin("DOC_UPLOAD_PERIOD_LOCKED's copy")
  def test_says_why_and_the_way_forward_the_product_offers(self) -> None:
    answer = _entry("DOC_UPLOAD_PERIOD_LOCKED")
    assert answer.http_status == 400
    assert "låst eller stängt räkenskapsår" in answer.message_sv
    assert "Inställningar → Bokföring → Räkenskapsår" in answer.message_sv
    # True for a file refused at upload and for one already stored (a link, an attach).
    assert "kan filen ändå sparas, utan koppling till verifikationen" in answer.message_sv
    # The Dokument section is not shown to every company.
    assert "Dokument" not in answer.message_sv
    assert "Settings → Bookkeeping → Fiscal years" in answer.message_en
    assert re.search(r"gnubok_unlock_period[\s\S]*gnubok_reopen_fiscal_period_external", answer.remediation["description"])
    # v1 caches a 4xx under its Idempotency-Key: the retry after unlocking needs a new one.
    assert "with a new Idempotency-Key" in answer.remediation["description"]
    assert answer.remediation["tool"] == "gnubok_list_fiscal_periods"

  @at_pin("DOC_UPLOAD_PERIOD_LOCKED's remediation")
  def test_ends_the_upload_and_link_doors_next_step_with_keeping_the_file_unlinked(self) -> None:
    assert re.search(
      r"lock or close the year again\. A year that stays closed: the file is kept unlinked\. Send an upload again without journal_entry_id; a "
      + r"document that is already stored stays as it is \(GET /documents\?linked=false lists both\)\.$",
      _entry("DOC_UPLOAD_PERIOD_LOCKED").remediation["description"],
    )

  @at_pin("DOC_ATTACH_PERIOD_LOCKED")
  def test_is_the_answer_a_bank_row_attach_gives_when_only_the_pin_could_be_saved_with_attach_documents_own_last_step(self) -> None:
    answer = _entry("DOC_UPLOAD_PERIOD_LOCKED")
    attach = _entry("DOC_ATTACH_PERIOD_LOCKED")
    assert answer.message_sv in attach.message_sv
    assert answer.message_en in attach.message_en
    # The same way out of the year, then the attach's own case: the document is already stored, so no advice to
    # upload it again (#248).
    upload = answer.remediation["description"]
    way_out = upload[: upload.index(" A year that stays closed:")]
    assert attach.remediation["description"].startswith(f"{way_out} A year that stays closed:")
    assert "the document is already stored and stays as it is" in attach.remediation["description"]
    assert not re.search(r"upload again|journal_entry_id", attach.remediation["description"])
    assert attach.remediation["tool"] == answer.remediation["tool"]

  def test_leaves_a_verifikat_refused_in_a_locked_period_as_period_locked(self) -> None:
    assert get_error_message(PERIOD) != _entry("DOC_UPLOAD_PERIOD_LOCKED").message_sv


# ── every lock refusal a posting function raises is read as a lock ──

_API = Path(__file__).resolve().parents[2]
# A lock of a fiscal period, or the company lock date: not every sentence that says "closed" (an invoice, a case) is
# one.
_LOCK_SENTENCE = re.compile(r"\b(locked|closed)\b.*\bfiscal (period|year)\b|\blocked through\b", re.I)


def _raised_sentences(fn: ast.AST) -> list[str]:
  """The sentences a function raises as the first argument of `raise SomeError(...)`: a literal, or an f-string with
  each placeholder read as a date (the TS replaced every % of the SQL with 2025-12-31)."""
  out: list[str] = []
  for node in ast.walk(fn):
    if not (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and node.exc.args):
      continue
    arg = node.exc.args[0]
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
      out.append(arg.value)
    elif isinstance(arg, ast.JoinedStr):
      out.append("".join(v.value if isinstance(v, ast.Constant) else "2025-12-31" for v in arg.values))
  return out


def _posting_functions() -> dict[str, list[str]]:
  found: dict[str, list[str]] = {}
  for path in sorted(_API.rglob("*.py")):
    if "tests" in path.parts:
      continue
    for node in ast.walk(ast.parse(path.read_text())):
      if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and (node.name.startswith("commit_") or node.name == "split_asset_at_k3_transition"):
        sentences = [s for s in _raised_sentences(node) if _LOCK_SENTENCE.search(s)]
        if sentences:
          found.setdefault(f"{path.relative_to(_API)}:{node.name}", []).extend(sentences)
  return found


class TestEveryLockRefusalAPostingFunctionRaisesIsReadAsALock:
  def test_finds_the_functions_that_check_the_lock_themselves(self) -> None:
    # Accounted's eight (commit_asset_disposal, commit_asset_component_replacement, commit_asset_value_adjustment,
    # commit_deferred_tax, commit_contract_revenue, commit_k3_transition, commit_opening_balance_replacement,
    # split_asset_at_k3_transition) arrive in Python with their owners' ports; the ones ported so far are read here.
    names = {key.split(":")[1] for key in _posting_functions()}
    assert "commit_asset_disposal" in names

  def test_each_sentence_reads_as_a_period_lock(self) -> None:
    for where, sentences in _posting_functions().items():
      for raised in sentences:
        found = database_refusal(raised)
        assert found is not None and found.code == "PERIOD_LOCKED", f"{where}: {raised}"
        assert found.lock_date is bool(re.search(r"locked through", raised, re.I)), f"{where}: {raised}"

  @pytest.mark.parametrize("_", [pytest.param(None, marks=errors_at_pin("isLockDateRefusal"), id="is_lock_date_refusal")])
  def test_is_lock_date_refusal_reads_the_same(self, _: None) -> None:
    is_lock_date_refusal = pin_value(errors, "is_lock_date_refusal")
    for raised in [s for sentences in _posting_functions().values() for s in sentences]:
      assert is_lock_date_refusal(raised) is bool(re.search(r"locked through", raised, re.I)), raised
