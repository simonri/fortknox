"""Port of src/lib/reports/ink2/__tests__/official-coupling.test.ts (5 cases).

Pins the engine's BAS-to-INK2R ranges (and therefore the chart's sru_code) to the official BAS kopplingstabell transcribed in
official_ink2r_coupling.json. When BAS publishes a new table: replace the JSON, run this test, fix the ranges it names. Never
the other way round.
"""

import json
import re
from pathlib import Path
from typing import Any

from api.accounts.sru_mapping import compute_sru_code
from api.tax import ink2
from api.tax.ink2.account_mappings import INK2R_ACCOUNT_MAPPINGS, is_account_in_mapping
from api.tax.ink2.types import INK2R_SIGN_TWINS

POSTS: list[dict[str, Any]] = json.loads((Path(ink2.__file__).parent / "official_ink2r_coupling.json").read_text())["posts"]


def expand(spec: str) -> list[str]:
  """The accounts of one spec of the file: 1088, 1000-1087, 112x, 17xx, 151x-155x, 30xx-37xx."""
  first, _, last = re.sub(r"\(.*?\)", "", spec).replace(" ", "").partition("-")
  last = last or first
  assert re.fullmatch(r"[0-9]{4}|[0-9]{3}x|[0-9]{2}xx", first), spec
  assert re.fullmatch(r"[0-9]{4}|[0-9]{3}x|[0-9]{2}xx", last), spec
  assert first.count("x") == last.count("x"), spec
  return [str(n) for n in range(int(first.replace("x", "0")), int(last.replace("x", "9")) + 1)]


# Accounts we map although the official file does not list them. Each entry is deliberate and commented in
# account_mappings.py.
EXTENSIONS: dict[str, str] = {
  **{str(n): "7301" for n in range(2010, 2080)},
  **{str(n): "7511" for n in range(4800, 4900)},
  **{str(n): "7367" for n in range(2860, 2874)},
  "1670": "7252",
  "2473": "7367",
}


def official_codes() -> dict[str, set[str]]:
  # 8810 is listed on 7420 (net +) and 7525 (net -): the chart shows 7420. 899x is listed on 7450 (vinst) and 7550
  # (förlust): the chart shows 7450.
  codes: dict[str, set[str]] = {}
  for post in POSTS:
    for spec in [*post["accounts"], *post.get("negativeSideAccounts", [])]:
      for account in expand(spec):
        codes.setdefault(account, set()).add(post["code"])
  return codes


OFFICIAL = official_codes()
FOUR_DIGITS = [str(n) for n in range(1000, 10000)]


class TestInk2rRangesFollowTheOfficialBasKopplingstabell:
  def test_the_file_parses_into_a_plausible_number_of_accounts(self) -> None:
    assert len(POSTS) > 70
    assert len(OFFICIAL) > 2500

  def test_compute_sru_code_agrees_with_the_official_table_for_every_four_digit_number(self) -> None:
    drift = []
    for account in FOUR_DIGITS:
      ours = compute_sru_code(account)
      allowed = OFFICIAL.get(account)
      if allowed is not None:
        if ours not in allowed:
          drift.append(f"{account}: official {'/'.join(sorted(allowed))} vs ours {ours}")
      elif ours is not None and EXTENSIONS.get(account) != ours:
        drift.append(f"{account}: not in the official table, ours {ours}")
    assert drift == []

  def test_the_engine_maps_every_account_the_chart_maps_except_899x_which_it_computes(self) -> None:
    drift = []
    for account in FOUR_DIGITS:
      engine = next((m.sru_code for m in INK2R_ACCOUNT_MAPPINGS if is_account_in_mapping(account, m)), None)
      expected = None if account.startswith("899") else compute_sru_code(account)
      if engine != expected:
        drift.append(f"{account}: engine {engine} vs chart {expected}")
    assert drift == []

  def test_every_official_plus_minus_row_has_a_sign_twin_in_the_engine(self) -> None:
    twins = dict(INK2R_SIGN_TWINS)
    official = {post["code"]: post["negativeCode"] for post in POSTS if "negativeCode" in post and post["code"] != "7450"}
    assert official
    assert {code: twins.get(code) for code in official} == official

  def test_every_extension_is_on_purpose_and_still_not_on_the_official_table(self) -> None:
    for account, code in EXTENSIONS.items():
      assert account not in OFFICIAL, f"{account} is now official; drop it from EXTENSIONS"
      assert compute_sru_code(account) == code
