"""The report side of src/lib/invoices/autogiro/__tests__/autogiro-fixture.ts: synthetic Autogiro records, built field by
field from the positions in Bankgirot's "Bg Autogiro Teknisk manual" (november 2021)."""

from api.tests.invoicing.test_autogiro_files import CUSTOMER_NUMBER, PAYEE_BG_DIGITS


def zero(value: str | int, width: int) -> str:
  return str(value).rjust(width, "0")


def record(tk: str, *fields: tuple[int, str]) -> str:
  """One 80-character record: the transaction code, then each field at its 1-based start position."""
  line = tk.ljust(80)
  for start, value in fields:
    line = line[: start - 1] + value + line[start - 1 + len(value) :]
  return line


def report_opening(content: str, written_on: str = "20261030") -> str:
  """A new-layout opening record (TK01) of a report, with its content label in 45-64."""
  stamp = f"{written_on}101530000000" if content == "BET. SPEC & STOPP TK" else written_on
  return record("01", (3, "AUTOGIRO"), (25, stamp), (45, content), (65, CUSTOMER_NUMBER), (71, zero(PAYEE_BG_DIGITS, 10)))


def report_file(*records: str) -> str:
  return "".join(f"{r}\r\n" for r in records)
