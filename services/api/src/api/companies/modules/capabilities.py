"""Capabilities: the one resolved object that says what a company can use, per package (api.companies.modules.packages)
and per module (api.companies.modules.manifest), and why not when it cannot (port of src/lib/modules/capabilities.ts).
Modelled on Stripe's account capabilities.

  capabilities = country pack ∩ plan entitlements ∩ (profile defaults ⊕ company choices) ⊕ open obligations

Every surface reads this one object: the menu (through capability_surface), MCP's tools/list and agent briefing, and
GET /api/v1/companies/{companyId}/capabilities (published_capabilities, the module report v1 has always served).

The inputs: the company's jurisdiction, the plan grants and company_capability_config (capability keys, and package
switches under `package:<id>`), the payroll offer rule, and the company's profile (companies.profile_id and
profile_version, api.companies.profiles). A company without a stored profile has "Standard (allt på)", every package
on. Read-only: nothing here writes.

Two vocabularies, one object:
  - `availability` (packages and modules): on, off, winding_down, not_in_plan, not_in_country. What the readers decide
    with.
  - `status` (modules): active, off, needs_plan, unsupported, with `reasons` and `resolution`. The published v1 report
    and the briefing digest, unchanged.

Beside them `parts`: a part of an active module switched on company by company (ROLLOUT_PARTS), whose doors refuse a
company outside it while the module itself is active.

resolve_capabilities() is pure over loaded inputs; load_company_capabilities() loads those inputs, and
capability_inputs_from_entitlements() builds them from the reads the dashboard already makes.

User-visible resolutions are Accounted's sentences with the brand changed: "Add a Fortknox connector key
(FORTKNOX_CONNECTOR_KEY)" for "Add an Accounted connector key (GNUBOK_CONNECTOR_KEY)", the deployment's support address
(get_branding().support_email) for support@accounted.se, and FORTKNOX_BOLAGET_COMPANY_IDS for BOLAGET_COMPANY_IDS.
"""

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal, NotRequired, TypedDict, get_args
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common import commitments_switch
from api.common.public_flags import is_self_hosted
from api.companies.branding_config import get_branding
from api.companies.capabilities import read_capability_axes
from api.companies.company_helpers import offers_payroll
from api.companies.entitlement_keys import CapabilityKey
from api.companies.entity_type import is_entity_type
from api.companies.modules.manifest import MODULES, ModuleDefinition, ModuleId, ModuleKind
from api.companies.modules.obligations import load_open_obligations
from api.companies.modules.packages import PACKAGE_CONFIG_KEYS, PACKAGES, PackageDefinition, PackageId, package_for_config_key, package_for_module
from api.companies.modules.resolve import modules_in_dependency_order, require_module
from api.companies.modules.stored_profile import read_stored_profile
from api.companies.profiles import ProfileDefinition, ProfileId, StoredProfile, package_switched_off, resolve_stored_profile

type CapabilityStatus = Literal["active", "off", "needs_plan", "unsupported"]
CAPABILITY_STATUSES: tuple[CapabilityStatus, ...] = get_args(CapabilityStatus.__value__)

# Every reason code, in precedence order: the first one a module has decides its status. A module's own reasons always
# outrank a dependency.
type CapabilityReason = Literal["unsupported_country", "unsupported_legal_form", "needs_plan", "disabled_by_company", "dependency_unavailable"]
CAPABILITY_REASONS: tuple[CapabilityReason, ...] = get_args(CapabilityReason.__value__)

# Whether a package, or a module, is there for the company:
#   - on: switched on, in the plan and offered in the country.
#   - off: switched off (by the profile or the company), or for a module, not offered for the legal form, turned off by
#     the company, or needing a module that is turned off.
#   - winding_down: switched off while obligations are still open (api.companies.modules.obligations): no new work
#     starts, the open work stays reachable until it is settled, then the package is off.
#   - not_in_plan: the paid plan does not include it.
#   - not_in_country: the company's country does not have it.
type AvailabilityStatus = Literal["on", "off", "winding_down", "not_in_plan", "not_in_country"]
AVAILABILITY_STATUSES: tuple[AvailabilityStatus, ...] = get_args(AvailabilityStatus.__value__)

