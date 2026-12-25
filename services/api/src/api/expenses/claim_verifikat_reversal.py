"""A storno of an expense claim's verifikat (source_type expense_claim), refused while the claim stands (port of
src/lib/expenses/claim-verifikat-reversal.ts).

reverse_entry() (api.bookkeeping.engine) runs the check through the reversal hook list
(api.common.composition.reversal_hooks) before anything is written. A storno of the verifikat alone would leave the claim
in the register against a cost and a debt the ledger no longer holds: an unpaid claim would still be offered for a payout,
and a paid one's payout would clear a debt that is gone.

What the refusal names follows what Ta bort (claims_service.delete_expense_claim) answers for the claim, so it never names
a step that refuses:
  - registered, on no payslip or on a draft run's: Ta bort, which reverses the verifikat and removes the claim together.
    Its own storno passes the reverse_entry option expense_claim_removal and is let through by the hook list.
  - paid out, or on the payslip of a run past draft (repaid with the salary): Ta bort refuses both, and no step undoes a
    payout, so the verifikat is corrected instead (Rätta); a correction moves the claim's pointer to the corrected
    verifikat.

The claim is the one whose journal_entry_id names the verifikat. A verifikat no claim points at passes (a removed claim's
is reversed already). Kept free of engine imports so the engine can reach it through the composition seam without a cycle.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.accounts.ops import attempt, db_message
from api.bookkeeping.service import PaidExpenseClaimStornoError, RegisteredExpenseClaimStornoError
from api.salary import expense_claim_payout_state as payout_state


async def assert_expense_claim_verifikat_reversible(session: AsyncSession, company_id: Any, journal_entry_id: str) -> None:
  """Raises RegisteredExpenseClaimStornoError when the claim the verifikat books can be removed with Ta bort, and
  PaidExpenseClaimStornoError when it is paid out or repaid with the salary."""
  read = await attempt(
    session,
    "SELECT id, status FROM expense_claims WHERE company_id = :c AND journal_entry_id = CAST(CAST(:je AS text) AS uuid)",
    {"c": company_id, "je": str(journal_entry_id)},
  )
  if read.error is not None:
    raise RuntimeError(f"expense claim verifikat: lookup by voucher failed: {db_message(read.error)}")
  if not read.rows:
    return
  claim_id, status = str(read.rows[0]["id"]), read.rows[0]["status"]
  if status == "paid":
    raise PaidExpenseClaimStornoError(claim_id)

  # On the payslip of a run past draft the salary repays the claim, and Ta bort refuses it (ON_PAYSLIP); on a draft
  # run's, Ta bort takes the line off.
  line = (await payout_state.read_payslip_lines_for_claims(session, company_id, [claim_id])).get(claim_id)
  run = line["salary_run"] if line else None
  if run and run["status"] != "draft":
    raise PaidExpenseClaimStornoError(claim_id)
  raise RegisteredExpenseClaimStornoError(claim_id)
