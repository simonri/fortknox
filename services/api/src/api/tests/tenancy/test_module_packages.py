"""Port of src/lib/modules/__tests__/packages.test.ts at the f55bc8614 pin (8 cases, 8 ported).

The package map (api.companies.modules.packages): every module is in exactly one package or explicitly outside them, so
a new module fails here until it is placed, and the packages are the ones the Profiles and Suggestions design proposes
(2026-10-16).
"""

from api.companies.modules.manifest import MODULE_IDS, MODULES
from api.companies.modules.packages import (
  NON_PACKAGE_MODULES,
  PACKAGE_CONFIG_KEYS,
  PACKAGE_IDS,
  PACKAGES,
  get_package,
  package_config_key,
  package_for_config_key,
  package_for_module,
)


class TestPackageMap:
  def test_places_every_manifest_module_in_exactly_one_package_or_lists_it_as_outside_every_package(self) -> None:
    placements: dict[str, list[str]] = {}
    for p in PACKAGES:
      for m in p.modules:
        placements.setdefault(m, []).append(p.id)
    for m in NON_PACKAGE_MODULES:
      placements.setdefault(m, []).append("(no package)")
    problems = [f"{i}: {', '.join(placements.get(i, ['nowhere']))}" for i in MODULE_IDS if len(placements.get(i, [])) != 1]
    assert problems == [], "place the module in one package in api.companies.modules.packages, or in NON_PACKAGE_MODULES"

  def test_names_only_modules_the_manifest_knows(self) -> None:
    known = set(MODULE_IDS)
    unknown = [m for m in [*(m for p in PACKAGES for m in p.modules), *NON_PACKAGE_MODULES] if m not in known]
    assert unknown == []

  def test_lists_every_package_once_each_with_at_least_one_module_in_package_ids_order(self) -> None:
    assert [p.id for p in PACKAGES] == list(PACKAGE_IDS)
    for p in PACKAGES:
      assert len(p.modules) > 0, p.id

  def test_is_the_design_proposal_bokforing_always_on_eight_switchable_packages(self) -> None:
    assert {p.name_sv: {"switchable": p.switchable, "modules": sorted(p.modules)} for p in PACKAGES} == {
      "Bokföring": {
        "switchable": False,
        "modules": ["capital", "corporate", "deadlines", "formation", "import", "ledger", "parties", "skatteverket", "transactions", "vat", "year-end"],
      },
      "Bank": {"switchable": True, "modules": ["bank-feed"]},
      "Kundfakturor": {"switchable": True, "modules": ["collections", "invoicing"]},
      "Leverantörsfakturor och betalningar": {"switchable": True, "modules": ["payments", "supplier-invoices"]},
      "Kvitton och underlag": {"switchable": True, "modules": ["inbox"]},
      "Utlägg": {"switchable": True, "modules": ["expenses"]},
      "Lön": {"switchable": True, "modules": ["payroll"]},
      "Inventarier": {"switchable": True, "modules": ["assets"]},
      "Kassa och webbshop": {"switchable": True, "modules": ["pos", "webshop"]},
    }
    assert sorted(NON_PACKAGE_MODULES) == ["agent", "byra", "platform"]

  def test_never_puts_a_kernel_in_a_switchable_package(self) -> None:
    for mod in (m for m in MODULES if m.kind == "kernel"):
      pkg = package_for_module(mod.id)
      if pkg:
        definition = get_package(pkg)
        assert definition is not None and definition.switchable is False, mod.id

  def test_lists_each_package_module_in_manifest_order(self) -> None:
    order = {module_id: i for i, module_id in enumerate(MODULE_IDS)}
    for p in PACKAGES:
      assert sorted(p.modules, key=order.__getitem__) == list(p.modules), p.id


class TestLookups:
  def test_finds_the_package_of_a_module_and_none_for_a_module_outside_every_package(self) -> None:
    assert package_for_module("payroll") == "payroll"
    assert package_for_module("payments") == "supplier-invoices-and-payments"
    assert package_for_module("ledger") == "bookkeeping"
    assert package_for_module("agent") is None
    assert get_package("no-such-package") is None

  def test_keys_a_package_choice_as_package_id_in_company_capability_config_and_reads_it_back(self) -> None:
    assert package_config_key("pos-and-webshop") == "package:pos-and-webshop"
    assert list(PACKAGE_CONFIG_KEYS) == [f"package:{i}" for i in PACKAGE_IDS]
    for i in PACKAGE_IDS:
      assert package_for_config_key(package_config_key(i)) == i
    assert package_for_config_key("bank_sync") is None
    assert package_for_config_key("package:nope") is None
