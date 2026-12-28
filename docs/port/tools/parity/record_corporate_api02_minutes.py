"""Record the corporate.api.02 (part 2) fixtures from Accounted (PLAN §6.2), as record_corporate_api02_ku31_xml.py does for part 1.

  docs/port/tools/parity/setup.sh                                     # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_corporate_api02_minutes.py  # writes the minutes_*.expected.json.gz

Seeded random cases: every decision kind with terms present, absent, zero and (rarely) invalid; meetings of every kind."""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/corporate"

IDS = [f"{n}{n}{n}{n}{n}{n}{n}{n}-1111-4111-8111-111111111111" for n in range(1, 6)]
NAMES = ["Anna Ek", "Bo Ek", "Cia Berg-Åström", "Holding AB", " Dan <Ek> & Co "]
AMOUNTS = [0, 1, 49.5, 1234.5, 50_000, 1_234_567.891, 0.005]
SIGNED = [*AMOUNTS, -12_345.67, -0.001]
COUNTS = [1, 500, 1000, 1_000_000]
DATE = "2027-05-31"
BOARD_ROLES = ["styrelseledamot", "styrelseordforande", "styrelsesuppleant"]
AUDITOR_ROLES = ["revisor", "huvudansvarig_revisor", "revisorssuppleant"]
TOPICS = ["oppnande", "val_ordforande", "rostlangd", "val_justerare", "kallelse", "dagordning", "framlaggande", "avslutande", "annat", None]
JUSTERING = [
  "named",
  "not_needed_holds_all_shares",
  "not_needed_single_member_board",
  "covered_by_board_signatures",
  "missing",
  "not_applicable",
]
OUTCOMES = ["bifallen", "avslagen", "bordlagd"]


def record(tmp: Path, export: str, cases: Iterable[list[Any]]) -> None:
  inputs = tmp / f"{export}.input.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  oracle = "parity:corporate_api02_minutes_oracle.ts"
  command = ["node", str(HERE / "run.mjs"), oracle, export, str(inputs), "--out", str(OUT / f"minutes_{export}.expected.json.gz")]
  subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


def some(rng: random.Random, **values: Any) -> dict[str, Any]:
  """The optional fields: sent, null or left out."""
  kept = {}
  for key, value in values.items():
    roll = rng.random()
    if roll < 0.65:
      kept[key] = value
    elif roll < 0.8:
      kept[key] = None
  return kept


def people(rng: random.Random, at_most: int, extra: Any = lambda: {}) -> list[dict[str, Any]]:
  return [{"name": name, **some(rng, party_id=rng.choice(IDS)), **extra()} for name in rng.sample(NAMES, rng.randint(0, at_most))]


