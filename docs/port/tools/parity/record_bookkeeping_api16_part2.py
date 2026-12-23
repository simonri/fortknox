"""Re-record the parity pins of bookkeeping.api.16 part 2.

  docs/port/tools/parity/setup.sh                                    # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api16_part2.py   # writes the *.expected.json.gz files

Covers voucher-plausibility.ts over seeded verifikat, a line's vat_code as expandVoucherLineVatCodes posts or refuses it
and as the manual verifikat form posts it, namesReverseChargeBasis, and getBoxForAccount over every four-digit account.
The grids are fixed or seeded, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import random
import tempfile
from pathlib import Path

from record_bookkeeping_api15 import record
from record_bookkeeping_delta19_owner_values import OUT

ORACLE = "parity:bookkeeping_api16_oracle.ts"

VOUCHER_ACCOUNTS = [
  *("1220", "1510", "1686", "1710", "1910", "1930", "1940", "2440", "2610", "2611", "2614", "2615", "2624", "2631", "2640", "2641", "2645", "2647"),
  *("2650", "2890", "3001", "3308", "3740", "3960", "4010", "4531", "4535", "4545", "4598", "5410", "6570", "7010", "7960", "8311", "8436", "541", ""),
]
MONEY: list[object] = [0.01, 1.005, 25, 100, 100.01, 195.7, 250, 1000, 10158.48, "135.30", "250", 0, None, -40, 0.1, 0.2]
KINDS = ["eu_goods", "eu_services", "non_eu_services", "domestic_services"]
TREATMENTS = [
  *("reverse_charge_eu_goods", "reverse_charge_eu_services", "reverse_charge_non_eu_services", "reverse_charge_domestic"),
  *("standard_25", "import_goods", "triangulation_eu_goods", "exempt"),
]
LINE_ACCOUNTS = ["1930", "2440", "2614", "2645", "4010", "4056", "4415", "4425", "4426", "4512", "4531", "4535", "4539", "4545", "4598", "5410", "6540", "7010"]
NAMES = [
  *("Inköp av tjänster från ett land utanför EU, 25 % moms", "Purchases of services from a country outside the EU, 25%", "Impo tj utanf EU 25%"),
  *("Förråd - studio och location", "Säkerhet", "Inköp av tjänster från ett lan", "Omvänd moms", "OMVÄND", "Sverige 25%", "SV varor", "svets", ""),
  *(
    "Reverse charge",
    "Countryside",
    "eu",
    "EU-varor",
    "neutral",
    "impo",
    "import",
    "impost",
    "impö",
    "Förvärv",
    "FÖRVÄRV",
    "fran annat",
    "ifr annat",
    "åfr annat",
  ),
  *("fr annat land", "EGna", "eg", "äeu", "euä", "Byggmoms", "UEU"),
]


def main() -> None:
  rng = random.Random(1602)
  vouchers = [
    [
      {"account_number": rng.choice(VOUCHER_ACCOUNTS), "debit_amount": debit, "credit_amount": credit}
      for debit, credit in ((rng.choice(MONEY), 0) if rng.random() < 0.55 else (0, rng.choice(MONEY)) for _ in range(rng.randint(1, 5)))
    ]
    for _ in range(4000)
  ]

  def code() -> object:
    draw = rng.random()
    if draw < 0.45:
      return None
    if draw < 0.5:
      return {"kind": rng.choice(["import", "eu_goods"]), "rate": rng.choice([0.2, 0, 0.25])}
    return {"kind": rng.choice(KINDS), "rate": rng.choice([0.25, 0.25, 0.12, 0.06])}

  expansions = []
  for _ in range(4000):
    lines = []
    for _ in range(rng.randint(1, 4)):
      amount = rng.choice([0, 0.01, 0.02, 33.33, 333.33, 1000, 1234.565, 1e-7, round(rng.uniform(1, 9e5), 2)])
      debit_side = rng.random() < 0.6
      lines.append(
        {
          "account_number": rng.choice(LINE_ACCOUNTS),
          "debit_amount": amount if debit_side else 0,
          "credit_amount": 0 if debit_side else amount,
          "vat_code": code(),
          **({"line_description": "Licens"} if rng.random() < 0.3 else {}),
        }
      )
    configured = rng.sample([a for a in LINE_ACCOUNTS if a[0] in "456"], rng.randint(0, 4))
    rows = [
      {"account_number": a, "default_vat_treatment": rng.choice(TREATMENTS), "default_vat_rate": rng.choice([None, 0.25, "0.12", 0.06, 0])}
      if a in configured
      else {"account_number": a, "default_vat_treatment": None, "default_vat_rate": None}
      for a in LINE_ACCOUNTS
    ]
    names = {a: rng.choice(NAMES) for a in rng.sample(LINE_ACCOUNTS, 9)} if rng.random() < 0.5 else None
    expansions.append([lines, rows, names])

  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)

    def out(name: str) -> Path:
      return OUT / f"api16_{name}.expected.json.gz"

    record(ORACLE, "plausibilityCase", [[v] for v in vouchers], out("voucher_plausibility"), tmp)
    record(ORACLE, "expandCase", expansions, out("expand_vat_codes"), tmp)
    record(ORACLE, "formPostsCase", [[lines, rows] for lines, rows, _ in expansions], out("form_posts"), tmp)
    record(ORACLE, "basisNameCase", [[name] for name in NAMES], out("names_reverse_charge_basis"), tmp)
    record(ORACLE, "boxOfCase", [[f"{n:04d}"] for n in range(1000, 10_000)] + [[""], ["26"]], out("box_for_account"), tmp)


if __name__ == "__main__":
  main()
