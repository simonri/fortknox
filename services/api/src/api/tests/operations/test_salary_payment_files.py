"""Port of src/lib/operations/__tests__/salary-payment-files.test.ts: the payment file operation, an MCP-only read over the archive the v1
route reads, metadata only. Accounted mocked the archive; here the files are archived by the real builder."""

import json
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.errors import get_structured_error
from api.models.user import User
from api.operations.salary_payment_files import SALARY_RUNS_PAYMENT_FILES_LIST as LIST
from api.public_v1 import service as public_v1
from api.salary.payment import payment_file_archive
from api.tests.documents.conftest import fake_while_stubbed
from api.tests.operations.door import Door
from api.tests.salary.conftest import company as company
from api.tests.salary.conftest import insert_run
from api.tests.salary.test_list_runs import _decode, _encode
from api.tests.salary.test_payment_file_archive import BASE, generate, paid_run
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture(autouse=True)
def cursor_codec(monkeypatch: pytest.MonkeyPatch) -> None:
  fake_while_stubbed(monkeypatch, public_v1, "encode_default_cursor", _encode)
  fake_while_stubbed(monkeypatch, public_v1, "decode_default_cursor", _decode)


@pytest.fixture
def door(session: AsyncSession, company: UUID, user: User) -> Door:
  return Door(session, company, user.id)


def _schema_keys(node: Any) -> set[str]:
  """Every key of every object in a JSON schema."""
  if isinstance(node, list):
    return {key for item in node for key in _schema_keys(item)}
  if not isinstance(node, dict):
    return set()
  return {*node.get("properties", {}), *(key for value in node.values() for key in _schema_keys(value))}


def test_is_an_mcp_only_read_reusing_the_v1_id_and_scope_with_qualified_ids_and_no_content_field() -> None:
  assert (LIST.id, LIST.kind, LIST.scope, LIST.risk) == ("salary-runs.payment-files.list", "read", "payroll:read", "low")
  assert LIST.http is None
  assert LIST.mcp is not None
  assert (LIST.mcp.name, LIST.mcp.stage, LIST.mcp.visibility) == ("gnubok_list_salary_payment_files", None, "search")
  keys = _schema_keys(LIST.output.model_json_schema())
  assert "payment_file_id" in keys
  assert not keys & {"id", "content"}


@pytest.mark.asyncio
class TestTheList:
  async def test_holds_the_archived_files_without_their_content_ten_per_page_by_default(self, door: Door, user: User) -> None:
    run_id = await paid_run(door.session, door.company_id, user)
    files = [await generate(door.session, door.company_id, user, run_id, "bg_lb", BASE + timedelta(hours=hour)) for hour in range(11)]

    data = (await door.call(LIST, {"salary_run_id": str(run_id)})).data

    assert data["salary_run_id"] == str(run_id)
    assert [file["payment_file_id"] for file in data["salary_payment_files"]] == [file["paymentFileId"] for file in files[:0:-1]]
    assert data["next_cursor"] is not None
    newest = data["salary_payment_files"][0]
    assert newest.pop("generated_at").startswith("2026-04-20T18:00:00")
    assert newest == {
      "payment_file_id": files[-1]["paymentFileId"],
      "format": "bg_lb",
      "filename": "bg_lb_lon_2026-04.txt",
      "content_type": "text/plain",
      "charset": "iso-8859-1",
      "sha256": files[-1]["sha256"],
      "byte_size": files[-1]["byteSize"],
      "payment_date": "2026-04-24",
      "employee_count": 1,
      "total_amount": 20000.5,
      "version": 1,
      "previous_not_approved_confirmed": False,
    }
    assert files[-1]["content"].splitlines()[0] not in json.dumps(data, ensure_ascii=False)

  async def test_passes_the_cursor_and_a_coerced_limit_through(self, door: Door, user: User) -> None:
    run_id = await paid_run(door.session, door.company_id, user)
    files = [await generate(door.session, door.company_id, user, run_id, "pain001", BASE + timedelta(hours=hour)) for hour in range(3)]
    newest_first = [file["paymentFileId"] for file in reversed(files)]

    first = (await door.call(LIST, {"salary_run_id": str(run_id), "limit": "2"})).data
    rest = (await door.call(LIST, {"salary_run_id": str(run_id), "limit": "2", "cursor": first["next_cursor"]})).data

    assert [[file["payment_file_id"] for file in page["salary_payment_files"]] for page in (first, rest)] == [newest_first[:2], newest_first[2:]]
    assert rest["next_cursor"] is None

  async def test_answers_salary_run_not_found_for_a_run_outside_the_company(self, door: Door, user: User) -> None:
    other = await make_company(door.session, user, active=False)
    for run_id in (uuid4(), await insert_run(door.session, other, user.id)):
      outcome = await door.call(LIST, {"salary_run_id": str(run_id)})
      assert (outcome.ok, outcome.code, outcome.error) == (False, "SALARY_RUN_NOT_FOUND", None)

  async def test_hands_a_database_failure_over_with_its_sqlstate(self, door: Door, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    run_id = await paid_run(door.session, door.company_id, user)
    read = payment_file_archive.attempt

    async def times_out(session: AsyncSession, _sql: str, _params: Any) -> Any:
      return await read(session, "DO $$ BEGIN RAISE EXCEPTION 'canceling statement due to statement timeout' USING ERRCODE = '57014'; END $$")

    monkeypatch.setattr(payment_file_archive, "attempt", times_out)
    outcome = await door.call(LIST, {"salary_run_id": str(run_id)})
    assert (outcome.ok, outcome.code) == (False, "INTERNAL_ERROR")
    assert get_structured_error(outcome.error).retryable is True
