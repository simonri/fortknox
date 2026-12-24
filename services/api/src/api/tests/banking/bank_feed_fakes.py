"""The bank feed route tests' stand-ins: the TS mocked every service function with vi.fn(); `AsyncSpy` is that mock (its
answer, every call), and `install` puts one on each function of a module."""

from types import ModuleType
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.common.route_context import request_user
from api.invoices.service import OperationOutcome
from fastapi import FastAPI

SIGNER_HEADERS = {"x-forwarded-for": "203.0.113.9", "user-agent": "Browser/1.0", "host": "app.accounted.se"}
CONNECTION = "11111111-1111-4111-8111-111111111111"


class AsyncSpy:
  def __init__(self, answer: Any = None) -> None:
    self.answer = answer
    self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

  async def __call__(self, *args: Any, **kwargs: Any) -> Any:
    self.calls.append((args, kwargs))
    if isinstance(self.answer, BaseException):
      raise self.answer
    return self.answer

  @property
  def last(self) -> tuple[Any, ...]:
    return self.calls[-1][0]


def ok(data: Any) -> OperationOutcome:
  return OperationOutcome(ok=True, data=data)


def refused(code: str, **fields: Any) -> OperationOutcome:
  return OperationOutcome(ok=False, code=code, **fields)


def install(monkeypatch: pytest.MonkeyPatch, module: ModuleType, *names: str, answer: Any = None) -> dict[str, AsyncSpy]:
  spies = {name: AsyncSpy(answer) for name in names}
  for name, spy in spies.items():
    monkeypatch.setattr(module, name, spy)
  return spies


def ctx_ids(ctx: Any) -> tuple[UUID, UUID]:
  return ctx.company_id, ctx.user_id


async def anonymous_client(app: FastAPI) -> Any:
  """A client without a session (async generator for a fixture): the token pages' visitor."""
  override = app.dependency_overrides.pop(request_user)
  async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
    yield anon
  app.dependency_overrides[request_user] = override
