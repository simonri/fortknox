"""Record the WooCommerce store-address, order-currency and order-mapping fixtures from Accounted (PLAN §6.2).

docs/port/tools/parity/setup.sh                                 # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_webshops_woocommerce.py   # writes webshops/wooStoreUrl, wooOrderCurrency and wooRows"""

import itertools
import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/webshops"

SCHEMES = ["", "https://", "HTTPS://", "http://", "ftp://", "https:/", "https:\\\\"]
USERS = ["", "@", ":@", "user@", "user:pass@"]
HOSTS = [
  "shop.example.se", "Shop.Example.SE", "blåbär.se", "xn--blbr-noae.se", "shop.se:443", "shop.se:8443", "shop.se:0443", "shop.se:99999", "shop.se.",
  "localhost", "foo.localhost", "intranet.local", "db.internal", "internal", "127.0.0.1", "0x7f.1", "2130706433", "10.0.0.5", "11.0.0.5",
  "172.15.1.1", "172.16.1.1", "172.31.1.1", "172.32.1.1", "192.168.1.1", "192.169.1.1", "169.254.169.254", "0.0.0.0", "[::1]", "1.2.3.4.5", "a b.se", "",
]  # fmt: skip
PATHS = ["", "/", "//", "/butik", "/butik/", "/a/../b//", "/./å ä/", "\\butik\\", "/?", "?", "/?a=1", "#", "/#", "/##", "/#frag", "/?#", "/%7Ebutik/", "/a;b='c'"]
EXTRA = ["   ", "\ufeff shop.se\u2003", "\tshop.se\n", "sho\tp.se", "mailto:x@y.se", "shop", "https://", "//shop.se", "https:shop.se", "ſhop.se"]

CURRENCIES = ["SEK", "sek", " Sek ", "KR", "ABC", "kr", "kr.", "KR.", " kr ", "&#107;&#114;", "&#x6b;&#X72;", "&#107;&#114;&#46;", "&nbsp;kr&nbsp;",
  "&euro;", "&EURO;", "&pound;", "&yen;", "&cent;", "&dollar;", "&amp;", "&bogus;", "&#0;", "&#99999999;", "&#36;", "&#122;&#322;", "&#67;&#72;&#70;",
  "€", "$", "£", "¥", "₩", "zł", "Kč", "Ft", "R$", "CA$", "US$", "NT$", "F\u202fCFA", "F CFA", "FCFA", "nkr", "dkr", "ikr", "lei", "L", "Rs", "", "&#32;"]  # fmt: skip
STORES = ["SEK", "sek", " NOK ", "DKK", "ISK", "EUR", "USD", "GBP", "CHF", "PLN", "CZK", "HUF", "BRL", "CAD", "AUD", "TWD", "XOF", "XAF", "RON", "JPY", "CNY",
  "KRW", "INR", "LKR", "ABC", "kr", "", None]  # fmt: skip


RATES = [25, 25, 25, 12, 6, 7, 19, 25.5, 5.5]
JUNK = ["nope", "", "12,50", "1e3", "-15.005", "0", "0.00", None]


def part(rng: random.Random, lines: dict[int, dict[str, Any]], sign: int = 1) -> dict[str, Any]:
  """A line, shipping line or fee. Its tax rate is one of `lines` (the order's tax_lines, added here), sometimes hidden."""
  net = sign * rng.randint(0, rng.choice([300, 50_000, 900_000])) / 100
  rate = rng.choice([0, *RATES])
  tax = round(net * rate / 100, 2) + rng.choice([0] * 9 + [0.01])
  money: dict[str, Any] = {"total": f"{net:.2f}" if rng.random() < 0.97 else rng.choice(JUNK), "total_tax": f"{tax:.2f}"}
  style = rng.random()
  if style < 0.6 and rate:
    rate_id = RATES.index(rate) + 1
    lines[rate_id] = {"rate_id": rate_id, "tax_total": "0", "shipping_tax_total": "0", **({"rate_percent": rate} if rng.random() < 0.95 else {})}
    money["taxes"] = [{"id": 99, "total": ""}] * (rng.random() < 0.1) + [{"id": rate_id, "total": money["total_tax"]}]
  elif style < 0.9:
    money["taxes"] = []
  return money