# Why a package is not on, in precedence order: the first decides its availability.
type PackageReason = Literal["unsupported_country", "turned_off_by_company", "off_in_profile", "open_obligations", "needs_plan"]
PACKAGE_REASONS: tuple[PackageReason, ...] = get_args(PackageReason.__value__)


class ProfileRef(TypedDict):
  """The company's profile as the resolver applied it: the stored one, or "Standard (allt på)" when none is stored."""

  id: ProfileId
  # The version whose package defaults applied.
  version: int
  name: str
  name_sv: str
  # stored: companies.profile_id. implicit: none is stored (or the stored id or version is one this code does not
  # know), so Standard applies.
  source: Literal["stored", "implicit"]


type RolloutPartId = Literal["commitments"]


@dataclass(frozen=True, slots=True)
class RolloutPart:
  id: RolloutPartId
  module: ModuleId
  name: str
  name_sv: str


# Parts of a module switched on company by company: a staged rollout by company id, not a plan, a package or a setting
# the company can change. The module stays active (its other doors answer) while the part's doors refuse a company the
# rollout does not name, so the report says so beside the module instead of calling the whole of it active.
ROLLOUT_PARTS: tuple[RolloutPart, ...] = (
  # Avtal och åtaganden: agreements, ställda säkerheter, eventualförpliktelser and the group links, refused with
  # COMMITMENTS_UNAVAILABLE outside BOLAGET_COMPANY_IDS.
  RolloutPart("commitments", "year-end", "Agreements and commitments", "Avtal och åtaganden"),
)

# Why a part is not active: it is switched on company by company and not for this one.
type PartReason = Literal["switched_on_per_company"]
PART_REASONS: tuple[PartReason, ...] = get_args(PartReason.__value__)


class ModulePartCapability(TypedDict):
  id: RolloutPartId
  name: str
  name_sv: str
  # active: on for this company. off: the rollout does not name it.
  status: Literal["active", "off"]
  # Empty when active.
  reasons: list[PartReason]
  # One English sentence a client can show; None when active.
  resolution: str | None


type _OwnReason = Literal["unsupported_country", "unsupported_legal_form", "needs_plan", "disabled_by_company"]

_STATUS_FOR: Mapping[_OwnReason, CapabilityStatus] = {
  "unsupported_country": "unsupported",
  "unsupported_legal_form": "unsupported",
  "needs_plan": "needs_plan",
  "disabled_by_company": "off",
}


class ModuleCapability(TypedDict):
  id: ModuleId
  kind: ModuleKind
  name: str
  name_sv: str
  summary: str
  # The blocks this module needs present (the kernel is implicit).
  depends_on: list[ModuleId]
  status: CapabilityStatus
  # Every reason that applies, in CAPABILITY_REASONS order; empty when active.
  reasons: list[CapabilityReason]
  # One English sentence a client can show; None when active.
  resolution: str | None
  # Its parts switched on company by company (ROLLOUT_PARTS); empty for most modules.
  parts: list[ModulePartCapability]
  # The package the module belongs to; None for platform, agent and byra. Not published by v1 yet.
  package: PackageId | None
  # The module's availability: its package's, narrowed by the module's own gates (country, legal form, company switch,
  # dependency, plan). Not published by v1 yet.
  availability: AvailabilityStatus


class PackageCapability(TypedDict):
  id: PackageId
  name: str
  name_sv: str
  # False for Bokföring: always on.
  switchable: bool
  modules: list[ModuleId]
  availability: AvailabilityStatus
  # Every reason that applies, in PACKAGE_REASONS order; empty when on.
  reasons: list[PackageReason]
  # The open obligations that keep a switched-off package winding down, in PACKAGE_OBLIGATIONS order. Probed only for a
  # package that is switched off; empty for every other package and whenever the obligations were not loaded.
  open_obligations: list[str]


