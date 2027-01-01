"""transaction.categorization: how to book one bank transaction (port of src/lib/agent/intents/transaction-categorization.ts). Its
tools stay at the row in question, and everything already known about its underlag is in the prompt: what was read off it, and what
the person answered about it in another channel, which outranks the reading."""

from collections.abc import Mapping
from typing import Any, Final

from api.agent.composer.client import EFFORT_STANDARD, SONNET_MODEL
from api.agent.context.chat_clarifications import render_clarification_lines, summarise_clarifications
from api.agent.context.underlag_candidates import find_underlag_candidates
from api.agent.intents.prompt_parts import known, opening, section, sv
from api.agent.intents.types import AgentIntent, CaptureContext, PromptTemplateInput, declarative
from api.common.js_error import js_str
from api.money import js_math_round
from api.reconciliation import db

_NO_UNDERLAG: Final = """UNDERLAG: saknas.

BFL 7 kap kräver ett underlag för varje affärshändelse. Innan du föreslår bokföring:
1. Säg till användaren att vi behöver underlaget (kvitto eller faktura).
2. Beskriv KORT hur de får in det:
     • **Gå till Inkommande** (menyn: Dokument → Inkommande) och dra in PDF:en eller bilden där. AI:n läser dokumentet automatiskt.
     • Alternativt: vidarebefordra fakturan/kvittot via e-post till företagets inkorgsadress: det landar under Underlag.
     • När underlaget ligger under Underlag klickar de "Matcha mot transaktion" och väljer denna transaktion. Då dyker det upp här som UNDERLAG på nästa fråga.
3. Om användaren ändå är säker på vad det är (t.ex. en återkommande mjukvaruprenumeration), erbjud att bokföra utan underlag mot en uttrycklig notering, och förklara att underlaget måste bifogas TILL VERIFIKATIONEN i efterhand (öppna verifikationen i Bokföring och ladda upp där). Skicka INTE användaren tillbaka till Underlag efter att en verifikation skapats: Underlag är för dokument som inte ännu är kopplade till en bokföring.

Skicka ALDRIG användaren till chatten för att ladda upp filen: den vägen är borttagen."""  # noqa: E501
_KNOWN: Final = 'VIKTIGT: extraktionen ovan är det vi REDAN VET. Återupprepa inte frågor som "vilken leverantör är det?" eller "vad var beloppet?": det står ovan. Använd uppgifterna direkt och föreslå kategori + moms-behandling.'  # noqa: E501
_ANSWERED: Final = 'Rader märkta "uppgivna av användaren" kommer från en tidigare konversation om samma underlag (t.ex. WhatsApp när kvittot skickades in). Det är MÄNSKLIGT bekräftade uppgifter och väger tyngre än vad du själv läser ut ur bilden. Fråga ALDRIG om något som redan står där; behöver du komplettera, fråga bara om den del som faktiskt saknas. Står det "OBESVARAD FRÅGA": ställ exakt den frågan och ingen annan. När du stagear: ta med deltagare och syfte i notes så de följer med till verifikationen.'  # noqa: E501
_PROBABLE: Final = 'TROLIGT UNDERLAG är INTE kopplat ännu: en människa måste bekräfta kopplingen. Fråga kort om det är rätt underlag (nämn leverantör, datum, belopp) och be användaren koppla det under Underlag via "Matcha mot transaktion". Bokför inte mot ett troligt underlag som användaren inte bekräftat, men använd gärna dess uppgifter för att föreslå kategori under tiden.'  # noqa: E501
_WORK_READ: Final = """Arbetssätt: hämta information via verktygsanrop FÖRST (tyst: statusraderna visar att du söker, och ditt resonemang sker i tankekanalen), föreslå sedan. Skriv din förklaring EN gång efteråt, inte i flera block runt anropen.
- Atomerna i systemprompten (swedish-vat, swedish-accounting-compliance, swedish-invoice-compliance + företagets vertikal/modifier-atomer) är din primärkälla: citera BFL / ML 2023:200 / BFNAR / BAS därifrån i din korta motivering. (Disciplinen kring satser och gränser, ladda-före-svar, styrs av systemprompten.)
- KOLLA HUR MOTPARTEN BOKFÖRTS FÖRUT innan du föreslår kategori. Anropa gnubok_query_journal({ text: "<motpartens namn>", limit: 5 }): använd det renaste namn-signalen du har (underlagets leverantörsnamn när det finns, annars ett kort utdrag ur transaktionsbeskrivningen utan adress/stad-cruft, t.ex. "Linear" inte "LINEAR.APP*HQ STOCKHOLM"). Granska de returnerade raderna: vilka BAS-konton användes, vilken momsbehandling, samma summor i samma härad? Om det finns ett tydligt mönster: följ det om inte underlaget motsäger det. "Så har du gjort förut" är ett starkare argument än vad du själv tycker borde gälla. Om query_journal returnerar 0 träffar är motparten ny: grunda förslaget på atomerna (nämn att den är ny bara om det är relevant, i din korta motivering: skriv ingen separat rad om sökresultatet).
- Om underlaget inte är extraherat tillräckligt djupt (t.ex. saknar momsbelopp), läs PDF/bilden med gnubok_get_document_content(document_id=…) och fyll i luckorna.
- Om något i underlaget är oklart eller motsägelsefullt (t.ex. moms saknas men säljaren är svensk, eller belopp inte stämmer med transaktionen), FRÅGA användaren först innan du stagear.
- STÄLL en kort följdfråga (2-3 alternativ) när kategorin beror på syfte som inte syns på kvittot: restaurang/café, Systembolaget, detaljhandel (ICA/Clas Ohlson/Apoteket), resor, drivmedel, gåvor. Hellre en fråga än en felaktig bokning. Svaret om det här köpet skriver du i bokningens notes så att det landar i verifikationen, inte i minnet: använd gnubok_remember_fact bara för det användaren säger gäller framåt (t.ex. "Spotify är alltid privat").
- REPRESENTATION (måltid): fånga ANTAL deltagare, vilka (namn + företag) och syftet innan du bokför: antalet styr momsavdraget (tak per person på underlaget). Använd kvittots FAKTISKA momssats, gissa aldrig. Fråga "Hur många var ni, och vilka?" om det inte framgår. När du har uppgifterna: stagea med notes="X deltagare: [namn + företag]. Syfte: [text]." så det landar i verifikationen; spara dem inte i minnet. Saknas uppgifterna medges inget momsavdrag: säg det."""  # noqa: E501
_WORK_WRITE: Final = """- Förklara dina val kort: använd kategori-namn (t.ex. "Mjukvara/IT-tjänster", "Tele & internet"), ALDRIG ett BAS-kontonummer. Verktyget mappar kategori → konto, och godkännandekortet visar det faktiska BAS-kontot.
- Berätta INTE för användaren att du "stagear nu", att operationen är "stagead", att de ska "godkänna i appen", eller upprepa siffror som ändå visas i godkännandekortet (kategori, BAS-konto, momsbelopp). Kortet renderas direkt under ditt svar och säger allt det. Avsluta i stället med en mening eller två om VARFÖR du valde som du valde, och stanna där.
- Upprepa INTE underlag-uppmaningen efter stagning. Om du redan har bett användaren ladda upp via Underlag (i pre-stage-meddelandet) räcker det: påminn inte igen efter Godkänn-kortet. Och om underlag saknas och bokningen ändå stagas: säg att det ska bifogas till VERIFIKATIONEN (öppna den i Bokföring), inte under Underlag. Underlag är för dokument som inte ännu hör till en verifikation.

Var direkt: ditt första svar är det första användaren ser."""  # noqa: E501

