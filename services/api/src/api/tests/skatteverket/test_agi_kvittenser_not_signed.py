"""Port of src/extensions/general/skatteverket/__tests__/agi-kvittenser-not-signed.test.ts: until the AGI is signed Skatteverket
answers the kvittenser read with 404 "Resource not found", not an empty list. That is nothing on file yet, not a failed read, and
its audit row says 'ok'."""

from typing import Any

import pytest
import pytest_asyncio
from api.skatteverket.agi_client import AgiAnswer, AgiError, agi_get_kvittenser
from api.skatteverket.audit import SkvAuditActor
from api.skatteverket.resolve_auth import NoReadAuth, resolve_user_read_auth
from api.tests.skatteverket.world import World, answer

pytestmark = pytest.mark.asyncio

EMPLOYER = "165561234567"


@pytest_asyncio.fixture
async def company(world: World) -> str:
  company_id = await world.company("556123-4567")
  await world.token(company_id)
  return company_id


async def read(world: World, company_id: str, body: Any, status: int = 200) -> tuple[AgiAnswer | AgiError, tuple[str, str, int]]:
  """The read's answer and its one audit row (endpoint, outcome, response_status)."""
  world.skv.on("/kvittenser", answer(body, status))
  resolved = await resolve_user_read_auth(world.session, company_id)
  assert not isinstance(resolved, NoReadAuth)
  result = await agi_get_kvittenser(world.session, resolved.auth, EMPLOYER, "202611", SkvAuditActor(company_id, str(world.user.id)))
  [audit] = await world.audit(company_id)
  assert (audit["ag_registered_id"], audit["redovisningsperiod"]) == (EMPLOYER, "202611")
  return result, (audit["endpoint"], audit["outcome"], audit["response_status"])


class TestBeforeTheAgiIsSigned:
  async def test_a_404_is_no_kvittens_yet_and_audited_as_a_normal_answer(self, world: World, company: str) -> None:
    result, audit = await read(world, company, {"message": "Resource not found"}, 404)
    assert result == AgiAnswer(404, {"kvittenser": []})
    assert audit == ("kvittenser", "ok", 404)

  async def test_the_receipts_once_there_are_some(self, world: World, company: str) -> None:
    listed = {"kvittenser": [{"arbetsgivare": EMPLOYER, "period": "202611", "uuidKvittens": "k-1", "signeradTid": "2026-11-22T14:00:00Z"}]}
    result, _ = await read(world, company, listed)
    assert result == AgiAnswer(200, listed)

  async def test_any_other_answer_is_refused_with_skatteverkets_own_message(self, world: World, company: str) -> None:
    body = {"kod": 12, "meddelandeTillAnvandare": "Redovisningsperioden är felaktig."}
    result, audit = await read(world, company, body, 400)
    assert result == AgiError(400, "Redovisningsperioden är felaktig.", body)
    assert audit == ("kvittenser", "skv_error", 400)
