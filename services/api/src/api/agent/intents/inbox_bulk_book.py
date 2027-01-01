"""inbox.bulk-book: the underlag ticked in the inbox, booked as a group (port of src/lib/agent/intents/inbox-bulk-book.ts). Each is
booked against its matched bank transaction with one category and VAT treatment per homogeneous group
(gnubok_bulk_book_inbox_items, which stages one approval).

A bank amount travels with its own currency, and its value in kronor is a field of its own that stays empty when a foreign row
stores none: a foreign amount printed as SEK gets booked as SEK."""

from collections.abc import Mapping
from typing import Any, Final

from sqlalchemy.exc import DBAPIError

from api.agent.composer.client import EFFORT_STANDARD, SONNET_MODEL
from api.agent.intents.prompt_parts import known, opening, section, sv
from api.agent.intents.types import AgentIntent, CaptureContext, PromptTemplateInput, declarative
from api.common.db_error import db_error
from api.currency.currency_utils import sek_of_foreign
from api.money import Number
from api.reconciliation import db

_WORK_BANK: Final = """Arbetssätt:
- Boka via banktransaktionen (Modell B): verktyget bokför varje underlag mot dess matchade banktransaktion. Bankraden ovan visar sitt eget belopp med sin egen valuta, och SEK-beloppet inom parentes när ett sådant finns lagrat. Står raden i SEK, eller har ett SEK-belopp inom parentes, behöver du inte räkna om valuta."""  # noqa: E501
_NO_RATE: Final = '- VÄXELKURS SAKNAS på minst en bankrad ovan (markerad "SEK-belopp saknas"). Det beloppet är i utländsk valuta, INTE i SEK: behandla det aldrig som ett SEK-belopp. Bulkbokför inte den raden på egen hand: säg till användaren att transaktionens växelkurs/SEK-belopp behöver fyllas i först, och bokför de övriga raderna som vanligt.'  # noqa: E501
_WORK: Final = """- GRUPPERA de bokförbara underlagen efter leverantör/typ. Samma slags kostnad → samma kategori + momsbehandling. För varje homogen grupp anropar du gnubok_bulk_book_inbox_items med gruppens item_ids, en kategori (enum) och vat_treatment.
- MOMS: säljarens land och om säljaren har debiterat moms avgör, aldrig valutan (en svensk säljare kan fakturera i EUR med 25 % moms, en utländsk i SEK utan moms). En tjänst från en säljare i ett annat land som INTE har debiterat moms på underlaget är omvänd skattskyldighet → vat_treatment="reverse_charge"; verktyget läser rutan på varje underlag (21 EU, 22 utanför EU, 20 varor från EU) och hoppar över underlag där landet inte går att läsa eller där säljaren har debiterat moms. En svensk säljare med debiterad moms → standard_25 (eller den sats underlaget visar). Gissa aldrig: läs säljarens land (VAT-nummer, adress) och momsen på underlaget, med gnubok_get_inbox_item när du är osäker.
- KOLLA HUR MOTPARTEN BOKFÖRTS FÖRUT med gnubok_query_journal({ text: "<leverantör>", limit: 5 }) innan du väljer kategori. Följ ett tydligt tidigare mönster om inte underlaget motsäger det.
- HOPPA ÖVER ej matchade underlag: be användaren matcha dem mot en banktransaktion först ("Matcha mot transaktion" under Underlag), så kan de bulkbokföras i nästa runda. Bokför ALDRIG ett underlag utan matchad transaktion via det här flödet.
- Förklara kort VARFÖR du valde kategori + momsbehandling: använd kategori-namn (t.ex. "Programvara/IT-tjänster"), aldrig ett BAS-kontonummer. Godkännandekortet visar antal, konto och moms; upprepa inte de siffrorna och säg inte att operationen är "stagead".

Var direkt."""  # noqa: E501


def _tx_sek(tx: Mapping[str, Any]) -> Number | None:
  """The bank row's size in kronor: itself, its stored amount_sek, or its amount at the stored rate; None when it has neither."""
  if tx["amount"] is None:
    return None
  if known(tx["currency"], "SEK").upper() == "SEK":
    return abs(tx["amount"])
  if tx["amount_sek"] is not None:
    return abs(tx["amount_sek"])
  rate = tx["exchange_rate"]
  return None if rate is None or rate <= 0 else abs(sek_of_foreign(tx["amount"], rate))


def _bank_amount(item: Mapping[str, Any]) -> str | None:
  if item["tx_amount"] is None:
    return None
  currency = known(item["tx_currency"], "SEK")
  own = f"{sv(item['tx_amount'])} {currency}"
  if currency == "SEK":
    return own
  if item["tx_amount_sek"] is not None:
    return f"{own} ({sv(item['tx_amount_sek'])} SEK)"
  return f"{own} (SEK-belopp saknas: ingen växelkurs lagrad på transaktionen)"


def _status(row: Mapping[str, Any]) -> str:
  if row["created_journal_entry_id"] or row["created_supplier_invoice_id"]:
    return "already_booked"
  return "bookable" if row["matched_transaction_id"] else "not_matched"