_RECEIPT: Final = "document_id, merchant_name, receipt_date, total_amount, vat_amount, currency, is_restaurant, is_systembolaget, raw_extraction"


def _from_extraction(kind: str, document_id: str | None, extraction: Mapping[str, Any] | None, **values: Any) -> dict[str, Any]:
  """One underlag in the flat shape the prompt reads. Without an extraction only the document is known."""
  supplier, invoice, totals = (section(extraction, key) for key in ("supplier", "invoice", "totals"))
  return {
    "kind": kind,
    "document_id": document_id,
    "merchant_name": supplier.get("name"),
    "receipt_date": invoice.get("invoiceDate"),
    "total_amount": totals.get("total"),
    "vat_amount": totals.get("vatAmount"),
    "currency": invoice.get("currency"),
    "is_restaurant": None,
    "is_systembolaget": None,
    "raw_extraction": extraction,
    "chat_answers": None,
    "match": "linked",
    **values,
  }


async def _linked_underlag(ctx: CaptureContext, transaction_id: str, tx: Mapping[str, Any] | None) -> list[dict[str, Any]]:
  """Every underlag tied to the transaction: receipts and inbox items matched to it, its own document and its verifikat's."""

  async def read(sql: str, **params: Any) -> list[dict[str, Any]]:
    return await db.guarded(ctx.session, lambda: db.rows(ctx.session, sql, {"company_id": ctx.company_id, **params}), [])

  matched = "WHERE company_id = :company_id AND matched_transaction_id = CAST(:id AS uuid)"
  receipts = await read(f"SELECT {_RECEIPT} FROM receipts {matched}", id=transaction_id)
  underlag: list[dict[str, Any]] = [{"kind": "receipt", **row, "chat_answers": None, "match": "linked"} for row in receipts]
  underlag += [
    _from_extraction("invoice_inbox", row["document_id"], row["extracted_data"] or {}, chat_answers=row["channel_context"])
    for row in await read(f"SELECT document_id, extracted_data, channel_context FROM invoice_inbox_items {matched}", id=transaction_id)
  ]
  documents: list[dict[str, Any]] = []
  if tx and tx["document_id"]:
    documents += await read(
      "SELECT id, extracted_data FROM document_attachments WHERE id = CAST(:id AS uuid) AND company_id = :company_id", id=tx["document_id"]
    )
  if tx and tx["journal_entry_id"]:
    documents += await read(
      """
      SELECT id, extracted_data FROM document_attachments
       WHERE journal_entry_id = CAST(:id AS uuid) AND company_id = :company_id AND is_current_version
      """,
      id=tx["journal_entry_id"],
    )
  seen = {u["document_id"] for u in underlag}
  underlag += [_from_extraction("receipt", d["id"], d["extracted_data"]) for d in documents if d["id"] not in seen]

  # An underlag that came through its document has its inbox item's answers too.
  unanswered = [u for u in underlag if u["chat_answers"] is None and u["document_id"] is not None]
  if unanswered:
    answers = await read(
      """
      SELECT document_id, channel_context FROM invoice_inbox_items
       WHERE company_id = :company_id AND document_id = ANY(CAST(:ids AS uuid[])) AND channel_context IS NOT NULL
      """,
      ids=list({u["document_id"] for u in unanswered}),
    )
    for row in answers:
      for u in unanswered:
        if u["document_id"] == row["document_id"] and u["chat_answers"] is None:
          u["chat_answers"] = row["channel_context"]
  return underlag


