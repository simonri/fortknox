"""Port of src/lib/operations/__tests__/v1-stage.test.ts (25): the v1 stage mode (`?stage=true`, api.operations.v1 + withApiV1).

A write whose operation stages over MCP stages over REST too: it runs the dry run only, inserts exactly one pending operation as the
calling key and answers 202 with it; nothing is committed. A write only a person may approve is never committed from a key.

Fake operations keep the test about the door; the pending operations are rows. withApiV1 is public_api's: its cases (the key's
label, the stage flag's own validation, idempotency, the OpenAPI document) wait for it, and the rest call the handler it will run, with
the envelope's stand-ins while it is a stub."""

import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.agent import service as agent
from api.agent.pending.transaction_claims import open_transaction_claims
from api.agent.preview_token import is_preview_token
from api.bookkeeping.actor_context import CommitActor
from api.common.logger import create_logger
from api.common.structured_errors import get_error_entry
from api.common.zod import OMIT, ZodModel, ZString
from api.models.user import User
from api.operations import v1
from api.operations.types import Fields, Operation, OperationDocs, OperationHttpBinding, OperationMcpBinding, OperationOutcome, OperationStage, fixed_title
from api.public_v1 import service as public_v1
from api.tests.auth.api_key_pg import insert_api_key
from api.tests.documents.conftest import fake_while_stubbed
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI, Request
from pydantic import ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse, Response

pytestmark = pytest.mark.asyncio

WRAPPER = pytest.mark.needs_stub("api.public_v1.service.with_api_v1")
SPEC = pytest.mark.needs_stub("api.public_v1.service.generate_open_api_spec")
KEY_ID = UUID("33333333-3333-4333-8333-333333333333")
INVOICE = "44444444-4444-4444-8444-444444444444"
WIDGETS = "/api/v1/companies/:companyId/widgets"
DOCS = OperationDocs(
  summary="Test fixture.",
  description="Fixture operation for the stage mode tests.",
  use_when="never: test fixture",
  do_not_use_for="anything outside this test file",
  pitfalls=[],
  example={"response": {}},
)


class WidgetInput(ZodModel):
  name: ZString = OMIT
  pay_to: ZString = OMIT


class NamedWidget(ZodModel):
  name: ZString


class StrictWidget(ZodModel):
  model_config = ConfigDict(extra="forbid")
  name: ZString


class WriteOff(ZodModel):
  model_config = ConfigDict(extra="forbid")
  widget_id: ZString
  reason: ZString


class HandOver(ZodModel):
  invoice_id: ZString


class CaseAction(HandOver):
  action: ZString


class WidgetOutput(ZodModel):
  widget_id: ZString


@dataclass
class Run:
  """An operation's run: what it was called with, and its answers in turn, else a preview of the input or the committed row."""

  answers: list[OperationOutcome] = field(default_factory=list)
  calls: list[tuple[Fields, bool]] = field(default_factory=list)
  preview: Fields = field(default_factory=dict)
  created: bool = False

  async def __call__(self, ctx: Any, input_: Fields, /, *, dry_run: bool) -> OperationOutcome:
    self.calls.append((input_, dry_run))
    if self.answers:
      return self.answers.pop(0)
    if dry_run:
      return OperationOutcome(ok=True, dry_run=True, preview={**input_, **self.preview})
    return OperationOutcome(ok=True, data={"widget_id": "w-1"}, created=self.created)

  @property
  def dry_runs(self) -> list[bool]:
    return [dry_run for _, dry_run in self.calls]


def operation(id_: str, run: Run, input_: type[ZodModel], stage: OperationStage | None, **more: Any) -> Operation:
  mcp = OperationMcpBinding(name=f"gnubok_{id_.replace('.', '_').replace('-', '_')}", title="Widget", stage=stage) if stage else None
  http = OperationHttpBinding(method="POST", path=f"{WIDGETS}/{id_.removeprefix('widgets.')}")
  return Operation(
    id=id_,
    kind="write",
    scope="suppliers:write",
    risk="low",
    reversible=False,
    docs=DOCS,
    input=input_,
    output=WidgetOutput,
    http=http,
    mcp=mcp,
    run=run,
    **more,
  )


