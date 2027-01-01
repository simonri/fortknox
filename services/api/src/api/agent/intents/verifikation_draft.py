"""verifikation.draft: the assistant on the manual bookkeeping pages (port of src/lib/agent/intents/verifikation-draft.ts): read the
underlag, suggest the accounts, stage the voucher. A draft that exists already is advised on, never staged a second time."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Final

from api.agent.composer.client import EFFORT_STANDARD, SONNET_MODEL
from api.agent.intents.prompt_parts import known, opening, section, sv
from api.agent.intents.shared_rules import AGENT_GROUND_RULES
from api.agent.intents.types import AgentIntent, CaptureContext, PromptTemplateInput, declarative
from api.bookkeeping.line_balance import line_balance
from api.bookkeeping.period_status import resolve_period_status_for_date
from api.reconciliation import db

_KNOWN: Final = "Extraktionen ovan är det vi REDAN VET: fråga inte om leverantör/belopp som står där. Räcker den inte (t.ex. saknar momsbelopp), läs underlaget med gnubok_get_document_content(document_id=…)."  # noqa: E501
_CLOSED: Final = "PERIODEN ÄR STÄNGD (bokslut): ingenting får bokföras på detta datum, och en stängd period kan inte låsas upp. Fråga om årsredovisningen för året är undertecknad, fastställd eller inskickad. Är den inte det hör händelsen hemma i det året: företagets ägare kan öppna året igen under Inställningar → Bokföring → Räkenskapsår (bokslutet återförs med storno), bokföra händelsen där och köra bokslutet igen. Är den det bokförs händelsen som rättelse i det öppna räkenskapsåret: vägled användaren att sätta verifikationsdatumet i en öppen period och hänvisa till det stängda året i texten."  # noqa: E501
_LOCKED: Final = 'PERIODEN ÄR LÅST: ett utkast kan inte bokföras här. Vägled användaren att ändra verifikationsdatumet till en öppen period (utkast redigeras fritt), eller att låsa upp perioden om datumet måste stå kvar: ett låst räkenskapsår under Inställningar → Bokföring → Räkenskapsår, bolagets låsdatum (Periodlåsning, "Bokföring låst t.o.m.") under Inställningar → Bokföring → Bokföring.'  # noqa: E501
_UNREADABLE: Final = "PERIODLÅSET KUNDE INTE LÄSAS: utgå INTE från att perioden är öppen. Be användaren kontrollera låsen innan något bokförs på detta datum: Periodlåsning under Inställningar → Bokföring → Bokföring och räkenskapsåret under Inställningar → Bokföring → Räkenskapsår."  # noqa: E501
_NO_YEAR: Final = "INGET RÄKENSKAPSÅR TÄCKER DATUMET: periodlåset gick inte att avgöra. Kontrollera att verifikationsdatumet ligger inom ett upplagt räkenskapsår innan du föreslår bokföring."  # noqa: E501
_POSTED: Final = "Verifikationen är dessutom redan BOKFÖRD och perioden är inte bevisligen öppen: enligt BFL 5 kap 5 § är storno (omföring i en öppen period) då enda tillåtna rättelsevägen. Föreslå aldrig att rader, belopp eller datum skrivs om i det bokförda verifikatet."  # noqa: E501
_WORK: Final = """Arbetssätt:
1. UNDERLAG FÖRST. Saknas underlaget i sammanhanget ovan: leta bland underlagen (menyn: Dokument → Inkommande) med gnubok_list_inbox_items (och gnubok_list_unmatched_documents). Läs det relevanta underlaget med gnubok_get_inbox_item / gnubok_get_document_content och dra fram datum, belopp, moms och motpart INNAN du föreslår konton. Användaren ser ofta inte underlagets innehåll själv: det är just det du hjälper till med.
2. Föreslå rätt BAS-konton utifrån underlaget och beskrivningen. Syns en motpart: kolla historiken med gnubok_query_journal({ text: "<motpartens namn>", limit: 5 }) och följ tidigare mönster.
3. Säkerställ att debet = kredit. Förklara varje rad kort (i kategori-/kontonamn, inte kontonummer).
4. Är detta egentligen en kund-/leverantörsfaktura eller en bankrad? Be användaren matcha den istället: direktbokning skapar dubbletter.
5. Skapa verifikationen:
   • NY verifikation (inget utkast visas ovan): staga via gnubok_create_voucher när allt stämmer. Ligger underlaget under Underlag: skicka med inbox_item_id så kvittot kopplas till verifikationen automatiskt vid godkännande.
   • BEFINTLIGT utkast (visas ovan): föreslå konton/moms och kontrollera balansen så att användaren kan färdigställa utkastet i formuläret. Staga INTE en ny verifikation för ett utkast som redan finns: det skapar en dubblett.

