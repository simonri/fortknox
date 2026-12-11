"""Structural checks of a generated BLANKETTER.SRU, used by the INK2 and NE generator tests: the port of Accounted's
tests/sru-validators.ts. They live here, not in the generators, because nothing in the product calls them: the
generators are pinned by these checks instead.

The TS regexes use the `m` flag, whose `^` also matches after a bare `\\r`, `\\u2028` or `\\u2029`; `_LINE_START`
keeps that.
"""

import re
from dataclasses import dataclass, field

_LINE_START = r"(?:^|(?<=[\r\u2028\u2029]))"


def _at_line_start(pattern: str) -> re.Pattern[str]:
  return re.compile(_LINE_START + pattern, re.MULTILINE)


_INK2 = _at_line_start("#BLANKETT INK2-")
_INK2R = _at_line_start("#BLANKETT INK2R-")
_INK2S = _at_line_start("#BLANKETT INK2S-")
_NE = _at_line_start("#BLANKETT NE-")
_BLANKETT_SPLIT = _at_line_start("#BLANKETT ")
_BLANKETTSLUT = _at_line_start("#BLANKETTSLUT")
_FIL_SLUT = _at_line_start("#FIL_SLUT")
_IDENTITET = _at_line_start("#IDENTITET ")
_NAMN = _at_line_start("#NAMN ")
_UPPGIFT_7011 = _at_line_start("#UPPGIFT 7011 ")
_UPPGIFT_7012 = _at_line_start("#UPPGIFT 7012 ")


@dataclass
class SruValidation:
  is_valid: bool
  errors: list[str] = field(default_factory=list)


def validate_ink2_blanketter_sru(content: str) -> SruValidation:
  """INK2: the INK2, INK2R and INK2S blocks, each with #IDENTITET and #NAMN."""
  errors: list[str] = []

  if not _INK2.search(content):
    errors.append("Missing INK2 blankett block")
  if not _INK2R.search(content):
    errors.append("Missing INK2R blankett block")
  if not _INK2S.search(content):
    errors.append("Missing INK2S blankett block")
  if not _FIL_SLUT.search(content):
    errors.append("Missing #FIL_SLUT terminator")

  blankettslut_count = len(_BLANKETTSLUT.findall(content))
  if blankettslut_count != 3:
    errors.append(f"Expected 3 BLANKETTSLUT, found {blankettslut_count}")

  for block in _BLANKETT_SPLIT.split(content)[1:]:
    type_ = block.split("\n")[0].split("\r")[0] or "unknown"
    if "#IDENTITET" not in block:
      errors.append(f"Blankett {type_} missing #IDENTITET")
    if "#NAMN" not in block:
      errors.append(f"Blankett {type_} missing #NAMN")

  return SruValidation(is_valid=not errors, errors=errors)


def validate_ne_blanketter_sru(content: str) -> SruValidation:
  """NE: one NE block with identity, name and räkenskapsårets datum (fields 7011 and 7012; their absence is a level-2
  rejection at Skatteverket)."""
  errors: list[str] = []

  if not _NE.search(content):
    errors.append("Missing #BLANKETT NE- block")
  if not _IDENTITET.search(content):
    errors.append("Missing #IDENTITET")
  if not _NAMN.search(content):
    errors.append("Missing #NAMN")
  if not _UPPGIFT_7011.search(content):
    errors.append("Missing #UPPGIFT 7011 (räkenskapsårets början)")
  if not _UPPGIFT_7012.search(content):
    errors.append("Missing #UPPGIFT 7012 (räkenskapsårets slut)")
  if not _FIL_SLUT.search(content):
    errors.append("Missing #FIL_SLUT terminator")

  blankettslut_count = len(_BLANKETTSLUT.findall(content))
  if blankettslut_count != 1:
    errors.append(f"Expected 1 #BLANKETTSLUT, found {blankettslut_count}")

  return SruValidation(is_valid=not errors, errors=errors)
