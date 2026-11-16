"""Fixtures shared by the auth tests."""

from collections.abc import Iterator

import pytest
from api.auth.identity import InMemoryIdentityProvider, set_identity_provider
from api.settings import settings
from api.tests.auth.api_key_routes import routes
from api.tests.auth.mail_doubles import claims, mailer
from api.tests.auth.tenancy_doubles import tenancy

__all__ = ["claims", "mailer", "routes", "tenancy"]


@pytest.fixture
def idp() -> Iterator[InMemoryIdentityProvider]:
  """A fresh in-memory identity provider (Auth0's Management API in production)."""
  provider = InMemoryIdentityProvider()
  set_identity_provider(provider)
  yield provider
  set_identity_provider(None)


@pytest.fixture
def hosted(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
  """A hosted deployment with forced enrolment off (Accounted's test baseline)."""
  monkeypatch.setattr(settings, "SELF_HOSTED", "")
  monkeypatch.setattr(settings, "REQUIRE_MFA", "false")
  return monkeypatch
