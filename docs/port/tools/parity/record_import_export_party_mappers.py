"""Record the customer and supplier mappers' parity fixtures from Accounted (PLAN 6.2; import_export.api.03).

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy
  python3 -I docs/port/tools/parity/record_import_export_party_mappers.py  # writes import_export/*.expected.json.gz

| Fixture (under import_export/) | TS (import_export_party_mappers_oracle.ts)             | Python                        |
| ------------------------------ | ------------------------------------------------------ | ----------------------------- |
| map_customer                   | entity-mapper.ts#mapCustomer and the type inference    | entity_mapper.map_customer    |
| map_supplier                   | entity-mapper.ts#mapSupplier                           | entity_mapper.map_supplier    |
| provider_dtos                  | src/lib/providers/<provider>/mapper.ts, one per wire   | tests/import_export/provider_dtos.py, and the provider mappers once ported |

Deterministic: a re-record against the same Accounted commit reproduces every file byte for byte.
"""

import json
import os
import random
import runpy
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
TESTS = HERE.parents[3] / "services/api/src/api/tests"
OUT = TESTS / "parity/import_export"
NUMBERS = (
  """556055-1234 5560551234 16556677-8899 165560551234 556677889901 SE556677889901 556677889902 836677889901 930722-3207 19121212-1212
19850101-1234 850161-1234 850101 850101-123 19850101+1234 12345678 HRB-1234 DE123 1234567890 9999999999 202100-5489 --""".split()
  + ["", " 556055 1234 ", "x" * 99, "x" * 100, "se 5566778899 01"]
)
COUNTRIES = [
  "SE",
  "se",
  " SE ",
  "Sverige",
  "SWEDEN",
  "SWE",
  "Tyskland",
  "Germany",
  "DE",
  "EL",
  "GR",
  "Danmark",
  "Norge",
  "NO",
  "GB",
  "UK",
  "USA",
  "Argentina",
  "",
  "  ",
  "Österrike",
  "XX",
  "DEU",
]
VATS = ["SE556055123401", "se556055123401", "DE123456789", "EL123456789", "GB123456789", "NO123", "", "  ", "5"]
NAMES = [
  "Kund AB",
  "Acme GmbH",
  "Acme GmbH.",
  "Gmbhsson",
  "ag",
  "Foo Ltd",
  "Foo Limited ",
  "Bar Inc.",
  "Baz A/S",
  "Qux B.V.",
  "Q S.r.l.",
  "Lag",
  "Oy",
  "Firma Oyj",
  "Corp Corp",
  "",
  "Dac dac",
]
TERMS = [0, 10, 30, 365, 366, -1, 10.5, 14]
KUNDNUMMER = ["1001", "  12 ", "", "   ", "9" * 32, "9" * 33, "K-1"]
RAW_NUMBERS = [*KUNDNUMMER, 17, 5.5, 1e21, 0, None, True]


def run(export: str, cases: list[list[object]], name: str, tmp: Path) -> None:
  inputs = tmp / f"{name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  out = OUT / f"{name}.expected.json.gz"
  # Any key: the oracle decrypts what it encrypted.
  env = {**os.environ, "TZ": "UTC", "PERSONNUMMER_ENCRYPTION_KEY": "ab" * 32}
  module = "parity:import_export_party_mappers_oracle.ts"
  subprocess.run(["node", str(HERE / "run.mjs"), module, export, str(inputs), "--out", str(out)], check=True, env=env)


def maybe(rng: random.Random, share: float, key: str, value: object) -> dict[str, object]:
  return {key: value} if rng.random() < share else {}