class CompanyCapabilities(TypedDict):
  # companies.jurisdiction; None when no company row is known (then no country gate applies).
  jurisdiction: str | None
  # companies.ledger_currency; None when no company row is known.
  ledger_currency: str | None
  profile: ProfileRef
  # One entry per package, in PACKAGES order.
  packages: list[PackageCapability]
  # One entry per module, in manifest order (kernels first).
  modules: list[ModuleCapability]


@dataclass(frozen=True, slots=True)
class CapabilityInputs:
  """What the resolver needs to know about one company, already loaded."""

  # companies.jurisdiction (ISO 3166-1 alpha-2). None when the company row is not known: no country gate then, because
  # a reader must never hide on a guess.
  jurisdiction: str | None
  # companies.ledger_currency (ISO 4217). Reported, not yet a gate.
  ledger_currency: str | None
  # The stored legal form: company_settings.entity_type, else companies.entity_type.
  entity_type: Any
  # company_settings.pays_salaries.
  pays_salaries: bool | None
  # Capability keys the plan entitles (read_capability_axes).
  entitled: frozenset[str]
  # Capability keys the company has disabled (read_capability_axes).
  disabled: frozenset[str]
  # A self-host fixes a missing paid capability with a connector key, not a plan.
  self_hosted: bool
  # companies.profile_id and profile_version; None is "Standard (allt på)", every package on.
  profile: StoredProfile | None = None
  # The company's own package switches (`package:<id>`): False turns a package off, True on, absent leaves it to the
  # profile. A choice always wins over the profile.
  package_choices: Mapping[PackageId, bool] | None = None
  # The open obligations per package: a switched-off package with any is winding_down instead of off. Loaded only for
  # the packages that are switched off; None means not loaded, and a package without an entry is off.
  open_obligations: Mapping[PackageId, Sequence[str]] | None = None
  # Whether each rollout part is switched on for the company. None means not known, and a part not known reads active.
  rollout_parts: Mapping[RolloutPartId, bool] | None = None


@dataclass(frozen=True, slots=True)
class _LegalFormGate:
  allows: Callable[[CapabilityInputs], bool]
  resolution: str


# Legal-form gates, by module. Only a rule the product already enforces elsewhere belongs here: a new one is a product
# decision about the law, not a detail of this report.
_LEGAL_FORM_GATES: Mapping[ModuleId, _LegalFormGate] = {
  # The rule behind the dashboard's payroll section and the MCP payroll:write blocker.
  "payroll": _LegalFormGate(
    allows=lambda i: offers_payroll(i.entity_type, i.pays_salaries),
    resolution="Payroll is on for every legal person; an enskild firma turns it on by setting pays_salaries in the company tax profile.",
  ),
}


def _in_country(mod: ModuleDefinition, jurisdiction: str | None) -> bool:
  return jurisdiction is None or len(mod.jurisdictions) == 0 or jurisdiction in mod.jurisdictions


def _own_reasons(mod: ModuleDefinition, inputs: CapabilityInputs) -> list[_OwnReason]:
  reasons: list[_OwnReason] = []
  if not _in_country(mod, inputs.jurisdiction):
    reasons.append("unsupported_country")
  gate = _LEGAL_FORM_GATES.get(mod.id)
  if gate is not None and not gate.allows(inputs):
    reasons.append("unsupported_legal_form")
  if mod.capability:
    if mod.capability not in inputs.entitled:
      reasons.append("needs_plan")
    if mod.capability in inputs.disabled:
      reasons.append("disabled_by_company")
  return reasons


