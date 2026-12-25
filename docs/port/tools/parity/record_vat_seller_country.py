"""Re-record the seller country parity fixtures from Accounted's src/lib/vat/seller-country.ts (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                 # once: the Accounted copy and its node_modules
  python3 docs/port/tools/parity/record_vat_seller_country.py     # writes the *.expected.json.gz files

`seller_country`, `swedish_vat_number_abroad`, `country_from_address` and `looks_foreign`: the exports over seeded sellers
whose address is built from streets, postcodes, towns, country names and codes in every order, contact details and noise
(other scripts, dotted codes, slashes, words that contain a country's name). The recorder stops if a source or a region is
not among the results. The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte
for byte.
"""

import gzip
import json
import random
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/vat"
MODULE = "src/lib/vat/seller-country.ts"
SEED = 20261224

VAT = [
  *(None, "", "SE556677889901", "SE502012345601", "se 556677-889901", "SE5566778899", "SESL000D", "SE", "IE3668997OH", "EL094014201", "GR094014201"),
  *("XI123456789", "GB123456789", "NO923609016MVA", "DE123456789", "DE12", "CHE-123.456.789 MWST", "123456789", "FR 12 345678901", "ATU12345678"),
]
IBAN = [None, None, "", "DE89 3704 0044 0532 0130 00", "SE45 5000 0000 0583 9825 7466", "ch93 0076 2011 6238 5295 7", "DE89", "5050-1055", "GB29NWBK60161331926819"]
ORG = [None, None, "", "556677-8899", "5566778899", "165566778899", "16556677-8899", "556677 8899", "HRB 12345", "55667788990"]
STREETS = [
  *("Storgatan 1", "Box 12", "12 Harbour Road, Unit 4", "1 Ireland Ave", "Danmark 1", "c/o Israel Andersson", "Kina 5", "1 Example Road"),
  *("Hauptstr. 1", "Norrvägen 3", "Oxford Street 1", "Rhode Island Blvd 2", "Drottninggatan 5", "Vasaplan 2", "1 Finlandsgatan", "Nya Zeeland 4"),
]
TOWNS = [
  *("111 22 Stockholm", "10117 Berlin", "DE 10117 Berlin", "SE-111 22 Stockholm", "SE11122 Lund", "San Francisco, CA 94107", "Austin, Texas 78701"),
  *("Atlanta, Georgia 30303", "Atlanta, GA. 30303-1234", "London EC1A 1BB", "Santa Fe, New Mexico 87501", "Göteborg", "Singapore 123456", "Dublin 18"),
  *("Long Island City, NY 11101", "Malmö 2 tr", "Riyadh 12345", "Belfast", "Tel Aviv", "", "Boston, ma 02110", "Cupertino, CA 95014 USA"),
]
COUNTRIES = [
  *("", "", "Sverige", "SWEDEN", "Sweden", "SE", "DE", "UK", "U.K.", "U.A.E.", "USA", "U.S.A.", "United States of America", "United States", "Norge"),
  *("Norway (NO)", "Schweiz/Suisse", "Germany - DE", "Northern Ireland", "Ireland", "Island", "Iceland", "Österreich", "España", "Malaysia"),
  *("50000 Malaysia", "Ireland D02 X285", "United Kingdom SW1A 1AA", "Netherlands 1011 AB.", "USA 95014-2083", "Danmark", "danmark", "Frankrike"),
  *("مصر", "١١٥١١ مصر", "日本", "Türkiye", "Turkiye", "Curaçao", "Saint Kitts & Nevis", "Norge AB", "Norgesgatan", "xNorge", "éNorge", "Polska", "ZZ"),
  *("BG 5050-1055", "4 tr", "PG 12 34 56-7", "Pl 3", "Hong Kong SAR", "Czechia", "Holland", "Förenta staterna", "Republic of Korea", "Taiwan"),
]
CONTACTS = [
  *("Tel +65 6123 4567", "+65 6123 4567", "Ph. (555) 123", "billing@example.com", "www.example.com", "https://example.com/se", "VAT: SE502012345601"),
  *("Org.nr 556677-8899", "Email: a@b.se", "Tfn: 08-123 45 67", "E-post a@b.se", "webb example.se", "Taxi 1", "111 22", "Offices in Oslo, Norway", "-", "2 tr"),
]
CURRENCIES = ["SEK", "SEK", "SEK", "sek", " SEK ", "USD", "EUR", "", None, "kr", "KR"]

type Case = dict[str, list[Any]]


def _address(rng: random.Random) -> str | None:
  if rng.random() < 0.05:
    return rng.choice([None, "", "  ", "\n"])
  parts = [rng.choice(STREETS), rng.choice(TOWNS), rng.choice(COUNTRIES)]
  if rng.random() < 0.15:
    rng.shuffle(parts)
  parts += rng.sample(CONTACTS, rng.choice([0, 0, 0, 1, 1, 2]))
  text = parts[0]
  for part in parts[1:]:
    text += rng.choice([", ", ", ", "\n", " ", ",", " , ", "\r\n", "\u00a0"]) + part
  return rng.choice(["", "", "", " ", "\ufeff"]) + text + rng.choice(["", "", "", " ", ".", ",", "\n"])


def _seller(rng: random.Random) -> dict[str, Any]:
  seller = {"address": _address(rng)}
  if rng.random() < 0.6:
    seller["vatNumber"] = rng.choice(VAT)
  if rng.random() < 0.3:
    seller["iban"] = rng.choice(IBAN)
  if rng.random() < 0.3:
    seller["orgNumber"] = rng.choice(ORG)
  return seller


def record(export: str, cases: list[Case], name: str) -> list[Any]:
  out = OUT / f"{name}.expected.json.gz"
  with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
    json.dump({"cases": cases}, f, ensure_ascii=False)
  subprocess.run(["node", str(RUN), MODULE, export, f.name, "--out", str(out)], check=True)
  return [case["result"] for case in json.loads(gzip.decompress(out.read_bytes()))["cases"]]


def main() -> None:
  rng = random.Random(SEED)
  results = record("sellerCountry", [{"args": [None]}, *({"args": [_seller(rng)]} for _ in range(4000))], "seller_country")
  missing = {"vat_number", "iban", "org_number", "address", None} - {r["source"] for r in results}
  missing |= {"se", "eu", "non_eu"} - {r["region"] for r in results}
  if missing:
    raise SystemExit(f"no recorded case has {missing}")
  abroad = [{"args": [{"vatNumber": "SE502012345601", "address": _address(rng)}]} for _ in range(4000)]
  record("swedishVatNumberAbroad", abroad, "swedish_vat_number_abroad")
  record("countryFromAddress", [{"args": [_address(rng)]} for _ in range(2000)], "country_from_address")
  record("looksForeign", [{"args": [{"currency": rng.choice(CURRENCIES), "address": _address(rng)}]} for _ in range(1000)], "looks_foreign")


if __name__ == "__main__":
  sys.exit(main())
