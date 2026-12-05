# ruff: noqa: E501 (a manifest's prose, verbatim)
"""Port of src/lib/extensions/__tests__/sectors.test.ts (10 cases), plus the enabled-set switch (catalog).

The TS mocked EXTENSION_DEFINITIONS with a definition built from every manifest.json under src/extensions, so the
test was independent of extensions.config.json: 19 manifests, the schema's 18 ids and the _example-branding fork
template. Here the same 19 definitions are built from the catalog (which holds the generator's definition for every
schema id) plus the template's manifest, and stand in for extension_definitions().
"""

from typing import Any

import pytest
from api.integrations import catalog, sectors
from api.integrations.sectors import SECTOR_SHELLS, get_all_extensions, get_extension_definition, get_extensions_by_sector, get_sector

# src/extensions/general/_example-branding/manifest.json, as the generator writes it (empty readsCoreTables included:
# an empty array is truthy in JS).
EXAMPLE_BRANDING: Any = {
  "slug": "_example-branding",
  "name": "Whitelabel branding (example)",
  "sector": "general",
  "category": "operations",
  "icon": "Palette",
  "dataPattern": "core",
  "description": "Copy-paste starter for a whitelabel fork. Disabled by default.",
  "longDescription": "Template extension for forks that want to rebrand the app. Copy this folder, rename it, edit index.ts with your brand values, drop your logo into assets/, and enable it in extensions.config.json. See docs/WHITELABEL.md for the full fork checklist.",
  "readsCoreTables": [],
}


def build_definitions_from_manifests() -> dict[str, list[Any]]:
  result: dict[str, list[Any]] = {}
  for definition in [*catalog.ACCOUNTED_DEFINITIONS, EXAMPLE_BRANDING]:
    result.setdefault(definition["sector"], []).append(definition)
  return result


@pytest.fixture(autouse=True)
def _all_manifests(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(sectors, "extension_definitions", build_definitions_from_manifests)


def test_should_have_1_sector() -> None:
  assert len(sectors.sectors()) == 1


def test_should_have_18_total_extensions() -> None:
  assert len(get_all_extensions()) == 18


def test_should_have_unique_slugs_within_each_sector() -> None:
  for sector in sectors.sectors():
    slugs = [e["slug"] for e in sector["extensions"]]
    assert len(set(slugs)) == len(slugs)


def test_should_have_at_least_one_extension_per_sector() -> None:
  for sector in sectors.sectors():
    assert len(sector["extensions"]) > 0


def test_get_sector_returns_correct_sector() -> None:
  sector = get_sector("general")
  assert sector is not None
  assert sector["slug"] == "general"
  assert sector["name"] == "Generella verktyg"


def test_get_sector_returns_none_for_unknown_slug() -> None:
  assert get_sector("invalid") is None


def test_get_extension_definition_returns_correct_extension() -> None:
  ext = get_extension_definition("general", "mcp-server")
  assert ext is not None
  assert ext["slug"] == "mcp-server"
  assert ext["name"] == "MCP-server (API)"
  assert ext["sector"] == "general"


def test_get_extension_definition_returns_none_for_unknown_extension() -> None:
  assert get_extension_definition("general", "nonexistent") is None


def test_get_extensions_by_sector_returns_extensions_for_a_sector() -> None:
  assert len(get_extensions_by_sector("general")) == 18


def test_all_extensions_have_required_fields() -> None:
  for ext in get_all_extensions():
    for field in ("slug", "name", "sector", "category", "description", "longDescription", "icon", "dataPattern"):
      assert ext[field]


# ── The enabled set (extensions.config.json -> FORTKNOX_INTEGRATIONS_ENABLED), not in the TS test ─────────────────


def test_catalog_has_a_definition_for_every_schema_id() -> None:
  assert sorted(d["slug"] for d in catalog.ACCOUNTED_DEFINITIONS) == sorted(catalog.KNOWN_EXTENSION_IDS)
  assert set(catalog.ACCOUNTED_ENABLED_IDS) <= set(catalog.KNOWN_EXTENSION_IDS)
  assert len(SECTOR_SHELLS) == 1


def test_shipped_config_is_accounteds_extensions_config_json() -> None:
  # extensions.config.json as Accounted shipped it, verbatim and in order.
  assert catalog.ACCOUNTED_ENABLED_IDS == (
    "calendar",
    "enable-banking",
    "email",
    "arcim-migration",
    "tic",
    "mcp-server",
    "cloud-backup",
    "skatteverket",
    "invoice-inbox",
    "document-extraction",
    "stripe",
    "whatsapp-inbox",
    "woocommerce",
    "shopify",
    "zettle",
    "mail",
  )


def test_unset_setting_enables_the_shipped_config(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(catalog.settings, "INTEGRATIONS_ENABLED", None)
  assert catalog.configured_extension_ids() == catalog.ACCOUNTED_ENABLED_IDS
  assert [e["slug"] for e in catalog.extension_definitions()["general"]] == list(catalog.ACCOUNTED_ENABLED_IDS)


def test_empty_setting_is_the_core_only_build(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.undo()  # the autouse fixture's patch is for the TS cases; read the real enabled set here
  monkeypatch.setattr(catalog.settings, "INTEGRATIONS_ENABLED", "")
  assert catalog.enabled_extension_ids() == frozenset()
  assert sectors.sectors() == [{**SECTOR_SHELLS[0], "extensions": []}]
  assert sectors.get_extension_nav_items() == []


def test_setting_selects_ids_in_its_order_and_refuses_unknown_ones(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.undo()
  monkeypatch.setattr(catalog.settings, "INTEGRATIONS_ENABLED", "tic, bolagsverket,tic")
  assert catalog.configured_extension_ids() == ("tic", "bolagsverket")
  assert [e["slug"] for e in get_all_extensions()] == ["tic", "bolagsverket"]
  # No shipped workspace has a quickAction since tic lost its workspace page (integrations_core.delta.04).
  assert sectors.get_extension_nav_items() == []
  # The nav item of an enabled workspace with a quickAction, as tic's was before.
  monkeypatch.setattr(catalog, "_WORKSPACE_KEYS_ALL", (*catalog._WORKSPACE_KEYS_ALL, "general/tic"))
  assert sectors.get_extension_nav_items() == [{"href": "/e/general/tic", "label": "Företagsprofil", "icon": "Briefcase"}]

  monkeypatch.setattr(catalog.settings, "INTEGRATIONS_ENABLED", "tic,nope")
  with pytest.raises(catalog.UnknownExtensionError, match='Unknown extension ID "nope"'):
    catalog.configured_extension_ids()
