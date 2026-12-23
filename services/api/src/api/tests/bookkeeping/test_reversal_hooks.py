"""Port of src/lib/bookkeeping/__tests__/reversal-hooks.test.ts: the ledger's reversal hook contract, selection and the
refusal when a required hook is missing, and how that refusal reaches a person (Swedish, never the raw English) and an
agent (a stable code)."""

import json
from typing import Any

import pytest
from api.bookkeeping.reversal_hooks import REVERSAL_MIRROR_REQUIRED, ReversalHook, select_correction_reversal_hooks, select_reversal_hooks
from api.bookkeeping.service import REVERSAL_HOOK_MISSING, ReversalHookMissingError, bookkeeping_error_response, is_bookkeeping_error
from api.common.error_messages import get_error_message
from api.common.errors import get_structured_error
from api.common.structured_errors import get_error_entry


async def _nothing(_context: Any) -> None: ...


def hook(id_: str, *source_types: str, **fields: Any) -> ReversalHook:
  return ReversalHook(id=id_, module="ledger", source_types=source_types, **{"after_reversal": _nothing, **fields})


class TestSelectReversalHooks:
  def test_returns_the_hooks_that_cover_the_source_type_in_list_order(self) -> None:
    a, b, c = hook("a", "rot_rut_reclaim", "manual"), hook("b", "invoice_paid"), hook("c", "manual")
    assert select_reversal_hooks([a, b, c], "manual") == [a, c]
    assert select_reversal_hooks([a, b, c], "invoice_paid") == [b]

  def test_returns_nothing_for_a_source_type_that_needs_no_mirror_or_none_at_all(self) -> None:
    assert select_reversal_hooks([], "manual") == []
    assert select_reversal_hooks([hook("a", "invoice_paid")], "webshop_order") == []
    assert select_reversal_hooks([], None) == []

  @pytest.mark.parametrize("source_type", REVERSAL_MIRROR_REQUIRED)
  def test_refuses_a_required_source_type_when_no_hook_covers_it(self, source_type: str) -> None:
    for hooks in ([hook("other", "manual")], []):
      with pytest.raises(ReversalHookMissingError) as refusal:
        select_reversal_hooks(hooks, source_type)
      assert (refusal.value.sourceType, refusal.value.code) == (source_type, REVERSAL_HOOK_MISSING)

  def test_accepts_a_required_source_type_covered_by_a_hook_with_either_phase(self) -> None:
    before_only = hook("b", "rot_rut_reclaim", before_reversal=_nothing, after_reversal=None)
    assert select_reversal_hooks([before_only], "rot_rut_reclaim") == [before_only]


def test_the_storno_of_a_correction_runs_only_the_hooks_that_follow_it_and_requires_none() -> None:
  follows, plain = hook("a", "salary_payment", follows_correction=True), hook("b", "salary_payment")
  assert select_correction_reversal_hooks([follows, plain], "salary_payment") == [follows]
  assert select_correction_reversal_hooks([plain], "salary_payment") == []
  assert select_correction_reversal_hooks([follows], None) == []


class TestReversalHookMissingError:
  ERR = ReversalHookMissingError("rot_rut_reclaim")

  def test_is_a_typed_bookkeeping_error_answered_as_a_500_with_its_code_and_source_type(self) -> None:
    assert is_bookkeeping_error(self.ERR) is True
    res = bookkeeping_error_response(self.ERR)
    assert res.status_code == 500
    assert json.loads(res.body) == {"error": {"code": "REVERSAL_HOOK_MISSING", "message": str(self.ERR), "details": {"sourceType": "rot_rut_reclaim"}}}

  def test_reaches_a_person_in_swedish_and_an_agent_as_a_stable_non_retryable_code(self) -> None:
    entry = get_error_entry("REVERSAL_HOOK_MISSING")
    assert entry is not None
    assert (entry.http_status, entry.retryable) == (500, False)
    assert get_error_message(self.ERR) == entry.message_sv
    assert "Inget har bokförts" in get_error_message(self.ERR)
    structured = get_structured_error(self.ERR)
    assert (structured.code, structured.retryable) == ("REVERSAL_HOOK_MISSING", False)
    for text in (entry.message_sv, entry.message_en):
      assert "\u2013" not in text
      assert "\u2014" not in text