# The status a module passes on to the modules that depend on it: set only when the module is absent for the company,
# because its country is not supported or the company turned it off. A plan or legal-form gate limits the module's own
# features, not the code its dependents share: an enskild firma without payroll still records the owner's utlägg, and
# payment files need no bank feed. A package switch does not pass on either: it hides the package's own doors, while a
# dependent in another package keeps the code it shares.
type _Absence = Literal["unsupported", "off"]


def _absence_of(reasons: Sequence[_OwnReason], inherited: _Absence | None) -> _Absence | None:
  if "unsupported_country" in reasons:
    return "unsupported"
  if inherited == "unsupported":
    return "unsupported"
  if "disabled_by_company" in reasons:
    return "off"
  return inherited


@dataclass(frozen=True, slots=True)
class _Blocking:
  name: str
  absence: _Absence


def _resolution_for(mod: ModuleDefinition, reason: CapabilityReason, inputs: CapabilityInputs, blocking: _Blocking | None) -> str:
  match reason:
    case "unsupported_country":
      return f"{mod.name} is available only for companies in {', '.join(mod.jurisdictions)}."
    case "unsupported_legal_form":
      gate = _LEGAL_FORM_GATES.get(mod.id)
      return gate.resolution if gate is not None else f"{mod.name} is not offered for this legal form."
    case "needs_plan":
      if inputs.self_hosted:
        return f"Add a Fortknox connector key (FORTKNOX_CONNECTOR_KEY) or the instance's own credentials for the service to use {mod.name}."
      return f"Upgrade the plan to use {mod.name}."
    case "disabled_by_company":
      return f"{mod.name} is turned off for this company."
    case "dependency_unavailable":
      why = "not available for this company" if blocking is not None and blocking.absence == "unsupported" else "turned off for this company"
      return f"{mod.name} needs {blocking.name if blocking is not None else 'another module'}, which is {why}."


def _parts_for(mod: ModuleDefinition, inputs: CapabilityInputs) -> list[ModulePartCapability]:
  """The rollout parts of one module, as the company has them."""
  parts: list[ModulePartCapability] = []
  for part in ROLLOUT_PARTS:
    if part.module != mod.id:
      continue
    known = (inputs.rollout_parts or {}).get(part.id)
    on = True if known is None else known
    if on:
      resolution = None
    elif inputs.self_hosted:
      resolution = f"{part.name} is switched on company by company: add the company id to FORTKNOX_BOLAGET_COMPANY_IDS on this instance."
    else:
      resolution = (
        f"{part.name} is switched on company by company and is not on for this company: write to {get_branding().support_email} to have it switched on."
      )
    parts.append(
      {
        "id": part.id,
        "name": part.name,
        "name_sv": part.name_sv,
        "status": "active" if on else "off",
        "reasons": [] if on else ["switched_on_per_company"],
        "resolution": resolution,
      }
    )
  return parts


def _resolve_package(pkg: PackageDefinition, inputs: CapabilityInputs, profile: ProfileDefinition) -> PackageCapability:
  """One package's availability. A package exists in the country when any of its modules does (a kernel always does);
  it is switched on by the company's choice, else by the profile's default (Bokföring always); it is in the plan unless
  every module in it needs a capability the plan lacks."""
  reasons: list[PackageReason] = []
  mods = [require_module(m) for m in pkg.modules]
  if not any(m.kind == "kernel" or _in_country(m, inputs.jurisdiction) for m in mods):
    reasons.append("unsupported_country")
  open_obligations: list[str] = []
  switched_off = package_switched_off(pkg, profile, (inputs.package_choices or {}).get(pkg.id))
  if switched_off:
    reasons.append(switched_off)
    open_obligations = list((inputs.open_obligations or {}).get(pkg.id) or [])
    if open_obligations:
      reasons.append("open_obligations")
  if all(m.capability is not None and m.capability not in inputs.entitled for m in mods):
    reasons.append("needs_plan")

  availability: AvailabilityStatus = "on"
  if "unsupported_country" in reasons:
    availability = "not_in_country"
  elif "open_obligations" in reasons:
    availability = "winding_down"
  elif "turned_off_by_company" in reasons or "off_in_profile" in reasons:
    availability = "off"
  elif "needs_plan" in reasons:
    availability = "not_in_plan"

  return {
    "id": pkg.id,
    "name": pkg.name,
    "name_sv": pkg.name_sv,
    "switchable": pkg.switchable,
    "modules": list(pkg.modules),
    "availability": availability,
    "reasons": reasons,
    "open_obligations": open_obligations,
  }


