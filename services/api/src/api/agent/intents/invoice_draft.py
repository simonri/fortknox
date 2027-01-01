"""invoice.draft: advice beside the invoice form (port of src/lib/agent/intents/invoice-draft.ts): VAT treatment, terms, credit
notes, EU customers. The user writes the invoice in the form, so the tools that create or send one are left out."""

from typing import Any, Final

from api.agent.composer.client import EFFORT_STANDARD, SONNET_MODEL
from api.agent.intents.prompt_parts import known, opening, sv
from api.agent.intents.shared_rules import AGENT_GROUND_RULES
from api.agent.intents.types import AgentIntent, CaptureContext, PromptTemplateInput, declarative
from api.common.js_error import js_str
from api.reconciliation import db

_NO_CUSTOMER: Final = (
  "Ingen kund vald ännu. Be användaren välja eller skapa en kund först om de behöver hjälp med momsbehandling: momskod beror på kundens land och typ."
)
_WORK: Final = """Arbetssätt: hämta information via verktygsanrop FÖRST (tyst: statusraderna visar att du söker, och ditt resonemang sker i tankekanalen), föreslå sedan. Skriv din förklaring EN gång efteråt, inte i flera block runt anropen.
- Hjälp användaren välja rätt momsbehandling baserat på kundens land + typ + VAT-validering:
  · SE-kund: 25/12/6 % beroende på vara/tjänst.
  · EU näringsidkare med validerat VAT-nr: omvänd skattskyldighet (reverse charge) på tjänster.
  · EU privatperson: SE-moms (eller OSS-tröskel om varor).
  · Utanför EU: export, 0 %.
- Föreslå betalningsvillkor, OCR/Bankgiro-uppgifter, eventuell ROT/RUT, EU-text på fakturan vid reverse charge.
- Du SKAPAR INTE fakturan. Användaren gör det själv i formuläret. Du rådger.
- Om kunden saknar VAT-nummer men är EU-näringsidkare, säg till: VIES-validering krävs för reverse charge.

Var direkt: ditt första svar är det första användaren ser."""  # noqa: E501


async def _capture(args: dict[str, Any], ctx: CaptureContext) -> dict[str, Any]:
  """The customer is the one picked, or the invoice's own: from /invoices/[id] only the invoice is known. A failed read leaves
  its part out."""

  async def read(sql: str, **params: Any) -> list[dict[str, Any]]:
    return await db.guarded(ctx.session, lambda: db.rows(ctx.session, sql, {"company_id": ctx.company_id, **params}), [])

  invoice_id, customer_id = args.get("invoice_id"), args.get("customer_id")
  invoices = (
    await read(
      "SELECT id, invoice_number, status, total, currency, customer_id FROM invoices WHERE id = CAST(:id AS uuid) AND company_id = :company_id",
      id=str(invoice_id),
    )
    if invoice_id
    else []
  )
  invoice = invoices[0] if invoices else None
  if customer_id is None and invoice:
    customer_id = invoice["customer_id"]
  customers, recent = [], []
  if customer_id:
    customers = await read(
      """
      SELECT id, name, customer_type, country, vat_number, vat_number_validated, org_number FROM customers
       WHERE id = CAST(:id AS uuid) AND company_id = :company_id
      """,
      id=str(customer_id),
    )
    recent = await read(
      """
      SELECT invoice_number, invoice_date, status, total, currency FROM invoices
       WHERE customer_id = CAST(:id AS uuid) AND company_id = :company_id ORDER BY invoice_date DESC LIMIT 5
      """,
      id=str(customer_id),
    )
  settings = await read("SELECT moms_period, vat_registered, accounting_method, invoice_default_days FROM company_settings WHERE company_id = :company_id")
  return {
    "customer": customers[0] if customers else None,
    "recent_invoices": recent,
    "invoice": {key: value for key, value in invoice.items() if key != "customer_id"} if invoice else None,
    "company_invoice_context": settings[0] if settings else None,
  }


def _customer_lines(customer: dict[str, Any], recent: list[dict[str, Any]]) -> list[str]:
  lines = [
    "KUND (vald):",
    f"- Namn: {known(customer['name'], '(saknas)')}",
    f"- Typ: {known(customer['customer_type'], '(saknas)')}",
    f"- Land: {known(customer['country'], 'SE')}",
  ]
  if customer["vat_number"]:
    lines.append(f"- VAT-nummer: {customer['vat_number']} {'(validerat via VIES)' if customer['vat_number_validated'] else '(ej validerat)'}")
  if customer["org_number"]:
    lines.append(f"- Org.nr: {customer['org_number']}")
  lines.append("")
  if recent:
    lines.append("Senaste fakturor till denna kund:")
    for row in recent:
      amount = "?" if row["total"] is None else f"{sv(row['total'])} {known(row['currency'], 'SEK')}"
      lines.append(f"  • {known(row['invoice_number'])} ({known(row['invoice_date'])}, {known(row['status'])}): {amount}")
    lines.append("")
  return lines


def _known_facts(settings: dict[str, Any]) -> list[str]:
  facts = []
  if settings["moms_period"]:
    facts.append(f"- Momsperiod: {settings['moms_period']}")
  if settings["vat_registered"] is not None:
    facts.append(f"- Momsregistrerad: {'ja' if settings['vat_registered'] else 'nej'}")
  if settings["accounting_method"]:
    facts.append(f"- Bokföringsmetod: {settings['accounting_method']}")
  if settings["invoice_default_days"] is not None:
    facts.append(f"- Standardbetalningsvillkor: {js_str(settings['invoice_default_days'])} dagar")
  return ["KÄNDA FAKTA (fråga inte om dessa):", *facts, ""] if facts else []


def _prompt(given: PromptTemplateInput) -> str:
  captured = given.captured
  lines = [*opening(given.profile_summary), "Användaren håller på att skriva en faktura. Hjälp dem komma rätt.", "", AGENT_GROUND_RULES, ""]
  lines += _customer_lines(captured["customer"], captured["recent_invoices"]) if captured["customer"] else [_NO_CUSTOMER, ""]
  if captured["company_invoice_context"]:
    lines += _known_facts(captured["company_invoice_context"])
  return "\n".join([*lines, _WORK])


invoice_draft: Final = AgentIntent(
  id="invoice.draft",
  button_label="Fråga om denna faktura",
  sheet_title="Hjälp med faktura",
  atoms=declarative("swedish-vat", "swedish-invoice-compliance", "swedish-e-invoicing"),
  tools=[
    "gnubok_list_customers",
    "gnubok_create_customer",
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