def party(rng: random.Random) -> dict[str, object]:
  identifications = []
  if rng.random() < 0.15:
    identifications.append({"schemeId": rng.choice(["SE:VAT", "vat", "VATX", "GLN"]), "id": rng.choice(["SE850101123401", " "])})
  if rng.random() < 0.65:
    identifications.append({"schemeId": "SE:ORGNR", "id": rng.choice(NUMBERS)})
  address = maybe(rng, 0.7, "countryCode", rng.choice(COUNTRIES)) | maybe(rng, 0.7, "streetName", rng.choice(["Storgatan", ""]))
  address |= maybe(rng, 0.4, "buildingNumber", "4 B") | maybe(rng, 0.3, "additionalStreetName", rng.choice(["c/o X", ""]))
  address |= maybe(rng, 0.6, "postalZone", "111 22") | maybe(rng, 0.6, "cityName", "Stockholm")
  contact = maybe(rng, 0.6, "name", rng.choice(["Anna", ""])) | maybe(rng, 0.6, "email", "a@example.test") | maybe(rng, 0.6, "telephone", "08-1")
  result: dict[str, object] = {"name": rng.choice(NAMES), "identifications": identifications}
  result |= maybe(rng, 0.7, "postalAddress", address) | maybe(rng, 0.7, "contact", contact)
  return result | maybe(rng, 0.2, "legalEntity", maybe(rng, 0.8, "companyId", rng.choice(NUMBERS)))


def customer(rng: random.Random) -> list[object]:
  dto: dict[str, object] = {"id": "1", "customerNumber": rng.choice(KUNDNUMMER), "active": True, "party": party(rng)}
  dto |= maybe(rng, 0.6, "type", rng.choice(["company", "private"])) | maybe(rng, 0.25, "vatNumber", rng.choice(VATS))
  dto |= maybe(rng, 0.8, "defaultPaymentTermsDays", rng.choice(TERMS)) | maybe(rng, 0.4, "note", rng.choice(["Hej", ""]))
  dto |= maybe(rng, 0.4, "invoiceEmailCcAddresses", ["cc@example.test"]) | maybe(rng, 0.4, "invoiceEmailBccAddresses", [])
  raw = {key: rng.choice(RAW_NUMBERS) for key in ("customer_number", "customernumber", "customerNumber") if rng.random() < 0.6}
  dto |= maybe(rng, 0.8, "_raw", raw)
  return [dto, rng.choice(["fortnox", "visma", "briox", "bokio", "bjornlunden", "wint", None])]


def supplier(rng: random.Random) -> list[object]:
  dto: dict[str, object] = {"id": "1", "supplierNumber": "1", "active": True, "party": party(rng)}
  dto |= maybe(rng, 0.25, "vatNumber", rng.choice(VATS)) | maybe(rng, 0.4, "bankGiro", rng.choice(["5050-1055", ""]))
  dto |= maybe(rng, 0.3, "plusGiro", "4-2") | maybe(rng, 0.4, "clearingNumber", rng.choice(["8327-9", " 3300 ", ""]))
  accounts = ["1234567", "3300-1234567", "8327-9 123 456 789", " 8327 9 123 456", "33001234567", "3300-1234", "", "  "]
  dto |= maybe(rng, 0.7, "bankAccount", rng.choice(accounts))
  dto |= maybe(rng, 0.5, "iban", rng.choice(["DE89370400440532013000", "de89 3704 0044 0532 0130 00", "DE001234", ""]))
  dto |= maybe(rng, 0.5, "bic", rng.choice(["COBADEFFXXX", "cobadeff", "X", ""]))
  dto |= maybe(rng, 0.7, "defaultExpenseAccount", rng.choice(["4010", " 5410 ", "7699", "8410", "3010", "401", "40100", "", "abcd"]))
  dto |= maybe(rng, 0.7, "currencyCode", rng.choice(["SEK", "eur", " USD ", "JPY", "", "THB"]))
  dto |= maybe(rng, 0.8, "defaultPaymentTermsDays", rng.choice(TERMS)) | maybe(rng, 0.4, "note", rng.choice(["Hej", ""]))
  return [dto, rng.choice([[], ["4010"], ["4010", "5410", "7699", "8410", "3010"]])]


def main() -> None:
  OUT.mkdir(parents=True, exist_ok=True)
  rng = random.Random(20261226)
  wires = runpy.run_path(str(TESTS / "import_export/provider_wires.py"))["WIRES"]
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    run("customer", [customer(rng) for _ in range(3000)], "map_customer", tmp)
    run("supplier", [supplier(rng) for _ in range(2000)], "map_supplier", tmp)
    run("providerDto", [[mapper, wire] for mapper, wire in wires.values()], "provider_dtos", tmp)


if __name__ == "__main__":
  main()