@dataclass
class Ctx:
  session: AsyncSession
  company_id: UUID
  user_id: UUID
  stage: bool = False
  dry_run: bool = False
  preview_token: str | None = None
  unattended_commit_limit: Decimal | None = None
  actor: CommitActor = CommitActor("api_key", "Attestflöde")
  api_key_id: UUID | None = KEY_ID
  scopes: list[str] = field(default_factory=lambda: ["suppliers:write"])
  idempotency_key: str | None = None
  request_id: str = "req_test"
  log: Any = field(default_factory=lambda: create_logger("test"))

  async def check_company_access(self, company_id: UUID, *, not_found_details: dict[str, Any] | None = None) -> Response | None:
    return None


@dataclass
class Widgets:
  session: AsyncSession
  company: UUID
  user: UUID
  staged: Run = field(default_factory=lambda: Run(preview={"pay_to": "5050-1055"}, created=True))
  """Stages over MCP; what the approver saw is pinned into the staged params."""
  direct: Run = field(default_factory=Run)
  """No staging binding: commits directly over every door."""
  strict: Run = field(default_factory=Run)
  loss: Run = field(default_factory=Run)
  """A strict input that has a reason of its own, as a customer loss is booked with its reason on the voucher."""
  hand_over: Run = field(default_factory=Run)
  """Stages as a type only a person approves in the app, whatever the input; `case_action` by what it does."""
  case_action: Run = field(default_factory=Run)

  def __post_init__(self) -> None:
    create = OperationStage(
      pending_type="create_supplier",
      title=lambda input_, _preview=None: f"Skapa {input_['name']}",
      pin_params=lambda input_, preview: {**input_, "pay_to": preview["pay_to"]},
    )
    plain = OperationStage(pending_type="create_supplier", title=fixed_title("Skapa"))
    self.CREATE = operation("widgets.create", self.staged, WidgetInput, create, stage_on_error_codes=("BOOKING_REVIEW_REQUIRED",))
    self.RENAME = operation("widgets.rename", self.direct, NamedWidget, None)
    self.STRICT = operation("widgets.strict", self.strict, StrictWidget, plain)
    self.WRITE_OFF = operation("widgets.write-off", self.loss, WriteOff, plain)
    self.HAND_OVER = operation(
      "widgets.hand-over", self.hand_over, HandOver, OperationStage(pending_type="open_collection_case", title=fixed_title("Lämna över"))
    )
    self.CASE_ACTION = operation(
      "widgets.case-action", self.case_action, CaseAction, OperationStage(pending_type="collection_case_action", title=fixed_title("Åtgärd"))
    )

  async def post(self, op: Operation, body: Any, **ctx: Any) -> tuple[int, dict[str, Any]]:
    async def receive() -> dict[str, Any]:
      return {"type": "http.request", "body": body if isinstance(body, bytes) else json.dumps(body).encode(), "more_body": False}

    request = Request({"type": "http", "method": "POST", "path": "/", "query_string": b"", "headers": []}, receive)
    context = Ctx(self.session, self.company, self.user, **ctx)
    response = await v1.answer_v1_operation(op, request, context, {"companyId": str(self.company)})  # type: ignore[arg-type]
    return response.status_code, json.loads(bytes(response.body))

  async def inserts(self) -> list[dict[str, Any]]:
    rows = await self.session.execute(text("SELECT * FROM pending_operations WHERE company_id = :c ORDER BY created_at"), {"c": self.company})
    return [dict(row) for row in rows.mappings()]


@pytest.fixture(autouse=True)
def envelopes(monkeypatch: pytest.MonkeyPatch) -> None:
  def answer(body: Any, status: int = 200) -> Response:
    return JSONResponse(json.loads(json.dumps(body, default=str)), status_code=status)

  async def from_code(code: str, log: Any, *, request_id: str, details: Any = None, **_: Any) -> Response:
    entry = get_error_entry(code)
    assert entry is not None, code
    return answer({"error": {"code": code, "details": details}}, entry.http_status)

  def validation(ctx: Any, error: Any) -> Response:
    issues = [{"field": ".".join(str(part) for part in issue.path), "message": issue.message} for issue in error.issues]
    return answer({"error": {"code": "VALIDATION_ERROR", "details": {"issues": issues}}}, 400)

  def ok(data: Any, *, request_id: str, status: int = 200, warnings: Any = None) -> Response:
    return answer({"data": data}, status)

  def dry_run_preview(preview: Any, *, request_id: str, log: Any, preview_token: str | None = None) -> Response:
    return answer({"data": {"dry_run": True, "preview": preview, "preview_token": preview_token}})

  def add_handles(data: Any, *, resource: str, id_field: str = "id", at: str | None = None) -> Any:
    return {**data, "handle": f"pop_{data[id_field].replace('-', '')}"}

  async def no_filed_period(*_args: Any, **_kwargs: Any) -> None:
    return None

  for name, fake in (("v1_error_response_from_code", from_code), ("v1_validation_error", validation), ("ok", ok)):
    fake_while_stubbed(monkeypatch, public_v1, name, fake)
  fake_while_stubbed(monkeypatch, public_v1, "dry_run_preview", dry_run_preview)
  fake_while_stubbed(monkeypatch, public_v1, "add_handles", add_handles)
  fake_while_stubbed(monkeypatch, agent, "staged_filed_vat_note", no_filed_period)


