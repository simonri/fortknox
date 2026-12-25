import pytest
from api.models.user import User
from api.tests.skatteverket.world import World
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture
def world(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  return World(session, user, monkeypatch)
