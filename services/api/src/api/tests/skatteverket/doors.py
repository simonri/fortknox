"""The Skatteverket route tests' world (skatteverket.api.02): the extension's handlers on the migrated database with a stored token,
Skatteverket faked at the transport's `fetch`, and the VAT figures of reports' unported calculate_vat_declaration handed in.

The TS suites mocked skvRequest, buildMomsuppgift and the settings store. Here the calls go through the real transport (which writes
the real audit rows) and the state is read back from extension_data."""

import dataclasses
import json
from collections.abc import Mapping
from decimal import Decimal
from typing import Any
from urllib.parse import urlencode
from uuid import UUID, uuid4

import httpx
import pytest
from api.common.fetch_with_timeout import FetchTimeoutError
from api.integrations.context_factory import create_extension_context
from api.integrations.types import ExtensionContext
from api.reports import service as reports_service
from api.reports import vat_close_check, vat_declaration
from api.sie import service as sie_service
from api.skatteverket.extension import skatteverket_extension
from api.tests.banking.enable_banking_harness import RecordingEmit, RecordingLog
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.skatteverket.world import World
from sqlalchemy import text
from starlette.requests import Request
from starlette.responses import Response

ORG = "5560000001"
REDOVISARE = "165560000001"

_RUTOR = "05 06 07 08 10 11 12 20 21 22 23 24 30 31 32 35 36 37 38 39 40 41 42 48 49 50 60 61 62".split()


def rutor(**values: int | str) -> dict[str, Decimal]:
  return {f"ruta{n}": Decimal(values.get(f"ruta{n}", 0)) for n in _RUTOR}


COMPLETE = rutor(ruta05=600, ruta10=150, ruta49=150)
"""A domestic 25 % sale: nothing for the completeness gate to find."""

INCOMPLETE = rutor(ruta30=250, ruta48=250)
"""Fiktiv moms (ruta 30) with no basbelopp in rutor 20-24: FK004, blocked."""


def no_answers() -> list[Any]:
  """The platform's two errors for "Skatteverket did not answer": the transport's time limit, and a refused connection."""
  return [
    pytest.param(FetchTimeoutError("skatteverket", 15_000), id="the time limit ran out"),
    pytest.param(httpx.ConnectError("[Errno 111] Connection refused"), id="the connection was refused"),
  ]


class Reports:
  """reports' declaration, its filed amounts and its verdict, and import_export's read lease."""

  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.rutor = COMPLETE
    self.verdicts: list[Any] = []
    self.year_end = "2026-12-31"
    # Always handed in: the cases are about what is sent for given figures, not about computing them.
    monkeypatch.setattr(vat_declaration, "calculate_vat_declaration", self.declaration)
    monkeypatch.setattr(vat_close_check, "vat_filing_verdict", self.verdict)
    monkeypatch.setattr(reports_service, "resolve_period_dates", self.period_dates)
    fake_if_stubbed(monkeypatch, reports_service, "build_filed_amounts", _filed_amounts)
    fake_if_stubbed(monkeypatch, sie_service, "with_sie_period_read", _with_read_lease)

  async def declaration(self, _session: Any, _company_id: Any, period_type: str, year: int, period: int, **_: Any) -> dict[str, Any]:
    return {"period": {"type": period_type, "year": year, "period": period}, "rutor": self.rutor}

  async def period_dates(self, *_: Any) -> dict[str, Any]:
    return {"start": "2026-01-01", "end": self.year_end, "source": "fiscal_period"}

  async def verdict(self, _session: Any, _company_id: Any, declaration: Mapping[str, Any], *, fiscal_period_id: Any = None, **_: Any) -> dict[str, Any]:
    """vatFilingVerdict's one ERROR the cases meet: reverse-charge moms without its basbelopp."""
    self.verdicts.append(fiscal_period_id)
    values = declaration["rutor"]
    blocked = values["ruta30"] != 0 and not any(values[f"ruta{n}"] for n in (20, 21, 22, 23, 24))
    checks = [{"code": "RC_BASIS_MISSING", "status": "ERROR", "message": "Fiktiv moms utan underlag.", "rutor": ["30", "21"]}] if blocked else []
    return {"checks": checks, "blocked": blocked, "gaps": []}


def _filed_amounts(values: Mapping[str, Decimal]) -> dict[str, Any]:
  amounts = {key: int(value) for key, value in values.items()}
  net = sum(amounts[f"ruta{n}"] for n in (10, 11, 12, 30, 31, 32, 60, 61, 62)) - amounts["ruta48"]
  return {"amounts": {**amounts, "ruta49": net}, "net": net}


