"""What the import theater draws while an SIE import runs: the file's heaviest accounts and counterparties, capped so that
thousands of vouchers stay readable (port of src/lib/import/theater-model.ts)."""

from collections import Counter
from collections.abc import Mapping
from typing import Any, Literal

from api.bookkeeping.counterparty_template_format import format_counterparty_name
from api.bookkeeping.counterparty_templates import normalize_counterparty_name
from api.common.zod import js_trim

type TheaterBucket = Literal["tillgangar", "skulder", "intakter", "kostnader"]

MAX_ACCOUNTS = 14
MAX_COUNTERPARTIES = 12

# Voucher texts of the bookkeeping's own entries, which name no counterparty.
_INTERNAL_TEXTS = (
  "lön",
  "löner",
  "moms",
  "momsredovisning",
  "avskrivning",
  "avskrivningar",
  "omföring",
  "bokslut",
  "årets resultat",
  "ingående balans",
  "utgående balans",
  "öresavrundning",
  "rättelse",
)
_BUCKETS: tuple[TheaterBucket, ...] = ("tillgangar", "skulder", "intakter", "kostnader")


def bucket_of_account(account_number: str) -> TheaterBucket:
  match account_number[:1]:
    case "1":
      return "tillgangar"
    case "2":
      return "skulder"
    case "3":
      return "intakter"
    case _:
      return "kostnader"


def _counterparty_key(description: str) -> str | None:
  text = js_trim(description)
  if not text or text.lower().startswith(_INTERNAL_TEXTS):
    return None
  key = normalize_counterparty_name(text)
  return key if len(key) >= 3 else None


def _counter_account(voucher: Mapping[str, Any]) -> str | None:
  """The account of the voucher's largest amount apart from the bank and supplier debt legs, the first one in a tie."""
  lines = [line for line in voucher["lines"] if not line["account"].startswith(("19", "24"))]
  return max(lines, key=lambda line: abs(line["amount"]))["account"] if lines else None


def build_theater_model(parsed: Mapping[str, Any]) -> dict[str, Any]:
  """buildTheaterModel: the TheaterModel the web draws. A counterparty is a voucher text seen at least twice, drawn at the
  account its vouchers are most often booked on. Equal weights keep the file's order."""
  names = {account["number"]: account["name"] for account in parsed["accounts"]}
  weights = Counter[str](line["account"] for voucher in parsed["vouchers"] for line in voucher["lines"])
  buckets = Counter[TheaterBucket]()
  for number, weight in weights.items():
    buckets[bucket_of_account(number)] += weight

  sightings = Counter[str]()
  counter_accounts: dict[str, Counter[str]] = {}
  for voucher in parsed["vouchers"]:
    key = _counterparty_key(voucher["description"])
    if key is None:
      continue
    sightings[key] += 1
    accounts = counter_accounts.setdefault(key, Counter())
    if account := _counter_account(voucher):
      accounts[account] += 1
  recurring = [(key, weight) for key, weight in sightings.most_common() if weight >= 2]

  header = parsed["header"]
  return {
    "companyName": header.get("companyName") or "",
    "years": [{"start": year["start"], "end": year["end"]} for year in sorted(header["fiscalYears"], key=lambda year: year["start"])],
    "buckets": [{"id": bucket, "weight": buckets[bucket]} for bucket in _BUCKETS if buckets[bucket]],
    "accounts": [
      {"number": number, "name": names.get(number, ""), "bucket": bucket_of_account(number), "weight": weight}
      for number, weight in weights.most_common(MAX_ACCOUNTS)
    ],
    "counterparties": [
      {
        "name": format_counterparty_name(key),
        "account": next((account for account, _ in counter_accounts[key].most_common(1)), ""),
        "weight": weight,
      }
      for key, weight in recurring[:MAX_COUNTERPARTIES]
    ],
    "totalVouchers": len(parsed["vouchers"]),
    "totalCounterparties": len(recurring),
  }
