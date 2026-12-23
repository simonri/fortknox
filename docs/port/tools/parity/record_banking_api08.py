"""Re-record banking.api.08's parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                       # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_banking_api08.py

Covers:
- external-id.ts' reconcileStableExternalIds over 600 seeded batches (stable-id families with stored rows, the three
  pairing passes, ties on the longest bridging description, fresh-index allocation, ids outside the stable format,
  non-ASCII digits), over 600 more whose rows name their feed, connection and bank id (pairByBankId: same-day and
  re-dated pairs, repeated bank ids, rows the feed reads as not booked), and stableExternalIdHead (banking.delta.18);
- transaction-method.ts' classifyTransactionMethod (ported early from banking.api.09) over a phrase / code / MCC /
  explicit-method corpus (every trailing phrase with and without a title, case variants, the adjective guard, JS
  whitespace, leading Swish, ISO families and subfamilies on either code, keyword codes with JS `\\b`).
Seeded: a re-record against the same Accounted commit is byte-identical.
"""

import json
import random
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
BANKING = HERE.parents[3] / "services/api/src/api/tests/parity/banking"
EXTERNAL_ID = "src/lib/transactions/external-id.ts"
METHOD = "src/lib/transactions/transaction-method.ts"
SEED = 20261120

DESCS = ["12305999102631", "12305999102621", "12305999102641", "Swish", "swish", "Insättning", "TIC", "TIC  BG 0000005786439", "", " ", "Å", "ICA Maxi Solna", "ICA"]


def _reconcile_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for _ in range(600):
    families = [f"eb_SE{rng.randrange(10, 99)}_2026-09-{rng.randrange(20, 23)}_{rng.choice(['20000', '-500', '0'])}" for _ in range(rng.randrange(1, 3))]
    stored: list[dict[str, object]] = []
    for _ in range(rng.randrange(0, 5)):
      kind = rng.random()
      if kind < 0.8:
        ext: object = f"{rng.choice(families)}_{rng.randrange(0, 4)}"
      elif kind < 0.9:
        ext = rng.choice([None, "", "csv_lunar_ab12cd34", "eb_x_2026-09-21_٣_0"])
      else:
        ext = f"{rng.choice(families)}_x"
      stored.append({"externalId": ext, "desc": rng.choice(DESCS).lower().strip()})
    incoming: list[dict[str, object]] = []
    for _ in range(rng.randrange(1, 6)):
      if rng.random() < 0.9:
        ext = f"{rng.choice(families)}_{rng.randrange(0, 5)}"
      else:
        ext = rng.choice(["csv_lunar_ab12cd34", "eb_SE47_2026-09-22_20000_0", "plain"])
      incoming.append({"external_id": ext, "description": rng.choice(DESCS)})
    cases.append([incoming, stored])
  return cases


def _bank_id_cases(rng: random.Random) -> list[list[object]]:
  """Batches on one or two accounts, a few days apart, most rows with a bank id shared by a stored twin."""
  bank_ids = [None, "", " b1 ", *(f"b{n}" for n in range(1, 8))]

  def ref() -> dict[str, object]:
    return {
      "source": rng.choice(["enable_banking"] * 20 + ["open_payments", "stripe", None]),
      "bankConnectionId": rng.choice(["c1"] * 20 + ["c2", None]),
      "providerTransactionId": rng.choice(bank_ids),
    }

  cases: list[list[object]] = []
  for _ in range(600):
    scopes = [f"SE{rng.randrange(10, 99)}" for _ in range(rng.choice([1, 1, 1, 2]))]

    def ext(index: int, scopes: list[str] = scopes) -> str:
      return f"eb_{rng.choice(scopes)}_2026-09-{rng.randrange(17, 24)}_{rng.choice(['20000'] * 8 + ['-500'])}_{rng.randrange(0, index)}"

    descs = ["swish", "swish anna", "ica", ""]
    stored = [{"externalId": ext(3), "desc": rng.choice(descs), "notBooked": rng.random() < 0.1, **ref()} for _ in range(rng.randrange(0, 5))]
    incoming = [{"external_id": ext(3), "description": rng.choice(descs), **ref()} for _ in range(rng.randrange(1, 9))]
    cases.append([incoming, stored])
  return cases