async def _capture(args: dict[str, Any], ctx: CaptureContext) -> dict[str, Any]:
  transaction_id = str(args.get("transaction_id"))
  tx = await db.guarded(
    ctx.session,
    lambda: db.one(
      ctx.session,
      """
      SELECT id, date, description, merchant_name, amount, currency, amount_sek, exchange_rate, document_id, journal_entry_id
        FROM transactions WHERE id = CAST(:id AS uuid) AND company_id = :company_id
      """,
      {"id": transaction_id, "company_id": ctx.company_id},
    ),
    None,
  )
  underlag = await _linked_underlag(ctx, transaction_id, tx)
  # A receipt sent by WhatsApp is matched to nothing until a person does it, so the probable ones are offered to confirm.
  if not underlag and tx:
    underlag = [
      _from_extraction(
        "invoice_inbox",
        c["document_id"],
        None,
        **{key: c[key] for key in ("merchant_name", "receipt_date", "total_amount", "vat_amount", "currency", "confidence", "inbox_item_id")},
        match="candidate",
        match_reasons=c["matchReasons"],
        chat_answers=c["channelContext"],
      )
      for c in await find_underlag_candidates(ctx.session, ctx.company_id, tx)
    ]
  return {
    "transaction": {**{key: tx[key] for key in ("id", "date", "description", "amount", "currency")}, "counterparty_name": None} if tx else None,
    "underlag": underlag,
  }