def switched_off_package_ids(capabilities: CompanyCapabilities) -> list[PackageId]:
  """The packages that are switched off (by the company or its profile), winding down or not."""
  return [p["id"] for p in capabilities["packages"] if "turned_off_by_company" in p["reasons"] or "off_in_profile" in p["reasons"]]


def _module_availability(own: Sequence[_OwnReason], blocking: _Absence | None, pkg: PackageCapability | None) -> AvailabilityStatus:
  """A module's availability: the country first (its own, a dependency's, its package's), then its package's switch,
  then the module's own switches (legal form, company, a turned-off dependency), then the plan. A switch outranks the
  plan, so a package the company turned off reads off, not "upgrade to get it"."""
  pkg_availability = pkg["availability"] if pkg is not None else None
  if "unsupported_country" in own or blocking == "unsupported" or pkg_availability == "not_in_country":
    return "not_in_country"
  if pkg_availability == "winding_down":
    return "winding_down"
  if pkg_availability == "off":
    return "off"
  if "unsupported_legal_form" in own or "disabled_by_company" in own or blocking == "off":
    return "off"
  if "needs_plan" in own:
    return "not_in_plan"
  return "on"


def resolve_capabilities(inputs: CapabilityInputs) -> CompanyCapabilities:
  """Every package's and module's availability for one company, from inputs already loaded. Pure."""
  profile = resolve_stored_profile(inputs.profile)
  packages = [_resolve_package(p, inputs, profile.definition) for p in PACKAGES]
  package_by_id = {p["id"]: p for p in packages}
  absence: dict[str, _Absence | None] = {}
  by_id: dict[str, ModuleCapability] = {}

  for mod in modules_in_dependency_order():
    package_id = package_for_module(mod.id)
    pkg = package_by_id[package_id] if package_id else None
    if mod.kind == "kernel":
      absence[mod.id] = None
      by_id[mod.id] = {
        "id": mod.id,
        "kind": mod.kind,
        "name": mod.name,
        "name_sv": mod.name_sv,
        "summary": mod.summary,
        "depends_on": list(mod.depends_on),
        "status": "active",
        "reasons": [],
        "resolution": None,
        "parts": _parts_for(mod, inputs),
        "package": package_id,
        "availability": "on",
      }
      continue

    # Dependencies come first in this order, so their absence is known. The most severe absent dependency is the one
    # the resolution names.
    blocking: _Blocking | None = None
    for dep_id in mod.depends_on:
      dep_absence = absence.get(dep_id)
      if dep_absence and (blocking is None or (dep_absence == "unsupported" and blocking.absence == "off")):
        blocking = _Blocking(require_module(dep_id).name, dep_absence)

    own = _own_reasons(mod, inputs)
    reasons: list[CapabilityReason] = [*own, "dependency_unavailable"] if blocking else list(own)
    status: CapabilityStatus = _STATUS_FOR[own[0]] if own else (blocking.absence if blocking else "active")
    absence[mod.id] = _absence_of(own, blocking.absence if blocking else None)
    by_id[mod.id] = {
      "id": mod.id,
      "kind": mod.kind,
      "name": mod.name,
      "name_sv": mod.name_sv,
      "summary": mod.summary,
      "depends_on": list(mod.depends_on),
      "status": status,
      "reasons": reasons,
      "resolution": _resolution_for(mod, reasons[0], inputs, blocking) if reasons else None,
      "parts": _parts_for(mod, inputs),
      "package": package_id,
      "availability": _module_availability(own, blocking.absence if blocking else None, pkg),
    }

  return {
    "jurisdiction": inputs.jurisdiction,
    "ledger_currency": inputs.ledger_currency,
    "profile": {
      "id": profile.definition.id,
      "version": profile.definition.version,
      "name": profile.definition.name,
      "name_sv": profile.definition.name_sv,
      "source": profile.source,
    },
    "packages": packages,
    "modules": [by_id[m.id] for m in MODULES],
  }