def order(rng: random.Random) -> list[Any]:
  """[order, refunds]"""
  tax_lines: dict[int, dict[str, Any]] = {}
  items = [{"id": i, "name": f"Vara {i}", "quantity": rng.choice([1, 2, 0.5, 9]), **part(rng, tax_lines, rng.choice([1] * 9 + [-1]))} for i in range(rng.choice([0, 1, 1, 2, 5]))]
  shipping = [{"method_title": rng.choice(["PostNord", "", None]), **part(rng, tax_lines)} for _ in range(rng.choice([0, 1, 2]))]
  fees = [{"name": rng.choice(["Avgift A", "", None]), **part(rng, tax_lines, rng.choice([1, -1]))} for _ in range(rng.choice([0, 0, 1]))]
  hidden = rng.random() < 0.05
  if hidden:
    for row in (*items, *shipping, *fees):
      row |= {"total_tax": "", "taxes": []}
  total = rng.randint(1, 900_000) / 100
  day, clock = f"2026-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}", rng.choice(["21:59:59", "22:00:00", "22:59:59", "23:00:00", "10:00:00"])
  refunds = [
    {
      "id": rng.randint(1, 10**9), "reason": "", "date_created_gmt": f"{day}T{clock}",
      "amount": f"{rng.randint(1, int(total * 100)) / 100:.2f}" if rng.random() < 0.9 else rng.choice(JUNK),
      "line_items": rng.choice([[], [], [{"id": i, **part(rng, tax_lines, -1)} for i in range(rng.randint(1, 3))]]),
    }
    for _ in range(rng.choice([0, 1, 1, 2]))
  ]  # fmt: skip
  company = rng.choice(["Bolaget AB", "Bolaget AB 556677-8899", "5566778899 AB", "556677\u00a08899", "", None])
  billing = {
    "first_name": rng.choice(["Anna", " Anna", "", None]), "last_name": rng.choice(["Ek", "Ek ", "", None]), "company": company, "email": rng.choice(["a@b.se", ""]),
    "address_1": rng.choice([" Gatan 1 ", "", 12, None]), "address_2": rng.choice(["\u00a0", "c/o Ek"]), "postcode": rng.choice(["111 22", 11122]),
    "city": "Lund", "country": rng.choice(["SE", "dk", "", None]),
  }  # fmt: skip
  meta = [{"key": rng.choice(["_billing_org_nr", "Organisationsnummer", "orgnummer", "ORG.NR", "or\u0261nr", "phone"]), "value": rng.choice(["5566778899", "556677 8899", 5566778899, "x"])}]
  row: dict[str, Any] = {
    "id": rng.randint(1, 10**9), "number": f"W-{rng.randint(1, 9999)}", "status": rng.choice(["processing", "completed", "pending", "refunded", "cancelled", "failed", "trash"]),
    "currency": rng.choice(["SEK", "sek", "EUR", "&#107;&#114;", "kr", "SEK", "SEK", "&euro;"]),
    "total": f"{total:.2f}" if rng.random() < 0.95 else rng.choice(JUNK), "total_tax": f"{total / 5:.2f}" if rng.random() < 0.9 else rng.choice(JUNK),
    "date_created_gmt": f"{day}T{clock}{rng.choice(['', '', 'Z'])}", "date_paid_gmt": rng.choice([f"{day}T{clock}", f"{day}T{clock}", None, "igar"]),
    "payment_method": rng.choice(["stripe", ""]), "payment_method_title": rng.choice(["Kort", ""]), "transaction_id": rng.choice(["pi_1", ""]),
    "refunds": [{"id": r["id"], "reason": "", "total": f"-{r['amount']}"} for r in refunds],
    "line_items": items, "shipping_lines": shipping, "fee_lines": fees, "tax_lines": list(tax_lines.values()), "billing": billing, "meta_data": meta,
  }  # fmt: skip
  for key in ("line_items", "shipping_lines", "fee_lines", "tax_lines", "billing", "meta_data"):
    if rng.random() < 0.03:
      del row[key]
  return [row, refunds]


def record(export: str, cases: list[list[Any]]) -> None:
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "input.json"
    inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
    out = OUT / f"woo{export[0].upper()}{export[1:]}.expected.json.gz"
    command = ["node", str(HERE / "run.mjs"), "parity:webshops_woocommerce_oracle.ts", export, str(inputs), "--out", str(out)]
    subprocess.run([*command, "--conditions", "react-server"], check=True)


def main() -> None:
  addresses = ["".join(parts) for parts in itertools.product(SCHEMES, USERS, HOSTS, PATHS)]
  record("storeUrl", [[address] for address in [*addresses, *EXTRA]])
  codes = subprocess.run(["node", "-e", "console.log(Intl.supportedValuesOf('currency').join(' '))"], check=True, capture_output=True, text=True).stdout.split()
  record("orderCurrency", [[raw, store] for raw in CURRENCIES for store in [*STORES, *codes]] + [[code, "SEK"] for code in codes])
  rng = random.Random(20261229)
  record("rows", [order(rng) for _ in range(3000)])


if __name__ == "__main__":
  main()
