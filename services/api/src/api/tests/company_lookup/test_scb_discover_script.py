"""scripts/scb/discover.ts as `api.cli scb discover`. Accounted had no tests for it."""

import json
from pathlib import Path
from typing import Any

import pytest
from api.cli.scb import app
from api.parties.scb import client as client_module
from api.parties.scb.config import SCB_DEFAULT_BASE_URL, ScbConfig
from api.parties.scb.transport import ScbApiError
from api.settings import settings
from click.testing import Result
from typer.testing import CliRunner

VARIABLES = "/api/Je/Variabler"
CATEGORIES = "/api/Je/KategorierMedKodtabeller"
COMPANIES = "/api/Je/HamtaForetag"


class Register:
  """SCB behind the client's json seam: an answer (or an error) per path."""

  def __init__(self) -> None:
    self.calls: list[tuple[str, str, Any]] = []
    self.configs: list[ScbConfig] = []
    self.answers: dict[str, Any] = {
      VARIABLES: [{"Id_Variabel_JE": "Namn"}],
      CATEGORIES: [{"Id_Kategori_JE": "Säteskommun", "VardeLista": []}],
      COMPANIES: [{"OrgNr": "5560125790", "Företagsnamn": "Volvo AB"}],
    }

  async def json(self, config: ScbConfig, method: str, path: str, body: Any) -> Any:
    self.configs.append(config)
    self.calls.append((method, path, body))
    answer = self.answers[path]
    if isinstance(answer, Exception):
      raise answer
    return answer


@pytest.fixture
def register(monkeypatch: pytest.MonkeyPatch) -> Register:
  world = Register()
  create = client_module.create_scb_client
  monkeypatch.setattr(client_module, "create_scb_client", lambda config: create(config, json=world.json))
  monkeypatch.setattr(settings, "SCB_API_CERT_PFX_BASE64", "cGZ4")
  monkeypatch.setattr(settings, "SCB_API_CERT_PASSWORD", "cert-password")
  monkeypatch.setattr(settings, "SCB_API_BASE_URL", "")
  return world


def discover(*args: str) -> Result:
  result = CliRunner().invoke(app, ["discover", *args])
  assert "cert-password" not in result.output
  return result


def section(result: Result, label: str) -> Any:
  return json.loads(result.stdout.split(f"\n=== {label}\n")[1].split("\n\n===")[0])


class TestDiscover:
  def test_prints_the_variables_the_categories_and_the_default_company(self, register: Register) -> None:
    result = discover()
    assert result.exit_code == 0
    assert result.stderr == ""
    assert result.stdout.startswith('\n=== Variabler (Je)\n[\n  {\n    "Id_Variabel_JE": "Namn"\n  }\n]\n\n=== KategorierMedKodtabeller (Je)\n')
    assert section(result, "KategorierMedKodtabeller (Je)") == [{"Id_Kategori_JE": "Säteskommun", "VardeLista": []}]
    company = section(result, "HamtaForetag 5560125790")
    assert list(company) == ["found", "peOrgNr", "row", "facts", "fetchedAt"]
    assert company["found"] is True
    assert company["peOrgNr"] == "165560125790"
    assert company["row"]["Företagsnamn"] == "Volvo AB"
    assert all({"field", "value"} <= fact.keys() for fact in company["facts"])
    assert [(method, path) for method, path, _ in register.calls] == [("GET", VARIABLES), ("GET", CATEGORIES), ("POST", COMPANIES)]
    assert {config.base_url for config in register.configs} == {SCB_DEFAULT_BASE_URL}

  def test_looks_up_the_company_asked_for(self, register: Register) -> None:
    result = discover("--org", "556703-7485")
    assert register.calls[-1][2] == client_module.identity_lookup_body("5567037485")
    company = section(result, "HamtaForetag 556703-7485")
    assert (company["found"], company["row"], company["facts"]) == (False, None, [])

  def test_a_failing_step_is_reported_and_the_rest_still_run(self, register: Register) -> None:
    register.answers[VARIABLES] = ScbApiError("SCB svarade 500 på GET /api/Je/Variabler", 500)
    result = discover("--org", "not-a-number")
    assert result.exit_code == 0
    assert result.stderr == (
      "Variabler failed: SCB svarade 500 på GET /api/Je/Variabler\nHamtaForetag failed: SCB-uppslag görs bara på organisationsnummer för juridiska personer.\n"
    )
    assert "=== Variabler" not in result.stdout
    assert "=== KategorierMedKodtabeller (Je)" in result.stdout

  def test_cuts_each_section_at_12000_characters(self, register: Register) -> None:
    register.answers[VARIABLES] = "x" * 20_000
    printed = discover().stdout.split("\n=== Variabler (Je)\n")[1].split("\n\n===")[0]
    assert printed == '"' + "x" * 11_999

  def test_without_the_certificate_nothing_is_asked(self, register: Register, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SCB_API_CERT_PASSWORD", "")
    result = discover()
    assert result.exit_code == 1
    assert "SCB är inte konfigurerat" in result.stderr
    assert register.calls == []

  def test_env_names_the_settings_file_and_the_environment_wins(self, register: Register, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = tmp_path / ".env.scb"
    env.write_text("FORTKNOX_SCB_API_CERT_PFX_BASE64=ZmlsZQ==\nFORTKNOX_SCB_API_CERT_PASSWORD=from-file\nFORTKNOX_SCB_API_BASE_URL=https://scb.example/v1/\n")
    monkeypatch.delenv("FORTKNOX_SCB_API_CERT_PFX_BASE64", raising=False)
    monkeypatch.delenv("FORTKNOX_SCB_API_BASE_URL", raising=False)
    monkeypatch.setenv("FORTKNOX_SCB_API_CERT_PASSWORD", "from-process")
    assert discover("--env", str(env)).exit_code == 0
    config = register.configs[0]
    assert (config.pfx, config.passphrase, config.base_url) == (b"file", "from-process", "https://scb.example/v1")