@pytest.fixture
def blocks(monkeypatch: pytest.MonkeyPatch) -> Callable[[], list[Mapping[str, Any]]]:
  """The company has a booking review rule that matches; the answer holds what was judged."""

  def matching() -> list[Mapping[str, Any]]:
    judged: list[Mapping[str, Any]] = []

    async def rules(*_args: Any) -> list[Any]:
      return [{"id": "rule-1"}]

    async def judge(_session: Any, _company_id: Any, op: Mapping[str, Any]) -> Any:
      judged.append(op)
      return {"matched": [{"id": "rule-1"}], "amount_sek": 500}

    monkeypatch.setattr(v1, "load_active_booking_review_rules", rules)
    monkeypatch.setattr(v1, "operation_booking_review", judge)
    return judged

  return matching


@pytest_asyncio.fixture
async def widgets(session: AsyncSession, user: User) -> Widgets:
  return Widgets(session, await make_company(session, user), user.id)


class TestTheStagersReason:
  REASON = "Acme AB is on three supplier invoices in the inbox and not in the register yet."

  async def test_stores_a_reason_from_the_body_answers_it_as_agent_reason_and_never_passes_it_to_the_operation(self, widgets: Widgets) -> None:
    status, body = await widgets.post(widgets.STRICT, {"name": "Acme", "reason": f"  {self.REASON}  "}, stage=True)
    # The strict input would have refused an unknown key: it never saw it.
    assert status == 202
    assert widgets.strict.calls[0][0] == {"name": "Acme"}
    (row,) = await widgets.inserts()
    assert (row["params"], row["agent_reason"]) == ({"name": "Acme"}, self.REASON)
    assert body["data"]["agent_reason"] == self.REASON

  async def test_stores_none_without_a_reason_and_answers_agent_reason_null(self, widgets: Widgets) -> None:
    status, body = await widgets.post(widgets.STRICT, {"name": "Acme"}, stage=True)
    (row,) = await widgets.inserts()
    assert (status, row["agent_reason"], body["data"]["agent_reason"]) == (202, None, None)

  async def test_cuts_a_reason_longer_than_500_characters_at_a_word_boundary_instead_of_refusing_the_write(self, widgets: Widgets) -> None:
    long = " ".join(f"evidence{i}" for i in range(150))
    status, _ = await widgets.post(widgets.STRICT, {"name": "Acme", "reason": long}, stage=True)
    stored = (await widgets.inserts())[0]["agent_reason"]
    assert status == 202
    assert len(stored) <= 500
    assert long.startswith(stored[:-1])

  async def test_keeps_an_operations_own_reason_as_its_input_and_stores_it_as_the_agents_reason_too(self, widgets: Widgets) -> None:
    status, _ = await widgets.post(widgets.WRITE_OFF, {"widget_id": "w-9", "reason": " Konkurs "}, stage=True)
    assert status == 202
    assert widgets.loss.calls[0][0] == {"widget_id": "w-9", "reason": " Konkurs "}
    assert (await widgets.inserts())[0]["agent_reason"] == "Konkurs"

  async def test_leaves_a_direct_commit_alone_the_strict_input_still_refuses_a_stray_reason(self, widgets: Widgets) -> None:
    status, _ = await widgets.post(widgets.STRICT, {"name": "Acme", "reason": self.REASON})
    assert (status, widgets.strict.calls) == (400, [])

  async def test_still_stages_without_the_reason_while_the_agent_reason_column_is_not_there_yet(self, widgets: Widgets) -> None:
    await widgets.session.execute(text("ALTER TABLE pending_operations RENAME COLUMN agent_reason TO not_there_yet"))
    status, body = await widgets.post(widgets.STRICT, {"name": "Acme", "reason": self.REASON}, stage=True)
    assert (status, body["data"]["agent_reason"]) == (202, None)
    assert len(await widgets.inserts()) == 1

  @SPEC
  async def test_documents_the_reason_on_the_stage_parameter(self, widgets: Widgets) -> None:
    v1.v1_operation_handler(widgets.STRICT)
    spec = public_v1.generate_open_api_spec("https://x.test")
    parameters = spec["paths"]["/api/v1/companies/{companyId}/widgets/strict"]["post"]["parameters"]
    assert "`reason`" in next(p for p in parameters if p["name"] == "stage")["description"]


