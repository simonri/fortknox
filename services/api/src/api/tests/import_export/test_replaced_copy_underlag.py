"""Port of src/extensions/general/arcim-migration/lib/__tests__/replaced-copy-underlag.test.ts (#51): the count behind the
migration workspace's offer to run "Hämta underlag" again, and its soft failure. The read itself is tested in
tests/documents/test_pg_underlag_left_on_replaced_copies.py.

Two of the 6 cases have no counterpart: the read is a Python function, so it is never "not migrated yet", and it answers
an int, never another JSON value."""

from uuid import UUID, uuid4

import pytest
from api.migration_providers import status_route
from api.migration_providers.status_route import count_underlag_on_replaced_copies
from api.tests.import_export.arcim import Fakes, LogSpy
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> LogSpy:
  spy = LogSpy()
  monkeypatch.setattr(status_route, "_underlag_log", spy)
  return spy


async def test_answers_the_count_the_database_gives_for_the_company(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
  read = Fakes(monkeypatch).patch(status_route.replaced_copy_underlag, "underlag_left_on_replaced_copies", 12)
  company_id = uuid4()
  assert await count_underlag_on_replaced_copies(session, str(company_id)) == 12
  assert read.args == [(company_id,)]


async def test_answers_0_when_no_verifikat_is_in_that_state(session: AsyncSession, company: UUID, log: LogSpy) -> None:
  assert await count_underlag_on_replaced_copies(session, str(company)) == 0
  assert log.lines == []


@pytest.mark.parametrize("failure", ["canceling statement due to statement timeout", "fetch failed"])
async def test_answers_0_and_logs_the_failure_when_the_read_fails(
  session: AsyncSession, monkeypatch: pytest.MonkeyPatch, log: LogSpy, failure: str
) -> None:
  error = RuntimeError(failure)
  Fakes(monkeypatch).patch(status_route.replaced_copy_underlag, "underlag_left_on_replaced_copies", error)
  assert await count_underlag_on_replaced_copies(session, "00000000-0000-0000-0000-000000000001") == 0
  assert log.of("error") == [("replaced-copy underlag count failed", error, {"companyId": "00000000-0000-0000-0000-000000000001"})]
