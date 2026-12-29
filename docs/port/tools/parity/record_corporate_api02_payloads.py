"""Record the corporate.api.02 (part 3) fixtures from Accounted (PLAN §6.2): the terms of each kind of decision.

  docs/port/tools/parity/setup.sh                                       # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_corporate_api02_payloads.py  # writes two .expected.json.gz

corporate_api02_payloads_oracle.ts: every field of every kind, and of the people and companies a kind lists, with values inside, on
and outside its limits, of the wrong type and null; each field left out, an unknown field, and random mixes of several fields.
"""

import json
import os
import random
import subprocess
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/corporate"
UUID = "967b285e-2dcb-5661-91f6-68a799845858"

type Body = dict[str, Any]

LIMITS = [12, 20, 60, 200, 500, 4000, 8000]
TEXTS = ["", " ", " Text ", "å" * 5, "2026-02-28", "2026-02-30", "1026-02-28", UUID, UUID.upper(), "x", *("å" * n for n in LIMITS), *("å" * (n + 1) for n in LIMITS)]
ENUMS = ["person", "company", "styrelseledamot", "styrelseordforande", "styrelsesuppleant", "vd", "revisor", "huvudansvarig_revisor", "revisorssuppleant", "tackning_forlust", "aterbetalning", "fri_fond"]
NUMBERS = [0, 1, 1.5, -1, -0.01, 0.004, 1.005, 100, 1e9, 1e9 + 1, 1e13, 1e13 + 1, -1e13, -1e13 - 1, 1e16]
WRONG = [None, True, False, [], {}, [1], ["vd"], ["vd", "x"], ["vd"] * 6, ["vd"] * 7, {"a": 1}]
SCALARS = [*TEXTS, *ENUMS, *NUMBERS, *WRONG]

PARTY = {"party_id": UUID, "name": " Anna Ek "}
# A complete item of each list, and the most the list takes.
LISTS: dict[str, tuple[Body, int]] = {
  "persons": ({**PARTY, "roles": ["styrelseledamot", "vd"], "granted": False}, 50),
  "members": ({**PARTY, "role": "styrelseledamot"}, 30),
  "auditors": ({**PARTY, "kind": "company", "org_number": " 556677-8899 ", "role": "revisor"}, 10),
  "board_fees": ({**PARTY, "amount": 1000.5}, 30),
  "subscribers": ({**PARTY, "share_count": 10}, 100),
  "recipients": ({**PARTY, "amount": 0.1}, 50),
}
DAY = "2026-05-31"
# Every field of each kind, valid.
BASES: dict[str, Body] = {
  "faststallande_rr_br": {"fiscal_period_id": UUID, "annual_report_version_id": UUID},
  "resultatdisposition": {
    "fiscal_period_id": UUID,
    "follows_board_proposal": False,
    "available_amount": -5.5,
    "dividend_total": 100.25,
    "carried_forward": 0,
    "board_proposal_text": " Förslag ",
  },
  "utdelning": {"amount_per_share": 50, "share_count": 1000, "total_amount": 50000, "payment_date": DAY, "share_class_code": " A ", "fiscal_period_id": UUID},
  "ansvarsfrihet": {"fiscal_period_id": UUID, "persons": []},
  "val_styrelse": {"members": [], "term": "intill slutet av nästa årsstämma"},
  "val_revisor": {"auditors": [], "term": "ett år", "no_auditor": True},
  "arvoden": {"board_fees": [], "board_fee_total": 1.005, "auditor_fee": "enligt godkänd räkning"},
  "andrad_bolagsordning": {"sections": "§ 1", "new_wording": "Ny lydelse"},
  "nyemission": {"share_count": 10, "price_per_share": 2.5, "share_class_code": "B", "subscription_end": DAY, "payment_date": DAY, "subscribers": []},
  "fondemission": {"amount": 100, "new_share_count": 5, "source": "fritt eget kapital"},
  "minskning": {"amount": 100, "purpose": "fri_fond", "cancelled_share_count": 5},
  "optioner": {"option_count": 10, "strike_price": 12.34, "subscription_end": DAY, "exercise_end": DAY},
  "aterbetalning_villkorat_tillskott": {"total_amount": 100, "recipients": [], "payment_date": DAY},
  "ovrigt": {"topic": "oppnande"},
}


def variants(base: Body) -> list[Body]:
  """The body with each field at every value and left out, and with an unknown one."""
  out = [{**base, "personnummer": "850101-1234", "x": 1}, {**base, "extra": None}]
  for field in base:
    out.append({key: value for key, value in base.items() if key != field})
    out += [{**base, field: value} for value in SCALARS]
  return out


def cases() -> list[list[Any]]:
  rng = random.Random("corporate.api.02 payloads")
  out: list[list[Any]] = []
  for kind, base in BASES.items():
    out += [[kind, body] for body in (None, {}, [], "x", 1, base, *variants(base))]
    for _ in range(40):
      fields = rng.sample(list(base), rng.randint(1, len(base)))
      out.append([kind, {**base, **{field: rng.choice(SCALARS) for field in fields}}])
    for field in base:
      if field not in LISTS:
        continue
      item, most = LISTS[field]
      out += [[kind, {**base, field: [entry]}] for entry in (item, {}, None, "x", *variants(item))]
      out += [[kind, {**base, field: entries}] for entries in ([item] * most, [item] * (most + 1), [{"name": ""}] * (most + 1), [item, {**item, "name": " "}, {"x": 1}])]
  return out


def record(tmp: Path, export: str, args: list[list[Any]], out: Path) -> None:
  inputs = tmp / f"{export}.input.json"
  inputs.write_text(json.dumps({"cases": [{"args": a} for a in args]}))
  command = ["node", str(HERE / "run.mjs"), str(HERE / "corporate_api02_payloads_oracle.ts"), export, str(inputs), "--out", str(out)]
  subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


def main() -> None:
  with tempfile.TemporaryDirectory() as directory:
    record(Path(directory), "payload", cases(), OUT / "payloads_payload.expected.json.gz")
    record(Path(directory), "vocabulary", [[]], OUT / "payloads_vocabulary.expected.json.gz")


if __name__ == "__main__":
  main()
