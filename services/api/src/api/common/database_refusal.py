"""Refusals the database raises as plain text; port of src/lib/errors/database-refusal.ts and
document-period-lock-refusal.ts (platform.api.10, ported early by platform.delta.04).

RAISE EXCEPTION with no code of ours: the period-lock triggers (migration 017: a verifikat, and a document on one),
the company lock date, the locked period's tax adjustment and tax depreciation election triggers, and the posting
functions' own lock checks. Every one of them is a lock. Triggers are never edited, so their sentences are read here,
once, for every door. Application code throws a code instead (coded_refusal, user_facing): a sentence is never how
the app tells a door what failed.
"""

from dataclasses import dataclass
from typing import Literal

from api.common.js_regex import js_re

# enforce_period_lock_documents' own words (migration 017): a document attached to a verifikat in a locked or closed
# fiscal period.
DOCUMENT_PERIOD_LOCK_REFUSAL = js_re(r"Cannot attach documents to entries in a locked\/closed fiscal period", "i")

# The registry code a lock refusal answers with.
type DatabaseRefusalCode = Literal["DOC_UPLOAD_PERIOD_LOCKED", "PERIOD_LOCKED"]


@dataclass(frozen=True, slots=True)
class DatabaseRefusal:
  code: DatabaseRefusalCode
  # The company lock date (the TS `lockDate: true`), not a locked or closed period.
  lock_date: bool = False


_DATABASE_REFUSALS = [
  # First: the generic pattern below matches the document trigger's text too. A document refused on a locked year was
  # a 500 on v1 upload and three different sentences elsewhere; every door now answers this one code.
  (DOCUMENT_PERIOD_LOCK_REFUSAL, DatabaseRefusal("DOC_UPLOAD_PERIOD_LOCKED")),
  (js_re(r"locked\/closed fiscal period", "i"), DatabaseRefusal("PERIOD_LOCKED")),
  (js_re(r"Bokföringen är låst"), DatabaseRefusal("PERIOD_LOCKED", lock_date=True)),
  (js_re(r"Fiscal period is locked for tax (adjustments|depreciation elections)", "i"), DatabaseRefusal("PERIOD_LOCKED")),
  # The posting functions check the lock themselves before they commit, in their own words, mostly under 23514:
  # "Cannot <act> in a locked or closed fiscal period" and "Bookkeeping is locked through <date>". Case-sensitive:
  # the functions' own words.
  (js_re(r"in a locked or closed fiscal period"), DatabaseRefusal("PERIOD_LOCKED")),
  (js_re(r"Bookkeeping is locked through"), DatabaseRefusal("PERIOD_LOCKED", lock_date=True)),
]


def database_refusal(message: str) -> DatabaseRefusal | None:
  """The lock a database message refuses a write behind, or None when it is no lock refusal."""
  for pattern, refusal in _DATABASE_REFUSALS:
    if pattern.search(message):
      return refusal
  return None
