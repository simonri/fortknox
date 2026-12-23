"""Re-record the parity pins of bookkeeping.api.15 part 1.

  docs/port/tools/parity/setup.sh                              # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_api15.py   # writes the *.expected.json.gz files

Covers ledger-carried-sek.ts (clearedSek, paidOfClearedSek, statedSettlement, carriedSekOf over the ledger's answer),
payout-fee-lines.ts, rot-rut-business-events.ts, rc-basis-reconcile.ts' reverseChargeCostAccounts and
reverseChargeBoxesBooked over every kind, rate and side beside a corpus of cost accounts and momskoder, and
proposal-preview.ts: toProposalLines, and previewProposalLines for a typed total over the whole template catalog and a
set of pairs. The grids are fixed or seeded, so a re-record against the same Accounted commit reproduces the files byte
for byte.
"""

import gzip
import json
import random
import subprocess
import tempfile
from itertools import product
from pathlib import Path

from record_bookkeeping_delta19_owner_values import OUT, RUN

ORACLE = "parity:bookkeeping_api15_oracle.ts"
LIB = "src/lib/bookkeeping"
RATES = [1, 0.0712, 0.9512, 9.6414, 10.9455, 11.123, 11.4967]
BASES: list[object] = [
  None,
  {"link_basis": "user_created", "link_evidence": None},
  {"link_basis": "agent_proposed_human_approved", "link_evidence": {"pending_operation_id": "op-1", "score": 0.5}},
]
KINDS = ["eu_goods", "eu_services", "non_eu_services", "domestic_services"]
CHARTS: list[list[dict[str, object]]] = [
  [],
  [
    {"account_number": "6540", "default_vat_treatment": "reverse_charge_eu_services", "default_vat_rate": None},
    {"account_number": "4056", "default_vat_treatment": "reverse_charge_eu_goods", "default_vat_rate": 0.12},
    {"account_number": "5420", "default_vat_treatment": "reverse_charge_non_eu_services", "default_vat_rate": 0},
  ],
  [
    {"account_number": "5420", "default_vat_treatment": "reverse_charge_domestic", "default_vat_rate": None},
    {"account_number": "4535", "default_vat_treatment": "reverse_charge_non_eu_services", "default_vat_rate": 0.25},
    {"account_number": "4531", "default_vat_treatment": "standard_25", "default_vat_rate": None},
  ],
]  # fmt: skip
COST_LINES: list[list[dict[str, object]]] = [
  *[[{"account": a, "amount": 1000}] for a in ("6540", "5420", "4056", "4535", "4531", "4515", "4415", "4425", "4538")],
  [],
  [{"account": "6540", "amount": 400}, {"account": "5420", "amount": 600}],
  [{"account": "4535", "amount": 250.5}, {"account": "4056", "amount": 749.5}],
  [{"account": "7699", "amount": 999.99}, {"account": "6540", "amount": 0.01}],
]
FORMS = [
  ({"entity_type": "aktiebolag", "vat_registered": True}, "1630"),
  ({"entity_type": "enskild_firma", "vat_registered": True}, "2012"),
  ({"entity_type": "enskild_firma", "vat_registered": False}, "1630"),
]


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  """proposal-preview.ts is behind `server-only`: it loads with the react-server condition, as Next.js resolves it."""
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}, ensure_ascii=False))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out), "--conditions", "react-server"], check=True)