def payload(rng: random.Random, kind: str) -> dict[str, Any]:
  amount, count = lambda: rng.choice(AMOUNTS), lambda: rng.choice(COUNTS)
  term = "intill slutet av nästa årsstämma"
  match kind:
    case "resultatdisposition":
      text = "Vinsten balanseras."
      terms = some(rng, available_amount=rng.choice(SIGNED), dividend_total=amount(), board_proposal_text=text, follows_board_proposal=rng.random() < 0.5)
      return {key: value for key, value in terms.items() if key != "follows_board_proposal" or value is not None} | (
        {"carried_forward": rng.choice(SIGNED)} if rng.random() < 0.5 else {}
      )
    case "utdelning":
      return {"amount_per_share": amount(), "share_count": count(), "total_amount": amount(), **some(rng, payment_date=DATE, share_class_code="A")}
    case "ansvarsfrihet":
      return {"persons": people(rng, 4, lambda: {"granted": rng.random() < 0.7} if rng.random() < 0.8 else {})}
    case "val_styrelse":
      return {"members": people(rng, 5, lambda: {"role": rng.choice(BOARD_ROLES)}), **some(rng, term=term)}
    case "val_revisor":
      auditors = people(rng, 3, lambda: {"role": rng.choice(AUDITOR_ROLES), **({"kind": "company", "org_number": "556000-0001"} if rng.random() < 0.4 else {})})
      return {"auditors": auditors, **some(rng, term=term), **({"no_auditor": True} if rng.random() < 0.15 else {})}
    case "arvoden":
      fees = {"board_fees": people(rng, 3, lambda: {"amount": amount()})} if rng.random() < 0.7 else {}
      return {**fees, **some(rng, board_fee_total=amount(), auditor_fee="enligt godkänd räkning")}
    case "andrad_bolagsordning":
      return some(rng, sections="§ 4 och § 5", new_wording="Aktiekapitalet ska vara lägst 25 000 kronor.")
    case "nyemission":
      return {"share_count": count(), "price_per_share": amount(), **some(rng, share_class_code="B", subscription_end="2027-06-30", payment_date=DATE)}
    case "fondemission":
      return {"amount": amount(), **some(rng, new_share_count=count(), source="fritt eget kapital")}
    case "minskning":
      return {"amount": amount(), **some(rng, purpose=rng.choice(["tackning_forlust", "aterbetalning", "fri_fond"]), cancelled_share_count=count())}
    case "optioner":
      return {"option_count": count(), "strike_price": amount(), **some(rng, exercise_end="2030-12-31", subscription_end=DATE)}
    case "aterbetalning_villkorat_tillskott":
      recipients = {"recipients": people(rng, 3, lambda: {"amount": amount()})} if rng.random() < 0.8 else {}
      return {"total_amount": amount(), **recipients, **some(rng, payment_date=DATE)}
    case "ovrigt":
      return {"topic": rng.choice(TOPICS)} if rng.random() < 0.95 else {}
  return {}


KINDS = [
  "faststallande_rr_br",
  "resultatdisposition",
  "utdelning",
  "ansvarsfrihet",
  "val_styrelse",
  "val_revisor",
  "arvoden",
  "andrad_bolagsordning",
  "nyemission",
  "fondemission",
  "minskning",
  "optioner",
  "aterbetalning_villkorat_tillskott",
  "ovrigt",
]


def meeting_kind(rng: random.Random) -> tuple[str, str]:
  kind = rng.choice(["arsstamma", "extra_stamma", "styrelsemote", "per_capsulam"])
  organ = {"styrelsemote": "styrelse", "per_capsulam": rng.choice(["styrelse", "bolagsstamma"])}.get(kind, "bolagsstamma")
  return kind, organ


def text_case(rng: random.Random, kind: str) -> list[Any]:
  meeting, organ = meeting_kind(rng)
  terms = payload(rng, kind)
  if rng.random() < 0.05:
    terms["personnummer"] = "nej"
  decision = {
    "kind": kind,
    "text": rng.choice(["Egen text.", " ", ""]) if rng.random() < 0.08 else None,
    "payload": terms,
    "outcome": rng.choice(OUTCOMES) if rng.random() < 0.1 else "bifallen",
  }
  ctx = {
    "kind": meeting,
    "organ": organ,
    "meeting_date": "2027-05-10",
    "kallelse_date": rng.choice([None, "2027-04-08"]),
    "kallelse_method": rng.choice([None, "e-post"]),
    "chair_name": rng.choice([None, "Anna Ek"]),
    "secretary_name": rng.choice([None, "Bo Ek"]),
    "adjuster_names": rng.choice([[], [], ["Cia Berg"], ["Cia Berg", "", "Dan Ek"]]),
    "justering": rng.choice(JUSTERING),
    "fiscal_period": rng.choice([None, {"period_start": "2026-01-01", "period_end": "2026-12-31"}]),
    "has_auditor": rng.random() < 0.5,
  }
  return [decision, ctx]


