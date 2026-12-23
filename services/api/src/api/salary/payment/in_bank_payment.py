"""The refusal the database raises when a salary run is paid through the bank (port of
src/lib/salary/payment/in-bank-payment.ts, ported early by salary.delta.02)."""

from api.common.js_error import database_error_fields

# The HINT of taking the run back to review or draft, or archiving a payment file, while a bank payment of the run is
# live (refuse_salary_payment_file_in_bank_payment).
SALARY_IN_BANK_PAYMENT_HINT = "salary_run_in_bank_payment"

# Why a payment file is refused for such a run, for the dashboard's legacy `{ error }` envelope.
SALARY_IN_BANK_PAYMENT_FILE_SV = (
  "Lönen betalas via banken. Avbryt betalningarna under Betalningar innan du skapar en betalfil, annars betalas lönen ut två gånger."
)


def is_salary_in_bank_payment_error(error: BaseException | None) -> bool:
  if error is None:
    return False
  fields = database_error_fields(error)
  return fields is not None and fields.get("hint") == SALARY_IN_BANK_PAYMENT_HINT
