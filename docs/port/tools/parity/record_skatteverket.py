"""Record skatteverket's parity fixtures from Accounted (PLAN §6.2): the skattekonto payment reference, dedup keys, the momsuppgift, the
skattekonto links and the matcher.

  docs/port/tools/parity/setup.sh                             # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_skatteverket.py    # writes skatteverket/*.expected.json.gz

- skattekonto_ocr: src/lib/skatteverket/skattekonto-ocr.ts' generateSkattekontoOcr through skatteverket_oracle.ts, for every legal form
  over 10- and 12-digit numbers in every written form, birth dates around the frozen day, and numbers it refuses;
- skattekonto_dedup_key, skattekonto_content_signature: skattekonto-dedup.ts' computeDedupKey and contentSignature. Their format is
  stored, so the amounts cover every way JavaScript prints a number;
- skattekonto_file_keys, skattekonto_file_partition: assignFileDedupKeys and partitionFileRows over files with repeated rows, against
  tables holding none, some and more of them, booked and upcoming;
- skattekonto_link: skattekonto-link.ts' evaluateSkattekontoLink with skattekontoEntryNet and the refusal, over verifikat with one to
  four lines on the account and rows that settle them, almost do, go the wrong way or cannot be read;
- momsuppgift: mappers.ts' rutorToMomsuppgift over declarations with every ruta set or left at 0, in whole kronor and with öre;
- skattekonto_agi_period: skattekonto-match.ts' parseAgiPeriod over the texts Skatteverket writes and near misses;
- skattekonto_match: findMatchSuggestionsBulk, findLedgerTwinCandidates and findGroupMatchCandidates over a month or two of rows and
  verifikat with few distinct amounts, so that they combine, compete and cancel in every way, through skatteverket_match_oracle.ts.

The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import datetime as dt
import json
import os
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/skatteverket"
DEDUP = "src/lib/skatteverket/skattekonto-dedup.ts"
MATCH = "src/extensions/general/skatteverket/lib/skattekonto-match.ts"
MAPPERS = "src/extensions/general/skatteverket/lib/mappers.ts"

LEGAL_FORMS = ["enskild_firma", "aktiebolag", "ideell_forening", "ekonomisk_forening", "bostadsrattsforening"]
# Either side of midnight in Stockholm, in winter and in summer time.
CLOCKS = ["2026-12-24T12:00:00.000Z", "2026-12-31T22:59:59.999Z", "2026-12-31T23:00:00.000Z", "2026-06-30T21:59:59.999Z", "2026-06-30T22:00:00.000Z"]
BIRTH_DATES = ["261224", "261225", "261231", "270101", "260630", "260701", "000229", "880225", "880285", "120101", "991231"]
FIXED_NUMBERS = [
  *("5544668808", "554466-8808", "165544668808", "16554466-8808", "5560123456", "556012-3456", "5020000013", "16 502000-0013"),
  *("8802251234", "880225-1234", "880225+1234", "198802251234", "19880225-1234", "188802251234", "18880225-1234", "200002291234"),
  *(" 880225-1234 ", "880285-1234", "19880285-1234", "168802251234", "195544668808", "556012579001", "205560125790"),
  *("", " ", "-", "abc", "0", "0000000000", "9999999999", "160000000000", "880025-1234", "881325-1234", "880200-1234", "880232-1234"),
  *("880292-1234", "880260-1234", "880261-1234", "556012345", "55601234567", "1655601234567", "SE556012345601", "BE0123456789"),
  *("55601\u00a023456", "556012\u20133456", "\uff15\uff15\uff16\uff10\uff11\uff12\uff13\uff14\uff15\uff16", "556012+3456", "+4670123456"),
  *("5560123456\n", "198802251234\n", "19880225+1234"),
]

DATES = ["2026-01-12", "2026-02-12", "2025-12-31", "2026-06-30", ""]
TEXTS = [
  *("Inbetalning bokförd 260112", "Moms okt 2026 - dec 2026", "Avdragen skatt januari 2026", "Arbetsgivaravgift", "Intäktsränta", "Kostnadsränta"),
  *("", " ", "Å Ä Ö å ä ö", "A\u030a", "text|med|rör", 'citat " och \\ snedstreck', "rad\nbrytning\t", "hårt\u00a0mellanslag", "€ 😀", "\u2028"),
]
AMOUNTS = [
  *(0, -0.0, 0.0, 1, -1, 500, 500.0, -500, 0.1, 0.5, 0.01, -0.01, 1.005, 0.1 + 0.2, 1234.5, 1234.56, -98765.43, 100000, 1e6, 12345678.9),
  *(1e-5, 1e-6, 1e-7, 1.5e-7, 123456789012345680, 1e20, 1e21, 1.5e21, -1e21, 1e100, 9007199254740991, 0.000001234, 5e-324),
]

RUTOR = [5, 6, 7, 8, 10, 11, 12, 20, 21, 22, 23, 24, 30, 31, 32, 35, 36, 37, 38, 39, 40, 41, 42, 48, 49, 50, 60, 61, 62]


def written_forms(rng: random.Random, ten: str, century: str) -> list[str]:
  forms = [ten, f"{ten[:6]}-{ten[6:]}", f"{ten[:6]} {ten[6:]}", f"{century}{ten}", f"{century}{ten[:6]}-{ten[6:]}"]
  return [*forms, rng.choice([f"{ten[:6]}+{ten[6:]}", f" {ten} ", f"{century} {ten}"])]


def ocr_cases() -> list[list[Any]]:
  rng = random.Random(20261226)
  numbers = list(FIXED_NUMBERS)
  for birth in BIRTH_DATES:
    numbers += written_forms(rng, f"{birth}{rng.randint(0, 9999):04}", rng.choice(["19", "20"]))
  for _ in range(60):
    legal = f"{rng.choice([2, 5, 7, 8, 9])}{rng.randint(0, 9)}{rng.randint(20, 99)}{rng.randint(0, 999999):06}"
    numbers += written_forms(rng, legal, rng.choice(["16", "16", "19"]))
    birth = f"{rng.randint(0, 99):02}{rng.randint(1, 12):02}{rng.randint(1, 31) + rng.choice([0, 0, 60]):02}"
    numbers += written_forms(rng, f"{birth}{rng.randint(0, 9999):04}", rng.choice(["18", "19", "20", "16"]))
    numbers.append("".join(rng.choice("0123456789") for _ in range(rng.randint(8, 14))))
  cases = [[CLOCKS[0], number, form] for number in numbers for form in LEGAL_FORMS]
  dated = [number for number in numbers if number[:6] in BIRTH_DATES]
  return cases + [[clock, number, "enskild_firma"] for clock in CLOCKS[1:] for number in dated]


def rows() -> list[tuple[str, float, str]]:
  rng = random.Random(20261227)
  fixed = [("2026-01-12", amount, "Inbetalning bokförd 260112") for amount in AMOUNTS] + [(date, -1234.5, text) for date in DATES for text in TEXTS]
  seeded = [
    (
      f"{rng.randint(2019, 2027)}-{rng.randint(1, 12):02}-{rng.randint(1, 28):02}",
      rng.choice([rng.randint(-10_000_000, 10_000_000) / 100, rng.randint(-500_000, 500_000), rng.uniform(-1e6, 1e6)]),
      rng.choice(TEXTS),
    )
    for _ in range(1000)
  ]
  return fixed + seeded


def dedup_key_cases(content: list[tuple[str, float, str]]) -> list[list[Any]]:
  rng = random.Random(20261228)
  cases = []
  for date, amount, text in content:
    tx: dict[str, Any] = {"transaktionsdatum": date, "beloppSkatteverket": amount, "transaktionstext": text}
    cases.append([tx])
    identity = rng.choice([None, {"$undefined": True}, 0, 1, rng.randint(1, 9_999_999_999), 9007199254740991])
    cases.append([{**tx, "transaktionsidentitet": identity}])
  return cases


def statement_file(rng: random.Random) -> list[dict[str, Any]]:
  """A few distinct rows, repeated and shuffled."""
  distinct = [
    {"transaktionsdatum": rng.choice(DATES[:3]), "transaktionstext": rng.choice(TEXTS[:3]), "belopp": rng.choice([500, -500, 0.1, -1234.5, 100000])}
    for _ in range(rng.randint(1, 4))
  ]
  return [dict(rng.choice(distinct)) for _ in range(rng.randint(0, 8))]


def file_partition_cases() -> list[list[Any]]:
  rng = random.Random(20261231)
  cases = []
  for _ in range(600):
    file = statement_file(rng)
    table = [row for row in file if rng.random() < 0.6] + statement_file(rng)[:3]
    existing = [
      {
        "id": f"row-{number}",
        "dedup_key": f"key-{number}",
        "status": rng.choice(["booked", "upcoming"]),
        "transaktionsdatum": row["transaktionsdatum"],
        "transaktionstext": row["transaktionstext"],
        "belopp_skatteverket": row["belopp"],
      }
      for number, row in enumerate(rng.sample(table, len(table)))
    ]
    keyed = [{"row": row, "index": index, "dedupKey": f"h:{index}"} for index, row in enumerate(file)]
    cases.append([keyed, existing])
  return cases


def link_cases() -> list[list[Any]]:
  rng = random.Random(20270101)
  nan = {"$num": "NaN"}
  cases = []
  for _ in range(3000):
    account = rng.choice(["1630", "1630", "2012"])
    pool = rng.choice([[100, 250.5, 349.5], [4521, 7704, 12225], [0.01, 0.02, 1234.56], [58000, 61234.56]])
    rows = [rng.choice(pool) * rng.choice([1, -1]) for _ in range(rng.randint(1, 7))]
    # The verifikat books the rows in one to four sums, some of them off by an öre or turned around.
    cuts = sorted(rng.choices(range(len(rows) + 1), k=rng.randint(0, 3)))
    sums = [round(sum(rows[a:b]), 2) for a, b in zip([0, *cuts], [*cuts, len(rows)], strict=True)]
    twist = rng.choice(["none", "none", "none", "off", "turned", "more"])
    moves = {
      "none": sums,
      "off": [round(sums[0] + rng.choice([0.01, -0.01]), 2), *sums[1:]],
      "turned": [-move for move in sums],
      "more": [*sums, rng.choice(pool), -rng.choice(pool)],
    }[twist]
    lines = [{"account_number": account, "debit_amount": max(move, 0), "credit_amount": max(-move, 0)} for move in moves]
    lines += [{"account_number": rng.choice(["1930", "1630", "2510"]), "debit_amount": rng.choice([0, 100]), "credit_amount": 0}]
    rng.shuffle(rows)
    if rng.random() < 0.05:
      rows[rng.randrange(len(rows))] = nan
    split = rng.choice([0, 0, rng.randrange(len(rows) + 1)])
    cases += [[lines, rows[:split], rows[split:], allow, account] for allow in (False, True)]
  return cases


def momsuppgift_cases() -> list[list[Any]]:
  rng = random.Random(20261229)
  empty: dict[str, float] = {f"ruta{n:02}": 0 for n in RUTOR}
  cases = [[empty]] + [[{**empty, ruta: amount}] for ruta in empty for amount in (1, 0.99, -0.99, 1.5, -1.5, 1234.56, -98765.43, 123456789.01)]
  for _ in range(500):
    density = rng.choice([0.1, 0.4, 1])
    amounts = {ruta: rng.choice([rng.randint(-500_000, 5_000_000) / 100, rng.randint(-99, 199) / 100, rng.randint(0, 900_000)]) for ruta in empty}
    cases.append([{ruta: amount if rng.random() < density else 0 for ruta, amount in amounts.items()}])
  return cases


def agi_period_cases() -> list[list[Any]]:
  keywords = (
    "Arbetsgivardeklaration",
    "arbetsgivaravgift",
    "Avdragen skatt",
    "AGI",
    "magi",
    "Personalskatt",
    "A-skatt",
    "Moms",
    "Beslut 260703 arbetsgivaravgift",
  )
  periods = ("202605", "2026-05", "20265", "202613", "202600", "199912", "210001", "210101", "maj 2026", "DECEMBER 2026", "maj  2026", "maj 26", "2026", "")
  texts = [f"{keyword}{gap}{period}" for keyword in keywords for period in periods for gap in (" ", "", "\u00a0", "\t")]
  suffixed = [f"{keyword} {period}{end}" for keyword in keywords for period in ("202605", "maj 2026") for end in ("1", "x", " 202607", "-01", "_")]
  return [[text] for text in texts + suffixed]


def match_cases() -> list[list[Any]]:
  rng = random.Random(20261230)
  start = dt.date(2026, 6, 1)
  texts = (
    "Inbetalning bokförd",
    "Kostnadsränta",
    "Debiterad preliminärskatt",
    "Avdragen skatt juni 2026",
    "Arbetsgivaravgift juni 2026",
    "Avdragen skatt juli 2026",
  )
  cases = []
  for _ in range(900):
    span = rng.choice([3, 20, 70])
    amounts = rng.choice([[1, 2, 3], [100, 250.5, 349.5], [4521, 7704, 12225, 0.01], [5, 5, 10]])

    def amount(amounts: list[float] = amounts) -> float:
      return rng.choice(amounts) * rng.choice([1, -1])

    def day(span: int = span) -> str:
      return (start + dt.timedelta(days=rng.randrange(span))).isoformat()

    entries = []
    for number in range(rng.randint(1, 7)):
      # Movements on 1630, often the sum of a few of the amounts the rows have, against one or two other accounts.
      moves = [round(sum(amount() for _ in range(rng.choice([1, 1, 2, 3]))), 2) for _ in range(rng.choice([1, 1, 1, 2]))]
      lines = [["1630", max(move, 0), max(-move, 0)] for move in moves]
      net = round(sum(moves), 2)
      lines += [[rng.choice(["1930", "8423"]), max(-net, 0), max(net, 0)]]
      entries.append(
        {"id": f"e{number}", "voucher_number": rng.randint(1, 5), "entry_date": day(), "description": rng.choice(["", "Rättelse A2"]), "lines": lines}
      )
    rows = [
      {
        "id": f"r{number}",
        "transaktionsdatum": day(),
        "transaktionstext": rng.choice(texts),
        "belopp_skatteverket": amount(),
        "journal_entry_id": rng.choice(entries)["id"] if number > 1 and rng.random() < 0.15 else None,
      }
      for number in range(rng.randint(2, 9))
    ]
    selection = [row["id"] for row in rows if not row["journal_entry_id"]][: rng.randint(2, 4)]
    declared = {"2026-06": rng.choice(entries)["id"]} if rng.random() < 0.5 else {}
    cases.append([{"rows": rows, "entries": entries, "declared": declared}, selection])
  return cases


def record(name: str, module: str, export: str, cases: list[list[Any]]) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "cases.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    command = ["node", str(HERE / "run.mjs"), module, export, str(inputs), "--out", str(OUT / f"{name}.expected.json.gz")]
    subprocess.run(command, check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  content = rows()
  record("skattekonto_ocr", "parity:skatteverket_oracle.ts", "generateSkattekontoOcrAt", ocr_cases())
  record("skattekonto_dedup_key", DEDUP, "computeDedupKey", dedup_key_cases(content))
  record("skattekonto_content_signature", DEDUP, "contentSignature", [list(row) for row in content])
  files = random.Random(20270102)
  record("skattekonto_file_keys", DEDUP, "assignFileDedupKeys", [[statement_file(files)] for _ in range(300)])
  record("skattekonto_file_partition", DEDUP, "partitionFileRows", file_partition_cases())
  record("skattekonto_link", "parity:skatteverket_oracle.ts", "judgeSkattekontoLink", link_cases())
  record("momsuppgift", MAPPERS, "rutorToMomsuppgift", momsuppgift_cases())
  record("skattekonto_agi_period", MATCH, "parseAgiPeriod", agi_period_cases())
  record("skattekonto_match", "parity:skatteverket_match_oracle.ts", "matchBooks", match_cases())


if __name__ == "__main__":
  main()
