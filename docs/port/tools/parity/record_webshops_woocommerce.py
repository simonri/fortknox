"""Record the WooCommerce store-address and order-currency fixtures from Accounted (PLAN §6.2).

docs/port/tools/parity/setup.sh                                 # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_webshops_woocommerce.py   # writes webshops/wooStoreUrl and wooOrderCurrency"""

import itertools
import json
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


if __name__ == "__main__":
  main()
