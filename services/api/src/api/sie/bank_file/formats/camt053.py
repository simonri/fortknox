"""ISO 20022 camt.053 (BankToCustomerStatement) XML, any version (port of src/lib/import/bank-file/formats/camt053.ts).

One row per <Ntry>: the amount that hit the account, which is what the statement balance and the bank feed carry. An entry
with several <TxDtls> (a Bankgiro deposit batch) stays one row, and no single payment's payer or OCR is attributed to the
whole batch."""

from api.common.js_regex import js_re
from api.common.zod import js_trim, js_trim_start
from api.money import js_round2, parse_swedish_amount
from api.sie.bank_file.account_identity import account_identity, shared_account_identity
from api.sie.bank_file.types import BankFileAccountIdentity, BankFileFormat, BankFileParseIssue, BankFileParseResult, ParsedBankTransaction
from api.sie.shared.encoding import prepare_content
from api.sie.shared.iso20022_xml import extract_elements, extract_entry_date, extract_nested_text, extract_text_content, strip_namespace_prefixes

_NAME = "ISO 20022 camt.053"
_MARKERS = ("camt.053", "bktocstmrstmt", "banktocustomerstatement")

# The entry's own <Amt> comes before <AmtDtls> and the per-payment amounts in <NtryDtls>.
_AMOUNT = js_re(r"<Amt(?:\s[^>]*)?>([^<]+)<\/Amt>", "i")
_AMOUNT_CURRENCY = js_re(r"""<Amt\s[^>]*Ccy=["']([^"']+)["'][^>]*>""", "i")
_ENTRY = js_re(r"<Ntry(?=[\s>/])", "i")
_SPACES = js_re(r"\s+")


def _detect(content: str, filename: str) -> bool:
  """By content, whatever the extension (crm#1160): a statement from a bank's file service arrives as .txt, .053 or with no
  extension. The XML check keeps a CSV that mentions "camt.053" in a description from being claimed."""
  lower = js_trim_start(prepare_content(content)).lower()
  return (lower.startswith("<") or filename.lower().endswith(".xml")) and any(marker in lower for marker in _MARKERS)


def _entry_key(date: str, servicer_ref: str | None, entry_ref: str | None) -> str | None:
  """entryKey: the entry's identity across files, the input of its external_id. Neither reference is safe alone: banks may
  number <NtryRef> per statement and may repeat an <AcctSvcrRef>, and a reused key makes ingest skip a later month's entry
  as already imported."""
  return "_".join(filter(None, (date, servicer_ref, entry_ref))) if servicer_ref or entry_ref else None