class TestStageMode:
  async def test_stages_a_write_a_hard_block_matches_before_anything_is_written(self, widgets: Widgets, blocks: Callable[[], list[Mapping[str, Any]]]) -> None:
    judged = blocks()
    status, _ = await widgets.post(widgets.CREATE, {"name": "Acme"})
    assert status == 202
    # Dry runs only: the judge's, then the stager's. The write never runs.
    assert widgets.staged.dry_runs == [True, True]
    assert judged == [{"operation_type": "create_supplier", "params": {"name": "Acme"}, "preview_data": {"name": "Acme", "pay_to": "5050-1055"}}]
    assert len(await widgets.inserts()) == 1

  async def test_writes_directly_when_the_company_has_no_hard_blocks_without_a_dry_run_to_judge(self, widgets: Widgets) -> None:
    await widgets.post(widgets.CREATE, {"name": "Acme"})
    assert widgets.staged.dry_runs == [False]

  async def test_stages_a_direct_write_refused_for_review_using_the_same_pending_operation_as_mcp(self, widgets: Widgets) -> None:
    widgets.staged.answers = [OperationOutcome(ok=False, code="BOOKING_REVIEW_REQUIRED")]
    status, _ = await widgets.post(widgets.CREATE, {"name": "Acme"})
    assert status == 202
    assert widgets.staged.dry_runs == [False, True]
    assert len(await widgets.inserts()) == 1

  async def test_stages_exactly_one_pending_operation_as_the_key_commits_nothing_and_answers_202(self, widgets: Widgets) -> None:
    status, body = await widgets.post(widgets.CREATE, {"name": "Acme"}, stage=True)
    (row,) = await widgets.inserts()
    assert status == 202
    data = body["data"]
    assert data["pending_operation_id"] == str(row["id"])
    # The typed handle beside the unchanged id, as on GET /pending-operations.
    assert data["handle"] == f"pop_{row['id'].hex}"
    told = ("operation_type", "title", "status", "task_state", "risk_level", "preview")
    assert tuple(data[key] for key in told) == (
      "create_supplier",
      "Skapa Acme",
      "pending",
      "working",
      # The tier of the pending type, from the one table (risk_tiers.py).
      "medium",
      {"name": "Acme", "pay_to": "5050-1055"},
    )
    assert data["links"]["approve"] == f"/api/v1/companies/{widgets.company}/pending-operations/{row['id']}/approve"
    # The dry run ran; the commit never did.
    assert widgets.staged.dry_runs == [True]
    assert (row["user_id"], row["operation_type"], row["title"], row["risk_level"]) == (widgets.user, "create_supplier", "Skapa Acme", "medium")
    # Pinned from the preview the approver sees.
    assert row["params"] == {"name": "Acme", "pay_to": "5050-1055"}
    assert (row["actor_type"], row["actor_id"], row["actor_label"]) == ("api_key", KEY_ID, "Attestflöde")

  async def test_a_key_stages_as_its_actor_an_oauth_client_included(self, widgets: Widgets) -> None:
    """The handler's half of "an OAuth key stages as what it is in every other record": withApiV1 hands it the actor."""
    await widgets.post(widgets.CREATE, {"name": "Acme"}, stage=True, actor=CommitActor("mcp_oauth", "Claude (Anthropic)"))
    (row,) = await widgets.inserts()
    assert (row["actor_type"], row["actor_id"], row["actor_label"]) == ("mcp_oauth", KEY_ID, "Claude (Anthropic)")

  async def test_without_the_flag_the_same_write_commits_directly_and_stages_nothing(self, widgets: Widgets) -> None:
    status, _ = await widgets.post(widgets.CREATE, {"name": "Acme"})
    assert (status, widgets.staged.dry_runs, await widgets.inserts()) == (201, [False], [])

  async def test_with_dry_run_or_a_test_key_it_previews_the_staging_and_writes_nothing(self, widgets: Widgets) -> None:
    status, body = await widgets.post(widgets.CREATE, {"name": "Acme"}, stage=True, dry_run=True)
    data = body["data"]
    assert (status, data["dry_run"]) == (200, True)
    preview = data["preview"]
    assert (preview["staged"], preview["operation_type"], preview["risk_level"]) == (False, "create_supplier", "medium")
    assert is_preview_token(data["preview_token"])
    assert await widgets.inserts() == []

  async def test_a_dry_run_that_refuses_stages_nothing_and_answers_what_a_direct_write_would(self, widgets: Widgets) -> None:
    widgets.staged.answers = [OperationOutcome(ok=False, code="SUPPLIER_DUPLICATE_ORG_NUMBER")]
    status, body = await widgets.post(widgets.CREATE, {"name": "Acme"}, stage=True)
    assert status >= 400
    assert body["error"]["code"] == "SUPPLIER_DUPLICATE_ORG_NUMBER"
    assert await widgets.inserts() == []

  async def test_400_stage_not_supported_for_an_operation_write_without_a_staging_binding_running_nothing(self, widgets: Widgets) -> None:
    status, body = await widgets.post(widgets.RENAME, {"name": "Acme"}, stage=True)
    assert (status, body["error"]["code"]) == (400, "STAGE_NOT_SUPPORTED")
    assert (widgets.direct.calls, await widgets.inserts()) == ([], [])


