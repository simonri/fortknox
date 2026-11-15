from collections.abc import AsyncIterator

import httpx
import pytest
import pytest_asyncio
from api.app import app as fortknox_app
from api.auth.dependencies import InvalidTokenError, authenticate_token
from api.postgres import AsyncSession, get_db_session
from api.settings import AuthMode, Environment, Settings, settings
from pydantic import ValidationError
from pytest_mock import MockerFixture


@pytest.fixture
def dev_mode(mocker: MockerFixture) -> None:
  mocker.patch.object(settings, "AUTH_MODE", AuthMode.dev)


@pytest_asyncio.fixture
async def unauthenticated_client(session: AsyncSession) -> AsyncIterator[httpx.AsyncClient]:
  """The real app with the test's database session, and no stand-in for token verification."""
  fortknox_app.dependency_overrides[get_db_session] = lambda: session
  async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fortknox_app), base_url="http://test") as client:
    yield client
  fortknox_app.dependency_overrides.pop(get_db_session)


class TestDevTokens:
  @pytest.mark.asyncio
  async def test_a_dev_token_is_that_emails_user(self, dev_mode: None) -> None:
    user = await authenticate_token("dev:Kim@Example.se")
    assert (user.sub, user.email) == ("dev|kim@example.se", "kim@example.se")

  @pytest.mark.asyncio
  @pytest.mark.parametrize("token", ["dev:", "dev:kim", "dev:kim@localhost", "dev:@example.se", "dev:kim @example.se"])
  async def test_a_dev_token_names_an_email(self, dev_mode: None, token: str) -> None:
    with pytest.raises(InvalidTokenError):
      await authenticate_token(token)

  @pytest.mark.asyncio
  async def test_dev_tokens_are_refused_in_auth0_mode(self, mocker: MockerFixture) -> None:
    mocker.patch.object(settings, "AUTH_MODE", AuthMode.auth0)
    with pytest.raises(InvalidTokenError):
      await authenticate_token("dev:kim@example.se")

  @pytest.mark.asyncio
  async def test_signs_in_through_the_api(self, dev_mode: None, unauthenticated_client: httpx.AsyncClient) -> None:
    first = await unauthenticated_client.get("/v1/auth/me", headers={"Authorization": "Bearer dev:kim@example.se"})
    again = await unauthenticated_client.get("/v1/auth/me", headers={"Authorization": "Bearer dev:kim@example.se"})
    other = await unauthenticated_client.get("/v1/auth/me", headers={"Authorization": "Bearer dev:alex@example.se"})

    assert (first.status_code, first.json()["email"]) == (200, "kim@example.se")
    assert again.json()["id"] == first.json()["id"]
    assert other.json()["id"] != first.json()["id"]

  @pytest.mark.asyncio
  async def test_without_a_token_the_api_refuses(self, dev_mode: None, unauthenticated_client: httpx.AsyncClient) -> None:
    assert (await unauthenticated_client.get("/v1/auth/me")).status_code in (401, 403)
    assert (await unauthenticated_client.get("/v1/auth/me", headers={"Authorization": "Bearer dev:nope"})).status_code == 401


class TestDevModeOnlyOutsideProduction:
  @pytest.mark.parametrize("env", [Environment.development, Environment.testing])
  def test_allowed_in_development_and_testing(self, env: Environment) -> None:
    assert Settings(ENV=env, AUTH_MODE=AuthMode.dev).AUTH_MODE == AuthMode.dev

  def test_refused_in_production(self) -> None:
    with pytest.raises(ValidationError, match="AUTH_MODE=dev"):
      Settings(
        ENV=Environment.production,
        AUTH_MODE=AuthMode.dev,
        POSTGRES_USER="u",
        POSTGRES_PASSWORD="p",
        AUTH0_DOMAIN="tenant.example.com",
        AUTH0_AUDIENCE="https://api.example.com",
      )