async def _with_read_lease(_session: Any, _company_id: Any, _purpose: Any, fn: Any) -> Any:
  return await fn()


def make_request(method: str, path: str, body: Any = None, query: Mapping[str, str] | None = None, headers: Mapping[str, str] | None = None) -> Request:
  payload = b"" if body is None else json.dumps(body).encode()

  async def receive() -> dict[str, Any]:
    return {"type": "http.request", "body": payload, "more_body": False}

  full = f"/extensions/ext/skatteverket{path}"
  return Request(
    {
      "type": "http",
      "method": method,
      "path": full,
      "raw_path": full.encode(),
      "query_string": urlencode(query or {}).encode(),
      "headers": [(b"host", b"test.local"), *((k.lower().encode(), v.encode()) for k, v in (headers or {}).items())],
      "scheme": "https",
      "server": ("test.local", 443),
      "state": {},
    },
    receive,
  )


class Doors:
  """One member with a company, a BankID token, and the extension's routes."""

  def __init__(self, world: World, company_id: str, reports: Reports) -> None:
    self.world = world
    self.skv = world.skv
    self.session = world.session
    self.company_id = company_id
    self.reports = reports
    self.log = RecordingLog()
    self.emit = RecordingEmit()

  @property
  def user_id(self) -> str:
    return str(self.world.user.id)

  def context(self, user_id: UUID | None = None) -> ExtensionContext:
    ctx = create_extension_context(self.session, str(user_id or self.world.user.id), self.company_id, "skatteverket", "req_test")
    return dataclasses.replace(ctx, log=self.log, emit=self.emit)

  async def response(
    self,
    method: str,
    path: str,
    body: Any = None,
    query: Mapping[str, str] | None = None,
    *,
    route: str | None = None,
    user_id: UUID | None = None,
    headers: Mapping[str, str] | None = None,
  ) -> Response:
    """`route` is the registered path when `path` holds a value for its `:id`, handed on as the dispatcher does."""
    pattern = route or path
    found = next((r for r in skatteverket_extension.api_routes or [] if r.method == method and r.path == pattern), None)
    assert found is not None, f"{method} {pattern} must be registered"
    params = {f"_{p[1:]}": v for p, v in zip(pattern.split("/"), path.split("/"), strict=True) if p.startswith(":")}
    return await found.handler(make_request(method, path, body, {**(query or {}), **params}, headers), self.context(user_id))

  async def call(self, *args: Any, **kwargs: Any) -> tuple[int, Any]:
    response = await self.response(*args, **kwargs)
    return response.status_code, json.loads(bytes(response.body))

  async def raw_call(self, method: str, path: str, body: bytes, *, with_id: bool = True) -> tuple[int, Any]:
    """The route given bytes as they are; `with_id` hands it an `:id` as the dispatcher does."""
    route = next(r for r in skatteverket_extension.api_routes or [] if (r.method, r.path) == (method, path))
    request = make_request(method, path, query={"_id": str(uuid4())} if with_id else {})
    request._body = body
    response = await route.handler(request, self.context())
    return response.status_code, json.loads(bytes(response.body))

  async def service(self, name: str, *args: Any) -> Any:
    service = (skatteverket_extension.services or {})[name]
    return await service(self.session, self.user_id, self.company_id, *args)

  async def state(self, key: str) -> Any:
    value = await self.world.extension_value(self.company_id, key)
    return json.loads(value) if isinstance(value, str) else value

  async def endpoints(self) -> list[tuple[str, str]]:
    """The audited calls, sorted: rows of one test transaction share their created_at."""
    return sorted((row["endpoint"], row["outcome"]) for row in await self.world.audit(self.company_id))

  async def set_role(self, role: str) -> None:
    await self.session.execute(
      text("UPDATE company_members SET role = :r WHERE company_id = :c AND user_id = :u"), {"r": role, "c": self.company_id, "u": self.world.user.id}
    )

  def logged(self) -> str:
    """Everything the context's logger and the module loggers (World's RunLog stands in for structlog) wrote, as text."""
    return json.dumps([self.log.calls, self.world.log.lines], default=str, ensure_ascii=False)


async def open_doors(world: World, monkeypatch: pytest.MonkeyPatch, *, org: str = ORG, entity_type: str = "aktiebolag") -> Doors:
  company_id = await world.company(org, entity_type=entity_type)
  await world.token(company_id)
  return Doors(world, company_id, Reports(monkeypatch))