class TestStageRequired:
  """A write only a person approves is never committed from a key."""

  async def test_400_stage_required_for_a_direct_handover_before_the_operation_runs(self, widgets: Widgets) -> None:
    status, body = await widgets.post(widgets.HAND_OVER, {"invoice_id": INVOICE})
    assert (status, body["error"]) == (400, {"code": "STAGE_REQUIRED", "details": {"operation_type": "open_collection_case"}})
    assert (widgets.hand_over.calls, await widgets.inserts()) == ([], [])

  async def test_a_preview_token_commit_is_a_commit_refused_the_same_way(self, widgets: Widgets) -> None:
    status, body = await widgets.post(widgets.HAND_OVER, {"invoice_id": INVOICE}, preview_token=f"pv1.{'A' * 43}")
    assert (status, body["error"]["code"], widgets.hand_over.calls) == (400, "STAGE_REQUIRED", [])

  async def test_refuses_an_escalating_case_action_and_commits_an_agent_approvable_one(self, widgets: Widgets) -> None:
    status, body = await widgets.post(widgets.CASE_ACTION, {"invoice_id": INVOICE, "action": "approve_step"})
    assert (status, body["error"]["code"], widgets.case_action.calls) == (400, "STAGE_REQUIRED", [])
    status, _ = await widgets.post(widgets.CASE_ACTION, {"invoice_id": INVOICE, "action": "pause"})
    assert (status, widgets.case_action.dry_runs) == (200, [False])

  async def test_the_dry_run_and_stage_true_work_as_for_any_write(self, widgets: Widgets) -> None:
    status, body = await widgets.post(widgets.HAND_OVER, {"invoice_id": INVOICE}, dry_run=True)
    assert (status, body["data"]["dry_run"], widgets.hand_over.dry_runs) == (200, True, [True])
    status, body = await widgets.post(widgets.HAND_OVER, {"invoice_id": INVOICE}, stage=True)
    data = body["data"]
    assert (status, data["operation_type"], data["status"], data["risk_level"]) == (202, "open_collection_case", "pending", "high")
    assert len(await widgets.inserts()) == 1
    # Only dry runs ran: nothing was handed over.
    assert all(widgets.hand_over.dry_runs)

  async def test_a_write_whose_staged_type_any_approver_may_approve_commits_directly_as_before(self, widgets: Widgets) -> None:
    assert (await widgets.post(widgets.CREATE, {"name": "Acme"}))[0] == 201


