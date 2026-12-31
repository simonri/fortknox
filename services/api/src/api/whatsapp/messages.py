"""Outbound bot copy for the WhatsApp channel (port of src/extensions/general/whatsapp-inbox/lib/messages.ts).

Server-side constants, not catalog strings: they are sent from webhook and worker contexts with no session. Domain terms (Underlag,
verifikation) stay Swedish in both languages. WhatsApp's formatting subset only (*bold*, _italic_).

The chat has no session and no locale is stored server-side, so dispatch always sends 'sv'. The 'en' copy exists so the wiring is a
one-line change once a stored locale does.
"""

from collections.abc import Sequence
from enum import StrEnum
from typing import Literal

from api.common.js_regex import js_re
from api.common.zod import js_trim
from api.companies.branding_config import get_branding

type BotLocale = Literal["sv", "en"]


class Template(StrEnum):
  """Stable ids stamped into whatsapp_messages.raw_payload.template on every send (throttle checks and tests key on these, never on
  the copy)."""

  M1_UNLINKED = "m1_unlinked"
  M2_BAD_CODE = "m2_bad_code"
  M3_LINKED = "m3_linked"
  M4_ACK = "m4_ack"
  M4_ACK_EMPTY = "m4_ack_empty"
  M4_ACK_UNREAD = "m4_ack_unread"
  M4_DUPLICATE = "m4_duplicate"
  M5_BURST_ACK = "m5_burst_ack"
  M6_COMPANY_QUESTION = "m6_company_question"
  M6_COMPANY_CONFIRM = "m6_company_confirm"
  M6_COMPANY_RETRY = "m6_company_retry"
  M6_BYT_PIN = "m6_byt_pin"
  M7_REPRESENTATION = "m7_representation"
  M8_REP_CONFIRMED = "m8_rep_confirmed"
  M8_REP_NEED_PURPOSE = "m8_rep_need_purpose"
  M8_REP_PARTIAL = "m8_rep_partial"
  M8_REP_DENIED = "m8_rep_denied"
  M9_RESEND = "m9_resend"
  M9_NOTE_SAVED = "m9_note_saved"
  M10_CONTEXT = "m10_context"
  M10_CONTEXT_CONFIRM = "m10_context_confirm"
  M11_STOP = "m11_stop"
  M12_START = "m12_start"
  M13_HELP = "m13_help"
  M14_VOICE = "m14_voice"
  M15_UNSUPPORTED = "m15_unsupported"
  M16_FALLBACK = "m16_fallback"
  M17_RATE_LIMITED = "m17_rate_limited"
  M17_RATE_LIMITED_DAY = "m17_rate_limited_day"
  M18_ERROR = "m18_error"
  M19_NO_COMPANY = "m19_no_company"
  M20_RECEIPTS_EXPIRED = "m20_receipts_expired"
  M21_CODE_RETRY = "m21_code_retry"
  M22_LOOKUP_RETRY = "m22_lookup_retry"
  M23_LIST_QUESTION = "m23_list_question"
  M24_LIST_ANSWERED = "m24_list_answered"
  M24_LIST_CLOSED = "m24_list_closed"
  M25_LIST_ENDED = "m25_list_ended"
  M26_LIST_ANSWER_TOO_LONG = "m26_list_answer_too_long"
  M27_LIST_LATER = "m27_list_later"
  M28_LIST_QUESTION_BACK = "m28_list_question_back"
  M29_FILE_TOO_LARGE = "m29_file_too_large"
  M30_LIST_SETTLED = "m30_list_settled"
  M31_LIST_PREPARED = "m31_list_prepared"


_BOLD_OR_BREAK = js_re(r"[*\r\n]+")
_WHITESPACE = js_re(r"\s+")


def _numbered(lines: Sequence[str]) -> str:
  return "\n".join(f"{i}. {line}" for i, line in enumerate(lines, 1))


def _list_question_message(question: str, why: str | None, company: str | None, closing_line: str | None) -> str:
  """The company's name in bold when one is given, the question as it was filed, why it is asked on a line of its own, then the closing
  line."""
  name = js_trim(_WHITESPACE.sub(" ", _BOLD_OR_BREAK.sub(" ", company or "")))
  message = "\n".join([*([f"*{name}*"] if name else []), question, *([why] if why else [])])
  return f"{message}\n\n{closing_line}" if closing_line else message


