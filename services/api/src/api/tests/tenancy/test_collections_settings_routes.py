"""Port of the authentication and role cases of src/app/api/settings/collections/__tests__/routes.test.ts (2 of 17).

The other 15 cases drive invoicing's collections lib through these routes end to end (the fake adapter, the
installation flags, availability, the connection service and its errors); the lib is a stub until invoicing.api.15
to .20 port it, and those cases move with it (docs/port/DECISIONS.md, tenancy.api.05). These two hold the wrappers:
401 before anything on every route, and every change refused (403) for a member who is not an owner or admin, before
the body, the gates or the service are reached.
"""

from typing import Any
from uuid import UUID

import httpx
import pytest
from api.invoices import collections
from api.tests.tenancy.conftest import Guards
from api.tests.tenancy.test_settings_core_routes import anonymous
from fastapi import FastAPI

pytestmark = pytest.mark.asyncio

ROUTES = [
  ("GET", "/settings/collections"),
  ("PATCH", "/settings/collections"),
  ("POST", "/settings/collections/consent"),
  ("POST", "/settings/collections/onboarding"),
  ("POST", "/settings/collections/terms"),
  ("POST", "/settings/collections/signature"),
  ("POST", "/settings/collections/refresh"),
  ("POST", "/settings/collections/cancel"),
  ("POST", "/settings/collections/disconnect"),
]

CHANGES = [(m, u) for m, u in ROUTES if m != "GET"]


class TestAuthenticationAndRoles:
  async def test_answers_401_without_a_session_on_every_route(self, app: FastAPI) -> None:
    for method, url in ROUTES:
      response = await anonymous(app, method, url, **({} if method == "GET" else {"json": {}}))
      assert response.status_code == 401, url

  async def test_lets_a_member_change_nothing_403(
    self, client: httpx.AsyncClient, company: UUID, write_guards: Guards, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    reached: list[str] = []

    def touched(name: str) -> Any:
      def fake(*_args: Any, **_kwargs: Any) -> Any:
        reached.append(name)
        raise AssertionError(f"{name} reached past the admin gate")

      return fake

    for name in ("settings_patch_schema", "consent_body_schema", "onboarding_body_schema", "terms_body_schema", "signature_body_schema"):
      monkeypatch.setattr(collections, name, touched(name))
    monkeypatch.setattr(collections, "route_service_deps", touched("route_service_deps"))
    write_guards.admin = False
    for method, url in CHANGES:
      response = await client.request(method, url, json={"minimumAmount": 1} if method == "PATCH" else {})
      assert response.status_code == 403, url
    assert reached == []
