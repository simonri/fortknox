"""Port of src/app/api/bank/return/__tests__/route.test.ts (5): the hop on the canonical origin a bank's redirect return
goes through. The brand lookup is faked as the TS mocked it."""

from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
from api.companies import trusted_origin
from api.settings import settings
from api.tests.banking.bank_feed_fakes import AsyncSpy, anonymous_client
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def public(app: FastAPI) -> Any:
  async for client in anonymous_client(app):
    yield client


@pytest.fixture(autouse=True)
def trusted(monkeypatch: pytest.MonkeyPatch) -> AsyncSpy:
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "https://app.accounted.se")
  spy = AsyncSpy("https://app.accounted.se")
  monkeypatch.setattr(trusted_origin, "resolve_trusted_app_origin", spy)
  return spy


async def call(public: httpx.AsyncClient, to: str | None, **extra: str) -> str:
  res = await public.get("/bank/return", params={**({} if to is None else {"to": to}), **extra})
  assert res.status_code == 303
  return res.headers["location"]


async def test_forwards_to_a_trusted_brand_host_with_the_banks_parameters(public: httpx.AsyncClient, trusted: AsyncSpy) -> None:
  trusted.answer = "https://app.testbrand.example"
  location = urlsplit(await call(public, "https://app.testbrand.example/settings/connections?bank_connect=c1", state="c1", result="ok"))
  assert (location.scheme, location.netloc, location.path) == ("https", "app.testbrand.example", "/settings/connections")
  assert parse_qs(location.query) == {"bank_connect": ["c1"], "state": ["c1"], "result": ["ok"]}
  assert trusted.last == ("app.testbrand.example",)
  assert trusted.calls[0][1]["on_lookup_failure"] == "canonical"


async def test_forwards_a_payment_signing_return_with_the_banks_error_code(public: httpx.AsyncClient, trusted: AsyncSpy) -> None:
  trusted.answer = "https://brand.accounted.se"
  location = await call(public, "https://brand.accounted.se/payments?signing=b1", state="b1", result="error", code="SCA_FAILED")
  assert location == "https://brand.accounted.se/payments?signing=b1&state=b1&result=error&code=SCA_FAILED"
  # A parameter the target already names is replaced, not repeated (URLSearchParams.set).
  location = await call(public, "https://brand.accounted.se/payments?state=old&signing=b1", state="b1")
  assert location == "https://brand.accounted.se/payments?state=b1&signing=b1"


async def test_never_forwards_to_a_host_fortknox_does_not_serve(public: httpx.AsyncClient) -> None:
  assert await call(public, "https://evil.example/settings/connections?bank_connect=c1", state="c1", result="ok") == "https://app.accounted.se/"


async def test_never_forwards_to_a_page_that_is_not_a_signing_page(public: httpx.AsyncClient, trusted: AsyncSpy) -> None:
  trusted.answer = "https://app.testbrand.example"
  assert await call(public, "https://app.testbrand.example/login?next=/x") == "https://app.accounted.se/"


async def test_lands_on_the_start_page_without_a_target_or_with_one_that_is_not_a_url(public: httpx.AsyncClient, trusted: AsyncSpy) -> None:
  assert await call(public, None) == "https://app.accounted.se/"
  assert await call(public, "not a url") == "https://app.accounted.se/"
  assert trusted.calls == []


async def test_reads_the_first_target_when_it_is_repeated(public: httpx.AsyncClient, trusted: AsyncSpy) -> None:
  """URLSearchParams.get. Not in the TS."""
  trusted.answer = "https://brand.accounted.se"
  res = await public.get("/bank/return", params=[("to", "https://brand.accounted.se/payments?signing=b1"), ("to", "https://brand.accounted.se/login")])
  assert res.headers["location"] == "https://brand.accounted.se/payments?signing=b1"
