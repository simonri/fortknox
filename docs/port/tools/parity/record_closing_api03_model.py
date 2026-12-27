"""Record the closing.api.03 (part 1) fixtures from Accounted (PLAN §6.2): the canonical årsredovisning's own steps.

  docs/port/tools/parity/setup.sh                                  # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_closing_api03_model.py  # writes six .expected.json.gz

closing_model_oracle.ts: the first K3 year (every record of the previous year against every profile answer), the size metrics
(overrides, part-time and part-year employees, uneven years), the disclosure matrix applied to a report (every requirement answered,
blank, declined and unanswered), the identifier of a moderföretag, the signatures put on a locked version, and the warnings dropped
from its input.
"""

import itertools
import json
import os
import random
import re
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/closing"
ACCOUNTED = Path(os.environ.get("ACCOUNTED_SRC", Path.home() / ".cache/fortknox/accounted-f55bc8614"))

type Row = dict[str, object]


def k3_first_year() -> Iterator[list[object]]:
  sources = ["election", "company_default", "company_fallback", None]
  for period, framework, source, reliable, has_previous, answer in itertools.product(
    [None, "fp-2024"], ["k2", "k3", None], sources, [False, True], [False, True], [None, "k2", "k3", "none"]
  ):
    previous = {"fiscal_period_id": period, "framework": framework, "source": source, "reliable": reliable}
    yield [{"previousYear": previous, "hasPreviousPeriod": has_previous, "profileAnswer": answer}]


def report_metrics() -> Iterator[list[object]]:
  rng = random.Random("closing.api.03 metrics")
  years = [("2025", "2025-01-01", "2025-12-31"), ("2024/2025", "2024-07-01", "2025-06-30"), ("Kort", "2025-09-01", "2025-12-31")]
  for _ in range(400):
    name, start, end = rng.choice(years)
    previous = rng.choice([None, {"id": "q", "name": rng.choice(["2024", name]), "period_start": "2024-01-01", "period_end": "2024-12-31"}])
    overview = [{"year": year, "net_revenue": rng.choice([0, 3_000_000.4, 80_000_001])} for year in rng.sample(["2022", "2023", "2024", name], 3)]
    employees = [
      {
        "employment_start": rng.choice(["2020-01-01", "2024-02-29", "2025-03-15", "2025-07-01", "2026-01-01"]),
        "employment_end": rng.choice([None, None, "2024-06-30", "2025-09-30", "2025-12-31"]),
        "employment_degree": rng.choice([100, 100, 75, 50, 33.33, 0]),
      }
      for _ in range(rng.randint(0, 7))
    ]
    report = {
      "fiscal_period": {"id": "p", "name": name, "period_start": start, "period_end": end},
      "previous_period": previous,
      "forvaltningsberattelse": {"flerarsoversikt": overview},
      "balansrakning": {"total_assets": rng.choice([0, 45_000_000]), "total_assets_previous": rng.choice([None, 41_000_000.5])},
      "disclosures": {"medelantal_anstallda_override": rng.choice([None, None, 0, 60])},
    }
    yield [report, employees, rng.choice([None, None, 0, 55])]


def requirement_ids() -> list[str]:
  """Every requirement of the disclosure matrix, as its files name them."""
  folder = ACCOUNTED / "src/lib/bokslut/arsredovisning/disclosures"
  found = {name for file in sorted(folder.glob("*.ts")) for name in re.findall(r"id: '((?:fb|pr|not)\.[a-z0-9_]+)'", file.read_text())}
  assert len(found) > 20, found
  return sorted(found)


def k3_disclosures() -> Iterator[list[object]]:
  rng = random.Random("closing.api.03 disclosures")
  ids = requirement_ids()
  choices = ["fifo", "vagt_genomsnitt", "kostnadsforing", "aktivering", "huvudregeln", "x"]
  for _ in range(400):
    flag = lambda p=0.3: rng.random() < p  # noqa: E731
    amount = lambda: rng.choice([0, 0, 25_000])  # noqa: E731
    facts: Row = {
      "goodwill": amount(),
      "capitalizedDevelopment": amount(),
      "inventory": amount(),
      "contractsInProgress": amount(),
      "shareholderLoans": amount(),
      "ownShares": flag(),
      "deferredTaxInBooks": {"asset": amount(), "liability": amount(), "expense": 0},
      "buildingAssets": flag(),
      "componentAssets": flag(),
      "financialFixedAssets": flag(),
      "fixedAssetsInLedger": flag(),
      "fixedAssetNoteFromRegister": flag(),
      "fairValueReserve": flag(),
      "revaluationReserveChanged": flag(),
      "equityKinds": [],
      "equityUnclassified": [],
      "equityBelowHalfShareCapital": flag(),
    }
    answers: Row = {}
    for each in rng.sample(ids, rng.randint(0, len(ids))):
      answers[each] = {
        **({"applies": rng.choice([True, True, False])} if flag(0.9) else {}),
        **({"text": rng.choice(["Företagets egen text.", "Två\n\nstycken.", "", "  "])} if flag(0.8) else {}),
        **({"choice": rng.choice(choices)} if flag(0.5) else {}),
        **({"confirmed": flag(0.7)} if flag(0.6) else {}),
      }
    notes: list[Row] = [
      {"number": 1, "title": "Redovisnings- och värderingsprinciper", "body": "Enligt K3.", "key": "redovisningsprinciper"},
      {"number": 2, "title": "Medelantal anställda", "body": "2"},
      {"number": 3, "title": "Ställda säkerheter", "body": "Inga."},
    ]
    rng.shuffle(notes)
    previous = {"fiscal_period_id": None, "framework": None, "source": None, "reliable": False}
    yield [
      {"accounting_framework": "k3", "company": {"entity_type": "aktiebolag"}, "noter": notes[: rng.choice([1, 2, 3, 3, 3])]},
      {"facts": facts, "answers": answers, "previousYear": previous},
      {"size_classification": rng.choice(["smaller", "larger", "unknown"])},
      {"is_public_limited_company": rng.choice([None, False, True])},
      rng.choice(["not_first", "not_first", "new_company", "after_k2", "unknown"]),
    ]


