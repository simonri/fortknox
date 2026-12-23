"""Re-record the parity pins of the owner-module values bookkeeping.delta.19 copied (RULINGS 1).

  docs/port/tools/parity/setup.sh                                          # once: the Accounted copy and node_modules
  python3 docs/port/tools/parity/record_bookkeeping_delta19_owner_values.py  # writes the *.expected.json.gz files

Covers lib/cash-accounts/card-ledger.ts isCardLedgerAccount (banking's), lib/vat/moms-box-mapping.ts bookingVatRole,
reverseChargeBasisAccounts and importBasisAccounts (vat's; the three read BASIS_ACCOUNTS) and
lib/reports/vat-filing-gate.ts rcBasisAccountRate (reports'), over every four-digit account and a few edge strings.
The inputs are fixed, so a re-record against the same Accounted commit reproduces the files byte for byte.
"""

import json
import subprocess
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE / "run.mjs"
OUT = HERE.parents[3] / "services/api/src/api/tests/parity/bookkeeping"
UNDEFINED = {"$undefined": True}

ACCOUNTS = [str(n) for n in range(1000, 10000)] + ["", "0999", "199", "19300", "289", "28990", " 2890", "2890 ", "２８９０", "٢٨٩٠"]


def record(module: str, export: str, cases: list[list[object]], out: Path, tmp: Path) -> None:
  inputs = tmp / f"{out.name}.cases.json"
  inputs.write_text(json.dumps({"cases": [{"args": args} for args in cases]}, ensure_ascii=False))
  subprocess.run(["node", str(RUN), module, export, str(inputs), "--out", str(out)], check=True)


def main() -> None:
  accounts = [[a] for a in ACCOUNTS]
  with tempfile.TemporaryDirectory() as tmp:
    t = Path(tmp)
    record("src/lib/cash-accounts/card-ledger.ts", "isCardLedgerAccount", [*accounts, [None], [UNDEFINED]], OUT / "owner_is_card_ledger_account.expected.json.gz", t)
    record("src/lib/vat/moms-box-mapping.ts", "bookingVatRole", accounts, OUT / "owner_booking_vat_role.expected.json.gz", t)
    rates = [[UNDEFINED], [0.25], [0.12], [0.06], [0.1], [0]]
    record("src/lib/vat/moms-box-mapping.ts", "reverseChargeBasisAccounts", rates, OUT / "owner_reverse_charge_basis_accounts.expected.json.gz", t)
    record("src/lib/vat/moms-box-mapping.ts", "importBasisAccounts", [[]], OUT / "owner_import_basis_accounts.expected.json.gz", t)
    record("src/lib/reports/vat-filing-gate.ts", "rcBasisAccountRate", accounts, OUT / "owner_rc_basis_account_rate.expected.json.gz", t)


if __name__ == "__main__":
  main()
