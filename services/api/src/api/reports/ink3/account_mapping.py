"""Which INK3R box ("enligt redovisningen") an account's balance goes to (port of src/lib/reports/ink3/account-mapping.ts).

The base is BAS's own INK3R kopplingstabell (bas_ink3r_coupling.json, INK3_P1_Intervall-241119.xlsx). Where its code disagrees
with Skatteverket's field table, the field table wins: BAS still names 8665 for 6.20 Årets resultat, which the 2026P4 blankett
files as 8663/8763, so 899x is the computed result here and never mapped.

Kept apart from the INK2 mapping and from the förenklat årsbokslut grouping on purpose: each follows its own published table."""

import json
import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any, NamedTuple

from api.reports.ink3.field_table import INK3_FIELD_TABLES

COUPLING: dict[str, Any] = json.loads((Path(__file__).parent / "bas_ink3r_coupling.json").read_text())

# Accounts mapped although BAS leaves them to the company. BAS note 1: the chart has no standard accounts for medlemsavgifter,
# gåvor or bidrag, and the company must add the ones it couples to 8650-8652. 3901 Medlemsavgifter is seeded for an ideell
# förening, so it goes to 6.1 instead of BAS's 39xx row (6.5 Övriga intäkter).
INK3_ACCOUNT_EXTENSIONS = {"3901": "8650"}

_SPEC = re.compile(r"[0-9][0-9x]{3}(\s*-\s*[0-9][0-9x]{3})?")
_ACCOUNT = re.compile(r"[0-9]{4}")


class AccountRange(NamedTuple):
  start: str
  end: str


@dataclass(frozen=True, slots=True)
class FieldTarget:
  """One box."""

  code: str


@dataclass(frozen=True, slots=True)
class NetTarget:
  """BAS lists the account on a plus box and a minus box: the accounts sharing the pair are netted, and the net goes to the box its
  sign names (6.11, 6.12, 8810 between 6.16 and 6.17, 885x/8860/889x on 6.18)."""

  plus_code: str
  minus_code: str


@dataclass(frozen=True, slots=True)
class ResultTarget:
  """899x: årets resultat, computed from the other boxes (6.20), never read from the account."""


Ink3AccountTarget = FieldTarget | NetTarget | ResultTarget


def parse_account_spec(spec: str) -> AccountRange:
  """parseAccountSpec: 'NNNN', 'NNNN-NNNN', 'NNNx', 'NNxx', 'NNNx-NNNx', 'NNxx-NNxx' as a string range."""
  trimmed = spec.strip()
  if not _SPEC.fullmatch(trimmed):
    raise ValueError(f'Unparsed account spec in bas-ink3r-coupling.json: "{spec}"')
  bounds = [part.strip() for part in trimmed.split("-")]
  return AccountRange(bounds[0].replace("x", "0"), bounds[-1].replace("x", "9"))


_POSTS = [(post, [parse_account_spec(spec) for spec in post["accounts"]]) for post in COUPLING["posts"]]


def _field_sign(code: str) -> str | None:
  return next((table.by_code[code].sign for table in INK3_FIELD_TABLES.values() if code in table.by_code), None)


@cache
def ink3_account_target(account_number: str) -> Ink3AccountTarget | None:
  """ink3AccountTarget: the INK3R target of a four-digit account number, or None when the coupling has none."""
  if not _ACCOUNT.fullmatch(account_number):
    return None
  if account_number in INK3_ACCOUNT_EXTENSIONS:
    return FieldTarget(INK3_ACCOUNT_EXTENSIONS[account_number])
  codes: list[str] = []
  for post, ranges in _POSTS:
    if not any(start <= account_number <= end for start, end in ranges):
      continue
    if post.get("supersededBy"):
      return ResultTarget()
    if post["code"] not in codes:
      codes.append(post["code"])
  if len(codes) < 2:
    return FieldTarget(codes[0]) if codes else None
  plus = [code for code in codes if _field_sign(code) == "+"]
  minus = [code for code in codes if _field_sign(code) == "-"]
  if len(codes) == 2 and len(plus) == len(minus) == 1:
    return NetTarget(plus[0], minus[0])
  raise ValueError(f"Account {account_number} sits on {', '.join(codes)} in the INK3R coupling")
