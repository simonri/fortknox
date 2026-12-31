"""Fixtures shared by the company_lookup tests."""

from collections.abc import Iterator

import pytest
from api.company_lookup.tic.extension import tic_extension
from api.integrations.registry import extension_registry
from api.tests.auth.conftest import idp
from api.tests.company_lookup.bankid_harness import bankid
from api.tests.company_lookup.tic_harness import lens

__all__ = ["bankid", "idp", "lens", "tic_registered"]


@pytest.fixture
def tic_registered() -> Iterator[None]:
  """The TIC extension in the registry for cases through the dispatcher: the core-only run does not load it."""
  if extension_registry.get(tic_extension.id) is not None:
    yield
    return
  extension_registry.register(tic_extension)
  try:
    yield
  finally:
    extension_registry.unregister(tic_extension.id)