class CapabilityDigestPart(TypedDict):
  id: RolloutPartId
  status: Literal["active", "off"]
  reasons: list[PartReason]


class CapabilityDigestEntry(TypedDict):
  """A module as the briefing digest lists it; `parts` only when one of its rollout parts is not active."""

  id: ModuleId
  status: CapabilityStatus
  reasons: list[CapabilityReason]
  parts: NotRequired[list[CapabilityDigestPart]]


def capability_digest(capabilities: CompanyCapabilities) -> list[CapabilityDigestEntry]:
  """The compact form for the agent briefing: only the modules that are not active, as id, status and reasons, and an
  active module whose rollout part is not active, with that part. A company with everything on costs an empty list."""
  digest: list[CapabilityDigestEntry] = []
  for m in capabilities["modules"]:
    off_parts: list[CapabilityDigestPart] = [{"id": p["id"], "status": p["status"], "reasons": p["reasons"]} for p in m["parts"] if p["status"] != "active"]
    if m["status"] == "active" and not off_parts:
      continue
    entry: CapabilityDigestEntry = {"id": m["id"], "status": m["status"], "reasons": m["reasons"]}
    if off_parts:
      entry["parts"] = off_parts
    digest.append(entry)
  return digest


class PublishedModuleCapability(TypedDict):
  """One module as GET /api/v1/companies/{companyId}/capabilities publishes it."""

  id: ModuleId
  kind: ModuleKind
  name: str
  name_sv: str
  summary: str
  depends_on: list[ModuleId]
  status: CapabilityStatus
  reasons: list[CapabilityReason]
  resolution: str | None
  parts: list[ModulePartCapability]


class PublishedCapabilities(TypedDict):
  jurisdiction: str | None
  ledger_currency: str | None
  # Added with profiles: the profile behind which packages the company's menus and tool list show.
  profile: ProfileRef
  modules: list[PublishedModuleCapability]


def published_capabilities(capabilities: CompanyCapabilities) -> PublishedCapabilities:
  """The report v1 publishes: the module statuses, reasons and resolutions it has always served, field for field, plus
  the company's profile (an additive field). Packages and availability stay internal: a module in a package the profile
  leaves off is hidden from menus and tools/list but still works when called, so its status stays what its gates say."""
  return {
    "jurisdiction": capabilities["jurisdiction"],
    "ledger_currency": capabilities["ledger_currency"],
    "profile": {**capabilities["profile"]},
    "modules": [
      {
        "id": m["id"],
        "kind": m["kind"],
        "name": m["name"],
        "name_sv": m["name_sv"],
        "summary": m["summary"],
        "depends_on": m["depends_on"],
        "status": m["status"],
        "reasons": m["reasons"],
        "resolution": m["resolution"],
        "parts": m["parts"],
      }
      for m in capabilities["modules"]
    ],
  }


class CapabilitySurface(TypedDict):
  """What a menu or a tool list reads off the resolved capabilities: plain data, small enough to hand to a client."""

  # Modules whose doors no surface shows: their package is switched off or not in the company's country, or the module
  # itself is not in the country. A winding_down package stays (its open work must be reachable), and so does a package
  # outside the plan (the paywall answers at the door with how to get it).
  hidden: list[ModuleId]
  # Modules the company's legal form does not offer: payroll for an enskild firma that has not said it pays salaries
  # (#782). The menu hides these; MCP lists their tools and refuses the writes at the call.
  notForLegalForm: list[ModuleId]


