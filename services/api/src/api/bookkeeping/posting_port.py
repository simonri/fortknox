"""The posting port's event helpers (src/lib/posting, src/lib/links, src/lib/core/bookkeeping/year-end-business-events.ts).

Stubs (PLAN 4.10): bookkeeping.api.17/.18 port the posting port. Needed by ledger.delta.01's currency revaluation and
bookkeeping.delta.22's transaction entries, whose business-event builders call these. With POSTING_EVENTS off (the
default, and the only mode Fortknox runs until the port lands) the port hands the engine its input unchanged and never
builds an event, so both post through the engine directly and these are reached only by a builder called on its own.
"""

from typing import Any

from api.common.port_stub import PortStub


def link_basis_columns(basis: str) -> dict[str, Any]:
  """linkBasisColumns: the request's link basis (src/lib/links/stamp.ts)."""
  raise PortStub("src/lib/links/stamp.ts:linkBasisColumns")


def posting_evidence(link_basis: dict[str, Any]) -> dict[str, Any]:
  """postingEvidence: the event's evidence from a link basis (src/lib/core/bookkeeping/year-end-business-events.ts)."""
  raise PortStub("src/lib/core/bookkeeping/year-end-business-events.ts:postingEvidence")


def mapping_version(source: str, rubric_version: str | None = None) -> str:
  """mappingVersion: which rule source produced a posting's lines, and in which version (src/lib/posting/mapping-version.ts)."""
  raise PortStub("src/lib/posting/mapping-version.ts:mappingVersion")


def year_end_storno_business_event(*, fiscal_period_id: str, occurred_on: str, link_basis: dict[str, Any]) -> dict[str, Any]:
  """yearEndStornoBusinessEvent (src/lib/core/bookkeeping/year-end-business-events.ts)."""
  raise PortStub("src/lib/core/bookkeeping/year-end-business-events.ts:yearEndStornoBusinessEvent")
