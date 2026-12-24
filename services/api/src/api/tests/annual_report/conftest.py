"""The release flags of the K3 årsredovisning and the direct filing, switched for one test (vi.stubEnv in Accounted's tests)."""

from collections.abc import Callable

import pytest
from api.settings import settings

type SetFlags = Callable[..., None]


@pytest.fixture
def set_flags(monkeypatch: pytest.MonkeyPatch) -> SetFlags:
  """Set the named flags ("true" is on); the others are off."""

  def flags(*, k3: str = "", k3_ixbrl: str = "", filing: str = "") -> None:
    monkeypatch.setattr(settings, "K3_ARSREDOVISNING_ENABLED", k3)
    monkeypatch.setattr(settings, "K3_IXBRL_ENABLED", k3_ixbrl)
    monkeypatch.setattr(settings, "BOLAGSVERKET_FILING_ENABLED", filing)

  flags()
  return flags