def parent_company_identifier() -> Iterator[list[object]]:
  rng = random.Random("closing.api.03 identifiers")
  fixed = ["", " ", "A", "AB", "A" * 40, "A" * 41, "556677-8899", "16556677-8899", "165566778899", "850101-1234", "19850101-1234", "923 609 016"]
  fixed += ["5566 77 8899", "\u00a0556677-8899\ufeff", "55667\u00a078899", "HRB\t1", "HRB\n1", "HRB 1\n", "Ä12", "-12", ".12", "CHE-123.456.789"]
  fixed += ["\u0661\u0662\u0663\u0664", "556677\u20138899", "26556677-8899", "00556677-8899", "5512778899", "5519778899", "5520778899"]
  for value in fixed:
    yield [value]
  for _ in range(400):
    yield ["".join(rng.choice("0123456789" * 3 + "ABZaz .,-/\u00a0&") for _ in range(rng.randint(1, 14)))]
  for _ in range(200):
    number = "".join(rng.choice("0123456789") for _ in range(rng.choice([10, 10, 12])))
    yield [f"{number[:-4]}{rng.choice(['', '-', ' '])}{number[-4:]}"]


NAMES = ["Karl Karlsson", "Karin von Olsson", "Prince", "  Eva  Berg ", "Åsa\u00a0Öberg", "", "Anna-Karin Ek"]
ROLES = ["Styrelseledamot", "Styrelseordförande", "VD", "vd", " vd", "Extern verkställande direktör", "VERKSTÄLLANDE DIREKTÖR", "Vice VD"]
ROLES += ["Auktoriserad revisor", "Godkänd  revisor", "huvudansvarig revisor", "Revisor", "Lekmannarevisor", "Styrelseledamot och VD"]
INSTANTS = [None, "2026-02-20", "2026-02-20T10:00:00Z", "2026-02-20T22:59:59+00:00", "2026-02-20T23:00:00+00:00", "2026-06-30T22:02:16.001+00:00"]
WARNINGS = [
  "Inga underskrifter är registrerade: årsredovisningen måste skrivas under av styrelsen (och ev. VD) innan inlämning (kontrollera-kod 1107/1201).",
  "Alla underskriftsförfrågningar är inte signerade ännu.",
  "Datum för årsstämma saknas: fastställelseintyget kan inte fyllas i (kontrollera-kod 1103).",
  "Årsstämmans beslut om resultatdisposition saknas i fastställelseintyget.",
  "Datum för årsstämma saknas. Fastställelseintyget lämnas tomt.",
  "Datum för föreningsstämma saknas. Fastställelseintyget lämnas tomt.",
  "Obs: Datum för årsstämma saknas. Annat.",
  "Datum för årsstämma saknas.",
  "Annan varning.",
]


def version_signatures() -> Iterator[list[object]]:
  rng = random.Random("closing.api.03 signatures")
  for _ in range(400):
    rows = [{"signer_name": rng.choice(NAMES), "role": rng.choice(ROLES), "signed_at": rng.choice(INSTANTS)} for _ in range(rng.randint(0, 5))]
    given = {"ort": "Sundsvall", "dateringsdatum": "2026-02-19", "signers": [], "harVd": rng.random() < 0.5}
    yield [{"underskrifter": given, "warnings": rng.sample(WARNINGS, 4)}, rows, rng.random() < 0.5]


def input_warnings() -> Iterator[list[object]]:
  for date, decision in itertools.product([False, True], repeat=2):
    yield [WARNINGS, date, decision]


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  recordings = {
    "k3FirstYear": k3_first_year,
    "reportMetrics": report_metrics,
    "k3Disclosures": k3_disclosures,
    "parentCompanyIdentifier": parent_company_identifier,
    "versionSignatures": version_signatures,
    "inputWarnings": input_warnings,
  }
  with tempfile.TemporaryDirectory() as tmp:
    for export, cases in recordings.items():
      inputs = Path(tmp) / f"{cases.__name__}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
      out = OUT / f"{cases.__name__}.expected.json.gz"
      command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_model_oracle.ts"), export, str(inputs), "--out", str(out)]
      subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
