"""Record the corporate.api.01 (part 1) fixtures from Accounted (PLAN §6.2): the request schemas of Bolaget, Avtal och åtaganden
and Starta aktiebolag, the vocabularies of their types, and the formation rules.

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_corporate_api01.py  # writes four .expected.json.gz

corporate_api01_oracle.ts: every field of every schema with values inside, on and outside its limits, of the wrong type and null,
each required field left out, an unknown field, random mixes of several fields, and the nested lists on their own.
"""

import gzip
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
UUID = "967b285e-2dcb-5661-91f6-68a799845858"

type Body = dict[str, Any]


def record(tmp: Path, export: str, cases: Iterable[list[Any]], out: Path) -> Any:
  inputs = tmp / f"{out.name}.input.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}))
  command = ["node", str(HERE / "run.mjs"), str(HERE / "corporate_api01_oracle.ts"), export, str(inputs), "--out", str(out)]
  subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})
  raw = gzip.decompress(out.read_bytes()) if out.suffix == ".gz" else out.read_bytes()
  return json.loads(raw)


LIMITS = [12, 20, 40, 50, 80, 100, 120, 160, 200, 254, 300, 400, 500, 1000, 2000, 4000, 8000]
TEXTS = ["", " ", " Text ", "Å", "2026-02-28", "2026-02-30", "2026-2-1", UUID, "1930", "1300", "1310", "1685", "1360", "1369", "2393", "2899", "09:30", "29:59", "30:00", "9:30", "SEK", "sek"]
NUMBERS = [0, 1, 2, 12, 13, 1.5, -1, -0.01, 0.004, 1.005, 100, 100.01, 999, 1000, 1999, 2026, 2100, 1_000_000, 1_000_001, 1e9, 1e9 + 1, 1e10, 1e10 + 1, 1e12, 1e12 + 1, 1e13, 1e13 + 1]
WRONG = [None, True, False, [], {}, [UUID], ["Anna", " "], [1], {"a": 1}]

