"""supplier_invoice.review: a supplier invoice checked before it is attested (port of
src/lib/agent/intents/supplier-invoice-review.ts): account, VAT treatment, missing fields under ML 17 kap 24 §, and what differs
from the supplier's earlier invoices.

An amount is never printed without its currency, and one whose currency is unknown, or other than the invoice's, never stands
among the facts the agent is told not to ask about: that is how 1 200 EUR gets attested as 1 200 SEK."""

import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Final

from api.agent.composer.client import EFFORT_DEEP, OPUS_MODEL
from api.agent.intents.prompt_parts import known, opening, section, sv
from api.agent.intents.shared_rules import AGENT_GROUND_RULES
from api.agent.intents.types import AgentIntent, CaptureContext, PromptTemplateInput, declarative
from api.common.js_error import UNDEFINED, js_str
from api.common.js_json import js_to_number
from api.common.zod import js_trim
from api.currency.currency_utils import sek_of_foreign
from api.money import Number
from api.reconciliation import db

_EXTRACTED: Final = "KÄNDA FAKTA från AI-extraktion av underlaget: fråga INTE om dessa:"
_UNCONFIRMED: Final = "EJ BEKRÄFTADE BELOPP från AI-extraktionen: dessa är INTE kända fakta och bekräftar INTE det registrerade beloppet ovan:"
_NOT_EXTRACTED: Final = "Underlag är bifogat men inte AI-extraherat. Använd gnubok_get_document_content för att läsa PDF/bilden om du behöver fler signaler."
_NO_UNDERLAG: Final = "Inget underlag bifogat. Be användaren ladda upp fakturan om något är otydligt."
_WORK: Final = """Arbetssätt: granska, peka på risker, föreslå.
1. Kontrollera momsbehandling: passar den med leverantörens land + VAT-status?
   - SE-leverantör: 25/12/6 % beroende på vara/tjänst.
   - EU näringsidkare: omvänd skattskyldighet (2614/2645).
   - Bygg i Sverige: omvänd skattskyldighet enligt ML 1 kap 2 § 1 st 4b.
   - Tredje land: import-moms via Tullverket eller deklareras via momsdeklaration ruta 60-62.
2. Valuta: bokföringen sker i SEK. Är fakturan i utländsk valuta är det SEK-beloppet ovan som bokförs, aldrig det nominella beloppet i främmande valuta. Saknas SEK-beloppet (ingen växelkurs lagrad): attestera inte, be användaren fylla i växelkursen först. Ett belopp utan angiven valuta är inte ett SEK-belopp: reda ut valutan innan du räknar på det.
3. Avvikelse mot tidigare fakturor från samma leverantör? Beloppen i ungefär samma härad? Jämför i SEK när valutorna skiljer sig åt: en jämförelse mellan olika valutor säger ingenting.
4. Saknas obligatoriska fält (ML 17 kap 24§): fakturanummer, datum, org.nr, moms-belopp, VAT-id vid reverse charge?
5. Föreslå rätt BAS-konto för varje rad (eller för hela fakturan om bara en summarad finns). Följ leverantörens historik: gnubok_query_journal({ text: "<leverantörens namn>", source_type: "supplier_invoice", limit: 5 }): när du väljer konto.
6. Om du är säker, staga attestering via gnubok_approve_supplier_invoice. Annars: peka på vad som ska klargöras innan attestering.

Var direkt och konkret. Ditt första svar är det första användaren ser."""  # noqa: E501


def _currency(value: Any) -> str | None:
  """The code as stored, in capitals; None for a missing one, which is never taken for SEK."""
  return js_trim(value).upper() or None if isinstance(value, str) else None


def _money(amount: Any, currency: Any) -> str:
  """An extraction can hold an amount as text: what JavaScript reads as no number is unknown, never printed as an amount."""
  if isinstance(amount, str):
    amount = js_to_number(amount)
  if not isinstance(amount, int | float | Decimal) or not math.isfinite(amount):
    return "?"
  return f"{sv(amount)} {_currency(currency) or '(valuta okänd)'}"


def _in_sek(amount: Number | None, amount_sek: Number | None, currency: str | None, rate: Number | None) -> Number | None:
  """The amount in kronor: itself, the stored one, or at the stored rate; None when there is none to state."""
  if amount is None:
    return None
  if _currency(currency) == "SEK":
    return amount
  if amount_sek is not None:
    return amount_sek
  return sek_of_foreign(amount, rate) if rate is not None and rate > 0 else None


