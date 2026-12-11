"""tenancy.api.06 against Node (fixtures from docs/port/tools/parity/record_tenancy_modules.py): the module manifest,
packages and profiles of src/lib/modules field for field, and resolveCapabilities (with publishedCapabilities,
capabilityDigest and capabilitySurface of each result) over a seeded input matrix."""

import dataclasses
from typing import Any

import pytest
from api.companies.branding_config import get_branding
from api.companies.modules import manifest, packages
from api.companies.modules.capabilities import CapabilityInputs, capability_digest, capability_surface, published_capabilities, resolve_capabilities
from api.companies.modules.resolve import modules_in_dependency_order
from api.companies.profiles import PROFILE_VERSIONS, PROFILES, StoredProfile

_CAMEL = {
  "name_sv": "nameSv",
  "depends_on": "dependsOn",
  "lib_folders": "libFolders",
  "operation_prefixes": "operationPrefixes",
  "v1_segments": "v1Segments",
}


def _ts_shape(value: Any) -> Any:
  """A Python definition dataclass as the TS object literal (camelCase keys, arrays, plain records)."""
  if dataclasses.is_dataclass(value) and not isinstance(value, type):
    return {_CAMEL.get(f.name, f.name): _ts_shape(getattr(value, f.name)) for f in dataclasses.fields(value)}
  if isinstance(value, tuple | list):
    return [_ts_shape(v) for v in value]
  if hasattr(value, "items"):
    return {k: _ts_shape(v) for k, v in value.items()}
  return value


def _rebranded(value: Any) -> Any:
  """Accounted's user-visible resolutions with Fortknox's brand (see the api.companies.modules.capabilities docstring)."""
  if isinstance(value, str):
    return (
      value.replace("Add an Accounted connector key (GNUBOK_CONNECTOR_KEY)", "Add a Fortknox connector key (FORTKNOX_CONNECTOR_KEY)")
      .replace("support@accounted.se", get_branding().support_email)
      .replace("BOLAGET_COMPANY_IDS", "FORTKNOX_BOLAGET_COMPANY_IDS")
    )
  if isinstance(value, list):
    return [_rebranded(v) for v in value]
  if isinstance(value, dict):
    return {k: _rebranded(v) for k, v in value.items()}
  return value


def _inputs(raw: dict[str, Any]) -> CapabilityInputs:
  profile = raw.get("profile")
  return CapabilityInputs(
    jurisdiction=raw["jurisdiction"],
    ledger_currency=raw["ledgerCurrency"],
    entity_type=raw["entityType"],
    pays_salaries=raw["paysSalaries"],
    entitled=frozenset(raw["entitled"]),
    disabled=frozenset(raw["disabled"]),
    self_hosted=raw["selfHosted"],
    profile=StoredProfile(id=profile["id"], version=profile["version"]) if profile else None,
    package_choices=raw.get("packageChoices"),
    open_obligations=raw.get("openObligations"),
    rollout_parts=raw.get("rolloutParts"),
  )


class TestModuleValues:
  def test_manifest_packages_and_profiles_match_the_ts_field_for_field(self, parity_fixture):
    [case] = parity_fixture("tenancy/modules_values.expected.json.gz").cases
    expected = case.result
    assert list(manifest.MODULE_IDS) == expected["MODULE_IDS"]
    assert list(manifest.MODULE_LAYERS) == expected["MODULE_LAYERS"]
    assert _ts_shape(manifest.MODULES) == expected["MODULES"]
    assert list(manifest.INFRA_LIB_FOLDERS) == expected["INFRA_LIB_FOLDERS"]
    assert list(packages.PACKAGE_IDS) == expected["PACKAGE_IDS"]
    assert _ts_shape(packages.PACKAGES) == expected["PACKAGES"]
    assert list(packages.NON_PACKAGE_MODULES) == expected["NON_PACKAGE_MODULES"]
    assert list(packages.PACKAGE_CONFIG_KEYS) == expected["PACKAGE_CONFIG_KEYS"]
    assert _ts_shape(PROFILE_VERSIONS) == expected["PROFILE_VERSIONS"]
    assert [f"{p.id}@{p.version}" for p in PROFILES] == expected["PROFILES"]
    assert [m.id for m in modules_in_dependency_order()] == expected["DEPENDENCY_ORDER"]


class TestResolveCapabilities:
  def test_matches_resolve_capabilities_over_the_input_matrix(self, parity_fixture, assert_parity):
    fixture = parity_fixture("tenancy/resolve_capabilities.expected.json.gz")
    fixture = dataclasses.replace(fixture, cases=[dataclasses.replace(c, result=_rebranded(c.result)) for c in fixture.cases])

    def run(raw: dict[str, Any]) -> dict[str, Any]:
      resolved = resolve_capabilities(_inputs(raw))
      return {
        "resolved": resolved,
        "published": published_capabilities(resolved),
        "digest": capability_digest(resolved),
        "surface": capability_surface(resolved),
      }

    assert_parity(run, fixture)

  @pytest.mark.parametrize("field", ["self_hosted", "rollout_parts"])
  def test_the_matrix_reaches_both_sides_of_each_switch(self, parity_fixture, field):
    cases = [_inputs(c.args[0]) for c in parity_fixture("tenancy/resolve_capabilities.expected.json.gz").cases]
    values = {repr(getattr(c, field)) for c in cases}
    assert len(values) >= 2
