"""Which packages are fully off for a company: switched off (by the company or its profile,
api.companies.profiles.package_switched_off, the rule the resolver and the start gate apply) with nothing open
(api.companies.modules.obligations) (port of src/lib/modules/packages-off.ts). A switched-off package that still has
open work is winding down and is NOT in the set: its obligations must keep being settled, so whatever serves them keeps
running. For background work that skips a package's passes, such as the bank ingest matchers (Accounted's
lib/transactions/ingest-package-gate.ts).

Only the switch decides, never the plan or the country: those answer at the door (decision
2026-10-16-readers-hide-by-package-only).

Cheap for the common case: two reads (the package config rows of the packages asked about, and the stored profile),
then the obligation probes of the packages that are switched off, and only those. A company with every package on,
which is every company without a profile or a switch, reads two rows and nothing more.

Errs towards running: None when the switch read fails, so the caller runs everything as before (losing a company's
"on" over a profile's "off" would skip work it asked for). A failed profile read is Standard, every package on
(read_stored_profile), and a failed obligation probe counts as open, so neither can put a package in the set that
should not be there.
"""

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.companies.modules.obligations import probe_package_obligations
from api.companies.modules.packages import PackageId, get_package, package_config_key, package_for_config_key
from api.companies.modules.stored_profile import read_stored_profile
from api.companies.profiles import SwitchablePackageId, package_switched_off, resolve_stored_profile

log = create_logger("modules/packages-off")


async def read_packages_off(
  session: AsyncSession, company_id: UUID | str, package_ids: Sequence[PackageId], *, today: str | None = None
) -> frozenset[PackageId] | None:
  """The packages among `package_ids` that are switched off with no open obligation, or None when the switch could not
  be read. Bokföring and ids that are not packages are never off."""
  switchable: list[SwitchablePackageId] = []
  for package_id in dict.fromkeys(package_ids):
    pkg = get_package(package_id)
    if pkg is not None and pkg.switchable:
      switchable.append(package_id)  # type: ignore[arg-type]
  if not switchable:
    return frozenset()
  try:
    async with session.begin_nested():
      rows = (
        await session.execute(
          text("SELECT capability_key, enabled FROM company_capability_config WHERE company_id = CAST(:c AS uuid) AND capability_key IN :keys").bindparams(
            bindparam("keys", expanding=True)
          ),
          {"c": str(company_id), "keys": [package_config_key(p) for p in switchable]},
        )
      ).all()
    stored = await read_stored_profile(session, company_id)

    choices: dict[PackageId, bool] = {}
    for row in rows:
      choice_id = package_for_config_key(row.capability_key)
      if choice_id and isinstance(row.enabled, bool):
        choices[choice_id] = row.enabled
    profile = resolve_stored_profile(stored).definition
    switched_off = [p for p in switchable if package_switched_off(get_package(p), profile, choices.get(p)) is not None]  # type: ignore[arg-type]
    if not switched_off:
      return frozenset()

    off: list[PackageId] = []
    for package_id in switched_off:
      if not await probe_package_obligations(session, company_id, package_id, today=today):
        off.append(package_id)
    return frozenset(off)
  except Exception as e:
    log.warn("package switch read failed: nothing counted as off", {"companyId": str(company_id), "error": str(e)})
    return None
