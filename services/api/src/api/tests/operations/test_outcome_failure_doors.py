"""Port of src/lib/operations/__tests__/outcome-failure-doors.test.ts (4). A failed outcome may keep a published code and speak another
registry entry's answer (a document on a locked year: PERIOD_LOCKED with DOC_UPLOAD_PERIOD_LOCKED's). The v1 door and the thrown door
(MCP tools) are pinned here. A raised failure carries the Swedish and the next step: its message_en is the raised text, as for every
refusal raised in Swedish.

The v1 envelope is public_api's: its two cases wait for it, and what the door hands it is pinned meanwhile."""

import json
from typing import Any

import pytest
from api.common.errors import get_structured_error
from api.common.logger import create_logger
from api.common.structured_errors import StructuredErrorEntry, get_error_entry
from api.operations.errors import OperationError, throw_outcome_failure
from api.operations.types import OperationOutcome
from api.operations.v1 import v1_outcome_response
from api.public_v1 import service as public_v1
from fastapi import Response

LOG = create_logger("test")
FROM_CODE = "api.public_v1.service.v1_error_response_from_code"


def registered(code: str) -> StructuredErrorEntry:
  entry = get_error_entry(code)
  assert entry is not None
  return entry


ANSWER = registered("DOC_UPLOAD_PERIOD_LOCKED")
REGISTRY = registered("PERIOD_LOCKED")
LOCKED_YEAR = OperationOutcome(
  ok=False,
  code="PERIOD_LOCKED",
  details={"journal_entry_id": "je-1"},
  message_sv=ANSWER.message_sv,
  message_en=ANSWER.message_en,
  remediation=ANSWER.remediation,
)
SWEDISH_ALONE = OperationOutcome(ok=False, code="PERIOD_LOCKED", message_sv="Året är låst.")


class TestV1OutcomeResponse:
  @pytest.mark.asyncio
  @pytest.mark.needs_stub(FROM_CODE)
  async def test_answers_the_outcomes_sentences_and_next_step_under_its_code(self) -> None:
    res = await v1_outcome_response(LOCKED_YEAR, request_id="req-1", log=LOG)
    error = json.loads(bytes(res.body))["error"]
    assert ANSWER.remediation is not None
    assert res.status_code == REGISTRY.http_status
    assert (error["code"], error["message"], error["message_en"]) == ("PERIOD_LOCKED", ANSWER.message_sv, ANSWER.message_en)
    assert error["recovery_hint"] == ANSWER.remediation["description"]
    assert error["details"] == {"journal_entry_id": "je-1", "reason": ANSWER.message_sv}

  @pytest.mark.asyncio
  @pytest.mark.needs_stub(FROM_CODE)
  async def test_keeps_a_swedish_sentence_alone_under_details_reason_beside_the_registry_message(self) -> None:
    res = await v1_outcome_response(SWEDISH_ALONE, request_id="req-1", log=LOG)
    error = json.loads(bytes(res.body))["error"]
    assert (error["message"], error["message_en"]) == (REGISTRY.message_sv, REGISTRY.message_en)
    assert error["details"] == {"reason": "Året är låst."}

  @pytest.mark.asyncio
  async def test_what_it_hands_the_envelope(self, monkeypatch: pytest.MonkeyPatch) -> None:
    handed: list[tuple[str, dict[str, Any]]] = []

    def record(name: str) -> None:
      def envelope(*args: Any, **kwargs: Any) -> Response:
        handed.append((name, {"first": args[0], **{key: value for key, value in kwargs.items() if value is not None and key not in ("log", "request_id")}}))
        return Response()

      async def waited(*args: Any, **kwargs: Any) -> Response:
        return envelope(*args, **kwargs)

      monkeypatch.setattr(public_v1, name, waited if name.startswith("v1_") else envelope)

    for name in ("v1_error_response", "v1_error_response_from_code", "ok", "dry_run_preview"):
      record(name)
    boom = RuntimeError("boom")
    warning = {"code": "W", "message_sv": "Obs", "message_en": "Note"}
    for outcome in (
      LOCKED_YEAR,
      SWEDISH_ALONE,
      OperationOutcome(ok=False, code="DOC_NOT_FOUND"),
      OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=boom),
      OperationOutcome(ok=True, dry_run=True, preview={"a": 1}),
      OperationOutcome(ok=True, data={"a": 1}, created=True),
      OperationOutcome(ok=True, data={"a": 1}, warnings=[warning]),
    ):
      await v1_outcome_response(outcome, request_id="req-1", log=LOG)
    spoken = {"message_sv": ANSWER.message_sv, "message_en": ANSWER.message_en, "remediation": ANSWER.remediation}
    assert handed == [
      ("v1_error_response_from_code", {"first": "PERIOD_LOCKED", "details": {"journal_entry_id": "je-1", "reason": ANSWER.message_sv}, **spoken}),
      ("v1_error_response_from_code", {"first": "PERIOD_LOCKED", "details": {"reason": "Året är låst."}}),
      ("v1_error_response_from_code", {"first": "DOC_NOT_FOUND"}),
      ("v1_error_response", {"first": boom}),
      ("dry_run_preview", {"first": {"a": 1}}),
      ("ok", {"first": {"a": 1}, "status": 201}),
      ("ok", {"first": {"a": 1}, "status": 200, "warnings": [warning]}),
    ]


class TestThrowOutcomeFailure:
  def test_hands_an_agent_the_outcomes_next_step_not_the_registrys_for_the_code(self) -> None:
    with pytest.raises(OperationError) as raised:
      throw_outcome_failure(LOCKED_YEAR)
    structured = get_structured_error(raised.value)
    assert structured.code == "PERIOD_LOCKED"
    assert structured.message_sv == ANSWER.message_sv
    assert structured.remediation == ANSWER.remediation

  def test_leaves_the_registrys_next_step_for_an_outcome_that_brings_none(self) -> None:
    structured = get_structured_error(OperationError("PERIOD_LOCKED", message_sv="Året är låst."))
    assert structured.remediation == REGISTRY.remediation

  def test_raises_a_wrapped_error_as_it_is(self) -> None:
    boom = RuntimeError("boom")
    with pytest.raises(RuntimeError) as raised:
      throw_outcome_failure(OperationOutcome(ok=False, code="UNKNOWN_ERROR", error=boom))
    assert raised.value is boom