PARTY = {"party_id": UUID, "name": " Anna ", "kind": "person", "org_number": "556677-8899"}
OWNERS = [
  [{"party_id": UUID, "extent": " 60 % ", "control": "votes"}],
  [{"party_id": UUID}] * 50,
  [{"party_id": UUID}] * 51,
  [{"party_id": "x", "control": "other_thing", "extra": 1}],
  [{"extent": "x" * 501}, None],
]
ALLOTMENTS = [
  [{**PARTY, "share_count": 1}],
  [{"share_count": 0}],
  [{"share_count": 1.5, "name": ""}],
  [{"name": "Anna"}],
  [{"share_count": 1}] * 200,
  [{"share_count": 1}] * 201,
  [{"share_count": 1, "personnummer": "x"}],
]
RECIPIENTS = [
  [{**PARTY, "amount": 100.5, "share_count": 0}],
  [{"amount": 0}],
  [{"amount": 1e12 + 1, "share_count": -1}],
  [{"amount": 1}] * 200,
  [{"amount": 1}] * 201,
  [{"amount": 1, "personnummer": "x"}, {}],
]
PRESENCE = [
  [{"party_id": UUID, "present": True, "proxy_name": " Ombud "}],
  [{"party_id": UUID, "present": False}] * 500,
  [{"party_id": UUID, "present": False}] * 501,
  [{"party_id": "x", "present": "ja"}],
]
ATTENDEES = [
  [{"party_id": None, "name": "Anna", "capacity": "guest", "present": True}],
  [{"name": "Anna", "capacity": "styrelseledamot", "present": True}, {"name": "", "capacity": "x"}],
  [{"name": "Anna", "capacity": "guest", "present": True}] * 101,
]
PERSON = {"id": "a", "type": "person", "name": "Test Testsson"}
COMPANY = {"id": "c", "type": "company", "name": "Holding AB", "orgNumber": "5595386219"}
PARTIES = [
  [PERSON],
  [COMPANY],
  [{**PERSON, "personnummer": " 19500118-2046 ", "personnummerLast4": "2046", "personnummerSealed": "ab", "email": "a@b.se", "shares": 500, "roles": ["ledamot", "vd"]}],
  [{**PERSON, "personnummerLast4": "20a6", "personnummerSealed": "x" * 401, "shares": -1, "roles": ["revisor"]}],
  [{**PERSON, "personnummerLast4": "204", "roles": ["ledamot"] * 5, "unknown": 1}],
  [{**COMPANY, "signatories": ["Anna", "x" * 121], "shares": 1.5, "controlledBy": ["a"] * 5}],
  [{"id": "", "type": "person", "name": "x"}, {"id": "x" * 41, "type": "company"}],
  [{"id": "a", "type": "robot"}, {"id": "a"}, None],
  [PERSON] * 12,
  [PERSON] * 13,
]
OBJECTS: dict[str, list[Any]] = {
  "owners": OWNERS,
  "allotments": ALLOTMENTS,
  "recipients": RECIPIENTS,
  "presence": PRESENCE,
  "attendees": ATTENDEES,
  "parties": PARTIES,
  "share_class_ids": [[UUID] * 20, [UUID] * 21, ["x"]],
  "adjuster_party_ids": [[UUID] * 10, [UUID] * 11, ["x"]],
  "adjuster_names": [["Anna"] * 10, ["Anna"] * 11, [""]],
  "payload": [{"amount_per_share": 10, "members": [{"name": "Anna", "role": "vd"}]}],
  "names": [["Test AB"], ["a", "b", "c", "d"], ["a", "b", "c", "d", "e"], ["x" * 121]],
  "address": [{"co": " c ", "street": "s", "postalCode": "11122", "city": "x"}, {"postalCode": "x" * 11, "extra": 1}, {"city": 1}],
  "contact": [{"name": "Anna"}, {"phone": "x" * 41}],
  "capital": [{"amount": 25_000}, {"amount": -1, "shares": 0}, {"amount": 1e9 + 1, "shares": 1e8 + 1}, {"shares": 1.5}],
  "auditor": [{"has": True, "name": " Revisorn "}, {"has": "ja"}],
  "tax": [{"expectedTurnover": 1, "expectedProfit": -5}, {"expectedTurnover": -1, "expectedProfit": -1e9 - 1}, {"ownerSalary": "never", "vatPeriod": "month"}],
}
# A body every required field of the schema is in; the other schemas take an empty one.
BASES: dict[str, Body] = {
  "ShareEventIn": {"kind": "overlatelse"},
  "ShareClassCreateIn": {"code": "A", "votes_per_share": 1},
  "ShareClassUpdateIn": {"share_class_id": UUID},
  "CompanyRoleCreateIn": {"role": "vd", "valid_from": "2026-01-01"},
  "CompanyRoleEndIn": {"company_role_id": UUID, "valid_to": "2026-01-01"},
  "CompanyRoleEndBody": {"valid_to": "2026-01-01"},
  "SignatoryRuleSetIn": {"rule_text": "Firman tecknas av styrelsen", "valid_from": "2026-01-01"},
  "BeneficialOwnersConfirmIn": {
    "assessed_on": "2026-01-01",
    "conclusion": "owners_identified",
    "owners": [{"party_id": UUID}],
    "family_aggregation_checked": True,
    "control_agreements": False,
  },
  "DividendCreateIn": {"decided_on": "2026-05-01", "decided_by": "arsstamma"},
  "ShareholderContributionCreateIn": {"promised_on": "2026-05-01", "amount": 1000},
  "CapitalChangeCreateIn": {"kind": "nyemission", "decided_on": "2026-05-01", "decided_by": "extra_stamma", "share_count": 100},
  "CreateMeetingIn": {"kind": "arsstamma", "meeting_date": "2026-05-01"},
  "UpdateMeetingIn": {"corporate_meeting_id": UUID},
  "RecordDecisionIn": {"corporate_meeting_id": UUID},
  "CapitalChangeBookBody": {"step": "payment", "date": "2026-05-01"},
  "LedgerDividendBody": {"decided_on": "2026-05-01", "decided_by": "arsstamma", "paid_on": "2026-05-02", "payout_entry_id": UUID, "recipients": [{"amount": 1}]},
  "OwnerLoanCreateBody": {"direction": "lends", "principal": 1000, "start_date": "2026-01-01"},
  "LoanInterestBody": {"income_year": 2026, "interest_amount": 100},
  "CreateAgreementBody": {"kind": "rental", "title": "Hyra"},
  "CreateSecurityBody": {"kind": "borgen", "description": "Borgen", "amount": 1000},
  "CreateGroupLinkBody": {"relation": "parent", "counterparty_name": "Moder AB"},
}
# The cross-field rules.
RULES: list[tuple[str, Body]] = [
  *(
    (f"{door}AgreementBody", {**BASES["CreateAgreementBody"], **extra})
    for door in ("Create", "Update")
    for extra in (
      {"starts_on": "2026-02-01", "ends_on": "2026-01-31"},
      {"starts_on": "2026-02-01", "ends_on": "2026-02-01"},
      {"amount": 100},
      {"amount": 0},
      {"amount": 100, "period": "monthly"},
      {"first_due_on": "2026-03-01", "ends_on": "2026-02-01", "starts_on": "2026-02-02", "amount": 1},
      {"first_due_on": "2026-03-01", "ends_on": "2026-02-01", "unknown": 1},
      {"starts_on": "2026-02-01", "ends_on": "2026-01-31", "title": ""},
      {"starts_on": "2026-02-01", "ends_on": "2026-01-31", "currency": 1},
    )
  ),
  *(
    (name, {**BASES.get(name.replace("Update", "Create"), {}), "valid_from": "2026-02-01", "valid_to": valid_to})
    for name in ("CreateSecurityBody", "UpdateSecurityBody", "CreateGroupLinkBody", "UpdateGroupLinkBody")
    for valid_to in ("2026-01-31", "2026-02-01", None)
  ),
]