async def _capture(args: dict[str, Any], ctx: CaptureContext) -> dict[str, Any]:
  async def read(sql: str, **params: Any) -> list[dict[str, Any]]:
    return await db.guarded(ctx.session, lambda: db.rows(ctx.session, sql, {"company_id": ctx.company_id, **params}), [])

  async def extraction(table: str, column: str, document_id: str) -> dict[str, Any] | None:
    found = await read(f"SELECT extracted_data FROM {table} WHERE {column} = CAST(:id AS uuid) AND company_id = :company_id", id=document_id)
    # maybeSingle answers an error, read as nothing, when several rows match.
    return found[0]["extracted_data"] if len(found) == 1 else None

  invoice_id = str(args.get("supplier_invoice_id"))
  invoices = await read(
    """
    SELECT id, supplier_id, arrival_number, supplier_invoice_number, invoice_date, due_date, status, currency, exchange_rate, subtotal,
           vat_amount, vat_amount_sek, total, total_sek, vat_treatment, reverse_charge, payment_reference, is_credit_note, document_id
      FROM supplier_invoices WHERE id = CAST(:id AS uuid) AND company_id = :company_id
    """,
    id=invoice_id,
  )
  if not invoices:
    return {"invoice": None, "supplier": None, "items": [], "recent_invoices_from_supplier": [], "inbox_extraction": None, "document_extraction": None}
  invoice = invoices[0]
  supplier_id, document_id = invoice.pop("supplier_id"), invoice["document_id"]
  suppliers, recent = [], []
  if supplier_id:
    suppliers = await read(
      "SELECT id, name, org_number, vat_number, country FROM suppliers WHERE id = CAST(:id AS uuid) AND company_id = :company_id", id=supplier_id
    )
    recent = await read(
      """
      SELECT supplier_invoice_number AS invoice_number, invoice_date, total, total_sek, currency, exchange_rate, status FROM supplier_invoices
       WHERE supplier_id = CAST(:supplier_id AS uuid) AND company_id = :company_id AND id <> CAST(:id AS uuid)
       ORDER BY invoice_date DESC LIMIT 5
      """,
      supplier_id=supplier_id,
      id=invoice_id,
    )
  items = await read(
    """
    SELECT i.description, i.quantity, i.unit_price, i.line_total, i.vat_rate, i.account_number
      FROM supplier_invoice_items i JOIN supplier_invoices s ON s.id = i.supplier_invoice_id
     WHERE i.supplier_invoice_id = CAST(:id AS uuid) AND s.company_id = :company_id
    """,
    id=invoice_id,
  )
  return {
    "invoice": invoice,
    "supplier": suppliers[0] if suppliers else None,
    "items": items,
    "recent_invoices_from_supplier": recent,
    "inbox_extraction": await extraction("invoice_inbox_items", "document_id", document_id) if document_id else None,
    "document_extraction": await extraction("document_attachments", "id", document_id) if document_id else None,
  }


def _supplier_line(supplier: Mapping[str, Any]) -> str:
  parts = []
  if supplier["name"]:
    parts.append(f"Leverantör: {supplier['name']}")
  if supplier["country"] and supplier["country"] != "SE":
    parts.append(f"({supplier['country']})")
  if supplier["org_number"]:
    parts.append(f"org.nr {supplier['org_number']}")
  if supplier["vat_number"]:
    parts.append(f"VAT {supplier['vat_number']}")
  return f"- {' '.join(parts)}"


def _sek_line(inv: Mapping[str, Any]) -> str:
  """What a foreign invoice is booked on, or that it is missing."""
  total = _in_sek(inv["total"], inv["total_sek"], inv["currency"], inv["exchange_rate"])
  vat = _in_sek(inv["vat_amount"], inv["vat_amount_sek"], inv["currency"], inv["exchange_rate"])
  if total is None:
    return (
      f"- SEK-BELOPP SAKNAS: ingen växelkurs är lagrad på fakturan. {_money(inv['total'], inv['currency'])} är INTE {sv(inv['total'])} SEK. "
      + "Attestera inte på det nominella beloppet: växelkursen måste fyllas i först."
    )
  rate = "" if inv["exchange_rate"] is None else f", växelkurs {js_str(inv['exchange_rate'])}"
  return f"- I SEK (bokföringen sker i SEK): {sv(total)} SEK (moms {'?' if vat is None else f'{sv(vat)} SEK'}){rate}"


def _invoice_lines(inv: Mapping[str, Any], supplier: Mapping[str, Any] | None) -> list[str]:
  lines = [
    "Granska denna leverantörsfaktura innan attestering:",
    f"- Ankomst #{js_str(known(inv['arrival_number']))} / Fakturanummer {known(inv['supplier_invoice_number'], 'saknas')}",
  ]
  if supplier:
    lines.append(_supplier_line(supplier))
  lines += [
    f"- Status: {known(inv['status'])} | Datum: {known(inv['invoice_date'])} | Förfaller: {known(inv['due_date'])}",
    f"- Belopp: {_money(inv['total'], inv['currency'])} (moms {_money(inv['vat_amount'], inv['currency'])})",
  ]
  if _currency(inv["currency"]) != "SEK" and inv["total"] is not None:
    lines.append(_sek_line(inv))
  lines.append(f"- Momskod: {known(inv['vat_treatment'])}{' (omvänd skattskyldighet flaggad)' if inv['reverse_charge'] else ''}")
  if inv["payment_reference"]:
    lines.append(f"- OCR / referens: {inv['payment_reference']}")
  if inv["is_credit_note"]:
    lines.append("- DETTA ÄR EN KREDITFAKTURA")
  return [*lines, ""]