def capability_surface(capabilities: CompanyCapabilities) -> CapabilitySurface:
  """The surface view of the resolved capabilities."""
  package_availability = {p["id"]: p["availability"] for p in capabilities["packages"]}
  hidden: list[ModuleId] = []
  for m in capabilities["modules"]:
    pkg = package_availability.get(m["package"]) if m["package"] else None
    if pkg in ("off", "not_in_country") or m["availability"] == "not_in_country":
      hidden.append(m["id"])
  return {
    "hidden": hidden,
    "notForLegalForm": [m["id"] for m in capabilities["modules"] if "unsupported_legal_form" in m["reasons"]],
  }


# The capability keys that gate a module: the only keys the loader asks about.
MODULE_CAPABILITY_KEYS: tuple[CapabilityKey, ...] = tuple(dict.fromkeys(m.capability for m in MODULES if m.capability))

_CAPABILITY_KEY_VALUES: frozenset[str] = frozenset(get_args(CapabilityKey.__value__))


def _package_choices_from(disabled_config_keys: Iterable[str], enabled_config_keys: Iterable[str] = ()) -> dict[PackageId, bool]:
  """Package choices from the company_capability_config keys: a package key turned off is False, one turned on is True
  (it wins over a profile that leaves the package off). Any other key is ignored here."""
  choices: dict[PackageId, bool] = {}
  for key in enabled_config_keys:
    package_id = package_for_config_key(key)
    if package_id:
      choices[package_id] = True
  for key in disabled_config_keys:
    package_id = package_for_config_key(key)
    if package_id:
      choices[package_id] = False
  return choices


@dataclass(frozen=True, slots=True)
class CompanyRow:
  """The company fields capability_inputs_from_entitlements reads."""

  jurisdiction: str | None
  entity_type: Any
  pays_salaries: bool | None
  ledger_currency: str | None = None
  # companies.profile_id; None is Standard.
  profile_id: str | None = None
  # companies.profile_version.
  profile_version: int | None = None


@dataclass(frozen=True, slots=True)
class EntitlementsRead:
  """What getCompanyEntitlements answers, as far as the resolver reads it."""

  capabilities: Sequence[str]
  entitled_capabilities: Sequence[str] | None = None
  disabled_config_keys: Sequence[str] | None = None
  enabled_config_keys: Sequence[str] | None = None


def capability_inputs_from_entitlements(company: CompanyRow, entitlements: EntitlementsRead) -> CapabilityInputs:
  """The resolver's inputs from what the dashboard layout and the assistant's UI map already read: the company rows and
  getCompanyEntitlements (whose config read carries the package switches too). Same rules as
  load_company_capabilities, no read of its own."""
  entitled = entitlements.entitled_capabilities if entitlements.entitled_capabilities is not None else entitlements.capabilities
  disabled_config_keys = entitlements.disabled_config_keys or []
  return CapabilityInputs(
    jurisdiction=company.jurisdiction,
    ledger_currency=company.ledger_currency,
    entity_type=company.entity_type,
    pays_salaries=company.pays_salaries,
    entitled=frozenset(k for k in entitled if k in _CAPABILITY_KEY_VALUES),
    disabled=frozenset(k for k in disabled_config_keys if k in _CAPABILITY_KEY_VALUES),
    self_hosted=is_self_hosted(),
    profile=StoredProfile(id=company.profile_id, version=company.profile_version),
    package_choices=_package_choices_from(disabled_config_keys, entitlements.enabled_config_keys or []),
  )


def capability_surface_without_company(entity_type: Any) -> CapabilitySurface:
  """The surface for a dashboard without an active company (the byrå cockpit, a stale company cookie): no country, plan
  or switch to read, only the placeholder legal form the layout renders the menu with."""
  return capability_surface(
    resolve_capabilities(
      capability_inputs_from_entitlements(CompanyRow(jurisdiction=None, entity_type=entity_type, pays_salaries=None), EntitlementsRead(capabilities=[]))
    )
  )


