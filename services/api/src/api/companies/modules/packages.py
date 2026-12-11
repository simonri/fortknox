"""Packages: the modules (api.companies.modules.manifest) grouped into what a person recognises and switches on or off,
such as Lön or Kundfakturor (port of src/lib/modules/packages.ts, ported early by tenancy.api.06 for the capabilities
resolver).

A profile names the packages it starts with, a company switches packages, and the menu, the agent briefing and MCP's
tools/list hide by package. Users never see a module.

Pure data. A company's own choice for a package is written only by an approved enable_package or disable_package; every
company without a profile or a choice resolves to every package on (api.companies.modules.capabilities).

Ids are country-neutral and internal: add packages and never rename one. Every manifest module is in exactly one
package or in NON_PACKAGE_MODULES, so a new module cannot be forgotten.
"""

from dataclasses import dataclass
from typing import Literal, get_args

from api.companies.modules.manifest import ModuleId

type PackageId = Literal[
  "bookkeeping",
  "bank",
  "customer-invoices",
  "supplier-invoices-and-payments",
  "receipts-and-documents",
  "expenses",
  "payroll",
  "assets",
  "pos-and-webshop",
]

PACKAGE_IDS: tuple[PackageId, ...] = get_args(PackageId.__value__)


@dataclass(frozen=True, slots=True)
class PackageDefinition:
  id: PackageId
  # English display name.
  name: str
  # Swedish product name, as the user meets it.
  name_sv: str
  # False for the package every company always has (Bokföring): no profile or company choice turns it off, because
  # the books themselves are the legal obligation the rest of the product serves.
  switchable: bool
  # The modules this package switches, in manifest order.
  modules: tuple[ModuleId, ...]


PACKAGES: tuple[PackageDefinition, ...] = (
  PackageDefinition(
    "bookkeeping",
    "Bookkeeping",
    "Bokföring",
    False,
    ("ledger", "transactions", "vat", "year-end", "skatteverket", "deadlines", "import", "parties", "corporate", "capital", "formation"),
  ),
  PackageDefinition("bank", "Bank", "Bank", True, ("bank-feed",)),
  PackageDefinition("customer-invoices", "Customer invoices", "Kundfakturor", True, ("invoicing", "collections")),
  PackageDefinition(
    "supplier-invoices-and-payments",
    "Supplier invoices and payments",
    "Leverantörsfakturor och betalningar",
    True,
    ("supplier-invoices", "payments"),
  ),
  PackageDefinition("receipts-and-documents", "Receipts and documents", "Kvitton och underlag", True, ("inbox",)),
  PackageDefinition("expenses", "Expenses", "Utlägg", True, ("expenses",)),
  PackageDefinition("payroll", "Payroll", "Lön", True, ("payroll",)),
  PackageDefinition("assets", "Fixed assets", "Inventarier", True, ("assets",)),
  PackageDefinition("pos-and-webshop", "Point of sale and webshop", "Kassa och webbshop", True, ("pos", "webshop")),
)

# Modules in no package: the platform kernel, the agent and the byrå tools are there for every company.
NON_PACKAGE_MODULES: tuple[ModuleId, ...] = ("platform", "agent", "byra")

_BY_ID: dict[str, PackageDefinition] = {p.id: p for p in PACKAGES}
_BY_MODULE: dict[str, PackageId] = {m: p.id for p in PACKAGES for m in p.modules}


def get_package(package_id: str) -> PackageDefinition | None:
  return _BY_ID.get(package_id)


def package_for_module(module_id: ModuleId) -> PackageId | None:
  """The package a module belongs to; None for a module in NON_PACKAGE_MODULES."""
  return _BY_MODULE.get(module_id)


# The company_capability_config key that holds a company's choice for a package: `package:<id>`. Absent means the
# profile decides; enabled = false turns the package off. The prefix keeps package switches apart from the capability
# keys (api.companies.entitlement_keys) that share the table.
PACKAGE_CONFIG_PREFIX = "package:"


def package_config_key(package_id: PackageId) -> str:
  return f"{PACKAGE_CONFIG_PREFIX}{package_id}"


# Every package's config key, in package order.
PACKAGE_CONFIG_KEYS: tuple[str, ...] = tuple(package_config_key(p.id) for p in PACKAGES)


def package_for_config_key(key: str) -> PackageId | None:
  """The package a `package:<id>` config key switches; None for any other key."""
  if not key.startswith(PACKAGE_CONFIG_PREFIX):
    return None
  found = get_package(key[len(PACKAGE_CONFIG_PREFIX) :])
  return found.id if found else None