def effects_case(rng: random.Random) -> list[Any]:
  day = rng.choice(["2027-05-10", "2027-03-01", "2028-03-01"])
  roles = []
  for n in range(rng.randint(0, 6)):
    who = rng.randrange(5)
    name = rng.choice([NAMES[who], NAMES[who].upper()])
    roles.append(
      {
        "id": f"r{n}",
        "party_id": IDS[who],
        "role": rng.choice([*BOARD_ROLES, *AUDITOR_ROLES, "vd"]),
        "valid_from": rng.choice([None, "2020-01-10", day, "2027-05-09"]),
        "valid_to": rng.choice([None, None, None, day, "2026-12-31"]),
        "decision_id": rng.choice([None, "d0", "d1", "other"]),
        "details": rng.choice([None, {}, {"ended_by_decision_id": "d0"}, {"ended_by_decision_id": 1}]),
        "party": {"name": name} if rng.random() < 0.9 else None,
      }
    )
  decisions = []
  for n in range(rng.randint(0, 3)):
    kind = rng.choice(["val_styrelse", "val_styrelse", "val_revisor", "ovrigt"])
    terms = payload(rng, kind)
    if rng.random() < 0.05:
      terms["okand"] = 1
    decisions.append({"id": f"d{n}", "kind": kind, "outcome": rng.choice(["bifallen", "bifallen", "bifallen", "avslagen"]), "payload": terms})
  return [{"roles": roles}, decisions, day]


def minutes_case(rng: random.Random) -> list[Any]:
  kind, organ = meeting_kind(rng)
  voting_list = present = None
  if organ == "bolagsstamma" and rng.random() < 0.85:
    holders = []
    for name in rng.sample(NAMES, rng.randint(1, 4)):
      shares, here = rng.choice(COUNTS), rng.random() < 0.7
      proxy = rng.choice([None, "Ombud Ek"])
      holders.append({"party_id": IDS[0], "name": name, "kind": "person", "shares": shares, "votes": shares * 0.5, "present": here, "proxy_name": proxy})
    voting_list = {
      "as_of": "2027-05-10",
      "total_shares": sum(h["shares"] for h in holders),
      "total_votes": sum(h["votes"] for h in holders),
      "holders": holders,
    }
    here = [h for h in holders if h["present"]]
    present = {"holders": len(here), "shares": sum(h["shares"] for h in here), "votes": sum(h["votes"] for h in here)} if rng.random() < 0.9 else None
  decisions = [
    {
      "item_number": n + 1,
      "title": rng.choice(["Mötets öppnande", "Val av <styrelse> & revisor", "Utdelning"]),
      "text_rendered": rng.choice(["", "Mötet öppnades av Anna Ek.", "Rad ett.\nRad två med \"citat\"."]),
      "outcome": rng.choice(OUTCOMES),
      "votes_for": rng.choice([None, 0, 1000.5]),
      "votes_against": rng.choice([None, 0, 12_345]),
      "votes_abstained": rng.choice([None, 3]),
      "reservations": rng.choice([None, "", "Carl Ek reserverade sig."]),
    }
    for n in range(rng.randint(0, 4))
  ]
  view = {
    "kind": kind,
    "organ": organ,
    "sequence_number": rng.choice([None, 4]),
    "meeting_date": "2027-05-10",
    "meeting_time": rng.choice([None, "10:00"]),
    "place": rng.choice([None, "", "Kontoret"]),
    "is_digital": rng.random() < 0.4,
    "chair": rng.choice([None, {"party_id": IDS[0], "name": "Anna Ek"}]),
    "secretary": rng.choice([None, {"party_id": IDS[1], "name": "Bo Ek"}]),
    "adjusters": [{"party_id": IDS[2], "name": name} for name in rng.sample(NAMES, rng.randint(0, 3))],
    "voting_list": voting_list,
    "present": present,
    "attendees": [
      {
        "party_id": IDS[0],
        "name": name,
        "capacity": rng.choice(["aktieagare", "ombud", "styrelseledamot", "styrelsesuppleant", "vd", "revisor", "ovrig"]),
        "present": rng.random() < 0.6,
      }
      for name in rng.sample(NAMES, rng.randint(0, 4))
    ],
    "decisions": decisions,
    "signers": [
      {"party_id": IDS[0], "name": name, "role_label": "Ordförande och justerare", "has_email": True} for name in rng.sample(NAMES, rng.randint(0, 3))
    ],
  }
  company = {"name": rng.choice(["Test AB", "Ek & Berg <AB>"]), "org_number": rng.choice([None, "", "5561234567", "165561234567", "okänt"])}
  return [view, company, "2027-05-11"]


