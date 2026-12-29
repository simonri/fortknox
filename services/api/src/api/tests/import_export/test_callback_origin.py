"""Port of src/lib/auth/__tests__/callback-origin.test.ts."""

import pytest
from api.auth.callback_origin import resolve_callback_origin
from api.settings import settings


@pytest.mark.parametrize(
  ("configured", "origin"),
  [
    ("https://app.example.se", "https://app.example.se"),
    ("https://app.example.se/", "https://app.example.se"),
    ("https://app.example.se/dashboard", "https://app.example.se"),
    ("http://localhost:3001", "http://localhost:3001"),
    ("", "https://other.example"),
    ("   ", "https://other.example"),
    ("not a url", "https://other.example"),
    ("mailto:backup@example.com", "https://other.example"),
  ],
)
def test_is_the_deployments_own_origin_or_else_the_requests(monkeypatch: pytest.MonkeyPatch, configured: str, origin: str) -> None:
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", configured)
  assert resolve_callback_origin("https://other.example") == origin
