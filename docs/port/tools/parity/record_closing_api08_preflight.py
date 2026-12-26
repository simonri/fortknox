"""Record the closing.api.08 fixtures from Accounted (PLAN §6.2): the iXBRL preflight (rules.ts with k3-rules.ts) over K2 and K3
inputs that keep and break its rules.

  docs/port/tools/parity/setup.sh                                 # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_closing_api08_preflight.py    # writes preflight_*.expected.json.gz
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from record_closing_api05_ixbrl import EQUITY, HERE, OUT, document, money

DAYS = [None, "", "2025-12-31", "2026-02-20", "2026-02-21", "2026-03-15", "2026-04-20"]
RESULT_LINES = {"Rorelseresultat": "rorelseresultat", "ResultatEfterFinansiellaPoster": "resultat_efter_finansiella_poster"}


def close_equity(rng: random.Random, ixbrl: dict[str, Any]) -> None:
  """An equity specification that ties to itself and to the balance sheet."""
  equity, years = ixbrl["k3"]["equity"], (("current", "posts"), ("previous", "previous"))
  for year, key in years:
    for post in equity[key] or []:
      post["closing"] = post["opening"] + sum(post["movements"].values())
      ixbrl["br"].setdefault(post["concept"], {"current": 0, "previous": 0})[year] = post["closing"]
  total = ixbrl["totals"]["eget_kapital"]
  total["current"] = sum(post["closing"] for post in equity["posts"])
  if total["previous"] is not None:
    total["previous"] = sum(post["opening"] for post in equity["posts"])


def close_cash_flow(rng: random.Random, ixbrl: dict[str, Any]) -> None:
  """A kassaflödesanalys that ties to itself, to likvida medel and to the income statement."""
  first_year = ixbrl["is_first_fiscal_year"]
  rows: list[dict[str, Any]] = []

  def row(key: str, section: str, kind: str, current: int, previous: int | None, concept: str | None = None) -> None:
    label = f"Rad {key.upper()}"
    shown = {"current": current, "previous": None if first_year else previous}
    rows.append({"key": key, "section": section, "label": label, "concept": concept, "kind": kind, **shown, "always_show": True})

  concept, total = rng.choice([*RESULT_LINES.items(), (None, None)])
  opening, sums = money(rng), {"current": 0, "previous": 0}
  for section in ("lopande", "investering", "finansiering"):
    running = {"current": 0, "previous": 0}
    for index in range(rng.randint(1, 3)):
      amounts = {year: money(rng) for year in running}
      if section == "lopande" and index == 0 and total:
        amounts = {year: ixbrl["totals"][total][year] or 0 for year in running}
      running = {year: running[year] + amounts[year] for year in running}
      row(f"{section}_{index}", section, "line", amounts["current"], amounts["previous"], concept if index == 0 and section == "lopande" else None)
      if rng.random() < 0.3:
        row(f"{section}_{index}_sum", section, "subtotal", running["current"], running["previous"])
    row(f"{section}_total", section, "total", running["current"], running["previous"])
    sums = {year: sums[year] + running[year] for year in sums}
  row("arets_kassaflode", "likvida_medel", "total", sums["current"], sums["previous"])
  drift = rng.choice([0, money(rng)])
  row("likvida_medel_ib", "likvida_medel", "line", opening, opening - sums["previous"])
  row("kursdifferens_likvida_medel", "likvida_medel", "line", drift, 0)
  row("likvida_medel_ub", "likvida_medel", "total", opening + sums["current"] + drift, opening)
  ixbrl["k3"]["cash_flow"]["rows"] = rows


def preflight(rng: random.Random, *, k3: bool) -> list[Any]:
  ixbrl: dict[str, Any] = document(rng, k3=k3)
  # What no rule reads, left out of the fixture.
  del ixbrl["disclosures"], ixbrl["forvaltningsberattelse"]["vasentliga_handelser"]
  ixbrl["noter"] = [{"number": note["number"], "title": note["title"]} for note in ixbrl["noter"]]
  ixbrl["rr"] = dict(rng.sample(list(ixbrl["rr"].items()), min(3, len(ixbrl["rr"]))))
  ixbrl["br"] = {post: amounts for post, amounts in ixbrl["br"].items() if post in EQUITY}
  if k3:
    del ixbrl["k3"]["forvaltningsberattelse"]

  def mostly(value: Any, *otherwise: Any) -> Any:
    return value if rng.random() < 0.7 else rng.choice(otherwise)

  ixbrl["company"]["name"] = mostly("Testbolaget AB", " ")
  ixbrl["company"]["org_number"] = mostly("5569999997", "556999-9997", "165569999997", " 5569999998 ", "12345", "")
  ixbrl["forvaltningsberattelse"]["allmant_om_verksamheten"] = mostly("Konsult.", "", " \n")
  ixbrl["period"] = mostly({"start": "2025-01-01", "end": "2025-12-31"}, {"start": "2024-01-31", "end": "2025-07-31"}, {"start": "2024-03-01", "end": "2025-08-31"})
  ixbrl["underskrifter"] = {
    "ort": "Umeå",
    "har_vd": False,
    "dateringsdatum": rng.choice(DAYS),
    "signers": [
      {"first_name": mostly("Karl", " "), "last_name": mostly("Berg", ""), "role": None, "signed_date": mostly("2026-02-20", *DAYS)}
      for _ in range(rng.randint(0, 3))
    ],
  }
  ixbrl["faststallelseintyg"] |= {
    "arsstamma_datum": mostly("2026-03-15", *DAYS),
    "resultatdisposition_outcome": mostly("proposal_approved", None, "alternative_decision"),
    "resultatdisposition_decision": rng.choice([None, " ", "Beslut."]),
    "signer_first_name": mostly("Karl", " "),
    "genererat_datum": rng.choice(["2026-02-25", "2026-03-15"]),
  }
  if pateckning := ixbrl.get("revisorspateckning"):
    pateckning["required"] = rng.random() < 0.5
    for revisor in pateckning["revisorer"]:
      revisor["signed_date"] = mostly("2026-02-21", *DAYS)
  totals = ixbrl["totals"]
  if rng.random() < 0.6:
    totals["eget_kapital_skulder"] = totals["tillgangar"]
    ixbrl["br"]["AretsResultatEgetKapital"] = totals["arets_resultat"]
  if rng.random() < 0.2:
    ixbrl["rr"] = {}
    totals["arets_resultat"] = totals["tillgangar"] = {"current": 0, "previous": None}
  if rng.random() < 0.1:
    ixbrl["year_not_closed"] = True
  disposition = ixbrl["forvaltningsberattelse"]["resultatdisposition"]
  if rng.random() < 0.6:
    disposition["summa"] = disposition["utdelning"] + disposition["balanseras_i_ny_rakning"] + rng.choice([-1, 0, 1, 2])
  if k3:
    parts = ixbrl["k3"]
    parts["equity"]["source"] = mostly("ledger", "closing_balances")
    parts["balance_sheet_source"] = mostly("k3_presentation", "k2_mapping")
    if rng.random() < 0.6:
      close_equity(rng, ixbrl)
    if parts["cash_flow"]:
      parts["cash_flow"] |= {"source": mostly("chapter7", "summary"), "reconciled": rng.random() < 0.8}
      if rng.random() < 0.7:
        close_cash_flow(rng, ixbrl)
        if rng.random() < 0.4:
          rng.choice(parts["cash_flow"]["rows"])["current"] += 7_000
  return [ixbrl, rng.choice(["2025-12-31", "2026-03-01", "2026-06-10"])]


def record(name: str, count: int, *, k3: bool) -> None:
  rng = random.Random(f"closing.api.08 {name}")
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / f"{name}.json"
    inputs.write_text(json.dumps({"cases": [{"args": preflight(rng, k3=k3)} for _ in range(count)]}))
    command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_ixbrl_oracle.ts"), "preflight", str(inputs)]
    command += ["--out", str(OUT / f"{name}.expected.json.gz"), "--conditions", "react-server"]
    subprocess.run(command, check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  record("preflight_k2", 100, k3=False)
  record("preflight_k3", 150, k3=True)
