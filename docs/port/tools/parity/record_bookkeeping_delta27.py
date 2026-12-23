"""Record bookkeeping.delta.27's parity fixtures (PLAN §6.2): the per-invoice kontantmetod cut-off at f55bc8614.

  docs/port/tools/parity/setup.sh                                    # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_delta27.py      # writes the *.expected.json.gz files

Covers, through bookkeeping_delta27_oracle.ts, the pure money half of lib/core/bookkeeping/kontantmetod-cutoff.ts:
buildKontantmetodCarryPlan with carryBusinessEventFacts over seeded customer and supplier documents (invoices and
credit notes, whole and partly open, foreign currencies with and without a rate, ROT/RUT, Skatteverket's share alone,
omvänd betalningsskyldighet with momskoder); buildPaidBeforePostingCorrectionLines over seeded cash verifikat and
carries (whole and part payments, kursdifferens, shapes it refuses); buildKontantmetodManualCarryPlan over right and
wrong lines; and cutoffPreviewFingerprint over seeded collections with plans, corrections, refusals and
acknowledgements. The inputs are seeded, so a re-record against the same Accounted commit reproduces the files byte for
byte.
"""

import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from record_bookkeeping_api08 import CHART, _supplier
from record_bookkeeping_api10 import collection
from record_bookkeeping_invoice_lines import FORMS, _invoice, _money, record

ORACLE = "parity:bookkeeping_delta27_oracle.ts"
SEED = 20261222


def _open(rng: random.Random, full: float) -> float:
  """What of `full` is open on period end: usually all, else a part."""
  return full if rng.random() < 0.5 else round(full * rng.choice((0.5, 1 / 3, 0.25, 0.9, 0.01)), 2)


def _customer_doc(rng: random.Random) -> dict[str, object]:
  credit = rng.random() < 0.25
  invoice = _invoice(rng, -1 if credit else 1)
  total, deduction = float(invoice["total"]), float(invoice.get("deduction_total") or 0)  # type: ignore[arg-type]
  share = round(total - deduction, 2)
  doc: dict[str, object] = {
    "side": "customer",
    "invoice": invoice,
    "reference": rng.choice(("1001", "utkast 0f6c1d2e")),
    "creditNote": credit,
    "outstandingOwn": _open(rng, share) if not deduction else share,
    "customerShareOwn": share,
  }
  if deduction and not credit and rng.random() < 0.5:
    doc["deductionShare"] = True
  return doc


def _supplier_doc(rng: random.Random) -> dict[str, object]:
  credit = rng.random() < 0.3
  invoice = _supplier(rng)
  items: list[dict[str, object]] = invoice.pop("items")  # type: ignore[assignment]
  if credit and rng.random() < 0.3:  # rows stored with the credit note's own sign
    items = [{**i, "line_total": -float(i["line_total"]), "vat_amount": None if i["vat_amount"] is None else -float(i["vat_amount"])} for i in items]  # type: ignore[arg-type]
  total = abs(float(invoice["total"])) * (-1 if credit else 1)  # type: ignore[arg-type]
  invoice["total"] = total
  return {
    "side": "supplier",
    "invoice": invoice,
    "items": items,
    "supplierType": rng.choice(("swedish_business", "swedish_business", "eu_business", "non_eu_business")),
    "chart": rng.choice((CHART, None)),
    "reference": "LF-1",
    "creditNote": credit,
    "outstandingOwn": _open(rng, total),
    "totalOwn": total,
  }


def _line(account: str, net: float, **over: object) -> dict[str, object]:
  return {"account_number": account, "debit_amount": round(net, 2) if net > 0 else 0, "credit_amount": round(-net, 2) if net < 0 else 0, **over}


