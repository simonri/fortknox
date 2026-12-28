"""Record the closing.api.03 (part 2) fixtures from Accounted (PLAN §6.2): the request schemas of the årsredovisning workflow and
the taxonomy entry points.

  docs/port/tools/parity/setup.sh                                     # once: the Accounted copy and its node_modules
  python3 -I docs/port/tools/parity/record_closing_api03_workflow.py  # writes two .expected.json.gz

closing_workflow_schemas_oracle.ts: every field of every schema with values inside, on and outside its limits, of the wrong type, null
and absent, the cross-field rules, and random mixes of several fields.
"""

import json
import os
import random
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/closing"

type Row = dict[str, object]

UUID = "967b285e-2dcb-5661-91f6-68a799845858"
WRONG_TYPES: list[object] = [None, 1, "x", True, [], {}]


def texts(limit: int) -> list[object]:
  return ["", "Text", "Rad 1\r\n\tRad 2\x00\x07\x0b\x0c\x1b\x7f", " \u00a0", "å" * limit, "å" * (limit + 1), "\U0001f600" * (limit // 2), "\U0001f600" * (limit // 2 + 1)]


AMOUNTS: list[object] = [0, 1, 1.005, 10.075, 0.004, 25_000.5, 1e12, 1e12 + 1, -0.01, -1, "100"]

NARRATIVE: dict[str, list[object]] = {
  "description": texts(4000),
  "important_events": texts(4000),
  "resultatdisposition": texts(2000),
  "proposed_dividend": AMOUNTS,
  "agm_date": ["2026-04-15", "2024-02-29", "2026-02-29", "2026-13-99", "2026-4-1", "2026-04-15T00:00:00Z", "", " 2026-04-15", "2026-04-15\n"],
  "long_term_debt_over_five_years": AMOUNTS,
  "securities_pledged": texts(4000),
  "contingent_liabilities": texts(4000),
  "parent_company_name": texts(200),
  "parent_company_org_number": ["", " ", "556677-8899", "19850101-1234", "850101-1234", "CHE-123.456.789", "A" * 40, "A" * 41, "Å" * 41, "HRB 12345"],
  "parent_company_city": texts(100),
  "medelantal_anstallda_override": [0, 1, 1.5, -1, -0.5, 100_000, 100_001, 1e20, "1"],
  "member_count_change": texts(2000),
  "insatser_repayable_next_year": AMOUNTS,
  "forlagsinsatser_dividend_right": texts(2000),
  "forlagsinsatser_redeemable_two_years": AMOUNTS,
  "long_term_debt_over_five_years_confirmed": [True, False],
  "securities_pledged_confirmed": [True, False],
  "contingent_liabilities_confirmed": [True, False],
  "parent_company_confirmed": [True, False],
  "agm_disposition_outcome": ["proposal_approved", "alternative_decision", "other"],
  "agm_disposition_decision": texts(2000),
  "note_overrides": [
    {"redovisningsprinciper": "Egen text."},
    {"vasentliga_handelser_efter_balansdagen": "  ", "redovisningsprinciper": "Egen\x00 text."},
    {"redovisningsprinciper": None},
    {"redovisningsprinciper": "x" * 8000},
    {"redovisningsprinciper": "x" * 8001},
    {"medelantal_anstallda": "Tio."},
    {"redovisningsprinciper": 1, "a": "", "b": ""},
  ],
  "omit_kassaflodesanalys": [True, False],
  "kassaflodesanalys_omission_confirmed": [True, False],
  "disclosure_answers": [
    {"pr.goodwill": {"applies": True, "text": "En\x1b text.", "choice": "fifo", "confirmed": True}},
    {"fb.vasentliga_handelser": None},
    {"nope": {"applies": True}},
    {"nope": None},
  ],
  "equity_movement_overrides": [
    {UUID: "rattelse_av_fel"},
    {UUID: "andrad_redovisningsprincip", "123e4567-e89b-12d3-a456-426614174000": None},
    {UUID: "arets_resultat"},
    {"entry-1": "rattelse_av_fel"},
    {UUID: 1},
  ],
  "equity_statement_separate": [True, False],
  "fixed_asset_note_rows": [
    {"MaskinerAndraTekniskaAnlaggningar": {"cost.omrakningsdifferenser": 100, "impairment.fusion": None}},
    {"MaskinerAndraTekniskaAnlaggningar": {"cost.omrakningsdifferenser": -100}, "Goodwill": None},
    {"MaskinerAndraTekniskaAnlaggningar": {"cost.omrakningsdifferenser": 100.5, "impairment.fusion": -1, "impairment.forsaljningar": -2.5}},
    {"MaskinerAndraTekniskaAnlaggningar": {"cost.omrakningsdifferenser": 1e12 + 1, "impairment.fusion": -1}},
    {"MaskinerAndraTekniskaAnlaggningar": {"cost.nyanskaffningar": 1}},
    {"Kassa": {"cost.omrakningsdifferenser": 1}},
    {"MaskinerAndraTekniskaAnlaggningar": {"cost.omrakningsdifferenser": "1"}},
    {"MaskinerAndraTekniskaAnlaggningar": 1},
  ],
  "flerarsoversikt_tkr": [True, False, "tkr"],
}

NULLABLE_BOOLEANS = [
  "is_public_limited_company",
  "is_in_liquidation",
  "securities_traded_on_regulated_market",
  "is_parent_company",
  "prepares_consolidated_accounts",
  "has_foreign_branch",
  "has_crypto_assets",
  "has_share_based_payments",
  "has_convertible_debt",
  "has_material_deferred_tax",
  "has_other_temporary_differences",
  "auditor_report_required",
  "dividend_prudence_confirmed",
]
OPINIONS = ["unmodified", "modified", "avstyrkt_rr_br", "avstyrkt_rr", "avstyrkt_br", "avstyrkt_rr_varken_br", "avstyrkt_br_varken_rr"]
COMPLIANCE: dict[str, list[object]] = {
  **{name: [True, False] for name in NULLABLE_BOOLEANS},
  "parent_group_size": ["none", "small", "large", "medium"],
  "building_revenue_share_pct": [0, 33.33, 100, 100.01, -1],
  "previous_year_framework": ["k2", "k3", "none", "k1"],
  "reporting_currency": ["SEK", "EUR", "USD"],
  "auditor_report_included": [True, False],
  "auditor_firm_name": [" Revisionsbyrån AB ", "   ", "\x00", *texts(200)],
  "auditor_opinion": [*OPINIONS, "varken_rr_br", "varken_rr", "varken_br", "avstyrkt"],
  "narrative_confirmed": [True, False],
  "k2_assessment_confirmed": [True, False],
  "signer_roster_confirmed": [True, False],
}

SIGNER = {"first_name": "Anna", "last_name": "Andersson", "role": "VD"}
VERSION: dict[str, list[object]] = {
  "action": ["snapshot", "finalize", "delete"],
  "certificate_signer": [
    SIGNER,
    {**SIGNER, "role": "Auktoriserad revisor"},
    {**SIGNER, "first_name": "", "last_name": "x" * 101},
    {**SIGNER, "title": "x"},
    {"first_name": "Anna"},
  ],
}
SIGNATORY: dict[str, list[object]] = {
  "role": ["Styrelseledamot", "Styrelseordförande", "VD", "Verkställande direktör", "Auktoriserad revisor", "Godkänd revisor", "Huvudansvarig revisor", "vd"],
  "signer_name": ["Anna Andersson", " Anna\u00a0", " ", "å" * 200, "å" * 201, "850101-1234", "Anna 19850101 1234", "850101\u00a0+1234", "12345-6789", "\u0661" * 10],
}
SIGNED: dict[str, list[object]] = {
  "status": ["signed", "declined", "pending"],
  "annual_report_version_id": [UUID, "version-1"],
  "signing_method": ["paper_original", "advanced_e_signature", "bankid", "bolagsverket"],
  "evidence_reference": ["archive:A-1", " receipt:esign-1 ", "document:a/b_c.d", "Original i arkiv A-1", "archive:", "archive:-1", "archive:" + "a" * 120, "archive:" + "a" * 121, "archive:Å1"],
  "signed_at": ["2026-03-01T10:00:00.000Z", "2026-03-01T10:00Z", "2026-03-01T10:00:00+01:00", "2026-02-30T10:00:00Z", "2026-03-01", "2024-02-29T23:59:59.123456Z"],
}


def bodies(fields: dict[str, list[object]], base: Row, rng: random.Random, mixes: int) -> Iterator[object]:
  yield from ({}, base, {**base, "annual_report_version_id": UUID, "x": 1}, {"x": 1}, None, [], "x")
  for name, values in fields.items():
    for value in [*values, *WRONG_TYPES]:
      yield {**base, name: value}
    if name in base:
      yield {key: value for key, value in base.items() if key != name}
  for _ in range(mixes):
    chosen = rng.sample(sorted(fields), min(len(fields), rng.randint(2, 6)))
    yield {**base, **{name: rng.choice(fields[name]) for name in chosen}}


def workflow_schemas() -> Iterator[list[object]]:
  rng = random.Random("closing.api.03 workflow schemas")
  signed: Row = {"status": "signed", "annual_report_version_id": UUID, "signing_method": "paper_original", "evidence_reference": "archive:A-1"}
  given: list[tuple[str, dict[str, list[object]], Row, int]] = [
    ("NarrativeUpdate", NARRATIVE, {}, 200),
    ("ComplianceUpdate", COMPLIANCE, {}, 100),
    ("VersionCreate", VERSION, {"action": "finalize"}, 10),
    ("SignatoryCreate", SIGNATORY, {"role": "VD", "signer_name": "Anna Andersson"}, 20),
    ("SignatureTransition", SIGNED, signed, 60),
  ]
  for name, fields, base, mixes in given:
    for body in bodies(fields, base, rng, mixes):
      yield [name, body]
  for decision in [None, "", " ", "\x00", "Vinsten balanseras.", "x" * 2001]:
    yield ["NarrativeUpdate", {"agm_disposition_outcome": "alternative_decision", "agm_disposition_decision": decision}]
  yield ["NarrativeUpdate", {"agm_disposition_outcome": "alternative_decision", "unknown": 1}]
  yield ["SignatureTransition", {"status": "declined"}]
  yield ["SignatureTransition", {"status": "declined", "signed_at": "2026-03-01T10:00:00.000Z"}]


def entry_points() -> Iterator[list[object]]:
  for given in ["k2-ab-risbs-2024-09-12", "k3-ab-risbs-2021-10-31", "k2", ""]:
    yield ["get", given, False]
  for framework in ["k2", "k3"]:
    for enabled in [False, True]:
      yield ["resolve", framework, enabled]


def main() -> None:
  recordings = {"workflowSchemas": workflow_schemas, "entryPoints": entry_points}
  with tempfile.TemporaryDirectory() as tmp:
    for export, cases in recordings.items():
      inputs = Path(tmp) / f"{cases.__name__}.json"
      inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases()]}))
      out = OUT / f"{cases.__name__}.expected.json.gz"
      command = ["node", str(HERE / "run.mjs"), str(HERE / "closing_workflow_schemas_oracle.ts"), export, str(inputs), "--out", str(out)]
      subprocess.run([*command, "--conditions", "react-server"], check=True, env={**os.environ, "TZ": "UTC"})


if __name__ == "__main__":
  main()
