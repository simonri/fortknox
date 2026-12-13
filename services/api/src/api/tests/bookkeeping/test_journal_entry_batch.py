"""lib/bookkeeping/__tests__/journal-entry-batch.test.ts: one business event's vouchers post all or none.

As in the TS, the engine's createDraftEntry / commitEntry / cancelDraftEntry and the rule fetch are replaced, and the
real dimension-rules policy runs: ledger's applyDimensionRules / assertMandatoryDimensions and the two dimension error
classes are faked with their TS bodies while they are still PortStubs (fake_while_stubbed).

The f55bc8614 cases on the periodisering refusal and the posting port's event link hold the subject to the head
journal-entry-batch.ts (bookkeeping.delta.21): strict xfails until that row closes. The link travels as the TS options
dict `{"businessEvent": link}`, positional on create_journal_entries and create_draft_entry, as the engine-input
recorder (tests/fixtures/engine_input.py) reads it.
"""

from typing import Any, ClassVar

import pytest
from api.bookkeeping import engine, journal_entry_batch
from api.bookkeeping.journal_entry_batch import create_journal_entries
from api.bookkeeping.service import AccrualDraftPostedByScheduleError
from api.dimensions import service as dimensions
from api.tests.bookkeeping.engine_fakes import fake_engine_owner_stubs, normalize_line_dimensions
from api.tests.port_manifest import behind_pin
from api.tests.tenancy.conftest import fake_while_stubbed

pytestmark = pytest.mark.asyncio

BATCH_HEAD = behind_pin("files", "src/lib/bookkeeping/journal-entry-batch.ts", "the accrual refusal and the business-event link")


class MandatoryDimensionMissingError(Exception):
  """dimension-errors.ts MandatoryDimensionMissingError."""

  code = "MANDATORY_DIMENSION_MISSING"
  FIELDS: ClassVar[tuple[str, ...]] = ("violations",)

  def __init__(self, violations: list[Any]) -> None:
    super().__init__("Obligatorisk dimension saknas")
    self.violations = violations


class DimensionValidationError(Exception):
  """dimension-errors.ts DimensionValidationError."""

  code = "DIMENSION_VALIDATION_FAILED"
  FIELDS: ClassVar[tuple[str, ...]] = ("issues",)

  def __init__(self, issues: list[Any]) -> None:
    super().__init__("Dimension validation failed")
    self.issues = issues


def apply_dimension_rules(lines: list[Any], rules: list[dict[str, Any]]) -> list[Any]:
  """dimension-rules.ts applyDimensionRules."""
  applicable = [r for r in rules if r["rule_type"] in ("default", "fixed") and r.get("value_code")]
  if not applicable:
    return lines
  by_account: dict[str, list[dict[str, Any]]] = {}
  for rule in applicable:
    by_account.setdefault(rule["account_number"], []).append(rule)
  any_changed = False
  result = []
  for line in lines:
    for_account = by_account.get(line["account_number"])
    if not for_account:
      result.append(line)
      continue
    bag = normalize_line_dimensions(line)
    changed = False
    for rule in for_account:
      if rule["rule_type"] == "fixed":
        if bag.get(rule["sie_dim_no"]) != rule["value_code"]:
          bag[rule["sie_dim_no"]] = rule["value_code"]
          changed = True
      elif rule["sie_dim_no"] not in bag:
        bag[rule["sie_dim_no"]] = rule["value_code"]
        changed = True
    if not changed:
      result.append(line)
      continue
    any_changed = True
    result.append({**line, "dimensions": bag, "cost_center": None, "project": None})
  return result if any_changed else lines