Svara kort och konkret."""  # noqa: E501

_UNKNOWN: Final = {"period_id": None, "status": "unknown", "lock_date": None}


async def _period_status(ctx: CaptureContext, entry_date: str) -> dict[str, Any]:
  """The lock state the triggers enforce for the date. A lookup that failed is unknown: neither open, nor a lock the user is
  told to open."""
  try:
    async with ctx.session.begin_nested():
      resolved = await resolve_period_status_for_date(ctx.session, ctx.company_id, entry_date)
  except Exception:
    return dict(_UNKNOWN)
  if resolved.lookup_failed:
    return dict(_UNKNOWN)
  return {"period_id": resolved.period_id, "status": resolved.status, "lock_date": resolved.lock_date}


async def _capture(args: dict[str, Any], ctx: CaptureContext) -> dict[str, Any]:
  async def read(sql: str) -> list[dict[str, Any]]:
    params = {"id": str(args["journal_entry_id"]), "company_id": ctx.company_id}
    return await db.guarded(ctx.session, lambda: db.rows(ctx.session, sql, params), [])

  captured: dict[str, Any] = {"entry": None, "current_lines": [], "period_status": None, "description_hint": args.get("description"), "underlag": []}
  entries = (
    await read("SELECT id, entry_date, description, status FROM journal_entries WHERE id = CAST(:id AS uuid) AND company_id = :company_id")
    if args.get("journal_entry_id")
    else []
  )
  if not entries:
    return captured
  captured["entry"] = entries[0]
  captured["current_lines"] = await read(
    """
    SELECT l.account_number, l.debit_amount, l.credit_amount, l.line_description AS description
      FROM journal_entry_lines l JOIN journal_entries e ON e.id = l.journal_entry_id
     WHERE l.journal_entry_id = CAST(:id AS uuid) AND e.company_id = :company_id ORDER BY l.id
    """
  )
  if entries[0]["entry_date"]:
    captured["period_status"] = await _period_status(ctx, entries[0]["entry_date"])
  documents = await read(
    """
    SELECT id, file_name, extracted_data FROM document_attachments
     WHERE journal_entry_id = CAST(:id AS uuid) AND company_id = :company_id AND is_current_version
    """
  )
  for document in documents:
    supplier, invoice, totals = (section(document["extracted_data"], key) for key in ("supplier", "invoice", "totals"))
    captured["underlag"].append(
      {
        "document_id": document["id"],
        "file_name": document["file_name"],
        "merchant_name": supplier.get("name"),
        "receipt_date": invoice.get("invoiceDate"),
        "total_amount": totals.get("total"),
        "vat_amount": totals.get("vatAmount"),
        "currency": invoice.get("currency"),
        "raw_extraction": document["extracted_data"],
      }
    )
  return captured


def _entry_lines(rows: list[dict[str, Any]]) -> list[str]:
  lines = ["", "Befintliga rader:"]
  debit_sum = credit_sum = Decimal(0)
  for row in rows:
    debit, credit = known(row["debit_amount"], 0), known(row["credit_amount"], 0)
    debit_sum += debit
    credit_sum += credit
    debit_text, credit_text = (sv(amount) if amount > 0 else "" for amount in (debit, credit))
    lines.append(f"  {known(row['account_number'], '????')}  {debit_text:>12}  {credit_text:>12}  {known(row['description'], '')}")
  lines.append(f"  SUMMA          {sv(debit_sum):>12}  {sv(credit_sum):>12}")
  difference = line_balance(rows).difference
  if difference != 0:
    lines.append(f"  ⚠ Diff: {sv(difference)}: debet ≠ kredit")
  return lines


def _underlag_line(u: Mapping[str, Any]) -> str:
  currency = known(u["currency"], "SEK")
  parts = [f"{label}={u[key]}" for label, key in (("document_id", "document_id"), ("leverantör", "merchant_name"), ("datum", "receipt_date")) if u[key]]
  parts += [f"{label}={sv(u[key])} {currency}" for label, key in (("total", "total_amount"), ("moms", "vat_amount")) if u[key] is not None]
  unread = f"{known(u['file_name'], 'underlag')} (ingen extraherad data: läs med gnubok_get_document_content)"
  return f"  • {', '.join(parts) or unread}"


def _period_lines(period: Mapping[str, Any], entry: Mapping[str, Any] | None) -> list[str]:
  status = period["status"]
  lock = f", lås: {period['lock_date']}" if period["lock_date"] else ""
  lines = ["", f"Period: {known(period['period_id'])} (status {known(status)}{lock})"]
  if status == "closed":
    lines.append(_CLOSED)
  elif status == "locked":
    lines.append(_LOCKED)
  elif status == "unknown":
    lines.append(_UNREADABLE)
  elif status == "open" and period["period_id"] is None:
    lines.append(_NO_YEAR)
  if entry and entry["status"] == "posted" and status in ("locked", "closed", "unknown"):
    lines.append(_POSTED)
  return lines


def _prompt(given: PromptTemplateInput) -> str:
  captured, entry = given.captured, given.captured["entry"]
  lines = [*opening(given.profile_summary), "Användaren skapar eller redigerar en verifikation."]
  if entry:
    lines.append(f"Verifikation: {entry['id']} ({known(entry['entry_date'])}, status {known(entry['status'])})")
    if entry["description"]:
      lines.append(f"Beskrivning: {entry['description']}")
  elif captured["description_hint"]:
    lines.append(f'Användarens beskrivning än så länge: "{captured["description_hint"]}"')
  else:
    lines.append("Ny verifikation, inga rader än.")
  lines += ["", AGENT_GROUND_RULES, ""]
  if captured["current_lines"]:
    lines += _entry_lines(captured["current_lines"])
  underlag = captured["underlag"]
  if underlag:
    lines += ["", f"UNDERLAG kopplat till verifikationen: {len(underlag)} st. Extraherade fält:", *map(_underlag_line, underlag), "", _KNOWN]
  if captured["period_status"]:
    lines += _period_lines(captured["period_status"], entry)
  return "\n".join([*lines, "", _WORK])


verifikation_draft: Final = AgentIntent(
  id="verifikation.draft",
  button_label="Fråga om denna verifikation",
  sheet_title="Hjälp med verifikation",
  atoms=declarative("swedish-accounting-compliance", "swedish-vat"),
  tools=[
    "gnubok_get_trial_balance",
    "gnubok_query_journal",
    "gnubok_create_voucher",
    "gnubok_get_document_content",
    "gnubok_list_inbox_items",
    "gnubok_list_unmatched_documents",
    "gnubok_get_inbox_item",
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
