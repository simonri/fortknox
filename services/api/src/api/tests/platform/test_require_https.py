"""Port of src/lib/http/__tests__/require-https.test.ts. NODE_ENV is the settings environment (testing, development,
production)."""

from collections.abc import Iterator

import pytest
from api.common.require_https import require_https_url
from api.settings import Environment, settings


@pytest.fixture
def env() -> Iterator[None]:
  original = settings.ENV
  yield
  settings.ENV = original


class TestRequireHttpsUrl:
  def test_returns_an_https_url_unchanged(self) -> None:
    assert require_https_url("https://api.skatteverket.se/momsdeklaration/v1", "X_URL") == "https://api.skatteverket.se/momsdeklaration/v1"

  def test_refuses_a_plaintext_http_url_and_names_the_setting(self) -> None:
    with pytest.raises(ValueError, match=r"^X_URL must be https"):
      require_https_url("http://api.skatteverket.se/momsdeklaration/v1", "X_URL")

  def test_refuses_other_schemes_and_unparseable_values_without_echoing_them(self) -> None:
    with pytest.raises(ValueError, match=r"X_URL must be https"):
      require_https_url("ftp://api.example", "X_URL")
    with pytest.raises(ValueError) as caught:
      require_https_url("api.example/v1", "X_URL")
    assert str(caught.value) == "X_URL is not a valid URL"

  def test_accepts_http_on_localhost_and_127_0_0_1_in_test_and_development(self, env: None) -> None:
    for value in (Environment.testing, Environment.development):
      settings.ENV = value
      assert require_https_url("http://localhost:4010/skv", "X_URL") == "http://localhost:4010/skv"
      assert require_https_url("http://127.0.0.1:4010/skv", "X_URL") == "http://127.0.0.1:4010/skv"

  def test_refuses_loopback_http_in_production(self, env: None) -> None:
    settings.ENV = Environment.production
    with pytest.raises(ValueError, match=r"must be https"):
      require_https_url("http://localhost:4010/skv", "X_URL")
    with pytest.raises(ValueError, match=r"must be https"):
      require_https_url("http://127.0.0.1:4010/skv", "X_URL")

  def test_accepts_only_the_exact_loopback_names_even_in_test(self, env: None) -> None:
    settings.ENV = Environment.testing
    for url in ("http://localhost.evil.example/skv", "http://127.0.0.2/skv", "http://api.example/skv"):
      with pytest.raises(ValueError, match=r"must be https"):
        require_https_url(url, "X_URL")
