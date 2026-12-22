"""Record the parity fixtures of lib/bookkeeping/proposal.ts at f55bc8614 (bookkeeping.delta.22, PLAN §6.2).

  docs/port/tools/parity/setup.sh                            # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_proposal.py

Covers, through bookkeeping_proposal_oracle.ts: every pure function of the file over seeded proposals of each source and
booking kind (learned patterns with basis pairs and moms lines, the evidence flags, the read's box, clearing evidence),
the category of an account, and catalog templates as proposals. Seeded: a re-record reproduces the files byte for byte.
"""

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_bookkeeping_invoice_lines import record  # noqa: E402

ORACLE = "parity:bookkeeping_proposal_oracle.ts"
SEED = 20261222

SOURCES = ("rule", "recent", "catalog", "counterparty", "assistant", "manual", "clearing", "precedent")
KINDS = ("eu_goods", "eu_services", "non_eu_services")
VATS = ("standard_25", "reduced_12", "reduced_6", "reverse_charge", "export", "exempt")
CATEGORIES = ("expense_other", "expense_software", "expense_representation", "income_services", "private", "uncategorized")
ACCOUNTS = ("5420", "6540", "4515", "4535", "4531", "4425", "6071", "6072", "2440", "2013", "3001", "3041", "1630", "6570")
TEMPLATES = ("telecom_mobile", "payment_fees_eu", "it_saas_non_eu", "it_saas_subscription", "bank_fees", "gone_template")
FORMS = ("enskild_firma", "aktiebolag")


def _pattern(rng: random.Random) -> list[dict[str, object]]:
  lines: list[dict[str, object]] = []
  for _ in range(rng.choice((1, 1, 1, 2))):
    line: dict[str, object] = {"type": "business", "account": rng.choice(ACCOUNTS), "side": "debit", "ratio": 1}
    if rng.random() < 0.3:
      line["dimensions"] = rng.choice(({"6": "P9"}, {}))
    lines.append(line)
  if rng.random() < 0.4:
    lines.append({"type": "business", "account": rng.choice(("4515", "4535", "4531", "4425")), "side": "debit", "ratio": 1})
    lines.append({"type": "business", "account": rng.choice(("4598", "4599")), "side": "credit", "ratio": 1})
  if rng.random() < 0.5:
    lines.append({"type": "vat", "account": rng.choice(("2641", "2645")), "side": rng.choice(("debit", "credit")), "vat_rate": 0.25})
  lines.append({"type": "tax", "account": "2650", "side": "credit"})
  return lines


def _clearing(rng: random.Random) -> dict[str, object]:
  evidence: dict[str, object] = {
    "channel": "pos",
    "kind": rng.choice(("swish", "card")),
    "fit": rng.choice(("receipt", "days", "balance")),
    "account": rng.choice(("1686", "1580")),
    "business_dates": rng.choice((["2026-05-02"], ["2026-05-02", "2026-05-03"], [])),
    "expected_amount": 1250.5,
  }
  if rng.random() < 0.6:
    evidence["receipt_number"] = "1042"
  return evidence


def _proposal(rng: random.Random) -> dict[str, object]:
  source = rng.choice(SOURCES)
  kind = "counterparty" if source == "counterparty" else rng.choice(("template", "account"))
  vat = rng.choice((None, *VATS))
  cost = rng.choice(ACCOUNTS)
  booking: dict[str, object]
  if kind == "counterparty":
    booking = {"kind": kind, "counterparty_template_id": "abc"}
  elif kind == "template":
    booking = {"kind": kind, "template_id": rng.choice(TEMPLATES), "category": rng.choice(CATEGORIES)}
  else:
    booking = {"kind": kind, "account": cost, "vat_treatment": rng.choice(VATS), "category": rng.choice(CATEGORIES)}
    if rng.random() < 0.4:
      booking["reverse_charge_kind"] = rng.choice(KINDS)
  money_in = rng.random() < 0.2
  p: dict[str, object] = {
    "template_id": f"p:{rng.randrange(1000)}",
    "source": source,
    "booking": booking,
    "name_sv": "Namn",
    "name_en": "Name",
    "group": rng.choice(("it_software", "premises", "account", "counterparty")),
    "debit_account": "1930" if money_in else cost,
    "credit_account": cost if money_in else "1930",
    "confidence": 0.8,
    "description_sv": "",
    "risk_level": "LOW",
    "requires_review": False,
    "vat_treatment": vat,
  }
  if kind == "counterparty" and rng.random() < 0.6:
    p["line_pattern"] = _pattern(rng)
  if rng.random() < 0.3:
    p["default_dimensions"] = rng.choice(({"1": "KS"}, {}, None))
  if rng.random() < 0.7:
    p["seen_count"] = rng.choice((0, 1, 2, 7))
  for flag in ("direction_mismatch", "contested", "vat_unknown", "reverse_charge_box_unconfirmed", "has_underlag"):
    if rng.random() < 0.2:
      p[flag] = True
  if rng.random() < 0.5:
    p["read_reverse_charge_kind"] = rng.choice(KINDS)
  if source == "clearing" and rng.random() < 0.9:
    p["clearing"] = _clearing(rng)
  return p


def _context(rng: random.Random) -> dict[str, object]:
  return {
    "amount": rng.choice((-1000, -12.5, 0, 500)),
    "kind": rng.choice(KINDS),
    "entityType": rng.choice(FORMS),
    "account": rng.choice(ACCOUNTS),
    "vat": rng.choice(VATS),
    "lastKind": rng.choice((None, *KINDS)),
    "label": rng.choice((None, "Programvaror", "")),
  }


def main() -> None:
  rng = random.Random(SEED)
  record("describe", [[_proposal(rng), _context(rng)] for _ in range(1200)], "booking_proposals.expected.json.gz", ORACLE)
  record(
    "category",
    [[account, form, carried, amount] for account in ACCOUNTS for form in FORMS for carried in CATEGORIES for amount in (-1, 1)],
    "booking_proposal_categories.expected.json.gz",
    ORACLE,
  )
  record("fromTemplate", [[template] for template in TEMPLATES[:-1]], "booking_proposal_templates.expected.json.gz", ORACLE)


if __name__ == "__main__":
  main()
