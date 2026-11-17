"""Read a source-system voucher reference out of an underlag filename (port of
src/lib/documents/filename-voucher-ref.ts, ported early by documents.api.01).

Systems that export receipts alongside a SIE file name each file after the verifikat it belongs to: SpeedLedger
writes `A31_<internal-uuid>.pdf`, Fortnox `V123.pdf`, others `2024-A-31 kvitto.pdf`. That prefix is a deterministic
pointer into the ledger, which is why underlag import does not need to read the document at all.

Design rule: an unrecognised name returns None. A wrong parse attaches räkenskapsinformation to the wrong verifikat,
and that cannot be undone (BFL 7 kap), so the cost of guessing is far higher than the cost of asking.

The patterns are the TS sources run through js_re (ASCII \\d as in JS, case-insensitive as the 'i' flag).
"""

from dataclasses import dataclass
from typing import Literal

from api.common.js_regex import js_re

# `A31`, `A31_uuid`, `A-31 kvitto`, `2024_A31`, `ver A31` | `31`, `31_kvitto`: a number with no series at all.
type VoucherRefPattern = Literal["series_number", "number_only"]


@dataclass(frozen=True, slots=True)
class ParsedFileNameRef:
  # None when the filename carried a number but no series.
  series: str | None
  number: int
  pattern: VoucherRefPattern
  # Whether this parse may be pre-selected in a bulk plan. Never for series-less parses, refs on the collision list
  # (`A4.pdf` is far more often a scanner's paper size) or three-letter series (`IMG_0031.jpg`).
  auto_selectable: bool

  def to_dict(self) -> dict[str, object]:
    return {"series": self.series, "number": self.number, "pattern": self.pattern, "autoSelectable": self.auto_selectable}


# Optional noise ahead of the reference: a year folder prefix and the words some exporters prepend. `(?:19|20)\d{2}`
# rather than any 4 digits, so a voucher number is never eaten as a year.
_YEAR_NOISE = "(?:(?:19|20)\\d{2}[-_. ]+)?"
# The lookahead is load-bearing: without it `Verifikation 31` matches `ver` + `ifikat`, leaving `ion` for the series
# group to swallow as series `ION`.
_VER_NOISE = "(?:ver(?:ifikation|ifikat)?(?![A-Za-zÅÄÖåäö])[-_. ]*)?"

# `A31`, `A-31`, `A_31`, `A 31`, optionally followed by `_`/`-`/space + anything.
_SERIES_NUMBER_RE = js_re(f"^{_YEAR_NOISE}{_VER_NOISE}([A-Za-zÅÄÖåäö]{{1,3}})[-_. ]?(\\d{{1,7}})(?:[-_. ].*)?$", "i")

# `31`, `31_kvitto`, `Verifikat 31`. The `ver` prefix is allowed here but the year prefix is NOT.
_NUMBER_ONLY_RE = js_re(f"^{_VER_NOISE}(\\d{{1,6}})(?:[-_. ].*)?$", "i")

# A date-named file, never a voucher number: 20240131, 2024-01-31 (unpadded, two-digit years, any of `-_. /`), and
# day-first or US order.
_DATE_PREFIX_RE = js_re("^(?:(?:19|20)\\d{6}|(?:19|20)?\\d{2}[-_. /]\\d{1,2}[-_. /]\\d{1,2}|\\d{1,2}[-_. /]\\d{1,2}[-_. /](?:19|20)\\d{2})(?!\\d)")

# `ver` is a prefix word, never a series.
_NOT_A_SERIES = frozenset({"VER"})

# Refs that are, in the wild, far more often document names than voucher references: paper sizes, Skatteverket
# blanketter, quarters. Demoted, not refused: a genuine A4 costs one click.
_COLLISION_REFS = frozenset(
  {
    *(f"A{n}" for n in range(7)),
    *(f"K{n}" for n in range(2, 14)),
    *(f"N{n}" for n in range(1, 10)),
    "T1",
    "T2",
    *(f"Q{n}" for n in range(1, 5)),
  }
)

# Real SIE series are 1-2 characters; three letters is IMG/DSC/DOC/SCN.
_MAX_AUTO_SERIES_LENGTH = 2

_YEAR_LIKE_RE = js_re("^(?:19|20)\\d{2}$")
_EXTENSION_RE = js_re("\\.[A-Za-z0-9]{1,5}$")


def _base_name(file_name: str) -> str:
  """Trim only. Directory components are NOT stripped: the manual-reference box feeds arbitrary user text through
  this same parser, where splitting on `/` would turn the typed date `2024/01/31` into voucher 31. An upload's
  multipart filename is reduced to a basename before it reaches here (upload_file_name)."""
  from api.common.zod import js_trim

  return js_trim(file_name)


def _strip_extension(name: str) -> str:
  """Drop the extension, but only a real-looking one (`.pdf`, `.jpeg`)."""
  return _EXTENSION_RE.sub("", name, count=1)


def parse_voucher_ref_from_file_name(file_name: str) -> ParsedFileNameRef | None:
  stem = _strip_extension(_base_name(file_name))
  if not stem:
    return None

  # A file named after its date is the single most common false positive: refuse the whole name.
  if _DATE_PREFIX_RE.search(stem):
    return None

  series_match = _SERIES_NUMBER_RE.match(stem)
  if series_match:
    series = series_match.group(1).upper()
    number = int(series_match.group(2))
    if series not in _NOT_A_SERIES and number > 0:
      # The check runs on the NORMALIZED ref: a scanner's `A0004.pdf` parses to number 4 and is caught by A4.
      auto_selectable = len(series) <= _MAX_AUTO_SERIES_LENGTH and f"{series}{number}" not in _COLLISION_REFS
      return ParsedFileNameRef(series=series, number=number, pattern="series_number", auto_selectable=auto_selectable)

  number_match = _NUMBER_ONLY_RE.match(stem)
  if number_match and not _YEAR_LIKE_RE.search(number_match.group(1)):
    number = int(number_match.group(1))
    if number > 0:
      return ParsedFileNameRef(series=None, number=number, pattern="number_only", auto_selectable=False)

  return None
