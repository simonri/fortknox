"""A locked version's iXBRL input with what is recorded after the lock put on top: the signatures, the årsstämma and the
revisorspåteckning (src/lib/bokslut/arsredovisning/version-ixbrl.ts). Shared by the download and the submission so both produce the
same document. The input is api.closing.service.build_ixbrl_input's, as the version's JSON holds it."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report import repository
from api.annual_report.datering import arsredovisning_datering
from api.annual_report.ixbrl.input_warnings import without_agm_warnings, without_signature_warnings
from api.annual_report.ixbrl.revisorspateckning import build_revisorspateckning, split_name, split_roster, version_pateckning_facts
from api.annual_report.narrative_service import get_agm_decision
from api.annual_report.profile_service import get_annual_report_profile
from api.annual_report.signature_pages import signature_date
from api.annual_report.version_service import get_annual_report_version
from api.closing.rows import column_values
from api.common.dates import today_iso_stockholm

# The version states in which every required signature has been given.
_FULLY_SIGNED_STATUSES = frozenset({"signed", "filed", "registered"})
_SIGNATURE_COLUMNS = ("signer_name", "role", "signed_at", "pateckning_opinion", "pateckning_firm_name")
_VD = re.compile(r"verkställande direktör|\Avd\Z", re.IGNORECASE)

type IxbrlInput = dict[str, Any]
type VersionSignatureRow = Mapping[str, Any]
"""A version-bound signer slot: signer_name, role, signed_at, and on a signed revisor slot the pateckning_opinion and
pateckning_firm_name frozen on it."""


def overlay_version_signatures(ixbrl: IxbrlInput, rows: Sequence[VersionSignatureRow], *, complete: bool) -> None:
  """Put a locked version's signatures into its frozen input. They are stored apart from the content snapshot because they are given
  after the version is locked. `complete`: every required signature is in, so the "not signed yet" warnings frozen at the lock no
  longer apply."""
  # The revisor's slots carry the revisorspåteckning, not a board signature (ABL 9 kap. 28 §): overlay_revisorspateckning reads
  # them instead.
  signers = []
  for row in split_roster(rows)[0]:
    first_name, last_name = split_name(row["signer_name"])
    signers.append({"first_name": first_name, "last_name": last_name, "role": row["role"], "signed_date": signature_date(row["signed_at"])})
  ixbrl["underskrifter"] |= {
    "signers": signers,
    "har_vd": any(_VD.search(signer["role"] or "") for signer in signers),
    "dateringsdatum": arsredovisning_datering([signer["signed_date"] for signer in signers]),
  }
  if complete:
    ixbrl["warnings"] = without_signature_warnings(ixbrl["warnings"])


async def overlay_revisorspateckning(
  session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, ixbrl: IxbrlInput, rows: Sequence[VersionSignatureRow]
) -> None:
  """The revisorspåteckning is given after the board signed, so the version did not freeze it at lock time: the version's revisor
  slots are put on top, with the opinion and revisionsbolag frozen on them when the påteckning was given (version_pateckning_facts;
  the profile only while a revisor slot is pending). Whether a revisionsberättelse is required is read from the profile: it renders
  nothing without a revisor slot, but a required one with no slot then fails preflight instead of filing without one."""
  profile = await get_annual_report_profile(session, company_id, fiscal_period_id)
  facts = version_pateckning_facts(rows, profile)
  pateckning = build_revisorspateckning(
    split_roster(rows)[1],
    {
      "auditor_report_required": profile["auditor_report_required"],
      "auditor_firm_name": facts.firm_name if facts else None,
      "auditor_opinion": facts.opinion if facts else None,
    },
  )
  ixbrl["revisorspateckning"] = asdict(pateckning) if pateckning else None


async def overlay_faststallelseintyg(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, ixbrl: IxbrlInput, today_iso: str | None = None) -> None:
  """The fastställelseintyg is not part of the signed content: the årsstämma adopts the statements after the board has signed. A
  version froze the intyg as it stood at lock time, so the AGM recorded since then is put on top, and the intyg is dated today (TA
  §4.4.1: Bolagsverket replaces the date when the intyg is signed; a lock-time date would precede the AGM, kontrollkod 1165)."""
  intyg = ixbrl["faststallelseintyg"]
  agm = await get_agm_decision(session, company_id, fiscal_period_id)
  if agm and agm["agm_date"]:
    intyg["arsstamma_datum"] = agm["agm_date"]
  if agm and agm["agm_disposition_outcome"]:
    intyg["resultatdisposition_outcome"] = agm["agm_disposition_outcome"]
    intyg["resultatdisposition_decision"] = agm["agm_disposition_decision"]
  intyg["genererat_datum"] = today_iso or today_iso_stockholm()
  ixbrl["warnings"] = without_agm_warnings(
    ixbrl["warnings"], date=intyg["arsstamma_datum"] is not None, decision=intyg["resultatdisposition_outcome"] is not None
  )


async def get_version_ixbrl_input(session: AsyncSession, company_id: UUID, fiscal_period_id: UUID, version_id: UUID) -> IxbrlInput | None:
  """A version's frozen input with what is recorded after the lock put on top, None for a version that is missing or has none."""
  version = await get_annual_report_version(session, company_id, fiscal_period_id, version_id)
  if version is None or not version.ixbrl_data:
    return None
  ixbrl = version.ixbrl_data
  rows = [column_values(row, _SIGNATURE_COLUMNS) for row in await repository.version_signatures(session, company_id, fiscal_period_id, version_id)]
  if rows:
    overlay_version_signatures(ixbrl, rows, complete=version.summary["status"] in _FULLY_SIGNED_STATUSES)
  await overlay_faststallelseintyg(session, company_id, fiscal_period_id, ixbrl)
  await overlay_revisorspateckning(session, company_id, fiscal_period_id, ixbrl, rows)
  return ixbrl
