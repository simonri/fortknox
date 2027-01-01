"""The published legal documents: the one place their dates and versions live (port of src/lib/legal/documents.ts; the
web's copy is apps/web/src/lib/legal/documents.ts, which also names the provider the pages print).

The pages render `updated_at`; the acceptance flow records `acceptance_version`. They are separate on purpose: a typo
fix or a newly listed field moves `updated_at` only, while a change the customer has to agree to again (new rights for
us, new obligations for them) moves `acceptance_version`, and that is what puts the re-acceptance prompt in front of
existing users.

The privacy policy is information, not a contract, so it carries no acceptance version: it is linked from the
acceptance prompt, never agreed to.
"""

from dataclasses import dataclass
from typing import Literal

type LegalDocumentKey = Literal["terms", "privacy", "dpa", "subprocessors"]


@dataclass(frozen=True, slots=True)
class LegalDocument:
  key: LegalDocumentKey
  path: str
  # Shown on the page as "Senast uppdaterad". ISO date.
  updated_at: str
  # The version a user accepts: the ISO date of the last change that needs re-acceptance. None when never accepted.
  acceptance_version: str | None
  # Earlier wordings that still bind the customers who agreed to them, each at its own public path.
  previous_version_paths: tuple[str, ...] = ()


LEGAL_DOCUMENTS: dict[LegalDocumentKey, LegalDocument] = {
  # Terms v2. It binds the customers who sign up from acceptance_version (its 13.4; the signup records it in
  # legal_acceptances). Customers who signed up before stay on the previous wording until a notice under 13.1 moves
  # them. Both dates are the day it went live.
  "terms": LegalDocument("terms", "/terms", "2026-11-04", "2026-11-04", ("/terms/2026-10-22",)),
  "privacy": LegalDocument("privacy", "/privacy", "2026-11-23", None),
  # Point 13 matches terms v2 8.3 (18 months of export, then sealed and released on written request). The acceptance
  # version stays: the customer still reaches the records for the whole archiving period, so nothing is taken away.
  "dpa": LegalDocument("dpa", "/dpa", "2026-11-04", "2026-10-21"),
  # Part of the DPA (its point 6), kept on its own page so it can change without a new DPA version: a new sub-processor
  # is announced 30 days ahead instead of re-accepted.
  "subprocessors": LegalDocument("subprocessors", "/subprocessors", "2026-11-04", None),
}

# Every legal page path, earlier versions included; the session gate serves these without a session.
LEGAL_PATHS: tuple[str, ...] = tuple(path for d in LEGAL_DOCUMENTS.values() for path in (d.path, *d.previous_version_paths))

# The documents a user must have accepted, each with its current version, in the order the prompt lists them.
ACCEPTED_VERSIONS: dict[LegalDocumentKey, str] = {d.key: d.acceptance_version for d in LEGAL_DOCUMENTS.values() if d.acceptance_version is not None}
ACCEPTED_DOCUMENTS: tuple[LegalDocumentKey, ...] = tuple(ACCEPTED_VERSIONS)
