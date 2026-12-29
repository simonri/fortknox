"""A synthetic BG Max file, built record by record from the layout in Bankgirot's "Bankgiro Inbetalningar Teknisk manual"
(oktober 2023), chapter 2 (port of src/lib/import/bgmax/__tests__/bgmax-fixture.ts). Every number here is made up: bankgiro
numbers carry a valid Luhn check digit and nothing else."""

from api.payment_files.luhn import format_bankgiro_number, luhn_check_digit


def _with_check(payload: str) -> str:
  return f"{payload}{luhn_check_digit(payload)}"


OWN_BG_DIGITS = _with_check("999012")
OWN_BG = format_bankgiro_number(OWN_BG_DIGITS)
"""The company's own bankgiro (fictional)."""
OTHER_BG = format_bankgiro_number(_with_check("555044"))
"""Another bankgiro (fictional), never the company's."""
PAYER_BG_DIGITS = _with_check("888034")
"""A payer's bankgiro (fictional)."""


def record(tk: str, *fields: tuple[int, str]) -> str:
  """One 80-character record: the transaction code, then each field at its 1-based start position."""
  line = tk.ljust(80)
  for start_, value in fields:
    line = line[: start_ - 1] + value + line[start_ - 1 + len(value) :]
  return line


def start(marker: str = "P") -> str:
  return record("01", (3, "BGMAX".ljust(20)), (23, "01"), (25, "20261001093015123456"), (45, marker))


def opening(bankgiro_digits: str = OWN_BG_DIGITS) -> str:
  return record("05", (3, bankgiro_digits.zfill(10)), (23, "SEK"))


def payment(ore: int, reference: str = "", *, code: str | None = None, payer_bg: str = "0", serial: int = 1, tk: str = "20") -> str:
  """`code`: '2' a checked OCR, '3' free references, '0' blank (Tabell 5)."""
  code = code or ("2" if reference else "0")
  # OCR is right-aligned and blank-filled (N:hb); other references left-aligned.
  aligned = reference.rjust(25) if code == "2" else reference.ljust(25)
  tail = [(71, "0")] if tk == "21" else []
  return record(tk, (3, payer_bg.zfill(10)), (13, aligned), (38, f"{ore:018}"), (56, code), (57, "1"), (58, f"{serial:012}"), (70, "0"), *tail)


def deduction(ore: int, reference: str = "", *, code: str | None = None, serial: int = 1) -> str:
  return payment(ore, reference, code=code, serial=serial, tk="21")


def extra_reference(reference: str, serial: int = 1) -> str:
  return record("22", (3, "0" * 10), (13, reference.rjust(25)), (38, "0" * 18), (56, "2"), (57, "1"), (58, f"{serial:012}"), (70, "0"))


def info(text: str) -> str:
  return record("25", (3, text.ljust(50)))


def name(payer: str, extra: str = "") -> str:
  return record("26", (3, payer.ljust(35)), (38, extra.ljust(35)))


def address(street: str, postcode: str) -> str:
  return record("27", (3, street.ljust(35)), (38, postcode.ljust(9)))


def city(town: str) -> str:
  return record("28", (3, town.ljust(35)))


def org_number(digits: str) -> str:
  return record("29", (3, digits.zfill(12)))


def deposit_record(day: str, serial: int, ore: int, count: int) -> str:
  """`day` is SSÅÅMMDD."""
  return record("15", (3, "84800000123456".zfill(35)), (38, day), (46, f"{serial:05}"), (51, f"{ore:018}"), (69, "SEK"), (72, f"{count:08}"))


def end(payments: int, deductions: int, extra: int, deposits: int) -> str:
  return record("70", (3, f"{payments:08}"), (11, f"{deductions:08}"), (19, f"{extra:08}"), (27, f"{deposits:08}"))


def september_file() -> str:
  """Four deposits to the company's bankgiro in September 2026:
  1. 2026-09-14 #12, 1 500,00: an OCR payment (Kund AB, 10017 = invoice 1001) and a free-text one ("Faktura 1002", extra OCR
     10025, a message);
  2. 2026-09-15 #13, 200,00: an OCR payment of 250,00 (10033 = invoice 1003) less a 50,00 deduction;
  3. 2026-09-16 #14, 750,00: one OCR payment (10041 = invoice 1004);
  4. 2026-09-30 #15, 999,00: one payment with no reference."""
  return "\r\n".join(
    [
      start(),
      opening(),
      payment(50000, "10017", payer_bg=PAYER_BG_DIGITS, serial=101),
      name("Kund AB"),
      org_number("5560160680"),
      payment(100000, "Faktura 1002", code="3", serial=102),
      extra_reference("10025", 102),
      info("Tack för leveransen"),
      name("Bolaget i Norr", "AB"),
      address("Storgatan 1", "90325"),
      city("UMEÅ"),
      deposit_record("20260914", 12, 150000, 2),
      opening(),
      payment(25000, "10033", serial=103),
      name("Kund AB"),
      deduction(5000, "9999", code="3", serial=104),
      deposit_record("20260915", 13, 20000, 2),
      opening(),
      payment(75000, "10041", serial=105),
      name("Fjärde Kunden AB"),
      deposit_record("20260916", 14, 75000, 1),
      opening(),
      payment(99900, serial=106),
      deposit_record("20260930", 15, 99900, 1),
      end(5, 1, 1, 4),
    ]
  )