def _correction(rng: random.Random) -> list[object]:
  side = rng.choice(("customer", "supplier"))
  sign = (1 if side == "customer" else -1) * rng.choice((1, 1, 1, -1))
  own = round(_money(rng), 2)
  foreign = rng.random() < 0.4
  rate = 11.5 if foreign else 1
  carried = round(own * rate, 2)
  vat = round(carried * 0.2, 2)
  currency: dict[str, object] = {"currency": rng.choice(("EUR", "eur")), "amount_in_currency": sign * own, "exchange_rate": rate} if foreign else {"currency": "SEK"}
  anchor, base, moms = ("1510", "3001", "2611") if side == "customer" else ("2440", "5410", "2641")
  carry = [_line(anchor, sign * carried, **currency), _line(base, -sign * (carried - vat)), _line(moms, -sign * vat)]
  paid = rng.choice((own, own, None, round(own / 3, 2), round(own / 2, 2), round(own + 5, 2)))
  moved = round((own if paid is None else paid) * (rate if not foreign else rng.choice((rate, 11.4967, 11.62))), 2)
  bank = moved
  cash = []
  extra = rng.random()
  if extra < 0.15:
    cash.append(_line("6570", sign * 12.5, line_description="Bankavgift"))
    bank = round(bank - 12.5, 2)
  elif extra < 0.3:
    cash.append(_line("3740", sign * 0.44))
    bank = round(bank - 0.44, 2)
  elif extra < 0.36:
    cash.append(_line(rng.choice(("1513", "2614", "6110", anchor)), sign * 100))
  elif extra < 0.4:
    bank = round(bank + 1, 2)  # money that moved without the payment row saying so
  if rng.random() > 0.03:
    cash.insert(0, _line(rng.choice(("1930", "1686")), sign * bank, line_description="Bank", dimensions=rng.choice(({}, None, {"6": "P1"})), tax_code=rng.choice((None, "25"))))
  cash += [_line(base, -sign * (moved - vat)), _line(moms, -sign * vat)]
  if rng.random() < 0.04:
    carry = [carry[0], *carry] if rng.random() < 0.5 else carry[1:]
  return [{"side": side, "reference": "F-1", "cashLines": cash, "carryLines": carry, "paymentAmount": paid}]


def _manual(rng: random.Random) -> list[object]:
  share, deduction = round(_money(rng), 2), rng.choice((0, round(_money(rng), 2)))
  has_vat, credit = rng.random() < 0.7, rng.random() < 0.2
  sign = -1 if credit else 1
  target = {
    "invoiceId": "inv-1",
    "reference": "F-ROT",
    "creditNote": credit,
    "openCustomerShareSek": share if rng.random() > 0.05 else rng.choice((None, 0)),
    "openDeductionSek": deduction,
    "openPartHasVat": has_vat,
  }
  gross = round(share + deduction, 2)
  vat = round(gross * 0.2, 2) if has_vat else 0
  lines: list[object] = [_line("1510", sign * share, line_description=rng.choice((None, "  Kundens del ", " "))), _line("3001", -sign * (gross - vat))]
  if deduction:
    lines.append(_line("1513", sign * deduction))
  if vat:
    lines.append(_line("2611", -sign * vat))
  wrong = rng.randrange(14)
  if wrong == 0:
    lines[0] = _line("1510", sign * (share + 1))
  elif wrong == 1:
    lines += [_line("1513", sign * 0.01), _line("3001", -sign * 0.01)]
  elif wrong == 2:
    lines += [_line("1930", 5), _line("3001", -5)]
  elif wrong == 3:
    lines += [_line("6110", 5), _line("3001", -5)]
  elif wrong == 4:
    lines += [_line("1512", 5), _line("1510", -5)]
  elif wrong == 5:
    lines.append({"account_number": "3001", "debit_amount": 1, "credit_amount": 1})
  elif wrong == 6:
    lines.append(rng.choice((None, {}, {"account_number": 3001, "debit_amount": 1}, {"account_number": "301", "debit_amount": 1}, {"account_number": "3001", "debit_amount": -1}, {"account_number": "3001", "debit_amount": 1.005}, {"account_number": "3001", "credit_amount": "abc"})))
  elif wrong == 7:
    lines = lines[:1]
  return [target, lines]


def _side(rng: random.Random) -> str:
  return rng.choice(("customer", "supplier"))