class TestPinnedPreviewsAndTheCeiling:
  """Not in the TS file: these run in the v1 route and MCP tests public_api and mcp port."""

  async def token(self, widgets: Widgets) -> str:
    _, body = await widgets.post(widgets.CREATE, {"name": "Acme"}, dry_run=True)
    token: str = body["data"]["preview_token"]
    return token

  async def test_a_commit_with_the_dry_runs_token_goes_through(self, widgets: Widgets) -> None:
    status, _ = await widgets.post(widgets.CREATE, {"name": "Acme"}, preview_token=await self.token(widgets))
    assert (status, widgets.staged.dry_runs) == (201, [True, True, False])

  @pytest.mark.parametrize("stage", [False, True])
  async def test_a_token_that_no_longer_matches_answers_the_fresh_preview_and_writes_nothing(self, widgets: Widgets, stage: bool) -> None:
    token = await self.token(widgets)
    widgets.staged.preview = {"pay_to": "991-2346"}
    status, body = await widgets.post(widgets.CREATE, {"name": "Acme"}, preview_token=token, stage=stage)
    details = body["error"]["details"]
    assert (status, body["error"]["code"]) == (409, "PREVIEW_STALE")
    assert details == {"preview": {"name": "Acme", "pay_to": "991-2346"}, "preview_token": await self.token(widgets)}
    assert (False in widgets.staged.dry_runs, await widgets.inserts()) == (False, [])

  def book(self, widgets: Widgets) -> tuple[Operation, Run]:
    run = Run(preview={"total_debit": 1500.5})
    return operation("widgets.book", run, NamedWidget, OperationStage(pending_type="create_voucher", title=fixed_title("Bokför"))), run

  @pytest.mark.parametrize("dry_run", [False, True])
  async def test_403_above_the_keys_ceiling_on_the_dry_run_too(self, widgets: Widgets, dry_run: bool) -> None:
    op, run = self.book(widgets)
    status, body = await widgets.post(op, {"name": "Acme"}, unattended_commit_limit=Decimal(1500), dry_run=dry_run)
    assert (status, body["error"]["code"]) == (403, "UNATTENDED_COMMIT_LIMIT_EXCEEDED")
    assert body["error"]["details"] == {"attempted": "1500.5", "limit": "1500", "operation_type": "create_voucher", "stage_supported": True}
    assert run.dry_runs == [True]

  async def test_commits_within_the_ceiling_and_stages_above_it(self, widgets: Widgets) -> None:
    op, run = self.book(widgets)
    assert (await widgets.post(op, {"name": "Acme"}, unattended_commit_limit=Decimal("1500.5")))[0] == 200
    assert run.dry_runs == [True, False]
    assert (await widgets.post(op, {"name": "Acme"}, unattended_commit_limit=Decimal(1), stage=True))[0] == 202

  @pytest.mark.parametrize(
    ("body", "message"), [(b"{", "Body is not valid JSON."), (b"[]", "Body must be a JSON object."), (b"null", "Body must be a JSON object.")]
  )
  async def test_400_for_a_body_that_is_no_json_object(self, widgets: Widgets, body: bytes, message: str) -> None:
    status, answer = await widgets.post(widgets.CREATE, body)
    assert (status, answer["error"]) == (400, {"code": "VALIDATION_ERROR", "details": {"field": "body", "message": message}})


