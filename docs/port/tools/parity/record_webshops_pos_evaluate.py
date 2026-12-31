"""Record the daily takings voucher fixture from Accounted (PLAN §6.2).

docs/port/tools/parity/setup.sh                                  # once: the Accounted copy and its node_modules
python3 docs/port/tools/parity/record_webshops_pos_evaluate.py   # writes webshops/posDayVouchers"""

import json
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/webshops"

METHODS = {
  "card": ["Card", "Visa"],
  "swish": ["Swish"],
  "cash": ["Kontant"],
  "gift_card": ["Presentkort"],
  "invoice": ["Card", "faktura"],
  "prepaid": ["Förskott"],
  "other": ["wechat", "Åhléns kort", ""],
}
RATES = [25, 25, 12, 12, 6, 0]
MAX_ROUNDINGS = [0, 0.01, 0.5, 1, 1, 1.005, 0.285, 10]
DEFAULT_MAX_ROUNDING = 1
"""ORE_ROUNDING_SETTLEMENT_MAX: what a day without a max_rounding of its own gets."""


def stored_settings(rng: random.Random) -> dict[str, Any]:
  """What pos_connections.settings holds: nothing, or a few keys of each map, some of them unmapped or no account."""
  if rng.random() < 0.25:
    return {}
  settings: dict[str, Any] = {
    "tender_accounts": {kind: rng.choice(["1689", "1580", "2421", "2420"]) for kind in ("invoice", "prepaid", "other") if rng.random() < 0.7},
    "revenue_accounts": {"0": rng.choice(["3004", "2421"])} if rng.random() < 0.7 else {},
    "vat_accounts": {},
    "max_rounding": rng.choice(MAX_ROUNDINGS),
  }
  if rng.random() < 0.15:
    settings["tender_accounts"][rng.choice(["card", "swish", "cash"])] = rng.choice([None, "x", "1930"])
  if rng.random() < 0.15:
    settings["revenue_accounts"][rng.choice(["25", "12", "6"])] = rng.choice([None, "3041"])
  if rng.random() < 0.15:
    settings["vat_accounts"][rng.choice(["25", "12", "6"])] = rng.choice([None, "2610"])
  if rng.random() < 0.2:
    settings |= {"tips_account": "2890", "rounding_account": "3741"}
  return settings


def vat_group(rate: float, net: float, vat: float) -> dict[str, Any]:
  return {"ratePercent": rate, "net": net, "vat": vat, "gross": round(net + vat, 2)}


def sales(rng: random.Random) -> list[dict[str, Any]]:
  groups = []
  for rate in rng.sample(RATES, k=rng.choice([0, 1, 1, 2, 3, 4])):
    rate = rng.choice([8.5, 100, 25.0]) if rng.random() < 0.04 else rate
    net = rng.choice([100, 0, 500, 1.005, round(rng.uniform(0, 30_000), 2), round(rng.uniform(0, 30_000), 2), round(-rng.uniform(0, 900), 2)])
    vat = rng.choice([0, 0.01]) if rng.random() < 0.05 else round(net * rate / 100, 2)
    groups.append(vat_group(rate, net, vat))
    if rng.random() < 0.1:
      groups.append(dict(groups[-1]))
    if rng.random() < 0.05:
      groups.append(vat_group(rate, -net, -vat))
  return groups


def tenders(rng: random.Random, total: float) -> list[dict[str, Any]]:
  """The day's total split over ways of paying: repeated ones, a refund in cash, and now and then two that cancel out."""
  rows: list[dict[str, Any]] = []

  def add(amount: float, kind: str | None = None) -> None:
    kind = kind or rng.choice(["card", "card", "card", "swish", "swish", "cash", "cash", *METHODS])
    rows.append({"kind": kind, "method": rng.choice(METHODS[kind]), "amount": round(amount, 3), "tips": 0, "receiptCount": 1})

  parts = rng.choice([1, 1, 2, 3, 5])
  if rng.random() < 0.15:
    kind, share = rng.choice(["invoice", "prepaid", "other", "card"]), round(total / 4, 2)
    add(share, kind)
    rows += [dict(rows[-1]) for _ in range(rng.choice([1, 2]))]
    total -= share * len(rows)
  for _ in range(parts - 1):
    share = rng.choice([100, 0, 0.1, 0.2, -50, round(total * rng.random(), 2)])
    add(share)
    total -= share
  add(total)
  if rng.random() < 0.05:
    add(80, "cash")
    add(-80, "cash")
  rng.shuffle(rows)
  return rows


def day(rng: random.Random, settings: dict[str, Any]) -> dict[str, Any]:
  groups = sales(rng)
  net, vat = (round(sum(group[key] for group in groups), 2) for key in ("net", "vat"))
  tips = rng.choice([0, 0, 0, 640, 50, 0.3, round(rng.uniform(0, 900), 2), -20])
  edge = settings.get("max_rounding", DEFAULT_MAX_ROUNDING)
  off = rng.choice([0, 0, 0, edge, edge, edge + 0.01, edge - 0.01, edge + 0.004, edge + 0.005, 0.4, 70]) * rng.choice([1, -1])
  return {
    "businessDate": "2026-09-30",
    "currency": "SEK",
    "sales": {"net": net, "vat": vat, "gross": rng.choice([0, net]) if rng.random() < 0.05 else round(net + vat, 2)},
    "vatGroups": groups,
    "tenders": [] if rng.random() < 0.03 else tenders(rng, net + vat + tips + off),
    "tips": tips,
    "issues": [{"code": "tips_counted_once", "message": "Kvitto 1: räknades en gång"}] * rng.choice([0, 0, 0, 0, 1, 2]),
  }


def case(rng: random.Random) -> list[Any]:
  settings = stored_settings(rng)
  return [day(rng, settings), settings]


def main() -> None:
  rng = random.Random(20261231)
  with tempfile.TemporaryDirectory() as tmp:
    inputs = Path(tmp) / "input.json"
    inputs.write_text(json.dumps({"cases": [{"args": case(rng)} for _ in range(4000)]}))
    out = OUT / "posDayVouchers.expected.json.gz"
    subprocess.run(
      ["node", str(HERE / "run.mjs"), "parity:webshops_pos_evaluate_oracle.ts", "posDayVouchers", str(inputs), "--out", str(out), "--conditions", "react-server"],
      check=True,
    )


if __name__ == "__main__":
  main()