# Loads the open obligations of the given packages.
type ObligationsLoader = Callable[[list[PackageId]], Awaitable[Mapping[PackageId, Sequence[str]]]]


class CapabilityLoadError(RuntimeError):
  """A read the report depends on failed: the report would otherwise state a reason that is not true."""


async def load_company_capabilities(
  session: AsyncSession,
  company_id: UUID | str,
  *,
  obligations: bool = True,
  load_obligations: ObligationsLoader | None = None,
) -> CompanyCapabilities | None:
  """Load one company's inputs and resolve them: the company row, its stored profile, its settings row, the grants and
  the capability config (capability keys and package switches in one query), then the open obligations of any package
  that is switched off. None when the company row does not exist. A failed read raises: the report would otherwise
  state a reason that is not true.

  `obligations` (default True) probes the open obligations of the packages that are switched off, so a package with
  open work resolves to winding_down instead of off; a company with every package on reads nothing more.
  `load_obligations` is where they come from, for a caller that shares one probe per request between readers."""
  try:
    async with session.begin_nested():
      company = (
        await session.execute(
          text("SELECT jurisdiction, ledger_currency, entity_type::text AS entity_type FROM companies WHERE id = CAST(:c AS uuid)"),
          {"c": str(company_id)},
        )
      ).first()
  except Exception as e:
    raise CapabilityLoadError(f"Failed to load company: {e}") from e
  try:
    async with session.begin_nested():
      settings_row = (
        await session.execute(
          text("SELECT entity_type::text AS entity_type, pays_salaries FROM company_settings WHERE company_id = CAST(:c AS uuid)"),
          {"c": str(company_id)},
        )
      ).first()
  except Exception as e:
    raise CapabilityLoadError(f"Failed to load company settings: {e}") from e
  axes = await read_capability_axes(session, company_id, list(MODULE_CAPABILITY_KEYS), config_keys=list(PACKAGE_CONFIG_KEYS))
  profile = await read_stored_profile(session, company_id)
  if company is None:
    return None

  settings_entity_type = settings_row.entity_type if settings_row is not None else None
  inputs = CapabilityInputs(
    jurisdiction=company.jurisdiction,
    ledger_currency=company.ledger_currency,
    # Same resolution as the dashboard layout: settings first, the canonical row when missing.
    entity_type=settings_entity_type if is_entity_type(settings_entity_type) else company.entity_type,
    pays_salaries=settings_row.pays_salaries if settings_row is not None else None,
    entitled=axes.entitled,
    disabled=axes.disabled,
    self_hosted=is_self_hosted(),
    profile=profile,
    package_choices=_package_choices_from(axes.disabled_config_keys, axes.enabled_config_keys),
    rollout_parts={"commitments": commitments_switch.commitments_enabled_for(str(company_id))},
  )
  resolved = resolve_capabilities(inputs)
  if not obligations:
    return resolved
  return await with_open_obligations(session, company_id, inputs, resolved, load_obligations)


async def with_open_obligations(
  session: AsyncSession,
  company_id: UUID | str,
  inputs: CapabilityInputs,
  resolved: CompanyCapabilities,
  load_obligations: ObligationsLoader | None = None,
) -> CompanyCapabilities:
  """Resolve again with the open obligations of the packages `resolved` has switched off, so those with open work read
  winding_down. Returns `resolved` itself, without a read, when no package is switched off."""
  off = switched_off_package_ids(resolved)
  if not off:
    return resolved
  if load_obligations is not None:
    open_obligations: Mapping[PackageId, Sequence[str]] = await load_obligations(off)
  else:
    open_obligations = await load_open_obligations(session, company_id, off)
  return resolve_capabilities(replace(inputs, open_obligations=open_obligations))