class TestOneOpenProposalPerBankRow:
  """The staging check of transaction-claims.ts on rows; agent.api.23 and .25 port its own tests."""

  ROWS = tuple(f"7c2b0000-0000-4000-8000-00000000000{n}" for n in (1, 2, 3))

  async def stage(self, widgets: Widgets, *rows: str, name: str = "a", **ctx: Any) -> tuple[int, dict[str, Any]]:
    stage = OperationStage(
      pending_type="bulk_book_transactions",
      title=fixed_title("Samlingsverifikation"),
      pin_params=lambda input_, _preview: {"tx_ids": input_["name"].split(), "mode": input_["pay_to"]},
    )
    op = operation("widgets.bulk", Run(), WidgetInput, stage)
    return await widgets.post(op, {"name": " ".join(rows), "pay_to": name}, stage=True, **ctx)

  async def statuses(self, widgets: Widgets) -> dict[str, tuple[str, str | None]]:
    return {str(row["id"]): (row["status"], row["rejection_category"]) for row in await widgets.inserts()}

  async def test_the_same_proposal_again_answers_the_one_already_pending(self, widgets: Widgets) -> None:
    _, first = await self.stage(widgets, *self.ROWS[:2])
    status, again = await self.stage(widgets, *self.ROWS[:2])
    assert (status, again["data"]) == (202, first["data"])
    assert len(await widgets.inserts()) == 1

  async def test_the_stagers_own_older_proposal_is_replaced_by_one_that_covers_its_rows(self, widgets: Widgets) -> None:
    _, first = await self.stage(widgets, self.ROWS[0])
    old = first["data"]["pending_operation_id"]
    _, dry = await self.stage(widgets, *self.ROWS[:2], dry_run=True)
    assert dry["data"]["preview"]["would_supersede_operation_ids"] == [old]
    assert await self.statuses(widgets) == {old: ("pending", None)}
    _, second = await self.stage(widgets, *self.ROWS[:2])
    assert second["data"]["superseded_operation_ids"] == [old]
    assert await self.statuses(widgets) == {old: ("rejected", "superseded"), second["data"]["pending_operation_id"]: ("pending", None)}

  @pytest.mark.parametrize("other", [{"api_key_id": UUID(INVOICE)}, {"actor": CommitActor("user"), "api_key_id": None}])
  async def test_another_stagers_proposal_is_refused_by_name(self, widgets: Widgets, other: dict[str, Any]) -> None:
    _, first = await self.stage(widgets, self.ROWS[0])
    status, body = await self.stage(widgets, *self.ROWS[:2], **other)
    assert (status, body["error"]["code"]) == (409, "TRANSACTION_ALREADY_STAGED")
    (claim,) = body["error"]["details"]["pending_operations"]
    assert (claim["operation_id"], claim["transaction_ids"]) == (first["data"]["pending_operation_id"], [self.ROWS[0]])
    assert len(await widgets.inserts()) == 1

  async def test_rows_the_new_proposal_leaves_out_are_never_dropped_silently(self, widgets: Widgets) -> None:
    _, first = await self.stage(widgets, *self.ROWS[:2])
    assert (await self.stage(widgets, *self.ROWS[1:]))[1]["error"]["code"] == "TRANSACTION_ALREADY_STAGED"
    assert await open_transaction_claims(widgets.session, widgets.company, self.ROWS) == dict.fromkeys(self.ROWS[:2], first["data"]["pending_operation_id"])

  async def test_a_rejected_proposal_and_another_companys_claim_nothing(self, widgets: Widgets) -> None:
    await self.stage(widgets, self.ROWS[0])
    await widgets.session.execute(text("UPDATE pending_operations SET status = 'rejected', resolved_at = now()"))
    assert (await self.stage(widgets, self.ROWS[0], name="b", api_key_id=None))[0] == 202
    assert await open_transaction_claims(widgets.session, uuid4(), self.ROWS) == {}