def _read_entry(entry: str, index: int, statement_currency: str) -> ParsedBankTransaction | BankFileParseIssue:
  """The entry as a row, or why it is none."""
  row = index + 1
  # A pending or informational entry is no booking: the booked version arrives in a later statement. .001.02 writes the
  # status as text, .001.08 and later wrap it in <Cd>.
  status = (extract_nested_text(entry, "Sts", "Cd") or extract_text_content(entry, "Sts") or "").upper()
  if status in ("PDNG", "INFO"):
    return {"row": row, "message": f"Post {row} är inte bokförd ({status}) och hoppas över.", "severity": "info"}

  value_date = extract_entry_date(entry, "ValDt")
  date = extract_entry_date(entry, "BookgDt") or value_date
  if not date:
    return {"row": row, "message": f"Ogiltigt eller saknat datum i post {row}", "severity": "warning"}

  amount_text = _AMOUNT.search(entry)
  if not amount_text:
    return {"row": row, "message": f"Belopp saknas i post {row}", "severity": "warning"}
  # ISO 20022 amounts are xs:decimal: a dot, whatever the country.
  amount = parse_swedish_amount(amount_text[1], ".")
  if amount is None:
    return {"row": row, "message": f"Ogiltigt belopp: {amount_text[1]}", "severity": "warning"}
  currency = _AMOUNT_CURRENCY.search(entry)
  debit = extract_text_content(entry, "CdtDbtInd") == "DBIT"

  # With several <TxDtls> the payers, OCRs and end-to-end ids belong to the parts, not to the booked total.
  payments = len(extract_elements(entry, "TxDtls"))
  payment = entry if payments <= 1 else ""
  description = (
    extract_text_content(entry, "AddtlNtryInf")
    or extract_text_content(payment, "Ustrd")
    or (f"Samlingspost, {payments} betalningar" if payments > 1 else "Unknown")
  )
  party = "Cdtr" if debit else "Dbtr"
  counterparty = extract_text_content(payment, f"{party}Nm") or extract_nested_text(payment, party, "Nm")
  iban = extract_nested_text(payment, f"{party}Acct", "IBAN")
  # NOTPROVIDED is the ISO 20022 placeholder for "no id", not an id.
  end_to_end_id = extract_text_content(payment, "EndToEndId")
  entry_ref = extract_text_content(entry, "NtryRef")
  servicer_ref = extract_text_content(entry, "AcctSvcrRef")
  # In the PSD2 form ingest classifies (PMNT-RCDT-ESCT).
  transaction_code = (extract_nested_text(entry, "Domn", "Cd"), extract_nested_text(entry, "Fmly", "Cd"), extract_text_content(entry, "SubFmlyCd"))
  balance = extract_text_content(entry, "ClsgAvlblAmt") or extract_text_content(entry, "ClsgBookdAmt")

  return {
    "date": date,
    "description": js_trim(description),
    "amount": -abs(amount) if debit else abs(amount),
    "currency": currency[1] if currency else statement_currency,
    "balance": parse_swedish_amount(balance, "."),
    # Only the <Ref> of <CdtrRefInf>: a bare <Ref> also reads what a <Refs> before it holds.
    "reference": extract_nested_text(payment, "CdtrRefInf", "Ref"),
    "counterparty": js_trim(counterparty or "") or None,
    "raw_line": _entry_key(date, servicer_ref, entry_ref) or f"camt053_entry_{index}",
    "value_date": value_date,
    "end_to_end_id": end_to_end_id if end_to_end_id and end_to_end_id.upper() != "NOTPROVIDED" else None,
    "provider_transaction_id": servicer_ref or entry_ref,
    "counterparty_iban": _SPACES.sub("", iban).upper() if iban else None,
    "bank_transaction_code": "-".join(filter(None, transaction_code)) or None,
  }


def _header_account(statement: str) -> BankFileAccountIdentity | None:
  entry = _ENTRY.search(statement)
  accounts = extract_elements(statement[: entry.start()] if entry else statement, "Acct")
  if not accounts:
    return None
  return account_identity(iban=extract_text_content(accounts[0], "IBAN"), account_number=extract_nested_text(accounts[0], "Othr", "Id"))


def _parse(content: str) -> BankFileParseResult:
  xml = strip_namespace_prefixes(prepare_content(content))
  entries = extract_elements(xml, "Ntry")
  transactions: list[ParsedBankTransaction] = []
  issues: list[BankFileParseIssue] = []
  if not entries:
    issues.append({"row": 0, "message": "Inga transaktioner (<Ntry>) hittades i camt.053-filen.", "severity": "error"})

  statement_currency = extract_text_content(xml, "Ccy") or "SEK"
  for index, entry in enumerate(entries):
    read = _read_entry(entry, index, statement_currency)
    if "severity" in read:
      issues.append(read)
    else:
      transactions.append(read)

  dates = sorted(tx["date"] for tx in transactions)
  return {
    "format": "camt053",
    "format_name": _NAME,
    "transactions": transactions,
    # The account the statements are for (crm#1204), read above each one's first entry, so no counterparty's is taken for it.
    "account": shared_account_identity(map(_header_account, extract_elements(xml, "Stmt"))),
    "date_from": dates[0] if dates else None,
    "date_to": dates[-1] if dates else None,
    "issues": issues,
    "stats": {
      "total_rows": len(entries),
      "parsed_rows": len(transactions),
      "skipped_rows": len(entries) - len(transactions),
      "total_income": js_round2(sum(tx["amount"] for tx in transactions if tx["amount"] > 0)),
      "total_expenses": js_round2(sum(tx["amount"] for tx in transactions if tx["amount"] < 0)),
    },
  }


CAMT053_FORMAT = BankFileFormat(
  id="camt053", name=_NAME, description="ISO 20022 BankToCustomerStatement (XML)", file_extensions=(".xml",), detect=_detect, parse=_parse
)
