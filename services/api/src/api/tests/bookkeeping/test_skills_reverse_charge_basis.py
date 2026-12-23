"""Port of src/lib/bookkeeping/__tests__/skills-reverse-charge-basis.test.ts (3 cases).

The skills agents load (.claude/skills) must name the reverse-charge basis accounts for services the way the kontoplan
does: 4531-4533 are services from outside the EU (momsdeklaration ruta 22), 4535-4537 services from another EU country
(ruta 21). The counter-intuitive numbering (the lower number is the further country) got swapped in one industry skill
(crm#1352), and an agent following it books the basis in the wrong ruta.
"""

import re
from pathlib import Path

from api.accounts.bas_reference import get_bas_reference

SKILLS_DIR = Path(__file__).resolve().parents[6] / ".claude/skills"
ACCOUNTS = ["4531", "4532", "4533", "4535", "4536", "4537"]

# A table row or verifikat line that names the account first: "| **4531** | Inköp ... |" or "4531 Inköp ...  1 000 D".
NAMED = re.compile(r"^(?:\|\s*\**(453[1-7])\**\s*\|([^|]+)\||\s*(453[1-7])\s+(Inköp[^0-9]+))")
ACCOUNT = re.compile(r"(?<![0-9])(453[1-7])(?![0-9])")
RUTA = re.compile(r"ruta\s*\**\s*(2[12])(?![0-9])", re.IGNORECASE)


def _is_non_eu(account: str) -> bool:
  """Outside the EU or another EU country, read off the kontoplan's own account name."""
  reference = get_bas_reference(account)
  name = reference["account_name"] if reference else ""
  if "utanför EU" in name:
    return True
  if "annat EU-land" in name:
    return False
  raise ValueError(f'{account}: kontoplan name "{name}" says neither')


def _skill_lines() -> list[tuple[str, str]]:
  return [
    (f"{file.relative_to(SKILLS_DIR)}:{i}", line)
    for file in sorted(SKILLS_DIR.rglob("*.md"))
    for i, line in enumerate(file.read_text(encoding="utf-8").split("\n"), start=1)
  ]


class TestReverseChargeServiceAccountsInTheSkills:
  def test_reads_eu_and_non_eu_off_the_kontoplan_names(self) -> None:
    assert [_is_non_eu(account) for account in ACCOUNTS] == [True, True, True, False, False, False]

  def test_names_4531_4533_as_outside_the_eu_and_4535_4537_as_another_eu_country(self) -> None:
    wrong: list[str] = []
    checked = 0
    for where, line in _skill_lines():
      m = NAMED.match(line)
      if not m:
        continue
      account = m[1] or m[3]
      name = (m[2] or m[4]).strip()
      checked += 1
      says_non_eu = re.search(r"utanför EU|icke-EU", name) is not None
      says_eu = "annat EU-land" in name
      if (not says_non_eu or says_eu) if _is_non_eu(account) else (not says_eu or says_non_eu):
        wrong.append(f'{where}: {account} "{name}"')
    assert checked > 0
    assert wrong == []

  def test_reports_4531_4533_in_ruta_22_and_4535_4537_in_ruta_21_on_lines_that_pair_one_account_with_one_ruta(self) -> None:
    wrong: list[str] = []
    checked = 0
    for where, line in _skill_lines():
      accounts = set(ACCOUNT.findall(line))
      rutor = set(RUTA.findall(line))
      if len(accounts) != 1 or len(rutor) != 1:
        continue
      (account,), (ruta,) = accounts, rutor
      checked += 1
      if ruta != ("22" if _is_non_eu(account) else "21"):
        wrong.append(f"{where}: {account} in ruta {ruta}")
    assert checked > 0
    assert wrong == []