def csv_data(rng: random.Random) -> dict[str, Any]:
  texts = ["Anna Ek", "=SUM(A1)", "-Bo", "-5", "+46701234567", "@bo", 'Säg "hej"; tack', "rad\nbryt", "", None]

  def text() -> Any:
    return rng.choice(texts)

  shares = [1, 250, 1000]
  return {
    "holders": [
      {"name": text(), "identity": text(), "shares": rng.choice(shares), "votes": rng.choice([10, 0.5, 1234.25]), "capital_pct": rng.choice([33.33, 100]), "votes_pct": 66.67, "board_flag": rng.random() < 0.5}
      for _ in range(rng.randint(0, 3))
    ],
    "history": [
      {"event_number": n, "event_date": DATE, "entered_on": DATE, "kind_label": "Split", "text": text() or "", "voided": rng.random() < 0.3}
      for n in range(rng.randint(0, 3))
    ],
    "rows": [
      {
        "range_start": 1, "range_end": rng.choice(shares), "count": rng.choice(shares), "class_code": "A", "holder_name": text(), "identity": text(),
        "address": text(), "aktiebrev": rng.choice([None, "", "Nr 1 (2020-02-01)"]), "notes": rng.choice([[], ["Pant"], ["Pant", "=x"]]), "board_flag": rng.random() < 0.5,
      }
      for _ in range(rng.randint(0, 4))
    ],
  }  # fmt: skip


RECIPIENT_NAMES = ["Anna Maria Ek", "Ek", "", "  Bo\u00a0 Ek ", "x" * 60 + " " + "y" * 60, "a b\tc\nd"]
STORED = [
  None,
  "",
  "Vinsten balanseras.",
  "Styrelsen föreslår att årets resultat balanseras i ny räkning.",
  " Styrelsen föreslår att årets resultat balanseras i ny räkning.\n",
  "Styrelsen föreslår att vinstmedlen disponeras så att 30\u00a0000 kr delas ut och -1\u00a0036 kr balanseras i ny räkning.",
  "Styrelsen föreslår att vinstmedlen disponeras så att 30 000 kr delas ut och 0 kr balanseras i ny räkning. Tack.",
  "Styrelsen föreslår att vinstmedlen disponeras så att 3\ufeff0 kr delas ut och 0 kr balanseras i ny räkning.",
  "Styrelsen föreslår att vinstmedlen disponeras så att 3\u00850 kr delas ut och 0 kr balanseras i ny räkning.",
]


def main() -> None:
  rng = random.Random(20261229)
  address = {"line1": "Storgatan 1", "line2": None, "postal_code": "111 22", "city": "Stockholm", "country": None}
  parties = [None, {"address": None}, {"address": address}, {"address": {**address, "line1": None, "postal_code": None, "city": None}}]
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    record(tmp, "csv", [[csv_data(rng), view] for view in ("shares", "holders", "history") for _ in range(25)])
    record(tmp, "recipient", [[name, number, party] for name in RECIPIENT_NAMES for number in ("19800101-1234", "") for party in parties])
    record(tmp, "timestamp", [[iso] for iso in ("2027-01-10T08:30:05Z", "2027-07-01T22:59:59.999Z", "2026-12-31T23:00:00Z", "2027-03-28T01:00:00Z")])
    record(tmp, "text", [text_case(rng, kind) for kind in KINDS for _ in range(45 if kind in ("ovrigt", "resultatdisposition") else 22)])
    record(tmp, "effects", [effects_case(rng) for _ in range(200)])
    record(tmp, "sentence", [[stored, dividend] for stored in STORED for dividend in (0, 0.49, 0.5, 50_000, -5)])
    record(tmp, "minutes", [minutes_case(rng) for _ in range(120)])


if __name__ == "__main__":
  main()