class SwedishCopy:
  def m1_unlinked(self) -> str:
    return (
      "Hej! Det här är *Fortknox dokumentmottagning*, en automatisk AI-tjänst.\n\n"
      + "För att koppla ditt nummer: öppna Fortknox, gå till *Inställningar → Kopplingar → WhatsApp* och skicka den 6-siffriga koden här.\n\n"
      + "Skriv *hjälp* för att nå en människa."
    )

  def m2_bad_code(self) -> str:
    return "Koden stämmer inte eller har gått ut. Hämta en ny under *Inställningar → Kopplingar → WhatsApp* i Fortknox och skicka den här inom 10 minuter."

  def m3_linked(self, *, company_name: str | None = None, company_count: int = 1) -> str:
    intro = f"Klart! Ditt nummer är kopplat till *{company_name or 'Fortknox'}*."
    tips = (
      "Skicka kvitton, fakturor, avtal och annan post hit som foto eller PDF så lägger jag dem rätt i Fortknox: "
      + "kvitton och fakturor i *Underlag*, resten i *Arkiv*. "
      + "Två tips: skicka som _dokument_ (gem-ikonen) för bästa skärpa, och en fil per dokument. Flersidiga dokument skickas som PDF."
    )
    outro = "Jag är en AI-assistent. Skriv *hjälp* för mänsklig support, *stopp* för att koppla från."
    # Both real ways to route a receipt, in a paragraph of their own: run together with the outro they read as one sentence.
    multi = (
      f"Du är med i {company_count} företag i Fortknox. Välj antingen ett standardföretag i panelen, "
      + "eller skicka ett kvitto i taget så frågar jag vilket företag det gäller direkt efter varje kvitto.\n\n"
      if company_count > 1
      else ""
    )
    return f"{intro}\n\n{tips}\n\n{multi}{outro}"

  def m4_ack(self, *, merchant: str | None, amount: str | None, date: str | None) -> str:
    who = f"{merchant}, " if merchant else ""
    when = f" ({date})" if date else ""
    return f"*Kvitto mottaget:* {who}{amount}{when}. Ligger i Underlag, granska och bokför i appen."

  def m4_ack_empty(self) -> str:
    return "*Mottaget.* Inget belopp att läsa av, så jag läser dokumentet och lägger det där det hör hemma: kvitton i Underlag, annat i Arkiv."

  def m4_ack_unread(self) -> str:
    return "*Mottaget.* Det ligger i Underlag men lästes inte av automatiskt, så fyll i belopp och datum i appen när du bokför det."

  def m4_duplicate(self) -> str:
    return "Det kvittot finns redan i Underlag."

  def m5_burst_ack(self, *, lines: Sequence[str]) -> str:
    return f"Fick *{len(lines)}* kvitton:\n{_numbered(lines)}\nAlla ligger i Underlag i Fortknox."

  def m6_company_question(self, *, count: int = 1) -> str:
    """The receipt is not ingested yet when this is asked (the item is created only after the company answer), so its merchant and
    amount are unknown here."""
    return "Vilket företag gäller kvittona?" if count > 1 else "Vilket företag gäller kvittot?"

  def m6_company_question_numbered(self, *, options: Sequence[str], count: int = 1) -> str:
    return f"{self.m6_company_question(count=count)}\n\n{_numbered(options)}\n\nSvara med en siffra."

  def m6_company_confirm(self, *, company_name: str) -> str:
    return f"*{company_name}*, noterat. Jag minns valet i 8 timmar (skriv *byt* för att ändra)."

  def m6_company_retry(self, *, options: Sequence[str]) -> str:
    """A typo or a typed company name while the question is open: the list again, not the m16 lecture or silence."""
    return f"Jag känner inte igen svaret. Svara med en siffra 1-{len(options)}:\n\n{_numbered(options)}"

  def m6_byt_pin(self) -> str:
    return "Okej, jag frågar vilket företag nästa gång du skickar ett kvitto."

  def m7_representation(self, *, ref: str | None = None) -> str:
    return (
      f"{'Det ser ut som representation.' if ref is None else ref} För att avdraget ska hålla behöver verifikationen *vilka som deltog* (namn + "
      + "företag) och *syftet*.\n\n"
      + "Svara i ett meddelande, t.ex: _Lunch med Anna Berg (Volvo) och mig, uppföljning av avtal_. Svara *nej* om det inte är representation."
    )

  def m8_rep_confirmed(self, *, participants: str, purpose: str | None = None) -> str:
    return f"Tack! Noterat: {participants}{f' · Syfte: {purpose}' if purpose else ''}. Följer med när kvittot bokförs."

  def m8_rep_need_purpose(self, *, participants: str) -> str:
    """Participants captured, purpose missing. Skatteverket wants both, so the missing half is asked for once, never the names again."""
    return f"Tack! Noterat: {participants}. En sak till: vad var syftet med mötet? Skriv en kort rad, t.ex. _uppföljning av avtal_."

  def m8_rep_partial(self) -> str:
    return "Tack! Jag har sparat ditt svar som anteckning på kvittot. Kolla att deltagare och syfte kom med när du bokför i appen."

  def m8_rep_denied(self) -> str:
    return "Okej, ingen representation. Kvittot ligger i Underlag som vanligt."

  def m9_resend(self, *, ordinal: int | None = None) -> str:
    if ordinal is not None:
      return (
        f"Kvitto {ordinal} blev för lågupplöst för att läsas av, WhatsApp komprimerar foton hårt. "
        + "Skicka gärna det igen som *dokument* (gem-ikonen -> _Dokument_) så behålls full skärpa."
      )
    return (
      "Bilden blev för lågupplöst för att läsas av, WhatsApp komprimerar foton hårt.\n\n"
      + "Skicka gärna samma kvitto igen som *dokument*: gem-ikonen -> _Dokument_ -> välj bilden. Då behålls full skärpa. "
      + "Kvittot ligger kvar i Underlag så länge."
    )

  def m9_note_saved(self) -> str:
    return "Tack! Sparat som anteckning på kvittot. Skicka gärna samma kvitto igen som *dokument* (gem-ikonen -> _Dokument_) så kan jag läsa av beloppen."

  def m10_context(self, *, ordinal: int | None = None) -> str:
    subject = "*Fil mottagen*, men jag" if ordinal is None else f"Kvitto {ordinal}: jag"
    return f"{subject} kunde inte läsa av allt. Vad gäller köpet? Skriv en kort rad (t.ex. _taxi till kundmöte, 240 kr_) så sparar jag det på kvittot."

  def m10_context_confirm(self) -> str:
    return "Tack! Sparat som anteckning på kvittot."

  def m11_stop(self) -> str:
    return (
      "Okej, jag pausar och slutar svara här. Numret är kvar kopplat men jag tar inte emot något mer. Dina underlag i Fortknox påverkas inte.\n\n"
      + "Skicka *start* när du vill aktivera igen, eller koppla från numret helt under *Inställningar → Kopplingar → WhatsApp* i Fortknox."
    )

  def m12_start(self) -> str:
    return "Välkommen tillbaka! Ditt nummer är aktivt igen, skicka kvitton när du vill."

  def m13_help(self) -> str:
    return (
      f"Du når en människa på *{get_branding().support_email}*, vi svarar vardagar, oftast samma dag. Skriv gärna vilket företag det gäller.\n\n"
      + "Här i chatten tar jag annars emot kvitton och underlag (foto eller PDF)."
    )

  def m14_voice(self) -> str:
    return "Jag kan inte lyssna på röstmeddelanden ännu. Skicka kvittot som foto eller PDF, eller skriv en kort rad text."

  def m15_unsupported(self) -> str:
    return "Jag kan ta emot bilder, PDF och Office-dokument (bild max 5 MB), inte ljud eller video. Skicka dokumentet som foto eller PDF."

  def m16_fallback(self) -> str:
    return (
      "Jag är en automatisk dokumentmottagning och kan inte svara på frågor här i chatten. "
      + "Skicka ett kvitto, en faktura eller ett avtal (foto/PDF) så tar jag hand om det, eller skriv *hjälp* för mänsklig support."
    )

  def m17_rate_limited(self, *, minutes: int = 10) -> str:
    return f"Det blev många filer på kort tid, jag pausar mottagningen en stund. Försök igen om cirka {minutes} minuter."

  def m17_rate_limited_day(self) -> str:
    return (
      "Dagens gräns för mottagna filer är nådd för det här företaget. "
      + "Jag tar emot fler i morgon, eller ladda upp direkt i appen under *Underlag* så kommer de in nu."
    )

  def m18_error(self) -> str:
    return (
      "Något gick fel när jag tog emot filen. Försök igen om en stund, eller ladda upp kvittot direkt i appen under *Underlag*. "
      + "Skriv *hjälp* om det fortsätter."
    )

  def m19_no_company(self) -> str:
    return (
      "Jag kunde inte koppla kvittot till något företag. Öppna Fortknox och kontrollera WhatsApp-kopplingen under *Inställningar → Kopplingar → "
      + "WhatsApp*, och skicka sedan kvittot igen."
    )

  def m20_receipts_expired(self, *, count: int) -> str:
    """Parked receipts whose media WhatsApp no longer serves (asked per file, not assumed from an age). No retention figure is promised,
    because none is known."""
    if count > 1:
      return f"{count} äldre kvitton går inte längre att hämta från WhatsApp. Skicka gärna dem igen."
    return "Ett äldre kvitto går inte längre att hämta från WhatsApp. Skicka gärna det igen."

  def m21_code_retry(self) -> str:
    return "Jag kunde inte kontrollera koden just nu. Skicka samma kod igen om en liten stund."

  def m22_lookup_retry(self) -> str:
    return "Jag kunde inte ta emot ditt meddelande just nu. Skicka det igen om en liten stund."

  def m23_list_question(self, *, question: str, why: str | None = None, company: str | None = None, closing: bool = True) -> str:
    return _list_question_message(question, why, company, "Du kan också svara med egna ord." if closing else None)

  def m23_list_dont_know(self) -> str:
    return "Vet inte"

  def m24_list_answered(self) -> str:
    return "Tack! Svaret är sparat."

  def m24_list_closed(self) -> str:
    return "Okej, då släpper jag den frågan."

  def m25_list_ended(self) -> str:
    return "Den frågan är redan avklarad, så jag sparar inget nytt svar."

  def m26_list_answer_too_long(self, *, max_length: int) -> str:
    return f"Svaret blev för långt. Skriv det gärna kortare, högst {max_length} tecken."

  def m27_list_later(self) -> str:
    return "Okej, frågan ligger kvar. Svara här när du vet."

  def m28_list_question_back(self, *, reply: str) -> str:
    """The reply reader's own reply, already cleaned and cut. The question stays open and in flight."""
    return reply

  def m29_file_too_large(self, *, max_mb: int) -> str:
    """A file over our own intake cap (graph_api.MAX_MEDIA_BYTES). The app's upload has the same cap, so the way forward is a smaller
    file."""
    return (
      f"Filen är för stor. Jag tar emot filer på högst {max_mb} MB. Skicka en mindre fil, till exempel ett foto av dokumentet eller en PDF med färre sidor."
    )

  def m30_list_settled(self, *, note: str | None = None) -> str:
    settled = "Den här frågan är löst, du behöver inte svara."
    return f"{settled}\n{note}" if note else settled

  def m31_list_prepared(self, *, url: str) -> str:
    return f"Jag har förberett bokföringen efter ditt svar. Den väntar på ditt godkännande i appen:\n{url}"