def assert_mandatory_dimensions(lines: list[Any], rules: list[dict[str, Any]]) -> None:
  """dimension-rules.ts assertMandatoryDimensions."""
  required = [r for r in rules if r["rule_type"] == "required"]
  if not required:
    return
  by_account: dict[str, list[dict[str, Any]]] = {}
  for rule in required:
    by_account.setdefault(rule["account_number"], []).append(rule)
  violations: dict[str, dict[str, Any]] = {}
  for line in lines:
    for_account = by_account.get(line["account_number"])
    if not for_account:
      continue
    bag = normalize_line_dimensions(line)
    for rule in for_account:
      if not bag.get(rule["sie_dim_no"]):
        violations[f"{line['account_number']} {rule['sie_dim_no']}"] = {
          "account_number": line["account_number"],
          "sie_dim_no": rule["sie_dim_no"],
          "dimension_name": rule["dimension_name"],
        }
  if violations:
    raise dimensions.MandatoryDimensionMissingError(list(violations.values()))


def voucher(description: str, accounts: tuple[str, str], **extra: Any) -> dict[str, Any]:
  return {
    "fiscal_period_id": "fp-1",
    "entry_date": "2026-06-25",
    "description": description,
    "source_type": "salary_payment",
    "source_id": "run-1",
    "voucher_series": "L",
    "lines": [
      {"account_number": accounts[0], "debit_amount": 100, "credit_amount": 0},
      {"account_number": accounts[1], "debit_amount": 0, "credit_amount": 100},
    ],
    **extra,
  }


def required_project_on(account: str) -> dict[str, Any]:
  return {"account_number": account, "rule_type": "required", "sie_dim_no": "6", "dimension_name": "Projekt", "value_code": None}


SET = [voucher("Lön", ("7210", "1930")), voucher("Lön: Arbetsgivaravgifter", ("7510", "2731")), voucher("Lön: Semesteravsättning", ("7290", "2920"))]


class Engine:
  """The mocked engine: records every call in order and lets a test queue results per function."""

  def __init__(self) -> None:
    self.calls: list[tuple[str, Any]] = []
    self.rules: list[dict[str, Any]] | None = []
    self.draft_queue: list[Any] = []
    self.commit_queue: list[Any] = []
    self.cancel_queue: list[Any] = []
    self.errors: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    self.draft_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    self.commit_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

  def named(self, fn: str) -> list[Any]:
    return [arg for name, arg in self.calls if name == fn]


@pytest.fixture
def eng(monkeypatch: pytest.MonkeyPatch) -> Engine:
  # Before the engine fakes, whose apply_dimension_rules is the identity.
  fake_while_stubbed(monkeypatch, dimensions, "apply_dimension_rules", apply_dimension_rules, [], [])
  fake_while_stubbed(monkeypatch, dimensions, "assert_mandatory_dimensions", assert_mandatory_dimensions, [], [])
  fake_while_stubbed(monkeypatch, dimensions, "MandatoryDimensionMissingError", MandatoryDimensionMissingError, [])
  fake_while_stubbed(monkeypatch, dimensions, "DimensionValidationError", DimensionValidationError, [])
  fake_engine_owner_stubs(monkeypatch)
  state = Engine()

  async def fetch_active_dimension_rules(_session: Any, _company_id: Any) -> list[dict[str, Any]] | None:
    state.calls.append(("fetch", None))
    return state.rules

  async def create_draft_entry(_s: Any, _c: Any, _u: Any, input_: dict[str, Any], *rest: Any, **kwargs: Any) -> Any:
    state.calls.append(("draft", input_))
    state.draft_calls.append(((_s, _c, _u, input_, *rest), kwargs))
    if state.draft_queue:
      queued = state.draft_queue.pop(0)
      if isinstance(queued, BaseException):
        raise queued
      return queued
    return {"id": f"draft-{input_['description']}", "status": "draft", "voucher_number": 0}

  async def commit_entry(_s: Any, _c: Any, _u: Any, entry_id: str, *rest: Any, **kwargs: Any) -> Any:
    state.calls.append(("commit", entry_id))
    state.commit_calls.append(((_s, _c, _u, entry_id, *rest), kwargs))
    if state.commit_queue:
      queued = state.commit_queue.pop(0)
      if isinstance(queued, BaseException):
        raise queued
      return queued
    return {"id": entry_id, "status": "posted", "voucher_number": 1}

  async def cancel_draft_entry(_s: Any, _c: Any, _u: Any, entry_id: str) -> Any:
    state.calls.append(("cancel", entry_id))
    if state.cancel_queue:
      queued = state.cancel_queue.pop(0)
      if isinstance(queued, BaseException):
        raise queued
    return {}

  class Log:
    def error(self, *args: Any, **kwargs: Any) -> None:
      state.errors.append(("error", args, kwargs))

  monkeypatch.setattr(dimensions, "fetch_active_dimension_rules", fetch_active_dimension_rules)
  monkeypatch.setattr(engine, "create_draft_entry", create_draft_entry)
  monkeypatch.setattr(engine, "commit_entry", commit_entry)
  monkeypatch.setattr(engine, "cancel_draft_entry", cancel_draft_entry)
  monkeypatch.setattr(journal_entry_batch, "log", Log())
  return state