def pool(field: str, options: list[Any]) -> list[Any]:
  texts = [*TEXTS, *("å" * n for n in LIMITS), *("å" * (n + 1) for n in LIMITS)]
  return [*options, *OBJECTS.get(field, []), *texts, *NUMBERS, *WRONG]


def schema_cases(fields: dict[str, list[list[Any]]]) -> list[list[Any]]:
  rng = random.Random("corporate.api.01 schemas")
  out: list[list[Any]] = []
  for name, shape in fields.items():
    base = BASES.get(name, {})
    out += [[name, body] for body in ({}, base, {**base, "personnummer": "850101-1234", "x": 1}, None, [], "x")]
    values = {field: pool(field, options) for field, options in shape}
    for field, candidates in values.items():
      out += [[name, {**base, field: value}] for value in candidates]
      if field in base:
        out.append([name, {key: value for key, value in base.items() if key != field}])
    for _ in range(25):
      chosen = rng.sample(list(values), min(len(values), rng.randint(2, 5)))
      out.append([name, {**base, **{field: rng.choice(values[field]) for field in chosen}}])
  return out + [[name, body] for name, body in RULES]


COMPLETE: Body = {
  "names": ["Testbolaget Nord AB", "Nordtest AB"],
  "description": "konsultverksamhet inom systemutveckling och drift av webbtjänster",
  "seat": "Stockholm",
  "address": {"street": "Testgatan 1", "postalCode": "111 22", "city": "Stockholm"},
  "contact": {"name": "Test Testsson", "email": "test@example.se", "phone": "+46701234567"},
  "bank": "svea",
  "parties": [
    {"id": "a", "type": "person", "name": "Test Testsson", "personnummer": "195001182046", "shares": 500, "roles": ["ledamot"]},
    {"id": "b", "type": "person", "name": "Deputy Person", "personnummer": "201212121212", "roles": ["suppleant"]},
  ],
}
DESCRIPTIONS = [
  "handel med bl.a. kläder",
  "handel med bl a kläder och skor",
  "kläder, skor m.m.",
  "kläder, skor m m och annat",
  "etc",
  "sektor etcetera för bland annat bilar",
  "Handel.",
  "IT!",
  "import och export",
  "it-tjänster;:",
  "SNI 62010 och drift av webb",
  "drift av 123456 webb",
  "bygga hus",
  "försäljning av begagnade cyklar och reservdelar",
  "åbl a",
  "",
]


