"""Re-record invoicing.api.23's delivery parity fixtures from Accounted (PLAN §6.2).

  docs/port/tools/parity/setup.sh                                    # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_invoicing_delivery.py        # writes the delivery_*.expected.json.gz files

Covers, through connect_delivery_oracle.ts: the delivery family of packages/connect-contract (the operation table, the package's
fixtures, and what each request and response schema answers over record_invoicing_collections' grid and the refinements' cases)
and lib/invoices/distribution/adapters/fake.ts walked through lookups, sends, replays and status reads. The inputs are seeded.
"""

import itertools
import random
from typing import Any

from record_invoicing_collections import grid, record, with_value

ORACLE = "parity:connect_delivery_oracle.ts"
SEED = 20261227


def _refinements(send: dict[str, Any], lookup: dict[str, Any]) -> list[list[Any]]:
  cases = []
  identifiers = (("5560125790", None), (None, "195001182046"), (None, None))
  for method, kind, (org, person), country in itertools.product(("post", "kivra", "einvoice_bank"), ("business", "private"), identifiers, ("SE", "NO")):
    debtor = {**send["debtor"], "kind": kind, "orgNumber": org, "personalNumber": person}
    debtor["address"] = {**debtor["address"], "countryCode": country}
    cases.append(["send", "request", {**send, "method": method, "debtor": debtor}])
    cases.append(["methods", "request", {**lookup, "method": method, "debtor": {"kind": kind, "orgNumber": org, "personalNumber": person}}])
  for field, value in (("dueDate", "2000-01-01"), ("claimVatAmount", 999999), ("claimRemaining", 999999)):
    cases.append(["send", "request", with_value(send, ("invoice", field), value)])
  for key in ("case-1", ""):
    cases.append(["send", "request", {**send, "followUp": {"caseIdempotencyKey": key, "reminderFeeAgreed": False}}])
  return cases


def _walks(rng: random.Random, send: dict[str, Any]) -> list[list[Any]]:
  def step(minute: float) -> list[Any]:
    kind = rng.randrange(6)
    if kind == 0:
      who = rng.choice(("business", "private"))
      debtor = {"kind": who, "orgNumber": rng.choice(("5560125790", "5561234567", None)), "personalNumber": rng.choice(("195001182046", "195001182040", None))}
      return [minute, "methods", {"method": rng.choice(("kivra", "einvoice_bank", "post")), "debtor": debtor}]
    if kind < 4:
      claim = rng.choice((1000, 1250.5, 99.99, 0.29))
      invoice = {**send["invoice"], "ref": rng.choice(("inv-1", "a.b.c")), "claimAmount": claim, "claimVatAmount": 0, "claimRemaining": claim}
      follow_up = rng.choice((None, {"caseIdempotencyKey": "case-1", "reminderFeeAgreed": False}))
      method = rng.choice(("post", "kivra", "einvoice_bank"))
      return [minute, "send", {**send, "idempotencyKey": f"d-{rng.randrange(4)}", "method": method, "invoice": invoice, "followUp": follow_up}]
    if kind == 4 and rng.random() < 0.3:
      return [minute, "status", {"deliveryRef": rng.choice(("nope", "fake.k", "fake.x.1.1", "fake.k.!.1", "fake.p.tzz1.1.extra", "", "real.k.t.1"))}]
    return [minute, "status", {"sent": rng.randrange(4)}]

  return [[[step(m) for m in sorted(rng.choice((0, 0.5, 1, 2.99, 3, 60)) for _ in range(rng.randint(1, 8)))]] for _ in range(200)]


def main() -> None:
  rng = random.Random(SEED)
  record("delivery_table", "table", [[]], ORACLE)
  fixtures = record("delivery_connect_fixtures", "fixtures", [[]], ORACLE)[0]["result"]
  cases = [[op, side, body] for op, both in fixtures.items() for side in ("request", "response") for body in grid(rng, both[side], 6)]
  record("delivery_contract_parse", "parse", cases + _refinements(fixtures["send"]["request"], fixtures["methods"]["request"]), ORACLE)
  record("delivery_fake_walk", "walk", _walks(rng, fixtures["send"]["request"]), ORACLE)


if __name__ == "__main__":
  main()