def main() -> None:
  rng = random.Random(1501)
  money = [round(rng.uniform(0.01, 25_000), 2) for _ in range(400)]

  def out(name: str) -> Path:
    return OUT / f"api15_{name}.expected.json.gz"

  cleared, paid, stated = [], [], []
  for i, remaining in enumerate(money):
    rate = RATES[i % len(RATES)]
    carried = None if i % 5 == 0 else round(remaining * rate + rng.choice((-3.5, -0.01, 0, 0.01, 2.25)), 2)
    carried = carried if carried is None or carried > 0 else 0.01
    for share in (1, 0.5, 0.3333, 1.2):
      cleared.append([{"amount": round(remaining * share, 2), "remaining": remaining, "carried": carried, "rate": rate}])
      paid.append([{"sek": round((carried or remaining * rate) * share, 2), "remaining": remaining, "carried": carried, "rate": rate}])
    at_rate = round(remaining * rate, 2)
    stated.append([{"cleared": carried or at_rate, "sekAtRate": at_rate, **({} if i % 3 == 0 else {"difference": rng.choice((0, 0.01, -0.01, 13.61, -250.4))})}])

  documents = [
    {"id": "d-1", **currency, **figures, **issue}
    for currency, figures, issue in product(
      ({"currency": "SEK"}, {"currency": None}, {}, {"currency": "sek"}, {"currency": "EUR"}),
      (
        {},
        {"remaining_amount": 17176.25, "total": 17176.25, "paid_amount": 0},
        {"remaining_amount": 12176, "total": 17176.25, "paid_amount": 5000.25},
        {"remaining_amount": "12176.25", "total": "17176.25", "paid_amount": 5000},
        {"remaining_amount": None, "total": 17176.25, "paid_amount": None},
        {"remaining_amount": None, "total": "17176.25", "paid_amount": "0.25"},
        {"remaining_amount": 17176, "total": 17176},
        {"remaining_amount": 17176},
        {"remaining_amount": 0.005, "total": 1.5},
        {"remaining_amount": " ", "total": "x"},
        {"remaining_amount": -5.5, "total": -5.5},
      ),
      ({"journal_entry_id": "je-1"}, {"journal_entry_id": None}, {}),
    )
  ]
  answers = [*[{"ok": True, "sek": sek} for sek in (17176, 12176, 12175.75, 17176.25, 17000)], {"ok": False, "reason": "registration_voucher_shared"}, None]
  carried_of = [[side, document, answer] for side, document, answer in product(("customer", "supplier"), documents, answers)]

  fees = [
    None,
    [],
    *[
      [{"account": a, "amount": amount, **text} for a in accounts]
      for accounts, amount, text in product(
        (("6570",), ("6040", "6064", "6590")),
        (0.1, 1.005, 29.995, 1500.004, 0),
        ({}, {"description": None}, {"description": "   "}, {"description": "\ufeff Stripe juni\u00a0 "}, {"description": "x" * 98 + "\U0001f4b3\U0001f4b3"}),
      )
    ],
  ]
  accounts = ["6570", "6040", "6999", "5010", "7960", "657", "65700", "", "6a70", "657\n", "٦570", 6570, None]
  bank = [[kind, a, f, *debt] for kind, a, f, debt in product(("customer_invoice", "supplier_invoice"), (10000, 0.1, 1234.565), (0, 0.2, 1500), ([], [0], [250.005]))]
  within = [[a, f] for a, f in product((1000, 0.1, 1.005), (0, 0.1, 999.99, 999.995, 1000, 1000.004, 1.0049))]

  contexts = [{**({"linkBasis": b} if b else {}), **({} if line is None else {"bankLine": line})} for b, line in product(BASES, (None, False, True))]
  payouts = [
    [{"paymentDate": "2026-05-04", "amount": amount, **vat}, context]
    for amount, vat, context in product((12500, -300, 0), ({}, {"recognisedVatSek": 0}, {"recognisedVatSek": -625.5}, {"recognisedVatSek": 250}), contexts)
  ]
  reclaims = [[{"bookingDate": "2026-05-05", "amount": amount}, context] for amount, context in product((400, -400.5), contexts)]
  moved = [[{"invoiceId": "inv-1", "bookingDate": "2026-05-06", "amount": amount}, context] for amount, context in product((9000, -1), contexts)]

  sets = [
    [{"kind": kind, "rate": rate, "base": 1000}, mirrored, cost, chart]
    for kind, rate, mirrored, cost, chart in product(KINDS, (0.25, 0.12, 0.06), (False, True), COST_LINES, CHARTS)
  ]
  legs = [
    {"account_number": "5420", "debit_amount": 98.76, "credit_amount": 0},
    {"account_number": "2641", "debit_amount": 24.69, "credit_amount": 0},
    {"account_number": "1930", "debit_amount": 0, "credit_amount": 123.45},
    {"account_number": "3740", "debit_amount": 0, "credit_amount": 0},
  ]
  shown = [[{"amount": amount}, legs[:n]] for amount, n in product((-123.45, 123.45, 0), range(5))]

  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    carried_ts, payout_ts, events_ts = f"{LIB}/ledger-carried-sek.ts", f"{LIB}/payout-fee-lines.ts", f"{LIB}/rot-rut-business-events.ts"
    record(carried_ts, "clearedSek", cleared, out("cleared_sek"), t)
    record(carried_ts, "paidOfClearedSek", paid, out("paid_of_cleared_sek"), t)
    record(carried_ts, "statedSettlement", stated, out("stated_settlement"), t)
    record(ORACLE, "carriedSekOfCase", carried_of, out("carried_sek_of"), t)
    record(payout_ts, "payoutFeeLines", [[f] for f in fees], out("payout_fee_lines"), t)
    record(payout_ts, "payoutFeeTotal", [[f] for f in fees], out("payout_fee_total"), t)
    record(payout_ts, "isPayoutFeeAccount", [[a] for a in accounts], out("is_payout_fee_account"), t)
    record(ORACLE, "vatAccountTableKeys", [[]], out("vat_account_table_keys"), t)
    record(payout_ts, "payoutBankAmount", bank, out("payout_bank_amount"), t)
    record(payout_ts, "payoutFeesWithinInvoices", within, out("payout_fees_within_invoices"), t)
    record(events_ts, "rotRutPayoutBusinessEvent", payouts, out("rot_rut_payout_event"), t)
    record(events_ts, "rotRutReclaimBusinessEvent", reclaims, out("rot_rut_reclaim_event"), t)
    record(events_ts, "rotRutReclassificationBusinessEvent", moved, out("rot_rut_reclassification_event"), t)
    record(ORACLE, "reverseChargeSetCase", sets, out("reverse_charge_set"), t)
    record(f"{LIB}/proposal-preview.ts", "toProposalLines", shown, out("to_proposal_lines"), t)

    ids_file = t / "ids.expected.json.gz"
    record(ORACLE, "templateIds", [[]], ids_file, t)
    ids = json.loads(gzip.decompress(ids_file.read_bytes()))["cases"][0]["result"]
    totals: list[list[object]] = [
      [{"amount": amount, "template_id": id_}, settings, CHARTS[1], skattekonto]
      for id_, (amount, (settings, skattekonto)) in product([*ids, "no_such_template"], zip((376, -102.06, 0.07), FORMS, strict=True))
    ]
    pairs = product(("5420", "4535", "6540"), ("2820", "2893"), ("standard_25", "reduced_12", "exempt", "reverse_charge", None), (None, "eu_business", "non_eu_business", "swedish_business"))
    totals += [
      [
        {"amount": 1000.55, "pair": {"debit_account": d, "credit_account": c, "vat_treatment": v, **({"reverse_charge_supplier_type": s} if s else {})}},
        FORMS[i % 3][0],
        CHARTS[i % 2],
        "1630",
      ]
      for i, (d, c, v, s) in enumerate(pairs)
    ]
    record(ORACLE, "previewTotalCase", totals, out("preview_total"), t)


if __name__ == "__main__":
  main()