def formation_cases() -> list[list[Any]]:
  a, b = COMPLETE["parties"]
  holding = {**COMPANY, "signatories": ["X"], "shares": 250, "controlledBy": ["Owner One", " ", "Owner Two"]}
  parties: list[list[Body]] = [
    [],
    [a],
    [{**a, "roles": ["ledamot", "ordforande"]}, b],
    [{**a, "roles": ["ordforande"]}, {**b, "roles": ["ledamot", "ordforande", "suppleant"]}],
    [{**a, "roles": ["ledamot", "vd"]}, {**b, "roles": ["ledamot", "vd"]}],
    [{**a, "shares": 250}, b, holding],
    [{**a, "shares": 250}, b, {**holding, "controlledBy": [], "signatories": [" "], "orgNumber": "5595386218"}],
    [{**a, "personnummer": "500118-2046"}, {**b, "personnummer": "195001182046"}],
    [{**a, "personnummer": ""}, {**b, "personnummer": "", "personnummerLast4": "1212"}],
    [{**a, "personnummer": "195001182047", "name": ""}, {**b, "personnummer": "abc", "name": " "}],
    [{**a, "id": f"p{i}", "shares": 125, "personnummer": ""} for i in range(4)],
    [{**a, "shares": 333}, {**b, "shares": 167}],
    [{**a, "shares": 334, "id": "x"}, {**b, "shares": 333}, {**holding, "shares": 333}],
    [{**b, "roles": []}],
  ]
  changes: list[Body] = [
    {},
    *({"parties": p} for p in parties),
    *({"description": d} for d in DESCRIPTIONS),
    *({"names": n} for n in (["Nord"], ["NORD AB", "nord ab"], ["", "Nord Aktiebolag"], [], ["Åbo", "ABBA", "AB-Nord"], [" "])),
    *({"capital": {"amount": amount, "shares": shares}} for amount, shares in ((25_000, 1000), (24_999, 500), (25_000, 3), (100_001, 700), (25_000, 8), (25_005, 1000))),
    *({"address": {"street": "", "postalCode": p, "city": ""}} for p in ("11122", "1112", "111-22", "SE-11122", "")),
    *({"contact": {"name": "", "email": e, "phone": p}} for e, p in (("a@b", "123456"), ("a b@c.se", "1234567"), ("a@b.se", "(08) 123 45 67"))),
    {"companyEmail": "x"},
    {"companyEmail": "a@b.se"},
    {"signatoryRule": "board_or_two"},
    {"auditor": {"has": True}},
    {"auditor": {"has": True, "name": "Revisorn"}},
    {"bank": None},
    {"seat": " "},
  ]
  return [[{**COMPLETE, **change}] for change in changes] + [[{}]]


def call_cases() -> list[list[Any]]:
  accounts = ["1359", "1360", "1368", "1369", "1680", "1689", "1690", "2390", "2399", "2893", "2900", "13600", ""]
  days = ["2025-12-31", "2026-01-01", "2026-01-31", "2026-02-01", "2027-01-15", "2027-02-01", "2030-06-30"]
  rows = [{"valid_from": f, "valid_to": t} for f in (None, "2026-01-01", "2026-06-01") for t in (None, "2026-05-31", "2026-06-01")]
  return [
    *(["capital", "minskningTargetAccount", [p]] for p in ("forlusttackning", "aterbetalning", "fri_fond")),
    *(["owner_tax", "accountFitsDirection", [a, d]] for a in accounts for d in ("lends", "borrows")),
    *(["meetings", "organOf", [k, o]] for k in ("arsstamma", "extra_stamma", "styrelsemote", "per_capsulam") for o in (None, "bolagsstamma", "styrelse")),
    *(["commitments", "isPledgedSecurity", [k]] for k in ("foretagsinteckning", "other_security", "borgen", "other_contingency")),
    *(["commitments", "activeOn", [row, day]] for row in rows for day in ("2025-12-31", "2026-01-01", "2026-06-01", "2026-06-02")),
    *(["filing_year", name, [day]] for name in ("incomeYearToFile", "ownerTaxOpeningYear") for day in days),
    *(["k10", "k10Parameters", [year]] for year in (2025, 2026, 2027)),
    ["k10", "supportedK10Years", []],
    *(
      ["fiscal_year", "firstFiscalYear", [day, month, extend]]
      for day in ("2026-01-01", "2026-06-30", "2026-07-01", "2026-11-25", "2027-08-31", "2028-02-29")
      for month in range(1, 13)
      for extend in (False, True)
    ),
    *(["rules", "isValidOrgNumber", [n]] for n in ("559538-6219", "559538-6218", "165595386219", "x", "")),
    *(["rules", "nameHasCompanyWord", [n]] for n in ("Nord AB", "ABnord", "ab", "Nord-AB.", "ÅAB", "Aktiebolaget Nord", "Nord Aktiebolagen")),
  ]


def main() -> None:
  with tempfile.TemporaryDirectory() as directory:
    tmp = Path(directory)
    names = record(tmp, "schemaNames", [[]], tmp / "names.json")["cases"][0]["result"]
    fields = {case["args"][0]: case["result"] for case in record(tmp, "schemaFields", [[name] for name in names], tmp / "fields.json")["cases"]}
    record(tmp, "schemaAnswer", schema_cases(fields), OUT / "schemas.expected.json.gz")
    record(tmp, "vocabulary", [[]], OUT / "vocabulary.expected.json.gz")
    record(tmp, "call", call_cases(), OUT / "calls.expected.json.gz")
    record(tmp, "formation", formation_cases(), OUT / "formation_rules.expected.json.gz")


if __name__ == "__main__":
  main()
