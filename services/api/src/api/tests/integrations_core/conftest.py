"""Shared fixtures for the integrations_core tests.

Accounted's tests cleared the module-level extension registry and event bus between cases. Here the registry is
cleared around every test and the registry's event bus is a fresh one per test, so the core handlers registered on
the process-wide bus at import stay in place for the other tests of the worker.
"""

from collections.abc import Iterator
from uuid import UUID

import pytest
import pytest_asyncio
from api.events.bus import EventBus
from api.integrations import registry as registry_module
from api.integrations.registry import extension_registry
from api.models.user import User
from api.tests.fixtures.pg import insert_company, insert_company_member, set_active_company
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.fixture
def bus(monkeypatch: pytest.MonkeyPatch) -> EventBus:
  """The event bus the registry wires handlers to, fresh for the test."""
  fresh = EventBus()
  monkeypatch.setattr(registry_module, "event_bus", fresh)
  return fresh


@pytest.fixture(autouse=True)
def _isolated_registry() -> Iterator[None]:
  previous = registry_module._context_factory
  saved = extension_registry.get_all()
  for extension in saved:
    extension_registry.unregister(extension.id)
  yield
  extension_registry.clear()
  registry_module.set_context_factory(previous)
  for extension in saved:
    extension_registry.register(extension)


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  """The test user's active company, which they own."""
  company_id = await insert_company(session, user.id, name="Acme AB")
  await insert_company_member(session, company_id, user.id, "owner")
  await set_active_company(session, user.id, company_id)
  return company_id