PHRASES = [
  "kortköp/uttag", "kortköp", "kortbetalning", "webbköp", "bg-bet. via internet", "bg-bet via internet", "bg-betalning", "bg betalning",
  "bgmax", "bg-inb", "bankgiro", "bg-bet.", "bg-bet", "pg-betalning", "pg betalning", "plusgiro", "europabetalning", "utlandsbetalning",
  "löneinsättning", "lönebetalning", "löneutbetalning", "e-faktura", "efaktura", "swish-betalning", "swish betalning", "swish",
  "autogirobetalning", "autogiro", "pris betalning", "prisbetalning", "avgift", "insättningsränta", "ränta", "kontantinsättning",
  "insättning", "bankomatuttag", "kontantuttag", "uttag", "överföring via internet", "överföring via mobil", "överföring via app",
  "överföring inom banken", "överföring inom bank", "överföring mellan konton", "direktöverföring", "direktbetalning",
  "internetbetalning", "mobilbetalning", "överföring", "lön",
]
TITLES = ["", "Vercel Jul", "ACME AB", "Egen", "eget", "Privata", "Intern", "Bank", "X", "Lön Juli Emil", "1260624917587", "Swish till Erik"]
SPACES = [" ", "  ", "\t", "\n", " ", "﻿", "\u0085", "\u001c"]
CODES = [
  None, "", " ", "PMNT-CCRD-POSD", "PMNT/ICDT", "PMNT/ICDT/SALA", "PMNT-ICDT-SALA", "PMNT/ICDT/XBCT", "PMNT/RCDT/ESCT", "pmnt.rddt",
  "PMNT_CWDL", "PMNT/CAJT", "Kortköp/uttag", "Card purchase", "ATM WITHDRAWAL", "SWISH_PAYMENT", "Autogiro", "INTRST", "Ränta",
  "FEE", "FEES", "BANKFEE", "CHRG", "AVGIFT", "POS", "POSD", "CARD", "KORT", "CASH WDL", "CASHxWDL", "CASH\nWDL", "UTTAG", "SALARY",
  "LÖN", "ÅLÖN", "LON", "LONG", "XSALA", "strasse", "ß", "PMNT/ICDT/SALA/EXTRA",
]


def _method_cases(rng: random.Random) -> list[list[object]]:
  cases: list[list[object]] = []
  for phrase in PHRASES:
    for title in ("", "Vercel Jul", "Egen", "ACME AB"):
      for variant in (phrase, phrase.upper(), phrase.capitalize()):
        description = f"{title} {variant}" if title else variant
        cases.append([{"description": description}])
    cases.append([{"description": f"Bank{phrase}"}])
    cases.append([{"description": f"X {phrase}  \t"}])
  for code in CODES:
    for other in (None, "PMNT/ICDT", "PMNT-ICDT-SALA", "SWISH"):
      cases.append([{"description": "COOP", "bankTransactionCode": code, "proprietaryBankTransactionCode": other}])
  for description in ("Swish till Erik", "swish från Anna", "Swish till", "Swishtill X", "SWISH FRÅN\tX", "Okänd transaktion", "", None, "   "):
    cases.append([{"description": description}])
  for mcc in (None, 5815, 6011, 0, "6011"):
    for explicit in (None, "transfer", "card"):
      cases.append([{"description": "SPOTIFY AB", "mccCode": mcc, "explicitMethod": explicit}])
  for _ in range(800):
    parts = [rng.choice(TITLES)]
    if rng.random() < 0.7:
      parts.append(rng.choice(SPACES))
      phrase = rng.choice(PHRASES)
      parts.append(rng.choice([phrase, phrase.upper(), phrase.title()]))
    if rng.random() < 0.2:
      parts.append(rng.choice(SPACES))
    case: dict[str, object] = {"description": "".join(parts)}
    if rng.random() < 0.4:
      case["bankTransactionCode"] = rng.choice(CODES)
    if rng.random() < 0.3:
      case["proprietaryBankTransactionCode"] = rng.choice(CODES)
    if rng.random() < 0.2:
      case["mccCode"] = rng.choice([5411, 6011, 0])
    if rng.random() < 0.1:
      case["explicitMethod"] = rng.choice(["swish", "fee", None])
    cases.append([case])
  return cases


def _record(module: str, export: str, cases: list[list[object]], out: str) -> None:
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": [{"args": args} for args in cases]}, f, ensure_ascii=False)
  subprocess.run(["node", str(RUN), module, export, f.name, "--out", str(BANKING / out)], check=True)


def main() -> None:
  rng = random.Random(SEED)
  BANKING.mkdir(parents=True, exist_ok=True)
  _record(EXTERNAL_ID, "reconcileStableExternalIds", _reconcile_cases(rng), "reconcile_stable_external_ids.expected.json.gz")
  _record(EXTERNAL_ID, "reconcileStableExternalIds", _bank_id_cases(rng), "reconcile_stable_external_ids_bank_id.expected.json.gz")
  _record(EXTERNAL_ID, "stableExternalIdHead", [["eb", "SE4550000000058398257466"], ["eb", "a_b%"], ["", ""]], "stable_external_id_head.expected.json.gz")
  _record(METHOD, "classifyTransactionMethod", _method_cases(random.Random(SEED)), "classify_transaction_method.expected.json.gz")


if __name__ == "__main__":
  main()