async def run(inputs: list[dict[str, Any]], *options: Any) -> list[dict[str, Any]]:
  return await create_journal_entries(None, "co-1", "user-1", inputs, *options)  # type: ignore[arg-type]


async def test_drafts_every_voucher_before_committing_the_first_then_commits_in_order(eng: Engine) -> None:
  posted = await run(SET)
  assert [entry["id"] for entry in posted] == ["draft-Lön", "draft-Lön: Arbetsgivaravgifter", "draft-Lön: Semesteravsättning"]
  assert eng.named("commit") == [entry["id"] for entry in posted]
  order = [name for name, _ in eng.calls]
  assert max(i for i, name in enumerate(order) if name == "draft") < min(i for i, name in enumerate(order) if name == "commit")
  assert eng.named("cancel") == []


async def test_posts_nothing_for_an_empty_set(eng: Engine) -> None:
  assert await run([]) == []
  assert eng.named("fetch") == [] and eng.named("draft") == []


async def test_a_required_dimension_missing_on_the_second_voucher_refuses_before_any_draft(eng: Engine) -> None:
  eng.rules = [required_project_on("7510")]
  with pytest.raises(dimensions.MandatoryDimensionMissingError):
    await run(SET)
  assert eng.named("draft") == [] and eng.named("commit") == []


@BATCH_HEAD
async def test_a_periodisering_voucher_in_the_set_refuses_the_whole_set_before_anything_is_drafted(eng: Engine) -> None:
  accrual_set = [SET[0], voucher("Periodisering", ("5010", "1790"), source_type="accrual", voucher_series="A")]
  with pytest.raises(AccrualDraftPostedByScheduleError):
    await run(accrual_set)
  # Not left to commit_entry, which would refuse it only after the first voucher was posted.
  assert eng.named("draft") == [] and eng.named("commit") == []


async def test_one_refusal_names_every_missing_value_across_the_set(eng: Engine) -> None:
  eng.rules = [required_project_on("7210"), required_project_on("2920")]
  with pytest.raises(dimensions.MandatoryDimensionMissingError) as raised:
    await run(SET)
  assert [v["account_number"] for v in raised.value.violations] == ["7210", "2920"]  # type: ignore[attr-defined]


async def test_a_default_rule_satisfies_a_required_one(eng: Engine) -> None:
  eng.rules = [required_project_on("7510"), {**required_project_on("7510"), "rule_type": "default", "value_code": "P001"}]
  assert len(await run(SET)) == 3


async def test_a_tagged_line_satisfies_the_rule(eng: Engine) -> None:
  eng.rules = [required_project_on("7510")]
  tagged = [{**input_, "lines": [{**line, "dimensions": {"6": "P001"}} for line in input_["lines"]]} for input_ in SET]
  assert len(await run(tagged)) == 3


async def test_exempt_sources_are_never_checked(eng: Engine) -> None:
  eng.rules = [required_project_on("7510")]
  exempt = [{**input_, "source_type": "storno"} for input_ in SET]
  assert len(await run(exempt)) == 3
  assert eng.named("fetch") == []


async def test_a_failed_rule_fetch_fails_open_like_the_engine(eng: Engine) -> None:
  eng.rules = None
  assert len(await run(SET)) == 3