async def _rows(ctx: CaptureContext, table: str, columns: str, ids: list[str]) -> list[dict[str, Any]]:
  """A read that fails raises: unread, the agent would be told there is no underlag, or miss every bank amount without a word."""
  try:
    return await db.rows(
      ctx.session,
      f"SELECT {columns} FROM {table} WHERE company_id = :company_id AND id = ANY(CAST(:ids AS uuid[]))",
      {"company_id": ctx.company_id, "ids": ids},
    )
  except DBAPIError as error:
    raise db_error(error) from error


async def _capture(args: dict[str, Any], ctx: CaptureContext) -> dict[str, Any]:
  given = args.get("item_ids")
  ids = list(dict.fromkeys(i for i in given if isinstance(i, str))) if isinstance(given, list) else []
  if not ids:
    return {"items": [], "bookable_count": 0}
  rows = await _rows(ctx, "invoice_inbox_items", "id, matched_transaction_id, created_journal_entry_id, created_supplier_invoice_id, extracted_data", ids)
  tx_ids = list({row["matched_transaction_id"] for row in rows if row["matched_transaction_id"]})
  txs = await _rows(ctx, "transactions", "id, date, amount, currency, amount_sek, exchange_rate, description", tx_ids) if tx_ids else []
  tx_by_id = {tx["id"]: tx for tx in txs}
  items = []
  for row in rows:
    supplier, invoice, totals = (section(row["extracted_data"], key) for key in ("supplier", "invoice", "totals"))
    tx = tx_by_id.get(row["matched_transaction_id"])
    items.append(
      {
        "item_id": row["id"],
        "status": _status(row),
        "merchant_name": supplier.get("name"),
        "invoice_date": invoice.get("invoiceDate"),
        "total": totals.get("total"),
        "vat_amount": totals.get("vatAmount"),
        "currency": invoice.get("currency"),
        "tx_date": tx["date"] if tx else None,
        "tx_amount": abs(tx["amount"]) if tx and tx["amount"] is not None else None,
        "tx_currency": known(tx["currency"], "SEK").upper() if tx else None,
        "tx_amount_sek": _tx_sek(tx) if tx else None,
        "tx_description": tx["description"] if tx else None,
      }
    )
  return {"items": items, "bookable_count": sum(item["status"] == "bookable" for item in items)}


def _bookable_line(item: Mapping[str, Any]) -> str:
  currency = known(item["currency"], "SEK")
  parts = [f"item_id={item['item_id']}"]
  if item["merchant_name"]:
    parts.append(f"leverantör={item['merchant_name']}")
  if item["total"] is not None:
    parts.append(f"belopp={sv(item['total'])} {currency}")
  if item["vat_amount"] is not None:
    parts.append(f"moms={sv(item['vat_amount'])} {currency}")
  bank = _bank_amount(item)
  if bank:
    parts.append(f"bank={bank}")
  if item["tx_date"]:
    parts.append(f"datum={item['tx_date']}")
  return f"  • {', '.join(parts)}"


def _unmatched_line(item: Mapping[str, Any]) -> str:
  label = known(item["merchant_name"], known(item["tx_description"], item["item_id"]))
  return f"  • {label}" if item["total"] is None else f"  • {label} ({sv(item['total'])} {known(item['currency'], 'SEK')})"


def _prompt(given: PromptTemplateInput) -> str:
  items = given.captured["items"]
  if not items:
    return (
      "Användaren öppnade hjälpfönstret från en markering under Underlag, men inga underlag kunde läsas. "
      + "Be användaren markera underlagen igen och försök på nytt."
    )
  bookable, unmatched, booked = ([i for i in items if i["status"] == status] for status in ("bookable", "not_matched", "already_booked"))
  lines = [
    *opening(given.profile_summary),
    f"Användaren har markerat {len(items)} underlag under Underlag och vill bulkbokföra dem.",
    "",
    f"MARKERADE UNDERLAG ({len(bookable)} bokförbara, {len(unmatched)} saknar matchad transaktion, {len(booked)} redan bokförda):",
    *map(_bookable_line, bookable),
  ]
  if unmatched:
    lines += ["", "EJ MATCHADE (kan inte bulkbokföras förrän de matchats mot en banktransaktion):", *map(_unmatched_line, unmatched)]
  lines += ["", _WORK_BANK]
  if any(i["tx_amount"] is not None and known(i["tx_currency"], "SEK") != "SEK" and i["tx_amount_sek"] is None for i in bookable):
    lines.append(_NO_RATE)
  return "\n".join([*lines, _WORK])


inbox_bulk_book: Final = AgentIntent(
  id="inbox.bulk-book",
  button_label="Fråga assistenten",
  sheet_title="Bulkbokför underlag",
  atoms=declarative("swedish-vat", "swedish-accounting-compliance", "swedish-invoice-compliance"),
  tools=[
    "gnubok_bulk_book_inbox_items",
    "gnubok_categorize_transaction",
    "gnubok_query_journal",
    "gnubok_get_document_content",
    "gnubok_list_inbox_items",
    "gnubok_load_skill",
    "gnubok_search_tools",
    "gnubok_remember_fact",
    "gnubok_forget_fact",
  ],
  model=SONNET_MODEL,
  thinking_effort=EFFORT_STANDARD,
  capture=_capture,
  prompt_template=_prompt,
)
