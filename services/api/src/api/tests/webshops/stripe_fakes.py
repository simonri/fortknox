"""The platform's Stripe client in the Python SDK's shape, recording each call and answering what the test set."""

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from api.billing import service as billing
from api.settings import settings
from api.tests.webshops.conftest import insert
from sqlalchemy.ext.asyncio import AsyncSession

ACCOUNT = "acct_1"
CONNECTED = {"stripe_account": ACCOUNT}


def stripe_object(value: Any) -> Any:
  """The JSON as the SDK hands it out: objects read by attribute."""
  if isinstance(value, dict):
    return SimpleNamespace(**{key: stripe_object(item) for key, item in value.items()})
  return [stripe_object(item) for item in value] if isinstance(value, list) else value


class StripeFake:
  def __init__(self) -> None:
    self.calls: dict[str, list[tuple[Any, ...]]] = {"prices.create": [], "links.create": [], "links.update": []}
    self.answers: dict[str, Any] = {
      "prices.create": SimpleNamespace(id="price_1"),
      "links.create": SimpleNamespace(id="plink_1", url="https://buy.stripe.com/test_abc"),
      "links.update": SimpleNamespace(id="plink_1", active=False),
    }
    self.prices = SimpleNamespace(create=self._method("prices.create"))
    self.payment_links = SimpleNamespace(create=self._method("links.create"), update=self._method("links.update"))
    self.v1 = self

  def _method(self, name: str) -> Callable[..., Any]:
    def call(*args: Any) -> Any:
      self.calls[name].append(args)
      answer = self.answers[name]
      if isinstance(answer, Exception):
        raise answer
      return answer

    return call


def install_stripe(monkeypatch: pytest.MonkeyPatch) -> StripeFake:
  """A configured Connect platform in test mode."""
  client = StripeFake()
  monkeypatch.setattr(billing, "get_stripe", lambda: client)
  monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_123")
  monkeypatch.setattr(settings, "STRIPE_CONNECT_CLIENT_ID", "ca_test_123")
  return client


async def connect_account(session: AsyncSession, company: UUID, user_id: UUID, **columns: Any) -> UUID:
  values = {"company_id": company, "user_id": user_id, "stripe_account_id": ACCOUNT, "status": "active", "livemode": False, **columns}
  return await insert(session, "stripe_connections", **values)