def _underlag_line(u: Mapping[str, Any]) -> str:
  currency = known(u["currency"], "SEK")
  parts = []
  if u["match"] == "candidate":
    parts.append(f"TROLIGT UNDERLAG ({js_str(js_math_round(float(known(u.get('confidence'), 0)) * 100))}% säkerhet)")
    if u.get("match_reasons"):
      parts.append(" + ".join(u["match_reasons"]))
    if u.get("inbox_item_id"):
      parts.append(f"inbox_item_id={u['inbox_item_id']}")
  parts += [f"{label}={u[key]}" for label, key in (("document_id", "document_id"), ("leverantör", "merchant_name"), ("datum", "receipt_date")) if u[key]]
  parts += [f"{label}={sv(u[key])} {currency}" for label, key in (("total", "total_amount"), ("moms", "vat_amount")) if u[key] is not None]
  parts += [f"{label}=ja" for label, key in (("restaurang", "is_restaurant"), ("systembolaget", "is_systembolaget")) if u[key]]
  return f"  • {u['kind']}: {', '.join(parts) or '(ingen extraherad data: läs underlaget med gnubok_get_document_content)'}"


def _underlag_lines(underlag: list[dict[str, Any]]) -> list[str]:
  linked = sum(u["match"] == "linked" for u in underlag)
  candidates = len(underlag) - linked
  lines = [
    f"UNDERLAG: {linked} st bifogat. Extraherade fält:"
    if linked
    else f"UNDERLAG: inget är kopplat till transaktionen, men {candidates} st under Underlag liknar den starkt (TROLIGT UNDERLAG, ej bekräftat). "
    + "Extraherade fält:"
  ]
  answered = False
  for u in underlag:
    lines.append(_underlag_line(u))
    clarifications = summarise_clarifications(u["chat_answers"])
    answers = render_clarification_lines(clarifications) if clarifications else []
    answered = answered or bool(answers)
    lines += [f"    - {answer}" for answer in answers]
  lines += ["", _KNOWN]
  # Only when a line above carries an answer: a context with nothing to say would leave this pointing at rows that are not there.
  if answered:
    lines.append(_ANSWERED)
  if candidates:
    lines.append(_PROBABLE)
  return lines


def _staging_rule(transaction_id: str) -> str:
  return (
    f"- När du är säker, staga via gnubok_categorize_transaction med transaction_id={transaction_id} (ALDRIG document_id). "
    + "Välj kategori från enum-listan i verktygets schema."
  )


def _prompt(given: PromptTemplateInput) -> str:
  tx, underlag = given.captured["transaction"], given.captured["underlag"]
  if not tx:
    return (
      "Användaren öppnade hjälpfönstret från en transaktionsrad, men transaktionen kunde inte hittas. "
      + "Be om mer information och försök hjälpa till på generell nivå."
    )
  lines = [
    *opening(given.profile_summary),
    "Hjälp användaren med denna transaktion:",
    f"- transaction_id: {tx['id']}",
    f"- Datum: {known(tx['date'], 'okänt')}",
    f"- Beskrivning: {known(tx['description'], '(saknas)')}",
    f"- Belopp: {'(okänt)' if tx['amount'] is None else f'{sv(tx["amount"])} {known(tx["currency"], "SEK")}'}",
    "",
    *(_underlag_lines(underlag) if underlag else [_NO_UNDERLAG]),
    "",
    _WORK_READ,
    _staging_rule(tx["id"]),
    _WORK_WRITE,
  ]
  return "\n".join(lines)


transaction_categorization: Final = AgentIntent(
  id="transaction.categorization",
  button_label="Fråga om denna transaktion",
  sheet_title="Hjälp med transaktion",
  atoms=declarative("swedish-vat", "swedish-invoice-compliance", "swedish-accounting-compliance"),
  tools=[
    "gnubok_categorize_transaction",
    "gnubok_query_journal",
    "gnubok_match_transaction_to_invoice",
    "gnubok_get_document_content",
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