class TestWhatIsStoredBesideIt:
  async def test_the_notes_the_period_and_the_flattened_risk(self, widgets: Widgets, monkeypatch: pytest.MonkeyPatch) -> None:
    async def filed(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
      return {"text": "Momsperioden är inlämnad.", "periods": [{"period": "2026-Q1"}]}

    monkeypatch.setattr(agent, "staged_filed_vat_note", filed)
    stage = OperationStage(
      pending_type="update_recurring_schedule",
      title=fixed_title("Ändra"),
      pin_params=lambda _input, _preview: {"changes": {"auto_send": True}},
      extras=lambda _input, _preview: {"periodDate": "2026-05-12", "complianceNote": "Kontrollera."},
    )
    _, body = await widgets.post(operation("widgets.schedule", Run(), NamedWidget, stage), {"name": "x"}, stage=True)
    data = body["data"]
    assert data["preview"] == {"name": "x", "compliance_warning": "Kontrollera. Momsperioden är inlämnad.", "filed_vat_periods": [{"period": "2026-Q1"}]}
    assert (data["risk_level"], data["operation_number"]) == ("high", 1)
    assert data["period_status"] == {"period_id": None, "status": "open", "lock_date": None}

  async def test_a_plaintext_personnummer_is_never_stored(self, widgets: Widgets) -> None:
    stage = OperationStage(pending_type="create_employee", title=fixed_title("Ny"), pin_params=lambda _input, _preview: {"personnummer": "x"})
    with pytest.raises(ValueError, match="plaintext PII key"):
      await widgets.post(operation("widgets.employee", Run(), NamedWidget, stage), {"name": "x"}, stage=True)
    assert await widgets.inserts() == []


type Send = Callable[..., Awaitable[httpx.Response]]


@pytest_asyncio.fixture
async def send(app: FastAPI, client: httpx.AsyncClient, widgets: Widgets) -> Send:
  """POST to a widget operation through withApiV1, as a new API key."""
  key = f"gnubok_sk_{uuid4().hex}"
  key_id, _ = await insert_api_key(widgets.session, widgets.user, widgets.company, scopes=["suppliers:write"])
  key_hash = hashlib.sha256(key.encode()).hexdigest()
  await widgets.session.execute(text("UPDATE api_keys SET key_hash = :h WHERE id = :id"), {"h": key_hash, "id": key_id})
  for op in (widgets.CREATE, widgets.RENAME):
    handler = v1.v1_operation_handler(op)

    async def endpoint(request: Request, handler: Any = handler) -> Response:
      answer: Response = await handler(request, dict(request.path_params))
      return answer

    assert op.http is not None
    app.add_api_route(op.http.path.replace(":companyId", "{companyId}"), endpoint, methods=["POST"])

  async def post(path: str, body: Any, query: str = "", idempotency_key: str | None = None) -> httpx.Response:
    headers = {"Authorization": f"Bearer {key}", "Idempotency-Key": idempotency_key or str(uuid4())}
    return await client.post(f"/api/v1/companies/{widgets.company}/widgets/{path}{query}", json=body, headers=headers)

  return post


@WRAPPER
class TestBehindWithApiV1:
  async def test_an_oauth_key_stages_as_what_it_is_in_every_other_record_not_as_its_reserved_name(self, widgets: Widgets, send: Send) -> None:
    await widgets.session.execute(text("UPDATE api_keys SET name = 'MCP-klient (OAuth)', client = 'claude' WHERE company_id = :c"), {"c": widgets.company})
    await send("create", {"name": "Acme"}, "?stage=true")
    (row,) = await widgets.inserts()
    assert (row["actor_type"], row["actor_label"]) == ("mcp_oauth", "Claude (Anthropic)")

  async def test_400_stage_not_supported_for_a_hand_written_write_its_handler_never_runs(self, app: FastAPI, widgets: Widgets, send: Send) -> None:
    ran: list[str] = []

    async def hand_written(request: Request, ctx: Any, params: Mapping[str, str]) -> Response:
      ran.append(ctx.request_id)
      return public_v1.ok({"committed": True}, request_id=ctx.request_id)

    handler: Any = public_v1.with_api_v1("widgets.hand-written", hand_written, require_scope="suppliers:write", require_idempotency_key=True)

    async def endpoint(request: Request) -> Response:
      answer: Response = await handler(request, dict(request.path_params))
      return answer

    app.add_api_route(f"{WIDGETS.replace(':companyId', '{companyId}')}/hand-written", endpoint, methods=["POST"])
    res = await send("hand-written", {}, "?stage=TRUE")
    assert (res.status_code, res.json()["error"]["code"], ran) == (400, "STAGE_NOT_SUPPORTED", [])

  async def test_400_for_a_stage_value_other_than_true_or_false_a_misspelt_flag_never_commits(self, widgets: Widgets, send: Send) -> None:
    res = await send("create", {"name": "Acme"}, "?stage=yes")
    assert (res.status_code, res.json()["error"]["details"]["issues"][0]["field"], widgets.staged.calls) == (400, "stage", [])
    assert (await send("create", {"name": "Acme"}, "?stage=false")).status_code == 201

  async def test_a_staged_request_and_a_commit_of_the_same_body_never_share_an_idempotency_key_cache_entry(self, widgets: Widgets, send: Send) -> None:
    key = str(uuid4())
    assert (await send("create", {"name": "Acme"}, "?stage=true", key)).status_code == 202
    commit = await send("create", {"name": "Acme"}, "", key)
    assert (commit.status_code, commit.json()["error"]["code"], len(widgets.staged.calls)) == (409, "IDEMPOTENCY_KEY_REUSE", 1)
    # The same staged request again replays the staging, staging nothing new.
    replay = await send("create", {"name": "Acme"}, "?stage=true", key)
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert len(await widgets.inserts()) == 1


@SPEC
async def test_advertises_stage_only_where_it_is_accepted_query_parameter_x_stage_supported_and_the_202(widgets: Widgets) -> None:
  v1.v1_operation_handler(widgets.CREATE)
  v1.v1_operation_handler(widgets.RENAME)
  spec = public_v1.generate_open_api_spec("https://x.test")
  paths = spec["paths"]
  staged, direct = (paths[f"/api/v1/companies/{{companyId}}/widgets/{verb}"]["post"] for verb in ("create", "rename"))
  assert (staged["x-stage-supported"], direct.get("x-stage-supported")) == (True, None)
  assert ("202" in staged["responses"], "202" in direct["responses"]) == (True, False)
  assert "stage" in [parameter["name"] for parameter in staged["parameters"]]
  view = spec["components"]["schemas"]["StagedPendingOperation"]["properties"]["data"]["properties"]
  assert list(view)[:2] == ["pending_operation_id", "handle"]
  assert view["handle"]["pattern"] == "^pop_[0-9a-f]{32}$"
