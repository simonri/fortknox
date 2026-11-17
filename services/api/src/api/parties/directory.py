"""Counterpart resolver, the directory: the shared knowledge of what a bank string means (part of
src/lib/parties/resolver/directory.ts).

matchSeedText is ported early by parties.api.01 (the pre-classifier calls it); the pre-cleaned and table lookups
(matchSeed, lookupDirectory, promoteIfShared) come with the resolver in parties.api.02.
"""

import re
from dataclasses import dataclass
from functools import cache

from api.common.js_regex import js_re
from api.parties.directory_seed import DIRECTORY_SEED, DirectoryEntry

SEED_CONFIDENCE = 0.95
PROMOTED_CONFIDENCE = 0.9
GIRO_CONFIDENCE = 0.98
PROMOTION_MIN_COMPANIES = 2
PROMOTABLE_KINDS = frozenset({"merchant", "authority", "bank", "rail"})

_RE_SPECIALS = js_re(r"[.*+?^${}()|[\]\\/]")
_NOT_TOKEN = js_re(r"[^a-z0-9åäöé]+")


def _escape_re(s: str) -> str:
  return _RE_SPECIALS.sub(lambda m: "\\" + m.group(0), s)


def _fold(s: str) -> str:
  # s.toLowerCase().replace(/[^a-z0-9åäöé]+/g, ' ').trim(): the replacement leaves only tokens and single spaces.
  return _NOT_TOKEN.sub(" ", s.lower()).strip(" ")


@dataclass(frozen=True, slots=True)
class _CompiledPattern:
  re: re.Pattern[str]
  # The pattern with punctuation folded to spaces, tested against the text folded the same way.
  spaced: re.Pattern[str]
  entry: DirectoryEntry


@cache
def _compile() -> tuple[_CompiledPattern, ...]:
  all_patterns = [(pattern.lower(), entry) for entry in DIRECTORY_SEED for pattern in entry.patterns]
  # Array.prototype.sort is stable: equal lengths keep the seed order.
  all_patterns.sort(key=lambda p: -len(p[0]))
  return tuple(
    _CompiledPattern(
      re=js_re(f"(?:^|[^a-z0-9åäöé]){_escape_re(pattern)}(?=$|[^a-z0-9åäöé])", "i"),
      spaced=js_re(f"(?:^|\\s){_escape_re(_fold(pattern))}(?=$|\\s)"),
      entry=entry,
    )
    for pattern, entry in all_patterns
  )


def match_seed_text(text: str) -> DirectoryEntry | None:
  """The seed entry whose pattern occurs as whole tokens in the text, longest first."""
  t = text.lower()
  f = _fold(text)
  for compiled in _compile():
    if compiled.re.search(t) or compiled.spaced.search(f):
      return compiled.entry
  return None