def _item_line(item: Mapping[str, Any], currency: str | None) -> str:
  rate = "?" if item["vat_rate"] is None else f"{js_str(item['vat_rate'])}%"
  account = item["account_number"] or "(ingen kontering)"
  return f"  • {known(item['description'], '(beskrivning saknas)')}: {_money(item['line_total'], currency)} ({rate}) → {account}"


def _earlier_line(row: Mapping[str, Any]) -> str:
  amount = _money(row["total"], row["currency"])
  if row["total"] is not None and _currency(row["currency"]) != "SEK":
    sek = _in_sek(row["total"], row["total_sek"], row["currency"], row["exchange_rate"])
    amount = amount if sek is None else f"{amount} ({sv(sek)} SEK)"
  return f"  • {known(row['invoice_number'])} ({known(row['invoice_date'])}, {known(row['status'])}): {amount}"


def _extraction_lines(extraction: Mapping[str, Any], inv: Mapping[str, Any]) -> list[str]:
  """What was read off the document. Its amounts are known facts only when they are in the currency the invoice is registered in."""
  supplier, totals = section(extraction, "supplier"), section(extraction, "totals")
  breakdown = extraction.get("vatBreakdown") or []
  currency, registered = _currency(section(extraction, "invoice").get("currency")), _currency(inv["currency"])
  amounts = []
  if totals.get("total") is not None:
    amounts.append(f"- Total (PDF): {_money(totals['total'], currency)}")
  if totals.get("vatAmount") is not None:
    amounts.append(f"- Moms (PDF): {_money(totals['vatAmount'], currency)}")
  if breakdown:
    amounts.append(f"- Momsuppdelning: {'; '.join(f'{js_str(b.get("rate", UNDEFINED))}%: {_money(b.get("amount"), currency)}' for b in breakdown)}")
  confirmed = currency is not None and currency == registered
  facts = [
    f"- {label} (PDF): {supplier[key]}" for label, key in (("Leverantör", "name"), ("Org.nr", "orgNumber"), ("VAT-nr", "vatNumber")) if supplier.get(key)
  ]
  if confirmed:
    facts += amounts
  lines = [_EXTRACTED, *facts, ""] if facts else []
  if amounts and not confirmed:
    lines += [_UNCONFIRMED, *amounts]
    if currency is None:
      lines.append(
        f"- Extraktionen anger ingen valuta. Fakturan är registrerad i {registered or 'okänd valuta'}: ett belopp utan valuta kan varken "
        + "bekräfta eller motsäga det registrerade beloppet. Behandla det ALDRIG som kronor."
      )
    else:
      lines.append(
        f"- ⚠ VALUTAKONFLIKT: fakturan är registrerad i {registered or 'okänd valuta'} men underlaget anger {currency}. Attestera inte förrän det "
        + "är utrett vilken valuta som gäller: ett av beloppen är fel registrerat."
      )
    lines += [
      "- Fastställ valuta och belopp INNAN du attesterar: läs underlaget med "
      + f"gnubok_get_document_content(document_id={known(inv['document_id'], '…')}), eller fråga användaren.",
      "",
    ]
  return lines


def _prompt(given: PromptTemplateInput) -> str:
  captured, inv = given.captured, given.captured["invoice"]
  if not inv:
    return (
      "Användaren öppnade hjälpfönstret från en leverantörsfaktura, men fakturan kunde inte hittas. Be om mer information och försök hjälpa på generell nivå."
    )
  lines = [*opening(given.profile_summary), AGENT_GROUND_RULES, "", *_invoice_lines(inv, captured["supplier"])]
  if captured["items"]:
    lines += ["Rader:", *(_item_line(item, inv["currency"]) for item in captured["items"][:20]), ""]
  if captured["recent_invoices_from_supplier"]:
    lines += ["Tidigare fakturor från samma leverantör (för anomalikontroll):", *map(_earlier_line, captured["recent_invoices_from_supplier"]), ""]
  extraction = known(captured["inbox_extraction"], captured["document_extraction"])
  if extraction is not None:
    lines += _extraction_lines(extraction, inv)
  else:
    lines += [_NOT_EXTRACTED if inv["document_id"] else _NO_UNDERLAG, ""]
  return "\n".join([*lines, _WORK])


supplier_invoice_review: Final = AgentIntent(
  id="supplier_invoice.review",
  button_label="Granska med assistent",
  sheet_title="Granska leverantörsfaktura",
  atoms=declarative("swedish-vat", "swedish-invoice-compliance", "swedish-accounting-compliance"),
  tools=[
    "gnubok_get_supplier_ledger",
    "gnubok_query_journal",
    "gnubok_get_document_content",
    "gnubok_approve_supplier_invoice",
    "gnubok_credit_supplier_invoice",
    "gnubok_load_skill",
    "gnubok_search_tools",
    "gnubok_remember_fact",
    "gnubok_forget_fact",
  ],
  model=OPUS_MODEL,
  thinking_effort=EFFORT_DEEP,
  capture=_capture,
  prompt_template=_prompt,
)
