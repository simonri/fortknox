"""Ingest skips the passes of a package a company has switched off with nothing open (port of
src/lib/transactions/ingest-package-gate.ts).

Behind FORTKNOX_INGEST_PACKAGE_GATING (Accounted's INGEST_PACKAGE_GATING), off by default: then nothing is read and every
matcher runs for every company. A package that is winding down (something still open) keeps every matcher, and an unreadable
switch skips nothing.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.switches._env import process_env
from api.common.zod import js_trim
from api.companies.modules import packages_off
from api.companies.modules.manifest import ModuleId
from api.companies.modules.packages import PackageId, package_for_module
from api.transactions.ingest_matcher import IngestMatcher


def ingest_package_gating_enabled() -> bool:
  """Read per batch, from the settings. Off unless `true` or `1`."""
  return js_trim(process_env(None).get("INGEST_PACKAGE_GATING") or "").lower() in ("true", "1")


@dataclass(frozen=True, slots=True)
class IngestPackageGate:
  off: frozenset[PackageId]
  """The packages this batch skips: switched off with nothing open. Empty runs everything."""

  def skips(self, module_id: ModuleId) -> bool:
    """Whether the matchers and pools a module owns are skipped."""
    package = package_for_module(module_id)
    return package is not None and package in self.off


RUN_EVERY_MATCHER = IngestPackageGate(frozenset())
"""Skips nothing: the flag is off, the switch was unreadable, or every package is on."""


async def read_ingest_package_gate(session: AsyncSession, company_id: UUID | str, matchers: Sequence[IngestMatcher]) -> IngestPackageGate:
  """One read per batch: which of the packages that own a matcher are off for the company. Never raises."""
  packages = [package for package in dict.fromkeys(package_for_module(m.module) for m in matchers) if package is not None]
  off = await packages_off.read_packages_off(session, company_id, packages)
  return IngestPackageGate(off) if off else RUN_EVERY_MATCHER


def gate_ingest_matchers(matchers: Sequence[IngestMatcher], gate: IngestPackageGate) -> Sequence[IngestMatcher]:
  """The matchers a batch runs: every one whose module the gate does not skip, in their order."""
  return [m for m in matchers if not gate.skips(m.module)] if gate.off else matchers