def _fingerprint(rng: random.Random) -> list[object]:
  full = collection(rng)
  full |= {
    "rowlessSupplierInvoices": rng.sample(["LF-9", "LF-8"], rng.choice((0, 0, 2))),
    "carries": [{"side": _side(rng), "invoice": {"id": f"inv-{n}", "updated_at": "x"}, "outstandingOwn": rng.choice((_money(rng), 10.005))} for n in range(rng.choice((0, 1, 3)))],
    "rotPartialManual": rng.sample(["F-ROT", "F-RUT"], rng.choice((0, 0, 2))),
    "rotPartialManualInvoices": [
      {"invoiceId": f"rot-{n}", "reference": "F-ROT", "creditNote": False, "openCustomerShareSek": rng.choice((None, _money(rng))), "openDeductionSek": rng.choice((0, 1500.5)), "openPartHasVat": rng.random() < 0.5}
      for n in range(rng.choice((0, 0, 2)))
    ],
    "paidBeforePosting": [
      {"side": _side(rng), "invoiceId": f"inv-{n}", "reference": f"F-{n}", "paymentRowId": f"pay-{n}", "entryId": f"je-{n}", "entryDate": "2027-01-14", "paymentAmount": _money(rng), "carryEntryId": rng.choice((None, "je-carry"))}
      for n in range(rng.choice((0, 1, 2)))
    ],
    "paidBeforePostingManual": [
      {"side": _side(rng), "invoiceId": f"man-{n}", "reference": f"F-{n}", "paymentRowId": f"pay-{n}", "entryId": rng.choice((None, "je-7")), "entryDate": rng.choice((None, "2027-01-20")), "reason": rng.choice(("shared_verifikat", "no_verifikat"))}
      for n in range(rng.choice((0, 0, 2)))
    ],
    "legacyCovered": [{"side": _side(rng), "invoiceId": f"leg-{n}", "reference": "F-L", "legacyPeriodEnd": "2025-12-31"} for n in range(rng.choice((0, 0, 2)))],
  }
  plans = [
    {"side": _side(rng), "invoiceId": f"inv-{n}", "reference": f"F-{n}", "creditNote": False, "mode": rng.choice(("full", "proportional", "manual")), "description": f"Kundfaktura F-{n}: obetald vid bokslut (kontantmetoden)", "notes": "n", "total": 1250, "lines": [_line("1510", _money(rng), line_description=rng.choice((None, "Å"))), _line("3001", -_money(rng))]}
    for n in range(rng.choice((0, 1, 3)))
  ]
  base = {"reference": "F-1", "entryDate": "2027-01-14"}
  args: dict[str, object] = {"collection": full, "entityType": rng.choice(("aktiebolag", "enskild_firma")), "periodEnd": rng.choice(("2026-12-31", "2027-06-30", "2028-02-28"))}
  if rng.random() < 0.8:
    args |= {
      "plans": plans,
      "corrections": [{**base, "side": _side(rng), "invoiceId": f"inv-{n}", "entryId": f"je-{n}", "carryEntryId": None, "stornoLines": [], "correctedLines": [_line("1930", _money(rng)), _line("1510", -_money(rng))]} for n in range(rng.choice((0, 2)))],
      "correctionRefusals": [{**base, "side": _side(rng), "invoiceId": f"ref-{n}", "entryId": f"je-{n}", "reason": "kontantverifikatet saknar betalningsrad"} for n in range(rng.choice((0, 2)))],
      "acknowledgedFiledVatPeriods": rng.choice(([], ["2026-Q4", "2026-Q3", "2026-Q4"])),
      "acknowledgedLegacyInvoiceIds": rng.choice(([], ["b", "a", "b"])),
    }
  return [args]


def main() -> None:
  rng = random.Random(SEED)
  carries = [[_customer_doc(rng), rng.choice(FORMS)] for _ in range(700)] + [[_supplier_doc(rng), rng.choice(FORMS)] for _ in range(700)]
  record("carry", carries, "delta27_cutoff_carry.expected.json.gz", ORACLE)
  record("correction", [_correction(rng) for _ in range(500)], "delta27_cutoff_correction.expected.json.gz", ORACLE)
  record("manual", [_manual(rng) for _ in range(400)], "delta27_cutoff_manual_carry.expected.json.gz", ORACLE)
  record("fingerprint", [_fingerprint(rng) for _ in range(300)], "delta27_cutoff_fingerprint.expected.json.gz", ORACLE)


if __name__ == "__main__":
  main()