async def test_an_engine_refusal_at_draft_time_cancels_the_drafts_made_so_far(eng: Engine) -> None:
  archived = dimensions.DimensionValidationError([{"sie_dim_no": "6", "code": "P009", "reason": "archived_value"}])
  eng.draft_queue = [{"id": "draft-1", "status": "draft"}, archived]
  with pytest.raises(dimensions.DimensionValidationError) as raised:
    await run(SET)
  assert raised.value is archived
  assert eng.named("commit") == []
  assert eng.named("cancel") == ["draft-1"]


async def test_a_commit_failure_keeps_the_committed_voucher_and_cancels_the_rest(eng: Engine) -> None:
  transient = RuntimeError("connection reset")
  eng.commit_queue = [{"id": "draft-Lön", "status": "posted", "voucher_number": 1}, transient]
  with pytest.raises(RuntimeError) as raised:
    await run(SET)
  assert raised.value is transient
  assert eng.named("cancel") == ["draft-Lön: Arbetsgivaravgifter", "draft-Lön: Semesteravsättning"]
  partway = [kw for _, args, kw in eng.errors if "stopped partway" in args[0]]
  assert partway and partway[0]["error"] == "connection reset" and partway[0]["postedEntryIds"] == ["draft-Lön"]


async def test_a_failing_cleanup_is_logged_and_never_masks_the_original_refusal(eng: Engine) -> None:
  refusal = RuntimeError("refused")
  eng.draft_queue = [{"id": "draft-1", "status": "draft"}, refusal]
  eng.cancel_queue = [RuntimeError("cancel failed")]
  with pytest.raises(RuntimeError) as raised:
    await run(SET)
  assert raised.value is refusal
  phantom = [kw for _, args, kw in eng.errors if "phantom draft" in args[0]]
  assert phantom and phantom[0]["entityId"] == "draft-1" and phantom[0]["error"] == "cancel failed"


async def test_without_an_event_link_drafts_every_voucher_with_exactly_the_four_arguments_it_always_had(eng: Engine) -> None:
  await run(SET)
  assert len(eng.draft_calls) == len(SET)
  for i, (args, kwargs) in enumerate(eng.draft_calls):
    assert len(args) == 4 and kwargs == {}
    assert args[3] is SET[i]


LINK = {"id": "ev-1", "role": "produced", "onFailure": "abort"}


@BATCH_HEAD
async def test_with_an_event_link_every_draft_carries_it_and_every_link_is_written_before_the_first_commit(eng: Engine) -> None:
  await run(SET, {"businessEvent": LINK})
  assert [(args[3:], kwargs) for args, kwargs in eng.draft_calls] == [((input_, {"businessEvent": LINK}), {}) for input_ in SET]
  # The commits are the ones they always were: the link went with the drafts.
  assert eng.commit_calls and all(len(args) == 4 and kwargs == {} for args, kwargs in eng.commit_calls)
  order = [name for name, _ in eng.calls]
  assert max(i for i, name in enumerate(order) if name == "draft") < min(i for i, name in enumerate(order) if name == "commit")


@BATCH_HEAD
async def test_a_link_refused_on_a_later_voucher_stops_the_whole_set_before_any_number(eng: Engine) -> None:
  refused = RuntimeError("link_business_event refused")
  # The engine cancels the draft whose link it could not write, then raises.
  eng.draft_queue = [{"id": "draft-1", "status": "draft"}, {"id": "draft-2", "status": "draft"}, refused]
  with pytest.raises(RuntimeError) as raised:
    await run(SET, {"businessEvent": LINK})
  assert raised.value is refused
  assert eng.named("commit") == []
  assert eng.named("cancel") == ["draft-1", "draft-2"]


async def test_a_committed_voucher_whose_reload_came_back_empty_is_returned_by_id(eng: Engine) -> None:
  eng.commit_queue = [None]
  posted = await run(SET[:1])
  assert len(posted) == 1
  assert posted[0]["id"] == "draft-Lön" and posted[0]["status"] == "posted"
