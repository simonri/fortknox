import pytest
import pytest_asyncio
from api.models.user import User
from api.tests.skatteverket.agi_run import AgiRun, open_agi_run
from api.tests.skatteverket.doors import Doors, open_doors
from api.tests.skatteverket.matching import Matching
from api.tests.skatteverket.skattekonto_books import SkattekontoBooks, open_books
from api.tests.skatteverket.syncing import Syncing
from api.tests.skatteverket.transport import Line, open_line
from api.tests.skatteverket.world import World
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture
def world(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  return World(session, user, monkeypatch)


@pytest_asyncio.fixture
async def doors(world: World, monkeypatch: pytest.MonkeyPatch) -> Doors:
  return await open_doors(world, monkeypatch)


@pytest_asyncio.fixture
async def agi(doors: Doors, monkeypatch: pytest.MonkeyPatch) -> AgiRun:
  return await open_agi_run(doors, monkeypatch)


@pytest_asyncio.fixture
async def books(doors: Doors) -> SkattekontoBooks:
  return await open_books(doors)


@pytest.fixture
def matching(books: SkattekontoBooks) -> Matching:
  return Matching(books)


@pytest_asyncio.fixture
async def line(world: World, monkeypatch: pytest.MonkeyPatch) -> Line:
  return await open_line(world, monkeypatch)


@pytest.fixture
def syncing(doors: Doors, monkeypatch: pytest.MonkeyPatch) -> Syncing:
  return Syncing.open(doors, monkeypatch)
