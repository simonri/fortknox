"""Port of src/extensions/general/skatteverket/__tests__/skattekonto-client.test.ts: how the client reads Skatteverket's answers.
The TS mocked the transport; here the real one runs on the stub system credentials and only the HTTP call is faked."""

import pytest
import pytest_asyncio
from api.skatteverket.api_client import SYSTEM_AUTH
from api.skatteverket.audit import SkvAuditActor
from api.skatteverket.skattekonto_client import SkatteverketSkattekontoError, Transaktioner, get_saldo, get_transaktioner, is_skattekonto_missing
from api.tests.skatteverket.world import World, answer

ORG = "165560000000"
SALDO = f"/skattekonton/{ORG}/saldo"
TRANSAKTIONER = f"/skattekonton/{ORG}/transaktioner"
NO_SKATTEKONTO = "Inget skattekonto är registrerat hos Skatteverket."


@pytest_asyncio.fixture
async def actor(world: World) -> SkvAuditActor:
  world.system_auth("on")
  world.configure(SKATTEVERKET_SKATTEKONTO_API_BASE_URL="", CONNECTOR_KEY="")
  return SkvAuditActor(await world.company(ORG[2:]), None)


async def saldo_error(world: World, actor: SkvAuditActor, status: int, body: object) -> SkatteverketSkattekontoError:
  world.skv.on(SALDO, answer(body, status))
  with pytest.raises(SkatteverketSkattekontoError) as refused:
    await get_saldo(world.session, SYSTEM_AUTH, ORG, actor)
  assert refused.value.http_status == status
  return refused.value


@pytest.mark.asyncio
class TestErrorAnswers:
  async def test_a_bare_404_means_no_skattekonto_yet(self, world: World, actor: SkvAuditActor) -> None:
    err = await saldo_error(world, actor, 404, '{\n  "message": "Not found"\n}')
    assert (str(err), err.felkod) == (NO_SKATTEKONTO, None)
    assert is_skattekonto_missing(err)

  async def test_the_transaktioner_read_classifies_the_same_404_the_same_way(self, world: World, actor: SkvAuditActor) -> None:
    world.skv.on(TRANSAKTIONER, answer({"message": "Not found"}, 404))
    with pytest.raises(SkatteverketSkattekontoError) as refused:
      await get_transaktioner(world.session, SYSTEM_AUTH, ORG, None, actor)
    assert is_skattekonto_missing(refused.value)

  async def test_felkod_3_is_the_same_state(self, world: World, actor: SkvAuditActor) -> None:
    err = await saldo_error(world, actor, 400, {"felkod": 3, "felmeddelande": "Skattekonto saknas"})
    assert str(err) == NO_SKATTEKONTO
    assert is_skattekonto_missing(err)

  async def test_a_real_failure_stays_a_failure(self, world: World, actor: SkvAuditActor) -> None:
    internal = await saldo_error(world, actor, 500, {"felkod": 4, "felmeddelande": "Internt fel"})
    assert not is_skattekonto_missing(internal)
    bare = await saldo_error(world, actor, 500, "oops")
    assert not is_skattekonto_missing(bare)
    assert str(bare) == "Skatteverket svarade med 500"

  @pytest.mark.parametrize(
    ("fel", "message"),
    [
      ({"felkod": 1}, "Felaktigt organisationsnummer."),
      ({"felkod": 2}, "Felaktigt datum."),
      ({"felkod": 4}, "Internt fel hos Skatteverket. Försök igen om en stund."),
      ({"felkod": 5}, "Skattekontot är stängt."),
      ({"felkod": 9, "felmeddelande": "Något annat"}, "Något annat"),
      ({"felkod": 9}, "Skatteverket-fel 9"),
    ],
  )
  async def test_each_felkod_has_its_swedish_sentence(self, world: World, actor: SkvAuditActor, fel: dict[str, object], message: str) -> None:
    assert str(await saldo_error(world, actor, 400, fel)) == message

  async def test_a_200_still_returns_the_saldo(self, world: World, actor: SkvAuditActor) -> None:
    world.skv.on(SALDO, answer({"saldoSkatteverket": 0}))
    assert await get_saldo(world.session, SYSTEM_AUTH, ORG, actor) == {"saldoSkatteverket": 0}


@pytest.mark.asyncio
class TestTransaktionerLists:
  async def read(self, world: World, actor: SkvAuditActor, body: object) -> Transaktioner:
    world.skv.on(TRANSAKTIONER, answer(body))
    return await get_transaktioner(world.session, SYSTEM_AUTH, ORG, None, actor)

  async def test_a_body_with_its_lists_is_listed_an_empty_kommande_list_included(self, world: World, actor: SkvAuditActor) -> None:
    body = {"tidigareTransaktioner": [], "kommandeTransaktioner": []}
    assert await self.read(world, actor, body) == Transaktioner([], [], listed=True)

  async def test_a_body_with_only_the_booked_list_is_still_listed(self, world: World, actor: SkvAuditActor) -> None:
    assert await self.read(world, actor, {"tidigareTransaktioner": []}) == Transaktioner([], [], listed=True)

  async def test_a_body_with_neither_list_is_not_listed(self, world: World, actor: SkvAuditActor) -> None:
    assert await self.read(world, actor, {}) == Transaktioner([], [], listed=False)


@pytest.mark.asyncio
class TestRequests:
  async def test_the_reads_go_to_the_skattekonto_api_with_their_dates_and_are_audited(self, world: World, actor: SkvAuditActor) -> None:
    world.skv.on(SALDO, answer({"saldoSkatteverket": 0}))
    world.skv.on(TRANSAKTIONER, answer({"tidigareTransaktioner": []}))
    await get_saldo(world.session, SYSTEM_AUTH, ORG, actor, "2026-05-01")
    await get_transaktioner(world.session, SYSTEM_AUTH, ORG, "2026-01-01", actor)
    base = "/beskattning/skattekonto/v2"
    assert [(c.method, c.path, c.query) for c in world.skv.to("/skattekonton/")] == [
      ("GET", f"{base}{SALDO}", {"datum": "2026-05-01"}),
      ("GET", f"{base}{TRANSAKTIONER}", {"datumFrom": "2026-01-01"}),
    ]
    audited = {(r["endpoint"], r["user_id"], r["ag_registered_id"], r["outcome"]) for r in await world.audit(actor.company_id)}
    assert audited == {("skattekonto/saldo", None, ORG, "ok"), ("skattekonto/transaktioner", None, ORG, "ok")}