class EnglishCopy(SwedishCopy):
  def m1_unlinked(self) -> str:
    return (
      "Hi! This is *Fortknox document intake*, an automated AI service.\n\n"
      + "To link your number: open Fortknox, go to *Settings → Connections → WhatsApp* and send the 6-character code here.\n\n"
      + "Type *hjälp* to reach a human."
    )

  def m2_bad_code(self) -> str:
    return "That code is wrong or has expired. Get a new one under *Settings → Connections → WhatsApp* in Fortknox and send it here within 10 minutes."

  def m3_linked(self, *, company_name: str | None = None, company_count: int = 1) -> str:
    intro = f"Done! Your number is linked to *{company_name or 'Fortknox'}*."
    tips = (
      "Send receipts, invoices, agreements and other post here as a photo or PDF and I will file them where they belong in Fortknox: "
      + "receipts and invoices under *Underlag*, the rest in *Arkiv*. "
      + "Two tips: send as a _document_ (the paperclip icon) for full sharpness, and one file per document. Multi-page documents go as PDF."
    )
    outro = "I am an AI assistant. Type *hjälp* for human support, *stopp* to disconnect."
    multi = (
      f"You belong to {company_count} companies in Fortknox. Either pick a default company in the panel, "
      + "or send one receipt at a time and I will ask which company it belongs to right after each one.\n\n"
      if company_count > 1
      else ""
    )
    return f"{intro}\n\n{tips}\n\n{multi}{outro}"

  def m4_ack(self, *, merchant: str | None, amount: str | None, date: str | None) -> str:
    who = f"{merchant}, " if merchant else ""
    when = f" ({date})" if date else ""
    return f"*Receipt received:* {who}{amount}{when}. It is in Underlag, review and book it in the app."

  def m4_ack_empty(self) -> str:
    return "*Received.* No amount to read, so I am reading the document and filing it where it belongs: receipts under Underlag, the rest in Arkiv."

  def m4_ack_unread(self) -> str:
    return "*Received.* It is in Underlag but was not read automatically, so fill in the amount and date in the app when you book it."

  def m4_duplicate(self) -> str:
    return "That receipt is already in Underlag."

  def m5_burst_ack(self, *, lines: Sequence[str]) -> str:
    return f"Got *{len(lines)}* receipts:\n{_numbered(lines)}\nAll of them are in Underlag in Fortknox."

  def m6_company_question(self, *, count: int = 1) -> str:
    return "Which company do the receipts belong to?" if count > 1 else "Which company does the receipt belong to?"

  def m6_company_question_numbered(self, *, options: Sequence[str], count: int = 1) -> str:
    return f"{self.m6_company_question(count=count)}\n\n{_numbered(options)}\n\nReply with a number."

  def m6_company_confirm(self, *, company_name: str) -> str:
    return f"*{company_name}*, noted. I will remember the choice for 8 hours (type *byt* to change)."

  def m6_company_retry(self, *, options: Sequence[str]) -> str:
    return f"I did not recognise that answer. Reply with a number 1-{len(options)}:\n\n{_numbered(options)}"

  def m6_byt_pin(self) -> str:
    return "Okay, I will ask which company the next time you send a receipt."

  def m7_representation(self, *, ref: str | None = None) -> str:
    return (
      f"{'This looks like representation.' if ref is None else ref} For the deduction to hold, the verifikation needs *who attended* (name + "
      + "company) and *the purpose*.\n\n"
      + "Reply in one message, e.g: _Lunch with Anna Berg (Volvo) and me, contract follow-up_. Reply *nej* if it is not representation."
    )

  def m8_rep_confirmed(self, *, participants: str, purpose: str | None = None) -> str:
    return f"Thanks! Noted: {participants}{f' · Purpose: {purpose}' if purpose else ''}. It follows the receipt when it is booked."

  def m8_rep_need_purpose(self, *, participants: str) -> str:
    return f"Thanks! Noted: {participants}. One more thing: what was the purpose of the meeting? A short line is enough, e.g. _contract follow-up_."

  def m8_rep_partial(self) -> str:
    return "Thanks! I saved your reply as a note on the receipt. Check that attendees and purpose came through when you book it in the app."

  def m8_rep_denied(self) -> str:
    return "Okay, no representation. The receipt is in Underlag as usual."

  def m9_resend(self, *, ordinal: int | None = None) -> str:
    if ordinal is not None:
      return (
        f"Receipt {ordinal} came through at too low a resolution to read, WhatsApp compresses photos hard. "
        + "Please send it again as a *document* (paperclip icon -> _Document_) to keep full sharpness."
      )
    return (
      "The image came through at too low a resolution to read, WhatsApp compresses photos hard.\n\n"
      + "Please send the same receipt again as a *document*: paperclip icon -> _Document_ -> pick the image. That keeps full sharpness. "
      + "The receipt stays in Underlag meanwhile."
    )

  def m9_note_saved(self) -> str:
    return (
      "Thanks! Saved as a note on the receipt. Please send the same receipt again as a *document* (paperclip icon -> _Document_) so I can read the amounts."
    )

  def m10_context(self, *, ordinal: int | None = None) -> str:
    subject = "*File received*, but" if ordinal is None else f"Receipt {ordinal}:"
    return (
      f"{subject} I could not read everything. What was the purchase? Write a short line (e.g. "
      + "_taxi to client meeting, 240 kr_) and I will save it on the receipt."
    )

  def m10_context_confirm(self) -> str:
    return "Thanks! Saved as a note on the receipt."

  def m11_stop(self) -> str:
    return (
      "Okay, I am pausing and will stop replying here. Your number stays linked but I will not receive anything more. "
      + "Your documents in Fortknox are not affected.\n\n"
      + "Send *start* whenever you want to activate again, or disconnect the number entirely under *Settings → Connections → WhatsApp* in Fortknox."
    )

  def m12_start(self) -> str:
    return "Welcome back! Your number is active again, send receipts whenever you like."

  def m13_help(self) -> str:
    return (
      f"You reach a human at *{get_branding().support_email}*, we reply on weekdays, usually the same day. Please mention which company it concerns.\n\n"
      + "Here in the chat I otherwise receive receipts and documents (photo or PDF)."
    )

  def m14_voice(self) -> str:
    return "I cannot listen to voice messages yet. Send the receipt as a photo or PDF, or write a short line of text."

  def m15_unsupported(self) -> str:
    return "I can receive images, PDFs and Office documents (image max 5 MB), not audio or video. Send the document as a photo or PDF."

  def m16_fallback(self) -> str:
    return (
      "I am an automated document intake and cannot answer questions here in the chat. "
      + "Send a receipt, an invoice or an agreement (photo/PDF) and I will handle it, or type *hjälp* for human support."
    )

  def m17_rate_limited(self, *, minutes: int = 10) -> str:
    return f"That was a lot of files in a short time, I am pausing intake for a bit. Try again in about {minutes} minutes."

  def m17_rate_limited_day(self) -> str:
    return (
      "This company has reached its daily limit for received files. "
      + "I will accept more tomorrow, or upload directly in the app under *Underlag* to get them in now."
    )

  def m18_error(self) -> str:
    return (
      "Something went wrong receiving the file. Try again in a moment, or upload the receipt directly in the app under *Underlag*. "
      + "Type *hjälp* if it keeps happening."
    )

  def m19_no_company(self) -> str:
    return (
      "I could not assign the receipt to any company. Open Fortknox and check the WhatsApp linking under *Settings → Connections → WhatsApp*, then "
      + "send the receipt again."
    )

  def m20_receipts_expired(self, *, count: int) -> str:
    if count > 1:
      return f"{count} older receipts can no longer be fetched from WhatsApp. Please send them again."
    return "One older receipt can no longer be fetched from WhatsApp. Please send it again."

  def m21_code_retry(self) -> str:
    return "I could not check the code just now. Send the same code again in a moment."

  def m22_lookup_retry(self) -> str:
    return "I could not receive your message just now. Please send it again in a moment."

  def m23_list_question(self, *, question: str, why: str | None = None, company: str | None = None, closing: bool = True) -> str:
    return _list_question_message(question, why, company, "You can also answer in your own words." if closing else None)

  def m23_list_dont_know(self) -> str:
    return "Do not know"

  def m24_list_answered(self) -> str:
    return "Thanks! Your answer is saved."

  def m24_list_closed(self) -> str:
    return "Okay, I will let that question go."

  def m25_list_ended(self) -> str:
    return "That question is already settled, so I am not saving a new answer."

  def m26_list_answer_too_long(self, *, max_length: int) -> str:
    return f"That answer is too long. Please write it shorter, at most {max_length} characters."

  def m27_list_later(self) -> str:
    return "Okay, the question stays open. Answer here when you know."

  def m28_list_question_back(self, *, reply: str) -> str:
    return reply

  def m29_file_too_large(self, *, max_mb: int) -> str:
    return f"The file is too large. I accept files of at most {max_mb} MB. Send a smaller file, for example a photo of the document or a PDF with fewer pages."

  def m30_list_settled(self, *, note: str | None = None) -> str:
    settled = "This question is settled, you do not need to answer."
    return f"{settled}\n{note}" if note else settled

  def m31_list_prepared(self, *, url: str) -> str:
    return f"I have prepared the bookkeeping from your answer. It is waiting for your approval in the app:\n{url}"


_COPY: dict[BotLocale, SwedishCopy] = {"sv": SwedishCopy(), "en": EnglishCopy()}


def bot_copy(locale: BotLocale = "sv") -> SwedishCopy:
  return _COPY.get(locale, _COPY["sv"])
